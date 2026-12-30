import logging

import pytest

from src.provider.miora import diagnostics as d


@pytest.fixture(autouse=True)
def on(monkeypatch, caplog):
    monkeypatch.setattr(d, "enabled", lambda: True)
    monkeypatch.setattr(d.logger, "disabled", False)
    monkeypatch.setattr(d.logger, "propagate", True)
    caplog.set_level(logging.INFO, logger=d.logger.name)


def observe(caplog, event, payload, **kwargs):
    before = len(caplog.records)
    d.acp_observe(event, payload, **kwargs)
    assert len(caplog.records) == before + 1
    tag, *fields = caplog.records[-1].getMessage().split()
    assert tag == "miora.acp"
    return dict(field.split("=", 1) for field in fields)


def test_disabled(monkeypatch, caplog):
    monkeypatch.setattr(d, "enabled", lambda: False)
    d.acp_stage("prepare")
    d.acp_observe("rpc_reply", {"error": {"message": "private"}})
    assert not caplog.records


@pytest.mark.parametrize("stage", [
    "prepare", "connect", "initialize", "set_model", "prompt", "stack_exit",
])
def test_stage(stage, caplog):
    d.acp_stage(stage)
    assert caplog.messages == [f"miora.acp stage={stage}"]


def test_private_strings_never_reach_record_arguments(caplog):
    secret = "SECRET-test-user-key"
    d.acp_stage(secret)
    fields = observe(caplog, "rpc_reply", {
        "id": secret, "sessionId": secret, secret: secret,
        "result": {"stopReason": secret},
        "error": {
            "code": secret, "type": secret, "message": secret,
            "data": {"_meta": {secret: secret, "codebuddy.ai": {secret: secret}},
                     secret: secret},
        },
        "errorCode": secret, "errorType": secret,
    }, method=secret, is_prompt=secret)
    assert fields == {
        "event": "rpc_reply", "method": "other", "prompt": "False",
        "result": "True", "error": "True", "stop": "other",
        "code": "other", "type": "other", "data": "True", "message": "True",
        "errorCode": "other", "errorType": "other", "meta": "True", "source": "unknown",
        "metaReason": "absent", "metaKeys": "codebuddy.ai,other", "finishReason": "absent",
        "nestedMetaKeys": "other", "dataCode": "absent", "dataType": "absent",
    }
    assert caplog.messages[0] == "miora.acp stage=other"
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in repr(record.args)
        assert record.exc_info is None


@pytest.mark.parametrize("value,want", [
    (-(2**31), str(-(2**31))), (2**31 - 1, str(2**31 - 1)), (0, "0"),
    (-(2**31) - 1, "other"), (2**31, "other"), (True, "other"),
    (None, "other"), (1.5, "other"), ([], "other"), ("-1", "other"),
])
def test_code_range_and_type(value, want, caplog):
    fields = observe(caplog, "rpc_reply", {
        "error": {"code": value, "type": "internal_error"}, "errorCode": value,
        "errorType": "invalid_request",
    }, method="session/prompt", is_prompt=True)
    assert fields["code"] == fields["errorCode"] == want
    assert fields["type"] == "internal_error"
    assert fields["errorType"] == "invalid_request"
    assert fields["method"] == "session/prompt" and fields["prompt"] == "True"


@pytest.mark.parametrize("reason", [
    "end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled",
])
def test_end_turn(reason, caplog):
    fields = observe(caplog, "end_turn", {"stopReason": reason}, method="session/endTurn")
    assert fields["stop"] == reason
    assert fields["event"] == "end_turn"


@pytest.mark.parametrize("payload", [None, [], 5, True, "private", {}])
def test_invalid_or_empty_payload(payload, caplog):
    fields = observe(caplog, "rpc_reply", payload)
    assert fields == {
        "event": "rpc_reply", "method": "absent", "prompt": "False",
        "result": "False", "error": "False", "stop": "absent",
        "code": "absent", "type": "absent", "data": "False", "message": "False",
        "errorCode": "absent", "errorType": "absent", "meta": "False", "source": "unknown",
        "metaReason": "absent", "metaKeys": "absent", "finishReason": "absent",
        "nestedMetaKeys": "absent", "dataCode": "absent", "dataType": "absent",
    }


