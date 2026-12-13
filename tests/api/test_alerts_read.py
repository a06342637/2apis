"""Read acknowledgement is independent of alert recovery and pagination."""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import admin_alerts, admin_badges
from src.api.deps import principal_from_request
from src.audit.actions import ACTION_ALERT_DELETE_ALL, ACTION_ALERT_READ_ALL
from src.auth.rbac import Principal
from src.db.repo import AlertRepository, AuditRepository
from src.webapp.handlers import register_exception_handlers


@pytest.fixture()
def read_client(memory_repo, monkeypatch):
    _, db = memory_repo
    # TestClient uses a worker thread; SQLite :memory: otherwise gets a second empty database.
    connection = db.connect()
    monkeypatch.setattr(db, "connect", lambda: connection)
    alerts = AlertRepository(db)
    audit = AuditRepository(db)
    services = SimpleNamespace(
        alerts=alerts, audit=audit,
        settings=SimpleNamespace(openrouter_catalog_minutes=60),
        credentials=SimpleNamespace(attention_counts=lambda: {"disabled": 0, "exhausted": 0}),
        api_keys=SimpleNamespace(count_expiring=lambda *args: 0),
        user_repo=SimpleNamespace(count_pending_activation=lambda: 0),
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(admin_alerts.create_router(services))
    app.include_router(admin_badges.create_router(services))
    app.dependency_overrides[principal_from_request] = lambda: Principal("root", True)
    with TestClient(app) as client:
        yield app, client, alerts, audit


def test_read_all_crosses_pages_and_audits_without_recovery(read_client):
    _, client, alerts, audit = read_client
    for index in range(23):
        alert_id = alerts.record(rule="pool_empty", severity="critical", scope=str(index),
                                 message="active", now=1000 + index)
        if index == 0:
            alerts.resolve_by_id(alert_id, now=2000)
    body = client.get("/api/alerts").json()
    assert len(body["alerts"]) == 10
    assert (body["total"], body["unread_total"]) == (23, 23)
    assert all(row["read_at"] is None for row in body["alerts"])
    assert client.get("/api/nav-badges").json()["alerts"] == 23
    assert client.post("/api/alerts/read-all").json() == {"ok": True, "updated": 23}
    assert alerts.count_unresolved() == 22
    assert len(alerts.unresolved()) == 22
    assert all(row["read_at"] is not None for row in alerts.recent(200))
    assert client.get("/api/nav-badges").json()["alerts"] == 0
    assert client.get("/api/alerts?limit=10&offset=20").json()["unread_total"] == 0
    assert client.post("/api/alerts/read-all").json() == {"ok": True, "updated": 0}
    events = audit.query(action=ACTION_ALERT_READ_ALL)
    assert len(events) == 2
    assert all(event["actor"] == "root" and event["target"] == "all" for event in events)
    assert sorted(json.loads(event["detail"])["updated"] for event in events) == [0, 23]
    alerts.record(rule="task_failed", severity="warning", scope="new", message="new")
    assert alerts.count_unread() == 1
    assert client.get("/api/nav-badges").json()["alerts"] == 1


@pytest.mark.parametrize("role", ["operator", "viewer"])
def test_read_all_requires_admin(read_client, role):
    app, client, alerts, audit = read_client
    alerts.record(rule="test", severity="warning", scope="x", message="test")
    app.dependency_overrides[principal_from_request] = lambda: Principal("guest", role=role)
    assert client.post("/api/alerts/read-all").status_code == 403
    assert client.get("/api/alerts").status_code == 403
    assert alerts.count_unread() == 1
    assert audit.count(action=ACTION_ALERT_READ_ALL) == 0


def test_read_all_requires_same_origin_for_session_cookie(read_client):
    _, client, alerts, audit = read_client
    alerts.record(rule="test", severity="warning", scope="x", message="test")
    client.cookies.set("coding2api_session", "session")
    rejected = client.post("/api/alerts/read-all", headers={"Origin": "https://evil.example"})
    assert rejected.status_code == 403
    assert alerts.count_unread() == 1
    assert audit.count(action=ACTION_ALERT_READ_ALL) == 0
    response = client.post("/api/alerts/read-all", headers={"Origin": "http://testserver"})
    assert response.json() == {"ok": True, "updated": 1}


def test_delete_all_crosses_pages_and_audits_without_recovery(read_client):
    _, client, alerts, audit = read_client
    for index in range(23):
        alert_id = alerts.record(rule="pool_empty", severity="critical", scope=str(index),
                                 message="active", now=1000 + index)
        if index == 0:
            alerts.resolve_by_id(alert_id, now=2000)
    body = client.get("/api/alerts").json()
    assert len(body["alerts"]) == 10
    assert (body["total"], body["unread_total"]) == (23, 23)
    assert all(row["read_at"] is None for row in body["alerts"])
    assert client.get("/api/nav-badges").json()["alerts"] == 23
    assert client.post("/api/alerts/delete-all").json() == {"ok": True, "deleted": 23}
    assert alerts.count_unresolved() == 22
    assert len(alerts.unresolved()) == 22
    assert alerts.recent(200) == []
    assert client.get("/api/nav-badges").json()["alerts"] == 0
    assert client.get("/api/alerts?limit=10&offset=20").json() == {
        "alerts": [], "total": 0, "unread_total": 0}
    assert client.post("/api/alerts/delete-all").json() == {"ok": True, "deleted": 0}
    events = audit.query(action=ACTION_ALERT_DELETE_ALL)
    assert len(events) == 2
    assert all(event["actor"] == "root" and event["target"] == "all" for event in events)
    assert sorted(json.loads(event["detail"])["deleted"] for event in events) == [0, 23]
    alerts.record(rule="task_failed", severity="warning", scope="new", message="new")
    assert alerts.count_unread() == 1
    assert client.get("/api/nav-badges").json()["alerts"] == 1


@pytest.mark.parametrize("role", ["operator", "viewer"])
def test_delete_all_requires_admin(read_client, role):
    app, client, alerts, audit = read_client
    alerts.record(rule="test", severity="warning", scope="x", message="test")
    app.dependency_overrides[principal_from_request] = lambda: Principal("guest", role=role)
    assert client.post("/api/alerts/delete-all").status_code == 403
    assert client.get("/api/alerts").status_code == 403
    assert alerts.count_unread() == 1
    assert audit.count(action=ACTION_ALERT_DELETE_ALL) == 0


def test_delete_all_requires_same_origin_for_session_cookie(read_client):
    _, client, alerts, audit = read_client
    alerts.record(rule="test", severity="warning", scope="x", message="test")
    client.cookies.set("coding2api_session", "session")
    rejected = client.post("/api/alerts/delete-all", headers={"Origin": "https://evil.example"})
    assert rejected.status_code == 403
    assert alerts.count_unread() == 1
    assert audit.count(action=ACTION_ALERT_DELETE_ALL) == 0
    response = client.post("/api/alerts/delete-all", headers={"Origin": "http://testserver"})
    assert response.json() == {"ok": True, "deleted": 1}
