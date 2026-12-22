"""
Five-Layer Risk Guard & Regime Fuse Module (五重风控锁与大盘退潮熔断模块).
Centralizes all live safety gates:
  1. Non-continuous session block (09:15-09:29 auction / lunch / after-hours)
  2. Opening 15-minute washout guard (09:30-09:45 full sell/stop-loss deferral unless crash <= -8.5%)
  3. Attacking-board T1 skip & daily half-sell dedup lock
  4. Two-consecutive-patrol stop-loss confirmation (anti-flash-wick)
  5. Per-session 6-pick-2 push cap & SH Index MA5 ebb-tide defense
"""

import datetime
from typing import Any, Dict, List, Tuple


def evaluate_session_guards(now_dt: datetime.datetime) -> Dict[str, bool]:
    hm = now_dt.hour * 100 + now_dt.minute
    is_weekday = now_dt.weekday() < 5
    in_continuous = is_weekday and ((930 <= hm <= 1130) or (1300 <= hm <= 1500))
    in_open_washout_guard = is_weekday and (930 <= hm < 945)
    return {
        "in_continuous_session": in_continuous,
        "in_open_washout_guard": in_open_washout_guard,
        "is_pm": now_dt.hour >= 14,
    }


def is_crash_emergency(code: str, chg_pct: float) -> bool:
    is_chinext = code.startswith("300") or code.startswith("301")
    return chg_pct <= (-16.5 if is_chinext else -8.5)


def is_attacking_limit_up(code: str, chg_pct: float, cur_p: float, high_p: float) -> bool:
    is_chinext = code.startswith("300") or code.startswith("301")
    return chg_pct >= (14.5 if is_chinext else 7.5) and cur_p >= high_p * 0.988


def select_buy_candidates_with_guard(
    strategy: str,
    raw_recs: List[Dict[str, Any]],
    sh_below_ma5: bool,
    sh_price: float,
    sh_ma5: float,
    session_tag: str,
    sess_notified: List[str],
) -> Tuple[List[Dict[str, Any]], int, str]:
    """
    Apply SH MA5 ebb-tide defense + per-session 6-pick-2 cap + shrink-wash priority.
    Returns (ordered_candidates, max_push_per_session, skip_note).
    """
    is_ebb_defense = (strategy == "limit_up") and bool(sh_below_ma5)
    max_push = 1 if is_ebb_defense else 2

    if is_ebb_defense and session_tag == "AM":
        return (
            [],
            max_push,
            f"🟡【大盘5日线退潮防守】上证({sh_price}) < 5日线({sh_ma5})，退潮期暂停上午追买，仅保留14:00后精选1只昨日缩量洗盘真龙",
        )
    if len(sess_notified) >= max_push:
        return (
            [],
            max_push,
            f"✅ 本时段({session_tag}窗)已按「6选{max_push}」择优推送完最强 {len(sess_notified)} 只标的，严控不刷屏",
        )

    if strategy == "limit_up":
        cand_pool = [x for x in raw_recs[:6] if x.get("is_shrink_wash", False)] if is_ebb_defense else raw_recs[:6]
        ordered = sorted(
            cand_pool,
            key=lambda x: (1 if x.get("is_shrink_wash", False) else 0, -int(x.get("rank", 9))),
            reverse=True,
        )
    else:
        ordered = raw_recs[:2]
    return ordered, max_push, ""


# ============================================================================
# P1 Core Math Contract: ATR + PA Structure Fused Stop-Loss, Equal-Risk Sizing,
# & Asymmetric Four-Stage Exit Parameters (Mainboard 10% vs ChiNext 20%)
# ============================================================================

def compute_atr14_strict(bars_before_entry: List[Dict[str, Any]], entry_price: float, is_chinext: bool) -> float:
    """Compute Wilder/Simple ATR14 strictly on bars prior to entry day (zero same-day look-ahead)."""
    sl = bars_before_entry[-15:] if bars_before_entry else []
    if len(sl) >= 2:
        tr_sum = 0.0
        for i in range(1, len(sl)):
            h_k = float(sl[i].get("high") or sl[i].get("close") or entry_price)
            l_k = float(sl[i].get("low") or sl[i].get("close") or entry_price)
            prev_c = float(sl[i - 1].get("close") or entry_price)
            tr_sum += max(h_k - l_k, abs(h_k - prev_c), abs(l_k - prev_c))
        return max(tr_sum / (len(sl) - 1), entry_price * 0.005)
    return entry_price * (0.045 if is_chinext else 0.028)


