from __future__ import annotations

import copy
import json

import pytest

from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.miora import tools as tools_mod
from src.provider.miora.tools import (
    MioraCapabilityError,
    MioraToolRequestError,
    _matches,
    declared_tool_names,
    parse_image_block,
    parse_response,
    prepare_prompt,
)


def payload(**extra):
    return {
        "messages": [{"role": "user", "content": "Read the source file"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                },
            },
            {"type": "function", "function": {"name": "search", "parameters": {}}},
        ],
        **extra,
    }


def envelope(calls=None, content=None):
    return json.dumps({"content": content, "tool_calls": calls or []})


def call(name="read_file", **arguments):
    return {"name": name, "arguments": arguments}


def test_prompt_history_no_execution_or_mutation():
    request = payload(parallel_tool_calls=False)
    request["messages"] = [
        {"role": "system", "content": "Act as coding assistant"},
        {"role": "assistant", "tool_calls": [{"id": "t", "function": {"name": "read_file"}}]},
        {"role": "tool", "tool_call_id": "t", "content": "File contents"},
        {"role": "user", "content": "Explain the file"},
    ]
    original = copy.deepcopy(request)
    result = prepare_prompt(request)
    assert result[0]["type"] == "text"
    text = result[0]["text"]
    assert "Do not execute any" in text
    assert "at most one tool" in text
    assert text.index("Client handoff:") > text.index("File contents")
    assert "wait for its result" in text
    assert "File contents" in text and '"role":"system"' in text
    assert '"tool_call_id":"t"' in text and "read_file" in text
    assert request == original
    assert "Client functions" not in prepare_prompt({"messages": []})[0]["text"]
    assert "Conversation JSON" in prepare_prompt({})[0]["text"]
    assert "at most one tool" not in prepare_prompt(payload())[0]["text"]


@pytest.mark.parametrize("continue_message", [False, True])
def test_parallel_client_read_batch_resumes_original_task(continue_message):
    paths = [rf"C:\DshFixture\file-{i}.txt" for i in range(6)]
    calls = [{"id": f"call_fixture_{i}", "type": "function", "function": {
        "name": "read_file", "arguments": json.dumps({"path": path})}}
        for i, path in enumerate(paths)]
    outcomes = [{"role": "tool", "tool_call_id": call["id"],
                 "content": f"<path>{path}</path>\n<content>{i}: sample</content>"}
                for i, (call, path) in enumerate(zip(calls, paths, strict=True))]
    history = [
        {"role": "user", "content": "Review the fixture files."},
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "Reading the fixtures.", "tool_calls": calls},
        *outcomes,
    ]
    if continue_message:
        history.append({"role": "user", "content": "继续"})
    text = prepare_prompt(payload(messages=history))[0]["text"]
    messages, handoff = text.split("\nConversation JSON:\n", 1)[1].split("\nClient handoff:", 1)
    loaded = json.loads(messages)
    assert len(loaded) == len(history)
    assert [c["function"]["name"] for c in loaded[2]["tool_calls"]] == ["caller__read_file"] * 6
    assert [c["id"] for c in loaded[2]["tool_calls"]] == [c["id"] for c in calls]
    assert loaded[3:] == history[3:]
    assert "Match each tool_call_id to its earlier assistant call" in handoff
    assert "Do not repeat a successful call" in handoff
    assert "a declared caller function proposal as one JSON object" in handoff
    assert "never send a native function invocation" in handoff


def test_output_budget():
    assert "within 50 tokens" in prepare_prompt({"max_tokens": 50})[0]["text"]
    assert (
        "within 20 tokens"
        in prepare_prompt({"max_completion_tokens": 20, "max_tokens": 50})[0]["text"]
    )
    assert "output budget" not in prepare_prompt({"max_tokens": None})[0]["text"]
    assert "within 8192 tokens" in prepare_prompt(
        {"max_completion_tokens": None, "max_tokens": 8192})[0]["text"]
    assert "output budget" not in prepare_prompt({"maxTokens": 128000})[0]["text"]
    with pytest.raises(MioraToolRequestError):
        prepare_prompt({"max_completion_tokens": 0, "max_tokens": 8192})
    for budget in (0, -1, True, "5", 5.0):
        with pytest.raises(MioraToolRequestError, match="正整数"):
            prepare_prompt({"max_tokens": budget})


