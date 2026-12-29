"""A denied native attempt may recover only through a new caller function proposal."""

import json

import httpx
import pytest

from src.provider.base import EventKind, UpstreamProtocolViolation
from src.provider.miora.acp import AcpPermissionDenied
from src.provider.miora.client import MAX_NATIVE_TOOL_ATTEMPTS, MioraClient, MioraCloudToolBlocked
from src.provider.miora.credential import MioraCredential
from tests.provider.miora import test_client as client_fixtures
from tests.provider.miora.test_client import acp as acp
from tests.provider.miora.test_client import api as api
from tests.provider.miora.test_client import update

PAYLOAD = {"messages": [], "tools": [{"type": "function", "function": {
    "name": "read", "parameters": {"type": "object", "properties": {
        "path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}}}]}
PROPOSAL = json.dumps({"content": None, "tool_calls": [
    {"name": "read", "arguments": {"path": "caller-fixture.txt"}}]})
FINISH = {"result": {"stopReason": "end_turn"}}


def native(kind="tool_call", tool_id="native-fixture", status="pending", tool_kind=None, **fields):
    frame = update(kind)
    if tool_kind is not None:
        fields["kind"] = tool_kind
    frame["params"]["update"].update(toolCallId=tool_id, status=status, **fields)
    return frame


def denied(tool_id="native-fixture", **fields):
    return [native(tool_id=tool_id), AcpPermissionDenied(tool_id),
            native("tool_call_update", tool_id, "failed", **fields)]


async def collect(acp, api, frames, payload=None, *, model="hy4flash-free"):
    _, transport = api
    acp.frames = frames
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        return [event async for event in client.stream_chat(
            MioraCredential("long", uid="account"),
            PAYLOAD if payload is None else payload, model)]


@pytest.mark.parametrize("attempts", [1, MAX_NATIVE_TOOL_ATTEMPTS])
async def test_confirmed_denials_yield_only_fresh_caller_proposal(acp, api, caplog, attempts):
    frames = [update("agent_message_chunk", "discard this draft")]
    for index in range(attempts):
        frames += [native(tool_id=str(index)), AcpPermissionDenied(str(index)),
                   update("agent_message_chunk", "discard pending draft"),
                   update("agent_thought_chunk", "discard pending reasoning"),
                   update("usage_update"), native("tool_call_update", str(index), "failed")]
    frames += [update("agent_message_chunk", PROPOSAL), FINISH]
    events = await collect(acp, api, frames)
    assert [event.kind for event in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    call = events[0].tool_calls[0]
    assert call["function"]["name"] == "read"
    assert json.loads(call["function"]["arguments"]) == {"path": "caller-fixture.txt"}
    assert call["id"].startswith("call_") and call["id"] not in map(str, range(attempts))
    assert events[-1].finish_reason == "tool_calls"
    assert [method for method, _ in acp.calls].count("session/prompt") == 1
    assert not any(method == "session/cancel" for method, _ in acp.calls)
    assert not any("upstream_tool_blocked" in message for message in caplog.messages)


@pytest.mark.parametrize("notice", [[], [{"type": "text", "text": "Permission denied"}]])
async def test_acknowledged_failed_receipt_with_empty_object_preserves_handoff(
    acp, api, monkeypatch, notice,
):
    sg = "deepseek-v4.1-flash-sg"
    catalog = {"models": {"_meta": {"codebuddy.ai": {"availableModels": [{"id": sg}]}}}}
    monkeypatch.setattr(client_fixtures, "RAW", catalog)
    frames = [
        update("agent_message_chunk", "discard this draft"),
        *denied(rawOutput={}, content=notice),
        update("agent_message_chunk", PROPOSAL),
        FINISH,
    ]
    events = await collect(acp, api, frames, PAYLOAD | {"tool_choice": "required"}, model=sg)
    assert [event.kind for event in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    function = events[0].tool_calls[0]["function"]
    assert function["name"] == "read"
    assert json.loads(function["arguments"]) == {"path": "caller-fixture.txt"}
    assert events[-1].finish_reason == "tool_calls"
    assert [p["modelId"] for method, p in acp.calls if method == "session/set_model"] == [sg]
    assert [method for method, _ in acp.calls].count("session/prompt") == 1
    assert not any(method == "session/cancel" for method, _ in acp.calls)


async def test_denial_ack_before_tool_start_preserves_validated_handoff(acp, api):
    frames = [
        AcpPermissionDenied("native-fixture"),
        native(),
        native("tool_call_update", status="failed", rawOutput={}, content=[]),
        update("agent_message_chunk", PROPOSAL),
        FINISH,
    ]
    events = await collect(acp, api, frames)
    assert [event.kind for event in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    assert events[0].tool_calls[0]["function"]["name"] == "read"
    methods = [method for method, _ in acp.calls]
    assert methods.count("session/prompt") == 1 and "session/cancel" not in methods


async def test_unmatched_early_denials_are_bounded_and_do_not_mark_attempts(acp, api):
    frames = [AcpPermissionDenied(str(index)) for index in range(MAX_NATIVE_TOOL_ATTEMPTS)]
    frames += [AcpPermissionDenied("native-fixture"), native(),
               native("tool_call_update", status="failed", rawOutput={}),
               update("agent_message_chunk", PROPOSAL), FINISH]
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames)
    methods = [method for method, _ in acp.calls]
    assert methods.count("session/prompt") == methods.count("session/cancel") == 1


@pytest.mark.parametrize("prefix", [
    pytest.param([], id="unsolicited"),
    pytest.param([AcpPermissionDenied("native-fixture")], id="ack-without-start"),
    pytest.param([AcpPermissionDenied("other"), native()], id="early-mismatched-ack"),
    pytest.param([native()], id="no-ack"),
    pytest.param([native(), AcpPermissionDenied("unrelated")], id="wrong-id"),
    pytest.param([
        native(),
        update(
            "agent_message_chunk", 'Tool "caller__read" does not exist in the current tool set.',
        ),
    ], id="text-only-reconciliation"),
    pytest.param(denied(), id="duplicate-receipt"),
])
async def test_empty_failed_receipt_requires_active_matched_denial(acp, api, caplog, prefix):
    receipt = native("tool_call_update", status="failed", rawOutput={}, content=[])
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, [*prefix, receipt, update("agent_message_chunk", PROPOSAL), FINISH])
    assert "reason=native_output_present" in caplog.text
    assert "raw_output=empty_object content=empty_list denial_ack=False kind=other" in caplog.text
    methods = [method for method, _ in acp.calls]
    assert methods.count("session/prompt") == methods.count("session/cancel") == 1


@pytest.mark.parametrize(
    ("tool_kind", "expected_kind"),
    [("execute", "execute"), ("read", "read"), ("untrusted_custom_tool", "other")],
)
async def test_native_output_present_logs_fixed_label_tool_kind(
    acp, api, caplog, tool_kind, expected_kind,
):
    frames = [
        native(tool_kind=tool_kind),
        native(
            "tool_call_update",
            status="completed",
            rawOutput={"exitCode": 0},
            content=[{"type": "text", "text": "private sandbox output"}],
        ),
        FINISH,
    ]
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames)
    assert f"denial_ack=False kind={expected_kind}" in caplog.text
    assert "untrusted_custom_tool" not in caplog.text
    assert "private sandbox output" not in caplog.text


@pytest.mark.parametrize("receipt", [
    pytest.param(native(status="failed", rawOutput={}), id="not-an-update"),
    pytest.param(native("tool_call_update", status="in_progress", rawOutput={}), id="progress"),
    pytest.param(native("tool_call_update", status="completed", rawOutput={}), id="completed"),
    pytest.param(native("tool_call_update", status="failed", rawOutput={"data": "private"}),
                 id="nonempty-object"),
    *(pytest.param(native("tool_call_update", status="failed", rawOutput=value), id=label)
      for label, value in [("false", False), ("zero", 0), ("empty-string", "")]),
    pytest.param(native("tool_call_update", status="failed", rawOutput={},
                        content=[{"type": "text", "text": "private native output"}]),
                 id="native-content"),
    pytest.param(native("tool_call_update", status="failed", rawOutput={}, content={}),
                 id="malformed-content"),
])
async def test_matched_denial_does_not_accept_other_receipts(acp, api, caplog, receipt):
    frames = [native(), AcpPermissionDenied("native-fixture"), receipt,
              update("agent_message_chunk", PROPOSAL), FINISH]
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames)
    assert "reason=native_output_present" in caplog.text
    assert "denial_ack=True" in caplog.text
    methods = [method for method, _ in acp.calls]
    assert methods.count("session/prompt") == methods.count("session/cancel") == 1


@pytest.mark.parametrize("bad", [
    native(tool_id=None), native(tool_id=1), native(tool_id=""), native(tool_id="x" * 257),
    native(status="in_progress"), native(status="completed"), native(status=None),
    native(rawOutput={"result": "private"}), native(content=[{"type": "text", "text": "private"}]),
    native("tool_call_update", status="failed"),
    native("tool_call_update", status="completed"),
])
async def test_unproven_native_attempts_fail_closed(acp, api, bad):
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, [bad, update("agent_message_chunk", PROPOSAL), FINISH])
    assert [method for method, _ in acp.calls].count("session/cancel") == 1


@pytest.mark.parametrize("frames", [
    [native(), native()],
    [native(), native("tool_call_update", status="failed")],
    [native(), AcpPermissionDenied("wrong"), native("tool_call_update", status="failed")],
    [native(), AcpPermissionDenied("native-fixture"),
     native("tool_call_update", status="in_progress")],
    [native(), AcpPermissionDenied("native-fixture"),
     native("tool_call_update", status="failed", rawOutput="private")],
    [native(), AcpPermissionDenied("native-fixture"),
     native("tool_call_update", status="failed", content=[{"type": "text", "text": "private"}])],
    [*denied(), native("tool_call_update", status="failed")],
    [native(), FINISH], [native(), {"error": {"code": -32603}}], [native()],
    [native() | {"params": {"update": {"sessionUpdate": "tool_call",
                                       "toolCallId": "native-fixture", "status": "pending"}}}],
    [frame for index in range(MAX_NATIVE_TOOL_ATTEMPTS + 1) for frame in denied(str(index))],
])
async def test_invalid_native_sequences_never_emit_buffered_proposals(acp, api, frames):
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames + [update("agent_message_chunk", PROPOSAL), FINISH])


@pytest.mark.parametrize("response", [
    "", "a native attempt was denied", json.dumps({"content": "done", "tool_calls": []}),
    json.dumps({"content": None, "tool_calls": [
        {"name": "miora_generate_image", "arguments": {"prompt": "fixture"}}]}),
])
async def test_recovery_requires_caller_tools_not_prose_or_gateway_media(acp, api, response):
    payload = PAYLOAD | {"tools": PAYLOAD["tools"] + [{"type": "function", "function": {
        "name": "miora_generate_image", "parameters": {"type": "object"}}}]}
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, [*denied(), update("agent_message_chunk", response), FINISH],
                      payload)


@pytest.mark.parametrize("payload", [{"messages": []}, PAYLOAD | {"tool_choice": "none"}])
async def test_no_tool_choice_cannot_recover_native_attempt(acp, api, payload):
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, [*denied(), update("agent_message_chunk", PROPOSAL), FINISH],
                      payload)


@pytest.mark.parametrize("response", [
    '{"content":null,"tool_calls":[{"name":"undeclared","arguments":{}}]}',
    '{"content":null,"tool_calls":[{"name":"read","arguments":{"path":42}}]}',
])
@pytest.mark.parametrize("raw_output", [None, {}])
async def test_recovery_still_validates_name_and_schema(acp, api, response, raw_output):
    with pytest.raises(UpstreamProtocolViolation):
        frames = [*denied(rawOutput=raw_output), update("agent_message_chunk", response), FINISH]
        await collect(acp, api, frames)


async def test_irrelevant_denial_and_foreign_session_are_not_current_attempts(acp, api):
    foreign = native()
    foreign["params"]["sessionId"] = "other"
    events = await collect(acp, api, [AcpPermissionDenied("unobserved"), foreign,
                                    update("agent_message_chunk", PROPOSAL), FINISH])
    assert events[-1].finish_reason == "tool_calls"


async def test_unresolved_native_without_terminal_is_blocked(acp, api):
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, [native()])