def compute_atr_struct_risk_plan(
    code: str,
    entry_price: float,
    bars_before_entry: List[Dict[str, Any]],
    last_swing_low: float = 0.0,
    strategy: str = "limit_up",
    fee_pct: float = 0.35,
) -> Dict[str, Any]:
    """
    Compute fused ATR + PA structure stop-loss, 1R unit, T1 (1.2R, 35% sell),
    Chandelier trailing multiplier, and strong-hold exemption threshold.
    """
    is_cn = str(code).startswith(("300", "301"))
    p_entry = max(float(entry_price), 0.01)

    k_sl = 1.40 if is_cn else 1.30
    d_min = 0.045 if is_cn else 0.035
    d_max = (0.070 if is_cn else 0.050) if strategy == "chase_limit" else (0.075 if is_cn else 0.055)
    k_t1 = 1.20
    t1_sell_ratio = 0.35
    strong_hold_chg_pct = 10.0 if is_cn else 5.5
    k_trail = 1.35 if is_cn else 1.20
    c_slip = max(float(fee_pct) / 100.0, 0.0050 if strategy == "chase_limit" else 0.0035)

    atr14 = compute_atr14_strict(bars_before_entry, p_entry, is_cn)
    a_norm = atr14 / p_entry
    d_atr = max(d_min, min(d_max, k_sl * a_norm))
    p_sl_atr = round(p_entry * (1.0 - d_atr), 2)

    if last_swing_low and last_swing_low > 0:
        p_sl_struct = round(float(last_swing_low) * (1.0 - 0.008), 2)
    else:
        p_sl_struct = p_sl_atr

    p_sl_floor = round(p_entry * (1.0 - d_max), 2)
    # Clip structure stop inside [p_entry*(1 - d_max), p_sl_atr]
    p_sl = round(max(p_sl_floor, min(p_sl_atr, p_sl_struct)), 2)

    r_unit = max(round(p_entry - p_sl, 3), round(p_entry * 0.01, 3))
    risk_sl_pct = round((r_unit / p_entry) + c_slip, 5)
    sell_tp1_price = round(p_entry + k_t1 * r_unit, 2)
    breakeven_price = round(p_entry * (1.0 + c_slip), 2)

    return {
        "is_chinext": is_cn,
        "atr14_ref": round(atr14, 3),
        "atr_norm_pct": round(a_norm * 100.0, 2),
        "stop_loss_atr": p_sl_atr,
        "stop_loss_struct": p_sl_struct,
        "stop_loss": p_sl,
        "r_unit": round(r_unit, 3),
        "risk_sl_pct": risk_sl_pct,
        "risk_sl_pct_display": round(risk_sl_pct * 100.0, 2),
        "sell_tp1_price": sell_tp1_price,
        "t1_sell_ratio": t1_sell_ratio,
        "breakeven_price": breakeven_price,
        "trail_atr_mult": k_trail,
        "strong_hold_chg_pct": strong_hold_chg_pct,
        "c_slip": c_slip,
    }


def compute_equal_risk_shares(
    entry_price: float,
    risk_sl_pct: float,
    total_equity: float,
    avail_cash: float,
    max_positions: int = 3,
    max_single_rmb: float = 35000.0,
    risk_per_trade_pct: float = 0.015,
    regime_mult: float = 1.0,
) -> int:
    """
    Equal-risk position sizing: Q = floor(V_target / (100 * P_entry)) * 100.
    Automatically scales down high-volatility ChiNext positions so max loss <= 1.5% of equity.
    """
    p_entry = max(float(entry_price), 0.01)
    r_rmb = max(float(total_equity), 0.0) * float(risk_per_trade_pct) * max(0.0, float(regime_mult))
    if r_rmb <= 0.0 or avail_cash < p_entry * 100.0:
        return 0
    v_risk = r_rmb / max(float(risk_sl_pct), 0.01)
    slot_cap = max(float(total_equity), 0.0) / max(int(max_positions), 1)
    v_target = min(v_risk, slot_cap, max(float(max_single_rmb), 0.0), max(float(avail_cash), 0.0))
    shares = int(v_target // (100.0 * p_entry)) * 100
    return shares if shares >= 100 else 0