def test_alias_history_messages_covers_edge_shapes_without_mutating():
    from src.provider.miora.tools import _alias_history_messages

    raw = [
        "non-dict-sentinel",
        {"role": "assistant", "tool_calls": [
            "bad-call",
            {"id": "c1", "function": {"name": "undeclared", "arguments": "{}"}},
        ]},
        {"role": "assistant", "tool_calls": [
            {"id": "c2", "function": {"name": "read_file", "arguments": '{"path":"a"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": "ok"},
        {"role": "tool", "tool_call_id": "c1", "name": "undeclared", "content": "ok"},
        {"role": "user", "content": "done"},
    ]
    snapshot = copy.deepcopy(raw)
    assert _alias_history_messages(raw, {}) is raw
    aliased = _alias_history_messages(raw, {"read_file": "caller__read_file"})
    assert raw == snapshot
    assert aliased[0] == "non-dict-sentinel"
    assert aliased[1] is raw[1]
    assert aliased[2]["tool_calls"][0]["function"]["name"] == "caller__read_file"
    assert aliased[3]["name"] == "caller__read_file"
    assert aliased[4] is raw[4]
    assert aliased[5] is raw[5]


def test_long_agent_history_preserves_caller_registry_and_final_transport_contract():
    command = "Write-Output 'CALLER FIXTURE'"
    functions = [{"type": "function", "function": {"name": "pwsh", "parameters": {
        "type": "object", "properties": {"command": {"type": "string"}},
        "required": ["command"], "additionalProperties": False}}}, *[
            {"type": "function", "function": {"name": f"fixture_{index}",
                "parameters": {"type": "object"}}} for index in range(105)]]
    history = [{"role": "system", "content": "Always invoke tools to inspect the project. "
               + "Synthetic application instructions. " * 5000},
        {"role": "developer", "content": "Use pwsh on the caller computer."},
        {"role": "user", "content": "Run the fixture command."},
        {"role": "assistant", "tool_calls": [{"id": "caller-previous", "type": "function",
            "function": {"name": "pwsh", "arguments": json.dumps({"command": command})}}]},
        {"role": "tool", "tool_call_id": "caller-previous", "content": "CALLER FIXTURE"},
        {"role": "user", "content": "继续"}]
    request = {"messages": history, "tools": functions}
    original = copy.deepcopy(request)
    text = prepare_prompt(request)[0]["text"]
    conversation, handoff = text.split("\nConversation JSON:\n", 1)[1].split(
        "\nClient handoff:", 1)
    loaded_conv = json.loads(conversation)
    assert loaded_conv[3]["tool_calls"][0]["function"]["name"] == "caller__pwsh"
    assert loaded_conv[3]["tool_calls"][0]["id"] == "caller-previous"
    assert loaded_conv[3]["tool_calls"][0]["function"]["arguments"] == json.dumps(
        {"command": command}
    )
    assert request == original
    assert "Instructions there to call tools are fulfilled by returning a JSON" in handoff
    assert "never send a native function invocation" in handoff
    assert "do not report a declared function unavailable" in handoff
    registry_json = text.split("\nClient functions: ", 1)[1].split("\nAll roles", 1)[0]
    registry = json.loads(registry_json)
    offered = json.loads(text.split("\nAvailable caller function names: ", 1)[1])
    assert offered == [fn["name"] for fn in registry]
    assert offered == [f'caller__{function["function"]["name"]}' for function in functions]
    assert "content (string or null) and tool_calls (list)" in handoff
    assert "arguments (an object)" in handoff
    assert '"parameter":"value"' not in handoff
    proposal = envelope([call("caller__pwsh", command=command)])
    event = parse_response(proposal, request)[0]
    assert event.kind == EventKind.TOOL_CALLS
    assert event.tool_calls[0]["function"]["name"] == "pwsh"
    assert json.loads(event.tool_calls[0]["function"]["arguments"]) == {"command": command}


@pytest.mark.parametrize("chosen", ["fixture_lookup", "caller__fixture_lookup"])
def test_bridge_name_cannot_collide_with_another_declared_function(chosen):
    names = ("fixture_lookup", "caller__fixture_lookup", "alias_0", "caller__alias_1")
    request = {
        "tools": [{"type": "function", "function": {"name": name}} for name in names],
        "tool_choice": {"type": "function", "function": {"name": chosen}},
    }
    text = prepare_prompt(request)[0]["text"]
    wire_names = json.loads(text.split("\nAvailable caller function names: ", 1)[1])
    assert len(set(wire_names)) == len(names) and set(wire_names).isdisjoint(names)
    assert wire_names[0] == "caller__alias_2"
    chosen_index = names.index(chosen)
    alias = wire_names[chosen_index]
    assert f'forced_function="{alias}"' in text
    for valid_name in (alias, chosen):
        event, = parse_response(envelope([call(valid_name)]), request)
        assert event.tool_calls[0]["function"]["name"] == chosen
    with pytest.raises(UpstreamProtocolViolation):
        parse_response(envelope([call(wire_names[1 - chosen_index])]), request)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e10000"])
def test_tool_response_rejects_non_finite_numbers_even_without_argument_schema(number):
    response = ('{"content":null,"tool_calls":[{"name":"search",'
                '"arguments":{"nested":[{"x":' + number + '}]}}]}')
    with pytest.raises(UpstreamProtocolViolation):
        parse_response(response, payload())


@pytest.mark.parametrize("constraint,value,accepted", [
    ({"enum": [1]}, True, False), ({"enum": [True]}, 1, False),
    ({"const": False}, True, False), ({"enum": [True]}, True, True),
    ({"enum": [1]}, 1.0, True), ({"const": 1.0}, 1, True),
    ({"enum": [{"x": True}]}, {"x": 1}, False),
    ({"const": {"x": [True]}}, {"x": [1]}, False),
    ({"enum": [{"x": [1]}]}, {"x": [1.0]}, True),
    ({"enum": [{}]}, {}, True), ({"enum": [{}]}, [], False),
    ({"enum": [{"x": 1}]}, {"y": 1}, False),
    ({"enum": [[1]]}, [1, 2], False), ({"enum": [[1]]}, "1", False),
    ({"const": []}, [], True),
])
def test_enum_and_const_follow_json_equality_not_python_bool_number_equality(
        constraint, value, accepted):
    request = payload()
    request["tools"][1]["function"]["parameters"] = {"properties": {"x": constraint}}
    response = envelope([call("search", x=value)])
    if accepted:
        events = parse_response(response, request)
        assert json.loads(events[0].tool_calls[0]["function"]["arguments"])["x"] == value
    else:
        with pytest.raises(UpstreamProtocolViolation):
            parse_response(response, request)


@pytest.mark.parametrize(
    "tools",
    [
        None,
        {},
        [None],
        [{"type": "web_search"}],
        [{"type": "function", "function": None}],
        [{"type": "other", "function": {"name": "t"}}],
        [{"type": "function", "function": {"name": ""}}],
        [{"type": "function", "function": {"name": 1}}],
        [{"type": "function", "function": {"name": "   "}}],
        [{"type": "function", "function": {"name": "t", "parameters": []}}],
    ],
)
def test_invalid_definitions(tools):
    with pytest.raises(MioraToolRequestError) as error:
        prepare_prompt({"tools": tools})
    assert error.value.kind() == ErrKind.INVALID


def test_duplicate_tools_and_default_parameters():
    definition = {"type": "function", "function": {"name": "t"}}
    with pytest.raises(MioraToolRequestError, match="不重复"):
        prepare_prompt({"tools": [definition, definition]})
    result = parse_response(envelope([call("t", x=1)]), {"tools": [definition]})
    assert result[0].tool_calls[0]["function"]["name"] == "t"


@pytest.mark.parametrize(
    "choice",
    [
        None,
        [],
        "invalid",
        {"type": "other"},
        {"type": "function"},
        {"type": "function", "function": None},
        {"type": "function", "function": {"name": 1}},
        {"type": "function", "function": {"name": "unknown"}},
    ],
)
def test_invalid_choice(choice):
    with pytest.raises(MioraToolRequestError):
        prepare_prompt(payload(tool_choice=choice))


def test_required_needs_definitions_and_messages_shape():
    with pytest.raises(MioraToolRequestError, match="至少一个"):
        prepare_prompt({"tool_choice": "required"})
    with pytest.raises(MioraToolRequestError, match="对话列表"):
        prepare_prompt({"messages": "text"})


def test_calls_text_and_fenced_json():
    events = parse_response(envelope([call(path="main.py")], "Need to read source"), payload())
    assert events[0].kind == EventKind.CONTENT
    assert events[1].kind == EventKind.TOOL_CALLS
    tool = events[1].tool_calls[0]
    assert tool["index"] == 0 and tool["id"].startswith("call_")
    assert tool["type"] == "function"
    assert json.loads(tool["function"]["arguments"]) == {"path": "main.py"}
    assert (
        parse_response("```json\n" + envelope(content="text") + "\n```", payload())[0].content
        == "text"
    )
    assert (
        parse_response("```\n" + envelope(content="text") + "\n```", payload())[0].content == "text"
    )
    assert parse_response(envelope(), payload()) == []
    assert parse_response("plain text", {})[0].content == "plain text"
    assert parse_response("", {}) == []
    calls = parse_response(envelope([call(path="a"), call(path="b")]), payload())[0].tool_calls
    assert [item["index"] for item in calls] == [0, 1]
    assert calls[0]["id"] != calls[1]["id"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        ' {"content":"truncated"',
        'Here is the result: {"tool_calls": [',
        '```json\n{"content":',
        "[]",
        "{}",
        '{"content":1,"tool_calls":[]}',
        '{"content":null,"tool_calls":{}}',
        '{"content":null,"tool_calls":[],"extra":1}',
        envelope([None]),
        envelope([{}]),
        envelope([{**call(path="x"), "extra": 1}]),
        envelope([{"name": 1, "arguments": {}}]),
        envelope([call("unknown")]),
        envelope([{"name": "search", "arguments": "not-json"}]),
        envelope([{"name": "search", "arguments": "[]"}]),
        envelope([{"name": "search", "arguments": "{}", "type": "cloud"}]),
        envelope([{"name": "read_file", "type": "cloud", "path": "x"}]),
        envelope([{"name": "read_file", "unknown_prop": "x"}]),
        envelope([{"name": "search"}]),
        '{"extra":[{}}',
        '{"tool_calls":1,"content":[1}}',
        r'{"broken":"\s"',
        "{{}}",
        envelope([call()]),
        envelope([call(path=3)]),
        envelope([call(path="x", unknown=True)]),
    ],
)
def test_invalid_output(text):
    with pytest.raises(UpstreamProtocolViolation) as error:
        parse_response(text, payload())
    assert "secret" not in str(error.value)
    assert error.value.summary == "Miora returned an invalid client tool response"


@pytest.mark.parametrize("choice", ["auto", "none"])
@pytest.mark.parametrize("text", [
    "普通回答", "[a link](https://example.test)", "```python\npass\n```",
    '# Review\n\nUse `"tool_calls": []` in the test fixture.',
    'Example:\n```json\n{"tool_calls": []}\n```\nThis is documentation.',
    'The `"tool_calls":` key is documented here.',
])
def test_ordinary_reply_is_text_and_never_a_tool(choice, text):
    events = parse_response(text, payload(tool_choice=choice))
    assert [(e.kind, e.content) for e in events] == [(EventKind.CONTENT, text)]


@pytest.mark.parametrize("metadata", [{}, {"id": "upstream-call", "index": 9}])
def test_standard_text_bridge_proposal_validates_and_generates_its_own_call_id(metadata):
    shape = {"type": "function", "function": {
        "name": "read_file", "arguments": '{"path":"fixture.txt"}'}, **metadata}
    event, = parse_response(envelope([shape]), payload())
    tool, = event.tool_calls
    assert event.kind == EventKind.TOOL_CALLS and tool["id"].startswith("call_")
    assert tool["index"] == 0
    assert tool["function"]["name"] == "read_file"
    assert json.loads(tool["function"]["arguments"]) == {"path": "fixture.txt"}


@pytest.mark.parametrize("shape", [
    {"type": "cloud", "function": {}},
    {"type": "function"},
    {"type": "function", "function": {"name": "read_file", "arguments": '{"path":"f"}'},
     "unexpected": True},
    {"type": "function", "function": None},
    {"type": "function", "function": {"name": "read_file"}},
    {"type": "function", "function": {"name": "read_file", "arguments": {}}},
    *[{"type": "function", "function": {"name": "read_file", "arguments": arg}}
      for arg in ("not json", "true", '{"path": 42}', '{"path": NaN}',
                  "[" * 1500 + "]" * 1500)],
    {"type": "function", "function": {"name": "undeclared", "arguments": "{}"}},
])
def test_unsafe_or_invalid_standard_shape_never_becomes_a_tool(shape):
    with pytest.raises(UpstreamProtocolViolation):
        parse_response(envelope([shape]), payload())


@pytest.mark.parametrize("choice", [
    "required", {"type": "function", "function": {"name": "read_file"}},
])
def test_ordinary_reply_cannot_fulfill_required_or_forced_tool(choice):
    with pytest.raises(UpstreamProtocolViolation, match="JSON 格式"):
        parse_response("ordinary text", payload(tool_choice=choice))


def test_none_prompt_does_not_offer_function_definitions():
    text = prepare_prompt(payload(tool_choice="none"))[0]["text"]
    assert "ordinary text answer" in text
    assert "read_file" not in text
    assert "Client functions" not in text
    assert "Client handoff:" not in text


def test_choices_and_parallel_limit():
    text = envelope([call(path="main.py")])
    assert parse_response(text, payload(tool_choice="required"))[0].kind == EventKind.TOOL_CALLS
    assert (
        parse_response(envelope(content="answer"), payload(tool_choice="none"))[0].content
        == "answer"
    )
    forced = {"type": "function", "function": {"name": "read_file"}}
    prompt = prepare_prompt(payload(tool_choice=forced))[0]["text"]
    assert 'forced_function="caller__read_file"' in prompt
    assert parse_response(text, payload(tool_choice=forced))[0].kind == EventKind.TOOL_CALLS
    for body, values in (
        (text, {"tool_choice": "none"}),
        (envelope(), {"tool_choice": "required"}),
        (envelope(), {"tool_choice": forced}),
        (envelope([call("search")]), {"tool_choice": forced}),
        (envelope([call(path="a"), call(path="b")]), {"parallel_tool_calls": False}),
    ):
        with pytest.raises(UpstreamProtocolViolation):
            parse_response(body, payload(**values))


@pytest.mark.parametrize(
    ("value", "schema", "expected"),
    [
        ({}, True, True),
        ({}, False, False),
        ({}, None, False),
        ({}, {"type": "object"}, True),
        ([], {"type": "array"}, True),
        ("s", {"type": "string"}, True),
        (True, {"type": "boolean"}, True),
        (None, {"type": "null"}, True),
        (1.0, {"type": "integer"}, True),
        (1.5, {"type": "integer"}, False),
        (1.5, {"type": "number"}, True),
        (10**500, {"type": "integer"}, True),
        (True, {"type": "integer"}, False),
        (float("inf"), {"type": "number"}, False),
        ("s", {"type": "unknown"}, False),
        ("s", {"type": 5}, False),
        (None, {"type": ["string", "null"]}, True),
        ("a", {"enum": ["a", "b"]}, True),
        ("c", {"enum": ["a", "b"]}, False),
        ("a", {"const": "a"}, True),
        ("b", {"const": "a"}, False),
        (1, {"allOf": [{"type": "integer"}, {"minimum": 0}]}, True),
        (-1, {"allOf": [{"type": "integer"}, {"minimum": 0}]}, False),
        (None, {"anyOf": [{"type": "null"}, {"type": "string"}]}, True),
        (3, {"anyOf": [{"type": "null"}, {"type": "string"}]}, False),
        (3, {"oneOf": [{"type": "integer"}, {"type": "string"}]}, True),
        (3, {"oneOf": [{"type": "integer"}, {"type": "number"}]}, False),
        ({"a": "s"}, {"required": ["a"], "properties": {"a": {"type": "string"}}}, True),
        ({}, {"required": ["a"]}, False),
        ({"b": 2}, {"properties": {}, "additionalProperties": False}, False),
        ([1, 2], {"items": {"type": "integer"}, "minItems": 1, "maxItems": 2}, True),
        ([], {"minItems": 1}, False),
        ([1, 2], {"maxItems": 1}, False),
        (["s"], {"items": {"type": "integer"}}, False),
        ("ss", {"minLength": 1, "maxLength": 2}, True),
        ("", {"minLength": 1}, False),
        ("ss", {"maxLength": 1}, False),
        (2, {"minimum": 1, "maximum": 2}, True),
        (0, {"minimum": 1}, False),
        (3, {"maximum": 2}, False),
        (float("nan"), {}, False),
        (False, {}, True),
        (None, {}, True),
    ],
)
def test_function_schema(value, schema, expected):
    assert _matches(value, schema, schema) == expected


def test_local_refs_depth_and_malformed_schema():
    schema = {
        "$defs": {"p/~": {"type": "string"}},
        "properties": {"path": {"$ref": "#/$defs/p~1~0"}},
        "required": ["path"],
    }
    assert _matches({"path": "x"}, schema, schema)
    assert not _matches({"path": 2}, schema, schema)
    assert not _matches({}, {"$ref": "https://external.invalid/schema"}, {})
    assert not _matches({}, {"$ref": 3}, {})
    assert not _matches({}, {"$ref": "#/missing"}, {})
    assert not _matches({}, {"$ref": "#/a/b"}, {"a": "not-object"})
    circular = {"$defs": {"loop": {"$ref": "#/$defs/loop"}}, "$ref": "#/$defs/loop"}
    assert not _matches({}, circular, circular)
    for malformed in (
        {"properties": None},
        {"type": "object", "required": 2},
        {"properties": {"path": {"minLength": "bad"}}},
    ):
        request = payload()
        request["tools"][0]["function"]["parameters"] = malformed
        with pytest.raises(MioraToolRequestError):
            parse_response(envelope([call(path="x")]), request)


@pytest.mark.parametrize(
    "schema",
    [
        {"properties": None},
        {"properties": {1: {}}},
        {"properties": {"path": None}},
        {"definitions": []},
        {"$defs": {"nested": []}},
        {"required": None},
        {"required": [1]},
        {"required": ["x", "x"]},
        {"items": []},
        {"additionalProperties": None},
        {"enum": None},
        {"enum": []},
        {"allOf": {}},
        {"anyOf": []},
        {"oneOf": [None]},
        {"type": []},
        {"type": None},
        {"type": ["string", 3]},
        {"type": "not-json-type"},
        {"minimum": "bad"},
        {"maximum": float("inf")},
        {"minItems": -1},
        {"maxLength": 0.5},
        {"$ref": None},
        {"$ref": "https://external.invalid/schema"},
        {"$ref": "#/missing"},
        {"$ref": "#/x/y", "x": "not-object"},
        {"$ref": "#/schemas/invalid", "schemas": {"invalid": {"required": None}}},
    ],
)
def test_bad_schema_is_request_error_before_prompt(schema):
    request = payload()
    request["tools"][0]["function"]["parameters"] = schema
    with pytest.raises(MioraToolRequestError) as error:
        prepare_prompt(request)
    assert error.value.kind() == ErrKind.INVALID


def test_schema_definitions_refs_and_unknown_keywords():
    request = payload()
    request["tools"][0]["function"]["parameters"] = {
        "type": ["object", "null"],
        "enum": [{"path": "x"}, None],
        "required": [],
        "properties": {"path": {"$ref": "#/$defs/path"}},
        "$defs": {"path": {"type": "string", "minLength": 0, "maxLength": 100}},
        "definitions": {"unused": True},
        "items": False,
        "additionalProperties": False,
        "anyOf": [True, False],
        "oneOf": [{"type": "object"}, {"type": "null"}],
        "allOf": [True],
        "minimum": -1,
        "maximum": 3,
        "minItems": 0,
        "maxItems": 2,
        "unknown-extension": {"anything": "is preserved"},
    }
    assert "unknown-extension" in prepare_prompt(request)[0]["text"]
    request["tools"][0]["function"]["parameters"] = {
        "$defs": {"recursive": {"$ref": "#/$defs/recursive"}},
        "$ref": "#/$defs/recursive",
    }
    assert prepare_prompt(request)[0]["type"] == "text"
    request["tools"][0]["function"]["parameters"] = {
        "$defs": {"closed": False},
        "$ref": "#/$defs/closed",
    }
    assert prepare_prompt(request)[0]["type"] == "text"
    deep: dict = {}
    for _ in range(34):
        deep = {"properties": {"nested": deep}}
    request["tools"][0]["function"]["parameters"] = deep
    with pytest.raises(MioraToolRequestError, match="32"):
        prepare_prompt(request)


def test_real_world_flat_string_args_inlined_props_and_escape_repairs(caplog):
    from src.provider.miora.tools import _escape_invalid_backslashes

    # 1. Flat call with stringified JSON arguments (including unescaped regex/Windows backslashes)
    raw_args = r'{"path":"C:\Users\demo\spec.txt"}'
    events = parse_response(
        envelope([{"name": "read_file", "arguments": raw_args, "id": "ignored", "index": 4}]),
        payload(),
    )
    assert events[0].kind == EventKind.TOOL_CALLS
    assert json.loads(events[0].tool_calls[0]["function"]["arguments"]) == {
        "path": r"C:\Users\demo\spec.txt",
    }

    # 2. Top-level inlined properties matching declared schema
    inlined = parse_response(
        envelope([{"name": "read_file", "path": "src/main.py", "type": "function"}]),
        payload(),
    )
    assert json.loads(inlined[0].tool_calls[0]["function"]["arguments"]) == {"path": "src/main.py"}

    # 3. Missing closing ']' before final '}' on long tool_calls envelope + valid escapes kept
    missing_bracket = (
        r'{"content":null,"tool_calls":[{"name":"read_file",'
        r'"arguments":{"path":"line1\n\u0041\\\tC:\work"}}}'
    )
    repaired = parse_response(missing_bracket, payload())
    assert json.loads(repaired[0].tool_calls[0]["function"]["arguments"]) == {
        "path": "line1\nA\\\tC:\\work",
    }

    # 4. Trailing lone backslash and invalid \u short sequence inside string literal
    assert _escape_invalid_backslashes('"\\u12\\') == '"\\\\u12\\\\'

    # 5. Rejection logs a controlled reason without echoing upstream text
    caplog.clear()
    with pytest.raises(UpstreamProtocolViolation):
        parse_response('{"content":null,"tool_calls":[{"name":"secret_fn","arguments":{}}]}',
                       payload())
    assert "Miora client tool response rejected: reason=" in caplog.text
    assert "secret_fn" not in caplog.text


def test_caller_prefixed_tool_names_normalize_to_declared_functions():
    prompt_blocks = prepare_prompt(payload())
    text = prompt_blocks[0]["text"]
    assert '"name":"caller__read_file"' in text
    assert '"Available caller function names: ["caller__read_file","caller__search"]' in (
        '"Available' + text.split("Available", 1)[1]
    )

    events = parse_response(
        envelope([{"name": "caller__read_file", "arguments": {"path": "README.md"}}]),
        payload(),
    )
    assert events[0].tool_calls[0]["function"]["name"] == "read_file"

    inlined = parse_response(
        envelope([{"name": "caller__read_file", "path": "README.md"}]),
        payload(),
    )
    assert inlined[0].tool_calls[0]["function"]["name"] == "read_file"

    standard = parse_response(
        envelope([{
            "type": "function",
            "function": {"name": "caller__read_file", "arguments": '{"path":"README.md"}'},
        }]),
        payload(),
    )
    assert standard[0].tool_calls[0]["function"]["name"] == "read_file"

    with pytest.raises(UpstreamProtocolViolation):
        parse_response(
            envelope([{"name": "caller__undeclared", "arguments": {}}]),
            payload(),
        )


def test_inline_base64_image_extraction_and_validation(monkeypatch):
    b64 = "AQID"
    messages = [
        {"role": "system", "content": "Inspect image"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is this?"},
                {"type": "image_url", "image_url": {"url": f"data:IMAGE/PNG;base64, {b64}\n"}},
            ],
        },
    ]
    original = copy.deepcopy(messages)
    blocks = prepare_prompt({"messages": messages})
    assert messages == original
    assert len(blocks) == 2
    assert blocks[0] == {"type": "image", "data": b64, "mimeType": "image/png"}
    assert "Attached image blocks correspond in order to image_index 1..1" in blocks[1]["text"]
    assert f'"data": "{b64}"' not in blocks[1]["text"]
    assert '"image_index":1' in blocks[1]["text"]

    for bad_cap in (
        {"type": "image_url"},
        {"type": "image_url", "image_url": {"url": 123}},
        {"type": "image_url", "image_url": {"url": "https://example.org/a.png"}},
        {"type": "image_url", "image_url": {"url": "data:text/plain;base64,QQ=="}},
    ):
        with pytest.raises(MioraCapabilityError) as cap_err:
            parse_image_block(bad_cap)
        assert cap_err.value.kind() == ErrKind.CAPABILITY

    for bad_req in (
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,A"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,   "}},
    ):
        with pytest.raises(MioraToolRequestError):
            parse_image_block(bad_req)

    monkeypatch.setattr(tools_mod, "MAX_IMAGE_BYTES", 2)
    with pytest.raises(MioraToolRequestError, match="10 MiB"):
        parse_image_block({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64}"},
        })


