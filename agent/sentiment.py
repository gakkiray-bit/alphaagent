"""
A-Share News & Market Sentiment Analyzer (消息面与情绪分析引擎).
Evaluates recent financial news, announcements, broker research reports,
and market sentiment using an A-share domain financial lexicon + catalyst extractor.
"""

from typing import Any, Dict, List


BULLISH_KEYWORDS: Dict[str, int] = {
    "买入": 12,
    "增持": 11,
    "回购": 14,
    "预增": 15,
    "大增": 12,
    "翻倍": 14,
    "超预期": 15,
    "中标": 12,
    "重大合同": 13,
    "订单饱满": 12,
    "满产": 11,
    "提价": 10,
    "涨价": 10,
    "突破": 9,
    "龙头": 8,
    "净流入": 11,
    "北向资金": 8,
    "机构调研": 9,
    "密集调研": 10,
    "景气度": 9,
    "回升": 8,
    "回暖": 8,
    "政策支持": 11,
    "放量": 8,
    "拉升": 9,
    "走强": 9,
    "新高": 11,
    "分红": 9,
    "高股息": 8,
    "拐点": 10,
    "高增长": 11,
}

BEARISH_KEYWORDS: Dict[str, int] = {
    "减持": 14,
    "清仓": 16,
    "预亏": 16,
    "亏损": 14,
    "下滑": 11,
    "下降": 8,
    "低于预期": 14,
    "立案": 18,
    "调查": 14,
    "违规": 15,
    "警示函": 13,
    "监管函": 12,
    "问询函": 10,
    "跌停": 16,
    "大跌": 13,
    "净流出": 11,
    "获利盘": 7,
    "兑现压力": 8,
    "阻力": 6,
    "风险": 6,
    "下调": 11,
    "质押": 9,
    "解禁": 11,
    "诉讼": 10,
    "计提": 12,
}


class SentimentAnalyzer:
    """Analyzes A-Share news items and market emotion indicators."""

    def analyze(
        self,
        news_list: List[Dict[str, Any]],
        quote: Dict[str, Any],
    ) -> Dict[str, Any]:
        scored_news: List[Dict[str, Any]] = []
        bullish_count = 0
        bearish_count = 0
        neutral_count = 0
        total_raw_delta = 0.0

        catalysts: List[str] = []
        risk_factors: List[str] = []

        for item in news_list:
            title = str(item.get("title", ""))
            summary = str(item.get("summary", ""))
            full_text = f"{title} {summary}"

            pos_score = 0
            neg_score = 0
            matched_pos: List[str] = []
            matched_neg: List[str] = []

            for kw, weight in BULLISH_KEYWORDS.items():
                if kw in full_text:
                    pos_score += weight
                    matched_pos.append(kw)

            for kw, weight in BEARISH_KEYWORDS.items():
                if kw in full_text:
                    neg_score += weight
                    matched_neg.append(kw)

            net = pos_score - neg_score
            if net >= 8:
                tag = "利好"
                sentiment_type = "bullish"
                bullish_count += 1
                if len(catalysts) < 4 and title not in catalysts:
                    catalysts.append(title)
            elif net <= -6:
                tag = "利空/警示"
                sentiment_type = "bearish"
                bearish_count += 1
                if len(risk_factors) < 3 and title not in risk_factors:
                    risk_factors.append(title)
            else:
                tag = "中性"
                sentiment_type = "neutral"
                neutral_count += 1

            total_raw_delta += max(-22, min(22, net))
            scored_news.append({
                "title": title,
                "summary": summary,
                "published_at": item.get("published_at", ""),
                "source": item.get("source", "财经资讯"),
                "url": item.get("url", ""),
                "sentiment": sentiment_type,
                "tag": tag,
                "keywords": (matched_pos[:3] + matched_neg[:2])[:4],
                "impact_score": net,
            })

        # Combine news score with market heat (turnover, volume ratio, capital inflow)
        base_score = 52.0
        if news_list:
            avg_news_delta = total_raw_delta / len(news_list)
            base_score += avg_news_delta * 1.65

        # Market trading emotion adjustment
        chg_pct = float(quote.get("change_pct", 0.0))
        vol_ratio = float(quote.get("volume_ratio", 1.0))
        turnover = float(quote.get("turnover_rate", 1.5))
        inflow = float(quote.get("main_net_inflow_wan", 0.0))

        if chg_pct > 2.0 and vol_ratio > 1.2:
            base_score += 8.0
        elif chg_pct < -2.5:
            base_score -= 7.0

        if inflow > 2000:
            base_score += 5.0
        elif inflow < -3000:
            base_score -= 5.0

        sentiment_score = max(18, min(95, int(round(base_score))))

        if sentiment_score >= 75:
            sentiment_label = "极度积极 / 多头共振 (Strong Positive)"
            emotion_cycle = "主升发酵期（资金与消息面形成合力）"
        elif sentiment_score >= 60:
            sentiment_label = "偏多乐观 (Moderately Positive)"
            emotion_cycle = "情绪回暖期（机构关注度提升，利好催化占优）"
        elif sentiment_score >= 45:
            sentiment_label = "中性平稳 (Neutral)"
            emotion_cycle = "存量博弈期（多空消息交织，等待新催化）"
        else:
            sentiment_label = "偏空谨慎 (Cautious / Negative)"
            emotion_cycle = "情绪退潮/避险期（注意规避短线利空扰动）"

        if not catalysts:
            catalysts.append(f"{quote.get('sector', '所属板块')}维持结构性活跃，关注后续业绩与政策催化")
        if not risk_factors:
            risk_factors.append("需留意大盘指数波动及板块轮动节奏，避免盲目追高")

        return {
            "sentiment_score": sentiment_score,
            "sentiment_label": sentiment_label,
            "emotion_cycle": emotion_cycle,
            "counts": {
                "bullish": bullish_count,
                "neutral": neutral_count,
                "bearish": bearish_count,
                "total": len(scored_news),
            },
            "market_heat": {
                "turnover_rate_pct": turnover,
                "volume_ratio": vol_ratio,
                "main_net_inflow_wan": inflow,
                "activity_level": "高热度活跃" if (turnover > 3.5 or vol_ratio > 1.4) else "常态交投",
            },
            "core_catalysts": catalysts,
            "risk_warnings": risk_factors,
            "news_items": scored_news,
        }
