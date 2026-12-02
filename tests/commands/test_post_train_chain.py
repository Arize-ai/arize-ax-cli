"""Tests for the paid post-train steps with Fireworks mocked."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from arize._generated.api_client.models import TaskRunStatus
from arize.tasks.types import TaskRun
from typer.testing import CliRunner

from ax.commands import post_train
from ax.commands.post_train import app
from ax.core.exceptions import APIError
from ax.post_train.manifest import Manifest


def _task(task_id: str) -> dict:
    return {
        "task_id": task_id,
        "trace_id": f"t-{task_id}",
        "session_id": "s1",
        "messages": [{"role": "user", "content": "hi"}],
        "target": "{}",
        "target_kind": "tool-call",
        "split": "holdout",
    }


def _task_run(status: str, failure_reason: str | None = None) -> TaskRun:
    """A grading run as the SDK returns it: ``status`` is an enum."""
    return TaskRun.model_construct(
        id="run1",
        status=TaskRunStatus(status),
        failure_reason=failure_reason,
    )


def _write_tasks(directory: Path, count: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "tasks.jsonl").open("w") as fh:
        for i in range(count):
            fh.write(json.dumps(_task(f"x{i}")) + "\n")


@pytest.fixture
def fireworks() -> MagicMock:
    """Patch the Fireworks client class and return the instance mock."""
    with patch("ax.commands.post_train.FireworksClient") as cls:
        instance = cls.return_value
        instance.account = "acme"
        yield instance


@pytest.fixture(autouse=True)
def ack(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the config dir at tmp and record the data-rights ack."""
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_test")
    monkeypatch.setattr(
        post_train.ConfigManager, "CONFIG_DIR", tmp_path / "cfg"
    )
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / post_train.ACK_FILE).write_text("ok")


