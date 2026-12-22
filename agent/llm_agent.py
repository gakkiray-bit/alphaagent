"""
Multi-Provider LLM Stock Agent with Tool-Calling & Quantitative + Price Action Expert Fallback.
Supports:
  1. Google Gemini API (gemini-2.5-flash / gemini-2.5-pro)
  2. OpenAI-Compatible APIs (DeepSeek, Qwen/DashScope, OpenAI, Moonshot, etc.)
  3. Built-in Quant + Price Action (PA) + Sentiment Expert Engine (works out-of-the-box)
"""

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .data_provider import AShareDataProvider, DEFAULT_CANDIDATE_POOL, EXTENDED_STOCK_MAP
from .recommender import StockRecommender


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"

SYSTEM_PROMPT = """你是一位资深的A股（中国证券市场）首席策略分析师Agent，精通【量化技术指标 + PA价格行为学 (Price Action) + 消息情绪面】三维共振交易体系。
你的核心分析框架由三大支柱构成：
1. 【量化技术指标分析】（权重40%）：
   - 均线系统（MA5/MA10/MA20/MA60多空排列与乖离率）
   - 趋势与动量指标（MACD的DIF/DEA、水上金叉/死叉、红绿柱变化，RSI强弱，KDJ拐点，BOLL轨道）
   - 量价关系与资金面（量比、换手率、放量上攻/缩量回调、主力资金净流入）

2. 【PA 价格行为学分析 (Price Action — Al Brooks / Lance Beggs / Wyckoff)】（权重30%）：
   - 市场波段结构（Swing High/Low 分型高低点、HH+HL多头趋势结构、LH+LL空头结构、宽幅/紧密交易区间 TTR）
   - 结构突破与假突破（BOS顺势结构突破、CHoCH结构反转、Wyckoff Spring / 2B破底翻诱空、Upthrust上冲回落诱多）
   - Al Brooks 市场周期与入场模型（Always-In方向、Spike & Channel急速与通道、多头微观通道 Micro-Channel、高1/高2 [H1/H2] 两段式顺势回撤买点、K线重叠度）
   - 关键裸K形态（看涨/看跌 Pin Bar 长影线拒绝、看涨/看跌吞没 Engulfing、Inside Bar 孕线收敛突破、大阳趋势柱 Marubozu）
   - 机构供需区与失衡缺口（Demand Zone 多头需求区/订单块、Supply Zone 空头供给区、FVG 价格失衡缺口）

3. 【消息面与市场情绪分析】（权重30%）：
   - 实时个股新闻、上市公司公告、券商研报评级与机构调研动向
   - 行业板块景气度、政策催化逻辑与大盘情绪周期定位

输出原则：
- 严格遵循A股市场习惯（红涨绿跌、T+1交易制度、10%/20%涨跌幅限制）。
- 所有分析必须引用工具返回的真实指标与PA结构点位（如最新价、波段高低点、需求区、供给区、H1/H2、Pin Bar、MA20、MACD），严禁编造价格。
- 给出清晰的操作评级、结合PA需求区与信号K线的建仓区间、基于波段结构低点的严格止损位、基于供给区的目标止盈位与仓位建议。
"""


