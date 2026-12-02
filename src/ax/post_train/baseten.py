"""Baseten provider: LoRA SFT through Loops, serving through a vLLM deployment.

Baseten has no "upload a jsonl and poll a job" fine-tune. Loops hands us a
hosted trainer for a supported base model and we drive the optimizer steps
from here with the ``baseten-loops`` SDK (optional extra ``ax[baseten]``,
Python 3.12+). The trainer runs on serverless capacity (billed per training
token, only for the models in Baseten's serverless catalog) or on a dedicated
GPU (billed per minute while it is up); ``--loops auto`` prefers serverless
when the base model allows it. Everything else (instance types, checkpoint
deploy, deployment status, teardown, inference) is plain REST over
``requests``.
"""

import json
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

import requests

from ax.post_train.provider import (
    TRAIN_COMPLETED,
    TRAIN_RUNNING,
    DeployResult,
    Progress,
    ProviderError,
    Record,
    TrainResult,
    completion_text,
    json_body,
    resolve_key,
)

try:
    from baseten import loops as _loops
except ImportError:  # pragma: no cover - exercised when the extra is absent
    _loops = None

API = "https://api.baseten.co/v1"
ENV_KEY = "BASETEN_API_KEY"
DEFAULT_BASE_MODEL = "Qwen/Qwen3.5-9B"
DEFAULT_HF_SECRET = "hf_access_token"  # noqa: S105 - secret *name*, not a value
IGNORE_INDEX = -100
LEARNING_RATE = 4e-5
BATCH_SIZE = 8
STEP_TIMEOUT_S = 600.0
GPU_MINUTE_USD = {"H100": 0.10833, "B200": 0.16633}
TRAIN_TOKENS_PER_SECOND = 2500
PROVISION_MINUTES = 10
LOOPS_MODES = ("auto", "serverless", "dedicated")
# Baseten's published serverless catalog with its per-1M-training-token
# rates. ``train`` asks the capabilities endpoint which models run
# serverless; this list prices them and stands in when that call is
# unavailable, as in the offline ``plan`` command.
SERVERLESS_TRAIN_USD_PER_M = {
    "Qwen/Qwen3.6-35B-A3B": 1.71,
    "zai-org/GLM-5.3-Flash": 4.46,
    "zai-org/GLM-5.3": 11.66,
}
SERVERLESS_MODELS = frozenset(SERVERLESS_TRAIN_USD_PER_M)
READY_STATES = {"ACTIVE"}
FAILED_STATES = {
    "FAILED",
    "DEPLOY_FAILED",
    "BUILD_FAILED",
    "BUILD_STOPPED",
    "INACTIVE",
    "UNHEALTHY",
}
_HTTP_ERROR = 400
_HTTP_NOT_FOUND = 404
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR = 500
POLL_RETRIES = 5


class BasetenError(ProviderError):
    """A Baseten API call failed."""

    @property
    def transient(self) -> bool:
        """Whether retrying the same call is reasonable."""
        return (
            self.status is None
            or self.status == _HTTP_TOO_MANY_REQUESTS
            or self.status >= _HTTP_SERVER_ERROR
        )


class LoopsProvisioningError(BasetenError):
    """Loops would not hand out a trainer, so no training step ran."""


def sdk_available() -> bool:
    """Whether the optional ``baseten-loops`` SDK is importable."""
    return _loops is not None


def resolve_api_key(configured: str | None = None) -> str:
    """Return the Baseten key from the env or the profile, or raise."""
    try:
        return resolve_key(ENV_KEY, configured, "Baseten")
    except ProviderError as e:
        raise BasetenError(str(e)) from e


def resolve_loops_mode(
    mode: str,
    base_model: str,
    serverless_models: Collection[str] | None = None,
) -> str:
    """Return ``serverless`` or ``dedicated`` for ``mode`` and ``base_model``.

    ``auto`` picks serverless when the base model is in ``serverless_models``
    (what Baseten's capabilities endpoint reports for the workspace) or, when
    that is ``None``, in the built-in catalog; otherwise dedicated.
    """
    if mode not in LOOPS_MODES:
        raise BasetenError(f"--loops must be one of {', '.join(LOOPS_MODES)}")
    if mode != "auto":
        return mode
    catalog = (
        SERVERLESS_MODELS if serverless_models is None else serverless_models
    )
    return "serverless" if base_model in catalog else "dedicated"


