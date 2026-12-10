"""Regression for a malformed Miora client-tool proposal after submission."""

import pytest

from tests.api.test_miora_cloud_tool_followup import PROGRESS, conversation, tool_result
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes


@pytest.mark.parametrize("anthropic", [False, True], ids=["openai", "anthropic"])
@pytest.mark.parametrize(("stream", "progress"), [(False, False), (True, False), (True, True)],
                         ids=["json", "sse-before-headers", "sse-after-progress"])
def test_invalid_client_tool_response_does_not_replay_or_penalize(wire_app, anthropic, stream,
                                                                  progress):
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
    wire.next_turn = "malformed-progress" if progress else "malformed"
    response = client.post(path, headers=headers, json=body | {"stream": stream})
    assert len(wire.prompts) == 2, f"unexpected submitted prompts: {len(wire.prompts)}"
    assert "not_declared" not in response.text
    if not progress:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "upstream_invalid_tool_response"
    else:
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        assert PROGRESS in response.text
        assert response.text.count("Miora 客户端工具响应不符合约定的 JSON 格式") == 1
        if anthropic:
            assert response.text.count("event: error") == 1
            assert "event: message_stop" not in response.text
        else:
            assert '"code": "upstream_invalid_tool_response"' in response.text
            assert response.text.count("data: [DONE]") == 1
    assert not wire.denials and wire.methods.count("session/cancel") == 0 and not wire.streams
    assert all(not c.disabled and c.err_count == 0 and not c.cooling_until
               and not c.model_cooldowns for c in app.state.credentials.candidates(["miora"]))
    app.state.stats_collector.flush()
    recorded = client.get("/api/stats/events", params={"provider": "miora", "ok": 0}).json()
    assert len(recorded["events"]) == 1
    assert recorded["events"][0]["error_type"] == "upstream_invalid_tool_response"
    assert recorded["events"][0]["input_tokens"] == 12
    assert recorded["events"][0]["output_tokens"] == 0
