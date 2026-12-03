import json

import httpx
import pytest

from src.provider.base import UpstreamUploadRepeat, UpstreamUploadTimeout, UpstreamUploadTooLarge
from src.provider.codearts import client as client_module
from src.provider.codearts.upload import DEFAULT_UPLOAD_MAX_BYTES, fit_upload
from src.request_context import set_api_key_id
from tests.helpers.http import sse_text
from tests.provider.codearts._support import client, cred


def tool_round(call_id, content):
    return [
        {"role": "assistant", "tool_calls": [{"id": call_id, "type": "function",
          "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


def test_fit_upload_reduces_long_tool_text_and_preserves_recent_history():
    system = {"role": "system", "content": "Keep the task constraints"}
    prompt = {"role": "user", "content": "Continue from the screenshot"}
    attachment = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    recent = [prompt, *tool_round("recent", [attachment]),
              {"role": "assistant", "content": "The image is available"}]
    older = tool_round("old", "日志行 " * 100000 + "\n" + "x" * 800000)
    body = {"messages": [system, *older, *recent], "model": "m", "stream": True}
    raw = fit_upload(body, DEFAULT_UPLOAD_MAX_BYTES)
    assert len(fit_upload(body, 0)) > DEFAULT_UPLOAD_MAX_BYTES
    assert len(raw) <= DEFAULT_UPLOAD_MAX_BYTES
    fitted = json.loads(raw)
    assert fitted["messages"][:2] == [system, older[0]]
    assert fitted["messages"][2]["tool_call_id"] == "old"
    assert "省略" in fitted["messages"][2]["content"]
    assert fitted["messages"][3:] == recent
    assert body["messages"][2] == older[1]
    assert fitted["model"] == "m" and fitted["stream"] is True


def test_fit_upload_drops_old_tool_round_as_a_unit_at_exact_byte_boundary():
    old = tool_round("old", [{"type": "image_url", "image_url": {"url": "A" * 1000}}])
    recent = [{"role": "user", "content": "新問題"}, *tool_round("current", "完成"),
              {"role": "assistant", "content": "🙂"}]
    body = {"messages": [*old, *recent], "model": "m"}
    boundary = len(fit_upload({"messages": recent, "model": "m"}, 0))
    fitted = fit_upload(body, boundary)
    assert len(fitted) == boundary
    assert json.loads(fitted)["messages"] == recent
    with pytest.raises(UpstreamUploadTooLarge, match="Compact the conversation"):
        fit_upload(body, boundary - 1)


def test_fit_upload_keeps_latest_user_when_old_tool_groups_are_dropped():
    question = {"role": "user", "content": "latest question"}
    recent = [*tool_round("next", "ok"), *tool_round("last", "ok")]
    active = [question, *tool_round("early-in-turn", "result " * 100), *recent]
    budget = len(fit_upload({"messages": [question, *recent]}, 0))
    assert json.loads(fit_upload({"messages": active}, budget))["messages"] == [question, *recent]
    with pytest.raises(UpstreamUploadTooLarge):
        fit_upload({"messages": active}, budget - 1)


@pytest.mark.parametrize(("messages", "trim_history"), [(None, True), ([], True), ([], False)])
def test_fit_upload_rejects_oversized_envelope(messages, trim_history):
    with pytest.raises(UpstreamUploadTooLarge) as caught:
        fit_upload({"messages": messages, "tools": "x" * 300}, 200,
                   trim_history=trim_history)
    assert caught.value.status_code == 413


@pytest.mark.parametrize("upload_budget", [0, DEFAULT_UPLOAD_MAX_BYTES])
async def test_identical_upload_retry_is_scoped_to_key_and_expires(monkeypatch, upload_budget):
    calls = []
    monkeypatch.setattr(client_module, "UPLOAD_TIMEOUT_RETRY_WINDOW_SECONDS", 10)
    monkeypatch.setattr(client_module, "UPLOAD_TIMEOUT_CACHE_SIZE", 1)
    now = 100
    # Keep the event loop's monotonic clock real.
    class Clock:
        @staticmethod
        def monotonic():
            return now

    monkeypatch.setattr(client_module, "time", Clock())

    def upstream(request):
        calls.append(json.loads(request.content))
        if len(calls) in (1, 5, 6):
            raise httpx.WriteTimeout("test write timeout")
        return httpx.Response(200, text='{"text":"[DONE]"}\n')

    ca = client(upstream, upload_max_bytes=upload_budget)

    async def send(text="original", *, account="a"):
        body = {"messages": [{"role": "user", "content": text}]}
        return [event async for event in ca.stream_chat(cred(user_name=account), body, "m")]

    try:
        set_api_key_id("key-a")
        with pytest.raises(UpstreamUploadTimeout) as error:
            await send()
        assert type(error.value) is UpstreamUploadTimeout
        with pytest.raises(UpstreamUploadRepeat) as repeat:
            await send(account="b")
        assert repeat.value.status_code == 422
        assert len(calls) == 1

        await send("changed")
        set_api_key_id("key-b")
        await send()
        set_api_key_id("key-a")
        now += 10
        await send()
        assert len(calls) == 4

        with pytest.raises(UpstreamUploadTimeout):
            await send()
        with pytest.raises(UpstreamUploadTimeout):
            await send("changed")
        await send()
        assert len(calls) == 7
    finally:
        set_api_key_id(None)
        await ca.aclose()


async def test_oversized_active_turn_is_rejected_before_upload():
    ca = client(lambda request: pytest.fail("oversized upload reached the transport"),
                upload_max_bytes=400)
    try:
        with pytest.raises(UpstreamUploadTooLarge):
            _ = [event async for event in ca.stream_chat(cred(), {
                "messages": [{"role": "user", "content": "x" * 500}]}, "m")]
    finally:
        await ca.aclose()


async def test_codearts_signs_and_sends_the_compacted_body(monkeypatch):
    signed = []
    original_sign = client_module.signer.sign_headers

    def sign(*args, **kwargs):
        signed.append(kwargs["payload"])
        return original_sign(*args, **kwargs)

    monkeypatch.setattr(client_module.signer, "sign_headers", sign)
    recent = [{"role": "user", "content": "continue"}, *tool_round("recent", "result"),
              {"role": "assistant", "content": "acknowledged"}]
    body = {"messages": [*tool_round("old", "x" * 1_600_000), *recent], "max_tokens": 20}

    def upstream(request):
        assert request.content == signed[0]
        assert len(request.content) <= DEFAULT_UPLOAD_MAX_BYTES
        received = json.loads(request.content)
        assert received["messages"][-4:] == recent
        assert received["messages"][1]["tool_call_id"] == "old"
        assert received["max_tokens"] == 20
        return httpx.Response(200, text=sse_text({"text": "ok"}, {"text": "[DONE]"}))

    ca = client(upstream)
    try:
        events = [event async for event in ca.stream_chat(cred(), body, "m")]
        assert events[0].content == "ok"
        assert len(signed) == 1
    finally:
        await ca.aclose()


async def test_retry_after_timeout_reduces_history_and_signs_new_body():
    requests = []
    recent = [{"role": "user", "content": "continue"}, *tool_round("current", "answer"),
              {"role": "assistant", "content": "acknowledged"}]
    # Long user history cannot be shortened by the tool-text compressor.
    old = [{"role": "user", "content": "a" * 400000},
           {"role": "assistant", "content": "b" * 400000}]
    body = {"messages": [*old, *recent]}

    def upstream(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.WriteTimeout("synthetic timeout")
        return httpx.Response(200, text=sse_text({"text": "success"}, {"text": "[DONE]"}))

    ca = client(upstream)
    set_api_key_id("retry-key")
    try:
        with pytest.raises(UpstreamUploadTimeout):
            _ = [event async for event in ca.stream_chat(cred(), body, "m")]
        events = [event async for event in ca.stream_chat(cred(user_name="another"), body, "m")]
        assert events[0].content == "success"
        assert len(requests) == 2
        assert len(requests[1].content) <= len(requests[0].content) // 2
        assert json.loads(requests[1].content)["messages"][-4:] == recent
        from hashlib import sha256
        assert requests[1].headers["X-Sdk-Content-Sha256"] == sha256(
            requests[1].content).hexdigest()
        assert body["messages"] == [*old, *recent]
    finally:
        set_api_key_id(None)
        await ca.aclose()


async def test_repeated_timeout_reduces_budget_again_then_recovers():
    sent = []
    recent = [{"role": "user", "content": "continue"}, *tool_round("last", "ok"),
              {"role": "assistant", "content": "ready"}]
    history = [{"role": "assistant", "content": letter * 300000} for letter in "abc"]

    def upstream(request):
        sent.append(request.content)
        if len(sent) <= 2:
            raise httpx.WriteTimeout("synthetic timeout")
        return httpx.Response(200, text=sse_text({"text": "done"}, {"text": "[DONE]"}))

    ca = client(upstream)
    set_api_key_id("progressive-key")
    try:
        for _ in range(2):
            with pytest.raises(UpstreamUploadTimeout):
                _ = [event async for event in ca.stream_chat(
                    cred(), {"messages": [*history, *recent]}, "m")]
        events = [event async for event in ca.stream_chat(
            cred(), {"messages": [*history, *recent]}, "m")]
        assert events[0].content == "done"
        assert len(sent[0]) > len(sent[1]) > len(sent[2])
        assert json.loads(sent[2])["messages"] == recent
    finally:
        set_api_key_id(None)
        await ca.aclose()


def test_fit_upload_compacts_oversized_recent_tool_output_as_last_resort():
    system = {"role": "system", "content": "System instructions"}
    question = {"role": "user", "content": "Inspect the big build logs"}
    giant_first = tool_round("recent-1", "一 " * 200000 + "\n" + "a" * 500000)
    giant_second = tool_round("recent-2", "二 " * 200000 + "\n" + "b" * 500000)
    body = {"messages": [system, question, *giant_first, *giant_second], "model": "m"}
    raw = fit_upload(body, DEFAULT_UPLOAD_MAX_BYTES)
    assert len(raw) <= DEFAULT_UPLOAD_MAX_BYTES
    compacted = json.loads(raw)
    assert compacted["messages"][0] == system
    assert compacted["messages"][1] == question
    assert "省略" in compacted["messages"][3]["content"]
    assert "省略" in compacted["messages"][5]["content"]
