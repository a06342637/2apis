"""受控权限/拒答错误：四种出口保持首帧 HTTP 与晚帧安全错误语义。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src.engine.admission import AccountQueueFull, AccountQueueTimeout
from src.provider.base import Event, EventKind, UpstreamAccessDenied, UpstreamIncompleteResponse
from tests.compat._support import build_compat_app

_REQUESTS = [
    ("chat", "/v1/chat/completions", {
        "model": "glm-5.2@codebuddy", "stream": True,
        "messages": [{"role": "user", "content": "hi"}]}),
    ("responses", "/v1/responses", {
        "model": "glm-5.2@codebuddy", "stream": True, "input": "hi"}),
    ("anthropic", "/v1/messages", {
        "model": "glm-5.2@codebuddy", "stream": True, "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}]}),
    ("gemini", "/v1beta/models/glm-5.2@codebuddy:streamGenerateContent?alt=sse", {
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}]}),
]


def _failure(code):
    if code == "account_queue_full":
        return AccountQueueFull()
    if code == "account_queue_timeout":
        return AccountQueueTimeout()
    if code == "upstream_access_denied":
        return UpstreamAccessDenied("private upstream body", public="safe access denial")
    return UpstreamIncompleteResponse("private upstream body", public="safe refusal",
                                      stop_reason="refusal")


class _FailureProvider:
    id = "codebuddy"

    def __init__(self, code, after_output):
        self.code = code
        self.after_output = after_output
        self.calls = 0

    async def stream_chat(self, _credential_data, _payload, _model):
        self.calls += 1
        if self.after_output:
            yield Event(kind=EventKind.CONTENT, content="partial answer")
        raise _failure(self.code)

    async def list_models(self, _credential_data):
        return []


@pytest.mark.parametrize("protocol,path,body", _REQUESTS)
@pytest.mark.parametrize("code,status", [
    ("upstream_access_denied", 403), ("upstream_refusal", 400),
    ("account_queue_full", 503), ("account_queue_timeout", 503),
])
@pytest.mark.parametrize("after_output", [False, True])
def test_controlled_failure_across_streaming_protocols(
        tmp_path, protocol, path, body, code, status, after_output):
    provider = _FailureProvider(code, after_output)
    app = build_compat_app(tmp_path, provider)
    with TestClient(app) as client:
        key = app.state.api_keys.create("root")["api_key"]
        response = client.post(path, headers={"Authorization": f"Bearer {key}"}, json=body)
    assert provider.calls == 1
    assert "private upstream body" not in response.text
    if not after_output:
        assert response.status_code == status
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"]["code"] == code
        assert response.json()["error"]["status"] == status
        assert response.json()["error"]["message"] == _failure(code).public_message
        return
    assert response.status_code == 200
    assert "partial answer" in response.text
    payloads = [json.loads(line.removeprefix("data: "))
                for line in response.text.splitlines()
                if line.startswith("data: ") and line != "data: [DONE]"]
    if protocol == "responses":
        errors = [payload["response"]["error"] for payload in payloads
                  if payload.get("type") == "response.failed"]
    else:
        errors = [payload["error"] for payload in payloads if "error" in payload]
    assert errors
    error = errors[-1]
    assert error["message"] == _failure(code).public_message
    if protocol == "anthropic":
        assert error["type"] == (
            "permission_error" if code == "upstream_access_denied" else
            "overloaded_error" if code.startswith("account_queue_") else "invalid_request_error")
    elif protocol == "gemini":
        assert error["code"] == status
        assert error["status"] == (
            "PERMISSION_DENIED" if code == "upstream_access_denied" else
            "UNAVAILABLE" if code.startswith("account_queue_") else "FAILED_PRECONDITION")
    else:
        assert error["code"] == code


@pytest.mark.parametrize("code", ["upstream_access_denied", "upstream_refusal",
                                  "account_queue_full", "account_queue_timeout"])
@pytest.mark.parametrize("after_output", [False, True])
def test_responses_translator_retains_controlled_error_code(code, after_output):
    from src.compat.responses.response import ResponsesStreamTranslator

    translator = ResponsesStreamTranslator("m")
    if after_output:
        assert list(translator.translate(Event(kind=EventKind.CONTENT, content="partial answer")))
    frame = translator.error_frame("safe failure", code)
    payloads = [json.loads(line.removeprefix("data: ")) for line in frame.decode().splitlines()
                if line.startswith("data: ")]
    failures = [payload["response"] for payload in payloads
                if payload.get("type") == "response.failed"]
    assert len(failures) == 1
    assert failures[0]["status"] == "failed"
    assert failures[0]["error"] == {"code": code, "message": "safe failure"}
    assert translator.done_sent
    assert translator.error_frame("again", code) == b""