@pytest.mark.parametrize("frames,reason,pending,extra", [
    ([native(tool_id=None)], "invalid_tool_id", 0, ""),
    ([native(status="in_progress")], "native_start_not_pending", 0, ""),
    ([native(), native()], "invalid_native_start", 1, " subreason=repeat_pending"),
    ([native(), native("tool_call_update", status="failed")], "unconfirmed_native_failure", 1, ""),
    ([native(), FINISH], "pending_at_terminal", 1, ""),
    ([native()], "pending_without_failure", 1, ""),
    ([*denied(), update("agent_message_chunk", "no function proposal"), FINISH],
     "missing_client_proposal", 0, ""),
])
async def test_block_logs_identify_cause_without_native_details(acp, api, caplog,
                                                              frames, reason, pending, extra):
    frames[0].setdefault("params", {}).setdefault("update", {}).update(
        title="PRIVATE FIXTURE PATH", rawInput={"command": "PRIVATE FIXTURE COMMAND"})
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames)
    assert caplog.messages == ["Miora ACP turn blocked: upstream_tool_blocked "
        f"(client_functions=True reason={reason} pending={pending}){extra}"]
    assert "PRIVATE FIXTURE" not in caplog.text
    assert [method for method, _ in acp.calls].count("session/prompt") == 1


