"""Raccoon arrival timing: numeric-only summaries, streaming and exact capacity cleanup."""

import asyncio
import json
import logging

import pytest

from src.provider.admission import DirectLifetime
from src.provider.base import Event, EventKind, Usage
from src.provider.raccoon import client as module
from src.tasks.pacer import Pacer

DATA = {"access_token": "PRIVATE_TOKEN", "uid": "PRIVATE_UID"}
PAYLOAD = {"messages": [{"role": "user", "content": "PRIVATE_PROMPT"}]}
TOOL = {"index": 0, "id": "PRIVATE_TOOL_ID",
        "function": {"name": "PRIVATE_TOOL_NAME", "arguments": "PRIVATE_ARGUMENTS"}}


class Client:
    def __init__(self, clock, schedule, *, end=0.8, error=None, block=False):
        self.clock = clock
        self.schedule = schedule
        self.end = end
        self.error = error
        self.block = block
        self.waiting = asyncio.Event()
        self.closed = 0
        self.visited = 0
        self.calls = 0

    async def stream_chat(self, *args, **kwargs):
        self.calls += 1
        started = self.clock[0]
        try:
            for at, event in self.schedule:
                self.clock[0] = started + at
                self.visited += 1
                yield event
            self.clock[0] = started + self.end
            if self.error is not None:
                raise self.error
            if self.block:
                self.waiting.set()
                await asyncio.Future()
        finally:
            self.closed += 1


class CountingPacer(Pacer):
    def __init__(self, clock):
        super().__init__(0, 0, allow_concurrent=True, strict_start_interval=True,
                         max_concurrency=1, now=lambda: clock[0])
        self.acquires = 0
        self.returns = 0

    def try_acquire(self, key=None):
        self.acquires += 1
        return super().try_acquire(key)

    def _release_lease(self, lease):
        self.returns += 1
        super()._release_lease(lease)

    async def wait_turn(self, key=None):
        pytest.fail("owned admission must not pace a second time")


class LegacyPacer:
    def __init__(self, clock):
        self.clock = clock
        self.waits = 0
        self.returns = 0

    async def wait_turn(self, key):
        assert key == DATA["uid"]
        self.waits += 1
        self.clock[0] += 5

    def release(self, key):
        assert key == DATA["uid"]
        self.returns += 1


async def open_stream(provider, mode):
    admission = None
    if mode == "admitted":
        admission = await provider.try_admit("cid", DATA, lifetime=DirectLifetime())
        assert admission is not None
        stream = provider.stream_chat_admitted(admission, PAYLOAD, "PRIVATE_MODEL")
    else:
        stream = provider.stream_chat(DATA, PAYLOAD, "PRIVATE_MODEL")
    return stream, admission


def setup(monkeypatch, caplog, mode, schedule, **kwargs):
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    caplog.set_level(logging.INFO, logger=module.__name__)
    client = Client(clock, schedule, **kwargs)
    pacer = LegacyPacer(clock) if mode == "legacy" else CountingPacer(clock)
    provider = module.RaccoonProvider(client=client, pacer=pacer)
    return provider, client, pacer


def summary(caplog):
    records = [record for record in caplog.records if "timing_summary" in record.msg]
    assert len(records) == 1
    result = json.loads(records[0].args[0])
    assert "PRIVATE_MODEL" not in records[0].args[0]
    assert all(value is None or type(value) in (int, float, bool)
               or value in {"completed", "incomplete", "error", "cancelled", "closed",
                            "upstream_start", "total_output_arrival"}
               for value in result.values())
    for secret in ("PRIVATE_TOKEN", "PRIVATE_UID", "PRIVATE_PROMPT",
                   "PRIVATE_TOOL_ID", "PRIVATE_TOOL_NAME", "PRIVATE_ARGUMENTS",
                   "PRIVATE_CONTENT", "PRIVATE_REASONING", "PRIVATE_ERROR"):
        assert secret not in caplog.text
    return result


