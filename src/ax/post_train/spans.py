"""Load exported spans into one flat shape and pull LLM-span fields out."""

import json
import logging
from pathlib import Path
from typing import Any

from ax.core.exceptions import UsageError

logger = logging.getLogger(__name__)


def _flatten(prefix: str, obj: Any, out: dict[str, Any]) -> None:  # noqa: ANN401
    if isinstance(obj, dict):
        for key, value in obj.items():
            _flatten(f"{prefix}{key}.", value, out)
    else:
        out[prefix[:-1]] = obj


def normalize(span: dict[str, Any]) -> dict[str, Any]:
    """Return a span keyed like the Flight export (``attributes.x.y``).

    REST exports nest ``attributes`` and ``context``; Flight exports are flat.
    Both end up with ``context.trace_id`` and ``attributes.*`` keys.
    """
    attrs = span.get("attributes")
    if not isinstance(attrs, dict):
        return span
    flat: dict[str, Any] = {}
    for key, value in span.items():
        if key == "attributes":
            inner: dict[str, Any] = {}
            _flatten("", value, inner)
            for ikey, ivalue in inner.items():
                name = (
                    ikey
                    if ikey.startswith("attributes.")
                    else f"attributes.{ikey}"
                )
                flat[name] = ivalue
        elif key == "context" and isinstance(value, dict):
            for ckey, cvalue in value.items():
                flat[f"context.{ckey}"] = cvalue
        else:
            flat[key] = value
    return flat


def maybe_json(value: Any) -> Any:  # noqa: ANN401
    """Parse a JSON string when it looks like JSON, else return it unchanged."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in "[{":
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return value
    return value


def load_span_files(paths: list[Path]) -> list[dict[str, Any]]:
    """Load one or more span JSON files (array or ``{"spans": [...]}``)."""
    spans: list[dict[str, Any]] = []
    for path in paths:
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            raise UsageError(
                f"{path} is not valid JSON ({e}); run export again"
            ) from e
        rows = (
            data
            if isinstance(data, list)
            else (data.get("spans") or data.get("data") or [])
        )
        spans.extend(normalize(row) for row in rows)
    return spans


def load_span_dir(directory: Path) -> list[dict[str, Any]]:
    """Load every ``spans*.json`` under ``directory`` recursively."""
    return load_span_files(sorted(directory.rglob("spans*.json")))


def _tool_call(call: dict[str, Any]) -> dict[str, Any]:
    raw = call.get("tool_call.function.arguments", "{}")
    args = maybe_json(raw)
    if not isinstance(args, dict):
        logger.debug(
            "tool call %s has unparsable arguments: %.80r",
            call.get("tool_call.function.name"),
            raw,
        )
    return {
        "name": call.get("tool_call.function.name"),
        "arguments": args if isinstance(args, dict) else {},
    }


def messages_from_span(span: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert ``llm.input_messages`` into OpenAI-style chat messages."""
    raw = maybe_json(span.get("attributes.llm.input_messages"))
    messages: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return messages
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = item.get("message.role") or item.get("role")
        content = item.get("message.content", item.get("content"))
        entry: dict[str, Any] = {"role": role}
        if content is not None:
            entry["content"] = content
        calls = item.get("message.tool_calls")
        if calls:
            entry["tool_calls"] = [_tool_call(call) for call in calls]
        if item.get("message.tool_call_id"):
            entry["tool_call_id"] = item["message.tool_call_id"]
        messages.append(entry)
    return messages


def output_target(span: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(kind, text)`` for the LLM span's output.

    ``kind`` is ``"tool-call"`` when the assistant emitted tool calls (rendered
    as JSON text so small bases without native tool parsing can learn it) or
    ``"assistant"`` for plain text. ``None`` when there is nothing usable.
    """
    raw = maybe_json(span.get("attributes.llm.output_messages"))
    if not isinstance(raw, list) or not raw:
        return None
    message = raw[0] if isinstance(raw[0], dict) else {}
    calls = [
        parsed
        for parsed in (
            _tool_call(call) for call in message.get("message.tool_calls") or []
        )
        if parsed.get("name")
    ]
    if calls:
        return "tool-call", json.dumps({"tool_calls": calls})
    content = message.get("message.content") or message.get("content")
    if isinstance(content, str) and content.strip():
        return "assistant", content
    return None
