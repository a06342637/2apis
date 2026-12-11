"""Miora 后台自动续签热配置：开关与独立提前窗口（不影响手动续签与其他渠道）。"""

from __future__ import annotations

from dataclasses import dataclass

from src.config import Settings
from src.provider.miora import MioraProvider
from src.runtime_settings import RuntimeSettings
from src.tasks.refresh import RefreshTask
from tests.helpers.constants import SECRET
from tests.helpers.stores import MemoryStore


@dataclass
class _StubCredential:
    expires_at: int
    refresh_token: str = "rt-other"

    def needs_refresh(self, skew_seconds: int, now: int) -> bool:
        return self.expires_at <= now + max(0, skew_seconds)


class _StubOtherProvider:
    def __init__(self) -> None:
        self.refreshed: list[str] = []

    def credential_from(self, data: dict) -> _StubCredential:
        return _StubCredential(expires_at=int(data["expires_at"]))

    async def refresh(self, data: dict) -> dict:
        self.refreshed.append(data["uid"])
        return {**data, "expires_at": int(data["expires_at"]) + 100 * 3600}


class _StubMioraClient:
    def __init__(self) -> None:
        self.refreshed: list[str] = []

    async def refresh_token(self, credential) -> dict:
        self.refreshed.append(credential.uid)
        return {
            "access_token": "miora-rotated-access",
            "refresh_token": "miora-rotated-refresh",
            "uid": credential.uid,
            "expires_at": credential.expires_at + 15 * 86400,
        }


async def test_miora_auto_refresh_toggle_and_custom_skew_window(memory_repo):
    credentials, db = memory_repo
    now = 1_700_000_000
    # 距离到期还有 50 小时：默认全局 24h 窗口不会触发，但 Miora 单独 72h 窗口会触发。
    miora_id = credentials.add(
        provider="miora",
        credential_data={
            "access_token": "miora-access-1",
            "refresh_token": "miora-refresh-1",
            "uid": "miora-u1",
            "expires_at": now + 50 * 3600,
        },
    )
    other_id = credentials.add(
        provider="codearts",
        credential_data={"uid": "ca-u1", "expires_at": now + 10 * 3600},
    )
    miora_client = _StubMioraClient()
    miora_provider = MioraProvider(client=miora_client)  # type: ignore[arg-type]
    other_provider = _StubOtherProvider()
    providers = {"miora": miora_provider, "codearts": other_provider}

    # 1. 关闭 Miora 自动续签：跳过 Miora，但其他渠道照常续签，且手动 refresh_now 仍可用。
    task_disabled = RefreshTask(
        credentials,
        providers,
        skew_seconds=24 * 3600,
        miora_auto_refresh_enabled=False,
        miora_skew_seconds=72 * 3600,
        now=lambda: now,
    )
    report1 = await task_disabled.run_once()
    assert report1.attempted == 1 and report1.succeeded == 1
    assert other_provider.refreshed == ["ca-u1"]
    assert miora_client.refreshed == []

    # 手动续签不受后台自动续签开关限制
    await task_disabled.refresh_now(miora_id)
    assert miora_client.refreshed == ["miora-u1"]

    # 2. 重置到期为 50h 后：miora_skew_seconds=0 时沿用全局 24h（不触发）；
    #    热改为 72h 后立即触发 Miora 自动续签。
    credentials.save_credential_data(
        miora_id,
        {
            "access_token": "miora-access-2",
            "refresh_token": "miora-refresh-2",
            "uid": "miora-u1",
            "expires_at": now + 50 * 3600,
        },
    )
    skew_hours = [0]
    enabled = [True]
    task_live = RefreshTask(
        credentials,
        providers,
        skew_seconds=24 * 3600,
        miora_auto_refresh_enabled=lambda: enabled[0],
        miora_skew_seconds=lambda: skew_hours[0] * 3600,
        now=lambda: now,
    )
    report2 = await task_live.run_once()
    assert report2.attempted == 0
    assert len(miora_client.refreshed) == 1

    skew_hours[0] = 72
    report3 = await task_live.run_once()
    assert report3.attempted == 1 and report3.succeeded == 1
    assert miora_client.refreshed == ["miora-u1", "miora-u1"]
    assert credentials.credential_data(other_id)["expires_at"] == now + 110 * 3600

    # 3. RuntimeSettings 校验默认与热更读取
    runtime = RuntimeSettings(Settings(_env_file=None, APP_SECRET=SECRET), MemoryStore())
    assert runtime.miora_auto_refresh_enabled is True
    assert runtime.miora_refresh_skew_hours == 0
    runtime.set("miora_auto_refresh_enabled", False)
    runtime.set("miora_refresh_skew_hours", 72)
    assert runtime.miora_auto_refresh_enabled is False
    assert runtime.miora_refresh_skew_hours == 72
