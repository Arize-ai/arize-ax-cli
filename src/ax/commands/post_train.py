"""Post-training workflow: traces -> tasks -> dataset -> LoRA SFT -> eval.

Each step runs on its own and records its ids in ``post-train.json`` inside
the working directory, so steps can be mixed with the UI and resumed. Steps
that spend money (``train``, ``deploy``, model calls in ``eval``) stop before
spending unless ``--confirm`` is passed. Training and serving go through one
of two providers, Baseten (default) or Fireworks, selected with
``--provider`` and remembered in the manifest. Fireworks no longer accepts
new managed SFT jobs, so on Fireworks only resuming, deploying and
evaluating an existing job still works.
"""

import json
import random
import shlex
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any

import typer
from arize import ArizeClient
from arize.experiments.types import ExperimentTaskFieldNames
from arize.tasks.types import TaskEvaluatorInput, TaskType
from pydantic import BaseModel, ValidationError

from ax.config.manager import ConfigManager
from ax.config.schema import Config
from ax.core.client_factory import make_client
from ax.core.decorators import handle_errors
from ax.core.exceptions import APIError, ConfigError, UsageError
from ax.core.output import output_data
from ax.post_train import baseten, fireworks
from ax.post_train import tasks as task_builder
from ax.post_train.baseten import BasetenClient, BasetenProvider
from ax.post_train.export import export_traces
from ax.post_train.fireworks import FireworksClient, FireworksProvider
from ax.post_train.manifest import Manifest
from ax.post_train.provider import (
    TRAIN_COMPLETED,
    TRAIN_FAILED,
    Provider,
    ProviderError,
    TrainingFailed,
    TrainResult,
)
from ax.post_train.spans import load_span_dir
from ax.utils.console import info, setup_logging, spinner, success, warning
from ax.utils.file_io import parse_output_option

app = typer.Typer(
    name="post-train",
    help="Turn traces into a fine-tuned model and prove it with an experiment",
    no_args_is_help=True,
)

ACK_FILE = "post_train_data_rights_acknowledged"
GRADING_TIMEOUT_S = 3600
BUILT_FROM_TASKS = (
    "dataset_id",
    "dataset_name",
    "example_ids",
    "gold_queue_id",
    "trained_model",
    "train_state",
    "fireworks_job",
    "fireworks_output_model",
    "baseten_run",
    "baseten_loops",
    "baseten_checkpoint",
    "baseten_checkpoint_name",
    "baseten_history",
    "experiment_id",
    "grading_task_id",
    "grading_run_id",
)
DEFAULT_DIR = Path("post-train")
PROVIDERS = ("fireworks", "baseten")
DEFAULT_PROVIDER = "baseten"
ProviderOption = Annotated[
    str,
    typer.Option(
        "--provider",
        help="baseten | fireworks (defaults to the manifest, then baseten)",
    ),
]
LoopsOption = Annotated[
    str,
    typer.Option(
        "--loops",
        help=(
            "Baseten only: auto | serverless | dedicated. auto prefers "
            "serverless (billed per token) when the base model is in "
            "Baseten's serverless catalog, else a dedicated GPU"
        ),
    ),
]
MAX_QUEUE_SOURCES_PER_CALL = 2
MAX_QUEUE_WINDOW_DAYS = 7
MAX_SOURCE_PAD_HOURS = 18
RL_FOLLOWUP = (
    "RL is not part of this chain yet. The working path is the Fireworks "
    "Training API (GRPO recipe in fw-ai/cookbook, pip install "
    "'fireworks-ai[training]'), warm-started from the SFT adapter with a "
    "reward function on our side. It runs on dedicated 2x B200 trainers; set "
    "wait_for_trainer_before_deployment so a capacity queue costs nothing. "
    "See the alyx-posttrain repo for the worked example."
)


class StepResult(BaseModel):
    """Generic key/value result for table or JSON output."""

    step: str
    details: dict[str, Any]


class ShapeRow(BaseModel):
    """One deployment shape option."""

    name: str
    accelerator: str
    count: int
    precision: str


class ShapeList(BaseModel):
    """Deployment shapes for a model."""

    shapes: list[ShapeRow]


def _manifest(directory: Path) -> Manifest:
    return Manifest(directory)


def _provider_name(requested: str, manifest: Manifest) -> str:
    name = requested or str(manifest.get("provider") or DEFAULT_PROVIDER)
    if name not in PROVIDERS:
        raise UsageError(f"--provider must be one of {', '.join(PROVIDERS)}")
    return name


def _provider(name: str, config: Config, loops: str = "auto") -> Provider:
    try:
        if name == "baseten":
            key = baseten.resolve_api_key(config.baseten.api_key)
            return BasetenProvider(BasetenClient(key), loops_mode=loops)
        key = fireworks.resolve_api_key(config.fireworks.api_key)
        return FireworksProvider(FireworksClient(key))
    except ProviderError as e:
        raise ConfigError(str(e)) from e


def _loops_mode(loops: str, provider_name: str) -> str:
    if loops not in baseten.LOOPS_MODES:
        raise UsageError(
            f"--loops must be one of {', '.join(baseten.LOOPS_MODES)}"
        )
    if loops != "auto" and provider_name != "baseten":
        raise UsageError("--loops applies to --provider baseten only")
    return loops


