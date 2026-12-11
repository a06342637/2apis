"""批量 Miora 导入独立账号、北京时间默认昵称与重导保护；仅假票据。"""

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.api import admin_credentials
from src.api.credential_login import save_login_credential
from src.auth.users import DbUserStore, create_password_hash
from src.config import Settings
from src.db.crypto import CredentialCipher
from src.db.repo import AuditRepository, CredentialRepository, UserRepository
from src.provider.miora import MioraProvider
from src.webapp.handlers import register_exception_handlers
from tests.api.test_api_key_reveal import headers
from tests.db.test_api_key_reveal import db as db
from tests.helpers.constants import SECRET


@pytest.fixture
def batch_app(db):
    users = UserRepository(db)
    users.create("alice", create_password_hash("synthetic-password"), role="admin")
    credentials = CredentialRepository(db, CredentialCipher(SECRET))
    probes = []
    services = SimpleNamespace(settings=Settings(_env_file=None, APP_SECRET=SECRET),
        users=DbUserStore(users), credentials=credentials,
        registry={"miora": MioraProvider(),
                  "codebuddy": SimpleNamespace(import_credential=lambda raw: raw)},
        schedule_probe=lambda cid: probes.append(cid), audit=AuditRepository(db))
    app = FastAPI()
    app.state.services = services
    app.include_router(admin_credentials.create_router(services))
    register_exception_handlers(app)
    return SimpleNamespace(app=app, services=services, probes=probes)


async def import_rows(app, items, *, batch=True):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
        base_url="http://testserver") as client:
        response = await client.post("/api/credentials/batch-import" if batch
            else "/api/credentials", headers=headers(), json={"items": items} if batch else items)
    assert response.status_code == 200, response.text
    return response.json()


def item(token, nickname="", **credential):
    return {"provider": "miora", "nickname": nickname,
            "credential": {"authToken": token, **credential}}


def names(app):
    return {row["id"]: row["nickname"] for row in app.services.credentials.list_all()}


