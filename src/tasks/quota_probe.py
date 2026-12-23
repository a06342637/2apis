"""周期额度探测：写回 credentials.quota_* 与 health。"""

from __future__ import annotations

import logging
import time

from ..db.crypto import CredentialDecryptError
from ..db.repo import CredentialRepository
from ..error_text import error_text
from ..provider.base import Quota
from ..provider.probe_failure import relogin_reason
from ..request_context import credential_scope
from . import TaskReport
from .egress import is_egress_error
from .maintenance import MaintenanceQueue, background_slot
from .pacer import Pacer

logger = logging.getLogger(__name__)


class QuotaProbeTask:
    """周期额度探测 → 写回 credentials.quota_* 与 health。"""

    def __init__(self, credentials: CredentialRepository, providers: dict,
                 pacer: Pacer | None = None, *,
                 maintenance: MaintenanceQueue | None = None) -> None:
        self._credentials = credentials
        self._providers = providers
        self._maintenance = maintenance
        self._pacer = pacer

    async def run_once(self, *, apply_pacing: bool = True) -> TaskReport:
        report = TaskReport()
        now_ts = int(time.time())
        for candidate in self._credentials.candidates():
            # 软暂停不影响额度维护；已需重新登录的硬禁用或已过期不可续签凭证直接跳过。
            if candidate.disabled or candidate.is_token_expired_unrefreshable(now_ts):
                report.skipped += 1
                continue
            provider = self._providers.get(candidate.provider)
            if provider is None:
                report.skipped += 1
                continue
            async with background_slot(
                    self._maintenance, candidate.provider, candidate.credential_id,
                    "quota_probe") as admitted:
                if not admitted:
                    report.skipped += 1
                    continue
                if (self._maintenance is not None
                        and not self._credentials.maintenance_allowed(candidate.credential_id)):
                    report.skipped += 1
                    continue
                # 解不开（APP_SECRET 换过 / 密文损坏）→ 跳过这条凭证：一条坏凭证
                # 不该让整轮额度探测失败（早先直接冒泡 → 整轮任务挂掉）。
                try:
                    data = self._credentials.credential_data(candidate.credential_id)
                except CredentialDecryptError:
                    logger.error("额度探测跳过 %s：凭证解密失败（APP_SECRET 是否被更换过？）",
                                 candidate.credential_id)
                    report.skipped += 1
                    continue
                if data is None:
                    report.skipped += 1
                    continue
                report.attempted += 1
                if apply_pacing and self._pacer is not None:
                    await self._pacer.wait_turn()
                try:
                    # 出口 IP 粘性：探活与推理必须走同一出口（见 provider/proxy.py）
                    with credential_scope(candidate.credential_id):
                        quota = await provider.probe_quota(data)
                except Exception as error:  # noqa: BLE001 - 探测失败不能中断整批
                    if is_egress_error(error):
                        logger.debug("quota probe skipped (egress unavailable) for %s: %s",
                                     candidate.credential_id, error_text(error))
                    else:
                        logger.warning("quota probe failed for %s: %s", candidate.credential_id,
                                       error_text(error))
                    reason = relogin_reason(candidate.provider, error, provider)
                    if reason:
                        # DEAD 是确定性的登录态死亡：端口探测已经证实，留着它
                        # 只会每小时再撞一次。硬禁用后管理台显示可操作原因。
                        self._credentials.mark_relogin_required(
                            candidate.credential_id, reason)
                    else:
                        # 其余探测失败 → health 置 NULL（unknown），绝不当作 0 分
                        self._credentials.mark_probe_failed(candidate.credential_id)
                    report.failed += 1
                    continue
                self._apply(candidate.credential_id, quota)
                report.succeeded += 1
        return report

    def _apply(self, credential_id: str, quota: Quota) -> None:
        self._credentials.save_quota(credential_id, quota)
