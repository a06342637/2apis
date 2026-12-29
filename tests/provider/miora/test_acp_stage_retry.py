"""The existing ACP pre-prompt retry must close and diagnose each stack lifetime."""

from __future__ import annotations

import logging

import pytest

from src.provider.base import EventKind, Model
from src.provider.miora import diagnostics
from src.provider.miora.acp import AcpHTTPError
from src.provider.miora.client import MioraClient
from src.provider.miora.credential import MioraCredential
from src.request_context import (
    get_api_key_group_scope,
    get_api_key_id,
    set_api_key_group_scope,
    set_api_key_id,
)


@pytest.mark.parametrize("status", [502, 503])
@pytest.mark.parametrize("failure_stage", ["connect", "initialize"])
@pytest.mark.parametrize("key_id", ["test-selected-key", "test-other-key"])
async def test_acp_stage_stack_exit_per_pre_prompt_attempt(
    monkeypatch, caplog, status, failure_stage, key_id,
):
    import time

    monkeypatch.setenv("MIORA_DIAGNOSTIC_UNTIL_EPOCH", str(int(time.time()) + 600))
    monkeypatch.setenv("MIORA_DIAGNOSTIC_KEY_ID", "test-selected-key")
    monkeypatch.setattr(diagnostics.logger, "disabled", False)
    monkeypatch.setattr(diagnostics.logger, "propagate", True)
    caplog.set_level(logging.INFO, logger=diagnostics.logger.name)

    client = MioraClient()
    credential = MioraCredential(uid="test-user", access_token="test-token")
    account = client._account(credential)
    account.models = [Model(id="test-model", credit_rate=1)]
    prepared = []
    entered = []
    exited = []
    calls = []
    prompts = []

    async def prepare(_credential, _account, _payload, _tier):
        assert _credential is credential and _account is account
        session = f"session-{len(prepared) + 1}"
        prepared.append(session)
        return "mock-endpoint", "mock-token", session

    class Connection:
        def __init__(self, session):
            self.session = session

        async def __aenter__(self):
            entered.append(self.session)
            if self.session == "session-1" and failure_stage == "connect":
                raise AcpHTTPError(status, b"mock connection failure")
            return self

        async def __aexit__(self, *_args):
            exited.append(self.session)

        async def call(self, method, _params):
            calls.append((self.session, method))
            if (self.session == "session-1" and failure_stage == "initialize"
                    and method == "initialize"):
                raise AcpHTTPError(status, b"mock initialize failure")
            return {}

        async def rpc_frames(self, method, params):
            assert method == "session/prompt"
            assert params["sessionId"] == self.session
            prompts.append((self.session, params["prompt"]))
            yield {"method": "session/update", "params": {
                "sessionId": self.session, "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "mock reply"},
                },
            }}
            yield {"result": {"stopReason": "end_turn"}}

    monkeypatch.setattr(client, "_prepare_turn", prepare)
    monkeypatch.setattr(client, "_connection", lambda *_args: Connection(prepared[-1]))
    prompt = [{"type": "text", "text": "mock request"}]

    previous_key = get_api_key_id()
    previous_groups = get_api_key_group_scope()
    set_api_key_id(key_id)
    try:
        events = [event async for event in client._stream_session_once(
            credential, account, {"messages": []}, prompt, ("test-model", "pro"),
        )]
    finally:
        set_api_key_id(previous_key)
        set_api_key_group_scope(previous_groups)

    assert [event.kind for event in events] == [EventKind.CONTENT, EventKind.FINISH]
    assert events[0].content == "mock reply"
    assert prepared == entered == ["session-1", "session-2"]
    assert exited == (prepared if failure_stage == "initialize" else ["session-2"])
    assert calls == (
        ([("session-1", "initialize")] if failure_stage == "initialize" else [])
        + [("session-2", method) for method in ("initialize", "session/load", "session/set_model")]
    )
    assert prompts == [("session-2", prompt)]

    acp_logs = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("miora.acp ")]
    first = ["prepare", "connect"]
    if failure_stage == "initialize":
        first.append("initialize")
    first.append("stack_exit")
    second = ["prepare", "connect", "initialize", "set_model", "prompt", "stack_exit"]
    expected = [f"miora.acp stage={stage}" for stage in first + second]
    assert acp_logs == (expected if key_id == "test-selected-key" else [])
