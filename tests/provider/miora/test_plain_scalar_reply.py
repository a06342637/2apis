"""Optional function declarations do not turn scalar answers into tool proposals."""
import copy
import json

import httpx
import pytest

from src.provider.base import EventKind
from src.provider.miora.client import MioraClient, MioraCloudToolBlocked
from src.provider.miora.credential import MioraCredential
from src.provider.miora.tools import (
    MioraToolResponseError,
    client_handoff_contract,
    parse_response,
)
from tests.provider.miora.test_client import acp as acp
from tests.provider.miora.test_client import api as api
from tests.provider.miora.test_client import update
from tests.provider.miora.test_client_handoff import FINISH, denied


def request(choice="auto", count=1):
    payload = {"messages": [{"role": "user", "content": "Return only 19."}],
               "tools": [{"type": "function", "function": {"name": "sample_lookup_" + str(i),
                          "parameters": {"type": "object", "properties": {}}}}
                         for i in range(count)]}
    if choice != "implicit":
        payload["tool_choice"] = choice
    return payload


@pytest.mark.parametrize("choice", ["implicit", "auto", "none"])
@pytest.mark.parametrize("text", [
    "19", "0", "-19", "1.25", "1e3", "true", "false", "null",
    '"plain quoted text"', '""', "  19\n", chr(96)*3 + "json\n19\n" + chr(96)*3,
])
def test_optional_scalar_reply_is_original_content(choice, text):
    payload = request(choice)
    original = copy.deepcopy(payload)
    assert "ordinary text answer" in client_handoff_contract(payload)
    events = parse_response(text, payload)
    assert [(e.kind, e.content) for e in events] == [(EventKind.CONTENT, text)]
    assert all(not e.tool_calls for e in events)
    assert payload == original


@pytest.mark.parametrize("choice", ["required", {
    "type": "function", "function": {"name": "sample_lookup_0"},
}])
@pytest.mark.parametrize("text", ["19", "null", "true", '"plain text"'])
def test_scalar_does_not_satisfy_mandatory_function(choice, text):
    with pytest.raises(MioraToolResponseError):
        parse_response(text, request(choice))


@pytest.mark.parametrize("text", [
    "[]", '[{"name":"sample_lookup_0","arguments":{}}]',
    "{}", '{"content":19,"tool_calls":[]}', '{"content":"x","tool_calls":null}',
    '{"content":"x","tool_calls":[],"extra":1}',
    '{"content":"x","tool_calls":[{"name":"unknown","arguments":{}}]}',
    '{"content":',
])
def test_container_or_malformed_envelope_still_fails(text):
    with pytest.raises(MioraToolResponseError):
        parse_response(text, request())


def test_json_quoted_proposal_never_creates_a_call():
    text = json.dumps('{"content":null,"tool_calls":[{"name":"unknown","arguments":{}}]}')
    events = parse_response(text, request())
    assert len(events) == 1 and events[0].kind == EventKind.CONTENT
    assert events[0].content == text and not events[0].tool_calls


@pytest.mark.parametrize("corrections", [0, 1])
@pytest.mark.parametrize("count", [1, 105])
async def test_scalar_turn_succeeds_without_format_replay(acp, api, corrections, count):
    _, transport = api
    acp.frames = [update("agent_message_chunk", "19"), FINISH]
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http,
                             tool_block_retries=corrections)
        events = [e async for e in client.stream_chat(
            MioraCredential("long", uid="account"), request(count=count), "hy4flash-free")]
    assert [(e.kind, e.content) for e in events if e.kind == EventKind.CONTENT] == [
        (EventKind.CONTENT, "19")]
    assert events[-1].finish_reason == "stop"
    assert all(not e.tool_calls for e in events)
    assert sum(method == "session/prompt" for method, _ in acp.calls) == 1


async def test_scalar_after_native_denial_is_still_blocked(acp, api):
    _, transport = api
    acp.frames = [*denied(), update("agent_message_chunk", "19"), FINISH]
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=1)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [e async for e in client.stream_chat(
                MioraCredential("long", uid="account"), request(), "hy4flash-free")]
    assert sum(method == "session/prompt" for method, _ in acp.calls) == 1
