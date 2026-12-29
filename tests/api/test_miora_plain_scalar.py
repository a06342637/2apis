"""API encoders preserve a scalar-looking ordinary answer with functions declared."""
import json

import pytest

from tests.api.test_miora_cloud_tool_followup import MODEL
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes


@pytest.mark.parametrize("protocol", ["chat", "responses", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
def test_scalar_answer_has_no_tool_calls_or_replays(wire_app, protocol, stream):
    app, client, wire = wire_app
    import_account(client)
    wait_for_probes(app, client)
    wire.next_turn = "plain"
    wire.plain_answer = "19"
    fn = {"name": "sample_lookup", "parameters": {"type": "object", "properties": {}}}
    body = {"model": MODEL, "stream": stream,
            "messages": [{"role": "user", "content": "Return only 19."}],
            "tools": [{"type": "function", "function": fn}]}
    path = "/v1/chat/completions"
    if protocol == "responses":
        path = "/v1/responses"
        body.pop("messages")
        body.update(input="Return only 19.", tools=[{"type": "function", **fn}])
    elif protocol == "anthropic":
        path = "/v1/messages"
        body.update(max_tokens=64, tools=[{"name": fn["name"], "input_schema": fn["parameters"]}])
    reply = client.post(path, headers=api_headers(app), json=body)
    assert reply.status_code == 200, reply.text
    assert len(wire.prompts) == 1 and wire.methods.count("session/prompt") == 1
    assert not wire.denials and not wire.streams
    if stream:
        chunks = [json.loads(line[6:]) for line in reply.text.splitlines()
                  if line.startswith("data: ") and line != "data: [DONE]"]
        assert all("error" not in chunk for chunk in chunks)
        if protocol == "chat":
            answer = "".join(choice.get("delta", {}).get("content") or ""
                             for c in chunks for choice in c.get("choices", []))
        elif protocol == "responses":
            answer = "".join(c["delta"] for c in chunks
                             if c.get("type") == "response.output_text.delta")
        else:
            answer = "".join(c.get("delta", {}).get("text", "") for c in chunks
                             if c.get("type") == "content_block_delta")
        assert answer == "19"
    else:
        data = reply.json()
        if protocol == "chat":
            assert data["choices"][0]["message"]["content"] == "19"
        elif protocol == "responses":
            assert data["output"][0]["content"][0]["text"] == "19"
        else:
            assert data["content"] == [{"type": "text", "text": "19"}]
    assert '"tool_use"' not in reply.text and '"function_call"' not in reply.text
