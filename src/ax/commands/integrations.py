"""Integration management commands."""

import json
from collections.abc import Callable
from typing import (
    Annotated,
    Any,
    TypedDict,
    TypeVar,
    Unpack,
)

import typer
from arize import AmbiguousNameError, ApiException, NotFoundError, Problem
from arize.integrations.types import (
    AgentIntegration,
    CreateAgentRequestPresetInput,
    CreateAwsBedrockAuth,
    CreateCustomAuth,
    IntegrationScopingRequest,
    IntegrationType,
    IntegrationValidationError,
    LlmIntegration,
    LlmIntegrationProvider,
    UpdateAgentRequestPresetInput,
)
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from typer.core import TyperGroup, TyperOption
from urllib3.exceptions import HTTPError

from ax.core.client_factory import make_client
from ax.core.decorators import handle_errors
from ax.core.error_formatter import format_validation_error
from ax.core.exceptions import (
    APIError,
    APIResponseError,
    UsageError,
)
from ax.core.output import output_data
from ax.utils.console import (
    confirm,
    info,
    setup_logging,
    spinner,
    warning,
)
from ax.utils.file_io import parse_output_option
from ax.utils.json_source import load_json

# Create integrations subcommand app
app = typer.Typer(
    name="integrations",
    help="Manage LLM, agent, and evaluator integrations",
    no_args_is_help=True,
    context_settings={"help_option_names": ["--help", "-h"]},
)

_T = TypeVar("_T")

# ---------------------------------------------------------------------------
# Shared option types
# ---------------------------------------------------------------------------

NameOrIdArg = Annotated[str, typer.Argument(help="Integration name or ID")]
SpaceOpt = Annotated[
    str | None,
    typer.Option(
        "--space",
        "-s",
        help="Space name or ID (optional visibility filter)",
    ),
]
ScopingsOpt = Annotated[
    str | None,
    typer.Option(
        "--scopings",
        help=(
            "Visibility scoping rules as a JSON array or path to a JSON file. "
            "Replaces all existing scopings. "
            'e.g. \'[{"organization_id": "org_1", "space_id": "sp_1"}]\''
        ),
    ),
]
HeadersOpt = Annotated[
    str | None,
    typer.Option(
        "--headers",
        help=(
            "Custom headers as a JSON object or path to a JSON file, "
            'e.g. \'{"X-Api-Key": "secret"}\'.'
        ),
    ),
]
ClearableHeadersOpt = Annotated[
    str | None,
    typer.Option(
        "--headers",
        help="Replacement headers as a JSON object or JSON file. Pass 'null' to clear.",
    ),
]
OutputOpt = Annotated[
    str,
    typer.Option(
        "--output",
        "-o",
        help="Output format (table, json, csv, parquet) or file path",
    ),
]
VerboseOpt = Annotated[
    bool,
    typer.Option("--verbose", "-v", help="Enable verbose logs"),
]


CreateNameOpt = Annotated[
    str,
    typer.Option(
        "--name",
        "-n",
        help="Integration name (must be unique within the account)",
    ),
]
NewNameOpt = Annotated[
    str | None,
    typer.Option("--name", "-n", help="New integration name"),
]
ApiKeyOpt = Annotated[
    str,
    typer.Option("--api-key", help="API key (write-only)"),
]
OptionalApiKeyOpt = Annotated[
    str | None,
    typer.Option("--api-key", help="API key (write-only)"),
]
ClearApiKeyOpt = Annotated[
    bool,
    typer.Option("--clear-api-key", help="Remove the stored API key"),
]
BaseUrlOpt = Annotated[
    str,
    typer.Option("--base-url", help="Endpoint URL (HTTPS)"),
]
OptionalBaseUrlOpt = Annotated[
    str | None,
    typer.Option("--base-url", help="Endpoint URL (HTTPS)"),
]
ClearBaseUrlOpt = Annotated[
    bool,
    typer.Option(
        "--clear-base-url", help="Use the provider's default endpoint"
    ),
]
ModelNamesOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--model-name", help="Custom model name (repeat for multiple)"
    ),
]
ClearModelNamesOpt = Annotated[
    bool,
    typer.Option("--clear-model-names", help="Remove all custom model names"),
]
DefaultModelsOpt = Annotated[
    bool | None,
    typer.Option(
        "--enable-default-models/--no-enable-default-models",
        help="Enable Arize's default model catalog",
    ),
]
FunctionCallingOpt = Annotated[
    bool | None,
    typer.Option(
        "--function-calling-enabled/--no-function-calling-enabled",
        help="Enable function/tool calling",
    ),
]
BedrockAuthOpt = Annotated[
    str,
    typer.Option(
        "--auth",
        help="AWS Bedrock auth as a JSON object or path to a JSON file",
    ),
]
OptionalBedrockAuthOpt = Annotated[
    str | None,
    typer.Option(
        "--auth",
        help="Replacement AWS Bedrock auth as a JSON object or path to a JSON file",
    ),
]
CustomAuthOpt = Annotated[
    str | None,
    typer.Option(
        "--auth",
        help=(
            "Custom auth as a JSON object or path to a JSON file. "
            "Replaces all stored auth on update. Use either this or --api-key."
        ),
    ),
]
ProjectIdOpt = Annotated[
    str,
    typer.Option("--gcp-project-id", help="GCP project ID"),
]
OptionalProjectIdOpt = Annotated[
    str | None,
    typer.Option("--gcp-project-id", help="GCP project ID"),
]
LocationOpt = Annotated[
    str,
    typer.Option("--gcp-location", help="GCP region"),
]
OptionalLocationOpt = Annotated[
    str | None,
    typer.Option("--gcp-location", help="GCP region"),
]
ProjectAccessLabelOpt = Annotated[
    str,
    typer.Option(
        "--project-access-label", help="Vertex AI project-access label"
    ),
]
OptionalProjectAccessLabelOpt = Annotated[
    str | None,
    typer.Option(
        "--project-access-label", help="Vertex AI project-access label"
    ),
]
AccountIdOpt = Annotated[
    str,
    typer.Option("--account-id", help="32-character Cloudflare account ID"),
]
OptionalAccountIdOpt = Annotated[
    str | None,
    typer.Option("--account-id", help="32-character Cloudflare account ID"),
]


