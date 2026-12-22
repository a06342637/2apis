"""管理台凭证运维：CRUD / toggle / pin / probe / checkin / 成长中心 / 账号切换 / 批量。

探测失败原因翻译（describe_probe_failure）在此，因为只有这里返回探测结果。

批量端点（`POST /api/credentials/batch`）与单条端点共用同一组动作实现
（`probe_credential_once` / `checkin_credential_once`），避免「批量版」与
「单条版」两套逻辑各自漂移——比如探测失败的 reason 翻译只在单条版修好。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from anyio import CancelScope, create_task_group
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from ..audit.actions import (
    ACTION_CREDENTIAL_CHECKIN_SETTINGS,
    ACTION_CREDENTIAL_DELETE,
    ACTION_CREDENTIAL_EXPORT,
    ACTION_CREDENTIAL_IMPORT,
    ACTION_CREDENTIAL_LIMITS,
    ACTION_CREDENTIAL_LOGIN_SECRET,
    ACTION_CREDENTIAL_NICKNAME,
    ACTION_CREDENTIAL_PIN,
    ACTION_CREDENTIAL_REVIVE,
    ACTION_CREDENTIAL_SWITCH_ACCOUNT,
    ACTION_CREDENTIAL_TAGS,
    ACTION_CREDENTIAL_TOGGLE,
    ACTION_CREDENTIAL_WEB_COOKIE,
    ACTION_CREDENTIAL_WEIGHT,
)
from ..auth.access import normalize_allowed_models
from ..auth.rbac import require_operator
from ..compat.openai.errors import error_payload
from ..compat.openai.request import InvalidRequest
from ..engine.limits import day_start
from ..provider.base import CheckinResult, GrowthResult, GrowthStep, StepStatus
from ..provider.login_identity import (
    MANUAL_MERGE_PROVIDERS,
    login_identities_for,
)
from ..provider.probe_failure import relogin_reason
from ..provider.tos import tos_for
from ..request_context import credential_scope
from ..sorting import sort_rows
from ..tags import parse_tags
from ..tasks.maintenance import MaintenanceBusy
from .credential_export import encode_credential_export, validate_export_ids
from .credential_login import DuplicateCredential, replace_credential, save_login_credential
from .deps import Services, csrf_protected, principal_from_request

logger = logging.getLogger(__name__)

# 账号切换列表排序：API 键 → 取值函数（昵称缺失排最后）。
ACCOUNT_SORT_KEYS = {
    "nickname": lambda row: row["nickname"] or None,
    "account_id": lambda row: row["account_id"],
    "type": lambda row: row["type"],
}

# 批量端点支持的动作。刻意只收「已有单条端点」的动作：
# - 刷新令牌是一次性的，因此主动续签只支持逐账号操作；
# - `delete` 由前端独立二次确认；后端沿用 operator/CSRF 和逐条结果边界。
BATCH_ACTIONS = frozenset({
    "probe", "toggle", "checkin", "revive", "delete", "delete_zero", "delete_disabled",
})

# 只纳入能提供明确余额证据的适配器，新渠道默认不允许破坏性清理。
ZERO_PROBE_PROVIDERS = frozenset({"miora", "codebuddy", "codebuddy_intl", "trae", "qoder",
                                  "codearts", "officeace", "lingxi", "raccoon"})

# 单次批量的上限：一次点「全部探测」最多打多少个上游。上限存在的原因是
# 探测/签到都会真的出网，没有上限时前端一个「全选」就能把整池凭证的请求
# 同时排进事件循环。
BATCH_MAX_IDS = 200

# 批量导入上限：每条都要解密去重 + 写库 + 入队探测，允许无上限等于允许一次
# 请求里塞几千次数据库写。100 条覆盖正常「换号」场景，又不会把事件循环占死。
BATCH_IMPORT_MAX_ITEMS = 100

# 网页 Cookie 的最大长度：正常一条 Qoder 会话 Cookie 几百字符，1 万已远超；
# 上限只为拦住误粘贴整段请求头/文件内容，不做格式校验（Cookie 结构随上游变）。
WEB_COOKIE_MAX_LENGTH = 10_000

# 昵称是单行展示文本；拒绝控制字符和不能保存为 UTF-8 的孤立代理项。
CREDENTIAL_NICKNAME_MAX_LENGTH = 128
_INVALID_NICKNAME_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]")

# 账号密码的长度上限：只为拦住误粘贴（整段 JSON / 文件），不做格式校验——
# 手机号形态由上游登录接口裁决（见 provider/raccoon/login.py 的归一）。
LOGIN_PHONE_MAX_LENGTH = 32
LOGIN_PASSWORD_MAX_LENGTH = 128

# 调度权重范围：正数越优先、负数越靠后，0 = 默认。上限只为拦住误输入，
# 不参与归一化（同档内按数值稳定排序）。
WEIGHT_MIN = -1000
WEIGHT_MAX = 1000
MAX_SQLITE_INTEGER = 2**63 - 1

# 批量的在途并发上限。后台任务用 Pacer 严格串行化上游请求，但那是跨任务
# 节流；批量端点由操作员手动触发，若完全串行则 50 个号要等几分钟才返回。
# 折中：限制同时在途的凭证数，既不打爆上游，也不至于让请求长时间挂住。
BATCH_CONCURRENCY = 4
# Stop admitting new work before the browser's 10-minute timeout, leaving time
# for the last wave's already-started upstream operations to finish.
BATCH_ADMISSION_BUDGET_SECONDS = 8 * 60
ZERO_RECHECK_BUDGET_SECONDS = 8 * 60


def _miora_batch_nickname_factory() -> Callable[[], str]:
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
    sequence = 0

    def next_name() -> str:
        nonlocal sequence
        sequence += 1
        return f"{stamp}-{sequence:03d}"

    return next_name

# 批量动作 → 审计动作。探测 / 签到是只读语义（与单条端点一致，不写审计），
# 真正改动凭证状态的 toggle / revive / delete 落一条汇总流水。
# 删除另记录逐条目标，保证批量操作后仍能追溯具体被删账号。
# 写入本身有兜底：审计落库失败只记 warning，不让整批操作返回 500
# （逐条结果比留痕更重要，且变更此时已提交生效）。
BATCH_AUDIT_ACTIONS = {
    "toggle": ACTION_CREDENTIAL_TOGGLE,
    "revive": ACTION_CREDENTIAL_REVIVE,
    "delete": ACTION_CREDENTIAL_DELETE,
    "delete_zero": ACTION_CREDENTIAL_DELETE,
    "delete_disabled": ACTION_CREDENTIAL_DELETE,
}


def _optional_limit(payload: dict, key: str, *, integer: bool = False):
    """限额字段解析：缺省 / null / ≤0 一律当「关闭」，非数值报 400。"""
    if payload.get(key) is None:
        return None
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest(f"{key} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise InvalidRequest(f"{key} must be finite")
    if value <= 0:
        return None
    if integer and value > MAX_SQLITE_INTEGER:
        raise InvalidRequest(f"{key} must fit a signed 64-bit integer")
    try:
        number = int(value) if integer else float(value)
    except OverflowError as error:
        raise InvalidRequest(f"{key} must fit a finite number") from error
    return number if number > 0 else None


def _per_model_limits(payload: dict) -> dict[str, int]:
    """按模型 token 上限：{模型名: 上限}；空值 / ≤0 的项直接丢弃。"""
    raw = payload.get("per_model_tokens")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidRequest("per_model_tokens must be an object")
    out: dict[str, int] = {}
    for model, cap in raw.items():
        name = str(model).strip()
        if not name:
            continue
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) \
                or (isinstance(cap, float) and not math.isfinite(cap)):
            raise InvalidRequest(f"per_model_tokens[{name}] must be a number")
        if cap > MAX_SQLITE_INTEGER:
            raise InvalidRequest(f"per_model_tokens[{name}] must fit a signed 64-bit integer")
        cap_int = int(cap)
        if cap_int > 0:
            out[name] = cap_int
    return out


def _limits_detail(limits: dict) -> str:
    """限额审计明细：一行可读短句（空配置=清除）。"""
    parts: list[str] = []
    if limits["keep_credits"]:
        parts.append(f"保留积分 {limits['keep_credits']:g}")
    if limits["daily_tokens"]:
        parts.append(f"每日 token {limits['daily_tokens']}")
    if limits["daily_credits"]:
        parts.append(f"每日积分 {limits['daily_credits']:g}")
    if limits["per_model_tokens"]:
        models = ", ".join(f"{m}:{c}" for m, c in sorted(limits["per_model_tokens"].items()))
        parts.append(f"按模型 {models}")
    return "；".join(parts) or "清除限额"


def _expected_version(payload: dict) -> int | None:
    """读取乐观并发版本号 `expected_updated_at`（不传 = 旧行为，见端点注释）。"""
    raw = payload.get("expected_updated_at")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= MAX_SQLITE_INTEGER:
        raise InvalidRequest("expected_updated_at must be a non-negative signed 64-bit integer")
    return raw


def describe_probe_failure(error: Exception) -> str:
    """把探测异常翻译成用户能据以行动的原因。

    不能直接暴露 Python 类名（如 UpstreamProtocolViolation）——那是实现细节，
    用户看到它既判断不出问题，也不知道下一步该做什么。

    按**基类**分派：所有渠道的 `UpstreamHTTPError` 都继承
    `provider.base.UpstreamHTTPError`，`UpstreamProtocolViolation` 也已收归
    `provider.base`，故这里无需逐渠道 import——新增渠道自动被覆盖，不会像
    早先那样只因漏 import 某家就退化成 `unknown_error`。
    """
    from ..provider.base import UpstreamHTTPError, UpstreamProtocolViolation

    if isinstance(error, UpstreamHTTPError):
        status = getattr(error, "status", 0)
        if status in (401, 403):
            return "credential_rejected"      # 凭证失效，需要重新登录
        if status == 429:
            return "rate_limited"             # 上游限流，稍后再试
        if status >= 500:
            return "upstream_unavailable"     # 上游故障，与凭证无关
        return "upstream_rejected"            # 上游拒绝该请求
    if isinstance(error, UpstreamProtocolViolation):
        return "upstream_response_invalid"    # 响应结构不符，可能是上游改版
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        # 连接阶段失败：DNS 解析失败 / 连不上域名 / 连接被拒 / 建连超时。
        # 注意 `ConnectTimeout` 是 `TimeoutException` 而非 `ConnectError`
        # 子类，故两类都要在这里列出。这是「网络不可达」，与「连上了但
        # 读超时」的用户动作不同
        return "network_unreachable"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "upstream_timeout"             # 已连上但响应超时
    if isinstance(error, (httpx.TransportError, OSError)):
        return "network_unreachable"          # 其余传输层失败（读中断 / TLS 中止）
    return "unknown_error"


async def probe_credential_once(credentials, provider, data, credential_id: str) -> dict:
    """探测一条凭证并把结果写回额度 / 健康度，返回对外响应体。

    单条与批量端点共用这一份实现：探测失败是**正常结果**而不是异常——
    降级为 `{"probed": False, "reason": ...}`，调用方（单条端点）照旧回 200。
    两处各写一份时，`describe_probe_failure` 的修正只落在一处，另一处继续
    把 Python 类名当 reason 吐给用户。
    """
    try:
        with credential_scope(credential_id):
            quota = await provider.probe_quota(data)
    except Exception as error:  # noqa: BLE001 - 探测失败 → unknown，不当作 0
        # DEAD（401）已经是确定性结论：和聊天路径一样硬禁用，管理台直接显示
        #「重新粘贴 Cookie」，而不是停留在「未探测到额度」继续被调度。
        login_reason = relogin_reason(
            credentials.provider_of(credential_id) or "", error)
        if login_reason:
            credentials.mark_relogin_required(credential_id, login_reason)
        else:
            credentials.mark_probe_failed(credential_id)
        reason = describe_probe_failure(error)
        logger.info("额度探测失败 %s: %s", credential_id, reason)
        # detail 只在**服务端日志**里带上游原文（可能是 2048 字的响应体摘要）；
        # 对外只回受控 reason，避免上游回显请求头/正文时泄露凭证片段。
        logger.info("额度探测失败详情 %s: %s", credential_id, str(error)[:200])
        return {"probed": False, "reason": reason}
    credentials.save_quota(credential_id, quota)
    return {"probed": True, "remaining": quota.remaining, "total": quota.total,
            "cycle_end": quota.cycle_end}


async def checkin_credential_once(credentials, provider, data, credential_id: str,
                                  schedule_probe, checkin_events) -> dict:
    """签到一条凭证，返回对外响应体（单条与批量共用）。

    **上游失败是正常结果，不是异常**：账号被禁用 / 登录过期 / 限流都是上游
    对这条凭证的真实答复，直接抛出去会变成 ASGI 500 + 一整屏 traceback
    （实测 2026-10-26 14:47 管理台点「签到」回 500，前端只弹「签到失败」，
    看不出是账号被禁用）。这里把异常收成 `ok=False` + 可读 message：
    前端本来就按 `ok` / `message` 渲染（见 `CredentialsPage` 的 checkin 分支），
    批量端点也不必再单独兜一次。

    `checkin_events` 是签到审计日志仓储：成功/失败/已签都落一行（trigger=manual），
    逐次结果落库后，管理台「签到记录」才能回答「这个号上次签到是什么时候、
    领了多少、上游回了什么」。
    """
    try:
        with credential_scope(credential_id):
            result = await provider.checkin(data)
    except Exception as error:  # noqa: BLE001 - 上游失败 → 失败结果，非 500
        reason = describe_probe_failure(error)
        logger.info("签到失败 %s: %s", credential_id, reason)
        # detail 只进服务端日志：上游原文可能回显凭证片段
        logger.info("签到失败详情 %s: %s", credential_id, str(error)[:200])
        checkin_events.record(
            credential_id=credential_id,
            result=CheckinResult(ok=False, message=f"签到失败：{reason}"),
            trigger="manual")
        return {"ok": False, "credit": None, "code": None,
                "message": f"签到失败：{reason}", "already_checked_in": False,
                "status": None}
    if result.ok:
        # 签到成功就会改变额度（领到积分 / 确认今日已发）：立刻重探测一次，
        # 套餐明细与额度合计不必等下一轮周期探测。`already_checked_in` 也照样
        # 重探——它同样意味着「上游那边有积分了」。
        schedule_probe(credential_id)
    checkin_events.record(credential_id=credential_id, result=result, trigger="manual")
    # already_checked_in 必须透传：前端靠它区分「刚签到」与「今天已签过」
    return {"ok": result.ok, "credit": result.credit, "code": result.code,
            "message": result.message,
            "already_checked_in": result.already_checked_in,
            # 渠道可选的活动状态（连续天数/今日积分）；无此能力的渠道为 None
            "status": result.status}


def _zen_slot_target(credentials) -> str | None:
    """挑出 zen 的单槽目标行：**最早创建**的那条（没有则 None）。

    zen 是单槽渠道，正常只有一行；一旦历史遗留/并发导入留下多行，原来的
    `candidates(["zen"])[0]` 取的是裸 `SELECT` 的第一行——顺序不确定，且
    多余旧行无人清理。这里按 `created_at`（并列再按 id）确定性取最早一条，
    与 `find_login_credential` 的「统计归属挂在最早 id」口径一致。
    """
    rows = sorted((row for row in credentials.list_all()
                   if row["provider"] == "zen"),
                  key=lambda row: (row["created_at"], row["id"]))
    if not rows:
        return None
    if len(rows) > 1:
        # 多行 zen 是异常状态（单槽渠道本该只有一条）：不擅自删数据，但必须
        # 留痕，否则「合并到了哪条、剩下几条僵尸行」事后完全无法追溯。
        logger.warning("检测到 zen 渠道有 %d 条凭证（单槽渠道应为 1 条），"
                       "合并到最早的一条 %s：%s",
                       len(rows), rows[0]["id"], [row["id"] for row in rows[1:]])
    return rows[0]["id"]


class _CheckinPaused(InvalidRequest):
    """Manual check-in is paused; a batch reports this row as skipped."""


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    credentials = services.credentials
    registry = services.registry
    schedule_probe = services.schedule_probe
    export_lock = threading.Lock()

    def export_selected(ids: list[str], username: str) -> bytes:
        # 解密/编码不占事件循环；锁在 worker 内持有，断开请求也不会放开仍在
        # 运行的导出，避免多个 16 MiB 文件同时编码耗尽小内存主机。
        with export_lock:
            content = encode_credential_export(credentials, ids)
            services.audit.record(
                actor=username, action=ACTION_CREDENTIAL_EXPORT,
                detail=json.dumps({"count": len(ids), "ids": ids}, ensure_ascii=False))
            logger.info("管理员 %s 批量导出 %d 条凭证", username, len(ids))
            return content

    def provider_for(credential_id: str, capability: str | None = None,
                     error: str | None = None):
        """取凭证对应的上游 provider 与其凭证数据；缺失/不支持即 400。

        集中了 7 个 handler 共用的三行前导（provider_of → registry.get →
        credential_data）。以前逐份复写，漏掉任一判空就会把 None 传进上游
        调用，报错从「凭证不存在」退化成难以理解的 AttributeError。

        `capability` 为 None 时文案是 "credential not found"（探测端点），
        否则是 "credential does not support {capability}"；`error` 可覆盖后者，
        用于两处对外文案与能力名不一致的端点（"checkin status" / "growth center"
        / "activity report" / "account switching"）。这些串是既有对外契约。
        """
        provider = registry.get(credentials.provider_of(credential_id) or "")
        data = credentials.credential_data(credential_id)
        # 能力检查用 getattr(...) is None 而非 hasattr：CodeBuddy 国际站以
        # 类属性 `growth = None` 显式声明「不支持」，hasattr 会放它过去。
        if provider is None or data is None or (
                capability is not None and getattr(provider, capability, None) is None):
            raise InvalidRequest(
                error or ("credential not found" if capability is None
                          else f"credential does not support {capability}"))
        return provider, data

    def require_checkin_enabled(credential_id: str) -> None:
        if credentials.is_checkin_paused(credential_id):
            raise _CheckinPaused("该账号已停止签到，请先恢复签到。")

    @router.get("/api/credentials")
    async def list_credentials(sort: str | None = None, order: str | None = None,
                               principal=Depends(principal_from_request)):
        window = services.settings.quota_expiry_window_seconds
        secondary = services.settings.quota_expiry_secondary_window_seconds
        rows = credentials.list_all(
                    expiring_window=window, expiring_secondary_window=secondary,
                    sort=sort, order=order,
                    # 昵称来自共享池（常含邮箱/手机）：仅 admin/operator 可见
                    include_nickname=principal.is_operator)
        # 限额配置按凭证附带（缺行 = null = 不受限）：管理台据此显示护栏与
        # 编辑入口；吊销/未配置的渠道不额外占字段。
        limits_map = services.limits.map()
        # 今日签到：组头要「一眼确认签没签成功」，故按凭证附带本地审计日志里
        # **今天（北京时间）最近一条**结果。不发上游请求——30s 轮询不该为几十个
        # 号各打一次签到场，也不看 HTTP 200，只看落库的结论（与「签到记录」
        # 抽屉同一份数据）。今日无记录 = 缺席（任务未轮到 / 暂停 / 渠道不支持），
        # 不是失败。
        checkin_today = services.checkin_events.latest_since(
            day_start(int(time.time())))
        for row in rows:
            row["quota_probe_pending"] = row["id"] in services.pending_quota_probes
            record = limits_map.get(row["id"])
            row["limits"] = record.as_dict() if record is not None else None
            row["checkin_today"] = checkin_today.get(row["id"])
        return {"credentials": rows,
                "expiry_window_seconds": window,
                "expiry_secondary_window_seconds": secondary,
                # 到期预警阈值：前端进度条与 <1h 红字同源，避免两处各写一个数
                "token_expiry_warning_seconds":
                    services.settings.token_expiry_warning_seconds,
                "viewer": principal.username,
                "is_admin": principal.is_admin,
                # 凭证写门槛（admin 或 operator）：前端据此决定是否显示
                # 导入/启停/删除等写操作，与后端 require_operator 同一口径。
                "is_operator": principal.is_operator,
                # 渠道 ToS 风险登记（green/gray/red + 理由）：导入对话框在管理员
                # 选渠道时直接展示，避免「加完号才发现是灰区」。只做提示与审计，
                # 不参与调度、不阻断导入（红线渠道本就没接）。
                "tos_risks": {pid: tos_for(pid).as_dict() for pid in registry}}

    def prepare_import(item: dict) -> tuple[str, dict, list[str]]:
        """校验一条导入项 → (渠道, 标准化后的凭证, 标签)。

        单条与批量导入共用：映射失败（渠道不认识模型/字段）、标签非法都在这里
        收敛成 400 文案，批量端点只需带上下标即可。
        """
        provider_id = str(item.get("provider") or "")
        if provider_id not in registry:
            raise InvalidRequest(f"unknown provider {provider_id!r}")
        credential_data = registry[provider_id].import_credential(
            item.get("credential") or {})
        try:
            # 导入时可选带标签（列表页「添加」对话框不填即为空）
            tags = parse_tags(item.get("tags"))
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
        return provider_id, credential_data, tags

    async def register_import(provider_id: str, credential_data: dict, tags: list[str],
                              nickname: str, principal, *,
                              new_nickname: Callable[[], str] | None = None,
                              skip_existing: bool = False) -> dict:
        """落库 + 审计 + 探测入队；返回凭证 id、ToS 风险与是否就地合并。

        `MANUAL_MERGE_PROVIDERS`（灵犀 / 小浣熊）没有 OAuth 轨道，手工导入就是
        它们的「重新登录」：`uid` 相同的凭据必须更新既有行而不是新增。否则同
        一个账号重登一次就多一条重复凭证，旧行的会话已被新登录顶掉、只能等
        下一次 401 才被硬禁用；小浣熊还会把同一账号当两个号并发（额度/积分
        双份统计，且绕过节流器按账号算的并发上限）。

        `async` 是因为 zen 单槽合并要持凭证级 `edit_lock`（与账号登录
        `credential_login.save_login_credential` 同口径）。
        """
        merged = False
        credential_id = ""
        if provider_id in MANUAL_MERGE_PROVIDERS:
            # 手工会话导入与 OAuth 登录共用渠道锁和凭证编辑锁，不能覆盖正在续期的票。
            credential_id, merged = await save_login_credential(
                services, provider_id=provider_id, credential_data=credential_data,
                nickname=nickname, added_by=principal.username, tags=tags,
                new_nickname=new_nickname, merge_identical=new_nickname is not None,
                skip_existing=skip_existing)
        if not merged and provider_id == "zen" and credential_data.get("api_key"):
            # zen 是单槽渠道（一条虚拟凭证代表整条上游）：带 Key 导入不是
            # 「再加一条号」，而是把这条虚拟凭证从匿名档换成付费档。否则会
            # 并存两条，调度先选匿名行 → 撞 429 → 冷却 → 才轮到 Key 行，
            # 每次换档都白丢一次请求。
            target_id = _zen_slot_target(credentials)
            if target_id is not None:
                # 与账号登录同口径：「读 → 合并 → revive」整段持凭证级编辑锁，
                # 否则预刷新/账号切换的整份覆写会与本次合互相覆盖。
                async with credentials.edit_lock(target_id):
                    merged = credentials.merge_login_credential(
                        target_id, credential_data, nickname)
                    if merged:
                        credential_id = target_id
                        # 换认证方式后旧的 429/额度判定不再适用（新 Key 是另一份
                        # 配额）：不清掉会出现「刚导入 Key 却还在冷却」，被当成没生效。
                        credentials.revive(credential_id, force=True)
        if not credential_id:
            credential_id = credentials.add(provider=provider_id,
                                            credential_data=credential_data,
                                            nickname=nickname,
                                            added_by=principal.username, tags=tags)
        logger.info("管理员 %s %s凭证 %s（上游 %s）", principal.username,
                    "更新" if merged else "新增", credential_id, provider_id)
        risk = tos_for(provider_id)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_IMPORT,
                              target=credential_id,
                              detail=f"上游 {provider_id}；合规={risk.level}（{risk.reason}）")
        if risk.level != "green":
            # 灰区不是每次都能被管理员看到（列表页「添加」可能走批量脚本），
            # 日志留一条，事后能回答「这号当时知不知道是灰区」
            logger.warning("导入 %s 凭证 %s：ToS 评级 %s —— %s",
                           provider_id, credential_id, risk.level, risk.reason)
        if provider_id == "raccoon" and not merged:
            services.pending_raccoon_onboard.add(credential_id)
        schedule_probe(credential_id)
        # 灵犀：同一浏览器登录新账号会顶掉旧会话。新号导入后顺手复探其它
        # 灵犀凭证——只有探测确认 401 才硬禁用，不用「新登录＝旧号必死」
        # 的猜测误伤同时有效的多账号（例如各自独立浏览器配置导出的 Cookie）。
        if provider_id == "lingxi":
            for candidate in credentials.candidates(providers=["lingxi"]):
                if (candidate.credential_id != credential_id
                        and candidate.enabled and not candidate.disabled):
                    schedule_probe(candidate.credential_id)
        return {"id": credential_id, "tos": risk.as_dict(), "merged": merged}

    @router.post("/api/credentials")
    async def import_credential(payload: dict,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        require_operator(principal)
        provider_id, credential_data, tags = prepare_import(payload)
        return await register_import(provider_id, credential_data, tags,
                                     str(payload.get("nickname") or ""), principal)

    @router.post("/api/credentials/batch-import")
    async def batch_import_credentials(payload: dict,
                                       _csrf: None = Depends(csrf_protected),
                                       principal=Depends(principal_from_request)):
        """批量导入：逐条校验，坏条目只进 failed、不连累其他条目。

        同渠道的稳定账号身份或规范化凭证内容相同，就跳过且不覆盖旧凭证。
        返回带下标的 created/skipped/failed，前端据此保留失败行供重试。
        """
        require_operator(principal)
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            raise InvalidRequest("items must be a non-empty array")
        if len(items) > BATCH_IMPORT_MAX_ITEMS:
            raise InvalidRequest(f"一次最多导入 {BATCH_IMPORT_MAX_ITEMS} 条")
        update_existing = payload.get("update_existing", False)
        if not isinstance(update_existing, bool):
            raise InvalidRequest("update_existing must be a boolean")
        created: list[dict] = []
        skipped: list[dict] = []
        failed: list[dict] = []
        seen: set[str] = set()
        seen_identities: set[tuple[str, str]] = set()
        new_miora_name = _miora_batch_nickname_factory()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                failed.append({"index": index, "reason": "entry must be an object"})
                continue
            try:
                provider_id, credential_data, tags = prepare_import(item)
            except InvalidRequest as error:
                failed.append({"index": index, "reason": str(error)})
                continue
            payload_text = json.dumps(credential_data, sort_keys=True, ensure_ascii=False)
            fingerprint = provider_id + ":" + hashlib.sha256(payload_text.encode()).hexdigest()
            nickname = str(item.get("nickname") or "")
            if provider_id == "miora":
                nickname = nickname.strip()
            identities = login_identities_for(provider_id, credential_data)
            aliases = {(provider_id, value) for value in identities}
            in_batch = fingerprint in seen or bool(aliases & seen_identities)
            seen.add(fingerprint)
            seen_identities.update(aliases)
            existing = (not in_batch and provider_id not in MANUAL_MERGE_PROVIDERS
                        and identities and credentials.find_login_credential(
                            provider_id,
                            lambda data, pid=provider_id: login_identities_for(pid, data),
                            identities))
            if (in_batch or existing
                    or credentials.has_same_credential(provider_id, credential_data)):
                skipped.append({"index": index, "reason": "duplicate",
                                "duplicate_type": "batch" if in_batch else "existing"})
                continue
            try:
                can_update_existing = (
                    update_existing
                    and provider_id in MANUAL_MERGE_PROVIDERS
                    and bool(identities)
                )
                row = await register_import(provider_id, credential_data, tags,
                    nickname, principal, skip_existing=not can_update_existing,
                    new_nickname=new_miora_name if provider_id == "miora" else None)
            except DuplicateCredential:
                skipped.append({"index": index, "reason": "duplicate",
                                "duplicate_type": "existing"})
                continue
            created.append({"index": index, **row})
        logger.info("管理员 %s 批量导入：成功 %d，跳过 %d，失败 %d",
                    principal.username, len(created), len(skipped), len(failed))
        return {"created": created, "skipped": skipped, "failed": failed}

    @router.post("/api/credentials/{credential_id}/toggle")
    async def toggle_credential(credential_id: str, payload: dict,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        require_operator(principal)
        # 类型必须严格是布尔：`bool("false") is True`，收到字符串会把「停用」
        # 静默执行成「启用」（写操作语义反转），管理员看不到任何报错。
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise InvalidRequest("enabled must be a boolean")
        if not credentials.set_enabled(credential_id, enabled):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 开关凭证 %s -> %s", principal.username, credential_id,
                    enabled)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_TOGGLE,
                              target=credential_id,
                              detail=f"enabled={enabled}")
        return {"ok": True}

    @router.post("/api/credentials/{credential_id}/revive")
    async def revive_credential(credential_id: str, payload: dict | None = None,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        """解除硬禁用，让重新登录后的凭证回到池子。

        `force=True`（可选请求体字段）才连带清除**上游点名恢复时刻**的冷却
        （限流 / 余额 / 权益 / 风控）：默认保留，否则刚解除禁用就会立刻再撞一次
        上游同一个 429。默认清除只影响本地冷却（见 `repo.revive`）。
        """
        require_operator(principal)
        force = bool((payload or {}).get("force"))
        if not credentials.revive(credential_id, force=force):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 恢复了凭证 %s（force=%s）",
                    principal.username, credential_id, force)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_REVIVE,
                              target=credential_id)
        return {"ok": True}

    @router.put("/api/credentials/{credential_id}/limits")
    async def set_credential_limits(credential_id: str, payload: dict,
                                    _csrf: None = Depends(csrf_protected),
                                    principal=Depends(principal_from_request)):
        """设置/清除一条凭证的限额护栏 + 账号级模型白名单（整体替换）。

        四个护栏全关时（提交空配置 / 全 0）删除配置行，凭证回到「不受限」；
        `allowed_models` 同一整表替换语义（与 `api_keys.allowed_models` 同一
        fnmatch glob 语法，`''` = 不限制）。**该字段缺省时不动它**——只看限额
        的老调用方不该把别人设的白名单静默清掉；要清必须显式传空串。

        **乐观并发**（P2-19）：请求可带 `expected_updated_at`（列表接口每行的
        `updated_at`）。与库里不一致 = 别人先保存了，回 409 + 当前快照
        （`current`），前端提示「已被他人修改」并刷新。不带该字段 = 保持
        「最后写入者赢」的旧行为——这是给既有脚本/调用方的**兼容口子**，
        管理台前端必须带，否则冲突检测形同虚设。

        写入后 `limit_guard.invalidate()` 让新值立即参与选号，不等快照 TTL。
        """
        require_operator(principal)
        if credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        expected = _expected_version(payload)
        # `allowed_models` 缺省 = 不动这一列（只看限额的老调用方不该清掉白名单）；
        # 显式传（含空串 = 清空）才写。
        allowed_models: str | None = None
        if "allowed_models" in payload:
            model_policy = payload.get("allowed_models")
            if model_policy is not None and not isinstance(model_policy, str):
                raise InvalidRequest("allowed_models must be text or null")
            try:
                allowed_models = normalize_allowed_models(model_policy)
            except ValueError as error:
                raise InvalidRequest(str(error)) from error
        limits = {
            "keep_credits": _optional_limit(payload, "keep_credits"),
            "daily_tokens": _optional_limit(payload, "daily_tokens", integer=True),
            "daily_credits": _optional_limit(payload, "daily_credits"),
            "per_model_tokens": _per_model_limits(payload),
        }
        # 先做版本比对写入（模型白名单与凭证行同一条 UPDATE，天然原子）；
        # 冲突时一行都不改，直接把当前快照回给客户端。
        # 两个仓储共用数据库事务，后续限额写入失败也不能留下半次白名单/版本编辑。
        with services.limits.transaction():
            version = credentials.apply_credential_edit(
                credential_id, allowed_models=allowed_models,
                expected_updated_at=expected)
            if version is None:
                record = services.limits.get(credential_id)
                current = credentials.edit_snapshot(credential_id)
                content = error_payload(
                    "凭证已被他人修改，请刷新后重试", "credential_conflict", 409)
                content["current"] = {
                    "id": credential_id,
                    "updated_at": current.get("updated_at", 0),
                    "allowed_models": current.get("allowed_models", ""),
                    "limits": record.as_dict() if record is not None else None,
                }
                return JSONResponse(status_code=409, content=content)
            services.limits.set(credential_id, updated_by=principal.username, **limits)
        services.limit_guard.invalidate()
        detail = _limits_detail(limits)
        if allowed_models is not None:
            detail = (f"{detail}；模型白名单 {allowed_models}" if allowed_models
                      else f"{detail}；清除模型白名单")
        logger.info("管理员 %s 设置凭证 %s 限额: %s", principal.username, credential_id,
                    detail)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_LIMITS,
                              target=credential_id, detail=detail)
        record = services.limits.get(credential_id)
        snapshot = credentials.edit_snapshot(credential_id)
        return {"limits": record.as_dict() if record is not None else None,
                "allowed_models": snapshot.get("allowed_models", ""),
                "updated_at": version}

    @router.put("/api/credentials/{credential_id}/weight")
    async def set_credential_weight(credential_id: str, payload: dict,
                                    _csrf: None = Depends(csrf_protected),
                                    principal=Depends(principal_from_request)):
        """设置调度权重（`null` = 恢复默认）。

        只影响选号顺序，不改变可调度性：同一健康分档内权重高者优先，档外
        次序不变（exhausted / unknown 仍垫底）。改完立即生效——选号每轮都从
        库里读候选，没有需要失效的缓存。
        """
        require_operator(principal)
        weight = payload.get("weight")
        if weight is not None:
            if isinstance(weight, bool) or not isinstance(weight, int):
                raise InvalidRequest("weight must be an integer or null")
            if not WEIGHT_MIN <= weight <= WEIGHT_MAX:
                raise InvalidRequest(
                    f"weight must be within [{WEIGHT_MIN}, {WEIGHT_MAX}]")
        if not credentials.set_routing_weight(credential_id, weight):
            raise InvalidRequest("credential not found")
        label = "（默认）" if weight is None else str(weight)
        logger.info("管理员 %s 设置凭证 %s 调度权重: %s",
                    principal.username, credential_id, label)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_WEIGHT,
                              target=credential_id, detail=label)
        return {"routing_weight": weight}

    @router.put("/api/credentials/{credential_id}/nickname")
    async def set_credential_nickname(credential_id: str, payload: dict,
                                      _csrf: None = Depends(csrf_protected),
                                      principal=Depends(principal_from_request)):
        """设置凭证的本地展示昵称（空串 = 清除）；不触发上游请求。"""
        require_operator(principal)
        nickname = payload.get("nickname")
        if not isinstance(nickname, str):
            raise InvalidRequest("昵称必须是字符串")
        nickname = nickname.strip()
        if len(nickname) > CREDENTIAL_NICKNAME_MAX_LENGTH:
            raise InvalidRequest(f"昵称最长 {CREDENTIAL_NICKNAME_MAX_LENGTH} 个字符")
        if _INVALID_NICKNAME_CHAR.search(nickname):
            raise InvalidRequest("昵称不能包含换行或控制字符")
        if not credentials.set_nickname(credential_id, nickname):
            raise InvalidRequest("credential not found")
        # 昵称可能带手机号/邮箱；审计留操作与目标，不重复储存昵称正文。
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_NICKNAME,
                              target=credential_id, detail="已更新" if nickname else "（清空）")
        return {"nickname": nickname}

    @router.put("/api/credentials/{credential_id}/tags")
    async def set_credential_tags(credential_id: str, payload: dict,
                                  _csrf: None = Depends(csrf_protected),
                                  principal=Depends(principal_from_request)):
        """整体替换一条凭证的标签（空列表 = 清空）。

        标签只影响列表展示与筛选，不参与调度/鉴权，因此不触发任何缓存失效
        （与限额护栏不同：那个要 `limit_guard.invalidate()`）。
        """
        require_operator(principal)
        try:
            tags = parse_tags(payload.get("tags"))
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
        if not credentials.set_tags(credential_id, tags):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 设置凭证 %s 标签: %s", principal.username, credential_id,
                    ",".join(tags) or "（清空）")
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_TAGS,
                              target=credential_id, detail=",".join(tags) or "（清空）")
        return {"tags": tags}

    @router.put("/api/credentials/{credential_id}/web-cookie")
    async def set_web_cookie(credential_id: str, payload: dict,
                             _csrf: None = Depends(csrf_protected),
                             principal=Depends(principal_from_request)):
        """写入/清除网页 Cookie（逐包/逐笔到期数据源）。

        Qoder：device token 打不通网页额度接口；CodeArts：AK/SK 签名打不通
        控制台 portal。只有网页登录会话能拿到「哪笔积分什么时候过期」。
        Cookie 属于凭证数据（加密落库），不进返回体、不进审计 detail。空串 =
        清除，额度探测回退到汇总接口口径。
        """
        require_operator(principal)
        cookie = payload.get("cookie")
        if not isinstance(cookie, str):
            raise InvalidRequest("cookie must be a string")
        cookie = cookie.strip()
        if len(cookie) > WEB_COOKIE_MAX_LENGTH:
            raise InvalidRequest(
                f"cookie too long (max {WEB_COOKIE_MAX_LENGTH} characters)")
        # 与 RefreshTask / 签到自动登录的「读 → await → 整份覆写」互斥：
        # `save_credential_data` 是整份覆盖，不加锁时后写者会用旧快照把
        # 刚轮换的 token（或刚设置的 cookie）回滚掉；一次性 refresh_token
        # 场景下还会让凭证直接失效。锁内重读 data，别用锁外那份。
        async with credentials.edit_lock(credential_id):
            provider, data = provider_for(
                credential_id, "set_web_cookie",
                error="credential does not support web cookie")
            credentials.save_credential_data(
                credential_id, provider.set_web_cookie(data, cookie))
            # 新 Cookie 的有效性以下一轮探测为准：先清掉旧状态，避免「刚粘贴仍显示
            # 已失效」；清除 Cookie 时同样回到无状态。
            credentials.set_web_cookie_state(credential_id, None)
        logger.info("管理员 %s 设置凭证 %s 网页 Cookie: %s",
                    principal.username, credential_id,
                    "已设置" if cookie else "已清除")
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_WEB_COOKIE,
                              target=credential_id,
                              detail="已设置" if cookie else "已清除")
        schedule_probe(credential_id)
        return {"ok": True}

    @router.put("/api/credentials/{credential_id}/login-secret")
    async def set_login_secret(credential_id: str, payload: dict,
                               _csrf: None = Depends(csrf_protected),
                               principal=Depends(principal_from_request)):
        """写入/清除按需登录用的手机号与密码（小浣熊）。

        为什么需要入口：上游只在「当天第一次网页登录」时补发每日积分，而
        `refresh` 换不出新会话，所以服务要能自己登录一次（见
        `tasks/checkin.py` 的按需登录）。那种登录需要账号密码，光靠重新导入
        整条 token 才能带上它太笨重——这里让运营就地填写。

        账号密码属于凭证数据（加密落库），**绝不回显**、不进审计 detail；
        两个都留空 = 清除（按需登录随之停用，签到回落到「需人工重登」提示）。
        """
        require_operator(principal)
        phone = payload.get("phone")
        password = payload.get("password")
        if not isinstance(phone, str) or not isinstance(password, str):
            raise InvalidRequest("phone and password must be strings")
        phone = phone.strip()
        # 密码不 strip：尾部空格可能是密码的一部分（用户自己决定）
        if not phone and not password:
            cleared = True
        elif not phone or not password:
            raise InvalidRequest(
                "phone and password must be set together (or both empty to clear)")
        else:
            cleared = False
        if len(phone) > LOGIN_PHONE_MAX_LENGTH:
            raise InvalidRequest(
                f"phone too long (max {LOGIN_PHONE_MAX_LENGTH} characters)")
        if len(password) > LOGIN_PASSWORD_MAX_LENGTH:
            raise InvalidRequest(
                f"password too long (max {LOGIN_PASSWORD_MAX_LENGTH} characters)")
        # 同 set_web_cookie：整份覆写必须与刷新任务互斥，锁内重读 data。
        async with credentials.edit_lock(credential_id):
            provider, data = provider_for(
                credential_id, "set_login_secret",
                error="credential does not support login secret")
            # 走 `save_credential_data`：它同一事务里刷新 `login_secret` 派生标记
            # （清除时 phone/password 为空 → 标记回 NULL），不必单独维护一份状态。
            credentials.save_credential_data(
                credential_id, provider.set_login_secret(data, phone, password))
        logger.info("管理员 %s 设置凭证 %s 账号密码: %s",
                    principal.username, credential_id,
                    "已清除" if cleared else "已保存")
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_LOGIN_SECRET,
                              target=credential_id,
                              detail="已清除" if cleared else "已保存")
        return {"ok": True, "login_secret": 0 if cleared else 1}

    @router.post("/api/credentials/pin")
    async def pin_credential(payload: dict,
                             _csrf: None = Depends(csrf_protected),
                             principal=Depends(principal_from_request)):
        require_operator(principal)
        pin = payload.get("credential_id")
        # 类型收口：非字符串直接 400。放任 dict/list 进 set_pinned 会走到
        # sqlite3 的参数绑定 → ProgrammingError → 500（客户端输入不该是 5xx）。
        # None = 取消指定（合法），其余必须是字符串。
        if pin is not None and not isinstance(pin, str):
            raise InvalidRequest("credential_id must be a string or null")
        # 存在性校验：不存在的 id 会被 set_pinned 的「先清全部 pin」顺带解除
        # 其它凭证的指定，而端点仍回 200——管理员以为已指定，实则把指定清空了。
        if not credentials.set_pinned(pin):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 固定凭证 %s", principal.username, pin)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_PIN,
                              target=pin,
                              detail=f"pinned={pin!r}")
        return {"ok": True}

    @router.delete("/api/credentials/{credential_id}")
    async def delete_credential(credential_id: str,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        require_operator(principal)
        if not credentials.delete(credential_id):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 删除凭证 %s", principal.username, credential_id)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_DELETE,
                              target=credential_id)
        return {"ok": True}

    @router.post("/api/credentials/{credential_id}/probe")
    async def probe_credential(credential_id: str,
                               _csrf: None = Depends(csrf_protected),
                               principal=Depends(principal_from_request)):
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "quota_probe"):
            provider, data = provider_for(credential_id)
            return await probe_credential_once(credentials, provider, data, credential_id)

    @router.post("/api/credentials/{credential_id}/refresh")
    async def refresh_credential(credential_id: str, request: Request,
                                 _csrf: None = Depends(csrf_protected),
                                 principal=Depends(principal_from_request)):
        require_operator(principal)
        await request.app.state.task_runner.refresh_credential_now(credential_id)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_IMPORT,
                              target=credential_id, detail="来源 手动续签")
        schedule_probe(credential_id)
        return {"ok": True}

    @router.put("/api/credentials/{credential_id}/credential")
    async def replace_credential_data(credential_id: str, payload: dict,
                                      _csrf: None = Depends(csrf_protected),
                                      principal=Depends(principal_from_request)):
        require_operator(principal)
        provider_id = credentials.provider_of(credential_id) or ""
        provider = registry.get(provider_id)
        if provider is None:
            raise InvalidRequest("当前账号已不存在或渠道不可用。")
        if payload.get("provider") != provider_id:
            raise InvalidRequest("新凭证与当前渠道不匹配。")
        raw = payload.get("credential")
        if not isinstance(raw, dict) or not raw:
            raise InvalidRequest("请提供新凭证。")
        data = provider.import_credential(raw)
        if not data:
            raise InvalidRequest("此渠道需要有效的新凭证，匿名免费层无需提取。")
        await replace_credential(services, credential_id, provider_id, data)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_IMPORT,
                              target=credential_id, detail=f"上游 {provider_id}；来源 手动替换")
        schedule_probe(credential_id)
        return {"ok": True}

    @router.put("/api/credentials/{credential_id}/checkin-settings")
    async def set_checkin_settings(credential_id: str, payload: dict,
                                   _csrf: None = Depends(csrf_protected),
                                   principal=Depends(principal_from_request)):
        require_operator(principal)
        paused = payload.get("paused")
        if not isinstance(paused, bool):
            raise InvalidRequest("paused must be a boolean")
        provider_id = credentials.provider_of(credential_id)
        if provider_id is not None and getattr(registry.get(provider_id), "checkin", None) is None:
            raise InvalidRequest("credential does not support checkin")
        if not credentials.set_checkin_paused(credential_id, paused):
            raise InvalidRequest("credential not found")
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_CHECKIN_SETTINGS,
                              target=credential_id, detail="停止签到" if paused else "恢复签到")
        return {"checkin_paused": paused}

    @router.post("/api/credentials/{credential_id}/checkin")
    async def checkin_credential(credential_id: str,
                                 _csrf: None = Depends(csrf_protected),
                                 principal=Depends(principal_from_request)):
        require_operator(principal)
        require_checkin_enabled(credential_id)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "checkin"):
            require_checkin_enabled(credential_id)
            provider, data = provider_for(credential_id, "checkin")
            return await checkin_credential_once(credentials, provider, data,
                                                 credential_id, schedule_probe,
                                                 services.checkin_events)

    @router.post("/api/credentials/batch")
    async def batch_credentials(payload: dict, request: Request,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        """批量运维：对多条凭证执行同一动作，返回逐条结果。

        与「前端循环调单条端点」的区别不只是省往返：单条端点任一条失败就
        中断整轮，批量端点**逐条隔离**——一条凭证失效（不存在 / 渠道不支持 /
        上游报错）不影响其余条，前端能一次性看到「成功 N / 失败 M」与失败原因。

        `toggle` 的 `enabled` 由请求体显式给出，不做「各自取反」：混选「已启用
        + 已暂停」时取反会让一半号走向相反方向，而操作员的意图只有一个。
        """
        require_operator(principal)
        action = str(payload.get("action") or "")
        if action not in BATCH_ACTIONS:
            raise InvalidRequest(f"unknown batch action {action!r}")
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise InvalidRequest("ids must be a non-empty list")
        # 去重保序：前端「先单选再全选」会带重复项，重复探测同一凭证纯属浪费
        ids: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            credential_id = str(item).strip()
            if credential_id and credential_id not in seen:
                seen.add(credential_id)
                ids.append(credential_id)
        if not ids:
            raise InvalidRequest("ids must be a non-empty list")
        if len(ids) > BATCH_MAX_IDS:
            raise InvalidRequest(f"too many credentials (max {BATCH_MAX_IDS})")
        evidence = payload.get("zero_tokens")
        if action == "delete_zero" and (payload.get("confirmed") is not True
                                        or not isinstance(evidence, dict)):
            raise InvalidRequest("delete_zero requires explicit confirmation and zero_tokens")
        enabled = bool(payload.get("enabled", True))
        # force 只对 revive 有效：清掉「上游点名恢复时刻」的冷却（见 repo.revive）
        force_revive = bool(payload.get("force"))

        # Deadline leaves time to return every skipped row before the browser's batch timeout.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ZERO_RECHECK_BUDGET_SECONDS
        admission_deadline = loop.time() + BATCH_ADMISSION_BUDGET_SECONDS
        disconnected = False
        admission_waiters: set[CancelScope] = set()

        def admission_stop_reason() -> str | None:
            if disconnected:
                return "客户端已断开，未执行"
            if loop.time() >= admission_deadline:
                return "本批维护等待超时，未执行"
            return None

        async def watch_disconnect() -> None:
            nonlocal disconnected
            # FastAPI already consumed the JSON body; the next ASGI message is disconnect.
            await request.receive()
            disconnected = True
            for waiter in admission_waiters:
                waiter.cancel()

        async def recheck_zero(cid: str) -> str | None:
            snapshot = credentials.zero_snapshot(cid)
            if snapshot is None:
                return "凭证不存在"
            if snapshot["provider"] not in ZERO_PROBE_PROVIDERS:
                return "该渠道没有支持的额度接口"
            if (not snapshot["quota_zero_token"] or snapshot["disabled"]
                    or snapshot["quota_remaining"] != 0 or snapshot["health"] is None
                    or snapshot["quota_zero_token"] != evidence.get(cid)):
                return "没有已确认的零余额记录，或记录已变化"
            if loop.time() >= deadline:
                return "本批复查时间已到，未执行"
            try:
                async with asyncio.timeout_at(deadline), services.maintenance.slot(
                        snapshot["provider"], cid, "quota_probe"):
                    lock = credentials.edit_lock(cid)
                    if lock.locked():
                        return "账号正在更新"
                    async with lock:
                        provider, data = provider_for(cid)
                        try:
                            with credential_scope(cid):
                                quota = await provider.probe_quota(data)
                        except Exception:  # noqa: BLE001 - 认证失败不授权删除
                            quota = None
                        return credentials.finish_zero_recheck(snapshot, quota)
            except TimeoutError:
                return "本批复查时间已到，未执行"

        async def run_one(credential_id: str) -> dict:
            try:
                if action in ("delete", "delete_zero", "delete_disabled"):
                    if action == "delete_zero":
                        reason = await recheck_zero(credential_id)
                        if reason:
                            return {"id": credential_id, "ok": False, "skipped": True,
                                    "error": reason}
                    elif action == "delete_disabled":
                        reason = credentials.delete_disabled(credential_id)
                        if reason:
                            return {"id": credential_id, "ok": False, "skipped": True,
                                    "error": reason}
                    elif not credentials.delete(credential_id):
                        return {"id": credential_id, "ok": False, "error": "credential not found"}
                    detail = {
                        "delete_zero": "复查零余额删除",
                        "delete_disabled": "批量删除禁用账号",
                    }.get(action, "批量删除")
                    try:
                        services.audit.record(actor=principal.username,
                                              action=ACTION_CREDENTIAL_DELETE,
                                              target=credential_id, detail=detail)
                    except Exception as error:  # noqa: BLE001 - 删除已生效，留痕失败不改结果
                        logger.warning("批量删除凭证 %s 审计写入失败: %s", credential_id, error)
                    return {"id": credential_id, "ok": True}
                if action == "toggle":
                    if not credentials.set_enabled(credential_id, enabled):
                        return {"id": credential_id, "ok": False, "error": "credential not found"}
                    return {"id": credential_id, "ok": True}
                if action == "revive":
                    if not credentials.revive(credential_id, force=force_revive):
                        return {"id": credential_id, "ok": False, "error": "credential not found"}
                    return {"id": credential_id, "ok": True}
                if action == "checkin":
                    require_checkin_enabled(credential_id)
                kind = "quota_probe" if action == "probe" else "checkin"
                async with AsyncExitStack() as slot:
                    if not (reason := admission_stop_reason()):
                        # Cancel only queue admission, not upstream work. Keep the slot
                        # until the operation and its result recording have finished.
                        with CancelScope(deadline=admission_deadline) as waiter:
                            admission_waiters.add(waiter)
                            try:
                                await slot.enter_async_context(services.maintenance.slot(
                                    credentials.provider_of(credential_id) or "",
                                    credential_id, kind))
                            finally:
                                admission_waiters.remove(waiter)
                        # A slot can become ready in the same turn as the stop signal.
                        reason = admission_stop_reason()
                    if reason:
                        return {"id": credential_id, "ok": False, "error": reason}
                    if action == "probe":
                        provider, data = provider_for(credential_id)
                        detail = await probe_credential_once(
                            credentials, provider, data, credential_id)
                        return {"id": credential_id, "ok": bool(detail["probed"]),
                                "detail": detail}
                    require_checkin_enabled(credential_id)
                    provider, data = provider_for(credential_id, "checkin")
                    detail = await checkin_credential_once(
                        credentials, provider, data, credential_id, schedule_probe,
                        services.checkin_events)
                    return {"id": credential_id, "ok": bool(detail["ok"]), "detail": detail}
            except _CheckinPaused as error:
                return {"id": credential_id, "ok": False, "skipped": True, "error": str(error)}
            except (InvalidRequest, MaintenanceBusy) as error:
                # 凭证不存在 / 渠道不支持该能力：可预期的逐条失败，原因直接可读
                return {"id": credential_id, "ok": False, "error": str(error)}
            except Exception as error:  # noqa: BLE001 - 单条失败不拖垮整批
                # 上游异常文本可能含凭证片段，只记服务端日志，对外回受控原因
                logger.info("批量 %s 失败 %s: %s", action, credential_id, str(error)[:200])
                return {"id": credential_id, "ok": False, "error": "action_failed"}

        async def run_waves(*, stop_on_disconnect_or_deadline: bool) -> list[dict]:
            # Only a bounded wave per HTTP batch can wait on the shared queue.
            rows = []
            for offset in range(0, len(ids), BATCH_CONCURRENCY):
                if stop_on_disconnect_or_deadline and (reason := admission_stop_reason()):
                    rows.extend({"id": cid, "ok": False, "error": reason}
                                for cid in ids[offset:])
                    break
                wave = ids[offset:offset + BATCH_CONCURRENCY]
                rows.extend(await asyncio.gather(*(run_one(cid) for cid in wave)))
            return rows

        if action == "delete_zero":
            results = [await run_one(cid) for cid in ids]
        elif action in ("probe", "checkin"):
            async with create_task_group() as group:
                group.start_soon(watch_disconnect)
                results = await run_waves(stop_on_disconnect_or_deadline=True)
                group.cancel_scope.cancel()
        else:
            results = await run_waves(stop_on_disconnect_or_deadline=False)
        succeeded = sum(1 for result in results if result["ok"])
        # 状态修改审计记一条汇总；删除另记逐条目标。批量暂停是一次操作、一个意图，
        # 50 行审计会把流水刷成噪声，反而更难定位「谁在什么时候批量做了什么」。
        # toggle 带上方向：暂停与取消暂停是同一动作名，不写方向就看不出意图。
        direction = f"（{'启用' if enabled else '暂停'}）" if action == "toggle" else ""
        audit_action = BATCH_AUDIT_ACTIONS.get(action)
        if audit_action is not None:
            # 审计落库失败**不得**吞掉逐条结果：`results` 是操作员唯一的反馈
            # （成功 N / 失败 M 与失败原因），而写审计只是留痕。二者是两件事，
            # 且此时逐条变更已经提交生效，返回 500 会让操作员以为整批没跑。
            try:
                services.audit.record(
                    actor=principal.username, action=audit_action, target=None,
                    detail=f"批量 {action}{direction}：{succeeded}/{len(results)} 成功")
            except Exception as error:  # noqa: BLE001 - 留痕失败不该毁掉操作结果
                logger.warning("批量 %s 审计写入失败: %s", action, error)
        logger.info("管理员 %s 批量 %s %d 个凭证（成功 %d）", principal.username, action,
                    len(results), succeeded)
        skipped = sum(bool(row.get("skipped")) for row in results)
        return {"action": action, "total": len(results), "succeeded": succeeded,
                "failed": len(results) - succeeded - skipped, "results": results,
                **({"skipped": skipped} if action in ("delete_zero", "delete_disabled")
                   or skipped else {})}

    @router.get("/api/credentials/{credential_id}/checkin")
    async def checkin_status(credential_id: str,
                             principal=Depends(principal_from_request)):
        """只读查询签到状态（连续天数 / 今日是否已签）；不产生任何写入。"""
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "checkin_status"):
            provider, data = provider_for(
                credential_id, "checkin_status",
                error="credential does not support checkin status")
            return {"status": await provider.checkin_status(data)}

    @router.get("/api/credentials/{credential_id}/checkin-events")
    async def checkin_events_history(credential_id: str, limit: int = 20,
                                     principal=Depends(principal_from_request)):
        """签到审计日志：最近几次签到的时间/结果/领取积分/上游业务码（倒序）。

        与 `GET .../checkin`（实时查上游活动状态）不同：这里读的是**本地落库的
        历史**，回答「这个号上次签到是什么时候、领了多少、上游回了什么」，
        不触发任何上游请求，故对已失效凭证也能查到过去记录。
        """
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        return {"events": services.checkin_events.recent(credential_id, limit=limit)}

    @router.get("/api/credentials/{credential_id}/timeline")
    async def credential_timeline(credential_id: str, since: int | None = None,
                                  until: int | None = None, limit: int = 50,
                                  offset: int = 0,
                                  principal=Depends(principal_from_request)):
        """凭证可用性时间线：冷却开始/结束、硬禁用、人工恢复、启停（倒序）。

        `since` / `until` 是 epoch 秒**闭区间**（None = 不限），用于只看
        「昨天 14:00 前后」那一段；`limit` 收敛到 [1, 200]、`offset` 供翻页。
        `has_more` 为真表示还有更早的行（下一屏用 `offset + limit` 取）。

        读的是本地落库的历史，**不触发任何上游请求**：已禁用/失效的凭证也能
        查到它当初为什么不可用（回复体只有脱敏枚举与可读短句，不含凭证明文）。
        """
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        effective = max(1, min(200, limit))
        events = services.credential_events.recent(
            credential_id, since=since, until=until, limit=effective,
            offset=max(0, offset))
        return {"events": events, "limit": effective,
                "has_more": len(events) == effective}

    @router.post("/api/credentials/export")
    async def export_credentials(payload: dict,
                                 _csrf: None = Depends(csrf_protected),
                                 principal=Depends(principal_from_request)):
        """仅导出所选账号；完整文件生成成功才发送，失败不返回部分凭证。"""
        require_operator(principal)
        ids = validate_export_ids(payload)
        content = await asyncio.to_thread(export_selected, ids, principal.username)
        return Response(content, media_type="application/json", headers={
            "Content-Disposition": 'attachment; filename="coding2api-credentials.json"',
            "Cache-Control": "no-store",
        })

    @router.get("/api/credentials/{credential_id}/export")
    async def export_credential(credential_id: str,
                                principal=Depends(principal_from_request)):
        """单条凭证导出（JSON）：与「批量导入」的条目同形，可原样再导入。

        导出**明文凭证**，因此只对 admin/operator 开放，并落一条
        `credential.export` 审计（谁把哪个号的令牌带出了系统）。响应带
        `Content-Disposition` 便于浏览器直接存文件，`no-store` 防中间层缓存。
        """
        require_operator(principal)
        entry = services.credentials.export_entry(credential_id)
        if entry is None:
            raise InvalidRequest("credential not found")
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_EXPORT,
                              target=credential_id,
                              detail=f"上游 {entry['provider']}")
        logger.info("管理员 %s 导出凭证 %s（上游 %s）", principal.username,
                    credential_id, entry["provider"])
        return JSONResponse(entry, headers={
            "Content-Disposition":
                f'attachment; filename="coding2api-credential-{credential_id}.json"',
            "Cache-Control": "no-store",
        })

    @router.get("/api/credentials/{credential_id}/growth")
    async def growth_history(credential_id: str, limit: int = 20,
                             principal=Depends(principal_from_request)):
        """成长中心历史：最近几轮的一行汇报（仅 CodeBuddy 有该活动）。"""
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        return {"events": services.growth_events.recent(credential_id, limit=limit)}

    @router.get("/api/credentials/{credential_id}/credit-events")
    async def credit_events(credential_id: str, limit: int = 20, sort: str | None = None,
                            order: str | None = None, ledger: str = "pool",
                            principal=Depends(principal_from_request)):
        """变动流水：两次额度探测之间的净变化（倒序）。

        `ledger` 选账本：`pool`（默认）＝套餐/每日池余额，`credits`＝CodeArts 积分。
        两本账量级与语义都不同，必须分开读，混在一起会被当成同一本账的连续
        读数。未知取值由仓储回落 `pool`（与老库默认列值一致）。

        刻意不返回「来源」枚举：上游不打日志，diff 看到的只是区间净变化，
        写「签到 +5」就是把猜测当事实。source 只表达归因已知度
        （observed=常规区间 / sync=首次建立基线）。
        """
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        return {"events": services.credit_events.recent(
            credential_id, limit=limit, sort=sort, order=order, ledger=ledger)}

    @router.post("/api/credentials/{credential_id}/growth")
    async def run_growth(credential_id: str,
                         _csrf: None = Depends(csrf_protected),
                         principal=Depends(principal_from_request)):
        """手动跑一轮成长中心：与定时任务同一条路径，结果同样落库。

        不可逆动作（抽奖/兑换/开盲盒/补登卡）遵循与定时任务相同的配置开关：
        手动入口不另设开关，否则「保守部署」只挡得住定时任务。
        """
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "growth"):
            provider, data = provider_for(
                credential_id, "growth",
                error="credential does not support growth center")
            growth = provider.growth
            result = await growth(
                data, allow_irreversible=services.settings.growth_irreversible_actions)
            credentials.save_growth_result(credential_id, result.report)
            services.growth_events.record(credential_id=credential_id, result=result,
                                          trigger="manual")
            logger.info("管理员 %s 手动执行成长中心 %s（ok=%s）", principal.username,
                        credential_id, result.ok)
            return {"ok": result.ok, "report": result.report, "credit": result.credit,
                    "energy": result.energy, "streak_days": result.streak_days,
                    "session_dead": result.session_dead,
                    "steps": [{"name": step.name, "status": step.status, "detail": step.detail,
                               "credit": step.credit} for step in result.steps]}

    @router.post("/api/credentials/{credential_id}/activity")
    async def run_activity(credential_id: str,
                           _csrf: None = Depends(csrf_protected),
                           principal=Depends(principal_from_request)):
        """手动补发一条活跃上报：与定时任务同一条路径。

        独立于 activity_report_enabled 开关：定时任务默认关闭不影响管理员在
        管理台手动补报一次（用途就是部署后验证闭环）。结果记一行 growth_events。
        """
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "activity"):
            provider, data = provider_for(
                credential_id, "activity",
                error="credential does not support activity report")
            activity = provider.activity
            result = await activity(data)
            if result.ok:
                detail = result.message or "已上报一条对话事件"
                services.growth_events.record(
                    credential_id=credential_id, trigger="manual",
                    result=GrowthResult(
                        report=f"活跃上报：{detail}",
                        steps=[GrowthStep("活跃上报", StepStatus.DONE, detail)]))
            logger.info("管理员 %s 手动活跃上报 %s（ok=%s）", principal.username,
                        credential_id, result.ok)
            return {"ok": result.ok, "message": result.message}

    @router.get("/api/credentials/{credential_id}/accounts")
    async def list_credential_accounts(credential_id: str, sort: str | None = None,
                                       order: str | None = None,
                                       principal=Depends(principal_from_request)):
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "account_list"):
            provider, data = provider_for(
                credential_id, "list_accounts",
                error="credential does not support account switching")
            accounts = await provider.list_accounts(data)
        rows = [{"account_id": a.account_id, "nickname": a.nickname,
                 "type": a.account_type} for a in accounts]
        # 默认按昵称升序（上游返回序无意义）；缺失昵称排最后（见 src/sorting.py）
        rows = sort_rows(rows, sort, order, ACCOUNT_SORT_KEYS,
                         default_key="nickname", default_desc=False)
        return {"accounts": rows}

    @router.post("/api/credentials/{credential_id}/accounts/select")
    async def select_credential_account(credential_id: str, payload: dict,
                                        _csrf: None = Depends(csrf_protected),
                                        principal=Depends(principal_from_request)):
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "account_switch"):
            provider, _ = provider_for(
                credential_id, "switch_account",
                error="credential does not support account switching")
            # 编辑锁：与 RefreshTask 的「读 → await → 整份覆写」互斥，否则
            # 刷新会把刚切好的账号覆盖回旧值（反之亦然）。
            async with credentials.edit_lock(credential_id):
                data = credentials.credential_data(credential_id)
                if data is None:
                    raise InvalidRequest("credential does not support account switching")
                switched = await provider.switch_account(
                    data, str(payload.get("account_id") or ""))
                credentials.save_credential_data(credential_id, switched)
        logger.info("管理员 %s 切换凭证 %s 账号 -> %s", principal.username, credential_id,
                    payload.get("account_id"))
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_SWITCH_ACCOUNT,
                              target=credential_id,
                              detail=f"账号 -> {payload.get('account_id')}")
        # 账号切换后额度对应的是新账号，必须重探测而不是沿用旧值
        schedule_probe(credential_id)
        return {"switched": True}

    @router.get("/api/credentials/{credential_id}/raccoon/tasks")
    async def get_raccoon_tasks(credential_id: str,
                                principal=Depends(principal_from_request)):
        """查询小浣熊账号的三端新人积分任务状态（注册礼包 / 桌面端 / 移动端）。"""
        require_operator(principal)
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "raccoon_tasks"):
            provider, data = provider_for(
                credential_id, "get_new_user_tasks",
                error="credential does not support raccoon tasks")
            with credential_scope(credential_id):
                return await provider.get_new_user_tasks(data)

    @router.post("/api/credentials/{credential_id}/raccoon/claim-points")
    async def claim_raccoon_points(credential_id: str, payload: dict | None = None,
                                   _csrf: None = Depends(csrf_protected),
                                   principal=Depends(principal_from_request)):
        """手动领取小浣熊新人三端积分（可单独指定 desktop_login / mobile_login，或默认全领）。"""
        require_operator(principal)
        body = payload or {}
        raw_targets = body.get("targets")
        targets: list[str] | None = None
        if raw_targets is not None:
            if not isinstance(raw_targets, list) or not raw_targets:
                raise InvalidRequest("targets must be a non-empty list")
            targets = [str(item).strip() for item in raw_targets if str(item).strip()]
            if not targets:
                raise InvalidRequest("targets must be a non-empty list")
        async with services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "raccoon_claim"):
            provider, data = provider_for(
                credential_id, "claim_new_user_points",
                error="credential does not support raccoon point claim")
            try:
                with credential_scope(credential_id):
                    result = await provider.claim_new_user_points(data, targets=targets)
            except ValueError as error:
                raise InvalidRequest(str(error)) from error
        granted = int(result.get("granted_points") or 0)
        logger.info("管理员 %s 手动领取小浣熊积分 %s（targets=%s，+%d）",
                    principal.username, credential_id, targets or "all", granted)
        if granted > 0:
            schedule_probe(credential_id)
        return result

    @router.post("/api/credentials/{credential_id}/raccoon/exchange-code")
    async def exchange_raccoon_code(credential_id: str, payload: dict,
                                    _csrf: None = Depends(csrf_protected),
                                    principal=Depends(principal_from_request)):
        """使用桌面授权换码（authorization_code / 回调 URL）换取全新 30 天小浣熊凭证。"""
        require_operator(principal)
        raw_code = payload.get("code")
        if not isinstance(raw_code, str) or not raw_code.strip():
            raise InvalidRequest("请粘贴 authorization_code 或回调链接。")
        async with (
            services.maintenance.slot(
                credentials.provider_of(credential_id) or "", credential_id, "refresh"),
            credentials.edit_lock(credential_id),
        ):
            provider, data = provider_for(
                credential_id, "exchange_authorization_code",
                error="credential does not support authorization code exchange")
            with credential_scope(credential_id):
                updated = await provider.exchange_authorization_code(data, raw_code)
            if not credentials.merge_login_credential(credential_id, updated):
                raise InvalidRequest("当前账号已不存在。")
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_IMPORT,
                              target=credential_id, detail="上游 raccoon；来源 桌面授权换码")
        logger.info("管理员 %s 通过桌面授权换码续签小浣熊凭证 %s",
                    principal.username, credential_id)
        schedule_probe(credential_id)
        return {"ok": True}

    return router