def _provider_status(name: str, config: Config) -> str:
    try:
        provider = _provider(name, config)
    except ConfigError as e:
        return str(e)
    return f"ok (account {provider.account})"


def _estimate_cost(
    name: str,
    tokens: int,
    epochs: int,
    *,
    base_model: str = "",
    loops: str = "auto",
) -> float:
    if name == "baseten":
        return baseten.estimate_sft_cost(
            tokens,
            epochs,
            base_model=base_model or baseten.DEFAULT_BASE_MODEL,
            mode=loops,
        )
    return fireworks.estimate_sft_cost(tokens, epochs)


def _cost_note(name: str, *, base_model: str = "", loops: str = "auto") -> str:
    if name == "baseten":
        return baseten.cost_note(
            base_model=base_model or baseten.DEFAULT_BASE_MODEL, mode=loops
        )
    return fireworks.cost_note()


def _require_confirm(confirm: bool, what: str) -> None:
    if not confirm:
        raise UsageError(
            f"{what} costs money. Re-run with --confirm to proceed."
        )


def _require_epochs(epochs: int) -> None:
    if epochs < 1:
        raise UsageError("--epochs must be at least 1")


def _require_rebuildable(manifest: Manifest, step: str) -> None:
    """Refuse to rewrite data a live deployment or training job depends on."""
    if manifest.get("deployment_id"):
        raise UsageError(
            f"deployment {manifest.get('deployment_id')} is still recorded "
            f"here; run undeploy before {step}, or use a new --dir"
        )
    if manifest.get("train_state") not in (None, TRAIN_COMPLETED, TRAIN_FAILED):
        raise UsageError(
            "a training job is still recorded here; finish or stop it with "
            f"`ax post-train train --resume` before {step}, or use a new --dir"
        )


def _stale(manifest: Manifest, keys: tuple[str, ...]) -> dict[str, None]:
    return {k: None for k in keys if manifest.get(k) is not None}


def _require_ack() -> None:
    path = ConfigManager.CONFIG_DIR / ACK_FILE
    if not path.exists():
        raise UsageError(
            "Run 'ax post-train acknowledge-data-rights' once first: training "
            "ships trace data to a third-party trainer."
        )


def _emit(
    step: str, details: dict[str, Any], output: str, config_default: str
) -> None:
    fmt, path = parse_output_option(output or config_default)
    output_data(
        StepResult(step=step, details=details),
        format_type=fmt,
        output_file=path,
    )


def _progress() -> Callable[[str], None]:
    return info


def _require_id(value: str | None, what: str) -> str:
    if not value:
        raise APIError(f"Arize returned a {what} without an id")
    return value


@app.command("acknowledge-data-rights")
@handle_errors
def acknowledge_data_rights() -> None:
    """Record that you may send this project's traces to a training provider."""
    ConfigManager.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (ConfigManager.CONFIG_DIR / ACK_FILE).write_text(
        datetime.now(timezone.utc).isoformat() + "\n"
    )
    success("Acknowledged. Training steps are now allowed on this machine.")