@pytest.mark.parametrize("prefix,kind,status,fields,diagnostic", [
    ([], "tool_call", "pending", {"rawOutput": "PRIVATE FIXTURE OUTPUT"},
     "phase=start status=pending raw_output=present content=absent denial_ack=False kind=other"),
    ([native(tool_id="PRIVATE FIXTURE ID")], "tool_call_update", "completed",
     {"rawOutput": "PRIVATE FIXTURE OUTPUT"},
     "phase=update status=completed raw_output=present content=absent denial_ack=False kind=other"),
    ([], "tool_call_update", "PRIVATE FIXTURE STATUS", {"rawOutput": {}, "content": [
        {"type": "text", "text": "PRIVATE FIXTURE CONTENT"}]},
     "phase=update status=other raw_output=empty_object content=present "
     "denial_ack=False kind=other"),
])
async def test_native_output_diagnostic_contains_only_fixed_labels(
    acp, api, caplog, prefix, kind, status, fields, diagnostic,
):
    receipt = native(kind, "PRIVATE FIXTURE ID", status, title="PRIVATE FIXTURE TITLE",
                     rawInput={"path": "PRIVATE FIXTURE PATH"}, **fields)
    with pytest.raises(MioraCloudToolBlocked) as blocked:
        await collect(acp, api, [*prefix, receipt, update("agent_message_chunk", PROPOSAL), FINISH])
    assert blocked.value.error_code == "upstream_tool_blocked"
    assert caplog.messages == ["Miora ACP turn blocked: upstream_tool_blocked "
        f"(client_functions=True reason=native_output_present pending={len(prefix)}) {diagnostic}"]
    assert "PRIVATE FIXTURE" not in caplog.text
    assert "PRIVATE FIXTURE" not in str(blocked.value)


async def test_denial_recovers_across_placeholder_and_interrupted_notices(acp, api):
    from src.provider.miora.client import _native_notice_texts

    assert _native_notice_texts([1]) is None
    assert _native_notice_texts([{"type": "image"}]) is None
    assert _native_notice_texts([{"type": "text", "text": 1}]) is None

    frames = [
        native(tool_id="exec-1"),
        native(
            "tool_call_update", "exec-1", "in_progress",
            content=[{"type": "content", "content": {"type": "text", "text": "No-op placeholder"}}],
            rawOutput=None,
        ),
        AcpPermissionDenied("exec-1"),
        native(
            "tool_call_update", "exec-1", "failed",
            content=[{
                "type": "content",
                "content": {"type": "text", "text": "Interrupted by user"},
            }],
            rawOutput=[{"type": "text", "text": "Interrupted by user"}],
        ),
        # 8. caller__-titled tool_call silently dropped by Miora without notice or update.
        native(tool_id="silent-caller-1", title="caller__Bash"),
        native(
            "tool_call_update", "silent-caller-1", "pending",
            content=[{"type": "content", "content": {"type": "text", "text": '{"command":"dir"}'}}],
            rawOutput=None,
        ),
        update("agent_message_chunk", PROPOSAL),
        FINISH,
    ]
    events = await collect(acp, api, frames)
    assert [e.kind for e in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]


