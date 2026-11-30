"""Verify Miora hands a declared read function to the caller on the real API wire."""

import json

import pytest

from tests.api.test_miora_cloud_tool_followup import MODEL
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes


@pytest.mark.parametrize("protocol", ["chat", "anthropic", "responses"])
@pytest.mark.parametrize("mode", ["direct", "after-cloud-block", "same-turn-recovery"])
def test_caller_reads_fixture_and_returns_result(wire_app, tmp_path, protocol, mode):
    app, client, wire = wire_app
    import_account(client)
    wait_for_probes(app, client)
    headers = api_headers(app)
    schema = {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"], "additionalProperties": False}
    message = {"role": "user", "content": "Read fixture.txt and tell me its contents."}
    body = {"model": MODEL}
    if protocol == "anthropic":
        path = "/v1/messages"
        body.update(messages=[message], tools=[{"name": "read", "input_schema": schema}],
                    max_tokens=128)
    elif protocol == "responses":
        path = "/v1/responses"
        body.update(input=[message], tools=[{"type": "function", "name": "read",
                                            "parameters": schema}])
    else:
        path = "/v1/chat/completions"
        body.update(messages=[message], tools=[{"type": "function", "function": {
            "name": "read", "parameters": schema}}])
    offset = 0
    after_block = mode == "after-cloud-block"
    recovery = mode == "same-turn-recovery"
    if after_block:
        wire.next_turn = "cloud-only"
        blocked = client.post(path, headers=headers, json=body)
        assert blocked.status_code == 422, blocked.text
        assert blocked.json()["error"]["code"] == "upstream_tool_blocked"
        assert "tool_calls" not in blocked.text and len(wire.prompts) == 1
        assert wire.denials == [{"jsonrpc": "2.0", "id": "mock-permission-0",
                                "result": {"outcome": {"outcome": "cancelled"}}}]
        assert wire.methods.count("session/cancel") == 1 and not wire.streams
        offset = 1
    wire.next_turn = "local-file-with-metadata" if after_block else "local-file"
    if recovery:
        wire.next_turn = "native-handoff"
        wire.recovery_reply = json.dumps({"content": None, "tool_calls": [
            {"name": "read", "arguments": {"path": "fixture.txt"}}]})
    first = client.post(path, headers=headers, json=body | {"stream": True})
    assert first.status_code == 200, first.text
    assert first.headers["content-type"].startswith("text/event-stream")
    data = [json.loads(line[6:]) for line in first.text.splitlines()
            if line.startswith("data: {")]
    denials = int(after_block or recovery)
    assert "Client handoff:" in wire.prompts[offset] and len(wire.denials) == denials
    assert "discarded draft" not in first.text and "native-fixture" not in first.text
    assert "upstream-fixture-id" not in first.text
    if protocol == "anthropic":
        call = next(row["content_block"] for row in data
                    if row.get("type") == "content_block_start"
                    and row["content_block"]["type"] == "tool_use")
        args = json.loads("".join(row["delta"]["partial_json"] for row in data
                                  if row.get("delta", {}).get("type") == "input_json_delta"))
        assert call["name"] == "read"
        call["input"] = args
    elif protocol == "responses":
        call = next(row["item"] for row in data if row.get("type") == "response.output_item.done"
                    and row["item"]["type"] == "function_call")
        assert call["name"] == "read"
        args = json.loads(call["arguments"])
    else:
        calls = [item for row in data for choice in row["choices"]
                 for item in choice.get("delta", {}).get("tool_calls", [])]
        call = calls[0]
        assert call["function"]["name"] == "read"
        args = json.loads("".join(part["function"].get("arguments", "") for part in calls))
    # Exercise a real local read on a disposable file, never on a model-selected path.
    fixture = tmp_path / "fixture.txt"
    fixture.write_text("LOCAL FIXTURE CONTENT FROM CLIENT", encoding="utf-8")
    assert args == {"path": fixture.name}
    content = fixture.read_text(encoding="utf-8")
    if protocol == "anthropic":
        body["messages"] += [{"role": "assistant", "content": [call]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"],
                                          "content": content}]}]
    elif protocol == "responses":
        body["input"] += [call, {"type": "function_call_output", "call_id": call["call_id"],
                                  "output": content}]
    else:
        body["messages"] += [{"role": "assistant", "tool_calls": [{"type": "function",
            "id": call["id"], "function": {"name": "read", "arguments": json.dumps(args)}}]},
            {"role": "tool", "tool_call_id": call["id"], "content": content}]
    wire.local_answer = content
    wire.next_turn = "local-file-result"
    second = client.post(path, headers=headers, json=body)
    assert second.status_code == 200 and content in second.text, second.text
    assert len(wire.prompts) == 2 + offset and content in wire.prompts[-1]
    assert len(wire.denials) == denials and wire.methods.count("session/cancel") == offset
    assert not wire.streams
