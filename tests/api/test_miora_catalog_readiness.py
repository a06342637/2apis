"""Scoped catalog latency and cancellation, with no real upstream or persistent credentials."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.requests import ClientDisconnect

from src.api import account_models, endpoints
from src.api.deps import ApiKeyPrincipal
from src.compat.openai.request import parse_chat_request
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.affinity import ConversationAffinity
from src.engine.executor import Executor, ExecutorDeps, NoHealthyCredential
from src.engine.half_open import HalfOpenGuard
from src.engine.inflight import InflightGuard
from src.engine.scheduler import ErrorOutcome, Scheduler
from src.key_quota import KeyQuota, KeyQuotaGuard
from src.provider.base import Event, EventKind, Model, Quota, UpstreamProtocolViolation
from src.provider.miora import MioraProvider
from src.request_context import MIORA_CATALOG_SCOPE_KEY
from src.webapp.access_log import RequestLogMiddleware
from tests.helpers.constants import SECRET

SG = "deepseek-v4.1-flash-sg"
TABLE = {SG: Model(SG, credit_rate=1)}


@pytest.fixture()
def scoped():
    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        credentials = CredentialRepository(db, CredentialCipher(SECRET))
        ids = {label: credentials.add(provider="miora", credential_data={"uid": label})
               for label in ("fast", "slow", "outside")}
        provider = SimpleNamespace()
        services = SimpleNamespace(
            credentials=credentials, registry={"miora": provider}, credential_model_cache={},
            credential_model_versions={}, credential_model_display_cache={},
            miora_catalog_slots=asyncio.Semaphore(3),
        )
        executor = Executor(ExecutorDeps(
            credentials=credentials, scheduler=Scheduler(), providers=services.registry,
            affinity=ConversationAffinity(ttl_seconds=60), inflight=InflightGuard(lambda: 1),
        ))
        yield services, executor, provider, ids
    finally:
        db.close()


def chat(*, session=None):
    raw = {"model": SG, "messages": [{"role": "user", "content": "Hello"}]}
    if session is not None:
        raw["conversation_id"] = session
    return parse_chat_request(raw)


@pytest.mark.parametrize("stream", [False, True])
async def test_bound_chat_uses_fast_sg_catalog_and_cancels_the_remaining_load(
    scoped, monkeypatch, stream, caplog,
):
    services, executor, _, ids = scoped
    selected = (ids["fast"], ids["slow"])
    for label in ("fast", "slow"):
        services.credentials.save_credential_data(
            ids[label], {"uid": label, "access_token": f"fixture-{label}"},
        )
    moments = iter([1.0, 1.25])
    monkeypatch.setattr(endpoints, "time", SimpleNamespace(perf_counter=lambda: next(moments)))
    caplog.set_level("INFO", logger="src.access")
    pending = asyncio.Event()
    closed = asyncio.Event()
    calls = set()

    async def fetch_models(credential):
        calls.add(credential.uid)
        if credential.uid == "fast":
            await pending.wait()
            return list(TABLE.values())
        assert credential.uid == "slow"
        pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def stream_chat(credential, _payload, model):
        assert closed.is_set()
        assert (credential.uid, model) == ("fast", SG)
        yield Event(kind=EventKind.CONTENT, content="verified SG")
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    async def unexpected_media(*_args, **_kwargs):
        pytest.fail("a matched ACP text model must not wait for the media directory")

    provider = MioraProvider(client=SimpleNamespace(fetch_models=fetch_models,
                                                   stream_chat=stream_chat))
    monkeypatch.setattr(provider.media_client, "catalog", unexpected_media)
    services.registry["miora"] = provider
    monkeypatch.setattr(account_models, "MIORA_CATALOG_SETTLE_SECONDS", 0)
    principal = ApiKeyPrincipal("root", credential_ids=selected, provider_binding="miora")
    services.settings = SimpleNamespace(default_model=SG)
    services.model_aliases = {}
    services.model_list_cache = {}
    services.key_quota = KeyQuotaGuard()
    services.user_quota = KeyQuotaGuard()
    app = FastAPI()
    app.state.services = services
    app.add_middleware(RequestLogMiddleware)

    @app.post("/v1/chat/completions")
    async def respond(request: Request):
        return await endpoints.dispatch_compat(
            executor, services.settings, request, principal, parse=parse_chat_request,
        )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        response = await asyncio.wait_for(client.post(
            "/v1/chat/completions", json={**chat().raw, "stream": stream},
        ), timeout=3)
    assert response.status_code == 200
    assert "verified SG" in response.text
    assert "miora_catalog_ms=250" in caplog.text
    assert closed.is_set() and calls == {"fast", "slow"}
    assert services.credential_model_cache[ids["fast"]][1] == TABLE
    assert ids["slow"] not in services.credential_model_cache
    assert not services.credentials.edit_lock(ids["slow"]).locked()


async def test_ready_sg_chat_skips_media_but_full_listing_still_loads_it(scoped, monkeypatch):
    services, executor, _, ids = scoped
    account = ids["fast"]
    services.credentials.save_credential_data(account, {"uid": "fast", "access_token": "fixture"})
    text_calls, media_calls = [], []
    release_media = asyncio.Event()
    media = Model("fixture-image", account_available=False,
                  gateway_endpoints=("/v1/images/generations",))

    async def fetch_text(credential):
        text_calls.append(credential.uid)
        return list(TABLE.values())

    async def fetch_media(credential, *, include_unavailable):
        assert include_unavailable
        media_calls.append(credential.uid)
        await release_media.wait()
        return [media]

    provider = MioraProvider(client=SimpleNamespace(fetch_models=fetch_text))
    monkeypatch.setattr(provider.media_client, "catalog", fetch_media)
    services.registry["miora"] = provider
    ready = executor.miora_catalog_readiness(chat(), "root", (account,), ("", ""))
    async with asyncio.timeout(1):
        for _ in range(2):
            assert await account_models.account_model_tables(
                services, (account,), "miora", ready_for_chat=ready, exact_chat_model=SG,
            ) == {account: TABLE}
    assert text_calls == ["fast"] and media_calls == []
    assert services.credential_model_display_cache[account] is None
    release_media.set()
    assert await account_models.account_model_tables(
        services, (account,), "miora", include_unavailable=True,
    ) == {account: {**TABLE, media.id: media}}
    assert media_calls == ["fast"] and text_calls == ["fast", "fast"]
    assert await account_models.account_model_tables(services, (account,), "miora") == {
        account: TABLE,
    }


@pytest.mark.parametrize("model,mapped,expected", [
    ("deepseek-v4.1-flash-sg@miora", None, SG),
    (SG, SG.upper(), SG),
    (SG, "a-different-id", None),
    ("auto", None, None),
])
async def test_catalog_shortcut_requires_an_explicit_non_redirected_model(
    scoped, monkeypatch, model, mapped, expected,
):
    services, executor, _, ids = scoped
    services.model_aliases = {"miora": {SG: mapped}} if mapped else {}
    selected = (ids["fast"],)
    seen = []

    async def catalog(_services, accounts, binding, *, ready_for_chat, exact_chat_model,
                      raccoon_parallel):
        assert raccoon_parallel is True
        assert accounts == selected and binding == "miora" and callable(ready_for_chat)
        seen.append(exact_chat_model)
        return {ids["fast"]: TABLE}

    async def receive():
        return await asyncio.Future()

    monkeypatch.setattr(endpoints, "account_model_tables", catalog)
    req = parse_chat_request({**chat().raw, "model": model})
    result = await asyncio.wait_for(endpoints._chat_miora_catalog(
        services, SimpleNamespace(receive=receive, scope={}), executor, req,
        ApiKeyPrincipal("root"), selected, "miora",
    ), timeout=2)
    assert seen == [expected] and result == {ids["fast"]: TABLE}


@pytest.mark.parametrize("rotate", [False, True])
async def test_failed_full_catalog_cannot_promote_chat_only_cache(scoped, rotate):
    services, _, _, ids = scoped
    account = ids["fast"]
    services.credentials.save_credential_data(account, {"uid": "fast", "access_token": "fixture"})
    fail = False

    async def fetch_text(_credential):
        if fail:
            raise UpstreamProtocolViolation("fixture catalog unavailable")
        return list(TABLE.values())

    services.registry["miora"] = MioraProvider(client=SimpleNamespace(fetch_models=fetch_text))
    args = (services, (account,), "miora")
    assert await account_models.account_model_tables(*args, exact_chat_model=SG) == {account: TABLE}
    cached = services.credential_model_cache[account]
    if rotate:
        services.credentials.save_credential_data(
            account, {"uid": "fast", "access_token": "replacement"},
        )
    fail = True
    assert await account_models.account_model_tables(*args, include_unavailable=True) == {
        account: {},
    }
    if rotate:
        assert services.credential_model_cache[account][1] == {}
    else:
        assert services.credential_model_cache[account] == cached
        assert services.credential_model_display_cache[account] is None
        assert await account_models.account_model_tables(*args, exact_chat_model=SG) == {
            account: TABLE,
        }


@pytest.mark.parametrize("priority", ["manual", "affinity"])
def test_catalog_readiness_preserves_in_scope_priority(scoped, priority):
    services, executor, _, ids = scoped
    req = chat(session="catalog-priority")
    if priority == "manual":
        services.credentials.set_pinned(ids["slow"])
    else:
        executor._deps.affinity.remember(req.raw, "root", ids["slow"])
    ready = executor.miora_catalog_readiness(req, "root", (ids["fast"], ids["slow"]), ("", ""))
    assert not ready({ids["fast"]: TABLE})
    assert ready({ids["fast"]: TABLE, ids["slow"]: TABLE})


def test_catalog_readiness_uses_exact_model_scope_and_live_capacity(scoped):
    services, executor, _, ids = scoped
    fast = ids["fast"]
    ready = executor.miora_catalog_readiness(chat(), "root", (fast,), ("", ""))
    assert not ready({fast: {}})
    assert not ready({ids["outside"]: TABLE})
    regular = "deepseek-v4.1-flash"
    assert not ready({fast: {regular: Model(regular)}})
    assert ready({fast: TABLE})
    executor._deps.inflight.acquire(fast)
    assert not ready({fast: TABLE})
    executor._deps.inflight.release(fast)
    services.credentials.save_quota(fast, Quota(remaining=0, total=100))
    assert not ready({fast: TABLE})


async def test_catalog_settle_rechecks_readiness_before_cancelling(scoped, monkeypatch):
    services, executor, provider, ids = scoped
    started = asyncio.Event()
    probe = asyncio.Event()
    allow_slow = asyncio.Event()
    fast = ids["fast"]
    slow = ids["slow"]

    async def list_models(data):
        if data["uid"] == "fast":
            await started.wait()
        else:
            started.set()
            await allow_slow.wait()
        return list(TABLE.values())

    provider.list_models = list_models
    ready = executor.miora_catalog_readiness(chat(), "root", (fast, slow), ("", ""))
    attempts = []

    def check(tables):
        attempts.append(ready(tables))
        if len(attempts) == 1:
            executor._deps.inflight.acquire(fast)
        else:
            probe.set()
        return attempts[-1]

    monkeypatch.setattr(account_models, "MIORA_CATALOG_SETTLE_SECONDS", 0)
    load = asyncio.create_task(account_models.account_model_tables(
        services, (fast, slow), "miora", ready_for_chat=check,
    ))
    try:
        await asyncio.wait_for(probe.wait(), timeout=3)
        assert attempts == [True, False] and not load.done()
        allow_slow.set()
        assert await asyncio.wait_for(load, timeout=3) == {fast: TABLE, slow: TABLE}
    finally:
        allow_slow.set()
        await asyncio.gather(load, return_exceptions=True)
        executor._deps.inflight.release(fast)


async def test_catalog_ignores_timed_out_lock_without_adding_negative_entry(scoped, monkeypatch):
    services, executor, provider, ids = scoped
    selected = (ids["fast"], ids["slow"])

    async def list_models(data):
        assert data["uid"] == "fast"
        # This account is visible but does not offer the requested model.
        return [Model("ordinary")]

    provider.list_models = list_models
    monkeypatch.setattr(account_models, "MIORA_ACCOUNT_CATALOG_BUDGET_SECONDS", 0.05)
    ready = executor.miora_catalog_readiness(chat(), "root", selected, ("", ""))
    async with services.credentials.edit_lock(ids["slow"]):
        result = await asyncio.wait_for(account_models.account_model_tables(
            services, selected, "miora", ready_for_chat=ready,
        ), timeout=3)
    assert result == {ids["fast"]: {"ordinary": Model("ordinary")}}
    assert ids["slow"] not in services.credential_model_cache


async def test_disconnected_client_releases_a_pending_catalog_without_routing(monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()
    inbound = 0

    async def slow(_services, ids, binding, *, ready_for_chat, exact_chat_model, raccoon_parallel):
        assert raccoon_parallel is True
        assert ids == ("selected",) and binding == ""
        assert ready_for_chat is None and exact_chat_model is None
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def receive():
        nonlocal inbound
        inbound += 1
        if inbound == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await started.wait()
        return {"type": "http.disconnect"}

    monkeypatch.setattr(endpoints, "account_model_tables", slow)
    request = SimpleNamespace(receive=receive, scope={})
    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(endpoints._chat_miora_catalog(
            SimpleNamespace(), request, SimpleNamespace(), chat(),
            ApiKeyPrincipal("root"), ("selected",), "",
        ), timeout=3)
    assert inbound == 2 and stopped.is_set()
    assert request.scope[MIORA_CATALOG_SCOPE_KEY] >= 0


@pytest.mark.parametrize(("stream", "keepalive"), [(True, 0), (False, 0), (False, 60)])
async def test_disconnect_before_answer_releases_inference_and_quota(
    scoped, monkeypatch, stream, keepalive,
):
    from src.api import streaming

    services, executor, provider, ids = scoped
    entered, closed = asyncio.Event(), asyncio.Event()

    async def list_models(data):
        assert data["uid"] == "fast"
        return list(TABLE.values())

    async def stream_chat(data, _payload, model):
        assert (data["uid"], model) == ("fast", SG)
        entered.set()
        try:
            await asyncio.Event().wait()
            # Only cancellation can unblock the fake upstream in this test.
            yield Event(kind=EventKind.CONTENT, content="unexpected")
        finally:
            closed.set()

    async def receive():
        await entered.wait()
        return {"type": "http.disconnect"}

    provider.list_models, provider.stream_chat = list_models, stream_chat
    services.settings = SimpleNamespace(default_model=SG, nonstream_keepalive_seconds=keepalive)
    services.model_aliases, services.model_list_cache = {}, {}
    services.key_quota, services.user_quota = KeyQuotaGuard(), KeyQuotaGuard()
    quota = KeyQuota(max_concurrency=1)
    principal = ApiKeyPrincipal("root", key_id="key", quota=quota, user_quota=quota,
                                credential_ids=(ids["fast"],), provider_binding="miora")
    app = FastAPI()
    app.state.services = services
    request = Request({"type": "http", "app": app, "headers": []}, receive=receive)
    req = parse_chat_request({**chat().raw, "stream": stream})
    monkeypatch.setattr(streaming, "STREAM_START_GRACE_SECONDS", 60)
    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(endpoints.dispatch_chat(
            services, executor, services.settings, request, principal, req,
        ), timeout=2)
    assert entered.is_set() and closed.is_set()
    assert executor._deps.inflight.count(ids["fast"]) == 0
    assert services.key_quota.inflight("key") == services.user_quota.inflight("root") == 0


@pytest.mark.parametrize("change", ["none", "expired", "rotated"])
async def test_warm_catalog_only_skips_cold_work_if_same_version_is_ready(scoped, change):
    services, executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    calls = []

    async def list_models(data):
        calls.append(data["uid"])
        return list(TABLE.values())

    provider.list_models = list_models
    assert await account_models.account_model_tables(services, (fast,), "miora") == {fast: TABLE}
    if change == "expired":
        services.credential_model_cache[fast] = (
            time.monotonic() - account_models.ACCOUNT_MODEL_TTL_SECONDS, TABLE,
        )
    elif change == "rotated":
        services.credentials.save_credential_data(fast, {"uid": "fast", "new_ticket": True})
    ready = executor.miora_catalog_readiness(chat(), "root", (fast, slow), ("", ""))
    assert await account_models.account_model_tables(
        services, (fast, slow), "miora", ready_for_chat=ready,
    ) == ({fast: TABLE} if change == "none" else {fast: TABLE, slow: TABLE})
    assert calls.count("fast") == (1 if change == "none" else 2)
    assert ("slow" in calls) == (change != "none")


@pytest.mark.parametrize("read_options", [{}, {"force": True}, {"include_unavailable": True}])
async def test_catalog_list_collects_all_members_even_with_a_warm_result(scoped, read_options):
    services, executor, provider, ids = scoped
    selected = (ids["fast"], ids["slow"])

    async def list_models(_data):
        return list(TABLE.values())

    provider.list_models = list_models
    assert await account_models.account_model_tables(services, selected[:1], "miora") == {
        selected[0]: TABLE,
    }
    ready = (executor.miora_catalog_readiness(chat(), "root", selected, ("", ""))
             if read_options else None)
    result = await account_models.account_model_tables(
        services, selected, "miora", ready_for_chat=ready, **read_options,
    )
    assert result == dict.fromkeys(selected, TABLE)


@pytest.mark.parametrize("delay", [None, 0, 2])
def test_readiness_does_not_shortcut_for_a_paced_account(scoped, delay, monkeypatch):
    services, executor, provider, ids = scoped
    fast = ids["fast"]
    provider.queue_delay = lambda data: delay if data["uid"] == "fast" else None
    ready = executor.miora_catalog_readiness(chat(), "root", (fast,), ("", ""))
    assert ready({fast: TABLE}) is (delay == 0)
    monkeypatch.setattr(services.credentials, "credential_data", lambda _: None)
    assert not ready({fast: TABLE})


def test_readiness_respects_half_open_probe_owner(scoped):
    services, executor, _, ids = scoped
    fast = ids["fast"]
    guard = HalfOpenGuard()
    executor._deps.half_open = guard
    ready = executor.miora_catalog_readiness(chat(), "root", (fast,), ("", ""))
    assert ready({fast: TABLE})
    services.credentials.save_error(fast, ErrorOutcome(cooling_until=int(time.time()) - 5))
    assert guard.acquire((fast, ""))
    assert not ready({fast: TABLE})
    guard.release((fast, ""))
    assert ready({fast: TABLE})


async def test_preflight_timeout_closes_catalog_and_disconnect_watch(monkeypatch):
    closed = set()

    async def catalog(_services, _ids, _binding, *, ready_for_chat, exact_chat_model,
                      raccoon_parallel):
        assert raccoon_parallel is True
        assert ready_for_chat is None and exact_chat_model is None
        try:
            await asyncio.Event().wait()
        finally:
            closed.add("catalog")

    async def receive():
        try:
            await asyncio.Event().wait()
        finally:
            closed.add("receive")

    monkeypatch.setattr(endpoints, "account_model_tables", catalog)
    monkeypatch.setattr(endpoints, "MIORA_CATALOG_PREFLIGHT_SECONDS", 0.05)
    request = SimpleNamespace(receive=receive, scope={})
    with pytest.raises(NoHealthyCredential, match="model catalog timed out") as caught:
        await endpoints._chat_miora_catalog(
            SimpleNamespace(), request, SimpleNamespace(), chat(),
            ApiKeyPrincipal("root"), ("selected",), "",
        )
    assert closed == {"catalog", "receive"}
    assert request.scope[MIORA_CATALOG_SCOPE_KEY] >= 0
    assert caught.value.retry_after == 5


async def test_catalog_settle_can_collect_all_fast_peers(scoped):
    services, executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    release = asyncio.Event()

    async def list_models(data):
        if data["uid"] == "slow":
            await release.wait()
        return list(TABLE.values())

    provider.list_models = list_models
    ready = executor.miora_catalog_readiness(chat(), "root", (fast, slow), ("", ""))

    def allow_peer(tables):
        release.set()
        return ready(tables)

    result = await asyncio.wait_for(account_models.account_model_tables(
        services, (fast, slow), "miora", ready_for_chat=allow_peer,
    ), timeout=3)
    assert result == {fast: TABLE, slow: TABLE}


async def test_fast_listing_returns_once_each_subscription_and_policy_bucket_is_ready(
    scoped, monkeypatch,
):
    services, _executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    vip = services.credentials.add(provider="miora", credential_data={"uid": "vip"})
    services.credentials.save_quota(
        vip,
        Quota(
            remaining=100,
            total=100,
            probed_at=1_000,
            detail={"miora_subscription": {"tier": "pro", "status": "active", "vip": True}},
        ),
    )
    other = services.credentials.add(provider="codearts", credential_data={"uid": "ca"})
    other_calls = []

    class _OtherProvider:
        async def list_models(self, _data):
            other_calls.append("ca")
            return [Model("other-model")]

    services.registry["codearts"] = _OtherProvider()
    calls = []
    cancelled = asyncio.Event()

    async def list_models(data):
        calls.append(data["uid"])
        if data["uid"] == "slow":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        if data["uid"] == "vip":
            return [Model("vip-model")]
        return list(TABLE.values())

    provider.list_models = list_models
    monkeypatch.setattr(account_models, "MIORA_CATALOG_SETTLE_SECONDS", 0)
    # 1. 冷目录：fast(free) 与 vip(pro) 覆盖两个分桶即提前返回并取消慢账号 slow，
    #    不会拖满 25s；同批还覆盖跨分桶交错排布（free 有 2 个号、pro 有 1 个号）。
    cold = await asyncio.wait_for(
        account_models.account_model_tables(
            services, (fast, slow, vip), "miora", fast_listing=True,
        ),
        timeout=3,
    )
    await asyncio.wait_for(cancelled.wait(), timeout=3)
    assert set(cold) == {fast, vip}
    assert "vip-model" in cold[vip]

    # 2. 温目录（纯 Miora）：两个分桶都有缓存时零上游请求直接返回。
    calls.clear()
    warm = await account_models.account_model_tables(
        services, (fast, slow, vip), "miora", fast_listing=True,
    )
    assert set(warm) == {fast, vip}
    assert calls == []

    # 3. 温目录（混合 Miora + CodeArts）：Miora 跳过冷拉，CodeArts 照常拉取。
    mixed = await account_models.account_model_tables(
        services, (fast, slow, vip, other), "", fast_listing=True,
    )
    assert set(mixed) == {fast, vip, other}
    assert calls == []
    assert other_calls == ["ca"]


async def test_fast_listing_serves_stale_while_revalidating_in_background(scoped, monkeypatch):
    services, _executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    calls = []
    release = asyncio.Event()
    refresh_started = asyncio.Event()

    async def list_models(data):
        calls.append(data["uid"])
        if len(calls) > 1:
            refresh_started.set()
            await release.wait()
            return [Model("refreshed-model")]
        return list(TABLE.values())

    provider.list_models = list_models
    monkeypatch.setattr(account_models, "MIORA_CATALOG_SETTLE_SECONDS", 0)
    # 首次冷拉填充缓存（不带 model_refreshing/model_refresh_tasks 时也须安全降级）
    first = await account_models.account_model_tables(
        services, (fast,), "miora", fast_listing=True,
    )
    assert set(first) == {fast}
    assert calls == ["fast"]

    # 让缓存刚过 300s TTL（仍在 3600s 陈旧窗内）：无后台集合时仍可立即回旧目录不崩。
    ts, table = services.credential_model_cache[fast]
    services.credential_model_cache[fast] = (
        ts - account_models.ACCOUNT_MODEL_TTL_SECONDS - 10,
        table,
    )
    stale_no_bg = await account_models.account_model_tables(
        services, (fast, slow), "miora", fast_listing=True,
    )
    assert set(stale_no_bg) == {fast}
    assert calls == ["fast"]

    # 装配后台刷新集合：连续两次 /v1/models 都立即回旧表且后台去重只起一次刷新。
    services.model_refreshing = set()
    services.model_refresh_tasks = set()
    stale1 = await account_models.account_model_tables(
        services, (fast, slow), "miora", fast_listing=True,
    )
    await asyncio.wait_for(refresh_started.wait(), timeout=3)
    stale2 = await account_models.account_model_tables(
        services, (fast, slow), "miora", fast_listing=True,
    )
    assert set(stale1) == set(stale2) == {fast}
    assert len(services.model_refresh_tasks) == 1
    assert calls == ["fast", "fast"]

    release.set()
    await asyncio.gather(*list(services.model_refresh_tasks))
    assert not services.model_refreshing
    assert not services.model_refresh_tasks
    assert "refreshed-model" in services.credential_model_cache[fast][1]

    # 超过 3600s 硬陈旧上限则同步刷新，不再返回过期目录。
    ts2, table2 = services.credential_model_cache[fast]
    services.credential_model_cache[fast] = (
        ts2 - account_models.ACCOUNT_MODEL_STALE_SECONDS - 10,
        table2,
    )
    fresh = await account_models.account_model_tables(
        services, (fast,), "miora", fast_listing=True,
    )
    assert "refreshed-model" in fresh[fast]
    assert len(calls) == 3


def test_readiness_does_not_shortcut_for_an_inflight_account(scoped):
    from src.engine.inflight import InflightGuard

    services, executor, _, ids = scoped
    fast = ids["fast"]
    inflight = InflightGuard(lambda: 0)
    executor._deps.inflight = inflight
    ready = executor.miora_catalog_readiness(chat(), "root", (fast,), ("", ""))
    assert ready({fast: TABLE})
    inflight.acquire(fast)
    assert not ready({fast: TABLE})
    inflight.release(fast)
    assert ready({fast: TABLE})


async def test_chat_readiness_early_return_schedules_deduplicated_background_warmup(
    scoped, monkeypatch,
):
    services, executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    services.model_refreshing = set()
    services.model_refresh_tasks = set()
    warmup_started = asyncio.Event()
    release_warmup = asyncio.Event()
    slow_calls = 0

    async def list_models(data):
        nonlocal slow_calls
        if data["uid"] == "slow":
            slow_calls += 1
            if slow_calls == 1:
                await asyncio.Event().wait()
            warmup_started.set()
            await release_warmup.wait()
        return list(TABLE.values())

    provider.list_models = list_models
    monkeypatch.setattr(account_models, "MIORA_CATALOG_SETTLE_SECONDS", 0)
    ready = executor.miora_catalog_readiness(chat(), "root", (fast, slow), ("", ""))

    # 1. Cold start returns early on fast and starts background warmup for slow.
    first = await asyncio.wait_for(
        account_models.account_model_tables(
            services, (fast, slow), "miora", ready_for_chat=ready,
        ),
        timeout=3,
    )
    assert set(first) == {fast}
    await asyncio.wait_for(warmup_started.wait(), timeout=3)
    assert len(services.model_refresh_tasks) == 1

    # 2. Second request hits warm_miora on fast and deduplicates warmup for slow.
    second = await account_models.account_model_tables(
        services, (fast, slow), "miora", ready_for_chat=ready,
    )
    assert set(second) == {fast}
    assert len(services.model_refresh_tasks) == 1

    # 3. Once warmup finishes, slow is warm in cache and subsequent requests see both accounts.
    release_warmup.set()
    await asyncio.gather(*list(services.model_refresh_tasks))
    assert not services.model_refreshing
    assert slow in services.credential_model_cache
    both = await account_models.account_model_tables(
        services, (fast, slow), "miora", ready_for_chat=ready,
    )
    assert set(both) == {fast, slow}


async def test_chat_warmup_skips_busy_accounts_and_respects_cooldown(scoped):
    services, _executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    services.model_refreshing = set()
    services.model_refresh_tasks = set()
    fetched: list[str] = []

    async def list_models(data):
        fetched.append(data["uid"])
        return list(TABLE.values())

    provider.list_models = list_models
    # fast 持编辑锁、slow 正被 queue_delay=None 标记繁忙 → 预热安全跳过，零锁争用。
    provider.queue_delay = lambda data: None if data["uid"] == "slow" else 0.0
    async with services.credentials.edit_lock(fast):
        account_models._schedule_miora_chat_warmup(services, (fast, slow))
        await asyncio.gather(*list(services.model_refresh_tasks))
    assert fetched == []

    # 冷却期内同 key 不重复触发。
    account_models._schedule_miora_chat_warmup(services, (fast, slow))
    assert not services.model_refresh_tasks

    # 释放锁且 queue_delay 非 None（空闲）时，冷却结束后正常预热。
    services.miora_warmup_cooldowns.clear()
    account_models._schedule_miora_chat_warmup(services, (fast,))
    await asyncio.gather(*list(services.model_refresh_tasks))
    assert fetched == ["fast"]


async def test_account_model_tables_skips_expired_unrefreshable_credentials(scoped):
    services, _executor, provider, ids = scoped
    fast, slow = ids["fast"], ids["slow"]
    # slow 已过期且不可续签：目录拉取应直接跳过并清理旧缓存，不打上游。
    services.credentials.save_credential_data(slow, {"uid": "slow", "expires_at": 1})
    services.credential_model_cache[slow] = (0.0, dict(TABLE))
    fetched: list[str] = []

    async def list_models(data):
        fetched.append(data["uid"])
        return list(TABLE.values())

    provider.list_models = list_models
    tables = await account_models.account_model_tables(services, (fast, slow), "miora")
    assert set(tables) == {fast}
    assert fetched == ["fast"]
    assert slow not in services.credential_model_cache
