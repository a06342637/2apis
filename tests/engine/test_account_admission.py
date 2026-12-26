"""Account opportunities and executor reservations use only in-memory upstreams."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace

import pytest

from src.compat.openai.request import InvalidRequest, parse_chat_request
from src.engine.admission import AccountAdmissionQueue, AccountQueueFull, AccountQueueTimeout
from src.engine.affinity import ConversationAffinity
from src.engine.executor import Executor, ExecutorDeps, NoHealthyCredential, _failure_type
from src.engine.half_open import HalfOpenGuard
from src.engine.inflight import InflightGuard, InflightTracker, RequestLifetime
from src.engine.model_resolver import ModelTarget
from src.engine.scheduler import Scheduler
from src.provider.admission import ProviderAdmission, Readiness
from src.provider.base import Event, EventKind, Model, UpstreamAccessDenied
from src.request_context import get_credential_id


async def _flush() -> None:
    # Yield to scheduled tasks without timing or polling their state.
    for _ in range(15):
        await asyncio.sleep(0)


def _request(provider="raccoon", session=None, **values):
    raw = {"model": "chat@" + provider, "messages": [{"role": "user", "content": "hi"}],
           **values}
    if session is not None:
        raw["conversation_id"] = session
    return parse_chat_request(raw)


async def _run(executor, stream=False, request=None, **scope):
    request = request or _request()
    if stream:
        return b"".join([frame async for frame in executor.stream_guarded(request, **scope)])
    return await executor.complete(request, **scope)


class _Accounts:
    def __init__(self, provider="raccoon", limit=2):
        self.id = provider
        self.limit = limit
        self.running = Counter()
        self.peak = Counter()
        self.admissions = []
        self.calls = []
        self.closed = []
        self.hold = asyncio.Event()
        self.ready = asyncio.Event()
        self.target_calls = 1
        self.error = None
        self.rounds = 0
        self.reject_once = False
        self.admit_calls = 0

    def readiness_for(self, cid, load_data):
        data = load_data(cid)
        if data is None:
            return Readiness("", 0, None, "missing")
        uid = data["uid"]
        running = self.running[uid]
        return Readiness(uid, running, None if running >= self.limit else 0)

    def validate_admission_payload(self, payload):
        if payload.get("reasoning_effort") == "bad":
            raise InvalidRequest("invalid reasoning effort")

    async def try_admit(self, cid, data, *, lifetime):
        self.admit_calls += 1
        if self.reject_once:
            self.reject_once = False
            return None
        uid = data["uid"]
        if self.running[uid] >= self.limit:
            return None
        self.running[uid] += 1
        self.peak[uid] = max(self.peak[uid], self.running[uid])
        admission = ProviderAdmission(self.id, uid, data, lifetime)
        def release():
            assert uid in self.closed or not admission._started
            self.running[uid] -= 1
        admission.add_gate(release)
        self.admissions.append(admission)
        return admission

    async def stream_chat_admitted(self, admission, payload, model):
        admission.claim()
        uid = admission.capacity_key
        self.calls.append((uid, get_credential_id(), payload, model))
        if len(self.calls) >= self.target_calls:
            self.ready.set()
        try:
            await self.hold.wait()
            if self.error is not None:
                raise self.error
            yield Event(kind=EventKind.CONTENT, content=uid)
            self.rounds += 1
            yield Event(kind=EventKind.FINISH,
                        finish_reason="length" if self.rounds == 1 else "stop")
        finally:
            self.closed.append(uid)
            admission.finish_stream()

    async def stream_chat(self, *_args):
        # This is a legacy-provider regression sentinel; admitted path must not call it.
        raise AssertionError("double admission via legacy stream_chat")
        yield


class _Stats:
    def __init__(self):
        self.rows = []

    def record(self, **fields):
        self.rows.append(fields)


def _engine(memory_repo, *, count=1, provider="raccoon", limit=2, **deps):
    credentials, db = memory_repo
    accounts = _Accounts(provider, limit)
    ids = [credentials.add(provider=provider, credential_data={"uid": str(i)})
           for i in range(count)]
    executor = Executor(ExecutorDeps(
        providers={provider: accounts}, credentials=credentials, scheduler=Scheduler(),
        default_model="chat", inflight=InflightGuard(lambda: 0), **deps))
    return executor, credentials, db, accounts, ids


async def test_queue_immediate_and_disabled_waiting():
    queue = AccountAdmissionQueue(0, 0)
    async def ready():
        return "ready"
    async def busy():
        return None
    assert await queue.acquire(ready, key_id="key", pool=frozenset({"a"}), model="m") == "ready"
    with pytest.raises(AccountQueueTimeout):
        await queue.acquire(busy, key_id="key", pool=frozenset({"a"}), model="m")
    assert queue.queued == 0
    queue = AccountAdmissionQueue(10, 0)
    with pytest.raises(AccountQueueFull):
        await queue.acquire(busy, key_id="key", pool=frozenset({"a"}), model="m")
    assert queue.queued == 0


async def test_queue_cap_cancel_and_disjoint_pool_not_head_of_line():
    queue = AccountAdmissionQueue(10, 1)
    async def busy():
        return None
    async def ready():
        return "ready"
    task = asyncio.create_task(queue.acquire(
        busy, key_id="key", pool=frozenset({"a"}), model="m"))
    await _flush()
    assert queue.queued == 1
    assert await queue.acquire(ready, key_id="key", pool=frozenset({"b"}), model="m") == "ready"
    with pytest.raises(AccountQueueFull):
        await queue.acquire(busy, key_id="other", pool=frozenset({"a"}), model="m")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert queue.queued == 0
    queue.notify()


@pytest.mark.parametrize("sessions,expected", [
    (["a", "a", "a", "b", "c", "b"], [0, 3, 4, 1, 5, 2]),
    ([None, None, None], [0, 1, 2]),
])
async def test_queue_explicit_session_turns_and_anonymous_fifo(sessions, expected):
    queue = AccountAdmissionQueue(10, 32)
    available = False
    order = []
    async def request(index, session):
        async def acquire():
            if available:
                order.append(index)
                return index
            return None
        return await queue.acquire(acquire, key_id="key", pool=frozenset({"a"}),
                                   model="m", session_id=session)
    tasks = [asyncio.create_task(request(index, session)) for index, session in enumerate(sessions)]
    await _flush()
    assert queue.queued == len(tasks)
    available = True
    queue.notify()
    await asyncio.gather(*tasks)
    assert order == expected


async def test_queue_absolute_clock_deadline_does_not_extend_on_wake():
    now = [0.0]
    queue = AccountAdmissionQueue(60, 32, clock=lambda: now[0])
    calls = 0
    async def busy():
        nonlocal calls
        calls += 1
        return None
    task = asyncio.create_task(queue.acquire(
        busy, key_id=None, pool=frozenset({"a"}), model="m", deadline=3,
        wait_hint=lambda: 2))
    await _flush()
    now[0] = 2
    queue.notify()
    await _flush()
    assert calls == 2 and not task.done()
    now[0] = 3
    queue.notify()
    with pytest.raises(AccountQueueTimeout):
        await task
    assert calls == 2 and queue.queued == 0


async def test_queue_fallback_window_and_exception_cleanup():
    queue = AccountAdmissionQueue(1, 32)
    calls = 0
    async def delayed():
        nonlocal calls
        calls += 1
        return "ok" if calls == 2 else None
    assert await queue.acquire(delayed, key_id=None, pool=frozenset({"a"}), model="m",
                               wait_hint=lambda: .01) == "ok"
    assert calls == 2 and queue.queued == 0
    async def error():
        raise RuntimeError("failed")
    with pytest.raises(RuntimeError, match="failed"):
        await queue.acquire(error, key_id=None, pool=frozenset({"a"}), model="m")
    assert queue.queued == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("count", [8, 12])
async def test_three_sessions_use_legal_identity_pool(memory_repo, stream, count):
    executor, _credentials, _db, provider, ids = _engine(memory_repo, count=count)
    provider.target_calls = count * 2
    tasks = [asyncio.create_task(_run(executor, stream, _request(session=str(i % 3))))
             for i in range(count * 2)]
    try:
        await asyncio.wait_for(provider.ready.wait(), 2)
        assert len(provider.calls) == count * 2
        assert set(provider.peak.values()) == {2}
        assert executor._deps.inflight.total() == count * 2
        assert executor._account_queue.queued == 0
    finally:
        provider.hold.set()
        await asyncio.gather(*tasks)
    assert executor._deps.inflight.total() == 0
    assert not any(provider.running.values())
    assert all(admission.released and admission.lifetime.closed
               for admission in provider.admissions)
    assert {call[1] for call in provider.calls} == set(ids)


@pytest.mark.parametrize("stream", [False, True])
async def test_identity_aliases_wait_without_execution_or_probe(memory_repo, stream):
    guard = HalfOpenGuard()
    executor, credentials, db, provider, ids = _engine(memory_repo, half_open=guard)
    alias = credentials.add(provider="raccoon", credential_data={"uid": "0"})
    ids.append(alias)
    db.connect().execute("UPDATE credentials SET cooling_until=1")
    first = asyncio.create_task(_run(executor, stream))
    await asyncio.wait_for(provider.ready.wait(), 2)
    second = asyncio.create_task(_run(executor, stream))
    await _flush()
    # Same CID is half-open; the alias can use its own probe but identity cap stays two.
    assert len(provider.calls) == 2
    third = asyncio.create_task(_run(executor, stream))
    await _flush()
    assert executor._account_queue.queued == 1
    assert executor._deps.inflight.total() == 2
    assert len(provider.admissions) >= 2
    third.cancel()
    with pytest.raises(asyncio.CancelledError):
        await third
    assert executor._deps.inflight.total() == 2
    provider.hold.set()
    await asyncio.gather(first, second)
    assert provider.peak["0"] == 2 and executor._deps.inflight.total() == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_local_queue_error_recorded_once_no_cooldown(memory_repo, stream):
    stats = _Stats()
    executor, credentials, _db, provider, _ids = _engine(
        memory_repo, limit=1, stats=stats, account_admission_timeout_seconds=0)
    first = asyncio.create_task(_run(executor, stream))
    await asyncio.wait_for(provider.ready.wait(), 2)
    try:
        if stream:
            result = await _run(executor, stream)
            assert b"account_queue_timeout" in result
        else:
            with pytest.raises(AccountQueueTimeout):
                await _run(executor)
        assert len(stats.rows) == 1 and stats.rows[0]["error_type"] == "account_queue_timeout"
        assert stats.rows[0]["credential_id"] is None
        assert credentials.candidates()[0].cooling_until is None
        assert len(provider.calls) == 1 and executor._deps.inflight.total() == 1
    finally:
        provider.hold.set()
        await first


@pytest.mark.parametrize("stream", [False, True])
async def test_content_validation_precedes_busy_queue(memory_repo, stream):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    provider.running["0"] = 2
    if stream:
        result = await _run(executor, stream, _request(reasoning_effort="bad"))
        assert b"invalid_request" in result
    else:
        with pytest.raises(InvalidRequest, match="reasoning"):
            await _run(executor, stream, _request(reasoning_effort="bad"))
    assert provider.admit_calls == 0 and executor._account_queue.queued == 0
    assert executor._deps.inflight.total() == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_admission_competition_is_not_an_upstream_attempt(memory_repo, stream):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    provider.reject_once = True
    task = asyncio.create_task(_run(executor, stream))
    await _flush()
    assert executor._account_queue.queued == 1
    assert executor._deps.inflight.total() == 0 and not provider.calls
    executor._account_queue.notify()
    await asyncio.wait_for(provider.ready.wait(), 2)
    assert provider.admit_calls == 2 and len(provider.calls) == 1
    provider.hold.set()
    await task


async def test_cancel_running_stream_closes_reader_before_precise_release(memory_repo):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    first = asyncio.create_task(_run(executor))
    await asyncio.wait_for(provider.ready.wait(), 2)
    second = asyncio.create_task(_run(executor))
    await _flush()
    assert executor._deps.inflight.total() == 2
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert executor._deps.inflight.total() == 1 and provider.running["0"] == 1
    provider.hold.set()
    await second
    assert executor._deps.inflight.total() == 0


async def test_long_stream_per_frame_tasks_keep_stable_owner(memory_repo):
    now = [0.0]
    tracker = InflightTracker(now=lambda: now[0])
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    executor._deps.inflight = InflightGuard(lambda: 0, tracker=tracker)
    provider.hold.set()
    source = executor.stream(_request())
    frame = await asyncio.create_task(anext(source))
    assert b"0" in frame and tracker.total() == 1
    now[0] = 1201
    assert tracker.total() == 1
    await asyncio.create_task(source.aclose())
    assert tracker.total() == 0
    assert provider.admissions[0].lifetime.closed


async def test_wait_refresh_only_original_allowed_accounts(memory_repo):
    executor, credentials, _db, provider, ids = _engine(memory_repo, limit=1)
    table = {ids[0]: {"chat": Model(id="chat")}}
    first = asyncio.create_task(_run(executor))
    await asyncio.wait_for(provider.ready.wait(), 2)
    task = asyncio.create_task(_run(executor, credential_ids=tuple(ids), credential_models=table))
    await _flush()
    assert executor._account_queue.queued == 1
    credentials.set_enabled(ids[0], False)
    credentials.add(provider="raccoon", credential_data={"uid": "new"})
    executor._account_queue.notify()
    with pytest.raises(NoHealthyCredential):
        await task
    assert len(provider.calls) == 1
    provider.hold.set()
    await first


async def test_wait_refresh_identity_edits_and_current_cooldown(memory_repo):
    executor, credentials, db, provider, ids = _engine(memory_repo, count=2, limit=1)
    provider.running.update({"0": 1, "1": 1})
    task = asyncio.create_task(_run(executor))
    await _flush()
    assert executor._account_queue.queued == 1
    db.connect().execute("UPDATE credentials SET cooling_until=9999999999 WHERE id=?", (ids[0],))
    credentials.save_credential_data(ids[1], {"uid": "new"})
    executor._account_queue.notify()
    await asyncio.wait_for(provider.ready.wait(), 2)
    assert provider.calls[0][0] == "new"
    provider.hold.set()
    await task
    assert provider.calls[0][1] == ids[1]


@pytest.mark.parametrize("stream", [False, True])
async def test_manual_pin_busy_waits_without_spill(memory_repo, stream):
    executor, credentials, _db, provider, ids = _engine(memory_repo, count=2, limit=1)
    credentials.set_pinned(ids[0])
    provider.running["0"] = 1
    task = asyncio.create_task(_run(executor, stream))
    await _flush()
    assert not provider.calls and executor._account_queue.queued == 1
    provider.running["0"] = 0
    executor._account_queue.notify()
    await asyncio.wait_for(provider.ready.wait(), 2)
    assert provider.calls[0][1] == ids[0]
    provider.hold.set()
    await task


async def test_sticky_spill_preserves_master_and_alias_not_idle(memory_repo):
    affinity = ConversationAffinity(ttl_seconds=3600)
    executor, credentials, _db, provider, ids = _engine(
        memory_repo, count=2, affinity=affinity, sticky_busy_spillover_enabled=True)
    alias = credentials.add(provider="raccoon", credential_data={"uid": "0"})
    req = _request(session="session")
    affinity.remember(req.raw, "unknown", ids[0])
    provider.running["0"] = 1
    provider.hold.set()
    await _run(executor, request=req)
    assert provider.calls[0][1] == ids[1]
    assert affinity.pin_for(req.raw, "unknown") == ids[0]
    with executor._request_scope("chat"):
        rows = credentials.candidates()
        same_identity = next(c for c in rows if c.credential_id == alias)
        assert executor._candidate_busy(same_identity)


async def test_continuation_reuses_admission_without_double_pacing(memory_repo):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo, max_auto_continues=1)
    provider.hold.set()
    await _run(executor)
    assert len(provider.admissions) == 1 and len(provider.calls) == 2
    assert provider.peak["0"] == 1 and provider.running["0"] == 0


async def test_source_creation_failure_releases_admission_and_owner(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    def broken(*_args, **_kwargs):
        raise RuntimeError("source failed")
    monkeypatch.setattr(executor, "_stream_source", broken)
    with pytest.raises(RuntimeError, match="source failed"):
        await _run(executor)
    assert provider.running["0"] == 0 and executor._deps.inflight.total() == 0
    assert provider.admissions[0].lifetime.closed


async def test_probe_reject_returns_admission_before_waiting(memory_repo):
    guard = HalfOpenGuard()
    executor, _credentials, db, provider, ids = _engine(memory_repo, half_open=guard)
    db.connect().execute("UPDATE credentials SET cooling_until=1")
    other = RequestLifetime()
    probe = guard.try_acquire((ids[0], ""), owner=other)
    task = asyncio.create_task(_run(executor))
    await _flush()
    assert executor._account_queue.queued == 1
    assert provider.running["0"] == 0 and executor._deps.inflight.total() == 0
    assert guard.acquired((ids[0], ""))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    probe.release()


async def test_global_inflight_reject_returns_real_admission(memory_repo):
    executor, _credentials, _db, provider, ids = _engine(memory_repo)
    guard = InflightGuard(lambda: 1)
    executor._deps.inflight = guard
    other = RequestLifetime()
    lease = guard.acquire(ids[0], owner=other)
    task = asyncio.create_task(_run(executor))
    await _flush()
    assert executor._account_queue.queued == 1
    assert provider.running["0"] == 0 and guard.total() == 1
    lease.release()
    executor._account_queue.notify()
    await asyncio.wait_for(provider.ready.wait(), 2)
    provider.hold.set()
    await task
    assert guard.total() == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_access_denied_is_never_replayed_across_accounts(memory_repo, stream):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo, count=2)
    provider.error = UpstreamAccessDenied("denied")
    provider.hold.set()
    if stream:
        result = await _run(executor, stream)
        assert b"upstream_access_denied" in result
    else:
        with pytest.raises(UpstreamAccessDenied):
            await _run(executor)
    assert len(provider.calls) == 1 and executor._deps.inflight.total() == 0


@pytest.mark.parametrize("error", [AccountQueueFull(), AccountQueueTimeout()])
def test_queue_failure_type_is_controlled(error):
    assert error.status_code == 503
    assert _failure_type(None, error) == error.error_code
    assert "uid" not in error.public_message


def test_readiness_excludes_nonmatching_or_tried_candidates(memory_repo):
    executor, credentials, _db, provider, ids = _engine(memory_repo, count=2)
    rows = credentials.candidates()
    provider.running["0"] = 2
    ready = executor._account_ready(rows, set(), None)
    assert [c.credential_id for c in ready] == [ids[1]]
    assert executor._account_ready(rows, set(ids), None) == rows
    provider.running["1"] = 2
    assert executor._account_ready(rows, set(), None) == rows
    recovering = replace(rows[0], cooling_until=1)
    target = ModelTarget("chat", ("raccoon",), forced=True)
    assert executor._half_open_key(recovering, target, 10) == (recovering.credential_id, "")


async def test_failed_admission_self_notification_never_busy_loops():
    queue = AccountAdmissionQueue(1, 32)
    calls = 0
    async def busy():
        nonlocal calls
        calls += 1
        queue.notify()  # Returning partial provider gates wakes observers too.
        return None
    task = asyncio.create_task(queue.acquire(
        busy, key_id="key", pool=frozenset({"a"}), model="m"))
    await _flush()
    assert calls == 1 and queue.queued == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("hint", [None, 0, -1, float("inf")])
async def test_queue_invalid_wait_hints_use_bounded_fallback(hint):
    queue = AccountAdmissionQueue(10, 32)
    calls = 0
    async def acquire():
        nonlocal calls
        calls += 1
        return "ok" if calls == 2 else None
    task = asyncio.create_task(queue.acquire(
        acquire, key_id="key", pool=frozenset({"a"}), model="m", wait_hint=lambda: hint))
    await _flush()
    assert calls == 1
    queue.notify()
    assert await task == "ok"


async def test_different_keys_and_models_have_independent_opportunities():
    queue = AccountAdmissionQueue(10, 32)
    async def busy():
        return None
    async def ready():
        return "ok"
    task = asyncio.create_task(queue.acquire(
        busy, key_id="a", pool=frozenset({"same"}), model="m"))
    await _flush()
    assert await queue.acquire(ready, key_id="b", pool=frozenset({"same"}), model="m") == "ok"
    assert await queue.acquire(ready, key_id="a", pool=frozenset({"same"}), model="other") == "ok"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_missing_ticket_is_an_available_opportunity():
    from src.engine.admission import _Ticket
    queue = AccountAdmissionQueue()
    assert queue._eligible(_Ticket(None, frozenset(), "m", None))


class _Legacy:
    def __init__(self, queue_once=False):
        self.calls = 0
        self.queue_once = queue_once

    async def stream_chat(self, _data, _payload, _model):
        self.calls += 1
        if self.queue_once and self.calls == 1:
            from src.provider.base import ErrKind
            yield Event(kind=EventKind.ERROR, error_kind=ErrKind.QUEUE,
                        retry_after_seconds=.001)
        else:
            yield Event(kind=EventKind.CONTENT, content="legacy")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")


def _legacy_engine(memory_repo, **deps):
    credentials, db = memory_repo
    cid = credentials.add(provider="trae", credential_data={"uid": "a"})
    provider = _Legacy()
    executor = Executor(ExecutorDeps(
        providers={"trae": provider}, credentials=credentials, scheduler=Scheduler(),
        default_model="chat", inflight=InflightGuard(lambda: 0), **deps))
    return executor, db, provider, cid


@pytest.mark.parametrize("stream", [False, True])
async def test_legacy_queue_restart_uses_precise_owner_without_hooks(memory_repo, stream):
    executor, db, provider, cid = _legacy_engine(memory_repo, half_open=HalfOpenGuard())
    provider.queue_once = True
    db.connect().execute("UPDATE credentials SET cooling_until=1")
    result = await _run(executor, stream, _request("trae"))
    assert provider.calls == 2
    assert executor._deps.inflight.total() == 0
    assert executor._deps.half_open.recovered((cid, ""))
    assert b"legacy" in result if stream else result["choices"][0]["message"]["content"] == "legacy"


async def test_legacy_pre_payload_error_drops_selected_probe(memory_repo, monkeypatch):
    guard = HalfOpenGuard()
    executor, db, _provider, cid = _legacy_engine(memory_repo, half_open=guard)
    db.connect().execute("UPDATE credentials SET cooling_until=1")
    def bad(*_args):
        raise InvalidRequest("invalid payload")
    monkeypatch.setattr(executor, "_execution_payload", bad)
    with pytest.raises(InvalidRequest):
        await _run(executor, request=_request("trae"))
    assert not guard.acquired((cid, "")) and executor._deps.inflight.total() == 0


def test_execution_lease_without_request_scope_and_legacy_blocked(memory_repo):
    executor, _db, _provider, cid = _legacy_engine(memory_repo)
    target = ModelTarget("chat", ("trae",), forced=True)
    handle = executor._execution_lease(cid, target, RequestLifetime())
    assert handle is not None
    handle.release()
    handle.release()
    assert executor._deps.inflight.total() == 0
    executor._deps.inflight = InflightGuard(lambda: 1)
    other = RequestLifetime()
    blocker = executor._deps.inflight.acquire(cid, owner=other)
    owner = RequestLifetime()
    assert executor._execution_lease(cid, target, owner) is None
    assert owner.closed and executor._deps.inflight.total() == 1
    blocker.release()


async def test_validator_is_optional_but_image_validation_is_not(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    provider.validate_admission_payload = None
    provider.hold.set()
    await _run(executor)
    monkeypatch.setattr(executor, "_unsupported_image_error",
                        lambda *_args: InvalidRequest("image"))
    with pytest.raises(InvalidRequest, match="image"):
        await _run(executor)
    assert len(provider.calls) == 1


@pytest.mark.parametrize("fail_iterator", [False, True])
async def test_pre_reader_failure_closes_actual_source_then_releases(memory_repo, monkeypatch,
                                                                   fail_iterator):
    import src.engine.executor as module
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    closed = []
    class Source:
        def __aiter__(self):
            if fail_iterator:
                raise RuntimeError("iterator")
            return self

        async def aclose(self):
            assert provider.running["0"] == 1
            closed.append(True)
    monkeypatch.setattr(executor, "_stream_source", lambda *_args, **_kwargs: Source())
    def bad_reader(_source):
        raise RuntimeError("reader")
    monkeypatch.setattr(module, "_TimedReader", bad_reader)
    with pytest.raises(RuntimeError, match="iterator|reader"):
        await _run(executor)
    assert closed == [True]
    assert provider.running["0"] == 0 and executor._deps.inflight.total() == 0


async def test_cancel_after_admission_before_reader_releases_all_tokens(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    async def cancelled(*_args):
        raise asyncio.CancelledError()
    monkeypatch.setattr(executor, "_open_execution", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await _run(executor)
    assert provider.running["0"] == 0 and executor._deps.inflight.total() == 0
    assert provider.admissions[0].lifetime.closed


async def test_missing_current_credential_is_not_queued_or_attempted(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    monkeypatch.setattr(executor, "_safe_credential_data", lambda _cid: None)
    with pytest.raises(NoHealthyCredential):
        await _run(executor)
    assert not provider.calls and provider.admit_calls == 0
    assert executor._account_queue.queued == 0


async def test_no_halfopen_candidate_waits_without_busy_loop(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    monkeypatch.setattr(executor, "_choose", lambda *_args, **_kwargs: None)
    task = asyncio.create_task(_run(executor))
    await _flush()
    assert executor._account_queue.queued == 1 and not provider.calls
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_finite_readiness_window_is_used_as_wait_hint(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    provider.reject_once = True
    original = provider.readiness_for
    monkeypatch.setattr(provider, "readiness_for", lambda cid, load:
                        replace(original(cid, load), wait_seconds=.01))
    provider.hold.set()
    await _run(executor)
    assert len(provider.calls) == 1 and provider.admit_calls == 2


@pytest.mark.parametrize("action", ["delete", "disable", "model"])
async def test_wait_freshness_removal_and_model_scope(memory_repo, action):
    executor, credentials, db, provider, ids = _engine(memory_repo, limit=1)
    provider.running["0"] = 1
    task = asyncio.create_task(_run(executor, credential_ids=tuple(ids),
                                   credential_models={ids[0]: {"chat": Model(id="chat")}}))
    await _flush()
    if action == "delete":
        credentials.delete(ids[0])
    elif action == "disable":
        db.connect().execute("UPDATE credentials SET disabled=1 WHERE id=?", (ids[0],))
    else:
        db.connect().execute("UPDATE credentials SET allowed_models='other' WHERE id=?", (ids[0],))
    executor._account_queue.notify()
    with pytest.raises(NoHealthyCredential):
        await task
    assert not provider.calls and executor._account_queue.queued == 0


async def test_queue_full_is_recorded_once_without_fallback(memory_repo):
    stats = _Stats()
    executor, _credentials, _db, provider, _ids = _engine(
        memory_repo, limit=1, stats=stats, account_admission_max_queued_requests=0)
    provider.running["0"] = 1
    with pytest.raises(AccountQueueFull):
        await _run(executor)
    assert len(stats.rows) == 1 and stats.rows[0]["error_type"] == "account_queue_full"
    assert provider.admit_calls == 1 and not provider.calls


async def test_suspending_admission_callback_has_absolute_timeout_and_cleanup():
    queue = AccountAdmissionQueue(.01, 32)
    closed = []
    async def blocked():
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    with pytest.raises(AccountQueueTimeout):
        await queue.acquire(blocked, key_id=None, pool=frozenset({"a"}), model="m")
    assert closed == [True] and queue.queued == 0
    async def upstream_timeout():
        raise TimeoutError("callback timeout")
    with pytest.raises(TimeoutError, match="callback timeout"):
        await queue.acquire(upstream_timeout, key_id=None, pool=frozenset({"a"}), model="m")
    assert queue.queued == 0


@pytest.mark.parametrize("action", ["disable", "model", "provider"])
async def test_fairness_wait_refreshes_before_first_real_callback(memory_repo, action):
    executor, credentials, db, provider, ids = _engine(memory_repo)
    async def busy():
        return None
    blocker = asyncio.create_task(executor._account_queue.acquire(
        busy, key_id=None, pool=frozenset(ids), model="chat"))
    await _flush()
    request = asyncio.create_task(_run(executor))
    await _flush()
    assert executor._account_queue.queued == 2 and provider.admit_calls == 0
    if action == "disable":
        credentials.set_enabled(ids[0], False)
    elif action == "model":
        db.connect().execute("UPDATE credentials SET allowed_models='other' WHERE id=?", (ids[0],))
    else:
        db.connect().execute("UPDATE credentials SET provider='miora' WHERE id=?", (ids[0],))
    blocker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocker
    with pytest.raises(NoHealthyCredential):
        await request
    assert not provider.calls and provider.admit_calls == 0


async def test_separate_source_and_iterator_both_closed_on_early_failure(memory_repo, monkeypatch):
    import src.engine.executor as module
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    closed = []
    class Iterator:
        async def aclose(self):
            assert provider.running["0"] == 1
            closed.append("iterator")
    class Source:
        def __aiter__(self):
            return Iterator()

        async def aclose(self):
            assert provider.running["0"] == 1
            closed.append("source")
    monkeypatch.setattr(executor, "_stream_source", lambda *_args, **_kwargs: Source())
    def bad_reader(_source):
        raise RuntimeError("reader")
    monkeypatch.setattr(module, "_TimedReader", bad_reader)
    with pytest.raises(RuntimeError, match="reader"):
        await _run(executor)
    assert closed == ["iterator", "source"] and provider.running["0"] == 0


async def test_separate_source_is_retained_until_normal_reader_close(memory_repo, monkeypatch):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    closed = []
    class Source:
        def __aiter__(self):
            async def events():
                try:
                    yield Event(kind=EventKind.CONTENT, content="ok")
                    yield Event(kind=EventKind.FINISH, finish_reason="stop")
                finally:
                    assert provider.running["0"] == 1
                    closed.append("iterator")
            return events()

        async def aclose(self):
            assert provider.running["0"] == 1
            closed.append("source")
    monkeypatch.setattr(executor, "_stream_source", lambda *_args, **_kwargs: Source())
    await _run(executor)
    assert closed == ["iterator", "source"] and provider.running["0"] == 0


@pytest.mark.parametrize("failure", ["inflight", "probe", "admission"])
def test_execution_release_attempts_all_owned_handles_even_on_error(failure):
    from src.engine.executor import _ExecutionLease
    released = []
    class Token:
        def __init__(self, name):
            self.name = name

        def release(self):
            released.append(self.name)
            if self.name == failure:
                raise RuntimeError(failure)
    lifetime = RequestLifetime()
    lease = _ExecutionLease(lifetime, Token("inflight"), Token("probe"), Token("admission"))
    with pytest.raises(RuntimeError, match=failure):
        lease.release()
    assert released == ["inflight", "probe", "admission"] and lifetime.closed
    lease.release()
    assert len(released) == 3


async def test_expired_original_deadline_does_not_grant_a_new_attempt():
    queue = AccountAdmissionQueue(60, 32, clock=lambda: 100)
    calls = []
    async def ready():
        calls.append(True)
        return "ready"
    with pytest.raises(AccountQueueTimeout):
        await queue.acquire(ready, key_id=None, pool=frozenset({"a"}), model="m", deadline=99)
    assert not calls and queue.queued == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_queue_terminal_does_not_duplicate_previously_attributed_attempt(memory_repo, stream):
    from src.provider.base import ErrKind
    stats = _Stats()
    executor, _credentials, _db, provider, _ids = _engine(
        memory_repo, count=2, stats=stats, account_admission_timeout_seconds=0)
    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD
    provider.error = Dead("dead session")
    provider.running["1"] = 2
    provider.hold.set()
    if stream:
        result = await _run(executor, stream)
        assert b"account_queue_timeout" in result
    else:
        with pytest.raises(AccountQueueTimeout):
            await _run(executor)
    assert len(provider.calls) == 1
    assert len(stats.rows) == 1 and stats.rows[0]["error_type"] == "credential_unavailable"


async def test_mixed_pool_keeps_legacy_stream_path_when_it_is_ready(memory_repo):
    executor, credentials, _db, provider, _ids = _engine(memory_repo)
    legacy = _Legacy()
    executor._deps.providers["trae"] = legacy
    credentials.add(provider="trae", credential_data={"uid": "other"})
    provider.running["0"] = 2
    req = parse_chat_request({"model": "chat", "messages": [{"role": "user", "content": "hi"}]})
    result = await _run(executor, request=req)
    assert result["choices"][0]["message"]["content"] == "legacy"
    assert not provider.admissions and executor._deps.inflight.total() == 0


async def test_sticky_without_spill_waits_for_its_actual_identity(memory_repo):
    affinity = ConversationAffinity(ttl_seconds=3600)
    executor, _credentials, _db, provider, ids = _engine(
        memory_repo, count=2, affinity=affinity, sticky_busy_spillover_enabled=False)
    req = _request(session="session")
    affinity.remember(req.raw, "unknown", ids[0])
    provider.running["0"] = 2
    task = asyncio.create_task(_run(executor, request=req))
    await _flush()
    assert executor._account_queue.queued == 1 and not provider.calls
    provider.running["0"] = 0
    executor._account_queue.notify()
    await asyncio.wait_for(provider.ready.wait(), 2)
    provider.hold.set()
    await task
    assert provider.calls[0][1] == ids[0]


@pytest.mark.parametrize("stream", [False, True])
async def test_new_admission_queue_restart_is_still_same_account(memory_repo, stream):
    from src.provider.base import ErrKind
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    calls = []
    async def queued(admission, _payload, _model):
        admission.claim()
        try:
            calls.append(admission.capacity_key)
            if len(calls) == 1:
                yield Event(kind=EventKind.ERROR, error_kind=ErrKind.QUEUE,
                            retry_after_seconds=.001)
            else:
                yield Event(kind=EventKind.CONTENT, content="ok")
                yield Event(kind=EventKind.FINISH, finish_reason="stop")
        finally:
            admission.finish_stream()
    provider.stream_chat_admitted = queued
    await _run(executor, stream)
    assert calls == ["0", "0"] and len(provider.admissions) == 2
    assert provider.running["0"] == 0 and executor._deps.inflight.total() == 0


async def test_legacy_selected_but_global_guard_later_blocks_is_clean(memory_repo, monkeypatch):
    executor, _db, _provider, cid = _legacy_engine(memory_repo)
    async def pick(*_args, **_kwargs):
        return cid, {"uid": "a"}
    monkeypatch.setattr(executor, "_pick", pick)
    monkeypatch.setattr(executor, "_execution_lease", lambda *_args: None)
    with pytest.raises(NoHealthyCredential):
        await _run(executor, request=_request("trae"))
    assert executor._deps.inflight.total() == 0


async def test_missing_legacy_queue_pin_falls_back_to_remaining_original_pool(memory_repo):
    from src.compat.openai.response import StreamTranslator
    from src.engine.executor import _StreamState
    executor, _db, provider, _cid = _legacy_engine(memory_repo)
    req = _request("trae")
    target = ModelTarget("chat", ("trae",), forced=True)
    state = _StreamState(StreamTranslator("chat"), 0, "unknown")
    with executor._request_scope("chat"):
        prepared = await executor._prepare_execution(
            req, target, set(), None, state, effort_cap=None,
            pinned=("missing", {}), prefer_native_tools=False)
        assert prepared is not None
        await prepared.reader.aclose()
        prepared.lease.release()
    assert provider.calls == 0 and executor._deps.inflight.total() == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_new_hooks_preserve_one_short_cooldown_wait(memory_repo, monkeypatch, stream):
    import src.engine.executor as module
    executor, _credentials, db, provider, _ids = _engine(
        memory_repo, short_cooldown_wait_seconds=5)
    now = [100]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    db.connect().execute("UPDATE credentials SET cooling_until=102")
    waiting = asyncio.Event()
    release = asyncio.Event()
    calls = []
    real_sleep = asyncio.sleep
    async def sleep(delay):
        if delay == 0:
            await real_sleep(0)
            return
        calls.append(delay)
        waiting.set()
        await release.wait()
        now[0] += delay
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    task = asyncio.create_task(_run(executor, stream))
    await asyncio.wait_for(waiting.wait(), 2)
    assert executor._deps.inflight.total() == 0 and not provider.admissions
    deadline = executor._account_queue._tickets[0]
    release.set()
    await asyncio.wait_for(provider.ready.wait(), 2)
    assert calls == [2]
    assert deadline not in executor._account_queue._tickets
    provider.hold.set()
    await task
    assert executor._deps.inflight.total() == 0


async def test_new_hooks_short_cooldown_wait_does_not_renew_account_deadline(
    memory_repo, monkeypatch,
):
    import src.engine.executor as module
    executor, _credentials, db, provider, _ids = _engine(
        memory_repo, short_cooldown_wait_seconds=5, account_admission_timeout_seconds=.01)
    monkeypatch.setattr(module.time, "time", lambda: 100)
    db.connect().execute("UPDATE credentials SET cooling_until=102")
    real_sleep = asyncio.sleep
    async def sleep(delay):
        if delay == 0:
            await real_sleep(0)
        else:
            await asyncio.Event().wait()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    with pytest.raises(AccountQueueTimeout):
        await _run(executor)
    assert not provider.admissions and executor._deps.inflight.total() == 0


async def test_native_tool_routing_is_resolved_before_sticky_admission(memory_repo):
    affinity = ConversationAffinity(ttl_seconds=3600)
    executor, credentials, _db, provider, ids = _engine(
        memory_repo, provider="miora", affinity=affinity)
    legacy = _Legacy()
    executor._deps.providers["trae"] = legacy
    credentials.add(provider="trae", credential_data={"uid": "other"})
    req = parse_chat_request({"model": "chat", "conversation_id": "session",
                              "messages": [{"role": "user", "content": "hi"}],
                              "tools": [{"type": "function", "function": {"name": "lookup",
                                         "parameters": {"type": "object", "properties": {}}}}]})
    affinity.remember(req.raw, "unknown", ids[0])
    result = await _run(executor, request=req)
    assert result["choices"][0]["message"]["content"] == "legacy"
    assert not provider.admissions and executor._deps.inflight.total() == 0


@pytest.mark.parametrize("with_lease", [False, True])
async def test_done_disconnect_confirms_only_its_stable_execution_handle(
    memory_repo, monkeypatch, with_lease,
):
    from src.engine.executor import _ExecutionLease
    from src.provider.base import Usage
    stats = _Stats()
    guard = HalfOpenGuard()
    executor, _db, _provider, cid = _legacy_engine(memory_repo, stats=stats, half_open=guard)
    owner = RequestLifetime()
    probe = guard.try_acquire((cid, ""), owner=owner)
    lease = _ExecutionLease(owner, probe=probe)
    async def done_loop(_request, _target, state):
        state.credential_id = cid
        state.provider = "trae"
        state.translator.usage = Usage(1, 2, 0)
        state.translator.done_sent = True
        state.saw_finish = True
        state.lease = lease if with_lease else None
        try:
            yield b"data: [DONE]\n\n"
        finally:
            lease.release()
    monkeypatch.setattr(executor, "_stream_loop", done_loop)
    source = executor.stream(_request("trae"))
    assert await anext(source) == b"data: [DONE]\n\n"
    await source.aclose()
    assert len(stats.rows) == 1 and stats.rows[0]["ok"]
    assert guard.recovered((cid, "")) is with_lease
    assert owner.closed and executor._deps.inflight.total() == 0


async def test_attributed_dead_stream_exhaustion_does_not_add_terminal_row(memory_repo):
    from src.provider.base import ErrKind
    stats = _Stats()
    executor, _credentials, _db, provider, _ids = _engine(memory_repo, stats=stats)
    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD
    provider.error = Dead("expired session")
    provider.hold.set()
    result = await _run(executor, True)
    assert b"no_healthy_credential" in result and len(provider.calls) == 1
    assert len(stats.rows) == 1 and stats.rows[0]["error_type"] == "credential_unavailable"


def test_opt_in_effort_retry_never_downgrades_twice(memory_repo):
    executor, _db, _provider, _cid = _legacy_engine(memory_repo, effort_downgrade_enabled=True)
    assert executor._downgrade_effort(
        {"reasoning_effort": "high"}, "reasoning effort", True) is None


def test_legacy_execution_probe_lookup_with_missing_candidate_is_harmless(memory_repo):
    executor, _db, _provider, _cid = _legacy_engine(memory_repo, half_open=HalfOpenGuard())
    target = ModelTarget("chat", ("trae",), forced=True)
    owner = RequestLifetime()
    lease = executor._execution_lease("deleted", target, owner)
    assert lease is not None and lease.probe is None
    lease.release()
    assert owner.closed and executor._deps.inflight.total() == 0


async def test_new_hooks_short_wait_is_once_when_another_request_recools_account(
    memory_repo, monkeypatch,
):
    import src.engine.executor as module
    executor, _credentials, db, provider, _ids = _engine(
        memory_repo, short_cooldown_wait_seconds=5)
    wall = [100]
    monkeypatch.setattr(module.time, "time", lambda: wall[0])
    db.connect().execute("UPDATE credentials SET cooling_until=102")
    calls = []
    async def wait(delay):
        calls.append(delay)
        wall[0] += delay
        db.connect().execute("UPDATE credentials SET cooling_until=200")
    monkeypatch.setattr(module.asyncio, "sleep", wait)
    with pytest.raises(NoHealthyCredential):
        await _run(executor)
    assert calls == [2] and not provider.admissions
    assert executor._deps.inflight.total() == 0


async def test_try_admit_exception_closes_owner_before_any_execution_lease(
    memory_repo, monkeypatch,
):
    executor, _credentials, _db, provider, _ids = _engine(memory_repo)
    owners = []
    async def failed(_cid, _data, *, lifetime):
        owners.append(lifetime)
        raise RuntimeError("admission construction failed")
    monkeypatch.setattr(provider, "try_admit", failed)
    with pytest.raises(RuntimeError, match="construction"):
        await _run(executor)
    assert len(owners) == 1 and owners[0].closed
    assert not provider.admissions and executor._deps.inflight.total() == 0


@pytest.mark.parametrize("wait,busy", [(None, True), (0, False), (1, True)])
def test_readiness_without_running_checks_wait_reason(memory_repo, monkeypatch, wait, busy):
    executor, credentials, _db, provider, _ids = _engine(memory_repo)
    monkeypatch.setattr(provider, "readiness_for", lambda *_args: Readiness("safe", 0, wait))
    assert executor._candidate_busy(credentials.candidates()[0]) is busy


@pytest.mark.parametrize("may_be_credit,retryable", [(True, False), (False, True)])
async def test_zero_progress_non_refusal_keeps_exact_retryable_failure_type(
    memory_repo, monkeypatch, may_be_credit, retryable,
):
    from src.engine.executor import _ZeroProgressTurnFailure
    from src.provider.base import UpstreamIncompleteResponse
    executor, _db, _provider, cid = _legacy_engine(memory_repo)
    monkeypatch.setattr(executor, "_quota_exhausted", lambda *_args: False)
    async def not_exhausted(*_args):
        return False
    monkeypatch.setattr(executor, "_probe_quota_now", not_exhausted)
    error = UpstreamIncompleteResponse("no progress", may_be_credit_exhausted=may_be_credit,
                                       retryable_before_output=retryable)
    failure = await executor._credit_turn_failure(error, cid, "trae", allow_rotate=True)
    assert isinstance(failure, _ZeroProgressTurnFailure)


def test_explicit_legacy_opt_in_can_handle_one_recognized_effort_rejection(memory_repo):
    executor, _db, _provider, _cid = _legacy_engine(memory_repo, effort_downgrade_enabled=True)
    # This compatibility opt-in is not a default mapping or a provider capability claim.
    assert executor._downgrade_effort(
        {"reasoning_effort": "high"}, "unsupported reasoning_effort", False) == "medium"


def test_legacy_busy_detection_without_optional_readiness_hook(memory_repo):
    executor, _db, _provider, _cid = _legacy_engine(memory_repo)
    candidate = executor._deps.credentials.candidates()[0]
    assert not executor._candidate_busy(candidate)
    assert executor._candidate_busy(replace(candidate, inflight=1))
    assert not executor._candidate_busy(replace(candidate, provider="miora"))