@pytest.mark.parametrize("mode", ["admitted", "direct", "legacy"])
async def test_first_event_is_not_progress_and_all_modes_share_numeric_summary(
    monkeypatch, caplog, mode,
):
    schedule = [
        (.01, Event(EventKind.USAGE, usage=Usage(output_tokens=1))),
        (.02, Event(EventKind.FINISH, finish_reason="stop")),
        (.03, Event(EventKind.CONTENT, content="")),
        (.04, Event(EventKind.REASONING, content="")),
        (.05, Event(EventKind.TOOL_CALLS, tool_calls=[None, {},
               {"function": {"name": "", "arguments": "{}"}}])),
        (.06, Event(EventKind.TOOL_CALLS)),
        (.07, Event(EventKind.TOOL_CALLS, tool_calls=[])),
        (.1, Event(EventKind.REASONING, content="PRIVATE_REASONING")),
        (.2, Event(EventKind.CONTENT, content="PRIVATE_CONTENT")),
        (.3, Event(EventKind.TOOL_CALLS, tool_calls=[TOOL])),
        (.4, Event(EventKind.TOOL_CALLS, tool_calls=[{"function": {"arguments": "part"}}])),
        (.5, Event(EventKind.CONTENT, content="PRIVATE_CONTENT")),
        (.6, Event(EventKind.USAGE, usage=Usage(output_tokens=20, reasoning_tokens=7))),
        (.7, Event(EventKind.FINISH, finish_reason="stop")),
    ]
    provider, client, pacer = setup(monkeypatch, caplog, mode, schedule)
    stream, admission = await open_stream(provider, mode)
    try:
        events = [event async for event in stream]
    finally:
        if admission is not None:
            admission.release()
    assert all(actual is expected for actual, (_, expected) in zip(events, schedule, strict=True))
    result = summary(caplog)
    assert result == {
        "outcome": "completed", "timing_origin": "upstream_start",
        "rate_scope": "total_output_arrival", "upstream_ttfb_ms": 10,
        "first_progress_ms": 100, "first_content_ms": 200, "first_tool_ms": 300,
        "stream_elapsed_ms": 800, "arrival_window_ms": 400,
        "usage_reported": True, "usage_complete": True, "output_tokens": 20,
        "reasoning_known": True, "reasoning_tokens": 7, "total_observed_tps": 50,
    }
    first_logs = [record for record in caplog.records if "timing model=" in record.msg]
    assert len(first_logs) == 1
    if mode == "legacy":
        assert first_logs[0].args == ("PRIVATE_MODEL", 5000, 10)
        assert "pacer_wait_ms=5000 upstream_ttfb_ms=10" in first_logs[0].getMessage()
    else:
        assert first_logs[0].args == ("PRIVATE_MODEL", 10)
        assert "pacer_wait_ms" not in first_logs[0].getMessage()
    assert "raccoon stream_chat timing model=PRIVATE_MODEL" in first_logs[0].getMessage()
    assert client.calls == client.closed == pacer.returns == 1
    if mode == "legacy":
        assert pacer.waits == 1
    else:
        assert pacer.acquires == 1 and pacer.running(DATA["uid"]) == 0


