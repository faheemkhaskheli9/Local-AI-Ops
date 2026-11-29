"""Single catalog for existing Local-AI-Ops functions across agent adapters.

The registry wraps functions already provided by the application. It does NOT
implement GitHub, Notion, document extraction, or any other provider service.
"""
from __future__ import annotations

import inspect
import json
import os
import types
from dataclasses import dataclass
from importlib import import_module
from typing import (Annotated, Any, Callable, Union, get_args, get_origin,
                    get_type_hints)

from aiops.core.errors import (AiopsError, InputTooLarge, InvalidArguments,
                               OutputTooLarge, PolicyDenied, UnknownTool,
                               from_exception)

__all__ = ["AiopsError", "Min", "ToolSpec", "bind", "dispatch", "get_tool",
           "list_tools", "tool"]

DEFAULT_MAX_INPUT_CHARS = 1_000_000
DEFAULT_MAX_OUTPUT_CHARS = 200_000


@dataclass(frozen=True)
class Min:
    """Lower bound for a number argument: `max_tokens: Annotated[int, Min(1)]`."""
    value: int | float


def _hints(fn: Callable) -> dict[str, Any]:
    return get_type_hints(fn, include_extras=True)


def _split(annotation: Any) -> tuple[Any, Min | None]:
    """Return (base type, lower bound) for `Annotated[T, Min(n)]`, else (T, None)."""
    if get_origin(annotation) is Annotated:
        base, *meta = get_args(annotation)
        return base, next((m for m in meta if isinstance(m, Min)), None)
    return annotation, None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    function: Callable[..., Any]
    description: str
    tier: str = "read"
    version: int = 1
    remote: bool = False

    def parameters(self) -> dict[str, Any]:
        signature = inspect.signature(self.function)
        annotations = _hints(self.function)
        properties: dict[str, Any] = {}
        required: list[str] = []
        for name, param in signature.parameters.items():
            if param.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                  inspect.Parameter.KEYWORD_ONLY):
                raise TypeError(f"Unsupported parameter: {name}")
            prop = _schema(annotations[name])
            if param.default is inspect.Parameter.empty:
                required.append(name)
            else:
                prop["default"] = param.default
            properties[name] = prop
        return {"type": "object", "properties": properties,
                "required": required, "additionalProperties": False}

    def openai(self, chat_completions: bool = False) -> dict[str, Any]:
        entry = {"name": self.name, "description": self.description,
                 "parameters": self.parameters()}
        return ({"type": "function", "function": entry} if chat_completions
                else {"type": "function", **entry})

    def anthropic(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "input_schema": self.parameters()}


_TOOLS: dict[str, ToolSpec] = {}
_TIERS = {"read", "write", "llm", "admin"}


def tool(*, name: str, tier: str = "read", version: int = 1,
         remote: bool = False) -> Callable:
    """Declare an existing Python operation once for all supported agents."""
    if not name.isidentifier() or tier not in _TIERS or version < 1:
        raise ValueError("Invalid name, tier, or version")

    def register(fn: Callable) -> Callable:
        if name in _TOOLS:
            raise ValueError(f"Duplicate tool: {name}")
        spec = ToolSpec(name=name, function=fn,
                        description=inspect.getdoc(fn) or name,
                        tier=tier, version=version, remote=remote)
        spec.parameters()  # fail early for unsupported signatures
        _TOOLS[name] = spec
        return fn

    return register


def _schema(annotation: Any) -> dict[str, Any]:
    annotation, bound = _split(annotation)
    if bound is not None:
        return {**_schema(annotation), "minimum": bound.value}
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return {"anyOf": [_schema(item) for item in get_args(annotation)]}
    if annotation is type(None):
        return {"type": "null"}
    if origin is list:
        args = get_args(annotation)
        return {"type": "array", "items": _schema(args[0] if args else str)}
    if origin is dict or annotation is dict:
        return {"type": "object", "additionalProperties": True}
    for cls, kind in ((str, "string"), (bool, "boolean"), (int, "integer"),
                      (float, "number")):
        if annotation is cls:
            return {"type": kind}
    raise TypeError(f"Unsupported argument type: {annotation!r}")


def _valid(value: Any, annotation: Any) -> bool:
    annotation, bound = _split(annotation)
    if bound is not None:
        return _valid(value, annotation) and value >= bound.value
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return any(_valid(value, item) for item in get_args(annotation))
    if annotation is type(None):
        return value is None
    if origin is list:
        args = get_args(annotation)
        return isinstance(value, list) and all(
            _valid(item, args[0]) for item in value) if args else isinstance(value, list)
    if origin is dict or annotation is dict:
        return isinstance(value, dict) and all(isinstance(key, str) for key in value)
    if annotation is int:
        return type(value) is int
    if annotation is float:
        return type(value) in (float, int)
    return type(value) is annotation


