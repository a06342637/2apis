"""调度器：健康度、选号、轮换与（凭证,模型）级冷却。"""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.engine.scheduler import (
    BLOCKED_BASE_SECONDS,
    BLOCKED_MAX_SECONDS,
    CONCURRENCY_BURST_WINDOW_SECONDS,
    CONCURRENCY_CHAIN_GAP_SECONDS,
    CONCURRENCY_COOLDOWN_MAX_SECONDS,
    CONCURRENCY_COOLDOWN_SECONDS,
    CONCURRENCY_LONG_WINDOW_MAX_SECONDS,
    EXPIRY_WINDOW_SECONDS,
    MODEL_COOLDOWN_MAX_SECONDS,
    MODEL_COOLDOWN_SECONDS,
    PLAN_COOLDOWN_SECONDS,
    SECONDARY_EXPIRY_WINDOW_SECONDS,
    SOFT_COOLDOWN_SECONDS,
    Candidate,
    ModelCooldown,
    Scheduler,
    concurrency_cooldown_duration,
    next_credit_reset,
)
from src.provider.base import (
    EXHAUSTED,
    ErrKind,
    Event,
    EventKind,
    Quota,
    health_score,
)

NOW = 1_000_000

def cand(cid="c1", **kw):
    base = dict(credential_id=cid, provider="trae")
    base.update(kw)
    return Candidate(**base)

def _with_model_cooldown(candidate, model, *, cooling_until, hits=1, reason="model"):
    return Candidate(**{**candidate.__dict__,
                        "model_cooldowns": {model: ModelCooldown(
                            cooling_until=cooling_until, hits=hits, reason=reason)}})

def test_health_three_states():
    assert health_score(None) is None                                   # 未探测
    assert health_score(Quota(probe_failed=True)) is None               # 探测失败 ≠ 耗尽
    assert health_score(Quota(remaining=0.0, total=0.0)) == EXHAUSTED
    assert health_score(Quota(remaining=50.0, total=100.0)) == 50
    assert health_score(Quota(remaining=150.0, total=100.0)) == 100     # 夹紧


def test_event_defaults():
    e = Event(kind=EventKind.CONTENT, content="hi")
    assert e.usage is None and e.tool_calls is None

def test_select_prefers_pinned():
    s = Scheduler()
    pool = [cand("a", health=90), cand("b", health=10, pinned=True)]
    assert s.select(pool, set(), NOW) == "b"

def test_select_skips_pinned_when_not_selectable():
    s = Scheduler()
    pool = [cand("a", health=90), cand("b", health=10, pinned=True, disabled=True)]
    assert s.select(pool, set(), NOW) == "a"

def test_select_known_desc_then_unknown_then_exhausted():
    s = Scheduler()
    pool = [cand("unknown", health=None), cand("dead", health=EXHAUSTED),
            cand("low", health=10), cand("high", health=80)]
    assert s.select(pool, set(), NOW) == "high"
    assert s.select([c for c in pool if c.credential_id != "high"], set(), NOW) == "low"
    assert s.select([c for c in pool if c.credential_id not in ("high", "low")], set(),
                    NOW) == "unknown"
    assert s.select([cand("dead", health=EXHAUSTED)], set(), NOW) == "dead"

def test_select_health_tie_prefers_more_remaining():
    """健康度一致时，账户剩余积分多者优先。"""
    pool = [cand("low", health=95, quota_remaining=10.0),
            cand("high", health=95, quota_remaining=90.0)]
    assert Scheduler().select(pool, set(), NOW) == "high"
    # 未知剩余（None）视为 0，排在已知余额之后
    pool = [cand("unknown", health=95), cand("some", health=95, quota_remaining=1.0)]
    assert Scheduler().select(pool, set(), NOW) == "some"
    # 余额只作健康度的打平键，不越级压过低健康度
    pool = [cand("healthier", health=90, quota_remaining=0.0),
            cand("wealthier", health=80, quota_remaining=1000.0)]
    assert Scheduler().select(pool, set(), NOW) == "healthier"

def test_select_excludes_tried_and_disabled_and_cooling():
    s = Scheduler()
    pool = [cand("a", health=5), cand("b", health=9),
            cand("c", health=99, cooling_until=NOW + 10),
            cand("d", health=98, enabled=False), cand("e", health=97, disabled=True)]
    assert s.select(pool, set(), NOW) == "b"
    assert s.select(pool, {"b"}, NOW) == "a"
    assert s.select(pool, {"a", "b"}, NOW) is None

def test_select_prefers_more_expiring_credits_over_health():
    """到期积分多者优先：低健康度但快过期的号，胜过健康的高健康度号。"""
    steady = cand("steady", health=95)
    burning = cand("burn", health=10, expiry_ladder=[(NOW + 600, 100.0)])
    assert Scheduler().select([steady, burning], set(), NOW) == "burn"

def test_select_expiry_credits_desc_then_health():
    """到期积分降序；相同的再按健康度降序。"""
    pool = [cand("few", health=90, expiry_ladder=[(NOW + 1000, 50.0)]),
            cand("many", health=20, expiry_ladder=[(NOW + 1000, 100.0),
                                                    (NOW + 2000, 100.0)]),
            cand("tied", health=80, expiry_ladder=[(NOW + 2000, 150.0)])]
    assert Scheduler().select(pool, set(), NOW) == "many"
    assert Scheduler().select([p for p in pool if p.credential_id != "many"],
                              set(), NOW) == "tied"

def test_select_expiry_window_boundaries():
    """恰好窗口内算到期；超过窗口或已过期（探测滞后）都不计入。"""
    steady = cand("steady", health=95)
    at_edge = cand("at_edge", health=5, expiry_ladder=[(NOW + EXPIRY_WINDOW_SECONDS, 100.0)])
    # 「超过主窗口」在 36h 外仍落在次窗口（7 天）内，所以按次窗口计分优先于健康度
    beyond = cand("beyond", health=5,
                  expiry_ladder=[(NOW + EXPIRY_WINDOW_SECONDS + 1, 100.0)])
    past_secondary = cand("far", health=5, expiry_ladder=[
        (NOW + SECONDARY_EXPIRY_WINDOW_SECONDS + 1, 100.0)])
    stale = cand("stale", health=5, expiry_ladder=[(NOW - 1, 100.0)])
    assert Scheduler().select([steady, at_edge], set(), NOW) == "at_edge"
    assert Scheduler().select([steady, beyond], set(), NOW) == "beyond"
    assert Scheduler().select([steady, past_secondary], set(), NOW) == "steady"
    assert Scheduler().select([steady, stale], set(), NOW) == "steady"
    # 只按落在窗口内的包累加，窗口外的包不计
    mixed = cand("mixed", health=5, expiry_ladder=[(NOW + 600, 100.0),
                                                    (NOW + 2 * EXPIRY_WINDOW_SECONDS, 900.0)])
    assert mixed.expiry_credits(NOW, EXPIRY_WINDOW_SECONDS) == 100.0

