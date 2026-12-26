"""绑定账号的目录缓存与模型 union；不使用其它账号的目录兜底。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from typing import Any

import httpx

from ..auth.access import binding_allows, model_allowed, parse_provider_bindings
from ..db.crypto import CredentialDecryptError
from ..engine.scheduler import Candidate, ErrorOutcome
from ..error_text import error_text
from ..model_alias import parse_model_aliases
from ..provider.base import Model
from ..provider.miora.subscription import subscription_signature
from ..provider.naming import normalize_model_key
from ..provider.proxy import EgressUnavailable
from ..request_context import credential_scope, log_provider_scope
from .deps import Services
from .model_merge import _build_aliases, _merge_provider, _model_label, _sort_key, _visible

logger = logging.getLogger(__name__)
ACCOUNT_MODEL_TTL_SECONDS = 300
ACCOUNT_MODEL_STALE_SECONDS = 3600
MAX_ACCOUNT_MODEL_CACHES = 512
# A cold session/load can exceed 8s. Keep it bounded beneath the HTTP deadline.
MIORA_ACCOUNT_CATALOG_SECONDS = 20.0
# 整段预算含账号编辑锁、共享槽位与上游拉取，须短于聊天入口的 35s 整体预检。
MIORA_ACCOUNT_CATALOG_BUDGET_SECONDS = 25.0
MIORA_CATALOG_TIMEOUT_RETRY_SECONDS = 15.0
MIORA_CATALOG_SETTLE_SECONDS = 0.5
MIORA_WARMUP_COOLDOWN_SECONDS = 60.0
RACCOON_CATALOG_WORKERS = 4


async def _ready_miora_tables(
    tasks: dict[str, asyncio.Task[dict[str, Model] | None]],
    ready: Callable[[dict[str, dict[str, Model]]], bool],
) -> dict[str, dict[str, Model]]:
    """Use completed, in-scope results without waiting on unrelated slow accounts."""
    accounts = {task: account for account, task in tasks.items()}
    pending = set(accounts)
    tables: dict[str, dict[str, Model]] = {}

    def collect(done: set[asyncio.Task[dict[str, Model] | None]]) -> None:
        for task in done:
            if (table := task.result()) is not None:
                tables[accounts[task]] = table

    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        collect(done)
        if pending and ready(tables):
            # Coalesce fast peers so concurrent requests still have multiple accounts to choose.
            done, pending = await asyncio.wait(pending, timeout=MIORA_CATALOG_SETTLE_SECONDS)
            collect(done)
            if pending and ready(tables):
                for task in pending:
                    task.cancel()
                break
    return tables


def _forget(services: Services, account_id: str) -> None:
    services.credential_model_cache.pop(account_id, None)
    services.credential_model_versions.pop(account_id, None)
    services.credential_model_display_cache.pop(account_id, None)


def _remember(services: Services, account_id: str, entry: tuple[float, dict[str, Model]],
               version: str, display: dict[str, Model] | None) -> None:
    """按最近访问保留热目录，淘汰仅丢缓存，不改变 Key 的绑定集合。"""
    services.credential_model_cache.pop(account_id, None)
    services.credential_model_cache[account_id] = entry
    services.credential_model_versions[account_id] = version
    services.credential_model_display_cache[account_id] = display
    while len(services.credential_model_cache) > MAX_ACCOUNT_MODEL_CACHES:
        _forget(services, next(iter(services.credential_model_cache)))


def _raccoon_snapshot(
    services: Services, account_id: str,
) -> tuple[dict[str, Any], str] | None:
    """在 CID 锁内校验现存账号；等待槽位与 HTTP 后均不可沿用旧票据/成员状态。"""
    try:
        candidate = next((row for row in services.credentials.candidates()
                          if row.credential_id == account_id), None)
        if (candidate is None or candidate.provider != "raccoon"
                or not candidate.enabled or candidate.disabled
                or "raccoon" not in services.registry
                or candidate.is_token_expired_unrefreshable(int(time.time()))):
            _forget(services, account_id)
            return None
        data = services.credentials.credential_data(account_id)
        if data is None:
            _forget(services, account_id)
            return None
        version = hashlib.sha256(json.dumps(data, sort_keys=True,
            separators=(",", ":")).encode()).hexdigest()
        return data, version
    except Exception as error:  # noqa: BLE001 - 读票失败不能复用或发布旧账号目录
        reason = ("凭证解密失败" if isinstance(error, CredentialDecryptError)
                  else type(error).__name__)
        logger.warning("绑定账号目录凭证读取失败 %s: %s", account_id, reason)
        _forget(services, account_id)
        return None


def _raccoon_version_matches(services: Services, account_id: str, version: str) -> bool:
    snapshot = _raccoon_snapshot(services, account_id)
    if snapshot is None:
        return False
    if snapshot[1] != version:
        # 全池收齐前，另一个请求可能已缓存了新票；只丢仍非当前版本的旧表。
        if services.credential_model_versions.get(account_id) != snapshot[1]:
            _forget(services, account_id)
        return False
    return True


def _interleave_buckets(
    buckets: dict[tuple[str, str], list[Candidate]],
) -> list[Candidate]:
    """按不同订阅档位/白名单轮询交错排布，让首波并发覆盖每个档位。"""
    ordered: list[Candidate] = []
    queues = [list(items) for items in buckets.values()]
    while queues:
        next_queues: list[list[Candidate]] = []
        for queue in queues:
            ordered.append(queue.pop(0))
            if queue:
                next_queues.append(queue)
        queues = next_queues
    return ordered


def _schedule_scoped_miora_refresh(
    services: Services, account_ids: tuple[str, ...],
) -> None:
    """/v1/models 命中陈旧缓存后后台刷新各分桶代表账号（去重且随 lifespan 回收）。"""
    refreshing = getattr(services, "model_refreshing", None)
    tasks = getattr(services, "model_refresh_tasks", None)
    if refreshing is None or tasks is None:
        return
    key = "miora-scoped:" + ",".join(sorted(account_ids))
    if key in refreshing:
        return
    refreshing.add(key)

    async def run() -> None:
        try:
            await account_model_tables(services, account_ids, "miora", force=True)
        finally:
            refreshing.discard(key)

    task = asyncio.create_task(run())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _schedule_miora_chat_warmup(
    services: Services, account_ids: tuple[str, ...], *, exact_chat_model: str | None = None,
) -> None:
    """聊天冷启动提前返回后，后台低并发顺序预热其余空闲 Miora 账号目录。

    跳过正持锁（推理中）的账号并按 60s 冷却去重，避免后台预热与前台聊天争抢
    `account.lock` 与 `miora_catalog_slots` 造成 25s 目录超时。
    """
    refreshing = getattr(services, "model_refreshing", None)
    tasks = getattr(services, "model_refresh_tasks", None)
    if refreshing is None or tasks is None or not account_ids:
        return
    key = "miora-warmup:" + ",".join(sorted(account_ids))
    now = time.monotonic()
    cooldowns = getattr(services, "miora_warmup_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        services.miora_warmup_cooldowns = cooldowns
    last_at = cooldowns.get(key)
    if key in refreshing or (
        last_at is not None and now - last_at < MIORA_WARMUP_COOLDOWN_SECONDS
    ):
        return
    refreshing.add(key)
    cooldowns[key] = now

    async def run() -> None:
        try:
            provider = services.registry.get("miora")
            delay_for = getattr(provider, "queue_delay", None)
            for account_id in account_ids:
                if services.credentials.edit_lock(account_id).locked():
                    continue
                if callable(delay_for):
                    data = services.credentials.credential_data(account_id)
                    if data is None or delay_for(data) is None:
                        continue
                await account_model_tables(
                    services, (account_id,), "miora", exact_chat_model=exact_chat_model,
                )
        finally:
            refreshing.discard(key)

    task = asyncio.create_task(run())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def account_model_tables(
    services: Services, credential_ids: tuple[str, ...], provider_binding: str = "", *,
    include_unavailable: bool = False, force: bool = False,
    ready_for_chat: Callable[[dict[str, dict[str, Model]]], bool] | None = None,
    exact_chat_model: str | None = None,
    fast_listing: bool = False,
    raccoon_parallel: bool = False,
) -> dict[str, dict[str, Model]]:
    """仅加载已选启用账号；聊天可提前结束，显式目录读取仍收集所有就绪结果。"""
    if parse_provider_bindings(provider_binding) != ("miora",) or include_unavailable or force:
        # 完整目录、显式刷新和混合渠道仍须收集全量结果。
        ready_for_chat = None
        exact_chat_model = None
    selected = set(credential_ids)
    current = services.credentials.candidates()
    live = {candidate.credential_id for candidate in current}
    remembered = set(services.credential_model_cache) | set(services.credential_model_versions)
    for removed in remembered - live:
        _forget(services, removed)
    # 当前请求保留已有128份引用，批量超过缓存上限时不让逐个淘汰引起全量重拉。
    cached = dict(services.credential_model_cache)
    versions = dict(services.credential_model_versions)
    displays = dict(services.credential_model_display_cache)
    raccoon_versions: dict[str, str] = {}
    now_ts = int(time.time())
    candidates = []
    for candidate in current:
        if (
            candidate.credential_id in selected
            and candidate.enabled
            and not candidate.disabled
            and binding_allows(provider_binding, candidate.provider)
            and candidate.provider in services.registry
        ):
            if candidate.is_token_expired_unrefreshable(now_ts):
                _forget(services, candidate.credential_id)
                continue
            candidates.append(candidate)
    async def load(
        candidate: Candidate, *, cached_only: bool = False, allow_stale: bool = False,
    ) -> dict[str, Model] | None:
        account_id = candidate.credential_id
        lock = services.credentials.edit_lock(account_id)
        if cached_only and not allow_stale and lock.locked():
            return None
        # 缓存路径只做同步校验，不抢已解锁但仍有排队者的编辑锁。
        async with (nullcontext() if cached_only else lock):
            raccoon_chat = raccoon_parallel and candidate.provider == "raccoon"
            snapshot = _raccoon_snapshot(services, account_id) if raccoon_chat else None
            if raccoon_chat and snapshot is None:
                return None
            previous = services.credential_model_cache.get(account_id, cached.get(account_id))
            previous_version = services.credential_model_versions.get(
                account_id, versions.get(account_id))
            now = time.monotonic()
            max_age = ACCOUNT_MODEL_STALE_SECONDS if allow_stale else ACCOUNT_MODEL_TTL_SECONDS
            if cached_only and (previous is None or now - previous[0] >= max_age):
                return None
            try:
                data = snapshot[0] if snapshot is not None else (
                    services.credentials.credential_data(account_id))
                if data is None:
                    _forget(services, account_id)
                    return None
                version_data = data
                if candidate.provider == "miora":
                    version_data = {"credential": data, "subscription": subscription_signature(
                        services.credentials.quota_detail(account_id), now=int(time.time()))}
                version = hashlib.sha256(json.dumps(version_data, sort_keys=True,
                    separators=(",", ":")).encode()).hexdigest()
            except Exception as error:  # noqa: BLE001 - 解密/读票失败不得使用旧账号目录
                reason = ("凭证解密失败" if isinstance(error, CredentialDecryptError)
                          else type(error).__name__)
                logger.warning("绑定账号目录凭证读取失败 %s: %s", account_id, reason)
                _forget(services, account_id)
                return {}
            same = previous_version == version
            previous_display = services.credential_model_display_cache.get(
                account_id, displays.get(account_id, previous[1] if previous else {}))
            # None marks an ACP-only snapshot. Never present it as a full listing.
            if (not force and previous is not None and same
                    and now - previous[0] < max_age
                    and (previous_display is not None or exact_chat_model in previous[1])):
                if not allow_stale:
                    _remember(services, account_id, previous, version, previous_display)
                if raccoon_chat:
                    raccoon_versions[account_id] = version
                return previous_display if include_unavailable else previous[1]
            if cached_only:
                return None
            with credential_scope(account_id), log_provider_scope(candidate.provider):
                provider = services.registry[candidate.provider]
                try:
                    media_skipped = False
                    if candidate.provider == "miora":
                        async with services.miora_catalog_slots:
                            async with asyncio.timeout(MIORA_ACCOUNT_CATALOG_SECONDS):
                                for_chat = getattr(provider, "list_models_for_chat", None)
                                if exact_chat_model is not None and callable(for_chat):
                                    models, media_skipped = await for_chat(data, exact_chat_model)
                                else:
                                    models = await provider.list_models(data)
                    elif raccoon_chat:
                        # 必须先拿 CID 锁、验证热缓存，再占全局 HTTP 槽；followers 不占槽。
                        async with services.raccoon_catalog_slots:
                            snapshot = _raccoon_snapshot(services, account_id)
                            if snapshot is None:
                                return None
                            data, version = snapshot
                            same = previous_version == version
                            models = await provider.list_models(data)
                    else:
                        models = await provider.list_models(data)
                    entries = {model.id.lower(): model for model in models}
                    table = {lower: model for lower, model in entries.items()
                             if model.account_available is not False}
                    display = None if media_skipped else entries
                except Exception as error:  # noqa: BLE001 - 单账号失败不能扩大账号范围
                    if raccoon_chat and isinstance(error, EgressUnavailable):
                        # 显式出口未就绪是本地故障，不能记负缓存/续 TTL 或惩罚账号。
                        raise
                    if raccoon_chat and not _raccoon_version_matches(services, account_id, version):
                        return None
                    detail = error_text(error)
                    logger.warning("绑定账号目录拉取失败 %s: %s", account_id, detail)
                    body = getattr(error, "body", None)
                    resolver = getattr(provider, "disabled_reason", None)
                    reason = (
                        str(resolver(body) or "")
                        if isinstance(body, bytes) and callable(resolver)
                        else ""
                    )
                    if reason:
                        services.credentials.save_error(
                            account_id,
                            ErrorOutcome(disabled=True, disabled_reason=reason, err_count=0),
                        )
                        _forget(services, account_id)
                        return None
                    if previous_display is None and same:
                        # A failed refresh cannot promote or renew a chat-only snapshot.
                        return {}
                    table = previous[1] if previous is not None and same else {}
                    display = previous_display if previous is not None and same else {}
                    if candidate.provider == "miora" and isinstance(
                        error, (TimeoutError, httpx.TimeoutException)
                    ):
                        # 仅对瞬时超时做 15s 快速重试；协议异常走 5m TTL，避免打爆目录槽位。
                        now = (time.monotonic() + MIORA_CATALOG_TIMEOUT_RETRY_SECONDS
                               - ACCOUNT_MODEL_TTL_SECONDS)
            if raccoon_chat and not _raccoon_version_matches(services, account_id, version):
                return None
            _remember(services, account_id, (now, table), version, display)
            if raccoon_chat:
                raccoon_versions[account_id] = version
            return display if include_unavailable else table

    async def load_miora(candidate: Candidate) -> dict[str, Model] | None:
        budget = asyncio.timeout(MIORA_ACCOUNT_CATALOG_BUDGET_SECONDS)
        try:
            async with budget:
                return await load(candidate)
        except TimeoutError:
            # 槽位/编辑锁拥堵并非坏凭证。保留同批已完成结果，不为未完成账号
            # 写空目录缓存或改变健康状态；也不能在未校验凭证版本时复用旧表。
            logger.debug("Miora 账号目录预检超过总预算: %s", candidate.credential_id)
            return None

    miora_candidates = [candidate for candidate in candidates if candidate.provider == "miora"]
    other_candidates = [candidate for candidate in candidates if candidate.provider != "miora"]
    ready_check = ready_for_chat
    bucket_reps: tuple[str, ...] = ()
    if (
        fast_listing
        and ready_check is None
        and not include_unavailable
        and not force
        and miora_candidates
    ):
        # /v1/models 只需覆盖作用域内每个「订阅档位 × 账号白名单」分桶即可返回，
        # 避免 50 账号大组被目录槽位排满 25 秒触发客户端 timeout。
        allowed_by_id = {
            row["id"]: row["allowed_models"] for row in services.credentials.list_all()
        }
        now_epoch = int(time.time())
        buckets: dict[tuple[str, str], list[Candidate]] = {}
        for candidate in miora_candidates:
            sig = subscription_signature(
                services.credentials.quota_detail(candidate.credential_id), now=now_epoch,
            )
            buckets.setdefault(
                (sig, allowed_by_id.get(candidate.credential_id, "")), []
            ).append(candidate)
        miora_candidates = _interleave_buckets(buckets)
        bucket_ids = [tuple(item.credential_id for item in items) for items in buckets.values()]
        bucket_reps = tuple(members[0] for members in bucket_ids)

        def ready_for_listing(tables: dict[str, dict[str, Model]]) -> bool:
            return all(any(bool(tables.get(cid)) for cid in members) for members in bucket_ids)

        ready_check = ready_for_listing

    warm_miora: dict[str, dict[str, Model]] | None = None
    if ready_check is not None:
        # 先用版本已校验的新鲜目录；有候选时不启动将立刻被取消的冷目录拉取。
        warm = {candidate.credential_id: table for candidate in miora_candidates
                if (table := await load(candidate, cached_only=True)) is not None}
        if warm and ready_check(warm):
            warm_miora = warm
        elif bucket_reps:
            stale = {
                candidate.credential_id: table for candidate in miora_candidates
                if (table := await load(candidate, cached_only=True, allow_stale=True)) is not None
            }
            if stale and ready_check(stale):
                warm_miora = stale
                _schedule_scoped_miora_refresh(services, bucket_reps)
    if warm_miora is not None and not other_candidates:
        if ready_for_chat is not None:
            missing = tuple(
                candidate.credential_id for candidate in miora_candidates
                if candidate.credential_id not in warm_miora
            )
            _schedule_miora_chat_warmup(services, missing, exact_chat_model=exact_chat_model)
        return warm_miora

    raccoon_candidates = [candidate for candidate in other_candidates
                          if raccoon_parallel and candidate.provider == "raccoon"]
    sequential_candidates = [candidate for candidate in other_candidates
                             if not raccoon_parallel or candidate.provider != "raccoon"]
    raccoon_values: dict[str, dict[str, Model] | None] = {}
    queue = iter(raccoon_candidates)

    async def raccoon_worker() -> None:
        # request-owned 固定 worker，不为每个 CID 创建任务，也不提前丢掉合法池。
        for candidate in queue:
            raccoon_values[candidate.credential_id] = await load(candidate)

    # 账号锁仍去重；不同 Miora 账号不再串行等待前一个运行时。
    # 其他渠道保持原有顺序，同一 HTTP 请求被取消时同时关闭并 await 所有子任务。
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(RACCOON_CATALOG_WORKERS, len(raccoon_candidates))):
                group.create_task(raccoon_worker())
            miora_tasks = (
                {}
                if warm_miora is not None
                else {candidate.credential_id: group.create_task(load_miora(candidate))
                      for candidate in miora_candidates}
            )
            other = {candidate.credential_id: await load(candidate)
                     for candidate in sequential_candidates}
            partial = (
                await _ready_miora_tables(miora_tasks, ready_check)
                if ready_check is not None and miora_tasks
                else None
            )
    except* EgressUnavailable as errors:
        # TaskGroup 已取消并 await 所有兄弟；保留原类供既有 503/Retry-After handler 识别。
        raise errors.exceptions[0] from None
    miora_values = (
        warm_miora
        if warm_miora is not None
        else partial
        if partial is not None
        else {account_id: task.result() for account_id, task in miora_tasks.items()}
    )
    if ready_for_chat is not None and miora_candidates:
        missing = tuple(
            candidate.credential_id for candidate in miora_candidates
            if candidate.credential_id not in miora_values
        )
        _schedule_miora_chat_warmup(services, missing, exact_chat_model=exact_chat_model)
    # 某个 worker 完成后，等待其余合法池期间账号仍可能被删除/暂停/换票。
    for account_id, table in raccoon_values.items():
        if table is not None and not _raccoon_version_matches(
            services, account_id, raccoon_versions[account_id],
        ):
            raccoon_values[account_id] = None
    values = {**other, **raccoon_values, **miora_values}
    return {row.credential_id: table for row in candidates
            if (table := values.get(row.credential_id)) is not None}


def account_provider_tables(
    services: Services, tables: dict[str, dict[str, Model]]
) -> dict[str, dict[str, Model]]:
    """按账号模型白名单过滤后合并渠道表；账号删除或暂停立即从 union 抽掉。"""
    rows = {row["id"]: row for row in services.credentials.list_all()
            if row["enabled"] and not row["disabled"]}
    combined: dict[str, dict[str, Model]] = {}
    for account_id, table in tables.items():
        row = rows.get(account_id)
        if row is None:
            continue
        target = combined.setdefault(row["provider"], {})
        for lower, model in table.items():
            spec = row["allowed_models"]
            if model_allowed(normalize_model_key(_model_label(model)), spec):
                target[lower] = (
                    merge_account_model(target[lower], model) if lower in target else model)
    return combined


def merge_account_model(first: Model, second: Model) -> Model:
    """任一允许账号可用即可用，未知不能覆盖明确的拒绝；VIP要求仍保留。"""
    states = (first.account_available, second.account_available)
    available = True if True in states else False if False in states else None
    return replace(first, account_available=available,
                   required_account_tier=(
                       first.required_account_tier or second.required_account_tier),
                   account_unavailable_reason=None if available is True else (
                       first.account_unavailable_reason or second.account_unavailable_reason))


def restricted_entries(
    services: Services, tables: dict[str, dict[str, Model]],
    allowed_models: str = "", user_allowed_models: str = ""
) -> list[dict[str, Any]]:
    """为单个 Key 构造目录，不覆盖执行器共享的全池别名表。"""
    grouped: dict[str, dict[str, Any]] = {}
    failed = services.model_probes.failed()
    for provider, table in tables.items():
        visible = {lower: model
                   for lower, model in _visible(table, services.settings.blocklist_patterns).items()
                   if (provider, lower) not in failed}
        _merge_provider(grouped, provider, visible)
    entries = sorted(grouped.values(), key=_sort_key)
    _build_aliases(entries, parse_model_aliases(
        str(getattr(services.settings, "model_aliases", ""))))
    return [entry for entry in entries
            if model_allowed(entry["id"], allowed_models)
            and model_allowed(entry["id"], user_allowed_models)]
