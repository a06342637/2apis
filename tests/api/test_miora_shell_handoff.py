"""Large caller registries still hand shell proposals and results across all APIs."""

import json

import pytest

from tests.api.test_miora_cloud_tool_followup import MODEL
from tests.api.test_miora_cloud_tool_followup import wire_app as wire_app
from tests.api.test_miora_integration import api_headers, import_account, wait_for_probes


@pytest.mark.parametrize("protocol", ["chat", "anthropic", "responses"])
def test_large_registry_hands_shell_to_caller_and_consumes_matching_result(wire_app, protocol):
    app, client, wire = wire_app
    import_account(client)
    wait_for_probes(app, client)
    headers = api_headers(app)
    command = "Write-Output 'CALLER SHELL FIXTURE'"
    functions = [{"name": "pwsh", "parameters": {"type": "object",
        "properties": {"command": {"type": "string"}}, "required": ["command"],
        "additionalProperties": False}}, *[{"name": f"fixture_{index}",
            "parameters": {"type": "object"}} for index in range(105)]]
    history = [{"role": "user", "content": "Run the caller shell fixture."},
               {"role": "user", "content": "继续"}]
    body = {"model": MODEL}
    if protocol == "anthropic":
        path = "/v1/messages"
        body.update(messages=history, max_tokens=512,
                    tools=[{"name": function["name"], "input_schema": function["parameters"]}
                           for function in functions])
    elif protocol == "responses":
        path = "/v1/responses"
        body.update(input=history, tools=[{"type": "function", **function}
                                        for function in functions])
    else:
        path = "/v1/chat/completions"
        body.update(messages=history, tools=[{"type": "function", "function": function}
                                            for function in functions])
    wire.next_turn = "native-handoff"
    wire.recovery_reply = json.dumps({"content": None, "tool_calls": [
        {"name": "caller__pwsh", "arguments": {"command": command}}]})
    first = client.post(path, headers=headers, json=body)
    assert first.status_code == 200, first.text
    answer = first.json()
    if protocol == "anthropic":
        call = answer["content"][0]
        assert call["type"] == "tool_use" and call["name"] == "pwsh"
        arguments, call_id = call["input"], call["id"]
    elif protocol == "responses":
        call = answer["output"][0]
        assert call["type"] == "function_call" and call["name"] == "pwsh"
        arguments, call_id = json.loads(call["arguments"]), call["call_id"]
    else:
        call = answer["choices"][0]["message"]["tool_calls"][0]
        assert call["function"]["name"] == "pwsh"
        arguments, call_id = json.loads(call["function"]["arguments"]), call["id"]
    assert arguments == {"command": command}
    assert "never send a native function invocation" in wire.prompts[0]
    names = json.loads(wire.prompts[0].split("\nAvailable caller function names: ", 1)[1])
    assert names == [f'caller__{function["name"]}' for function in functions]
    result = "CALLER SHELL FIXTURE"
    if protocol == "anthropic":
        body["messages"] += [{"role": "assistant", "content": [call]}, {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": call_id, "content": result}]}]
    elif protocol == "responses":
        body["input"] += [call, {"type": "function_call_output", "call_id": call_id,
                                 "output": result}]
    else:
        body["messages"] += [{"role": "assistant", "tool_calls": [call]},
                             {"role": "tool", "tool_call_id": call_id, "content": result}]
    body["input" if protocol == "responses" else "messages"].append(
        {"role": "user", "content": "继续"})
    wire.next_turn = "local-file-result"
    wire.local_answer = result
    second = client.post(path, headers=headers, json=body)
    assert second.status_code == 200 and result in second.text, second.text
    assert wire.methods.count("session/prompt") == 2
    assert len(wire.denials) == 1 and wire.methods.count("session/cancel") == 0
    assert call_id in wire.prompts[-1] and result in wire.prompts[-1]
    assert not wire.streams
