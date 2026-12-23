"""Phase 4 (v0.1.73) tests: egress classification, alerts enrichment/dedup,
token_expiry explicit issued_at, UTF-8 safe log truncation, memory /api/logs
since/level filtering, and CORS allowlist middleware."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.api.deps import principal_from_request
from src.api.logs import create_router as create_logs_router
from src.config import Settings
from src.db.repo import AlertRepository, CheckinEventRepository
from src.provider.base import CheckinResult
from src.provider.token_expiry import credential_token_times
from src.tasks.activity import ActivityTask
from src.tasks.alerting import AlertTask, evaluate_alerts
from src.tasks.egress import is_egress_error
from src.tasks.quota_probe import QuotaProbeTask
from src.tasks.refresh import RefreshTask
from src.tasks.status import TaskStatusStore
from src.webapp.log_buffer import LogBuffer, truncate_line
from src.webapp.security import (
    CORS_ALLOW_HEADERS,
    CORS_ALLOW_METHODS,
    CORS_MAX_AGE,
    apply_cors_headers,
    cors_middleware,
)
from tests.tasks._alerting_support import StubCredentials, StubStats


def test_is_egress_error_direct_cause_and_unrelated():
    assert is_egress_error(httpx.ProxyError("407")) is True
    assert is_egress_error(httpx.ConnectError("refused")) is True
    assert is_egress_error(httpx.ConnectTimeout("timeout")) is True
    wrapped = RuntimeError("upstream")
    wrapped.__cause__ = httpx.ConnectError("proxy down")
    assert is_egress_error(wrapped) is True
    assert is_egress_error(RuntimeError("boom")) is False


async def test_activity_task_logs_egress_at_debug_and_other_at_warning(memory_repo, caplog):
    credentials, _ = memory_repo
    c1 = credentials.add(provider="officeace", credential_data={"token": "t1"})
    c2 = credentials.add(provider="officeace", credential_data={"token": "t2"})

    class FakeProvider:
        def activity_scope(self, data):
            return data["token"]

        async def activity(self, data):
            if data["token"] == "t1":
                raise httpx.ProxyError("proxy down")
            raise RuntimeError("upstream rejected")

    task = ActivityTask(
        credentials,
        {"officeace": FakeProvider()},
        hour=0,
    )
    with caplog.at_level(logging.DEBUG, logger="src.tasks.activity"):
        report = await task.run_once()
    assert report.failed == 2
    assert any(r.levelno == logging.DEBUG and c1 in r.message for r in caplog.records)
    assert any(r.levelno == logging.WARNING and c2 in r.message for r in caplog.records)


async def test_quota_probe_and_refresh_log_egress_at_debug(memory_repo, caplog):
    credentials, _ = memory_repo
    c1 = credentials.add(
        provider="codearts",
        credential_data={"token": "t1", "refresh_token": "rt1", "dpop_private_jwk": {"k": 1}},
    )
    c2 = credentials.add(
        provider="codearts",
        credential_data={"token": "t2", "refresh_token": "rt2", "dpop_private_jwk": {"k": 1}},
    )

    class FakeProvider:
        async def probe_quota(self, data):
            if data["token"] == "t1":
                raise httpx.ConnectTimeout("proxy timeout")
            raise RuntimeError("bad json")

        def credential_from(self, data):
            return SimpleNamespace(needs_refresh=lambda skew, now: True)

        async def refresh(self, data):
            if data["token"] == "t1":
                raise httpx.ConnectError("proxy refused")
            raise RuntimeError("refresh rejected")

    probe = QuotaProbeTask(credentials, {"codearts": FakeProvider()})
    with caplog.at_level(logging.DEBUG, logger="src.tasks.quota_probe"):
        report = await probe.run_once(apply_pacing=False)
    assert report.failed == 2
    assert any(r.levelno == logging.DEBUG and c1 in r.message for r in caplog.records)
    assert any(r.levelno == logging.WARNING and c2 in r.message for r in caplog.records)

    caplog.clear()
    refresh = RefreshTask(
        credentials,
        {"codearts": FakeProvider()},
        skew_seconds=600,
        now=lambda: 100,
    )
    with caplog.at_level(logging.DEBUG, logger="src.tasks.refresh"):
        r_report = await refresh.run_once()
    assert r_report.failed == 2
    assert any(r.levelno == logging.DEBUG and c1 in r.message for r in caplog.records)
    assert any(r.levelno == logging.WARNING and c2 in r.message for r in caplog.records)


async def test_alert_repo_scope_enrichment_dedup_and_checkin_failing_pii(memory_repo):
    credentials, db = memory_repo
    alerts = AlertRepository(db)
    checkins = CheckinEventRepository(db)
    cid = credentials.add(provider="raccoon", credential_data={"uid": "1"}, nickname="主号")
    paused_id = credentials.add(
        provider="raccoon", credential_data={"uid": "2"}, nickname="暂停号",
    )
    credentials.set_enabled(paused_id, False)

    fail = CheckinResult(ok=False, message="err")
    for offset in (0, 10, 20):
        checkins.record(credential_id=cid, result=fail, now=100 + offset)
        checkins.record(credential_id=paused_id, result=fail, now=100 + offset)

    # count_unresolved deduplicates multiple rows sharing (rule, scope)
    alerts.record(rule="pool_empty", severity="critical", scope="pool",
                  message="m1", detail="{}", delivered=False, delivery_error=None, now=100)
    alerts.record(rule="pool_empty", severity="critical", scope="pool",
                  message="m2", detail="{}", delivered=False, delivery_error=None, now=200)
    alerts.record(rule="checkin_failing", severity="warning", scope=cid,
                  message="m3", detail="{}", delivered=False, delivery_error=None, now=300)
    assert alerts.count_unresolved() == 2

    recent = {row["scope"]: row for row in alerts.recent()}
    assert recent[cid]["scope_nickname"] == "主号"
    assert recent[cid]["scope_provider"] == "raccoon"
    assert recent["pool"]["scope_nickname"] is None
    assert recent["pool"]["scope_provider"] is None

    # evaluate_alerts checkin_failing with and without nickname
    evaluated = evaluate_alerts(
        pool={"total": 1, "ready": 1, "cooling": 0, "paused": 0, "disabled": 0},
        pool_ready_min=1,
        failing_tasks=[],
        expiring=[],
        error_counts=(0, 0),
        error_rate_threshold=0.5,
        error_rate_min_requests=10,
        checkin_failures=[
            {"credential_id": cid, "nickname": "主号", "provider": "raccoon",
             "streak": 3, "message": "e1"},
            {"credential_id": "cred_nonick", "nickname": "", "provider": "raccoon",
             "streak": 3, "message": "e2"},
        ],
        checkin_fail_min_streak=3,
    )
    assert len(evaluated) == 2
    assert evaluated[0].pii == ("主号",)
    assert "凭证「主号」" in evaluated[0].message
    assert evaluated[0].detail["provider"] == "raccoon"
    assert evaluated[1].pii == ()
    assert "凭证「cred_nonick」" in evaluated[1].message

    # AlertTask.run_once enriches checkin_failures via credentials.nickname_of
    task = AlertTask(
        StubCredentials(nicknames={cid: "主号"}),
        AlertRepository(db),
        StubStats(),
        task_status=TaskStatusStore(),
        checkins=checkins,
        checkin_fail_min_streak=lambda: 3,
        checkin_fail_window_hours=lambda: 24,
        now=lambda: 200,
    )
    summary = await task.run_once()
    assert summary is not None and summary["evaluated"] == 1


def test_token_expiry_explicit_issued_at_fallback():
    assert credential_token_times(
        {"issued_at": 1_700_000_000, "expires_at": 1_700_007_200},
    ) == (1_700_000_000, 1_700_007_200)
    assert credential_token_times(
        {"issued_at": True, "issuedAt": 1_700_000_000_000, "expires_at": 1_700_007_200},
    ) == (1_700_000_000, 1_700_007_200)
    assert credential_token_times(
        {"issued_at": "bad", "issuedAt": 0, "expires_at": 1_700_007_200},
    ) == (0, 1_700_007_200)


def test_truncate_line_utf8_codepoint_boundary():
    assert truncate_line("hello", limit=10) == "hello"
    # Each Chinese char is 3 bytes in UTF-8: 4 chars = 12 bytes, limit 10 keeps 3 chars (9 bytes).
    truncated = truncate_line("你好世界", limit=10)
    assert truncated == "你好世"
    assert len(truncated.encode("utf-8")) <= 10
    # 4-byte emoji cut mid-sequence drops the partial bytes cleanly.
    emoji_cut = truncate_line("a🚀b", limit=3)
    assert emoji_cut == "a"
    assert "\ufffd" not in emoji_cut


async def test_api_logs_memory_since_level_and_invalid_since():
    buf = LogBuffer(capacity=lambda: 20)
    buf.append(level="INFO", logger_name="src.api.chat", message="m1", ts=100.0, request_id="r1")
    buf.append(level="WARNING", logger_name="src.api.chat", message="m2", ts=200.0, request_id="r1")
    buf.append(
        level="ERROR", logger_name="src.remote_backup.service",
        message="m3", ts=300.0, request_id="r2",
    )

    services = SimpleNamespace(log_buffer=buf, log_repo=None, credentials=None)
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[principal_from_request] = lambda: SimpleNamespace(
        kind="session", username="admin", is_admin=True, session_id="s1",
    )
    app.include_router(create_logs_router(services))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as client:
        # Invalid since -> 400
        bad = await client.get("/api/logs", params={"since": "not-an-int"})
        assert bad.status_code == 400

        # Empty since -> ignored (all 3 lines)
        all_resp = await client.get("/api/logs", params={"since": ""})
        assert all_resp.status_code == 200
        assert [row["message"] for row in all_resp.json()["lines"]] == ["m1", "m2", "m3"]

        # since + level (case-insensitive) + request_id + limit
        filtered = await client.get(
            "/api/logs", params={"since": "150", "level": "warning", "request_id": "r1"},
        )
        assert filtered.status_code == 200
        assert [row["message"] for row in filtered.json()["lines"]] == ["m2"]

        # category + since + limit clamping
        by_cat = await client.get(
            "/api/logs", params={"category": "backup", "since": "250", "limit": 1},
        )
        assert by_cat.status_code == 200
        assert [row["message"] for row in by_cat.json()["lines"]] == ["m3"]


def test_settings_cors_origins_dedup_and_normalize():
    empty = Settings(_env_file=None, APP_SECRET="secret", CORS_ALLOW_ORIGINS=" ,  ")
    assert empty.cors_origins == ()
    configured = Settings(
        _env_file=None,
        APP_SECRET="secret",
        CORS_ALLOW_ORIGINS=" https://a.example/ , https://b.example , https://a.example/ ",
    )
    assert configured.cors_origins == ("https://a.example", "https://b.example")


def test_apply_cors_headers_acao_overwrite_and_vary_variants():
    r1 = JSONResponse(
        {"ok": True}, headers={"Access-Control-Allow-Origin": "https://stale.example"},
    )
    apply_cors_headers(r1, "https://a.example")
    assert r1.headers["access-control-allow-origin"] == "https://a.example"
    assert r1.headers["vary"] == "Origin"

    r2 = JSONResponse({"ok": True}, headers={"Vary": "*"})
    apply_cors_headers(r2, "https://a.example")
    assert r2.headers["vary"] == "*"

    r3 = JSONResponse({"ok": True}, headers={"Vary": "Accept-Encoding"})
    apply_cors_headers(r3, "https://a.example")
    assert r3.headers["vary"] == "Accept-Encoding, Origin"

    r4 = JSONResponse({"ok": True}, headers={"Vary": "Accept-Encoding, origin"})
    apply_cors_headers(r4, "https://a.example")
    assert r4.headers["vary"] == "Accept-Encoding, origin"


async def test_cors_middleware_preflight_actual_and_rejection():
    app = FastAPI()
    app.state.settings = Settings(
        _env_file=None,
        APP_SECRET="secret",
        CORS_ALLOW_ORIGINS="https://app.example/",
    )
    app.middleware("http")(cors_middleware)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    @app.options("/ping")
    async def ping_options():
        return {"options": True}

    @app.get("/fail")
    async def fail():
        return JSONResponse({"error": "too large"}, status_code=413)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as client:
        # No Origin header -> passthrough without ACAO
        no_origin = await client.get("/ping")
        assert no_origin.status_code == 200
        assert "access-control-allow-origin" not in no_origin.headers

        # Unallowed Origin -> passthrough without ACAO
        denied = await client.get("/ping", headers={"Origin": "https://evil.example"})
        assert denied.status_code == 200
        assert "access-control-allow-origin" not in denied.headers

        # Preflight OPTIONS with allowed Origin -> 204
        preflight = await client.options(
            "/ping",
            headers={
                "Origin": "https://app.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == "https://app.example"
        assert preflight.headers["access-control-allow-methods"] == CORS_ALLOW_METHODS
        assert preflight.headers["access-control-allow-headers"] == CORS_ALLOW_HEADERS
        assert preflight.headers["access-control-max-age"] == CORS_MAX_AGE
        assert preflight.headers["vary"] == "Origin"

        # Non-preflight OPTIONS (no Access-Control-Request-Method) -> hits route + ACAO
        plain_opt = await client.options("/ping", headers={"Origin": "https://app.example"})
        assert plain_opt.status_code == 200
        assert plain_opt.headers["access-control-allow-origin"] == "https://app.example"

        # Actual request (including 413 error) -> carries ACAO
        err = await client.get("/fail", headers={"Origin": "https://app.example/"})
        assert err.status_code == 413
        assert err.headers["access-control-allow-origin"] == "https://app.example"
