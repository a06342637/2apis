"""A denied cloud-tool callback must not replay an already submitted Miora turn."""

import time

import pytest

from src.provider.miora import acp
from tests.api.test_miora_cloud_tool_followup import PROGRESS, TOOL, conversation, tool_result
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes


@pytest.mark.parametrize("failure", ["http429", "disconnect", "timeout", "rpc-json", "rpc-sse"])
@pytest.mark.parametrize("anthropic,stream,progress", [
    (False, False, False), (True, True, False), (False, True, True), (True, True, True),
], ids=["chat-json", "messages-early-sse", "chat-late-sse", "messages-late-sse"])
def test_denial_ack_failure_does_not_replay(wire_app, monkeypatch, failure, anthropic,
                                           stream, progress):
    app, client, wire = wire_app
    for name in ("fixture-account-a", "fixture-account-b"):
        import_account(client, uid=name)
    wait_for_probes(app, client)
    path = "/v1/messages" if anthropic else "/v1/chat/completions"
    headers = api_headers(app)
    body = conversation(anthropic)
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200, first.text
    tool_result(body, first.json(), anthropic)
    wire.next_turn = "progress" if progress else "blocked"
    wire.denial_failure = failure
    wire.cancel_failure = failure == "disconnect"
    if failure == "timeout":
        monkeypatch.setattr(acp, "PERMISSION_REPLY_TIMEOUT_SECONDS", 0.1)
    started = time.monotonic()
    response = client.post(path, json=body | {"stream": stream}, headers=headers)
    if failure == "timeout":
        assert time.monotonic() - started < 5
    assert len(wire.prompts) == 2, f"unexpected submitted prompts: {len(wire.prompts)}"
    assert response.status_code == (200 if progress else 502), response.text
    assert "could not confirm delivery of the cloud-tool denial" in response.text
    assert "private mock" not in response.text and TOOL not in response.text
    assert wire.denials == [{"jsonrpc": "2.0", "id": "mock-permission",
                            "result": {"outcome": {"outcome": "cancelled"}}}]
    assert wire.methods.count("session/cancel") == 1 and not wire.streams
    if progress:
        assert PROGRESS in response.text
        if anthropic:
            assert response.text.count("event: error") == 1
            assert "event: message_stop" not in response.text
        else:
            assert '"code": "upstream_incomplete_response"' in response.text
            assert response.text.count("data: [DONE]") == 1
    else:
        assert response.json()["error"]["code"] == "upstream_incomplete_response"
    assert all(not c.disabled and c.err_count == 0 and not c.cooling_until
               and not c.model_cooldowns for c in app.state.credentials.candidates(["miora"]))
    app.state.stats_collector.flush()
    rows = client.get("/api/stats/events", params={"provider": "miora", "ok": 0}).json()["events"]
    assert len(rows) == 1 and rows[0]["input_tokens"] == 12 and rows[0]["output_tokens"] == 0