def test_select_without_expiry_ladder_keeps_health_order():
    """无周期信息（TRAE、企业版）计 0 分，退回健康度排序。"""
    assert Scheduler().select([cand("a", health=10), cand("b", health=90)],
                              set(), NOW) == "b"
    assert cand("empty", expiry_ladder=[]).expiry_credits(NOW, EXPIRY_WINDOW_SECONDS) == 0.0

def test_select_free_tier_beats_paid_despite_expiring_credits():
    """免费优先档：候选中存在 x0 渠道时，即使付费号带着 36h 内到期积分、
    健康度更高，也排到免费号之后（space-bunny 实测故障：zen 免费 vs CB 付费）。"""
    paid = cand("paid", provider="codebuddy", health=100,
                expiry_ladder=[(NOW + 600, 400.0)], credit_rate=0.08)
    free = cand("free", provider="zen", credit_rate=0.0)
    assert Scheduler().select([paid, free], set(), NOW) == "free"

def test_select_free_tier_inactive_without_free_candidate():
    """候选里没有免费渠道 → credit_rate 不参与排序（倍率高低不影响选号）。"""
    pool = [cand("cheap", health=50, credit_rate=0.08),
            cand("rich", health=90, credit_rate=0.79)]
    assert Scheduler().select(pool, set(), NOW) == "rich"
    # 免费渠道候选中已过期/被试过：不构成 free_present，其余照旧
    cooling = cand("free", provider="zen", credit_rate=0.0,
                   cooling_until=NOW + 100)
    assert Scheduler().select([*pool, cooling], set(), NOW) == "rich"

def test_select_free_tier_unknown_rate_is_not_free():
    """倍率未知（None，目录未就绪 / CodeArts 福利模型）不算免费，与付费同档。"""
    unknown = cand("unknown", health=10, credit_rate=None)
    paid = cand("paid", health=90, credit_rate=0.29)
    assert Scheduler().select([unknown, paid], set(), NOW) == "paid"

def test_select_free_tier_ties_fall_through_to_expiry_order():
    """两个免费号之间免费档打平 → 落回到期/健康度既有排序链。"""
    low = cand("low", provider="zen", health=10, credit_rate=0.0)
    high = cand("high", provider="kilo", health=90, credit_rate=0.0)
    assert Scheduler().select([low, high], set(), NOW) == "high"