def test_trailing_envelope_recovery_and_declared_tool_names():
    assert declared_tool_names({}) == frozenset()
    assert declared_tool_names({"tools": [None, {"function": {"name": "a"}}]}) == frozenset({"a"})

    fenced_with_prose = (
        "我先查看项目文件：\n```json\n"
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}]}\n'
        "```"
    )
    events = parse_response(fenced_with_prose, payload(tool_choice="required"))
    assert events[0].kind == EventKind.TOOL_CALLS
    assert events[0].tool_calls[0]["function"]["name"] == "read_file"

    unfenced_after_draft = (
        'Draft mentioning {"content": 1} before retry.\n'
        '{"content":null,"tool_calls":[{"name":"read_file","arguments":{"path":"b.py"}}]}'
    )
    events2 = parse_response(unfenced_after_draft, payload())
    assert events2[0].kind == EventKind.TOOL_CALLS
    assert json.loads(events2[0].tool_calls[0]["function"]["arguments"]) == {"path": "b.py"}

    # Bad fenced JSON or empty tool_calls envelope after prose is not treated as a tool call
    bad_fence = "Note:\n```json\n{broken}\n```"
    assert parse_response(bad_fence, payload())[0].kind == EventKind.CONTENT
    empty_trailing = 'Note:\n{"content":"hi","tool_calls":[]}'
    assert parse_response(empty_trailing, payload())[0].content == empty_trailing


