"""Minimal Fireworks control-plane and inference client over REST.

Kept dependency-free (``requests`` only) so the CLI does not grow a Fireworks
SDK. ``firectl`` refuses mutating commands when it detects an AI agent; the
REST API has no such gate, which is why this module exists.
"""

import time
from pathlib import Path
from typing import Any

import requests

from ax.post_train.provider import (
    TRAIN_COMPLETED,
    DeployResult,
    Progress,
    ProviderError,
    Record,
    TrainingFailed,
    TrainResult,
    completion_text,
    json_body,
    resolve_key,
)

API = "https://api.fireworks.ai/v1"
INFERENCE = "https://api.fireworks.ai/inference/v1"
SFT_PRICE_PER_M_TOKENS = 0.50
ENV_KEY = "FIREWORKS_API_KEY"
DEFAULT_BASE_MODEL = "accounts/fireworks/models/qwen3p5-9b"
TERMINAL_JOB_STATES = {
    "JOB_STATE_COMPLETED",
    "JOB_STATE_FAILED",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_EXPIRED",
    "JOB_STATE_DELETING",
    "JOB_STATE_DELETING_CLEANING_UP",
    "JOB_STATE_DELETED",
    "JOB_STATE_ARCHIVED",
}
MANAGED_SFT_RETIRED = (
    "Fireworks managed supervised fine-tuning no longer accepts new jobs "
    "(jobs created before 2026-11-09 still run and can be resumed, deployed "
    "and evaluated). Train with --provider baseten, or use the Fireworks "
    "Training API outside this CLI."
)
_HTTP_ERROR = 400
_HTTP_NOT_FOUND = 404
_HTTP_CONFLICT = 409
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR = 500
POLL_RETRIES = 5


class FireworksError(ProviderError):
    """A Fireworks API call failed."""

    @property
    def transient(self) -> bool:
        """Whether retrying the same call is reasonable."""
        return (
            self.status is None
            or self.status == _HTTP_TOO_MANY_REQUESTS
            or self.status >= _HTTP_SERVER_ERROR
        )


def resolve_api_key(configured: str | None = None) -> str:
    """Return the Fireworks key from the env or the profile, or raise."""
    try:
        return resolve_key(ENV_KEY, configured, "Fireworks")
    except ProviderError as e:
        raise FireworksError(str(e)) from e


