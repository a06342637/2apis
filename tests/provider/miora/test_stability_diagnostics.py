"""Bounded retry budget and zero-content shape diagnostics, without any upstream requests."""
from __future__ import annotations

import logging

import pytest

from src.provider.base import Event, EventKind, Usage
from src.provider.miora import client as mod
from src.provider.miora.client import MioraClient, MioraCloudToolBlocked, MioraEmptyResponse
from src.provider.miora.credential import MioraCredential
from src.provider.miora.tools import MioraToolResponseError, _client_call_fields, _json_type
from tests.provider.miora.test_client import acp as acp
from tests.provider.miora.test_client import api as api

PAYLOAD = {"messages": [], "tools": [{"type": "function", "function": {
    "name": "read", "parameters": {"type": "object", "properties": {}}}}]}


@pytest.mark.parametrize("sequence", ["format-ok", "format-format", "format-empty", "empty-format",
                                     "unknown-format", "format-unknown", "empty-empty", "native"])
@pytest.mark.parametrize("configured", [1, 2, 3])
async def test_all_recoverable_paths_share_at_most_one_extra_prompt(
    monkeypatch, sequence, configured,
):
    client = MioraClient(tool_block_retries=lambda: configured)
    credential = MioraCredential(uid="u", access_token="secret")
    account = client._account(credential)
    prompts = []
    error = MioraToolResponseError("malformed")
    empty = MioraEmptyResponse("empty", retryable=True)
    native = MioraCloudToolBlocked("denied")
    modes = sequence.split("-")

    async def once(_credential, _account, _payload, prompt, _selected, retry_unknown, **_kwargs):
        index = len(prompts)
        prompts.append(prompt)
        mode = modes[min(index, len(modes) - 1)]
        yield Event(kind=EventKind.USAGE, usage=Usage(1, 0))
        if mode == "format":
            raise error
        if mode == "empty":
            raise empty
        if mode == "native":
            raise native
        if mode == "unknown":
            if retry_unknown is not None:
                retry_unknown[0] = True
                return
            raise empty
        yield Event(kind=EventKind.CONTENT, content="ok")
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    monkeypatch.setattr(client, "_stream_session_once", once)
    if sequence == "format-ok":
        seen = [e async for e in client._stream_session(
            credential, account, PAYLOAD, [{"type": "text", "text": "original"}], ("model", "pro"))]
        assert seen[-2].content == "ok"
    else:
        with pytest.raises((MioraToolResponseError, MioraEmptyResponse, MioraCloudToolBlocked)):
            _ = [e async for e in client._stream_session(
                credential, account, PAYLOAD, [], ("model", "pro"))]
    assert len(prompts) == (1 if sequence == "native" else 2)


@pytest.mark.parametrize("kind", [EventKind.CONTENT, EventKind.REASONING, EventKind.TOOL_CALLS])
async def test_format_error_after_valid_output_never_replays(monkeypatch, kind):
    client = MioraClient(tool_block_retries=3)
    credential = MioraCredential(uid="u", access_token="secret")
    account = client._account(credential)
    calls = []

    async def once(*_args, **_kwargs):
        calls.append(True)
        yield Event(kind=kind, content="valid", tool_calls=[{"function": {"name": "read"}}])
        raise MioraToolResponseError("format error after emission")

    monkeypatch.setattr(client, "_stream_session_once", once)
    with pytest.raises(MioraToolResponseError):
        _ = [e async for e in client._stream_session(
            credential, account, PAYLOAD, [], ("model", ""))]
    assert len(calls) == 1


@pytest.mark.parametrize("configured", [0, -1])
async def test_disabled_format_retry_is_single_attempt(monkeypatch, configured):
    client = MioraClient(tool_block_retries=configured)
    credential = MioraCredential(uid="u", access_token="secret")
    calls = []

    async def once(*_args, **_kwargs):
        calls.append(True)
        yield Event(kind=EventKind.USAGE)
        raise MioraToolResponseError("malformed")

    monkeypatch.setattr(client, "_stream_session_once", once)
    with pytest.raises(MioraToolResponseError):
        _ = [e async for e in client._stream_session(
            credential, client._account(credential), PAYLOAD, [], ("model", ""))]
    assert len(calls) == 1


@pytest.mark.parametrize(("kind", "content", "calls", "effective"), [
    (EventKind.USAGE, "", None, False), (EventKind.FINISH, "", None, False),
    (EventKind.CONTENT, "", None, False), (EventKind.CONTENT, "  ", None, False),
    (EventKind.CONTENT, "body", None, True), (EventKind.REASONING, "thought", None, True),
    (EventKind.TOOL_CALLS, "", [], False), (EventKind.TOOL_CALLS, "", [{}], True),
])
def test_real_first_event_excludes_usage_finish_and_empty_role(kind, content, calls, effective):
    assert mod._effective_event(Event(kind=kind, content=content, tool_calls=calls)) is effective