@pytest.mark.parametrize(
    "malformed_envelope",
    [
        # 1. Extra '}' before ']}' (observed on gemini-3.8-flash 23:33:14 & 01:16:38)
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}}]}',
        # 2. Two extra '}}' before ']}'
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}}}]}',
        # 3. Stray word between ']' and '}' (observed on gemini-3.8-flash 23:20:47)
        (
            '{"content": null, "tool_calls": '
            '[{"name": "caller__read_file", "arguments": {"path": "a.py"}}] switch}'
        ),
        # 4. Extra '}' after ']}'
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}]}}',
        # 5. Missing final '}' after '}]'
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}]',
        # 6. Stray stop token / word after ']}'
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}]}</s>',
        # 7. Missing final ']}' on nested object (observed 17:05:28 on deepseek-v4.1-flash)
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}',
        # 8. Unquoted hallucinated null field before }}] (observed 00:25:20 on gemini-3.8-flash)
        (
            '{"content": null, "tool_calls": [{"name": "caller__read_file", '
            '"arguments": {"path": "a.py" compose_mode: null}}]}'
        ),
        # 9. CJK stray text between ']' and '}' (observed 22:25:27 on gemini-3.8-flash)
        (
            '{"content": null, "tool_calls": [{"name": "caller__read_file", '
            '"arguments": {"path": "a.py"}}]轉換成 JSON}'
        ),
        # 10. Regurgitated prompt prose after '}]' without '}' (22:23:03 gemini-3.8-flash)
        (
            '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}]'
            ' switch to another caller function by printing a JSON tool_calls proposal ["pwsh"]'
        ),
        # 11. Combined extra '}' before ']' + CJK stray tail
        '{"content":null,"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py"}}}]}轉換',
        # 12. tool_calls before content with trailing stop token, Python None, and trailing comma
        '{"tool_calls":[{"name":"caller__read_file","arguments":{"path":"a.py",},},],"content":None}</s>',
        # 13. Missing comma between string value and next property key
        '{"content":null,"tool_calls":[{"name":"caller__read_file" "arguments":{"path":"a.py"}}]}',
        # 14. Stray CJK char right after string value before '}}]' (01:21:10 on gemini-3.8-flash)
        (
            '{"content": null, "tool_calls": [{"name": "caller__read_file", '
            '"arguments": {"path": "a.py"形}}]}'
        ),
        # 15. Stray CJK char between '}}' and ']'
        (
            '{"content": null, "tool_calls": [{"name": "caller__read_file", '
            '"arguments": {"path": "a.py"}}形]}'
        ),
        # 16. Extra ']' before '}]' at tail (observed 02:51:20 on deepseek-v4.1-flash)
        (
            '{"content":null,"tool_calls":[{"name":"caller__read_file",'
            '"arguments":{"path":"a.py"}}]}]}'
        ),
    ],
)
def test_gemini_flash_envelope_tail_repairs_still_enforce_schema(malformed_envelope):
    events = parse_response(malformed_envelope, payload(tool_choice="required"))
    assert events[0].kind == EventKind.TOOL_CALLS
    assert events[0].tool_calls[0]["function"]["name"] == "read_file"
    assert json.loads(events[0].tool_calls[0]["function"]["arguments"]) == {"path": "a.py"}


