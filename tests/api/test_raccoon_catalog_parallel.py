"""Bound Raccoon catalog workers, global slots, version fences and request cancellation."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from src.api import endpoints
from src.api.account_models import account_model_tables, account_provider_tables, restricted_entries
from src.api.deps import ApiKeyPrincipal, Services
from src.compat.openai.request import InvalidRequest, parse_chat_request
from src.config import Settings
from src.db.crypto import CredentialDecryptError
from src.provider.base import Model
from src.provider.proxy import EgressUnavailable
from tests.helpers.constants import SECRET


class ObservedSlots(asyncio.Semaphore):
    def __init__(self, limit=4, *, expected=1):
        super().__init__(limit)
        self.requests = 0
        self.expected = expected
        self.waiting = asyncio.Event()

    async def __aenter__(self):
        self.requests += 1
        if self.requests >= self.expected:
            self.waiting.set()
        return await super().__aenter__()


class Catalog:
    """Real httpx request lifetime with a local MockTransport, never a live upstream."""

    def __init__(self, handler):
        self.handler = handler
        self.attempted = []
        self.active = self.peak = self.clients = 0

    async def list_models(self, data):
        async def request(_request):
            self.attempted.append(dict(data))
            self.active += 1
            self.peak = max(self.active, self.peak)
            try:
                models = await self.handler(data)
                return httpx.Response(200, json=[model.id for model in models])
            finally:
                self.active -= 1

        self.clients += 1
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
                response = await client.get("https://catalog.test/models")
                return [Model(id=name) for name in response.json()]
        finally:
            self.clients -= 1


@pytest.fixture()
def scoped(memory_repo):
    credentials, db = memory_repo
    services = SimpleNamespace(
        credentials=credentials, registry={}, credential_model_cache={},
        credential_model_versions={}, credential_model_display_cache={},
        miora_catalog_slots=asyncio.Semaphore(8), raccoon_catalog_slots=ObservedSlots(),
        settings=Settings(_env_file=None, APP_SECRET=SECRET),
        model_probes=SimpleNamespace(failed=lambda: set()),
    )
    return services, db


def add(services, label, *, provider="raccoon"):
    return services.credentials.add(
        provider=provider, credential_data={"uid": label, "access_token": f"initial-{label}"},
    )


async def models(data):
    return [Model(id=data["uid"])]


@pytest.mark.parametrize("size", [8, 12])
async def test_three_request_pools_have_four_global_http_slots_and_four_workers_each(scoped, size):
    services, _db = scoped
    pools = [tuple(add(services, f"key-{key}-{index}") for index in range(size))
             for key in range(3)]
    add(services, "outside")
    release = asyncio.Event()
    peak = asyncio.Event()

    async def stalled(data):
        if catalog.active == 4:
            peak.set()
        await release.wait()
        return await models(data)

    catalog = Catalog(stalled)
    services.registry["raccoon"] = catalog
    services.raccoon_catalog_slots = ObservedSlots(expected=12)
    requests = [asyncio.create_task(account_model_tables(
        services, pool, "raccoon", raccoon_parallel=True,
    )) for pool in pools]
    try:
        await asyncio.wait_for(peak.wait(), 2)
        await asyncio.wait_for(services.raccoon_catalog_slots.waiting.wait(), 2)
        assert sum(services.credentials.edit_lock(cid).locked()
                   for pool in pools for cid in pool) == 12
        assert catalog.peak == catalog.active == 4
        release.set()
        tables = await asyncio.wait_for(asyncio.gather(*requests), 4)
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
    assert [set(table) for table in tables] == [set(pool) for pool in pools]
    assert all(table for result in tables for table in result.values())
    assert len(catalog.attempted) == 3 * size
    assert catalog.active == catalog.clients == 0 and catalog.peak == 4
    assert services.raccoon_catalog_slots._value == 4
    before = services.raccoon_catalog_slots.requests
    # Hot catalogs do not acquire HTTP slots or perform even one fetch.
    assert await account_model_tables(
        services, pools[0], "raccoon", raccoon_parallel=True,
    ) == tables[0]
    assert services.raccoon_catalog_slots.requests == before
    assert len(catalog.attempted) == 3 * size
    assert all(not services.credentials.edit_lock(cid).locked() for pool in pools for cid in pool)


@pytest.mark.parametrize("failure", [False, True])
async def test_same_cid_followers_deduplicate_normal_and_negative_catalogs(scoped, failure):
    services, _db = scoped
    cid = add(services, "shared")
    started, release = asyncio.Event(), asyncio.Event()

    async def catalog(data):
        attempted.append(data["uid"])
        started.set()
        await release.wait()
        if failure:
            raise httpx.ConnectError("offline catalog")
        return await models(data)

    attempted = []
    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    requests = [asyncio.create_task(account_model_tables(
        services, (cid,), raccoon_parallel=True,
    )) for _ in range(3)]
    try:
        await asyncio.wait_for(started.wait(), 2)
        # All followers hold/wait on the CID lock, not global HTTP slots.
        assert services.raccoon_catalog_slots.requests == 1
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*requests), 2)
    finally:
        for request in requests:
            request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
    expected = {cid: {} if failure else {"shared": Model(id="shared")}}
    assert results == [expected] * 3 and attempted == ["shared"]
    assert services.raccoon_catalog_slots.requests == 1
    assert not services.credentials.edit_lock(cid).locked()
    row, = services.credentials.list_all()
    assert row["err_count"] == row["disabled"] == 0 and row["cooling_until"] is None


@pytest.mark.parametrize("waiting", ["http", "slots", "cid"])
async def test_cancellation_awaits_http_workers_and_leaves_no_negative_cache_or_penalty(
    scoped, waiting,
):
    services, _db = scoped
    ids = tuple(add(services, f"cancel-{index}") for index in range(8))
    entered, never = asyncio.Event(), asyncio.Event()

    async def stalled(data):
        if catalog.active == 4:
            entered.set()
        await never.wait()
        return await models(data)

    catalog = Catalog(stalled)
    services.registry["raccoon"] = catalog
    held = []
    if waiting == "slots":
        for _ in range(4):
            await services.raccoon_catalog_slots.acquire()
        services.raccoon_catalog_slots.expected = 4
    if waiting == "cid":
        for cid in ids[:4]:
            lock = services.credentials.edit_lock(cid)
            await lock.acquire()
            held.append(lock)
        # A locked CID also proves no worker takes a global slot before the CID lock.
        entered.set()
    request = asyncio.create_task(account_model_tables(services, ids, raccoon_parallel=True))
    try:
        if waiting == "slots":
            await asyncio.wait_for(services.raccoon_catalog_slots.waiting.wait(), 2)
        elif waiting == "http":
            await asyncio.wait_for(entered.wait(), 2)
        else:
            # Yield one scheduling turn for all four workers to enter the held CID locks.
            await asyncio.sleep(0)
            assert services.raccoon_catalog_slots.requests == 0
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        if waiting == "slots":
            for _ in range(4):
                services.raccoon_catalog_slots.release()
        for lock in held:
            lock.release()
    assert catalog.active == catalog.clients == 0
    assert not services.credential_model_cache and not services.credential_model_versions
    assert not services.credential_model_display_cache
    assert services.raccoon_catalog_slots._value == 4
    assert all(not services.credentials.edit_lock(cid).locked() for cid in ids)
    assert all(row["disabled"] == row["err_count"] == 0 and row["cooling_until"] is None
               for row in services.credentials.list_all())
    services.registry["raccoon"] = SimpleNamespace(list_models=models)
    assert len(await account_model_tables(services, ids, raccoon_parallel=True)) == 8


def change(services, db, cid, operation):
    if operation == "token":
        services.credentials.save_credential_data(
            cid, {"uid": "replacement", "access_token": "new"},
        )
    elif operation == "delete":
        services.credentials.delete(cid)
    elif operation == "pause":
        services.credentials.set_enabled(cid, False)
    elif operation == "provider":
        db.connect().execute("UPDATE credentials SET provider='trae' WHERE id=?", (cid,))
    elif operation == "disabled":
        db.connect().execute("UPDATE credentials SET disabled=1 WHERE id=?", (cid,))
    else:
        assert operation == "expired"
        services.credentials.save_credential_data(
            cid, {"uid": "expired", "expires_at": int(time.time()) - 1},
        )


@pytest.mark.parametrize("waiting", ["cid", "slots", "http"])
@pytest.mark.parametrize(
    "operation", ["token", "delete", "pause", "provider", "disabled", "expired"],
)
async def test_waiting_catalog_revalidates_token_membership_and_state(scoped, waiting, operation):
    services, db = scoped
    cid = add(services, "original")
    # Seed a stale same-version fallback that must never survive revoked membership/token.
    services.registry["raccoon"] = SimpleNamespace(list_models=models)
    assert (await account_model_tables(services, (cid,), raccoon_parallel=True))[cid]
    before, table = services.credential_model_cache[cid]
    services.credential_model_cache[cid] = (before - 301, table)
    started, release = asyncio.Event(), asyncio.Event()
    attempts = []

    async def catalog(data):
        attempts.append(dict(data))
        started.set()
        await release.wait()
        return await models(data)

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    lock = services.credentials.edit_lock(cid)
    if waiting == "cid":
        await lock.acquire()
    if waiting == "slots":
        for _ in range(4):
            await services.raccoon_catalog_slots.acquire()
        services.raccoon_catalog_slots.waiting.clear()
    request = asyncio.create_task(account_model_tables(services, (cid,), raccoon_parallel=True))
    try:
        if waiting == "cid":
            await asyncio.sleep(0)
        elif waiting == "slots":
            await asyncio.wait_for(services.raccoon_catalog_slots.waiting.wait(), 2)
        else:
            await asyncio.wait_for(started.wait(), 2)
        change(services, db, cid, operation)
        release.set()
        if waiting == "cid":
            lock.release()
        if waiting == "slots":
            for _ in range(4):
                services.raccoon_catalog_slots.release()
        result = await asyncio.wait_for(request, 2)
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    if operation == "token" and waiting != "http":
        assert result == {cid: {"replacement": Model(id="replacement")}}
        assert attempts == [{"uid": "replacement", "access_token": "new"}]
    else:
        assert result == {}
        assert cid not in services.credential_model_cache
        assert cid not in services.credential_model_versions
        assert len(attempts) == (1 if waiting == "http" else 0)
    assert services.raccoon_catalog_slots._value == 4 and not lock.locked()


@pytest.mark.parametrize("exception", [CredentialDecryptError("bad encrypted row"),
                                        RuntimeError("read failed")])
@pytest.mark.parametrize("stage", ["initial", "slots", "http"])
async def test_failed_read_discards_prior_catalog_without_negative_cache(
    scoped, monkeypatch, exception, stage, caplog,
):
    services, _db = scoped
    cid = add(services, "original")
    services.registry["raccoon"] = SimpleNamespace(list_models=models)
    assert (await account_model_tables(services, (cid,), raccoon_parallel=True))[cid]
    before, table = services.credential_model_cache[cid]
    services.credential_model_cache[cid] = (before - 301, table)
    started, release = asyncio.Event(), asyncio.Event()
    attempted = []

    async def catalog(data):
        attempted.append(data)
        started.set()
        await release.wait()
        return await models(data)

    def failed(_cid):
        raise exception

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    if stage == "slots":
        for _ in range(4):
            await services.raccoon_catalog_slots.acquire()
        services.raccoon_catalog_slots.waiting.clear()
    if stage == "initial":
        monkeypatch.setattr(services.credentials, "credential_data", failed)
    request = asyncio.create_task(account_model_tables(services, (cid,), raccoon_parallel=True))
    try:
        if stage == "slots":
            await asyncio.wait_for(services.raccoon_catalog_slots.waiting.wait(), 2)
        elif stage == "http":
            await asyncio.wait_for(started.wait(), 2)
        monkeypatch.setattr(services.credentials, "credential_data", failed)
        release.set()
        if stage == "slots":
            for _ in range(4):
                services.raccoon_catalog_slots.release()
        assert await asyncio.wait_for(request, 2) == {}
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert len(attempted) == (1 if stage == "http" else 0)
    assert not services.credential_model_cache and not services.credential_model_versions
    assert "绑定账号目录凭证读取失败" in caplog.text
    assert services.raccoon_catalog_slots._value == 4
    assert not services.credentials.edit_lock(cid).locked()


async def test_completed_peer_is_rechecked_when_full_legal_pool_finishes(scoped):
    services, _db = scoped
    first, second = (add(services, label) for label in ("done", "slow"))
    done, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def catalog(data):
        if data["uid"] == "done":
            done.set()
        else:
            entered.set()
            await release.wait()
        return await models(data)

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    request = asyncio.create_task(account_model_tables(
        services, (first, second), raccoon_parallel=True,
    ))
    try:
        await asyncio.wait_for(done.wait(), 2)
        await asyncio.wait_for(entered.wait(), 2)
        services.credentials.delete(first)
        assert not request.done()  # No first-table early return.
        release.set()
        assert await asyncio.wait_for(request, 2) == {second: {"slow": Model(id="slow")}}
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert first not in services.credential_model_cache


@pytest.mark.parametrize("changed", [False, True])
async def test_ordinary_network_failure_uses_only_same_version_fallback(scoped, changed):
    services, _db = scoped
    first, second = (add(services, label) for label in ("failed", "healthy"))
    services.registry["raccoon"] = SimpleNamespace(list_models=models)
    assert len(await account_model_tables(services, (first, second), raccoon_parallel=True)) == 2
    for cid, (at, table) in list(services.credential_model_cache.items()):
        services.credential_model_cache[cid] = (at - 301, table)
    if changed:
        services.credentials.save_credential_data(first, {"uid": "failed", "access_token": "new"})

    async def catalog(data):
        if data["uid"] == "failed":
            raise httpx.ConnectError("upstream offline")
        return [Model(id="healthy-new")]

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    assert await account_model_tables(services, (first, second), raccoon_parallel=True) == {
        first: {} if changed else {"failed": Model(id="failed")},
        second: {"healthy-new": Model(id="healthy-new")},
    }
    assert all(row["disabled"] == row["err_count"] == 0 and row["cooling_until"] is None
               for row in services.credentials.list_all())


@pytest.mark.parametrize("parallel", [False, True])
async def test_force_and_unavailable_listing_keep_existing_semantics(scoped, parallel):
    services, _db = scoped
    cid = add(services, "listing")
    attempts = []

    async def catalog(_data):
        attempts.append(1)
        return [Model(id="OK"), Model(id="BLOCKED", account_available=False)]

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    assert await account_model_tables(services, (cid,), raccoon_parallel=parallel) == {
        cid: {"ok": Model(id="OK")},
    }
    assert set((await account_model_tables(
        services, (cid,), include_unavailable=True, raccoon_parallel=parallel,
    ))[cid]) == {"ok", "blocked"}
    assert attempts == [1]
    assert set((await account_model_tables(
        services, (cid,), include_unavailable=True, force=True, raccoon_parallel=parallel,
    ))[cid]) == {"ok", "blocked"}
    assert attempts == [1, 1]
    assert services.raccoon_catalog_slots.requests == (2 if parallel else 0)


async def test_mixed_scope_parallelizes_only_raccoon_and_preserves_other_channel_order(scoped):
    services, _db = scoped
    rc_ids = tuple(add(services, f"rc-{index}") for index in range(6))
    other_ids = tuple(add(services, f"other-{index}", provider="trae") for index in range(3))
    miora = add(services, "miora", provider="miora")
    outside = add(services, "outside")
    started, release = asyncio.Event(), asyncio.Event()
    rc_active = rc_peak = 0
    other_active = other_peak = 0
    attempted = []

    async def rc_catalog(data):
        nonlocal rc_active, rc_peak
        rc_active += 1
        rc_peak = max(rc_peak, rc_active)
        if rc_active == 4:
            started.set()
        try:
            await release.wait()
            return await models(data)
        finally:
            rc_active -= 1

    async def other_catalog(data):
        nonlocal other_active, other_peak
        other_active += 1
        other_peak = max(other_peak, other_active)
        attempted.append(data["uid"])
        await started.wait()
        other_active -= 1
        release.set()
        return await models(data)

    services.registry.update(
        raccoon=SimpleNamespace(list_models=rc_catalog),
        trae=SimpleNamespace(list_models=other_catalog),
        miora=SimpleNamespace(list_models=models),
    )
    selected = (*rc_ids, *other_ids, miora)
    tables = await asyncio.wait_for(account_model_tables(
        services, selected, "raccoon,trae,miora", raccoon_parallel=True,
    ), 2)
    assert set(tables) == set(selected) and outside not in services.credential_model_cache
    assert rc_peak == 4 and other_peak == 1 and rc_active == other_active == 0
    assert attempted == [f"other-{index}" for index in range(3)]
    assert services.raccoon_catalog_slots.requests == 6


async def test_bound_tables_still_apply_account_and_key_user_model_whitelists(scoped):
    services, db = scoped
    selected = add(services, "selected")
    outside = add(services, "outside")

    async def catalog(_data):
        return [Model(id="allowed"), Model(id="key-blocked"), Model(id="user-blocked"),
                Model(id="account-blocked")]

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    db.connect().execute(
        "UPDATE credentials SET allowed_models='allowed,key-blocked,user-blocked' WHERE id=?",
        (selected,),
    )
    tables = await account_model_tables(services, (selected,), "raccoon", raccoon_parallel=True)
    assert set(tables) == {selected} and outside not in services.credential_model_cache
    merged = account_provider_tables(services, tables)
    assert set(merged["raccoon"]) == {"allowed", "key-blocked", "user-blocked"}
    assert [entry["id"] for entry in restricted_entries(
        services, merged, "allowed,user-blocked", "allowed,key-blocked",
    )] == ["allowed"]


def test_services_owns_independent_four_slot_defaults():
    factory = Services.__dataclass_fields__["raccoon_catalog_slots"].default_factory
    first, second = factory(), factory()
    assert first is not second and first._value == second._value == 4


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("failures", [1, 4])
async def test_local_egress_failure_is_unwrapped_without_cache_write_or_ttl_renewal(
    scoped, warm, failures,
):
    services, _db = scoped
    ids = tuple(add(services, f"egress-{index}") for index in range(8))
    if warm:
        services.registry["raccoon"] = SimpleNamespace(list_models=models)
        assert len(await account_model_tables(services, ids, raccoon_parallel=True)) == 8
        for cid, (at, table) in list(services.credential_model_cache.items()):
            services.credential_model_cache[cid] = (at - 301, table)
    previous = dict(services.credential_model_cache)
    versions = dict(services.credential_model_versions)
    entered, release, never = asyncio.Event(), asyncio.Event(), asyncio.Event()
    error = EgressUnavailable("ssh-route", retry_after=7)

    async def failed(data):
        if catalog.active == 4:
            entered.set()
        await release.wait()
        if int(data["uid"].rsplit("-", 1)[1]) < failures:
            raise error
        await never.wait()
        return await models(data)

    catalog = Catalog(failed)
    services.registry["raccoon"] = catalog
    request = asyncio.create_task(account_model_tables(services, ids, raccoon_parallel=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        with pytest.raises(EgressUnavailable) as failure:
            await asyncio.wait_for(request, 2)
        assert failure.value is error
        assert failure.value.retry_after == 7 and failure.value.code == "egress_unavailable"
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert services.credential_model_cache == previous
    assert services.credential_model_versions == versions
    assert catalog.active == catalog.clients == 0
    assert services.raccoon_catalog_slots._value == 4
    assert all(not services.credentials.edit_lock(cid).locked() for cid in ids)
    assert all(row["disabled"] == row["err_count"] == 0 and row["cooling_until"] is None
               for row in services.credentials.list_all())


async def test_default_catalog_keeps_original_egress_failure_fallback(scoped):
    services, _db = scoped
    cid = add(services, "default")

    async def failed(_data):
        raise EgressUnavailable("ssh-route", retry_after=7)

    services.registry["raccoon"] = SimpleNamespace(list_models=failed)
    assert await account_model_tables(services, (cid,)) == {cid: {}}
    assert cid in services.credential_model_cache
    assert services.raccoon_catalog_slots.requests == 0


async def test_missing_credential_data_and_registry_after_slot_wait_are_not_cached(
    scoped, monkeypatch,
):
    services, _db = scoped
    cid = add(services, "missing")
    services.registry["raccoon"] = SimpleNamespace(list_models=models)
    original = services.credentials.credential_data
    monkeypatch.setattr(services.credentials, "credential_data", lambda _cid: None)
    assert await account_model_tables(services, (cid,), raccoon_parallel=True) == {}
    assert not services.credential_model_cache
    monkeypatch.setattr(services.credentials, "credential_data", original)
    for _ in range(4):
        await services.raccoon_catalog_slots.acquire()
    request = asyncio.create_task(account_model_tables(services, (cid,), raccoon_parallel=True))
    try:
        await asyncio.wait_for(services.raccoon_catalog_slots.waiting.wait(), 2)
        services.registry.pop("raccoon")
        for _ in range(4):
            services.raccoon_catalog_slots.release()
        assert await asyncio.wait_for(request, 2) == {}
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert not services.credential_model_cache and not services.credential_model_versions
    assert services.raccoon_catalog_slots._value == 4


async def test_final_version_fence_does_not_delete_a_peers_new_valid_cache(scoped):
    services, _db = scoped
    first, second = (add(services, label) for label in ("original", "slow"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def catalog(data):
        if data["uid"] == "slow":
            entered.set()
            await release.wait()
        return await models(data)

    services.registry["raccoon"] = SimpleNamespace(list_models=catalog)
    request = asyncio.create_task(account_model_tables(
        services, (first, second), raccoon_parallel=True,
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        services.credentials.save_credential_data(
            first, {"uid": "replacement", "access_token": "new"},
        )
        fresh = await account_model_tables(services, (first,), raccoon_parallel=True)
        assert fresh == {first: {"replacement": Model(id="replacement")}}
        cache = services.credential_model_cache[first]
        version = services.credential_model_versions[first]
        release.set()
        assert await asyncio.wait_for(request, 2) == {second: {"slow": Model(id="slow")}}
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert services.credential_model_cache[first] == cache
    assert services.credential_model_versions[first] == version


async def test_changed_credential_during_network_failure_is_not_a_fallback(scoped):
    services, _db = scoped
    cid = add(services, "original")
    services.registry["raccoon"] = SimpleNamespace(list_models=models)
    assert (await account_model_tables(services, (cid,), raccoon_parallel=True))[cid]
    before, table = services.credential_model_cache[cid]
    services.credential_model_cache[cid] = (before - 301, table)

    async def failed(_data):
        services.credentials.save_credential_data(
            cid, {"uid": "replacement", "access_token": "new"},
        )
        raise httpx.ReadTimeout("offline catalog")

    services.registry["raccoon"] = SimpleNamespace(list_models=failed)
    assert await account_model_tables(services, (cid,), raccoon_parallel=True) == {}
    assert not services.credential_model_cache and not services.credential_model_versions
    assert services.raccoon_catalog_slots._value == 4
    row, = services.credentials.list_all()
    assert row["disabled"] == row["err_count"] == 0 and row["cooling_until"] is None


async def test_dispatch_enables_parallel_only_for_original_bound_credential_scope(
    scoped, monkeypatch,
):
    services, _db = scoped
    cid = add(services, "selected")
    add(services, "outside")
    services.model_aliases = {}
    principal = ApiKeyPrincipal(
        "root", provider_binding="raccoon", credential_ids=(cid,),
        allowed_models="allowed@raccoon", user_allowed_models="allowed@raccoon",
    )
    seen = []

    async def catalog(_services, ids, binding, *, raccoon_parallel):
        assert raccoon_parallel is True
        seen.append((ids, binding))
        raise InvalidRequest("selected catalog reached")

    monkeypatch.setattr(endpoints, "account_model_tables", catalog)
    request = parse_chat_request({
        "model": "allowed@raccoon", "messages": [{"role": "user", "content": "offline"}],
    })
    with pytest.raises(InvalidRequest, match="selected catalog reached"):
        await endpoints.dispatch_chat(
            services, SimpleNamespace(), services.settings, SimpleNamespace(), principal, request,
        )
    assert seen == [((cid,), "raccoon")]


async def test_mixed_miora_chat_helper_waits_for_the_complete_raccoon_bound_pool(scoped):
    services, _db = scoped
    rc_ids = tuple(add(services, f"rc-{index}") for index in range(6))
    miora = add(services, "miora", provider="miora")
    other = add(services, "other", provider="trae")
    outside = add(services, "outside")
    entered, release, miora_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    active = peak = 0
    attempted = []

    async def rc_catalog(data):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        attempted.append(data["uid"])
        if active == 4:
            entered.set()
        try:
            await release.wait()
            return await models(data)
        finally:
            active -= 1

    async def miora_catalog(data):
        miora_done.set()
        return await models(data)

    async def receive():
        return await asyncio.Future()

    services.registry.update(
        raccoon=SimpleNamespace(list_models=rc_catalog),
        miora=SimpleNamespace(list_models=miora_catalog),
        trae=SimpleNamespace(list_models=models),
    )
    selected = (*rc_ids, miora, other)
    binding = "miora,raccoon,trae"
    principal = ApiKeyPrincipal("root", credential_ids=selected, provider_binding=binding)
    chat = parse_chat_request({"model": "rc-0", "messages": [{"role": "user", "content": "hi"}]})
    request = asyncio.create_task(endpoints._chat_miora_catalog(
        services, SimpleNamespace(receive=receive, scope={}), SimpleNamespace(), chat,
        principal, selected, binding,
    ))
    try:
        await asyncio.wait_for(miora_done.wait(), 2)
        await asyncio.wait_for(entered.wait(), 2)
        assert not request.done()  # A ready Miora peer cannot cancel the RC legal pool.
        release.set()
        tables = await asyncio.wait_for(request, 2)
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert set(tables) == set(selected) and outside not in services.credential_model_cache
    assert attempted == [f"rc-{index}" for index in range(6)]
    assert active == 0 and peak == 4 and services.raccoon_catalog_slots.requests == 6