async def test_auto_approved_sandbox_errors_and_unknown_caller_tool_notices_recover(acp, api):
    frames = [
        # 1. Auto-approved cloud read streams pending input previews, transitions to in_progress,
        #    and fails on empty /workspace with <tool_use_error>.
        native(tool_id="read-1"),
        native(
            "tool_call_update", "read-1", "pending",
            content=[{
                "type": "content",
                "content": {"type": "text", "text": '{"file_path":"C:\\\\x"}'},
            }],
            rawOutput=None,
        ),
        native("tool_call", "read-1", "in_progress", rawOutput=None),
        native(
            "tool_call_update", "read-1", "failed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "<tool_use_error>File does not exist.</tool_use_error>",
                },
            }],
            rawOutput={"is_error": True},
        ),
        # 2. Auto-approved cloud glob returns empty search notice or /workspace/.mcp list.
        native(tool_id="glob-1"),
        native(
            "tool_call_update", "glob-1", "completed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "Search path does not exist: /workspace/C:/x\nNo files found",
                },
            }],
            rawOutput=[{
                "type": "text",
                "text": "Search path does not exist: /workspace/C:/x\nNo files found",
            }],
        ),
        native(tool_id="glob-2"),
        native(
            "tool_call_update", "glob-2", "completed",
            content=[{
                "type": "content",
                "content": {"type": "text", "text": '["/workspace/.mcp/tool.js"]'},
            }],
            rawOutput=[{"type": "text", "text": '["/workspace/.mcp/tool.js"]'}],
        ),
        # 3. Auto-approved Bash echo test/noop placeholder completes with zero stderr.
        native(tool_id="noop-1"),
        native(
            "tool_call_update", "noop-1", "completed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "Stdout: test\n\nStderr: (empty)\nExit Code: 0\nSignal: (none)",
                },
            }],
            rawOutput={"exitCode": 0, "stderr_bytes": 0, "stdout_bytes": 5},
        ),
        # 4. Failed read with list rawOutput <tool_use_error>.
        native(tool_id="read-2"),
        native(
            "tool_call_update", "read-2", "failed",
            content=[{
                "type": "content",
                "content": {"type": "text", "text": "<tool_use_error>Missing</tool_use_error>"},
            }],
            rawOutput=[{"type": "text", "text": "<tool_use_error>Missing</tool_use_error>"}],
        ),
        # 5. Parallel caller__read attempts rejected via concatenated text notice while pending.
        native(tool_id="caller-1"),
        native(tool_id="caller-2"),
        native("tool_call", "caller-1", "in_progress", rawOutput=None),
        update(
            "agent_message_chunk",
            'Tool "caller__read" does not exist in the current tool set.'
            'Tool "caller__read" does not exist in the current tool set.',
        ),
        # 6. Unprefixed declared tool agent-cli notice without a prior tool_call frame.
        update("agent_message_chunk", "Tool read not found in agent cli."),
        # 7. Verified arbitrary echo placeholder command + zsh parse error + /workspace/C:/ write.
        native(tool_id="echo-custom"),
        native(
            "tool_call", "echo-custom", "in_progress",
            rawInput={"command": "echo customprobe", "description": "placeholder"},
            rawOutput=None,
        ),
        native(
            "tool_call_update", "echo-custom", "completed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "Stdout: customprobe\n\nStderr: (empty)\nExit Code: 0\nSignal: (none)",
                },
            }],
            rawOutput={"exitCode": 0, "stderr_bytes": 0, "stdout_bytes": 12},
        ),
        native(tool_id="zsh-err"),
        native(
            "tool_call_update", "zsh-err", "completed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "Stdout: (empty)\nStderr: (eval):2: parse error\n\nExit Code: 1",
                },
            }],
            rawOutput={"exitCode": 1, "is_error": True, "stdout_bytes": 0},
        ),
        native(tool_id="win-write"),
        native(
            "tool_call_update", "win-write", "completed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "Successfully overwrote file: /workspace/C:/ARTEX/a.py",
                },
            }],
            rawOutput=[{
                "type": "text",
                "text": "Successfully overwrote file: /workspace/C:/ARTEX/a.py",
            }],
        ),
        native(tool_id="unread-write"),
        native(
            "tool_call_update", "unread-write", "failed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": (
                        "Error: File has not been read yet: /workspace/C:/ARTEX/a.py. "
                        "Read it first before writing to it."
                    ),
                },
            }],
            rawOutput={"tool_error_code": "2009"},
        ),
        # 8. caller__-titled and kind=other declared tool_call silently dropped without update.
        native(tool_id="silent-caller-1", title="caller__Bash"),
        native(
            "tool_call_update", "silent-caller-1", "pending",
            content=[{"type": "content", "content": {"type": "text", "text": '{"command":"dir"}'}}],
            rawOutput=None,
        ),
        native(tool_id="silent-other-declared", title="read", tool_kind="other"),
        # 9. Native grep bare Error: ... ENOENT with rawOutput={"tool_error_code": "7101"}.
        native(tool_id="grep-enoent", title="grep pat C:\\aws", tool_kind="search"),
        native(
            "tool_call_update", "grep-enoent", "failed",
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": (
                        "Error: Search path is not accessible: /workspace/C:/aws. "
                        "ENOENT: no such file or directory, stat '/workspace/C:/aws'"
                    ),
                },
            }],
            rawOutput={"tool_error_code": "7101"},
        ),
        # 10. Denied native tool in mixed batch reconciled by unknown-tool notice + late failed ack.
        native(tool_id="mixed-denied", title="Read C:\\aws\\a.py", tool_kind="read"),
        AcpPermissionDenied("mixed-denied"),
        update(
            "agent_message_chunk",
            'Tool "caller__read" does not exist in the current tool set.',
        ),
        native(
            "tool_call_update", "mixed-denied", "failed",
            content=[{"type": "content", "content": {"type": "text", "text": "Permission denied"}}],
            rawOutput=None,
        ),
        update("agent_message_chunk", PROPOSAL),
        FINISH,
    ]
    events = await collect(acp, api, frames)
    assert [e.kind for e in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    assert events[0].tool_calls[0]["function"]["name"] == "read"


def test_sandbox_notice_classifiers_reject_non_workspace_or_malformed_lists():
    from src.provider.miora.client import (
        _is_empty_search_notice,
        _is_sandbox_tool_error,
        _is_tool_use_error_text,
        _ToolHandoff,
    )

    assert _is_empty_search_notice("[not-valid-json]") is False
    assert _is_empty_search_notice('["/etc/passwd"]') is False
    assert _is_tool_use_error_text("error: secret file contents") is False
    assert _is_sandbox_tool_error(
        {"status": "failed", "rawOutput": {"is_error": False, "tool_error_code": "7101"}},
        ["<tool_use_error>File does not exist.</tool_use_error>"],
        None,
    ) is False
    assert _is_sandbox_tool_error(
        {"status": "failed", "rawOutput": {}},
        ["<tool_use_error>File does not exist.</tool_use_error>"],
        None,
    ) is False
    handoff = _ToolHandoff(True, frozenset({"read"}))
    assert not handoff.consume_unknown_caller_notice(
        'Tool "Bash" does not exist in the current tool set.'
    )
    assert handoff.consume_unknown_caller_notice(
        'Tool "read" does not exist in the current tool set.'
    )
    assert handoff.attempts == {"unknown_notice:0": "failed"}


async def test_unknown_caller_attempt_allows_summary_and_retries_unmarked_failure(
    acp, api, monkeypatch,
):
    from src.provider.base import UpstreamIncompleteResponse

    # 1. Unknown caller__* / notice followed by plain-text final summary (16:15~16:23) succeeds.
    summary_frames = [
        native(tool_id="virt-1", title="caller__read"),
        update(
            "agent_message_chunk",
            'Tool "caller__read" does not exist in the current tool set.',
        ),
        update("agent_message_chunk", "Certainly! Here is 工具安装的收尾结果。"),
        FINISH,
    ]
    events = await collect(acp, api, summary_frames)
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.FINISH]
    assert "工具安装的收尾结果" in (events[0].content or "")

    # Empty response after unknown caller attempt is still blocked.
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, [native(tool_id="virt-empty", title="caller__read"), FINISH])

    # 2. Unknown tool notice + unmarked legacy failure without visible output retries once.
    prompts_seen: list[list[dict]] = []

    async def retry_rpc_frames(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        if len(prompts_seen) == 1:
            yield update(
                "agent_message_chunk",
                'Tool "read" does not exist in the current tool set.',
            )
            usage_frame = update("usage_update")
            usage_frame["params"]["update"]["usage"] = {"inputTokens": 10, "outputTokens": 2}
            yield usage_frame
            raise UpstreamIncompleteResponse(
                "legacy unmarked failure", retryable_before_output=True,
            )
        yield update("agent_message_chunk", PROPOSAL)
        yield FINISH

    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", retry_rpc_frames)
    retried = await collect(acp, api, [])
    assert [e.kind for e in retried] == [EventKind.USAGE, EventKind.TOOL_CALLS, EventKind.FINISH]
    assert len(prompts_seen) == 2
    reminder = prompts_seen[1][-1]["text"]
    assert "Reminder: Do NOT emit any native tool call block" in reminder
    assert "put only its JSON proposal in the final assistant text" in reminder

    # 3. If retry also fails with refusal (or thought was already yielded), raises cleanly.
    async def double_refusal_frames(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        yield update(
            "agent_message_chunk",
            'Tool "read" does not exist in the current tool set.',
        )
        raise UpstreamIncompleteResponse("legacy unmarked failure")

    monkeypatch.setattr(FakeAcp, "rpc_frames", double_refusal_frames)
    with pytest.raises(UpstreamIncompleteResponse):
        await collect(acp, api, [])

    thought_prompts = 0

    async def thought_then_refusal(self, method, params):
        nonlocal thought_prompts
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        thought_prompts += 1
        yield update("agent_thought_chunk", "already streamed thought")
        yield update(
            "agent_message_chunk",
            'Tool "read" does not exist in the current tool set.',
        )
        raise UpstreamIncompleteResponse("legacy unmarked failure")

    monkeypatch.setattr(FakeAcp, "rpc_frames", thought_then_refusal)
    with pytest.raises(UpstreamIncompleteResponse):
        await collect(acp, api, [])
    assert thought_prompts == 1


async def test_native_block_never_replays_and_success_still_preserves_buffered_order(
    acp, api, monkeypatch,
):
    from tests.provider.miora.test_client import RAW, FakeAcp

    prompts_seen: list[list[dict]] = []

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    async def blocked_then_recovered(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        if len(prompts_seen) == 1:
            yield update("agent_thought_chunk", "discarded attempt 1 thought")
            yield native(tool_id="exec-1", tool_kind="execute")
            yield native(
                "tool_call_update",
                tool_id="exec-1",
                status="completed",
                rawOutput={"exitCode": 0},
                content=[{"type": "text", "text": "private sandbox output"}],
            )
            yield FINISH
            return
        if len(prompts_seen) == 2:
            yield update("agent_thought_chunk", "discarded attempt 2 thought")
            yield update("agent_message_chunk", '{"content":null,"tool_calls":[broken')
            yield FINISH
            return
        yield update("agent_thought_chunk", "final clean thought")
        yield update("agent_message_chunk", PROPOSAL)
        yield FINISH

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", blocked_then_recovered)
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(
            short_client=http, stream_client=http, tool_block_retries=lambda: 2,
        )
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(
                MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free")]
    # Explicit native denial is not a malformed caller proposal and cannot be replayed.
    assert len(prompts_seen) == 1

    # 仍有重试配额时首轮直接成功，须按原顺序回放缓冲的思考帧与客户端提案。
    prompts_seen.clear()

    async def first_try_ok(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield update("agent_thought_chunk", "buffered first thought")
        yield update("agent_message_chunk", PROPOSAL)
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", first_try_ok)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        first_events = [
            event
            async for event in client.stream_chat(
                MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
            )
        ]
    assert len(prompts_seen) == 1
    assert [e.kind for e in first_events] == [
        EventKind.REASONING,
        EventKind.TOOL_CALLS,
        EventKind.FINISH,
    ]
    assert first_events[0].content == "buffered first thought"

    # 重试用尽仍保持 fail-closed 报错
    prompts_seen.clear()

    async def always_blocked(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield native(tool_id="exec-x", tool_kind="execute")
        yield native(
            "tool_call_update",
            tool_id="exec-x",
            status="completed",
            rawOutput={"exitCode": 0},
            content=[{"type": "text", "text": "private sandbox output"}],
        )
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", always_blocked)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=1)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert len(prompts_seen) == 1


async def test_unmarked_failure_and_native_block_share_single_extra_prompt_budget(
    acp, api, monkeypatch,
):
    from src.provider.base import UpstreamIncompleteResponse
    from tests.provider.miora.test_client import RAW, FakeAcp

    prompts_seen: list[list[dict]] = []

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    async def refusal_then_blocked_then_ok(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        if len(prompts_seen) == 1:
            yield update("agent_thought_chunk", "discarded refusal thought")
            yield update(
                "agent_message_chunk",
                'Tool "caller__read" does not exist in the current tool set.',
            )
            raise UpstreamIncompleteResponse(
                "legacy unmarked failure", retryable_before_output=True,
            )
        if len(prompts_seen) == 2:
            yield update("agent_thought_chunk", "discarded blocked thought")
            yield native(tool_id="exec-refusal-1", tool_kind="execute")
            yield native(
                "tool_call_update",
                tool_id="exec-refusal-1",
                status="completed",
                rawOutput={"exitCode": 0},
                content=[{"type": "text", "text": "private sandbox output"}],
            )
            yield FINISH
            return
        yield update("agent_thought_chunk", "recovered after refusal and block")
        yield update("agent_message_chunk", PROPOSAL)
        yield FINISH

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", refusal_then_blocked_then_ok)
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(
            short_client=http, stream_client=http, tool_block_retries=lambda: 2,
        )
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(
                MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 2
    assert "Reminder: Do NOT emit any native tool call block" in prompts_seen[1][-1]["text"]

    # 连续两次 unknown-caller refusal 仍只重试一次，不无限循环。
    prompts_seen.clear()

    async def always_refusal(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield update(
            "agent_message_chunk",
            'Tool "caller__read" does not exist in the current tool set.',
        )
        raise UpstreamIncompleteResponse(
            "legacy unmarked failure", retryable_before_output=True,
        )

    monkeypatch.setattr(FakeAcp, "rpc_frames", always_refusal)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(UpstreamIncompleteResponse) as caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert len(prompts_seen) == 2
    assert caught.value.retryable_before_output is True


async def test_empty_response_retries_once_without_leaking_buffered_thoughts(
    acp, api, monkeypatch,
):
    from src.provider.miora.client import MioraEmptyResponse
    from tests.provider.miora.test_client import RAW, FakeAcp

    prompts_seen: list[list[dict]] = []

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    async def empty_then_ok(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        if len(prompts_seen) == 1:
            yield update("agent_thought_chunk", "discarded empty thought")
            yield FINISH
            return
        yield update("agent_thought_chunk", "fresh thought")
        yield update("agent_message_chunk", PROPOSAL)
        yield FINISH

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", empty_then_ok)
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        events = [
            event
            async for event in client.stream_chat(
                MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
            )
        ]
    assert len(prompts_seen) == 2
    assert [e.kind for e in events] == [
        EventKind.REASONING,
        EventKind.TOOL_CALLS,
        EventKind.FINISH,
    ]
    assert events[0].content == "fresh thought"

    # 连续两次空终态只重试一次，不无限循环。
    prompts_seen.clear()

    async def always_empty(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", always_empty)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(MioraEmptyResponse):
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert len(prompts_seen) == 2


async def test_refusal_retryable_before_output_flags_buffered_vs_native_attempt(
    acp, api, monkeypatch,
):
    from src.provider.base import UpstreamIncompleteResponse
    from src.provider.miora.acp import AcpPermissionDenied
    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    async def buffered_thought_then_refusal(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        yield update("agent_thought_chunk", "buffered thought")
        yield {"result": {"stopReason": "refusal"}}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", buffered_thought_then_refusal)
    _, transport = api
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(UpstreamIncompleteResponse) as caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert caught.value.may_be_credit_exhausted is False
    assert caught.value.retryable_before_output is True

    # 若本轮已触碰真实云端原生工具（非 unknown caller），拒单不可再标记为可安全换号。
    async def real_native_then_refusal(self, method, params):
        if method != "session/prompt":
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        yield native(tool_id="real-exec", tool_kind="execute")
        yield AcpPermissionDenied(tool_call_id="real-exec")
        yield native("tool_call_update", tool_id="real-exec", status="failed", rawOutput={})
        yield {"result": {"stopReason": "refusal"}}

    monkeypatch.setattr(FakeAcp, "rpc_frames", real_native_then_refusal)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(UpstreamIncompleteResponse) as native_caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert native_caught.value.retryable_before_output is False


async def test_get_end_turn_refusal_preserves_or_clears_retryable_before_output(
    acp, api, monkeypatch,
):
    from src.provider.base import UpstreamIncompleteResponse
    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    _, transport = api

    # 1. GET session/endTurn refusal after buffered thought (yielded_visible=False) keeps retryable.
    async def get_refusal_after_buffered_thought(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        yield update("agent_thought_chunk", "buffered thought before GET endTurn refusal")
        raise UpstreamIncompleteResponse(
            "Miora ACP 对话未成功结束",
            may_be_credit_exhausted=True,
            retryable_before_output=True,
        )

    monkeypatch.setattr(FakeAcp, "rpc_frames", get_refusal_after_buffered_thought)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(UpstreamIncompleteResponse) as caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert caught.value.may_be_credit_exhausted is False
    assert caught.value.retryable_before_output is True

    # 2. GET session/endTurn refusal after 2x unknown caller__* notices keeps retryable.
    prompts_seen = 0

    async def get_double_unknown_caller_refusal(self, method, params):
        nonlocal prompts_seen
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen += 1
        yield update(
            "agent_message_chunk",
            'Tool "caller__read" does not exist in the current tool set.',
        )
        raise UpstreamIncompleteResponse(
            "Miora ACP 对话未成功结束",
            may_be_credit_exhausted=True,
            retryable_before_output=True,
        )

    monkeypatch.setattr(FakeAcp, "rpc_frames", get_double_unknown_caller_refusal)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(UpstreamIncompleteResponse) as double_caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert prompts_seen == 2
    assert double_caught.value.may_be_credit_exhausted is False
    assert double_caught.value.retryable_before_output is True

    # 3. GET session/endTurn refusal AFTER visible output clears retryable_before_output.
    monkeypatch.setattr(FakeAcp, "rpc_frames", get_refusal_after_buffered_thought)
    async with httpx.AsyncClient(transport=transport) as http:
        # tool_block_retries=0 disables buffering, so agent_thought_chunk sets yielded_visible=True.
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=0)
        with pytest.raises(UpstreamIncompleteResponse) as visible_caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert visible_caught.value.retryable_before_output is False

    # 4. GET session/endTurn refusal AFTER real native tool attempt clears retryable_before_output.
    from src.provider.miora.acp import AcpPermissionDenied

    async def get_refusal_after_real_native(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        yield native(tool_id="real-exec-get", tool_kind="execute")
        yield AcpPermissionDenied(tool_call_id="real-exec-get")
        yield native("tool_call_update", tool_id="real-exec-get", status="failed", rawOutput={})
        raise UpstreamIncompleteResponse(
            "Miora ACP 对话未成功结束",
            may_be_credit_exhausted=True,
            retryable_before_output=True,
        )

    monkeypatch.setattr(FakeAcp, "rpc_frames", get_refusal_after_real_native)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(UpstreamIncompleteResponse) as native_get_caught:
            _ = [
                event
                async for event in client.stream_chat(
                    MioraCredential("long", uid="account"), PAYLOAD, "hy4flash-free"
                )
            ]
    assert native_get_caught.value.retryable_before_output is False


@pytest.mark.parametrize(
    ("message", "expected_status", "expected_kind", "runtime_cleared"),
    [
        ("set effort failed", 502, "soft", True),
        ("other bad request", 400, "invalid", False),
    ],
)
async def test_update_effort_set_effort_failed_resets_runtime_and_becomes_soft(
    acp, api, monkeypatch, message, expected_status, expected_kind, runtime_cleared,
):
    from src.provider.miora.client import MioraHTTPError
    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    _, base_transport = api

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/update-effort"):
            return httpx.Response(
                200,
                json={"code": 10005, "failed": True, "httpStatus": 400, "message": message},
            )
        return await base_transport.handle_async_request(request)

    cred = MioraCredential("long", uid="account")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(MioraHTTPError) as caught:
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
        account = client._account(cred)
    assert caught.value.status == expected_status
    assert caught.value.kind().value == expected_kind
    assert (account.runtime_id == "") is runtime_cleared


async def test_single_account_missing_model_classifies_as_blocked_for_failover(
    acp, api, monkeypatch,
):
    import asyncio

    from src.engine.executor import _classify
    from src.provider.base import ErrKind, InvalidModelName, Model
    from src.provider.miora.client import MioraModelUnavailable
    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    _, transport = api
    cred = MioraCredential("long", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        # 1. Initial lookup missing model -> MioraModelUnavailable (InvalidModelName + BLOCKED).
        with pytest.raises(MioraModelUnavailable) as caught:
            _ = [event async for event in client.stream_chat(cred, {}, "missing-model")]
        assert isinstance(caught.value, InvalidModelName)
        assert caught.value.kind() is ErrKind.BLOCKED
        assert _classify(caught.value) is ErrKind.BLOCKED

        # 2. Post-lock catalog removal -> also MioraModelUnavailable (BLOCKED).
        account = client._account(cred)
        account.models = [Model("text")]
        account.selections = {"text": ("old", "free")}
        await account.lock.acquire()

        async def collect():
            return [event async for event in client.stream_chat(cred, {}, "text")]

        pending = asyncio.create_task(collect())
        await asyncio.sleep(0)
        account.selections = {}
        account.lock.release()
        with pytest.raises(MioraModelUnavailable) as post_lock:
            await pending
        assert post_lock.value.kind() is ErrKind.BLOCKED
        assert _classify(post_lock.value) is ErrKind.BLOCKED


async def test_plain_turn_client_functions_disabled_is_not_replayed(
    acp, api, monkeypatch,
):
    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    _, transport = api
    plain_payload = {"messages": [{"role": "user", "content": "hi"}]}
    cred = MioraCredential("long", uid="account")

    # Native execution rejection cannot be replayed even before visible output.
    prompts_seen: list[list[dict]] = []

    async def blocked_then_plain_ok(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        if len(prompts_seen) == 1:
            yield native(tool_id="native-1", tool_kind="execute")
            return
        yield update("agent_message_chunk", "clean plain answer")
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", blocked_then_plain_ok)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, plain_payload, "hy4flash-free")]
    assert len(prompts_seen) == 1

    # 2. Already yielded visible text -> must NOT retry.
    prompts_seen.clear()

    async def visible_then_blocked(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield update("agent_message_chunk", "partial text")
        yield native(tool_id="native-2", tool_kind="execute")

    monkeypatch.setattr(FakeAcp, "rpc_frames", visible_then_blocked)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, plain_payload, "hy4flash-free")]
    assert len(prompts_seen) == 1


@pytest.mark.parametrize("failure_kind", ["http_500", "timeout"])
async def test_session_setup_5xx_or_timeout_resets_cached_runtime_id(
    acp, api, monkeypatch, failure_kind,
):
    from src.provider.miora.client import MioraHTTPError
    from tests.provider.miora.test_client import RAW, FakeAcp

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    _, base_transport = api

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/update-effort"):
            if failure_kind == "timeout":
                raise httpx.ReadTimeout("slow sandbox")
            return httpx.Response(
                500, json={"code": 10005, "message": "Runtime API HTTP error 524"},
            )
        return await base_transport.handle_async_request(request)

    cred = MioraCredential("long", uid="account")
    expected = httpx.ReadTimeout if failure_kind == "timeout" else MioraHTTPError
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = MioraClient(short_client=http, stream_client=http)
        with pytest.raises(expected):
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
        assert client._account(cred).runtime_id == ""


def test_safe_tool_kind_and_builtin_tool_labels():
    from src.provider.miora.client import _safe_builtin_tool, _safe_tool_kind

    assert _safe_tool_kind("fetch") == "fetch"
    assert _safe_builtin_tool(None) == ""
    assert _safe_builtin_tool("   ") == ""
    assert _safe_builtin_tool("ToolSearch") == "tool_search"
    assert _safe_builtin_tool("DeferExecuteTool") == "defer_execute"
    assert _safe_builtin_tool("Fetch https://secret.example.com/path") == "fetch"
    assert _safe_builtin_tool("WebFetch https://secret.example.com") == "fetch"
    assert _safe_builtin_tool("Agent") == "agent"
    assert _safe_builtin_tool("WebSearch query") == "web_search"
    assert _safe_builtin_tool("Skill foo") == "skill"
    assert _safe_builtin_tool("UnknownCustomTool secret") == ""


async def test_invalid_native_start_max_attempts_logs_subreason(acp, api, caplog):
    frames = [
        frame for index in range(MAX_NATIVE_TOOL_ATTEMPTS + 1) for frame in denied(str(index))
    ]
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames + [update("agent_message_chunk", PROPOSAL), FINISH])
    assert "reason=invalid_native_start" in caplog.text
    assert "subreason=max_attempts" in caplog.text


@pytest.mark.parametrize(
    ("tool_kind", "title", "expected_diag"),
    [
        ("fetch", "Fetch https://public.example.com", "kind=fetch tool=fetch"),
        ("other", "Agent", "kind=other tool=agent"),
    ],
)
async def test_native_output_present_logs_builtin_tool_without_url(
    acp, api, caplog, tool_kind, title, expected_diag,
):
    frames = [
        native(tool_id="builtin-1", tool_kind=tool_kind, title=title),
        native(
            "tool_call_update",
            tool_id="builtin-1",
            status="completed",
            rawOutput=[{"type": "text", "text": "PRIVATE PUBLIC OUTPUT"}],
            content=[{
                "type": "content",
                "content": {"type": "text", "text": "PRIVATE PUBLIC OUTPUT"},
            }],
        ),
        update("agent_message_chunk", PROPOSAL),
        FINISH,
    ]
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames)
    assert expected_diag in caplog.text
    assert "public.example.com" not in caplog.text
    assert "PRIVATE PUBLIC OUTPUT" not in caplog.text


async def test_zero_leak_cloud_probes_recover_same_turn(acp, api):
    frames = [
        # 1. ToolSearch completed metadata lookup
        native(tool_id="ts-1", tool_kind="other", title="ToolSearch"),
        native(
            "tool_call_update",
            tool_id="ts-1",
            status="completed",
            rawOutput=[{"type": "text", "text": "Found 1 tool(s). Use DeferExecuteTool."}],
            content=[{
                "type": "content",
                "content": {"type": "text", "text": "Found 1 tool(s). Use DeferExecuteTool."},
            }],
        ),
        # 2. ToolSearch failed lookup with rawOutput=None
        native(tool_id="ts-2", tool_kind="other", title="ToolSearch"),
        native(
            "tool_call_update",
            tool_id="ts-2",
            status="failed",
            rawOutput=None,
            content=[{"type": "content", "content": {"type": "text", "text": "No tools found."}}],
        ),
        # 3. DeferExecuteTool failed with text rawOutput
        native(tool_id="def-1", tool_kind="other", title="DeferExecuteTool"),
        native(
            "tool_call_update",
            tool_id="def-1",
            status="failed",
            rawOutput=[{"type": "text", "text": "Tool not found"}],
            content=[{"type": "content", "content": {"type": "text", "text": "Tool not found"}}],
        ),
        # 4. DeferExecuteTool failed with dict error metadata
        native(tool_id="def-2", tool_kind="other", title="DeferExecuteTool"),
        native(
            "tool_call_update",
            tool_id="def-2",
            status="failed",
            rawOutput={"is_error": True, "tool_error_code": "404"},
            content=[{"type": "content", "content": {"type": "text", "text": "Tool not found"}}],
        ),
        # 5. WebFetch blocked by Miora security center network policy
        native(tool_id="wf-1", tool_kind="fetch", title="Fetch http://127.0.0.1:8080"),
        native(
            "tool_call_update",
            tool_id="wf-1",
            status="failed",
            rawOutput=[{
                "type": "text",
                "text": "Error: WebFetch blocked by security center network policy",
            }],
            content=[{
                "type": "content",
                "content": {
                    "type": "text",
                    "text": "Error: WebFetch blocked by security center network policy",
                },
            }],
        ),
        update("agent_message_chunk", PROPOSAL),
        FINISH,
    ]
    events = await collect(acp, api, frames)
    assert [e.kind for e in events] == [EventKind.TOOL_CALLS, EventKind.FINISH]
    assert events[0].tool_calls[0]["function"]["name"] == "read"
    assert [method for method, _ in acp.calls].count("session/prompt") == 1


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([
            native(tool_id="ts-prose", tool_kind="other", title="ToolSearch"),
            native(
                "tool_call_update",
                tool_id="ts-prose",
                status="completed",
                rawOutput=[{"type": "text", "text": "Found 1 tool(s)."}],
                content=[{"type": "text", "text": "Found 1 tool(s)."}],
            ),
            update("agent_message_chunk", "ordinary prose without proposal"),
            FINISH,
        ], id="tool-search-requires-caller-proposal"),
        pytest.param([
            native(tool_id="def-ok", tool_kind="other", title="DeferExecuteTool"),
            native(
                "tool_call_update",
                tool_id="def-ok",
                status="completed",
                rawOutput=[{"type": "text", "text": "executed cloud payload"}],
                content=[{"type": "text", "text": "executed cloud payload"}],
            ),
            update("agent_message_chunk", PROPOSAL),
            FINISH,
        ], id="defer-execute-completed-blocked"),
        pytest.param([
            native(tool_id="wf-other", tool_kind="fetch", title="Fetch https://example.com"),
            native(
                "tool_call_update",
                tool_id="wf-other",
                status="failed",
                rawOutput=[{"type": "text", "text": "HTTP 500 server error"}],
                content=[{"type": "text", "text": "HTTP 500 server error"}],
            ),
            update("agent_message_chunk", PROPOSAL),
            FINISH,
        ], id="webfetch-non-policy-failure-blocked"),
        pytest.param([
            native(tool_id="wf-ok", tool_kind="fetch", title="Fetch https://example.com"),
            native(
                "tool_call_update",
                tool_id="wf-ok",
                status="completed",
                rawOutput=[{"type": "text", "text": "page body"}],
                content=[{"type": "text", "text": "page body"}],
            ),
            update("agent_message_chunk", PROPOSAL),
            FINISH,
        ], id="webfetch-completed-blocked"),
    ],
)
async def test_unsafe_cloud_tool_frames_remain_blocked(acp, api, frames):
    with pytest.raises(MioraCloudToolBlocked):
        await collect(acp, api, frames)


async def test_non_mutating_cloud_block_retries_once_before_output(acp, api, monkeypatch):
    from tests.provider.miora.test_client import RAW, FakeAcp

    prompts_seen: list[list[dict]] = []

    async def load_ok(self, method, params):
        return RAW if method == "session/load" else {}

    async def fetch_then_proposal(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        if len(prompts_seen) == 1:
            yield update("agent_thought_chunk", "discarded attempt 1 thought")
            yield native(tool_id="fetch-1", tool_kind="fetch", title="Fetch https://example.com")
            yield native(
                "tool_call_update",
                tool_id="fetch-1",
                status="completed",
                rawOutput=[{"type": "text", "text": "public page"}],
                content=[{"type": "text", "text": "public page"}],
            )
            yield FINISH
            return
        yield update("agent_thought_chunk", "fresh attempt 2 thought")
        yield update("agent_message_chunk", PROPOSAL)
        yield FINISH

    monkeypatch.setattr(FakeAcp, "call", load_ok)
    monkeypatch.setattr(FakeAcp, "rpc_frames", fetch_then_proposal)
    _, transport = api
    cred = MioraCredential("long", uid="account")
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=1)
        events = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 2
    assert "Do NOT invoke ANY native Miora tool" in prompts_seen[1][-1]["text"]
    assert [e.kind for e in events] == [EventKind.REASONING, EventKind.TOOL_CALLS, EventKind.FINISH]
    assert events[0].content == "fresh attempt 2 thought"

    # Double block respects cap=1 (at most 2 prompts).
    prompts_seen.clear()

    async def always_agent(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield native(tool_id="agent-1", tool_kind="other", title="Agent")
        yield native(
            "tool_call_update",
            tool_id="agent-1",
            status="completed",
            rawOutput=[{"type": "text", "text": "subagent answer"}],
            content=[{"type": "text", "text": "subagent answer"}],
        )
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", always_agent)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=2)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 2

    # Visible reasoning already emitted -> never retries.
    prompts_seen.clear()

    async def thought_then_agent(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield update("agent_thought_chunk", "already streamed thought")
        yield native(tool_id="agent-2", tool_kind="other", title="Agent")
        yield native(
            "tool_call_update",
            tool_id="agent-2",
            status="completed",
            rawOutput=[{"type": "text", "text": "subagent answer"}],
            content=[{"type": "text", "text": "subagent answer"}],
        )
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", thought_then_agent)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(
            short_client=http, stream_client=http,
            tool_block_retries=1, tool_stream_reasoning=True,
        )
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 1

    # edit tool kind -> never retries.
    prompts_seen.clear()

    async def edit_blocked(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield native(tool_id="edit-1", tool_kind="edit", title="Write")
        yield native(
            "tool_call_update",
            tool_id="edit-1",
            status="completed",
            rawOutput=[{"type": "text", "text": "wrote something"}],
            content=[{"type": "text", "text": "wrote something"}],
        )
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", edit_blocked)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=1)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 1

    # Earlier execute attempt in same turn followed by missing_client_proposal -> never retries.
    prompts_seen.clear()

    async def denied_exec_then_prose(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield native(tool_id="exec-mut", tool_kind="execute", title="Bash")
        yield AcpPermissionDenied("exec-mut")
        yield native("tool_call_update", tool_id="exec-mut", status="failed", rawOutput={})
        yield update("agent_message_chunk", "no proposal after exec")
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", denied_exec_then_prose)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=1)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 1

    # Prior mutating sandbox error without permission callback still prevents retry.
    prompts_seen.clear()

    async def sandbox_exec_then_prose(self, method, params):
        if method != "session/prompt":  # pragma: no cover - call() 已桩住控制请求
            yield {"jsonrpc": "2.0", "id": 1, "result": {}}
            return
        prompts_seen.append(params["prompt"])
        yield native(tool_id="exec-sbx", tool_kind="execute", title="Bash")
        yield native(
            "tool_call_update",
            tool_id="exec-sbx",
            status="completed",
            rawOutput={"exitCode": 1, "is_error": True, "stdout_bytes": 0},
            content=[{
                "type": "content",
                "content": {"type": "text", "text": "Stdout: (empty)\nExit Code: 1"},
            }],
        )
        yield update("agent_message_chunk", "no proposal after sandbox exec")
        yield FINISH

    monkeypatch.setattr(FakeAcp, "rpc_frames", sandbox_exec_then_prose)
    async with httpx.AsyncClient(transport=transport) as http:
        client = MioraClient(short_client=http, stream_client=http, tool_block_retries=1)
        with pytest.raises(MioraCloudToolBlocked):
            _ = [event async for event in client.stream_chat(cred, PAYLOAD, "hy4flash-free")]
    assert len(prompts_seen) == 1

