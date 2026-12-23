"""按字段增量更新 `api_keys` 的可编辑列（管理台「编辑 Key」）。

校验（列白名单、空 changes）留在这里，实际写入走 `ApiKeyRepository.
update_editable_fields`——仓储是唯一能碰 `_db` 的地方，API/服务层不再越界。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .repo import ApiKeyRepository

#: 管理台可改的列。顺序即审计 detail 的字段顺序（稳定可读），与仓储同源。
EDITABLE_COLUMNS: tuple[str, ...] = ApiKeyRepository.EDITABLE_COLUMNS

_EDITABLE = frozenset(EDITABLE_COLUMNS)


def update_api_key_fields(repo: ApiKeyRepository, key_id: str, username: str,
                          changes: Mapping[str, Any]) -> bool:
    """按 `changes` 增量更新一把 Key 的可编辑列；返回 False = 不存在或不属于该用户。"""
    unknown = set(changes) - _EDITABLE
    if unknown:
        raise ValueError(f"不可编辑的列: {', '.join(sorted(unknown))}")
    if not changes:
        return True
    return repo.update_editable_fields(key_id, username, changes)
