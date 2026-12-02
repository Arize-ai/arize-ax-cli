"""Unit tests for the Fireworks REST client with mocked HTTP."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from ax.post_train.fireworks import (
    FireworksClient,
    FireworksError,
    FireworksProvider,
    TrainingFailed,
    estimate_sft_cost,
    resolve_api_key,
)


def _response(status: int, payload: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.content = b"{}" if payload is not None else b""
    resp.json.return_value = payload or {}
    resp.text = str(payload)
    return resp


@pytest.fixture
def client() -> tuple[FireworksClient, MagicMock]:
    """A client with a mocked session and a fixed account."""
    with patch("ax.post_train.fireworks.requests.Session") as session_cls:
        session = session_cls.return_value
        session.request.return_value = _response(
            200, {"accounts": [{"name": "accounts/acme"}]}
        )
        fw = FireworksClient("fw_test")
    return fw, session


@pytest.mark.unit
def test_resolve_api_key_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment variable wins over the profile value."""
    monkeypatch.setenv("FIREWORKS_API_KEY", "env-key")
    assert resolve_api_key("profile-key") == "env-key"
    monkeypatch.delenv("FIREWORKS_API_KEY")
    assert resolve_api_key("profile-key") == "profile-key"
    with pytest.raises(FireworksError):
        resolve_api_key(None)