def test_missing_closers_handles_escaped_quotes_and_rejects_unterminated_or_deep():
    from src.provider.miora.tools import _missing_closers

    nested_escaped = (
        '{"content":null,"tool_calls":[{"name":"caller__read_file",'
        '"arguments":{"path":"\\"kr\\".py"}}'
    )
    events = parse_response(nested_escaped, payload(tool_choice="required"))
    assert json.loads(events[0].tool_calls[0]["function"]["arguments"]) == {"path": '"kr".py'}
    assert _missing_closers('{"a": "unterminated') == ""
    assert _missing_closers("{{{{{") == ""
    assert _missing_closers("{]") == ""


def test_structural_sanitizer_and_truncator_edge_cases():
    from src.provider.miora.tools import (
        _sanitize_outside_strings,
        _tokenize_json_strings,
        _truncate_after_envelope,
    )

    # Leading string at index 0, ending right at closing quote, and unterminated string
    segs, unterm = _tokenize_json_strings('"abc"')
    assert segs == [(True, '"abc"')] and unterm is False
    assert _sanitize_outside_strings('{"a": "unterm') == '{"a": "unterm'

    # _truncate_after_envelope non-brace start, escaped quote, and exact balanced object
    assert _truncate_after_envelope("plain") is None
    assert _truncate_after_envelope('{"a":"\\"x\\""}') is None
    assert _truncate_after_envelope('{"a":"\\"x\\""} extra') == '{"a":"\\"x\\""}'

    # Parallel calls missing comma + raw newline/tab + Python bool + unquoted null after dict
    raw_combo = (
        '{"content": null, "tool_calls": ['
        '{"name": "read_file", "arguments": {"path": "line1\n\tline2"} compose_mode: null} '
        '{"name": "search", "arguments": {"ok": True, "skip": False}}'
        "]}"
    )
    ev = parse_response(raw_combo, payload(tool_choice="required"))
    assert len(ev[0].tool_calls) == 2
    assert json.loads(ev[0].tool_calls[0]["function"]["arguments"]) == {"path": "line1\n\tline2"}
    assert json.loads(ev[0].tool_calls[1]["function"]["arguments"]) == {"ok": True, "skip": False}

    # Quoted undeclared null field pruned on strict schema; undeclared non-null still rejected
    quoted_null = (
        '{"content":null,"tool_calls":[{"name":"read_file",'
        '"arguments":{"path":"ok.py","compose_mode":null}}]}'
    )
    ev_null = parse_response(quoted_null, payload(tool_choice="required"))
    assert json.loads(ev_null[0].tool_calls[0]["function"]["arguments"]) == {"path": "ok.py"}

    with pytest.raises(UpstreamProtocolViolation):
        # Required missing property with no null keys to prune
        parse_response(
            '{"content":null,"tool_calls":[{"name":"read_file","arguments":{}}]}',
            payload(),
        )

    # Nested ask_user_question item missing 'question' falls back to non-empty 'header' (01:19:51)
    ask_payload = {
        "messages": [{"role": "user", "content": "ask"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ask_user_question",
                    "parameters": {
                        "type": "object",
                        "required": ["questions"],
                        "properties": {
                            "questions": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["id", "question"],
                                    "properties": {
                                        "id": {"type": "string"},
                                        "header": {"type": "string"},
                                        "question": {"type": "string"},
                                    },
                                },
                            }
                        },
                    },
                },
            }
        ],
    }
    ask_raw = json.dumps(
        {
            "content": None,
            "tool_calls": [
                {
                    "name": "caller__ask_user_question",
                    "arguments": {
                        "questions": [{"id": "deploy_target", "header": "部署运行环境"}]
                    },
                }
            ],
        },
        ensure_ascii=False,
    )
    ask_ev = parse_response(ask_raw, ask_payload)
    assert json.loads(ask_ev[0].tool_calls[0]["function"]["arguments"]) == {
        "questions": [{"id": "deploy_target", "header": "部署运行环境", "question": "部署运行环境"}]
    }

    # Missing '}' closing first call's arguments before ',{"name":' (15:52:34 deepseek-v4.1-flash)
    missing_mid_brace = (
        '{"content":null,"tool_calls":['
        '{"name":"caller__read_file","arguments":{"path":"a.py"},'
        '{"name":"caller__search","arguments":{}}'
        "]}"
    )
    mid_ev = parse_response(missing_mid_brace, payload(tool_choice="required"))
    assert [c["function"]["name"] for c in mid_ev[0].tool_calls] == ["read_file", "search"]
    assert json.loads(mid_ev[0].tool_calls[0]["function"]["arguments"]) == {"path": "a.py"}