@app.command("doctor")
@handle_errors
def doctor(
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Check Arize auth, the provider keys, and the data-rights acknowledgment."""
    setup_logging(verbose)
    client, config = make_client()
    details: dict[str, Any] = {"profile": config.profile.name}
    try:
        spaces = client.spaces.list()
        details["arize"] = f"ok ({len(getattr(spaces, 'spaces', []))} spaces)"
    except Exception as e:
        details["arize"] = f"failed: {e}"
    for name in PROVIDERS:
        details[name] = _provider_status(name, config)
    details["baseten_sdk"] = (
        "installed" if baseten.sdk_available() else "missing"
    )
    details["baseten_serverless_models"] = ", ".join(
        sorted(baseten.SERVERLESS_MODELS)
    )
    ack = ConfigManager.CONFIG_DIR / ACK_FILE
    details["data_rights"] = "acknowledged" if ack.exists() else "missing"
    _emit("doctor", details, output, config.output.format)


@app.command("export")
@handle_errors
def export(
    project: Annotated[str, typer.Argument(help="Project name")],
    space: Annotated[str, typer.Option("--space", "-s", help="Space ID")],
    filter_expr: Annotated[
        str,
        typer.Option("--filter", help="Span filter selecting the traces"),
    ],
    days: Annotated[int, typer.Option("--days")] = 30,
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Export every span of the traces matching --filter (chunked Flight)."""
    setup_logging(verbose)
    client, config = make_client()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    spans_dir = directory / "spans"
    _require_rebuildable(_manifest(directory), "export")
    try:
        summary = export_traces(
            client,
            space=space,
            project=project,
            start_time=start,
            end_time=end,
            where=filter_expr,
            output_dir=spans_dir,
            on_progress=_progress(),
        )
    except Exception as e:
        raise APIError(f"Export failed: {e}") from e
    if not summary["traces"]:
        raise UsageError(
            f"no traces matched --filter in the last {days} days; nothing "
            "exported"
        )
    manifest = _manifest(directory)
    manifest.update(
        project=project,
        space=space,
        filter=filter_expr,
        window=[start.isoformat(), end.isoformat()],
        spans_dir=str(spans_dir),
        export=summary,
        **_stale(manifest, ("build", "run_inputs", *BUILT_FROM_TASKS)),
    )
    _emit("export", summary, output, config.output.format)


@app.command("build")
@handle_errors
def build(
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    llm_span_filter: Annotated[
        str,
        typer.Option(
            "--llm-span-filter",
            help="'key = value' on a flat span attribute, e.g. name = 'x'",
        ),
    ] = "",
    target: Annotated[
        str,
        typer.Option("--target", help="tool-call | assistant | any"),
    ] = "tool-call",
    holdout: Annotated[
        float,
        typer.Option(
            "--holdout", help="Share of sessions held out for eval, in (0, 1)"
        ),
    ] = 0.15,
    seed: Annotated[int, typer.Option("--seed")] = 7,
    epochs: Annotated[int, typer.Option("--epochs")] = 1,
    provider: ProviderOption = "",
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Build one task per LLM span and write SFT train/eval files.

    Targets are the outputs recorded in production, taken as they are. Pick
    the traces worth imitating with the export filter (an eval label, a
    feedback score) or narrow the spans here with --llm-span-filter.
    """
    setup_logging(verbose)
    if target not in ("tool-call", "assistant", "any"):
        raise UsageError("--target must be tool-call, assistant or any")
    if not 0 < holdout < 1:
        raise UsageError("--holdout must be between 0 and 1 (exclusive)")
    _, config = make_client()
    manifest = _manifest(directory)
    _require_rebuildable(manifest, "build")
    spans_dir = Path(manifest.get("spans_dir") or directory / "spans")
    spans = load_span_dir(spans_dir)
    if not spans:
        raise UsageError(f"no spans under {spans_dir}; run export first")
    tasks = task_builder.build_tasks(
        spans, llm_span_filter=llm_span_filter or None, target=target
    )
    if not tasks:
        raise UsageError("no LLM spans matched; loosen --llm-span-filter")
    task_builder.split_by_session(tasks, holdout, seed)
    summary = task_builder.write_outputs(tasks, directory, epochs=epochs)
    name = _provider_name(provider, manifest)
    summary["provider"] = name
    summary["approx_sft_cost_usd"] = round(
        _estimate_cost(name, summary["approx_train_tokens"], epochs), 2
    )
    summary["billing"] = _cost_note(name)
    manifest.update(
        build=summary,
        tasks_dir=str(directory),
        provider=name,
        **_stale(manifest, BUILT_FROM_TASKS),
    )
    _emit("build", summary, output, config.output.format)


@app.command("plan")
@handle_errors
def plan(
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    epochs: Annotated[int, typer.Option("--epochs")] = 1,
    provider: ProviderOption = "",
    base_model: Annotated[
        str,
        typer.Option(
            "--base-model",
            help="Defaults to Qwen3.5-9B on the chosen provider",
        ),
    ] = "",
    loops: LoopsOption = "auto",
    output: Annotated[str, typer.Option("--output", "-o")] = "",
) -> None:
    """Preview what train would do: rows, tokens, dollars. No network."""
    manifest = _manifest(directory)
    build_summary = manifest.get("build")
    if not build_summary:
        raise UsageError("nothing built yet; run build first")
    name = _provider_name(provider, manifest)
    loops = _loops_mode(loops, name)
    _require_epochs(epochs)
    tokens = int(build_summary["approx_train_tokens"])
    details: dict[str, Any] = {
        "provider": name,
        "train_rows": build_summary["train_rows"],
        "holdout_rows": build_summary["holdout_rows"],
        "epochs": epochs,
        "approx_train_tokens": tokens,
        "approx_sft_cost_usd": round(
            _estimate_cost(
                name, tokens, epochs, base_model=base_model, loops=loops
            ),
            2,
        ),
        "billing": _cost_note(name, base_model=base_model, loops=loops),
        "next": _train_command(
            name,
            directory=directory,
            epochs=epochs,
            base_model=base_model,
            loops=loops,
        ),
    }
    if name == "baseten":
        details["loops"] = baseten.resolve_loops_mode(
            loops, base_model or baseten.DEFAULT_BASE_MODEL
        )
    fmt, path = parse_output_option(output or "table")
    output_data(
        StepResult(step="plan", details=details),
        format_type=fmt,
        output_file=path,
    )


def _train_command(
    name: str, *, directory: Path, epochs: int, base_model: str, loops: str
) -> str:
    """The exact train invocation ``plan`` priced, ready to paste."""
    parts = ["ax", "post-train", "train", "--provider", name]
    if directory != DEFAULT_DIR:
        parts += ["--dir", str(directory)]
    if epochs != 1:
        parts += ["--epochs", str(epochs)]
    if base_model:
        parts += ["--base-model", base_model]
    if loops != "auto":
        parts += ["--loops", loops]
    parts.append("--confirm")
    return shlex.join(parts)


def _window_sources(tasks: list[dict[str, Any]], project_id: str) -> list[Any]:
    """Group root spans into record sources whose padded window fits 7 days."""
    ordered = sorted(
        (t for t in tasks if t.get("start_time")),
        key=lambda t: str(t["start_time"]),
    )
    pad = timedelta(hours=MAX_SOURCE_PAD_HOURS)
    budget = timedelta(days=MAX_QUEUE_WINDOW_DAYS) - 2 * pad
    windows: list[list[dict[str, Any]]] = []
    for task in ordered:
        ts = _parse_time(task["start_time"])
        if windows:
            first = _parse_time(windows[-1][0]["start_time"])
            if ts - first <= budget:
                windows[-1].append(task)
                continue
        windows.append([task])
    return [
        {
            "record_type": "SPAN",
            "project_id": project_id,
            "start_time": (_parse_time(w[0]["start_time"]) - pad).isoformat(),
            "end_time": (_parse_time(w[-1]["start_time"]) + pad).isoformat(),
            "span_ids": [t["task_id"] for t in w],
        }
        for w in windows
    ]


def _parse_time(value: Any) -> datetime:  # noqa: ANN401
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


@app.command("dataset")
@handle_errors
def dataset(
    name: Annotated[str, typer.Option("--name", "-n")],
    space: Annotated[str, typer.Option("--space", "-s")],
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    gold_queue: Annotated[bool, typer.Option("--gold-queue")] = False,
    annotator_email: Annotated[
        list[str] | None, typer.Option("--annotator-email")
    ] = None,
    config_id: Annotated[str, typer.Option("--config-id")] = "",
    project_id: Annotated[
        str, typer.Option("--project-id", help="Project ID for queue spans")
    ] = "",
    sample: Annotated[int, typer.Option("--sample")] = 100,
    seed: Annotated[int, typer.Option("--seed")] = 11,
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Create the holdout dataset in Arize and optionally a gold label queue."""
    setup_logging(verbose)
    client, config = make_client()
    manifest = _manifest(directory)
    tasks = task_builder.read_tasks(directory)
    holdout = [t for t in tasks if t.get("split") == "holdout"]
    if not holdout:
        raise UsageError("no holdout tasks; run build first")
    if gold_queue and not (annotator_email and config_id and project_id):
        raise UsageError(
            "--gold-queue needs --annotator-email, --config-id, --project-id"
        )
    examples = [
        {
            "task_id": t["task_id"],
            "session_id": t.get("session_id") or "",
            "messages": json.dumps(t["messages"]),
            "recorded_target": t["target"],
            "target_kind": t["target_kind"],
            "recorded_model": t.get("model_name") or "",
        }
        for t in holdout
    ]
    details: dict[str, Any] = {}
    try:
        with spinner("Creating dataset"):
            ds = client.datasets.create(
                name=name, space=space, examples=examples
            )
        dataset_id = _require_id(ds.id, "dataset")
        details["dataset_id"] = dataset_id
        details["examples"] = len(examples)
        page = client.datasets.list_examples(dataset=dataset_id, all=True)
        id_map = {
            (getattr(ex, "additional_properties", None) or {}).get(
                "task_id"
            ): ex.id
            for ex in page.examples or []
        }
        id_map.pop(None, None)
        manifest.update(
            dataset_id=dataset_id, dataset_name=name, example_ids=id_map
        )
    except Exception as e:
        raise APIError(f"Dataset creation failed: {e}") from e

    if gold_queue:
        rng = random.Random(seed)  # noqa: S311 - sampling, not security
        by_session: dict[str, dict[str, Any]] = {}
        for t in holdout:
            by_session.setdefault(str(t.get("session_id")), t)
        pool = list(by_session.values())
        rng.shuffle(pool)
        picked = pool[:sample]
        sources = _window_sources(picked, project_id)
        try:
            with spinner("Creating gold queue"):
                queue = client.annotation_queues.create(
                    name=f"{name} gold",
                    space=space,
                    annotation_config_ids=[config_id],
                    annotator_emails=list(annotator_email or []),
                    record_sources=sources[:MAX_QUEUE_SOURCES_PER_CALL],
                )
                for i in range(
                    MAX_QUEUE_SOURCES_PER_CALL,
                    len(sources),
                    MAX_QUEUE_SOURCES_PER_CALL,
                ):
                    client.annotation_queues.add_records(
                        annotation_queue=_require_id(queue.id, "queue"),
                        record_sources=sources[
                            i : i + MAX_QUEUE_SOURCES_PER_CALL
                        ],
                    )
        except Exception as e:
            raise APIError(f"Gold queue creation failed: {e}") from e
        details["gold_queue_id"] = queue.id
        details["gold_records"] = len(picked)
        manifest.update(gold_queue_id=queue.id)
    _emit("dataset", details, output, config.output.format)


@app.command("train")
@handle_errors
def train(
    base_model: Annotated[
        str,
        typer.Option(
            "--base-model",
            help="Defaults to Qwen3.5-9B on the chosen provider",
        ),
    ] = "",
    output_model: Annotated[str, typer.Option("--output-model")] = "",
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    provider: ProviderOption = "",
    lora_rank: Annotated[int, typer.Option("--lora-rank")] = 16,
    epochs: Annotated[int, typer.Option("--epochs")] = 1,
    max_context: Annotated[int, typer.Option("--max-context")] = 32768,
    loops: LoopsOption = "auto",
    wait: Annotated[
        bool,
        typer.Option("--wait", help="Block until done (always on for Baseten)"),
    ] = False,
    resume: Annotated[
        bool,
        typer.Option(
            "--resume",
            help="Wait for the job a previous train started instead of "
            "creating a new one",
        ),
    ] = False,
    rl: Annotated[bool, typer.Option("--rl")] = False,
    confirm: Annotated[bool, typer.Option("--confirm")] = False,
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Start a LoRA fine-tune on the provider from the built SFT files."""
    setup_logging(verbose)
    if rl:
        warning(RL_FOLLOWUP)
        raise typer.Exit(code=0)
    _, config = make_client()
    manifest = _manifest(directory)
    build_summary = manifest.get("build") or {}
    if not build_summary:
        raise UsageError("nothing built yet; run build first")
    name = _provider_name(provider, manifest)
    loops = _loops_mode(loops, name)
    recorded = manifest.get("provider")
    state = manifest.get("train_state")
    unfinished_state = state not in (None, TRAIN_COMPLETED, TRAIN_FAILED)
    if resume:
        result = _resume_train(
            manifest, lambda: _provider(name, config, loops), name
        )
        if result is None and unfinished_state:
            info(
                "the interrupted training run is stopped; run "
                "`ax post-train train` to start again"
            )
            return
        if result is None:
            raise UsageError("no unfinished training job in the manifest")
        _emit(
            "train", _train_details(name, result), output, config.output.format
        )
        return
    if name == "fireworks":
        raise UsageError(fireworks.MANAGED_SFT_RETIRED)
    pending = unfinished_state or (
        state is None
        and manifest.get("fireworks_job")
        and not manifest.get("trained_model")
    )
    if pending and recorded and recorded != name:
        raise UsageError(
            f"a {recorded} training job is still recorded here; finish it "
            f"with `ax post-train train --resume --provider {recorded}` or "
            "use a new --dir"
        )
    _require_epochs(epochs)
    tokens = int(build_summary["approx_train_tokens"])
    estimate = _estimate_cost(
        name, tokens, epochs, base_model=base_model, loops=loops
    )
    info(
        f"{build_summary['train_rows']} rows, ~{tokens / 1e6:.1f}M tokens, "
        f"~${estimate:.2f} for {epochs} epoch(s) on {name}"
    )
    _require_confirm(confirm, f"{name.capitalize()} fine-tuning")
    _require_ack()
    backend = _provider(name, config, loops)
    unfinished = _resume_train(manifest, lambda: backend, name)
    if unfinished is not None:
        _emit(
            "train",
            _train_details(name, unfinished),
            output,
            config.output.format,
        )
        return
    base_model = base_model or backend.default_base_model
    stem = output_model or f"post-train-{int(time.time())}"
    manifest.update(
        provider=name,
        base_model=base_model,
        trained_model=None,
        train_state=None,
        fireworks_job=None,
        fireworks_output_model=None,
        baseten_run=None,
        baseten_checkpoint=None,
        baseten_checkpoint_name=None,
    )
    try:
        result = backend.train(
            directory / "sft.jsonl",
            directory / "sft_eval.jsonl",
            base_model=base_model,
            output_model=stem,
            lora_rank=lora_rank,
            epochs=epochs,
            max_context=max_context,
            wait=wait,
            on_progress=_progress(),
            record=manifest.update,
        )
    except ProviderError as e:
        raise APIError(str(e)) from e
    _record_train(manifest, result)
    if not result.completed:
        info(
            f"job is {result.state}; `ax post-train train --resume` or `run` "
            "waits for it before deploying"
        )
    _emit("train", _train_details(name, result), output, config.output.format)


def _record_train(manifest: Manifest, result: TrainResult) -> None:
    manifest.update(
        trained_model=result.model, train_state=result.state, **result.ids
    )


def _train_details(name: str, result: TrainResult) -> dict[str, Any]:
    return {
        "provider": name,
        "state": result.state,
        "model": result.model,
        **{k: v for k, v in result.ids.items() if not isinstance(v, list)},
    }


def _resume_train(
    manifest: Manifest, make_backend: Callable[[], Provider], name: str
) -> TrainResult | None:
    """Finish a recorded but incomplete training job, if there is one."""
    state = manifest.get("train_state")
    if state == TRAIN_FAILED:
        return None
    if manifest.get("trained_model") and state in (None, TRAIN_COMPLETED):
        return None
    try:
        result = make_backend().resume_train(
            manifest.data, on_progress=_progress()
        )
    except TrainingFailed as e:
        manifest.update(train_state=TRAIN_FAILED)
        raise APIError(
            f"{e}. Run `ax post-train train` again to start a new job."
        ) from e
    except ProviderError as e:
        raise APIError(
            f"{e}. The job is still recorded; re-run to try again."
        ) from e
    if result is None:
        if state:
            manifest.update(train_state=None)
        return None
    _record_train(manifest, result)
    if not result.completed:
        raise APIError(f"{name} training job ended {result.state}")
    return result


@app.command("deploy")
@handle_errors
def deploy(
    model: Annotated[
        str,
        typer.Argument(
            help="Fireworks model resource or Baseten checkpoint bt:// path"
        ),
    ] = "",
    deployment_id: Annotated[str, typer.Option("--id")] = "",
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    provider: ProviderOption = "",
    confirm: Annotated[bool, typer.Option("--confirm")] = False,
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Bring the fine-tuned model online on one GPU; it bills until undeploy."""
    setup_logging(verbose)
    _, config = make_client()
    manifest = _manifest(directory)
    name = _provider_name(provider, manifest)
    model = model or str(manifest.get("trained_model") or "")
    if not model:
        raise UsageError("pass a model or run train first")
    recorded = manifest.get("deployment_id")
    if recorded and manifest.get("deployment_ready") is not False:
        raise UsageError(
            f"deployment {recorded} is still recorded here; run undeploy first"
        )
    if recorded and (
        manifest.get("deployed_model") != model
        or (deployment_id and deployment_id != recorded)
    ):
        raise UsageError(
            f"deployment {recorded} of {manifest.get('deployed_model')} is "
            "still recorded here and was never seen ready; run undeploy first"
        )
    _require_confirm(confirm, "A dedicated deployment")
    backend = _provider(name, config)
    try:
        if recorded:
            info(f"deployment {recorded} was not seen ready; waiting for it")
            result = backend.resume_deploy(
                manifest.data,
                on_progress=_progress(),
                record=manifest.update,
            )
        else:
            manifest.update(
                provider=name, deployment_ready=False, deployed_model=model
            )
            result = backend.deploy(
                model,
                deployment_id=deployment_id or None,
                ids=manifest.data,
                on_progress=_progress(),
                record=manifest.update,
            )
    except ProviderError as e:
        hint = (
            ". The deployment is still recorded; run `ax post-train "
            "undeploy`, then deploy again"
            if manifest.get("deployment_id")
            else ""
        )
        raise APIError(f"{e}{hint}") from e
    manifest.update(
        deployment_id=result.deployment_id,
        served_model=result.served_model,
        deployment_ready=True,
        **result.ids,
    )
    _emit(
        "deploy",
        {
            "provider": name,
            "deployment": result.deployment_id,
            "model": result.served_model,
        },
        output,
        config.output.format,
    )


@app.command("undeploy")
@handle_errors
def undeploy(
    deployment_id: Annotated[str, typer.Argument()] = "",
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    provider: ProviderOption = "",
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Delete a deployment so it stops billing."""
    setup_logging(verbose)
    _, config = make_client()
    manifest = _manifest(directory)
    name = _provider_name(provider, manifest)
    deployment_id = deployment_id or str(manifest.get("deployment_id") or "")
    if not deployment_id:
        raise UsageError("pass a deployment id or run deploy first")
    backend = _provider(name, config)
    try:
        backend.undeploy(deployment_id, manifest.data)
    except ProviderError as e:
        raise APIError(str(e)) from e
    if str(manifest.get("deployment_id") or "") == deployment_id:
        manifest.update(
            deployment_id=None,
            served_model=None,
            deployment_ready=None,
            deployed_model=None,
            baseten_model_id=None,
            fireworks_deployment=None,
        )
    _emit(
        "undeploy",
        {"provider": name, "deployment": deployment_id, "state": "deleted"},
        output,
        config.output.format,
    )


@app.command("shapes")
@handle_errors
def shapes(
    model: Annotated[str, typer.Argument(help="Model resource name")],
    output: Annotated[str, typer.Option("--output", "-o")] = "",
) -> None:
    """List validated Fireworks deployment shapes for a model, cheapest first."""
    _, config = make_client()
    try:
        key = fireworks.resolve_api_key(config.fireworks.api_key)
    except ProviderError as e:
        raise ConfigError(str(e)) from e
    try:
        matches = FireworksClient(key).match_shapes(model)
    except ProviderError as e:
        raise APIError(str(e)) from e
    rows = [
        ShapeRow(
            name=str(m.get("name")),
            accelerator=str((m.get("snapshot") or {}).get("acceleratorType")),
            count=int((m.get("snapshot") or {}).get("acceleratorCount") or 0),
            precision=str((m.get("snapshot") or {}).get("precision")),
        )
        for m in matches
    ]
    fmt, path = parse_output_option(output or config.output.format)
    output_data(ShapeList(shapes=rows), format_type=fmt, output_file=path)


def _run_model_on_holdout(
    backend: Provider,
    served_model: str,
    tasks: list[dict[str, Any]],
    example_ids: dict[str, str],
    max_tokens: int,
) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for task in tasks:
        example_id = example_ids.get(task["task_id"])
        if not example_id:
            continue
        started = time.time()
        text, usage = backend.chat(
            served_model, task["messages"], max_tokens=max_tokens
        )
        runs.append(
            {
                "example_id": example_id,
                "task_id": task["task_id"],
                "output": text or "<empty>",
                "model": served_model,
                "latency_ms": round((time.time() - started) * 1000),
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
            }
        )
    return runs


@app.command("eval")
@handle_errors
def evaluate(
    name: Annotated[str, typer.Option("--name", "-n")],
    evaluator: Annotated[
        str,
        typer.Option(
            "--evaluator",
            help="Evaluator ID to grade with. Only the model output is "
            "mapped into its template, so use an evaluator that judges the "
            "output alone",
        ),
    ],
    model: Annotated[
        str, typer.Option("--model", help="Served model, e.g. model#deployment")
    ] = "",
    dataset_id: Annotated[str, typer.Option("--dataset")] = "",
    space: Annotated[str, typer.Option("--space", "-s")] = "",
    output_column: Annotated[
        str,
        typer.Option(
            "--output-column",
            help="Evaluator template variable that receives the model output",
        ),
    ] = "output",
    max_tokens: Annotated[int, typer.Option("--max-tokens")] = 512,
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    provider: ProviderOption = "",
    confirm: Annotated[bool, typer.Option("--confirm")] = False,
    output: Annotated[str, typer.Option("--output", "-o")] = "",
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Run the model on the holdout, log an experiment, grade it in Arize.

    Grading maps only the model output into the evaluator template; the
    request, reference answer, or other context are not supplied.
    """
    setup_logging(verbose)
    client, config = make_client()
    manifest = _manifest(directory)
    provider_name = _provider_name(provider, manifest)
    model = model or str(manifest.get("served_model") or "")
    dataset_id = dataset_id or str(manifest.get("dataset_id") or "")
    space = space or str(manifest.get("space") or "")
    example_ids: dict[str, str] = manifest.get("example_ids") or {}
    if not model or not dataset_id or not example_ids:
        raise UsageError("eval needs a served model and a dataset; run deploy")
    if (
        model == manifest.get("served_model")
        and manifest.get("deployment_ready") is False
    ):
        raise UsageError(
            f"deployment {manifest.get('deployment_id')} was never seen "
            "ready; run `ax post-train deploy` to wait for it"
        )
    holdout = [
        t
        for t in task_builder.read_tasks(directory)
        if t.get("split") == "holdout" and example_ids.get(t["task_id"])
    ]
    if not holdout:
        raise UsageError(
            "no holdout task is in the dataset; run build and dataset again"
        )
    evaluator_input = _evaluator_input(evaluator, output_column)
    _require_confirm(confirm, f"{len(holdout)} model calls")
    _require_ack()
    _require_evaluator(client, evaluator, space)
    backend = _provider(provider_name, config)
    try:
        with spinner(f"Running {len(holdout)} holdout tasks"):
            runs = _run_model_on_holdout(
                backend, model, holdout, example_ids, max_tokens
            )
    except ProviderError as e:
        raise APIError(str(e)) from e
    details: dict[str, Any] = {"provider": provider_name, "runs": len(runs)}
    try:
        with spinner("Logging experiment"):
            experiment = client.experiments.create(
                name=name,
                dataset=dataset_id,
                experiment_runs=runs,
                task_fields=ExperimentTaskFieldNames(
                    output="output", example_id="example_id"
                ),
            )
        experiment_id = _require_id(experiment.id, "experiment")
        details["experiment_id"] = experiment_id
        manifest.update(experiment_id=experiment_id)
        with spinner("Grading with evaluator"):
            task = client.tasks.create_evaluation_task(
                name=f"{name} grading",
                task_type=TaskType.TEMPLATE_EVALUATION,
                evaluators=[evaluator_input],
                dataset=dataset_id,
                space=space or None,
                experiment_ids=[experiment_id],
            )
            task_id = _require_id(task.id, "task")
            run = client.tasks.trigger_run(
                task=task_id, experiment_ids=[experiment_id]
            )
            run_id = _require_id(run.id, "task run")
            manifest.update(grading_task_id=task_id, grading_run_id=run_id)
            try:
                run = client.tasks.wait_for_run(
                    run_id=run_id, timeout=GRADING_TIMEOUT_S
                )
            except TimeoutError as e:
                raise APIError(
                    f"grading run {run_id} of task {task_id} is still "
                    f"running after {GRADING_TIMEOUT_S // 60} min; the "
                    "experiment is logged, follow the task in Arize"
                ) from e
        details["task_id"] = task_id
        details["task_run_id"] = run_id
        raw_status = getattr(run, "status", None)
        status = str(getattr(raw_status, "value", raw_status) or "")
        details["task_run_state"] = status
    except APIError:
        raise
    except Exception as e:
        raise APIError(f"Experiment logging or grading failed: {e}") from e
    if status != "COMPLETED":
        reason = getattr(run, "failure_reason", None)
        raise APIError(
            f"grading run {run_id} of task {task_id} ended {status}"
            + (f": {reason}" if reason else "")
        )
    _emit("eval", details, output, config.output.format)


def _require_evaluator(client: ArizeClient, evaluator: str, space: str) -> None:
    try:
        client.evaluators.get(evaluator=evaluator, space=space or None)
    except Exception as e:
        raise APIError(
            f"evaluator {evaluator!r} could not be loaded, so no model "
            f"call was made: {e}"
        ) from e


def _evaluator_input(
    evaluator_id: str, output_column: str
) -> TaskEvaluatorInput:
    try:
        parsed = TaskEvaluatorInput.from_dict(
            {
                "evaluator_id": evaluator_id,
                "column_mappings": {output_column: "output"},
            }
        )
    except ValidationError as e:
        raise UsageError(f"invalid --evaluator or --output-column: {e}") from e
    if parsed is None:
        raise UsageError("could not build evaluator input")
    return parsed


@app.command("run")
@handle_errors
def run(
    project: Annotated[str, typer.Argument(help="Project name")],
    space: Annotated[str, typer.Option("--space", "-s")],
    filter_expr: Annotated[str, typer.Option("--filter")],
    evaluator: Annotated[str, typer.Option("--evaluator")],
    name: Annotated[str, typer.Option("--name", "-n")],
    days: Annotated[int, typer.Option("--days")] = 30,
    base_model: Annotated[str, typer.Option("--base-model")] = "",
    target: Annotated[str, typer.Option("--target")] = "tool-call",
    directory: Annotated[Path, typer.Option("--dir", "-d")] = DEFAULT_DIR,
    provider: ProviderOption = "",
    confirm: Annotated[bool, typer.Option("--confirm")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Export, build, dataset, train, deploy, eval, undeploy; resumable.

    A resumed run must use the same inputs as the one that wrote --dir;
    point a new project, filter, target, provider or base model at a fresh
    directory instead.
    """
    setup_logging(verbose)
    manifest = _manifest(directory)
    provider = _provider_name(provider, manifest)
    _require_confirm(confirm, "run (training, a deployment and model calls)")
    _require_ack()
    inputs = {
        "project": project,
        "space": space,
        "filter": filter_expr,
        "target": target,
        "provider": provider,
        "base_model": base_model,
    }
    _check_run_inputs(manifest, inputs)
    if not manifest.get("deployment_id"):
        _require_evaluator(make_client()[0], evaluator, space)
    if not manifest.get("export"):
        export(
            project=project,
            space=space,
            filter_expr=filter_expr,
            days=days,
            directory=directory,
            verbose=verbose,
        )
        manifest = _manifest(directory)
    if not manifest.get("run_inputs"):
        manifest.update(run_inputs=inputs)
    if not manifest.get("build"):
        build(
            directory=directory,
            target=target,
            provider=provider,
            verbose=verbose,
        )
        manifest = _manifest(directory)
    if not manifest.get("dataset_id"):
        dataset(name=name, space=space, directory=directory, verbose=verbose)
    _, config = make_client()
    manifest = _manifest(directory)
    resumed = _resume_train(
        manifest, lambda: _provider(provider, config), provider
    )
    needs_train = resumed is None and (
        not manifest.get("trained_model")
        or manifest.get("train_state") == TRAIN_FAILED
    )
    if needs_train:
        train(
            base_model=base_model,
            output_model=name,
            directory=directory,
            provider=provider,
            wait=True,
            confirm=confirm,
            verbose=verbose,
        )
    cleanup: dict[str, bool] = {}
    try:
        ready = manifest.get("deployment_ready") is not False
        if not (manifest.get("served_model") and ready):
            deploy(
                directory=directory,
                provider=provider,
                confirm=confirm,
                verbose=verbose,
            )
        evaluate(
            name=name,
            evaluator=evaluator,
            space=space,
            directory=directory,
            provider=provider,
            confirm=confirm,
            verbose=verbose,
        )
    finally:
        cleanup["ok"] = _undeploy_quietly(directory, provider, verbose)
    if not cleanup["ok"]:
        raise APIError(
            "the evaluation finished but the deployment is still billing; "
            f"run `ax post-train undeploy --dir {directory} --provider "
            f"{provider}`"
        )


def _check_run_inputs(manifest: Manifest, inputs: dict[str, str]) -> None:
    """Refuse to resume a directory whose recorded inputs differ.

    Inputs are recorded once export has succeeded, so a run that matched
    nothing leaves the directory free for a corrected filter. A directory
    exported by hand is checked against what that export recorded.
    """
    saved = manifest.get("run_inputs")
    if not saved and manifest.get("export"):
        saved = {
            k: manifest.get(k)
            for k in ("project", "space", "filter")
            if manifest.get(k) is not None
        }
    if not saved:
        return
    changed = {
        k: (saved[k], v)
        for k, v in inputs.items()
        if k in saved and saved[k] != v
    }
    if changed:
        diff = ", ".join(
            f"{k}: {old!r} -> {new!r}" for k, (old, new) in changed.items()
        )
        raise UsageError(
            f"{manifest.path} was written by a run with different inputs "
            f"({diff}); use a new --dir"
        )


def _undeploy_quietly(directory: Path, provider: str, verbose: bool) -> bool:
    """Tear down the run's deployment without masking an earlier error.

    Returns whether nothing is left billing.
    """
    current = _manifest(directory)
    deployment_id = current.get("deployment_id")
    if not deployment_id:
        return True
    try:
        undeploy(
            deployment_id=str(deployment_id),
            directory=directory,
            provider=provider,
            verbose=verbose,
        )
    except Exception as e:
        warning(
            f"could not delete deployment {deployment_id}: {e}. It keeps "
            "billing until you delete it: `ax post-train undeploy --dir "
            f"{directory} --provider {provider}`"
        )
        return False
    return True
