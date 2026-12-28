"""小浣熊访问拒绝的真实 HTTP/SSE 解析链与保守分类（全部使用 MockTransport）。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from src.provider import base
from src.provider.raccoon import events as raccoon_events
from src.provider.raccoon.client import RaccoonProvider, UpstreamHTTPError, prepare_body
from tests.helpers.http import chunk_payload, sse_frame, sse_text_done
from tests.provider.raccoon._support import client

NOW = 1_700_000_000
RESET_MESSAGE = "usage will reset at 2023-11-14 22:15:20 UTC+0"


@pytest.mark.parametrize("code", [200114, "200114"])
@pytest.mark.parametrize("envelope", ["top", "error"])
async def test_http_403_structured_access_denied_is_terminal(code, envelope):
    def handler(_request):
        error = {"code": code, "message": "upstream-private-secret; invalid token"}
        body = error if envelope == "top" else {"code": 0, "error": error}
        return httpx.Response(403, json=body)

    with pytest.raises(base.UpstreamAccessDenied) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert isinstance(caught.value, base.UpstreamTurnFailure)
    assert caught.value.error_code == "upstream_access_denied"
    assert caught.value.status_code == 403
    assert "upstream-private-secret" not in caught.value.public_message
    assert caught.value.public_message == "upstream denied access; no automatic replay performed"


@pytest.mark.parametrize("body,kind", [
    (b"", base.ErrKind.OTHER),
    (b"not JSON 200114", base.ErrKind.REQUEST),
    (b"\xff", base.ErrKind.REQUEST),
    (b"null", base.ErrKind.REQUEST),
    (b"[200114]", base.ErrKind.REQUEST),
    (b'{"message":"200114"}', base.ErrKind.REQUEST),
    (b'{"message":"\\\"code\\\":200114"}', base.ErrKind.REQUEST),
    (b'{"code":2001140}', base.ErrKind.REQUEST),
    (b'{"code":"2001140"}', base.ErrKind.REQUEST),
    (b'{"code":"0200114"}', base.ErrKind.REQUEST),
    (b'{"code":" 200114 "}', base.ErrKind.REQUEST),
    (b'{"code":200114.0}', base.ErrKind.REQUEST),
    (b'{"code":true}', base.ErrKind.REQUEST),
    (b'{"error":"200114"}', base.ErrKind.REQUEST),
    (b'{"error":{"message":"200114"}}', base.ErrKind.REQUEST),
    (b'{"data":{"code":200114}}', base.ErrKind.REQUEST),
])
async def test_http_403_does_not_guess_access_denied_from_body(body, kind):
    def handler(_request):
        return httpx.Response(403, content=body)

    with pytest.raises(UpstreamHTTPError) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.kind() is kind


async def test_http_403_deep_json_falls_back_to_existing_http_error(monkeypatch):
    body = b'{"nested":"response"}'

    def reject_deep_response(raw):
        assert raw == body
        raise RecursionError("upstream JSON exceeds parser depth")

    monkeypatch.setattr(raccoon_events, "json", SimpleNamespace(loads=reject_deep_response))

    def handler(_request):
        return httpx.Response(403, content=body)

    with pytest.raises(UpstreamHTTPError) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.kind() is base.ErrKind.REQUEST


@pytest.mark.parametrize("status,kind", [
    (401, base.ErrKind.DEAD), (402, base.ErrKind.CREDIT),
    (429, base.ErrKind.SOFT), (400, base.ErrKind.INVALID), (503, base.ErrKind.OTHER),
])
async def test_other_http_statuses_keep_existing_classification(status, kind):
    def handler(_request):
        return httpx.Response(status, json={"error": {"code": 200114}})

    with pytest.raises(UpstreamHTTPError) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.kind() is kind


@pytest.mark.parametrize("code", [200114, "200114"])
async def test_sse_200_access_denied_is_terminal_before_model_echo_validation(code):
    def handler(_request):
        return httpx.Response(200, text=sse_text_done({
            "model": "different-model",
            "error": {"code": code, "message": "upstream-private-secret; invalid token"},
        }))

    with pytest.raises(base.UpstreamAccessDenied) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.status_code == 403
    assert "upstream-private-secret" not in caught.value.public_message
    assert caught.value.public_message == "upstream denied access; no automatic replay performed"


@pytest.mark.parametrize("code,want_code", [
    ("some_new_error", "some_new_error"), (2001140, 2001140),
    ("2001140", "2001140"), (" 200114 ", " 200114 "),
    (200114.0, None), (True, None), (None, None), ([], None), ({}, None),
])
async def test_sse_unknown_or_malformed_codes_are_not_access_denied(code, want_code):
    def handler(_request):
        return httpx.Response(200, text=sse_text_done({
            "error": {"code": code, "message": "200114 appears only in the message"},
        }))

    events = [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert len(events) == 1
    assert events[0].kind is base.EventKind.ERROR
    assert events[0].error_code == want_code
    assert events[0].error_kind is base.ErrKind.OTHER


async def test_sse_content_with_access_denied_number_is_not_an_error():
    def handler(_request):
        return httpx.Response(200, text=sse_text_done(chunk_payload({
            "content": 'example {"error":{"code":200114}}',
        })))

    events = [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert [event.kind for event in events] == [base.EventKind.CONTENT]
    assert events[0].content == 'example {"error":{"code":200114}}'


async def test_non_200_success_sse_does_not_add_access_denied_semantics():
    def handler(_request):
        return httpx.Response(201, text=sse_text_done({"error": {"code": 200114}}))

    events = [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert events[0].error_code == 200114
    assert events[0].error_kind is base.ErrKind.OTHER


@pytest.mark.parametrize("marker", [
    "invalid_request_error", "validation_error", "params_invalid_error",
])
@pytest.mark.parametrize("field", ["code", "type"])
def test_sse_explicit_parameter_errors_are_invalid(marker, field):
    event = raccoon_events.parse_frame(sse_frame({"error": {field: marker}}))[0]
    assert event.error_kind is base.ErrKind.INVALID


@pytest.mark.parametrize("code,message,kind", [
    ("validation_error", "invalid token", base.ErrKind.DEAD),
    (200009, "validation_error", base.ErrKind.DEAD),
    (200108, "validation_error", base.ErrKind.RESTRICTED),
    (200109, "invalid_request_error", base.ErrKind.RESTRICTED),
    ("validation_error", "存在异常调用", base.ErrKind.RESTRICTED),
    ("invalid_request_error", "user_model_rate_limited", base.ErrKind.CONCURRENCY),
    (1000007, "validation_error", base.ErrKind.CREDIT),
    ("validation_error", "insufficient balance", base.ErrKind.CREDIT),
    ("invalid_user_status", "unrecognized", base.ErrKind.OTHER),
    ("invalid_request_error_extra", "unrecognized", base.ErrKind.OTHER),
    ("validation_error.future", "unrecognized", base.ErrKind.OTHER),
    ("validation_error-future", "unrecognized", base.ErrKind.OTHER),
    ("new_private_code", "invalid", base.ErrKind.OTHER),
])
def test_classification_keeps_identity_risk_frequency_and_credit_priority(code, message, kind):
    event = raccoon_events.parse_frame(sse_frame({
        "error": {"code": code, "message": message},
    }))[0]
    assert event.error_code == code
    assert event.error_kind is kind


@pytest.mark.parametrize("error_type", [None, True, ["validation_error"],
                                        {"code": "invalid_request_error"}])
def test_malformed_error_type_does_not_guess_parameter_error(error_type):
    event = raccoon_events.parse_frame(sse_frame({
        "error": {"code": "new_error", "type": error_type},
    }))[0]
    assert event.error_kind is base.ErrKind.OTHER


@pytest.mark.parametrize("status,body,kind", [
    (403, '{"error":{"type":"validation_error"}}', base.ErrKind.REQUEST),
    (429, '{"error":{"type":"validation_error"}}', base.ErrKind.SOFT),
    (403, '{"code":200108,"type":"validation_error"}', base.ErrKind.RESTRICTED),
    (403, '{"code":200009,"type":"validation_error"}', base.ErrKind.DEAD),
    (429, '{"code":1000007,"type":"validation_error"}', base.ErrKind.CREDIT),
])
def test_http_default_and_business_classification_remains_unchanged(status, body, kind):
    assert raccoon_events.classify_status(status, body.encode()) is kind


@pytest.mark.parametrize("code,message,retry_header,delta", [
    (200108, "restricted", None, 12 * 3600),
    ("200108", "restricted", None, 12 * 3600),
    (200109, "restricted", None, None),
    ("new_error", "unknown", None, None),
    ("new_error", RESET_MESSAGE, None, 120),
    (200108, RESET_MESSAGE, None, 120),
    (200108, RESET_MESSAGE, "17", 17),
    (200108, "restricted", "invalid", 12 * 3600),
])
async def test_sse_recovery_hints_preserve_protocol_before_risk_fallback(
        monkeypatch, code, message, retry_header, delta):
    monkeypatch.setattr(raccoon_events.time, "time", lambda: NOW)

    def handler(_request):
        headers = {} if retry_header is None else {"Retry-After": retry_header}
        return httpx.Response(200, headers=headers, text=sse_text_done({
            "error": {"code": code, "message": message},
        }))

    events = [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    event = events[0]
    assert event.retry_at == (None if delta is None else NOW + delta)
    assert event.retry_after_seconds == (None if delta is None else float(delta))


@pytest.mark.parametrize("code,message,retry_header,delta", [
    (200108, "restricted", None, 12 * 3600),
    (200108, RESET_MESSAGE, None, 120),
    (200108, RESET_MESSAGE, "17", 17),
    ("user_model_rate_limited", RESET_MESSAGE, None, 120),
    (200109, "restricted", None, None),
])
async def test_http_recovery_hints_preserve_protocol_before_risk_fallback(
        monkeypatch, code, message, retry_header, delta):
    monkeypatch.setattr(raccoon_events.time, "time", lambda: NOW)

    def handler(_request):
        headers = {} if retry_header is None else {"Retry-After": retry_header}
        return httpx.Response(429, headers=headers, json={
            "error": {"code": code, "message": message},
        })

    with pytest.raises(UpstreamHTTPError) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.retry_at == (None if delta is None else NOW + delta)
    assert caught.value.retry_after_seconds == (None if delta is None else float(delta))


@pytest.mark.parametrize("effort", ["low", "medium", "high", "max"])
def test_magpie_reasoning_effort_remains_exact(effort):
    payload = {"messages": [], "reasoning_effort": effort, "reasoning": {"effort": effort}}
    body = prepare_body(payload, "Magpie-1.0")
    assert body["reasoning_effort"] == effort
    assert body["reasoning"] == {"effort": effort}
    assert payload["reasoning_effort"] == effort


@pytest.mark.parametrize("messages", [None, "malformed", [
    {"role": "assistant", "content": "previous", "reasoning_content": "private thought"},
    {"role": "user", "content": "hello"}, "malformed-message",
]])
def test_prepare_body_cleans_only_copied_assistant_reasoning_and_keeps_stream_options(messages):
    payload = {"messages": messages, "stream_options": {"include_usage": False}}
    body = prepare_body(payload, "Magpie-1.0")
    assert body["stream_options"] == {"include_usage": False}
    if isinstance(messages, list):
        assert "reasoning_content" not in body["messages"][0]
        assert messages[0]["reasoning_content"] == "private thought"
        assert body["messages"][1:] == messages[1:]
    else:
        assert body["messages"] == messages


async def test_provider_preserves_magpie_max_effort_through_real_multi_frame_stream():
    def handler(request):
        assert json.loads(request.content)["reasoning_effort"] == "max"
        return httpx.Response(200, text=sse_text_done(
            chunk_payload({"content": "hello"}),
            chunk_payload({"content": " world"}, finish="stop"),
        ))

    provider = RaccoonProvider(client=client(handler))
    events = [event async for event in provider.stream_chat(
        {"access_token": "token", "uid": "u"},
        {"messages": [], "reasoning_effort": "max"}, "Magpie-1.0")]
    assert [event.kind for event in events] == [
        base.EventKind.CONTENT, base.EventKind.CONTENT, base.EventKind.FINISH,
    ]


@pytest.mark.parametrize("with_output", [False, True])
async def test_provider_access_denied_keeps_credential_and_does_not_replay(with_output):
    calls = []
    credential = {"access_token": "token", "uid": "u", "nickname": "unchanged"}
    seen = []

    def handler(request):
        calls.append(request.url.path)
        payloads = [chunk_payload({"content": "partial"})] if with_output else []
        payloads.append({"error": {"code": 200114}})
        return httpx.Response(200, text=sse_text_done(*payloads))

    provider = RaccoonProvider(client=client(handler))
    with pytest.raises(base.UpstreamAccessDenied):
        async for event in provider.stream_chat(credential, {"messages": []}, "Magpie-1.0"):
            seen.append(event)
    assert [event.content for event in seen] == (["partial"] if with_output else [])
    assert calls == ["/api/web/llm/v2/chat/completions"]
    assert credential == {"access_token": "token", "uid": "u", "nickname": "unchanged"}


async def test_edge_block_is_distinct_from_account_denial():
    from src.provider.raccoon.client import EdgeBlocked

    def handler(_request):
        return httpx.Response(403, headers={"x-tt-system-error": "3"}, text="private")

    with pytest.raises(EdgeBlocked) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.status_code == 403
    assert caught.value.error_code == "upstream_edge_blocked"
    assert "private" not in caught.value.public_message


async def test_denial_retains_retry_after(monkeypatch):
    from src.provider.raccoon.client import ModelServiceDenied

    monkeypatch.setattr("src.provider.raccoon.client.time.time", lambda: NOW)

    def handler(_request):
        return httpx.Response(403, headers={"Retry-After": "900"}, json={"code": 200114})

    with pytest.raises(ModelServiceDenied) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.retry_at == NOW + 900


@pytest.mark.parametrize("body,expected", [
    (b"not json", None), (b"[]", None), (b'{"resetAt":1}', None),
    (b'{"resetAt":1700000000000}', None), (b'{"resetAt":true}', None),
    (b'{"resetAt":17000000000000}', None),
    (b'{"resetAt":1700000120}', NOW + 120),
    (b'{"error":{"reset_at":1700000120001}}', NOW + 121),
])
def test_raccoon_reset_epochs(monkeypatch, body, expected):
    monkeypatch.setattr(raccoon_events.time, "time", lambda: NOW)
    assert UpstreamHTTPError(429, body).retry_at == expected
    assert UpstreamHTTPError(429, body, retry_at=NOW + 30).retry_at == NOW + 30


async def test_sse_reset_epoch(monkeypatch):
    monkeypatch.setattr(raccoon_events.time, "time", lambda: NOW)

    def handler(_request):
        return httpx.Response(200, text=sse_text_done({
            "error": {"code": "user_model_rate_limited", "resetAt": NOW + 90},
        }))

    events = [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert events[0].retry_at == NOW + 90


async def test_risk_control_takes_precedence_over_edge_header():
    def handler(_request):
        return httpx.Response(403, headers={"x-tt-system-error": "3"}, json={"code": 200109})

    with pytest.raises(UpstreamHTTPError) as caught:
        [event async for event in client(handler).stream_chat({"messages": []}, "m", "t")]
    assert caught.value.kind() is base.ErrKind.RESTRICTED