def serverless_train_rate(base_model: str) -> float:
    """Per-1M-training-token rate, or the catalog's highest when unknown."""
    return SERVERLESS_TRAIN_USD_PER_M.get(
        base_model, max(SERVERLESS_TRAIN_USD_PER_M.values())
    )


def estimate_sft_cost(
    tokens: int,
    epochs: int,
    *,
    base_model: str = DEFAULT_BASE_MODEL,
    mode: str = "auto",
) -> float:
    """Dollar estimate for a LoRA SFT on the capacity ``mode`` resolves to.

    Serverless bills per training token. Dedicated bills the trainer per
    GPU-minute while it is up, so that estimate is throughput-based on one
    H100 and deliberately conservative.
    """
    if resolve_loops_mode(mode, base_model) == "serverless":
        return tokens * epochs / 1e6 * serverless_train_rate(base_model)
    train_minutes = tokens * epochs / TRAIN_TOKENS_PER_SECOND / 60
    return (train_minutes + PROVISION_MINUTES) * GPU_MINUTE_USD["H100"]


def cost_note(
    *, base_model: str = DEFAULT_BASE_MODEL, mode: str = "auto"
) -> str:
    """How Baseten bills the chain for ``base_model`` under ``mode``."""
    if resolve_loops_mode(mode, base_model) == "serverless":
        return (
            f"Serverless Loops at ${serverless_train_rate(base_model)}/1M "
            f"training tokens for {base_model}; eval deployment is a "
            "dedicated GPU billed per minute until undeploy"
        )
    why = (
        f" ({base_model} is not in Baseten's serverless catalog)"
        if mode == "auto"
        else ""
    )
    return (
        f"Dedicated Loops trainer at ${GPU_MINUTE_USD['H100']}/GPU-minute "
        f"while up{why}; estimate assumes one H100; eval deployment bills "
        "per minute until undeploy, there is no auto-expiry"
    )


def parse_served_model(served_model: str) -> tuple[str, str, str]:
    """Split ``<model_id>/<deployment_id>#<checkpoint>`` into its parts."""
    ref, _, checkpoint = served_model.partition("#")
    model_id, _, deployment_id = ref.partition("/")
    if not (model_id and deployment_id and checkpoint) or "/" in deployment_id:
        raise BasetenError(
            "Baseten served model must look like "
            "<model_id>/<deployment_id>#<checkpoint_name>"
        )
    return model_id, deployment_id, checkpoint


