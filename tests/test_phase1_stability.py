"""Phase 1 P0 稳定性与安全修复回归单测（零 Schema 变更）。"""

from __future__ import annotations

import os

import httpx
import pytest

from src.api.admin_backups import verify_and_stage
from src.auth.access import model_allowed
from src.db.backup import PENDING_META, backup_database
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.db.repo import ApiKeyRepository
from src.netaddr import is_loopback_host
from src.observability.otlp import _post_json


@pytest.mark.parametrize("host,expected", [
    (None, False),
    ("", False),
    ("localhost", True),
    ("LOCALHOST", True),
    ("127.0.0.1", True),
    ("127.0.0.2", True),
    ("::1", True),
    ("[::1]", True),
    ("203.0.113.10", False),
    ("example.com", False),
])
def test_is_loopback_host(host, expected):
    assert is_loopback_host(host) is expected


def test_model_allowed_glob_does_not_escalate_across_separators():
    """glob 白名单只对真实请求名匹配：`deepseek-v4-*` 不能命中 `deepseek-v4.1-flash`。"""
    assert model_allowed("deepseek-v4-pro", "deepseek-v4-*") is True
    assert model_allowed("deepseek-v4.1-flash", "deepseek-v4-*") is False
    # 精确模式允许分隔符变体
    assert model_allowed("kimi-k3-1-pro", "kimi-k3.1-pro") is True
    assert model_allowed("hy4-flash", "hy4flash") is True
    assert model_allowed("other-model", "hy4flash") is False


async def test_otlp_post_json_disables_trust_env(monkeypatch):
    """OTLP 导出显式 trust_env=False，避免宿主代理环境变量经手采集令牌。"""
    seen: dict[str, object] = {}

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, json, headers):
            seen["url"] = url
            seen["json"] = json
            seen["headers"] = headers
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    await _post_json("https://collector.example/v1/metrics", {"a": 1}, {"x-tok": "t"})
    assert seen["trust_env"] is False


def test_api_key_repo_update_editable_fields_rejects_unknown_column():
    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        repo = ApiKeyRepository(db)
        created = repo.create("alice", "k1")
        with pytest.raises(ValueError, match="不可编辑的列"):
            repo.update_editable_fields(created["id"], "alice", {"key_digest": "x"})
    finally:
        db.close()


def test_verify_and_stage_rolls_back_atomically(tmp_path, monkeypatch):
    """meta 写盘失败时不误删既有 pending；替换 pending 后失败时清理 pending 与临时 meta。"""
    src_db = tmp_path / "app.sqlite3"
    db = Database(src_db, strict_permissions=False)
    apply_schema(db.connect())
    db.close()
    valid_backup = backup_database(src_db, keep=5, directory=tmp_path / "baks")

    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    pending = restore_dir / "pending.sqlite3"
    meta_path = restore_dir / PENDING_META
    pending.write_bytes(b"existing-valid-pending")
    meta_path.write_text('{"filename":"old.sqlite3"}', encoding="utf-8")

    # 1) 在替换 pending 之前失败 → 保留原有 pending 与 meta
    temp1 = restore_dir / "upload1.tmp"
    temp1.write_bytes(valid_backup.read_bytes())
    real_replace = os.replace

    def fail_first_replace(src, dst):
        raise OSError("disk full before swap")

    monkeypatch.setattr(os, "replace", fail_first_replace)
    with pytest.raises(OSError, match="disk full"):
        verify_and_stage(pending, temp1, filename="new.sqlite3", size=temp1.stat().st_size)
    assert pending.read_bytes() == b"existing-valid-pending"
    assert list(restore_dir.glob(f"{PENDING_META}.*.tmp")) == []

    # 2) 在替换 pending 之后、写 meta replace 时失败 → 清理 pending 与 meta
    monkeypatch.setattr(os, "replace", real_replace)
    temp2 = restore_dir / "upload2.tmp"
    temp2.write_bytes(valid_backup.read_bytes())
    calls = {"n": 0}

    def fail_second_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("meta swap failed")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_second_replace)
    with pytest.raises(OSError, match="meta swap failed"):
        verify_and_stage(pending, temp2, filename="new2.sqlite3", size=temp2.stat().st_size)
    assert not pending.exists()
    assert not meta_path.exists()
    assert list(restore_dir.glob(f"{PENDING_META}.*.tmp")) == []
