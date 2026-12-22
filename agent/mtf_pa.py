"""
Multi-Timeframe Price Action Analyzer (多时间框架 PA 价格行为共振引擎).
Implements Al Brooks MTF resonance:
  - Higher timeframe (15m / 30m): determines directional trend, EMA20 slope, and micro-channel structure.
  - Lower timeframe (5m): pinpoints H1/H2 pullback entry timing & micro-reversal confirmation.
Gracefully degrades to daily-only summary when intraday bars are unavailable (pre-market / offline).
"""

from typing import Any, Dict, List, Optional


def _ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


class MultiTimeframePAAnalyzer:
    """Combines 15m/30m directional structure with 5m Al Brooks H1/H2 entry timing."""

    @staticmethod
    def _analyze_tf_structure(bars: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
        if not bars or len(bars) < 12:
            return {"available": False, "label": label, "trend": "unknown", "score": 50, "setup": "数据不足"}

        closes = [float(b["close"]) for b in bars]
        highs = [float(b["high"]) for b in bars]
        lows = [float(b["low"]) for b in bars]
        opens = [float(b["open"]) for b in bars]

        ema20 = _ema(closes, min(20, len(closes)))
        ema_now = ema20[-1]
        ema_prev = ema20[-4] if len(ema20) >= 4 else ema20[0]
        ema_slope_pct = ((ema_now / max(ema_prev, 0.01)) - 1.0) * 100.0

        # Bull/Bear micro-channel detection on last 5 bars (Al Brooks)
        bull_micro = sum(1 for i in range(-4, 0) if lows[i] >= lows[i - 1] * 0.998)
        bear_micro = sum(1 for i in range(-4, 0) if highs[i] <= highs[i - 1] * 1.002)

        # H1 / H2 pullback count above EMA20
        above_ema = closes[-1] >= ema_now * 0.996
        pullback_bars = sum(1 for i in range(-6, -1) if closes[i] < opens[i] or lows[i] < lows[i - 1])
        reclaim_now = closes[-1] > highs[-2] or (closes[-1] > opens[-1] and closes[-1] >= ema_now)

        score = 50
        if above_ema and ema_slope_pct > 0.05:
            trend = "bullish"
            score += 18
        elif not above_ema and ema_slope_pct < -0.05:
            trend = "bearish"
            score -= 18
        else:
            trend = "range"

        setup = "震荡整理"
        if trend == "bullish":
            if bull_micro >= 3:
                score += 14
                setup = f"{label}多头微观通道(连抬低点)"
            elif pullback_bars >= 2 and reclaim_now:
                score += 16
                setup = f"{label} Al Brooks H2回踩确认"
            elif pullback_bars == 1 and reclaim_now:
                score += 10
                setup = f"{label} Al Brooks H1起跳"
            else:
                setup = f"{label}均线多头运行"
        elif trend == "bearish":
            if bear_micro >= 3:
                score -= 12
                setup = f"{label}空头微观通道(承压)"
            else:
                setup = f"{label}弱势均线下方"

        return {
            "available": True,
            "label": label,
            "trend": trend,
            "ema20": round(ema_now, 2),
            "ema_slope_pct": round(ema_slope_pct, 3),
            "bull_micro_bars": bull_micro,
            "setup": setup,
            "score": max(15, min(95, int(round(score)))),
        }

    def analyze(
        self,
        bars_15m: Optional[List[Dict[str, Any]]] = None,
        bars_5m: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        tf15 = self._analyze_tf_structure(bars_15m or [], "15m")
        tf5 = self._analyze_tf_structure(bars_5m or [], "5m")

        if not tf15["available"] and not tf5["available"]:
            return {
                "available": False,
                "mtf_score": 50,
                "resonance": "日线模式(盘中多周期未就绪)",
                "tf15": tf15,
                "tf5": tf5,
            }

        if tf15["available"] and tf5["available"]:
            mtf_score = int(round(tf15["score"] * 0.60 + tf5["score"] * 0.40))
            if tf15["trend"] == "bullish" and tf5["trend"] == "bullish":
                mtf_score = min(98, mtf_score + 8)
                resonance = f"🟢 多周期多头共振 ({tf15['setup']} + {tf5['setup']})"
            elif tf15["trend"] == "bullish" and tf5["trend"] == "range":
                resonance = f"🟡 15m多头+5m回踩蓄势 ({tf5['setup']})"
            elif tf15["trend"] == "bearish":
                resonance = f"🔴 15m空头承压 ({tf15['setup']})"
            else:
                resonance = f"⚪ 震荡分化 ({tf15['setup']} / {tf5['setup']})"
        elif tf15["available"]:
            mtf_score = tf15["score"]
            resonance = tf15["setup"]
        else:
            mtf_score = tf5["score"]
            resonance = tf5["setup"]

        return {
            "available": True,
            "mtf_score": max(15, min(98, mtf_score)),
            "resonance": resonance,
            "tf15": tf15,
            "tf5": tf5,
        }
