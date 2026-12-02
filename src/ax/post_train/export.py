"""Two-phase Flight export: find matching traces, then pull all their spans."""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
from arize import ArizeClient

from ax.post_train.manifest import write_text_atomic

TRACE_ID_COL = "context.trace_id"
# Flight rejects IN lists above 1,000 ids; 400 leaves headroom for long ids.
TRACE_ID_CHUNK = 400
TRACE_IDS_FILE = "trace_ids.json"


def _trace_id_filter(trace_ids: list[str]) -> str:
    quoted = ", ".join("'" + tid.replace("'", "''") + "'" for tid in trace_ids)
    return f"{TRACE_ID_COL} IN ({quoted})"


def _records(df: pd.DataFrame) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = json.loads(
        df.to_json(orient="records", date_format="iso")
    )
    return result


def _ids_hash(trace_ids: list[str]) -> str:
    return hashlib.sha256("\n".join(trace_ids).encode()).hexdigest()[:16]


def _clear_chunks(output_dir: Path) -> None:
    for path in output_dir.glob("spans_*.json*"):
        path.unlink()


def export_traces(
    client: ArizeClient,
    *,
    space: str,
    project: str,
    start_time: datetime,
    end_time: datetime,
    where: str,
    output_dir: Path,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Export every span of the traces matching ``where`` into ``output_dir``.

    Phase 1 fetches the spans matching the filter to collect trace ids and
    persists them to ``trace_ids.json``. Phase 2 pulls complete traces in
    chunks of :data:`TRACE_ID_CHUNK`, one ``spans_NNN.json`` per chunk. A
    rerun reuses chunk files only while the trace-id list is unchanged; if
    phase 1 now returns a different set, or nothing at all, stale chunks
    are discarded.

    Returns:
        A summary with trace, span, and chunk counts and the trace-id hash.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    say = on_progress or (lambda _msg: None)
    say("phase 1: finding matching spans")
    matched = client.spans.export_to_df(
        space_id=space,
        project_name=project,
        start_time=start_time,
        end_time=end_time,
        where=where,
    )
    ids_path = output_dir / TRACE_IDS_FILE
    if matched.empty:
        _clear_chunks(output_dir)
        ids_path.unlink(missing_ok=True)
        return {"traces": 0, "spans": 0, "chunks": 0, "trace_ids_hash": ""}
    trace_ids = sorted(
        str(tid) for tid in matched[TRACE_ID_COL].dropna().unique()
    )
    ids_hash = _ids_hash(trace_ids)
    previous = None
    if ids_path.exists():
        previous = json.loads(ids_path.read_text()).get("hash")
    if previous != ids_hash:
        if previous is not None:
            say("trace set changed since last run; discarding stale chunks")
        _clear_chunks(output_dir)
        write_text_atomic(
            ids_path, json.dumps({"hash": ids_hash, "ids": trace_ids})
        )
    say(f"phase 2: {len(trace_ids)} traces in chunks of {TRACE_ID_CHUNK}")
    total_spans = 0
    chunks = 0
    for start in range(0, len(trace_ids), TRACE_ID_CHUNK):
        index = start // TRACE_ID_CHUNK
        path = output_dir / f"spans_{index:03d}.json"
        if path.exists():
            total_spans += len(json.loads(path.read_text()))
            chunks += 1
            say(f"chunk {index:03d}: exists, skipping")
            continue
        ids = trace_ids[start : start + TRACE_ID_CHUNK]
        df = client.spans.export_to_df(
            space_id=space,
            project_name=project,
            start_time=start_time,
            end_time=end_time,
            where=_trace_id_filter(ids),
        )
        rows = _records(df)
        write_text_atomic(path, json.dumps(rows))
        total_spans += len(rows)
        chunks += 1
        say(f"chunk {index:03d}: {len(rows)} spans")
    return {
        "traces": len(trace_ids),
        "spans": total_spans,
        "chunks": chunks,
        "trace_ids_hash": ids_hash,
    }
