#!/usr/bin/env python3
"""
AlphaPulse A-Share Stock Analysis & Recommendation Agent.
Supports both:
  1. Interactive Web Dashboard Server:
       python3 app.py --port 8080
  2. Command-Line Interface (CLI):
       python3 app.py --analyze 300750
       python3 app.py --recommend --strategy technical
       python3 app.py --ask "对比分析宁德时代和比亚迪的技术面与消息面"
"""

import argparse
import json
import mimetypes
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict

from agent.llm_agent import AShareLLMAgent
from agent.backtester import StrategyBacktester
from agent.auto_trader import AutoTraderEngine


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

AGENT = AShareLLMAgent()
BACKTESTER = StrategyBacktester(AGENT.provider)
AUTOTRADER = AutoTraderEngine(provider=AGENT.provider, recommender=AGENT.recommender)


class AgentHTTPHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler for Web Dashboard & REST APIs."""

    def log_message(self, format: str, *args: Any) -> None:
        # Clean, quiet console logging
        sys.stderr.write(f"[AlphaPulse] {self.address_string()} - {format % args}\n")

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, file_path: Path) -> None:
        if not file_path.exists() or not file_path.is_file():
            self.send_error(404, "File not found")
            return
        mime_type, _ = mimetypes.guess_type(str(file_path))
        content = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{mime_type or 'text/plain'}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._serve_file(STATIC_DIR / "index.html")
                return

            if path.startswith("/static/"):
                rel = path[len("/static/") :]
                target = (STATIC_DIR / rel).resolve()
                if str(target).startswith(str(STATIC_DIR.resolve())):
                    self._serve_file(target)
                    return
                self.send_error(403, "Forbidden")
                return

            if path == "/api/market":
                data = AGENT.provider.get_market_overview()
                self._send_json(data)
                return

            if path == "/api/analyze":
                code = (query.get("code") or ["300750"])[0]
                data = AGENT.analyze_stock_with_report(code)
                self._send_json(data)
                return

            if path == "/api/recommend":
                strategy = (query.get("strategy") or ["all"])[0]
                raw_codes = (query.get("codes") or [""])[0].strip()
                unlock = (query.get("unlock") or ["0"])[0] == "1"
                custom_codes = (
                    [c.strip() for c in raw_codes.replace("，", ",").split(",") if c.strip()]
                    if raw_codes
                    else None
                )
                data = AGENT.recommender.screen_recommendations(
                    strategy=strategy, top_n=6, custom_codes=custom_codes, force_unlock=unlock
                )
                self._send_json(data)
                return

            if path == "/api/backtest":
                strategy = (query.get("strategy") or ["sniper"])[0]
                days = int((query.get("days") or ["40"])[0])
                hold = int((query.get("hold") or ["3"])[0])
                topk = int((query.get("topk") or ["1"])[0])
                tp = float((query.get("tp") or ["8.0"])[0])
                sl = float((query.get("sl") or ["4.5"])[0])
                raw_codes = (query.get("codes") or [""])[0].strip()
                custom_codes = (
                    [c.strip() for c in raw_codes.replace("，", ",").split(",") if c.strip()]
                    if raw_codes
                    else None
                )
                data = BACKTESTER.run_backtest(
                    strategy=strategy,
                    lookback_days=days,
                    hold_days=hold,
                    top_k=topk,
                    take_profit_pct=tp,
                    stop_loss_pct=sl,
                    custom_codes=custom_codes,
                )
                self._send_json(data)
                return

            if path == "/api/config":
                self._send_json(AGENT.get_public_config())
                return

            if path == "/api/autotrader/status":
                st = AUTOTRADER.get_status()
                if not st.get("positions") and not st.get("ths_watchlist"):
                    st = AUTOTRADER.sync_from_mac_tonghuashun()
                self._send_json(st)
                return

            if path == "/api/autotrader/sync_ths":
                self._send_json(AUTOTRADER.sync_from_mac_tonghuashun())
                return

            if path == "/api/autotrader/trade_audit":
                days = int((query.get("days") or ["60"])[0])
                self._send_json(AUTOTRADER.get_ths_trade_audit(days=days))
                return

            if path == "/api/autotrader/patrol":
                auto_buy = (query.get("auto_buy") or ["1"])[0] == "1"
                self._send_json(AUTOTRADER.patrol_once(auto_buy_top=auto_buy))
                return

            if path.startswith("/api/"):
                self._send_json({"error": f"未知接口 {path}，请在终端重启 python3 app.py 服务"}, status=404)
                return

            self.send_error(404, "Endpoint not found")
        except Exception as exc:
            self._send_json({"error": f"后端服务异常: {str(exc)}"}, status=500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        content_len = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_len).decode("utf-8") if content_len > 0 else "{}"
        try:
            body = json.loads(raw_body)
        except Exception:
            body = {}

        if path == "/api/chat":
            msg = str(body.get("message", "")).strip()
            history = body.get("history") or []
            if not msg:
                self._send_json({"error": "消息不能为空"}, status=400)
                return
            try:
                res = AGENT.chat(msg, history=history)
                self._send_json(res)
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return

        if path == "/api/config":
            updated = AGENT.save_config(body)
            self._send_json(updated)
            return

        if path == "/api/autotrader/config":
            self._send_json(AUTOTRADER.update_config(body))
            return

        if path == "/api/autotrader/patrol":
            auto_buy = bool(body.get("auto_buy", True))
            self._send_json(AUTOTRADER.patrol_once(auto_buy_top=auto_buy))
            return

        if path == "/api/autotrader/clear_alerts":
            self._send_json(AUTOTRADER.clear_pushed_signals())
            return

        if path == "/api/autotrader/delete_signal":
            sig_id = str(body.get("id") or "").strip()
            self._send_json(AUTOTRADER.delete_pushed_signal(sig_id))
            return

        if path == "/api/autotrader/buy":
            code = str(body.get("code") or "").strip()
            price = float(body["price"]) if body.get("price") else None
            shares = int(body["shares"]) if body.get("shares") else None
            reason = str(body.get("reason") or "🎯 网页一键委托建仓")
            force_now = bool(body.get("force_now", True))
            self._send_json(
                AUTOTRADER.execute_buy_stock(
                    code=code,
                    custom_price=price,
                    custom_shares=shares,
                    reason=reason,
                    force_now=force_now,
                )
            )
            return

        if path == "/api/autotrader/sell":
            code = str(body.get("code") or "").strip()
            ratio = float(body.get("ratio", 1.0))
            price = float(body["price"]) if body.get("price") else None
            reason = str(body.get("reason") or "📤 网页一键委托平仓")
            bypass_t1 = bool(body.get("bypass_t1", False))
            self._send_json(
                AUTOTRADER.execute_sell_stock(
                    code=code,
                    sell_ratio=ratio,
                    custom_price=price,
                    reason=reason,
                    bypass_t1=bypass_t1,
                )
            )
            return

        if path == "/api/autotrader/confirm":
            order_id = str(body.get("order_id") or "")
            self._send_json(AUTOTRADER.confirm_pending_order(order_id))
            return

        if path == "/api/autotrader/cancel":
            order_id = str(body.get("order_id") or "")
            self._send_json(AUTOTRADER.cancel_pending_order(order_id))
            return

        if path == "/api/autotrader/reset":
            cap = float(body.get("initial_capital") or 100000.0)
            self._send_json(AUTOTRADER.reset_account(initial_capital=cap))
            return

        if path == "/api/autotrader/sync_ths":
            self._send_json(AUTOTRADER.sync_from_mac_tonghuashun())
            return

        if path == "/api/autotrader/calibrate":
            holdings = body.get("holdings") or []
            cash_avail = float(body.get("cash_available") or 0.0)
            self._send_json(AUTOTRADER.calibrate_real_positions(holdings=holdings, cash_available=cash_avail))
            return

        if path == "/api/autotrader/mac_ths":
            action = str(body.get("action") or "BUY").upper()
            code = str(body.get("code") or "").strip()
            name = str(body.get("name") or code).strip()
            price = float(body.get("price") or 0.0)
            shares = int(body.get("shares") or 100)
            res = AUTOTRADER.trigger_mac_tonghuashun_assist(
                action=action,
                code=code,
                name=name,
                price=price,
                shares=shares,
                auto_type_code=True,
            )
            self._send_json(res)
            return

        self.send_error(404, "Endpoint not found")


def run_cli(args: argparse.Namespace) -> None:
    """Execute CLI stock analysis, screening, or interactive Q&A."""
    if args.analyze:
        print(f"\n🔍 正在深度诊断 A股标的: {args.analyze} ...\n")
        res = AGENT.analyze_stock_with_report(args.analyze)
        for trace in res.get("tool_traces", []):
            print(f"  [Tool: {trace['tool']}] {trace['summary']}")
        print("\n" + "=" * 76)
        print(res["agent_report"])
        print("=" * 76 + "\n")
        return

    if args.recommend:
        print(f"\n🎯 正在运行 A股智能选股推荐雷达 (策略: {args.strategy}) ...\n")
        rec = AGENT.recommender.screen_recommendations(strategy=args.strategy, top_n=6)
        print(f"📌 策略名称: {rec['strategy_title']}")
        print(f"🛡️ 板块过滤: {rec.get('board_filter', '已剔除科创板(688)')}")
        print(f"📡 扫描规模: 全市场扫描 {rec['total_scanned']} 只沪深A股 -> 深度精算 {rec.get('deep_evaluated', len(rec['recommendations']))} 只优胜标的")
        print(f"📊 大盘状态: {rec['market_overview']['market_regime']}\n")
        for r in rec["recommendations"]:
            sign = "+" if r["change_pct"] >= 0 else ""
            print(
                f"#{r['rank']} {r['name']}({r['code']}) [{r['sector']}] | "
                f"最新价: {r['price']} ({sign}{r['change_pct']}%) | "
                f"综合评分: {r['composite_score']} (量化:{r['technical_score']} PA:{r['pa_score']} 情绪:{r['sentiment_score']}) | "
                f"评级: 【{r['action']}】"
            )
            print(f"   ├─ PA价格行为: {r['pa_setup']} | {r['top_pa_signal']}")
            print(f"   ├─ 量化亮点: {'；'.join(r['top_bullish_signals'])}")
            print(f"   ├─ 📥 建仓价格建议: 头仓试探价 {r['entry_aggressive_price']}元 (40%仓位) | 回踩低吸挂单价 {r['entry_pullback_price']}元 (60%仓位) | 目标均价 {r['ideal_avg_entry']}元")
            print(
                f"   └─ 📤 卖出价格建议: T1减半仓止盈 {r['sell_tp1_price']}元 (+{r['sell_tp1_upside_pct']}%) | T2清仓目标 {r['sell_tp2_price']}元 (+{r['expected_upside_pct']}%) | 保本卖出 {r['breakeven_sell_price']}元 | 破位止损卖出 {r['stop_loss']}元 (-{r['risk_downside_pct']}%)\n"
            )
        return

    if args.backtest:
        print(
            f"\n📊 正在执行 A股历史无未来函数滚动回测 (策略: {args.strategy}, 回测天数: {args.days}日, 持仓周期: T+{args.hold}日) ...\n"
        )
        bt = BACKTESTER.run_backtest(
            strategy=args.strategy,
            lookback_days=args.days,
            hold_days=args.hold,
            top_k=2,
        )
        p = bt["params"]
        m = bt["metrics"]
        print("=" * 78)
        print(f"📌 回测策略: {p['strategy_title']}")
        print(f"📅 回测区间: {p['start_date']} 至 {p['end_date']} (共 {p['lookback_days']} 个交易日)")
        print(
            f"⚙️ 交易规则: 每日收盘选出 Top {p['top_k']} 标的 | 持有 {p['hold_days']} 日 | 止盈 +{p['take_profit_pct']}% | 止损 -{p['stop_loss_pct']}% | 交易成本 {p['fee_pct']}%"
        )
        print("-" * 78)
        print(
            f"🏆 策略胜率: {m['win_rate_pct']}% ({m['winning_trades']}胜 / {m['losing_trades']}负, 共 {m['total_trades']} 笔交易)"
        )
        print(
            f"💰 累计净收益率: {'+' if m['total_return_pct']>=0 else ''}{m['total_return_pct']}% (基准等权: {'+' if m['benchmark_return_pct']>=0 else ''}{m['benchmark_return_pct']}%, 超额Alpha: {'+' if m['alpha_pct']>=0 else ''}{m['alpha_pct']}%)"
        )
        print(
            f"💵 10万元初始资金期末净值: {m['final_capital']:,.2f} 元 (净盈利: {'+' if m['net_profit_rmb']>=0 else ''}{m['net_profit_rmb']:,.2f} 元)"
        )
        print(
            f"📈 平均单笔收益: {m['avg_trade_return_pct']}% | 平均盈利: +{m['avg_win_pct']}% | 平均亏损: {m['avg_loss_pct']}% | 盈亏比: {m['win_loss_ratio']} | 获利因子: {m['profit_factor']}"
        )
        print(f"🛡️ 最大回撤: -{m['max_drawdown_pct']}% | 年化夏普比率 (Sharpe): {m['sharpe_ratio']}")
        print("-" * 78)
        print("📋 最近 10 笔历史推荐交易明细:")
        for tr in bt["trade_log"][:10]:
            sign = "+" if tr["net_return_pct"] >= 0 else ""
            win_tag = "✅盈利" if tr["is_win"] else "❌亏损"
            print(
                f"  [{tr['signal_date']} -> {tr['exit_date']}] {tr['name']}({tr['code']}) | "
                f"买入:{tr['entry_price']} -> 卖出:{tr['exit_price']} | "
                f"净收益: {sign}{tr['net_return_pct']}% ({win_tag} · {tr['exit_reason']})"
            )
        print("=" * 78 + "\n")
        return

    if args.ask:
        print(f"\n🤖 正在思考并调用工具回答: {args.ask}\n")
        res = AGENT.chat(args.ask)
        for trace in res.get("tool_traces", []):
            print(f"  [Tool: {trace['tool']}] {trace['summary']}")
        print("\n" + "=" * 76)
        print(res["reply"])
        print("=" * 76 + "\n")
        return


def main() -> None:
    parser = argparse.ArgumentParser(
        description="AlphaPulse A股技术面与消息情绪分析推荐 Agent"
    )
    parser.add_argument("--port", type=int, default=8080, help="Web UI 服务端口 (默认: 8080)")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="监听地址 (默认: 127.0.0.1)")
    parser.add_argument("--analyze", type=str, help="CLI模式：输入A股代码或名称进行深度分析 (如 300750)")
    parser.add_argument("--recommend", action="store_true", help="CLI模式：运行多维选股推荐雷达")
    parser.add_argument(
        "--strategy",
        type=str,
        default="sniper",
        choices=["sniper", "limit_up", "all", "pa", "technical", "sentiment", "pullback"],
        help="选股策略类型 (sniper | limit_up | all | pa | technical | sentiment | pullback)",
    )
    parser.add_argument("--backtest", action="store_true", help="CLI模式：执行历史滚动回测统计胜率与盈利")
    parser.add_argument("--days", type=int, default=40, help="回测历史交易日天数 (默认: 40)")
    parser.add_argument("--hold", type=int, default=3, help="单笔推荐持有交易日天数 (默认: 3)")
    parser.add_argument("--ask", type=str, help="CLI模式：直接向 AI 投研 Agent 提问")

    args = parser.parse_args()

    if args.analyze or args.recommend or args.backtest or args.ask:
        run_cli(args)
        return

    # Automatically stop any previous app.py instance occupying this port
    try:
        out = subprocess.check_output(
            ["/usr/sbin/lsof", "-ti", f"tcp:{args.port}"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        my_pid = os.getpid()
        for line in out.strip().splitlines():
            if line.strip().isdigit():
                pid = int(line.strip())
                if pid != my_pid:
                    os.kill(pid, signal.SIGTERM)
        time.sleep(0.3)
    except Exception:
        pass

    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), AgentHTTPHandler)
    print(f"==================================================================")
    print(f"🚀 AlphaPulse A股智投 Agent (三维共振版) 已启动!")
    print(f"🌐 浏览器访问地址: http://{args.host}:{args.port}")
    print(f"📊 分析维度: 量化指标(40%) + PA价格行为学(30%) + 消息情绪面(30%)")
    print(f"==================================================================", flush=True)

    def _warmup_cache() -> None:
        try:
            snapshots = AGENT.provider.scan_hushen_market()
            rec = AGENT.recommender.screen_recommendations(strategy="sniper", top_n=6)
            top_names = [f"{r['name']}({r['code']})" for r in rec.get("recommendations", [])]
            print(
                f"[Warmup] Full 沪深A股 Market Scan Ready: {len(snapshots)} tradable stocks "
                f"(0 STAR Market 688 stocks) | Top Sniper: {', '.join(top_names)}",
                flush=True,
            )
            bt = BACKTESTER.run_backtest(
                strategy="sniper",
                lookback_days=60,
                hold_days=3,
                top_k=1,
                take_profit_pct=12.0,
                stop_loss_pct=6.0,
            )
            m = bt.get("metrics", {})
            print(
                f"[Warmup] 60d Sniper Backtest Ready: win_rate={m.get('win_rate_pct')}% "
                f"({m.get('winning_trades')}W/{m.get('losing_trades')}L), "
                f"return={m.get('total_return_pct')}%, bench={m.get('benchmark_return_pct')}%",
                flush=True,
            )
        except Exception as exc:
            print(f"[Warmup] Error: {exc}", flush=True)

    threading.Thread(target=_warmup_cache, daemon=True).start()

    def _unattended_trading_patrol() -> None:
        """Server-side unattended 20s trading-hours patrol so mobile DingTalk/Feishu alerts work even without browser open."""
        import datetime as _dt
        time.sleep(8.0)
        while True:
            try:
                now = _dt.datetime.now()
                if now.weekday() < 5:
                    hhmm = now.strftime("%H:%M")
                    in_am = "09:24" <= hhmm <= "11:32"
                    in_pm = "12:58" <= hhmm <= "15:02"
                    if in_am or in_pm:
                        AUTOTRADER.patrol_once(auto_buy_top=True)
            except Exception as exc:
                print(f"[AutoPatrol-BG] Error: {exc}", flush=True)
            time.sleep(20.0)

    threading.Thread(target=_unattended_trading_patrol, name="unattended-trading-patrol", daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
        server.server_close()


if __name__ == "__main__":
    main()