@pytest.mark.unit
def test_deploy_and_undeploy_round_trip(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """Deploy records the served model; undeploy clears it and emits output."""
    fireworks.create_deployment.return_value = {
        "name": "accounts/acme/deployments/dep1"
    }
    result = cli_runner.invoke(
        app,
        [
            "deploy",
            "accounts/acme/models/m",
            "--provider",
            "fireworks",
            "--confirm",
            "--dir",
            str(tmp_path),
            "-o",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    fireworks.wait_deployment.assert_called_once_with("dep1")
    manifest = Manifest(tmp_path)
    served = "accounts/acme/models/m#accounts/acme/deployments/dep1"
    assert manifest.get("served_model") == served
    assert manifest.get("fireworks_deployment") == (
        "accounts/acme/deployments/dep1"
    )

    result = cli_runner.invoke(
        app, ["undeploy", "--dir", str(tmp_path), "-o", "json"]
    )
    assert result.exit_code == 0, result.output
    fireworks.delete_deployment.assert_called_once_with("dep1")
    assert json.loads(result.stdout)["details"]["deployment"] == "dep1"
    assert Manifest(tmp_path).get("deployment_id") is None


@pytest.mark.unit
def test_deploy_records_ids_before_the_readiness_wait(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A wait that dies still leaves the deployment id for undeploy."""
    Manifest(tmp_path).update(provider="fireworks")
    fireworks.create_deployment.return_value = {
        "name": "accounts/acme/deployments/dep1"
    }
    fireworks.wait_deployment.side_effect = KeyboardInterrupt()
    result = cli_runner.invoke(
        app,
        [
            "deploy",
            "accounts/acme/models/m",
            "--confirm",
            "--dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert Manifest(tmp_path).get("deployment_id") == "dep1"


@pytest.mark.unit
def test_undeploy_of_another_deployment_keeps_the_manifest_entry(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """Deleting B must not forget A, which may still be billing."""
    Manifest(tmp_path).update(
        provider="fireworks", deployment_id="depA", served_model="m#depA"
    )
    result = cli_runner.invoke(
        app, ["undeploy", "depB", "--dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    fireworks.delete_deployment.assert_called_once_with("depB")
    assert Manifest(tmp_path).get("deployment_id") == "depA"


@pytest.mark.unit
def test_eval_wires_experiment_then_grading_task(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """Eval runs the model, logs the experiment, then grades it via a task."""
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 2)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="accounts/acme/models/m#dep1",
        dataset_id="ds1",
        space="sp",
        example_ids={"x0": "e0", "x1": "e1"},
    )
    fireworks.chat.return_value = ('{"tool_calls": []}', {"prompt_tokens": 5})
    client.experiments.create.return_value = MagicMock(id="exp1")
    client.tasks.create_evaluation_task.return_value = MagicMock(id="task1")
    client.tasks.trigger_run.return_value = MagicMock(id="run1")
    client.tasks.wait_for_run.return_value = _task_run("COMPLETED")

    result = cli_runner.invoke(
        app,
        [
            "eval",
            "--name",
            "n",
            "--evaluator",
            "ev1",
            "--confirm",
            "--dir",
            str(tmp_path),
            "-o",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert fireworks.chat.call_count == 2
    create_kwargs = client.experiments.create.call_args.kwargs
    assert create_kwargs["name"] == "n"
    runs = create_kwargs["experiment_runs"]
    assert {r["example_id"] for r in runs} == {"e0", "e1"}
    task_kwargs = client.tasks.create_evaluation_task.call_args.kwargs
    assert task_kwargs["name"] == "n grading"
    assert task_kwargs["experiment_ids"] == ["exp1"]
    assert task_kwargs["dataset"] == "ds1"
    client.tasks.trigger_run.assert_called_once_with(
        task="task1", experiment_ids=["exp1"]
    )
    client.tasks.wait_for_run.assert_called_once_with(
        run_id="run1", timeout=post_train.GRADING_TIMEOUT_S
    )
    manifest = Manifest(tmp_path)
    assert manifest.get("experiment_id") == "exp1"
    assert manifest.get("grading_task_id") == "task1"
    assert manifest.get("grading_run_id") == "run1"


@pytest.mark.unit
def test_eval_fails_when_the_grading_run_does_not_complete(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A FAILED grading run is a failure, not a success with a status field."""
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 1)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="m#d",
        dataset_id="ds1",
        example_ids={"x0": "e0"},
    )
    fireworks.chat.return_value = ("out", {})
    client.experiments.create.return_value = MagicMock(id="exp1")
    client.tasks.create_evaluation_task.return_value = MagicMock(id="task1")
    client.tasks.trigger_run.return_value = MagicMock(id="run1")
    client.tasks.wait_for_run.return_value = _task_run(
        "FAILED", "evaluator template missing {reference}"
    )
    result = cli_runner.invoke(
        app,
        [
            "eval",
            "-n",
            "n",
            "--evaluator",
            "ev1",
            "--confirm",
            "--dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "run1" in result.output
    assert "ended FAILED" in result.output
    assert "template missing" in result.output
    assert Manifest(tmp_path).get("grading_run_id") == "run1"


@pytest.mark.unit
def test_eval_requires_the_data_rights_acknowledgment(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holdout prompts are trace data; eval needs the same ack as train."""
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_test")
    monkeypatch.setattr(
        post_train.ConfigManager, "CONFIG_DIR", tmp_path / "no-ack"
    )
    _write_tasks(tmp_path, 1)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="m#d",
        dataset_id="ds1",
        example_ids={"x0": "e0"},
    )
    result = cli_runner.invoke(
        app,
        [
            "eval",
            "-n",
            "n",
            "--evaluator",
            "ev1",
            "--confirm",
            "--dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "acknowledge-data-rights" in result.output
    fireworks.chat.assert_not_called()


@pytest.mark.unit
def test_eval_records_experiment_before_grading_failure(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """The experiment id survives in the manifest when grading fails."""
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 1)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="m#d",
        dataset_id="ds1",
        example_ids={"x0": "e0"},
    )
    fireworks.chat.return_value = ("out", {})
    client.experiments.create.return_value = MagicMock(id="exp1")
    client.tasks.create_evaluation_task.side_effect = RuntimeError("boom")
    result = cli_runner.invoke(
        app,
        [
            "eval",
            "--name",
            "n",
            "--evaluator",
            "ev1",
            "--confirm",
            "--dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert Manifest(tmp_path).get("experiment_id") == "exp1"


@pytest.mark.unit
def test_run_undeploys_even_when_eval_fails(
    tmp_path: Path, patch_config_and_client: tuple[MagicMock, MagicMock]
) -> None:
    """The finally block tears down the deployment and keeps the original error."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="fireworks",
        trained_model="accounts/acme/models/m",
        served_model="accounts/acme/models/m#dep1",
        deployment_id="dep1",
    )
    with (
        patch.object(post_train, "evaluate", side_effect=RuntimeError("eval")),
        patch.object(post_train, "undeploy") as undeploy,
        pytest.raises(RuntimeError, match="eval"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            project="p",
            space="s",
            filter_expr="f",
            evaluator="ev",
            name="n",
            directory=tmp_path,
            confirm=True,
        )
    undeploy.assert_called_once()
    assert undeploy.call_args.kwargs["deployment_id"] == "dep1"


@pytest.mark.unit
def test_run_checks_the_evaluator_before_the_first_step(
    tmp_path: Path, patch_config_and_client: tuple[MagicMock, MagicMock]
) -> None:
    """A bad evaluator stops a fresh run before export or training."""
    _, client = patch_config_and_client
    client.evaluators.get.side_effect = RuntimeError("404 not found")
    with (
        patch.object(post_train, "export") as export,
        pytest.raises(APIError, match="could not be loaded"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            project="p",
            space="s",
            filter_expr="f",
            evaluator="ev",
            name="n",
            directory=tmp_path,
            confirm=True,
        )
    export.assert_not_called()


@pytest.mark.unit
def test_run_warns_when_undeploy_fails(
    tmp_path: Path, patch_config_and_client: tuple[MagicMock, MagicMock]
) -> None:
    """An undeploy failure is reported and does not mask the eval error."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        trained_model="m",
        served_model="m#dep1",
        deployment_id="dep1",
    )
    with (
        patch.object(post_train, "evaluate", side_effect=RuntimeError("eval")),
        patch.object(
            post_train, "undeploy", side_effect=RuntimeError("fw down")
        ),
        patch.object(post_train, "warning") as warn,
        pytest.raises(RuntimeError, match="eval"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            project="p",
            space="s",
            filter_expr="f",
            evaluator="ev",
            name="n",
            directory=tmp_path,
            confirm=True,
        )
    message = warn.call_args.args[0]
    assert "dep1" in message
    assert "ax post-train undeploy" in message


@pytest.mark.unit
def test_run_fails_when_cleanup_fails_after_a_good_eval(
    tmp_path: Path, patch_config_and_client: tuple[MagicMock, MagicMock]
) -> None:
    """A deployment left billing is not a success, even after grading."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        trained_model="m",
        train_state="COMPLETED",
        served_model="m#dep1",
        deployment_id="dep1",
    )
    with (
        patch.object(post_train, "evaluate"),
        patch.object(post_train, "undeploy", side_effect=RuntimeError("down")),
        patch.object(post_train, "warning"),
        pytest.raises(Exception, match="still billing"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )


@pytest.mark.unit
def test_run_without_confirm_stops_before_any_step(
    tmp_path: Path, patch_config_and_client: tuple[MagicMock, MagicMock]
) -> None:
    """No export, dataset or teardown happens on a run that was not confirmed."""
    Manifest(tmp_path).update(
        served_model="m#dep1", deployment_id="dep1", provider="fireworks"
    )
    with (
        patch.object(post_train, "export") as export,
        patch.object(post_train, "undeploy") as undeploy,
        pytest.raises(Exception, match="--confirm"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, confirm=False)
        )
    export.assert_not_called()
    undeploy.assert_not_called()
    assert Manifest(tmp_path).get("deployment_id") == "dep1"


@pytest.mark.unit
def test_provider_defaults_to_manifest_then_baseten(tmp_path: Path) -> None:
    """An explicit flag wins, then the manifest, then baseten."""
    manifest = Manifest(tmp_path)
    assert post_train._provider_name("", manifest) == "baseten"
    manifest.update(provider="fireworks")
    assert post_train._provider_name("", manifest) == "fireworks"
    assert post_train._provider_name("baseten", manifest) == "baseten"
    with pytest.raises(Exception, match="--provider"):
        post_train._provider_name("modal", manifest)


@pytest.mark.unit
def test_baseten_deploy_eval_undeploy_round_trip(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With provider=baseten in the manifest every step uses the Baseten client."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 1)
    Manifest(tmp_path).update(
        provider="baseten",
        trained_model="bt://loops:run1/sampler_weights/m",
        baseten_checkpoint="ckpt1",
        baseten_checkpoint_name="m",
        dataset_id="ds1",
        space="sp",
        example_ids={"x0": "e0"},
    )
    client.experiments.create.return_value = MagicMock(id="exp1")
    client.tasks.create_evaluation_task.return_value = MagicMock(id="task1")
    client.tasks.trigger_run.return_value = MagicMock(id="run1")
    client.tasks.wait_for_run.return_value = _task_run("COMPLETED")
    with patch("ax.commands.post_train.BasetenClient") as cls:
        bt = cls.return_value
        bt.api_key = "bt_test"
        bt.pick_instance_type.return_value = "h100"
        bt.deploy_checkpoint.return_value = {
            "model_id": "mod1",
            "deployment_id": "dep1",
        }
        bt.chat.return_value = ("out", {})
        result = cli_runner.invoke(
            app, ["deploy", "--confirm", "--dir", str(tmp_path), "-o", "json"]
        )
        assert result.exit_code == 0, result.output
        manifest = Manifest(tmp_path)
        assert manifest.get("served_model") == "mod1/dep1#m"
        assert manifest.get("baseten_model_id") == "mod1"

        result = cli_runner.invoke(
            app,
            [
                "eval",
                "-n",
                "n",
                "--evaluator",
                "ev",
                "--confirm",
                "--dir",
                str(tmp_path),
            ],
        )
        assert result.exit_code == 0, result.output
        bt.chat.assert_called_once()
        assert bt.chat.call_args.args[0] == "mod1/dep1#m"

        result = cli_runner.invoke(app, ["undeploy", "--dir", str(tmp_path)])
        assert result.exit_code == 0, result.output
        bt.delete_deployment.assert_called_once_with("mod1", "dep1")
        assert Manifest(tmp_path).get("baseten_model_id") is None


def _run_kwargs(tmp_path: Path, **overrides: object) -> dict:
    kwargs: dict = {
        "project": "p",
        "space": "s",
        "filter_expr": "f",
        "evaluator": "ev",
        "name": "n",
        "directory": tmp_path,
        "confirm": True,
    }
    kwargs.update(overrides)
    return kwargs


@pytest.mark.unit
def test_run_rejects_resume_with_different_inputs(
    tmp_path: Path, patch_config_and_client: tuple[MagicMock, MagicMock]
) -> None:
    """A manifest written for one project refuses to serve another."""
    Manifest(tmp_path).update(
        run_inputs={
            "project": "p",
            "space": "s",
            "filter": "f",
            "target": "tool-call",
            "provider": "fireworks",
            "base_model": "",
        },
        export={"traces": 1},
    )
    with pytest.raises(Exception, match="project: 'p' -> 'other'"):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, project="other")
        )


@pytest.mark.unit
def test_run_resumes_pending_training_instead_of_starting_again(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A recorded job that has not finished is waited on, not duplicated."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="fireworks",
        trained_model="accounts/acme/models/n",
        train_state="JOB_STATE_RUNNING",
        fireworks_job="j1",
        fireworks_output_model="n",
    )
    fireworks.wait_sft_job.return_value = {"state": "JOB_STATE_COMPLETED"}
    with (
        patch.object(post_train, "train") as train,
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    train.assert_not_called()
    fireworks.wait_sft_job.assert_called_once_with("j1")
    assert Manifest(tmp_path).get("train_state") == "COMPLETED"


@pytest.mark.unit
def test_run_resumes_when_only_the_job_id_was_recorded(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A crash between job creation and the poll leaves a resumable manifest."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="fireworks",
        fireworks_job="j1",
        fireworks_output_model="n",
    )
    fireworks.wait_sft_job.return_value = {"state": "JOB_STATE_COMPLETED"}
    with (
        patch.object(post_train, "train") as train,
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    train.assert_not_called()
    assert Manifest(tmp_path).get("trained_model") == "accounts/acme/models/n"


@pytest.mark.unit
def test_run_reports_a_failed_training_job(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A job that ended badly stops the chain before any deployment."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="fireworks",
        fireworks_job="j1",
        fireworks_output_model="n",
    )
    fireworks.wait_sft_job.side_effect = post_train.fireworks.TrainingFailed(
        "SFT job j1 ended JOB_STATE_FAILED: oom"
    )
    with (
        patch.object(post_train, "deploy") as deploy,
        pytest.raises(Exception, match="JOB_STATE_FAILED"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    deploy.assert_not_called()


@pytest.mark.unit
def test_train_records_job_id_before_waiting(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A recorded job whose wait failed transiently stays resumable."""
    Manifest(tmp_path).update(
        build={"approx_train_tokens": 1000, "train_rows": 2},
        provider="fireworks",
        fireworks_job="j1",
        fireworks_output_model="n",
    )
    fireworks.wait_sft_job.side_effect = post_train.fireworks.FireworksError(
        "down"
    )
    result = cli_runner.invoke(
        app, ["train", "--resume", "--dir", str(tmp_path)]
    )
    assert result.exit_code != 0
    assert "still recorded" in result.output
    manifest = Manifest(tmp_path)
    assert manifest.get("fireworks_job") == "j1"
    assert manifest.get("train_state") is None

    fireworks.wait_sft_job.side_effect = None
    fireworks.wait_sft_job.return_value = {"state": "JOB_STATE_COMPLETED"}
    result = cli_runner.invoke(
        app, ["train", "--resume", "--dir", str(tmp_path), "-o", "json"]
    )
    assert result.exit_code == 0, result.output
    assert Manifest(tmp_path).get("train_state") == "COMPLETED"


@pytest.mark.unit
def test_export_with_no_matches_writes_nothing(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """An empty export is a usage error and leaves no manifest entry."""
    _, client = patch_config_and_client
    client.spans.export_to_df.return_value = __import__("pandas").DataFrame()
    result = cli_runner.invoke(
        app,
        [
            "export",
            "p",
            "--space",
            "s",
            "--filter",
            "x",
            "--dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "no traces matched" in result.output
    assert Manifest(tmp_path).get("export") is None


@pytest.mark.unit
def test_run_with_baseten_skips_resume_and_tears_down(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finished Baseten run goes straight to deploy, eval, undeploy."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="baseten",
        trained_model="bt://loops:run1/sampler_weights/n",
        train_state="COMPLETED",
    )
    with (
        patch("ax.commands.post_train.BasetenClient"),
        patch.object(post_train, "train") as train,
        patch.object(post_train, "deploy") as deploy,
        patch.object(post_train, "evaluate") as evaluate,
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, provider="baseten")
        )
    train.assert_not_called()
    assert deploy.call_args.kwargs["provider"] == "baseten"
    assert evaluate.call_args.kwargs["provider"] == "baseten"


@pytest.mark.unit
def test_run_resume_keeps_dataset_ids_written_by_earlier_steps(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """Resuming training must not overwrite what dataset() just recorded."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        provider="fireworks",
        fireworks_job="j1",
        fireworks_output_model="n",
    )
    fireworks.wait_sft_job.return_value = {"state": "JOB_STATE_COMPLETED"}

    def fake_dataset(**kwargs: object) -> None:
        Manifest(tmp_path).update(dataset_id="ds1", example_ids={"x": "e"})

    with (
        patch.object(post_train, "dataset", side_effect=fake_dataset),
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    manifest = Manifest(tmp_path)
    assert manifest.get("dataset_id") == "ds1"
    assert manifest.get("train_state") == "COMPLETED"


@pytest.mark.unit
def test_run_allows_a_corrected_filter_after_an_empty_export(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """A run that exported nothing leaves the directory free for a retry."""
    with (
        patch.object(
            post_train, "export", side_effect=post_train.UsageError("none")
        ),
        pytest.raises(post_train.UsageError, match="none"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    assert Manifest(tmp_path).get("run_inputs") is None

    def fake_export(**kwargs: object) -> None:
        Manifest(tmp_path).update(export={"traces": 1})

    with (
        patch.object(post_train, "export", side_effect=fake_export),
        patch.object(
            post_train, "build", side_effect=RuntimeError("stop here")
        ),
        pytest.raises(RuntimeError, match="stop here"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, filter_expr="fixed")
        )
    assert Manifest(tmp_path).get("run_inputs")["filter"] == "fixed"


@pytest.mark.unit
def test_failed_job_is_recorded_and_the_next_run_trains_again(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
    ack: None,
) -> None:
    """A dead job is marked FAILED once, then run starts a new train."""
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="fireworks",
        trained_model="accounts/acme/models/n",
        train_state="JOB_STATE_RUNNING",
        fireworks_job="j1",
        fireworks_output_model="n",
    )
    fireworks.wait_sft_job.side_effect = post_train.fireworks.TrainingFailed(
        "SFT job j1 ended JOB_STATE_FAILED: oom"
    )
    with pytest.raises(Exception, match="start a new job"):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    assert Manifest(tmp_path).get("train_state") == "FAILED"

    with (
        patch.object(post_train, "train") as train,
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path)
        )
    train.assert_called_once()
    assert fireworks.wait_sft_job.call_count == 1


def _eval_args(tmp_path: Path) -> list[str]:
    return [
        "eval",
        "-n",
        "n",
        "--evaluator",
        "ev1",
        "--confirm",
        "--dir",
        str(tmp_path),
    ]


@pytest.mark.unit
def test_eval_checks_the_evaluator_before_any_model_call(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
) -> None:
    """An evaluator that cannot be loaded costs no inference."""
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 2)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="accounts/acme/models/m#dep1",
        dataset_id="ds1",
        space="sp",
        example_ids={"x0": "e0", "x1": "e1"},
    )
    client.evaluators.get.side_effect = RuntimeError("404 not found")

    result = cli_runner.invoke(app, _eval_args(tmp_path))

    assert result.exit_code != 0
    assert "no model call was made" in " ".join(result.output.split())
    fireworks.chat.assert_not_called()
    client.experiments.create.assert_not_called()


@pytest.mark.unit
def test_eval_reports_a_grading_run_that_outlives_the_wait(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
) -> None:
    """A wait timeout says the run is still going, not that grading failed."""
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 1)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="m#d",
        dataset_id="ds1",
        example_ids={"x0": "e0"},
    )
    fireworks.chat.return_value = ("out", {})
    client.experiments.create.return_value = MagicMock(id="exp1")
    client.tasks.create_evaluation_task.return_value = MagicMock(id="task1")
    client.tasks.trigger_run.return_value = MagicMock(id="run1")
    client.tasks.wait_for_run.side_effect = TimeoutError("600s")
    result = cli_runner.invoke(app, _eval_args(tmp_path))
    assert result.exit_code != 0
    assert "still running" in result.output
    assert "grading failed" not in result.output


@pytest.mark.unit
def test_eval_refuses_a_holdout_the_dataset_does_not_hold(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
) -> None:
    """No mapped holdout task means no model call and no empty experiment."""
    _, client = patch_config_and_client
    _write_tasks(tmp_path, 2)
    Manifest(tmp_path).update(
        provider="fireworks",
        served_model="m#d",
        dataset_id="ds1",
        example_ids={"from-an-older-build": "e0"},
    )
    result = cli_runner.invoke(app, _eval_args(tmp_path))
    assert result.exit_code != 0
    assert "no holdout task" in result.output
    fireworks.chat.assert_not_called()
    client.experiments.create.assert_not_called()


def _baseten_manifest(tmp_path: Path, **extra: object) -> None:
    Manifest(tmp_path).update(
        provider="baseten",
        trained_model="bt://loops:run1/sampler_weights/m",
        baseten_checkpoint="ckpt1",
        baseten_checkpoint_name="m",
        **extra,
    )


@pytest.mark.unit
def test_failed_baseten_deploy_leaves_the_directory_deployable(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment deleted after a failed wait is not left in the manifest."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    _baseten_manifest(tmp_path)
    args = ["deploy", "--confirm", "--dir", str(tmp_path)]
    with patch("ax.commands.post_train.BasetenClient") as cls:
        bt = cls.return_value
        bt.pick_instance_type.return_value = "h100"
        bt.deploy_checkpoint.return_value = {
            "model_id": "mod1",
            "deployment_id": "dep1",
        }
        bt.wait_deployment.side_effect = post_train.baseten.BasetenError(
            "deployment dep1 is DEPLOY_FAILED"
        )
        result = cli_runner.invoke(app, args)
        assert result.exit_code != 0
        bt.delete_deployment.assert_called_once_with("mod1", "dep1")
        manifest = Manifest(tmp_path)
        assert manifest.get("deployment_id") is None
        assert manifest.get("served_model") is None
        assert manifest.get("baseten_model_id") is None

        bt.wait_deployment.side_effect = None
        bt.deploy_checkpoint.return_value = {
            "model_id": "mod1",
            "deployment_id": "dep2",
        }
        result = cli_runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        manifest = Manifest(tmp_path)
        assert manifest.get("deployment_id") == "dep2"
        assert manifest.get("deployment_ready") is True


@pytest.mark.unit
def test_deploy_waits_for_a_deployment_an_interrupted_deploy_left(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded but unconfirmed deployment is waited on, not duplicated."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    _baseten_manifest(
        tmp_path,
        deployment_id="dep1",
        served_model="mod1/dep1#m",
        baseten_model_id="mod1",
        deployment_ready=False,
        deployed_model="bt://loops:run1/sampler_weights/m",
    )
    with patch("ax.commands.post_train.BasetenClient") as cls:
        bt = cls.return_value
        other = cli_runner.invoke(
            app,
            [
                "deploy",
                "bt://loops:run2/sampler_weights/b",
                "--confirm",
                "--dir",
                str(tmp_path),
            ],
        )
        assert other.exit_code != 0
        assert "undeploy first" in other.output
        bt.wait_deployment.assert_not_called()

        result = cli_runner.invoke(
            app, ["deploy", "--confirm", "--dir", str(tmp_path)]
        )
        assert result.exit_code == 0, result.output
        bt.deploy_checkpoint.assert_not_called()
        bt.wait_deployment.assert_called_once_with("mod1", "dep1")
    assert Manifest(tmp_path).get("deployment_ready") is True


@pytest.mark.unit
def test_run_redeploys_when_the_recorded_deployment_was_never_ready(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run`` does not evaluate against a deployment it never saw ready."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    _baseten_manifest(
        tmp_path,
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        train_state="COMPLETED",
        deployment_id="dep1",
        served_model="mod1/dep1#m",
        baseten_model_id="mod1",
        deployment_ready=False,
    )
    with (
        patch("ax.commands.post_train.BasetenClient"),
        patch.object(post_train, "deploy") as deploy,
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, provider="baseten")
        )
    deploy.assert_called_once()


@pytest.mark.unit
def test_run_deactivates_an_interrupted_loops_run_before_training_again(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trainer a killed process left up is shut down, not billed twice."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    Manifest(tmp_path).update(
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="baseten",
        baseten_run="run9",
        train_state="RUNNING",
    )
    with (
        patch("ax.commands.post_train.BasetenClient") as cls,
        patch.object(post_train, "train") as train,
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        bt = cls.return_value
        bt.list_runs.return_value = [
            {"id": "run9", "status": {"name": "ACTIVE"}},
            {"id": "other", "status": {"name": "ACTIVE"}},
        ]
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, provider="baseten")
        )
        bt.deactivate_run.assert_called_once_with("run9")
    train.assert_called_once()


@pytest.mark.unit
def test_run_checks_a_hand_exported_directory_against_its_export(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
) -> None:
    """A standalone export pins the inputs ``run`` may resume with."""
    Manifest(tmp_path).update(
        project="p",
        space="s",
        filter="f",
        export={"traces": 1},
        build={"tasks": 1},
        dataset_id="ds1",
        provider="fireworks",
        trained_model="accounts/acme/models/n",
        train_state="COMPLETED",
    )
    with pytest.raises(Exception, match="filter: 'f' -> 'other'"):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, filter_expr="other", provider="fireworks")
        )
    assert Manifest(tmp_path).get("run_inputs") is None
    with (
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, provider="fireworks")
        )
    assert Manifest(tmp_path).get("run_inputs")["filter"] == "f"


@pytest.mark.unit
def test_build_refuses_while_a_deployment_or_job_is_recorded(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
) -> None:
    """Rewriting the tasks under a live deployment or job is refused."""
    Manifest(tmp_path).update(deployment_id="dep1")
    result = cli_runner.invoke(app, ["build", "--dir", str(tmp_path)])
    assert result.exit_code != 0
    assert "undeploy" in result.output
    Manifest(tmp_path).update(deployment_id=None, train_state="RUNNING")
    result = cli_runner.invoke(app, ["build", "--dir", str(tmp_path)])
    assert result.exit_code != 0
    assert "--resume" in result.output


@pytest.mark.unit
def test_corrupt_manifest_is_a_usage_error(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """A truncated post-train.json names the file instead of crashing."""
    (tmp_path / "post-train.json").write_text("{")
    result = cli_runner.invoke(app, ["plan", "--dir", str(tmp_path)])
    assert result.exit_code == 2
    assert "not valid JSON" in result.output


@pytest.mark.unit
def test_train_resume_on_baseten_stops_the_interrupted_run(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command the rebuild guard points at succeeds and frees the dir."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    Manifest(tmp_path).update(
        build={"approx_train_tokens": 1000, "train_rows": 2},
        provider="baseten",
        baseten_run="run9",
        train_state="RUNNING",
    )
    with patch("ax.commands.post_train.BasetenClient") as cls:
        bt = cls.return_value
        bt.list_runs.return_value = [
            {"id": "run9", "status": {"name": "ACTIVE"}}
        ]
        result = cli_runner.invoke(
            app, ["train", "--resume", "--dir", str(tmp_path)]
        )
        assert result.exit_code == 0, result.output
        bt.deactivate_run.assert_called_once_with("run9")
    assert "stopped" in result.output
    assert Manifest(tmp_path).get("train_state") is None


@pytest.mark.unit
def test_train_refuses_to_drop_another_providers_unfinished_job(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching provider must not erase the handle of a running job."""
    monkeypatch.setenv("BASETEN_API_KEY", "bt_test")
    Manifest(tmp_path).update(
        build={"approx_train_tokens": 1000, "train_rows": 2},
        provider="fireworks",
        fireworks_job="j1",
        train_state="JOB_STATE_RUNNING",
    )
    with patch("ax.commands.post_train.BasetenClient"):
        result = cli_runner.invoke(
            app,
            [
                "train",
                "--provider",
                "baseten",
                "--confirm",
                "--dir",
                str(tmp_path),
            ],
        )
    assert result.exit_code != 0
    assert "--provider fireworks" in result.output
    assert Manifest(tmp_path).get("fireworks_job") == "j1"


@pytest.mark.unit
def test_eval_refuses_a_deployment_never_seen_ready(
    cli_runner: CliRunner,
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
) -> None:
    """Standalone eval does not call a deployment still coming up."""
    _write_tasks(tmp_path, 1)
    Manifest(tmp_path).update(
        provider="fireworks",
        deployment_id="dep1",
        served_model="m#d",
        deployment_ready=False,
        dataset_id="ds1",
        example_ids={"x0": "e0"},
    )
    result = cli_runner.invoke(app, _eval_args(tmp_path))
    assert result.exit_code != 0
    assert "never seen ready" in result.output
    fireworks.chat.assert_not_called()


@pytest.mark.unit
def test_run_reloads_the_manifest_after_build_clears_the_dataset(
    tmp_path: Path,
    patch_config_and_client: tuple[MagicMock, MagicMock],
    fireworks: MagicMock,
) -> None:
    """A rebuild inside ``run`` is followed by a fresh dataset, not the old id."""
    Manifest(tmp_path).update(
        project="p",
        space="s",
        filter="f",
        export={"traces": 1},
        dataset_id="ds-old",
        provider="fireworks",
        trained_model="accounts/acme/models/n",
        train_state="COMPLETED",
    )

    def _build(**_: object) -> None:
        Manifest(tmp_path).update(build={"tasks": 1}, dataset_id=None)

    with (
        patch.object(post_train, "build", side_effect=_build),
        patch.object(post_train, "dataset") as dataset,
        patch.object(post_train, "deploy"),
        patch.object(post_train, "evaluate"),
    ):
        post_train.run.__wrapped__(  # type: ignore[attr-defined]
            **_run_kwargs(tmp_path, provider="fireworks")
        )
    dataset.assert_called_once()
