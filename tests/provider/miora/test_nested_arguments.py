"""Equivalent text-bridge argument encodings retain schema and native-tool boundaries."""

from __future__ import annotations

import copy
import json
import logging

import httpx
import pytest

from src.provider.base import EventKind, UpstreamIncompleteResponse
from src.provider.miora.client import MioraClient, MioraCloudToolBlocked
from src.provider.miora.credential import MioraCredential
from src.provider.miora.tools import MioraToolResponseError, parse_response
from tests.provider.miora.test_client import acp as acp
from tests.provider.miora.test_client import api as api
from tests.provider.miora.test_client import update
from tests.provider.miora.test_client_handoff import FINISH, denied, native


def request(**extra):
    return {
        "messages": [],
        "tools": [
            {"type": "function", "function": {
                "name": "lookup", "parameters": {
                    "type": "object", "properties": {
                        "value": {"type": "integer"}, "note": {"type": "string"}},
                    "required": ["value"], "additionalProperties": False}}},
            {"type": "function", "function": {
                "name": "other", "parameters": {
                    "type": "object", "properties": {}, "additionalProperties": False}}},
        ],
        **extra,
    }


def nested(arguments, name="lookup", **metadata):
    return {"type": "function", "function": {"name": name, "arguments": arguments}, **metadata}


def envelope(calls, content=None):
    return json.dumps({"content": content, "tool_calls": calls}, ensure_ascii=False)


@pytest.mark.parametrize("form", ["flat-object", "nested-string", "nested-object"])
@pytest.mark.parametrize("name", ["lookup", "caller__lookup"])
@pytest.mark.parametrize("metadata", [{}, {"id": "upstream-id", "index": 42}])
def test_equivalent_arguments_keep_caller_contract_and_owned_correlation(form, name, metadata):
    arguments = {"value": 7, "note": "unicode-你好"}
    if form == "flat-object":
        call = {"name": name, "arguments": arguments, **metadata}
    else:
        value = json.dumps(arguments) if form == "nested-string" else arguments
        call = nested(value, name, **metadata)
    payload = request()
    original = copy.deepcopy((payload, call))
    event, = parse_response(envelope([call]), payload)
    assert event.kind is EventKind.TOOL_CALLS
    tool, = event.tool_calls
    assert tool["type"] == "function" and tool["index"] == 0
    assert tool["id"].startswith("call_") and tool["id"] != "upstream-id"
    assert tool["function"]["name"] == "lookup"
    assert isinstance(tool["function"]["arguments"], str)
    assert json.loads(tool["function"]["arguments"]) == arguments
    assert (payload, call) == original


def test_empty_nested_object_is_allowed_only_by_its_declared_schema():
    event, = parse_response(envelope([nested({}, "other")]), request())
    assert event.tool_calls[0]["function"]["arguments"] == "{}"
    with pytest.raises(MioraToolResponseError):
        parse_response(envelope([nested({})]), request())


@pytest.mark.parametrize("arguments", [None, True, False, 1, 1.5, [], [{"SECRET": 1}]])
def test_nested_non_object_non_string_types_still_fail_safely(arguments, caplog):
    with pytest.raises(MioraToolResponseError) as caught:
        parse_response(envelope([nested(arguments)]), request())
    assert caught.value.error_code == "upstream_invalid_tool_response"
    assert "shape_reason=nested_arguments_type" in caplog.text
    assert "SECRET" not in caplog.text and "SECRET" not in str(caught.value)


@pytest.mark.parametrize("arguments", [
    {}, {"value": True}, {"value": "not_integer"}, {"value": 1.5},
    {"value": 1, "PRIVATE_EXTRA": "SECRET"}, {"value": 1, "note": []},
])
def test_nested_objects_do_not_bypass_required_type_or_additional_properties(arguments, caplog):
    with pytest.raises(MioraToolResponseError):
        parse_response(envelope([nested(arguments)]), request())
    assert "reason=schema_mismatch" in caplog.text
    assert "PRIVATE_EXTRA" not in caplog.text and "SECRET" not in caplog.text