@pytest.mark.parametrize("finish_reason,want", [
    ("stop", "stop"), ("content_filter", "content_filter"),
    ("refusal", "refusal"), ("unknown-private-value", "other"),
])
def test_codebuddy_meta_finish_reason(finish_reason, want, caplog):
    fields = observe(caplog, "end_turn", {"_meta": {
        "codebuddy.ai": {"finishReason": "nested-value"},
        "codebuddy.ai/finishReason": finish_reason,
        "timestamp": 123, "traceparent": "00-private",
    }}, method="session/endTurn", is_prompt=True)
    assert fields["finishReason"] == want
    assert fields["nestedMetaKeys"] == "finishReason"
    assert fields["metaKeys"] == "codebuddy.ai,codebuddy.ai/finishReason,timestamp,traceparent"


@pytest.mark.parametrize("nested", [
    {"finishReason": "stop", "refusalReason": "refusal"},
    {"finishReason": "content_filter", "category": "content_filter"},
])
def test_codebuddy_nested_finish_and_reason_fallback(nested, caplog):
    fields = observe(caplog, "end_turn", {"_meta": {"codebuddy.ai": nested}},
                     method="session/endTurn", is_prompt=True)
    assert fields["finishReason"] == nested["finishReason"]
    expected_reason = nested["refusalReason"] if "refusalReason" in nested else nested["category"]
    assert fields["metaReason"] == expected_reason
    assert fields["nestedMetaKeys"] == ",".join(sorted(nested))


def test_acp_nested_meta_keys_are_allowlisted_sorted_and_bounded():
    from src.provider.miora.diagnostics import _ACP_NESTED_META_KEYS, _acp_nested_meta_keys
    legal = {key: i for i, key in enumerate(_ACP_NESTED_META_KEYS)}
    expected = ",".join(sorted(_ACP_NESTED_META_KEYS)[:12] + ["other"])
    assert _acp_nested_meta_keys({"codebuddy.ai": legal}) == expected
    assert _acp_nested_meta_keys({"codebuddy.ai": {"SECRET-key": 1}}) == "other"
    assert _acp_nested_meta_keys({"codebuddy.ai": {}}) == "absent"
    assert _acp_nested_meta_keys({}) == "absent"


def test_force_observe_logs_when_disabled(monkeypatch, caplog):
    monkeypatch.setattr(d, "enabled", lambda: False)
    fields = observe(caplog, "end_turn", {"stopReason": "refusal"},
                     method="session/endTurn", force=True)
    assert fields["event"] == "end_turn"


def test_unexpected_nested_types_and_null_presence(caplog):
    fields = observe(caplog, "rpc_reply", {
        "result": [], "error": 3, "stopReason": {}, "errorType": None,
    }, method=[])
    assert fields["result"] == fields["error"] == "True"
    assert fields["stop"] == fields["errorType"] == fields["method"] == "other"
    assert fields["type"] == "absent"
    fields = observe(caplog, "notification", {"error": {"data": None, "message": None}})
    assert fields["event"] == "notification"
    assert fields["data"] == fields["message"] == "True"
    assert observe(caplog, [], {"error": None})["event"] == "other"


@pytest.mark.parametrize("payload", [
    {"_meta": None}, {"result": {"_meta": []}}, {"error": {"_meta": 0}},
    {"error": {"data": {"_meta": False}}},
])
def test_meta_presence_only(payload, caplog):
    assert observe(caplog, "rpc_reply", payload)["meta"] == "True"


