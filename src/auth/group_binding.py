"""Key的组作用域每请求现读成员；损坏/删除/空组绝不隐式扩展到全池。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .account_binding import normalize_credential_ids
from .rbac import ForbiddenError

if TYPE_CHECKING:
    from ..db.groups import CredentialGroupRepository


def resolve_credential_scope(
    record: dict, groups: CredentialGroupRepository | None
) -> tuple[str, ...]:
    try:
        account_ids = normalize_credential_ids(record.get("credential_ids", []))
        group_ids = normalize_credential_ids(record.get("group_ids", []))
        if account_ids and group_ids:
            raise ValueError("credential_ids and group_ids cannot both be non-empty")
        if not group_ids:
            return tuple(account_ids)
        if groups is None:
            raise ValueError("credential group service unavailable")
        return groups.resolve(group_ids, record.get("provider_binding") or "")
    except ValueError as error:
        raise ForbiddenError(str(error)) from error


def resolve_effective_provider(
    record: dict,
    credential_ids: tuple[str, ...],
    groups: CredentialGroupRepository | None,
    credentials: Any | None = None,
) -> str:
    """分组/账号范围优先：渠道绑定为「自动」时，若所选分组或账号同属单一渠道则自动收口到该渠道。"""
    explicit = str(record.get("provider_binding") or "").strip()
    if explicit:
        return explicit
    group_ids = normalize_credential_ids(record.get("group_ids", []))
    if group_ids and groups is not None:
        providers = {
            str(group["provider"])
            for gid in group_ids
            if (group := groups.get(gid)) is not None and group.get("provider")
        }
        return next(iter(providers)) if len(providers) == 1 else ""
    if credential_ids and credentials is not None:
        providers = {
            provider
            for cid in credential_ids
            if (provider := credentials.provider_of(cid))
        }
        return next(iter(providers)) if len(providers) == 1 else ""
    return ""