class AShareLLMAgent:
    """Autonomous A-Share Analysis & Recommendation Agent (Quant + PA + Sentiment)."""

    def __init__(self, recommender: Optional[StockRecommender] = None):
        self.provider = AShareDataProvider()
        self.recommender = recommender or StockRecommender(self.provider)
        self.config = self._load_config()

    def _load_config(self) -> Dict[str, str]:
        cfg = {
            "provider": os.environ.get("LLM_PROVIDER", "auto"),
            "gemini_api_key": os.environ.get("GEMINI_API_KEY", ""),
            "gemini_model": os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
            "openai_api_key": os.environ.get("OPENAI_API_KEY", ""),
            "openai_base_url": os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com/v1"),
            "openai_model": os.environ.get("OPENAI_MODEL", "deepseek-chat"),
        }
        if CONFIG_PATH.exists():
            try:
                saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                for k, v in saved.items():
                    if v is not None and str(v).strip() != "":
                        cfg[k] = str(v).strip()
            except Exception:
                pass
        return cfg

    def save_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        for k in (
            "provider",
            "gemini_api_key",
            "gemini_model",
            "openai_api_key",
            "openai_base_url",
            "openai_model",
        ):
            if k in updates and updates[k] is not None:
                self.config[k] = str(updates[k]).strip()
        try:
            CONFIG_PATH.write_text(
                json.dumps(self.config, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        return self.get_public_config()

    def get_public_config(self) -> Dict[str, Any]:
        def _mask(key: str) -> str:
            if not key or len(key) < 8:
                return ""
            return f"{key[:4]}...{key[-4:]}"

        active_mode = self._resolve_active_provider()
        return {
            "provider": self.config.get("provider", "auto"),
            "active_engine": active_mode,
            "gemini_key_configured": bool(self.config.get("gemini_api_key")),
            "gemini_key_masked": _mask(self.config.get("gemini_api_key", "")),
            "gemini_model": self.config.get("gemini_model", "gemini-2.5-flash"),
            "openai_key_configured": bool(self.config.get("openai_api_key")),
            "openai_key_masked": _mask(self.config.get("openai_api_key", "")),
            "openai_base_url": self.config.get("openai_base_url", "https://api.deepseek.com/v1"),
            "openai_model": self.config.get("openai_model", "deepseek-chat"),
        }

    def _resolve_active_provider(self) -> str:
        pref = self.config.get("provider", "auto")
        if pref == "gemini" and self.config.get("gemini_api_key"):
            return "gemini"
        if pref == "openai" and self.config.get("openai_api_key"):
            return "openai"
        if pref == "builtin":
            return "builtin"
        if self.config.get("gemini_api_key"):
            return "gemini"
        if self.config.get("openai_api_key"):
            return "openai"
        return "builtin"

    # -------------------------------------------------------------------------
    # High-level Agent Actions
    # -------------------------------------------------------------------------
    def analyze_stock_with_report(self, stock_input: str) -> Dict[str, Any]:
        """Evaluate a stock across Quant + PA + Sentiment and generate a Markdown report."""
        eval_data = self.recommender.evaluate_stock(stock_input, include_chart=True)
        pa = eval_data["price_action"]
        tool_traces = [
            {
                "tool": "get_realtime_quote",
                "input": stock_input,
                "summary": f"获取 {eval_data['quote']['name']}({eval_data['quote']['code']}) 前复权行情: {eval_data['quote']['price']}元 ({eval_data['quote']['change_pct']}%)",
            },
            {
                "tool": "compute_technical_indicators",
                "input": eval_data["quote"]["code"],
                "summary": f"计算 MA/MACD/RSI/KDJ/BOLL 及量价关系 -> 量化指标得分: {eval_data['technical_score']}/100",
            },
            {
                "tool": "analyze_price_action",
                "input": eval_data["quote"]["code"],
                "summary": f"识别 PA 市场结构 ({pa['market_structure'][:14]})、Al Brooks 周期与供需区 -> PA得分: {eval_data['pa_score']}/100",
            },
            {
                "tool": "analyze_news_sentiment",
                "input": eval_data["quote"]["code"],
                "summary": f"扫描 {eval_data['sentiment']['counts']['total']} 条最新资讯与研报 -> 消息情绪得分: {eval_data['sentiment_score']}/100",
            },
        ]

        prompt = (
            f"请基于以下A股实时【量化技术面 + PA价格行为学 + 消息情绪面】三维数据，为【{eval_data['quote']['name']} ({eval_data['quote']['code']})】"
            f"撰写一份结构清晰、专业详实的深度分析与投资建议报告：\n\n"
            f"```json\n{json.dumps(self._strip_chart(eval_data), ensure_ascii=False, indent=2)}\n```"
        )
        report_md, engine_used = self._generate_llm_or_fallback(
            prompt, fallback_fn=lambda: self._build_stock_markdown_report(eval_data)
        )
        eval_data["agent_report"] = report_md
        eval_data["engine_used"] = engine_used
        eval_data["tool_traces"] = tool_traces
        return eval_data

    def chat(self, user_message: str, history: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
        msg = user_message.strip()
        tool_traces: List[Dict[str, str]] = []
        context_data: Dict[str, Any] = {}

        matched_codes: List[str] = []
        for m in re.findall(r"\b(\d{6})\b", msg):
            if m not in matched_codes:
                matched_codes.append(m)

        for name, (code, _, _) in EXTENDED_STOCK_MAP.items():
            if name in msg and code not in matched_codes:
                matched_codes.append(code)

        wants_recommend = any(
            kw in msg
            for kw in ("推荐", "选股", "买什么", "潜力", "龙头", "筛选", "机会", "金股", "牛股", "标的")
        )

        if matched_codes:
            stock_evaluations = []
            for code in matched_codes[:2]:
                ev = self.recommender.evaluate_stock(code, include_chart=False)
                stock_evaluations.append(ev)
                tool_traces.append({
                    "tool": "evaluate_stock_3d",
                    "input": code,
                    "summary": (
                        f"三维诊断 {ev['quote']['name']}({ev['quote']['code']}): "
                        f"综合 {ev['composite_score']}分 (量化 {ev['technical_score']} / PA价格行为 {ev['pa_score']} / 情绪 {ev['sentiment_score']}) -> {ev['trade_plan']['action']}"
                    ),
                })
            context_data["evaluated_stocks"] = stock_evaluations

        if wants_recommend or not matched_codes:
            strat = "sniper"
            if any(k in msg for k in ("涨停", "打板", "冲板", "封板", "龙回头", "妖股", "连板", "捉涨停")):
                strat = "limit_up"
            elif any(k in msg for k in ("狙击", "高胜率", "防追高", "保本")):
                strat = "sniper"
            elif any(k in msg.upper() for k in ("PA", "价格行为", "裸K", "PIN BAR", "PINBAR", "高2", "H2", "需求区", "订单块", "破底翻")):
                strat = "pa"
            elif any(k in msg for k in ("技术", "突破", "金叉", "均线", "MACD")):
                strat = "technical"
            elif any(k in msg for k in ("消息", "情绪", "利好", "热点", "研报", "资金")):
                strat = "sentiment"
            elif any(k in msg for k in ("回踩", "低吸", "超跌", "反弹")):
                strat = "pullback"
            elif any(k in msg for k in ("三维", "综合")):
                strat = "all"

            rec_data = self.recommender.screen_recommendations(strategy=strat, top_n=5)
            tool_traces.append({
                "tool": "screen_recommendations",
                "input": f"strategy={strat}, top_n=5",
                "summary": (
                    f"执行【{rec_data['strategy_title']}】扫描 {rec_data['total_scanned']} 只核心标的，"
                    f"筛选出 Top 5 优选股票（榜首: {rec_data['recommendations'][0]['name']} 综合{rec_data['recommendations'][0]['composite_score']}分 / PA {rec_data['recommendations'][0]['pa_score']}分）"
                ),
            })
            context_data["recommendations"] = rec_data

        prompt = (
            f"用户问题：{msg}\n\n"
            f"Agent已调用A股实时工具获取以下【量化技术面 + PA价格行为学 + 消息情绪面】三维数据：\n"
            f"```json\n{json.dumps(context_data, ensure_ascii=False, indent=2)}\n```\n"
            f"请直接回答用户问题，给出有理有据的量化指标解读、PA价格行为结构拆解（波段高低点、Al Brooks H1/H2、Pin Bar/吞没、需求区/供给区）、消息情绪研判和具体交易计划。"
        )

        reply_md, engine_used = self._generate_llm_or_fallback(
            prompt,
            fallback_fn=lambda: self._build_chat_fallback_reply(msg, context_data),
            history=history,
        )

        return {
            "reply": reply_md,
            "engine_used": engine_used,
            "tool_traces": tool_traces,
            "context_summary": {
                "stocks_analyzed": [
                    x["quote"]["code"] for x in context_data.get("evaluated_stocks", [])
                ],
                "has_recommendations": "recommendations" in context_data,
            },
        }

    # -------------------------------------------------------------------------
    # LLM API Callers (Gemini & OpenAI-compatible)
    # -------------------------------------------------------------------------
    def _generate_llm_or_fallback(
        self,
        prompt: str,
        fallback_fn: Any,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> Tuple[str, str]:
        mode = self._resolve_active_provider()
        if mode == "gemini":
            try:
                text = self._call_gemini(prompt, history=history)
                if text:
                    return text, f"Google Gemini ({self.config.get('gemini_model', 'gemini-2.5-flash')})"
            except Exception as e:
                fallback_text = fallback_fn()
                return (
                    f"> **提示**：Gemini API 调用未成功（`{e}`），已自动切换至内置【量化+PA价格行为+情绪】专家引擎生成报告。\n\n{fallback_text}",
                    "内置三维专家引擎 (Fallback)",
                )
        elif mode == "openai":
            try:
                text = self._call_openai_compatible(prompt, history=history)
                if text:
                    return text, f"LLM ({self.config.get('openai_model', 'deepseek-chat')})"
            except Exception as e:
                fallback_text = fallback_fn()
                return (
                    f"> **提示**：LLM API 调用未成功（`{e}`），已自动切换至内置【量化+PA价格行为+情绪】专家引擎生成报告。\n\n{fallback_text}",
                    "内置三维专家引擎 (Fallback)",
                )

        return fallback_fn(), "内置A股【量化+PA价格行为+情绪】专家引擎"

    def _call_gemini(
        self, prompt: str, history: Optional[List[Dict[str, str]]] = None
    ) -> str:
        api_key = self.config["gemini_api_key"]
        model = self.config.get("gemini_model") or "gemini-2.5-flash"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={api_key}"
        )
        contents = []
        if history:
            for h in history[-6:]:
                role = "user" if h.get("role") == "user" else "model"
                contents.append({"role": role, "parts": [{"text": str(h.get("content", ""))}]})
        contents.append({"role": "user", "parts": [{"text": prompt}]})

        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.35, "maxOutputTokens": 2048},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates") or []
            if candidates:
                parts = candidates[0].get("content", {}).get("parts") or []
                return "".join(p.get("text", "") for p in parts).strip()
        raise RuntimeError("Empty Gemini response")

    def _call_openai_compatible(
        self, prompt: str, history: Optional[List[Dict[str, str]]] = None
    ) -> str:
        api_key = self.config["openai_api_key"]
        base_url = (self.config.get("openai_base_url") or "https://api.deepseek.com/v1").rstrip("/")
        model = self.config.get("openai_model") or "deepseek-chat"
        url = f"{base_url}/chat/completions"

        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        if history:
            for h in history[-6:]:
                role = "user" if h.get("role") == "user" else "assistant"
                messages.append({"role": role, "content": str(h.get("content", ""))})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.35,
            "max_tokens": 2048,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if choices:
                return str(choices[0].get("message", {}).get("content", "")).strip()
        raise RuntimeError("Empty OpenAI-compatible response")

    # -------------------------------------------------------------------------
    # Structured 3-Pillar Markdown Report Builders (Quant + PA + Sentiment)
    # -------------------------------------------------------------------------
    @staticmethod
    def _strip_chart(eval_data: Dict[str, Any]) -> Dict[str, Any]:
        copy_data = dict(eval_data)
        if "technical" in copy_data:
            tech_copy = dict(copy_data["technical"])
            tech_copy.pop("chart_series", None)
            copy_data["technical"] = tech_copy
        return copy_data

    def _build_stock_markdown_report(self, d: Dict[str, Any]) -> str:
        q = d["quote"]
        tp = d["trade_plan"]
        tech = d["technical"]
        ind = tech["indicators"]
        lv = tech["key_levels"]
        pa = d["price_action"]
        sw = pa["swing_levels"]
        zn = pa["zones"]
        bstats = pa["bar_stats_10d"]
        sent = d["sentiment"]

        chg_sign = "+" if q["change_pct"] >= 0 else ""
        bull_lines = "\n".join(f"- ✅ {s}" for s in tech["bullish_signals"])
        bear_lines = "\n".join(f"- ⚠️ {s}" for s in tech["bearish_signals"])
        pa_bull_lines = "\n".join(f"- 🕯️ {s}" for s in pa["bullish_pa_signals"])
        pa_bear_lines = "\n".join(f"- 🛡️ {s}" for s in pa["bearish_pa_signals"])
        pa_patterns_str = "；".join(
            f"`{p['date']}` {p['name']}" for p in pa["recent_bar_patterns"]
        )
        cat_lines = "\n".join(f"- 🔥 {c}" for c in sent["core_catalysts"])
        risk_lines = "\n".join(f"- ⚠️ {r}" for r in sent["risk_warnings"])

        return f"""### 📊 {q['name']}（{q['code']}）三维深度研判报告（量化 × PA价格行为 × 消息情绪）

#### 一、 核心结论与三维评分
- **三维综合评分**：**{d['composite_score']} / 100**（量化技术 `{d['technical_score']}` × 40% + **PA价格行为 `{d['pa_score']}` × 30%** + 消息情绪 `{d['sentiment_score']}` × 30%）
- **操作评级**：**【{tp['action']}】**（策略模型：{tp['strategy_type']}）
- **最新前复权行情**：`{q['price']} 元`（今日涨跌幅 `{chg_sign}{q['change_pct']}%`，量比 `{q['volume_ratio']}`，换手率 `{q['turnover_rate']}%`）

---

#### 二、 PA 价格行为学（Price Action）深度拆解
1. **市场波段结构（Market Structure）与主导方向**：
   - **当前结构定义**：**{pa['market_structure']}**（`{pa['always_in_direction']}`）
   - **关键分型点位**：最近波段高点 `SH = {sw['last_swing_high']} 元`（前高 `{sw['prev_swing_high']} 元`），最近波段低点 `SL = {sw['last_swing_low']} 元`（前低 `{sw['prev_swing_low']} 元`）。
   - **结构突破/假突破事件**：`{pa['structure_event']}`。
2. **Al Brooks 市场周期与顺势回撤计数（H1 / H2）**：
   - **所处周期**：`{pa['brooks_cycle']}`
   - **高胜率入场模型**：**{pa['al_brooks_setup']}**
   - **近10日K线微观统计**：多头趋势阳线 `{bstats['bull_trend_bars']}` 根 / 空头趋势阴线 `{bstats['bear_trend_bars']}` 根 / 十字星 `{bstats['doji_bars']}` 根 / 重叠K线 `{bstats['overlap_bars']}` 根（多头微观通道长度：`{bstats['bull_micro_channel_len']}` 连K）。
3. **关键裸K形态与机构供需区（Order Blocks & FVG）**：
   - **近期关键K线形态**：{pa_patterns_str}
   - **机构多头需求区（Demand Zone / 订单块低吸带）**：**`{zn['demand_zone_str']}`**
   - **上方空头供给区（Supply Zone / 抛压密集带）**：**`{zn['supply_zone_str']}`**
   - **FVG 失衡缺口追踪**：`{"；".join(zn['bullish_fvgs'])}`
4. **PA 价格行为多空信号汇总**：
{pa_bull_lines}
{pa_bear_lines}

---

#### 三、 量化技术指标解析（均线、MACD、RSI、KDJ、BOLL、量价）
1. **均线系统（{tech['trend_rating']}）**：
   - 收盘价 `{ind['close']}` 元，`MA5={ind['ma5']}`、`MA10={ind['ma10']}`、生命线 `MA20={ind['ma20']}`、季线 `MA60={ind['ma60']}`。
2. **动量与摆动指标**：
   - **MACD(12,26,9)**：`DIF={ind['macd_dif']}`，`DEA={ind['macd_dea']}`，`MACD柱={ind['macd_hist']}`。
   - **RSI & KDJ & BOLL**：`RSI(14)={ind['rsi14']}`；`KDJ(J={ind['kdj_j']})`；布林带中轨 `{ind['boll_mid']}` 元（上轨 `{ind['boll_upper']}` / 下轨 `{ind['boll_lower']}`）。
3. **量价配合度**：`{tech['volume_price_status']}`（5日量比 `{ind['vol_ratio_5d']}x`）。
4. **量化技术信号**：
{bull_lines}
{bear_lines}

---

#### 四、 消息面与市场情绪分析
- **情绪评分与周期**：**{sent['sentiment_score']} 分 — {sent['sentiment_label']}**，处于 **{sent['emotion_cycle']}**。
- **核心利好催化逻辑**：
{cat_lines}
- **潜在风险排查**：
{risk_lines}

---

#### 五、 📥 建仓买入价格建议 与 📤 卖出止盈/止损价格建议
| 操作方向 | 档位与执行类型 | **建议执行价格** | 仓位比例与实战执行纪律 |
| :---: | :--- | :--- | :--- |
| **📥 建仓建议 1** | **右侧/头仓试探买入价** | **`{tp['entry_aggressive_price']} 元`** | **配置 40% 计划仓位**：适合盘中分时均线附近或突破信号K高点时建立底仓，防止强势踏空 |
| **📥 建仓建议 2** | **PA需求区/均线挂单低吸价** | **`{tp['entry_pullback_price']} 元`** | **配置 60% 主力仓位**：依托 PA 订单块需求区 (`{tp['pa_demand_zone']}`) 与 MA10/MA20 支撑挂单低吸，**目标综合建仓均价约 `{tp['ideal_avg_entry']} 元`** |
| **📤 卖出建议 1** | **第一止盈卖出价 (T1 减半仓)** | **`{tp['sell_tp1_price']} 元`** (`+{tp['sell_tp1_upside_pct']}%`) | **逢高卖出 50% 仓位**：对应前波段高点/供给区下沿阻力，先落袋一半利润，并将剩余底仓推保本 |
| **📤 卖出建议 2** | **第二目标卖出价 (T2 清仓止盈)** | **`{tp['sell_tp2_price']} 元`** (`+{tp['expected_upside_pct']}%`) | **卖出剩余 50% 仓位**：对应上方供给区 (`{tp['pa_supply_zone']}`) 与波段主升目标位，预估盈亏比 **{tp['risk_reward_ratio']} : 1** |
| **🛡️ 卖出建议 3** | **移动保本锁利卖出价 (1R推保本)** | **`{tp['breakeven_sell_price']} 元`** | 当股价上冲突破 `{tp['breakeven_trigger_price']} 元` 后若出现冲高回落，跌破 `{tp['breakeven_sell_price']} 元` 立即止盈离场，绝不由盈转亏 |
| **🚨 卖出建议 4** | **PA结构破位止损卖出价** | **`{tp['stop_loss']} 元`** (`-{tp['risk_downside_pct']}%`) | 置于 PA 最近波段低点 (`SL: {sw['last_swing_low']} 元`) 下方，收盘有效跌破代表多头结构失效，无条件卖出离场 |

- **建议总仓位配置**：**{tp['suggested_position']}**
"""

    def _build_chat_fallback_reply(self, msg: str, ctx: Dict[str, Any]) -> str:
        parts: List[str] = []
        if "evaluated_stocks" in ctx and ctx["evaluated_stocks"]:
            for ev in ctx["evaluated_stocks"]:
                parts.append(self._build_stock_markdown_report(ev))

        if "recommendations" in ctx:
            rec = ctx["recommendations"]
            mkt = rec["market_overview"]
            idx_summary = " | ".join(
                f"**{x['name']}** `{x['price']}` ({'+' if x['change_pct']>=0 else ''}{x['change_pct']}%)"
                for x in mkt["indices"]
            )
            parts.append(f"### 🎯 A股三维智能选股推荐雷达 — {rec['strategy_title']}\n")
            parts.append(f"- **大盘环境定性**：{mkt['market_regime']}\n- **核心指数表现**：{idx_summary}\n")
            parts.append(
                "| 排名 | 代码 | 名称 | 最新价 | 综合分 | 📥 头仓价 / 低吸建仓价 | 📤 第一卖点(T1) / 第二卖点(T2) | 🛡️ 保本卖出 / 止损卖出 |\n"
                "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
            )
            for r in rec["recommendations"]:
                sign = "+" if r["change_pct"] >= 0 else ""
                parts.append(
                    f"| **#{r['rank']}** | `{r['code']}` | **{r['name']}** | "
                    f"{r['price']} ({sign}{r['change_pct']}%) | **{r['composite_score']}** | "
                    f"**{r['entry_aggressive_price']}** / **{r['entry_pullback_price']}** 元 | "
                    f"**{r['sell_tp1_price']}** (+{r['sell_tp1_upside_pct']}%) / **{r['sell_tp2_price']}** 元 (+{r['expected_upside_pct']}%) | "
                    f"`{r['breakeven_sell_price']}` / `{r['stop_loss']}` 元 |"
                )
            parts.append("\n#### 💡 重点推荐标的【建仓价格 + 卖出价格】三维执行方案：")
            for r in rec["recommendations"][:3]:
                sig_str = "；".join(r["top_bullish_signals"])
                parts.append(
                    f"- **{r['name']} ({r['code']}) — 综合 {r['composite_score']} 分【{r['action']}】**\n"
                    f"  - 🕯️ **PA与量化逻辑**：{r['pa_structure']}；{r['top_pa_signal']}；{sig_str}\n"
                    f"  - 📥 **建仓买入建议**：① 头仓试探价 **`{r['entry_aggressive_price']} 元`**（40%仓位）；② 回踩低吸挂单价 **`{r['entry_pullback_price']} 元`**（60%仓位，对应PA需求区 `{r['pa_demand_zone']}`，综合目标均价 `{r['ideal_avg_entry']} 元`）\n"
                    f"  - 📤 **卖出平仓建议**：① 第一止盈卖出价 **`{r['sell_tp1_price']} 元`**（`+{r['sell_tp1_upside_pct']}%`，减仓50%）；② 第二目标清仓价 **`{r['sell_tp2_price']} 元`**（`+{r['expected_upside_pct']}%`）；③ 移动保本卖出价 `{r['breakeven_sell_price']} 元`；④ 破位止损卖出价 **`{r['stop_loss']} 元`**（`-{r['risk_downside_pct']}%`）。"
                )

        return "\n\n".join(parts)
