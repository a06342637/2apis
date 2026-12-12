"""Token 到期提醒按实际到期时间降噪，同一事件只提醒一次。"""

from src.config import Settings
from tests.helpers.constants import SECRET
from tests.tasks._alerting_support import StubCredentials, make_alert_task


def test_token_expiry_settings_default_is_one_hour():
    settings = Settings(_env_file=None, APP_SECRET=SECRET)
    assert settings.alert_token_expiry_hours == 1


async def test_token_expiry_task_default_window_is_one_hour(tmp_path, monkeypatch):
    credentials = StubCredentials()
    windows = []

    def expiring_tokens(*, within_seconds, now):
        windows.append(within_seconds)
        return []

    monkeypatch.setattr(credentials, "expiring_tokens", expiring_tokens)
    task, _, db = make_alert_task(tmp_path, credentials=credentials, now=lambda: 1000)
    await task.run_once()
    assert windows == [3600]
    db.close()


async def test_token_expiry_deduplicates_across_silence_and_restart(tmp_path):
    credentials = StubCredentials(expiring=[{
        "id": "c1", "provider": "trae", "nickname": "test",
        "token_expires_at": 5000,
    }])
    task, alerts, db = make_alert_task(
        tmp_path, credentials=credentials, silence_minutes=lambda: 1, now=lambda: 1000)
    assert (await task.run_once())["fired"] == 1
    task._now = lambda: 1060
    assert (await task.run_once())["suppressed"] == 1
    assert len(alerts.recent()) == 1
    db.close()
    task, alerts, db = make_alert_task(
        tmp_path, credentials=credentials, silence_minutes=lambda: 0, now=lambda: 1120)
    assert (await task.run_once())["suppressed"] == 1
    assert len(alerts.recent()) == 1
    # 新到期时间即使还在静默窗内，也应重新提醒。
    task._silence_minutes = lambda: 30
    credentials._expiring[0]["token_expires_at"] = 5100
    report = await task.run_once()
    assert (report["fired"], report["resolved"]) == (1, 1)
    assert len(alerts.recent()) == 2
    assert alerts.count_unresolved() == 1
    assert [row["resolved_at"] for row in alerts.recent() if row["ts"] == 1000] == [1120]
    db.close()


async def test_token_renewal_resolves_and_later_expiry_fires(tmp_path, monkeypatch):
    credentials = StubCredentials(expiring=[{
        "id": "c1", "provider": "trae", "nickname": "test",
        "token_expires_at": 2000,
    }])
    task, alerts, db = make_alert_task(
        tmp_path, credentials=credentials, clear_ticks=lambda: 1, now=lambda: 1000)
    statuses = []

    async def deliver(alert, now, *, status="firing"):
        statuses.append(status)
        return True, None

    monkeypatch.setattr(task, "_deliver", deliver)
    assert (await task.run_once())["fired"] == 1
    # 续签后不再位于到期窗口，按恢复迟滞只更新记录。
    credentials._expiring = []
    assert (await task.run_once())["resolved"] == 1
    assert alerts.recent()[0]["resolved_at"] == 1000
    credentials._expiring = [{
        "id": "c1", "provider": "trae", "nickname": "test",
        "token_expires_at": 3000,
    }]
    assert (await task.run_once())["fired"] == 1
    assert statuses == ["firing", "firing"]
    db.close()
