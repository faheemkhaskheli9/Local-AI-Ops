"""Bounded dispatch: limits, structured errors and no execution after failed checks."""
import dataclasses
import functools
import io
import json
import urllib.error

import pytest

from aiops import registry
from aiops.cli import main
from aiops.core import llm
from aiops.core.cache import Cache
from aiops.core.errors import AiopsError
from aiops.registry import dispatch, get_tool
from aiops.text.ops import compact


@pytest.fixture
def calls(monkeypatch):
    """Record every tool that actually runs."""
    registry.list_tools()  # import the catalog before swapping the table
    seen = []

    def spy(fn):
        @functools.wraps(fn)
        def run(*args, **kwargs):
            seen.append(fn.__name__)
            return fn(*args, **kwargs)
        return run

    monkeypatch.setattr(registry, "_TOOLS", {
        key: dataclasses.replace(spec, function=spy(spec.function))
        for key, spec in registry._TOOLS.items()})
    return seen


@pytest.mark.parametrize("name, arguments, code", [
    ("compact_text", {"text": "x", "max_tokens": 0}, "INVALID_ARGUMENTS"),
    ("compact_text", {"text": "x", "max_tokens": -5}, "INVALID_ARGUMENTS"),
    ("file_to_text", {"path": "a.txt", "max_tokens": 0}, "INVALID_ARGUMENTS"),
    ("count_tokens", {"text": "x" * 50}, "INPUT_TOO_LARGE"),
    ("count_tokens", {"text": 1}, "INVALID_ARGUMENTS"),
    ("nope", {}, "UNKNOWN_TOOL"),
    ("count_tokens", {"text": "x"}, "POLICY_DENIED"),
])
def test_no_tool_runs_after_failed_validation(name, arguments, code, calls, monkeypatch):
    monkeypatch.setenv("AIOPS_MAX_INPUT_CHARS", "40")
    with pytest.raises(AiopsError) as err:
        dispatch(name, arguments, remote=code == "POLICY_DENIED")
    assert err.value.code == code
    assert set(err.value.to_dict()["error"]) == {"code", "message", "hint"}
    assert not calls


def test_max_tokens_bound_is_in_schema_and_message():
    schema = get_tool("compact_text").parameters()["properties"]["max_tokens"]
    assert schema == {"type": "integer", "minimum": 1, "default": 2000}
    with pytest.raises(TypeError, match="must be integer >= 1, got 0"):
        dispatch("compact_text", {"text": "x", "max_tokens": 0})
    with pytest.raises(ValueError):
        compact("text", 0)
    assert compact("text", None) == "text"


def test_cli_rejects_non_positive_max_tokens(tmp_path, capsys):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["text", "compact", str(tmp_path / "a.txt"), "--max-tokens", "0"])
    assert "must be >= 1" in capsys.readouterr().err


def test_text_output_is_truncated_explicitly(monkeypatch):
    monkeypatch.setenv("AIOPS_MAX_OUTPUT_CHARS", "30")
    out = dispatch("text_diff", {"before": "a\n" * 20, "after": "b\n" * 20})
    assert out.endswith("characters]") and "truncated to 30 of" in out


def test_structured_output_over_cap_is_an_error(monkeypatch):
    monkeypatch.setenv("AIOPS_MAX_OUTPUT_CHARS", "30")
    with pytest.raises(AiopsError) as err:
        dispatch("kb_plan", {"task": "Clinical RAG"})
    assert err.value.code == "OUTPUT_TOO_LARGE"


def test_tool_errors_are_mapped_and_chained(tmp_path):
    with pytest.raises(AiopsError) as err:
        dispatch("file_to_text", {"path": str(tmp_path / "missing.txt")})
    assert err.value.code == "FILE_NOT_FOUND"
    assert isinstance(err.value.__cause__, FileNotFoundError)


def test_cli_prints_error_code_and_returns_1(tmp_path, capsys):
    assert main(["docs", "totext", str(tmp_path / "missing.txt")]) == 1
    assert capsys.readouterr().err.startswith("error [FILE_NOT_FOUND]:")


@pytest.fixture
def no_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "default_cache", lambda: Cache(tmp_path / "c.db"))


def _fake_urlopen(behaviour):
    def urlopen(req, timeout):
        if isinstance(behaviour, BaseException):
            raise behaviour
        return io.BytesIO(json.dumps(behaviour).encode())
    return urlopen


@pytest.mark.parametrize("behaviour, schema, code", [
    (urllib.error.URLError(ConnectionRefusedError(111, "refused")), None, "OLLAMA_DOWN"),
    (TimeoutError("timed out"), None, "TIMEOUT"),
    (urllib.error.URLError(TimeoutError("timed out")), None, "TIMEOUT"),
    ({"response": "not json"}, {"type": "object"}, "INVALID_JSON"),
])
def test_local_llm_failures_are_structured(behaviour, schema, code, no_cache, monkeypatch):
    monkeypatch.setattr(llm.urllib.request, "urlopen", _fake_urlopen(behaviour))
    with pytest.raises(AiopsError) as err:
        dispatch("local_llm", {"prompt": "hi", "schema": schema})
    assert err.value.code == code and err.value.hint


def test_local_llm_failure_is_not_cached(no_cache, monkeypatch):
    monkeypatch.setattr(llm.urllib.request, "urlopen",
                        _fake_urlopen({"response": "not json"}))
    with pytest.raises(AiopsError):
        llm.local("hi", schema={"type": "object"})
    monkeypatch.setattr(llm.urllib.request, "urlopen",
                        _fake_urlopen({"response": '{"ok": true}'}))
    assert llm.local("hi", schema={"type": "object"}) == {"ok": True}


def test_mcp_returns_structured_error_from_tool_body(tmp_path):
    pytest.importorskip("mcp")
    import asyncio

    from aiops.mcp_server import build
    with pytest.raises(Exception) as err:
        asyncio.run(build().call_tool("file_to_text", {"path": str(tmp_path / "x.txt")}))
    text = str(err.value)
    assert json.loads(text[text.index("{"):])["error"]["code"] == "FILE_NOT_FOUND"