def test_result_and_envelope_precedence(caplog):
    body = {
        "stopReason": "refusal", "error": {"code": 8},
        "errorCode": 2, "errorType": "invalid_params",
    }
    fields = observe(caplog, "rpc_reply", {"result": body})
    assert fields["stop"] == "refusal" and fields["code"] == "8"
    assert fields["errorCode"] == "2" and fields["errorType"] == "invalid_params"
    fields = observe(caplog, "rpc_reply", {
        "result": body, "stopReason": "end_turn", "error": None,
        "errorCode": 0, "errorType": None,
    })
    assert fields["stop"] == "refusal" and fields["code"] == "absent"
    assert fields["errorCode"] == "0" and fields["errorType"] == "other"


@pytest.mark.parametrize("source", ["gate", "logger"])
def test_instrumentation_failures_are_isolated(source, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("private diagnostic exception")

    if source == "gate":
        monkeypatch.setattr(d, "enabled", fail)
    else:
        monkeypatch.setattr(d.logger, "info", fail)
    d.acp_stage("stack_exit")
    d.acp_observe("rpc_reply", {})
    assert not caplog.records


@pytest.mark.parametrize("method,params,current,want", [
    ("session/update", {"sessionId": "S", "error": None}, "S", "session/update"),
    ("session/update", {"sessionId": "S", "errorType": "runtime_error"}, "S", "session/update"),
    ("private/method", {"sessionId": "S", "errorCode": -1}, "S", "other"),
    ("session/update", {"sessionId": "S", "stopReason": "failed"}, "S", "session/update"),
    ("session/update", {"sessionId": "S", "stopReason": ["private"]}, "S", "session/update"),
    ("private/method", {"sessionId": "S"}, "S", None),
    ("session/update", {"sessionId": "OLD", "errorCode": -1}, "S", None),
    ("session/update", {"error": {}}, "S", None),
    ("session/update", {"sessionId": [], "error": {}}, "S", None),
    ("session/update", {"sessionId": "S", "error": {}}, None, None),
    ("session/update", {"sessionId": "", "error": {}}, "", None),
    ("session/update", {"sessionId": "S", "update": {}, "_meta": {}}, "S", None),
    ("session/update", {"sessionId": "S", "stopReason": "end_turn"}, "S", None),
    ("session/endTurn", {"sessionId": "S", "error": {}}, "S", None),
    ("session/update", None, "S", None),
    ("session/update", [], "S", None),
    ([], {"sessionId": "S", "error": {}}, "S", None),
])
def test_notification_filter(method, params, current, want, caplog):
    d.acp_observe_notification(method, params, session_id=current)
    if want is None:
        assert not caplog.records
    else:
        assert len(caplog.records) == 1
        msg = caplog.messages[0]
        assert f"event=notification method={want} prompt=True" in msg
        assert "private" not in msg
        assert "sessionId" not in msg


@pytest.mark.parametrize("kind", [
    "insufficient_quota", "authentication_error", "permission_denied",
    "rate_limit_exceeded", "runtime_error",
])
def test_end_turn_classification(caplog, kind):
    fields = observe(caplog, "end_turn", {"error": {"type": kind}, "stopReason": "refusal"})
    assert fields["type"] == kind and fields["stop"] == "refusal"


def test_prompt_shape_counts_repeats_without_echoing_text(caplog):
    user = {"role": "user", "content": "PRIVATE"}
    d.log_shape({"messages": [user, user.copy()], "max_completion_tokens": None,
                 "max_tokens": 42, "maxTokens": -1}, prompt=[{"text": "PRIVATE"}])
    assert "stage=acp_text bytes=7 legacy=42 completion=null camel=other" in caplog.text
    assert "repeated_users=1" in caplog.text and "PRIVATE" not in caplog.text


def test_late_reply_safe_details(caplog):
    payload = {"_meta": {"refusalReason": "PRIVATE"}, "error": {
        "message": "PRIVATE", "data": {"code": -1, "type": "invalid_params", "value": "PRIVATE"}}}
    fields = observe(caplog, "late_rpc_reply", payload, source="PRIVATE")
    assert fields["source"] == fields["metaReason"] == "other"
    assert fields["dataCode"] == "-1" and fields["dataType"] == "invalid_params"
    assert "PRIVATE" not in caplog.text
