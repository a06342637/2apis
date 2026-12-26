"""Initial and corrective prompts keep one caller-owned function contract."""
from __future__ import annotations

import copy
import json

import pytest

from src.provider.base import Event, EventKind
from src.provider.miora.client import MioraClient
from src.provider.miora.credential import MioraCredential
from src.provider.miora.tools import (
    MioraToolResponseError,
    client_handoff_contract,
    parse_response,
    prepare_prompt,
)


@pytest.mark.parametrize("choice", ["auto", "required", "forced"])
@pytest.mark.parametrize("parallel", [False, True])
async def test_correction_shares_original_payload_contract(monkeypatch, choice, parallel):
    request = {"messages": [{"role": "user", "content": "caller-owned task"}],
               "tools": [{"type": "function", "function": {"name": name, "parameters": {
                   "type": "object", "properties": {"path": {"type": "string"}},
                   "required": ["path"],
               }}} for name in ("read", "caller__read")],
               "tool_choice": ({"type": "function", "function": {"name": "read"}}
                               if choice == "forced" else choice),
               "parallel_tool_calls": parallel}
    original = copy.deepcopy(request)
    contract = client_handoff_contract(request)
    initial = prepare_prompt(request)
    assert contract in initial[-1]["text"]
    assert f"tool_choice={choice}" in contract
    assert '"caller__alias_0"' in contract
    assert ('forced_function="caller__alias_0"' in contract) is (choice == "forced")
    assert ("at most one tool" in contract) is (parallel is False)
    assert ("If no function is needed" in contract) is (choice == "auto")
    assert "caller__<function>" not in contract
    assert '"parameter":"value"' not in contract
    prompts = []
    client = MioraClient(tool_block_retries=1)
    credential = MioraCredential(uid="contract-user", access_token="opaque")

    async def once(_credential, _account, _payload, prompt, _selected, *_args, **_kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            raise MioraToolResponseError("invalid envelope")
        yield Event(kind=EventKind.CONTENT, content="done")
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    monkeypatch.setattr(client, "_stream_session_once", once)
    events = [event async for event in client._stream_session(
        credential, client._account(credential), request, initial, ("model", "tier"),
    )]
    assert len(events) == 2 and len(prompts) == 2
    assert prompts[1][-1]["text"].endswith(contract)
    assert prompts[1][:-1] == initial
    assert request == original


@pytest.mark.parametrize("payload", [{}, {"tool_choice": "none"}, {
    "tool_choice": "none", "tools": [{"type": "function", "function": {"name": "read"}}],
}])
def test_no_functions_contract_never_requires_a_call(payload):
    contract = client_handoff_contract(payload)
    assert contract == "Do not request any client function. Return an ordinary text answer.\n"


@pytest.mark.parametrize("response", [
    ["sensitive-value"], {"unknown-sensitive-key": "sensitive-value"},
    {"content": {"secret": "sensitive-value"}, "tool_calls": []},
    {"content": None, "tool_calls": "sensitive-value"},
])
def test_envelope_mismatch_diagnostic_is_types_and_presence_only(response, caplog):
    request = {"tools": [{"type": "function", "function": {"name": "read"}}]}
    with pytest.raises(MioraToolResponseError):
        parse_response(json.dumps(response), request)
    assert "reason=envelope_mismatch" in caplog.text
    assert "root_type=" in caplog.text
    assert "sensitive-value" not in caplog.text
    assert "unknown-sensitive-key" not in caplog.text
    assert "secret" not in caplog.text
