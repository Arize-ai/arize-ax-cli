"""Tests for integrations CLI commands."""

import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from arize import ApiException, Problem
from arize.integrations.client import IntegrationsClient
from arize.integrations.types import (
    AgentIntegration,
    CreateAwsBedrockAuth,
    IntegrationType,
    LlmIntegrationProvider,
    TriggerIntegrationTestResponse,
    UpdateAgentRequestPresetInput,
)
from pydantic import ValidationError
from typer.testing import CliRunner, Result
from urllib3.exceptions import ProtocolError

from ax.cli import app

# Typer treats GitHub Actions as a terminal even when CliRunner captures output.
runner = CliRunner(env={"TERM": "dumb"})

# ---------------------------------------------------------------------------
# Helpers to build realistic SDK response objects
# ---------------------------------------------------------------------------

_INTEGRATION_ID = "int_test_1"
_CLOUDFLARE_ACCOUNT_ID = "0123456789abcdef0123456789abcdef"


def _make_integration(
    integration_id: str = _INTEGRATION_ID,
    name: str = "My Integration",
    integration_type: str = "LLM",
) -> MagicMock:
    """Build an LlmIntegration/AgentIntegration mock."""
    mock = MagicMock()
    mock.id = integration_id
    mock.name = name
    mock.type = integration_type
    return mock


def _make_list_response(*integrations: MagicMock) -> MagicMock:
    """Build a ListIntegrationsResponse mock."""
    mock = MagicMock()
    mock.integrations = list(integrations)
    mock.pagination.has_more = False
    return mock


# ---------------------------------------------------------------------------
# Shared mock setup
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_client() -> MagicMock:
    """Return a mock ArizeClient with the integrations subclient pre-wired."""
    return MagicMock()


@pytest.fixture
def mock_config() -> MagicMock:
    """Return a mock Config whose output.format is 'json'."""
    config = MagicMock()
    config.output.format = "json"
    return config


def _invoke(
    args: list[str],
    mock_config: MagicMock,
    mock_client: MagicMock,
    cli_input: str | None = None,
) -> Result:
    """Invoke the CLI app with standard mocks."""
    with (
        patch(
            "ax.commands.integrations.make_client",
            return_value=(mock_client, mock_config),
        ),
    ):
        return runner.invoke(app, args, input=cli_input)


@pytest.fixture
def integration_api(mock_client: MagicMock) -> MagicMock:
    """Run real SDK validation against a mock REST transport."""
    with patch("arize._generated.api_client.IntegrationsApi") as api:
        mock_client.integrations = IntegrationsClient(
            sdk_config=MagicMock(), generated_client=MagicMock()
        )
    transport = api.return_value
    transport.list_integrations.side_effect = AssertionError(
        "Invalid update reached name lookup"
    )
    return transport


# ---------------------------------------------------------------------------
# ax integrations list
# ---------------------------------------------------------------------------


