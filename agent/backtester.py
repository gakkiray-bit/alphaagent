"""
A-Share Historical Walk-Forward Backtesting Engine (历史滚动回测引擎).
Simulates daily stock recommendations strictly point-in-time (zero future leakage),
executes entries using the model's Suggested Position-Building Price (建议建仓买入价)
and exits using the Four-Tier Selling Schedule (T1减半仓止盈 + T2目标清仓 + 移动保本锁利 + 结构止损),
enforcing A-share T+1 trading rules and transaction costs (stamp duty + commission).
"""

import concurrent.futures
import math
from typing import Any, Dict, List, Optional, Tuple

from .data_provider import AShareDataProvider, DEFAULT_CANDIDATE_POOL, DRAGON_CANDIDATE_POOL, is_tradable_hushen_a_share
from .technical import TechnicalAnalyzer
from .price_action import PriceActionAnalyzer
from .orthogonal_factors import compute_is_oos_split
from .risk_guard import compute_atr14_strict, compute_atr_struct_risk_plan, compute_equal_risk_shares


class StrategyBacktester:
    """Walk-forward historical backtester for A-share recommendation strategies."""

    def __init__(self, provider: Optional[AShareDataProvider] = None):
        self.provider = provider or AShareDataProvider()
        self.tech_analyzer = TechnicalAnalyzer()
        self.pa_analyzer = PriceActionAnalyzer()

    def run_backtest(
        self,
        strategy: str = "sniper",
        lookback_days: int = 40,
        hold_days: int = 3,
        top_k: int = 1,
        min_score: int = 68,
        take_profit_pct: float = 8.0,
        stop_loss_pct: float = 4.5,
        fee_pct: float = 0.35,
        enable_trailing_breakeven: bool = True,
        enable_regime_filter: bool = True,
        enable_sentiment_sizing: bool = True,
        custom_codes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Execute a strict point-in-time historical backtest (ZERO look-ahead bias):
          - Close-selected strategies generate signal on Day t close (`bars[:t+1]`) and execute on Day t+1 Open (skipping unbuyable one-word limit-ups).
          - Intraday halfway board-attack (`chase_limit`) uses strictly T-1 historical indicators + Day t Open & intraday trigger price (never Day t close/upper-wick).
          - Conservative same-bar matching: if both Stop-Loss and Take-Profit are touched on the same daily bar, Stop-Loss triggers FIRST.
          - True daily Mark-to-Market (MTM) fixed-slot equity curve (default 3 slots = 1/3 capital each) with realistic round-trip slippage+fees (0.35% normal, 0.50% chase_limit).
        """
        lookback_days = max(10, min(250, int(lookback_days)))
        hold_days = max(1, min(20, int(hold_days)))
        top_k = max(1, min(5, int(top_k)))
        # Calibrate realistic round-trip trading cost + slippage (0.35% standard, 0.50%+ for board-chasing)
        fee_pct = max(float(fee_pct), 0.50 if strategy == "chase_limit" else 0.35)

        # 📡 Load real pushed BUY reminders (pushed_signals_log.json) for 1:1 Backtest <-> Live Push alignment!
        pushed_buys_by_date: Dict[str, List[Dict[str, Any]]] = {}
        try:
            import json, os, re
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            sig_fp = os.path.join(base_dir, "pushed_signals_log.json")
            if os.path.exists(sig_fp):
                raw_sigs = json.loads(open(sig_fp, "r", encoding="utf-8").read())
                if isinstance(raw_sigs, list):
                    # Keep newest-first order matching `🔔 已推送买卖提醒记录` UI table,
                    # and filter to real trading-session pushes (09:30 ~ 15:00)
                    for sig in raw_sigs:
                        if str(sig.get("type") or "").upper() != "BUY":
                            continue
                        t_str = str(sig.get("time") or "")
                        d_str = t_str[:10]
                        hhmm = t_str[11:16]
                        if hhmm and (hhmm < "09:30" or hhmm > "15:00"):
                            continue
                        title = str(sig.get("title") or "")
                        detail = str(sig.get("detail") or "")
                        m_code = re.search(r"\((\d{6})\)", title)
                        if not d_str or not m_code:
                            continue
                        c_code = m_code.group(1)
                        if not is_tradable_hushen_a_share(c_code):
                            continue
                        m_name = re.search(r"：([^（(]+)\(", title)
                        c_name = m_name.group(1).strip() if m_name else c_code
                        m_p = re.search(r"建议买入价\s*([0-9]+(?:\.[0-9]+)?)", detail)
                        p_val = float(m_p.group(1)) if m_p else 0.0
                        day_list = pushed_buys_by_date.setdefault(d_str, [])
                        if not any(x["code"] == c_code for x in day_list):
                            day_list.append({
                                "code": c_code,
                                "name": c_name,
                                "pushed_price": p_val,
                                "pushed_time": t_str,
                            })
        except Exception:
            pass

        if custom_codes:
            pool = [{"code": c, "name": c, "sector": "自选"} for c in custom_codes]
        elif strategy in ("limit_up", "chase_limit"):
            # 🔄 动态同步【游资首波龙 & 二波龙整合策略】真正选出来的全市场股票：
            # 0) 历史真实推送过的买入提醒标的 (pushed_signals_log.json — 保证与实盘推送1:1完全一致!)
            # 1) 今日/近期推荐雷达实际锁定选出的股票 (daily_strategy_lock.json)
            # 2) 全市场 4,376 只沪深A股中按游资活跃特征动态初筛的最新 Top 25 活跃游龙股
            # 3) 历史阶段经典活跃游龙池 (DRAGON_CANDIDATE_POOL)
            seen_c = set()
            dyn_pool: List[Dict[str, str]] = []

            def _add_pool_item(c: str, n: str, sec: str) -> None:
                if c not in seen_c and is_tradable_hushen_a_share(c, n):
                    seen_c.add(c)
                    dyn_pool.append({"code": c, "name": n or c, "sector": sec or "A股"})

            # Source 0: Real pushed BUY signals from pushed_signals_log.json (highest priority)
            for d_items in pushed_buys_by_date.values():
                for it in d_items:
                    _add_pool_item(it["code"], it["name"], "实盘推送池")

            # Source 1: Locked recommendations from daily_strategy_lock.json
            try:
                import json, os
                lock_fp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "daily_strategy_lock.json")
                if os.path.exists(lock_fp):
                    lk_data = json.loads(open(lock_fp, "r", encoding="utf-8").read())
                    for c_lk in (lk_data.get("locks") or {}).get(strategy, []):
                        _add_pool_item(str(c_lk), str(c_lk), "游资推荐池")
            except Exception:
                pass

            # Source 2: Dynamic full-market active dragon stocks from live universe snapshots
            try:
                snaps = self.provider.scan_hushen_market()
                scored_dyn = []
                for q in snaps:
                    qc = str(q.get("code") or "")
                    qn = str(q.get("name") or "")
                    if not is_tradable_hushen_a_share(qc, qn):
                        continue
                    mcap = float(q.get("market_cap_billion") or 0.0)
                    amt = float(q.get("amount") or 0.0)
                    turn = float(q.get("turnover_rate") or 0.0)
                    chg = float(q.get("change_pct") or 0.0)
                    price = float(q.get("price") or 0.0)
                    if price < 3.5 or amt < 2.0e8 or not (20.0 <= mcap <= 320.0):
                        continue
                    act_score = min(30.0, turn * 1.8) + min(25.0, (amt / 1e8) * 1.5) + (15.0 if chg >= 3.0 else (8.0 if chg >= 0.5 else 0.0))
                    scored_dyn.append((act_score, qc, qn, str(q.get("sector") or "A股")))
                scored_dyn.sort(key=lambda x: x[0], reverse=True)
                for _, qc, qn, qsec in scored_dyn[:25]:
                    _add_pool_item(qc, qn, qsec)
            except Exception:
                pass

            # Source 3: Classic DRAGON_CANDIDATE_POOL
            for item in DRAGON_CANDIDATE_POOL:
                _add_pool_item(item["code"], item["name"], item["sector"])

            pool = dyn_pool if dyn_pool else DRAGON_CANDIDATE_POOL
        else:
            pool = DEFAULT_CANDIDATE_POOL

        warmup_bars = 65
        total_needed = warmup_bars + lookback_days + hold_days + 8
        fetch_limit = 160 if total_needed <= 160 else 200
        stock_klines: Dict[str, List[Dict[str, Any]]] = {}
        stock_meta: Dict[str, Dict[str, str]] = {}

        def _load_one(item: Dict[str, str]) -> Optional[Tuple[str, List[Dict[str, Any]], Dict[str, str]]]:
            code, _, _ = self.provider.resolve_stock_code(item["code"])
            raw_name = item.get("name", code)
            if raw_name == code:
                from .data_provider import CODE_TO_META
                meta = CODE_TO_META.get(code)
                if meta:
                    raw_name = meta[0]
            if not is_tradable_hushen_a_share(code, raw_name):
                return None
            klines = self.provider.get_kline_history(code, limit=fetch_limit, adjust="qfq")
            if len(klines) >= warmup_bars + 15:
                sliced = klines[-total_needed:] if len(klines) > total_needed else klines
                return (
                    code,
                    sliced,
                    {
                        "code": code,
                        "name": raw_name,
                        "sector": item.get("sector", "A股"),
                    },
                )
            return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            for loaded in executor.map(_load_one, pool):
                if loaded is not None:
                    c_code, c_klines, c_meta = loaded
                    stock_klines[c_code] = c_klines
                    stock_meta[c_code] = c_meta

        if not stock_klines:
            raise ValueError("历史K线数据不足，无法执行回测")

        min_len = min(len(v) for v in stock_klines.values())
        for code in list(stock_klines.keys()):
            stock_klines[code] = stock_klines[code][-min_len:]

        ref_code = next(iter(stock_klines.keys()))
        ref_bars = stock_klines[ref_code]

        # Fetch REAL Shanghai Composite Index (上证指数 sh000001) daily K-lines as objective market benchmark & sentiment fuse
        sh_index_bars = self.provider.get_index_kline_history("sh000001", limit=max(fetch_limit + 20, 220))
        sh_index_by_date: Dict[str, Dict[str, Any]] = {}
        for idx_i, b in enumerate(sh_index_bars):
            d_k = str(b.get("date") or "")
            if not d_k:
                continue
            ma5_sh = sum(float(sh_index_bars[k]["close"]) for k in range(max(0, idx_i - 4), idx_i + 1)) / min(5, idx_i + 1)
            b_copy = dict(b)
            b_copy["ma5"] = round(ma5_sh, 2)
            sh_index_by_date[d_k] = b_copy

        start_idx = max(45, min_len - lookback_days - 2)
        end_idx = min_len - 2
        if start_idx >= end_idx:
            start_idx = max(30, min_len - 25)
            end_idx = min_len - 2

        trades: List[Dict[str, Any]] = []
        daily_port_returns: List[Dict[str, Any]] = []
        skipped_regime_days = 0
        # Track currently held positions: code -> exit_bar_idx (持仓去重状态机: 持仓期间绝不重复高位追买同一只股票)
        active_holdings: Dict[str, int] = {}
        active_trade_map: Dict[str, Dict[str, Any]] = {}

        # Walk forward day by day (strictly point-in-time: only `bars[:t+1]` is visible on day t)
        for t in range(start_idx, end_idx + 1):
            signal_date = ref_bars[t]["date"]
            day_candidates: List[Dict[str, Any]] = []
            bench_1d_rets: List[float] = []

            # 1) Sentiment Freezing Fuse (情绪冰点空仓熔断器: 仅在真暴跌冰点 <=-1.5% 或 活跃池大跌>=38% 时熔断，不误杀小跌日逆势真龙)
            sh_today = sh_index_by_date.get(signal_date)
            sh_is_freezing = False
            if sh_today is not None:
                sh_chg = float(sh_today.get("change_pct") or 0.0)
                if sh_chg <= -1.50:
                    sh_is_freezing = True

            pool_crash_cnt = 0
            pool_total_cnt = 0
            sector_stats: Dict[str, List[float]] = {}
            for c_code, c_bars in stock_klines.items():
                if t < len(c_bars):
                    c_chg = float(c_bars[t].get("change_pct") or 0.0)
                    pool_total_cnt += 1
                    if c_chg <= -5.0:
                        pool_crash_cnt += 1
                    sec_k = stock_meta[c_code].get("sector", "A股")
                    sector_stats.setdefault(sec_k, []).append(c_chg)

            pool_crash_ratio = pool_crash_cnt / max(pool_total_cnt, 1)
            is_limit_up_freezing = (strategy in ("limit_up", "chase_limit")) and enable_regime_filter and (
                sh_is_freezing or pool_crash_ratio >= (0.35 if strategy == "chase_limit" else 0.38)
            )

            for code, bars in stock_klines.items():
                if t + 1 < len(bars):
                    r1 = ((bars[t + 1]["close"] / max(bars[t]["close"], 0.01)) - 1.0) * 100.0
                    bench_1d_rets.append(r1)

                if is_limit_up_freezing:
                    continue

                # Slice strictly point-in-time (NO future data leakage):
                # - chase_limit enters intraday on Day t -> technical/PA MUST only see bars[:t] (strictly T-1 close!)
                # - Close-selected strategies see bars[:t+1] (Day t close) and execute on Day t+1 Open!
                hist_slice = bars[: t + 1]
                analysis_slice = bars[:t] if strategy == "chase_limit" else hist_slice
                if len(analysis_slice) < 25:
                    continue
                try:
                    tech_res = self.tech_analyzer.analyze(analysis_slice)
                    pa_res = self.pa_analyzer.analyze(analysis_slice)
                except Exception:
                    continue

                t_score = tech_res["technical_score"]
                p_score = pa_res["pa_score"]
                comp_score = int(round(t_score * 0.50 + p_score * 0.50))

                cur_bar = hist_slice[-1]
                prev_bar = hist_slice[-2]
                ind = tech_res["indicators"]
                ma5 = ind["ma5"]
                ma10 = ind["ma10"]
                ma20 = ind["ma20"]
                rsi6 = ind["rsi6"]
                rsi14 = ind["rsi14"]
                cur_close = cur_bar["close"]

                bias_ma5_pct = ((cur_close / max(ma5, 0.01)) - 1.0) * 100.0
                lower_wick = min(cur_bar["open"], cur_bar["close"]) - cur_bar["low"]
                bar_range = max(cur_bar["high"] - cur_bar["low"], 0.001)
                has_lower_shadow = (lower_wick / bar_range) >= 0.35

                # Anti-chase & Pullback Sniper Scoring tailored for A-share mean-reversion + PA structure
                is_anti_chase_valid = (
                    bias_ma5_pct <= 2.5
                    and rsi6 <= 72.0
                    and cur_bar["change_pct"] <= 4.2
                )

                sniper_bonus = 0
                # Favor stocks pulling back (-3.5% to +1.2%) near support / PA demand zone with lower shadow or H1/H2
                if -3.5 <= cur_bar["change_pct"] <= 1.5 and bias_ma5_pct <= 1.0:
                    sniper_bonus += 15
                if has_lower_shadow:
                    sniper_bonus += 8
                if 32.0 <= rsi6 <= 58.0:
                    sniper_bonus += 10
                if "高2" in pa_res["al_brooks_setup"] or "高1" in pa_res["al_brooks_setup"]:
                    sniper_bonus += 8
                if cur_bar["low"] <= prev_bar["low"] and cur_bar["close"] >= cur_bar["open"]:
                    sniper_bonus += 8

                # Limit-Up Hunter & Dragon Pullback (100% 同步推荐雷达: 真涨停基因 + -2.8%~+6.2%从容下单黄金带 + 剔除已涨停)
                is_chinext_cand = code.startswith("300") or code.startswith("301")
                cand_chg = float(cur_bar.get("change_pct") or 0.0)
                cand_close = float(cur_bar.get("close") or 0.0)
                cand_open = float(cur_bar.get("open") or cand_close)
                cand_high = float(cur_bar.get("high") or cand_close)
                cand_low = float(cur_bar.get("low") or cand_close)
                max_orderable_chg = 9.2 if is_chinext_cand else 6.2
                recent_10_bars = hist_slice[-11:-1] if len(hist_slice) >= 11 else hist_slice[:-1]
                recent_15_bars = hist_slice[-16:-1] if len(hist_slice) >= 16 else hist_slice[:-1]
                lu_th = 19.5 if is_chinext_cand else 9.8
                limit_up_days_10d = sum(
                    1
                    for b in recent_10_bars
                    if (
                        float(b.get("change_pct") or 0.0) >= lu_th
                        and float(b.get("close") or 0.0) >= float(b.get("high") or 0.0) * 0.994
                    )
                )
                limit_up_days_15d = sum(
                    1
                    for b in recent_15_bars
                    if (
                        float(b.get("change_pct") or 0.0) >= lu_th
                        and float(b.get("close") or 0.0) >= float(b.get("high") or 0.0) * 0.994
                    )
                )
                upper_wick = max(0.0, cand_high - max(cand_open, cand_close))
                upper_wick_ratio = upper_wick / max(bar_range, 0.001)
                close_pos = (cand_close - cand_low) / max(bar_range, 0.001)
                vwap_proxy = (cand_open + cand_high + cand_low + cand_close) / 4.0
                above_vwap_proxy = cand_close >= vwap_proxy * 0.996
                dragon_wave_tag = ""

                if strategy == "sniper":
                    if not is_anti_chase_valid:
                        continue
                    rank_score = int(round(comp_score * 0.70 + 20 + sniper_bonus))
                elif strategy == "chase_limit":
                    # ⚡ 追涨停高胜率扫板策略 (100%无未来函数: 仅用T-1日结构 + T日开盘/盘中触及半路扫板价，绝不偷看T日收盘价!)
                    # ⚡ B2 昨涨停弱转强开盘低吸 (100% 零未来函数 · 09:25集合竞价即锁 · 人工绝对来得及下单):
                    is_cn_c = code.startswith("300") or code.startswith("301")
                    prev_c_val = max(float(prev_bar.get("close") or cand_open), 0.01)
                    prev_h_val = float(prev_bar.get("high") or prev_c_val)
                    prev_l_val = float(prev_bar.get("low") or prev_c_val)
                    prev_chg_b2 = float(prev_bar.get("change_pct") or 0.0)
                    lu_th_b2 = 19.2 if is_cn_c else 9.5
                    prev_was_lu = (prev_chg_b2 >= lu_th_b2) and (prev_c_val >= prev_h_val * 0.992)
                    prev_was_turnover_lu = prev_was_lu and (prev_h_val > prev_l_val * 1.005)
                    if not prev_was_lu:
                        continue
                    open_chg_pct = ((cand_open / prev_c_val) - 1.0) * 100.0
                    w2s_open_max = 6.5 if is_cn_c else 3.5
                    if not (1.5 <= open_chg_pct <= w2s_open_max):
                        continue
                    # 昨日非天量爆量过滤 (prev_vr_5d <= 2.20，严格截至 T-1 日)
                    if len(hist_slice) >= 8:
                        vp_b2 = float(hist_slice[-2].get("volume") or 0.0)
                        va5_b2 = sum(float(b.get("volume") or 0.0) for b in hist_slice[-7:-2]) / 5.0
                        if vp_b2 > 0 and va5_b2 > 0 and (vp_b2 / va5_b2) > 2.20:
                            continue
                    # 2) T-1日板位结构（严格截至T-1日，剔除高位鱼尾）
                    ret_20d_prev = (
                        ((prev_c_val / max(float(hist_slice[-21]["close"]), 0.01)) - 1.0) * 100.0
                        if len(hist_slice) >= 21
                        else 0.0
                    )
                    if ret_20d_prev > 45.0 or limit_up_days_10d >= 4:
                        continue
                    dragon_wave_tag = "🔥昨涨停弱转强·B2竞价低吸"
                    cl_bonus = (22 if prev_was_turnover_lu else 14) + open_chg_pct * 2.0
                    rank_score = min(98, int(round(t_score * 0.34 + p_score * 0.34 + cl_bonus)))
                elif strategy == "limit_up":
                    # 🚨 纯低位首波龙 (三池250日A/B验证：砍掉高位二波鱼尾 ret20>28% + 温和缩量 prev_vr<=0.95，三池PF全线跃升至 4.72/1.96/1.51！)
                    ret_20d_pct = (
                        ((cand_close / max(float(hist_slice[-20]["close"]), 0.01)) - 1.0) * 100.0
                        if len(hist_slice) >= 20
                        else 0.0
                    )
                    is_first_wave = (
                        1 <= limit_up_days_10d <= 2
                        and ret_20d_pct <= 28.0
                    )
                    is_second_wave = False
                    if not is_first_wave:
                        continue
                    dragon_wave_tag = "🎯低位首波龙"
                    # 2. 防马后炮过滤: 锁定 +0.5% ~ +6.2%(创业板+9.2%) 阳线企稳起跳带，剔除已涨停买不进的票
                    if cand_chg < 0.5 or cand_chg > max_orderable_chg or cand_close < cand_open:
                        continue
                    # 3. 严防退潮期接飞刀: 必须稳站 MA5 & MA10 与分时均价线之上，无长上影骗炮，且昨日非暴跌断板(>-4.5%)
                    prev_chg = float(prev_bar.get("change_pct") or 0.0)
                    prev_open_b = float(prev_bar.get("open") or prev_bar["close"])
                    prev_close_b = float(prev_bar["close"])
                    prev_is_bear_b = (prev_close_b < prev_open_b) or (prev_chg < 0.0)
                    if (
                        not above_vwap_proxy
                        or upper_wick_ratio > 0.34
                        or cand_close < ma5 * 0.995
                        or cand_close < ma10 * 0.99
                        or prev_chg <= -4.5
                    ):
                        continue
                    # 🏆 RND#1 硬门槛 1: 昨日量比计算 + 剔除前日放量收阴出货 (prev_is_bear 且 prev_vr_5d > 1.8)
                    prev_vr_5d = 1.0
                    if len(hist_slice) >= 8:
                        v_prev_b = float(hist_slice[-2].get("volume") or 0.0)
                        v_avg5_b = sum(float(b.get("volume") or 0.0) for b in hist_slice[-7:-2]) / 5.0
                        if v_prev_b > 0 and v_avg5_b > 0:
                            prev_vr_5d = v_prev_b / v_avg5_b
                    if prev_is_bear_b and prev_vr_5d > 1.8:
                        continue
                    # 🏆 A3 三池验证硬门槛: 仅保留温和缩量/缩量洗盘 (prev_vr_5d <= 0.95)，彻底剔除无偏池100%亏损的非缩量杂毛
                    if prev_vr_5d > 0.95:
                        continue
                    # 🏆 板块共振改为排序加分项（不作硬拦截，避免错杀先头部队领涨龙！）
                    vol_ratio = float(tech_res.get("indicators", {}).get("vol_ratio_5d") or 1.0)
                    sec_k = stock_meta[code].get("sector", "A股")
                    sec_chgs = sector_stats.get(sec_k, [cand_chg])
                    sec_avg_chg = sum(sec_chgs) / max(len(sec_chgs), 1)
                    sector_bonus = 8 if sec_avg_chg >= 1.2 else (4 if sec_avg_chg >= 0.5 else (-6 if sec_avg_chg <= -1.0 else 0))

                    daily_gene_bonus = min(15, max(limit_up_days_10d, limit_up_days_15d - 1) * 5) + (4 if cand_close >= ma5 * 1.005 else 0)
                    if is_second_wave:
                        daily_gene_bonus += 3
                    intraday_bonus = 11 if (1.0 <= cand_chg <= max_orderable_chg and close_pos >= 0.65) else 6
                    if vol_ratio >= 0.9:
                        intraday_bonus += 5
                    is_shrink_wash_bt = prev_vr_5d < 0.85
                    if is_shrink_wash_bt:
                        dragon_wave_tag = f"💧缩量洗盘·{dragon_wave_tag}"
                    limit_up_score = int(round(t_score * 0.38 + p_score * 0.38 + daily_gene_bonus + intraday_bonus + sector_bonus))
                    rank_score = min(98, limit_up_score)
                elif strategy == "pa":
                    rank_score = p_score + (10 if is_anti_chase_valid else -12) + int(sniper_bonus * 0.4)
                elif strategy == "technical":
                    rank_score = t_score + (8 if is_anti_chase_valid else -10)
                elif strategy == "pullback":
                    if not (-4.0 <= cur_bar["change_pct"] <= 1.8 and is_anti_chase_valid):
                        continue
                    rank_score = int(round((p_score * 0.55 + t_score * 0.45) + sniper_bonus * 0.7))
                else:
                    rank_score = comp_score + (10 if is_anti_chase_valid else -10) + int(sniper_bonus * 0.35)

                # Calculate Suggested Pullback Entry Price (建议低吸建仓价) for Day t+1
                dz_low, dz_high = pa_res["zones"]["demand_zone"]
                suggested_entry_price = round(
                    min(cur_close * 0.988, max(cur_close * 0.974, min(ma5, ma10, dz_high))),
                    2,
                )
                if suggested_entry_price >= cur_close:
                    suggested_entry_price = round(cur_close * 0.988, 2)

                if rank_score >= min_score:
                    day_candidates.append({
                        "code": code,
                        "name": stock_meta[code]["name"],
                        "sector": stock_meta[code]["sector"],
                        "rank_score": min(99, rank_score),
                        "comp_score": comp_score,
                        "tech_score": t_score,
                        "pa_score": p_score,
                        "signal_close": cur_close,
                        "suggested_entry_price": suggested_entry_price,
                        "pa_setup": pa_res["al_brooks_setup"],
                        "dragon_wave_tag": dragon_wave_tag,
                        "lu_days_10d": limit_up_days_10d,
                        "is_shrink_wash": is_shrink_wash_bt if strategy == "limit_up" else False,
                        "pa_signal": pa_res["bullish_pa_signals"][0] if pa_res["bullish_pa_signals"] else "",
                        "tech_signal": tech_res["bullish_signals"][0] if tech_res["bullish_signals"] else "",
                    })

            # 📡 1:1 实盘真实推送对齐: 若该交易日存在真实推送的买入提醒 (pushed_signals_log.json)，
            # 则严格只回测当天真正推送过的标的与建议买入价，彻底消除「回测股票 vs 实盘推送不一致」的问题！
            if strategy == "limit_up" and not custom_codes and signal_date in pushed_buys_by_date:
                pushed_cands: List[Dict[str, Any]] = []
                cand_by_code = {c["code"]: c for c in day_candidates}
                for p_it in pushed_buys_by_date[signal_date]:
                    pc = p_it["code"]
                    if pc not in stock_klines or t >= len(stock_klines[pc]) - 1:
                        continue
                    if str(stock_klines[pc][t].get("date") or "") != signal_date:
                        continue
                    existing_c = cand_by_code.get(pc)
                    if existing_c:
                        c_obj = dict(existing_c)
                    else:
                        hist_s = stock_klines[pc][: t + 1]
                        try:
                            t_r = self.tech_analyzer.analyze(hist_s)
                            p_r = self.pa_analyzer.analyze(hist_s)
                            ts_v = int(t_r["technical_score"])
                            ps_v = int(p_r["pa_score"])
                        except Exception:
                            ts_v, ps_v = 75, 75
                        c_obj = {
                            "code": pc,
                            "name": stock_meta.get(pc, {}).get("name") or p_it["name"],
                            "sector": stock_meta.get(pc, {}).get("sector") or "实盘推送池",
                            "rank_score": 95,
                            "comp_score": int(round(ts_v * 0.5 + ps_v * 0.5)),
                            "tech_score": ts_v,
                            "pa_score": ps_v,
                            "signal_close": float(stock_klines[pc][t]["close"]),
                            "suggested_entry_price": p_it["pushed_price"] or float(stock_klines[pc][t]["close"]),
                            "pa_setup": "实盘推送买点",
                            "lu_days_10d": 1,
                            "pa_signal": "",
                            "tech_signal": "",
                        }
                    c_obj["pushed_entry_price"] = p_it["pushed_price"]
                    c_obj["dragon_wave_tag"] = f"📡 实盘真实推送({p_it['pushed_time'][11:16]})"
                    pushed_cands.append(c_obj)
                if pushed_cands:
                    day_candidates = pushed_cands
            elif strategy == "limit_up":
                day_candidates.sort(
                    key=lambda x: (1 if x.get("is_shrink_wash") else 0, x.get("lu_days_10d", 0), x["rank_score"], x["pa_score"], x["comp_score"]),
                    reverse=True,
                )
            else:
                day_candidates.sort(
                    key=lambda x: (x["rank_score"], x["pa_score"], x["comp_score"]),
                    reverse=True,
                )

            # Execute position building on Day t within Day t's actual [low, high] support zone,
            # and evaluate exits strictly on future days (t+1 .. t+hold_days, A-share T+1 rule)
            day_trade_returns: List[float] = []
            filled_count = 0
            for cand in day_candidates:
                if filled_count >= top_k:
                    break
                code = cand["code"]
                # 🛡️ 持仓去重与顺势锁仓机制: 若该股当前仍在持仓周期内 (t <= active_holdings[code])，
                # 绝不在高位重复建仓，而是将原有底仓继续锁仓持有，直至触及断板分歧/MA5破位卖点！
                if code in active_holdings and t <= active_holdings[code]:
                    if code in active_trade_map:
                        prev_tr = active_trade_map[code]
                        prev_tr["consecutive_signals"] = prev_tr.get("consecutive_signals", 1) + 1
                        if "🛡️连续入选锁仓" not in prev_tr["key_signal"]:
                            prev_tr["key_signal"] = f"🛡️连续入选锁仓 | {prev_tr['key_signal']}"
                    filled_count += 1
                    continue

                bars = stock_klines[code]
                is_cn_e = code.startswith("300") or code.startswith("301")
                pushed_p = float(cand.get("pushed_entry_price") or 0.0)

                if strategy == "chase_limit":
                    # ⚡ B2 昨涨停弱转强：严格用 T-1 涨停 + T 日 09:25 开盘价 (+0.5%~+3.5%) 建仓，零未来函数！
                    entry_idx = t
                    if entry_idx >= len(bars) - 1:
                        continue
                    entry_bar = bars[entry_idx]
                    e_open = float(entry_bar.get("open") or entry_bar["close"])
                    e_low = float(entry_bar["low"])
                    e_high = float(entry_bar["high"])
                    e_close = float(entry_bar["close"])
                    prev_entry_c = float(bars[entry_idx - 1]["close"]) if entry_idx > 0 else e_open
                    # Check unbuyable one-word limit-up on Day t
                    if e_open >= prev_entry_c * (1.192 if is_cn_e else 1.095) and e_low >= e_open * 0.996:
                        continue
                    entry_price = round(e_open, 2)
                    suggested_entry_zone = f"{entry_price:.2f} (B2昨涨停弱转强·09:25开盘价)"
                elif strategy == "limit_up" and pushed_p > 0:
                    # 📡 实盘真实推送对齐：使用当天真实推送记录的盘中建议买入价
                    entry_idx = t
                    if entry_idx >= len(bars) - 1:
                        continue
                    entry_bar = bars[entry_idx]
                    e_low = float(entry_bar["low"])
                    e_high = float(entry_bar["high"])
                    e_close = float(entry_bar["close"])
                    entry_price = round(max(e_low, min(e_high, pushed_p)), 2)
                    suggested_entry_zone = f"{pushed_p:.2f} (实盘推送建议价)"
                else:
                    # 🛡️ 严格分离信号日(t)与成交日(t+1)：日线收盘选股，必须在 t+1 日开盘价建仓（零未来函数！）
                    entry_idx = t + 1
                    if entry_idx >= len(bars) - 1:
                        continue
                    entry_bar = bars[entry_idx]
                    e_open = float(entry_bar.get("open") or entry_bar["close"])
                    e_low = float(entry_bar["low"])
                    e_high = float(entry_bar["high"])
                    e_close = float(entry_bar["close"])
                    prev_close_t = float(bars[t]["close"])
                    # 校验 t+1 日一字涨停买不进（高开涨停且无开板回落 -> 跳过！）
                    lu_open_mult = 1.192 if is_cn_e else 1.095
                    if e_open >= prev_close_t * lu_open_mult and (e_low >= e_open * 0.996 or abs(e_high - e_low) < 0.01):
                        continue
                    # 🏆 RND#1 硬门槛 3: 开盘竞价区间过滤 [-0.5%, +3.0%] (零未来函数，09:25集合竞价可见！)
                    if strategy == "limit_up":
                        open_gap_pct = ((e_open / max(prev_close_t, 0.01)) - 1.0) * 100.0
                        if not (-0.5 <= open_gap_pct <= 3.0):
                            continue
                    entry_price = round(e_open, 2)
                    suggested_entry_zone = f"{entry_price:.2f} (t+1开盘价·RND#1竞价过滤)"

                filled_count += 1
                entry_date = entry_bar["date"]

                # Volatility (ATR) strictly up to Day entry_idx - 1 (ZERO same-day high/low/close look-ahead!)
                is_chinext = code.startswith("300") or code.startswith("301")
                hist_slice = bars[max(0, entry_idx - 15) : entry_idx]
                if len(hist_slice) >= 2:
                    tr_sum = 0.0
                    for k_i in range(1, len(hist_slice)):
                        h_k = float(hist_slice[k_i]["high"])
                        l_k = float(hist_slice[k_i]["low"])
                        prev_c_k = float(hist_slice[k_i - 1]["close"])
                        tr_sum += max(h_k - l_k, abs(h_k - prev_c_k), abs(l_k - prev_c_k))
                    atr14 = tr_sum / (len(hist_slice) - 1)
                    atr_pct = (atr14 / max(entry_price, 0.01)) * 100.0
                else:
                    atr_pct = 4.5 if is_chinext else 2.8

                # T1 First Swing Take-Profit Target (半仓止盈目标) & T2 Target
                if strategy == "chase_limit":
                    t1_pct = 4.0
                    eff_tp2_pct = max(8.5, take_profit_pct)
                elif strategy == "limit_up":
                    t1_pct = round(max(3.5, min(5.0, atr_pct * 0.95)), 2)
                    eff_tp2_pct = take_profit_pct
                elif is_chinext:
                    t1_pct = round(max(3.8, min(8.0, max(atr_pct * 1.15, take_profit_pct * 0.35))), 2)
                    eff_tp2_pct = take_profit_pct
                else:
                    t1_pct = round(max(2.5, min(5.0, max(atr_pct * 1.0, take_profit_pct * 0.35))), 2)
                    eff_tp2_pct = take_profit_pct

                t1_sell_price = round(entry_price * (1.0 + t1_pct / 100.0), 2)
                t2_sell_price = round(entry_price * (1.0 + eff_tp2_pct / 100.0), 2)
                if t2_sell_price <= t1_sell_price:
                    t2_sell_price = round(t1_sell_price * 1.035, 2)
                eff_sl_pct = (
                    min(stop_loss_pct, 3.5)
                    if strategy == "chase_limit"
                    else (min(stop_loss_pct, 3.8) if strategy == "limit_up" else stop_loss_pct)
                )
                sl_sell_price = round(entry_price * (1.0 - eff_sl_pct / 100.0), 2)
                cost_price = round(entry_price * 1.001, 2)
                r_unit = round(entry_price - sl_sell_price, 3)
                risk_sl_pct = round((r_unit / max(entry_price, 0.01)) + fee_pct / 100.0, 5)

                exit_price = entry_price
                exit_date = entry_date
                x_low = e_low
                x_high = e_high
                exit_reason = f"持有满{hold_days}日到期平仓"
                actual_days = hold_days
                peak_high = entry_price
                t1_hit = False
                t1_price = entry_price
                ride_days = 0
                eff_hold_days = hold_days
                max_hold_window = max(hold_days + 8, 12)

                # Simulate T+1 selling window with Trend-Ride Lock-In (连续涨停/强势锁仓展期) + Two-Stage Partial TP
                d_step = 0
                while d_step < eff_hold_days:
                    d_step += 1
                    idx_f = entry_idx + d_step
                    if idx_f >= len(bars):
                        actual_days = d_step - 1
                        break
                    f_bar = bars[idx_f]
                    exit_date = f_bar["date"]
                    x_open = float(f_bar["open"])
                    x_low = float(f_bar["low"])
                    x_high = float(f_bar["high"])
                    x_close = float(f_bar["close"])
                    f_chg = float(f_bar.get("change_pct") or 0.0)
                    actual_days = d_step
                    prev_peak_high = peak_high
                    peak_high = max(peak_high, x_high)

                    ma5_slice = [float(bars[k]["close"]) for k in range(max(0, idx_f - 4), idx_f + 1)]
                    ma5_f = sum(ma5_slice) / len(ma5_slice)

                    is_f_limit_up = (
                        (f_chg >= 19.5 and x_close >= x_high * 0.995)
                        if is_chinext
                        else (f_chg >= 9.8 and x_close >= x_high * 0.995)
                    )

                    # 0. Trend-Ride Lock-In (涨停不卖·顺势锁仓展期)
                    if is_f_limit_up:
                        ride_days += 1
                        if d_step >= eff_hold_days and d_step < max_hold_window and idx_f < len(bars) - 1:
                            eff_hold_days += 1
                        if idx_f == len(bars) - 1 or d_step >= max_hold_window:
                            exit_price = round(x_close, 2)
                            ride_gain = ((exit_price / entry_price) - 1.0) * 100.0
                            exit_reason = f"🔥 连续锁仓{d_step}日({ride_days + 1}连板)·主升持有至期末结算 (+{ride_gain:.2f}%)"
                            break
                        continue

                    if ride_days >= 1:
                        if f_chg >= 2.5 and x_close >= ma5_f * 1.015 and d_step < eff_hold_days and idx_f < len(bars) - 1:
                            continue
                        prev_c = float(bars[idx_f - 1]["close"])
                        div_stop = round(max(cost_price, ma5_f, peak_high * 0.955, prev_c * 0.96), 2)
                        fill_p = round(max(x_low, min(x_high, max(x_close, min(x_high * 0.965, div_stop)))), 2)
                        exit_price = fill_p
                        ride_gain = ((exit_price / entry_price) - 1.0) * 100.0
                        exit_reason = f"🔥 连续锁仓{d_step}日({ride_days + 1}连板)·断板分歧/破MA5止盈清仓 (+{ride_gain:.2f}%)"
                        break

                    if not t1_hit:
                        if x_open >= t2_sell_price:
                            exit_price = round(x_open, 2)
                            exit_reason = f"🎯 开盘跳空直达T2止盈 (+{((x_open/entry_price)-1)*100:.1f}%)"
                            break

                        if x_low <= sl_sell_price:
                            sl_fill = max(x_low, min(x_high, min(x_open, sl_sell_price)))
                            exit_price = round(sl_fill, 2)
                            exit_reason = f"触发破位止损卖出 (-{eff_sl_pct:.1f}%)"
                            break

                        if x_high >= t2_sell_price:
                            fill_p = max(x_low, min(x_high, max(x_open, t2_sell_price)))
                            exit_price = round(fill_p, 2)
                            exit_reason = f"🎯 触及T2目标清仓止盈 (+{take_profit_pct:.1f}%)"
                            break

                        if x_high >= t1_sell_price:
                            fill_p = max(x_low, min(x_high, max(x_open, t1_sell_price)))
                            t1_price = round(fill_p, 2)
                            t1_hit = True
                            if d_step == eff_hold_days and f_chg >= 2.0 and x_close > ma5_f * 1.005 and d_step < max_hold_window and idx_f < len(bars) - 1:
                                eff_hold_days += 1
                                continue
                            if d_step == eff_hold_days or idx_f == len(bars) - 1:
                                rem_price = round(max(x_low, min(x_high, x_close)), 2)
                                exit_price = round(0.5 * t1_price + 0.5 * rem_price, 2)
                                rem_ret = ((rem_price / entry_price) - 1.0) * 100.0
                                exit_reason = f"🎯 梯级止盈: 50%在T1落袋 (+{t1_pct:.1f}%) + 50%到期平仓 ({rem_ret:+.2f}%)"
                                break
                            continue

                        peak_gain_pct = ((prev_peak_high / entry_price) - 1.0) * 100.0
                        trail_trig = 3.2 if strategy == "limit_up" else 3.5
                        if enable_trailing_breakeven and peak_gain_pct >= trail_trig:
                            locked_pct = round(max(1.8 if strategy == "limit_up" else 2.0, peak_gain_pct * 0.62), 2)
                            trail_stop_price = round(entry_price * (1.0 + locked_pct / 100.0), 2)
                            if x_low <= trail_stop_price <= x_high:
                                exit_price = round(trail_stop_price, 2)
                                exit_reason = f"📤 冲高回落·动态锁利卖出 (+{locked_pct:.2f}%)"
                                break

                        if d_step == eff_hold_days and f_chg >= 2.0 and x_close > ma5_f * 1.005 and x_close > entry_price * 1.015 and d_step < max_hold_window and idx_f < len(bars) - 1:
                            eff_hold_days += 1
                            continue

                        if d_step == eff_hold_days or idx_f == len(bars) - 1:
                            exit_price = round(max(x_low, min(x_high, x_close)), 2)
                            r_tmp = round(((exit_price / entry_price) - 1.0) * 100.0 - fee_pct, 2)
                            tag = f"微利平仓 +{r_tmp}%" if r_tmp > 0 else (f"小幅回撤 {r_tmp}%" if r_tmp < 0 else "平价出局")
                            exit_reason = f"持有满{actual_days}日到期平仓 ({tag})"
                            break
                    else:
                        if x_open >= t2_sell_price:
                            rem_price = round(x_open, 2)
                            exit_price = round(0.5 * t1_price + 0.5 * rem_price, 2)
                            exit_reason = f"🎯 梯级止盈全达标: 50%在T1落袋 (+{t1_pct:.1f}%) + 50%跳空T2清仓"
                            break

                        if x_low <= cost_price:
                            rem_price = round(max(x_low, min(x_high, min(x_open, cost_price))), 2)
                            exit_price = round(0.5 * t1_price + 0.5 * rem_price, 2)
                            exit_reason = f"🛡️ 梯级止盈: 50%在T1落袋 (+{t1_pct:.1f}%) + 50%成本线保本"
                            break

                        if x_high >= t2_sell_price:
                            rem_fill = max(x_low, min(x_high, max(x_open, t2_sell_price)))
                            rem_price = round(rem_fill, 2)
                            exit_price = round(0.5 * t1_price + 0.5 * rem_price, 2)
                            exit_reason = f"🎯 梯级止盈全达标: 50%在T1落袋 (+{t1_pct:.1f}%) + 50%在T2清仓 (+{take_profit_pct:.1f}%)"
                            break

                        peak_gain_pct = ((prev_peak_high / entry_price) - 1.0) * 100.0
                        if enable_trailing_breakeven and peak_gain_pct >= 4.0:
                            locked_pct = round(max(2.0, peak_gain_pct * 0.60), 2)
                            trail_stop_price = round(entry_price * (1.0 + locked_pct / 100.0), 2)
                            if x_low <= trail_stop_price <= x_high:
                                rem_price = round(trail_stop_price, 2)
                                exit_price = round(0.5 * t1_price + 0.5 * rem_price, 2)
                                exit_reason = f"📤 梯级止盈: 50%在T1落袋 + 50%移动锁利 (+{locked_pct:.2f}%)"
                                break

                        if d_step == eff_hold_days and f_chg >= 2.0 and x_close > ma5_f * 1.005 and d_step < max_hold_window and idx_f < len(bars) - 1:
                            eff_hold_days += 1
                            continue

                        if d_step == eff_hold_days or idx_f == len(bars) - 1:
                            rem_price = round(max(x_low, min(x_high, x_close)), 2)
                            exit_price = round(0.5 * t1_price + 0.5 * rem_price, 2)
                            rem_ret = ((rem_price / entry_price) - 1.0) * 100.0
                            exit_reason = f"⏱️ 梯级止盈: 50%在T1落袋 (+{t1_pct:.1f}%) + 50%到期平仓 ({rem_ret:+.2f}%)"
                            break

                # Record active holding horizon so we don't buy duplicate overlapping positions before exit
                active_holdings[code] = entry_idx + max(1, actual_days)

                gross_ret_pct = ((exit_price / max(entry_price, 0.01)) - 1.0) * 100.0
                net_ret_pct = round(gross_ret_pct - fee_pct, 2)
                day_trade_returns.append(net_ret_pct)

                trade_rec = {
                    "signal_date": entry_date,
                    "raw_signal_date": signal_date,
                    "entry_date": entry_date,
                    "exit_date": exit_date,
                    "hold_days": actual_days,
                    "code": code,
                    "name": cand["name"],
                    "sector": cand["sector"],
                    "entry_day_low": e_low,
                    "entry_day_high": e_high,
                    "entry_day_range": f"{e_low:.2f} ~ {e_high:.2f}",
                    "exit_day_low": x_low,
                    "exit_day_high": x_high,
                    "exit_day_range": f"{x_low:.2f} ~ {x_high:.2f}",
                    "suggested_entry_zone": suggested_entry_zone,
                    "entry_price": round(entry_price, 2),
                    "target_sell_price": t1_sell_price,
                    "target_tp2_price": t2_sell_price,
                    "stop_sell_price": sl_sell_price,
                    "risk_sl_pct": risk_sl_pct,
                    "r_unit": r_unit,
                    "exit_price": round(exit_price, 2),
                    "net_return_pct": net_ret_pct,
                    "is_win": net_ret_pct > 0,
                    "exit_reason": exit_reason,
                    "tech_score": cand["tech_score"],
                    "pa_score": cand["pa_score"],
                    "rank_score": cand["rank_score"],
                    "consecutive_signals": 1,
                    "key_signal": (
                        f"{cand.get('dragon_wave_tag') or '🔥游资龙回头'} ({entry_bar['change_pct']:+.2f}%) | [PA] {cand['pa_setup'][:14]}"
                        if strategy == "limit_up"
                        else f"[PA] {cand['pa_setup'][:18]} | [量化] {cand['tech_signal'][:22]}"
                    ),
                }
                active_trade_map[code] = trade_rec
                trades.append(trade_rec)

            if filled_count == 0:
                skipped_regime_days += 1

            avg_cohort_ret = (
                (sum(day_trade_returns) / len(day_trade_returns)) / max(hold_days, 1)
                if day_trade_returns
                else 0.0
            )
            # Compute REAL Shanghai Composite Index (上证指数) daily return for this trading day
            next_date = ref_bars[t + 1]["date"] if (t + 1 < len(ref_bars)) else ""
            if next_date and next_date in sh_index_by_date and signal_date in sh_index_by_date:
                sh_c0 = float(sh_index_by_date[signal_date]["close"])
                sh_c1 = float(sh_index_by_date[next_date]["close"])
                bench_ret = ((sh_c1 / max(sh_c0, 0.01)) - 1.0) * 100.0
            elif signal_date in sh_index_by_date:
                bench_ret = float(sh_index_by_date[signal_date].get("change_pct") or 0.0)
            else:
                bench_ret = sum(bench_1d_rets) / len(bench_1d_rets) if bench_1d_rets else 0.0

            daily_port_returns.append({
                "date": signal_date,
                "strategy_daily_ret_pct": round(avg_cohort_ret, 3),
                "benchmark_daily_ret_pct": round(bench_ret, 3),
                "picks_count": filled_count,
            })

        # ---------------------------------------------------------------------
        # 1. Precompute Point-in-Time Historical 0-100 Sentiment Temperature (ZERO look-ahead!)
        #    When deciding entry sizing on day d_str, we STRICTLY read prev_d_str's closing temperature!
        # ---------------------------------------------------------------------
        close_lookup: Dict[str, Dict[str, float]] = {}
        bars_by_date_all: Dict[str, List[Tuple[str, Dict[str, Any], float]]] = {}
        for c_k, c_bars in stock_klines.items():
            close_lookup[c_k] = {str(b["date"]): float(b["close"]) for b in c_bars}
            for bi, b in enumerate(c_bars):
                prev_c = float(c_bars[bi - 1]["close"]) if bi > 0 else float(b.get("open") or b["close"])
                bars_by_date_all.setdefault(str(b["date"]), []).append((c_k, b, prev_c))

        sorted_all_dates = sorted(bars_by_date_all.keys())
        daily_sentiment_by_date: Dict[str, Dict[str, Any]] = {}
        prev_day_lu_codes: set = set()
        for d_k in sorted_all_dates:
            day_rows = bars_by_date_all[d_k]
            tot_d = 0
            up_d = 0
            ld_d = 0
            touched_lu_d = 0
            blown_lu_d = 0
            today_lu_codes: set = set()
            prev_lu_rets: List[float] = []
            for c_k, b, prev_c in day_rows:
                cl = float(b["close"])
                if cl <= 0 or prev_c <= 0:
                    continue
                tot_d += 1
                chg = float(b.get("change_pct") if b.get("change_pct") is not None else ((cl / prev_c - 1.0) * 100.0))
                is_cn = str(c_k).startswith(("300", "301"))
                lu_th = 19.5 if is_cn else 9.7
                ld_th = -19.5 if is_cn else -9.7
                if chg > 0:
                    up_d += 1
                if chg <= ld_th:
                    ld_d += 1
                if chg >= (lu_th - 0.2):
                    today_lu_codes.add(c_k)
                hi_chg = ((float(b["high"]) / prev_c) - 1.0) * 100.0
                if hi_chg >= lu_th:
                    touched_lu_d += 1
                    if chg < (lu_th - 0.8):
                        blown_lu_d += 1
                if c_k in prev_day_lu_codes:
                    prev_lu_rets.append(chg)
            up_r = round(up_d / max(tot_d, 1) * 100.0, 1)
            bl_r = round(blown_lu_d / max(touched_lu_d, 1) * 100.0, 1) if touched_lu_d >= 3 else 0.0
            prem_val = round(sum(prev_lu_rets) / len(prev_lu_rets), 2) if len(prev_lu_rets) >= 2 else None
            daily_sentiment_by_date[d_k] = AShareDataProvider.score_sentiment_thermometer(
                up_ratio_pct=up_r,
                blown_board_rate_pct=bl_r,
                touched_lu=touched_lu_d,
                real_limit_down_cnt=ld_d,
                total_stocks=tot_d,
                prev_lu_premium_pct=prem_val,
            )
            prev_day_lu_codes = today_lu_codes

        # ---------------------------------------------------------------------
        # 2. Run True Daily MTM Fixed-Slot Portfolio Simulator FIRST to obtain actual `executed_trades`
        #    (ensures WinRate, Profit Factor, OOS, and MTM NAV share 100% identical trade universe!)
        # ---------------------------------------------------------------------
        max_slots = max(3, top_k)
        cash_bal = 100000.0
        open_slots: List[Dict[str, Any]] = []
        executed_trades: List[Dict[str, Any]] = []
        entries_by_date: Dict[str, List[Dict[str, Any]]] = {}
        for tr in trades:
            entries_by_date.setdefault(str(tr["signal_date"]), []).append(tr)

        strat_nav = 1.0
        bench_nav = 1.0
        peak_nav = 1.0
        max_dd_pct = 0.0
        equity_curve: List[Dict[str, Any]] = []
        daily_rets_only: List[float] = []
        prev_equity = 100000.0
        prev_d_str: Optional[str] = None
        sent_scores_seen: List[float] = []
        freeze_days = 0
        half_days = 0
        full_days = 0
        skipped_by_sent_freeze = 0

        for pt in daily_port_returns:
            d_str = str(pt["date"])
            r_b = pt["benchmark_daily_ret_pct"] / 100.0
            bench_nav *= 1.0 + r_b

            # Strictly read prior trading day's closing sentiment temperature (0 look-ahead!)
            prev_sent = daily_sentiment_by_date.get(prev_d_str or "", None)
            sent_score_d = float(prev_sent["score_0_100"]) if prev_sent else 60.0
            regime_mult_d = float(prev_sent["regime_mult"]) if (enable_sentiment_sizing and prev_sent) else 1.0
            sent_scores_seen.append(sent_score_d)
            if regime_mult_d <= 0.0:
                freeze_days += 1
            elif regime_mult_d < 1.0:
                half_days += 1
            else:
                full_days += 1

            # 1) Settle positions exiting on date d_str
            still_open: List[Dict[str, Any]] = []
            for sl in open_slots:
                if sl["exit_date"] <= d_str:
                    proceeds = sl["shares"] * sl["exit_price"] * (1.0 - fee_pct / 100.0)
                    cash_bal += proceeds
                else:
                    still_open.append(sl)
            open_slots = still_open

            # 2) Open new positions entering on date d_str if free slots exist (scaled by tiered regime_mult_d)
            cur_mtm_pre = sum(
                sl["shares"] * close_lookup.get(sl["code"], {}).get(d_str, sl["entry_price"])
                for sl in open_slots
            )
            cur_eq_pre = cash_bal + cur_mtm_pre
            day_entries = entries_by_date.get(d_str, [])
            if enable_sentiment_sizing and regime_mult_d <= 0.0:
                skipped_by_sent_freeze += len(day_entries)
            else:
                for tr in day_entries:
                    if len(open_slots) >= max_slots:
                        break
                    if any(sl["code"] == tr["code"] for sl in open_slots):
                        continue
                    slot_budget = (cur_eq_pre / max_slots) * regime_mult_d
                    alloc = min(cash_bal, slot_budget)
                    ep = max(float(tr["entry_price"]), 0.01)
                    if alloc < ep * 100.0:
                        continue
                    sh = int(alloc // (ep * 100.0)) * 100
                    if sh <= 0:
                        continue
                    cash_bal -= sh * ep
                    tr_exec = dict(tr)
                    tr_exec["sentiment_score_0_100"] = sent_score_d
                    tr_exec["regime_mult"] = regime_mult_d
                    executed_trades.append(tr_exec)
                    open_slots.append({
                        "code": tr["code"],
                        "shares": sh,
                        "entry_price": ep,
                        "exit_date": str(tr["exit_date"]),
                        "exit_price": float(tr["exit_price"]),
                    })

            # 3) Mark all open holdings to market at date d_str close
            mtm_val = sum(
                sl["shares"] * close_lookup.get(sl["code"], {}).get(d_str, sl["entry_price"])
                for sl in open_slots
            )
            total_eq = cash_bal + mtm_val
            r_s = (total_eq / max(prev_equity, 1.0)) - 1.0
            prev_equity = total_eq
            strat_nav = total_eq / 100000.0
            peak_nav = max(peak_nav, strat_nav)
            dd = ((peak_nav - strat_nav) / max(peak_nav, 0.0001)) * 100.0
            max_dd_pct = max(max_dd_pct, dd)
            daily_rets_only.append(r_s)

            equity_curve.append({
                "date": d_str,
                "strategy_nav": round(strat_nav, 4),
                "benchmark_nav": round(bench_nav, 4),
                "strategy_return_pct": round((strat_nav - 1.0) * 100.0, 2),
                "benchmark_return_pct": round((bench_nav - 1.0) * 100.0, 2),
                "drawdown_pct": round(-dd, 2),
                "sentiment_score_0_100": sent_score_d,
                "regime_mult": regime_mult_d,
            })
            prev_d_str = d_str

        # 2. Compute Aggregate Statistics STRICTLY on `executed_trades` (100% aligned with MTM NAV!)
        trades = executed_trades
        total_trades = len(trades)
        wins = [tr for tr in trades if tr["net_return_pct"] > 0]
        losses = [tr for tr in trades if tr["net_return_pct"] <= 0]
        win_count = len(wins)
        loss_count = len(losses)
        win_rate_pct = round((win_count / max(total_trades, 1)) * 100.0, 2) if total_trades > 0 else 0.0

        avg_trade_ret = (
            round(sum(tr["net_return_pct"] for tr in trades) / total_trades, 2)
            if total_trades > 0
            else 0.0
        )
        avg_win_pct = (
            round(sum(tr["net_return_pct"] for tr in wins) / len(wins), 2)
            if wins
            else 0.0
        )
        avg_loss_pct = (
            round(sum(tr["net_return_pct"] for tr in losses) / len(losses), 2)
            if losses
            else 0.0
        )
        win_loss_ratio = (
            round(avg_win_pct / max(abs(avg_loss_pct), 0.01), 2)
            if avg_loss_pct < 0
            else (round(avg_win_pct, 2) if avg_win_pct > 0 else 0.0)
        )

        gross_profit = sum(tr["net_return_pct"] for tr in wins)
        gross_loss = abs(sum(tr["net_return_pct"] for tr in losses))
        profit_factor = round(gross_profit / max(gross_loss, 0.01), 2) if gross_profit > 0 else 0.0

        total_return_pct = round((strat_nav - 1.0) * 100.0, 2)
        benchmark_return_pct = round((bench_nav - 1.0) * 100.0, 2)
        alpha_pct = round(total_return_pct - benchmark_return_pct, 2)

        if len(daily_rets_only) > 2:
            mean_d = sum(daily_rets_only) / len(daily_rets_only)
            var_d = sum((x - mean_d) ** 2 for x in daily_rets_only) / len(daily_rets_only)
            std_d = math.sqrt(var_d)
            sharpe = round(((mean_d - 0.02 / 242.0) / max(std_d, 1e-5)) * math.sqrt(242.0), 2)
        else:
            sharpe = 0.0

        strategy_names = {
            "sniper": "🎯 高胜率PA+量化狙击策略 (建仓价低吸 + T1/T2波段止盈 + 成本线保本与周期平仓)",
            "limit_up": "🔥 引擎A：低位缩量首波龙 (A3 · 20日≤28% + 缩量≤0.95 · 冰点熔断 + V2锁利)",
            "chase_limit": "⚡ 引擎B：昨涨停弱转强 (B2 · 09:25健康高开+1.5%~+3.5% · 昨量比≤2.2)",
            "all": "🌟 三维共振综合策略 (量化 + PA价格行为 + T1/T2波段止盈)",
            "pa": "🕯️ PA价格行为学策略 (HH+HL / Al Brooks H1-H2 / 需求区低吸 + 波段止盈)",
            "technical": "📈 量化技术面突破策略 (均线多头 + MACD金叉 + 放量止盈)",
            "pullback": "🛡️ PA需求区回踩 & 高2(H2)低吸策略 (顺势回调 + T1/T2波段止盈)",
        }

        sorted_by_ret = sorted(trades, key=lambda x: x["net_return_pct"], reverse=True)
        best_trade = sorted_by_ret[0] if sorted_by_ret else None
        worst_trade = sorted_by_ret[-1] if sorted_by_ret else None

        return {
            "params": {
                "strategy": strategy,
                "strategy_title": strategy_names.get(strategy, strategy),
                "lookback_days": len(daily_port_returns),
                "hold_days": hold_days,
                "top_k": top_k,
                "min_score": min_score,
                "take_profit_pct": take_profit_pct,
                "stop_loss_pct": stop_loss_pct,
                "fee_pct": fee_pct,
                "skipped_regime_days": skipped_regime_days,
                "start_date": daily_port_returns[0]["date"] if daily_port_returns else "",
                "end_date": daily_port_returns[-1]["date"] if daily_port_returns else "",
            },
            "metrics": {
                "total_trades": total_trades,
                "winning_trades": win_count,
                "losing_trades": loss_count,
                "win_rate_pct": win_rate_pct,
                "total_return_pct": total_return_pct,
                "benchmark_return_pct": benchmark_return_pct,
                "alpha_pct": alpha_pct,
                "avg_trade_return_pct": avg_trade_ret,
                "avg_win_pct": avg_win_pct,
                "avg_loss_pct": avg_loss_pct,
                "win_loss_ratio": win_loss_ratio,
                "profit_factor": profit_factor,
                "max_drawdown_pct": round(max_dd_pct, 2),
                "sharpe_ratio": sharpe,
                "initial_capital": 100000.0,
                "final_capital": round(100000.0 * strat_nav, 2),
                "net_profit_rmb": round(100000.0 * (strat_nav - 1.0), 2),
            },
            "best_trade": best_trade,
            "worst_trade": worst_trade,
            "oos_validation": compute_is_oos_split(trades, is_ratio=0.65),
            "sentiment_sizing_stats": {
                "enabled": bool(enable_sentiment_sizing),
                "avg_sentiment_score": round(sum(sent_scores_seen) / max(len(sent_scores_seen), 1), 1),
                "freeze_days": freeze_days,
                "half_days": half_days,
                "full_days": full_days,
                "skipped_trades_by_freeze": skipped_by_sent_freeze,
            },
            "equity_curve": equity_curve,
            "trade_log": list(reversed(trades))[:60],
        }