def freeze_clock(monkeypatch):
    timezones = []

    class Clock:
        @staticmethod
        def now(tz):
            timezones.append(tz.key)
            return datetime(2026, 11, 25, 18, 15, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(admin_credentials, "datetime", Clock)
    return timezones


async def test_default_batch_names_use_beijing_time_and_only_unnamed_new_sequence(
        batch_app, monkeypatch):
    zones = freeze_clock(monkeypatch)
    response = await import_rows(batch_app, [
        item("synthetic-first", "  "),
        item("synthetic-email", " mail@example.com "),
        item("synthetic-first"),
        {"provider": "codebuddy", "credential": {"token": "synthetic-other"}},
        {"provider": "unknown", "credential": {}},
        item("synthetic-last"),
    ])
    assert zones == ["Asia/Shanghai"]
    assert [row["index"] for row in response["created"]] == [0, 1, 3, 5]
    assert response["skipped"] == [{"index": 2, "reason": "duplicate", "duplicate_type": "batch"}]
    assert response["failed"][0]["index"] == 4
    assert list(names(batch_app).values()) == [
        "20261126-021530-001", "mail@example.com", "", "20261126-021530-002"]
    assert len(batch_app.probes) == 4


async def test_existing_identity_is_skipped_without_changes(batch_app, monkeypatch):
    freeze_clock(monkeypatch)
    first = await import_rows(batch_app, [item("synthetic-old", "custom", uid="user-1")])
    cid = first["created"][0]["id"]
    before = batch_app.services.credentials.credential_data(cid)
    response = await import_rows(batch_app, [
        item("synthetic-renewed", "different", uid="user-1"),
        item("synthetic-rotated", uid="user-1"), item("synthetic-new-account"),
    ])
    assert [row["index"] for row in response["created"]] == [2]
    assert response["skipped"] == [
        {"index": 0, "reason": "duplicate", "duplicate_type": "existing"},
        {"index": 1, "reason": "duplicate", "duplicate_type": "batch"},
    ]
    assert names(batch_app)[cid] == "custom"
    assert len(batch_app.probes) == 2
    assert batch_app.services.credentials.credential_data(cid) == before


async def test_opaque_exact_duplicate_is_skipped_but_email_does_not_guess_identity(batch_app):
    first = await import_rows(batch_app, [item("synthetic-opaque", "old-name", refreshToken="r1")])
    cid = first["created"][0]["id"]
    response = await import_rows(batch_app, [
        item("synthetic-opaque", "same@example.com", refreshToken="r1"),
        item("synthetic-opaque", "same@example.com", refreshToken="r1"),
        item("synthetic-different", "same@example.com", refreshToken="r2"),
    ])
    assert [row["index"] for row in response["created"]] == [2]
    assert [row["duplicate_type"] for row in response["skipped"]] == ["existing", "batch"]
    assert names(batch_app)[cid] == "old-name"
    assert len(names(batch_app)) == 2


async def test_single_import_and_non_miora_batch_keep_old_nickname_contract(batch_app, monkeypatch):
    def unexpected_default():
        raise AssertionError("single import must not create a batch name factory")

    with monkeypatch.context() as context:
        context.setattr(admin_credentials, "_miora_batch_nickname_factory", unexpected_default)
        result = await import_rows(batch_app, item("synthetic-single"), batch=False)
    assert names(batch_app)[result["id"]] == ""
    response = await import_rows(batch_app, [
        {"provider": "codebuddy", "credential": {"token": "same"}, "nickname": "first"},
    ])
    cid = response["created"][0]["id"]
    response = await import_rows(batch_app, [
        {"provider": "codebuddy", "credential": {"token": "same"}, "nickname": "new name"},
    ])
    assert response["created"] == [] and response["skipped"][0]["reason"] == "duplicate"
    assert names(batch_app)[cid] == "first"


async def test_login_default_callback_only_runs_for_new_unnamed_rows(batch_app, monkeypatch):
    services = batch_app.services
    called = []

    def default_name():
        called.append(1)
        return f"default-{len(called)}"

    fresh, merged = await save_login_credential(services, provider_id="miora",
        credential_data={"access_token": "opaque-one"}, nickname="", added_by="alice",
        new_nickname=default_name)
    assert merged is False and names(batch_app)[fresh] == "default-1"
    explicit, merged = await save_login_credential(services, provider_id="miora",
        credential_data={"uid": "user-one", "access_token": "old"}, nickname="custom",
        added_by="alice", new_nickname=default_name)
    assert merged is False and called == [1]
    updated, merged = await save_login_credential(services, provider_id="miora",
        credential_data={"uid": "user-one", "access_token": "new"}, nickname="",
        added_by="alice", new_nickname=default_name, merge_identical=True)
    assert updated == explicit and merged is True
    assert names(batch_app)[updated] == "custom" and called == [1]
    with monkeypatch.context() as context:
        context.setattr(services.credentials, "find_login_credential", lambda *_: "vanished")
        replacement, merged = await save_login_credential(services, provider_id="miora",
            credential_data={"uid": "user-two"}, nickname="", added_by="alice",
            new_nickname=default_name)
    assert replacement != "vanished" and merged is False
    assert names(batch_app)[replacement] == "default-2"


async def test_opt_in_exact_merge_is_canonical_and_default_does_not_rename(batch_app):
    services = batch_app.services
    old = services.credentials.add(provider="miora",
        credential_data={"refresh_token": "refresh", "access_token": "opaque"}, nickname="custom")

    def must_not_name():
        raise AssertionError("merge must not generate default nickname")

    merged_id, merged = await save_login_credential(services, provider_id="miora",
        credential_data={"access_token": "opaque", "refresh_token": "refresh"},
        nickname="", added_by="alice", new_nickname=must_not_name, merge_identical=True)
    assert merged_id == old and merged is True
    assert names(batch_app)[old] == "custom"
    # 只要认证内容不同就保留独立账号；相同邮箱不作为合并依据。
    new_id, merged = await save_login_credential(services, provider_id="miora",
        credential_data={"access_token": "opaque", "refresh_token": "different"},
        nickname="custom", added_by="alice", merge_identical=True)
    assert new_id != old and merged is False


@pytest.fixture
def memory_batch_app(memory_repo):
    credentials, db = memory_repo
    users = UserRepository(db)
    users.create("alice", create_password_hash("synthetic-password"), role="admin")
    probes = []
    services = SimpleNamespace(
        settings=Settings(_env_file=None, APP_SECRET=SECRET),
        users=DbUserStore(users),
        credentials=credentials,
        registry={
            "miora": MioraProvider(),
            "codebuddy": SimpleNamespace(import_credential=lambda raw: raw),
        },
        schedule_probe=lambda cid: probes.append(cid),
        audit=AuditRepository(db),
    )
    app = FastAPI()
    app.state.services = services
    app.include_router(admin_credentials.create_router(services))
    register_exception_handlers(app)
    return SimpleNamespace(app=app, services=services, probes=probes)


async def test_batch_import_update_existing_upgrades_old_miora_to_refreshable(memory_batch_app):
    batch_app = memory_batch_app
    # 先导入旧格式（仅 access_token，带 project_id，无 refresh_token）
    first = await import_rows(batch_app, [
        {
            "provider": "miora",
            "nickname": "dolt3z8@mexta.top",
            "tags": ["SG注册", "2026-12-07"],
            "credential": {
                "access_token": "synthetic-old-access",
                "uid": "755629636492374",
                "expires_at": 1797971091,
                "project_id": "proj-keep",
            },
        },
        item("synthetic-opaque-no-uid", "opaque-row"),
    ])
    cid = first["created"][0]["id"]
    rows_before = {row["id"]: row for row in batch_app.services.credentials.list_all()}
    assert rows_before[cid]["has_refresh_token"] is False

    # 勾选 update_existing=True 批量补齐 refresh_token：同 uid 原地更新并保留 project_id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=batch_app.app), base_url="http://testserver"
    ) as client:
        bad = await client.post(
            "/api/credentials/batch-import",
            headers=headers(),
            json={"items": [item("synthetic-x")], "update_existing": "yes"},
        )
        assert bad.status_code == 400
        res = await client.post(
            "/api/credentials/batch-import",
            headers=headers(),
            json={
                "update_existing": True,
                "items": [
                    {
                        "provider": "miora",
                        "nickname": "dolt3z8@mexta.top",
                        "tags": ["2026-12-11"],
                        "credential": {
                            "access_token": "synthetic-new-access",
                            "refresh_token": "synthetic-new-refresh",
                            "uid": "755629636492374",
                            "expires_at": 1798274419,
                        },
                    },
                    item("synthetic-opaque-no-uid", "opaque-row"),
                ],
            },
        )
        assert res.status_code == 200, res.text
        updated_body = res.json()

    assert len(updated_body["created"]) == 1
    assert updated_body["created"][0]["id"] == cid
    assert updated_body["created"][0]["merged"] is True
    assert updated_body["skipped"] == [
        {"index": 1, "reason": "duplicate", "duplicate_type": "existing"}
    ]
    merged_data = batch_app.services.credentials.credential_data(cid)
    assert merged_data == {
        "access_token": "synthetic-new-access",
        "refresh_token": "synthetic-new-refresh",
        "uid": "755629636492374",
        "expires_at": 1798274419,
        "project_id": "proj-keep",
    }
    rows_after = {row["id"]: row for row in batch_app.services.credentials.list_all()}
    assert rows_after[cid]["has_refresh_token"] is True

    # 重复提交完全一致的新凭证仍跳过，避免无意义写库和探活
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=batch_app.app), base_url="http://testserver"
    ) as client:
        dup = await client.post(
            "/api/credentials/batch-import",
            headers=headers(),
            json={
                "update_existing": True,
                "items": [
                    {
                        "provider": "miora",
                        "nickname": "dolt3z8@mexta.top",
                        "credential": {
                            "access_token": "synthetic-new-access",
                            "refresh_token": "synthetic-new-refresh",
                            "uid": "755629636492374",
                            "expires_at": 1798274419,
                            "project_id": "proj-keep",
                        },
                    }
                ],
            },
        )
    assert dup.status_code == 200
    assert dup.json()["created"] == []
    assert dup.json()["skipped"] == [
        {"index": 0, "reason": "duplicate", "duplicate_type": "existing"}
    ]


