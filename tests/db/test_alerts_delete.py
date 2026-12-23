"""Notification deletion preserves persistent active incident state."""

import pytest

from src.db.migrate import SCHEMA_VERSION, apply_schema, schema_version
from src.db.repo import AlertRepository


def test_delete_all_hides_notifications_without_resolving(memory_repo):
    _, db = memory_repo
    alerts = AlertRepository(db)
    assert alerts.delete_all(now=50) == 0
    active = alerts.record(rule="pool_empty", severity="critical", scope="pool",
                           message="active", now=100)
    recovered = alerts.record(rule="task_failed", severity="warning", scope="task",
                              message="recovered", now=101)
    alerts.resolve_by_id(recovered, now=150)
    assert alerts.delete_all(now=200) == 2
    assert alerts.delete_all(now=300) == 0
    assert alerts.recent() == []
    assert alerts.count_all() == alerts.count_unread() == 0
    assert alerts.mark_all_read(now=400) == 0
    rows = list(db.connect().execute("SELECT * FROM alert_events"))
    assert all(row["deleted_at"] == 200 and row["read_at"] is None for row in rows)
    assert alerts.resolve_by_id(active, now=500) == 0
    restarted = AlertRepository(db)
    assert restarted.count_unresolved() == len(restarted.unresolved()) == 1
    assert restarted.last_ts("pool_empty", "pool") == 100
    assert restarted.prune(keep_days=1, now=10 * 86400) == 1
    assert len(restarted.unresolved()) == 1
    assert restarted.resolve("pool_empty", "pool", now=600) == 1
    assert restarted.prune(keep_days=1, now=10 * 86400) == 1
    new = restarted.record(rule="pool_empty", severity="critical", scope="pool",
                           message="new incident", now=700)
    assert restarted.recent()[0]["id"] == new
    assert restarted.recent()[0]["deleted_at"] is None
    assert restarted.count_all() == restarted.count_unread() == 1


@pytest.mark.parametrize("version", [49, 50])
def test_delete_column_legacy_migration_is_idempotent(memory_repo, version):
    _, db = memory_repo
    conn = db.connect()
    conn.execute("DROP INDEX idx_alert_unread")
    conn.execute("ALTER TABLE alert_events DROP COLUMN deleted_at")
    if version == 49:
        conn.execute("ALTER TABLE alert_events DROP COLUMN read_at")
    conn.execute(f"PRAGMA user_version = {version}")
    conn.execute("INSERT INTO alert_events(id, ts, rule, severity, scope, message) "
                 "VALUES ('legacy', 100, 'pool_empty', 'critical', 'pool', 'old')")
    apply_schema(conn)
    assert schema_version(conn) == SCHEMA_VERSION
    row = conn.execute("SELECT * FROM alert_events WHERE id='legacy'").fetchone()
    assert row["deleted_at"] is None and row["read_at"] is None
    conn.execute("UPDATE alert_events SET deleted_at=200, read_at=150 WHERE id='legacy'")
    apply_schema(conn)
    row = conn.execute("SELECT * FROM alert_events WHERE id='legacy'").fetchone()
    assert row["deleted_at"] == 200 and row["read_at"] == 150
    assert row["resolved_at"] is None
