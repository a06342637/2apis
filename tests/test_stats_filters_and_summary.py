"""用量统计明细筛选（渠道 / Key / 分组 / 状态 / 错误类型）、筛选汇总与候选项测试。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from src.api.admin_stats import _event_matches, create_router
from src.auth.rbac import ROLE_ADMIN, ROLE_VIEWER, Principal
from src.config import Settings
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.request_context import set_api_key_id
from src.stats.collector import StatsCollector
from src.stats.live import LiveEventHub
from src.stats.query import StatsQuery


def _seed_db() -> tuple[Database, StatsQuery, int]:
    db = Database(":memory:")
    conn = db.connect()
    apply_schema(conn)
    now = int(time.time())
    conn.execute(
        "INSERT INTO api_keys (id, username, name, key_digest, preview, created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("key_miora", "root", "CC-Miora", "d1", "sk-…9PdQ", now),
    )
    conn.execute(
        "INSERT INTO api_keys (id, username, name, key_digest, preview, created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("key_alice", "alice", "Alice-Raccoon", "d2", "sk-…sMH4", now),
    )
    conn.execute(
        "INSERT INTO credential_groups (id, name, provider, created_at, updated_at) "
        "VALUES (?,?,?,?,?)",
        ("grp_miora", "C-Miora", "miora", now, now),
    )
    conn.execute(
        "INSERT INTO credential_groups (id, name, provider, created_at, updated_at) "
        "VALUES (?,?,?,?,?)",
        ("grp_empty", "空分组", "codearts", now, now),
    )
    conn.execute(
        "INSERT INTO credentials (id, provider, nickname, data_enc, created_at) "
        "VALUES (?,?,?,?,?)",
        ("cred_m1", "miora", "miora-acc-1", b"x", now),
    )
    grp_json = json.dumps([{"id": "grp_miora", "name": "C-Miora"}], ensure_ascii=False)
    alice_grp_json = json.dumps([{"id": "grp_raccoon", "name": "小浣熊1"}], ensure_ascii=False)
    events = [
        ("e1", now - 30, "root", "miora", "cred_m1", "deepseek-v4.1-flash", 1, None,
         1000, 200, 0, 800, None, 0, 0.01, 0.072, 2000, 400, "req-1", "key_miora", grp_json),
        ("e2", now - 20, "root", "miora", "cred_m1", "deepseek-v4.1-flash", 0, "rate_limit",
         None, None, None, None, None, 0, None, None, 500, None, "req-2", "key_miora", grp_json),
        ("e3", now - 10, "alice", "raccoon", None, "deepseek-v4.1-flash-1214", 1, None,
         500, 100, 0, None, None, 0, None, None, 1500, 600, "req-3", "key_alice", alice_grp_json),
        ("e4", now - 5, "root", "codearts", None, "glm-5.2", 0, "upstream_timeout",
         None, None, None, None, None, 0, None, None, 3000, None, "req-4", "key_deleted", None),
    ]
    conn.executemany(
        "INSERT INTO usage_events (id, ts, username, provider, credential_id, model, ok, "
        "error_type, input_tokens, output_tokens, reasoning_tokens, cached_tokens, credit, "
        "credit_estimated, cost_usd, cost_cny, latency_ms, ttfb_ms, request_id, api_key_id, "
        "group_attribution) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        events,
    )
    conn.commit()
    return db, StatsQuery(db), now


def test_query_events_filters_by_provider_key_group_status_and_error_type():
    db, query, now = _seed_db()
    try:
        # 未筛选时不附带 summary 键（保持既有返回形状与零额外查询开销）
        plain = query.events(since=now - 60, include_credential_name=True)
        assert "summary" not in plain
        assert len(plain["events"]) == 4
        by_req = {row["request_id"]: row for row in plain["events"]}
        assert by_req["req-1"]["api_key_id"] == "key_miora"
        assert by_req["req-1"]["api_key_name"] == "CC-Miora"
        assert by_req["req-1"]["api_key_preview"] == "sk-…9PdQ"

        # 组合筛选（游标模式）：provider + api_key_id + group_id
        combo = query.events(
            since=now - 60, provider="miora", api_key_id="key_miora", group_id="grp_miora",
        )
        assert [row["request_id"] for row in combo["events"]] == ["req-2", "req-1"]
        assert combo["summary"] == {
            "requests": 2,
            "ok_count": 1,
            "failed_count": 1,
            "success_rate": 0.5,
            "input_tokens": 1000,
            "output_tokens": 200,
            "cached_tokens": 800,
            "cost_cny": 0.072,
            "avg_latency_ms": 2000,
            "avg_ttfb_ms": 400,
        }

        # 按错误类型筛选（offset 排序模式）
        err_only = query.events(
            since=now - 60, ok=0, error_type="rate_limit", sort="latency_ms", order="desc",
        )
        assert [row["request_id"] for row in err_only["events"]] == ["req-2"]
        assert err_only["total"] == 1
        assert err_only["summary"]["requests"] == 1
        assert err_only["summary"]["avg_latency_ms"] is None
        assert err_only["summary"]["cached_tokens"] is None

        # 空命中 summary（所有比率与均值安全返回 None，不除零）
        empty = query.events(since=now - 60, provider="miora", ok=1, error_type="rate_limit")
        assert empty["events"] == []
        assert empty["summary"] == {
            "requests": 0,
            "ok_count": 0,
            "failed_count": 0,
            "success_rate": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": None,
            "cost_cny": None,
            "avg_latency_ms": None,
            "avg_ttfb_ms": None,
        }

        # export_events 与 events 同口径过滤
        exported = query.export_events(
            since=now - 60, api_key_id="key_miora", group_id="grp_miora", error_type="rate_limit",
        )
        assert [row["request_id"] for row in exported] == ["req-2"]
    finally:
        db.close()


def test_query_filter_options_respects_scope_and_includes_deleted_keys():
    db, query, now = _seed_db()
    try:
        # 管理员无时间窗：可见全部渠道/模型/错误类型/Key（含已删除历史 Key）/分组
        all_opts = query.filter_options()
        assert all_opts["providers"] == ["codearts", "miora", "raccoon"]
        assert all_opts["error_types"] == ["rate_limit", "upstream_timeout"]
        key_ids = {item["id"] for item in all_opts["api_keys"]}
        assert key_ids == {"key_miora", "key_alice", "key_deleted"}
        deleted = next(item for item in all_opts["api_keys"] if item["id"] == "key_deleted")
        assert deleted["preview"] == "key_deleted"
        group_ids = {item["id"] for item in all_opts["groups"]}
        assert group_ids == {"grp_miora", "grp_empty", "grp_raccoon"}

        # 只读用户 alice + 时间窗：只见自己的渠道、Key 与分组（绝不泄露他人 Key/分组）
        alice_opts = query.filter_options(username="alice", since=now - 60)
        assert alice_opts["providers"] == ["raccoon"]
        assert [item["id"] for item in alice_opts["api_keys"]] == ["key_alice"]
        assert alice_opts["groups"] == [{"id": "grp_raccoon", "name": "小浣熊1"}]
        assert alice_opts["error_types"] == []
    finally:
        db.close()


def test_event_matches_and_collector_notify_include_api_key_error_type_and_group():
    sample = {
        "username": "root",
        "provider": "miora",
        "model": "deepseek-v4.1-flash",
        "credential_id": "cred_m1",
        "ok": 0,
        "api_key_id": "key_miora",
        "error_type": "rate_limit",
        "credential_groups": [{"id": "grp_miora", "name": "C-Miora"}],
    }
    base = {
        "username": "root", "provider": "miora", "model": "deepseek-v4.1-flash",
        "credential_id": "cred_m1", "ok": 0,
    }
    assert _event_matches(sample, **base, api_key_id="key_miora",
                          error_type="rate_limit", group_id="grp_miora") is True
    assert _event_matches(sample, **base, api_key_id="key_other") is False
    assert _event_matches(sample, **base, error_type="upstream_timeout") is False
    assert _event_matches(sample, **base, group_id="grp_other") is False
    assert _event_matches(
        {**sample, "credential_groups": None}, **base, group_id="grp_miora",
    ) is False

    # StatsCollector 广播负载必须包含 api_key_id
    db = Database(":memory:")
    try:
        apply_schema(db.connect())
        seen: list[dict] = []
        collector = StatsCollector(db, on_record=seen.append)
        set_api_key_id("key_live_1")
        try:
            collector.record(
                username="root", provider="miora", model="deepseek-v4.1-flash",
                ok=True,
            )
        finally:
            set_api_key_id(None)
        assert len(seen) == 1
        assert seen[0]["api_key_id"] == "key_live_1"
    finally:
        db.close()


async def test_admin_stats_routes_filter_options_events_csv_and_rbac():
    db, query, now = _seed_db()
    principal_holder = {"value": Principal(username="root", role=ROLE_ADMIN)}
    audit_calls: list[dict] = []
    services = SimpleNamespace(
        stats_query=query,
        live_events=LiveEventHub(),
        credentials=SimpleNamespace(nickname_of=lambda _cid: "miora-acc-1"),
        audit=SimpleNamespace(record=lambda **kw: audit_calls.append(kw)),
        settings=Settings(app_secret="unit-test-secret-key-0123456789"),
    )
    app = FastAPI()
    router = create_router(services)
    from src.api.deps import principal_from_request
    app.dependency_overrides[principal_from_request] = lambda: principal_holder["value"]
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 管理员拉 filter-options 与组合筛选明细
            opts = await client.get("/api/stats/filter-options", params={"since": now - 60})
            assert opts.status_code == 200
            assert "miora" in opts.json()["providers"]

            res = await client.get("/api/stats/events", params={
                "since": now - 60, "provider": "miora", "api_key_id": "key_miora",
                "group_id": "grp_miora", "ok": 0, "error_type": "rate_limit",
            })
            assert res.status_code == 200
            body = res.json()
            assert len(body["events"]) == 1
            assert body["summary"]["requests"] == 1

            csv_res = await client.get("/api/stats/events", params={
                "since": now - 60, "api_key_id": "key_miora",
                "error_type": "rate_limit", "group_id": "grp_miora", "format": "csv",
            })
            assert csv_res.status_code == 200
            assert csv_res.headers["X-Export-Row-Count"] == "1"

            # viewer 作用域隔离：即使传 username=root 也只看到 alice 自己的选项
            principal_holder["value"] = Principal(username="alice", role=ROLE_VIEWER)
            viewer_opts = await client.get("/api/stats/filter-options",
                                           params={"username": "root", "since": now - 60})
            assert viewer_opts.status_code == 200
            assert viewer_opts.json()["providers"] == ["raccoon"]
    finally:
        db.close()
