"""
Orthogonal Four-Factor Scoring & Out-of-Sample (OOS) Validation Engine
(正交四因子模块与样本外验证引擎).

Decomposes stock selection into 4 low-correlation orthogonal pillars:
  1. Trend Structure (PA 趋势结构与多周期共振)
  2. Volume-Price Anomaly (量价异动、缩量洗盘与近10日涨停基因)
  3. Sector Mainline Strength (真实行业板块相对强弱)
  4. Market Regime Filter (上证指数5日线与情绪温度环境)

Also provides chronological Train (IS) vs Out-of-Sample (OOS) split metrics
to detect overfit parameters.
"""

from typing import Any, Dict, List


class OrthogonalFactorModel:
    """Computes 4 orthogonal factor scores (0-100 each) and a clean weighted composite."""

    def score(
        self,
        pa_score: float,
        mtf_pa_score: float,
        has_mtf: bool,
        limit_up_days_10d: int,
        prev_vol_ratio_5d: float,
        intraday_vol_ratio: float,
        sector_avg_chg: float,
        sh_below_ma5: bool,
        sh_chg_pct: float,
    ) -> Dict[str, Any]:
        # 1. Orthogonal Factor 1: Trend Structure (PA + MTF PA)
        f_trend = int(round(pa_score * 0.60 + mtf_pa_score * 0.40)) if has_mtf else int(round(pa_score))
        f_trend = max(10, min(98, f_trend))

        # 2. Orthogonal Factor 2: Volume-Price Anomaly (10d limit-up gene + shrink-wash pullback)
        f_vp = 45
        if limit_up_days_10d >= 1:
            f_vp += 22
        if limit_up_days_10d >= 2:
            f_vp += 6
        if prev_vol_ratio_5d < 0.85:
            f_vp += 18  # Backtest-proven shrink-wash alpha
        elif prev_vol_ratio_5d > 2.2:
            f_vp -= 8
        if 0.9 <= intraday_vol_ratio <= 2.8:
            f_vp += 7
        elif intraday_vol_ratio > 4.5:
            f_vp -= 6
        f_vp = max(10, min(98, int(round(f_vp))))

        # 3. Orthogonal Factor 3: Sector Mainline Strength (real industry relative strength)
        f_sector = 50 + int(round(max(-25.0, min(35.0, sector_avg_chg * 10.0))))
        f_sector = max(15, min(95, f_sector))

        # 4. Orthogonal Factor 4: Market Regime Environment (SH MA5 + intraday change)
        f_regime = 72 if not sh_below_ma5 else 35
        if sh_chg_pct <= -1.5:
            f_regime = 10
        elif sh_chg_pct >= 0.8:
            f_regime = min(95, f_regime + 15)
        elif sh_chg_pct <= -0.6:
            f_regime = max(15, f_regime - 12)

        composite = int(round(f_trend * 0.30 + f_vp * 0.35 + f_sector * 0.20 + f_regime * 0.15))
        return {
            "trend_pa_score": f_trend,
            "vol_price_score": f_vp,
            "sector_mainline_score": f_sector,
            "market_regime_score": f_regime,
            "orthogonal_composite": max(10, min(98, composite)),
        }


def compute_is_oos_split(trades: List[Dict[str, Any]], is_ratio: float = 0.65) -> Dict[str, Any]:
    """
    Chronologically split closed trades into In-Sample (first 65%) and Out-of-Sample (last 35%)
    to verify whether win rate & profit factor hold up out-of-sample.
    """
    if not trades:
        return {"in_sample": {}, "out_of_sample": {}, "oos_degradation_pct": 0.0}
    ordered = sorted(trades, key=lambda x: str(x.get("signal_date") or ""))
    cut = max(1, min(len(ordered) - 1, int(round(len(ordered) * is_ratio)))) if len(ordered) > 1 else len(ordered)
    is_tr = ordered[:cut]
    oos_tr = ordered[cut:]

    def _agg(arr: List[Dict[str, Any]]) -> Dict[str, Any]:
        n = len(arr)
        if n == 0:
            return {"trades": 0, "win_rate_pct": 0.0, "avg_ret_pct": 0.0, "profit_factor": 0.0}
        w = [x for x in arr if float(x.get("net_return_pct") or 0.0) > 0]
        l = [x for x in arr if float(x.get("net_return_pct") or 0.0) <= 0]
        gw = sum(float(x.get("net_return_pct") or 0.0) for x in w)
        gl = abs(sum(float(x.get("net_return_pct") or 0.0) for x in l))
        return {
            "trades": n,
            "start_date": arr[0].get("signal_date", ""),
            "end_date": arr[-1].get("signal_date", ""),
            "win_rate_pct": round(len(w) / n * 100.0, 2),
            "avg_ret_pct": round(sum(float(x.get("net_return_pct") or 0.0) for x in arr) / n, 2),
            "profit_factor": round(gw / max(gl, 0.01), 2) if gw > 0 else 0.0,
        }

    is_m = _agg(is_tr)
    oos_m = _agg(oos_tr)
    deg = round(oos_m.get("win_rate_pct", 0.0) - is_m.get("win_rate_pct", 0.0), 2)
    return {
        "in_sample": is_m,
        "out_of_sample": oos_m,
        "oos_win_rate_delta_pct": deg,
    }