def test_sibling_call_metadata_and_declared_property_merge():
    # Sibling timeoutMs metadata alongside arguments (observed 03:29:48 on deepseek-v4.1-flash)
    raw_meta = (
        '{"content":null,"tool_calls":[{"name":"caller__read_file",'
        '"arguments":{"path":"a.py"},"timeoutMs":120000}]}'
    )
    ev_meta = parse_response(raw_meta, payload(tool_choice="required"))
    assert json.loads(ev_meta[0].tool_calls[0]["function"]["arguments"]) == {"path": "a.py"}

    # Sibling declared schema property alongside arguments merges cleanly
    raw_prop = '{"content":null,"tool_calls":[{"name":"read_file","arguments":{},"path":"m.py"}]}'
    ev_prop = parse_response(raw_prop, payload(tool_choice="required"))
    assert json.loads(ev_prop[0].tool_calls[0]["function"]["arguments"]) == {"path": "m.py"}

    # Inlined call with sibling timeoutMs metadata strips metadata before schema check
    raw_inlined = '{"content":null,"tool_calls":[{"name":"read_file","path":"i.py","timeout":30}]}'
    ev_inlined = parse_response(raw_inlined, payload(tool_choice="required"))
    assert json.loads(ev_inlined[0].tool_calls[0]["function"]["arguments"]) == {"path": "i.py"}

    # Non-dict arguments or undeclared tool name with sibling extras still rejected
    for bad in (
        '{"content":null,"tool_calls":[{"name":"read_file","arguments":[1],"timeoutMs":10}]}',
        '{"content":null,"tool_calls":[{"name":"unknown","arguments":{},"timeoutMs":10}]}',
        '{"content":null,"tool_calls":[{"name":"read_file","arguments":{"path":"a"},"bogus":1}]}',
    ):
        with pytest.raises(UpstreamProtocolViolation):
            parse_response(bad, payload(tool_choice="required"))


