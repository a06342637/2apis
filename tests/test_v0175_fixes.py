"""v0.1.75 fixes: model timeout kv/colon syntax, first-event & Miora ACP propagation,
Miora streaming default, and Raccoon timing INFO log + Volcengine WAF 403 diagnostics."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest

from src.compat.openai.request import ChatRequest
from src.engine.executor import Executor, ExecutorDeps, _StreamState
from src.engine.idle_timeout import (
    match_idle_timeout,
    parse_model_idle_timeouts,
    resolve_idle_timeout,
)
from src.engine.scheduler import Scheduler
from src.provider.base import ErrKind, Event, EventKind
from src.provider.miora.client import MioraClient
from src.provider.raccoon import events as raccoon_events
from src.provider.raccoon.client import (
    RaccoonClient,
    RaccoonProvider,
    UpstreamHTTPError,
    _annotate_waf_403,
)
from src.request_context import get_stream_timeout, stream_timeout_scope


def test_idle_timeout_kv_and_colon_effort_formats():
    # key=value + colon effort + non-effort colon preserved + trailing separators
    parsed = parse_model_idle_timeouts(
        "gpt-6-astra:high=600, deepseek-v4.1-flash|high=450; qwen3:32b=350,\n",
        strict=True,
    )
    assert parsed == {
        "gpt-6-astra|high": 600.0,
        "deepseek-v4.1-flash|high": 450.0,
        "qwen3:32b": 350.0,
    }
    assert match_idle_timeout(parsed, "gpt-6-astra", "high") == 600.0
    assert match_idle_timeout(parsed, "qwen3:32b", None) == 350.0
    assert match_idle_timeout(parsed, "unknown", "high") is None
    assert resolve_idle_timeout(parsed, "gpt-6-astra", "high", 300.0) == 600.0

    # JSON object with colon effort normalizes to pipe
    from_json = parse_model_idle_timeouts('{"gpt-6-astra:high": 600}', strict=True)
    assert from_json == {"gpt-6-astra|high": 600.0}

    # Strict validation errors
    for bad in (":high=300", "gpt-6=abc", "gpt-6=300, bad_entry", "gpt-6=9999", "not-json"):
        with pytest.raises(ValueError):
            parse_model_idle_timeouts(bad, strict=True)

    # Non-strict skips invalid kv entries and keeps valid ones
    lenient = parse_model_idle_timeouts("bad_entry, :high=300, a=abc, b=9999, good:high=400")
    assert lenient == {"good|high": 400.0}


def test_stream_timeout_scope_and_executor_effective_timeouts(memory_repo):
    credentials, _ = memory_repo
    assert get_stream_timeout() is None
    with stream_timeout_scope(600.0):
        assert get_stream_timeout() == 600.0
    assert get_stream_timeout() is None

    ex = Executor(ExecutorDeps(
        providers={},
        credentials=credentials,
        scheduler=SimpleNamespace(),
        first_event_timeout_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        model_idle_timeout_overrides={"gpt-6|high": 600.0, "fast": 60.0},
    ))
    # Matched override larger than global first raises both idle and first
    assert ex._effective_timeouts("gpt-6", "high") == (600.0, 600.0)
    # Matched override smaller than global first keeps global first
    assert ex._effective_timeouts("fast", None) == (120.0, 60.0)
    # Unmatched model uses global values
    assert ex._effective_timeouts("other", "low") == (120.0, 300.0)

    # _reset_first_event uses overridden first timeout
    state = _StreamState(translator=SimpleNamespace(), started=0.0, username="u")
    state.in_first_event = True
    state.deadline = 10.0
    ex._clock = lambda: 100.0  # type: ignore[method-assign]
    ex._reset_first_event(state, model="gpt-6", effort="high")
    assert state.deadline == 700.0

    # Global first=0 stays disabled even when override matches
    ex_no_first = Executor(ExecutorDeps(
        providers={},
        credentials=credentials,
        scheduler=SimpleNamespace(),
        first_event_timeout_seconds=0.0,
        stream_idle_timeout_seconds=300.0,
        model_idle_timeout_overrides={"gpt-6|high": 600.0},
    ))
    assert ex_no_first._effective_timeouts("gpt-6", "high") == (0.0, 600.0)


async def test_executor_propagates_stream_timeout_to_stream_and_complete(memory_repo):
    credentials, _ = memory_repo
    cred_id = credentials.add(provider="miora", credential_data={"token": "t"}, nickname="m1")
    seen_timeouts: list[float | None] = []

    class StubProvider:
        async def stream_chat(self, _cred, _payload, _model):
            seen_timeouts.append(get_stream_timeout())
            yield Event(kind=EventKind.CONTENT, content="ok")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")

    ex = Executor(ExecutorDeps(
        providers={"miora": StubProvider()},
        credentials=credentials,
        scheduler=Scheduler(),
        first_event_timeout_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        model_idle_timeout_overrides={"gpt-6|high": 600.0},
    ))
    req = ChatRequest(
        model="gpt-6@miora",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
        raw={
            "model": "gpt-6@miora",
            "reasoning_effort": "high",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    chunks = [chunk async for chunk in ex.stream(req, username="u")]
    assert chunks
    result = await ex.complete(
        ChatRequest(model="gpt-6@miora", messages=req.messages, stream=False, raw=req.raw),
        username="u",
    )
    assert result["choices"][0]["message"]["content"] == "ok"
    assert seen_timeouts == [600.0, 600.0]

    # When both timeouts are disabled (0), stream_timeout_scope passes None
    seen_timeouts.clear()
    ex_zero = Executor(ExecutorDeps(
        providers={"miora": StubProvider()},
        credentials=credentials,
        scheduler=Scheduler(),
        first_event_timeout_seconds=0.0,
        stream_idle_timeout_seconds=0.0,
    ))
    _ = [chunk async for chunk in ex_zero.stream(req, username="u")]
    _ = await ex_zero.complete(
        ChatRequest(model="gpt-6@miora", messages=req.messages, stream=False, raw=req.raw),
        username="u",
    )
    assert seen_timeouts == [None, None]
    assert cred_id


async def test_miora_open_connection_propagates_stream_timeout(monkeypatch):
    captured: list[float] = []

    class FakeAcp:
        def __init__(self, _stream, _endpoint, _token, *, timeout=300, **_kw):
            captured.append(timeout)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeHttpClient:
        async def aclose(self):
            return None  # pragma: no cover - 本用例不调用

    monkeypatch.setattr("src.provider.miora.client.AcpConnection", FakeAcp)
    client = MioraClient(
        stream_client=FakeHttpClient(),
        short_client=FakeHttpClient(),
    )

    async with client._open_connection("https://rt.example", "tok"):
        pass
    with stream_timeout_scope(120.0):
        async with client._open_connection("https://rt.example", "tok"):
            pass
    with stream_timeout_scope(600.0):
        async with client._open_connection("https://rt.example", "tok"):
            pass

    assert captured == [300.0, 300.0, 600.0]


async def test_raccoon_waf_403_annotation_classification_and_info_timing_log(caplog):
    # Classification: empty 403 or WAF diagnostic -> OTHER (not REQUEST)
    assert raccoon_events.classify_status(403, b"") is ErrKind.OTHER
    assert raccoon_events.classify_status(
        403, b"upstream WAF/edge blocked (x-tt-system-error=3)",
    ) is ErrKind.OTHER
    assert raccoon_events.classify_status(403, b'{"message":"forbidden"}') is ErrKind.REQUEST

    # _annotate_waf_403 branches
    resp_500 = httpx.Response(500, content=b"")
    assert _annotate_waf_403(resp_500, b"") == b""
    resp_403_body = httpx.Response(403, content=b'{"error":"denied"}')
    assert _annotate_waf_403(resp_403_body, b'{"error":"denied"}') == b'{"error":"denied"}'
    resp_403_waf = httpx.Response(
        403,
        content=b"",
        headers={"X-TT-System-Error": "3", "Proxy-Status": "9999999403061000"},
    )
    annotated = _annotate_waf_403(resp_403_waf, b"")
    assert b"x-tt-system-error=3" in annotated
    assert b"proxy-status=9999999403061000" in annotated
    assert b"PROVIDER_PROXIES" in annotated
    resp_403_plain = httpx.Response(403, content=b"")
    plain_annotated = _annotate_waf_403(resp_403_plain, b"")
    assert b"upstream WAF/edge blocked;" in plain_annotated

    # RaccoonClient.fetch_models converts empty 403 via _raccoon_json_or_raise
    transport = httpx.MockTransport(lambda _req: httpx.Response(
        403, content=b"", headers={"X-TT-System-Error": "3"},
    ))
    short = httpx.AsyncClient(transport=transport)
    rc = RaccoonClient(short_client=short)
    with pytest.raises(UpstreamHTTPError) as exc_info:
        await rc.fetch_models("tok")
    assert exc_info.value.status == 403
    assert exc_info.value.kind() is ErrKind.OTHER
    assert b"x-tt-system-error=3" in exc_info.value.body
    await short.aclose()

    # RaccoonProvider.stream_chat logs timing at INFO level
    class OneEventClient:
        async def stream_chat(self, _payload, _model, _token, device_id=""):
            yield Event(kind=EventKind.CONTENT, content="hi")

    provider = RaccoonProvider(client=OneEventClient())
    with caplog.at_level(logging.INFO, logger="src.provider.raccoon.client"):
        got = [e async for e in provider.stream_chat({"access_token": "tok"}, {}, "m1")]
    assert len(got) == 1
    assert any(
        rec.levelno == logging.INFO and "raccoon stream_chat timing model=m1" in rec.message
        for rec in caplog.records
    )
