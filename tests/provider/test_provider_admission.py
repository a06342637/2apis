"""Request-owned capacity gates use real provider identities, never request payload flags."""

import asyncio
from contextlib import aclosing

import pytest

from src.provider.admission import DirectLifetime, IdentityCache, ProviderAdmission, Readiness
from src.provider.base import Event, EventKind, Model
from src.provider.miora import MioraProvider
from src.provider.miora.client import MioraClient
from src.provider.miora.credential import MioraCredential
from src.provider.raccoon.client import RaccoonProvider
from src.tasks.pacer import Pacer


class StreamClient:
    def __init__(self):
        self.closed = 0

    async def stream_chat(self, *args, **kwargs):
        try:
            yield Event(kind=EventKind.CONTENT, content="ok")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")
        finally:
            self.closed += 1


def data(uid="same", project=""):
    return {"access_token": "token", "uid": uid, "project_id": project}


def test_readiness_defaults_and_identity_cache_is_bounded_expiring_and_invalidatable(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("src.provider.admission.time.monotonic", lambda: clock[0])
    assert Readiness("u", 0, 0).reason == ""
    cache = IdentityCache(limit=2, ttl=1)
    assert cache.get("a") is None
    cache.put("a", "u")
    cache.put("b", "v")
    assert cache.get("a") == "u"
    cache.put("c", "w")
    assert cache.get("b") is None
    cache.invalidate("c")
    assert cache.get("c") is None
    clock[0] = 1
    assert cache.get("a") is None


def test_release_is_idempotent_and_cleans_all_gates_before_lifetime_and_observers():
    order = []

    class Lifetime:
        closed = False

        def close(self):
            self.closed = True
            order.append("lifetime")

    lifetime = Lifetime()
    admission = ProviderAdmission("p", "u", data(), lifetime)
    admission.add_gate(lambda: order.append("first"))

    def broken():
        order.append("broken")
        raise RuntimeError("observer failure")

    admission.add_gate(broken)
    admission.add_release_callback(lambda: order.append("notify"))
    admission.release()
    admission.release()
    assert order == ["broken", "first", "lifetime", "notify"]
    assert lifetime.closed and admission.released
    admission.add_gate(lambda: order.append("late_gate"))
    admission.add_release_callback(lambda: order.append("late_notify"))
    assert order[-2:] == ["late_gate", "late_notify"]
    with pytest.raises(ValueError):
        admission.claim()


@pytest.mark.parametrize("provider_type,limit", [(MioraProvider, 1), (RaccoonProvider, 2)])
async def test_same_uid_two_cids_share_capacity_different_uid_is_independent(provider_type, limit):
    client = MioraClient() if provider_type is MioraProvider else StreamClient()
    provider = provider_type(client=client, pacer=Pacer(0, 0, allow_concurrent=True,
                                                     max_concurrency=limit))
    active = []
    for i in range(limit):
        admission = await provider.try_admit(f"cid-{i}", data(), lifetime=DirectLifetime())
        assert admission is not None
        active.append(admission)
    snapshot = provider.readiness_for("alias", lambda _: data(project="alias"))
    assert snapshot.capacity_key == "same" and snapshot.running == limit
    assert snapshot.wait_seconds is None
    assert await provider.try_admit("other-cid", data(project="alias"),
                                    lifetime=DirectLifetime()) is None
    independent = await provider.try_admit("independent", data("other"),
                                          lifetime=DirectLifetime())
    assert independent is not None
    assert provider.pacer.running("same") == limit
    for admission in active + [independent]:
        admission.release()
        admission.release()
    assert provider.pacer.running("same") == provider.pacer.running("other") == 0
    assert provider._admissions == {}
    if isinstance(client, MioraClient):
        assert all(a.users == 0 and not a.lock.locked() for a in client._accounts.values())


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_cached_identity_is_hint_only_and_rechecked_at_acquisition(provider_type):
    provider = provider_type(client=StreamClient(),
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    assert provider.readiness_for("missing", lambda _: None).reason == "credential_missing"
    assert provider.readiness_for("cid", lambda _: data("old")).capacity_key == "old"
    assert provider.readiness_for("cid", lambda _: None).capacity_key == "old"
    admission = await provider.try_admit("cid", data("new"), lifetime=DirectLifetime())
    assert admission.capacity_key == "new"
    assert provider.readiness_for("cid", lambda _: None).capacity_key == "new"
    provider.invalidate_readiness("cid")
    assert provider.readiness_for("cid", lambda _: None).wait_seconds is None
    admission.release()
    closed = DirectLifetime()
    closed.close()
    assert await provider.try_admit("cid", data(), lifetime=closed) is None
    assert provider.pacer._inflight == {}


async def test_raccoon_missing_uid_is_shared_channel_bucket_not_token_bucket():
    provider = RaccoonProvider(client=StreamClient(),
                               pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=2))
    a = await provider.try_admit("a", {"access_token": "a"}, lifetime=DirectLifetime())
    b = await provider.try_admit("b", {"access_token": "b"}, lifetime=DirectLifetime())
    assert a.capacity_key == b.capacity_key == "raccoon"
    assert await provider.try_admit("c", {"access_token": "c"},
                                    lifetime=DirectLifetime()) is None
    a.release()
    b.release()


async def test_miora_pacer_failure_releases_partial_lock_and_account_users(monkeypatch):
    client = MioraClient()
    provider = MioraProvider(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    held = provider.pacer.try_acquire("same")
    assert await provider.try_admit("cid", data(), lifetime=DirectLifetime()) is None
    account = client._account(MioraCredential.from_dict(data()))
    assert not account.lock.locked() and account.users == 0
    held.release()

    def failed(key):
        raise RuntimeError("pacer error")

    monkeypatch.setattr(provider.pacer, "try_acquire", failed)
    with pytest.raises(RuntimeError, match="pacer error"):
        await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    assert not account.lock.locked() and account.users == 0


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_admitted_stream_is_not_double_paced_and_allows_only_sequential_continuations(
    provider_type,
):
    client = StreamClient()
    provider = provider_type(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    lifetime = DirectLifetime()
    admission = await provider.try_admit("cid", data(), lifetime=lifetime)
    fake = ProviderAdmission(provider.id, "same", data(), DirectLifetime())
    other = provider_type(client=client)
    for target, handle in [(provider, fake), (other, admission)]:
        with pytest.raises(ValueError, match="does not belong"):
            await anext(target.stream_chat_admitted(handle, {}, "model"))
    stream = provider.stream_chat_admitted(admission, {"already_admitted": True}, "model")
    assert (await anext(stream)).content == "ok"
    with pytest.raises(ValueError, match="already consumed"):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    await stream.aclose()
    assert provider.pacer.running("same") == 1 and not lifetime.closed
    assert len([event async for event in provider.stream_chat_admitted(
        admission, {}, "model")]) == 2
    assert provider.pacer.running("same") == 1
    admission.credential_data["uid"] = "forged"
    with pytest.raises(ValueError, match="identity changed"):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    assert client.closed == 2
    admission.release()
    assert provider.pacer.running("same") == 0 and lifetime.closed


async def test_miora_cold_catalog_preflight_reuses_owned_lock_without_deadlock(monkeypatch):
    client = MioraClient()
    provider = MioraProvider(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    admission = await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    account = admission.state
    assert account.users == 1 and account.lock.locked()

    async def prepare(credential, current):
        assert current is account and current.lock.locked()
        current.models = [Model(id="model")]
        current.selections = {"model": ("model", "tier")}
        return current.models

    async def stream_session(*args):
        assert account.lock.locked()
        yield Event(kind=EventKind.CONTENT, content="cold-ready")

    monkeypatch.setattr(client, "_fetch_models_locked", prepare)
    monkeypatch.setattr(client, "_stream_session", stream_session)
    async with asyncio.timeout(1), aclosing(
        provider.stream_chat_admitted(admission, {}, "model")
    ) as stream:
        assert (await anext(stream)).content == "cold-ready"
    assert account.lock.locked()
    admission.release()
    assert account.users == 0 and not account.lock.locked()


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_direct_stream_cancellation_closes_reader_then_owned_capacity(provider_type):
    client = StreamClient()
    provider = provider_type(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    stream = provider.stream_chat(data(), {}, "model")
    assert (await anext(stream)).content == "ok"
    assert provider.pacer.running("same") == 1
    await stream.aclose()
    assert client.closed == 1 and provider.pacer.running("same") == 0
    assert provider._admissions == {}


class LegacyPacer:
    def __init__(self):
        self.releases = 0

    async def wait_turn(self, key):
        return None

    def release(self, key):
        self.releases += 1


async def test_closed_lifetime_and_provider_mismatch_reject_without_taking_a_reader():
    provider = RaccoonProvider(client=StreamClient())
    lifetime = DirectLifetime()
    admission = await provider.try_admit("cid", data(), lifetime=lifetime)
    lifetime.close()
    with pytest.raises(ValueError, match="closed"):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    admission.release()
    admission = await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    admission.provider_id = "wrong"
    with pytest.raises(ValueError, match="does not belong"):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    admission.release()
    with pytest.raises(ValueError, match="does not belong"):
        await anext(provider.stream_chat_admitted({"already_admitted": True}, {}, "model"))


async def test_miora_readiness_legacy_compatibility_and_no_account_pacer_exception(monkeypatch):
    client = MioraClient()
    provider = MioraProvider(client=client)
    assert provider.queue_delay_for("missing", lambda _: None) is None
    assert provider.readiness_for("cid", lambda _: data()).wait_seconds == 0
    client._account(MioraCredential.from_dict(data()))
    assert provider.readiness_for("cid", lambda _: None).wait_seconds == 0
    fake = MioraProvider(client=StreamClient(), pacer=Pacer(0, 0, allow_concurrent=True))

    def broken(key):
        raise RuntimeError("no account")

    monkeypatch.setattr(fake.pacer, "try_acquire", broken)
    with pytest.raises(RuntimeError, match="no account"):
        await fake.try_admit("cid", data(), lifetime=DirectLifetime())


async def test_miora_admitted_retired_model_and_reload_project_are_checked(monkeypatch):
    import src.provider.miora as module
    from src.provider.base import InvalidModelName

    provider = MioraProvider(client=StreamClient())
    admission = await provider.try_admit("cid", data(project="old"), lifetime=DirectLifetime())
    monkeypatch.setattr(module, "model_retired", lambda *args: True)
    with pytest.raises(InvalidModelName):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    monkeypatch.setattr(module, "model_retired", lambda *args: False)
    monkeypatch.setattr(module, "current_credential",
                        lambda *args: MioraCredential.from_dict(data(project="new")))
    with pytest.raises(InvalidModelName, match="project changed"):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    admission.release()


@pytest.mark.parametrize("uid,project,error", [
    ("wrong", "", "identity"), ("same", "other-project", "project"),
])
async def test_miora_media_factory_cannot_change_admitted_identity(uid, project, error):
    from src.provider.base import InvalidModelName

    class BadAuto:
        async def stream_chat(self, credential, payload, model, factory):
            async for event in factory(
                MioraCredential("t", uid=uid, project_id=project), payload, model,
            ):
                yield event

    provider = MioraProvider(client=MioraClient(), media_auto=BadAuto())
    admission = await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    with pytest.raises((ValueError, InvalidModelName), match=f"media stream changed.*{error}"):
        await anext(provider.stream_chat_admitted(admission, {}, "model"))
    admission.release()
    assert admission.state.users == 0 and not admission.state.lock.locked()


async def test_miora_direct_without_pacer_waits_for_runtime_then_cancellation_is_clean(monkeypatch):
    client = MioraClient()
    provider = MioraProvider(client=client)
    account = client._account(MioraCredential.from_dict(data()))
    await account.lock.acquire()

    async def locked(*args):
        yield Event(kind=EventKind.CONTENT, content="ready")

    monkeypatch.setattr(client, "stream_chat_locked", locked)
    stream = provider.stream_chat(data(), {}, "model")
    task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    assert not task.done() and account.users == 0
    account.lock.release()
    assert (await task).content == "ready"
    await stream.aclose()
    assert account.users == 0 and not account.lock.locked()


async def test_miora_legacy_pacer_timeout_preserves_foreign_owner(monkeypatch):
    import src.provider.miora as module
    from src.provider.miora.client import MioraQueueTimeout

    class SlowPacer(LegacyPacer):
        async def wait_turn(self, key):
            await asyncio.Event().wait()

    pacer = SlowPacer()
    provider = MioraProvider(client=StreamClient(), pacer=pacer)
    monkeypatch.setattr(module, "CHAT_QUEUE_TIMEOUT_SECONDS", .01)
    with pytest.raises(MioraQueueTimeout):
        await anext(provider.stream_chat(data(), {}, "model"))
    assert pacer.releases == 0


async def test_miora_legacy_pacer_keeps_runtime_hooks_and_stream_closure(monkeypatch):
    import src.provider.miora as module
    from src.provider.base import InvalidModelName

    pacer = LegacyPacer()
    client = MioraClient()
    checked = []
    provider = MioraProvider(client=client, pacer=pacer,
                             before_inference=lambda: checked.append(True))

    async def empty(*args):
        for event in []:
            yield event

    monkeypatch.setattr(client, "stream_chat", empty)
    assert [event async for event in provider.stream_chat(data(), {}, "model")] == []
    assert checked == [True] and client.before_inference is provider.before_inference
    monkeypatch.setattr(module, "current_credential",
                        lambda *args: MioraCredential.from_dict(data(project="changed")))
    with pytest.raises(InvalidModelName, match="project changed"):
        await anext(provider.stream_chat(data(), {}, "model"))
    assert pacer.releases == 2


async def test_raccoon_missing_token_cannot_be_admitted():
    from src.provider.raccoon.client import UpstreamProtocolViolation

    provider = RaccoonProvider(client=StreamClient())
    with pytest.raises(UpstreamProtocolViolation, match="missing token"):
        await provider.try_admit("cid", {}, lifetime=DirectLifetime())


async def test_raccoon_direct_busy_timeout_and_cancel_leave_foreign_lease(monkeypatch):
    import src.provider.raccoon.client as module
    from src.provider.raccoon.client import RaccoonQueueTimeout

    provider = RaccoonProvider(client=StreamClient(),
                               pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    held = provider.pacer.try_acquire("same")
    task = asyncio.create_task(anext(provider.stream_chat(data(), {}, "model")))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert provider.pacer.running("same") == 1
    monkeypatch.setattr(module, "CHAT_QUEUE_TIMEOUT_SECONDS", .01)
    with pytest.raises(RaccoonQueueTimeout) as caught:
        await anext(provider.stream_chat(data(), {}, "model"))
    assert caught.value.error_code == "local_queue_timeout"
    assert provider.pacer.running("same") == 1 and provider._admissions == {}
    held.release()


async def test_raccoon_legacy_pacer_closes_multi_event_reader():
    pacer = LegacyPacer()
    client = StreamClient()
    provider = RaccoonProvider(client=client, pacer=pacer)
    assert len([event async for event in provider.stream_chat(data(), {}, "model")]) == 2
    assert client.closed == 1 and pacer.releases == 1


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_orphan_admission_gc_releases_exact_owned_gates_and_lifetime(provider_type):
    import gc
    import weakref

    client = MioraClient() if provider_type is MioraProvider else StreamClient()
    provider = provider_type(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    lifetime = DirectLifetime()
    admission = await provider.try_admit("cid", data(), lifetime=lifetime)
    account = admission.state
    reference = weakref.ref(admission)
    del admission
    gc.collect()
    assert reference() is None
    assert lifetime.closed and provider.pacer.running("same") == 0
    assert provider._admissions == {}
    if account is not None:
        assert account.users == 0 and not account.lock.locked()
    # Orphan cleanup must not release a newer generation of the same identity's gate.
    replacement = await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    gc.collect()
    assert provider.pacer.running("same") == 1
    replacement.release()


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_live_admitted_reader_strongly_owns_handle_until_reader_closes(
    provider_type, monkeypatch,
):
    import gc
    import weakref

    client = MioraClient() if provider_type is MioraProvider else StreamClient()
    provider = provider_type(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))

    if isinstance(client, MioraClient):
        async def locked_stream(*args):
            yield Event(kind=EventKind.CONTENT, content="active")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")

        monkeypatch.setattr(client, "stream_chat_locked", locked_stream)
    lifetime = DirectLifetime()
    admission = await provider.try_admit("cid", data(), lifetime=lifetime)
    account = admission.state
    reference = weakref.ref(admission)
    stream = provider.stream_chat_admitted(admission, {}, "model")
    await anext(stream)
    del admission
    gc.collect()
    assert reference() is not None
    assert provider.pacer.running("same") == 1 and not lifetime.closed
    if account is not None:
        assert account.users == 1 and account.lock.locked()
    await stream.aclose()
    gc.collect()
    assert reference() is None
    assert provider.pacer.running("same") == 0 and lifetime.closed
    if account is not None:
        assert account.users == 0 and not account.lock.locked()


def test_cleanup_log_never_contains_callback_private_payload(caplog):
    admission = ProviderAdmission("p", "u", {}, DirectLifetime())

    def broken():
        raise RuntimeError("SECRET-token-upstream-message")

    admission.add_gate(broken)
    admission.release()
    assert "RuntimeError" in caplog.text
    assert "SECRET-token-upstream-message" not in caplog.text
    incomplete = ProviderAdmission.__new__(ProviderAdmission)
    incomplete.__del__()


async def test_miora_try_admit_does_not_wait_behind_unresumed_fifo_lock_waiter():
    client = MioraClient()
    provider = MioraProvider(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    account = client._account(MioraCredential.from_dict(data()))
    await account.lock.acquire()
    waiter = asyncio.create_task(account.lock.acquire())
    await asyncio.sleep(0)
    assert not waiter.done()
    account.lock.release()
    # Release schedules the old waiter but has not resumed its coroutine yet.
    assert not account.lock.locked() and not waiter.done()
    async with asyncio.timeout(1):
        assert await provider.try_admit("cid", data(), lifetime=DirectLifetime()) is None
    assert await waiter is True
    assert account.lock.locked() and account.users == 0
    assert provider.pacer.running("same") == 0 and provider._admissions == {}
    account.lock.release()
    admitted = await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    assert admitted is not None
    admitted.release()


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
@pytest.mark.parametrize("use_pacer", [False, True])
@pytest.mark.parametrize("failure", ["constructor", "registry", "first_gate", "last_gate"])
async def test_admission_setup_transaction_failure_rolls_back_every_owned_gate(
    provider_type, use_pacer, failure, monkeypatch,
):
    from weakref import WeakValueDictionary

    import src.provider.miora as miora_module
    import src.provider.raccoon.client as raccoon_module

    client = MioraClient() if provider_type is MioraProvider else StreamClient()
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=2) if use_pacer else None
    foreign = pacer.try_acquire("same") if pacer is not None else None
    provider = provider_type(client=client, pacer=pacer)
    provider_module = miora_module if provider_type is MioraProvider else raccoon_module
    real_admission = provider_module.ProviderAdmission
    expected_gates = int(use_pacer) + int(provider_type is MioraProvider) + 1

    if failure == "constructor":
        def broken_constructor(*args, **kwargs):
            raise RuntimeError("admission constructor failed")

        monkeypatch.setattr(provider_module, "ProviderAdmission", broken_constructor)
    elif failure == "registry":
        class BrokenRegistry(WeakValueDictionary):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                raise RuntimeError("admission registry failed")

        provider._admissions = BrokenRegistry()
    else:
        class BrokenAdmission(real_admission):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.gate_calls = 0

            def add_gate(self, callback):
                self.gate_calls += 1
                fail_at = 1 if failure == "first_gate" else expected_gates
                if self.gate_calls == fail_at:
                    raise RuntimeError("admission gate registration failed")
                return super().add_gate(callback)

        monkeypatch.setattr(provider_module, "ProviderAdmission", BrokenAdmission)
    lifetime = DirectLifetime()
    with pytest.raises(RuntimeError, match="admission"):
        await provider.try_admit("cid", data(), lifetime=lifetime)
    if pacer is not None:
        assert pacer.running("same") == 1
        foreign.release()
        assert pacer.running("same") == 0
    assert provider._admissions == {}
    if isinstance(client, MioraClient):
        account = client._account(MioraCredential.from_dict(data()))
        assert account.users == 0 and not account.lock.locked()


async def test_miora_no_runtime_account_constructor_failure_also_rolls_back_pacer(monkeypatch):
    import src.provider.miora as module

    provider = MioraProvider(client=StreamClient(),
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))

    def broken(*args, **kwargs):
        raise RuntimeError("admission constructor failed")

    monkeypatch.setattr(module, "ProviderAdmission", broken)
    with pytest.raises(RuntimeError, match="admission"):
        await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    assert provider.pacer.running("same") == 0 and provider._admissions == {}


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_busy_admission_does_not_construct_handle_or_close_callers_lifetime(provider_type):
    client = MioraClient() if provider_type is MioraProvider else StreamClient()
    provider = provider_type(client=client,
                             pacer=Pacer(0, 0, allow_concurrent=True, max_concurrency=1))
    holder = await provider.try_admit("owner", data(), lifetime=DirectLifetime())
    lifetime = DirectLifetime()
    assert await provider.try_admit("busy", data(), lifetime=lifetime) is None
    assert not lifetime.closed
    holder.release()


@pytest.mark.parametrize("provider_type", [MioraProvider, RaccoonProvider])
async def test_legacy_pacer_capability_routes_to_wait_turn_without_ignoring_its_gate(provider_type):
    calls = []

    class GatePacer(LegacyPacer):
        async def wait_turn(self, key):
            calls.append(key)

    pacer = GatePacer()
    provider = provider_type(client=StreamClient(), pacer=pacer)
    assert not provider.supports_local_admission()
    with pytest.raises(ValueError, match="legacy pacer requires stream_chat"):
        await provider.try_admit("cid", data(), lifetime=DirectLifetime())
    assert calls == [] and provider._admissions == {}
    assert len([event async for event in provider.stream_chat(data(), {}, "model")]) == 2
    assert calls == ["same"] and pacer.releases == 1
    provider.pacer = None
    assert provider.supports_local_admission()
    provider.pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=1)
    assert provider.supports_local_admission()


async def test_miora_legacy_pacer_checks_latest_token_and_operator_guard_after_wait():
    from src.compat.openai.request import InvalidRequest
    from src.provider.miora.credential import MioraCredential
    from src.request_context import credential_scope

    current = data()
    guarded = []
    observed = []

    class GatePacer(LegacyPacer):
        async def wait_turn(self, key):
            current["access_token"] = "rotated-token"

    class Client:
        async def stream_chat(self, credential, payload, model):
            observed.append(credential.access_token)
            yield Event(kind=EventKind.FINISH, finish_reason="stop")

    provider = MioraProvider(client=Client(), pacer=GatePacer(), reload_credential=lambda: current,
                             before_inference=lambda: guarded.append(True))
    with credential_scope("cid"):
        assert len([event async for event in provider.stream_chat(data(), {}, "model")]) == 1
    assert observed == ["rotated-token"] and guarded == [True]
    assert MioraCredential.from_dict(current).identity() == "same"

    def pause_guard():
        raise InvalidRequest("Miora account paused or removed")

    provider.before_inference = pause_guard
    with credential_scope("cid"), pytest.raises(InvalidRequest, match="paused or removed"):
        await anext(provider.stream_chat(data(), {}, "model"))
    assert observed == ["rotated-token"] and provider.pacer.releases == 2


@pytest.mark.parametrize("change", ["token", "gateway", "account"])
async def test_miora_real_admission_rechecks_current_credential_and_pause_after_reserving(change):
    from src.compat.openai.errors import ServicePaused
    from src.compat.openai.request import InvalidRequest
    from src.request_context import credential_scope

    current = data()
    observed, admitted_keys = [], []
    pacer = Pacer(0, 0, allow_concurrent=True, max_concurrency=1)
    original_acquire = pacer.try_acquire

    def acquire_with_change(key):
        lease = original_acquire(key)
        assert lease is not None
        admitted_keys.append(key)
        current["access_token"] = "rotated-token"
        return lease

    def guard():
        if change == "gateway":
            raise ServicePaused("gateway paused")
        if change == "account":
            raise InvalidRequest("Miora account paused or removed")

    class Client:
        async def stream_chat(self, credential, payload, model):
            observed.append(credential.access_token)
            yield Event(kind=EventKind.FINISH, finish_reason="stop")

    pacer.try_acquire = acquire_with_change
    provider = MioraProvider(client=Client(), pacer=pacer, reload_credential=lambda: current,
                             before_inference=guard)
    lifetime = DirectLifetime()
    with credential_scope("cid"):
        admission = await provider.try_admit("cid", data(), lifetime=lifetime)
        try:
            if change == "token":
                assert len([event async for event in provider.stream_chat_admitted(
                    admission, {}, "model")]) == 1
                assert observed == ["rotated-token"]
            else:
                error = ServicePaused if change == "gateway" else InvalidRequest
                with pytest.raises(error, match="paused"):
                    await anext(provider.stream_chat_admitted(admission, {}, "model"))
                assert observed == []
        finally:
            admission.release()
    assert admitted_keys == ["same"]
    assert lifetime.closed and pacer.running("same") == 0
