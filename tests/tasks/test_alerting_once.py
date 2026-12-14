"""All operational alert rules share one notification per active incident."""

import json

import httpx
import pytest

from src.db.repo import AlertRepository
from src.tasks.alerting import Alert, AlertTask
from src.tasks.status import TaskStatusStore
from tests.tasks._alerting_support import StubCredentials, StubStats


def make_task(memory_repo, **kwargs):
    _, db = memory_repo
    repo = AlertRepository(db)
    task = AlertTask(StubCredentials(), repo, StubStats(),
                     task_status=TaskStatusStore(), **kwargs)
    return task, repo, db


@pytest.mark.parametrize("rule", [
    "pool_empty", "task_failed", "error_rate", "key_burst", "off_hours",
    "budget", "channel_dead", "checkin_failing", "token_expiring",
])
async def test_all_rules_suppress_active_incident_across_restart(memory_repo, rule):
    alert = Alert(rule=rule, severity="warning", scope="account-a", message="first",
                  detail={"token_expires_at": 5000})
    task, repo, db = make_task(memory_repo, silence_minutes=lambda: 0)
    assert (await task._dispatch([alert], 1000))["fired"] == 1
    # Changing message/severity does not create a new incident.
    changed = Alert(rule=rule, severity="critical", scope="account-a", message="worse",
                    detail={"token_expires_at": 5000})
    assert (await task._dispatch([changed], 100000))["suppressed"] == 1
    # Reconstruct a task from the same persisted SQLite rows, with no process state.
    task, repo, db = make_task(memory_repo, silence_minutes=lambda: 1)
    assert (await task._dispatch([changed], 200000))["suppressed"] == 1
    assert len(repo.recent()) == 1


async def test_rule_and_account_scopes_are_independent(memory_repo):
    task, repo, db = make_task(memory_repo)
    alerts = [Alert(rule=rule, severity="warning", scope=scope, message="x")
              for rule, scope in [("error_rate", "a"), ("error_rate", "b"),
                                  ("key_burst", "a")]]
    assert (await task._dispatch(alerts, 1000))["fired"] == 3
    assert (await task._dispatch(alerts, 100000))["suppressed"] == 3
    assert len(repo.recent()) == 3