class BasetenClient:
    """REST calls against the Baseten management and Loops APIs."""

    def __init__(self, api_key: str, timeout: int = 60) -> None:
        """Create a client bound to one workspace key."""
        self.api_key = api_key
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {api_key}"})

    def _request(
        self,
        method: str,
        url: str,
        **kwargs: Any,  # noqa: ANN401
    ) -> dict[str, Any]:
        if url.startswith("/"):
            url = f"{API}{url}"
        try:
            response = self._session.request(
                method, url, timeout=self.timeout, **kwargs
            )
        except requests.RequestException as e:
            raise BasetenError(f"Baseten {method} {url} failed: {e}") from e
        if response.status_code >= _HTTP_ERROR:
            msg = (
                f"Baseten {method} {url} -> {response.status_code}: "
                f"{response.text[:400]}"
            )
            raise BasetenError(msg, status=response.status_code)
        if not response.content:
            return {}
        return json_body(response, BasetenError, f"Baseten {method} {url}")

    def whoami(self) -> str:
        """Return a label for the workspace by probing a cheap endpoint."""
        data = self._request("GET", "/instance_types")
        return f"{len(data.get('instance_types') or [])} instance types"

    # -- instance types -----------------------------------------------------

    def list_instance_types(self) -> list[dict[str, Any]]:
        """Return the workspace's instance types."""
        data = self._request("GET", "/instance_types")
        types: list[dict[str, Any]] = data.get("instance_types") or []
        return types

    def pick_instance_type(self, prefer: str = "H100") -> str:
        """Return the smallest single-GPU instance id, preferring ``prefer``.

        The match is exact on ``gpu_type`` so an ``H100`` preference does
        not land on a 40 GiB ``H100-40GB`` MIG slice.
        """
        gpus = [
            t
            for t in self.list_instance_types()
            if int(t.get("gpu_count") or 0) == 1
        ]
        if not gpus:
            raise BasetenError("no single-GPU instance type available")
        preferred = [
            t for t in gpus if str(t.get("gpu_type")).lower() == prefer.lower()
        ]
        pool = preferred or gpus
        pool.sort(key=lambda t: int(t.get("gpu_memory_limit_mib") or 0))
        return str(pool[0]["id"])

    # -- loops ----------------------------------------------------------------

    def serverless_models(self) -> frozenset[str] | None:
        """Models this workspace can train on serverless Loops right now.

        Returns ``None`` when the capabilities response does not carry the
        per-model ``serverless`` flag, so callers can fall back to the
        built-in catalog.
        """
        data = self._request("GET", "/loops/capabilities")
        models = data.get("supported_models")
        if not isinstance(models, list) or not any(
            "serverless" in m for m in models
        ):
            return None
        return frozenset(
            str(m["model_name"])
            for m in models
            if m.get("serverless") and m.get("enabled", True)
        )

    def find_checkpoint(self, checkpoint_path: str) -> dict[str, Any]:
        """Resolve a ``bt://loops:<run>/sampler_weights/<name>`` URI."""
        data = self._request(
            "GET",
            "/loops/checkpoints",
            params={"checkpoint_path": checkpoint_path},
        )
        checkpoints = data.get("checkpoints") or []
        if not checkpoints:
            raise BasetenError(f"no checkpoint at {checkpoint_path}")
        first: dict[str, Any] = checkpoints[0]
        return first

    def deactivate_run(self, run_id: str) -> None:
        """Tear down a Loops run's trainer and sampler so they stop billing."""
        self._request("POST", f"/loops/runs/{run_id}/deactivate", json={})

    def list_runs(self) -> list[dict[str, Any]]:
        """Return every Loops run in the workspace."""
        data = self._request("GET", "/loops/runs")
        return list(data.get("runs") or [])

    def deactivate_session_runs(self, session_id: str) -> list[str]:
        """Deactivate every ACTIVE run of a trainer session; return their ids.

        The SDK can fail provisioning (timeout, 5xx) after the run already
        exists server side, without handing back a run id. This is the only
        way to stop that run from billing.
        """
        stale = [
            str(r["id"])
            for r in self.list_runs()
            if r.get("session_id") == session_id
            and (r.get("status") or {}).get("name") == "ACTIVE"
        ]
        for run_id in stale:
            self.deactivate_run(run_id)
        return stale

    def deploy_checkpoint(
        self,
        checkpoint_id: str,
        *,
        model_name: str,
        instance_type_id: str,
        hf_secret_name: str,
    ) -> dict[str, Any]:
        """Serve a sampler checkpoint on vLLM; returns model and deployment ids."""
        return self._request(
            "POST",
            "/loops/checkpoints/deploy",
            json={
                "checkpoint_ids": [checkpoint_id],
                "model_name": model_name,
                "instance_type_id": instance_type_id,
                "hf_secret_name": hf_secret_name,
            },
        )

    # -- deployments ----------------------------------------------------------

    def get_deployment(
        self, model_id: str, deployment_id: str
    ) -> dict[str, Any]:
        """Return a model deployment resource."""
        return self._request(
            "GET", f"/models/{model_id}/deployments/{deployment_id}"
        )

    def wait_deployment(
        self,
        model_id: str,
        deployment_id: str,
        poll_s: int = 20,
        timeout_s: int = 2400,
    ) -> dict[str, Any]:
        """Poll until the deployment is ACTIVE or fails.

        Connection blips and 5xx responses are retried up to
        :data:`POLL_RETRIES` times in a row so one bad poll does not tear
        down a deployment that is still coming up.
        """
        started = time.time()
        failures = 0
        while True:
            try:
                dep = self.get_deployment(model_id, deployment_id)
            except BasetenError as e:
                failures += 1
                if not e.transient or failures > POLL_RETRIES:
                    raise
                time.sleep(poll_s)
                continue
            failures = 0
            status = str(dep.get("status") or "")
            if status in READY_STATES:
                return dep
            if status in FAILED_STATES:
                raise BasetenError(f"deployment {deployment_id} is {status}")
            if time.time() - started > timeout_s:
                raise BasetenError(f"deployment {deployment_id} timed out")
            time.sleep(poll_s)

    def delete_deployment(self, model_id: str, deployment_id: str) -> None:
        """Delete one deployment; the model record and checkpoints are kept."""
        self._request(
            "DELETE", f"/models/{model_id}/deployments/{deployment_id}"
        )

    # -- inference --------------------------------------------------------------

    def chat(
        self,
        served_model: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        """One OpenAI-style completion; the checkpoint name is the model."""
        model_id, deployment_id, checkpoint = parse_served_model(served_model)
        url = (
            f"https://model-{model_id}.api.baseten.co/deployment/"
            f"{deployment_id}/sync/v1/chat/completions"
        )
        data = self._request(
            "POST",
            url,
            json={
                "model": checkpoint,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
        )
        return completion_text(data, BasetenError, "Baseten chat")


def _read_rows(path: Path) -> list[list[dict[str, Any]]]:
    with path.open() as fh:
        return [json.loads(line)["messages"] for line in fh if line.strip()]


def encode_sft_example(
    tokenizer: Any,  # noqa: ANN401
    messages: list[dict[str, Any]],
    max_seq_len: int,
) -> tuple[list[int], list[int]] | None:
    """Tokenize a chat and return ``(input_ids, shifted_targets)``.

    The prompt is every message but the last; its positions are masked with
    ``IGNORE_INDEX`` so the loss only covers the assistant reply. The split
    is found on the rendered text, not on token ids, because templates such
    as Qwen3.5's merge the newline after the generation prompt with the first
    reply token. Labels are shifted here because the Loops trainer does not
    shift them.
    """
    prompt_text = tokenizer.apply_chat_template(
        messages[:-1], tokenize=False, add_generation_prompt=True
    )
    full_text = tokenizer.apply_chat_template(
        messages, tokenize=False, add_generation_prompt=False
    )
    if not full_text.startswith(prompt_text):
        raise BasetenError(
            "chat template renders the prompt differently with and without "
            "a generation prompt; cannot place the loss mask for this base model"
        )
    full_ids, n_prompt = _split_prompt(tokenizer, full_text, len(prompt_text))
    full_ids = full_ids[:max_seq_len]
    if len(full_ids) <= n_prompt:
        return None
    inputs = full_ids[:-1]
    targets = [IGNORE_INDEX] * (n_prompt - 1) + full_ids[n_prompt:]
    return inputs, targets[: len(inputs)]


def _split_prompt(
    tokenizer: Any,  # noqa: ANN401
    full_text: str,
    boundary: int,
) -> tuple[list[int], int]:
    """Return the full token ids and how many lie entirely in the prompt.

    Fast tokenizers give character offsets; a token that straddles the
    boundary counts as reply. Slow tokenizers fall back to tokenizing the
    prompt text on its own.
    """
    try:
        enc = tokenizer(
            full_text, add_special_tokens=False, return_offsets_mapping=True
        )
        offsets = enc["offset_mapping"]
    except (NotImplementedError, TypeError, KeyError):
        enc = tokenizer(full_text, add_special_tokens=False)
        prompt = tokenizer(full_text[:boundary], add_special_tokens=False)
        ids = [int(t) for t in enc["input_ids"]]
        return ids, len(prompt["input_ids"])
    ids = [int(t) for t in enc["input_ids"]]
    n_prompt = sum(1 for _, end in offsets if end <= boundary)
    return ids, n_prompt


def _datum(inputs: list[int], targets: list[int]) -> Any:  # noqa: ANN401
    return _loops.Datum(
        model_input=_loops.ModelInput.from_ints(inputs),
        loss_fn_inputs={
            "target_tokens": _loops.TensorData(
                data=targets, dtype="int64", shape=[len(targets)]
            )
        },
    )


def run_sft(
    service_client: Any,  # noqa: ANN401
    *,
    sft_path: Path,
    eval_path: Path,
    base_model: str,
    output_model: str,
    lora_rank: int,
    epochs: int,
    max_seq_len: int,
    on_progress: Progress,
    deactivate: Callable[[str], None],
    deactivate_session: Callable[[str], list[str]] | None = None,
    record: Record | None = None,
    batch_size: int = BATCH_SIZE,
    learning_rate: float = LEARNING_RATE,
    scope: str | None = None,
) -> dict[str, Any]:
    """Drive a LoRA SFT on a Loops trainer and publish a sampler checkpoint.

    Returns the run id, the saved checkpoint path, the capacity the trainer
    ran on, and per-epoch losses. ``scope`` asks Loops for ``serverless`` or
    ``dedicated`` capacity; ``None`` lets Baseten choose. ``deactivate`` is
    called with the run id as soon as the trainer exists, whether or not
    training finishes, because a dedicated trainer bills per GPU-minute
    while it is up. ``record`` is given the run id before the first step so
    a process that dies mid-training still leaves a handle to deactivate. A
    failure inside ``deactivate`` is reported through
    ``on_progress`` and never masks the training outcome. When provisioning
    itself fails, ``deactivate_session`` is given the SDK session id so a
    run that was created server side but never returned can be shut down
    too, and :class:`LoopsProvisioningError` is raised so callers know no
    training step ran.
    """
    on_progress(
        f"Provisioning Loops trainer for {base_model}"
        + (f" on {scope} capacity" if scope else "")
    )
    scope_kwargs = {} if scope is None else {"scope": scope}
    try:
        trainer = service_client.create_lora_training_client(
            base_model=base_model,
            rank=lora_rank,
            max_seq_len=max_seq_len,
            **scope_kwargs,
        )
    except Exception as e:
        if deactivate_session is not None:
            try:
                stale = deactivate_session(str(service_client.session_id))
            except Exception as cleanup_err:
                on_progress(
                    f"could not clean up Loops session: {cleanup_err}. "
                    "Check the Baseten dashboard for an ACTIVE run."
                )
            else:
                for run_id in stale:
                    on_progress(f"Deactivated orphaned Loops run {run_id}")
        raise LoopsProvisioningError(
            f"Loops trainer provisioning failed: {e}"
        ) from e
    try:
        if record is not None:
            record(
                baseten_run=str(trainer.run_id),
                baseten_loops=_deployment_kind(trainer) or scope or "default",
                train_state=TRAIN_RUNNING,
            )
        result = _train_on(
            trainer,
            sft_path=sft_path,
            eval_path=eval_path,
            output_model=output_model,
            epochs=epochs,
            max_seq_len=max_seq_len,
            on_progress=on_progress,
            batch_size=batch_size,
            learning_rate=learning_rate,
        )
    except BasetenError:
        raise
    except Exception as e:
        raise BasetenError(f"Loops training failed: {e}") from e
    else:
        result["loops"] = _deployment_kind(trainer) or scope or "default"
        return result
    finally:
        on_progress("Deactivating Loops trainer")
        try:
            deactivate(str(trainer.run_id))
        except Exception as e:
            on_progress(
                f"could not deactivate Loops run {trainer.run_id}: {e}. "
                "It keeps billing until deactivated in the Baseten dashboard."
            )


def _deployment_kind(trainer: Any) -> str | None:  # noqa: ANN401
    # The SDK only records which capacity the run landed on in the trainer's
    # deployment object; there is no public accessor for it yet.
    deployment = getattr(trainer, "_deployment", None)
    kind = getattr(deployment, "kind", None)
    return str(kind) if kind in ("serverless", "dedicated") else None


def _train_on(
    trainer: Any,  # noqa: ANN401
    *,
    sft_path: Path,
    eval_path: Path,
    output_model: str,
    epochs: int,
    max_seq_len: int,
    on_progress: Progress,
    batch_size: int,
    learning_rate: float,
) -> dict[str, Any]:
    tokenizer = trainer.get_tokenizer()
    train_rows = _read_rows(sft_path)
    eval_rows = _read_rows(eval_path) if eval_path.exists() else []
    train_data = [
        d
        for d in (
            encode_sft_example(tokenizer, m, max_seq_len) for m in train_rows
        )
        if d is not None
    ]
    eval_data = [
        d
        for d in (
            encode_sft_example(tokenizer, m, max_seq_len) for m in eval_rows
        )
        if d is not None
    ]
    if not train_data:
        raise BasetenError("no trainable rows after tokenization")
    adam = _loops.AdamParams(learning_rate=learning_rate)
    history: list[dict[str, Any]] = []
    steps = 0
    for epoch in range(1, epochs + 1):
        losses: list[float] = []
        for start in range(0, len(train_data), batch_size):
            batch = [
                _datum(i, t) for i, t in train_data[start : start + batch_size]
            ]
            fb = trainer.forward_backward(data=batch).result(
                timeout=STEP_TIMEOUT_S
            )
            trainer.optim_step(adam).result(timeout=STEP_TIMEOUT_S)
            losses.append(float(fb.loss))
            steps += 1
            on_progress(
                f"epoch {epoch}/{epochs} step {steps} loss {losses[-1]:.4f}"
            )
        record: dict[str, Any] = {
            "epoch": epoch,
            "train_loss": sum(losses) / len(losses),
        }
        if eval_data:
            eval_losses = [
                float(
                    trainer.forward(
                        data=[
                            _datum(i, t)
                            for i, t in eval_data[s : s + batch_size]
                        ]
                    )
                    .result(timeout=STEP_TIMEOUT_S)
                    .loss
                )
                for s in range(0, len(eval_data), batch_size)
            ]
            record["eval_loss"] = sum(eval_losses) / len(eval_losses)
        history.append(record)
    on_progress("Saving sampler checkpoint")
    saved = trainer.save_weights_for_sampler(name=output_model).result(
        timeout=STEP_TIMEOUT_S
    )
    return {
        "run_id": trainer.run_id,
        "checkpoint_path": saved.path,
        "steps": steps,
        "train_rows": len(train_data),
        "eval_rows": len(eval_data),
        "history": history,
    }


class BasetenProvider:
    """Loops SFT plus a vLLM checkpoint deployment on Baseten."""

    name = "baseten"
    default_base_model = DEFAULT_BASE_MODEL

    def __init__(
        self,
        client: BasetenClient,
        *,
        hf_secret_name: str = DEFAULT_HF_SECRET,
        instance_type_id: str | None = None,
        loops_mode: str = "auto",
    ) -> None:
        """Wrap an authenticated REST client; the SDK is created on train.

        ``loops_mode`` is ``auto``, ``serverless`` or ``dedicated`` and
        decides which Loops capacity ``train`` asks for.
        """
        if loops_mode not in LOOPS_MODES:
            raise BasetenError(
                f"--loops must be one of {', '.join(LOOPS_MODES)}"
            )
        self.client = client
        self.hf_secret_name = hf_secret_name
        self.instance_type_id = instance_type_id
        self.loops_mode = loops_mode
        self.account = "workspace"

    def estimate_cost(
        self, tokens: int, epochs: int, *, base_model: str | None = None
    ) -> float:
        """Estimate for ``base_model`` on the capacity ``loops_mode`` picks."""
        return estimate_sft_cost(
            tokens,
            epochs,
            base_model=base_model or DEFAULT_BASE_MODEL,
            mode=self.loops_mode,
        )

    def cost_note(self, *, base_model: str | None = None) -> str:
        """How Baseten bills the chain for ``base_model`` under ``loops_mode``."""
        return cost_note(
            base_model=base_model or DEFAULT_BASE_MODEL, mode=self.loops_mode
        )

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
        """Run the SFT loop to completion; ``wait`` is implied on Baseten.

        ``record`` gets the Loops run id as soon as the trainer exists. The
        loop runs in this process, so an interrupted run cannot be rejoined;
        ``resume_train`` uses the recorded id to stop it billing.
        """
        if _loops is None:
            raise BasetenError(
                "baseten-loops is not installed. Install the extra with "
                "`uv pip install 'arize-ax-cli[baseten]'` (Python 3.12+)."
            )
        service_client = _loops.ServiceClient(api_key=self.client.api_key)
        live = (
            None
            if self.loops_mode == "dedicated"
            else self._serverless_models(on_progress)
        )
        scope = resolve_loops_mode(self.loops_mode, base_model, live)
        source = (
            "Baseten's capabilities for this workspace"
            if live is not None
            else "the built-in serverless catalog"
        )
        if self.loops_mode == "auto":
            on_progress(
                f"Loops capacity: {scope} ({base_model} "
                f"{'runs' if scope == 'serverless' else 'does not run'} "
                f"serverless per {source})"
            )
        elif (
            scope == "serverless"
            and live is not None
            and base_model not in live
        ):
            raise BasetenError(
                f"{base_model} is not serverless-enabled for this workspace. "
                "Use --loops dedicated, or a serverless model: "
                + (", ".join(sorted(live)) or "none enabled")
            )

        def _run(capacity: str) -> dict[str, Any]:
            return run_sft(
                service_client,
                sft_path=sft_path,
                eval_path=eval_path,
                base_model=base_model,
                output_model=output_model,
                lora_rank=lora_rank,
                epochs=epochs,
                max_seq_len=max_context,
                on_progress=on_progress,
                deactivate=self.client.deactivate_run,
                deactivate_session=self.client.deactivate_session_runs,
                record=record,
                scope=capacity,
            )

        try:
            result = _run(scope)
        except LoopsProvisioningError as e:
            if self.loops_mode != "auto" or scope != "serverless":
                raise
            on_progress(
                f"Serverless Loops did not admit the run ({e}); falling back "
                "to a dedicated trainer, billed per GPU-minute"
            )
            result = _run("dedicated")
        path = str(result["checkpoint_path"])
        try:
            checkpoint_id = self.client.find_checkpoint(path).get("id")
        except BasetenError as e:
            on_progress(
                f"training finished but the checkpoint lookup failed ({e}); "
                "deploy will resolve it from the bt:// path"
            )
            checkpoint_id = None
        return TrainResult(
            model=path,
            state=TRAIN_COMPLETED,
            ids={
                "baseten_run": result["run_id"],
                "baseten_loops": result["loops"],
                "baseten_checkpoint": checkpoint_id,
                "baseten_checkpoint_name": output_model,
                "baseten_history": result["history"],
            },
        )

    def resume_train(
        self, ids: dict[str, Any], *, on_progress: Progress
    ) -> TrainResult | None:
        """Deactivate a run an interrupted ``train`` left up; never rejoins.

        The SFT loop lives in the process that started it, so a recorded run
        with no checkpoint can only be shut down. Always returns ``None`` so
        the caller trains again.
        """
        run_id = str(ids.get("baseten_run") or "")
        if not run_id or ids.get("trained_model"):
            return None
        active = any(
            str(r.get("id")) == run_id
            and (r.get("status") or {}).get("name") == "ACTIVE"
            for r in self.client.list_runs()
        )
        if active:
            on_progress(f"Deactivating interrupted Loops run {run_id}")
            self.client.deactivate_run(run_id)
        return None

    def _serverless_models(
        self, on_progress: Progress
    ) -> frozenset[str] | None:
        try:
            return self.client.serverless_models()
        except BasetenError as e:
            on_progress(
                f"could not read Loops capabilities ({e}); deciding capacity "
                "from the built-in serverless catalog"
            )
            return None

    def deploy(
        self,
        model: str,
        *,
        deployment_id: str | None,
        ids: dict[str, Any],
        on_progress: Progress,
        record: Record,
    ) -> DeployResult:
        """Deploy ``model`` (a ``bt://`` checkpoint path) on one GPU.

        The checkpoint id cached in ``ids`` is used only when ``model`` is
        the one ``train`` recorded; any other path is resolved afresh.
        """
        cached = model == ids.get("trained_model")
        checkpoint_id = (
            ids.get("baseten_checkpoint") if cached else None
        ) or self.client.find_checkpoint(model).get("id")
        if not checkpoint_id:
            raise BasetenError(f"Baseten has no checkpoint id for {model}")
        checkpoint_name = (
            ids.get("baseten_checkpoint_name") if cached else None
        ) or model.rsplit("/", 1)[-1]
        instance = self.instance_type_id or self.client.pick_instance_type()
        on_progress(f"Deploying checkpoint on {instance}")
        created = self.client.deploy_checkpoint(
            str(checkpoint_id),
            model_name=deployment_id or f"post-train-{checkpoint_name}",
            instance_type_id=instance,
            hf_secret_name=self.hf_secret_name,
        )
        model_id = str(created.get("model_id") or "")
        dep_id = str(created.get("deployment_id") or "")
        if not model_id or not dep_id:
            raise BasetenError(
                "Baseten accepted the deploy but returned no model or "
                f"deployment id ({str(created)[:200]}); look for a new "
                "deployment in the Baseten dashboard and delete it"
            )
        served = f"{model_id}/{dep_id}#{checkpoint_name}"
        record(
            deployment_id=dep_id, served_model=served, baseten_model_id=model_id
        )
        return self._await_active(model_id, dep_id, served, on_progress, record)

    def resume_deploy(
        self, ids: dict[str, Any], *, on_progress: Progress, record: Record
    ) -> DeployResult:
        """Wait for the deployment the manifest recorded."""
        model_id = str(ids.get("baseten_model_id") or "")
        dep_id = str(ids.get("deployment_id") or "")
        served = str(ids.get("served_model") or "")
        if not model_id or not dep_id or not served:
            raise BasetenError("manifest has no deployment to wait for")
        return self._await_active(model_id, dep_id, served, on_progress, record)

    def _await_active(
        self,
        model_id: str,
        dep_id: str,
        served: str,
        on_progress: Progress,
        record: Record,
    ) -> DeployResult:
        on_progress("Waiting for ACTIVE")
        try:
            self.client.wait_deployment(model_id, dep_id)
        except BasetenError as e:
            try:
                self.client.delete_deployment(model_id, dep_id)
            except BasetenError as cleanup:
                if cleanup.status != _HTTP_NOT_FOUND:
                    raise BasetenError(
                        f"{e}. Deleting deployment {dep_id} also failed "
                        f"({cleanup}); it keeps billing until removed in the "
                        "Baseten dashboard"
                    ) from e
            record(deployment_id=None, served_model=None, baseten_model_id=None)
            raise BasetenError(f"{e}. Deleted deployment {dep_id}") from e
        return DeployResult(
            deployment_id=dep_id,
            served_model=served,
            ids={"baseten_model_id": model_id},
        )

    def undeploy(self, deployment_id: str, ids: dict[str, Any]) -> None:
        """Delete the manifest's deployment under its Baseten model.

        The model id comes from the manifest, so this refuses a
        ``deployment_id`` other than the one recorded alongside it.
        """
        model_id = ids.get("baseten_model_id")
        recorded = ids.get("deployment_id")
        if not model_id:
            raise BasetenError(
                "manifest has no baseten_model_id; delete the deployment in "
                "the Baseten dashboard"
            )
        if recorded and str(recorded) != deployment_id:
            raise BasetenError(
                f"deployment {deployment_id} is not the manifest's "
                f"({recorded}); delete it in the Baseten dashboard"
            )
        try:
            self.client.delete_deployment(str(model_id), deployment_id)
        except BasetenError as e:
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
        """One completion against the deployment's OpenAI-compatible route."""
        return self.client.chat(
            served_model,
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
