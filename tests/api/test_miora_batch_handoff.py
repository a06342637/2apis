"""Six caller reads, their returned results and continue use the same shared bridge."""

import json

import pytest

from tests.api.test_miora_cloud_tool_followup import MODEL
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes


@pytest.mark.parametrize("protocol", ["chat", "anthropic", "responses"])
@pytest.mark.parametrize("continue_message", [False, True])
def test_native_denial_hands_six_reads_to_caller_then_resumes(
    wire_app, tmp_path, protocol, continue_message
):
    app, client, wire = wire_app
    import_account(client)
    wait_for_probes(app, client)
    headers = api_headers(app)
    schema = {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"], "additionalProperties": False}
    message = {"role": "user", "content": "Review the six fixture files."}
    body = {"model": MODEL}
    if protocol == "anthropic":
        path = "/v1/messages"
        body.update(messages=[message], max_tokens=512,
                    tools=[{"name": "read", "input_schema": schema}])
    elif protocol == "responses":
        path = "/v1/responses"
        body.update(input=[message], tools=[{"type": "function", "name": "read",
                                            "parameters": schema}])
    else:
        path = "/v1/chat/completions"
        body.update(messages=[message], tools=[{"type": "function", "function": {
            "name": "read", "parameters": schema}}])
    files = []
    for index in range(6):
        fixture = tmp_path / f"fixture-{index}.txt"
        fixture.write_text(f"CALLER RESULT {index}", encoding="utf-8")
        files.append(fixture)
    wire.next_turn = "native-handoff"
    wire.recovery_reply = json.dumps({"content": None, "tool_calls": [
        {"name": "read", "arguments": {"path": fixture.name}} for fixture in files]})
    first = client.post(path, headers=headers, json=body)
    assert first.status_code == 200, first.text
    answer = first.json()
    if protocol == "anthropic":
        calls = answer["content"]
        arguments = [call["input"] for call in calls]
        assert all(call["type"] == "tool_use" and call["name"] == "read" for call in calls)
        ids = [call["id"] for call in calls]
    elif protocol == "responses":
        calls = answer["output"]
        arguments = [json.loads(call["arguments"]) for call in calls]
        assert all(call["type"] == "function_call" and call["name"] == "read" for call in calls)
        ids = [call["call_id"] for call in calls]
    else:
        calls = answer["choices"][0]["message"]["tool_calls"]
        arguments = [json.loads(call["function"]["arguments"]) for call in calls]
        assert all(call["function"]["name"] == "read" for call in calls)
        assert answer["choices"][0]["finish_reason"] == "tool_calls"
        ids = [call["id"] for call in calls]
    assert len(calls) == len(set(ids)) == 6
    assert arguments == [{"path": fixture.name} for fixture in files]
    results = [fixture.read_text(encoding="utf-8") for fixture in files]
    if protocol == "anthropic":
        body["messages"] += [{"role": "assistant", "content": calls}, {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": call_id, "content": result}
                        for call_id, result in zip(ids, results, strict=True)]}]
    elif protocol == "responses":
        body["input"] += [*calls, *[{"type": "function_call_output", "call_id": call_id,
                                     "output": result}
                                    for call_id, result in zip(ids, results, strict=True)]]
    else:
        body["messages"] += [{"role": "assistant", "tool_calls": calls},
            *[{"role": "tool", "tool_call_id": call_id, "content": result}
              for call_id, result in zip(ids, results, strict=True)]]
    if continue_message:
        body["input" if protocol == "responses" else "messages"].append(
            {"role": "user", "content": "继续"})
    wire.next_turn = "local-file-result"
    wire.local_answer = results[-1]
    second = client.post(path, headers=headers, json=body)
    assert second.status_code == 200 and results[-1] in second.text, second.text
    assert len(wire.prompts) == wire.methods.count("session/prompt") == 2
    assert all(result in wire.prompts[-1] for result in results)
    assert "Match each tool_call_id" in wire.prompts[-1]
    assert "Do not repeat a successful call" in wire.prompts[-1]
    assert len(wire.denials) == 1 and wire.methods.count("session/cancel") == 0
    assert not wire.streams