@pytest.mark.parametrize("fails", [False, True])
async def test_external_targets_receive_only_first_attempt_and_new_incident(memory_repo, fails):
    calls = []

    def handler(request):
        calls.append((request.url.host, json.loads(request.content)))
        return httpx.Response(500 if fails else 200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task, repo, db = make_task(
            memory_repo, client=client, clear_ticks=lambda: 1,
            webhook_url=lambda: "https://hook.example/a",
            feishu_url=lambda: "https://feishu.example/a",
            slack_url=lambda: "https://slack.example/a")
        alert = Alert(rule="pool_empty", severity="critical", scope="pool", message="x")
        assert (await task._dispatch([alert], 1000))["fired"] == 1
        assert len(calls) == 3
        row = repo.recent()[0]
        assert bool(row["delivery_error"]) == fails
        assert (await task._dispatch([alert], 100000))["suppressed"] == 1
        recovery = await task._dispatch([], 100001)
        assert (recovery["resolved"], recovery["delivered"]) == (1, 0)
        assert repo.recent()[0]["resolved_at"] == 100001
        assert len(calls) == 3
        assert (await task._dispatch([alert], 100002))["fired"] == 1
        assert len(calls) == 6
        assert len(repo.recent()) == 2



async def test_token_new_expiry_closes_old_incident(memory_repo):
    task, repo, _ = make_task(memory_repo, token_expiry_cooldown_hours=lambda: 0)
    first = Alert(rule="token_expiring", severity="warning", scope="account-a",
                  message="first", detail={"token_expires_at": 5000})
    second = Alert(rule="token_expiring", severity="warning", scope="account-a",
                   message="second", detail={"token_expires_at": 6000})
    assert (await task._dispatch([first], 1000))["fired"] == 1
    report = await task._dispatch([second], 1001)
    assert (report["fired"], report["resolved"]) == (1, 1)
    assert repo.count_unresolved() == 1
    assert [row["resolved_at"] for row in repo.recent() if row["ts"] == 1000] == [1001]
    task, repo, _ = make_task(memory_repo, token_expiry_cooldown_hours=lambda: 0)
    assert (await task._dispatch([second], 100000))["suppressed"] == 1
    assert len(repo.recent()) == 2


async def test_token_expiry_per_account_cooldown_suppresses_rotations_until_elapsed(memory_repo):
    task, repo, _ = make_task(memory_repo, clear_ticks=lambda: 1)
    first = Alert(rule="token_expiring", severity="warning", scope="account-a",
                  message="first", detail={"token_expires_at": 4000})
    rotated = Alert(rule="token_expiring", severity="warning", scope="account-a",
                    message="rotated", detail={"token_expires_at": 8000})
    other = Alert(rule="token_expiring", severity="warning", scope="account-b",
                  message="other", detail={"token_expires_at": 8000})
    assert (await task._dispatch([first], 1000))["fired"] == 1
    # Within default 24h cooldown: rotated expiry while active is suppressed.
    assert (await task._dispatch([rotated], 1000 + 3600))["suppressed"] == 1
    # Resolve + soft delete + restart still respects 24h cooldown for account-a.
    assert (await task._dispatch([], 1000 + 3601))["resolved"] == 1
    assert repo.delete_all(now=1000 + 3602) == 1
    task, repo, _ = make_task(memory_repo, clear_ticks=lambda: 1)
    report = await task._dispatch([rotated, other], 1000 + 23 * 3600)
    assert (report["fired"], report["suppressed"]) == (1, 1)
    # After 24h cooldown elapses, account-a fires again.
    after = Alert(rule="token_expiring", severity="warning", scope="account-a",
                  message="next-day", detail={"token_expires_at": 90000})
    assert (await task._dispatch([after], 1000 + 24 * 3600))["fired"] == 1


async def test_read_confirmation_does_not_restart_active_incident(memory_repo):
    task, repo, _ = make_task(memory_repo, clear_ticks=lambda: 1)
    alert = Alert(rule="pool_empty", severity="critical", scope="pool", message="active")
    assert (await task._dispatch([alert], 1000))["fired"] == 1
    assert repo.mark_all_read(now=1001) == 1
    assert repo.count_unread() == 0
    assert (await task._dispatch([alert], 2000))["suppressed"] == 1
    task, repo, _ = make_task(memory_repo, clear_ticks=lambda: 1)
    assert (await task._dispatch([alert], 3000))["suppressed"] == 1
    assert repo.count_all() == repo.count_unresolved() == 1
    assert repo.recent()[0]["resolved_at"] is None
    assert (await task._dispatch([], 3001))["resolved"] == 1
    assert (await task._dispatch([alert], 3002))["fired"] == 1
    assert repo.count_all() == 2
    assert repo.count_unread() == repo.count_unresolved() == 1


async def test_deleted_active_incident_survives_restart_and_true_recovery(memory_repo):
    task, repo, _ = make_task(memory_repo, clear_ticks=lambda: 1)
    alert = Alert(rule="pool_empty", severity="critical", scope="pool", message="active")
    assert (await task._dispatch([alert], 1000))["fired"] == 1
    assert repo.delete_all(now=1001) == 1
    assert (await task._dispatch([alert], 100000))["suppressed"] == 1
    task, repo, _ = make_task(memory_repo, clear_ticks=lambda: 1)
    assert (await task._dispatch([alert], 200000))["suppressed"] == 1
    assert repo.recent() == []
    assert repo.count_unresolved() == 1
    assert (await task._dispatch([], 200001))["resolved"] == 1
    assert (await task._dispatch([alert], 200002))["fired"] == 1
    assert len(repo.recent()) == repo.count_unread() == 1
    assert repo.recent()[0]["deleted_at"] is None
