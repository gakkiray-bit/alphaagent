"""
A-Share Technical Analysis Engine.
Computes Moving Averages (MA5/10/20/60), MACD(12,26,9), RSI(6,14), KDJ(9,3,3),
Bollinger Bands(20,2), Volume-Price relationships, Support/Resistance levels,
and a composite Technical Score (0-100) with actionable signals.
"""

import math
from typing import Any, Dict, List, Optional


def calc_sma(values: List[float], window: int) -> List[Optional[float]]:
    """Calculate Simple Moving Average."""
    result: List[Optional[float]] = []
    running_sum = 0.0
    for i, v in enumerate(values):
        running_sum += v
        if i >= window:
            running_sum -= values[i - window]
        if i >= window - 1:
            result.append(round(running_sum / window, 3))
        else:
            result.append(None)
    return result


def calc_ema(values: List[float], span: int) -> List[float]:
    """Calculate Exponential Moving Average."""
    if not values:
        return []
    alpha = 2.0 / (span + 1.0)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(alpha * v + (1.0 - alpha) * ema[-1])
    return ema


def calc_macd(
    closes: List[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> Dict[str, List[float]]:
    """Calculate MACD (DIF, DEA, HIST = (DIF - DEA) * 2 as per A-share convention)."""
    if not closes:
        return {"dif": [], "dea": [], "hist": []}
    ema_fast = calc_ema(closes, fast)
    ema_slow = calc_ema(closes, slow)
    dif = [f - s for f, s in zip(ema_fast, ema_slow)]
    dea = calc_ema(dif, signal)
    hist = [(d - e) * 2.0 for d, e in zip(dif, dea)]
    return {
        "dif": [round(x, 3) for x in dif],
        "dea": [round(x, 3) for x in dea],
        "hist": [round(x, 3) for x in hist],
    }


def calc_rsi(closes: List[float], period: int = 14) -> List[Optional[float]]:
    """Calculate Wilder's Relative Strength Index (RSI)."""
    if len(closes) < period + 1:
        return [50.0 for _ in closes]

    rsis: List[Optional[float]] = [None] * period
    gains: List[float] = []
    losses: List[float] = []

    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    def _to_rsi(g: float, l: float) -> float:
        if l == 0:
            return 100.0
        rs = g / l
        return round(100.0 - (100.0 / (1.0 + rs)), 2)

    rsis.append(_to_rsi(avg_gain, avg_loss))

    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        rsis.append(_to_rsi(avg_gain, avg_loss))

    return rsis


def calc_kdj(
    klines: List[Dict[str, Any]], n: int = 9
) -> Dict[str, List[float]]:
    """Calculate KDJ (9, 3, 3) indicator standard in A-share software."""
    k_list: List[float] = []
    d_list: List[float] = []
    j_list: List[float] = []
    k_val = 50.0
    d_val = 50.0

    for i, bar in enumerate(klines):
        start = max(0, i - n + 1)
        window = klines[start : i + 1]
        low_n = min(x["low"] for x in window)
        high_n = max(x["high"] for x in window)
        close = bar["close"]
        if high_n == low_n:
            rsv = 50.0
        else:
            rsv = ((close - low_n) / (high_n - low_n)) * 100.0
        k_val = (2.0 / 3.0) * k_val + (1.0 / 3.0) * rsv
        d_val = (2.0 / 3.0) * d_val + (1.0 / 3.0) * k_val
        j_val = 3.0 * k_val - 2.0 * d_val
        k_list.append(round(k_val, 2))
        d_list.append(round(d_val, 2))
        j_list.append(round(j_val, 2))

    return {"k": k_list, "d": d_list, "j": j_list}


def calc_bollinger(
    closes: List[float], window: int = 20, num_std: float = 2.0
) -> Dict[str, List[Optional[float]]]:
    """Calculate Bollinger Bands (Upper, Mid, Lower)."""
    mid = calc_sma(closes, window)
    upper: List[Optional[float]] = []
    lower: List[Optional[float]] = []
    for i in range(len(closes)):
        if i < window - 1 or mid[i] is None:
            upper.append(None)
            lower.append(None)
        else:
            slice_vals = closes[i - window + 1 : i + 1]
            m = mid[i]
            assert m is not None
            variance = sum((x - m) ** 2 for x in slice_vals) / window
            sd = math.sqrt(variance)
            upper.append(round(m + num_std * sd, 2))
            lower.append(round(m - num_std * sd, 2))
    return {"upper": upper, "mid": mid, "lower": lower}


def calc_atr(klines: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    """Calculate Wilder's Average True Range (ATR)."""
    if len(klines) < 2:
        return [None] * len(klines)
    tr_list: List[float] = [float(klines[0]["high"]) - float(klines[0]["low"])]
    for i in range(1, len(klines)):
        h = float(klines[i]["high"])
        l = float(klines[i]["low"])
        prev_c = float(klines[i - 1]["close"])
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        tr_list.append(tr)

    atr_list: List[Optional[float]] = [None] * (period - 1)
    if len(tr_list) < period:
        return [None] * len(klines)

    initial_atr = sum(tr_list[:period]) / period
    atr_list.append(round(initial_atr, 3))
    cur_atr = initial_atr
    for tr in tr_list[period:]:
        cur_atr = (cur_atr * (period - 1) + tr) / period
        atr_list.append(round(cur_atr, 3))
    return atr_list


class TechnicalAnalyzer:
    """Performs full A-share technical analysis on historical K-line bars."""

    def analyze(self, klines: List[Dict[str, Any]], quote: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not klines or len(klines) < 20:
            raise ValueError("K线数据不足（至少需要20个交易日数据）")

        closes = [k["close"] for k in klines]
        volumes = [k["volume"] for k in klines]
        highs = [k["high"] for k in klines]
        lows = [k["low"] for k in klines]

        ma5 = calc_sma(closes, 5)
        ma10 = calc_sma(closes, 10)
        ma20 = calc_sma(closes, 20)
        ma60 = calc_sma(closes, 60)

        macd = calc_macd(closes)
        rsi6_series = calc_rsi(closes, 6)
        rsi14_series = calc_rsi(closes, 14)
        kdj = calc_kdj(klines, 9)
        boll = calc_bollinger(closes, 20, 2.0)
        atr_series = calc_atr(klines, 14)

        last_idx = len(klines) - 1
        cur_close = closes[-1]
        cur_ma5 = ma5[-1] or cur_close
        cur_ma10 = ma10[-1] or cur_close
        cur_ma20 = ma20[-1] or cur_close
        cur_ma60 = ma60[-1] or cur_ma20

        cur_atr = atr_series[-1] if (atr_series and atr_series[-1] is not None) else round(cur_close * 0.03, 3)
        atr_pct = round((cur_atr / max(cur_close, 0.01)) * 100.0, 2)

        cur_dif = macd["dif"][-1]
        cur_dea = macd["dea"][-1]
        cur_hist = macd["hist"][-1]
        prev_dif = macd["dif"][-2] if len(closes) > 1 else cur_dif
        prev_dea = macd["dea"][-2] if len(closes) > 1 else cur_dea
        prev_hist = macd["hist"][-2] if len(closes) > 1 else cur_hist

        cur_rsi6 = rsi6_series[-1] or 50.0
        cur_rsi14 = rsi14_series[-1] or 50.0

        cur_k = kdj["k"][-1]
        cur_d = kdj["d"][-1]
        cur_j = kdj["j"][-1]
        prev_k = kdj["k"][-2] if len(closes) > 1 else cur_k
        prev_d = kdj["d"][-2] if len(closes) > 1 else cur_d

        boll_up = boll["upper"][-1] or round(cur_close * 1.05, 2)
        boll_mid = boll["mid"][-1] or cur_ma20
        boll_low = boll["lower"][-1] or round(cur_close * 0.95, 2)

        # Volume-Price analysis
        vol_5_avg = sum(volumes[-5:]) / 5.0
        vol_20_avg = sum(volumes[-20:]) / 20.0
        cur_vol = volumes[-1]
        vol_ratio_5 = round(cur_vol / max(vol_5_avg, 1.0), 2)
        vol_ratio_20 = round(cur_vol / max(vol_20_avg, 1.0), 2)
        ret_1d = klines[-1]["change_pct"]
        ret_5d = round(((closes[-1] / closes[-6]) - 1.0) * 100.0, 2) if len(closes) >= 6 else ret_1d
        ret_20d = round(((closes[-1] / closes[-21]) - 1.0) * 100.0, 2) if len(closes) >= 21 else ret_5d

        # Scoring & Signals
        score = 50
        bullish_signals: List[str] = []
        bearish_signals: List[str] = []

        # 1. Moving Average Trend (Weight: up to +/- 20)
        if cur_close > cur_ma5 > cur_ma10 > cur_ma20:
            score += 16
            bullish_signals.append("均线呈标准多头排列（股价 > MA5 > MA10 > MA20），上升趋势强劲")
        elif cur_close > cur_ma20 and cur_ma5 > cur_ma20:
            score += 9
            bullish_signals.append("股价站稳20日生命线（MA20）上方，中期趋势向好")
        elif cur_close < cur_ma5 < cur_ma10 < cur_ma20:
            score -= 15
            bearish_signals.append("均线呈空头排列（股价 < MA5 < MA10 < MA20），短期趋势承压")
        elif cur_close < cur_ma20:
            score -= 7
            bearish_signals.append("股价跌破20日均线，需关注下方支撑力度")

        if cur_close > cur_ma60:
            score += 4
        else:
            score -= 4

        # 2. MACD Momentum (Weight: up to +/- 15)
        if prev_dif <= prev_dea and cur_dif > cur_dea:
            if cur_dif > 0:
                score += 15
                bullish_signals.append("MACD零轴上方形成“水上金叉”，多头动能加速释放")
            else:
                score += 11
                bullish_signals.append("MACD形成低位金叉，短线反弹信号明确")
        elif cur_dif > cur_dea and cur_hist > prev_hist > 0:
            score += 9
            bullish_signals.append("MACD处于金叉多头周期且红柱持续放大")
        elif prev_dif >= prev_dea and cur_dif < cur_dea:
            score -= 13
            bearish_signals.append("MACD形成死叉信号，短线动能有所转弱")
        elif cur_dif < cur_dea and cur_hist < 0:
            score -= 7
            bearish_signals.append("MACD绿柱区间运行，尚未出现明确企稳金叉")

        # 3. RSI & KDJ Oscillators (Weight: up to +/- 10)
        if 50 <= cur_rsi14 <= 72:
            score += 6
            bullish_signals.append(f"RSI(14)处于{cur_rsi14}强势多头区间，买盘力量占优")
        elif cur_rsi14 > 78:
            score -= 5
            bearish_signals.append(f"RSI(14)达{cur_rsi14}进入超买区，注意短线获利盘回吐波动")
        elif cur_rsi14 < 30:
            score += 7
            bullish_signals.append(f"RSI(14)跌至{cur_rsi14}超卖区域，存在技术性超跌反弹需求")

        if prev_k <= prev_d and cur_k > cur_d and cur_j < 85:
            score += 6
            bullish_signals.append(f"KDJ指标形成金叉（J={cur_j}），短线拐点向上")
        elif cur_j > 95:
            score -= 4
            bearish_signals.append(f"KDJ中J值达{cur_j}处于钝化高位，谨防冲高回落")
        elif cur_j < 10:
            score += 5
            bullish_signals.append(f"KDJ中J值低至{cur_j}超卖极值，随时可能触发短线反抽")

        # 4. Volume-Price Relationship (Weight: up to +/- 12)
        if ret_1d > 1.2 and vol_ratio_5 >= 1.25:
            score += 11
            bullish_signals.append(f"放量上涨（量比5日均量达{vol_ratio_5}倍），资金主动进攻意愿强烈")
            vol_price_status = "放量上攻（量增价涨，良性配合）"
        elif -2.0 <= ret_1d < 0 and vol_ratio_5 <= 0.82 and cur_close >= cur_ma20:
            score += 6
            bullish_signals.append(f"均线上方缩量回调（量比{vol_ratio_5}），抛压较轻属良性洗盘")
            vol_price_status = "缩量整固（主力锁仓，抛压有限）"
        elif ret_1d < -1.8 and vol_ratio_5 >= 1.35:
            score -= 11
            bearish_signals.append(f"放量下跌（量比{vol_ratio_5}倍），短线存在资金分歧与出逃压力")
            vol_price_status = "放量调整（短线抛压较重）"
        elif ret_1d > 0 and vol_ratio_5 < 0.8:
            vol_price_status = "缩量反弹（需补量确认突破有效性）"
        else:
            vol_price_status = "量价平稳（交投处于常态水平）"

        # 5. Capital Flow bonus if available from quote
        if quote and quote.get("main_net_inflow_wan"):
            inflow = float(quote["main_net_inflow_wan"])
            if inflow > 3000:
                score += 5
                bullish_signals.append(f"主力资金净流入{inflow:,.0f}万元，机构/大单资金积极吸筹")
            elif inflow < -5000:
                score -= 5
                bearish_signals.append(f"主力资金净流出{abs(inflow):,.0f}万元，短线大单资金偏谨慎")

        score = max(15, min(96, int(round(score))))

        # Support & Resistance levels (结合14日真实波动率 ATR 自适应弹性扩展)
        recent_20_high = max(highs[-20:])
        recent_20_low = min(lows[-20:])
        support_1 = round(min(cur_ma10, cur_ma20, cur_close * 0.97), 2)
        support_2 = round(min(recent_20_low, boll_low, support_1 * 0.96), 2)
        # Dynamic volatility-adjusted resistance & targets
        t1_vol_pct = max(0.028, min(0.075, (atr_pct * 1.1) / 100.0))
        t2_vol_pct = max(t1_vol_pct + 0.045, min(0.20, (atr_pct * 2.3) / 100.0))
        resistance_1 = round(max(recent_20_high, boll_up, cur_close * (1.0 + t1_vol_pct)), 2)
        resistance_2 = round(max(resistance_1 * 1.055, cur_close * (1.0 + t2_vol_pct)), 2)
        stop_loss = round(min(support_1 * 0.98, max(support_2, cur_close * 0.935)), 2)
        target_price = round(max(resistance_1, cur_close * (1.0 + t2_vol_pct)), 2)

        if score >= 75:
            trend_rating = "强势看多 (Strong Bullish)"
        elif score >= 62:
            trend_rating = "偏多震荡 (Moderately Bullish)"
        elif score >= 45:
            trend_rating = "中性观望 (Neutral / Consolidation)"
        else:
            trend_rating = "偏空防守 (Bearish / Defensive)"

        # Build chart series for last 60 trading days for frontend visualization
        chart_len = min(60, len(klines))
        start_i = len(klines) - chart_len
        chart_series = []
        for i in range(start_i, len(klines)):
            chart_series.append({
                "date": klines[i]["date"],
                "open": klines[i]["open"],
                "close": klines[i]["close"],
                "high": klines[i]["high"],
                "low": klines[i]["low"],
                "volume": klines[i]["volume"],
                "change_pct": klines[i]["change_pct"],
                "ma5": ma5[i],
                "ma10": ma10[i],
                "ma20": ma20[i],
                "ma60": ma60[i],
                "dif": macd["dif"][i],
                "dea": macd["dea"][i],
                "macd_hist": macd["hist"][i],
                "rsi14": rsi14_series[i],
                "k": kdj["k"][i],
                "d": kdj["d"][i],
                "j": kdj["j"][i],
            })

        return {
            "technical_score": score,
            "trend_rating": trend_rating,
            "volume_price_status": vol_price_status,
            "returns": {
                "1d_pct": ret_1d,
                "5d_pct": ret_5d,
                "20d_pct": ret_20d,
            },
            "indicators": {
                "close": cur_close,
                "ma5": round(cur_ma5, 2),
                "ma10": round(cur_ma10, 2),
                "ma20": round(cur_ma20, 2),
                "ma60": round(cur_ma60, 2),
                "macd_dif": round(cur_dif, 3),
                "macd_dea": round(cur_dea, 3),
                "macd_hist": round(cur_hist, 3),
                "rsi6": round(cur_rsi6, 2),
                "rsi14": round(cur_rsi14, 2),
                "kdj_k": round(cur_k, 2),
                "kdj_d": round(cur_d, 2),
                "kdj_j": round(cur_j, 2),
                "boll_upper": round(boll_up, 2),
                "boll_mid": round(boll_mid, 2),
                "boll_lower": round(boll_low, 2),
                "vol_ratio_5d": vol_ratio_5,
                "vol_ratio_20d": vol_ratio_20,
                "atr14": round(cur_atr, 2),
                "atr_pct": atr_pct,
            },
            "key_levels": {
                "support_1": support_1,
                "support_2": support_2,
                "resistance_1": resistance_1,
                "resistance_2": resistance_2,
                "stop_loss": stop_loss,
                "target_price": target_price,
                "atr14": round(cur_atr, 2),
                "atr_pct": atr_pct,
            },
            "bullish_signals": bullish_signals or ["技术形态处于震荡整理期，等待方向选择"],
            "bearish_signals": bearish_signals or ["暂无显著破位风险信号，留意上方前高压力"],
            "chart_series": chart_series,
        }