@pytest.mark.parametrize("call", [
    nested({"value": 1}, "undeclared"),
    {"type": "cloud", "function": {"name": "lookup", "arguments": {"value": 1}}},
    {"type": "function", "function": {
        "name": "lookup", "arguments": {"value": 1}, "PRIVATE_EXTRA": "SECRET"}},
    {**nested({"value": 1}), "PRIVATE_EXTRA": "SECRET"},
    {"type": "function", "function": {"name": "lookup"}},
])
def test_nested_objects_do_not_bypass_name_or_envelope_checks(call, caplog):
    with pytest.raises(MioraToolResponseError):
        parse_response(envelope([call]), request())
    assert "PRIVATE_EXTRA" not in caplog.text and "SECRET" not in caplog.text


@pytest.mark.parametrize("choice", ["auto", "required", {
    "type": "function", "function": {"name": "lookup"}}])
def test_nested_objects_follow_declared_tool_choice(choice):
    event, = parse_response(envelope([nested({"value": 1})]), request(tool_choice=choice))
    assert event.tool_calls[0]["function"]["name"] == "lookup"


def test_nested_objects_do_not_bypass_none_forced_or_parallel_limits():
    encoded = envelope([nested({"value": 1})])
    with pytest.raises(MioraToolResponseError):
        parse_response(encoded, request(tool_choice="none"))
    with pytest.raises(MioraToolResponseError):
        parse_response(encoded, request(tool_choice={"type": "function", "function": {
            "name": "other"}}))
    with pytest.raises(MioraToolResponseError):
        parse_response(envelope([nested({"value": 1}), nested({"value": 2})]),
                       request(parallel_tool_calls=False))


@pytest.mark.parametrize("tools_count", [2, 53])
async def test_actual_client_accepts_nested_object_without_format_replay(
    acp, api, caplog, tools_count,
):
    payload = request()
    payload["tools"] += [{"type": "function", "function": {
        "name": f"fixture_{index}", "parameters": {"type": "object"}}}
        for index in range(tools_count - 2)]
    acp.frames = [update("agent_message_chunk", envelope([
        nested({"value": 3, "note": "PRIVATE_ARGUMENT"}, "caller__lookup", id="old-id")
    ])), FINISH]
    _, transport = api
    caplog.set_level(logging.INFO, logger="src.provider.miora.client")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=3)
        events = [event async for event in client.stream_chat(
            MioraCredential("test-ticket", uid="account"), payload, "hy4flash-free")]
    assert [event.kind for event in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    tool, = events[0].tool_calls
    assert tool["function"]["name"] == "lookup" and tool["id"] != "old-id"
    assert json.loads(tool["function"]["arguments"]) == {
        "value": 3, "note": "PRIVATE_ARGUMENT"}
    assert events[-1].finish_reason == "tool_calls"
    methods = [method for method, _ in acp.calls]
    assert methods.count("session/prompt") == 1 and "session/cancel" not in methods
    assert "Miora format correction:" not in caplog.text
    assert "PRIVATE_ARGUMENT" not in caplog.text and "test-ticket" not in caplog.text


async def test_same_turn_confirmed_native_denial_still_requires_valid_caller_proposal(acp, api):
    acp.frames = [*denied(), update("agent_message_chunk", envelope([
        nested({"value": 1}, "caller__lookup")
    ])), FINISH]
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=3)
        events = [event async for event in client.stream_chat(
            MioraCredential("test-ticket", uid="account"), request(), "hy4flash-free")]
    assert [event.kind for event in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    assert [method for method, _ in acp.calls].count("session/prompt") == 1


async def test_native_output_is_not_reinterpreted_as_nested_caller_arguments(acp, api, caplog):
    acp.frames = [native(status="completed", rawOutput={"stdout": "PRIVATE_OUTPUT"}),
                  update("agent_message_chunk", envelope([nested({"value": 1})])), FINISH]
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=3)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(
                MioraCredential("test-ticket", uid="account"), request(), "hy4flash-free")]
    assert [method for method, _ in acp.calls].count("session/prompt") == 1
    assert "PRIVATE_OUTPUT" not in caplog.text


async def test_explicit_refusal_remains_terminal_without_replay(acp, api):
    acp.frames = [{"result": {"stopReason": "refusal"}}]
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=3)
        with pytest.raises(UpstreamIncompleteResponse) as caught:
            _ = [event async for event in client.stream_chat(
                MioraCredential("test-ticket", uid="account"), request(), "hy4flash-free")]
    assert caught.value.stop_reason == "refusal"
    assert [method for method, _ in acp.calls].count("session/prompt") == 1
