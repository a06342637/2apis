"""告警历史保留期不能清掉未恢复事件的持久化去重状态。"""

from src.db.repo import AlertRepository


def test_prune_only_expired_resolved_alerts(memory_repo):
    _, db = memory_repo
    alerts = AlertRepository(db)
    now = 10 * 86400
    cutoff = now - 2 * 86400
    retained = set()
    expired_resolved = set()
    for resolved in (False, True):
        for ts in (cutoff - 1, cutoff, cutoff + 1):
            alert_id = alerts.record(
                rule="test", severity="warning", scope=str(ts), message="test", now=ts)
            if resolved:
                assert alerts.resolve_by_id(alert_id, now=now) == 1
            if resolved and ts < cutoff:
                expired_resolved.add(alert_id)
            else:
                retained.add(alert_id)

    assert alerts.prune(keep_days=2, now=now) == len(expired_resolved) == 1
    assert {row["id"] for row in alerts.recent()} == retained
    assert alerts.count_unresolved() == 3
    assert alerts.prune(keep_days=2, now=now) == 0

    # 重新构造仓储仍能读到超过保留期的活动事件，恢复后才允许清理。
    restarted = AlertRepository(db)
    unresolved = restarted.unresolved()
    assert len(unresolved) == 3
    assert any(int(row["scope"]) < cutoff for row in unresolved)
    for row in unresolved:
        assert restarted.resolve(row["rule"], row["scope"], now=now) >= 1
    assert restarted.prune(keep_days=2, now=now) == 1
    assert restarted.count_all() == 4
    assert restarted.count_unresolved() == 0


def test_read_all_preserves_incident_state_and_timestamp(memory_repo):
    _, db = memory_repo
    alerts = AlertRepository(db)
    assert alerts.count_unread() == 0
    assert alerts.mark_all_read(now=50) == 0
    active = alerts.record(rule="pool_empty", severity="critical", scope="pool",
                           message="active", now=100)
    recovered = alerts.record(rule="task_failed", severity="warning", scope="task",
                              message="recovered", now=101)
    alerts.resolve_by_id(recovered, now=150)
    assert alerts.count_unread() == 2
    assert alerts.mark_all_read(now=200) == 2
    assert alerts.mark_all_read(now=300) == 0
    rows = {row["id"]: row for row in alerts.recent()}
    assert rows[active]["read_at"] == rows[recovered]["read_at"] == 200
    assert rows[active]["resolved_at"] is None
    assert rows[recovered]["resolved_at"] == 150
    assert alerts.count_unresolved() == 1
    assert alerts.last_ts("pool_empty", "pool") == 100
    assert AlertRepository(db).count_unread() == 0
    assert len(AlertRepository(db).unresolved()) == 1