class TestListIntegrations:
    """Tests for `ax integrations list`."""

    def test_list_returns_integrations_in_output(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that listed integrations appear in the output."""
        mock_client.integrations.list.return_value = _make_list_response(
            _make_integration(name="Alpha"),
            _make_integration(name="Beta", integration_type="AGENT"),
        )

        result = _invoke(
            ["integrations", "list", "--output", "json"],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        mock_client.integrations.list.assert_called_once()

    def test_list_passes_options_to_sdk(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that --type, --name, --space, --limit, --cursor forward."""
        mock_client.integrations.list.return_value = _make_list_response()

        _invoke(
            [
                "integrations",
                "list",
                "--type",
                "AGENT",
                "--name",
                "openai",
                "--space",
                "sp_abc",
                "--limit",
                "5",
                "--cursor",
                "tok",
            ],
            mock_config,
            mock_client,
        )

        mock_client.integrations.list.assert_called_once_with(
            integration_type=IntegrationType.AGENT,
            provider=None,
            name="openai",
            space="sp_abc",
            limit=5,
            cursor="tok",
        )

    @pytest.mark.parametrize(
        "provider",
        [
            LlmIntegrationProvider.CLOUDFLARE,
            LlmIntegrationProvider.AZURE_OPEN_AI,
        ],
    )
    def test_list_provider_filter_forwarded(
        self,
        provider: LlmIntegrationProvider,
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        """Test that --provider is passed to the SDK as a provider enum."""
        mock_client.integrations.list.return_value = _make_list_response()

        result = _invoke(
            [
                "integrations",
                "list",
                "--type",
                "LLM",
                "--provider",
                provider.value,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        _, kwargs = mock_client.integrations.list.call_args
        assert kwargs["provider"] == provider

    def test_list_defaults_omit_type(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that omitting --type requests the merged multi-type list."""
        mock_client.integrations.list.return_value = _make_list_response()

        _invoke(["integrations", "list"], mock_config, mock_client)

        mock_client.integrations.list.assert_called_once_with(
            integration_type=None,
            provider=None,
            name=None,
            space=None,
            limit=15,
            cursor=None,
        )

    def test_list_rejects_invalid_type(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that an unknown --type value fails argument parsing."""
        result = _invoke(
            ["integrations", "list", "--type", "WEBHOOK"],
            mock_config,
            mock_client,
        )
        assert result.exit_code != 0
        mock_client.integrations.list.assert_not_called()

    def test_list_sdk_error_exits_nonzero(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that an SDK error results in a non-zero exit."""
        mock_client.integrations.list.side_effect = RuntimeError("error")
        result = _invoke(["integrations", "list"], mock_config, mock_client)
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# ax integrations get
# ---------------------------------------------------------------------------


class TestGetIntegration:
    """Tests for `ax integrations get <id>`."""

    def test_get_calls_sdk_with_correct_id(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that the positional ID is forwarded to the SDK."""
        mock_client.integrations.get.return_value = _make_integration()

        _invoke(
            ["integrations", "get", _INTEGRATION_ID],
            mock_config,
            mock_client,
        )

        mock_client.integrations.get.assert_called_once_with(
            integration=_INTEGRATION_ID,
            integration_type=None,
            space=None,
        )

    def test_get_forwards_type_and_space(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that --type and --space are forwarded for name resolution."""
        mock_client.integrations.get.return_value = _make_integration()

        _invoke(
            [
                "integrations",
                "get",
                "my-integration",
                "--type",
                "LLM",
                "--space",
                "sp_abc",
            ],
            mock_config,
            mock_client,
        )

        mock_client.integrations.get.assert_called_once_with(
            integration="my-integration",
            integration_type=IntegrationType.LLM,
            space="sp_abc",
        )

    def test_get_sdk_error_exits_nonzero(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that an SDK error (e.g. 404) results in a non-zero exit."""
        mock_client.integrations.get.side_effect = RuntimeError("Not found")
        result = _invoke(
            ["integrations", "get", _INTEGRATION_ID],
            mock_config,
            mock_client,
        )
        assert result.exit_code != 0


@pytest.mark.parametrize(
    ("success", "error_message", "exit_code"),
    [(True, None, 0), (False, "Provider rejected the test request", 1)],
)
def test_saved_llm_integration_outcome(
    success: bool,
    error_message: str | None,
    exit_code: int,
    mock_config: MagicMock,
    mock_client: MagicMock,
) -> None:
    result_model = TriggerIntegrationTestResponse(
        success=success, error_message=error_message
    )
    mock_client.integrations.test.return_value = result_model

    result = _invoke(
        [
            "integrations",
            "test",
            "my-llm",
            "--space",
            "research",
            "--model",
            "my-model",
            "--output",
            "json",
        ],
        mock_config,
        mock_client,
    )

    assert result.exit_code == exit_code, result.output
    assert json.loads(result.stdout) == result_model.model_dump(
        exclude_none=True
    )
    assert "Unexpected error" not in result.stderr
    mock_client.integrations.test.assert_called_once_with(
        integration="my-llm", space="research", model="my-model"
    )


@pytest.mark.parametrize("model", ["", " \t\n ", "m" * 257])
def test_saved_llm_integration_invalid_model(
    model: str,
    mock_config: MagicMock,
    mock_client: MagicMock,
    integration_api: MagicMock,
) -> None:
    result = _invoke(
        [
            "integrations",
            "test",
            "missing-integration",
            "--space",
            "missing-space",
            "--model",
            model,
        ],
        mock_config,
        mock_client,
    )

    assert result.exit_code == 2, result.output
    assert "model" in result.stderr
    assert not result.stdout
    integration_api.list_integrations.assert_not_called()
    integration_api.test_integration.assert_not_called()


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (ApiException(status=404, reason="Integration not found"), "not found"),
        (ProtocolError("Connection interrupted"), "connection interrupted"),
        (TimeoutError("Request timed out"), "timed out"),
        (json.JSONDecodeError("Invalid JSON", "{", 1), "decode"),
        (
            ValidationError.from_exception_data(
                "TriggerIntegrationTestResponse",
                [{"type": "missing", "loc": ("success",), "input": {}}],
            ),
            "success",
        ),
    ],
)
def test_saved_llm_integration_api_error(
    mock_config: MagicMock,
    mock_client: MagicMock,
    error: Exception,
    detail: str,
) -> None:
    mock_client.integrations.test.side_effect = error
    result = _invoke(
        [
            "integrations",
            "test",
            _INTEGRATION_ID,
            "--space",
            "s",
            "--model",
            "m",
        ],
        mock_config,
        mock_client,
    )

    assert result.exit_code == 4, result.output
    assert not result.stdout
    assert detail in result.stderr.lower()


# ---------------------------------------------------------------------------
# ax integrations create llm
# ---------------------------------------------------------------------------


_API_KEY_ARGS = ["--api-key", "test-key"]
_MODEL_ARGS = [
    "--model-name",
    "model-a",
    "--model-name",
    "model-b",
    "--no-enable-default-models",
]
_MODEL_FIELDS = {
    "model_names": ["model-a", "model-b"],
    "is_default_models_enabled": False,
}
_FUNCTION_OPTION = "--no-function-calling-enabled"
_VERTEX_ARGS = [
    "--gcp-project-id",
    "project",
    "--gcp-location",
    "us-central1",
    "--project-access-label",
    "arize",
]
_VERTEX_FIELDS = {
    "project_id": "project",
    "location": "us-central1",
    "project_access_label": "arize",
}
_BASE_URL = "https://models.example.com"
_BEDROCK_AUTH = {
    "auth_type": "DEFAULT",
    "role_arn": "arn:aws:iam::123:role/arize",
}
_REQUIRED_API_KEY_PROVIDERS = [
    "openai",
    "anthropic",
    "gemini",
    "litellm",
    "fireworks",
    "together-ai",
    "deepseek",
    "typesafe-ai",
    "perplexity",
    "cloudflare",
]


class TestCreateLlmIntegration:
    """Tests for `ax integrations create llm <provider>`."""

    @pytest.mark.parametrize(
        ("provider", "options", "fields"),
        [
            ("openai", _API_KEY_ARGS, {"api_key": "test-key"}),
            (
                "azure-openai",
                [
                    "--base-url",
                    _BASE_URL,
                    "--headers",
                    '{"X-Proxy-Key": "test-value"}',
                    *_MODEL_ARGS,
                    _FUNCTION_OPTION,
                ],
                {
                    "base_url": _BASE_URL,
                    "headers": {"X-Proxy-Key": "test-value"},
                    "function_calling_enabled": False,
                    **_MODEL_FIELDS,
                },
            ),
            (
                "anthropic",
                [*_API_KEY_ARGS, "--base-url", _BASE_URL, _FUNCTION_OPTION],
                {
                    "api_key": "test-key",
                    "base_url": _BASE_URL,
                    "function_calling_enabled": False,
                },
            ),
            ("gemini", _API_KEY_ARGS, {"api_key": "test-key"}),
            (
                "aws-bedrock",
                ["--auth", json.dumps(_BEDROCK_AUTH), *_MODEL_ARGS],
                {
                    "auth": CreateAwsBedrockAuth.from_dict(_BEDROCK_AUTH),
                    **_MODEL_FIELDS,
                },
            ),
            (
                "custom",
                ["--base-url", _BASE_URL, *_MODEL_ARGS],
                {"base_url": _BASE_URL, **_MODEL_FIELDS},
            ),
            ("vertex-ai", _VERTEX_ARGS, _VERTEX_FIELDS),
            (
                "nvidia-nim",
                ["--enable-default-models"],
                {"is_default_models_enabled": True},
            ),
            (
                "litellm",
                [
                    *_API_KEY_ARGS,
                    "--base-url",
                    _BASE_URL,
                    "--headers",
                    '{"X-Proxy-Key": "test-value"}',
                ],
                {
                    "api_key": "test-key",
                    "base_url": _BASE_URL,
                    "headers": {"X-Proxy-Key": "test-value"},
                },
            ),
            (
                "fireworks",
                [*_API_KEY_ARGS, *_MODEL_ARGS],
                {"api_key": "test-key", **_MODEL_FIELDS},
            ),
            ("together-ai", _API_KEY_ARGS, {"api_key": "test-key"}),
            ("deepseek", _API_KEY_ARGS, {"api_key": "test-key"}),
            ("typesafe-ai", _API_KEY_ARGS, {"api_key": "test-key"}),
            ("perplexity", _API_KEY_ARGS, {"api_key": "test-key"}),
            (
                "cloudflare",
                [*_API_KEY_ARGS, "--account-id", _CLOUDFLARE_ACCOUNT_ID],
                {
                    "api_key": "test-key",
                    "account_id": _CLOUDFLARE_ACCOUNT_ID,
                },
            ),
        ],
        ids=lambda value: value if isinstance(value, str) else None,
    )
    def test_create_routes_to_provider_method(
        self,
        provider: str,
        options: list[str],
        fields: dict[str, Any],
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        """Forward the provider options to the matching SDK method."""
        method = getattr(
            mock_client.integrations,
            f"create_{provider.replace('-', '_')}_llm_integration",
        )
        method.return_value = _make_integration()

        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                provider,
                "--name",
                "Demo",
                *options,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        method.assert_called_once_with(name="Demo", **fields)

    @pytest.mark.parametrize(
        ("provider", "options", "required_option"),
        [
            ("openai", [], "--api-key"),
            ("azure-openai", _MODEL_ARGS, "--base-url"),
            ("anthropic", [], "--api-key"),
            ("gemini", [], "--api-key"),
            ("aws-bedrock", [], "--auth"),
            ("custom", [], "--base-url"),
            ("vertex-ai", _VERTEX_ARGS[2:], "--gcp-project-id"),
            (
                "vertex-ai",
                _VERTEX_ARGS[:2] + _VERTEX_ARGS[4:],
                "--gcp-location",
            ),
            ("vertex-ai", _VERTEX_ARGS[:-2], "--project-access-label"),
            ("litellm", ["--base-url", _BASE_URL], "--api-key"),
            ("litellm", _API_KEY_ARGS, "--base-url"),
            ("fireworks", [], "--api-key"),
            ("together-ai", [], "--api-key"),
            ("deepseek", [], "--api-key"),
            ("typesafe-ai", [], "--api-key"),
            ("perplexity", [], "--api-key"),
            (
                "cloudflare",
                ["--account-id", _CLOUDFLARE_ACCOUNT_ID],
                "--api-key",
            ),
            ("cloudflare", _API_KEY_ARGS, "--account-id"),
        ],
    )
    def test_create_requires_provider_options(
        self,
        provider: str,
        options: list[str],
        required_option: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        """Reject missing provider options before calling the SDK."""
        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                provider,
                "--name",
                "Demo",
                *options,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "Missing option" in result.output
        assert required_option in result.output
        assert not mock_client.integrations.mock_calls

    @pytest.mark.parametrize(
        "provider_arg", [["--provider", "OPEN_AI"], ["--provider=OPEN_AI"]]
    )
    def test_legacy_create_syntax_points_to_provider_subcommands(
        self,
        provider_arg: list[str],
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "--name",
                "Demo",
                *provider_arg,
                *_API_KEY_ARGS,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "Select the provider with" in result.output
        assert "<provider>" in result.output
        assert not mock_client.integrations.mock_calls

    def test_create_rejects_options_for_another_provider(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Reject a Cloudflare account ID when creating an OpenAI integration."""
        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "openai",
                "--name",
                "Demo",
                *_API_KEY_ARGS,
                "--account-id",
                _CLOUDFLARE_ACCOUNT_ID,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "No such option" in result.output
        assert "--account-id" in result.output
        assert not mock_client.integrations.mock_calls

    def test_create_reads_custom_auth_and_scopings_files(
        self, tmp_path: Path, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Pass auth and scoping objects loaded from JSON files to the SDK."""
        auth_path = tmp_path / "auth.json"
        auth_path.write_text('{"auth_type": "DEFAULT", "api_key": "test-key"}')
        scopings_path = tmp_path / "scopings.json"
        scopings_path.write_text(
            '[{"organization_id": "org_1", "space_id": "sp_1"}]'
        )
        method = mock_client.integrations.create_custom_llm_integration
        method.return_value = _make_integration()

        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "custom",
                "--name",
                "Demo",
                "--base-url",
                _BASE_URL,
                "--enable-default-models",
                "--auth",
                str(auth_path),
                "--scopings",
                str(scopings_path),
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        fields = method.call_args.kwargs
        assert fields["auth"].to_dict() == {
            "auth_type": "DEFAULT",
            "api_key": "test-key",
        }
        assert [scoping.to_dict() for scoping in fields["scopings"]] == [
            {"organization_id": "org_1", "space_id": "sp_1"}
        ]

    def test_create_rejects_invalid_auth_without_leaking_inputs(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Report invalid auth without printing the generated validation dump."""
        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "aws-bedrock",
                "--name",
                "Demo",
                "--auth",
                '{"auth_type": "UNKNOWN", "api_key": "test-secret"}',
                "--enable-default-models",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "Invalid auth" in result.output
        assert "pydantic.dev" not in result.output
        assert "test-secret" not in result.output
        assert not mock_client.integrations.mock_calls

    @pytest.mark.parametrize(
        ("provider", "options", "error"),
        [
            ("nvidia-nim", [], "at least one model"),
            (
                "cloudflare",
                [*_API_KEY_ARGS, "--account-id", "invalid-account"],
                "account_id",
            ),
        ],
    )
    def test_create_maps_local_sdk_validation_to_usage_error(
        self,
        provider: str,
        options: list[str],
        error: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Report SDK validation failures before making an API request."""
        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                provider,
                "--name",
                "Demo",
                *options,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert error in result.output
        assert "invalid-account" not in result.output
        assert "pydantic.dev" not in result.output
        integration_api.create_integration.assert_not_called()

    def test_create_rejects_invalid_output_before_writing(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Check the output format before creating a remote integration."""
        method = mock_client.integrations.create_openai_llm_integration
        method.return_value = _make_integration()

        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "openai",
                "--name",
                "Demo",
                "--output",
                "invalid",
                *_API_KEY_ARGS,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 5
        assert "Invalid output option" in result.output
        method.assert_not_called()

    @pytest.mark.parametrize(
        ("failure", "detail"),
        [
            pytest.param(
                json.JSONDecodeError("Invalid JSON", "<html>", 0),
                "Invalid JSON",
                id="json",
            ),
            pytest.param(
                ValidationError.from_exception_data(
                    "Integration",
                    [{"type": "string_type", "loc": ("name",), "input": []}],
                ),
                "name: Input should be a valid string",
                id="schema",
            ),
            pytest.param(
                ValueError("Could not configure request"),
                "Could not configure request",
                id="request",
            ),
            pytest.param(
                ValueError(
                    "Invalid header value b'Bearer secret-marker\\nkey'"
                ),
                "Invalid request header value",
                id="invalid-header",
            ),
        ],
    )
    def test_create_reports_non_validation_sdk_failure(
        self,
        failure: ValueError,
        detail: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Report an SDK failure without claiming it reached the server."""
        integration_api.create_integration.side_effect = failure

        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "openai",
                "--name",
                "Demo",
                *_API_KEY_ARGS,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 4, result.output
        assert "Failed to create integration" in result.output
        assert "may have been applied" not in result.output
        assert detail in result.output
        assert "<html>" not in result.output
        assert "input_value" not in result.output
        assert "secret-marker" not in result.output
        integration_api.create_integration.assert_called_once()

    def test_create_sdk_error_exits_nonzero(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Preserve API error formatting for provider-specific creates."""
        mock_client.integrations.create_openai_llm_integration.side_effect = (
            RuntimeError("409")
        )

        result = _invoke(
            [
                "integrations",
                "create",
                "llm",
                "openai",
                "--name",
                "Demo",
                *_API_KEY_ARGS,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 4
        assert "Failed to create integration" in result.output


# ---------------------------------------------------------------------------
# ax integrations create agent
# ---------------------------------------------------------------------------


class TestCreateAgentIntegration:
    """Tests for `ax integrations create agent`."""

    def test_create_agent_sends_scoping_in_request(
        self,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Send the requested visibility through the SDK to the REST API."""
        integration_api.create_integration.return_value.actual_instance = (
            AgentIntegration(id=_INTEGRATION_ID, type="AGENT", name="Demo")
        )

        result = _invoke(
            [
                "integrations",
                "create",
                "agent",
                "--name",
                "Demo",
                "--endpoint",
                "https://agent.example.com/run",
                "--input-schema",
                '{"type": "object"}',
                "--scopings",
                '[{"organization_id": "org_1", "space_id": "sp_1"}]',
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        request = integration_api.create_integration.call_args.kwargs[
            "create_integration_request"
        ]
        assert request.to_dict()["scopings"] == [
            {"organization_id": "org_1", "space_id": "sp_1"}
        ]

    def test_create_agent_maps_flags_to_kwargs(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that agent flags map to the SDK kwargs."""
        mock_client.integrations.create_agent.return_value = _make_integration(
            integration_type="AGENT"
        )

        result = _invoke(
            [
                "integrations",
                "create",
                "agent",
                "--name",
                "my-agent",
                "--endpoint",
                "https://agent.example.com/run",
                "--input-schema",
                json.dumps({"type": "object"}),
                "--description",
                "test agent",
                "--headers",
                json.dumps({"X-Auth": "secret"}),
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        mock_client.integrations.create_agent.assert_called_once_with(
            name="my-agent",
            endpoint="https://agent.example.com/run",
            input_schema={"type": "object"},
            description="test agent",
            headers={"X-Auth": "secret"},
            request_presets=None,
            scopings=None,
        )

    def test_create_agent_parses_request_presets(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that request presets are parsed into typed inputs."""
        mock_client.integrations.create_agent.return_value = _make_integration(
            integration_type="AGENT"
        )

        result = _invoke(
            [
                "integrations",
                "create",
                "agent",
                "--name",
                "my-agent",
                "--endpoint",
                "https://agent.example.com/run",
                "--input-schema",
                json.dumps({"type": "object"}),
                "--request-presets",
                json.dumps(
                    [{"name": "default", "config": {"model": "gpt-4o"}}]
                ),
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        presets = mock_client.integrations.create_agent.call_args.kwargs[
            "request_presets"
        ]
        assert len(presets) == 1
        assert presets[0].name == "default"
        assert presets[0].config == {"model": "gpt-4o"}

    def test_create_agent_requires_input_schema(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that omitting --input-schema fails argument parsing."""
        result = _invoke(
            [
                "integrations",
                "create",
                "agent",
                "--name",
                "my-agent",
                "--endpoint",
                "https://agent.example.com/run",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        mock_client.integrations.create_agent.assert_not_called()

    def test_create_agent_non_array_request_presets_is_usage_error(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that a non-array request_presets fails cleanly."""
        result = _invoke(
            [
                "integrations",
                "create",
                "agent",
                "--name",
                "my-agent",
                "--endpoint",
                "https://agent.example.com/run",
                "--input-schema",
                json.dumps({"type": "object"}),
                "--request-presets",
                json.dumps({"name": "default"}),
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "JSON array" in result.output
        mock_client.integrations.create_agent.assert_not_called()


# ---------------------------------------------------------------------------
# ax integrations update llm
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "provider", "target", "option", "fragment"),
    [
        (
            "create",
            "custom",
            ["--name", "Demo", "--base-url", _BASE_URL],
            "--auth",
            '"client_secret":"secret-marker"',
        ),
        (
            "update",
            "custom",
            [_INTEGRATION_ID],
            "--auth",
            '"client_secret":"secret-marker"',
        ),
        (
            "update",
            "aws-bedrock",
            [_INTEGRATION_ID],
            "--auth",
            '"api_key":"secret-marker"',
        ),
        (
            "update",
            "custom",
            [_INTEGRATION_ID],
            "--headers",
            '"X-Api-Key":"secret-marker"',
        ),
    ],
)
def test_llm_credential_json_errors_hide_input(
    command: str,
    provider: str,
    target: list[str],
    option: str,
    fragment: str,
    mock_config: MagicMock,
    mock_client: MagicMock,
) -> None:
    """Credential fragments mistaken for filenames stay out of CLI errors."""
    result = _invoke(
        ["integrations", command, "llm", provider, *target, option, fragment],
        mock_config,
        mock_client,
    )

    assert result.exit_code == 2
    assert "secret-marker" not in result.output
    assert option in result.output
    assert not mock_client.integrations.mock_calls


class TestUpdateLlmIntegration:
    """Tests for `ax integrations update llm <provider> <name-or-id>`."""

    @pytest.mark.parametrize(
        ("provider", "options", "fields"),
        [
            ("openai", [_FUNCTION_OPTION], {"function_calling_enabled": False}),
            (
                "azure-openai",
                ["--clear-api-key", "--headers", "null", *_MODEL_ARGS],
                {"api_key": None, "headers": None, **_MODEL_FIELDS},
            ),
            (
                "azure-openai",
                ["--clear-model-names", "--enable-default-models"],
                {"model_names": [], "is_default_models_enabled": True},
            ),
            ("anthropic", ["--clear-base-url"], {"base_url": None}),
            ("gemini", _API_KEY_ARGS, {"api_key": "test-key"}),
            (
                "aws-bedrock",
                ["--auth", json.dumps(_BEDROCK_AUTH)],
                {"auth": CreateAwsBedrockAuth.from_dict(_BEDROCK_AUTH)},
            ),
            (
                "custom",
                ["--clear-api-key", "--headers", "null", "--scopings", "[]"],
                {"api_key": None, "headers": None, "scopings": []},
            ),
            ("vertex-ai", _VERTEX_ARGS, _VERTEX_FIELDS),
            (
                "nvidia-nim",
                ["--clear-api-key", "--clear-base-url"],
                {"api_key": None, "base_url": None},
            ),
            ("litellm", ["--base-url", _BASE_URL], {"base_url": _BASE_URL}),
            ("fireworks", _MODEL_ARGS, _MODEL_FIELDS),
            ("together-ai", _API_KEY_ARGS, {"api_key": "test-key"}),
            ("deepseek", _MODEL_ARGS, _MODEL_FIELDS),
            ("typesafe-ai", _API_KEY_ARGS, {"api_key": "test-key"}),
            ("perplexity", _API_KEY_ARGS, {"api_key": "test-key"}),
            (
                "cloudflare",
                ["--account-id", _CLOUDFLARE_ACCOUNT_ID],
                {"account_id": _CLOUDFLARE_ACCOUNT_ID},
            ),
        ],
        ids=lambda value: value if isinstance(value, str) else None,
    )
    def test_update_routes_only_provided_options_to_provider_method(
        self,
        provider: str,
        options: list[str],
        fields: dict[str, Any],
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        """Forward explicit nulls and false and omit other configuration."""
        method = getattr(
            mock_client.integrations,
            f"update_{provider.replace('-', '_')}_llm_integration",
        )
        method.return_value = _make_integration()

        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                provider,
                _INTEGRATION_ID,
                *options,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        method.assert_called_once_with(
            integration=_INTEGRATION_ID, space=None, **fields
        )

    def test_update_forwards_name_and_space(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Allow changes to an integration name with a space lookup filter."""
        method = mock_client.integrations.update_openai_llm_integration
        method.return_value = _make_integration()

        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                "openai",
                "--space",
                "Test space",
                "--name",
                "Renamed",
                "Original",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        method.assert_called_once_with(
            integration="Original", space="Test space", name="Renamed"
        )

    @pytest.mark.parametrize(
        ("provider", "option", "field", "value"),
        [
            ("openai", "--api-key", "api_key", "null"),
            ("custom", "--api-key", "api_key", "null"),
            ("nvidia-nim", "--api-key", "api_key", "  NuLl  "),
            ("anthropic", "--base-url", "base_url", "null"),
            ("litellm", "--base-url", "base_url", " null "),
        ],
    )
    def test_update_passes_literal_null_to_the_sdk(
        self,
        provider: str,
        option: str,
        field: str,
        value: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        method = getattr(
            mock_client.integrations,
            f"update_{provider.replace('-', '_')}_llm_integration",
        )
        method.return_value = _make_integration()

        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                provider,
                _INTEGRATION_ID,
                option,
                value,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        method.assert_called_once_with(
            integration=_INTEGRATION_ID, space=None, **{field: value}
        )

    @pytest.mark.parametrize("provider", _REQUIRED_API_KEY_PROVIDERS)
    def test_update_rejects_blank_required_api_key(
        self,
        provider: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                provider,
                _INTEGRATION_ID,
                "--api-key",
                "  \t",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2, result.output
        assert "api_key" in result.output
        integration_api.list_integrations.assert_not_called()
        integration_api.update_integration.assert_not_called()

    @pytest.mark.parametrize(
        ("provider", "option", "clear"),
        [
            ("azure-openai", "--api-key", "--clear-api-key"),
            ("azure-openai", "--model-name", "--clear-model-names"),
            ("custom", "--api-key", "--clear-api-key"),
            ("anthropic", "--base-url", "--clear-base-url"),
        ],
    )
    def test_update_rejects_replacing_and_clearing_the_same_field(
        self,
        provider: str,
        option: str,
        clear: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                provider,
                _INTEGRATION_ID,
                option,
                "value",
                clear,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2, result.output
        assert f"Use either {option} or {clear}" in result.output
        assert not mock_client.integrations.mock_calls

    @pytest.mark.parametrize(
        "args",
        [
            [_INTEGRATION_ID, "--name", "Renamed"],
            ["--name", "Renamed", _INTEGRATION_ID],
            ["openai", "--name", "Renamed"],
        ],
    )
    def test_legacy_update_syntax_points_to_provider_subcommands(
        self, args: list[str], mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        result = _invoke(
            ["integrations", "update", "llm", *args], mock_config, mock_client
        )

        assert result.exit_code == 2, result.output
        assert "Select the integration's provider with" in result.output
        assert "<provider> <integration>" in result.output
        assert not mock_client.integrations.mock_calls

    @pytest.mark.parametrize(
        "args",
        [
            [_INTEGRATION_ID],
            ["--space", "Test space", _INTEGRATION_ID],
            ["--space=Test space", _INTEGRATION_ID],
        ],
    )
    def test_update_reports_unknown_provider_as_unknown_command(
        self, args: list[str], mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        result = _invoke(
            ["integrations", "update", "llm", "opnai", *args],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2, result.output
        assert "No such command" in result.output
        assert "opnai" in result.output
        assert not mock_client.integrations.mock_calls

    def test_update_requires_scopings_to_be_an_array(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                "openai",
                _INTEGRATION_ID,
                "--scopings",
                "{}",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "--scopings must be a JSON array" in result.output
        assert not mock_client.integrations.mock_calls

    @pytest.mark.parametrize(
        "detail", ["provider is immutable", "invalid API key"]
    )
    def test_update_explains_provider_mismatch_without_masking_other_errors(
        self, detail: str, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        problem = ApiException(status=422, reason="Unprocessable Entity")
        problem.body = json.dumps({"detail": detail})
        mock_client.integrations.update_openai_llm_integration.side_effect = (
            problem
        )

        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                "openai",
                _INTEGRATION_ID,
                "--name",
                "Renamed",
            ],
            mock_config,
            mock_client,
        )

        if detail == "provider is immutable":
            assert result.exit_code == 2
            assert "different provider" in result.output
            assert "subcommand" in result.output
        else:
            assert result.exit_code == 4
            assert "422" in result.output
            assert "different provider" not in result.output

    @pytest.mark.parametrize(
        "foreign_option", ["--account-id", "--provider", "--base-url"]
    )
    def test_update_rejects_unsupported_options(
        self,
        foreign_option: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        """Reject generic and provider-specific options that do not apply."""
        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                "openai",
                _INTEGRATION_ID,
                foreign_option,
                "value",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "No such option" in result.output
        assert foreign_option in result.output
        assert not mock_client.integrations.mock_calls

    def test_update_requires_at_least_one_change(
        self,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Reject an empty update even when a space lookup filter is present."""
        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                "openai",
                _INTEGRATION_ID,
                "--space",
                "Test space",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "At least one field must be provided" in result.output
        integration_api.list_integrations.assert_not_called()
        integration_api.update_integration.assert_not_called()

    def test_update_sdk_error_exits_nonzero(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Preserve API error formatting for provider-specific updates."""
        mock_client.integrations.update_openai_llm_integration.side_effect = (
            RuntimeError("404")
        )

        result = _invoke(
            [
                "integrations",
                "update",
                "llm",
                "openai",
                _INTEGRATION_ID,
                *_API_KEY_ARGS,
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 4
        assert "Failed to update integration" in result.output


# ---------------------------------------------------------------------------
# ax integrations update agent
# ---------------------------------------------------------------------------


class TestUpdateAgentIntegration:
    """Tests for `ax integrations update agent <id>`."""

    def test_update_agent_sends_only_present_fields(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test agent updates map only provided flags to kwargs."""
        mock_client.integrations.update_agent.return_value = _make_integration(
            integration_type="AGENT"
        )

        result = _invoke(
            [
                "integrations",
                "update",
                "agent",
                "my-agent",
                "--endpoint",
                "https://agent.example.com/v2/run",
                "--space",
                "sp_abc",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        mock_client.integrations.update_agent.assert_called_once_with(
            integration="my-agent",
            space="sp_abc",
            endpoint="https://agent.example.com/v2/run",
        )

    def test_update_agent_parses_request_presets(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that replacement presets are parsed into typed inputs."""
        mock_client.integrations.update_agent.return_value = _make_integration(
            integration_type="AGENT"
        )

        result = _invoke(
            [
                "integrations",
                "update",
                "agent",
                _INTEGRATION_ID,
                "--request-presets",
                json.dumps(
                    [{"name": "default", "config": {"model": "gpt-4o"}}]
                ),
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        presets = mock_client.integrations.update_agent.call_args.kwargs[
            "request_presets"
        ]
        assert len(presets) == 1
        assert isinstance(presets[0], UpdateAgentRequestPresetInput)
        assert presets[0].name == "default"

    def test_update_agent_input_schema_parsed(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that --input-schema is parsed into a dict kwarg."""
        mock_client.integrations.update_agent.return_value = _make_integration(
            integration_type="AGENT"
        )

        _invoke(
            [
                "integrations",
                "update",
                "agent",
                _INTEGRATION_ID,
                "--input-schema",
                json.dumps({"type": "object"}),
            ],
            mock_config,
            mock_client,
        )

        mock_client.integrations.update_agent.assert_called_once_with(
            integration=_INTEGRATION_ID,
            space=None,
            input_schema={"type": "object"},
        )

    def test_update_agent_non_array_request_presets_is_usage_error(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that a non-array request_presets fails cleanly on update."""
        result = _invoke(
            [
                "integrations",
                "update",
                "agent",
                _INTEGRATION_ID,
                "--request-presets",
                json.dumps({"name": "default"}),
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        assert "JSON array" in result.output
        mock_client.integrations.update_agent.assert_not_called()

    def test_update_agent_unknown_flag_is_usage_error(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that an unknown flag fails loudly."""
        result = _invoke(
            [
                "integrations",
                "update",
                "agent",
                _INTEGRATION_ID,
                "--endpont",
                "https://x",
            ],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        mock_client.integrations.update_agent.assert_not_called()

    def test_update_agent_empty_is_usage_error(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that a no-field update fails without calling the SDK."""
        result = _invoke(
            ["integrations", "update", "agent", _INTEGRATION_ID],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 2
        mock_client.integrations.update_agent.assert_not_called()


# ---------------------------------------------------------------------------
# ax integrations delete
# ---------------------------------------------------------------------------


class TestDeleteIntegration:
    """Tests for `ax integrations delete <id>`."""

    def test_delete_with_force_skips_confirmation(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that --force deletes without prompting."""
        result = _invoke(
            ["integrations", "delete", _INTEGRATION_ID, "--force"],
            mock_config,
            mock_client,
        )

        assert result.exit_code == 0, result.output
        mock_client.integrations.delete.assert_called_once_with(
            integration=_INTEGRATION_ID,
            integration_type=None,
            space=None,
        )

    def test_delete_forwards_type_and_space(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that --type and --space are forwarded for name resolution."""
        _invoke(
            [
                "integrations",
                "delete",
                "my-agent",
                "--type",
                "AGENT",
                "--space",
                "sp_abc",
                "--force",
            ],
            mock_config,
            mock_client,
        )

        mock_client.integrations.delete.assert_called_once_with(
            integration="my-agent",
            integration_type=IntegrationType.AGENT,
            space="sp_abc",
        )

    def test_delete_confirmation_yes_deletes(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that answering yes at the prompt deletes."""
        result = _invoke(
            ["integrations", "delete", _INTEGRATION_ID],
            mock_config,
            mock_client,
            cli_input="y\n",
        )

        assert result.exit_code == 0, result.output
        mock_client.integrations.delete.assert_called_once()

    def test_delete_confirmation_no_aborts(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that answering no at the prompt aborts the deletion."""
        result = _invoke(
            ["integrations", "delete", _INTEGRATION_ID],
            mock_config,
            mock_client,
            cli_input="n\n",
        )

        assert result.exit_code == 0, result.output
        mock_client.integrations.delete.assert_not_called()

    def test_delete_sdk_error_exits_nonzero(
        self, mock_config: MagicMock, mock_client: MagicMock
    ) -> None:
        """Test that an SDK error results in a non-zero exit."""
        mock_client.integrations.delete.side_effect = RuntimeError("404")
        result = _invoke(
            ["integrations", "delete", _INTEGRATION_ID, "--force"],
            mock_config,
            mock_client,
        )
        assert result.exit_code != 0


class TestEvaluatorIntegrations:
    """Exercise evaluator integration commands with the SDK request models."""

    endpoint = "https://quality.example.com/score"
    integration_id = "UmVtb3RlRW5kcG9pbnRJbnRlZ3JhdGlvbjoxMjM="
    name = "quality"
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"score": {"type": "number"}},
    }

    create = ("create", "evaluator", "--name", name, "--endpoint", endpoint)
    update = ("update", "evaluator", integration_id)

    @pytest.fixture
    def evaluator_result(self) -> MagicMock:
        """Return the masked evaluator shape available from the API."""
        integration = _make_integration(
            self.integration_id, self.name, "EVALUATOR"
        )
        integration.model_dump.return_value = {
            "id": self.integration_id,
            "type": "EVALUATOR",
            "name": self.name,
            "config": {
                "endpoint": self.endpoint,
                "input_schema": self.schema,
                "has_headers": True,
            },
        }
        return integration

    def test_create(
        self,
        tmp_path: Path,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
        evaluator_result: MagicMock,
    ) -> None:
        """Read a schema file, pass write-only headers, and emit JSON."""
        schema_file = tmp_path / "schema.json"
        schema_file.write_text(json.dumps(self.schema))
        integration_api.create_integration.return_value.actual_instance = (
            evaluator_result
        )
        result = _invoke(
            [
                "integrations",
                *self.create,
                "--input-schema",
                str(schema_file),
                "--description",
                "Quality score",
                "--headers",
                '{"Authorization":"secret-marker"}',
                "--scopings",
                "[]",
                "--output",
                "json",
            ],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 0, result.output
        integration_api.create_integration.assert_called_once()
        request = integration_api.create_integration.call_args.kwargs[
            "create_integration_request"
        ].to_dict()
        assert request == {
            "type": "EVALUATOR",
            "name": self.name,
            "description": "Quality score",
            "scopings": [],
            "config": {
                "endpoint": self.endpoint,
                "input_schema": self.schema,
                "headers": {"Authorization": "secret-marker"},
            },
        }
        assert (
            json.loads(result.stdout)
            == evaluator_result.model_dump.return_value
        )
        assert "secret-marker" not in result.output

    @pytest.mark.parametrize(
        ("flags", "patch_body"),
        [
            (["--name", "new"], {"name": "new"}),
            (
                [
                    "--description",
                    "New description",
                    "--headers",
                    '{"X-Key":"secret-marker"}',
                    "--endpoint",
                    endpoint,
                    "--input-schema",
                    json.dumps(schema),
                ],
                {
                    "description": "New description",
                    "config": {
                        "headers": {"X-Key": "secret-marker"},
                        "endpoint": endpoint,
                        "input_schema": schema,
                    },
                },
            ),
            (
                [
                    "--clear-description",
                    "--headers",
                    "null",
                    "--scopings",
                    "[]",
                ],
                {
                    "description": None,
                    "config": {"headers": None},
                    "scopings": [],
                },
            ),
            (["--headers", "{}"], {"config": {"headers": {}}}),
        ],
    )
    def test_update(
        self,
        flags: list[str],
        patch_body: dict[str, Any],
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
        evaluator_result: MagicMock,
    ) -> None:
        """Send the requested patch and render the masked response."""
        integration_api.update_integration.return_value.actual_instance = (
            evaluator_result
        )
        result = _invoke(
            [
                "integrations",
                *self.update,
                *flags,
                "--output",
                "json",
            ],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 0, result.output
        integration_api.update_integration.assert_called_once()
        kwargs = integration_api.update_integration.call_args.kwargs
        assert kwargs["integration_id"] == self.integration_id
        assert kwargs["update_integration_request"].to_dict() == {
            "type": "EVALUATOR",
            **patch_body,
        }
        assert (
            json.loads(result.stdout)
            == evaluator_result.model_dump.return_value
        )
        assert "secret-marker" not in result.output

    @pytest.mark.parametrize(
        ("command", "sdk_method"),
        [
            (["list"], "list"),
            (["get", name], "get"),
            (["delete", name, "--force"], "delete"),
        ],
    )
    def test_select_evaluator_type(
        self,
        command: list[str],
        sdk_method: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
    ) -> None:
        """Accept the explicit evaluator type on each shared command."""
        result = _invoke(
            ["integrations", *command, "--type", "EVALUATOR", "--space", "qa"],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 0, result.output
        method = getattr(mock_client.integrations, sdk_method)
        method.assert_called_once()
        assert (
            method.call_args.kwargs["integration_type"]
            == IntegrationType.EVALUATOR
        )
        assert method.call_args.kwargs["space"] == "qa"

    @pytest.mark.parametrize(
        ("command", "detail"),
        [
            ([*update], "at least one field"),
            (
                [
                    *update,
                    "--description",
                    "",
                    "--clear-description",
                ],
                "--clear-description",
            ),
            (
                [
                    *create,
                    "--input-schema",
                    "[]",
                ],
                "JSON object",
            ),
            (
                [
                    *update,
                    "--headers",
                    '"Authorization":"secret-marker"',
                ],
                "JSON object",
            ),
            (
                [
                    *create,
                    "--input-schema",
                    "{}",
                    "--headers",
                    '{"Authorization":["secret-marker"]}',
                ],
                "headers",
            ),
            (
                [
                    *update,
                    "--headers",
                    '{"Authorization":["secret-marker"]}',
                ],
                "headers",
            ),
        ],
    )
    def test_invalid_input(
        self,
        command: list[str],
        detail: str,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Reject invalid input before transport and protect header values."""
        result = _invoke(["integrations", *command], mock_config, mock_client)
        assert result.exit_code == 2, result.output
        assert detail in result.output
        assert "secret-marker" not in result.output
        assert integration_api.mock_calls == []

    @pytest.mark.parametrize(
        "command",
        [
            [
                *create,
                "--input-schema",
                "{}",
            ],
            [*update, "--description", "new"],
        ],
    )
    def test_invalid_output_skips_mutation(
        self,
        command: list[str],
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Report an invalid destination before issuing a write."""
        result = _invoke(
            ["integrations", *command, "--output", "invalid"],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 5
        assert "Invalid output option" in result.output
        assert integration_api.mock_calls == []

    def test_update_resolves_evaluator_name(
        self,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
        evaluator_result: MagicMock,
    ) -> None:
        integration_api.list_integrations.side_effect = None
        integration_api.list_integrations.return_value.integrations = [
            MagicMock(actual_instance=evaluator_result)
        ]
        integration_api.update_integration.return_value.actual_instance = (
            evaluator_result
        )
        result = _invoke(
            [
                "integrations",
                "update",
                "evaluator",
                self.name,
                "--space",
                "qa",
                "--name",
                "new",
            ],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 0, result.output
        lookup = integration_api.list_integrations.call_args.kwargs
        assert (lookup["type"], lookup["name"], lookup["space_name"]) == (
            IntegrationType.EVALUATOR,
            self.name,
            "qa",
        )
        assert (
            integration_api.update_integration.call_args.kwargs[
                "integration_id"
            ]
            == self.integration_id
        )

    @pytest.mark.parametrize(
        ("error", "detail"),
        [
            (ProtocolError("Connection interrupted"), "connection interrupted"),
            (TimeoutError("Request timed out"), "timed out"),
            (json.JSONDecodeError("Invalid JSON", "{", 1), "decode"),
            (
                ValidationError.from_exception_data(
                    "EvaluatorIntegration",
                    [{"type": "missing", "loc": ("id",), "input": {}}],
                ),
                "id",
            ),
        ],
    )
    def test_evaluator_response_and_transport_errors(
        self,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
        error: Exception,
        detail: str,
    ) -> None:
        integration_api.update_integration.side_effect = error
        result = _invoke(
            ["integrations", *self.update, "--description", "new"],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 4, result.output
        assert detail in result.stderr.lower()
        assert not result.stdout

    def test_feature_gate_error(
        self,
        mock_config: MagicMock,
        mock_client: MagicMock,
        integration_api: MagicMock,
    ) -> None:
        """Preserve the API's forbidden response."""
        integration_api.create_integration.side_effect = ApiException(
            status=403,
            reason="Forbidden",
            data=Problem(
                status=403,
                title="Forbidden",
                detail="Remote evaluators are disabled.",
            ),
        )
        result = _invoke(
            [
                "integrations",
                *self.create,
                "--input-schema",
                "{}",
                "--headers",
                '{"Authorization":"secret-marker"}',
            ],
            mock_config,
            mock_client,
        )
        assert result.exit_code == 4, result.output
        assert "403" in result.output
        assert "Remote evaluators are disabled." in result.output
        assert "secret-marker" not in result.output
