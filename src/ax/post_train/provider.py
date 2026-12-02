"""Shared contract the training providers (Fireworks, Baseten) implement."""

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

Progress = Callable[[str], None]
Record = Callable[..., None]

TRAIN_COMPLETED = "COMPLETED"
TRAIN_FAILED = "FAILED"
TRAIN_RUNNING = "RUNNING"


class ProviderError(RuntimeError):
    """A training-provider API call failed."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Record the message and the HTTP status when there was one."""
        super().__init__(message)
        self.status = status


class TrainingFailed(ProviderError):
    """The provider reports the training job itself ended badly.

    Distinct from a transport or timeout error so callers can tell a dead
    job (start over) from a poll that should simply be retried.
    """


def json_body(
    response: Any,  # noqa: ANN401
    error: type[ProviderError],
    what: str,
) -> dict[str, Any]:
    """Decode a JSON object response, raising ``error`` when it is not one.

    The error carries no status, so pollers treat it as transient.
    """
    try:
        body = response.json()
    except ValueError as e:
        raise error(
            f"{what} returned a non-JSON body: {response.text[:200]}"
        ) from e
    if not isinstance(body, dict):
        raise error(f"{what} returned an unexpected body: {str(body)[:200]}")
    return body


def completion_text(
    data: dict[str, Any], error: type[ProviderError], what: str
) -> tuple[str, dict[str, Any]]:
    """Pull ``(text, usage)`` out of an OpenAI-style chat completion."""
    try:
        text = data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise error(f"{what} returned no completion: {str(data)[:200]}") from e
    usage: dict[str, Any] = data.get("usage") or {}
    return text, usage


def resolve_key(env_name: str, configured: str | None, hint: str) -> str:
    """Return a provider key from the env or the profile, or raise.

    ``${VAR}`` references in the profile are already expanded by
    ``ConfigManager.load``; the environment variable wins over the profile.
    """
    key = os.environ.get(env_name) or configured
    if not key:
        raise ProviderError(
            f"No {hint} API key. Set {env_name} or add "
            f"[{hint.lower()}] api_key to the active profile."
        )
    return key


@dataclass
class TrainResult:
    """What ``train`` records after starting (or finishing) a fine-tune.

    ``state`` is :data:`TRAIN_COMPLETED` once the model is usable; any other
    value means the job is still running or ended badly.
    """

    model: str
    state: str
    ids: dict[str, Any] = field(default_factory=dict)

    @property
    def completed(self) -> bool:
        """Whether the model can be deployed."""
        return self.state == TRAIN_COMPLETED


@dataclass
class DeployResult:
    """What ``deploy`` records once the model is serving.

    Neither provider expires a deployment on its own; it bills until
    ``undeploy`` deletes it.
    """

    deployment_id: str
    served_model: str
    ids: dict[str, Any] = field(default_factory=dict)


class Provider(Protocol):
    """One fine-tuning backend. The commands only talk to this surface."""

    name: str
    default_base_model: str
    account: str

    def estimate_cost(
        self, tokens: int, epochs: int, *, base_model: str | None = None
    ) -> float:
        """Dollar estimate for a LoRA SFT over ``tokens`` x ``epochs``.

        ``base_model`` matters where billing depends on the model; it
        defaults to the provider's default base model.
        """

    def cost_note(self, *, base_model: str | None = None) -> str:
        """One line on how the provider bills so ``plan`` can show it."""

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
        """Fine-tune ``base_model`` on ``sft_path`` and return the model ref.

        ``record`` is called with provider ids as soon as a paid job exists,
        before any waiting, so an interrupted run can be resumed instead of
        started twice.
        """

    def resume_train(
        self, ids: dict[str, Any], *, on_progress: Progress
    ) -> TrainResult | None:
        """Pick up a job ``train`` recorded but did not see finish.

        Returns ``None`` when ``ids`` hold no job to resume. A provider that
        cannot rejoin a job stops it billing here and returns ``None``.
        """

    def deploy(
        self,
        model: str,
        *,
        deployment_id: str | None,
        ids: dict[str, Any],
        on_progress: Progress,
        record: Record,
    ) -> DeployResult:
        """Bring ``model`` online and block until it can serve.

        ``record`` is called with the deployment ids as soon as the provider
        has created it, before the readiness wait, so an interrupted deploy
        still leaves a handle for ``undeploy``.
        """

    def resume_deploy(
        self, ids: dict[str, Any], *, on_progress: Progress, record: Record
    ) -> DeployResult:
        """Wait for a deployment ``deploy`` recorded but did not see ready."""

    def undeploy(self, deployment_id: str, ids: dict[str, Any]) -> None:
        """Take a deployment down so it stops billing.

        A deployment the provider no longer has counts as taken down.
        """

    def chat(
        self,
        served_model: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
    ) -> tuple[str, dict[str, Any]]:
        """Run one chat completion; returns ``(text, usage)``."""
