"""Unit tests for the generic task builder and span loader."""

import json
from pathlib import Path

import pytest

from ax.core.exceptions import UsageError
from ax.post_train import tasks as task_builder
from ax.post_train.spans import (
    load_span_dir,
    messages_from_span,
    normalize,
    output_target,
)


def _llm_span(
    span_id: str,
    session: str,
    *,
    tool_call: bool = True,
    model: str = "claude-sonnet-5",
) -> dict:
    output = (
        [
            {
                "message.tool_calls": [
                    {
                        "tool_call.function.name": "finalize_filter",
                        "tool_call.function.arguments": json.dumps(
                            {"filter_string": "status_code = 'ERROR'"}
                        ),
                    }
                ]
            }
        ]
        if tool_call
        else [{"message.role": "assistant", "message.content": "hello"}]
    )
    return {
        "context.span_id": span_id,
        "context.trace_id": f"trace-{span_id}",
        "name": "Orchestrator - RunIteration 1",
        "start_time": "2026-09-24T20:05:14.459195Z",
        "attributes.openinference.span.kind": "LLM",
        "attributes.session.id": session,
        "attributes.llm.model_name": model,
        "attributes.llm.token_count.prompt": "100",
        "attributes.llm.input_messages": json.dumps(
            [
                {"message.role": "system", "message.content": "rules"},
                {"message.role": "user", "message.content": "errors"},
            ]
        ),
        "attributes.llm.output_messages": json.dumps(output),
    }


@pytest.mark.unit
def test_normalize_flattens_rest_shape() -> None:
    """Nested REST exports flatten to Flight-style keys."""
    span = {
        "name": "x",
        "context": {"trace_id": "t", "span_id": "s"},
        "attributes": {"llm": {"model_name": "m"}, "session.id": "9"},
    }
    flat = normalize(span)
    assert flat["context.trace_id"] == "t"
    assert flat["attributes.llm.model_name"] == "m"
    assert flat["attributes.session.id"] == "9"


@pytest.mark.unit
def test_tool_call_target_renders_as_json_text() -> None:
    """Tool-call outputs become a JSON string the model can emit as text."""
    kind, text = output_target(_llm_span("a", "s1")) or ("", "")
    assert kind == "tool-call"
    assert json.loads(text)["tool_calls"][0]["name"] == "finalize_filter"


@pytest.mark.unit
def test_messages_from_span_keeps_roles() -> None:
    """Input messages map to role/content pairs."""
    msgs = messages_from_span(_llm_span("a", "s1"))
    assert [m["role"] for m in msgs] == ["system", "user"]


@pytest.mark.unit
def test_build_tasks_filters_target_kind_and_attribute() -> None:
    """Only matching LLM spans with the requested target kind become tasks."""
    spans = [
        _llm_span("a", "s1"),
        _llm_span("b", "s1", tool_call=False),
        {**_llm_span("c", "s2"), "attributes.openinference.span.kind": "TOOL"},
        _llm_span("d", "s3", model="gpt-5.6-terra"),
    ]
    tasks = task_builder.build_tasks(spans, target="tool-call")
    assert sorted(t["task_id"] for t in tasks) == ["a", "d"]
    only_terra = task_builder.build_tasks(
        spans,
        target="any",
        llm_span_filter="attributes.llm.model_name = 'gpt-5.6-terra'",
    )
    assert [t["task_id"] for t in only_terra] == ["d"]


@pytest.mark.unit
def test_split_holds_out_whole_sessions(tmp_path: Path) -> None:
    """Holdout is assigned per session and outputs are written."""
    spans = [_llm_span(str(i), f"s{i % 4}") for i in range(20)]
    tasks = task_builder.build_tasks(spans)
    task_builder.split_by_session(tasks, holdout=0.25, seed=1)
    held_sessions = {t["session_id"] for t in tasks if t["split"] == "holdout"}
    train_sessions = {t["session_id"] for t in tasks if t["split"] == "train"}
    assert held_sessions and not (held_sessions & train_sessions)
    summary = task_builder.write_outputs(tasks, tmp_path)
    assert summary["tasks"] == 20
    assert summary["train_rows"] + summary["holdout_rows"] == 20
    rows = [json.loads(line) for line in (tmp_path / "sft.jsonl").open()]
    assert rows[0]["messages"][-1]["role"] == "assistant"
    assert len(task_builder.read_tasks(tmp_path)) == 20


@pytest.mark.unit
def test_load_span_dir_reads_chunks(tmp_path: Path) -> None:
    """Chunked exports under a directory load into one list."""
    (tmp_path / "spans_000.json").write_text(json.dumps([_llm_span("a", "s")]))
    (tmp_path / "spans_001.json").write_text(json.dumps([_llm_span("b", "s")]))
    assert len(load_span_dir(tmp_path)) == 2


@pytest.mark.unit
def test_split_always_holds_out_at_least_one_session() -> None:
    """Few sessions still give both splits; the floor never empties the holdout."""
    spans = [_llm_span(str(i), f"s{i}") for i in range(3)]
    tasks = task_builder.build_tasks(spans)
    task_builder.split_by_session(tasks, holdout=0.15, seed=1)
    splits = {t["split"] for t in tasks}
    assert splits == {"train", "holdout"}
    assert sum(t["split"] == "holdout" for t in tasks) == 1


@pytest.mark.unit
def test_split_rejects_single_session_and_bad_holdout() -> None:
    """A single session or a holdout outside (0, 1) is a usage error."""
    one = task_builder.build_tasks([_llm_span("a", "s1"), _llm_span("b", "s1")])
    with pytest.raises(UsageError, match="2 sessions"):
        task_builder.split_by_session(one, holdout=0.2, seed=1)
    two = task_builder.build_tasks([_llm_span("a", "s1"), _llm_span("b", "s2")])
    with pytest.raises(UsageError, match="--holdout"):
        task_builder.split_by_session(two, holdout=1.0, seed=1)
