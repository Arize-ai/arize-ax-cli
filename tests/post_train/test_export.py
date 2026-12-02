"""Unit tests for the chunked two-phase Flight export."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from ax.post_train import export as export_mod
from ax.post_train.export import _trace_id_filter, export_traces

_START = pd.Timestamp("2026-09-01", tz="UTC").to_pydatetime()
_END = pd.Timestamp("2026-09-02", tz="UTC").to_pydatetime()


def _client(trace_ids: list[str]) -> MagicMock:
    """A client whose phase-1 call returns ``trace_ids`` and phase-2 echoes."""
    client = MagicMock()

    def export_to_df(**kwargs: object) -> pd.DataFrame:
        where = str(kwargs["where"])
        if where.startswith("context.trace_id IN"):
            ids = [
                part.strip().strip("'")
                for part in where[where.index("(") + 1 : -1].split(",")
            ]
            return pd.DataFrame(
                {"context.trace_id": ids, "name": ["span"] * len(ids)}
            )
        return pd.DataFrame({"context.trace_id": trace_ids})

    client.spans.export_to_df.side_effect = export_to_df
    return client


def _run(client: MagicMock, out: Path) -> dict:
    return export_traces(
        client,
        space="s",
        project="p",
        start_time=_START,
        end_time=_END,
        where="x = 1",
        output_dir=out,
    )


@pytest.mark.unit
def test_trace_id_filter_escapes_quotes() -> None:
    """Single quotes inside ids are doubled so the filter stays well formed."""
    assert _trace_id_filter(["a'b", "c"]) == "context.trace_id IN ('a''b', 'c')"


@pytest.mark.unit
def test_export_chunks_and_persists_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trace ids are chunked and the id list is written for resume."""
    monkeypatch.setattr(export_mod, "TRACE_ID_CHUNK", 2)
    summary = _run(_client(["t1", "t2", "t3"]), tmp_path)
    assert summary["traces"] == 3
    assert summary["chunks"] == 2
    assert summary["spans"] == 3
    saved = json.loads((tmp_path / "trace_ids.json").read_text())
    assert saved["ids"] == ["t1", "t2", "t3"]
    assert saved["hash"] == summary["trace_ids_hash"]


@pytest.mark.unit
def test_resume_reuses_chunks_when_ids_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun with the same trace set does not refetch existing chunks."""
    monkeypatch.setattr(export_mod, "TRACE_ID_CHUNK", 2)
    client = _client(["t1", "t2", "t3"])
    _run(client, tmp_path)
    first_calls = client.spans.export_to_df.call_count
    _run(client, tmp_path)
    assert client.spans.export_to_df.call_count == first_calls + 1


@pytest.mark.unit
def test_resume_discards_chunks_when_ids_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed phase-1 set invalidates stale chunk files."""
    monkeypatch.setattr(export_mod, "TRACE_ID_CHUNK", 2)
    _run(_client(["t1", "t2", "t3"]), tmp_path)
    stale = json.loads((tmp_path / "spans_000.json").read_text())
    assert [row["context.trace_id"] for row in stale] == ["t1", "t2"]
    summary = _run(_client(["t2", "t9"]), tmp_path)
    assert summary["traces"] == 2
    fresh = json.loads((tmp_path / "spans_000.json").read_text())
    assert [row["context.trace_id"] for row in fresh] == ["t2", "t9"]
    assert not (tmp_path / "spans_001.json").exists()


@pytest.mark.unit
def test_no_matches_clears_stale_output(tmp_path: Path) -> None:
    """An empty phase 1 removes earlier chunks so build cannot read stale data."""
    _run(_client(["t1"]), tmp_path)
    assert (tmp_path / "spans_000.json").exists()
    summary = _run(_client([]), tmp_path)
    assert summary["traces"] == 0
    assert not (tmp_path / "spans_000.json").exists()
    assert not (tmp_path / "trace_ids.json").exists()


@pytest.mark.unit
def test_chunks_are_written_atomically(tmp_path: Path) -> None:
    """No temp files linger and the chunk is complete JSON."""
    _run(_client(["t1"]), tmp_path)
    assert not list(tmp_path.glob("*.tmp"))
    json.loads((tmp_path / "spans_000.json").read_text())
