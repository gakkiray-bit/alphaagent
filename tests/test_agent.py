import unittest
from agent.data_provider import AShareDataProvider, normalize_stock_code
from agent.technical import TechnicalAnalyzer
from agent.price_action import PriceActionAnalyzer
from agent.sentiment import SentimentAnalyzer
from agent.recommender import StockRecommender
from agent.llm_agent import AShareLLMAgent
from agent.backtester import StrategyBacktester


class TestAShareAgent(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = AShareDataProvider(timeout=1.5)
        self.tech = TechnicalAnalyzer()
        self.pa = PriceActionAnalyzer()
        self.sent = SentimentAnalyzer()
        self.rec = StockRecommender(self.provider)
        self.agent = AShareLLMAgent(self.rec)
        self.bt = StrategyBacktester(self.provider)

    def test_normalize_stock_code(self) -> None:
        code, secid, prefix = normalize_stock_code("600519")
        self.assertEqual(code, "600519")
        self.assertEqual(secid, "1.600519")
        self.assertEqual(prefix, "sh600519")

        code2, secid2, prefix2 = normalize_stock_code("歌尔股份")
        self.assertEqual(code2, "002241")
        self.assertEqual(secid2, "0.002241")
        self.assertEqual(prefix2, "sz002241")

    def test_technical_and_price_action(self) -> None:
        klines = self.provider.get_kline_history("300750", limit=90)
        self.assertGreaterEqual(len(klines), 60)
        res = self.tech.analyze(klines)
        self.assertIn("technical_score", res)
        self.assertTrue(15 <= res["technical_score"] <= 96)

        pa_res = self.pa.analyze(klines)
        self.assertIn("pa_score", pa_res)
        self.assertTrue(15 <= pa_res["pa_score"] <= 96)
        self.assertIn("market_structure", pa_res)
        self.assertIn("al_brooks_setup", pa_res)
        self.assertIn("demand_zone", pa_res["zones"])
        self.assertIn("supply_zone", pa_res["zones"])

    def test_sentiment_analysis(self) -> None:
        quote = self.provider.get_realtime_quote("600519")
        news = self.provider.get_stock_news("600519", count=6)
        res = self.sent.analyze(news, quote)
        self.assertIn("sentiment_score", res)
        self.assertTrue(15 <= res["sentiment_score"] <= 96)
        self.assertEqual(res["counts"]["total"], len(news))

    def test_recommender_and_agent_chat(self) -> None:
        eval_res = self.rec.evaluate_stock("002241", include_chart=False)
        self.assertEqual(eval_res["quote"]["code"], "002241")
        self.assertIn("pa_score", eval_res)
        self.assertIn("price_action", eval_res)

        screen_res = self.rec.screen_recommendations(strategy="pa", top_n=3)
        self.assertEqual(len(screen_res["recommendations"]), 3)

        chat_res = self.agent.chat("用PA价格行为学分析 300750 宁德时代 并推荐高2买点标的")
        self.assertIn("reply", chat_res)
        self.assertTrue(len(chat_res["tool_traces"]) >= 1)

    def test_backtester(self) -> None:
        bt_res = self.bt.run_backtest(
            strategy="pa",
            lookback_days=20,
            hold_days=3,
            top_k=2,
            custom_codes=["300750", "002241", "600519", "300059"],
        )
        self.assertIn("metrics", bt_res)
        self.assertIn("win_rate_pct", bt_res["metrics"])
        self.assertIn("total_return_pct", bt_res["metrics"])
        self.assertTrue(len(bt_res["equity_curve"]) > 0)


if __name__ == "__main__":
    unittest.main()