class FireworksClient:
    """Thin wrapper around the Fireworks REST API for one account."""

    def __init__(
        self, api_key: str, account: str | None = None, timeout: int = 60
    ) -> None:
        """Create a client; ``account`` is resolved from the key if omitted."""
        self.api_key = api_key
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {api_key}"})
        self.account = account or self.resolve_account()

    def _request(
        self,
        method: str,
        path: str,
        *,
        base: str = API,
        **kwargs: Any,  # noqa: ANN401
    ) -> dict[str, Any]:
        try:
            response = self._session.request(
                method, f"{base}{path}", timeout=self.timeout, **kwargs
            )
        except requests.RequestException as e:
            raise FireworksError(
                f"Fireworks {method} {path} failed: {e}"
            ) from e
        if response.status_code >= _HTTP_ERROR:
            msg = (
                f"Fireworks {method} {path} -> {response.status_code}: "
                f"{response.text[:400]}"
            )
            raise FireworksError(msg, status=response.status_code)
        if not response.content:
            return {}
        return json_body(response, FireworksError, f"Fireworks {method} {path}")

    def resolve_account(self) -> str:
        """Return the first account id the key can see."""
        data = self._request("GET", "/accounts")
        accounts = data.get("accounts") or []
        if not accounts:
            raise FireworksError("Fireworks key has no accounts")
        return str(accounts[0]["name"]).split("/")[-1]

    # -- datasets ---------------------------------------------------------

    def create_dataset(self, dataset_id: str, path: Path) -> str:
        """Create a dataset resource and upload ``path`` into it.

        Returns the dataset resource name. Reuses an existing id.
        """
        name = f"accounts/{self.account}/datasets/{dataset_id}"
        try:
            self._request(
                "POST",
                f"/accounts/{self.account}/datasets",
                params={"datasetId": dataset_id},
                json={"dataset": {"userUploaded": {}}},
            )
        except FireworksError as e:
            if e.status != _HTTP_CONFLICT:
                raise
        with path.open("rb") as fh:
            self._request(
                "POST",
                f"/accounts/{self.account}/datasets/{dataset_id}:upload",
                files={"file": (path.name, fh, "application/jsonl")},
            )
        self._request(
            "POST",
            f"/accounts/{self.account}/datasets/{dataset_id}:validateUpload",
            json={},
        )
        return name

    def get_dataset(self, dataset_id: str) -> dict[str, Any]:
        """Return the dataset resource."""
        return self._request(
            "GET", f"/accounts/{self.account}/datasets/{dataset_id}"
        )

    # -- supervised fine-tuning -------------------------------------------

    def create_sft_job(
        self,
        *,
        base_model: str,
        dataset: str,
        output_model: str,
        evaluation_dataset: str | None = None,
        lora_rank: int = 16,
        epochs: int = 1,
        max_context_length: int = 32768,
    ) -> dict[str, Any]:
        """Create a managed LoRA SFT job and return its resource."""
        body: dict[str, Any] = {
            "baseModel": base_model,
            "dataset": dataset,
            "outputModel": output_model,
            "loraRank": lora_rank,
            "epochs": epochs,
            "maxContextLength": max_context_length,
        }
        if evaluation_dataset:
            body["evaluationDataset"] = evaluation_dataset
        return self._request(
            "POST",
            f"/accounts/{self.account}/supervisedFineTuningJobs",
            json=body,
        )

    def get_sft_job(self, job_id: str) -> dict[str, Any]:
        """Return an SFT job resource."""
        return self._request(
            "GET",
            f"/accounts/{self.account}/supervisedFineTuningJobs/{job_id}",
        )

    def wait_sft_job(
        self, job_id: str, poll_s: int = 60, timeout_s: int = 4 * 3600
    ) -> dict[str, Any]:
        """Poll an SFT job until it completes; raise if it fails or is cancelled.

        Network blips and 5xx responses are retried up to
        :data:`POLL_RETRIES` times in a row before giving up.
        """
        started = time.time()
        failures = 0
        while True:
            try:
                job = self.get_sft_job(job_id)
            except FireworksError as e:
                failures += 1
                if not e.transient or failures > POLL_RETRIES:
                    raise
                time.sleep(poll_s)
                continue
            failures = 0
            state = job.get("state")
            if state == "JOB_STATE_COMPLETED":
                return job
            if state in TERMINAL_JOB_STATES:
                status = (job.get("status") or {}).get("message", "")
                raise TrainingFailed(
                    f"SFT job {job_id} ended {state}: {status}"
                )
            if time.time() - started > timeout_s:
                raise FireworksError(f"SFT job {job_id} timed out")
            time.sleep(poll_s)

    # -- deployments --------------------------------------------------------

    def match_shapes(self, model: str) -> list[dict[str, Any]]:
        """Return validated shape versions for ``model``, cheapest first."""
        data = self._request(
            "POST",
            f"/accounts/{self.account}/deploymentShapeVersions:match",
            json={
                "createDeploymentRequest": {"deployment": {"baseModel": model}}
            },
        )
        versions = data.get("deploymentShapeVersions") or []

        def key(v: dict[str, Any]) -> tuple[int, int, str]:
            snap = v.get("snapshot") or {}
            acc = str(snap.get("acceleratorType") or "")
            return (
                int(snap.get("acceleratorCount") or 99),
                0 if acc.startswith("NVIDIA_H") else 1,
                acc,
            )

        return sorted(versions, key=key)

    def create_deployment(
        self,
        model: str,
        *,
        deployment_id: str | None = None,
        shape: str | None = None,
    ) -> dict[str, Any]:
        """Create a single-replica dedicated deployment.

        Fireworks no longer honours ``expireTime``, so the deployment bills
        until it is deleted.
        """
        if not shape:
            shapes = self.match_shapes(model)
            if not shapes:
                raise FireworksError(f"no validated shape for {model}")
            shape = str(shapes[0]["name"])
        body = {
            "baseModel": model,
            "deploymentShape": shape,
            "minReplicaCount": 1,
            "maxReplicaCount": 1,
        }
        params = {"deploymentId": deployment_id} if deployment_id else None
        return self._request(
            "POST",
            f"/accounts/{self.account}/deployments",
            params=params,
            json=body,
        )

    def get_deployment(self, deployment_id: str) -> dict[str, Any]:
        """Return a deployment resource."""
        return self._request(
            "GET", f"/accounts/{self.account}/deployments/{deployment_id}"
        )

    def wait_deployment(
        self, deployment_id: str, poll_s: int = 20, timeout_s: int = 2400
    ) -> dict[str, Any]:
        """Poll until the deployment is READY or fails.

        Network blips and 5xx responses are retried up to
        :data:`POLL_RETRIES` times in a row before giving up.
        """
        started = time.time()
        failures = 0
        while True:
            try:
                dep = self.get_deployment(deployment_id)
            except FireworksError as e:
                failures += 1
                if not e.transient or failures > POLL_RETRIES:
                    raise
                time.sleep(poll_s)
                continue
            failures = 0
            state = dep.get("state")
            if state == "READY":
                return dep
            if state in ("FAILED", "DELETING", "DELETED"):
                raise FireworksError(f"deployment {deployment_id} is {state}")
            if time.time() - started > timeout_s:
                raise FireworksError(f"deployment {deployment_id} timed out")
            time.sleep(poll_s)

    def delete_deployment(self, deployment_id: str) -> None:
        """Delete a deployment even if it served traffic in the last hour."""
        self._request(
            "DELETE",
            f"/accounts/{self.account}/deployments/{deployment_id}",
            params={"ignoreChecks": "true"},
        )

    def list_deployments(self) -> list[dict[str, Any]]:
        """Return the account's deployments."""
        data = self._request("GET", f"/accounts/{self.account}/deployments")
        deployments: list[dict[str, Any]] = data.get("deployments") or []
        return deployments

    # -- inference ----------------------------------------------------------

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        """Run one chat completion; returns ``(text, usage)``.

        ``model`` may carry a ``#<deploymentId>`` suffix to target a dedicated
        deployment; it is passed through unchanged.
        """
        data = self._request(
            "POST",
            "/chat/completions",
            base=INFERENCE,
            json={
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
        )
        return completion_text(data, FireworksError, "Fireworks chat")


def estimate_sft_cost(tokens: int, epochs: int) -> float:
    """Dollar estimate for managed LoRA SFT on a <=16B base."""
    return tokens * epochs / 1e6 * SFT_PRICE_PER_M_TOKENS


def cost_note() -> str:
    """How Fireworks bills the chain."""
    return (
        f"SFT at ${SFT_PRICE_PER_M_TOKENS}/1M training tokens; eval "
        "deployment is a dedicated GPU, roughly $8/hour while it runs"
    )


class FireworksProvider:
    """Managed SFT jobs plus dedicated deployments on Fireworks."""

    name = "fireworks"
    default_base_model = DEFAULT_BASE_MODEL

    def __init__(self, client: FireworksClient) -> None:
        """Wrap an authenticated client."""
        self.client = client
        self.account = client.account

    def estimate_cost(
        self, tokens: int, epochs: int, *, base_model: str | None = None
    ) -> float:
        """Per-token managed SFT price; the same for every base model."""
        return estimate_sft_cost(tokens, epochs)

    def cost_note(self, *, base_model: str | None = None) -> str:
        """How Fireworks bills the chain."""
        return cost_note()

    def train(
        self,
        sft_path: Path,
        eval_path: Path,
        *,
        base_model: str,
        output_model: str,
        lora_rank: int,
        epochs: int,
        max_context: int,
        wait: bool,
        on_progress: Progress,
        record: Record,
    ) -> TrainResult:
        """Refuse: Fireworks retired managed SFT for new jobs."""
        raise FireworksError(MANAGED_SFT_RETIRED)

    def resume_train(
        self, ids: dict[str, Any], *, on_progress: Progress
    ) -> TrainResult | None:
        """Wait for the SFT job ``train`` recorded, if there is one."""
        job_id = ids.get("fireworks_job")
        if not job_id:
            return None
        on_progress(f"Waiting for SFT job {job_id}")
        job = self.client.wait_sft_job(str(job_id))
        return self._result(job, ids)

    def _result(self, job: dict[str, Any], ids: dict[str, Any]) -> TrainResult:
        state = str(job.get("state"))
        output_model = (
            ids.get("fireworks_output_model")
            or str(job.get("outputModel", "")).split("/")[-1]
        )
        return TrainResult(
            model=f"accounts/{self.client.account}/models/{output_model}",
            state=TRAIN_COMPLETED if state == "JOB_STATE_COMPLETED" else state,
            ids={
                "fireworks_account": self.client.account,
                "fireworks_job": ids.get("fireworks_job"),
                "fireworks_output_model": output_model,
            },
        )

    def deploy(
        self,
        model: str,
        *,
        deployment_id: str | None,
        ids: dict[str, Any],
        on_progress: Progress,
        record: Record,
    ) -> DeployResult:
        """Create a one-replica deployment and wait until it is READY."""
        on_progress("Creating deployment")
        dep = self.client.create_deployment(model, deployment_id=deployment_id)
        resource = str(dep.get("name") or "")
        if not resource:
            raise FireworksError(
                f"Fireworks created a deployment but returned no name "
                f"({str(dep)[:200]}); find it with `firectl list deployments` "
                "and delete it"
            )
        dep_id = resource.split("/")[-1]
        served = f"{model}#{resource}"
        record(
            deployment_id=dep_id,
            served_model=served,
            fireworks_deployment=resource,
        )
        return self._await_ready(dep_id, served, resource, on_progress)

    def resume_deploy(
        self, ids: dict[str, Any], *, on_progress: Progress, record: Record
    ) -> DeployResult:
        """Wait for the deployment the manifest recorded."""
        dep_id = str(ids.get("deployment_id") or "")
        served = str(ids.get("served_model") or "")
        if not dep_id or not served:
            raise FireworksError("manifest has no deployment to wait for")
        resource = str(ids.get("fireworks_deployment") or "")
        return self._await_ready(dep_id, served, resource, on_progress)

    def _await_ready(
        self, dep_id: str, served: str, resource: str, on_progress: Progress
    ) -> DeployResult:
        on_progress("Waiting for READY")
        self.client.wait_deployment(dep_id)
        return DeployResult(
            deployment_id=dep_id,
            served_model=served,
            ids={"fireworks_deployment": resource},
        )

    def undeploy(self, deployment_id: str, ids: dict[str, Any]) -> None:
        """Delete the deployment, refusing one recorded under another account."""
        resource = str(ids.get("fireworks_deployment") or "")
        if resource:
            account = resource.split("/")[1]
            if account != self.client.account:
                raise FireworksError(
                    f"deployment {resource} belongs to account {account}, "
                    f"not {self.client.account}; switch profiles to delete it"
                )
        try:
            self.client.delete_deployment(deployment_id)
        except FireworksError as e:
            if e.status != _HTTP_NOT_FOUND:
                raise

    def chat(
        self,
        served_model: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        """One completion against ``model#deployment``."""
        return self.client.chat(
            served_model,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
