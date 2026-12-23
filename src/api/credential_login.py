"""上游 OAuth 登录结果的落库策略：同一账号再次登录时合并，而不是新增一行。

为什么单独抽一层：三条登录路径（轮询 / 粘贴回调 `/upstream/complete` /
浏览器回调 `/authorize`）原来各写一份 `credentials.add(...)`，重新登录一律
新增。CodeArts / OfficeAce 的凭证会因 refresh_token 一次性作废、STS 到期等
原因需要重新登录；按旧行为每登一次池子里就多一条同账号凭证，选号、额度、
统计都会被重复账号污染。

合并键由 `provider/login_identity.py` 统一给（只能比稳定身份——CodeArts
`uid`、OfficeAce `account_id`），不能比整份 JSON：重新登录后 token / DPoP
私钥必然全变。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any

from ..compat.openai.request import InvalidRequest
from ..provider.login_identity import login_identities_for
from ..provider.probe_failure import relogin_reason
from ..request_context import credential_scope
from .deps import Services

logger = logging.getLogger(__name__)
_CHAT_CREDENTIAL_PROBES = frozenset({"officeace"})
LOGIN_VALIDATION_TIMEOUT_SECONDS = 5.0

#: 登录落库的渠道锁：单进程内同一渠道的「查 → 合并 → 新增」串行化。
#:
#: 为什么凭证级 `edit_lock` 不够：它按 `credential_id` 分键，而「第一次登录」
#: 还没有 id 可键。两个并发登录（两个标签页 / 轮询超时后重试）都查到 None →
#: 都走 `add()`，池子里就是两条同账号凭证，正是本模块要消除的重复。
#:
#: 为什么按渠道而不是按身份分键：同一次登录的别名集合可能不同（身份补全接口
#: 偶发失败时只有兜底键），按集合分键会让「{uid}」与「{uid, domain|user}」
#: 两把锁互不排斥，等于没锁。登录是低频人工动作（一天几次），渠道级串行
#: 完全够用；选号/聊天热路径不经过这里。
_login_locks: dict[str, asyncio.Lock] = {}


class DuplicateCredential(ValueError):
    """批量导入命中已有账号时跳过，不更新旧凭证。"""


def _replacement_identity(provider_id: str, data: dict) -> frozenset[str]:
    fields = {
        "codebuddy": ("user_id", "account_uid"),
        "codebuddy_intl": ("user_id", "account_uid"),
        "qoder": ("uid",),
        "trae": ("uid",),
        "lingxi": ("uid",),
    }
    if provider_id in fields:
        return frozenset(f"{field}:{data[field]}" for field in fields[provider_id]
                         if data.get(field))
    return login_identities_for(provider_id, data)


async def replace_credential(services: Services, credential_id: str, provider_id: str,
                             data: dict, *, oauth: bool = False) -> None:
    """Update only the selected row. OAuth must identify the same upstream account."""
    credentials = services.credentials
    async with credentials.edit_lock(credential_id):
        old = credentials.credential_data(credential_id)
        if old is None or credentials.provider_of(credential_id) != provider_id:
            raise InvalidRequest("当前账号已不存在或渠道不匹配。")
        before = _replacement_identity(provider_id, old)
        after = _replacement_identity(provider_id, data)
        matched = before.intersection(after)
        if before and after and not matched:
            raise InvalidRequest("新凭证属于其他上游账号，请使用当前账号重新提取。")
        if oauth and not matched:
            raise InvalidRequest("上游未提供可核对的账号身份，请粘贴当前账号的新凭证。")

        # Keep account-local settings that are omitted from exports or login responses.
        settings = set()
        if matched:
            settings.update({"web_cookie", "phone", "password", "quota_probe_mode"})
        if provider_id == "miora":
            settings.add("project_id")
        updated = {**data, **{key: old[key] for key in settings
                             if key in old and not data.get(key)}}
        if not credentials.merge_login_credential(credential_id, updated):
            raise InvalidRequest("当前账号已不存在。")


def _login_lock(provider_id: str) -> asyncio.Lock:
    lock = _login_locks.get(provider_id)
    if lock is None:
        lock = asyncio.Lock()
        _login_locks[provider_id] = lock
    return lock


async def save_login_credential(
        services: Services, *,
        provider_id: str,
        credential_data: dict[str, Any],
        nickname: str,
        added_by: str,
        tags: list[str] | None = None,
        new_nickname: Callable[[], str] | None = None,
        merge_identical: bool = False,
        skip_existing: bool = False,
) -> tuple[str, bool]:
    """登录结果落库，返回 `(credential_id, 是否为合并更新)`。

    - 有稳定身份且命中同渠道既有凭证 → 就地更新（解除硬禁用/冷却），保留
      `enabled` / `pinned` / `tags` / `added_by` / `created_at`。
    - 没有身份、没有命中、或命中行在加锁前被删除 → 新增。
    - `new_nickname` 只在未填写昵称的新增行生成默认名，合并不改旧昵称；
      `merge_identical` 可按完全一致的内容合并无稳定身份的手工导入凭证。

    **查 → 合并 → 新增整段持渠道登录锁**：`find_login_credential` 读库与
    `credentials.add` 写库之间若被并发登录插进来，两边都会查到「没有既有
    凭证」并各插一行。渠道级锁让同一渠道的并发登录串行化（登录是低频人工
    动作）；不同渠道互不阻塞。

    更新另走凭证级编辑锁：预刷新任务也是「解密 → await 上游 → 整份覆写」，
    不加锁时两边的快照会互相覆盖。
    """
    def nickname_for_new() -> str:
        return nickname or (new_nickname() if new_nickname is not None else "")

    def identity(data):
        return login_identities_for(provider_id, data)
    target = identity(credential_data)
    if not target and merge_identical:
        # 没有稳定uid时仅合并内容完全一致的凭证，不借邮箱/昵称猜账号身份。
        def exact_identity(data):
            encoded = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
            return frozenset({hashlib.sha256(encoded).hexdigest()})
        identity = exact_identity
        target = identity(credential_data)
    if not target:
        # 没有稳定身份 = 不能安全合并，直接新增（不加锁也没人有东西可抢）。
        credential_id = services.credentials.add(
            provider=provider_id, credential_data=credential_data,
            nickname=nickname_for_new(), added_by=added_by, tags=tags)
        return credential_id, False

    async with _login_lock(provider_id):
        existing_id = services.credentials.find_login_credential(
            provider_id, identity, target)
        if existing_id is not None:
            if skip_existing:
                raise DuplicateCredential("duplicate")
            async with services.credentials.edit_lock(existing_id):
                updated = credential_data
                if provider_id in ("miora", "raccoon"):
                    old = services.credentials.credential_data(existing_id)
                    if isinstance(old, dict):
                        keep = ("project_id",) if provider_id == "miora" else ("phone", "password")
                        preserved = {key: old[key] for key in keep
                                     if old.get(key) and not credential_data.get(key)}
                        if preserved:
                            updated = {**credential_data, **preserved}
                if services.credentials.merge_login_credential(
                        existing_id, updated, nickname):
                    return existing_id, True
        credential_id = services.credentials.add(
            provider=provider_id, credential_data=credential_data,
            nickname=nickname_for_new(), added_by=added_by, tags=tags)
        return credential_id, False


def _forget_pending(task: asyncio.Task, pending: list) -> None:
    with contextlib.suppress(ValueError):
        pending.remove(task)


def schedule_login_validation(services: Services, credential_id: str,
                              provider_id: str, pending: list) -> bool:
    """把登录后聊天凭据校验交给后台任务（COD-37，仅 officeace）。"""
    if provider_id not in _CHAT_CREDENTIAL_PROBES:
        return False
    task = asyncio.create_task(
        validate_login_credential(services, credential_id, provider_id))
    pending.append(task)
    task.add_done_callback(lambda done: _forget_pending(done, pending))
    return True


async def validate_login_credential(services: Services, credential_id: str,
                                    provider_id: str) -> str:
    """登录落库后只读校验聊天凭据（5s 上限）；仅 DEAD 写回需重新登录。"""
    if provider_id not in _CHAT_CREDENTIAL_PROBES:
        return ""
    provider = services.registry.get(provider_id)
    lister = getattr(provider, "list_models", None)
    if not callable(lister):
        return ""
    try:
        data = services.credentials.credential_data(credential_id)
    except Exception:  # noqa: BLE001 - 解密失败等不阻断登录
        logger.warning("登录后校验跳过 %s：取不到凭证明文", credential_id)
        return ""
    if data is None:
        return ""
    try:
        with credential_scope(credential_id):
            await asyncio.wait_for(lister(data),
                                   timeout=LOGIN_VALIDATION_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("登录后校验未完成 %s：上游 %.0fs 内没有响应",
                       credential_id, LOGIN_VALIDATION_TIMEOUT_SECONDS)
        return ""
    except Exception as error:  # noqa: BLE001 - 校验失败不影响登录结果
        reason = relogin_reason(provider_id, error, provider)
        if reason:
            services.credentials.mark_relogin_required(credential_id, reason)
            logger.warning("登录后校验失败 %s：%s", credential_id, reason)
            return reason
    return ""
