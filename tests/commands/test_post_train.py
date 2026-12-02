"""Tests for the post-train command group."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from ax.commands import post_train
from ax.commands.post_train import app
from ax.post_train.manifest import Manifest


@pytest.mark.unit
def test_commands_registered() -> None:
    """All chain steps are registered on the post-train app."""
    names = {cmd.name for cmd in app.registered_commands}
    assert {
        "acknowledge-data-rights",
        "doctor",
        "export",
        "build",
        "plan",
        "dataset",
        "train",
        "deploy",
        "undeploy",
        "shapes",
        "eval",
        "run",
    } <= names


@pytest.mark.unit
def test_plan_requires_build(cli_runner: CliRunner, tmp_path: Path) -> None:
    """Plan without a build is a usage error."""
    result = cli_runner.invoke(app, ["plan", "--dir", str(tmp_path)])
    assert result.exit_code != 0


@pytest.mark.unit
def test_plan_reports_cost(cli_runner: CliRunner, tmp_path: Path) -> None:
    """Plan prints rows, tokens, and dollars from the manifest, no network."""
    Manifest(tmp_path).update(
        build={
            "train_rows": 100,
            "holdout_rows": 20,
            "approx_train_tokens": 2_000_000,
        }
    )
    result = cli_runner.invoke(
        app,
        [
            "plan",
            "--dir",
            str(tmp_path),
            "--provider",
            "fireworks",
            "--epochs",
            "2",
            "-o",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["details"]["approx_sft_cost_usd"] == 2.0
    assert payload["details"]["next"] == (
        f"ax post-train train --provider fireworks --dir {tmp_path} "
        "--epochs 2 --confirm"
    )


@pytest.mark.unit
def test_plan_rejects_zero_epochs(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """Zero epochs would provision a trainer and train nothing."""
    Manifest(tmp_path).update(
        build={"train_rows": 1, "holdout_rows": 1, "approx_train_tokens": 10}
    )
    result = cli_runner.invoke(
        app, ["plan", "--dir", str(tmp_path), "--epochs", "0"]
    )
    assert result.exit_code != 0
    assert "--epochs" in result.output


@pytest.mark.unit
def test_plan_prices_baseten_serverless_per_token(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """A serverless-catalog base model gets a per-token Baseten estimate."""
    Manifest(tmp_path).update(
        build={
            "train_rows": 100,
            "holdout_rows": 20,
            "approx_train_tokens": 2_000_000,
        }
    )
    result = cli_runner.invoke(
        app,
        [
            "plan",
            "--dir",
            str(tmp_path),
            "--provider",
            "baseten",
            "--base-model",
            "Qwen/Qwen3.6-35B-A3B",
            "-o",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    details = json.loads(result.stdout)["details"]
    assert details["loops"] == "serverless"
    assert details["approx_sft_cost_usd"] == pytest.approx(2 * 1.71, abs=0.01)


@pytest.mark.unit
def test_plan_rejects_loops_for_fireworks(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """--loops is a Baseten option and errors on other providers."""
    Manifest(tmp_path).update(
        build={"train_rows": 1, "holdout_rows": 1, "approx_train_tokens": 10}
    )
    result = cli_runner.invoke(
        app,
        [
            "plan",
            "--dir",
            str(tmp_path),
            "--provider",
            "fireworks",
            "--loops",
            "serverless",
        ],
    )
    assert result.exit_code != 0
    assert "--loops" in result.output


@pytest.mark.unit
def test_train_stops_without_confirm(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """Paid steps stop, non-zero, before spending unless --confirm is passed."""
    Manifest(tmp_path).update(
        build={"train_rows": 3, "holdout_rows": 1, "approx_train_tokens": 10}
    )
    with patch("ax.commands.post_train.BasetenClient") as bt:
        result = cli_runner.invoke(app, ["train", "--dir", str(tmp_path)])
    assert result.exit_code != 0
    assert "--confirm" in result.output
    bt.assert_not_called()


@pytest.mark.unit
def test_train_on_fireworks_explains_the_retirement(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """Fireworks managed SFT takes no new jobs; the CLI says so up front."""
    Manifest(tmp_path).update(
        build={"train_rows": 3, "holdout_rows": 1, "approx_train_tokens": 10}
    )
    with patch("ax.commands.post_train.FireworksClient") as fw:
        result = cli_runner.invoke(
            app,
            [
                "train",
                "--provider",
                "fireworks",
                "--confirm",
                "--dir",
                str(tmp_path),
            ],
        )
    assert result.exit_code != 0
    assert "no longer accepts new jobs" in result.output
    fw.assert_not_called()


@pytest.mark.unit
def test_train_rl_prints_followup(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """The RL flag is a documented stub."""
    with patch("ax.commands.post_train.warning") as warn:
        result = cli_runner.invoke(
            app, ["train", "--rl", "--dir", str(tmp_path)]
        )
    assert result.exit_code == 0
    assert "Training API" in warn.call_args.args[0]


@pytest.mark.unit
def test_build_uses_exported_spans(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """Build turns exported LLM spans into task and SFT files."""
    spans_dir = tmp_path / "spans"
    spans_dir.mkdir()
    span = {
        "context.span_id": "s1",
        "context.trace_id": "t1",
        "start_time": "2026-09-24T20:05:14Z",
        "attributes.openinference.span.kind": "LLM",
        "attributes.session.id": "sess",
        "attributes.llm.model_name": "m",
        "attributes.llm.input_messages": json.dumps(
            [{"message.role": "user", "message.content": "hi"}]
        ),
        "attributes.llm.output_messages": json.dumps(
            [{"message.role": "assistant", "message.content": "hello"}]
        ),
    }
    other = {
        **span,
        "context.span_id": "s2",
        "context.trace_id": "t2",
        "attributes.session.id": "sess2",
    }
    (spans_dir / "spans_000.json").write_text(json.dumps([span, other]))
    Manifest(tmp_path).update(
        dataset_id="ds-old",
        example_ids={"old-task": "e0"},
        trained_model="old-model",
        train_state="COMPLETED",
    )
    result = cli_runner.invoke(
        app,
        [
            "build",
            "--dir",
            str(tmp_path),
            "--target",
            "assistant",
            "-o",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "sft.jsonl").exists()
    manifest = Manifest(tmp_path)
    for stale in ("dataset_id", "example_ids", "trained_model", "train_state"):
        assert manifest.get(stale) is None
    summary = manifest.get("build")
    assert summary["tasks"] == 2
    assert summary["train_rows"] == 1
    assert summary["holdout_rows"] == 1


@pytest.mark.unit
def test_build_rejects_holdout_outside_unit_interval(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """A holdout of 0 or 1 cannot produce both a train and an eval split."""
    spans_dir = tmp_path / "spans"
    spans_dir.mkdir()
    (spans_dir / "spans_000.json").write_text(json.dumps([{"name": "x"}]))
    for value in ("0", "1", "1.5"):
        result = cli_runner.invoke(
            app, ["build", "--dir", str(tmp_path), "--holdout", value]
        )
        assert result.exit_code != 0
        assert "--holdout" in result.output


@pytest.mark.unit
def test_window_sources_fit_the_queue_limit_after_padding() -> None:
    """Padded source windows never exceed the 7-day queue maximum."""
    base = datetime(2026, 9, 1, tzinfo=timezone.utc)
    tasks = [
        {
            "task_id": str(i),
            "start_time": (base + timedelta(days=i)).isoformat(),
        }
        for i in range(12)
    ]
    sources = post_train._window_sources(tasks, "proj")
    limit = timedelta(days=post_train.MAX_QUEUE_WINDOW_DAYS)
    for source in sources:
        span = datetime.fromisoformat(
            source["end_time"]
        ) - datetime.fromisoformat(source["start_time"])
        assert span <= limit
    assert sum(len(s["span_ids"]) for s in sources) == 12