def list_tools(*, remote: bool | None = None) -> list[ToolSpec]:
    import_module("aiops.tool_catalog")
    tools = _TOOLS.values()
    if remote is not None:
        tools = (entry for entry in tools if entry.remote is remote)
    return sorted(tools, key=lambda item: item.name)


def get_tool(name: str) -> ToolSpec:
    import_module("aiops.tool_catalog")
    try:
        return _TOOLS[name]
    except KeyError as exc:
        known = ", ".join(sorted(_TOOLS))
        raise UnknownTool(f"Unknown tool: {name}",
                          hint=f"Known tools: {known}") from exc


def _type_name(annotation: Any) -> str:
    annotation, bound = _split(annotation)
    if bound is not None:
        return f"{_type_name(annotation)} >= {bound.value}"
    schema = _schema(annotation)
    if "anyOf" in schema:
        return " or ".join(_type_name(item) for item in get_args(annotation))
    if schema["type"] == "array":
        return f"array of {_type_name(get_args(annotation)[0] if get_args(annotation) else str)}"
    return schema["type"]


def _json_type(value: Any) -> str:
    for cls, kind in ((bool, "boolean"), (int, "integer"), (float, "number"),
                      (str, "string"), (list, "array"), (dict, "object")):
        if isinstance(value, cls):
            return kind
    return "null" if value is None else type(value).__name__


def _limit(env: str, default: int) -> int:
    return int(os.environ.get(env, default))


def _shown(value: Any, annotation: Any) -> str:
    """The JSON type of a wrong value, or the value itself when only a bound failed."""
    return repr(value) if _valid(value, _split(annotation)[0]) else _json_type(value)


def bind(name: str, arguments: dict[str, Any], *,
         remote: bool = False) -> tuple[ToolSpec, dict[str, Any]]:
    """Check a call without running it; return the tool and its bound arguments.

    Raises UnknownTool (a ValueError), PolicyDenied (a PermissionError),
    InvalidArguments (a TypeError) or InputTooLarge (a ValueError). Each is an
    AiopsError with a stable `code` and an actionable message.
    """
    spec = get_tool(name)
    if remote and not spec.remote:
        raise PolicyDenied(f"Tool is not available remotely: {name}")
    if not isinstance(arguments, dict):
        raise InvalidArguments(f"{name}: arguments must be a JSON object")
    signature = inspect.signature(spec.function)
    try:
        bound = signature.bind(**arguments)
    except TypeError as exc:
        raise InvalidArguments(f"{name}: {exc}") from exc
    annotations = _hints(spec.function)
    for field, value in bound.arguments.items():
        if not _valid(value, annotations[field]):
            raise InvalidArguments(f"{name}: argument '{field}' must be "
                                   f"{_type_name(annotations[field])}, got {_shown(value, annotations[field])}")
    size, cap = len(json.dumps(bound.arguments, ensure_ascii=False)), _limit(
        "AIOPS_MAX_INPUT_CHARS", DEFAULT_MAX_INPUT_CHARS)
    if size > cap:
        raise InputTooLarge(f"{name}: arguments are {size} characters, limit is {cap}",
                            hint="Pass a file path, split the input, or raise "
                                 "AIOPS_MAX_INPUT_CHARS.")
    return spec, bound.arguments


def _bounded(name: str, result: Any) -> Any:
    """Cap output size. Text is cut with an explicit marker; other results fail."""
    cap = _limit("AIOPS_MAX_OUTPUT_CHARS", DEFAULT_MAX_OUTPUT_CHARS)
    if isinstance(result, str):
        if len(result) <= cap:
            return result
        return (result[:cap] + f"\n[aiops: output truncated to {cap} of "
                f"{len(result)} characters]")
    size = len(json.dumps(result, ensure_ascii=False, default=str))
    if size > cap:
        raise OutputTooLarge(f"{name}: result is {size} characters, limit is {cap}",
                             hint="Narrow the input, or raise AIOPS_MAX_OUTPUT_CHARS.")
    return result


def dispatch(name: str, arguments: dict[str, Any], *, remote: bool = False) -> Any:
    """Validate arguments, run an allowlisted tool and bound its output.

    Every failure is an AiopsError with a stable code (`exc.to_dict()` gives
    `{"error": {"code", "message", "hint"}}`); the original error is chained.
    For a future HTTP adapter, remote=True rejects all tools not explicitly
    opted into remote execution. Never expose the stdio catalog wholesale.
    """
    spec, bound = bind(name, arguments, remote=remote)
    try:
        result = spec.function(**bound)
    except Exception as exc:
        error = from_exception(exc)
        if error is exc:
            raise
        raise error from exc
    return _bounded(name, result)