async def test_single_import_merge_preserves_miora_project_id(memory_batch_app):
    batch_app = memory_batch_app
    first = await import_rows(
        batch_app,
        {
            "provider": "miora",
            "nickname": "keep@mexta.top",
            "credential": {
                "access_token": "synthetic-old",
                "uid": "uid-proj",
                "project_id": "proj-123",
            },
        },
        batch=False,
    )
    second = await import_rows(
        batch_app,
        {
            "provider": "miora",
            "nickname": "keep@mexta.top",
            "credential": {
                "access_token": "synthetic-new",
                "refresh_token": "synthetic-rt",
                "uid": "uid-proj",
            },
        },
        batch=False,
    )
    assert second["id"] == first["id"] and second["merged"] is True
    assert batch_app.services.credentials.credential_data(first["id"]) == {
        "access_token": "synthetic-new",
        "refresh_token": "synthetic-rt",
        "uid": "uid-proj",
        "project_id": "proj-123",
    }
    # 新凭证显式给出 project_id 时覆盖旧值；旧账号无 project_id 时也不补空值。
    third = await import_rows(
        batch_app,
        {
            "provider": "miora",
            "nickname": "keep@mexta.top",
            "credential": {
                "access_token": "synthetic-third",
                "refresh_token": "synthetic-rt-2",
                "uid": "uid-proj",
                "project_id": "proj-override",
            },
        },
        batch=False,
    )
    assert third["id"] == first["id"] and third["merged"] is True
    assert (
        batch_app.services.credentials.credential_data(first["id"])["project_id"]
        == "proj-override"
    )

    no_proj_first = await import_rows(
        batch_app,
        {
            "provider": "miora",
            "credential": {"access_token": "synthetic-a", "uid": "uid-noproj"},
        },
        batch=False,
    )
    no_proj_second = await import_rows(
        batch_app,
        {
            "provider": "miora",
            "credential": {"access_token": "synthetic-b", "uid": "uid-noproj"},
        },
        batch=False,
    )
    assert no_proj_second["id"] == no_proj_first["id"] and no_proj_second["merged"] is True
    assert "project_id" not in batch_app.services.credentials.credential_data(no_proj_first["id"])