# ---------------------------------------------------------------------------
# JSON parsing helpers
# ---------------------------------------------------------------------------


def _parse_json_object(
    value: str, option: str, *, sensitive: bool = False
) -> dict[str, Any]:
    """Parse a JSON option and require a top-level object."""
    try:
        parsed = load_json(value)
    except (typer.BadParameter, OSError, ValueError):
        if not sensitive:
            raise
        raise typer.BadParameter(
            f"{option} must be a JSON object or path to a readable JSON file"
        ) from None
    if not isinstance(parsed, dict):
        raise typer.BadParameter(f"{option} must be a JSON object")
    return parsed


def _parse_json_array(value: str, option: str) -> list[Any]:
    """Parse a JSON option and require a top-level array."""
    parsed = load_json(value)
    if not isinstance(parsed, list):
        raise typer.BadParameter(f"{option} must be a JSON array")
    return parsed


def _from_dict(
    parse: Callable[..., _T | None], value: object, where: str
) -> _T:
    """Build a generated model from a dict, mapping failures to UsageError.

    Generated oneOf ``from_dict`` helpers raise ``ValueError`` whose message
    concatenates every variant's pydantic error (class names,
    ``errors.pydantic.dev`` links). Do not interpolate that dump into the
    user-facing message; ``format_validation_error`` is safe for a real
    ``ValidationError``.
    """
    try:
        result = parse(value)
    except PydanticValidationError as exc:
        raise UsageError(
            f"Invalid {where}: {format_validation_error(exc)}"
        ) from exc
    except Exception as exc:
        raise UsageError(f"Invalid {where}") from exc
    if result is None:
        raise UsageError(f"Invalid {where}: could not parse")
    return result


def _parse_scopings(
    value: str | None,
) -> list[IntegrationScopingRequest] | None:
    """Parse --scopings into the SDK's integration write models."""
    if value is None:
        return None
    return [
        _from_dict(IntegrationScopingRequest.from_dict, item, "scoping")
        for item in _parse_json_array(value, "--scopings")
    ]


def _parse_headers(value: str | None) -> dict[str, str] | None:
    """Parse the --headers option; the literal ``null`` clears (returns None)."""
    if value is None or value.strip().lower() == "null":
        return None
    return _parse_json_object(value, "--headers", sensitive=True)


def _parse_request_presets(
    value: str, parse: Callable[..., _T | None]
) -> list[_T]:
    """Parse --request-presets into typed inputs; reject non-arrays."""
    items = _parse_json_array(value, "--request-presets")
    return [_from_dict(parse, item, "request preset") for item in items]


def _parse_bedrock_auth(value: str) -> CreateAwsBedrockAuth:
    """Parse the --auth option into the AWS Bedrock auth oneOf."""
    obj = _parse_json_object(value, "--auth", sensitive=True)
    return _from_dict(CreateAwsBedrockAuth.from_dict, obj, "auth")


def _parse_custom_auth(value: str) -> CreateCustomAuth:
    """Parse the --auth option into the Custom auth oneOf."""
    obj = _parse_json_object(value, "--auth", sensitive=True)
    return _from_dict(CreateCustomAuth.from_dict, obj, "auth")


# ---------------------------------------------------------------------------
# ax integrations list / get
# ---------------------------------------------------------------------------