@pytest.mark.parametrize("case,window,reported,complete,tps,outcome", [
    ("missing", 400, False, False, None, "completed"),
    ("empty_usage", 400, True, False, None, "completed"),
    ("no_progress", None, True, True, None, "completed"),
    ("single", 0, True, True, None, "completed"),
    ("short", 99, True, True, None, "completed"),
    ("boundary", 200, True, True, 100, "completed"),
    ("early_usage", 400, True, False, None, "completed"),
    ("incomplete", 400, True, False, None, "incomplete"),
    ("early_finish", 400, True, False, None, "incomplete"),
    ("error_event", 400, True, False, None, "error"),
])
async def test_rates_require_complete_usage_and_measurable_progress_arrival_window(
    monkeypatch, caplog, case, window, reported, complete, tps, outcome,
):
    progress = [] if case == "no_progress" else [(.1, Event(EventKind.CONTENT, content="x"))]
    if case not in {"no_progress", "single"}:
        last = .199 if case == "short" else (.3 if case == "boundary" else .5)
        progress.append((last, Event(EventKind.CONTENT, content="x")))
    schedule = progress
    if case == "early_finish":
        schedule = [(.05, Event(EventKind.FINISH, finish_reason="stop")), *schedule]
    if case == "early_usage":
        schedule = [(.05, Event(EventKind.USAGE, usage=Usage(output_tokens=20))), *schedule]
    elif case != "missing":
        schedule.extend([
            (.6, Event(EventKind.USAGE)),
            (.65, Event(EventKind.USAGE, usage=Usage(
                output_tokens=None if case == "empty_usage" else 20))),
        ])
    if case == "error_event":
        schedule.append((.67, Event(EventKind.ERROR, error_message="PRIVATE_ERROR")))
    if case not in {"incomplete", "early_finish"}:
        schedule.append((.7, Event(EventKind.FINISH, finish_reason="stop")))
    provider, client, pacer = setup(monkeypatch, caplog, "direct", schedule)
    assert len([event async for event in provider.stream_chat(DATA, PAYLOAD, "PRIVATE_MODEL")
                ]) == len(schedule)
    result = summary(caplog)
    assert result["outcome"] == outcome and result["arrival_window_ms"] == window
    assert result["usage_reported"] is reported and result["usage_complete"] is complete
    assert result["total_observed_tps"] == tps
    assert not result["reasoning_known"] and result["reasoning_tokens"] is None
    assert "content_tps" not in result and "decode_tps" not in result
    if case in {"missing", "empty_usage"}:
        assert result["output_tokens"] is None
    else:
        assert result["output_tokens"] == 20
    assert client.closed == pacer.returns == 1 and pacer.running(DATA["uid"]) == 0


@pytest.mark.parametrize("mode", ["admitted", "direct", "legacy"])
@pytest.mark.parametrize("exit_kind", ["exception", "cancel", "close"])
async def test_every_failed_or_closed_stream_reports_once_without_success_and_exact_cleanup(
    monkeypatch, caplog, mode, exit_kind,
):
    schedule = [(.1, Event(EventKind.CONTENT, content="PRIVATE_CONTENT")),
                (.4, Event(EventKind.CONTENT, content="PRIVATE_CONTENT"))]
    provider, client, pacer = setup(
        monkeypatch, caplog, mode, schedule,
        error=RuntimeError("PRIVATE_ERROR") if exit_kind == "exception" else None,
        block=exit_kind == "cancel",
    )
    stream, admission = await open_stream(provider, mode)
    try:
        assert (await anext(stream)) is schedule[0][1]
        assert client.visited == 1 and client.closed == 0
        if exit_kind == "close":
            await stream.aclose()
        elif exit_kind == "exception":
            with pytest.raises(RuntimeError, match="PRIVATE_ERROR"):
                [event async for event in stream]
        else:
            assert (await anext(stream)) is schedule[1][1]
            pending = asyncio.create_task(anext(stream))
            await client.waiting.wait()
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        if admission is not None:
            assert pacer.running(DATA["uid"]) == 1
            assert not admission._started
        result = summary(caplog)
        assert result["outcome"] == {"exception": "error", "cancel": "cancelled",
                                     "close": "closed"}[exit_kind]
        assert not result["usage_complete"] and result["total_observed_tps"] is None
    finally:
        await stream.aclose()
        if admission is not None:
            admission.release()
    assert client.closed == pacer.returns == 1
    if mode == "legacy":
        assert pacer.waits == 1
    else:
        assert pacer.acquires == 1 and pacer.running(DATA["uid"]) == 0