@pytest.mark.unit
def test_account_resolved_from_key(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """The first account the key can see becomes the default."""
    fw, _ = client
    assert fw.account == "acme"


@pytest.mark.unit
def test_match_shapes_prefers_h_class(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """Shapes sort by accelerator count, then H-class before B-class."""
    fw, session = client
    session.request.return_value = _response(
        200,
        {
            "deploymentShapeVersions": [
                {
                    "name": "b200",
                    "snapshot": {
                        "acceleratorType": "NVIDIA_B200_180GB",
                        "acceleratorCount": 1,
                    },
                },
                {
                    "name": "h200",
                    "snapshot": {
                        "acceleratorType": "NVIDIA_H200_141GB",
                        "acceleratorCount": 1,
                    },
                },
            ]
        },
    )
    shapes = fw.match_shapes("accounts/acme/models/m")
    assert [s["name"] for s in shapes] == ["h200", "b200"]
    body = session.request.call_args.kwargs["json"]
    assert body == {
        "createDeploymentRequest": {
            "deployment": {"baseModel": "accounts/acme/models/m"}
        }
    }


@pytest.mark.unit
def test_create_sft_job_body(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """The SFT job request carries the LoRA and context settings."""
    fw, session = client
    session.request.return_value = _response(
        200, {"name": "accounts/acme/supervisedFineTuningJobs/j1"}
    )
    job = fw.create_sft_job(
        base_model="accounts/fireworks/models/qwen3p5-9b",
        dataset="accounts/acme/datasets/d",
        output_model="m",
        epochs=1,
    )
    assert job["name"].endswith("/j1")
    body = session.request.call_args.kwargs["json"]
    assert body["loraRank"] == 16
    assert body["maxContextLength"] == 32768


@pytest.mark.unit
def test_http_error_raises(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """Non-2xx responses surface as FireworksError with the body."""
    fw, session = client
    session.request.return_value = _response(412, {"error": "suspended"})
    with pytest.raises(FireworksError, match="412"):
        fw.get_sft_job("j1")


@pytest.mark.unit
def test_delete_deployment_ignores_checks(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """Deletes pass ignoreChecks so recent traffic does not block them."""
    fw, session = client
    session.request.return_value = _response(200, None)
    fw.delete_deployment("dep")
    assert session.request.call_args.kwargs["params"] == {
        "ignoreChecks": "true"
    }


@pytest.mark.unit
def test_create_dataset_uploads_file(
    client: tuple[FireworksClient, MagicMock], tmp_path: Path
) -> None:
    """Dataset creation issues create, upload, and validate calls."""
    fw, session = client
    session.request.return_value = _response(200, {})
    path = tmp_path / "sft.jsonl"
    path.write_text('{"messages": []}\n')
    name = fw.create_dataset("d1", path)
    assert name == "accounts/acme/datasets/d1"
    paths = [c.args[1] for c in session.request.call_args_list[1:]]
    assert paths == [
        "https://api.fireworks.ai/v1/accounts/acme/datasets",
        "https://api.fireworks.ai/v1/accounts/acme/datasets/d1:upload",
        "https://api.fireworks.ai/v1/accounts/acme/datasets/d1:validateUpload",
    ]


@pytest.mark.unit
def test_estimate_sft_cost() -> None:
    """Cost estimate follows the published per-token rate."""
    assert estimate_sft_cost(20_000_000, 2) == pytest.approx(20.0)


@pytest.mark.unit
def test_wait_sft_job_raises_on_failed_state(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """A FAILED or CANCELLED job raises with the status message."""
    fw, session = client
    session.request.return_value = _response(
        200,
        {"state": "JOB_STATE_FAILED", "status": {"message": "oom"}},
    )
    with pytest.raises(TrainingFailed, match="JOB_STATE_FAILED: oom"):
        fw.wait_sft_job("j1", poll_s=0)
    session.request.return_value = _response(
        200, {"state": "JOB_STATE_DELETED"}
    )
    with pytest.raises(TrainingFailed, match="JOB_STATE_DELETED"):
        fw.wait_sft_job("j1", poll_s=0)


@pytest.mark.unit
def test_create_dataset_tolerates_existing_by_status(
    client: tuple[FireworksClient, MagicMock], tmp_path: Path
) -> None:
    """A 409 on create is treated as 'already exists'; other errors raise."""
    fw, session = client
    path = tmp_path / "sft.jsonl"
    path.write_text("{}\n")
    session.request.side_effect = [
        _response(409, {"error": "exists"}),
        _response(200, {}),
        _response(200, {}),
    ]
    assert fw.create_dataset("d1", path).endswith("/d1")
    session.request.side_effect = [_response(500, {"error": "boom"})]
    with pytest.raises(FireworksError) as err:
        fw.create_dataset("d2", path)
    assert err.value.status == 500


@pytest.mark.unit
def test_request_exception_becomes_fireworks_error(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """A connection failure is a transient FireworksError, not a bare crash."""
    fw, session = client
    session.request.side_effect = requests.ConnectionError("reset")
    with pytest.raises(FireworksError, match="reset") as err:
        fw.get_sft_job("j1")
    assert err.value.transient


@pytest.mark.unit
def test_wait_sft_job_retries_transient_poll_errors(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """Blips and 5xx responses are retried; a 4xx stops the poll."""
    fw, session = client
    session.request.side_effect = [
        requests.ConnectionError("blip"),
        _response(503, {"error": "busy"}),
        _response(429, {"error": "slow down"}),
        _response(200, {"state": "JOB_STATE_COMPLETED"}),
    ]
    with patch("ax.post_train.fireworks.time.sleep"):
        job = fw.wait_sft_job("j1", poll_s=0)
    assert job["state"] == "JOB_STATE_COMPLETED"
    session.request.side_effect = [_response(404, {"error": "gone"})]
    with pytest.raises(FireworksError, match="404"):
        fw.wait_sft_job("j1", poll_s=0)


@pytest.mark.unit
def test_provider_resume_train_waits_for_recorded_job(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """Resume polls the recorded job and reports a usable model when done."""
    fw, session = client
    provider = FireworksProvider(fw)
    assert provider.resume_train({}, on_progress=lambda _: None) is None
    session.request.return_value = _response(
        200, {"state": "JOB_STATE_COMPLETED"}
    )
    result = provider.resume_train(
        {"fireworks_job": "j1", "fireworks_output_model": "m"},
        on_progress=lambda _: None,
    )
    assert result is not None
    assert result.completed
    assert result.model == "accounts/acme/models/m"


@pytest.mark.unit
def test_provider_train_refuses_new_managed_jobs(
    client: tuple[FireworksClient, MagicMock], tmp_path: Path
) -> None:
    """Managed SFT takes no new jobs, so train fails before any upload."""
    fw, session = client
    session.request.reset_mock()
    with pytest.raises(FireworksError, match="no longer accepts new jobs"):
        FireworksProvider(fw).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )
    session.request.assert_not_called()


@pytest.mark.unit
def test_deploy_records_the_resource_name_before_waiting(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """The account-qualified deployment name is recorded before the poll."""
    fw, session = client
    session.request.side_effect = [
        _response(200, {"deploymentShapeVersions": [{"name": "shape"}]}),
        _response(200, {"name": "accounts/acme/deployments/dep1"}),
        _response(200, {"state": "READY"}),
    ]
    recorded: list[dict] = []
    result = FireworksProvider(fw).deploy(
        "accounts/acme/models/m",
        deployment_id=None,
        ids={},
        on_progress=lambda _: None,
        record=lambda **ids: recorded.append(ids),
    )
    create_body = session.request.call_args_list[2].kwargs["json"]
    assert "expireTime" not in create_body
    assert recorded == [
        {
            "deployment_id": "dep1",
            "served_model": "accounts/acme/models/m#accounts/acme/deployments/dep1",
            "fireworks_deployment": "accounts/acme/deployments/dep1",
        }
    ]
    assert result.served_model.endswith("#accounts/acme/deployments/dep1")


@pytest.mark.unit
def test_undeploy_refuses_a_deployment_from_another_account(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """A manifest from account A must not delete a same-named deployment in B."""
    fw, session = client
    session.request.reset_mock()
    with pytest.raises(FireworksError, match="belongs to account other"):
        FireworksProvider(fw).undeploy(
            "dep1", {"fireworks_deployment": "accounts/other/deployments/dep1"}
        )
    session.request.assert_not_called()


@pytest.mark.unit
def test_wait_deployment_retries_transient_poll_errors(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """One bad poll does not fail a deployment that is still coming up."""
    fw, session = client
    session.request.side_effect = [
        requests.ConnectionError("blip"),
        _response(503, {"error": "busy"}),
        _response(429, {"error": "slow down"}),
        _response(200, {"state": "READY"}),
    ]
    with patch("ax.post_train.fireworks.time.sleep"):
        dep = fw.wait_deployment("dep1", poll_s=0)
    assert dep["state"] == "READY"
    session.request.side_effect = [_response(403, {"error": "no"})]
    with pytest.raises(FireworksError, match="403"):
        fw.wait_deployment("dep1", poll_s=0)


@pytest.mark.unit
def test_undeploy_treats_a_missing_deployment_as_gone(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """A 404 on delete means nothing is billing; other errors still raise."""
    fw, session = client
    session.request.return_value = _response(404, {"error": "not found"})
    FireworksProvider(fw).undeploy("dep1", {})
    session.request.return_value = _response(500, {"error": "boom"})
    with pytest.raises(FireworksError, match="500"):
        FireworksProvider(fw).undeploy("dep1", {})


@pytest.mark.unit
def test_resume_deploy_waits_for_the_recorded_deployment(
    client: tuple[FireworksClient, MagicMock],
) -> None:
    """Resuming polls the recorded deployment and creates nothing."""
    fw, session = client
    session.request.reset_mock()
    session.request.return_value = _response(200, {"state": "READY"})
    result = FireworksProvider(fw).resume_deploy(
        {
            "deployment_id": "dep1",
            "served_model": "m#accounts/acme/deployments/dep1",
            "fireworks_deployment": "accounts/acme/deployments/dep1",
        },
        on_progress=lambda _: None,
        record=lambda **_: None,
    )
    assert result.deployment_id == "dep1"
    assert [c.args[0] for c in session.request.call_args_list] == ["GET"]
