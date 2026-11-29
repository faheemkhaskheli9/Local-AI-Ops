"""Structured errors shared by `dispatch`, the CLI and MCP.

Every failure a caller can act on has a stable `code`, a `message` and an
optional `hint`. `to_dict()` gives the wire form `{"error": {...}}`.
"""
from __future__ import annotations

import json
import socket
import urllib.error


class AiopsError(Exception):
    code = "TOOL_ERROR"

    def __init__(self, message: str, *, code: str | None = None, hint: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code or type(self).code
        self.hint = hint

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "hint": self.hint}}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


# Validation errors keep their builtin base so existing `except TypeError` code works.
class UnknownTool(AiopsError, ValueError):
    code = "UNKNOWN_TOOL"


class InvalidArguments(AiopsError, TypeError):
    code = "INVALID_ARGUMENTS"


class PolicyDenied(AiopsError, PermissionError):
    code = "POLICY_DENIED"


class InputTooLarge(AiopsError, ValueError):
    code = "INPUT_TOO_LARGE"


class OutputTooLarge(AiopsError, ValueError):
    code = "OUTPUT_TOO_LARGE"


def from_exception(exc: BaseException) -> AiopsError:
    """Map an error raised inside a tool to a structured one (never hides the cause)."""
    if isinstance(exc, AiopsError):
        return exc
    if isinstance(exc, FileNotFoundError):
        return AiopsError(str(exc), code="FILE_NOT_FOUND", hint="Check the path.")
    if isinstance(exc, ModuleNotFoundError):
        return AiopsError(str(exc), code="DEPENDENCY_MISSING",
                          hint="Install the optional extra for this tool (see README).")
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return AiopsError(str(exc) or "Timed out", code="TIMEOUT")
    if isinstance(exc, json.JSONDecodeError):
        return AiopsError(str(exc), code="INVALID_JSON")
    if isinstance(exc, urllib.error.URLError):
        return AiopsError(str(exc), code="NETWORK_ERROR")
    if isinstance(exc, ValueError):  # e.g. unsupported file type, bad encoding
        return AiopsError(str(exc), code="INVALID_INPUT")
    return AiopsError(f"{type(exc).__name__}: {exc}", code="INTERNAL_ERROR")
