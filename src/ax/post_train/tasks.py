"""Build post-training tasks from exported LLM spans."""

import json
import random
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ax.core.exceptions import UsageError
from ax.post_train.spans import messages_from_span, output_target

LLM_KIND = "LLM"
CHARS_PER_TOKEN = 4


def approx_tokens(text: str) -> int:
    """Cheap token estimate used for cost previews."""
    return max(1, len(text) // CHARS_PER_TOKEN)


def _matches(span: dict[str, Any], llm_span_filter: str | None) -> bool:
    if not llm_span_filter:
        return True
    key, _, value = llm_span_filter.partition("=")
    return str(span.get(key.strip())) == value.strip().strip("'\"")


def build_tasks(
    spans: list[dict[str, Any]],
    *,
    llm_span_filter: str | None = None,
    target: str = "tool-call",
) -> list[dict[str, Any]]:
    """One task per LLM span: prompt messages plus the recorded target.

    The recorded output is used as the training target as it was produced
    in production; nothing here judges or corrects it. Select the rows worth
    imitating upstream, with the trace filter on ``export`` (for example on
    an eval label) or with ``llm_span_filter`` here.

    Args:
        spans: Flattened spans (see :func:`ax.post_train.spans.normalize`).
        llm_span_filter: Optional ``key = value`` match on a flat span
            attribute, applied after the LLM-kind filter.
        target: ``"tool-call"`` keeps only spans whose output was a tool call,
            ``"assistant"`` keeps only plain-text outputs, ``"any"`` keeps both.

    Returns:
        Task dicts with ``messages`` (the prompt) and ``target`` (the text the
        model should produce).
    """
    tasks: list[dict[str, Any]] = []
    for span in spans:
        if span.get("attributes.openinference.span.kind") != LLM_KIND:
            continue
        if not _matches(span, llm_span_filter):
            continue
        messages = messages_from_span(span)
        if not messages:
            continue
        out = output_target(span)
        if out is None:
            continue
        kind, text = out
        if target != "any" and kind != target:
            continue
        tasks.append(
            {
                "task_id": span.get("context.span_id"),
                "trace_id": span.get("context.trace_id"),
                "session_id": span.get("attributes.session.id"),
                "start_time": span.get("start_time"),
                "model_name": span.get("attributes.llm.model_name"),
                "messages": messages,
                "target": text,
                "target_kind": kind,
                "prompt_tokens": span.get("attributes.llm.token_count.prompt"),
                "cost": span.get("attributes.llm.cost.total"),
            }
        )
    return tasks


def _session_key(task: dict[str, Any]) -> str:
    return str(task.get("session_id") or task.get("trace_id"))


def split_by_session(
    tasks: list[dict[str, Any]], holdout: float, seed: int
) -> None:
    """Assign ``split`` in place, holding out whole sessions.

    At least one session is always held out and at least one kept, so a
    small export still yields both an SFT file and a holdout dataset.
    """
    if not 0 < holdout < 1:
        raise UsageError("--holdout must be between 0 and 1 (exclusive)")
    sessions = sorted({_session_key(t) for t in tasks})
    if len(sessions) < 2:
        raise UsageError(
            "need at least 2 sessions to hold one out; widen --days or "
            "loosen the filter"
        )
    rng = random.Random(seed)  # noqa: S311 - split assignment, not security
    rng.shuffle(sessions)
    held_count = min(len(sessions) - 1, max(1, round(len(sessions) * holdout)))
    held = set(sessions[:held_count])
    for task in tasks:
        task["split"] = "holdout" if _session_key(task) in held else "train"


def sft_row(task: dict[str, Any]) -> dict[str, Any]:
    """Fireworks SFT row: the prompt messages plus the target as assistant."""
    return {
        "messages": [
            *task["messages"],
            {"role": "assistant", "content": task["target"]},
        ]
    }


def write_outputs(
    tasks: list[dict[str, Any]], directory: Path, epochs: int = 1
) -> dict[str, Any]:
    """Write tasks.jsonl, sft.jsonl, sft_eval.jsonl and return the summary."""
    directory.mkdir(parents=True, exist_ok=True)
    train = [t for t in tasks if t["split"] == "train"]
    held = [t for t in tasks if t["split"] == "holdout"]
    with (directory / "tasks.jsonl").open("w") as fh:
        for task in tasks:
            fh.write(json.dumps(task) + "\n")
    with (directory / "sft.jsonl").open("w") as fh:
        for task in train:
            fh.write(json.dumps(sft_row(task)) + "\n")
    with (directory / "sft_eval.jsonl").open("w") as fh:
        for task in held:
            fh.write(json.dumps(sft_row(task)) + "\n")
    tokens = sum(approx_tokens(json.dumps(sft_row(t))) for t in train)
    return {
        "built_at": datetime.now(timezone.utc).isoformat(),
        "tasks": len(tasks),
        "train_rows": len(train),
        "holdout_rows": len(held),
        "sessions": len({_session_key(t) for t in tasks}),
        "target_kinds": dict(Counter(t["target_kind"] for t in tasks)),
        "model_mix": dict(Counter(str(t.get("model_name")) for t in tasks)),
        "approx_train_tokens": tokens,
        "epochs": epochs,
    }


def read_tasks(directory: Path) -> list[dict[str, Any]]:
    """Load ``tasks.jsonl`` from a build directory."""
    path = directory / "tasks.jsonl"
    if not path.exists():
        raise UsageError(
            f"no tasks found at {path}; run `ax post-train build` first"
        )
    with path.open() as fh:
        return [json.loads(line) for line in fh if line.strip()]