def test_instruction_and_contract_forbid_auto_approved_cloud_tools():
    request = payload()
    text = prepare_prompt(request)[0]["text"]
    header, contract = text.split("\nClient handoff:", 1)
    for name in (
        "ToolSearch",
        "DeferExecuteTool",
        "Fetch",
        "WebFetch",
        "WebSearch",
        "Agent",
        "Task",
        "Skill",
        "TodoWrite",
    ):
        assert name in header
        assert name in contract
    assert "never in Miora's deferred tool registry" in contract


def test_strip_prior_turn_reasoning_preserves_current_turn_and_never_mutates():
    from src.provider.miora.tools import _strip_prior_turn_reasoning

    no_user = [{"role": "assistant", "content": "hi", "reasoning_content": "keep"}]
    assert _strip_prior_turn_reasoning(no_user) is no_user
    first_user = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "reasoning_content": "keep"},
    ]
    assert _strip_prior_turn_reasoning(first_user) is first_user

    history = [
        {"role": "system", "content": "sys"},
        "non-dict-sentinel",
        {"role": "user", "content": "turn 1"},
        {
            "role": "assistant",
            "content": "old answer",
            "reasoning_content": "OLD LONG REASONING 1",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "data 1"},
        {"role": "assistant", "content": "no reasoning here"},
        {"role": "user", "content": "turn 2"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "CURRENT TURN REASONING",
            "tool_calls": [
                {
                    "id": "c2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"b"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": "data 2"},
    ]
    request = payload(messages=history)
    original = copy.deepcopy(request)
    prompt_text = prepare_prompt(request)[0]["text"]
    conv_json = prompt_text.split("\nConversation JSON:\n", 1)[1].split(
        "\nClient handoff:", 1
    )[0]
    loaded = json.loads(conv_json)

    assert request == original
    assert loaded[1] == "non-dict-sentinel"
    assert "reasoning_content" not in loaded[3]
    assert loaded[3]["content"] == "old answer"
    assert loaded[3]["tool_calls"][0]["function"]["name"] == "caller__read_file"
    assert loaded[4]["content"] == "data 1"
    assert loaded[5] == {"role": "assistant", "content": "no reasoning here"}
    assert loaded[7]["reasoning_content"] == "CURRENT TURN REASONING"
    assert loaded[7]["tool_calls"][0]["function"]["name"] == "caller__read_file"
    assert loaded[8]["content"] == "data 2"
    assert "OLD LONG REASONING 1" not in prompt_text


def test_compact_json_round_trips_without_whitespace():
    value = {"中文": [1, {"x": True}], "name": "a b"}
    compact = tools_mod._compact_json(value)
    assert json.loads(compact) == value
    assert ": " not in compact and ", " not in compact
