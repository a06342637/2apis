"""小浣熊扩展能力全链路测试：热配置分组、到期判定、外部续签、导入收尾与三端积分/换码端点。"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from src.api import admin_credentials
from src.api.credential_login import save_login_credential
from src.auth.users import DbUserStore
from src.compat.openai.request import InvalidRequest
from src.config import Settings
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import AuditRepository, CredentialRepository, UserRepository
from src.main import _onboard_raccoon_credential
from src.provider.raccoon.client import RaccoonClient, RaccoonProvider
from src.provider.token_expiry import credential_token_refreshable
from src.runtime_settings import GATEWAY_GROUPS, InvalidSetting, RuntimeSettings
from src.tasks.maintenance import MaintenanceQueue
from src.tasks.refresh import RefreshTask
from src.tasks.runner import TaskRunner
from src.webapp.handlers import register_exception_handlers
from tests.api.test_api_key_reveal import headers
from tests.helpers.constants import SECRET
from tests.helpers.stores import MemoryStore


def _make_jwt(sub: str, exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": sub, "exp": exp}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def test_raccoon_token_refreshable_and_runtime_settings():
    # 纯 token 哪怕带了无效 refresh_token，也不算可自动续签
    assert credential_token_refreshable(
        {"access_token": "tok", "refresh_token": "rt"}, provider="raccoon") is False
    # 配置外部续签端点且有 access_token → True
    assert credential_token_refreshable(
        {"access_token": "tok"}, provider="raccoon", raccoon_external_renew=True) is True
    assert credential_token_refreshable(
        {"access_token": ""}, provider="raccoon", raccoon_external_renew=True) is False
    # 含账号密码 → True
    assert credential_token_refreshable(
        {"access_token": "tok", "phone": "13900000001", "password": "secret"},
        provider="raccoon") is True

    # 小浣熊独立分组与热更配置校验
    assert ("raccoon_account", "小浣熊账号") in GATEWAY_GROUPS
    base = Settings(_env_file=None, APP_SECRET=SECRET)
    rt = RuntimeSettings(base, MemoryStore())
    assert rt.raccoon_auto_claim_points_on_import is True
    assert rt.raccoon_auto_refresh_enabled is True
    assert rt.raccoon_refresh_skew_hours == 72
    assert rt.raccoon_renew_endpoint == ""
    assert rt.raccoon_renew_token == ""

    rt.set_many({
        "raccoon_auto_claim_points_on_import": False,
        "raccoon_auto_refresh_enabled": False,
        "raccoon_refresh_skew_hours": 48,
        "raccoon_renew_endpoint": "http://127.0.0.1:9999/renew",
        "raccoon_renew_token": "secret-token",
    })
    assert rt.raccoon_auto_claim_points_on_import is False
    assert rt.raccoon_auto_refresh_enabled is False
    assert rt.raccoon_refresh_skew_hours == 48
    assert rt.raccoon_renew_endpoint == "http://127.0.0.1:9999/renew"
    assert rt.raccoon_renew_token == "secret-token"

    # 允许内网/宿主机地址，拒绝非 http(s) 与缺主机名
    rt.set_many({"raccoon_renew_endpoint": "http://host.docker.internal:8080/renew"})
    assert rt.raccoon_renew_endpoint == "http://host.docker.internal:8080/renew"
    with pytest.raises(InvalidSetting, match="http/https"):
        rt.set_many({"raccoon_renew_endpoint": "ftp://127.0.0.1/renew"})
    with pytest.raises(InvalidSetting, match="主机名"):
        rt.set_many({"raccoon_renew_endpoint": "http:///renew"})


async def test_raccoon_repo_meta_and_refresh_task_settings():
    now = 1_700_000_000
    old_tok = _make_jwt("pu-r1", now + 50 * 3600)
    new_tok = _make_jwt("pu-r1", now + 30 * 86400)
    ext_enabled = [False]

    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        repo = CredentialRepository(
            db, CredentialCipher(SECRET),
            raccoon_external_renew=lambda: ext_enabled[0],
        )
        cid = repo.add(
            provider="raccoon",
            credential_data={
                "access_token": old_tok,
                "refresh_token": "useless-rt",
                "uid": "pu-r1",
                "expires_at": now + 50 * 3600,
            },
            nickname="13900000001",
        )
        # 未开启外部续签时：has_refresh_token=False，候选 token_refreshable=False
        assert repo.list_all()[0]["has_refresh_token"] is False
        assert repo.candidates()[0].token_refreshable is False

        # 热开启外部续签后：立即刷新缓存，两者均变 True
        ext_enabled[0] = True
        assert repo.list_all()[0]["has_refresh_token"] is True
        assert repo.candidates()[0].token_refreshable is True
        # 二次读取命中缓存
        assert repo.candidates()[0].token_refreshable is True

        class StubClient:
            def __init__(self) -> None:
                self.calls = 0

            async def request_external_renew(self, endpoint, *, payload, bearer_token, timeout):
                self.calls += 1
                assert payload["credential_id"] == cid
                return {"access_token": new_tok}

            async def bind_device(self, token, device_id):
                return {}

        stub_client = StubClient()
        endpoint = [""]
        provider = RaccoonProvider(client=stub_client, renew_endpoint=lambda: endpoint[0])
        providers = {"raccoon": provider}

        # 未配置外部续签且无密码 → 手动 refresh_now 报明确指引
        task_off = RefreshTask(
            repo, providers,
            skew_seconds=24 * 3600,
            raccoon_auto_refresh_enabled=False,
            raccoon_skew_seconds=72 * 3600,
            now=lambda: now,
        )
        with pytest.raises(InvalidRequest, match="纯 Token 小浣熊账号"):
            await task_off.refresh_now(cid)

        # 关闭小浣熊后台自动续签 → run_once 跳过；开启外部端点后手动续签放行
        endpoint[0] = "http://127.0.0.1:9999/renew"
        assert (await task_off.run_once()).attempted == 0

        # 打开自动续签：skew_seconds=0 时回落全局 24h（50h 后到期不触发）
        task_default_skew = RefreshTask(
            repo, providers,
            skew_seconds=24 * 3600,
            raccoon_auto_refresh_enabled=True,
            raccoon_skew_seconds=0,
            now=lambda: now,
        )
        assert (await task_default_skew.run_once()).attempted == 0

        # 打开自动续签：自定义 72h 窗口命中 50h 后到期的凭证
        task_on = RefreshTask(
            repo, providers,
            skew_seconds=24 * 3600,
            raccoon_auto_refresh_enabled=lambda: True,
            raccoon_skew_seconds=lambda: 72 * 3600,
            now=lambda: now,
        )
        report = await task_on.run_once()
        assert report.attempted == 1 and report.succeeded == 1
        assert stub_client.calls == 1
        assert repo.credential_data(cid)["access_token"] == new_tok

        # 手动 refresh_now 也走外部续签
        new_tok_2 = _make_jwt("pu-r1", now + 31 * 86400)

        async def renew_second(ep, *, payload, bearer_token, timeout):
            return {"access_token": new_tok_2}

        stub_client.request_external_renew = renew_second
        await task_on.refresh_now(cid)
        assert repo.credential_data(cid)["access_token"] == new_tok_2
    finally:
        db.close()


async def test_raccoon_onboard_auto_naming_and_auto_claim(memory_repo):
    repo, _ = memory_repo
    cid = repo.add(provider="raccoon", credential_data={"access_token": "tok"}, nickname="小浣熊")
    cid_named = repo.add(
        provider="raccoon", credential_data={"access_token": "tok"}, nickname="自定")

    class FakeProvider:
        def __init__(self, *, fail: bool = False, resolved: str = "13900001234",
                     points: int = 6000) -> None:
            self.fail = fail
            self.resolved = resolved
            self.points = points
            self.claimed: list[dict] = []

        async def resolve_default_nickname(self, data):
            if self.fail:
                raise RuntimeError("boom")
            return self.resolved

        async def claim_new_user_points(self, data):
            if self.fail:
                raise RuntimeError("claim boom")
            self.claimed.append(data)
            return {"granted_points": self.points, "results": [], "tasks": []}

    provider = FakeProvider()
    await _onboard_raccoon_credential(
        repo, provider, cid, {"access_token": "tok"}, claim_points=True)
    assert repo.nickname_of(cid) == "13900001234"
    assert len(provider.claimed) == 1

    # 已有自定义昵称不被覆盖；claim_points=False 时不领分
    await _onboard_raccoon_credential(
        repo, provider, cid_named, {"access_token": "tok"}, claim_points=False)
    assert repo.nickname_of(cid_named) == "自定"
    assert len(provider.claimed) == 1

    # 命名返回空且领分 0 时安全无副作用
    cid_zero = repo.add(provider="raccoon", credential_data={"access_token": "tok"}, nickname="")
    await _onboard_raccoon_credential(
        repo, FakeProvider(resolved="", points=0), cid_zero,
        {"access_token": "tok"}, claim_points=True)
    assert repo.nickname_of(cid_zero) is None

    # 命名与领分异常均被吞掉，不阻断额度探测
    cid_err = repo.add(provider="raccoon", credential_data={"access_token": "tok"}, nickname="")
    await _onboard_raccoon_credential(
        repo, FakeProvider(fail=True), cid_err, {"access_token": "tok"}, claim_points=True)
    assert repo.nickname_of(cid_err) is None


async def test_raccoon_admin_endpoints_and_merge_preserves_login_secret():
    now = 1_700_000_000
    tok1 = _make_jwt("pu-same", now + 10 * 86400)
    tok2 = _make_jwt("pu-same", now + 30 * 86400)

    db = Database(":memory:")
    apply_schema(db.connect())
    try:
        credentials = CredentialRepository(db, CredentialCipher(SECRET))
        user_repo = UserRepository(db)
        user_repo.create("alice", "unused", role="admin")

        def upstream(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/web/points/v1/tasks":
                return httpx.Response(200, json={
                    "code": 0,
                    "data": {
                        "new_user_task_states": [
                            {"key": "register_pack", "status": "completed"},
                            {"key": "desktop_login", "status": "unfinished"},
                            {"key": "mobile_login", "status": "completed"},
                        ],
                    },
                })
            if request.url.path == "/api/web/desktop/v1/login/points/grant":
                return httpx.Response(200, json={
                    "code": 0,
                    "data": {"granted": True, "popup": {"points": 3000, "display_name": "桌面端"}},
                })
            if request.url.path == "/api/web/mobile/v1/login/points/grant":
                return httpx.Response(200, json={"code": 0, "data": {"granted": False}})
            if request.url.path == "/api/web/auth/v1/login_with_authorization_code":
                return httpx.Response(200, json={"code": 0, "data": {"access_token": tok2}})
            return httpx.Response(200, json={"code": 0, "data": {}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as short:
            raccoon = RaccoonProvider(client=RaccoonClient(short_client=short))
            providers = {"raccoon": raccoon}
            maintenance = MaintenanceQueue(concurrency=lambda: 2, backlog=lambda: 4)
            refresh = RefreshTask(credentials, providers, skew_seconds=0, maintenance=maintenance)
            services = SimpleNamespace(
                settings=Settings(_env_file=None, APP_SECRET=SECRET),
                users=DbUserStore(user_repo),
                credentials=credentials,
                registry=providers,
                upstream_auth={},
                schedule_probe=Mock(),
                audit=AuditRepository(db),
                maintenance=maintenance,
                pending_quota_probes=set(),
                pending_raccoon_onboard=set(),
                limits=SimpleNamespace(map=lambda: {}),
                checkin_events=SimpleNamespace(latest_since=lambda _: {}),
            )
            app = FastAPI()
            app.state.services = services
            app.state.task_runner = SimpleNamespace(
                refresh_credential_now=lambda cid: TaskRunner.refresh_credential_now(
                    SimpleNamespace(_refresh=refresh), cid))
            app.include_router(admin_credentials.create_router(services))
            register_exception_handlers(app)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=headers(),
            ) as client:
                # 1. 导入新小浣熊账号：标记 pending_raccoon_onboard
                imported = await client.post("/api/credentials", json={
                    "provider": "raccoon",
                    "credential": {
                        "access_token": tok1,
                        "phone": "13900001111",
                        "password": "secret-password",
                    },
                })
                assert imported.status_code == 200
                cid = imported.json()["id"]
                assert cid in services.pending_raccoon_onboard

                # 2. 同 uid 再次合并导入不带 phone/password：保留历史账号密码；
                #    再带新 phone/password 合并时使用新值（覆盖 preserved 为空分支）
                _, merged = await save_login_credential(
                    services, provider_id="raccoon",
                    credential_data={"access_token": tok1, "uid": "pu-same"},
                    nickname="", added_by="alice",
                )
                assert merged is True
                saved = credentials.credential_data(cid)
                assert saved["phone"] == "13900001111" and saved["password"] == "secret-password"
                _, merged_override = await save_login_credential(
                    services, provider_id="raccoon",
                    credential_data={
                        "access_token": tok1, "uid": "pu-same",
                        "phone": "13900002222", "password": "new-password",
                    },
                    nickname="", added_by="alice",
                )
                assert merged_override is True
                assert credentials.credential_data(cid)["phone"] == "13900002222"

                # 3. 查询三端新人积分状态
                tasks_resp = await client.get(f"/api/credentials/{cid}/raccoon/tasks")
                assert tasks_resp.status_code == 200
                assert [t["key"] for t in tasks_resp.json()["tasks"]] == [
                    "register_pack", "desktop_login", "mobile_login"]

                # 4. 单独领取桌面端 & 校验非法 targets
                bad_targets = await client.post(
                    f"/api/credentials/{cid}/raccoon/claim-points", json={"targets": []})
                assert bad_targets.status_code == 400
                blank_targets = await client.post(
                    f"/api/credentials/{cid}/raccoon/claim-points", json={"targets": ["  "]})
                assert blank_targets.status_code == 400
                invalid_target = await client.post(
                    f"/api/credentials/{cid}/raccoon/claim-points",
                    json={"targets": ["register_pack"]},
                )
                assert invalid_target.status_code == 400

                # 缺省 targets → 桌面+移动端全部领取
                all_resp = await client.post(
                    f"/api/credentials/{cid}/raccoon/claim-points", json={})
                assert all_resp.status_code == 200
                assert all_resp.json()["granted_points"] == 3000

                desktop_resp = await client.post(
                    f"/api/credentials/{cid}/raccoon/claim-points",
                    json={"targets": ["desktop_login"]},
                )
                assert desktop_resp.status_code == 200
                assert desktop_resp.json()["granted_points"] == 3000

                # 已领过的移动端不重复触发 schedule_probe
                services.schedule_probe.reset_mock()
                mobile_resp = await client.post(
                    f"/api/credentials/{cid}/raccoon/claim-points",
                    json={"targets": ["mobile_login"]},
                )
                assert mobile_resp.status_code == 200
                assert mobile_resp.json()["granted_points"] == 0
                services.schedule_probe.assert_not_called()

                # 5. 桌面授权换码续签
                bad_code = await client.post(
                    f"/api/credentials/{cid}/raccoon/exchange-code", json={"code": "  "})
                assert bad_code.status_code == 400
                ok_code = await client.post(
                    f"/api/credentials/{cid}/raccoon/exchange-code",
                    json={"code": "office-raccoon://cb?code=fresh-code"},
                )
                assert ok_code.status_code == 200
                assert credentials.credential_data(cid)["access_token"] == tok2
                services.schedule_probe.assert_called_once_with(cid)

                # 换码提交时账号已被删除 → 返回 400
                original_merge = credentials.merge_login_credential
                credentials.merge_login_credential = (  # type: ignore[method-assign]
                    lambda *_a, **_kw: False
                )
                try:
                    gone = await client.post(
                        f"/api/credentials/{cid}/raccoon/exchange-code",
                        json={"code": "fresh-code"},
                    )
                    assert gone.status_code == 400
                finally:
                    credentials.merge_login_credential = (  # type: ignore[method-assign]
                        original_merge
                    )
    finally:
        db.close()


def test_refresh_needs_refresh_without_callable_method():
    from src.tasks.refresh import _needs_refresh

    class NoNeedsProvider:
        def credential_from(self, data: dict):
            return SimpleNamespace()

    assert _needs_refresh(NoNeedsProvider(), {}, 3600, 1000) is False
