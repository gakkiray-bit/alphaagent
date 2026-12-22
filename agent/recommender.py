"""
A-Share Stock Screening & Recommendation Engine.
Combines Three Core Pillars:
  1. Quantitative Technical Analysis (MA, MACD, RSI, KDJ, BOLL, Volume-Price) — 40% weight
  2. Price Action (PA 价格行为学: Market Structure HH/HL, BOS/CHoCH, Al Brooks H1/H2, Pin Bar/Engulfing, Supply/Demand Zones) — 30% weight
  3. News & Market Sentiment Analysis (Catalysts, Broker Reports, Capital Flow) — 30% weight

Provides explicit, actionable Position-Building (建仓买入价格建议) and Selling/Exit (卖出止盈/保本/止损价格建议) schedules.
"""

import concurrent.futures
import datetime
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple
from .data_provider import (
    AShareDataProvider,
    DEFAULT_CANDIDATE_POOL,
    DRAGON_CANDIDATE_POOL,
    is_star_market,
    is_tradable_hushen_a_share,
)
from .technical import TechnicalAnalyzer
from .price_action import PriceActionAnalyzer
from .sentiment import SentimentAnalyzer
from .mtf_pa import MultiTimeframePAAnalyzer
from .orthogonal_factors import OrthogonalFactorModel
from .risk_guard import compute_atr_struct_risk_plan
from .news_veto import evaluate_announcement_risk_veto