def test_select_expiry_window_zero_disables_metric():
    s = Scheduler(expiry_window=0)
    assert s.select([cand("steady", health=95),
                     cand("burn", health=5,
                          expiry_ladder=[(NOW + 600, 100.0)])], set(), NOW) == "steady"
    assert cand("burn", expiry_ladder=[(NOW + 600, 100.0)]).expiry_credits(NOW, 0) == 0.0
    # 主窗口是总开关：关掉它时次窗口一并失效，不能偷偷用 7 天窗口排序
    assert s.secondary_expiry_window == 0
    week = cand("week", health=5, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    assert s.select([cand("steady", health=95), week], set(), NOW) == "steady"

def test_select_secondary_expiry_breaks_primary_tie():
    """两级字典序：36h 打平（都为 0）时，比 7 天内会过期的积分，多者优先。"""
    week = cand("week", health=50,
                expiry_ladder=[(NOW + 3 * 86400, 200.0)])       # 36h 外、7 天内
    steady = cand("steady", health=95)
    assert Scheduler().select([steady, week], set(), NOW) == "week"

def test_select_primary_expiry_wins_over_secondary():
    """主窗口优先于次窗口：36h 内有 1 分也胜过 7 天内 1000 分。"""
    soon = cand("soon", health=5, expiry_ladder=[(NOW + 600, 1.0)])
    week = cand("week", health=95, expiry_ladder=[(NOW + 3 * 86400, 1000.0)])
    assert Scheduler().select([week, soon], set(), NOW) == "soon"

def test_select_secondary_window_boundaries_and_zero_disables():
    """次窗口边界：恰好 7 天计入，超过不计入，已过期不计入。"""
    steady = cand("steady", health=95)
    at_edge = cand("at_edge", health=5, expiry_ladder=[
        (NOW + SECONDARY_EXPIRY_WINDOW_SECONDS, 100.0)])
    beyond = cand("beyond", health=5, expiry_ladder=[
        (NOW + SECONDARY_EXPIRY_WINDOW_SECONDS + 1, 100.0)])
    stale = cand("stale", health=5, expiry_ladder=[(NOW - 1, 100.0)])
    assert Scheduler().select([steady, at_edge], set(), NOW) == "at_edge"
    assert Scheduler().select([steady, beyond], set(), NOW) == "steady"
    assert Scheduler().select([steady, stale], set(), NOW) == "steady"
    # 二级窗口同样可关闭（≤0）：关闭后退回健康度排序
    s = Scheduler(secondary_expiry_window=0)
    burning_week = cand("week", health=5, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    assert s.select([steady, burning_week], set(), NOW) == "steady"

def test_select_secondary_tie_falls_back_to_health():
    """两级都打平才比健康度，再过才按 credential_id 稳定。"""
    week_a = cand("a", health=10, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    week_b = cand("b", health=90, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    assert Scheduler().select([week_a, week_b], set(), NOW) == "b"

def test_select_pinned_still_wins_over_expiry_metric():
    """pin 是显式指定，优先级高于到期积分。"""
    pinned = cand("pinned", health=90, pinned=True)
    burning = cand("burn", health=5, expiry_ladder=[(NOW + 600, 100.0)])
    assert Scheduler().select([burning, pinned], set(), NOW) == "pinned"

def test_select_returns_none_when_empty():
    assert Scheduler().select([], set(), NOW) is None

def test_select_prefers_least_inflight():
    """最少连接：并发请求摊到空闲号，而不是全部压到排序确定的同一个号上。

    两个号健康度/余额/到期完全相同（真实场景：codebuddy_intl 六个号全打平），
    只有负载不同——在途多的排后，故并发请求会轮流命中空闲号。
    """
    s = Scheduler()
    busy = cand("busy", health=100, quota_remaining=500.0, inflight=1)
    idle = cand("idle", health=100, quota_remaining=500.0, inflight=0)
    assert s.select([busy, idle], set(), NOW) == "idle"
    # 打平（都为 0）时退回原链：余额多者优先
    rich = cand("rich", health=100, quota_remaining=900.0)
    assert s.select([idle, rich], set(), NOW) == "rich"

def test_select_inflight_beats_expiring_credits():
    """在途是负载指标，优先于到期额度：一个正在被占用的号，即便额度更紧迫，
    也让位给空闲号——否则并发仍会全部压到「额度最紧迫」的那一个。"""
    s = Scheduler()
    busy_burning = cand("busy_burn", health=100,
                        expiry_ladder=[(NOW + 600, 400.0)], inflight=2)
    idle = cand("idle", health=100, inflight=0)
    assert s.select([busy_burning, idle], set(), NOW) == "idle"
    # 顺序请求（在途都为 0）不受影响，仍按到期额度选
    burning = cand("burn", health=5, expiry_ladder=[(NOW + 600, 400.0)])
    assert s.select([burning, idle], set(), NOW) == "burn"

def test_select_free_tier_beats_inflight():
    """免费档压过在途：省下的真金白银优先于分摊负载。"""
    s = Scheduler()
    idle_paid = cand("paid", provider="codebuddy", health=100, inflight=0,
                     credit_rate=0.08)
    busy_free = cand("free", provider="zen", credit_rate=0.0, inflight=3)
    assert s.select([idle_paid, busy_free], set(), NOW) == "free"

def test_select_inflight_tie_falls_back_to_expiry_then_health():
    """在途打平时，后续排序链（到期 → 健康度）照常生效。"""
    s = Scheduler()
    soon = cand("soon", health=100, expiry_ladder=[(NOW + 600, 100.0)], inflight=1)
    later = cand("later", health=100, expiry_ladder=[(NOW + 600, 10.0)], inflight=1)
    assert s.select([soon, later], set(), NOW) == "soon"
    healthy = cand("healthy", health=90, inflight=1)
    weak = cand("weak", health=10, inflight=1)
    assert s.select([healthy, weak], set(), NOW) == "healthy"

def test_should_rotate_respects_max():
    # 入参是「实际尝试次数」而非 tried 集合大小：被 _skip_provider 排除、
    # 从未打过的上游不能占满轮换预算（H2）。
    s = Scheduler(max_rotate=3)
    assert s.should_rotate(0)
    assert s.should_rotate(2)
    assert not s.should_rotate(3)

def test_note_error_dead_disables():
    out = Scheduler().note_error(cand(), ErrKind.DEAD, NOW)
    assert out.disabled and out.cooling_until is None and out.err_count == 0

def test_note_error_restricted_cools_without_disabling():
    """账号被上游风控限制（11140）：指数冷却 2h 起、绝不 disabled。

    禁用是不可逆的人工状态，而这类限制由上游自行解除；写成 disabled 就变成
    「必须有人去点恢复」，还会诱使运维反复 revive 去撞（每次都可能再留记录）。
    冷却时长按命中次数退避：固定 2h 会让整批同源账号每 2h 被重试一遍，而
    重复撞击已被封的账号正是上游判「自动化」的证据。
    """
    from src.engine.scheduler import RESTRICTED_COOLDOWN_MAX_SECONDS, RESTRICTED_COOLDOWN_SECONDS

    out = Scheduler().note_error(cand(), ErrKind.RESTRICTED, NOW)
    assert not out.disabled
    assert out.cooling_until == NOW + RESTRICTED_COOLDOWN_SECONDS
    assert out.err_count == 1
    assert out.model_cooldowns is None      # 账号级作用域，不写模型级条目

    # 第二次命中翻倍，逐次翻倍直到 7 天上限
    second = Scheduler().note_error(cand(err_count=1), ErrKind.RESTRICTED, NOW)
    assert second.cooling_until == NOW + 2 * RESTRICTED_COOLDOWN_SECONDS
    assert second.err_count == 2
    long_hit = Scheduler().note_error(cand(err_count=30), ErrKind.RESTRICTED, NOW)
    assert long_hit.cooling_until == NOW + RESTRICTED_COOLDOWN_MAX_SECONDS

def test_note_error_restricted_honours_upstream_retry_at_within_cap():
    """上游给了更晚的恢复时刻就用它，但仍夹在 24h 上界内。"""
    out = Scheduler().note_error(
        cand(), ErrKind.RESTRICTED, NOW, retry_at=NOW + 3 * 3600)
    assert out.cooling_until == NOW + 3 * 3600
    capped = Scheduler().note_error(
        cand(), ErrKind.RESTRICTED, NOW, retry_at=NOW + 7 * 24 * 3600)
    assert capped.cooling_until == NOW + 24 * 3600

def test_note_error_plan_long_cooldown():
    out = Scheduler().note_error(cand(), ErrKind.PLAN, NOW)
    assert out.cooling_until == NOW + PLAN_COOLDOWN_SECONDS and not out.disabled

def test_note_error_soft_short_cooldown_no_accumulate():
    s = Scheduler()
    out = s.note_error(cand(err_count=2), ErrKind.SOFT, NOW)
    assert out.cooling_until == NOW + SOFT_COOLDOWN_SECONDS
    assert out.err_count == 2          # 不累计（防雪崩）

def test_note_error_other_accumulates_then_cools():
    s = Scheduler(err_threshold=3)
    out1 = s.note_error(cand(err_count=0), ErrKind.OTHER, NOW)
    out2 = s.note_error(cand(err_count=1), ErrKind.OTHER, NOW)
    assert out1.err_count == 1 and out1.cooling_until is None
    assert out2.err_count == 2 and out2.cooling_until is None
    out3 = s.note_error(cand(err_count=2), ErrKind.OTHER, NOW)
    assert out3.err_count == 0 and out3.cooling_until == NOW + 10 * 60

def test_scheduler_end_to_end_rotation():
    """一次请求内：换号 → 冷却 → 再选不中已冷却的号。"""
    s = Scheduler()
    a, b = cand("a", health=80), cand("b", health=20)
    tried: set[str] = set()
    first = s.select([a, b], tried, NOW)
    tried.add(first)
    out = s.note_error(a if first == "a" else b, ErrKind.PLAN, NOW)
    cooled = a if first == "a" else b
    cooled = Candidate(**{**cooled.__dict__, "cooling_until": out.cooling_until})
    others = [c for c in (a, b) if c.credential_id != first]
    assert s.select(others, tried, NOW) == others[0].credential_id
    assert not cooled.is_selectable(NOW + 60)
    assert cooled.is_selectable(NOW + PLAN_COOLDOWN_SECONDS + 1)

def test_candidate_is_selectable_boundaries():
    c = cand(cooling_until=NOW + 1)
    assert not c.is_selectable(NOW)
    assert c.is_selectable(NOW + 2)

def test_model_cooldown_only_blocks_that_model():
    """模型级冷却不影响同凭证的其他模型（6004 的核心语义）。"""
    cooled = _with_model_cooldown(cand(), "glm-5.2", cooling_until=NOW + 100)
    assert not cooled.is_selectable(NOW, "glm-5.2")
    assert cooled.is_selectable(NOW, "kimi-k2")
    assert cooled.is_selectable(NOW, None)          # 不传模型：只校验账号级
    # 冷却到期后可再用
    assert cooled.is_selectable(NOW + 101, "glm-5.2")

def test_model_cooling_until_lookup_edges():
    assert cand().model_cooling_until("glm-5.2") is None      # 无冷却表
    assert cand().model_cooling_until(None) is None           # 无模型名
    cooled = _with_model_cooldown(cand(), "glm-5.2", cooling_until=NOW + 5)
    assert cooled.model_cooling_until("glm-5.2") == NOW + 5
    assert cooled.model_cooling_until("other") is None        # 表里没有该模型

def test_model_cooldown_first_hit_uses_base_duration():
    s = Scheduler()
    out = s.note_error(cand(), ErrKind.MODEL, NOW, model="glm-5.2")
    entry = out.model_cooldowns["glm-5.2"]
    assert (entry.cooling_until, entry.hits, entry.reason) == (
        NOW + MODEL_COOLDOWN_SECONDS, 1, "model")
    # 模型级条目不得顺带写账号级冷却
    assert out.cooling_until is None and not out.disabled

def test_model_cooldown_escalates_and_caps():
    s = Scheduler()
    existing = _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=1)
    out = s.note_error(existing, ErrKind.MODEL, NOW, model="m")
    assert out.model_cooldowns["m"].cooling_until == NOW + 2 * MODEL_COOLDOWN_SECONDS
    # hits 很大时封顶，不能无限翻倍
    huge = _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=99)
    capped = s.note_error(huge, ErrKind.MODEL, NOW, model="m")
    assert capped.model_cooldowns["m"].cooling_until == NOW + MODEL_COOLDOWN_MAX_SECONDS

def test_model_cooldown_without_model_degrades_to_soft():
    """流内错误没带模型名时不能写孤儿记录，退化为账号级软冷却。"""
    out = Scheduler().note_error(cand(), ErrKind.MODEL, NOW, model=None)
    assert out.cooling_until == NOW + SOFT_COOLDOWN_SECONDS
    assert out.model_cooldowns is None

def test_concurrency_cooldown_starts_short_and_escalates_on_chain():
    """并发打满：首枪 60s，同一条命中链翻倍，封顶 5min。

    首枪不套 MODEL 的 600s 基数（在途排空实测 9–38s，一次打满锁 10min 太久）；
    「冷却到期后立刻又被立刻打满」说明上游窗口还没恢复，继续 60s 白撞。
    """
    s = Scheduler()
    out = s.note_error(cand(), ErrKind.CONCURRENCY, NOW, model="deepseek-v4.1-flash")
    entry = out.model_cooldowns["deepseek-v4.1-flash"]
    assert (entry.cooling_until, entry.hits, entry.reason) == (
        NOW + CONCURRENCY_COOLDOWN_SECONDS, 1, "concurrency")
    assert CONCURRENCY_COOLDOWN_SECONDS == 60
    # 模型级条目不得顺带写账号级冷却
    assert out.cooling_until is None and not out.disabled
    # 到期后立刻又被打满（gap 0 ≤ 240s）：命中链延续，时长翻倍
    again = s.note_error(
        _with_model_cooldown(cand(), "deepseek-v4.1-flash", cooling_until=NOW,
                             hits=1, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="deepseek-v4.1-flash")
    entry = again.model_cooldowns["deepseek-v4.1-flash"]
    assert (entry.cooling_until, entry.hits) == (NOW + 2 * CONCURRENCY_COOLDOWN_SECONDS, 2)
    # hits 很大时封顶，不能无限翻倍
    huge = s.note_error(
        _with_model_cooldown(cand(), "deepseek-v4.1-flash", cooling_until=NOW,
                             hits=99, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="deepseek-v4.1-flash")
    assert huge.model_cooldowns["deepseek-v4.1-flash"].cooling_until == (
        NOW + CONCURRENCY_COOLDOWN_MAX_SECONDS)

def test_concurrency_chain_covers_five_minute_gaps():
    """间隔 5min 内仍算同一条链：raccoon 实测 151–300s 的 41 个间隔要能被覆盖。

    首枪冷却 60s，`CONCURRENCY_CHAIN_GAP_SECONDS=240` 等价于「相邻命中间隔
    ≤300s」。用 90s 门槛时这批全部漏掉（122 个间隔只覆盖 38 个）。
    """
    s = Scheduler()
    assert CONCURRENCY_CHAIN_GAP_SECONDS == 240
    stale = _with_model_cooldown(
        cand(), "m", cooling_until=NOW - CONCURRENCY_CHAIN_GAP_SECONDS,
        hits=1, reason="concurrency")
    out = s.note_error(stale, ErrKind.CONCURRENCY, NOW, model="m")
    entry = out.model_cooldowns["m"]
    assert (entry.hits, entry.cooling_until) == (
        2, NOW + 2 * CONCURRENCY_COOLDOWN_SECONDS)

def test_concurrency_burst_second_credential_escalates_to_cap():
    """整组打满：同 (provider, model) 第二个不同凭证在窗口内再命中 → 封顶档。

    raccoon 实测 14 波三凭证同秒 429：第一个号按首枪 60s 冷却，第二、三个号
    若也各自 60s，会在一分钟内再被选上、逐个白撞。爆出 burst 后直接升封顶
    （raccoon 是长窗口渠道，封顶 30min；其余渠道 5min）。
    """
    s = Scheduler()
    first = s.note_error(
        cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    assert (first.model_cooldowns["m"].cooling_until
            == NOW + CONCURRENCY_COOLDOWN_SECONDS)
    # 第二个不同凭证：整组信号 → 封顶
    second = s.note_error(
        cand("b", provider="raccoon"), ErrKind.CONCURRENCY, NOW + 5, model="m")
    entry = second.model_cooldowns["m"]
    assert (entry.cooling_until, entry.hits) == (
        NOW + 5 + CONCURRENCY_LONG_WINDOW_MAX_SECONDS, 3)
    # 第三个不同凭证同样升封顶
    third = s.note_error(
        cand("c", provider="raccoon"), ErrKind.CONCURRENCY, NOW + 6, model="m")
    assert (third.model_cooldowns["m"].cooling_until
            == NOW + 6 + CONCURRENCY_LONG_WINDOW_MAX_SECONDS)
    # 不同 provider 不构成整组信号，走首枪（且按该渠道自己的封顶：默认 5min）
    other = s.note_error(
        cand("d", provider="trae"), ErrKind.CONCURRENCY, NOW + 5, model="m")
    assert (other.model_cooldowns["m"].cooling_until
            == NOW + 5 + CONCURRENCY_COOLDOWN_SECONDS)
    # CodeArts 的 TM.00001041 是单账号并发槽位独立上限，第二个账号命中不升 5min 封顶
    ca1 = s.note_error(
        cand("ca1", provider="codearts"), ErrKind.CONCURRENCY, NOW + 10, model="m")
    ca2 = s.note_error(
        cand("ca2", provider="codearts"), ErrKind.CONCURRENCY, NOW + 12, model="m")
    assert ca1.model_cooldowns["m"].cooling_until == NOW + 10 + CONCURRENCY_COOLDOWN_SECONDS
    assert (ca2.model_cooldowns["m"].cooling_until, ca2.model_cooldowns["m"].hits) == (
        NOW + 12 + CONCURRENCY_COOLDOWN_SECONDS, 1)


def test_concurrency_long_window_provider_caps_at_thirty_minutes():
    """长窗口渠道（raccoon）的封顶是 30min：实测恢复中位数 1522s。

    156 次 `user_model_rate_limited` 到同凭证下次成功的间隔：10% 分位 231s、
    中位数 1522s、75% 分位 2530s，只有 22/156 在 5min 内恢复。5min 封顶会每
    5 分钟白撞一波；30min 才落在实测恢复量级内。
    """
    s = Scheduler()
    assert CONCURRENCY_LONG_WINDOW_MAX_SECONDS == 1800
    # hits=5 → 60s<<4 = 960s，还没到顶
    mid = s.note_error(
        _with_model_cooldown(cand("a", provider="raccoon"), "m",
                             cooling_until=NOW, hits=4, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="m")
    assert mid.model_cooldowns["m"].cooling_until == NOW + 960
    # hits=6 → 1920s，封顶 1800s
    capped = s.note_error(
        _with_model_cooldown(cand("a", provider="raccoon"), "m",
                             cooling_until=NOW, hits=5, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="m")
    assert capped.model_cooldowns["m"].cooling_until == NOW + (30 * 60)
    # 默认渠道仍是 5min 封顶
    assert (concurrency_cooldown_duration(6) == CONCURRENCY_COOLDOWN_MAX_SECONDS
            == 300)
    assert concurrency_cooldown_duration(6, "raccoon") == 1800


def test_concurrency_burst_same_credential_keeps_active_cooldown():
    """同号冷却内迟到响应既不是整组信号，也不是到期后试探：保留原期限/次数。"""
    s = Scheduler()
    s.note_error(cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    again = s.note_error(
        _with_model_cooldown(cand("a", provider="raccoon"), "m",
                             cooling_until=NOW + CONCURRENCY_COOLDOWN_SECONDS,
                             hits=1, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW + 5, model="m")
    entry = again.model_cooldowns["m"]
    assert (entry.hits, entry.cooling_until) == (
        1, NOW + CONCURRENCY_COOLDOWN_SECONDS)


def test_concurrency_burst_window_expiry_starts_new_round():
    """窗口过去后再被第二个凭证打满 = 新一轮，不算整组，走首枪。"""
    s = Scheduler()
    s.note_error(cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    late = s.note_error(
        cand("b", provider="raccoon"),
        ErrKind.CONCURRENCY, NOW + CONCURRENCY_BURST_WINDOW_SECONDS + 1, model="m")
    assert (late.model_cooldowns["m"].cooling_until
            == NOW + CONCURRENCY_BURST_WINDOW_SECONDS + 1
            + CONCURRENCY_COOLDOWN_SECONDS)


def test_concurrency_chain_breaks_after_idle_gap():
    """冷却过去久了再打满算新的一轮：hits 归 1，时长回落到 60s。

    `hits` 只增不减，若不做链判定，任何一次偶发打满都会把该凭证永久
    抬到封顶 5 分钟。
    """
    s = Scheduler()
    stale = _with_model_cooldown(
        cand(), "m", cooling_until=NOW - CONCURRENCY_CHAIN_GAP_SECONDS - 1,
        hits=7, reason="concurrency")
    out = s.note_error(stale, ErrKind.CONCURRENCY, NOW, model="m")
    entry = out.model_cooldowns["m"]
    assert (entry.hits, entry.cooling_until) == (
        1, NOW + CONCURRENCY_COOLDOWN_SECONDS)

def test_concurrency_cooldown_reason_switch_resets_hits():
    """原因切换重新计数：MODEL 6004 的 hits 不能带到并发短冷却里。"""
    s = Scheduler()
    out = s.note_error(
        _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=5, reason="model"),
        ErrKind.CONCURRENCY, NOW, model="m")
    entry = out.model_cooldowns["m"]
    assert (entry.hits, entry.reason) == (1, "concurrency")
    assert entry.cooling_until == NOW + CONCURRENCY_COOLDOWN_SECONDS

def test_concurrency_cooldown_without_model_degrades_to_soft():
    """并发错误没带模型名时同样退化为账号级软冷却。"""
    out = Scheduler().note_error(cand(), ErrKind.CONCURRENCY, NOW, model=None)
    assert out.cooling_until == NOW + SOFT_COOLDOWN_SECONDS
    assert out.model_cooldowns is None

def test_blocked_backoff_escalates_and_caps():
    s = Scheduler()
    first = s.note_error(cand(), ErrKind.BLOCKED, NOW, model="m")
    assert first.model_cooldowns["m"].cooling_until == NOW + BLOCKED_BASE_SECONDS
    assert first.model_cooldowns["m"].reason == "blocked"
    second = s.note_error(
        _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=1, reason="blocked"),
        ErrKind.BLOCKED, NOW, model="m")
    assert second.model_cooldowns["m"].cooling_until == NOW + 2 * BLOCKED_BASE_SECONDS
    huge = s.note_error(
        _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=99, reason="blocked"),
        ErrKind.BLOCKED, NOW, model="m")
    assert huge.model_cooldowns["m"].cooling_until == NOW + BLOCKED_MAX_SECONDS

def test_model_cooldown_switching_reason_restarts_hits():
    """限流 与 negative cache 的退避基数不同：换原因必须重新计数。"""
    s = Scheduler()
    limited = _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=3, reason="model")
    out = s.note_error(limited, ErrKind.BLOCKED, NOW, model="m")
    assert out.model_cooldowns["m"] == ModelCooldown(
        cooling_until=NOW + BLOCKED_BASE_SECONDS, hits=1, reason="blocked")

def test_note_error_request_kind_is_zero_action():
    """请求级错误不冷却、不累计（累计到阈值同样会冷却，等于变相惩罚）。"""
    out = Scheduler().note_error(cand(err_count=2), ErrKind.REQUEST, NOW)
    assert (out.cooling_until, out.err_count, out.disabled) == (None, 2, False)
    assert out.model_cooldowns is None

def test_note_error_network_kind_is_zero_action():
    """本机 DNS/连接失败不是凭证的问题：不能冷却，否则网络抖动会清空整池。"""
    out = Scheduler().note_error(cand(err_count=2), ErrKind.NETWORK, NOW)
    assert (out.cooling_until, out.err_count, out.disabled) == (None, 2, False)
    assert out.model_cooldowns is None

def test_note_error_credit_cools_until_next_4am():
    """余额不足：冷却到次日签到时刻，而不是固定 12h。"""
    out = Scheduler().note_error(cand(), ErrKind.CREDIT, NOW)
    assert out.cooling_until == next_credit_reset(NOW)
    assert out.cooling_until > NOW and out.err_count == 0

@pytest.mark.parametrize(("hour", "expected_offset_days"), [
    (0, 0),     # 凌晨 00:00：等当天签到，不必跨天
    (3, 0),
    (4, 1),     # 04:00 起算次日
    (23, 1),
])
def test_next_credit_reset_boundaries(hour, expected_offset_days):
    # 04:00 是**北京时间**（与签到日界同源），断言也必须按北京时区算：
    # 用 time.localtime/mktime 在 TZ≠CN 的机器上会整体偏 8 小时。
    local = datetime.fromtimestamp(NOW, ZoneInfo("Asia/Shanghai"))
    today_4am = int(local.replace(hour=4, minute=0, second=0,
                                  microsecond=0).timestamp())
    now_at_hour = today_4am + (hour - 4) * 3600
    expected = today_4am + expected_offset_days * 86400
    assert next_credit_reset(now_at_hour) == expected


def test_next_credit_reset_ignores_process_timezone(monkeypatch):
    """进程 TZ 改成 UTC 也不偏移：上游按北京时间重置。"""
    # Windows 没有 tzset；直接模拟 UTC 的 localtime 同样覆盖旧实现回归。
    monkeypatch.setattr(time, "localtime", time.gmtime)
    # 北京时间 2026-09-21 03:00 = UTC 2026-09-20 19:00
    moment = int(datetime(2026, 9, 21, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    assert time.localtime(moment).tm_mday == 20
    assert next_credit_reset(moment) == int(
        datetime(2026, 9, 21, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())

def test_select_skips_model_cooled_credential_when_filtered():
    """端到端：调用方按模型过滤后，被冷却的凭证不再被选中，换模型仍最优。"""
    s = Scheduler()
    a, b = cand("a", health=90), cand("b", health=10)
    cooled_a = _with_model_cooldown(a, "glm-5.2", cooling_until=NOW + 100)
    usable = [c for c in (cooled_a, b) if c.is_selectable(NOW, "glm-5.2")]
    assert [c.credential_id for c in usable] == ["b"]
    assert s.select(usable, set(), NOW) == "b"
    # 同一份候选换模型：a 的模型级冷却不生效，健康度更高者胜出
    usable = [c for c in (cooled_a, b) if c.is_selectable(NOW, "kimi-k2")]
    assert s.select(usable, set(), NOW) == "a"


# ---------------------------------------------------------------- 管理员权重


def test_select_weight_reorders_within_health_tier():
    """同健康档内高权重优先：压过到期积分与在途分摊。"""
    pool = [
        cand("hot", health=90, routing_weight=50),
        cand("expiring", health=90, expiry_ladder=[(NOW + 600, 500.0)]),
        cand("busy", health=90, routing_weight=50, inflight=3),
    ]
    # hot 与 busy 同权重，退到原链按在途少者（hot 0 < busy 3）
    assert Scheduler().select(pool, set(), NOW) == "hot"
    # 高权重仍然压过「到期积分多」：busy(50) > expiring(0)
    assert Scheduler().select([c for c in pool if c.credential_id != "hot"],
                              set(), NOW) == "busy"
    # 权重打平才退回原链：到期积分多者优先
    tied = [cand("a", health=90, routing_weight=5),
            cand("b", health=90, routing_weight=5,
                 expiry_ladder=[(NOW + 600, 500.0)])]
    assert Scheduler().select(tied, set(), NOW) == "b"


def test_select_negative_weight_ranks_last_in_tier():
    """负权重 = 备用号：同档内排最后，哪怕它到期积分最多。"""
    pool = [cand("normal", health=90),
            cand("standby", health=90, routing_weight=-10,
                 expiry_ladder=[(NOW + 600, 999.0)])]
    assert Scheduler().select(pool, set(), NOW) == "normal"


def test_select_weight_never_crosses_health_tier():
    """权重不是准入条件：exhausted / unknown 号即使权重拉满也不能越过 known。"""
    pool = [cand("known", health=60),
            cand("dead", health=EXHAUSTED, routing_weight=1000),
            cand("unknown", health=None, routing_weight=1000)]
    assert Scheduler().select(pool, set(), NOW) == "known"
    assert Scheduler().select([pool[1], pool[2]], set(), NOW) == "unknown"


def test_select_without_weight_keeps_existing_order():
    """全默认（None/0）时排序与补该列前一致：到期积分仍压过健康度。"""
    pool = [cand("steady", health=95),
            cand("burn", health=10, expiry_ladder=[(NOW + 600, 100.0)]),
            cand("zero", health=99, routing_weight=0)]
    assert Scheduler().select(pool, set(), NOW) == "burn"


def test_expiry_credits_falls_back_to_cycle_end_when_ladder_absent():
    """无分包阶梯但有 cycle_end + 正余量时，同样纳入到期优先（全渠道适配）。"""
    c_in = cand("in-window", health=80, quota_remaining=120.0, cycle_end=NOW + 1800)
    c_out = cand("far", health=90, quota_remaining=500.0, cycle_end=NOW + 10 * 86400)
    c_zero = cand("zero", health=80, quota_remaining=0.0, cycle_end=NOW + 1800)
    assert c_in.expiry_credits(NOW, 3600) == 120.0
    assert c_out.expiry_credits(NOW, 3600) == 0
    assert c_zero.expiry_credits(NOW, 3600) == 0
    assert Scheduler().select([c_out, c_in], set(), NOW) == "in-window"


def test_non_refreshable_token_expiry_prioritized_across_channels_and_round_robin():
    """不可续签且快到期的 Token（如 Miora 15 天旧票）在到期优先模式下自动靠前（含轮询池）。"""
    fresh_refreshable = cand(
        "miora-refreshable", provider="miora", health=100, quota_remaining=250.0,
        token_expires_at=NOW + 3600, token_refreshable=True,
    )
    dying_later = cand(
        "miora-old-24h", provider="miora", health=90, quota_remaining=200.0,
        token_expires_at=NOW + 24 * 3600, token_refreshable=False,
    )
    dying_sooner = cand(
        "miora-old-6h", provider="miora", health=80, quota_remaining=150.0,
        token_expires_at=NOW + 6 * 3600, token_refreshable=False,
    )
    outside_window = cand(
        "miora-old-10d", provider="miora", health=100, quota_remaining=250.0,
        token_expires_at=NOW + 10 * 86400, token_refreshable=False,
    )
    exhausted_dying = cand(
        "miora-old-empty", provider="miora", health=EXHAUSTED, quota_remaining=0.0,
        token_expires_at=NOW + 1800, token_refreshable=False,
    )
    pool = [fresh_refreshable, dying_later, dying_sooner, outside_window, exhausted_dying]

    # 1. 默认到期优先（含 Miora round_robin=True 与非轮询池）：6h 不可续签最先，其次 24h。
    sched = Scheduler(token_expiry_priority_hours=72)
    assert sched.token_expiry_priority_seconds == 72 * 3600
    assert sched.select(pool, set(), NOW, round_robin=True) == "miora-old-6h"
    assert sched.select(pool, {"miora-old-6h"}, NOW, round_robin=True) == "miora-old-24h"
    assert sched.select(pool, set(), NOW, round_robin=False) == "miora-old-6h"
    assert exhausted_dying.non_refreshable_token_expiry(NOW, 72 * 3600) is None
    assert outside_window.non_refreshable_token_expiry(NOW, 72 * 3600) is None

    # 2. 关闭 Token 到期优先（0 小时）后，不再按不可续签 Token 提权。
    sched_off = Scheduler(token_expiry_priority_hours=0)
    assert sched_off.token_expiry_priority_seconds == 0
    assert dying_sooner.non_refreshable_token_expiry(NOW, 0) is None
    assert sched_off.select([fresh_refreshable, dying_sooner], set(), NOW) == "miora-refreshable"


def test_balanced_routing_mode_spreads_evenly_across_all_channels_and_supports_hot_switch():
    """均衡调度模式下全渠道按在途最少 + 轮询均衡分摊，忽略到期与余额偏好，并支持热切回。"""
    mode = ["balanced"]
    sched = Scheduler(routing_mode=lambda: mode[0], token_expiry_priority_hours=72)
    assert sched.routing_mode == "balanced"

    expiring = cand(
        "expiring", provider="codebuddy", health=90, quota_remaining=100.0,
        expiry_ladder=[(NOW + 600, 100.0)],
        token_expires_at=NOW + 1800, token_refreshable=False,
    )
    normal = cand("normal", provider="codebuddy", health=90, quota_remaining=500.0)
    pool = [expiring, normal]

    # balanced 模式下连续调用均匀轮转，不反复压在 expiring 上。
    picks = [sched.select(pool, set(), NOW) for _ in range(4)]
    assert picks == ["expiring", "normal", "expiring", "normal"]

    # balanced 模式下保留管理员同健康档权重（不跨健康档）。
    weighted = [
        cand("low-w", health=90, routing_weight=0),
        cand("high-w", health=90, routing_weight=10),
        cand("dead-w", health=EXHAUSTED, routing_weight=100),
    ]
    assert sched.select(weighted, set(), NOW) == "high-w"

    # 热切回 expiry_first（含非法值回落）：立即恢复到期优先。
    mode[0] = "unknown-mode"
    assert sched.routing_mode == "expiry_first"
    assert sched.select(pool, set(), NOW) == "expiring"
    assert sched.select(pool, set(), NOW) == "expiring"


def test_expiry_first_round_robin_spreads_urgent_falls_back_to_normal_and_skips_expired():
    """到期优先轮询池：跳过已过期不可续签号；快到期档内 LRU 均衡；快到期繁忙时落回正常号。"""
    sched = Scheduler(token_expiry_priority_hours=72)
    already_expired = cand(
        "miora-expired", provider="miora", health=100, quota_remaining=250.0,
        token_expires_at=NOW - 10, token_refreshable=False,
    )
    urgent_a = cand(
        "miora-exp-6h", provider="miora", health=90, quota_remaining=200.0,
        token_expires_at=NOW + 6 * 3600, token_refreshable=False,
    )
    urgent_b = cand(
        "miora-exp-12h", provider="miora", health=90, quota_remaining=200.0,
        token_expires_at=NOW + 12 * 3600, token_refreshable=False,
    )
    normal = cand(
        "miora-normal", provider="miora", health=100, quota_remaining=250.0,
        token_expires_at=NOW + 10 * 86400, token_refreshable=True,
    )
    pool = [already_expired, urgent_b, urgent_a, normal]

    # 1. 已过期不可续签号被跳过；两个快到期号按 LRU 均匀轮换，不压死单号。
    picks = [sched.select(pool, set(), NOW, round_robin=True) for _ in range(4)]
    assert picks == ["miora-exp-6h", "miora-exp-12h", "miora-exp-6h", "miora-exp-12h"]
    assert already_expired.is_token_expired_unrefreshable(NOW) is True
    assert normal.is_token_expired_unrefreshable(NOW) is False

    # 2. 若快到期号都在途繁忙，自动落回空闲正常号，绝不死等快到期号。
    busy_urgent_pool = [
        already_expired,
        cand("miora-exp-6h", provider="miora", health=90, quota_remaining=200.0,
             token_expires_at=NOW + 6 * 3600, token_refreshable=False, inflight=1),
        cand("miora-exp-12h", provider="miora", health=90, quota_remaining=200.0,
             token_expires_at=NOW + 12 * 3600, token_refreshable=False, inflight=1),
        normal,
    ]
    assert sched.select(busy_urgent_pool, set(), NOW, round_robin=True) == "miora-normal"

    # 3. 无快到期号时正常选空闲正常号。
    assert sched.select([already_expired, normal], set(), NOW, round_robin=True) == "miora-normal"


@pytest.mark.parametrize("retry_delta,expected_until", [
    (None, NOW + 1800), (-10, NOW + 1800), (100, NOW + 1800),
    (2000, NOW + 2000), (2 * 86400, NOW + 10 + 86400),
])
def test_active_concurrency_late_error_preserves_hits_and_only_adopts_real_retry(
    retry_delta, expected_until,
):
    """活跃同原因的迟到响应不抬 hits/滑动续期；真实上游恢复时刻可延长并钳制。"""
    scheduler = Scheduler()
    active = _with_model_cooldown(cand("b", provider="raccoon"), "m",
                                  cooling_until=NOW + 1800, hits=3, reason="concurrency")
    retry_at = None if retry_delta is None else NOW + retry_delta
    result = scheduler.note_error(active, ErrKind.CONCURRENCY, NOW + 10,
                                  model="m", retry_at=retry_at)
    assert result.model_cooldowns["m"] == ModelCooldown(expected_until, 3, "concurrency")
    # 活跃同号仍登记整组窗口，另一个不同凭证应升封顶；不能把 burst 机制一并关闭。
    other = scheduler.note_error(cand("c", provider="raccoon"), ErrKind.CONCURRENCY,
                                 NOW + 11, model="m")
    assert other.model_cooldowns["m"] == ModelCooldown(NOW + 11 + 1800, 3, "concurrency")


def test_raccoon_second_account_burst_then_same_account_late_error_keeps_cap():
    scheduler = Scheduler()
    scheduler.note_error(cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    second = scheduler.note_error(cand("b", provider="raccoon"), ErrKind.CONCURRENCY,
                                  NOW + 5, model="m")
    entry = second.model_cooldowns["m"]
    assert entry == ModelCooldown(NOW + 1805, 3, "concurrency")
    late = scheduler.note_error(_with_model_cooldown(
        cand("b", provider="raccoon"), "m", cooling_until=entry.cooling_until,
        hits=entry.hits, reason=entry.reason), ErrKind.CONCURRENCY, NOW + 10, model="m")
    assert late.model_cooldowns["m"] == entry  # 不降成 NOW+10+480，也不抬 hits 到 4。


@pytest.mark.parametrize("provider,base", [("raccoon", 3 * 3600), ("lingxi", 6 * 3600)])
def test_restricted_provider_policy_remains_account_scoped(provider, base):
    result = Scheduler().note_error(cand(provider=provider), ErrKind.RESTRICTED, NOW)
    assert (result.cooling_until, result.cooling_kind, result.err_count) == (
        NOW + base, "restricted", 1)
    assert result.model_cooldowns is None


@pytest.mark.parametrize("retry_at,expected_until", [
    (None, NOW + 7200), (NOW + 60, NOW + 7200), (NOW + 10800, NOW + 10800),
    (NOW + 2 * 86400, NOW + 86400),
])
def test_active_restricted_late_error_keeps_backoff_and_real_retry_only(retry_at, expected_until):
    active = cand(cooling_until=NOW + 7200, cooling_kind="restricted", err_count=4)
    result = Scheduler().note_error(active, ErrKind.RESTRICTED, NOW, retry_at=retry_at)
    assert (result.cooling_until, result.cooling_kind, result.err_count) == (
        expected_until, "restricted", 4)


def test_scheduler_window_properties_and_queue_do_not_penalize():
    scheduler = Scheduler(expiry_window=0, secondary_expiry_window=7200)
    assert (scheduler.expiry_window, scheduler.secondary_expiry_window) == (0, 0)
    queued = scheduler.note_error(cand(err_count=2), ErrKind.QUEUE, NOW)
    assert queued.err_count == 2 and queued.cooling_until is None
    assert queued.model_cooldowns is None
