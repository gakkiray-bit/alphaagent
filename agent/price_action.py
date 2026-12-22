"""
A-Share Price Action (PA / 价格行为学) Analysis Engine.
Implements core Price Action methodologies (Al Brooks / Lance Beggs / Wyckoff):
  1. Market Structure (Swing Highs/Lows, HH/HL/LH/LL, BOS 顺势突破, CHoCH 结构反转, 2B/Spring 破底翻 & Upthrust 假突破)
  2. Al Brooks Market Cycle & Pullback Counting (Spike & Channel, Trading Range, H1/H2 高1/高2顺势回撤买点, L1/L2, Micro-Channels)
  3. Key Bar Patterns (Bullish/Bearish Pin Bar, Engulfing 吞没外包线, Inside Bar 孕线收敛, Fakey 内包假突破, Marubozu 强趋势大阳/大阴柱)
  4. Supply & Demand Zones / Fair Value Gaps (需求区 Demand Zone、供给区 Supply Zone、FVG 价格失衡/跳空缺口)
"""

from typing import Any, Dict, List, Optional, Tuple


class PriceActionAnalyzer:
    """Analyzes pure naked K-line Price Action (价格行为学) structure and patterns."""

    def analyze(self, klines: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not klines or len(klines) < 25:
            raise ValueError("K线数据不足，无法进行PA价格行为分析（至少需要25根K线）")

        n = len(klines)
        cur = klines[-1]
        prev = klines[-2]
        prev2 = klines[-3]

        # ---------------------------------------------------------------------
        # 1. Swing Highs (SH) & Swing Lows (SL) Detection (Fractal Pivot 2-bar left/right)
        # ---------------------------------------------------------------------
        swing_highs: List[Dict[str, Any]] = []
        swing_lows: List[Dict[str, Any]] = []
        lookback = min(60, n)
        start_idx = n - lookback

        for i in range(start_idx + 2, n - 2):
            h = klines[i]["high"]
            l = klines[i]["low"]
            if (
                h >= klines[i - 1]["high"]
                and h >= klines[i - 2]["high"]
                and h >= klines[i + 1]["high"]
                and h >= klines[i + 2]["high"]
            ):
                swing_highs.append({"index": i, "date": klines[i]["date"], "price": h})
            if (
                l <= klines[i - 1]["low"]
                and l <= klines[i - 2]["low"]
                and l <= klines[i + 1]["low"]
                and l <= klines[i + 2]["low"]
            ):
                swing_lows.append({"index": i, "date": klines[i]["date"], "price": l})

        # Fallback if very smooth trend had fewer fractals
        if len(swing_highs) < 2:
            mid = n - 15
            swing_highs = [
                {"index": mid - 10, "date": klines[mid - 10]["date"], "price": max(x["high"] for x in klines[mid - 15 : mid - 5])},
                {"index": mid, "date": klines[mid]["date"], "price": max(x["high"] for x in klines[mid - 5 : n - 2])},
            ]
        if len(swing_lows) < 2:
            mid = n - 15
            swing_lows = [
                {"index": mid - 10, "date": klines[mid - 10]["date"], "price": min(x["low"] for x in klines[mid - 15 : mid - 5])},
                {"index": mid, "date": klines[mid]["date"], "price": min(x["low"] for x in klines[mid - 5 : n - 2])},
            ]

        last_sh = swing_highs[-1]["price"]
        prev_sh = swing_highs[-2]["price"]
        last_sl = swing_lows[-1]["price"]
        prev_sl = swing_lows[-2]["price"]

        # ---------------------------------------------------------------------
        # 2. Market Structure (HH/HL vs LH/LL, BOS, CHoCH, 2B Spring / Upthrust)
        # ---------------------------------------------------------------------
        pa_score = 50
        bullish_pa_signals: List[str] = []
        bearish_pa_signals: List[str] = []

        is_hh = last_sh > prev_sh * 1.002
        is_hl = last_sl > prev_sl * 1.002
        is_lh = last_sh < prev_sh * 0.998
        is_ll = last_sl < prev_sl * 0.998

        if is_hh and is_hl:
            market_structure = "HH + HL 标准多头趋势结构 (更高高点 + 更高低点)"
            always_in = "Always-In Long (多头主导市场)"
            pa_score += 14
            bullish_pa_signals.append(
                f"市场结构呈 HH+HL 多头推进（波段低点由 {prev_sl} 抬升至 {last_sl}，波段高点达 {last_sh}）"
            )
        elif is_lh and is_ll:
            market_structure = "LH + LL 空头下降结构 (更低高点 + 更低低点)"
            always_in = "Always-In Short (空头主导，反弹受阻)"
            pa_score -= 14
            bearish_pa_signals.append(
                f"市场结构呈 LH+LL 重心下移（波段高点由 {prev_sh} 降至 {last_sh}），需等待右侧结构破坏信号"
            )
        elif is_hl and not is_hh:
            market_structure = "收敛三角形 / 蓄势结构 (HL 低点抬高，测试上方颈线)"
            always_in = "偏多蓄势 (Bullish Accumulation)"
            pa_score += 6
            bullish_pa_signals.append(f"波段低点持续抬高（{prev_sl} -> {last_sl}），底部承接买盘扎实")
        else:
            market_structure = "宽幅震荡箱体 (Trading Range — 逢低买需求区、逢高卖供给区)"
            always_in = "双向交易市场 (Two-Sided Trading Range)"

        # Check BOS (Break of Structure) / CHoCH / 2B False Breakout (Spring / Upthrust)
        recent_3_high = max(x["high"] for x in klines[-3:])
        recent_3_low = min(x["low"] for x in klines[-3:])

        if cur["close"] > last_sh:
            if is_lh:
                structure_event = f"CHoCH 多头结构反转（收盘 {cur['close']} 强势突破前降低高点 {last_sh}）"
                pa_score += 15
                bullish_pa_signals.append(structure_event)
            else:
                structure_event = f"BOS 多头结构顺势突破（收盘站上前波段高点 {last_sh}）"
                pa_score += 13
                bullish_pa_signals.append(structure_event)
        elif recent_3_low < last_sl and cur["close"] > last_sl:
            structure_event = f"Wyckoff Spring / 2B 破底翻（假跌破前低 {last_sl} 清扫止损盘后迅速收回）"
            pa_score += 14
            bullish_pa_signals.append(
                f"出现经典【2B破底翻 / Spring 洗盘】形态：下探刺穿前波段低点 {last_sl} 猎取流动性后迅速拉回"
            )
        elif recent_3_high > last_sh and cur["close"] < last_sh * 0.992:
            structure_event = f"Upthrust / 2B 假突破（刺穿前高 {last_sh} 后未能站稳跌回箱体）"
            pa_score -= 11
            bearish_pa_signals.append(
                f"上方前高 {last_sh} 附近出现假突破（Upthrust）迹象，谨防短线多头陷阱"
            )
        elif cur["close"] < last_sl:
            structure_event = f"BOS 空头破位（收盘跌破近期关键波段低点 {last_sl}）"
            pa_score -= 13
            bearish_pa_signals.append(structure_event)
        else:
            structure_event = f"结构内运行（波段支撑 {last_sl} ~ 波段阻力 {last_sh}）"

        # ---------------------------------------------------------------------
        # 3. Al Brooks Market Cycle, Bar Overlap & H1/H2 Pullback Counting
        # ---------------------------------------------------------------------
        recent10 = klines[-10:]
        # Calculate bar overlap & trend bar strength
        trend_bull_bars = 0
        trend_bear_bars = 0
        doji_bars = 0
        overlap_count = 0

        for i, b in enumerate(recent10):
            rng_b = max(b["high"] - b["low"], 0.01)
            body = abs(b["close"] - b["open"])
            body_ratio = body / rng_b
            if body_ratio < 0.25:
                doji_bars += 1
            elif b["close"] > b["open"] and body_ratio >= 0.55:
                trend_bull_bars += 1
            elif b["close"] < b["open"] and body_ratio >= 0.55:
                trend_bear_bars += 1

            if i > 0:
                prev_b = recent10[i - 1]
                ov = max(0.0, min(b["high"], prev_b["high"]) - max(b["low"], prev_b["low"]))
                if ov / rng_b > 0.5:
                    overlap_count += 1

        # Micro-channel check (consecutive higher lows or lower highs)
        bull_micro_len = 0
        for i in range(n - 1, max(n - 8, 0), -1):
            if klines[i]["low"] >= klines[i - 1]["low"]:
                bull_micro_len += 1
            else:
                break

        if bull_micro_len >= 3:
            pa_score += 8
            bullish_pa_signals.append(
                f"形成 {bull_micro_len} 连K【多头微观通道 (Bull Micro-Channel)】，K线低点逐根抬高，买盘极其急迫"
            )

        # Al Brooks High 1 (H1) / High 2 (H2) Pullback Buy Setup Detection
        # In an uptrend/bullish bias, a pullback where bar's high is below prior bar's high,
        # followed by current bar breaking above prior bar's high = H1 or H2 entry trigger!
        # True Exponential Moving Average (EMA20) instead of SMA20 approximation
        k_ema = 2.0 / 21.0
        ema20_val = float(klines[0]["close"])
        for bar_x in klines[1:]:
            ema20_val = float(bar_x["close"]) * k_ema + ema20_val * (1.0 - k_ema)
        ema20_approx = ema20_val
        pullback_legs = 0
        in_pullback = False
        for i in range(n - 8, n - 1):
            if klines[i]["high"] < klines[i - 1]["high"]:
                if not in_pullback:
                    pullback_legs += 1
                    in_pullback = True
            else:
                in_pullback = False

        al_brooks_setup = "常态K线博弈（等待高胜率信号K线触发）"
        if cur["close"] >= ema20_approx * 0.985 and cur["high"] > prev["high"] and prev["high"] < prev2["high"]:
            if pullback_legs >= 2:
                al_brooks_setup = "🔥 Al Brooks【高2 (High 2 / H2)】两段式回撤顺势做多触发"
                pa_score += 12
                bullish_pa_signals.append(
                    f"触发 Al Brooks 经典【高2 (H2) 均线两段式回撤买点】：回踩20日均线({ema20_approx:.2f})后突破前K高点({prev['high']})"
                )
            else:
                al_brooks_setup = "✅ Al Brooks【高1 (High 1 / H1)】强势趋势首次回撤做多触发"
                pa_score += 8
                bullish_pa_signals.append(
                    f"触发 Al Brooks【高1 (H1) 顺势回撤买点】：回调不破均线支撑并向上突破信号K线高点({prev['high']})"
                )
        elif cur["close"] < ema20_approx and cur["low"] < prev["low"] and prev["low"] > prev2["low"]:
            al_brooks_setup = "⚠️ Al Brooks【低1/低2 (L1/L2)】空头回抽受阻信号"
            pa_score -= 8
            bearish_pa_signals.append("均线下方反弹受阻并跌破前K低点（L1/L2 空头延续结构）")

        if overlap_count >= 7 and doji_bars >= 3:
            brooks_cycle = "紧密交易区间 / 铁丝网形态 (Barb Wire / TTR — 避免在区间中部追涨杀跌)"
        elif trend_bull_bars >= 4 and overlap_count <= 4:
            brooks_cycle = "多头急速与通道期 (Bull Spike & Channel — 顺势回调低吸)"
        elif trend_bear_bars >= 4 and overlap_count <= 4:
            brooks_cycle = "空头急速与通道期 (Bear Spike & Channel — 避免盲目左侧接飞刀)"
        else:
            brooks_cycle = "宽幅通道与震荡轮动期 (Broad Channel / Trading Range)"

        # ---------------------------------------------------------------------
        # 4. Naked Candlestick Patterns (Pin Bar, Engulfing, Inside Bar, Fakey, Marubozu)
        # ---------------------------------------------------------------------
        bar_patterns: List[Dict[str, Any]] = []
        for idx in range(n - 5, n):
            b = klines[idx]
            p = klines[idx - 1]
            rng = max(b["high"] - b["low"], 0.001)
            body = abs(b["close"] - b["open"])
            upper_wick = b["high"] - max(b["open"], b["close"])
            lower_wick = min(b["open"], b["close"]) - b["low"]
            is_last = idx == n - 1

            # 1) Bullish Pin Bar (Hammer / 尾盘长下影拒绝低价)
            if lower_wick >= max(body * 1.8, rng * 0.55) and upper_wick <= rng * 0.25:
                bar_patterns.append({
                    "date": b["date"],
                    "name": "看涨 Pin Bar (锤子线/下方强承接拒绝)",
                    "bias": "bullish",
                    "price": b["low"],
                })
                if is_last or idx == n - 2:
                    pa_score += 9
                    bullish_pa_signals.append(
                        f"{b['date']} 出现【看涨 Pin Bar 长下影拒绝线】（下探 {b['low']} 获机构买盘强力托举收回）"
                    )

            # 2) Bearish Pin Bar (Shooting Star / 长上影供给抛压)
            elif upper_wick >= max(body * 1.8, rng * 0.55) and lower_wick <= rng * 0.25:
                bar_patterns.append({
                    "date": b["date"],
                    "name": "看跌 Pin Bar (射击之星/上方强抛压拒绝)",
                    "bias": "bearish",
                    "price": b["high"],
                })
                if is_last or idx == n - 2:
                    pa_score -= 8
                    bearish_pa_signals.append(
                        f"{b['date']} 出现【看跌 Pin Bar 长上影线】（上攻 {b['high']} 遇阻回落，上方供给抛压较重）"
                    )

            # 3) Bullish Engulfing (看涨吞没外包阳线)
            if (
                b["close"] > b["open"]
                and p["close"] < p["open"]
                and b["close"] >= p["open"]
                and b["open"] <= p["close"]
                and body >= abs(p["close"] - p["open"]) * 1.05
            ):
                bar_patterns.append({
                    "date": b["date"],
                    "name": "看涨吞没形态 (Bullish Engulfing 阳包阴)",
                    "bias": "bullish",
                    "price": b["close"],
                })
                if is_last or idx == n - 2:
                    pa_score += 10
                    bullish_pa_signals.append(
                        f"{b['date']} 形成【看涨吞没 (阳包阴)】强势反转K线，多头完全反包前日空头失地"
                    )

            # 4) Bearish Engulfing (看跌吞没外包阴线)
            elif (
                b["close"] < b["open"]
                and p["close"] > p["open"]
                and b["open"] >= p["close"]
                and b["close"] <= p["open"]
                and body >= abs(p["close"] - p["open"]) * 1.05
            ):
                bar_patterns.append({
                    "date": b["date"],
                    "name": "看跌吞没形态 (Bearish Engulfing 阴包阳)",
                    "bias": "bearish",
                    "price": b["close"],
                })
                if is_last or idx == n - 2:
                    pa_score -= 10
                    bearish_pa_signals.append(
                        f"{b['date']} 形成【看跌吞没 (阴包阳)】K线，短线空头反扑动能较强"
                    )

            # 5) Inside Bar (孕线收敛)
            if b["high"] <= p["high"] and b["low"] >= p["low"]:
                bar_patterns.append({
                    "date": b["date"],
                    "name": f"Inside Bar 孕线收敛 (母线区间 {p['low']}~{p['high']})",
                    "bias": "neutral",
                    "price": b["close"],
                })

            # 6) Strong Bull Trend Bar (Marubozu 大阳趋势柱)
            if b["close"] > b["open"] and (body / rng) >= 0.76 and b["change_pct"] >= 2.2:
                bar_patterns.append({
                    "date": b["date"],
                    "name": f"多头强趋势柱 (Bull Trend Bar +{b['change_pct']}%)",
                    "bias": "bullish",
                    "price": b["close"],
                })
                if is_last:
                    pa_score += 8
                    bullish_pa_signals.append(
                        f"最新K线为实体饱满的【多头强趋势柱 (Bull Spike)】，收盘逼近全天最高价 {b['high']}"
                    )

        # ---------------------------------------------------------------------
        # 5. Supply & Demand Zones (机构供需区 / 订单块 Order Blocks) & FVG (失衡缺口)
        # ---------------------------------------------------------------------
        # Find strong bullish impulse bar in last 35 bars to locate Demand Zone (Order Block)
        demand_zone_low = round(last_sl * 0.99, 2)
        demand_zone_high = round(last_sl * 1.012, 2)
        for i in range(n - 2, max(n - 35, 2), -1):
            b = klines[i]
            if b["change_pct"] >= 2.5 and b["close"] > b["open"]:
                base_bar = klines[i - 1]
                if base_bar["low"] < cur["close"]:
                    demand_zone_low = round(min(base_bar["low"], b["low"]), 2)
                    demand_zone_high = round(max(base_bar["open"], base_bar["close"]), 2)
                    if demand_zone_high > demand_zone_low:
                        break

        # Find Supply Zone near recent swing high or bearish breakdown origin
        supply_zone_low = round(last_sh * 0.988, 2)
        supply_zone_high = round(last_sh * 1.01, 2)
        for i in range(n - 2, max(n - 35, 2), -1):
            b = klines[i]
            if b["change_pct"] <= -2.5 and b["close"] < b["open"]:
                top_bar = klines[i - 1]
                if top_bar["high"] > cur["close"]:
                    supply_zone_low = round(min(top_bar["open"], top_bar["close"]), 2)
                    supply_zone_high = round(max(top_bar["high"], b["high"]), 2)
                    if supply_zone_high > supply_zone_low:
                        break

        # Check Fair Value Gap (FVG / 三K线失衡缺口: Bar[i-2].high < Bar[i].low)
        fvg_list: List[str] = []
        for i in range(max(2, n - 20), n):
            if klines[i]["low"] > klines[i - 2]["high"] * 1.002:
                gap_low = klines[i - 2]["high"]
                gap_high = klines[i]["low"]
                # Check if still unmitigated
                subsequent_min = min(x["low"] for x in klines[i:])
                if subsequent_min >= gap_low:
                    fvg_list.append(f"多头FVG失衡缺口支撑 ({gap_low:.2f} ~ {gap_high:.2f} 元, {klines[i]['date']})")

        if fvg_list:
            pa_score += 5
            bullish_pa_signals.append(f"下方存在未完全回补的【{fvg_list[-1]}】，构成强磁吸支撑")

        # Check if current price is testing Demand Zone right now
        if demand_zone_low * 0.99 <= cur["close"] <= demand_zone_high * 1.025 and cur["close"] >= cur["open"]:
            pa_score += 8
            bullish_pa_signals.append(
                f"股价回踩机构【需求区 / 多头订单块 ({demand_zone_low}~{demand_zone_high}元)】获得买盘响应，盈亏比极佳"
            )

        pa_score = max(18, min(96, int(round(pa_score))))

        if pa_score >= 75:
            pa_rating = "PA多头强势 (Strong Bullish Price Action)"
        elif pa_score >= 60:
            pa_rating = "PA偏多结构 (Bullish Structure / Pullback Buy)"
        elif pa_score >= 45:
            pa_rating = "PA区间震荡 (Trading Range / Wait for Breakout)"
        else:
            pa_rating = "PA空头受压 (Bearish Structure / Supply Dominant)"

        return {
            "pa_score": pa_score,
            "pa_rating": pa_rating,
            "market_structure": market_structure,
            "always_in_direction": always_in,
            "structure_event": structure_event,
            "brooks_cycle": brooks_cycle,
            "al_brooks_setup": al_brooks_setup,
            "bar_stats_10d": {
                "bull_trend_bars": trend_bull_bars,
                "bear_trend_bars": trend_bear_bars,
                "doji_bars": doji_bars,
                "overlap_bars": overlap_count,
                "bull_micro_channel_len": bull_micro_len,
            },
            "swing_levels": {
                "last_swing_high": round(last_sh, 2),
                "prev_swing_high": round(prev_sh, 2),
                "last_swing_low": round(last_sl, 2),
                "prev_swing_low": round(prev_sl, 2),
            },
            "zones": {
                "demand_zone": [demand_zone_low, demand_zone_high],
                "demand_zone_str": f"{demand_zone_low} ~ {demand_zone_high} 元",
                "supply_zone": [supply_zone_low, supply_zone_high],
                "supply_zone_str": f"{supply_zone_low} ~ {supply_zone_high} 元",
                "bullish_fvgs": fvg_list[-2:] if fvg_list else ["近期无明显未回补FVG跳空缺口"],
            },
            "recent_bar_patterns": bar_patterns[-4:] if bar_patterns else [
                {"date": cur["date"], "name": "标准震荡K线 (等待Pin Bar或吞没信号)", "bias": "neutral", "price": cur["close"]}
            ],
            "bullish_pa_signals": bullish_pa_signals or ["价格处于震荡结构内部，建议等待回踩需求区或出现看涨Pin Bar/高2信号"],
            "bearish_pa_signals": bearish_pa_signals or ["多头结构保持完整，留意上方波段高点供给区阻力反应"],
        }
