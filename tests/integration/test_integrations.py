"""Live CLI tests for integrations."""

import json
import os
from uuid import uuid4

import pytest

from tests.integration.conftest import ax, ax_json

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("model_variable", "success", "exit_code"),
    [
        ("ARIZE_TEST_INTEGRATION_MODEL", True, 0),
        ("ARIZE_TEST_INTEGRATION_REJECTED_MODEL", False, 1),
    ],
)
def test_saved_integration(
    test_space_id: str, model_variable: str, success: bool, exit_code: int
) -> None:
    """Check the saved test integration with an accepted or rejected model."""
    integration = os.environ.get("ARIZE_TEST_INTEGRATION")
    model = os.environ.get(model_variable)
    if not integration or not model:
        pytest.skip(f"Set ARIZE_TEST_INTEGRATION and {model_variable}")

    result = ax(
        "integrations",
        "test",
        integration,
        "--space",
        test_space_id,
        "--model",
        model,
        "--output",
        "json",
    )

    assert result.returncode == exit_code, result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["success"] is success
    if success:
        assert outcome.get("error_message") is None
    else:
        assert outcome["error_message"]


def test_evaluator_integration_lifecycle() -> None:
    """Exercise remote evaluator management on an opted-in account."""
    endpoint = os.environ.get("ARIZE_TEST_EVALUATOR_INTEGRATION_ENDPOINT")
    if not endpoint:
        pytest.skip("Set ARIZE_TEST_EVALUATOR_INTEGRATION_ENDPOINT")

    name = f"ax-test-evaluator-{uuid4().hex}"
    created = ax_json(
        "integrations",
        "create",
        "evaluator",
        "--name",
        name,
        "--endpoint",
        endpoint,
        "--input-schema",
        '{"type":"object"}',
    )
    integration_id = created["id"]
    try:
        explicit = ax_json(
            "integrations", "list", "--type", "EVALUATOR", "--name", name
        )
        assert [item["id"] for item in explicit["integrations"]] == [
            integration_id
        ]
        assert not ax_json("integrations", "list", "--name", name)[
            "integrations"
        ]
        fetched = ax_json("integrations", "get", name, "--type", "EVALUATOR")
        assert fetched["id"] == integration_id
        updated = ax_json(
            "integrations",
            "update",
            "evaluator",
            name,
            "--description",
            "Updated by CLI",
        )
        assert updated["id"] == integration_id
        assert updated["description"] == "Updated by CLI"
    finally:
        deleted = ax("integrations", "delete", integration_id, "--force")
        assert deleted.returncode == 0, deleted.stderr
    missing = ax("integrations", "get", integration_id)
    assert missing.returncode == 4, missing.stderr
    assert "not found" in missing.stderr.lower()