async def test_empty_stream_reports_unknown_timings_and_zero_only_for_measured_elapsed(
    monkeypatch, caplog,
):
    provider, client, pacer = setup(monkeypatch, caplog, "direct", [], end=0)
    assert [event async for event in provider.stream_chat(DATA, PAYLOAD, "PRIVATE_MODEL")] == []
    result = summary(caplog)
    assert result["outcome"] == "incomplete" and result["stream_elapsed_ms"] == 0
    for key in ("upstream_ttfb_ms", "first_progress_ms", "first_content_ms", "first_tool_ms",
                "arrival_window_ms", "output_tokens", "reasoning_tokens", "total_observed_tps"):
        assert result[key] is None
    assert not result["usage_reported"] and not result["reasoning_known"]
    assert client.closed == pacer.returns == 1


async def test_upstream_reported_zero_tokens_and_reasoning_are_known_not_missing(
    monkeypatch, caplog,
):
    schedule = [(.1, Event(EventKind.REASONING, content="thought")),
                (.4, Event(EventKind.REASONING, content="thought")),
                (.6, Event(EventKind.USAGE, usage=Usage(output_tokens=0, reasoning_tokens=0))),
                (.7, Event(EventKind.FINISH, finish_reason="stop"))]
    provider, _, _ = setup(monkeypatch, caplog, "direct", schedule)
    [event async for event in provider.stream_chat(DATA, PAYLOAD, "PRIVATE_MODEL")]
    result = summary(caplog)
    assert result["first_progress_ms"] == 100 and result["first_content_ms"] is None
    assert all(result[key] == 0 for key in (
        "output_tokens", "reasoning_tokens", "total_observed_tps"))
    assert result["usage_reported"] and result["reasoning_known"] and result["usage_complete"]


async def test_valid_tool_only_progress_does_not_claim_content_or_reasoning(monkeypatch, caplog):
    schedule = [(.05, Event(EventKind.TOOL_CALLS, tool_calls=[{}])),
                (.1, Event(EventKind.TOOL_CALLS, tool_calls=[TOOL])),
                (.4, Event(EventKind.TOOL_CALLS, tool_calls=[TOOL])),
                (.6, Event(EventKind.USAGE, usage=Usage(output_tokens=12))),
                (.7, Event(EventKind.FINISH, finish_reason="tool_calls"))]
    provider, client, pacer = setup(monkeypatch, caplog, "direct", schedule)
    assert len([event async for event in provider.stream_chat(DATA, PAYLOAD, "PRIVATE_MODEL")
                ]) == len(schedule)
    result = summary(caplog)
    assert result["first_progress_ms"] == result["first_tool_ms"] == 100
    assert result["first_content_ms"] is None and not result["reasoning_known"]
    assert result["arrival_window_ms"] == 300 and result["total_observed_tps"] == 40
    assert client.closed == pacer.returns == 1 and pacer.running(DATA["uid"]) == 0


@pytest.mark.parametrize("model", ["PRIVATE_TOKEN\nPRIVATE_UID", "秘密", "", "x" * 129])
async def test_compatibility_model_log_rejects_unsafe_identifiers_without_changing_stream(
    monkeypatch, caplog, model,
):
    schedule = [(.1, Event(EventKind.CONTENT, content="PRIVATE_CONTENT")),
                (.7, Event(EventKind.FINISH, finish_reason="stop"))]
    provider, client, pacer = setup(monkeypatch, caplog, "direct", schedule)
    assert len([event async for event in provider.stream_chat(DATA, PAYLOAD, model)]) == 2
    result = summary(caplog)
    first_logs = [record for record in caplog.records if "timing model=" in record.msg]
    assert len(first_logs) == 1 and first_logs[0].args == ("invalid_model", 100)
    assert "pacer_wait_ms" not in first_logs[0].getMessage()
    if model:
        assert model not in caplog.text
    assert result["outcome"] == "completed" and client.closed == pacer.returns == 1