class StockRecommender:
    """Evaluates individual A-share stocks and screens the entire 沪深A股 market (excluding 科创板)."""

    def __init__(self, provider: Optional[AShareDataProvider] = None):
        self.provider = provider or AShareDataProvider()
        self.tech_analyzer = TechnicalAnalyzer()
        self.pa_analyzer = PriceActionAnalyzer()
        self.sentiment_analyzer = SentimentAnalyzer()
        self.mtf_pa_analyzer = MultiTimeframePAAnalyzer()
        self.orthogonal_model = OrthogonalFactorModel()
        self._lock_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "daily_strategy_lock.json",
        )
        self._rec_cache: Dict[str, Any] = {}

    @staticmethod
    def _session_lock_key(strategy: str) -> str:
        """
        Three-phase daily lock key:
          - Afternoon window (>= 14:00): `<strategy>_pm` (auto-refreshes ONCE at 14:00)
          - Morning live window:
              * chase_limit (引擎B): >= 09:25 auto-unlocks from pre-market to scan real 09:25 auction gaps!
              * limit_up / others (引擎A): >= 09:40 auto-unlocks after first 10m noise to catch morning leaders!
          - Pre-market (< 09:25 / < 09:40): `<strategy>_pre`
        """
        now_dt = datetime.datetime.now()
        hm = now_dt.hour * 100 + now_dt.minute
        if hm >= 1400:
            return f"{strategy}_pm"
        if strategy == "chase_limit":
            if hm >= 925:
                return f"{strategy}_am"
            return f"{strategy}_pre"
        if hm >= 940:
            return f"{strategy}_am"
        return f"{strategy}_pre"

    def _get_daily_locked_codes(self, strategy: str, top_n: int) -> Optional[List[str]]:
        """Read today's locked target stock codes for `strategy` (AM/PM dual-session aware)."""
        today_str = datetime.date.today().isoformat()
        lk_key = self._session_lock_key(strategy)
        try:
            if os.path.exists(self._lock_file):
                with open(self._lock_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("date") == today_str:
                    codes = (data.get("locks") or {}).get(lk_key)
                    if isinstance(codes, list) and len(codes) >= top_n:
                        valid = [c for c in codes[:top_n] if is_tradable_hushen_a_share(c)]
                        if len(valid) == top_n:
                            return valid
        except Exception:
            pass
        return None

    def _save_daily_locked_codes(
        self,
        strategy: str,
        codes: List[str],
        snapshots: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> str:
        """Persist today's locked target stock codes (AM/PM) with real lock-time prices & archive into daily_lock_history.json."""
        today_str = datetime.date.today().isoformat()
        now_dt = datetime.datetime.now()
        lk_key = self._session_lock_key(strategy)
        session_tag = "PM" if lk_key.endswith("_pm") else ("AM" if lk_key.endswith("_am") else "PRE")
        hhmm_str = now_dt.strftime("%H:%M")
        data: Dict[str, Any] = {"date": today_str, "locks": {}, "lock_meta": {}}
        try:
            if os.path.exists(self._lock_file):
                with open(self._lock_file, "r", encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict) and old.get("date") == today_str:
                    data = old
                    if not isinstance(data.get("locks"), dict):
                        data["locks"] = {}
                    if not isinstance(data.get("lock_meta"), dict):
                        data["lock_meta"] = {}
        except Exception:
            pass
        data["date"] = today_str
        data["locks"][lk_key] = list(codes)
        # Keep base strategy key updated as latest reference too
        data["locks"][strategy] = list(codes)
        meta_entry: Dict[str, Dict[str, Any]] = {}
        if isinstance(snapshots, dict):
            for c_code in codes:
                snap = snapshots.get(c_code) or {}
                p_val = float(snap.get("price") or 0.0)
                meta_entry[c_code] = {
                    "price": round(p_val, 2) if p_val > 0 else 0.0,
                    "name": str(snap.get("name") or ""),
                    "time": hhmm_str,
                    "session": session_tag,
                }
        data["lock_meta"][lk_key] = meta_entry
        data["lock_meta"][strategy] = meta_entry
        data["updated_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(self._lock_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

        # Permanently archive each day's AM & PM locked pools for 1:1 honest backtest/audit replay
        try:
            hist_file = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "daily_lock_history.json",
            )
            hist: Dict[str, Any] = {}
            if os.path.exists(hist_file):
                with open(hist_file, "r", encoding="utf-8") as hf:
                    loaded_h = json.load(hf)
                if isinstance(loaded_h, dict):
                    hist = loaded_h
            day_rec = hist.setdefault(today_str, {})
            day_rec[f"{strategy}_{session_tag}"] = {
                "codes": list(codes),
                "saved_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "prices": {c: m.get("price", 0.0) for c, m in meta_entry.items() if m.get("price", 0.0) > 0},
            }
            with open(hist_file, "w", encoding="utf-8") as hf:
                json.dump(hist, hf, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return today_str

    @staticmethod
    def _get_intraday_progress_ratio() -> float:
        """
        Calculate elapsed fraction (0.12 ~ 1.0) of the 240-minute A-share trading session
        (09:30-11:30, 13:00-15:00) so turnover and amount thresholds are time-invariant across the day.
        """
        now = datetime.datetime.now()
        if now.weekday() >= 5:
            return 1.0
        mins = now.hour * 60 + now.minute
        if mins < 9 * 60 + 30:
            return 1.0
        if mins <= 11 * 60 + 30:
            elapsed = max(15, mins - (9 * 60 + 30))
            return max(0.12, min(1.0, elapsed / 240.0))
        if mins < 13 * 60:
            return 0.50
        if mins <= 15 * 60:
            elapsed = 120 + (mins - 13 * 60)
            return max(0.50, min(1.0, elapsed / 240.0))
        return 1.0

    def evaluate_stock(
        self,
        stock_input: str,
        include_chart: bool = True,
        preloaded_quote: Optional[Dict[str, Any]] = None,
        fast_news: bool = False,
    ) -> Dict[str, Any]:
        """Run full Quant Technical + PA Price Action + News Sentiment evaluation on a single A-share stock."""
        quote = preloaded_quote or self.provider.get_realtime_quote(stock_input)
        if quote.get("data_valid") is False or float(quote.get("price") or 0.0) <= 0.0:
            raise ValueError(f"DATA_INVALID: 实时行情获取失败 ({stock_input})")
        code = quote["code"]
        klines = self.provider.get_kline_history(code, limit=120, adjust="qfq")
        if not klines or len(klines) < 20:
            raise ValueError(f"DATA_INVALID: 历史K线不足或拉取失败 ({code})")
        if klines and quote.get("price", 0) > 0:
            today_str = (quote.get("updated_at") or "").split(" ")[0]
            if not today_str or len(today_str) < 8:
                import datetime
                today_str = datetime.date.today().strftime("%Y-%m-%d")

            # If the latest K-line bar in history is before today, append today's live intraday bar
            if klines[-1].get("date", "") < today_str:
                klines.append({
                    "date": today_str,
                    "open": float(quote.get("open") or quote["price"]),
                    "close": float(quote["price"]),
                    "high": float(quote.get("high") or quote["price"]),
                    "low": float(quote.get("low") or quote["price"]),
                    "volume": float(quote.get("volume") or 0.0),
                    "amount": float(quote.get("amount") or 0.0),
                    "change_pct": float(quote.get("change_pct") or 0.0),
                    "turnover": float(quote.get("turnover_rate") or 0.0),
                })
            else:
                # Update today's bar with latest live intraday tick
                klines[-1]["close"] = float(quote["price"])
                if quote.get("open", 0) > 0:
                    klines[-1]["open"] = float(quote["open"])
                if quote.get("high", 0) > 0:
                    klines[-1]["high"] = float(quote["high"])
                if quote.get("low", 0) > 0:
                    klines[-1]["low"] = float(quote["low"])
                klines[-1]["change_pct"] = float(quote.get("change_pct", klines[-1].get("change_pct", 0.0)))
                if quote.get("volume", 0) > 0:
                    klines[-1]["volume"] = float(quote["volume"])
                if quote.get("amount", 0) > 0:
                    klines[-1]["amount"] = float(quote["amount"])
                if quote.get("turnover_rate", 0) > 0:
                    klines[-1]["turnover"] = float(quote["turnover_rate"])

        tech = self.tech_analyzer.analyze(klines, quote=quote)
        pa = self.pa_analyzer.analyze(klines)
        tech_score = tech["technical_score"]
        pa_score = pa["pa_score"]

        if fast_news:
            # 选股雷达快速通道：严禁使用假新闻模板打分，权重按 40:30 比例重新归一化为纯【量化技术 57% + PA价格行为 43%】
            news = []
            sentiment = {
                "sentiment_score": 50,
                "sentiment_label": "未拉取实时新闻(纯量化+PA打分)",
                "core_catalysts": ["选股雷达快速通道：已关闭模板假新闻，纯量化+PA客观评分"],
                "risk_warnings": [],
                "news_items": [],
            }
            sent_score = 50
            composite_score = int(round(tech_score * 0.57 + pa_score * 0.43))
        else:
            news = self.provider.get_stock_news(code, count=8)
            sentiment = self.sentiment_analyzer.analyze(news, quote=quote)
            sent_score = sentiment["sentiment_score"]
            # Three-Pillar Composite Score: 40% Quant Technical + 30% PA Price Action + 30% News/Sentiment
            composite_score = int(round(tech_score * 0.40 + pa_score * 0.30 + sent_score * 0.30))

        price = quote["price"]
        ind = tech["indicators"]
        levels = tech["key_levels"]
        pa_zones = pa["zones"]
        pa_swings = pa["swing_levels"]

        # High-Win-Rate PA + Quant Sniper Score (80% Backtest Win-Rate Model)
        bias_ma5_pct = ((price / max(ind["ma5"], 0.01)) - 1.0) * 100.0
        anti_chase_passed = (
            bias_ma5_pct <= 3.8
            and ind["rsi6"] <= 78.0
            and quote.get("change_pct", 0.0) <= 5.5
        )
        sniper_bonus = 8 if anti_chase_passed else -15
        if price >= ind["ma20"] * 0.985 and -2.2 <= bias_ma5_pct <= 2.0:
            sniper_bonus += 8
        if "高2" in pa["al_brooks_setup"] or "高1" in pa["al_brooks_setup"]:
            sniper_bonus += 7
        if 42.0 <= ind["rsi14"] <= 65.0:
            sniper_bonus += 5
        sniper_score = max(20, min(98, int(round(tech_score * 0.45 + pa_score * 0.45 + sent_score * 0.10 + sniper_bonus))))

        # Limit-Up Hunter & Dragon Pullback Score (游资捉涨停 & 龙回头二波模型 — 严格真涨停基因定锚 + 分时均线VWAP择时)
        chg_now = float(quote.get("change_pct") or 0.0)
        vol_ratio_now = float(quote.get("volume_ratio") or 1.0)
        turnover_now = float(quote.get("turnover_rate") or 0.0)
        prog_ratio = self._get_intraday_progress_ratio()
        proj_turnover = turnover_now / prog_ratio
        is_chinext_c = code.startswith("300") or code.startswith("301")

        # Strictly count TRUE limit-up boards in the last 10 & 15 completed trading days (T-1):
        # Main board requires >= 9.8% & closed at ceiling; ChiNext (300/301) requires >= 19.5% & closed at ceiling!
        recent_bars = klines[-11:-1] if len(klines) > 2 else []
        recent_bars_15 = klines[-16:-1] if len(klines) > 2 else []
        max_recent_surge = max((float(b.get("change_pct") or 0.0) for b in recent_bars), default=0.0)
        lu_thresh = 19.5 if is_chinext_c else 9.8
        limit_up_days_10d = sum(
            1
            for b in recent_bars
            if (
                float(b.get("change_pct") or 0.0) >= lu_thresh
                and float(b.get("close") or 0.0) >= float(b.get("high") or 0.0) * 0.994
            )
        )
        limit_up_days_15d = sum(
            1
            for b in recent_bars_15
            if (
                float(b.get("change_pct") or 0.0) >= lu_thresh
                and float(b.get("close") or 0.0) >= float(b.get("high") or 0.0) * 0.994
            )
        )
        dragon_pool_codes = {item["code"] for item in DRAGON_CANDIDATE_POOL}
        # 🏆 60日回测证实：近10日0板(仅11-15日有板)胜率仅30.0%，因此硬锁近10日内至少1板真涨停基因
        has_limit_up_gene = (limit_up_days_10d >= 1)

        # 🏆 昨日缩量洗盘因子 (昨日成交量 < 前5日均量 × 0.85) & RND#1 剔除前日放量收阴出货 (vr > 1.8)
        import datetime as _dt
        today_iso = _dt.date.today().isoformat()
        prev_vol_ratio_5d = 1.0
        prev_is_bear = False
        try:
            if len(klines) >= 8:
                if str(klines[-1].get("date") or "") == today_iso:
                    prev_k_bar = klines[-2]
                    v_prev = float(prev_k_bar.get("volume") or 0.0)
                    v_avg5 = sum(float(b.get("volume") or 0.0) for b in klines[-7:-2]) / 5.0
                else:
                    prev_k_bar = klines[-1]
                    v_prev = float(prev_k_bar.get("volume") or 0.0)
                    v_avg5 = sum(float(b.get("volume") or 0.0) for b in klines[-6:-1]) / 5.0
                if v_prev > 0 and v_avg5 > 0:
                    prev_vol_ratio_5d = v_prev / v_avg5
                prev_is_bear = (
                    float(prev_k_bar.get("close") or 0.0) < float(prev_k_bar.get("open") or 0.0)
                    or float(prev_k_bar.get("change_pct") or 0.0) < 0.0
                )
        except Exception:
            prev_vol_ratio_5d = 1.0
            prev_is_bear = False
        is_shrink_wash = prev_vol_ratio_5d < 0.85
        is_prev_vol_bear = prev_is_bear and (prev_vol_ratio_5d > 1.8)

        raw_o = float(quote.get("open") or price)
        raw_h = float(quote.get("high") or price)
        raw_l = float(quote.get("low") or price)
        prev_c_q = float(quote.get("prev_close") or (price / max(1.0 + chg_now / 100.0, 0.01)))
        open_gap_pct = round(((raw_o / max(prev_c_q, 0.01)) - 1.0) * 100.0, 2)
        open_gap_ok = (-0.5 <= open_gap_pct <= 3.0)
        intraday_range = max(raw_h - raw_l, price * 0.004, 0.01)
        close_pos_now = (price - raw_l) / intraday_range
        upper_wick_ratio = max(0.0, raw_h - max(raw_o, price)) / intraday_range

        # Real-time Intraday VWAP (分时均价线 = 成交额 / 成交股数)
        vol_lots = float(quote.get("volume") or 0.0)
        amt_rmb = float(quote.get("amount") or 0.0)
        raw_vwap = (
            (amt_rmb / (vol_lots * 100.0))
            if (vol_lots > 0 and amt_rmb > 0)
            else ((raw_o + raw_h + raw_l + price) / 4.0)
        )
        intraday_vwap = round(max(raw_l, min(raw_h, raw_vwap)), 2)
        above_vwap = price >= intraday_vwap * 0.996

        # 1) Daily Invariant Structural Base (A3 三池250日A/B验证：砍掉高位二波鱼尾，专注低位首波龙 ret_20d<=28% + 缩量洗盘)
        prev_bar_c = float(recent_bars[-1]["close"]) if recent_bars else price
        ret_20d_pct = (
            ((price / max(float(klines[-21]["close"]), 0.01)) - 1.0) * 100.0
            if len(klines) >= 21
            else 0.0
        )
        is_first_wave_dragon = (
            (limit_up_days_10d >= 1 or code in dragon_pool_codes)
            and ret_20d_pct <= 28.0
            and limit_up_days_10d <= 2
        )
        is_second_wave_dragon = False
        is_high_fishtail = ret_20d_pct > 28.0 or limit_up_days_10d >= 3
        dragon_wave_label = "低位首波龙" if is_first_wave_dragon else ("高位鱼尾" if is_high_fishtail else "趋势潜伏")
        daily_gene_bonus = (
            min(15, max(limit_up_days_10d, limit_up_days_15d - 1) * 5)
            if is_first_wave_dragon
            else 0
        ) + (4 if code in dragon_pool_codes else 0)
        if prev_bar_c >= ind["ma10"] * 0.99:
            daily_gene_bonus += 3
        if is_high_fishtail:
            daily_gene_bonus -= 18
        daily_anchor_score = round(tech_score * 0.36 + pa_score * 0.34 + sent_score * 0.14 + daily_gene_bonus, 2)

        # 2) Intraday VWAP & Calm Order-Placement Window Evaluation (首波龙 + 二波龙同台竞争，剔除已涨停与>58%山顶鱼尾)
        intraday_delta = 0.0
        limit_up_tag = ""
        # 4=首波龙/二波龙+从容下单黄金窗, 3=温和放量起涨+从容下单窗, 1=分时回踩待低吸, 0=已涨停/山顶鱼尾禁追
        intraday_tradable_rank = 1
        max_orderable_chg = 9.2 if is_chinext_c else 6.2
        gene_desc = f"{dragon_wave_label}·近15日{limit_up_days_15d}板/20日{ret_20d_pct:+.1f}%"

        if chg_now > max_orderable_chg:
            # 🚨 防马后炮过滤: 已经涨停或拉升过快(>6.2%/9.2%)，散户盘中没时间下单且追高风险大，踢出新买单推荐榜！
            intraday_delta -= 18.0
            intraday_tradable_rank = 0
            limit_up_tag = f"🚫【已涨停/拉升过高(+{chg_now:.2f}%)·不作新买推荐】({gene_desc}) 仅限已持仓者锁仓，新资金勿追高"
        elif is_high_fishtail:
            intraday_delta -= 18.0
            intraday_tradable_rank = 1
            limit_up_tag = f"⚠️【山顶鱼尾警戒(20日已涨{ret_20d_pct:+.1f}%)·防高位核按钮】({gene_desc}) 仅限底仓锁仓，不建议新资金追高"
        elif not above_vwap or upper_wick_ratio > 0.34 or price < ind["ma5"] * 0.995:
            intraday_delta -= 8.0
            intraday_tradable_rank = 1
            limit_up_tag = f"⏳【{dragon_wave_label}回踩蓄势/未站稳5日线({ind['ma5']:.2f}元)】({gene_desc}) 严防接飞刀，等阳线企稳再介入"
        elif (is_first_wave_dragon or is_second_wave_dragon) and 0.5 <= chg_now <= max_orderable_chg and price >= raw_o and close_pos_now >= 0.60:
            intraday_delta += 12.0
            intraday_tradable_rank = 4
            wave_icon = "🐉" if is_second_wave_dragon else "🎯"
            limit_up_tag = f"{wave_icon}【{dragon_wave_label}·从容下单窗】({gene_desc}) 现价+{chg_now:.2f}%稳站5日线({ind['ma5']:.2f}元)与分时均线({intraday_vwap:.2f}元)，可从容建仓"
        elif 0.5 <= chg_now <= max_orderable_chg and price >= raw_o and close_pos_now >= 0.65:
            intraday_delta += 7.0
            intraday_tradable_rank = 3
            limit_up_tag = f"⚡【从容下单窗·温和放量起涨】现价+{chg_now:.2f}%站稳5日线与分时均线({intraday_vwap:.2f}元)，量比{vol_ratio_now:.1f}倍，距涨停空间充足"
        else:
            intraday_delta -= 4.0
            intraday_tradable_rank = 1
            limit_up_tag = f"📈【多头趋势观察】分时均线{intraday_vwap:.2f}元，等待站稳5日线放量阳线信号"

        if 1.1 <= vol_ratio_now <= 4.8:
            intraday_delta += 2.0
        if 2.5 <= proj_turnover <= 24.0:
            intraday_delta += 2.0
        limit_up_score = max(25, min(97, int(round(daily_anchor_score + intraday_delta * 0.5))))

        if composite_score >= 75:
            action = "强烈推荐 / 积极做多"
            badge_class = "strong-buy"
            suggested_position = "50% - 70%（头仓试探40% + 回踩低吸60%）"
            strategy_type = f"三振合一（量化多头 + {pa['al_brooks_setup'][:14]} + 消息催化）"
        elif composite_score >= 62:
            action = "推荐关注 / 需求区低吸"
            badge_class = "buy"
            suggested_position = "30% - 50%（等待回踩低吸建仓价分批买入）"
            strategy_type = "PA结构偏多回踩低吸"
        elif composite_score >= 48:
            action = "中性持有 / 箱体高抛低吸"
            badge_class = "hold"
            suggested_position = "10% - 25%（仅在低吸建仓价轻仓博弈，触及第一卖点即平仓）"
            strategy_type = "PA交易区间震荡 (Trading Range)"
        else:
            action = "谨慎规避 / 逢高减仓卖出"
            badge_class = "avoid"
            suggested_position = "0% - 10%（持仓者建议在反弹卖出价逢高减仓）"
            strategy_type = "空头结构防守"

        # ---------------------------------------------------------------------
        # Explicit Position-Building (建仓买入价格建议) & Selling (卖出价格建议)
        # ---------------------------------------------------------------------
        dz_low, dz_high = pa_zones["demand_zone"]
        sz_low, sz_high = pa_zones["supply_zone"]

        # 1. Entry Price Schedule (建仓买入价格建议 — 严格锚定在当日实际股价范围 [day_low, day_high] 内)
        raw_low = float(quote.get("low") or price)
        raw_high = float(quote.get("high") or price)
        if klines:
            raw_low = min(raw_low, float(klines[-1].get("low") or price)) if raw_low > 0 else float(klines[-1].get("low") or price)
            raw_high = max(raw_high, float(klines[-1].get("high") or price))
        day_low = round(min(raw_low, price) if raw_low > 0 else price, 2)
        day_high = round(max(raw_high, price) if raw_high > 0 else price, 2)

        lower_span = max(0.0, price - day_low)
        full_span = max(0.0, day_high - day_low)

        if lower_span >= 0.02:
            # Blend intraday support [day_low, price] with MA5 / PA Demand Zone, strictly clamped inside [day_low, price]
            tech_anchor = min(price, max(day_low, min(ind["ma5"], dz_high)))
            base_pullback = day_low + lower_span * 0.25
            entry_pullback = round(max(day_low, min(price, base_pullback * 0.70 + tech_anchor * 0.30)), 2)
            entry_aggressive = round(max(entry_pullback, min(price, day_low + lower_span * 0.85)), 2)
        elif full_span >= 0.02:
            # Current price is at or very near today's low: place pullback at day_low and aggressive inside [day_low, day_high]
            entry_pullback = round(day_low, 2)
            entry_aggressive = round(min(day_high, day_low + full_span * 0.35), 2)
        else:
            entry_pullback = round(day_low, 2)
            entry_aggressive = round(day_high, 2)

        # Final strict clamp guaranteeing: day_low <= entry_pullback <= ideal_avg_entry <= entry_aggressive <= day_high
        entry_pullback = round(max(day_low, min(day_high, entry_pullback)), 2)
        entry_aggressive = round(max(entry_pullback, min(day_high, entry_aggressive)), 2)
        ideal_avg_entry = round(max(day_low, min(day_high, entry_aggressive * 0.40 + entry_pullback * 0.60)), 2)

        # 2. Selling / Exit Price Schedule (卖出平仓价格建议 — 结合板块与14日真实波动率 ATR 自适应弹性扩展)
        # Structural Stop-Loss Sell Price (破位止损卖出价): below PA Swing Low & Quant Stop
        pa_stop = round(min(pa_swings["last_swing_low"] * 0.99, entry_pullback * 0.96), 2)
        stop_loss = round(max(price * 0.90, min(levels["stop_loss"], pa_stop)), 2)

        # Volatility (ATR) and Board-Type adaptation (创业板20% vs 主板10% vs 涨停板连板溢价模型)
        is_chinext = code.startswith("300") or code.startswith("301")
        atr_pct = float(ind.get("atr_pct") or levels.get("atr_pct") or (5.0 if is_chinext else 3.0))
        cur_chg = float(quote.get("change_pct") or 0.0)
        is_limit_up = bool(quote.get("is_limit_up")) or (cur_chg >= 19.5 if is_chinext else cur_chg >= 9.5)

        # Dynamic target percentages based on ATR & Board Type
        if is_limit_up:
            if is_chinext:
                dyn_t1_pct = round(max(5.0, min(10.0, atr_pct * 1.3)), 2)
                dyn_t2_pct = round(max(15.0, min(26.0, dyn_t1_pct + 10.0)), 2)
            else:
                dyn_t1_pct = round(max(3.8, min(7.0, atr_pct * 1.2)), 2)
                dyn_t2_pct = round(max(9.8, min(18.0, dyn_t1_pct + 6.0)), 2)
        elif is_chinext:
            dyn_t1_pct = round(max(4.0, min(8.5, atr_pct * 1.15)), 2)
            dyn_t2_pct = round(max(dyn_t1_pct + 4.5, min(22.0, max(atr_pct * 2.4, 12.0))), 2)
        else:
            dyn_t1_pct = round(max(2.8, min(5.5, atr_pct * 1.05)), 2)
            dyn_t2_pct = round(max(dyn_t1_pct + 3.5, min(14.0, max(atr_pct * 2.2, 8.5))), 2)

        t1_anchor = round(price * (1.0 + dyn_t1_pct / 100.0), 2)
        t2_anchor = round(price * (1.0 + dyn_t2_pct / 100.0), 2)

        # Breakeven Lock Price (移动保本卖出价): once price reaches ~60% of T1, lock in breakeven
        be_trig_pct = round(dyn_t1_pct * 0.60, 2)
        breakeven_trigger = round(price * (1.0 + be_trig_pct / 100.0), 2)
        breakeven_sell = round(price * (1.0 + min(1.2, be_trig_pct * 0.35) / 100.0), 2)

        # Take-Profit 1 Sell Price (第一止盈卖出价 T1 — 卖出50%仓位):
        # 锚定 PA 供给区下沿 sz_low 与 量化阻力 resistance_1，并由 ATR 波动率下限保底
        candidate_t1_res = min(sz_low, levels["resistance_1"])
        if candidate_t1_res >= price * (1.0 + (2.2 if not is_chinext else 3.5) / 100.0):
            sell_tp1 = round(min(max(t1_anchor, candidate_t1_res), price * (1.0 + dyn_t1_pct * 1.25 / 100.0)), 2)
        else:
            sell_tp1 = t1_anchor
        min_tp1 = round(price * (1.0 + (2.5 if not is_chinext else 3.8) / 100.0), 2)
        if sell_tp1 < min_tp1:
            sell_tp1 = min_tp1

        # Take-Profit 2 Sell Price (第二止盈卖出价 T2 — 清仓目标位):
        # 锚定 PA 供给区上沿 sz_high 与 量化目标 target_price，确保比 T1 至少高出 3.5%~4.5%
        step_spread = 1.035 if not is_chinext else 1.045
        sell_tp2 = round(max(sell_tp1 * step_spread, levels["target_price"], sz_high, t2_anchor), 2)

        expected_upside_pct = round(((sell_tp2 / max(price, 0.01)) - 1.0) * 100.0, 2)
        tp1_upside_pct = round(((sell_tp1 / max(price, 0.01)) - 1.0) * 100.0, 2)
        risk_downside_pct = round((1.0 - (stop_loss / max(price, 0.01))) * 100.0, 2)
        rr_ratio = round(expected_upside_pct / max(risk_downside_pct, 1.0), 2)

        # 3. Consecutive Trend-Ride & Dynamic Exit Point (连续强势锁仓与“到某个点卖出”动态防守位)
        consec_limit_ups = 0
        consec_up_days = 0
        if klines:
            for b_rev in reversed(klines[-6:]):
                b_chg = float(b_rev.get("change_pct") or 0.0)
                b_c = float(b_rev.get("close") or 0.0)
                b_h = float(b_rev.get("high") or 0.0)
                is_b_lu = (b_chg >= 19.5 and b_c >= b_h * 0.995) if is_chinext else (b_chg >= 9.8 and b_c >= b_h * 0.995)
                if is_b_lu:
                    consec_limit_ups += 1
                else:
                    break
            for b_rev in reversed(klines[-6:]):
                if float(b_rev.get("change_pct") or 0.0) > 0:
                    consec_up_days += 1
                else:
                    break

        ma5_val = round(float(ind.get("ma5") or price * 0.96), 2)
        dynamic_exit_price = round(max(stop_loss, min(price * 0.965, max(ma5_val, price * 0.945))), 2)
        ret_5d_val = float(tech.get("returns", {}).get("5d_pct") or 0.0)
        is_consecutive_strong = (consec_limit_ups >= 2) or (consec_up_days >= 3 and ret_5d_val >= 8.0)

        if consec_limit_ups >= 2:
            holding_advice = (
                f"🔥 连续{consec_limit_ups}连板加速中 · 已持仓者【继续锁仓持股】，"
                f"不卖飞、不重复追高；待后续断板分歧跌破 {dynamic_exit_price:.2f} 元 (或破MA5: {ma5_val:.2f}元) 时止盈清仓"
            )
        elif is_consecutive_strong:
            holding_advice = (
                f"🛡️ 连续{consec_up_days}日多头主升 · 已持仓者【顺势锁仓持有】，"
                f"动态卖出点设为 {dynamic_exit_price:.2f} 元 (5日线 {ma5_val:.2f}元)，不破此位坚决锁仓让利润奔跑"
            )
        else:
            holding_advice = (
                f"📥 波段起涨/建仓期 · 建仓后若连续涨停或沿5日线({ma5_val:.2f}元)连阳，自动转为【锁仓持有】，"
                f"直至跌破动态卖出点 {dynamic_exit_price:.2f} 元再清仓"
            )

        trade_plan = {
            "action": action,
            "badge_class": badge_class,
            "strategy_type": strategy_type,
            "suggested_position": suggested_position,
            # Entry suggestions (建仓价格建议 — 100% 处于当日实际高低点范围内)
            "day_low": day_low,
            "day_high": day_high,
            "day_range": f"{day_low:.2f} ~ {day_high:.2f} 元",
            "entry_zone": f"{entry_pullback:.2f} ~ {entry_aggressive:.2f} 元",
            "entry_aggressive_price": entry_aggressive,
            "entry_pullback_price": entry_pullback,
            "ideal_avg_entry": ideal_avg_entry,
            "pa_demand_zone": pa_zones["demand_zone_str"],
            # Selling suggestions (卖出价格建议)
            "sell_tp1_price": sell_tp1,
            "sell_tp1_upside_pct": tp1_upside_pct,
            "sell_tp2_price": sell_tp2,
            "target_price": sell_tp2,
            "expected_upside_pct": expected_upside_pct,
            "breakeven_trigger_price": breakeven_trigger,
            "breakeven_sell_price": breakeven_sell,
            "stop_loss": stop_loss,
            "risk_downside_pct": risk_downside_pct,
            "pa_supply_zone": pa_zones["supply_zone_str"],
            "risk_reward_ratio": rr_ratio,
            # Trend-Ride Lock & Dynamic Exit Point (连续强势锁仓与动态卖出点)
            "dynamic_exit_price": dynamic_exit_price,
            "is_consecutive_strong": is_consecutive_strong,
            "consec_limit_ups": consec_limit_ups,
            "holding_advice": holding_advice,
        }

        if not include_chart:
            tech = dict(tech)
            tech.pop("chart_series", None)

        # ── Chase Limit-Up B2 (⚡ 昨涨停弱转强开盘低吸策略: 昨日真涨停 + 今日健康高开 +0.5%~+3.5%[创业板+0.5%~+6.5%]，09:25即锁，100%来得及下单) ──
        is_cn_cl = code.startswith("300") or code.startswith("301")
        chg_live = float(quote.get("change_pct") or 0.0)
        prev_c_cl = float(quote.get("prev_close") or (price / max(1.0 + chg_live / 100.0, 0.01)))
        open_chg_cl = ((float(quote.get("open") or price) / max(prev_c_cl, 0.01)) - 1.0) * 100.0
        high_chg_cl = ((float(quote.get("high") or price) / max(prev_c_cl, 0.01)) - 1.0) * 100.0
        amp_cl = ((day_high - day_low) / max(prev_c_cl, 0.01)) * 100.0
        to_cl = float(quote.get("turnover_rate") or 0.0)
        vr_cl = float(quote.get("volume_ratio") or 1.0)
        mcap_cl = float(quote.get("market_cap_billion") or 0.0)
        ret_20d_cl = float(tech.get("returns", {}).get("20d_pct") or 0.0)
        bar_rng_cl = max(day_high - day_low, price * 0.004, 0.01)
        close_pos_cl = (price - day_low) / bar_rng_cl

        # Check whether the most recent COMPLETED trading day (T-1) was a TRUE limit-up
        prev_completed_bar = (
            klines[-2] if (len(klines) >= 2 and str(klines[-1].get("date") or "") == today_iso)
            else (klines[-1] if klines else None)
        )
        prev_lu_th_b2 = 19.2 if is_cn_cl else 9.5
        prev_was_limit_up = False
        prev_was_turnover_lu = False
        if prev_completed_bar:
            p_chg_b = float(prev_completed_bar.get("change_pct") or 0.0)
            p_c_b = float(prev_completed_bar.get("close") or 0.0)
            p_h_b = float(prev_completed_bar.get("high") or 0.0)
            p_l_b = float(prev_completed_bar.get("low") or 0.0)
            prev_was_limit_up = (p_chg_b >= prev_lu_th_b2) and (p_c_b >= p_h_b * 0.992)
            prev_was_turnover_lu = prev_was_limit_up and (p_h_b > p_l_b * 1.005)

        is_one_word_lu = (open_chg_cl >= (19.0 if is_cn_cl else 9.4)) and (amp_cl < 1.2)
        is_blown_board = (high_chg_cl >= (19.0 if is_cn_cl else 9.4)) and (chg_live < (12.5 if is_cn_cl else 6.5))
        w2s_max_open = 6.5 if is_cn_cl else 3.5
        w2s_open_ok = (1.5 <= open_chg_cl <= w2s_max_open)
        w2s_not_huge_vol = (prev_vol_ratio_5d <= 2.20)
        w2s_above_open = (price >= raw_o * 0.999)
        w2s_intraday_buyable = (chg_live <= (12.0 if is_cn_cl else 6.5)) and (chg_live >= 0.0) and w2s_above_open
        is_high_fishtail = (limit_up_days_10d >= 4) or (ret_20d_cl > 45.0)
        is_b2_w2s_ready = (
            prev_was_limit_up
            and w2s_open_ok
            and w2s_not_huge_vol
            and (not is_one_word_lu)
            and (not is_blown_board)
            and (not is_high_fishtail)
        )

        cl_score = 45.0
        cl_rank = 1
        cl_tag = "👀 1进2/2进3弱转强观察"
        if is_one_word_lu:
            cl_score -= 35.0
            cl_rank = 0
            cl_tag = "🚫 一字涨停买不进(剔除)"
        elif is_blown_board:
            cl_score -= 28.0
            cl_rank = 0
            cl_tag = "⚠️ 炸板回落烂板(规避)"
        elif is_high_fishtail:
            cl_score -= 26.0
            cl_rank = 0
            cl_tag = "⚠️ 高位鱼尾风险(>45%/4板+)"
        elif is_b2_w2s_ready:
            # 🏆 弱转强强度加权：高开 +1.8%~+3.5%(创业板+3.0%~+6.5%) + 活跃换手 + 站稳分时均线优先排 Top#1
            strong_gap_bonus = 18.0 if open_chg_cl >= (3.0 if is_cn_cl else 1.8) else 6.0
            active_to_bonus = 12.0 if (to_cl >= 5.0 or proj_turnover >= 8.0) else (-6.0 if 0.0 < to_cl < 4.5 else 0.0)
            cl_score += 24.0 + strong_gap_bonus + active_to_bonus + (6.0 if prev_was_turnover_lu else 0.0) + (8.0 if above_vwap else -6.0)
            cl_rank = 5 if (w2s_intraday_buyable and above_vwap) else 4
            cl_tag = f"🔥 昨涨停弱转强(B2 · 竞价高开{open_chg_cl:+.2f}% · 换手{to_cl:.1f}%)"
        elif prev_was_limit_up:
            cl_score += 18.0
            cl_rank = 2
            cl_tag = (
                f"⏸ 昨涨停(昨量比{prev_vol_ratio_5d:.2f}>2.2爆量过滤)"
                if not w2s_not_huge_vol
                else f"⏸ 昨涨停(开盘{open_chg_cl:+.2f}%不在+1.5%~+{w2s_max_open:.1f}%区间)"
            )
        else:
            cl_score -= 10.0
            cl_rank = 0
            cl_tag = "⏸ 非昨日涨停(B2过滤)"

        if cl_rank > 0:
            if 4.0 <= to_cl <= 22.0:
                cl_score += 8.0
            elif to_cl > 30.0:
                cl_score -= 12.0
            if vr_cl >= 1.2:
                cl_score += 6.0
            if 25.0 <= mcap_cl <= 350.0:
                cl_score += 6.0
            elif mcap_cl > 800.0:
                cl_score -= 10.0
            if tech_score >= 65 and pa_score >= 60:
                cl_score += 6.0

        chase_limit_score = max(1, min(99, int(round(cl_score))))

        # Multi-Timeframe PA (15m trend + 5m H1/H2 entry) on deep single-stock analysis + Orthogonal 4-Factor breakdown
        mtf_pa = {"available": False, "mtf_score": 50, "resonance": "日线快速通道"}
        if not fast_news:
            try:
                b15 = self.provider.get_intraday_kline_history(code, period="15m", limit=60)
                b5 = self.provider.get_intraday_kline_history(code, period="5m", limit=60)
                mtf_pa = self.mtf_pa_analyzer.analyze(bars_15m=b15, bars_5m=b5)
            except Exception:
                pass
        ortho = self.orthogonal_model.score(
            pa_score=pa_score,
            mtf_pa_score=mtf_pa.get("mtf_score", 50),
            has_mtf=bool(mtf_pa.get("available")),
            limit_up_days_10d=limit_up_days_10d,
            prev_vol_ratio_5d=prev_vol_ratio_5d,
            intraday_vol_ratio=float(quote.get("volume_ratio") or 1.0),
            sector_avg_chg=float(quote.get("change_pct") or 0.0) * 0.5,
            sh_below_ma5=False,
            sh_chg_pct=0.0,
        )

        return {
            "quote": quote,
            "composite_score": composite_score,
            "mtf_pa": mtf_pa,
            "orthogonal_factors": ortho,
            "sniper_score": sniper_score,
            "limit_up_score": limit_up_score,
            "chase_limit_score": chase_limit_score,
            "chase_limit_rank": cl_rank,
            "chase_limit_tag": cl_tag,
            "prev_was_limit_up": prev_was_limit_up,
            "prev_was_turnover_lu": prev_was_turnover_lu,
            "is_b2_w2s_ready": is_b2_w2s_ready,
            "daily_anchor_score": daily_anchor_score,
            "limit_up_days_10d": limit_up_days_10d,
            "ret_20d_pct": round(ret_20d_pct, 2),
            "is_first_wave_dragon": is_first_wave_dragon,
            "limit_up_tag": (f"💧昨日缩量洗盘(量比{prev_vol_ratio_5d:.2f}) · {limit_up_tag}" if (is_shrink_wash and limit_up_tag) else limit_up_tag),
            "has_limit_up_gene": has_limit_up_gene,
            "prev_vol_ratio_5d": round(prev_vol_ratio_5d, 2),
            "is_shrink_wash": is_shrink_wash,
            "is_prev_vol_bear": is_prev_vol_bear,
            "open_gap_pct": open_gap_pct,
            "open_gap_ok": open_gap_ok,
            "intraday_vwap": intraday_vwap,
            "above_vwap": above_vwap,
            "intraday_tradable_rank": intraday_tradable_rank,
            "anti_chase_passed": anti_chase_passed,
            "technical_score": tech_score,
            "pa_score": pa_score,
            "sentiment_score": sent_score,
            "trade_plan": trade_plan,
            "technical": tech,
            "price_action": pa,
            "sentiment": sentiment,
        }

    def _pre_screen_full_market(
        self,
        snapshots: List[Dict[str, Any]],
        strategy: str,
        finalist_count: int = 24,
    ) -> List[Dict[str, Any]]:
        """
        Stage-1 Full-Market Funnel:
        Filter out 科创板(688/689), 北交所, ST stocks, illiquid or extreme-risk stocks across
        all 4,400+ 沪深A股, then rank by strategy-specific real-time PA & Quant snapshot signals
        to select the top finalists for Stage-2 120-day K-line deep evaluation.
        """
        scored: List[Tuple[float, Dict[str, Any]]] = []
        core_codes = {item["code"] for item in DEFAULT_CANDIDATE_POOL if is_tradable_hushen_a_share(item["code"])}
        dragon_codes = {item["code"] for item in DRAGON_CANDIDATE_POOL if is_tradable_hushen_a_share(item["code"])}
        prog_ratio = self._get_intraday_progress_ratio()

        # For B2 (chase_limit): fetch ALL prior trading day limit-up stocks across entire A-share market (100% Stage-1 recall!)
        prev_lu_codes_db: set = set()
        if strategy == "chase_limit":
            prev_lu_codes_db = self.provider.get_yesterday_limit_up_codes()

        # Sector Mainline Resonance (全市场板块主线共振统计: 统计各板块均涨与大涨股/涨停家数)
        sector_chg_map: Dict[str, List[float]] = {}
        sector_surge_cnt: Dict[str, int] = {}
        for q_s in snapshots:
            s_sec = q_s.get("sector") or "A股"
            s_chg = float(q_s.get("change_pct") or 0.0)
            sector_chg_map.setdefault(s_sec, []).append(s_chg)
            if s_chg >= 5.0:
                sector_surge_cnt[s_sec] = sector_surge_cnt.get(s_sec, 0) + 1
        hot_sectors = {
            sec
            for sec, chgs in sector_chg_map.items()
            if (len(chgs) >= 3 and (sum(chgs) / len(chgs)) >= 0.8) or sector_surge_cnt.get(sec, 0) >= 2
        }
        cold_sectors = {
            sec
            for sec, chgs in sector_chg_map.items()
            if len(chgs) >= 3 and (sum(chgs) / len(chgs)) <= -1.0 and sector_surge_cnt.get(sec, 0) == 0
        }

        for q in snapshots:
            code = q.get("code", "")
            name = q.get("name", "")
            if not is_tradable_hushen_a_share(code, name):
                continue

            price = float(q.get("price") or 0.0)
            amount = float(q.get("amount") or 0.0)
            vol_lots = float(q.get("volume") or 0.0)
            mcap = float(q.get("market_cap_billion") or 0.0)
            chg_pct = float(q.get("change_pct") or 0.0)
            vol_ratio = float(q.get("volume_ratio") or 1.0)
            turnover = float(q.get("turnover_rate") or 0.0)
            pe = float(q.get("pe_ttm") or 0.0)
            high = float(q.get("high") or price)
            low = float(q.get("low") or price)
            open_p = float(q.get("open") or price)

            # Time-normalized full-day projected amount & turnover (消除早盘/午盘/尾盘累计成交额的时间漂移)
            proj_amount = amount / prog_ratio
            proj_turnover = turnover / prog_ratio

            # Basic institutional liquidity & safety filter (cap price <= 85 RMB so 15k budget always buys >= 200 shares for T1 half-sell!)
            if price < 3.5 or price > 85.0:
                continue
            if proj_amount < 1.2e8 and mcap < 80.0 and code not in core_codes and code not in dragon_codes:
                continue
            is_chinext_q = code.startswith("300") or code.startswith("301")
            max_buyable_chg = 9.2 if is_chinext_q else 6.2
            if strategy == "limit_up":
                # 🚨 防马后炮过滤: 剔除已经涨停或拉升过高(>6.2% / >9.2%)导致散户根本没时间下单的股票！
                if chg_pct <= -4.5 or chg_pct > max_buyable_chg:
                    continue
            elif strategy == "chase_limit":
                # ⚡ B2 昨涨停弱转强开盘低吸预筛: 优先放行所有昨日涨停股，且聚焦今日健康高开 +0.5%~+3.5%(创业板+6.5%)
                prev_c_q = float(q.get("prev_close") or (price / max(1.0 + chg_pct / 100.0, 0.01)))
                open_gap_q = ((open_p / max(prev_c_q, 0.01)) - 1.0) * 100.0
                w2s_max_q = 6.5 if is_chinext_q else 3.5
                is_prev_lu_q = code in prev_lu_codes_db
                if len(prev_lu_codes_db) >= 20 and not is_prev_lu_q:
                    continue  # 仅当全市场昨日涨停池完整拉取成功(>=20只)时，才锁死只在昨日涨停池里挑 B2！
                if not is_prev_lu_q and not (0.5 <= open_gap_q <= w2s_max_q):
                    continue
                if open_p >= prev_c_q * (1.19 if is_chinext_q else 1.094) and (high - low) / max(prev_c_q, 0.01) < 0.012:
                    continue  # 剔除一字板
            else:
                if chg_pct <= -5.5 or chg_pct >= 8.8:
                    continue

            bar_range = max(high - low, price * 0.004, 0.01)
            close_pos = (price - low) / bar_range  # 0.0 (at low) -> 1.0 (at high)
            lower_wick = max(0.0, min(open_p, price) - low) / bar_range
            upper_wick = max(0.0, high - max(open_p, price)) / bar_range
            raw_vwap = (
                (amount / (vol_lots * 100.0))
                if (vol_lots > 0 and amount > 0)
                else ((open_p + high + low + price) / 4.0)
            )
            vwap = max(low, min(high, raw_vwap))
            above_vwap = price >= vwap * 0.996

            score = 50.0
            # Institutional liquidity & valuation bonus (using time-normalized projected amount)
            if proj_amount >= 8e8:
                score += 8.0
            elif proj_amount >= 3e8:
                score += 5.0
            if mcap >= 200.0:
                score += 6.0
            elif mcap >= 80.0:
                score += 3.0
            if 0.0 < pe <= 45.0:
                score += 5.0

            if strategy == "sniper":
                # Anti-chase + PA lower-wick demand support / moderate rise
                if -1.8 <= chg_pct <= 3.6:
                    score += 14.0
                elif chg_pct > 4.5 or chg_pct < -3.0:
                    score -= 20.0
                score += close_pos * 10.0 + lower_wick * 12.0
                if 0.8 <= vol_ratio <= 2.6:
                    score += 6.0
            elif strategy == "pa":
                # Strong Pin Bar (long lower wick) or strong bullish Marubozu close
                if lower_wick >= 0.42 and close_pos >= 0.60:
                    score += 18.0
                elif close_pos >= 0.80 and 1.0 <= chg_pct <= 5.5:
                    score += 15.0
                score += close_pos * 8.0
            elif strategy == "technical":
                # Momentum + Volume breakout
                if 1.2 <= chg_pct <= 6.2 and close_pos >= 0.72:
                    score += 16.0
                if 1.3 <= vol_ratio <= 4.5:
                    score += 10.0
                if 1.5 <= proj_turnover <= 12.0:
                    score += 6.0
            elif strategy == "sentiment":
                # Capital inflow + high trading activity
                if 1.0 <= chg_pct <= 6.8:
                    score += 14.0
                if proj_amount >= 15e8:
                    score += 12.0
                if vol_ratio >= 1.4:
                    score += 8.0
            elif strategy == "pullback":
                # Controlled pullback to support with lower-wick rejection & low volume
                if -3.2 <= chg_pct <= 1.2:
                    score += 16.0
                else:
                    score -= 12.0
                if vol_ratio <= 1.25:
                    score += 8.0
                score += lower_wick * 14.0 + close_pos * 6.0
            elif strategy == "chase_limit":
                # ⚡ B2 昨涨停弱转强开盘低吸预筛打分 (昨日涨停 + 今日健康高开 +0.5%~+3.5% 给最高分!)
                prev_c_s = float(q.get("prev_close") or (price / max(1.0 + chg_pct / 100.0, 0.01)))
                og_s = ((open_p / max(prev_c_s, 0.01)) - 1.0) * 100.0
                w2s_m = 6.5 if is_chinext_q else 3.5
                if code in prev_lu_codes_db:
                    score += 80.0
                if 0.5 <= og_s <= w2s_m:
                    score += 50.0
                elif -1.5 <= og_s < 0.5:
                    score += 12.0
                if mcap > 600.0:
                    score -= 14.0
                elif 25.0 <= mcap <= 350.0:
                    score += 10.0
                q_sec = q.get("sector") or "A股"
                if q_sec in hot_sectors:
                    score += 10.0
                elif q_sec in cold_sectors:
                    score -= 8.0
                if above_vwap:
                    score += 12.0
                if 3.0 <= proj_turnover <= 24.0:
                    score += 8.0
                if code in dragon_codes:
                    score += 10.0
            elif strategy == "limit_up":
                # 游龙低位首波起跳 + 板块主线共振加权 + 剔除大盘白马/长上影骗炮
                if mcap > 600.0:
                    score -= 18.0  # 剔除大盘权重白马
                elif 25.0 <= mcap <= 260.0:
                    score += 12.0  # 游资最爱的25亿~260亿高弹性流通盘
                if code in dragon_codes:
                    score += 16.0
                q_sec = q.get("sector") or "A股"
                if q_sec in hot_sectors:
                    score += 12.0  # 🔥 板块主线共振加权
                elif q_sec in cold_sectors:
                    score -= 10.0  # ❄️ 孤狼逆板块降权
                if not above_vwap or upper_wick > 0.32 or price < open_p:
                    score -= 25.0  # 严厉剔除盘中冲高回落破分时均价线/阴线骗炮股
                elif 0.5 <= chg_pct <= max_buyable_chg and close_pos >= 0.62:
                    score += 22.0  # 游龙起跳蓄势窗：稳站分时均线且尚未拉板，留足从容下单时间与利润空间
                elif -2.5 <= chg_pct < 1.0 and above_vwap:
                    score += 16.0  # 龙回头分时均线企稳低吸黄金窗
                if 5.0 <= proj_turnover <= 28.0:
                    score += 15.0  # 高换手游资活跃股特征
                elif 3.0 <= proj_turnover < 5.0:
                    score += 8.0
                if 1.4 <= vol_ratio <= 6.5:
                    score += 10.0
                if proj_amount >= 3.0e8:
                    score += 5.0
            else:
                # 'all': Three-pillar balanced pre-screen
                if -1.0 <= chg_pct <= 4.8:
                    score += 12.0
                score += close_pos * 10.0 + lower_wick * 8.0
                if 1.0 <= vol_ratio <= 3.0:
                    score += 6.0

            if code in core_codes:
                score += 4.0

            scored.append((score, q))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [item[1] for item in scored[:finalist_count]]

    def screen_recommendations(
        self,
        strategy: str = "sniper",
        top_n: int = 6,
        custom_codes: Optional[List[str]] = None,
        force_unlock: bool = False,
    ) -> Dict[str, Any]:
        """
        Scan the ENTIRE Shanghai & Shenzhen A-share market (strictly excluding 科创板 688/689 & ST stocks),
        run two-stage funnel evaluation, and return ranked stock recommendations with explicit
        entry and selling prices.
        Supports Daily Target Pool Lock (`_get_daily_locked_codes`) so Top picks stay fixed throughout
        the trading day while refreshing their live intraday prices, VWAP, and buy/sell signals.
        """
        strategy_titles = {
            "sniper": "🎯 高胜率PA+量化狙击策略（80%回测胜率同款 · 防追高过滤 + H1/H2/需求区企稳 + 移动保本锁利）",
            "pa": "🕯️ PA价格行为学优选策略（HH+HL多头结构 + Al Brooks H1/H2 + Pin Bar/吞没 + 需求区）",
            "technical": "📈 量化技术面突破策略（均线多头 + MACD金叉 + 量价齐升）",
            "sentiment": "🔥 消息与资金催化策略（研报/公告利好 + 主力资金净流入）",
            "pullback": "🛡️ PA需求区回踩 & 高2(H2)低吸策略（顺势缩量回调 + 订单块支撑高盈亏比）",
            "limit_up": "🔥 引擎A：低位缩量首波龙 (A3 · 20日≤28% + 缩量≤0.95 · 冰点熔断 + V2锁利)",
            "chase_limit": "⚡ 引擎B：昨涨停弱转强 (B2 · 09:25健康高开+1.5%~+3.5% · 昨量比≤2.2)",
            "all": "🌟 量化(40%) + PA价格行为(30%) + 消息情绪(30%) 三维共振优选",
        }
        strategy_title = strategy_titles.get(strategy, strategy_titles["all"])
        today_str = datetime.date.today().isoformat()
        session_k = self._session_lock_key(strategy)
        rec_cache_key = f"{today_str}:{session_k}:{top_n}"
        if not custom_codes and not force_unlock and rec_cache_key in self._rec_cache:
            c_ts, c_val = self._rec_cache[rec_cache_key]
            if (time.time() - c_ts) < 25.0:
                self._attach_pushed_buy_status(c_val.get("recommendations") or [], today_str)
                return c_val

        locked_codes = (
            self._get_daily_locked_codes(strategy, top_n)
            if (not custom_codes and not force_unlock)
            else None
        )

        selected: List[Dict[str, Any]] = []
        total_market_scanned = len(self.provider._active_universe_codes) or 4392
        deep_eval_count = 24

        if locked_codes:
            # 🔒 今日靶向池已锁定：实时拉取最新盘中价格，并校验是否有股票已涨停无法下单(若已涨停则自动剔除补位可买标的)
            def _eval_locked(code: str) -> Optional[Dict[str, Any]]:
                try:
                    q = self.provider.get_realtime_quote(code)
                    return self.evaluate_stock(
                        code, include_chart=False, preloaded_quote=q, fast_news=True
                    )
                except Exception:
                    return None

            tmp_locked: List[Dict[str, Any]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                for res in executor.map(_eval_locked, locked_codes):
                    if res is not None and is_tradable_hushen_a_share(
                        res["quote"]["code"], res["quote"]["name"]
                    ):
                        tmp_locked.append(res)

            # Only invalidate the locked pool if FEWER than 2 buyable stocks remain (never re-scan all 4,300 stocks every 20s just because 1 stock surged!)
            buyable_locked = [
                item for item in tmp_locked
                if (
                    -4.5 < float(item["quote"].get("change_pct") or 0.0)
                    <= (9.5 if (item["quote"]["code"].startswith("300") or item["quote"]["code"].startswith("301")) else 6.8)
                )
            ]
            if strategy == "limit_up" and len(buyable_locked) < 2:
                locked_codes = None
            else:
                selected = tmp_locked

        if not locked_codes:
            if custom_codes:
                filtered_custom = []
                for raw_c in custom_codes:
                    code, _, _ = self.provider.resolve_stock_code(raw_c)
                    if is_tradable_hushen_a_share(code):
                        filtered_custom.append(self.provider.get_realtime_quote(code))
                total_market_scanned = len(filtered_custom)
                finalists = filtered_custom
            else:
                full_market_snapshots = self.provider.scan_hushen_market()
                total_market_scanned = len(full_market_snapshots)
                f_cnt = 28 if strategy in ("limit_up", "chase_limit") else 18
                finalists = self._pre_screen_full_market(
                    full_market_snapshots, strategy=strategy, finalist_count=f_cnt
                )
                # For limit_up strategy, merge DRAGON_CANDIDATE_POOL stocks already in snap_map (zero serial HTTP calls)
                if strategy == "limit_up":
                    seen_f = {q.get("code") for q in finalists}
                    snap_map = {q.get("code"): q for q in full_market_snapshots}
                    for d_item in DRAGON_CANDIDATE_POOL:
                        if len(finalists) >= 34:
                            break
                        dc = d_item["code"]
                        if dc not in seen_f and dc in snap_map and is_tradable_hushen_a_share(dc):
                            dq = snap_map[dc]
                            dq_chg = float(dq.get("change_pct") or 0.0)
                            dq_max = 9.2 if (dc.startswith("300") or dc.startswith("301")) else 6.2
                            if -2.8 <= dq_chg <= dq_max:
                                seen_f.add(dc)
                                finalists.append(dq)

            def _eval_one(q: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                c = q.get("code", "")
                if not is_tradable_hushen_a_share(c, q.get("name", "")):
                    return None
                try:
                    return self.evaluate_stock(
                        c, include_chart=False, preloaded_quote=q, fast_news=True
                    )
                except Exception:
                    return None

            evaluated: List[Dict[str, Any]] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
                for res in executor.map(_eval_one, finalists):
                    if res is not None and is_tradable_hushen_a_share(
                        res["quote"]["code"], res["quote"]["name"]
                    ):
                        evaluated.append(res)

            if strategy == "sniper":
                evaluated.sort(
                    key=lambda x: (
                        1 if x.get("anti_chase_passed", True) else 0,
                        x.get("sniper_score", x["composite_score"]),
                        x["composite_score"],
                        x["pa_score"],
                        x["quote"]["code"],
                    ),
                    reverse=True,
                )
            elif strategy == "pa":
                evaluated.sort(
                    key=lambda x: (x["pa_score"], x["composite_score"], x["quote"]["code"]),
                    reverse=True,
                )
            elif strategy == "technical":
                evaluated.sort(
                    key=lambda x: (x["technical_score"], x["composite_score"], x["quote"]["code"]),
                    reverse=True,
                )
            elif strategy == "sentiment":
                evaluated.sort(
                    key=lambda x: (x["sentiment_score"], x["composite_score"], x["quote"]["code"]),
                    reverse=True,
                )
            elif strategy == "pullback":
                evaluated.sort(
                    key=lambda x: (
                        1 if -3.5 <= x["quote"]["change_pct"] <= 2.5 else 0,
                        x["pa_score"] + x["technical_score"],
                        x["quote"]["code"],
                    ),
                    reverse=True,
                )
            elif strategy == "chase_limit":
                # ⚡ B2 昨涨停弱转强排序: 优先 B2就绪 + 站稳均线可买(rank=5) + 竞价高开更强(+1.8%~+3.5%) + 活跃换手(>=5%)
                evaluated = [x for x in evaluated if x.get("chase_limit_rank", 0) > 0]
                evaluated.sort(
                    key=lambda x: (
                        1 if x.get("is_b2_w2s_ready", False) else 0,
                        x.get("chase_limit_rank", 0),
                        1 if float(x.get("open_gap_pct") or 0.0) >= (3.0 if str(x["quote"]["code"]).startswith(("300", "301")) else 1.8) else 0,
                        1 if float(x["quote"].get("turnover_rate") or 0.0) >= 5.0 else 0,
                        round(float(x.get("open_gap_pct") or 0.0), 2),
                        x.get("chase_limit_score", x["composite_score"]),
                        x["quote"]["code"],
                    ),
                    reverse=True,
                )
            elif strategy == "limit_up":
                # 🏆 RND#1 精简双硬门槛同步 (板块共振改为加分排序项、不作硬拦截，避免错杀先头部队领涨龙！):
                # 1) 剔除前日放量收阴出货 (is_prev_vol_bear)
                # 2) 开盘竞价区间 [-0.5%, +3.0%] (open_gap_ok)
                # (板块主线共振 sector_resonance_ok 仅作排序优先加分，不再一票拦截)
                pre_sec_map: Dict[str, List[float]] = {}
                for sn in (self.provider._cached_universe_snapshots or []):
                    sk = str(sn.get("sector") or "")
                    if sk:
                        pre_sec_map.setdefault(sk, []).append(float(sn.get("change_pct") or 0.0))
                for ev_it in evaluated:
                    sk_e = str(ev_it["quote"].get("sector") or "")
                    s_list = pre_sec_map.get(sk_e) or [float(ev_it["quote"].get("change_pct") or 0.0)]
                    s_avg = round(sum(s_list) / max(len(s_list), 1), 2)
                    ev_it["sector_avg_chg"] = s_avg
                    ev_it["sector_resonance_ok"] = (s_avg >= 0.5)
                    ev_it["rnd1_passed"] = (
                        (not ev_it.get("is_prev_vol_bear", False))
                        and bool(ev_it.get("open_gap_ok", False))
                    )
                evaluated = [
                    x for x in evaluated
                    if x.get("intraday_tradable_rank", 0) > 0 and not x.get("is_prev_vol_bear", False)
                ]
                evaluated.sort(
                    key=lambda x: (
                        1 if x.get("rnd1_passed", False) else 0,
                        1 if x.get("intraday_tradable_rank", 0) >= 3 else 0,
                        1 if x.get("has_limit_up_gene", False) else 0,
                        1 if x.get("open_gap_ok", False) else 0,
                        1 if x.get("is_shrink_wash", False) else 0,
                        1 if x.get("sector_resonance_ok", False) else 0,
                        x.get("intraday_tradable_rank", 0),
                        x.get("limit_up_days_10d", 0),
                        x.get("daily_anchor_score", 0.0),
                        x.get("limit_up_score", x["composite_score"]),
                        x["quote"]["code"],
                    ),
                    reverse=True,
                )
            else:
                evaluated.sort(
                    key=lambda x: (x["composite_score"], x["pa_score"], x["technical_score"], x["quote"]["code"]),
                    reverse=True,
                )

            selected = evaluated[:top_n]
            deep_eval_count = len(evaluated)
            if not custom_codes and selected:
                lock_snaps = {
                    x["quote"]["code"]: {
                        "price": float(x["quote"].get("price") or 0.0),
                        "name": str(x["quote"].get("name") or ""),
                    }
                    for x in selected
                }
                self._save_daily_locked_codes(strategy, [x["quote"]["code"] for x in selected], snapshots=lock_snaps)

        market = self.provider.get_market_overview()
        sh_idx = next((idx for idx in market.get("indices", []) if "上证" in str(idx.get("name", ""))), None)
        sh_chg_live = float(sh_idx.get("change_pct") or 0.0) if sh_idx else 0.0
        sh_price_live = float(sh_idx.get("price") or 0.0) if sh_idx else 0.0
        # 🏆 大盘5日线退潮防守监测 (5分钟缓存，0开销): 实盘40笔证明上证>=MA5胜率59.1%(+6631元)，上证<MA5胜率仅27.8%(-2035元)
        sh_ma5 = 0.0
        try:
            cache_m = getattr(self, "_sh_ma5_cache", None)
            if cache_m and (time.time() - cache_m[0]) < 300.0:
                sh_ma5 = cache_m[1]
            else:
                sh_ks = self.provider.get_index_kline_history("sh000001", limit=10)
                if sh_ks and len(sh_ks) >= 5:
                    sh_ma5 = round(sum(float(b["close"]) for b in sh_ks[-5:]) / 5.0, 2)
                    self._sh_ma5_cache = (time.time(), sh_ma5)
        except Exception:
            sh_ma5 = 0.0
        sh_below_ma5 = (sh_price_live > 0 and sh_ma5 > 0 and sh_price_live < sh_ma5)
        # 🌡️ A股短线 0-100 情绪综合温度计（上涨占比 / 炸板率 / 真实跌停数 / 昨涨停今日溢价 -> 分级仓位系数 0.0 / 0.5 / 1.0）
        thermo = self.provider.compute_market_sentiment_thermometer()
        thermo_score = float(thermo.get("score_0_100", 60.0))
        regime_mult = float(thermo.get("regime_mult", 1.0))
        is_ebb_regime = sh_below_ma5 or (regime_mult <= 0.5)
        sentiment_freeze = (
            bool(thermo.get("is_sentiment_freeze"))
            or (strategy == "limit_up" and sh_chg_live <= -1.50)
            or (strategy == "chase_limit" and sh_chg_live <= -1.20)
        )
        if sentiment_freeze:
            regime_mult = 0.0
        sentiment_freeze_msg = (
            f"🛡️【情绪冰点空仓熔断】情绪温度 {thermo_score:.1f}/100（上证 {sh_chg_live:+.2f}% · {thermo.get('summary', '')}），当前暂停新开仓/扫板、仅管理存量持仓！"
            if sentiment_freeze
            else (
                f"🟡【情绪分级半仓防守】上证({sh_price_live:.1f} vs MA5 {sh_ma5:.1f}) · {thermo.get('summary', '')}：单笔仓位自动按 ×{regime_mult:.1f} 控制，上午谨慎追买！"
                if (strategy in ("limit_up", "chase_limit") and is_ebb_regime)
                else ""
            )
        )

        # 🏆 Stage-2 Finalists MTF PA (15m+5m) + Real Sector Orthogonal Factors + LLM Announcement Risk Veto (Top 6)!
        if selected:
            # Compute real sector avg change from full-market cached snapshots
            sec_chg_map: Dict[str, List[float]] = {}
            for sn in (self.provider._cached_universe_snapshots or []):
                sk = str(sn.get("sector") or "")
                if sk:
                    sec_chg_map.setdefault(sk, []).append(float(sn.get("change_pct") or 0.0))

            def _enrich_mtf_and_ortho(it: Dict[str, Any]) -> None:
                c_code = it["quote"]["code"]
                c_name = it["quote"].get("name", "")
                real_ind = self.provider.get_real_industry(c_code, c_name)
                if real_ind:
                    it["quote"]["sector"] = real_ind
                b15 = self.provider.get_intraday_kline_history(c_code, period="15m", limit=40)
                b5 = self.provider.get_intraday_kline_history(c_code, period="5m", limit=40)
                mtf_r = self.mtf_pa_analyzer.analyze(bars_15m=b15, bars_5m=b5)
                it["mtf_pa"] = mtf_r
                s_vals = sec_chg_map.get(real_ind) or [float(it["quote"].get("change_pct") or 0.0)]
                sec_avg = round(sum(s_vals) / max(len(s_vals), 1), 2)
                it["sector_avg_chg"] = sec_avg
                it["sector_resonance_ok"] = (sec_avg >= 0.5)
                it["rnd1_passed"] = (
                    (not it.get("is_prev_vol_bear", False))
                    and bool(it.get("open_gap_ok", False))
                )
                it["orthogonal_factors"] = self.orthogonal_model.score(
                    pa_score=it.get("pa_score", 50),
                    mtf_pa_score=mtf_r.get("mtf_score", 50),
                    has_mtf=bool(mtf_r.get("available")),
                    limit_up_days_10d=int(it.get("limit_up_days_10d") or 0),
                    prev_vol_ratio_5d=float(it.get("prev_vol_ratio_5d") or 1.0),
                    intraday_vol_ratio=float(it["quote"].get("volume_ratio") or 1.0),
                    sector_avg_chg=sec_avg,
                    sh_below_ma5=is_ebb_regime,
                    sh_chg_pct=sh_chg_live,
                )
                # 🚨 LLM 公告一票否决排雷器 (仅对 Top 6 标的拉取近7日真实公告/新闻)
                try:
                    real_news = self.provider.get_stock_news(c_code, count=6)
                    it["risk_veto_info"] = evaluate_announcement_risk_veto(c_code, c_name, real_news)
                except Exception as e:
                    it["risk_veto_info"] = {
                        "risk_veto": False,
                        "reason": f"公告拉取异常({e})",
                        "source": "error_skip",
                        "checked_count": 0,
                    }

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex_mtf:
                list(ex_mtf.map(_enrich_mtf_and_ortho, selected))

            # Always demote risk_veto=True stocks to the bottom so they are NEVER Top 1/2!
            if strategy == "limit_up" and not locked_codes:
                selected.sort(
                    key=lambda x: (
                        0 if (x.get("risk_veto_info") or {}).get("risk_veto") else 1,
                        1 if x.get("intraday_tradable_rank", 0) >= 3 else 0,
                        1 if x.get("is_first_wave_dragon", False) else 0,
                        1 if x.get("has_limit_up_gene", False) else 0,
                        1 if x.get("is_shrink_wash", False) else (1 if float(x.get("prev_vol_ratio_5d") or 9.9) <= 0.95 else 0),
                        int((x.get("orthogonal_factors") or {}).get("orthogonal_composite", 50)),
                        x.get("limit_up_score", x["composite_score"]),
                    ),
                    reverse=True,
                )
            else:
                selected.sort(
                    key=lambda x: 0 if (x.get("risk_veto_info") or {}).get("risk_veto") else 1,
                    reverse=True,
                )

        recommendations = []
        for rank, item in enumerate(selected, start=1):
            q = item["quote"]
            tp = item["trade_plan"]
            tech = item["technical"]
            pa = item["price_action"]
            sent = item["sentiment"]
            comp_s = (
                item.get("chase_limit_score", item["composite_score"])
                if strategy == "chase_limit"
                else (
                    item.get("limit_up_score", item["composite_score"])
                    if strategy == "limit_up"
                    else (item.get("sniper_score", item["composite_score"]) if strategy == "sniper" else item["composite_score"])
                )
            )
            pa_sig = pa["bullish_pa_signals"][0] if pa["bullish_pa_signals"] else ""
            if strategy == "chase_limit" and item.get("chase_limit_tag"):
                top_pa_sig = f"{item['chase_limit_tag']} | {pa_sig}" if pa_sig else item["chase_limit_tag"]
            elif strategy == "limit_up" and item.get("limit_up_tag"):
                top_pa_sig = f"{item['limit_up_tag']} | {pa_sig}" if pa_sig else item["limit_up_tag"]
            else:
                top_pa_sig = pa_sig

            recommendations.append({
                "rank": rank,
                "code": q["code"],
                "name": q["name"],
                "sector": q["sector"],
                "price": q["price"],
                "open": q.get("open", q["price"]),
                "change_pct": q["change_pct"],
                "volume_ratio": q["volume_ratio"],
                "turnover_rate": q["turnover_rate"],
                "composite_score": comp_s,
                "sniper_score": item.get("sniper_score", item["composite_score"]),
                "limit_up_score": item.get("limit_up_score", item["composite_score"]),
                "limit_up_tag": item.get("limit_up_tag", ""),
                "has_limit_up_gene": item.get("has_limit_up_gene", False),
                "ret_20d_pct": item.get("ret_20d_pct", 0.0),
                "is_first_wave_dragon": item.get("is_first_wave_dragon", False),
                "prev_vol_ratio_5d": item.get("prev_vol_ratio_5d", 1.0),
                "is_shrink_wash": item.get("is_shrink_wash", False),
                "is_prev_vol_bear": item.get("is_prev_vol_bear", False),
                "open_gap_pct": item.get("open_gap_pct", 0.0),
                "open_gap_ok": item.get("open_gap_ok", True),
                "sector_avg_chg": item.get("sector_avg_chg", 0.0),
                "sector_resonance_ok": item.get("sector_resonance_ok", True),
                "rnd1_passed": item.get("rnd1_passed", True),
                "prev_was_limit_up": item.get("prev_was_limit_up", False),
                "is_b2_w2s_ready": item.get("is_b2_w2s_ready", False),
                "intraday_vwap": item.get("intraday_vwap", q["price"]),
                "above_vwap": item.get("above_vwap", True),
                "intraday_tradable_rank": item.get("intraday_tradable_rank", 2),
                "anti_chase_passed": item.get("anti_chase_passed", True),
                "technical_score": item["technical_score"],
                "pa_score": item["pa_score"],
                "sentiment_score": item["sentiment_score"],
                "action": tp["action"],
                "badge_class": tp["badge_class"],
                # Explicit Entry & Sell Prices (anchored within today's [day_low, day_high])
                "day_low": tp["day_low"],
                "day_high": tp["day_high"],
                "day_range": tp["day_range"],
                "entry_zone": tp["entry_zone"],
                "entry_aggressive_price": tp["entry_aggressive_price"],
                "entry_pullback_price": tp["entry_pullback_price"],
                "ideal_avg_entry": tp["ideal_avg_entry"],
                "pa_demand_zone": tp["pa_demand_zone"],
                "sell_tp1_price": tp["sell_tp1_price"],
                "sell_tp1_upside_pct": tp["sell_tp1_upside_pct"],
                "sell_tp2_price": tp["sell_tp2_price"],
                "target_price": tp["target_price"],
                "expected_upside_pct": tp["expected_upside_pct"],
                "breakeven_sell_price": tp["breakeven_sell_price"],
                "stop_loss": tp["stop_loss"],
                "risk_downside_pct": tp["risk_downside_pct"],
                "risk_reward_ratio": tp["risk_reward_ratio"],
                "dynamic_exit_price": tp["dynamic_exit_price"],
                "is_consecutive_strong": tp["is_consecutive_strong"],
                "consec_limit_ups": tp["consec_limit_ups"],
                "holding_advice": tp["holding_advice"],
                "suggested_position": tp["suggested_position"],
                "pa_structure": pa["market_structure"],
                "pa_setup": pa["al_brooks_setup"],
                "top_pa_signal": top_pa_sig,
                "top_bullish_signals": tech["bullish_signals"][:2],
                "top_catalyst": sent["core_catalysts"][0] if sent["core_catalysts"] else "",
                "risk_warning": (
                    f"🚨 公告排雷一票否决: {(item.get('risk_veto_info') or {}).get('reason', '')}"
                    if (item.get("risk_veto_info") or {}).get("risk_veto")
                    else (sent["risk_warnings"][0] if sent["risk_warnings"] else "")
                ),
                "risk_veto": bool((item.get("risk_veto_info") or {}).get("risk_veto", False)),
                "risk_veto_reason": str((item.get("risk_veto_info") or {}).get("reason") or ""),
                "risk_veto_source": str((item.get("risk_veto_info") or {}).get("source") or ""),
            })

        self._attach_pushed_buy_status(recommendations, today_str)
        result_payload = {
            "strategy": strategy,
            "strategy_title": strategy_title,
            "market_overview": market,
            "sh_price": round(sh_price_live, 2),
            "sh_ma5": round(sh_ma5, 2),
            "sh_below_ma5": is_ebb_regime,
            "sentiment_thermometer": thermo,
            "sentiment_score_0_100": thermo_score,
            "regime_mult": regime_mult,
            "sentiment_freeze": sentiment_freeze,
            "sentiment_freeze_msg": sentiment_freeze_msg,
            "total_scanned": total_market_scanned,
            "deep_evaluated": deep_eval_count,
            "is_daily_locked": not bool(custom_codes),
            "locked_date": today_str,
            "board_filter": "沪深A股全市场（已剔除688/689科创板、北交所及ST股）",
            "recommendations": recommendations,
        }
        if not custom_codes and recommendations:
            self._rec_cache[rec_cache_key] = (time.time(), result_payload)
        return result_payload

    def _attach_pushed_buy_status(self, recommendations: List[Dict[str, Any]], today_str: str) -> None:
        """Annotate each recommended stock with whether auto-patrol actually pushed a BUY alert today."""
        pushed_today: Dict[str, Dict[str, Any]] = {}
        try:
            import re
            sig_fp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pushed_signals_log.json")
            if os.path.exists(sig_fp):
                raw = json.loads(open(sig_fp, "r", encoding="utf-8").read())
                if isinstance(raw, list):
                    for s in raw:
                        if str(s.get("type") or "").upper() != "BUY":
                            continue
                        t_str = str(s.get("time") or "")
                        if not t_str.startswith(today_str):
                            continue
                        m_c = re.search(r"\((\d{6})\)", str(s.get("title") or ""))
                        if not m_c:
                            continue
                        c_code = m_c.group(1)
                        if c_code in pushed_today:
                            continue
                        m_p = re.search(r"建议买入价\s*([0-9]+(?:\.[0-9]+)?)", str(s.get("detail") or ""))
                        pushed_today[c_code] = {
                            "time": t_str[11:16],
                            "price": float(m_p.group(1)) if m_p else 0.0,
                        }
        except Exception:
            pass
        for r in recommendations:
            info = pushed_today.get(str(r.get("code") or ""))
            r["pushed_buy_today"] = bool(info)
            r["pushed_buy_time"] = info["time"] if info else ""
            r["pushed_buy_price"] = info["price"] if info else 0.0