async def test_delivery_timing_unknown_without_effective_output(monkeypatch, caplog):
    client = MioraClient()
    credential = MioraCredential(uid="u", access_token="secret")
    caplog.set_level(logging.INFO)

    async def once(*_args, **_kwargs):
        for kind in (EventKind.USAGE, EventKind.CONTENT, EventKind.FINISH):
            yield Event(kind=kind, content="")

    monkeypatch.setattr(client, "_stream_session_once", once)
    _ = [e async for e in client._stream_session(
        credential, client._account(credential), {"messages": []}, [], ("model", ""))]
    assert "first_effective_event_ms=None first_content_ms=None last_content_ms=None" in caplog.text
    assert "content_seen=False reasoning_seen=False tool_seen=False" in caplog.text


@pytest.mark.parametrize("choice", [None, "none", "auto", "required", {"type": "function"}])
@pytest.mark.parametrize("effort", [None, "low", "medium", "high", "secret-invalid"])
def test_request_shape_logs_only_allowlist_and_counts(caplog, choice, effort):
    caplog.set_level(logging.INFO)
    account = mod._Account(selections={"allowed-model": ("raw-model", "pro")})
    payload = {"messages": [{"role": "user", "content": "SECRET prompt"},
                            {"role": "assistant", "content": "SECRET answer"},
                            {"role": "tool", "content": "SECRET path",
                             "tool_call_id": "SECRET-id"}],
               "tools": [{"function": {"name": "SECRET-function", "parameters": "SECRET-schema"}}],
               "tool_choice": choice, "reasoning_effort": effort,
               "parallel_tool_calls": True}
    mod._log_request_shape(payload, "allowed-model", account)
    mod._log_request_shape(payload, "SECRET-model", account)
    assert "tools_count=1" in caplog.text
    assert "user_count=1 assistant_count=1 tool_count=1" in caplog.text
    assert "model=allowed-model" in caplog.text and "model=other" in caplog.text
    assert "SECRET" not in caplog.text and "secret-invalid" not in caplog.text


def test_comparison_requires_explicit_matching_key(monkeypatch):
    from src.provider.miora import diagnostics

    monkeypatch.setattr(diagnostics, "get_api_key_id", lambda: "fixture-a")
    monkeypatch.delenv("MIORA_DIAGNOSTIC_KEY_ID", raising=False)
    assert not diagnostics.enabled()
    import time

    monkeypatch.setenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", str(int(time.time()) + 600))
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "fixture-b")
    assert not diagnostics.enabled()
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "fixture-a")
    assert diagnostics.enabled()


def test_comparison_does_not_echo_untrusted_values(caplog):
    from src.provider.miora.diagnostics import log_shape

    caplog.set_level(logging.INFO)
    log_shape({"messages": [
        {"role": "assistant", "reasoning_content": value}
        for value in (None, "", {"private": "PRIVATE"}, "PRIVATE")
    ], "maxTokens": "PRIVATE", "max_tokens": 0, "tools": []}, body_bytes=200)
    assert "legacy=0 completion=absent camel=other budget=0" in caplog.text
    assert "history=0:null,1:str/0/0,2:other,3:str/7/7" in caplog.text
    assert "PRIVATE" not in caplog.text


@pytest.mark.parametrize(("value", "expected"), [(None, "null"), (True, "boolean"), (1, "number"),
    (1.2, "number"), ("s", "string"), ([], "array"), ({}, "object"), (object(), "other")])
def test_diagnostic_type_is_finite(value, expected):
    assert mod._safe_type(value) == _json_type(value) == expected


