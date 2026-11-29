"""Offline integration: consecutive denied Miora permissions and turn recovery."""

import pytest

from src.provider.miora import acp
from tests.api.test_miora_cloud_tool_followup import (
    BLOCKED,
    PROGRESS,
    TOOL,
    conversation,
    tool_result,
)
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes

AFTER_DENIAL = "Miora turn ended without confirmation after denying cloud-tool permission"


@pytest.mark.parametrize(("anthropic", "stream", "progress"), [
    (False, False, False), (True, True, True),
], ids=["openai-json", "anthropic-late-sse"])
@pytest.mark.parametrize(("ending", "count"), [("native", 12), ("eof", 8), ("quiet", 3)])
def test_repeated_permissions_are_denied_without_replay(
        wire_app, monkeypatch, anthropic, stream, progress, ending, count):
    if ending == "quiet":
        monkeypatch.setattr(acp, "PROMPT_MAX_SECONDS", 0.5)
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
    wire.permission_burst = count
    wire.burst_end = ending
    response = client.post(path, headers=headers, json=body | {"stream": stream})
    assert len(wire.prompts) == 2, f"unexpected submitted prompts: {len(wire.prompts)}"
    message, code, status = ((BLOCKED, "upstream_tool_blocked", 422) if ending == "native"
                             else (AFTER_DENIAL, "upstream_incomplete_response", 502))
    assert response.status_code == (200 if progress else status), response.text
    assert response.text.count(message) == 1 and TOOL not in response.text
    if progress:
        assert PROGRESS in response.text and response.text.count("event: error") == 1
        assert "event: message_stop" not in response.text
    else:
        assert response.json()["error"]["code"] == code
    assert wire.denials == [
        {"jsonrpc": "2.0", "id": f"mock-permission-{i}",
         "result": {"outcome": {"outcome": "cancelled"}}} for i in range(count)]
    assert wire.methods.count("session/cancel") == 1 and not wire.streams and not wire.burst_seen
    app.state.stats_collector.flush()
    rows = client.get("/api/stats/events", params={"provider": "miora", "ok": 0}).json()["events"]
    assert len(rows) == 1 and (rows[0]["input_tokens"], rows[0]["output_tokens"]) == (12, 0)
    assert all(not c.disabled and c.err_count == 0 and not c.cooling_until
               and not c.model_cooldowns for c in app.state.credentials.candidates(["miora"]))
    wire.permission_burst = 0
    wire.next_turn = "success"
    recovered = client.post(path, headers=headers, json=body)
    assert recovered.status_code == 200 and "fixture complete" in recovered.text
    assert len(wire.prompts) == 3 and len(wire.denials) == count and not wire.streams
