"""Executed upstream failures retain their cause when the admission deadline expires."""
import asyncio

import httpx
import pytest

from src.engine.executor import NoHealthyCredential, _StreamTimeout
from tests.engine.test_account_admission import _engine, _request, _run, _Stats


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("elapsed", [60, 241])
@pytest.mark.parametrize("failure", ["first_event", "transport"])
async def test_executed_timeout_preserves_cause(memory_repo, monkeypatch, stream, elapsed, failure):
    stats = _Stats()
    exe, _, _, provider, _ = _engine(
        memory_repo, provider="miora", count=2, stats=stats,
        account_admission_timeout_seconds=60)
    clock = asyncio.get_running_loop().time
    origin = clock()
    offset = 0.0
    monkeypatch.setattr(exe, "_clock", lambda: origin + offset)
    monkeypatch.setattr(exe._account_queue, "_clock", lambda: origin + offset)
    original = provider.stream_chat_admitted

    async def slow_turn(admission, payload, model):
        nonlocal offset
        provider.error = (_StreamTimeout(240, "first_event") if failure == "first_event"
                          else httpx.ReadTimeout("upstream stalled"))
        provider.hold.set()
        try:
            async for event in original(admission, payload, model):
                yield event
        except (_StreamTimeout, httpx.ReadTimeout):
            offset = elapsed
            raise

    monkeypatch.setattr(provider, "stream_chat_admitted", slow_turn)
    code = "upstream_first_event_timeout" if failure == "first_event" else "upstream_timeout"
    if stream:
        result = await _run(exe, True, _request("miora"))
        assert b"account_queue_timeout" not in result
        if failure == "first_event":
            assert code.encode() in result
    else:
        with pytest.raises(NoHealthyCredential):
            await _run(exe, False, _request("miora"))
    assert len(provider.calls) == 1
    assert len(stats.rows) == 1 and stats.rows[0]["error_type"] == code
    assert stats.rows[0]["credential_id"] == provider.calls[0][1]
    assert exe._deps.inflight.total() == exe._account_queue.queued == 0
    assert not any(provider.running.values())


@pytest.mark.parametrize("stream", [False, True])
async def test_retry_before_admission_deadline_can_still_succeed(memory_repo, monkeypatch, stream):
    stats = _Stats()
    exe, _, _, provider, _ = _engine(
        memory_repo, provider="miora", count=2, stats=stats,
        account_admission_timeout_seconds=60)
    origin = asyncio.get_running_loop().time()
    offset = 0.0
    monkeypatch.setattr(exe, "_clock", lambda: origin + offset)
    monkeypatch.setattr(exe._account_queue, "_clock", lambda: origin + offset)
    original = provider.stream_chat_admitted
    provider.error = _StreamTimeout(10, "first_event")
    provider.hold.set()

    async def first_failure(admission, payload, model):
        nonlocal offset
        try:
            async for event in original(admission, payload, model):
                yield event
        except _StreamTimeout:
            offset = 59
            provider.error = None
            raise

    monkeypatch.setattr(provider, "stream_chat_admitted", first_failure)
    result = await _run(exe, stream, _request("miora"))
    if stream:
        assert b"[DONE]" in result and b'"error"' not in result
    assert len(provider.calls) == 2
    assert len(stats.rows) == 1 and stats.rows[0]["ok"]
    assert exe._deps.inflight.total() == exe._account_queue.queued == 0
    assert not any(provider.running.values())