@pytest.mark.parametrize(("call", "reason"), [
    ([], "not_object"), ({"name": "read", "arguments": {}, "type": "SECRET"}, "flat_type"),
    ({"name": "SECRET", "arguments": [], "SECRET-extra": 1}, "flat_extras_unmergeable"),
    ({"name": "read", "arguments": {}, "SECRET-extra": 1}, "flat_extras_unknown"),
    ({"name": "SECRET"}, "inline_name_or_type"), ({"name": "read"}, "inline_arguments"),
    ({"type": "function", "function": {}, "SECRET-extra": 1}, "nested_outer_fields_or_type"),
    ({"type": "function", "function": {}}, "nested_function_fields"),
    ({"type": "function", "function": {"name": "read", "arguments": [{"SECRET": 1}]}},
     "nested_arguments_type"),
])
def test_invalid_call_shape_diagnostics_do_not_widen_acceptance_or_leak(caplog, call, reason):
    with pytest.raises(MioraToolResponseError):
        _client_call_fields(call, {"read": {"parameters": {"properties": {}}}}, {})
    assert f"shape_reason={reason}" in caplog.text and "reason=invalid_call_shape" in caplog.text
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize("denial", ["native", "native-sandbox", "permission", "unknown-caller"])
async def test_actual_malformed_proposal_after_native_denial_is_not_replayed(
    acp, api, denial,
):
    import httpx

    from src.provider.miora.acp import AcpPermissionDenied
    from tests.provider.miora.test_client import update
    from tests.provider.miora.test_client_handoff import FINISH, denied, native

    if denial == "native":
        prefix = denied()
    elif denial == "native-sandbox":
        prefix = [native(tool_kind="read"), native(
            "tool_call_update", status="failed", rawOutput={"is_error": True},
            content=[{"type": "text", "text": "<tool_use_error>not found</tool_use_error>"}])]
    elif denial == "permission":
        prefix = [AcpPermissionDenied("native-fixture")]
    else:
        prefix = [update("agent_message_chunk",
                         'Tool "caller__read" does not exist in the current tool set.')]
    acp.frames = [*prefix,
                  update("agent_message_chunk", '{"content":null,"tool_calls":[bad'), FINISH]
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=3)
        error_type = MioraToolResponseError if denial == "unknown-caller" else MioraCloudToolBlocked
        with pytest.raises(error_type):
            _ = [e async for e in client.stream_chat(
                MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free")]
    prompts = [method for method, _ in acp.calls].count("session/prompt")
    assert prompts == (2 if denial == "unknown-caller" else 1)


@pytest.mark.parametrize("persistent", [False, True])
async def test_actual_format_correction_is_at_most_two_prompts(acp, api, monkeypatch, persistent):
    import httpx

    from tests.provider.miora.test_client import RAW, FakeAcp, update
    from tests.provider.miora.test_client_handoff import FINISH

    prompts = []

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    async def frames(self, method, params):
        assert method == "session/prompt"
        prompts.append(params["prompt"])
        value = ('{"content":null,"tool_calls":[bad' if persistent or len(prompts) == 1
                 else '{"content":"ok","tool_calls":[]}')
        yield update("agent_message_chunk", value)
        yield FINISH

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", frames)
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=3)
        if persistent:
            with pytest.raises(MioraToolResponseError):
                _ = [e async for e in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free")]
        else:
            seen = [e async for e in client.stream_chat(
                MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free")]
            assert seen[0].content == "ok" and seen[-1].kind is EventKind.FINISH
    assert len(prompts) == 2
    assert "Correction: Your previous attempt returned malformed JSON" in prompts[1][-1]["text"]


@pytest.mark.parametrize("tools", [1, True, {"SECRET": "schema"}, "SECRET-tool"])
async def test_invalid_tools_shape_keeps_controlled_request_error_without_upstream(
    monkeypatch, tools,
):
    from src.provider.base import Model
    from src.provider.miora.tools import MioraToolRequestError

    client = MioraClient()
    credential = MioraCredential(uid="u", access_token="secret")
    account = client._account(credential)
    account.models = [Model(id="model")]
    account.selections = {"model": ("model", "")}
    callbacks = []
    client.before_inference = lambda: callbacks.append(True)

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("No REST/catalogue/ACP is permitted for invalid tools")

    monkeypatch.setattr(client, "_fetch_models_locked", unexpected)
    monkeypatch.setattr(client, "_prepare_turn", unexpected)
    async with client._account_turn(account):
        with pytest.raises(MioraToolRequestError):
            _ = [e async for e in client.stream_chat_locked(
                credential, {"messages": [], "tools": tools}, "model", account)]
    assert not callbacks


def test_request_shape_helper_nonlist_tools_still_uses_safe_counts(caplog):
    caplog.set_level(logging.INFO)
    mod._log_request_shape({"messages": [], "tools": True}, "model", mod._Account())
    assert "tools_count=0" in caplog.text


@pytest.mark.parametrize("configured", [1, 2, 3])
def test_default_and_legacy_retry_settings_are_explicit_without_dotenv(configured):
    from src.config import Settings
    from tests.helpers.constants import SECRET

    assert Settings(_env_file=None, app_secret=SECRET).miora_tool_block_retries == 1
    assert Settings(_env_file=None, app_secret=SECRET,
                    miora_tool_block_retries=configured).miora_tool_block_retries == configured


@pytest.mark.parametrize(("model", "allowed", "expected"), [
    ("safe-model", ["safe-model"], "safe-model"),
    ("SECRET-model", [], "other"),
    ("SECRET\nmodel", ["SECRET\nmodel"], "other"),
])
def test_model_diagnostic_allowlist_also_requires_safe_bounded_label(model, allowed, expected):
    assert mod._safe_model_label(model, allowed) == expected
