"""Explicit ACP refusal markers must never trigger an internal reminder replay."""

from __future__ import annotations

import pytest

from src.provider.base import EventKind, Model, UpstreamIncompleteResponse
from src.provider.miora.client import MioraClient
from src.provider.miora.credential import MioraCredential


@pytest.mark.parametrize("stop_reason", [None, "refusal"])
@pytest.mark.parametrize("visible", [False, True])
@pytest.mark.parametrize("raw_terminal", ["exception", "raw-result", "raw-error"])
async def test_refusal_marker_blocks_unknown_caller_replay_but_preserves_legacy(
    monkeypatch, stop_reason, visible, raw_terminal,
):
    client = MioraClient(tool_block_retries=2, tool_stream_reasoning=True)
    credential = MioraCredential(uid="refusal-user", access_token="test-token")
    account = client._account(credential)
    account.models = [Model(id="test-model", credit_rate=1)]
    account.runtime_id = "confirmed-runtime"
    account.catalog_session_id = "catalog-session"
    account.applied_tier = (account.runtime_id, "pro")
    account.applied_effort = (account.runtime_id, "high")
    prepared_sessions = []
    prompts = []
    cancelled_sessions = []
    error = UpstreamIncompleteResponse(
        "terminal failure", may_be_credit_exhausted=True, retryable_before_output=True,
        stop_reason=stop_reason,
    )

    async def prepare(_credential, _account, _payload, _tier):
        assert _credential is credential and _account is account
        session = f"session-{len(prepared_sessions) + 1}"
        prepared_sessions.append(session)
        return "mock-endpoint", "mock-token", session

    class Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def call(self, method, _params):
            assert method in {"initialize", "session/load", "session/set_model"}
            return {}

        async def notify(self, method, params):
            assert method == "session/cancel"
            cancelled_sessions.append(params["sessionId"])

        async def rpc_frames(self, method, params):
            assert method == "session/prompt"
            prompts.append(params["prompt"])
            session = params["sessionId"]

            def update(kind, text):
                return {"method": "session/update", "params": {
                    "sessionId": session, "update": {
                        "sessionUpdate": kind, "content": {"type": "text", "text": text},
                    },
                }}

            if len(prompts) == 1:
                yield update(
                    "agent_message_chunk",
                    'Tool "caller__read" does not exist in the current tool set.',
                )
                if visible:
                    yield update("agent_thought_chunk", "already visible reasoning")
                if raw_terminal == "raw-result":
                    yield {"result": {"stopReason": stop_reason or "unknown"}}
                    return
                if raw_terminal == "raw-error":
                    # A generic error, even with a conflicting result, is not a
                    # confirmed terminal refusal and must keep legacy behavior.
                    yield {"error": {"message": "refusal"}, "result": {"stopReason": "refusal"}}
                    return
                raise error
            yield update("agent_message_chunk", '{"content":"clean reply","tool_calls":[]}')
            yield {"result": {"stopReason": "end_turn"}}

    monkeypatch.setattr(client, "_prepare_turn", prepare)
    monkeypatch.setattr(client, "_connection", lambda *_args: Connection())
    payload = {"messages": [], "tools": [{"type": "function", "function": {
        "name": "read", "parameters": {"type": "object", "properties": {}},
    }}]}
    original_prompt = [{"type": "text", "text": "user request"}]
    seen = []
    replay_allowed = (stop_reason is None or raw_terminal == "raw-error") and not visible
    if replay_allowed:
        seen = [event async for event in client._stream_session(
            credential, account, payload, original_prompt, ("test-model", "pro"),
        )]
        assert [event.kind for event in seen] == [EventKind.CONTENT, EventKind.FINISH]
        assert seen[0].content == "clean reply"
        assert len(prepared_sessions) == len(prompts) == 2
        assert prompts[0] == original_prompt
        assert "Reminder: Do NOT emit any native tool call block" in prompts[1][-1]["text"]
    else:
        with pytest.raises(UpstreamIncompleteResponse) as caught:
            async for event in client._stream_session(
                credential, account, payload, original_prompt, ("test-model", "pro"),
            ):
                seen.append(event)
        if raw_terminal != "exception":
            assert caught.value.stop_reason == (
                None if raw_terminal == "raw-error" else stop_reason
            )
        else:
            assert caught.value is error
        assert len(prepared_sessions) == len(prompts) == 1
        assert [event.kind for event in seen] == ([EventKind.REASONING] if visible else [])
        # The client preserves its existing paid/progress credit hint policy;
        # classification of explicit refusal belongs to the executor.
        assert caught.value.may_be_credit_exhausted is (not visible and stop_reason == "refusal")
        if visible:
            assert caught.value.retryable_before_output is False
    if stop_reason == "refusal" and raw_terminal != "raw-error":
        assert account.runtime_id == "confirmed-runtime"
        assert account.catalog_session_id == "catalog-session"
        assert account.applied_tier == ("confirmed-runtime", "pro")
        assert account.applied_effort == ("confirmed-runtime", "high")
    assert cancelled_sessions == ["session-1"]
    assert original_prompt == [{"type": "text", "text": "user request"}]