@app.command("list")
@handle_errors
def list_integrations(
    integration_type: Annotated[
        IntegrationType | None,
        typer.Option(
            "--type",
            "-t",
            help="Filter by integration type: LLM, AGENT, or EVALUATOR",
        ),
    ] = None,
    provider: Annotated[
        LlmIntegrationProvider | None,
        typer.Option(
            "--provider",
            help=(
                "Filter LLM integrations by provider. AZURE_OPEN_AI and "
                "the Decision Judge providers TYPE_SAFE_AI, PERPLEXITY, "
                "and CLOUDFLARE require an explicit provider filter."
            ),
            case_sensitive=False,
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            "-n",
            help="Case-insensitive substring filter on integration name",
        ),
    ] = None,
    space: SpaceOpt = None,
    limit: Annotated[
        int,
        typer.Option(
            "--limit",
            "-l",
            help="Maximum number of integrations to return",
        ),
    ] = 15,
    cursor: Annotated[
        str | None,
        typer.Option(
            "--cursor",
            "-c",
            help="Pagination cursor for next page",
        ),
    ] = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """List integrations.

    The default list includes LLM and AGENT integrations. Pass
    --type EVALUATOR to list remote evaluator integrations.
    """
    setup_logging(verbose)
    client, config = make_client()

    output_format, output_file = parse_output_option(
        output if output else config.output.format
    )

    try:
        with spinner("Fetching integrations"):
            response = client.integrations.list(
                integration_type=integration_type,
                provider=provider,
                name=name,
                space=space,
                limit=limit,
                cursor=cursor,
            )
    except Exception as e:
        raise APIError(f"Failed to list integrations: {e}") from e
    else:
        output_data(
            response,
            format_type=output_format,
            output_file=output_file,
        )


@app.command("get")
@handle_errors
def get_integration(
    name_or_id: NameOrIdArg,
    integration_type: Annotated[
        IntegrationType | None,
        typer.Option(
            "--type",
            "-t",
            help=(
                "Integration type (LLM, AGENT, or EVALUATOR). Required when using a "
                "name instead of an ID — names are only unique per type"
            ),
        ),
    ] = None,
    space: SpaceOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Get an integration by name or ID."""
    setup_logging(verbose)
    client, config = make_client()

    output_format, output_file = parse_output_option(
        output if output else config.output.format
    )

    try:
        with spinner("Fetching integration"):
            integration = client.integrations.get(
                integration=name_or_id,
                integration_type=integration_type,
                space=space,
            )
    except Exception as e:
        raise APIError(f"Failed to get integration: {e}") from e
    else:
        output_data(
            integration,
            format_type=output_format,
            output_file=output_file,
        )


@app.command("test")
@handle_errors
def test_integration(
    name_or_id: NameOrIdArg,
    space: Annotated[
        str, typer.Option("--space", "-s", help="Space name or ID")
    ],
    model: Annotated[str, typer.Option("--model", help="Model to test")],
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Test a saved LLM integration. Exit 1 if the provider test fails."""
    setup_logging(verbose)
    client, config = make_client()
    output_format, output_file = parse_output_option(
        output or config.output.format
    )
    try:
        with spinner("Testing integration"):
            result = client.integrations.test(
                integration=name_or_id, space=space, model=model
            )
    except IntegrationValidationError as exc:
        raise UsageError(str(exc)) from None
    except PydanticValidationError as exc:
        raise APIResponseError(format_validation_error(exc)) from None
    except ValueError:
        raise APIResponseError(
            "Could not decode the integration response."
        ) from None
    except (
        ApiException,
        NotFoundError,
        AmbiguousNameError,
        HTTPError,
        OSError,
    ) as exc:
        raise APIError(str(exc)) from exc

    output_data(result, format_type=output_format, output_file=output_file)
    if not result.success:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# ax integrations create <type>
# ---------------------------------------------------------------------------

create_app = typer.Typer(
    name="create",
    help="Create an integration (choose the subcommand for its type)",
    no_args_is_help=True,
    context_settings={"help_option_names": ["--help", "-h"]},
)
app.add_typer(create_app)


class _CreateLlmGroup(TyperGroup):
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:  # noqa: ANN401
        if (
            args
            and not ctx.resilient_parsing
            and args[0] not in self.commands
            and any(arg.partition("=")[0] == "--provider" for arg in args)
        ):
            raise typer.BadParameter(
                "Select the provider with `ax integrations create llm <provider>`.",
                ctx=ctx,
            )
        return super().parse_args(ctx, args)


create_llm_app = typer.Typer(
    name="llm",
    cls=_CreateLlmGroup,
    help="Create an LLM integration for a provider",
    no_args_is_help=True,
    context_settings={"help_option_names": ["--help", "-h"]},
)
create_app.add_typer(create_llm_app)


class _LlmCliFields(TypedDict, total=False):
    name: str | None
    scopings: str | None
    headers: str | None
    auth: CreateAwsBedrockAuth | CreateCustomAuth | None
    api_key: str | None
    base_url: str | None
    model_names: list[str] | None
    is_default_models_enabled: bool | None
    function_calling_enabled: bool | None
    project_id: str | None
    location: str | None
    project_access_label: str | None
    account_id: str | None


def _llm_fields(**fields: Unpack[_LlmCliFields]) -> dict[str, object]:
    """Omit unspecified options and parse the structured options for the SDK."""
    scopings = fields.pop("scopings", None)
    headers = fields.pop("headers", None)
    provided: dict[str, object] = {
        key: value for key, value in fields.items() if value is not None
    }
    if scopings is not None:
        provided["scopings"] = _parse_scopings(scopings)
    if headers is not None:
        provided["headers"] = _parse_headers(headers)
    return provided


def _is_provider_mismatch(exc: ApiException) -> bool:
    """Identify the validation error returned for a provider mismatch."""
    if exc.status != 422:
        return False
    # The API uses the same problem type for every validation error.
    detail = "provider is immutable"
    if isinstance(exc.data, Problem):
        return exc.data.detail == detail
    try:
        body = json.loads(exc.body or "")
    except (TypeError, ValueError):
        return False
    return isinstance(body, dict) and body.get("detail") == detail


def _submit_llm(
    method_name: str,
    *,
    action: str,
    progress: str,
    success: str,
    output: str,
    verbose: bool,
    fields: dict[str, object],
) -> None:
    """Run the provider-specific SDK method and format its result or error."""
    setup_logging(verbose)
    client, config = make_client()
    output_format, output_file = parse_output_option(
        output if output else config.output.format
    )

    submit = getattr(client.integrations, method_name)

    try:
        with spinner(progress, success_msg=success):
            integration = submit(**fields)
    except ApiException as exc:
        if action == "update" and _is_provider_mismatch(exc):
            raise UsageError(
                "This integration uses a different provider. Run "
                "`ax integrations get <integration> --type LLM --output json` "
                "to find it, then use that provider subcommand."
            ) from None
        raise APIError(f"Failed to {action} integration: {exc}") from exc
    except IntegrationValidationError as exc:
        cause = exc.__cause__
        if isinstance(cause, PydanticValidationError):
            raise UsageError(
                f"Invalid LLM config: {format_validation_error(cause)}"
            ) from exc
        raise UsageError(str(exc)) from exc
    except PydanticValidationError as exc:
        raise APIResponseError(
            f"Failed to {action} integration: {format_validation_error(exc)}"
        ) from exc
    except ValueError as exc:
        detail = str(exc)
        # HTTP header validation can include the raw authentication value.
        if detail.startswith("Invalid header value"):
            detail = "Invalid request header value"
        raise APIError(f"Failed to {action} integration: {detail}") from exc
    except Exception as exc:
        raise APIError(f"Failed to {action} integration: {exc}") from exc
    else:
        output_data(
            integration,
            format_type=output_format,
            output_file=output_file,
        )


def _create_llm(
    method_name: str,
    integration_name: str,
    *,
    output: str,
    verbose: bool,
    **fields: Unpack[_LlmCliFields],
) -> None:
    fields["name"] = integration_name
    _submit_llm(
        method_name,
        action="create",
        progress="Creating integration",
        success="Integration created successfully",
        output=output,
        verbose=verbose,
        fields=_llm_fields(**fields),
    )


@create_llm_app.command("openai")
@handle_errors
def create_openai_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create an OpenAI LLM integration."""
    _create_llm(
        "create_openai_llm_integration",
        name,
        api_key=api_key,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("azure-openai")
@handle_errors
def create_azure_openai_llm(
    name: CreateNameOpt,
    base_url: BaseUrlOpt,
    api_key: OptionalApiKeyOpt = None,
    headers: HeadersOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create an Azure OpenAI LLM integration.

    Supply Azure deployment names with --model-name or use --enable-default-models.
    """
    _create_llm(
        "create_azure_openai_llm_integration",
        name,
        base_url=base_url,
        api_key=api_key,
        headers=headers,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("anthropic")
@handle_errors
def create_anthropic_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    base_url: OptionalBaseUrlOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create an Anthropic LLM integration."""
    _create_llm(
        "create_anthropic_llm_integration",
        name,
        api_key=api_key,
        base_url=base_url,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("gemini")
@handle_errors
def create_gemini_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a Gemini LLM integration."""
    _create_llm(
        "create_gemini_llm_integration",
        name,
        api_key=api_key,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("aws-bedrock")
@handle_errors
def create_aws_bedrock_llm(
    name: CreateNameOpt,
    auth: BedrockAuthOpt,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create an AWS Bedrock LLM integration.

    Provide --model-name or enable the default model catalog.
    """
    _create_llm(
        "create_aws_bedrock_llm_integration",
        name,
        auth=_parse_bedrock_auth(auth),
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("custom")
@handle_errors
def create_custom_llm(
    name: CreateNameOpt,
    base_url: BaseUrlOpt,
    api_key: OptionalApiKeyOpt = None,
    auth: CustomAuthOpt = None,
    headers: HeadersOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a custom LLM integration.

    Provide --model-name or enable the default model catalog.
    """
    _create_llm(
        "create_custom_llm_integration",
        name,
        base_url=base_url,
        api_key=api_key,
        auth=_parse_custom_auth(auth) if auth is not None else None,
        headers=headers,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("vertex-ai")
@handle_errors
def create_vertex_ai_llm(
    name: CreateNameOpt,
    project_id: ProjectIdOpt,
    location: LocationOpt,
    project_access_label: ProjectAccessLabelOpt,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a Vertex AI LLM integration."""
    _create_llm(
        "create_vertex_ai_llm_integration",
        name,
        project_id=project_id,
        location=location,
        project_access_label=project_access_label,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("nvidia-nim")
@handle_errors
def create_nvidia_nim_llm(
    name: CreateNameOpt,
    base_url: OptionalBaseUrlOpt = None,
    api_key: OptionalApiKeyOpt = None,
    headers: HeadersOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a NVIDIA NIM LLM integration.

    Provide --model-name or enable the default model catalog.
    """
    _create_llm(
        "create_nvidia_nim_llm_integration",
        name,
        base_url=base_url,
        api_key=api_key,
        headers=headers,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("litellm")
@handle_errors
def create_litellm_llm(
    name: CreateNameOpt,
    base_url: BaseUrlOpt,
    api_key: ApiKeyOpt,
    headers: HeadersOpt = None,
    model_names: ModelNamesOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a LiteLLM LLM integration."""
    _create_llm(
        "create_litellm_llm_integration",
        name,
        base_url=base_url,
        api_key=api_key,
        headers=headers,
        model_names=model_names,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("fireworks")
@handle_errors
def create_fireworks_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a Fireworks AI LLM integration."""
    _create_llm(
        "create_fireworks_llm_integration",
        name,
        api_key=api_key,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("together-ai")
@handle_errors
def create_together_ai_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a Together AI LLM integration."""
    _create_llm(
        "create_together_ai_llm_integration",
        name,
        api_key=api_key,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("deepseek")
@handle_errors
def create_deepseek_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a DeepSeek LLM integration."""
    _create_llm(
        "create_deepseek_llm_integration",
        name,
        api_key=api_key,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("typesafe-ai")
@handle_errors
def create_typesafe_ai_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a TypeSafe AI LLM integration.

    Used by Decision Judge evaluators.
    """
    _create_llm(
        "create_typesafe_ai_llm_integration",
        name,
        api_key=api_key,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("perplexity")
@handle_errors
def create_perplexity_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a Perplexity LLM integration.

    Used by Decision Judge evaluators.
    """
    _create_llm(
        "create_perplexity_llm_integration",
        name,
        api_key=api_key,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_llm_app.command("cloudflare")
@handle_errors
def create_cloudflare_llm(
    name: CreateNameOpt,
    api_key: ApiKeyOpt,
    account_id: AccountIdOpt,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a Cloudflare LLM integration.

    Used by Decision Judge evaluators.
    """
    _create_llm(
        "create_cloudflare_llm_integration",
        name,
        api_key=api_key,
        account_id=account_id,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@create_app.command("agent")
@handle_errors
def create_agent_integration(
    name: CreateNameOpt,
    endpoint: Annotated[
        str,
        typer.Option(
            "--endpoint",
            help="HTTPS endpoint Arize calls for replay",
        ),
    ],
    input_schema: Annotated[
        str,
        typer.Option(
            "--input-schema",
            help=(
                "JSON Schema (Draft-07) for the request body, as a JSON "
                "object or path to a JSON file"
            ),
        ),
    ],
    description: Annotated[
        str | None,
        typer.Option("--description", help="Human-readable description"),
    ] = None,
    headers: HeadersOpt = None,
    request_presets: Annotated[
        str | None,
        typer.Option(
            "--request-presets",
            help=(
                "Initial named request presets as a JSON array or path to a "
                "JSON file"
            ),
        ),
    ] = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create an agent integration.

    Connects a customer-hosted agent exposed at an HTTPS endpoint.
    """
    parsed_input_schema = _parse_json_object(input_schema, "--input-schema")
    parsed_headers = _parse_headers(headers) if headers is not None else None
    parsed_presets = (
        _parse_request_presets(
            request_presets, CreateAgentRequestPresetInput.from_dict
        )
        if request_presets is not None
        else None
    )
    parsed_scopings = _parse_scopings(scopings)

    setup_logging(verbose)
    client, config = make_client()

    output_format, output_file = parse_output_option(
        output if output else config.output.format
    )

    try:
        with spinner(
            "Creating integration",
            success_msg="Integration created successfully",
        ):
            integration = client.integrations.create_agent(
                name=name,
                endpoint=endpoint,
                input_schema=parsed_input_schema,
                description=description,
                headers=parsed_headers,
                request_presets=parsed_presets,
                scopings=parsed_scopings,
            )
    except Exception as e:
        raise APIError(f"Failed to create integration: {e}") from e
    else:
        output_data(
            integration,
            format_type=output_format,
            output_file=output_file,
        )


def _submit_evaluator(
    submit: Callable[[], BaseModel], *, progress: str, output: str
) -> None:
    """Validate the output option before sending the evaluator request."""
    output_format, output_file = parse_output_option(output)
    try:
        with spinner(progress):
            integration = submit()
    except IntegrationValidationError as exc:
        raise UsageError(str(exc)) from None
    except PydanticValidationError as exc:
        raise APIResponseError(format_validation_error(exc)) from None
    except ValueError:
        raise APIResponseError(
            "Could not decode the integration response."
        ) from None
    except (
        ApiException,
        NotFoundError,
        AmbiguousNameError,
        HTTPError,
        OSError,
    ) as exc:
        raise APIError(str(exc)) from exc
    output_data(integration, format_type=output_format, output_file=output_file)


@create_app.command("evaluator")
@handle_errors
def create_evaluator_integration(
    name: CreateNameOpt,
    endpoint: Annotated[
        str, typer.Option("--endpoint", help="Evaluator HTTPS endpoint")
    ],
    input_schema: Annotated[
        str, typer.Option("--input-schema", help="JSON Schema object or file")
    ],
    description: Annotated[str | None, typer.Option("--description")] = None,
    headers: HeadersOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Create a remote evaluator integration."""
    schema = _parse_json_object(input_schema, "--input-schema")
    parsed_headers = _parse_headers(headers)
    parsed_scopings = _parse_scopings(scopings)
    setup_logging(verbose)
    client, config = make_client()
    _submit_evaluator(
        lambda: client.integrations.create_evaluator(
            name=name,
            endpoint=endpoint,
            input_schema=schema,
            description=description,
            headers=parsed_headers,
            scopings=parsed_scopings,
        ),
        progress="Creating evaluator integration",
        output=output or config.output.format,
    )


# ---------------------------------------------------------------------------
# ax integrations update <type>
# ---------------------------------------------------------------------------

update_app = typer.Typer(
    name="update",
    help="Update an integration (choose the subcommand for its type)",
    no_args_is_help=True,
    context_settings={"help_option_names": ["--help", "-h"]},
)
app.add_typer(update_app)


def _emit_updated(
    integration: LlmIntegration | AgentIntegration,
    output: str,
    default_format: str,
) -> None:
    """Render an updated integration using the configured output format."""
    output_format, output_file = parse_output_option(
        output if output else default_format
    )
    output_data(
        integration,
        format_type=output_format,
        output_file=output_file,
    )


_UPDATE_LLM_PROVIDER_HINT = (
    "Select the integration's provider with "
    "`ax integrations update llm <provider> <integration>`."
)


class _UpdateLlmGroup(TyperGroup):
    def _has_target(self, args: list[str]) -> bool:
        options_with_values = {
            option
            for command in self.commands.values()
            for parameter in command.params
            if isinstance(parameter, TyperOption) and not parameter.is_flag
            for option in parameter.opts
        }
        remaining = iter(args)
        for argument in remaining:
            if argument == "--":
                return next(remaining, None) is not None
            if argument in options_with_values:
                next(remaining, None)
            elif not argument.startswith("-"):
                return True
        return False

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:  # noqa: ANN401
        if args and not ctx.resilient_parsing:
            first, *rest = args
            if first not in ("--help", "-h", "--") and (
                first.startswith("-")
                or (first not in self.commands and not self._has_target(rest))
            ):
                raise typer.BadParameter(_UPDATE_LLM_PROVIDER_HINT, ctx=ctx)
        return super().parse_args(ctx, args)

    def invoke(self, ctx: Any) -> object:  # noqa: ANN401
        try:
            return super().invoke(ctx)
        except typer.BadParameter as exc:
            if exc.param is not None and exc.param.name == "name_or_id":
                raise typer.BadParameter(
                    _UPDATE_LLM_PROVIDER_HINT, ctx=exc.ctx or ctx
                ) from exc
            raise


update_llm_app = typer.Typer(
    name="llm",
    cls=_UpdateLlmGroup,
    help="Update an LLM integration for a provider",
    no_args_is_help=True,
    context_settings={"help_option_names": ["--help", "-h"]},
)
update_app.add_typer(update_llm_app)


def _update_llm(
    method_name: str,
    name_or_id: str,
    space: str | None,
    *,
    output: str,
    verbose: bool,
    clear_api_key: bool = False,
    clear_base_url: bool = False,
    clear_model_names: bool = False,
    **fields: Unpack[_LlmCliFields],
) -> None:
    config = _llm_fields(**fields)
    for field, option, clear, cleared_value in (
        ("api_key", "--api-key", clear_api_key, None),
        ("base_url", "--base-url", clear_base_url, None),
        ("model_names", "--model-name", clear_model_names, []),
    ):
        if clear:
            if field in config:
                clear_option = "--clear-" + field.replace("_", "-")
                raise UsageError(f"Use either {option} or {clear_option}.")
            config[field] = cleared_value
    _submit_llm(
        method_name,
        action="update",
        progress="Updating integration",
        success="Integration updated successfully",
        output=output,
        verbose=verbose,
        fields={"integration": name_or_id, "space": space} | config,
    )


@update_llm_app.command("openai")
@handle_errors
def update_openai_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update an OpenAI LLM integration."""
    _update_llm(
        "update_openai_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("azure-openai")
@handle_errors
def update_azure_openai_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    base_url: OptionalBaseUrlOpt = None,
    api_key: OptionalApiKeyOpt = None,
    clear_api_key: ClearApiKeyOpt = False,
    headers: ClearableHeadersOpt = None,
    model_names: ModelNamesOpt = None,
    clear_model_names: ClearModelNamesOpt = False,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update an Azure OpenAI LLM integration.

    When changing --base-url, replace or clear any stored API key and headers.
    """
    _update_llm(
        "update_azure_openai_llm_integration",
        name_or_id,
        space,
        name=new_name,
        base_url=base_url,
        api_key=api_key,
        clear_api_key=clear_api_key,
        headers=headers,
        model_names=model_names,
        clear_model_names=clear_model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("anthropic")
@handle_errors
def update_anthropic_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    base_url: OptionalBaseUrlOpt = None,
    clear_base_url: ClearBaseUrlOpt = False,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update an Anthropic LLM integration."""
    _update_llm(
        "update_anthropic_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        base_url=base_url,
        clear_base_url=clear_base_url,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("gemini")
@handle_errors
def update_gemini_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a Gemini LLM integration."""
    _update_llm(
        "update_gemini_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("aws-bedrock")
@handle_errors
def update_aws_bedrock_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    auth: OptionalBedrockAuthOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update an AWS Bedrock LLM integration."""
    _update_llm(
        "update_aws_bedrock_llm_integration",
        name_or_id,
        space,
        name=new_name,
        auth=_parse_bedrock_auth(auth) if auth is not None else None,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("custom")
@handle_errors
def update_custom_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    base_url: OptionalBaseUrlOpt = None,
    api_key: OptionalApiKeyOpt = None,
    clear_api_key: ClearApiKeyOpt = False,
    auth: CustomAuthOpt = None,
    headers: ClearableHeadersOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a custom LLM integration."""
    _update_llm(
        "update_custom_llm_integration",
        name_or_id,
        space,
        name=new_name,
        base_url=base_url,
        api_key=api_key,
        clear_api_key=clear_api_key,
        auth=_parse_custom_auth(auth) if auth is not None else None,
        headers=headers,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("vertex-ai")
@handle_errors
def update_vertex_ai_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    project_id: OptionalProjectIdOpt = None,
    location: OptionalLocationOpt = None,
    project_access_label: OptionalProjectAccessLabelOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a Vertex AI LLM integration."""
    _update_llm(
        "update_vertex_ai_llm_integration",
        name_or_id,
        space,
        name=new_name,
        project_id=project_id,
        location=location,
        project_access_label=project_access_label,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("nvidia-nim")
@handle_errors
def update_nvidia_nim_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    base_url: OptionalBaseUrlOpt = None,
    clear_base_url: ClearBaseUrlOpt = False,
    api_key: OptionalApiKeyOpt = None,
    clear_api_key: ClearApiKeyOpt = False,
    headers: ClearableHeadersOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a NVIDIA NIM LLM integration."""
    _update_llm(
        "update_nvidia_nim_llm_integration",
        name_or_id,
        space,
        name=new_name,
        base_url=base_url,
        clear_base_url=clear_base_url,
        api_key=api_key,
        clear_api_key=clear_api_key,
        headers=headers,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("litellm")
@handle_errors
def update_litellm_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    base_url: OptionalBaseUrlOpt = None,
    api_key: OptionalApiKeyOpt = None,
    headers: ClearableHeadersOpt = None,
    model_names: ModelNamesOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a LiteLLM LLM integration."""
    _update_llm(
        "update_litellm_llm_integration",
        name_or_id,
        space,
        name=new_name,
        base_url=base_url,
        api_key=api_key,
        headers=headers,
        model_names=model_names,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("fireworks")
@handle_errors
def update_fireworks_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a Fireworks AI LLM integration."""
    _update_llm(
        "update_fireworks_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("together-ai")
@handle_errors
def update_together_ai_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a Together AI LLM integration."""
    _update_llm(
        "update_together_ai_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("deepseek")
@handle_errors
def update_deepseek_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    model_names: ModelNamesOpt = None,
    is_default_models_enabled: DefaultModelsOpt = None,
    function_calling_enabled: FunctionCallingOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a DeepSeek LLM integration."""
    _update_llm(
        "update_deepseek_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        model_names=model_names,
        is_default_models_enabled=is_default_models_enabled,
        function_calling_enabled=function_calling_enabled,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("typesafe-ai")
@handle_errors
def update_typesafe_ai_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a TypeSafe AI LLM integration.

    Used by Decision Judge evaluators.
    """
    _update_llm(
        "update_typesafe_ai_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("perplexity")
@handle_errors
def update_perplexity_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a Perplexity LLM integration.

    Used by Decision Judge evaluators.
    """
    _update_llm(
        "update_perplexity_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_llm_app.command("cloudflare")
@handle_errors
def update_cloudflare_llm(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    api_key: OptionalApiKeyOpt = None,
    account_id: OptionalAccountIdOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update a Cloudflare LLM integration.

    Used by Decision Judge evaluators.
    """
    _update_llm(
        "update_cloudflare_llm_integration",
        name_or_id,
        space,
        name=new_name,
        api_key=api_key,
        account_id=account_id,
        scopings=scopings,
        output=output,
        verbose=verbose,
    )


@update_app.command("agent")
@handle_errors
def update_agent_integration(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    description: Annotated[
        str | None,
        typer.Option("--description", help="New description"),
    ] = None,
    endpoint: Annotated[
        str | None,
        typer.Option("--endpoint", help="New HTTPS endpoint URL"),
    ] = None,
    input_schema: Annotated[
        str | None,
        typer.Option(
            "--input-schema",
            help=(
                "New JSON Schema for the request body, as a JSON object or "
                "path to a JSON file"
            ),
        ),
    ] = None,
    headers: ClearableHeadersOpt = None,
    request_presets: Annotated[
        str | None,
        typer.Option(
            "--request-presets",
            help=(
                "Replacement request presets as a JSON array or path to a "
                "JSON file (matched by name)"
            ),
        ),
    ] = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update an agent integration by name or ID.

    Only the fields you pass are changed; omitted fields are left unchanged.
    Collection fields (headers, request_presets, scopings) replace the
    existing values when provided.
    """
    kwargs: dict[str, Any] = {}
    if new_name is not None:
        kwargs["name"] = new_name
    if description is not None:
        kwargs["description"] = description
    if endpoint is not None:
        kwargs["endpoint"] = endpoint
    if input_schema is not None:
        kwargs["input_schema"] = _parse_json_object(
            input_schema, "--input-schema"
        )
    if headers is not None:
        kwargs["headers"] = _parse_headers(headers)
    if request_presets is not None:
        kwargs["request_presets"] = _parse_request_presets(
            request_presets, UpdateAgentRequestPresetInput.from_dict
        )
    if scopings is not None:
        kwargs["scopings"] = _parse_scopings(scopings)

    if not kwargs:
        raise UsageError(
            "Provide at least one field to update "
            "(--name, --description, --scopings, or a config field)."
        )

    setup_logging(verbose)
    client, config = make_client()

    try:
        with spinner(
            "Updating integration",
            success_msg="Integration updated successfully",
        ):
            integration = client.integrations.update_agent(
                integration=name_or_id,
                space=space,
                **kwargs,
            )
    except Exception as e:
        raise APIError(f"Failed to update integration: {e}") from e
    else:
        _emit_updated(integration, output, config.output.format)


@update_app.command("evaluator")
@handle_errors
def update_evaluator_integration(
    name_or_id: NameOrIdArg,
    space: SpaceOpt = None,
    new_name: NewNameOpt = None,
    description: Annotated[str | None, typer.Option("--description")] = None,
    clear_description: Annotated[
        bool,
        typer.Option(
            "--clear-description", help="Remove the saved description"
        ),
    ] = False,
    endpoint: Annotated[
        str | None,
        typer.Option("--endpoint", help="New evaluator HTTPS endpoint"),
    ] = None,
    input_schema: Annotated[
        str | None,
        typer.Option(
            "--input-schema", help="Replacement JSON Schema object or file"
        ),
    ] = None,
    headers: ClearableHeadersOpt = None,
    scopings: ScopingsOpt = None,
    output: OutputOpt = "",
    verbose: VerboseOpt = False,
) -> None:
    """Update the supplied fields of a remote evaluator integration."""
    if clear_description and description is not None:
        raise UsageError("Choose either --description or --clear-description.")
    fields: dict[str, Any] = {}
    if new_name is not None:
        fields["name"] = new_name
    if clear_description or description is not None:
        fields["description"] = description
    if endpoint is not None:
        fields["endpoint"] = endpoint
    if input_schema is not None:
        fields["input_schema"] = _parse_json_object(
            input_schema, "--input-schema"
        )
    if headers is not None:
        fields["headers"] = _parse_headers(headers)
    if scopings is not None:
        fields["scopings"] = _parse_scopings(scopings)
    if not fields:
        raise UsageError("Provide at least one field to update.")
    setup_logging(verbose)
    client, config = make_client()
    _submit_evaluator(
        lambda: client.integrations.update_evaluator(
            integration=name_or_id, space=space, **fields
        ),
        progress="Updating evaluator integration",
        output=output or config.output.format,
    )


# ---------------------------------------------------------------------------
# ax integrations delete
# ---------------------------------------------------------------------------


@app.command("delete")
@handle_errors
def delete_integration(
    name_or_id: NameOrIdArg,
    integration_type: Annotated[
        IntegrationType | None,
        typer.Option(
            "--type",
            "-t",
            help=(
                "Integration type (LLM, AGENT, or EVALUATOR). Required when using a "
                "name instead of an ID — names are only unique per type"
            ),
        ),
    ] = None,
    space: SpaceOpt = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Skip confirmation prompt",
        ),
    ] = False,
    verbose: VerboseOpt = False,
) -> None:
    """Delete an integration by name or ID.

    This operation is irreversible.
    """
    setup_logging(verbose)
    client, _ = make_client()

    if not force:
        warning("This will permanently delete the integration")

        if not confirm("Are you sure?", default=False):
            info("Integration not deleted")
            raise typer.Exit()

    try:
        with spinner(
            "Deleting integration",
            success_msg=f"Integration '{name_or_id}' deleted successfully",
        ):
            client.integrations.delete(
                integration=name_or_id,
                integration_type=integration_type,
                space=space,
            )
    except Exception as e:
        raise APIError(f"Failed to delete integration: {e}") from e
