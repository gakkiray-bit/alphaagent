"""
AlphaPulse Auto-Trader & Broker Execution Gateway (Mac 原生同花顺.app × 银河证券 自动盯盘与下单托管引擎).

Features:
  1. Real-time Intraday Auto-Patrol (盘中自动巡检盯盘):
     - Monitors existing positions for T+1 4-Tier Exit (T1减半仓推保本 / 连板顺势锁仓 / T2目标清仓 / 动态防守与破位止损).
     - Monitors today's locked Top recommendations in the calm order-placement window (-2.8% ~ +6.2%) for automatic or semi-automatic position building.
  2. 5-Layer Hard Risk Control Locks (五重资金安全风控锁):
     - Limit-Order Only (严禁市价盲扫，强制使用建议限价委托).
     - Max Single Order RMB Cap (单笔最大买入金额上限，自动按100股整手折算).
     - Max Concurrent Positions Cap (最大同时持仓只数上限).
     - Daily Max New Buys Cap (单日最大新开仓次数上限).
     - Same-Stock Idempotency Lock (同股防重锁：持仓未清仓或当日已买绝不重复追高).
  3. Pure macOS Native Tonghuashun Integration (纯 Mac 零 Windows 依赖实盘协同):
     - Channel A (`mac_ths_native`): 直接联动本机 `/Applications/同花顺.app` (Bundle ID: `cn.com.10jqka.macstockPro`)，自动唤醒 Mac 版同花顺、通过键盘精灵切入目标股票、写入系统剪贴板并触发 Mac 原生通知与语音提醒。
     - Channel B (`ths_xiadan` / `galaxy_qmt`): 外部网关桥接 (`ths_galaxy_bridge.py`).
     - Channel C (`local_only`): Mac 本地全自动 1:1 实盘行情托管账本 + 语音/桌面信号提醒.
"""

import concurrent.futures
import datetime
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from .data_provider import AShareDataProvider, is_tradable_hushen_a_share
from .recommender import StockRecommender
from .portfolio import atomic_write_json, get_anchor_capital, recalc_account_mtm, sync_win_loss_from_journal
from .risk_guard import (
    compute_atr_struct_risk_plan,
    compute_equal_risk_shares,
    evaluate_session_guards,
    is_attacking_limit_up,
    is_crash_emergency,
    select_buy_candidates_with_guard,
)
from .ths_sync import read_swift_ax_reader, record_live_closed_trades_atomic, safe_list_xcs_files
from .patrol_runner import PatrolRunner


class AutoTraderEngine:
    """Manages automated intraday monitoring, position lifecycle, risk locks, and native macOS Tonghuashun dispatch."""

    MAC_THS_APP_PATH = "/Applications/同花顺.app"

    def __init__(
        self,
        provider: Optional[AShareDataProvider] = None,
        recommender: Optional[StockRecommender] = None,
    ):
        self.provider = provider or AShareDataProvider()
        self.recommender = recommender or StockRecommender(provider=self.provider)
        self._lock = threading.RLock()
        self._state_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "auto_trader_state.json",
        )
        self._signals_log_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "pushed_signals_log.json",
        )
        self._audit_kline_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._live_ui_cache_ts: float = 0.0
        self._live_ui_cache_val: Optional[Dict[str, Any]] = None
        self._xcs_fills_cache_mtime: float = 0.0
        self._xcs_fills_cache: Dict[str, Dict[str, Any]] = {}
        self._ths_real_fills_mtime: float = 0.0
        self._ths_real_fills_cache: List[Dict[str, Any]] = []
        self._lock_price_cache: Dict[str, float] = {}
        self.state = self._load_or_init_state()
        self._start_bg_ths_sync_daemon()

    def _start_bg_ths_sync_daemon(self) -> None:
        """
        Lightweight background daemon thread polling native Swift ths_ax_reader (~0.8s, 0.01s CPU)
        every 6 seconds so any buy/sell or PnL change in Mac Tonghuashun is captured automatically
        even if the user only stays on the Trade tab briefly.
        """
        def _loop():
            time.sleep(2.5)
            last_auto_patrol_ts = 0.0
            while True:
                try:
                    live_ui = self._read_live_mac_ths_ui()
                    if live_ui:
                        self._live_ui_cache_val = live_ui
                        self._live_ui_cache_ts = time.time()
                        try:
                            self._record_live_closed_trades(live_ui)
                        except Exception:
                            pass
                        ui_holdings = live_ui.get("holdings") or []
                        ui_acc = live_ui.get("account") or {}
                        is_cleared_account = (
                            (not ui_holdings)
                            and float(ui_acc.get("总资产") or 0.0) > 0.0
                            and float(ui_acc.get("总市值") or 0.0) <= 0.01
                        )
                        if ui_holdings or is_cleared_account:
                            ui_sig = sorted((str(h["code"]), int(h["shares"])) for h in ui_holdings)
                            with self._lock:
                                cur_sig = sorted((str(p["code"]), int(p["shares"])) for p in self.state.get("positions", []))
                            if ui_sig != cur_sig:
                                self.sync_from_mac_tonghuashun(live_ui_override=live_ui)
                            else:
                                # Fast in-place live PnL & account refresh (0ms network cost)
                                h_map = {str(h["code"]): h for h in ui_holdings}
                                with self._lock:
                                    for p in self.state.get("positions", []):
                                        h_live = h_map.get(str(p.get("code") or ""))
                                        if h_live:
                                            if float(h_live.get("cur_p") or 0) > 0:
                                                p["current_price"] = round(float(h_live["cur_p"]), 3)
                                            if float(h_live.get("cost_p") or 0) > 0:
                                                p["entry_price"] = round(float(h_live["cost_p"]), 3)
                                            if float(h_live.get("mv") or 0) > 0:
                                                p["market_value"] = round(float(h_live["mv"]), 2)
                                            p["unrealized_pnl"] = round(float(h_live.get("pnl") or p.get("unrealized_pnl", 0.0)), 2)
                                            p["unrealized_pnl_pct"] = round(float(h_live.get("pnl_pct") or p.get("unrealized_pnl_pct", 0.0)), 2)
                                    if "可用金额" in ui_acc:
                                        self.state["account"]["cash"] = round(float(ui_acc["可用金额"]), 2)
                                        self.state["account"]["real_cash_balance"] = round(float(ui_acc["可用金额"]), 2)
                                    if "总资产" in ui_acc and float(ui_acc["总资产"]) > 0:
                                        self.state["account"]["total_assets"] = round(float(ui_acc["总资产"]), 2)
                                    if "总市值" in ui_acc and float(ui_acc["总市值"]) >= 0:
                                        self.state["account"]["market_value"] = round(float(ui_acc["总市值"]), 2)
                                    if "当日盈亏" in ui_acc:
                                        self.state["account"]["day_pnl"] = round(float(ui_acc["当日盈亏"]), 2)
                                    if "总盈亏" in ui_acc:
                                        self.state["account"]["holding_pnl"] = round(float(ui_acc["总盈亏"]), 2)
                                    # 累计净盈亏始终锚定 11 月初期初本金 (initial_capital)，不被单日持仓浮盈覆盖
                                    init_c = max(float(self.state["account"].get("initial_capital") or 100000.0), 1.0)
                                    ta_now = float(self.state["account"].get("total_assets") or 0.0)
                                    if ta_now > 0:
                                        self.state["account"]["total_pnl"] = round(ta_now - init_c, 2)
                                        self.state["account"]["total_pnl_pct"] = round(((ta_now / init_c) - 1.0) * 100.0, 2)
                                    self.state["account"]["last_patrol_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                    # Automatic background intraday patrol every 45s during A-share trading hours (09:30-11:30 & 13:00-15:00)
                    # Respect optional cfg.resume_date (e.g., user finished trading today, auto-resume tomorrow!)
                    now_dt = datetime.datetime.now()
                    today_s = now_dt.date().isoformat()
                    resume_d = str(self.state.get("config", {}).get("resume_date") or "")
                    hm = now_dt.hour * 100 + now_dt.minute
                    is_trading_time = (
                        now_dt.weekday() < 5
                        and ((930 <= hm <= 1130) or (1300 <= hm <= 1500))
                        and (not resume_d or today_s >= resume_d)
                    )
                    if is_trading_time and (time.time() - last_auto_patrol_ts) >= 45.0:
                        last_auto_patrol_ts = time.time()
                        self.patrol_once(auto_buy_top=True)
                except Exception:
                    pass
                time.sleep(6.0)

        t = threading.Thread(target=_loop, name="ths-live-sync-daemon", daemon=True)
        t.start()

    def _has_mac_ths_app(self) -> bool:
        return os.path.exists(self.MAC_THS_APP_PATH)

    def _default_state(self) -> Dict[str, Any]:
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        has_mac_app = self._has_mac_ths_app()
        return {
            "config": {
                "enabled": True,
                "execution_mode": "paper_auto",  # paper_auto | semi_auto | broker_auto
                "broker_channel": "mac_ths_native",  # mac_ths_native | local_only | ths_xiadan | galaxy_qmt
                "bridge_url": "http://127.0.0.1:8899",
                "galaxy_account_id": "",
                "ths_xiadan_path": self.MAC_THS_APP_PATH,
                "qmt_userdata_path": "",
                "strategy": "limit_up",
                "entry_window_mode": "golden_dual",  # golden_dual | tail_only | morning_only | anytime
                "max_single_order_rmb": 25000.0,
                "max_positions": 3,
                "daily_max_buys": 3,
                "enforce_t1_rule": True,
                "enable_voice_alert": True,
                "anchor_initial_capital": 100000.0,
                "win_loss_start_date": "2026-01-01",
                "risk_per_trade_pct": 0.015,
                "enable_equal_risk_sizing": True,
                "t1_sell_ratio": 0.35,
                "enable_time_stop": True,
            },
            "account": {
                "initial_capital": 100000.0,
                "cash": 100000.0,
                "market_value": 0.0,
                "total_assets": 100000.0,
                "total_pnl": 0.0,
                "total_pnl_pct": 0.0,
                "win_count": 0,
                "loss_count": 0,
                "today_buy_count": 0,
                "today_date": datetime.date.today().isoformat(),
                "last_patrol_at": now_str,
                "last_patrol_summary": "🍎 Mac 原生同花顺×银河证券自动盯盘托管引擎已就绪（无需 Windows），点击【立即巡检盯盘】或开启每20秒自动盯盘即可自动捕捉买卖点并唤醒本机同花顺。",
                "bridge_online": has_mac_app,
                "bridge_status_msg": (
                    "🟢 已检测到本机 Mac 版 /Applications/同花顺.app (无需 Windows，支持一键唤醒切股与自动填单协同)"
                    if has_mac_app
                    else "🟢 Mac 本地 1:1 真实行情托管账本运行中"
                ),
            },
            "positions": [],
            "pending_orders": [],
            "order_history": [],
            "latest_alerts": [],
        }

    def _load_or_init_state(self) -> Dict[str, Any]:
        default = self._default_state()
        if os.path.exists(self._state_file):
            try:
                with open(self._state_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and "config" in loaded and "account" in loaded:
                    for k, v in default["config"].items():
                        loaded["config"].setdefault(k, v)
                    # Auto-upgrade legacy Windows default channel to native macOS Tonghuashun when running on Mac
                    if loaded["config"].get("broker_channel") == "ths_xiadan" and self._has_mac_ths_app():
                        loaded["config"]["broker_channel"] = "mac_ths_native"
                        loaded["config"]["ths_xiadan_path"] = self.MAC_THS_APP_PATH
                    for k, v in default["account"].items():
                        loaded["account"].setdefault(k, v)
                    loaded.setdefault("positions", [])
                    loaded.setdefault("ths_watchlist", [])
                    loaded.setdefault("pending_orders", [])
                    loaded.setdefault("order_history", [])
                    loaded.setdefault("latest_alerts", [])
                    return loaded
            except Exception:
                pass
        self._save_state(default)
        return default

    @staticmethod
    def _atomic_write_json(file_path: str, payload: Any) -> None:
        """Write JSON atomically via temp file + os.replace() to prevent corruption on crash/concurrent read."""
        tmp_path = f"{file_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)

    def _get_anchor_capital(self) -> float:
        cfg_cap = float(self.state.get("config", {}).get("anchor_initial_capital") or 0.0)
        acc_cap = float(self.state.get("account", {}).get("initial_capital") or 0.0)
        return max(acc_cap if acc_cap > 0 else (cfg_cap if cfg_cap > 0 else 100000.0), 1.0)

    def _save_state(self, st: Optional[Dict[str, Any]] = None) -> None:
        target = st if st is not None else self.state
        try:
            self._atomic_write_json(self._state_file, target)
        except Exception:
            pass

    def _push_alert(self, title: str, detail: str, level: str = "info") -> None:
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        alert = {
            "id": f"alt_{int(time.time() * 1000)}",
            "time": now_str,
            "title": title,
            "detail": detail,
            "level": level,
        }
        alerts = self.state.setdefault("latest_alerts", [])
        alerts.insert(0, alert)
        self.state["latest_alerts"] = alerts[:15]

    def _check_bridge_health(self) -> bool:
        cfg = self.state["config"]
        acc = self.state["account"]
        ch = cfg.get("broker_channel", "mac_ths_native")

        if ch == "mac_ths_native":
            has_app = self._has_mac_ths_app()
            acc["bridge_online"] = has_app
            if has_app:
                acc["bridge_status_msg"] = (
                    "🟢 已直连本机 Mac 版 /Applications/同花顺.app (纯 Mac 零 Windows 依赖 · 自动唤醒切股 + 剪贴板/语音填单协同)"
                )
            else:
                acc["bridge_status_msg"] = "🟡 未在 /Applications 下检测到同花顺.app，当前在 Mac 本地 1:1 实盘账本运行"
            return has_app

        if ch == "local_only":
            acc["bridge_online"] = False
            acc["bridge_status_msg"] = "🟢 仅 Mac 本地 1:1 实盘托管账本模式（不弹出外部客户端）"
            return False

        bridge_url = (cfg.get("bridge_url") or "http://127.0.0.1:8899").rstrip("/")
        try:
            req = urllib.request.Request(f"{bridge_url}/health", method="GET")
            with urllib.request.urlopen(req, timeout=1.2) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    acc["bridge_online"] = True
                    ch_name = "同花顺实盘桥接网关" if ch == "ths_xiadan" else "银河证券官方miniQMT"
                    acc["bridge_status_msg"] = f"🟢 已连接 {ch_name} ({bridge_url})"
                    return True
        except Exception:
            pass

        acc["bridge_online"] = False
        ch_name = "同花顺下单桥接器" if ch == "ths_xiadan" else "银河miniQMT桥接器"
        acc["bridge_status_msg"] = (
            f"🟡 未检测到 {ch_name} ({bridge_url})，当前自动在【Mac本地1:1实盘账本】撮合并联动 Mac 同花顺.app"
        )
        return False

    def trigger_mac_tonghuashun_assist(
        self,
        action: str,
        code: str,
        name: str,
        price: float,
        shares: int,
        auto_type_code: bool = True,
    ) -> Dict[str, Any]:
        """
        Pure macOS native automation for /Applications/同花顺.app (Zero Windows dependency):
          1. Copies structured order ticket & stock code to macOS pasteboard (pbcopy).
          2. Activates /Applications/同花顺.app to foreground.
          3. Uses AppleScript (System Events) to type the 6-digit stock code + Return into Mac Tonghuashun's
             built-in keyboard sprite (键盘精灵) so it jumps directly to the target stock's quote & F12/闪电交易 panel.
          4. Displays a native macOS Notification banner with exact Limit Price & Shares for 1-second execution.
        """
        act_cn = "买入" if str(action).upper() == "BUY" else "卖出"
        price_str = f"{float(price):.2f}"
        shares_int = int(shares)
        clipboard_summary = f"{code}"

        # 1. Copy 6-digit stock code (or price) to macOS clipboard via pbcopy
        try:
            p = subprocess.Popen(["/usr/bin/pbcopy"], stdin=subprocess.PIPE)
            p.communicate(input=clipboard_summary.encode("utf-8"), timeout=1.5)
        except Exception:
            pass

        # 2. Launch / bring /Applications/同花顺.app to foreground
        has_app = self._has_mac_ths_app()
        if has_app:
            try:
                subprocess.Popen(
                    ["/usr/bin/open", "-a", self.MAC_THS_APP_PATH],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

        # 3. Run macOS AppleScript for Notification + Keyboard Sprite stock jump + Trade panel autofill attempt
        notif_title = f"⚡ 银河×Mac同花顺 {act_cn}信号：{name}({code})"
        notif_sub = f"建议限价：{price_str} 元  |  委托数量：{shares_int} 股"
        notif_body = f"代码 {code} 已复制！已为您唤醒 Mac 同花顺并切入 {name}，请核对限价 {price_str} 元 × {shares_int} 股下单。"

        applescript_lines = [
            f'display notification "{notif_body}" with title "{notif_title}" subtitle "{notif_sub}" sound name "Glass"',
        ]
        if has_app and auto_type_code and code.isdigit() and len(code) == 6:
            applescript_lines.extend([
                'try',
                '  tell application "/Applications/同花顺.app" to activate',
                '  delay 0.35',
                '  tell application "System Events"',
                '    if exists process "同花顺" then',
                '      tell process "同花顺"',
                '        set frontmost to true',
                f'        keystroke "{code}"',
                '        delay 0.25',
                '        key code 36',
                '      end tell',
                '    end if',
                '  end tell',
                'end try',
            ])

        script_src = "\n".join(applescript_lines)
        try:
            subprocess.Popen(
                ["/usr/bin/osascript", "-e", script_src],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

        # 4. Optional native macOS `say` voice prompt if enabled
        if self.state.get("config", {}).get("enable_voice_alert", True):
            voice_text = f"同花顺{act_cn}信号，{name}，代码{' '.join(list(code))}，限价{price_str}元，{shares_int}股"
            try:
                subprocess.Popen(
                    ["/usr/bin/say", "-r", "210", voice_text],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

        msg = (
            f"🍎 已唤醒本机 Mac【同花顺.app】自动切入 {name}({code})，代码已复制至剪贴板 "
            f"(限价 {price_str}元 × {shares_int}股)"
            if has_app
            else f"📋 已复制 {name}({code}) 至 Mac 剪贴板 (限价 {price_str}元 × {shares_int}股)"
        )
        return {
            "ok": True,
            "dispatched": True,
            "has_mac_app": has_app,
            "clipboard": clipboard_summary,
            "msg": msg,
        }

    def _forward_to_broker_bridge(self, order_payload: Dict[str, Any]) -> Dict[str, Any]:
        """Forward order to Mac Native Tonghuashun.app or external bridge; gracefully fallback to local ledger."""
        cfg = self.state["config"]
        ch = cfg.get("broker_channel", "mac_ths_native")

        if ch == "local_only":
            return {"dispatched": False, "msg": "💻 Mac本地1:1实盘托管账本已成交"}

        if ch == "mac_ths_native":
            res = self.trigger_mac_tonghuashun_assist(
                action=str(order_payload.get("action") or "BUY"),
                code=str(order_payload.get("code") or ""),
                name=str(order_payload.get("name") or ""),
                price=float(order_payload.get("price") or 0.0),
                shares=int(order_payload.get("shares") or 100),
                auto_type_code=True,
            )
            return {
                "dispatched": True,
                "broker_order_id": f"MAC_THS_{int(time.time())}",
                "msg": res["msg"],
            }

        bridge_url = (cfg.get("bridge_url") or "http://127.0.0.1:8899").rstrip("/")
        payload_bytes = json.dumps({
            "channel": ch,
            "account_id": cfg.get("galaxy_account_id", ""),
            "ths_path": cfg.get("ths_xiadan_path", ""),
            "qmt_path": cfg.get("qmt_userdata_path", ""),
            "order": order_payload,
        }).encode("utf-8")

        try:
            req = urllib.request.Request(
                f"{bridge_url}/order",
                data=payload_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if res.get("ok"):
                    return {
                        "dispatched": True,
                        "broker_order_id": res.get("entrust_no", ""),
                        "msg": f"✅ 已直发券商端成交/报单 (合同号: {res.get('entrust_no', '已报')})",
                    }
                return {"dispatched": False, "msg": f"⚠️ 券商网关返回: {res.get('error', '未知状态')} (本地已记账)"}
        except Exception:
            # Automatically fall back to Mac native Tonghuashun assist if external port 8899 is not running!
            if self._has_mac_ths_app():
                res = self.trigger_mac_tonghuashun_assist(
                    action=str(order_payload.get("action") or "BUY"),
                    code=str(order_payload.get("code") or ""),
                    name=str(order_payload.get("name") or ""),
                    price=float(order_payload.get("price") or 0.0),
                    shares=int(order_payload.get("shares") or 100),
                    auto_type_code=True,
                )
                return {"dispatched": True, "msg": res["msg"]}
            return {
                "dispatched": False,
                "msg": "📋 Mac本地托管已成交（代码已复制，可直接粘贴至同花顺下单）",
            }

    def _recalc_account(self) -> None:
        acc = self.state["account"]
        today_str = datetime.date.today().isoformat()
        if acc.get("today_date") != today_str:
            acc["today_date"] = today_str
            acc["today_buy_count"] = 0

        mkt_val = 0.0
        for pos in self.state["positions"]:
            cur_p = float(pos.get("current_price") or pos["entry_price"])
            sh = int(pos.get("shares") or 0)
            mv = round(cur_p * sh, 2)
            cost_val = round(float(pos["entry_price"]) * sh, 2)
            pnl = round(mv - cost_val, 2)
            pnl_pct = round(((cur_p / max(float(pos["entry_price"]), 0.01)) - 1.0) * 100.0, 2)
            pos["market_value"] = mv
            pos["unrealized_pnl"] = pnl
            pos["unrealized_pnl_pct"] = pnl_pct
            if self.state["config"].get("enforce_t1_rule", True):
                pos["available_shares"] = sh if pos.get("entry_date") != today_str else 0
            else:
                pos["available_shares"] = sh
            mkt_val += mv

        acc["market_value"] = round(mkt_val, 2)
        acc["total_assets"] = round(float(acc["cash"]) + mkt_val, 2)
        init_cap = self._get_anchor_capital()
        acc["total_pnl"] = round(acc["total_assets"] - init_cap, 2)
        acc["total_pnl_pct"] = round(((acc["total_assets"] / init_cap) - 1.0) * 100.0, 2)
        self._sync_win_loss_from_journal()

    def _sync_win_loss_from_journal(self) -> None:
        """Compute historical win_count / loss_count strictly from config.win_loss_start_date onward."""
        try:
            start_d = str(self.state.get("config", {}).get("win_loss_start_date") or "2026-01-01")
            journal_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "live_trade_journal.json",
            )
            if not os.path.exists(journal_path):
                return
            with open(journal_path, "r", encoding="utf-8") as f:
                journal = json.load(f)
            if not isinstance(journal, list):
                return
            wins = 0
            losses = 0
            for item in journal:
                sd = str(item.get("sell_date") or "")
                if sd < start_d:
                    continue
                if bool(item.get("is_win")) or float(item.get("pnl_rmb") or 0.0) > 0:
                    wins += 1
                else:
                    losses += 1
            self.state["account"]["win_count"] = wins
            self.state["account"]["loss_count"] = losses
        except Exception:
            pass

    @staticmethod
    def _safe_list_xcs_files(xcs_dir: str) -> List[str]:
        """Safely list XcsLscjDataFile_* inside Mac Tonghuashun container (never crashes on macOS TCC PermissionError)."""
        try:
            if not os.path.isdir(xcs_dir):
                return []
            return sorted(
                [
                    os.path.join(xcs_dir, fn)
                    for fn in os.listdir(xcs_dir)
                    if fn.startswith("XcsLscjDataFile_")
                ],
                key=os.path.getmtime,
                reverse=True,
            )
        except Exception:
            return []

    def _load_xcs_fills_index(self) -> Dict[str, Dict[str, Any]]:
        """
        Cached index of real Mac Tonghuashun fills keyed by '<code>_<YYYYMMDD>_<BUY|SELL>',
        storing weighted average actual execution price & total shares.
        Reloads only when XcsLscjDataFile_* mtime changes.
        """
        xcs_dir = os.path.expanduser(
            "~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents/XcsFold"
        )
        xcs_files = self._safe_list_xcs_files(xcs_dir)
        if not xcs_files:
            return self._xcs_fills_cache
        mtime = os.path.getmtime(xcs_files[0])
        if mtime == self._xcs_fills_cache_mtime and self._xcs_fills_cache:
            return self._xcs_fills_cache

        idx: Dict[str, Dict[str, Any]] = {}
        try:
            raw_json = subprocess.check_output(
                ["/usr/bin/plutil", "-convert", "json", "-o", "-", xcs_files[0]],
                stderr=subprocess.DEVNULL,
            )
            ledger = json.loads(raw_json.decode("utf-8"))
            for code, dates_dict in ledger.items():
                if not isinstance(dates_dict, dict):
                    continue
                for d, day_list in dates_dict.items():
                    if not isinstance(day_list, list):
                        continue
                    for tr in day_list:
                        cz = str(tr.get("czmc") or "")
                        if "回购" in cz:
                            continue
                        sl = int(float(tr.get("cjsl") or 0))
                        jg = float(tr.get("cjjg") or 0.0)
                        rq = str(tr.get("cjrq") or d)[:8]
                        if sl <= 0 or jg <= 0 or len(rq) != 8:
                            continue
                        direction = "BUY" if "买" in cz else ("SELL" if "卖" in cz else "")
                        if not direction:
                            continue
                        k = f"{code}_{rq}_{direction}"
                        cur = idx.get(k)
                        if not cur:
                            idx[k] = {"shares": sl, "amount": sl * jg, "price": round(jg, 3)}
                        else:
                            cur["shares"] += sl
                            cur["amount"] += sl * jg
                            cur["price"] = round(cur["amount"] / max(cur["shares"], 1), 3)
            self._xcs_fills_cache = idx
            self._xcs_fills_cache_mtime = mtime
        except Exception:
            pass
        return self._xcs_fills_cache

    def _enrich_order_history(self, status_copy: Dict[str, Any]) -> None:
        """
        Enrich each order_history item with:
          - suggested_price / suggested_shares (Agent recommendation)
          - actual_price / actual_shares / actual_matched / actual_note (matched real Tonghuashun fill)
          - followup_guide (actionable post-order T+1 / stop-loss / profit-lock guide)
        """
        fills_idx = self._load_xcs_fills_index()
        pos_map = {str(p.get("code") or ""): p for p in status_copy.get("positions", [])}

        for h in status_copy.get("order_history", []):
            code = str(h.get("code") or "")
            direction = str(h.get("direction") or "BUY").upper()
            ord_date_iso = str(h.get("time") or "")[:10]
            ord_date_compact = ord_date_iso.replace("-", "")
            sug_p = float(h.get("suggested_price") or h.get("price") or 0.0)
            sug_sh = int(h.get("suggested_shares") or h.get("shares") or 0)

            h["suggested_price"] = round(sug_p, 3)
            h["suggested_shares"] = sug_sh

            # 1. Match actual fill from real Tonghuashun ledger or live-synced position
            act_p = None
            act_sh = None
            act_note = "待同花顺实盘成交同步"
            fill_hit = fills_idx.get(f"{code}_{ord_date_compact}_{direction}")
            if fill_hit:
                act_p = round(float(fill_hit["price"]), 3)
                act_sh = int(fill_hit["shares"])
                slip = round(((act_p / max(sug_p, 0.001)) - 1.0) * 100.0, 2) if sug_p > 0 else 0.0
                act_note = f"同花顺实盘成交 (滑点 {slip:+.2f}%)"
            elif direction == "BUY":
                live_p = pos_map.get(code)
                if live_p and str(live_p.get("entry_time") or "") in ("同花顺实时直读", "实盘手动校准"):
                    act_p = round(float(live_p.get("entry_price") or 0.0), 3)
                    act_sh = int(live_p.get("shares") or 0)
                    slip = round(((act_p / max(sug_p, 0.001)) - 1.0) * 100.0, 2) if sug_p > 0 else 0.0
                    act_note = f"同花顺实时持仓匹配 (滑点 {slip:+.2f}%)"

            h["actual_price"] = act_p
            h["actual_shares"] = act_sh
            h["actual_matched"] = act_p is not None and act_sh is not None
            h["actual_note"] = act_note

            # 2. Generate explicit actionable follow-up operation guide
            live_pos = pos_map.get(code)
            if direction == "BUY":
                if live_pos:
                    t1 = float(live_pos.get("t1_price") or round(sug_p * 1.04, 2))
                    t2 = float(live_pos.get("t2_price") or round(sug_p * 1.08, 2))
                    be = float(live_pos.get("breakeven_price") or round(sug_p * 1.003, 2))
                    sl = float(live_pos.get("stop_loss_price") or round(sug_p * 0.962, 2))
                    h["followup_guide"] = (
                        f"🎯 T+1 止盈 T1: {t1:.2f}元(减半推保本 {be:.2f}元) | "
                        f"T2: {t2:.2f}元(清仓) | 🛡️ 硬止损: {sl:.2f}元"
                    )
                else:
                    ref_p = act_p if (act_p and act_p > 0) else sug_p
                    h["followup_guide"] = (
                        f"🎯 T+1 止盈 T1: {ref_p * 1.04:.2f}元(减半) | "
                        f"T2: {ref_p * 1.08:.2f}元(清仓) | 🛡️ 纪律止损: {ref_p * 0.962:.2f}元(-3.8%)"
                    )
            else:
                if live_pos and int(live_pos.get("shares") or 0) > 0:
                    rem_sh = int(live_pos.get("shares") or 0)
                    be = float(live_pos.get("breakeven_price") or round(sug_p * 0.99, 2))
                    t2 = float(live_pos.get("t2_price") or round(sug_p * 1.06, 2))
                    h["followup_guide"] = (
                        f"🔒 剩余底仓 {rem_sh}股 | 保本防守线: {be:.2f}元 | "
                        f"冲高目标 T2: {t2:.2f}元，跌破保本线果断清仓"
                    )
                else:
                    rp = h.get("realized_pnl")
                    if rp is not None and float(rp) >= 0:
                        h["followup_guide"] = "✅ 已止盈落袋，资金回笼；严禁当日追高买回，等待下一轮低位龙回头买点"
                    else:
                        h["followup_guide"] = "🛡️ 已执行纪律止损，严禁逆势补仓摊平成本；3个交易日内不盲目接飞刀"

    def _load_ths_real_fills(self, limit: int = 80) -> List[Dict[str, Any]]:
        """
        Read ONLY real Mac Tonghuashun Galaxy Securities execution fills from XcsLscjDataFile_*
        (cached by file mtime for 0ms repeat reads) + live_trade_journal.json intraday captures.
        Never mixes in simulated Agent orders.
        """
        from .data_provider import CODE_TO_META

        xcs_dir = os.path.expanduser(
            "~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents/XcsFold"
        )
        base_fills: List[Dict[str, Any]] = self._ths_real_fills_cache
        xcs_files = self._safe_list_xcs_files(xcs_dir)
        if xcs_files:
            if xcs_files:
                mtime = os.path.getmtime(xcs_files[0])
                if mtime != self._ths_real_fills_mtime or not self._ths_real_fills_cache:
                    parsed_fills: List[Dict[str, Any]] = []
                    try:
                        raw_json = subprocess.check_output(
                            ["/usr/bin/plutil", "-convert", "json", "-o", "-", xcs_files[0]],
                            stderr=subprocess.DEVNULL,
                        )
                        ledger = json.loads(raw_json.decode("utf-8"))
                        for code, dates_dict in ledger.items():
                            if not isinstance(dates_dict, dict):
                                continue
                            if code.startswith(("204", "205", "131")):
                                continue
                            meta = CODE_TO_META.get(code)
                            stock_name = meta[0] if meta else code
                            for d, day_list in dates_dict.items():
                                if not isinstance(day_list, list):
                                    continue
                                for tr in day_list:
                                    cz = str(tr.get("czmc") or "")
                                    if "回购" in cz:
                                        continue
                                    sl = int(float(tr.get("cjsl") or 0))
                                    jg = float(tr.get("cjjg") or 0.0)
                                    rq = str(tr.get("cjrq") or d)[:8]
                                    sj = str(tr.get("cjsj") or "09:30:00")
                                    if sl <= 0 or jg <= 0:
                                        continue
                                    fmt_rq = f"{rq[:4]}-{rq[4:6]}-{rq[6:8]}" if len(rq) == 8 else rq
                                    parsed_fills.append({
                                        "date": fmt_rq,
                                        "time": sj,
                                        "datetime": f"{fmt_rq} {sj}",
                                        "code": code,
                                        "name": stock_name,
                                        "direction": "BUY" if "买" in cz else "SELL",
                                        "czmc": cz,
                                        "price": round(jg, 3),
                                        "shares": sl,
                                        "amount": round(sl * jg, 2),
                                        "pnl_rmb": None,
                                        "source": "🍎 Mac同花顺交割单",
                                    })
                        parsed_fills.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
                        self._ths_real_fills_cache = parsed_fills
                        self._ths_real_fills_mtime = mtime
                        base_fills = parsed_fills
                    except Exception:
                        pass

        # Merge today's live UI real-time closed trades from live_trade_journal.json if not yet in Xcs
        merged = list(base_fills[:limit])
        existing_keys = {(f["code"], f["date"], f["direction"]) for f in merged}
        journal_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "live_trade_journal.json",
        )
        if os.path.exists(journal_path):
            try:
                with open(journal_path, "r", encoding="utf-8") as jf:
                    journal = json.load(jf)
                if isinstance(journal, list):
                    for lj in journal:
                        c = str(lj.get("code") or "")
                        sd = str(lj.get("sell_date") or "")
                        if c and sd and (c, sd, "SELL") not in existing_keys:
                            merged.append({
                                "date": sd,
                                "time": str(lj.get("sell_time") or "15:00:00"),
                                "datetime": f"{sd} {str(lj.get('sell_time') or '15:00:00')}",
                                "code": c,
                                "name": str(lj.get("name") or c),
                                "direction": "SELL",
                                "czmc": "今日实盘平仓",
                                "price": round(float(lj.get("sell_price") or 0.0), 3),
                                "shares": int(lj.get("shares") or 0),
                                "amount": round(float(lj.get("sell_price") or 0.0) * int(lj.get("shares") or 0), 2),
                                "pnl_rmb": lj.get("pnl_rmb"),
                                "source": "⚡ 同花顺UI实时捕获",
                            })
                            existing_keys.add((c, sd, "SELL"))
            except Exception:
                pass

        merged.sort(key=lambda x: (x["date"], x["time"]), reverse=True)
        result_fills = merged[:limit]

        # Build Agent recommendation index by (code, date) and by date
        rec_by_code_date: Dict[str, Dict[str, Any]] = {}
        recs_by_date: Dict[str, List[Dict[str, Any]]] = {}

        def _register_rec(r_date: str, r_time: str, r_code: str, r_name: str, r_price: float, r_shares: int, r_src: str):
            if not r_date or not r_code:
                return
            entry = {
                "date": r_date,
                "time": r_time,
                "code": r_code,
                "name": r_name or (CODE_TO_META.get(r_code)[0] if CODE_TO_META.get(r_code) else r_code),
                "price": round(float(r_price or 0.0), 2),
                "shares": int(r_shares or 0),
                "src": r_src,
            }
            key = f"{r_code}_{r_date}"
            if key not in rec_by_code_date or (rec_by_code_date[key]["price"] <= 0 and entry["price"] > 0):
                rec_by_code_date[key] = entry
            day_list = recs_by_date.setdefault(r_date, [])
            if not any(x["code"] == r_code for x in day_list):
                day_list.append(entry)

        # 1. From agent_rec_history (ONLY BUY recommendation alerts; never mix SELL alerts into 当日建议买入!)
        for ar in self.state.get("agent_rec_history", []):
            oid_s = str(ar.get("order_id") or "")
            dir_s = str(ar.get("direction") or "").upper()
            if dir_s == "SELL" or oid_s.endswith("_S"):
                continue
            t_str = str(ar.get("time") or "")
            _register_rec(
                r_date=t_str[:10],
                r_time=t_str[11:16] or "10:00",
                r_code=str(ar.get("code") or ""),
                r_name=str(ar.get("name") or ""),
                r_price=float(ar.get("price") or 0.0),
                r_shares=int(ar.get("shares") or 0),
                r_src="Agent买点推荐",
            )

        # 2. From order_history BUY triggers
        for ho in self.state.get("order_history", []):
            if str(ho.get("direction") or "").upper() != "BUY":
                continue
            t_str = str(ho.get("time") or "")
            _register_rec(
                r_date=t_str[:10],
                r_time=t_str[11:16] or "10:00",
                r_code=str(ho.get("code") or ""),
                r_name=str(ho.get("name") or ""),
                r_price=float(ho.get("price") or 0.0),
                r_shares=int(ho.get("shares") or 0),
                r_src="Agent买入指令",
            )

        # 3. From daily_strategy_lock.json (use exact lock-time price & HH:MM; NEVER backfill 09:30 open price!)
        try:
            lock_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "daily_strategy_lock.json",
            )
            if os.path.exists(lock_path):
                with open(lock_path, "r", encoding="utf-8") as lf:
                    ldata = json.load(lf)
                ldate = str(ldata.get("date") or "")
                locks = ldata.get("locks") or {}
                lock_meta = ldata.get("lock_meta") or {}
                updated_hhmm = str(ldata.get("updated_at") or "")[11:16] or "锁池"
                if ldate and isinstance(locks, dict):
                    for strat_k in ("limit_up", "chase_limit", "sniper"):
                        meta_for_strat = lock_meta.get(strat_k) if isinstance(lock_meta, dict) else {}
                        for c_code in (locks.get(strat_k) or [])[:6]:
                            c_str = str(c_code)
                            m_item = (meta_for_strat or {}).get(c_str) or {}
                            # Only show price if recorded at actual lock time (never backfill 09:30 open price)
                            p_ref = float(m_item.get("price") or 0.0)
                            r_nm = str(m_item.get("name") or "")
                            r_tm = str(m_item.get("time") or updated_hhmm)
                            _register_rec(
                                r_date=ldate,
                                r_time=r_tm,
                                r_code=c_str,
                                r_name=r_nm,
                                r_price=p_ref,
                                r_shares=0,
                                r_src=f"今日锁定({strat_k})",
                            )
        except Exception:
            pass

        for f in result_fills:
            c = str(f.get("code") or "")
            d = str(f.get("date") or "")
            hit = rec_by_code_date.get(f"{c}_{d}")
            day_recs = recs_by_date.get(d, [])

            # Build dedicated "当日建议买入股票" summary (prioritize direct buy triggers > limit_up/chase_limit; include real time & lock-time price)
            if day_recs:
                prioritized = sorted(
                    day_recs,
                    key=lambda x: (
                        0 if ("买入" in x["src"] or "买点" in x["src"]) else (1 if ("limit_up" in x["src"] or "chase_limit" in x["src"]) else 2)
                    ),
                )
                def _fmt_rec_pill(x: Dict[str, Any]) -> str:
                    tm_s = str(x.get("time") or "").strip()
                    tm_short = tm_s[:5] if (len(tm_s) >= 5 and ":" in tm_s) else tm_s
                    p_part = f"@{x['price']:.2f}" if float(x.get("price") or 0.0) > 0 else ""
                    t_part = f"·{tm_short}" if tm_short else ""
                    return f"{x['name']}({x['code']}){p_part}{t_part}"
                f["daily_suggested_buys"] = "、".join(_fmt_rec_pill(x) for x in prioritized)
                f["daily_suggested_count"] = len(day_recs)
            else:
                f["daily_suggested_buys"] = "—"
                f["daily_suggested_count"] = 0

            if hit:
                f["agent_rec_matched"] = True
                p_txt = f" @ {hit['price']:.2f}元" if hit["price"] > 0 else ""
                f["agent_rec_text"] = f"✅ 命中Agent推荐：{hit['name']}({hit['code']}){p_txt}"
                if hit["price"] > 0 and float(f.get("price") or 0) > 0:
                    slip = round(((float(f["price"]) / hit["price"]) - 1.0) * 100.0, 2)
                    f["agent_rec_detail"] = f"{hit['src']} {hit['time']} | 实盘滑点 {slip:+.2f}%"
                else:
                    f["agent_rec_detail"] = f"{hit['src']} {hit['time']}"
            else:
                if day_recs:
                    f["agent_rec_matched"] = False
                    top_txt = " · ".join(
                        f"{x['name']}({x['code']})" + (f"@{x['price']:.2f}元" if x["price"] > 0 else "")
                        for x in day_recs[:2]
                    )
                    f["agent_rec_text"] = f"🤖 当日推荐：{top_txt}"
                    f["agent_rec_detail"] = (
                        f"共推荐 {len(day_recs)} 只（本笔为自主操作）"
                        if f.get("direction") == "BUY"
                        else f"当日Agent推荐买入 {len(day_recs)} 只"
                    )
                else:
                    f["agent_rec_matched"] = False
                    f["agent_rec_text"] = "—"
                    f["agent_rec_detail"] = "该日无Agent推荐买入存档"

        return result_fills

    def _load_pushed_signals(self) -> List[Dict[str, Any]]:
        """Read persistent BUY/SELL pushed signals from dedicated pushed_signals_log.json (never auto-cleared)."""
        try:
            if os.path.exists(self._signals_log_file):
                with open(self._signals_log_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        return []

    def _save_pushed_signals(self, items: List[Dict[str, Any]]) -> None:
        try:
            tmp = self._signals_log_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(items[:100], f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._signals_log_file)
        except Exception:
            pass

    def _append_pushed_signal(self, sig_type: str, title: str, detail: str, level: str = "info") -> Dict[str, Any]:
        """Persist a BUY/SELL reminder permanently until the user explicitly clicks Delete."""
        now_dt = datetime.datetime.now()
        entry = {
            "id": f"SIG_{now_dt.strftime('%Y%m%d_%H%M%S')}_{int(time.time() * 1000) % 1000}",
            "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "type": sig_type,
            "level": level,
            "title": title,
            "detail": detail,
        }
        items = self._load_pushed_signals()
        items.insert(0, entry)
        self._save_pushed_signals(items)
        return entry

    def delete_pushed_signal(self, sig_id: str) -> Dict[str, Any]:
        """Delete a single pushed signal explicitly requested by the user."""
        with self._lock:
            items = [x for x in self._load_pushed_signals() if str(x.get("id") or "") != str(sig_id)]
            self._save_pushed_signals(items)
            return self.get_status()

    def clear_pushed_signals(self) -> Dict[str, Any]:
        """Clear all pushed signals only when the user explicitly clicks Clear All."""
        with self._lock:
            self._save_pushed_signals([])
            return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            self._check_bridge_health()
            self._recalc_account()
            real_fills = self._load_ths_real_fills(limit=80)
            today_str = datetime.date.today().isoformat()
            # Strictly compute today_buy_count from REAL Tonghuashun buys (fills + live-synced today positions)
            real_bought_codes_today = {
                str(f.get("code") or "")
                for f in real_fills
                if str(f.get("date") or "") == today_str and str(f.get("direction") or "") == "BUY"
            }
            for p in self.state.get("positions", []):
                if (
                    str(p.get("entry_date") or "") == today_str
                    and str(p.get("entry_time") or "") in ("同花顺实时直读", "实盘手动校准")
                ):
                    real_bought_codes_today.add(str(p.get("code") or ""))
            self.state["account"]["today_buy_count"] = len(real_bought_codes_today)

            status_copy = json.loads(json.dumps(self.state))
            self._enrich_order_history(status_copy)
            status_copy["ths_real_fills"] = real_fills
            status_copy["pushed_signals"] = self._load_pushed_signals()
            try:
                status_copy["sentiment_thermometer"] = self.provider.compute_market_sentiment_thermometer()
            except Exception:
                status_copy["sentiment_thermometer"] = None
            return status_copy

    def update_config(self, new_cfg: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            cfg = self.state["config"]
            for k in [
                "enabled",
                "execution_mode",
                "broker_channel",
                "bridge_url",
                "galaxy_account_id",
                "ths_xiadan_path",
                "qmt_userdata_path",
                "strategy",
                "entry_window_mode",
                "max_single_order_rmb",
                "max_positions",
                "daily_max_buys",
                "enforce_t1_rule",
                "enable_voice_alert",
            ]:
                if k in new_cfg:
                    if k in ("enabled", "enforce_t1_rule", "enable_voice_alert"):
                        cfg[k] = bool(new_cfg[k])
                    elif k in ("max_single_order_rmb",):
                        cfg[k] = max(2000.0, float(new_cfg[k]))
                    elif k in ("max_positions", "daily_max_buys"):
                        cfg[k] = max(1, min(10, int(new_cfg[k])))
                    elif k == "entry_window_mode":
                        val = str(new_cfg[k]).strip()
                        cfg[k] = "anytime" if val == "all_day" else val
                    else:
                        cfg[k] = str(new_cfg[k]).strip()
            self._check_bridge_health()
            self._recalc_account()
            self._save_state()
            return self.get_status()

    def calibrate_real_positions(
        self,
        holdings: List[Dict[str, Any]],
        cash_available: float = 0.0,
        as_of_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Sync & lock exact live broker positions (e.g. from today's Tonghuashun intraday holding table,
        which updates in real time before T+1 nightly settlement writes to XcsLscjDataFile).
        Computes exact personalized T1/T2 profit targets, breakeven line, dynamic trailing exit, and stop-loss.
        """
        today_str = as_of_date or datetime.date.today().isoformat()
        valid_items = []
        for h in holdings:
            code, _, _ = self.provider.resolve_stock_code(str(h.get("code") or ""))
            sh = int(h.get("shares") or 0)
            entry_p = float(h.get("entry_price") or 0.0)
            entry_date = str(h.get("entry_date") or today_str)
            if is_tradable_hushen_a_share(code) and sh > 0 and entry_p > 0:
                valid_items.append((code, sh, entry_p, entry_date, h))

        # Evaluate all holdings in parallel OUTSIDE self._lock so /api/autotrader/status never blocks!
        eval_map: Dict[str, Dict[str, Any]] = {}
        if valid_items:
            def _eval_one(c_code: str):
                try:
                    return c_code, self.recommender.evaluate_stock(c_code, include_chart=False, fast_news=True)
                except Exception:
                    return c_code, None

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(valid_items))) as ex:
                for c_code, ev_res in ex.map(_eval_one, [x[0] for x in valid_items]):
                    if ev_res:
                        eval_map[c_code] = ev_res

        with self._lock:
            calibrated: List[Dict[str, Any]] = []
            for code, sh, entry_p, entry_date, h in valid_items:
                ev = eval_map.get(code)
                if ev:
                    q = ev["quote"]
                    tp = ev["trade_plan"]
                    tech = ev["technical"]
                    pa = ev["price_action"]
                    cur_p = float(q["price"] or h.get("cur_p") or entry_p)
                else:
                    # Bulletproof fallback using live Mac Tonghuashun price & name — NEVER drop a real holding!
                    cur_p = float(h.get("cur_p") or entry_p)
                    q = {
                        "name": str(h.get("name") or code),
                        "sector": "沪深A股",
                        "price": cur_p,
                        "change_pct": 0.0,
                    }
                    tp = {
                        "sell_tp1_price": round(entry_p * 1.05, 2),
                        "sell_tp2_price": round(entry_p * 1.10, 2),
                        "stop_loss": round(entry_p * 0.962, 2),
                        "dynamic_exit_price": round(entry_p * 0.962, 2),
                    }
                    tech = {"indicators": {"atr_pct": 3.5}}
                    pa = {"setup_type": "同花顺实盘持仓"}
                    ev = {"intraday_vwap": cur_p, "limit_up_tag": "", "composite_score": 75}
                atr_pct = float(tech.get("indicators", {}).get("atr_pct") or 3.2)
                is_cn = code.startswith("300") or code.startswith("301")

                t1_mult = max(0.055 if is_cn else 0.045, min(0.11 if is_cn else 0.08, atr_pct * 1.35 / 100.0))
                t2_mult = max(0.11 if is_cn else 0.095, min(0.22 if is_cn else 0.16, atr_pct * 2.7 / 100.0))
                sl_mult = max(0.038, min(0.068 if is_cn else 0.052, atr_pct * 1.15 / 100.0))

                t1_price = round(max(entry_p * (1.0 + t1_mult), float(tp["sell_tp1_price"])), 2)
                t2_price = round(max(entry_p * (1.0 + t2_mult), float(tp["sell_tp2_price"]), round(t1_price * 1.04, 2)), 2)

                cost_sl = round(entry_p * (1.0 - sl_mult), 2)
                struct_sl = float(tp["stop_loss"])
                stop_loss_price = round(
                    min(cur_p * 0.965, max(cost_sl, struct_sl))
                    if cur_p >= entry_p
                    else max(cost_sl, min(struct_sl, entry_p * 0.955)),
                    2,
                )
                breakeven_price = round(entry_p * 1.003, 2)
                dynamic_exit_price = round(max(float(tp.get("dynamic_exit_price") or 0.0), breakeven_price if cur_p >= entry_p * 1.025 else stop_loss_price), 2)

                mv = round(cur_p * sh, 2)
                cost_val = round(entry_p * sh, 2)
                pnl = round(mv - cost_val, 2)
                pnl_pct = round(((cur_p / max(entry_p, 0.01)) - 1.0) * 100.0, 2)

                if cur_p >= t2_price:
                    pos_advice = f"🎯 已达第二目标 T2({t2_price}元)，建议止盈清仓！"
                elif cur_p >= t1_price:
                    pos_advice = f"🎯 已达第一止盈 T1({t1_price}元)，建议减半落袋并推保本线 {breakeven_price}元！"
                elif cur_p <= stop_loss_price:
                    pos_advice = f"🚨 已破止损防守线({stop_loss_price}元)，建议严格止损！"
                elif pnl_pct >= 2.5:
                    pos_advice = f"📈 实盘浮盈 +{pnl_pct:.2f}% | T1止盈: {t1_price}元(减半) | T2目标: {t2_price}元 | 保本线: {breakeven_price}元 | 止损: {stop_loss_price}元"
                else:
                    pos_advice = f"🛡️ 实盘持仓({pnl_pct:+.2f}%) | T1止盈: {t1_price}元 | T2目标: {t2_price}元 | 破位止损: {stop_loss_price}元"

                prev_old = next((op for op in self.state.get("positions", []) if op.get("code") == code), {})
                calibrated.append({
                    "code": code,
                    "name": q["name"],
                    "sector": q["sector"],
                    "entry_date": entry_date,
                    "entry_time": str(h.get("entry_time") or "实时持仓"),
                    "entry_price": round(entry_p, 3),
                    "shares": sh,
                    "initial_shares": sh,
                    "available_shares": sh if entry_date != today_str else 0,
                    "current_price": cur_p,
                    "intraday_vwap": ev.get("intraday_vwap", cur_p),
                    "day_change_pct": q["change_pct"],
                    "market_value": mv,
                    "unrealized_pnl": pnl,
                    "unrealized_pnl_pct": pnl_pct,
                    "t1_price": t1_price,
                    "t2_price": t2_price,
                    "breakeven_price": breakeven_price,
                    "dynamic_exit_price": max(dynamic_exit_price, float(prev_old.get("dynamic_exit_price") or 0.0)),
                    "stop_loss_price": stop_loss_price,
                    "t1_triggered": bool(prev_old.get("t1_triggered", False)),
                    "consec_ride_days": int(prev_old.get("consec_ride_days") or 0),
                    "half_sell_alerted_date": str(prev_old.get("half_sell_alerted_date") or ""),
                    "sl_breach_count": int(prev_old.get("sl_breach_count") or 0),
                    "status_tag": pos_advice,
                    "limit_up_tag": ev.get("limit_up_tag", ""),
                    "pa_setup": pa.get("al_brooks_setup", ""),
                    "composite_score": ev.get("composite_score", 70),
                    "source": f"银河证券实盘持仓(已校准至{today_str})",
                })

            self.state["positions"] = calibrated
            self.state["account"]["calibrated_date"] = today_str
            self.state["account"]["real_cash_balance"] = round(float(cash_available), 2)
            self.state["account"]["cash"] = round(float(cash_available), 2)
            # 永久保留 11 月初期初本金锚点 (默认 61,787 元)，绝不在每次同步持仓时覆写！
            if not self.state["account"].get("initial_capital") or float(self.state["account"].get("initial_capital")) <= 0:
                self.state["account"]["initial_capital"] = 100000.0
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            names_str = "、".join(f"{p['name']}({p['code']} {p['shares']}股 @成本{p['entry_price']})" for p in calibrated)
            self.state["account"]["last_patrol_at"] = now_str
            self.state["account"]["last_patrol_summary"] = (
                f"✅ [{now_str}] 已精准同步您截止 {today_str} 的银河证券实盘持仓 {len(calibrated)} 只：{names_str}（可用资金 {cash_available:.2f} 元）"
            )
            self._push_alert(
                f"✅ 已精准校准 {today_str} 银河证券实盘持仓",
                self.state["account"]["last_patrol_summary"],
                "success",
            )
            self._recalc_account()
            self._save_state()
            return self.get_status()

    def _read_live_mac_ths_ui(self) -> Optional[Dict[str, Any]]:
        """
        Directly read real-time Galaxy Securities account balance & live holding rows from the running
        macOS native /Applications/同花顺.app window:
          - Priority 1 (FAST, ~0.8s): Native compiled Swift AXUIElement binary (`ths_ax_reader`)
            scanning ALL windows of Mac Tonghuashun with near-zero CPU & zero AppleEvent timeouts!
          - Priority 2 (Fallback): JXA (`osascript -l JavaScript`).
        """
        ax_bin = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "ths_ax_reader",
        )
        if os.path.isfile(ax_bin) and os.access(ax_bin, os.X_OK):
            try:
                raw_bin = subprocess.check_output(
                    [ax_bin],
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                ).decode("utf-8", errors="ignore").strip()
                if raw_bin:
                    parsed_bin = json.loads(raw_bin)
                    if parsed_bin.get("ok") and (
                        parsed_bin.get("holdings")
                        or parsed_bin.get("account")
                        or parsed_bin.get("closed_today")
                    ):
                        return parsed_bin
                    # Binary ran cleanly and confirmed no Trade/Holdings table is currently open
                    return None
            except Exception:
                pass

        jxa_script = r'''
const se = Application("System Events");
const procs = se.processes.whose({bundleIdentifier: "cn.com.10jqka.macstockPro"});
if (!procs || procs.length === 0) {
  JSON.stringify({ok: false, reason: "NOT_RUNNING"});
} else {
  const proc = procs[0];
  const wins = proc.windows();
  if (!wins || wins.length === 0) {
    JSON.stringify({ok: false, reason: "NO_WINDOW"});
  } else {
    function findTables(el, depth) {
      if (depth > 4) return [];
      let res = [];
      try {
        const r = el.role();
        if (r === "AXMenuBar" || r === "AXToolbar" || r === "AXButton" || r === "AXStaticText" || r === "AXTextField" || r === "AXImage" || r === "AXCheckBox" || r === "AXPopUpButton" || r === "AXMenuButton" || r === "AXRadioButton" || r === "AXScrollBar") return [];
        if (r === "AXTable") return [el];
        const ch = el.uiElements();
        for (let i = 0; i < ch.length; i++) {
          res = res.concat(findTables(ch[i], depth + 1));
        }
      } catch (e) {}
      return res;
    }
    function cellText(cell) {
      try {
        const sub = cell.uiElements();
        if (sub.length > 0) {
          const sv = sub[0].value();
          if (sv !== null && sv !== undefined) return String(sv).trim();
        }
        const v = cell.value();
        return v !== null && v !== undefined ? String(v).trim() : "";
      } catch (e) { return ""; }
    }
    const tables = findTables(wins[0], 0);
    let account = {};
    let holdings = [];
    let closed_today = [];
    for (let t = 0; t < tables.length; t++) {
      let colCount = 0;
      try { colCount = tables[t].columns().length; } catch (e) { colCount = 0; }
      if (colCount !== 2 && colCount < 9) continue; // fast-skip quote/watchlist/orderbook tables
      let rows = [];
      try { rows = tables[t].rows(); } catch (e) { continue; }
      if (rows.length > 50) continue; // skip large watchlist table
      for (let r = 0; r < rows.length; r++) {
        let cells = [];
        try { cells = rows[r].uiElements(); } catch (e) { continue; }
        if (cells.length === 2) {
          const k = cellText(cells[0]);
          const v = cellText(cells[1]);
          if (k === "总资产" || k === "总市值" || k === "总盈亏" || k === "当日盈亏" || k === "可用金额" || k === "资金余额") {
            account[k] = parseFloat(v) || 0;
          }
        } else if (cells.length >= 9) {
          const code = cellText(cells[0]);
          if (/^\d{6}$/.test(code)) {
            const name = cellText(cells[1]);
            const cur_p = parseFloat(cellText(cells[2])) || 0;
            const cost_p = parseFloat(cellText(cells[3])) || 0;
            const pnl_pct = parseFloat(cellText(cells[4])) || 0;
            const pnl = parseFloat(cellText(cells[5])) || 0;
            const day_pnl = parseFloat(cellText(cells[6])) || 0;
            const shares = Math.round(parseFloat(cellText(cells[7])) || 0);
            const mv = parseFloat(cellText(cells[8])) || 0;
            if (shares > 0 && cost_p > 0) {
              holdings.push({code, name, cur_p, cost_p, pnl_pct, pnl, day_pnl, shares, mv});
            } else if (shares === 0 && (Math.abs(pnl) > 0.01 || Math.abs(day_pnl) > 0.01)) {
              closed_today.push({code, name, cur_p, pnl, day_pnl});
            }
          }
        }
      }
      if (Object.keys(account).length > 0 && holdings.length > 0) break;
    }
    JSON.stringify({ok: true, account, holdings, closed_today});
  }
}
'''
        try:
            raw = subprocess.check_output(
                ["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa_script],
                stderr=subprocess.DEVNULL,
                timeout=25.0,
            ).decode("utf-8", errors="ignore").strip()
            if not raw:
                return None
            parsed = json.loads(raw)
            if parsed.get("ok") and (parsed.get("holdings") or parsed.get("account") or parsed.get("closed_today")):
                return parsed
        except Exception:
            pass
        return None

    def _record_live_closed_trades(self, live_ui: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Persist real-time intraday closed trades captured directly from the running Mac Tonghuashun UI
        (rows with shares == 0 and non-zero realized PnL) into live_trade_journal.json so that
        trade_audit has 0-second delay even before XcsLscjDataFile settles T+1/T+2.
        """
        journal_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "live_trade_journal.json",
        )
        journal: List[Dict[str, Any]] = []
        if os.path.exists(journal_path):
            try:
                journal = json.loads(open(journal_path, "r", encoding="utf-8").read())
                if not isinstance(journal, list):
                    journal = []
            except Exception:
                journal = []

        if live_ui and live_ui.get("closed_today"):
            today_str = datetime.date.today().isoformat()
            now_hm = datetime.datetime.now().strftime("%H:%M:%S")
            prev_pos_map = {p["code"]: p for p in self.state.get("positions", [])}
            active_holding_codes = {str(h.get("code") or "") for h in (live_ui.get("holdings") or []) if int(h.get("shares") or 0) > 0}
            by_key = {(item.get("code"), item.get("sell_date")): item for item in journal}
            prior_pnl_sigs = {
                (str(item.get("code") or ""), round(float(item.get("pnl_rmb") or 0.0), 2))
                for item in journal
                if str(item.get("sell_date") or "") < today_str
            }

            for ct in live_ui["closed_today"]:
                code = str(ct.get("code") or "")
                name = str(ct.get("name") or code)
                cur_p = float(ct.get("cur_p") or 0.0)
                pnl_rmb = round(float(ct.get("pnl") or ct.get("day_pnl") or 0.0), 2)
                if not code or abs(pnl_rmb) < 0.01:
                    continue
                # 绝不将仍在持仓中的股票误记为已平仓，也不重复记录前一日遗留在 UI 上的同笔盈亏
                if code in active_holding_codes:
                    continue
                if (code, pnl_rmb) in prior_pnl_sigs:
                    continue
                prev_p = prev_pos_map.get(code)
                est_shares = int(prev_p.get("shares") or 0) if prev_p else 0
                est_buy_p = float(prev_p.get("entry_price") or cur_p) if prev_p else cur_p
                est_buy_d = str(prev_p.get("entry_date") or today_str) if prev_p else today_str
                # Estimate pnl_pct if shares known, else use conservative 20,000 RMB notional estimate
                notional = (est_buy_p * est_shares) if (est_shares > 0 and est_buy_p > 0) else 20000.0
                pnl_pct = round((pnl_rmb / max(notional, 100.0)) * 100.0, 2)

                if pnl_pct >= 3.5:
                    exec_tag = "✅ 优质波段止盈"
                elif pnl_pct > 0:
                    exec_tag = "⚡ 偏早微利落袋 (<3.5%)"
                elif pnl_pct <= -4.5:
                    exec_tag = "🚨 止损偏晚/超纪律扛单 (<-4.5%)"
                else:
                    exec_tag = "🛡️ 纪律止损控制良好"

                rec = {
                    "code": code,
                    "name": name,
                    "buy_date": est_buy_d,
                    "buy_time": "实时持仓",
                    "buy_price": round(est_buy_p, 3),
                    "sell_date": today_str,
                    "sell_time": now_hm,
                    "sell_price": round(cur_p, 3),
                    "shares": est_shares,
                    "hold_days": 1,
                    "pnl_rmb": pnl_rmb,
                    "pnl_pct": pnl_pct,
                    "is_win": pnl_rmb > 0,
                    "source_tag": "⚡ 今日同花顺UI实时捕获",
                    "diff_note": "实时直读 Mac 同花顺今日已清仓交割记录（0秒延迟）",
                    "timing_tag": "⚡ 今日盘中实时平仓",
                    "exec_tag": exec_tag,
                    "is_morning_rush": False,
                }
                by_key[(code, today_str)] = rec

            journal = list(by_key.values())
            journal.sort(key=lambda x: (x.get("sell_date", ""), x.get("sell_time", "")), reverse=True)
            try:
                with open(journal_path, "w", encoding="utf-8") as f:
                    json.dump(journal[:200], f, ensure_ascii=False, indent=2)
            except Exception:
                pass
        return journal

    def _simulate_agent_exit_for_trade(
        self,
        code: str,
        buy_date: str,
        buy_price: float,
        shares: int,
        bars: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """
        Counterfactual replay of Agent's T+1 exit discipline on the user's exact bought stock:
          - Hard stop-loss: -3.8% (protects capital from deep drawdown)
          - Consecutive limit-up lock-in ride: if close >= prev_close * (1.195 for 300/301 else 1.095), hold
          - T1 partial take-profit: +4.0% (sell 50%, move remaining stop to breakeven +0.3%)
          - T2 full take-profit: +8.0%
          - Intraday surge dynamic profit lock: high >= +3.2% & close < +1.5% -> lock at +1.8%
          - Max hold: 3 trading days (exit at Day 3 close)
        """
        if not bars or buy_price <= 0 or shares <= 0 or not buy_date:
            return None
        if not is_tradable_hushen_a_share(str(code)):
            return None

        # Verify K-line is real and price-aligned with actual Tonghuashun execution price on buy_date
        buy_bar = None
        for b in bars:
            if str(b.get("date") or "") == buy_date:
                buy_bar = b
                break
        if not buy_bar:
            return None
        b_low = float(buy_bar.get("low") or 0.0)
        b_high = float(buy_bar.get("high") or 0.0)
        if b_low <= 0 or b_high <= 0:
            return None
        if not (b_low * 0.90 <= buy_price <= b_high * 1.10):
            return None

        post_bars = [b for b in bars if str(b.get("date") or "") > buy_date]
        if not post_bars:
            return None

        is_chinext = str(code).startswith(("300", "301"))
        lu_mult = 1.195 if is_chinext else 1.095
        stop_price = buy_price * 0.962
        t1_price = buy_price * 1.040
        t2_price = buy_price * 1.080
        surge_trigger = buy_price * 1.032
        surge_lock_price = buy_price * 1.018

        # Track prev_close for limit-up check
        prev_close = buy_price
        for b in bars:
            if str(b.get("date") or "") == buy_date:
                prev_close = float(b.get("close") or buy_price)
                break

        rem_weight = 1.0
        blended_exit_price = 0.0
        t1_done = False
        exit_date = str(post_bars[0].get("date") or "")
        exit_reason = ""
        hold_days = 0
        max_hold_days = 3

        for idx, bar in enumerate(post_bars[:5]):
            hold_days = idx + 1
            b_date = str(bar.get("date") or "")
            o = float(bar.get("open") or 0.0)
            h = float(bar.get("high") or 0.0)
            l = float(bar.get("low") or 0.0)
            c = float(bar.get("close") or 0.0)
            if c <= 0 or h <= 0 or l <= 0:
                continue

            is_limit_up = c >= prev_close * lu_mult

            # 1. Opening gap / intraday stop-loss check (before take-profit if opened below stop)
            if o <= stop_price:
                blended_exit_price += rem_weight * o
                rem_weight = 0.0
                exit_date = b_date
                exit_reason = "🛡️ 保本线防守离场" if t1_done else "🛡️ Agent纪律止损(-3.8%)"
                break

            # 2. T2 full take-profit check
            if h >= t2_price:
                if is_limit_up and hold_days < 4:
                    # Ride limit-up if sealed at close; lock stop to +4%
                    stop_price = max(stop_price, buy_price * 1.040)
                    t1_done = True
                    prev_close = c
                    continue
                fill_p = max(o, t2_price)
                blended_exit_price += rem_weight * fill_p
                rem_weight = 0.0
                exit_date = b_date
                exit_reason = "🎯 T2目标止盈(+8.0%)"
                break

            # 3. T1 partial take-profit (+4.0% sell half, raise stop to breakeven +0.3%)
            if not t1_done and h >= t1_price:
                fill_t1 = max(o, t1_price)
                blended_exit_price += 0.5 * fill_t1
                rem_weight = 0.5
                t1_done = True
                stop_price = buy_price * 1.003
                # Check if remaining 50% hit breakeven stop on same day pullback
                if c <= stop_price and not is_limit_up:
                    blended_exit_price += rem_weight * stop_price
                    rem_weight = 0.0
                    exit_date = b_date
                    exit_reason = "✅ T1减半(+4%)+保本锁利"
                    break

            # 4. Intraday surge dynamic profit lock (high >= +3.2% then fell back < +1.5%)
            if not t1_done and h >= surge_trigger and c < buy_price * 1.015:
                blended_exit_price += rem_weight * surge_lock_price
                rem_weight = 0.0
                exit_date = b_date
                exit_reason = "⚡ 冲高动态锁盈(+1.8%)"
                break

            # 5. Intraday stop-loss check
            if l <= stop_price:
                blended_exit_price += rem_weight * stop_price
                rem_weight = 0.0
                exit_date = b_date
                exit_reason = "✅ T1减半+保本防守" if t1_done else "🛡️ Agent纪律止损(-3.8%)"
                break

            # 6. Consecutive limit-up lock-in ride
            if is_limit_up and hold_days < 5:
                stop_price = max(stop_price, c * 0.962)
                prev_close = c
                continue

            # 7. Max holding window exit (Day 3 close)
            if hold_days >= max_hold_days:
                blended_exit_price += rem_weight * c
                rem_weight = 0.0
                exit_date = b_date
                exit_reason = "✅ T1减半+第3日尾盘清仓" if t1_done else "📅 第3日尾盘纪律离场"
                break

            prev_close = c

        if rem_weight > 0:
            last_bar = post_bars[min(len(post_bars) - 1, 4)]
            last_c = float(last_bar.get("close") or buy_price)
            blended_exit_price += rem_weight * last_c
            exit_date = str(last_bar.get("date") or exit_date)
            exit_reason = exit_reason or ("✅ T1减半+最新收盘估值" if t1_done else "📅 最新收盘估值")

        # Net return after ~0.10% A-share commission + stamp duty
        gross_ret = (blended_exit_price / max(buy_price, 0.001)) - 1.0
        net_ret_pct = round((gross_ret - 0.0010) * 100.0, 2)
        sim_pnl_rmb = round((shares * buy_price) * (net_ret_pct / 100.0), 2)

        return {
            "exit_date": exit_date,
            "exit_price": round(blended_exit_price, 3),
            "pnl_pct": net_ret_pct,
            "pnl_rmb": sim_pnl_rmb,
            "is_win": sim_pnl_rmb > 0,
            "reason": exit_reason,
        }

    def get_ths_trade_audit(self, days: int = 60) -> Dict[str, Any]:
        """
        Parse real Mac Tonghuashun Galaxy Securities execution ledger (XcsLscjDataFile_*)
        and match closed BUY->SELL round-trip trades against Agent order_history & strategy discipline:
          - Computes actual real-money win rate, net PnL, profit factor, avg win/loss.
          - Audits execution divergence:
              1) Followed Agent instruction vs Manual human trade;
              2) Morning impulse entry (09:30-09:59) vs Post-10:00 calm/tail entry win rate;
              3) Stop-loss discipline breach (loss > -4.5%) vs disciplined stop;
              4) Premature exit (< +2.0%) vs T1/T2 target capture.
        """
        with self._lock:
            from .data_provider import CODE_TO_META

            container_docs = os.path.expanduser(
                "~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents"
            )
            xcs_dir = os.path.join(container_docs, "XcsFold")
            cutoff_date = (
                (datetime.date.today() - datetime.timedelta(days=int(days))).strftime("%Y%m%d")
                if days and int(days) > 0
                else "20000101"
            )

            closed_trades: List[Dict[str, Any]] = []
            raw_fills: List[Dict[str, Any]] = []

            # Index Agent order_history AND daily_strategy_lock.json by (code, date) for direct comparison
            agent_orders_by_key: Dict[str, List[Dict[str, Any]]] = {}
            for ho in self.state.get("order_history", []):
                h_code = str(ho.get("code") or "")
                h_date = str(ho.get("time") or "")[:10].replace("-", "")
                if h_code and h_date:
                    agent_orders_by_key.setdefault(f"{h_code}_{h_date}", []).append(ho)

            try:
                lock_file = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "daily_strategy_lock.json",
                )
                if os.path.exists(lock_file):
                    with open(lock_file, "r", encoding="utf-8") as f:
                        lock_data = json.load(f)
                    if isinstance(lock_data, dict):
                        for l_key, l_val in lock_data.items():
                            # Key format: YYYY-MM-DD_strategy
                            l_date = str(l_key)[:10].replace("-", "")
                            items = l_val.get("items", []) if isinstance(l_val, dict) else []
                            for it in items:
                                c_code = str(it.get("code") or "")
                                if c_code and len(l_date) == 8:
                                    agent_orders_by_key.setdefault(f"{c_code}_{l_date}", []).append({
                                        "code": c_code,
                                        "price": it.get("entry_price") or it.get("price") or 0.0,
                                        "source": "daily_lock",
                                    })
            except Exception:
                pass

            xcs_files = self._safe_list_xcs_files(xcs_dir)
            if xcs_files:
                if xcs_files:
                    try:
                        raw_json = subprocess.check_output(
                            ["/usr/bin/plutil", "-convert", "json", "-o", "-", xcs_files[0]],
                            stderr=subprocess.DEVNULL,
                        )
                        ledger = json.loads(raw_json.decode("utf-8"))
                        for code, dates_dict in ledger.items():
                            if not isinstance(dates_dict, dict):
                                continue
                            # Skip bond/repo codes like 205001
                            if code.startswith(("204", "205", "131")):
                                continue
                            meta = CODE_TO_META.get(code)
                            stock_name = meta[0] if meta else code

                            # Track FIFO/average open position lot to form closed round-trips
                            open_sh = 0
                            open_cost_amt = 0.0
                            buy_date = ""
                            buy_time = ""
                            buy_price_first = 0.0

                            for d in sorted(dates_dict.keys()):
                                day_list = dates_dict[d]
                                if not isinstance(day_list, list):
                                    continue
                                for tr in sorted(day_list, key=lambda x: str(x.get("cjsj") or "")):
                                    cz = str(tr.get("czmc") or "")
                                    sl = int(float(tr.get("cjsl") or 0))
                                    jg = float(tr.get("cjjg") or 0.0)
                                    rq = str(tr.get("cjrq") or d)
                                    sj = str(tr.get("cjsj") or "09:30:00")
                                    if sl <= 0 or jg <= 0:
                                        continue
                                    if "回购" in cz:
                                        continue

                                    fmt_rq = f"{rq[:4]}-{rq[4:6]}-{rq[6:8]}" if len(rq) == 8 else rq
                                    if rq >= cutoff_date:
                                        raw_fills.append({
                                            "date": fmt_rq,
                                            "time": sj,
                                            "code": code,
                                            "name": stock_name,
                                            "action": "BUY" if "买" in cz else "SELL",
                                            "czmc": cz,
                                            "shares": sl,
                                            "price": round(jg, 3),
                                            "amount": round(sl * jg, 2),
                                        })

                                    if "买" in cz:
                                        if open_sh <= 0:
                                            open_sh = 0
                                            open_cost_amt = 0.0
                                            buy_date = rq
                                            buy_time = sj
                                            buy_price_first = jg
                                        fee_b = max(5.0, sl * jg * 0.00025)
                                        open_sh += sl
                                        open_cost_amt += sl * jg + fee_b
                                    elif "卖" in cz and open_sh > 0:
                                        sell_sh = min(sl, open_sh)
                                        avg_buy_p = open_cost_amt / max(open_sh, 1)
                                        cost_slice = avg_buy_p * sell_sh
                                        gross_sell = sell_sh * jg
                                        fee_s = max(5.0, gross_sell * 0.00025) + gross_sell * 0.0005
                                        net_sell = gross_sell - fee_s
                                        pnl_rmb = round(net_sell - cost_slice, 2)
                                        pnl_pct = round(((net_sell / max(cost_slice, 0.01)) - 1.0) * 100.0, 2)

                                        open_sh -= sell_sh
                                        open_cost_amt = max(0.0, open_cost_amt - cost_slice)
                                        if open_sh <= 0:
                                            open_sh = 0
                                            open_cost_amt = 0.0

                                        if rq >= cutoff_date:
                                            fmt_bd = f"{buy_date[:4]}-{buy_date[4:6]}-{buy_date[6:8]}" if len(buy_date) == 8 else buy_date
                                            try:
                                                d0 = datetime.datetime.strptime(buy_date[:8], "%Y%m%d").date()
                                                d1 = datetime.datetime.strptime(rq[:8], "%Y%m%d").date()
                                                hold_cal_days = max(1, (d1 - d0).days)
                                            except Exception:
                                                hold_cal_days = 1

                                            # Audit 1: Compare with Agent order_history
                                            agent_hits = agent_orders_by_key.get(f"{code}_{buy_date}", [])
                                            if agent_hits:
                                                source_tag = "🤖 跟随Agent下单指令"
                                                agent_ref_p = float(agent_hits[0].get("price") or avg_buy_p)
                                                slippage_pct = round(((avg_buy_p / max(agent_ref_p, 0.01)) - 1.0) * 100.0, 2)
                                                diff_note = f"Agent指令价 {agent_ref_p:.2f}元 vs 实盘 {avg_buy_p:.2f}元 (滑点 {slippage_pct:+.2f}%)"
                                            else:
                                                source_tag = "🖐️ 人为自主操作"
                                                diff_note = "无Agent同日买入指令（人工盘中自主建仓）"

                                            # Audit 2: Timing & Discipline Attribution
                                            is_morning_rush = buy_time[:5] < "10:00" and buy_time[:5] >= "09:25"
                                            is_tail_buy = buy_time[:5] >= "14:25"
                                            timing_tag = (
                                                "⚠️ 早盘09:30-09:59冲动买入"
                                                if is_morning_rush
                                                else ("🌙 尾盘14:25+确定性潜伏" if is_tail_buy else "☀️ 10:00后换手确认买入")
                                            )

                                            if pnl_pct >= 3.5:
                                                exec_tag = "✅ 优质波段止盈"
                                            elif pnl_pct > 0:
                                                exec_tag = "⚡ 偏早微利落袋 (<3.5%)"
                                            elif pnl_pct <= -4.5:
                                                exec_tag = "🚨 止损偏晚/超纪律扛单 (<-4.5%)"
                                            else:
                                                exec_tag = "🛡️ 纪律止损控制良好"

                                            closed_trades.append({
                                                "code": code,
                                                "name": stock_name,
                                                "buy_date": fmt_bd,
                                                "buy_time": buy_time,
                                                "buy_price": round(avg_buy_p, 3),
                                                "sell_date": fmt_rq,
                                                "sell_time": sj,
                                                "sell_price": round(jg, 3),
                                                "shares": sell_sh,
                                                "hold_days": hold_cal_days,
                                                "pnl_rmb": pnl_rmb,
                                                "pnl_pct": pnl_pct,
                                                "is_win": pnl_rmb > 0,
                                                "source_tag": source_tag,
                                                "diff_note": diff_note,
                                                "timing_tag": timing_tag,
                                                "exec_tag": exec_tag,
                                                "is_morning_rush": is_morning_rush,
                                            })
                    except Exception:
                        pass

            # Merge 0-second real-time closed trades captured from running Mac Tonghuashun UI (cached 25s)
            now_ts = time.time()
            if self._live_ui_cache_val is None or (now_ts - self._live_ui_cache_ts) > 25.0:
                self._live_ui_cache_val = self._read_live_mac_ths_ui()
                self._live_ui_cache_ts = now_ts
            live_ui_now = self._live_ui_cache_val
            live_journal = self._record_live_closed_trades(live_ui_now)
            existing_keys = {(t["code"], t["sell_date"]) for t in closed_trades}
            cutoff_iso = f"{cutoff_date[:4]}-{cutoff_date[4:6]}-{cutoff_date[6:8]}"
            for lj in live_journal:
                lk = (lj.get("code"), lj.get("sell_date"))
                if lk not in existing_keys and str(lj.get("sell_date") or "") >= cutoff_iso:
                    closed_trades.append(lj)
                    existing_keys.add(lk)

            closed_trades.sort(key=lambda x: (x["sell_date"], x["sell_time"]), reverse=True)
            raw_fills.sort(key=lambda x: (x["date"], x["time"]), reverse=True)

            # Counterfactual Agent-Advice Win Rate Replay on the user's real closed trades
            today_iso = datetime.date.today().isoformat()
            eval_trades = closed_trades[:60]
            unique_codes = list({t["code"] for t in eval_trades if t.get("code") and t.get("buy_price", 0) > 0})
            codes_to_fetch = [c for c in unique_codes if f"{c}_{today_iso}" not in self._audit_kline_cache]

            if codes_to_fetch:
                def _fetch_k(c_code: str):
                    try:
                        return c_code, self.provider.get_kline_history(c_code, limit=120, adjust="qfq")
                    except Exception:
                        return c_code, []

                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                    for c_code, k_bars in ex.map(_fetch_k, codes_to_fetch):
                        self._audit_kline_cache[f"{c_code}_{today_iso}"] = k_bars or []

            sim_total = 0
            sim_wins = 0
            sim_losses = 0
            sim_pnl_rmb = 0.0
            actual_pnl_of_sim = 0.0
            actual_wins_of_sim = 0

            for t in eval_trades:
                bars = self._audit_kline_cache.get(f"{t.get('code')}_{today_iso}", [])
                sim = self._simulate_agent_exit_for_trade(
                    code=str(t.get("code") or ""),
                    buy_date=str(t.get("buy_date") or ""),
                    buy_price=float(t.get("buy_price") or 0.0),
                    shares=int(t.get("shares") or 0),
                    bars=bars,
                )
                if sim:
                    t["agent_sim_exit_date"] = sim["exit_date"]
                    t["agent_sim_exit_price"] = sim["exit_price"]
                    t["agent_sim_pnl_pct"] = sim["pnl_pct"]
                    t["agent_sim_pnl_rmb"] = sim["pnl_rmb"]
                    t["agent_sim_is_win"] = sim["is_win"]
                    t["agent_sim_reason"] = sim["reason"]
                    t["agent_vs_human_diff_pct"] = round(sim["pnl_pct"] - float(t.get("pnl_pct") or 0.0), 2)
                    sim_total += 1
                    if sim["is_win"]:
                        sim_wins += 1
                    else:
                        sim_losses += 1
                    sim_pnl_rmb += sim["pnl_rmb"]
                    actual_pnl_of_sim += float(t.get("pnl_rmb") or 0.0)
                    if t.get("is_win"):
                        actual_wins_of_sim += 1
                else:
                    t["agent_sim_exit_date"] = ""
                    t["agent_sim_exit_price"] = None
                    t["agent_sim_pnl_pct"] = None
                    t["agent_sim_pnl_rmb"] = None
                    t["agent_sim_is_win"] = None
                    t["agent_sim_reason"] = "非A股/复权未对齐跳过" if not is_tradable_hushen_a_share(str(t.get("code") or "")) else "当日平仓/K线待对齐"
                    t["agent_vs_human_diff_pct"] = None

            agent_advice_wr = round((sim_wins / sim_total) * 100.0, 2) if sim_total > 0 else 0.0
            actual_wr_of_sim = round((actual_wins_of_sim / sim_total) * 100.0, 2) if sim_total > 0 else 0.0
            agent_advice_wr_delta = round(agent_advice_wr - actual_wr_of_sim, 2)
            agent_advice_pnl_rmb = round(sim_pnl_rmb, 2)
            agent_advice_alpha_rmb = round(sim_pnl_rmb - actual_pnl_of_sim, 2)

            total_n = len(closed_trades)
            wins = [t for t in closed_trades if t["is_win"]]
            losses = [t for t in closed_trades if not t["is_win"]]
            win_rate = round((len(wins) / total_n) * 100.0, 2) if total_n > 0 else 0.0
            total_pnl_rmb = round(sum(t["pnl_rmb"] for t in closed_trades), 2)
            avg_win_pct = round(sum(t["pnl_pct"] for t in wins) / len(wins), 2) if wins else 0.0
            avg_loss_pct = round(sum(t["pnl_pct"] for t in losses) / len(losses), 2) if losses else 0.0
            gross_win = sum(t["pnl_rmb"] for t in wins)
            gross_loss = abs(sum(t["pnl_rmb"] for t in losses))
            pf = round(gross_win / max(gross_loss, 0.01), 2) if gross_win > 0 else 0.0
            rr = round(avg_win_pct / abs(avg_loss_pct), 2) if avg_loss_pct < 0 else (avg_win_pct if avg_win_pct > 0 else 0.0)

            # Behavioral attribution stats
            morning_trades = [t for t in closed_trades if t["is_morning_rush"]]
            post10_trades = [t for t in closed_trades if not t["is_morning_rush"]]
            morning_wr = round((sum(1 for t in morning_trades if t["is_win"]) / len(morning_trades)) * 100.0, 1) if morning_trades else 0.0
            post10_wr = round((sum(1 for t in post10_trades if t["is_win"]) / len(post10_trades)) * 100.0, 1) if post10_trades else 0.0
            morning_pnl = round(sum(t["pnl_rmb"] for t in morning_trades), 2)
            post10_pnl = round(sum(t["pnl_rmb"] for t in post10_trades), 2)
            over_sl_trades = [t for t in closed_trades if t["pnl_pct"] <= -4.5]
            over_sl_loss = round(sum(t["pnl_rmb"] for t in over_sl_trades), 2)
            agent_followed = [t for t in closed_trades if "Agent" in t["source_tag"]]
            agent_followed_wins = sum(1 for t in agent_followed if t["is_win"])
            agent_followed_losses = len(agent_followed) - agent_followed_wins
            agent_followed_wr = round((agent_followed_wins / len(agent_followed)) * 100.0, 2) if agent_followed else 0.0
            agent_followed_pnl = round(sum(t["pnl_rmb"] for t in agent_followed), 2)
            manual_only = [t for t in closed_trades if "人为" in t["source_tag"]]

            diagnosis = (
                f"📊 近{days}天共完成 {total_n} 笔实盘闭环交易：实际胜率 {win_rate}%（{len(wins)}胜/{len(losses)}负），"
                f"实盘累计净盈亏 {total_pnl_rmb:+,.2f} 元（盈亏比 {rr}:1 / PF={pf}）。"
                f"🤖 若同批实盘买入严格依据 Agent 买卖建议（T1+4%减半/冲高动态锁盈/-3.8%止损）执行，交易胜率可提升至 {agent_advice_wr}%（{sim_wins}胜/{sim_losses}负，较实盘 {agent_advice_wr_delta:+.2f}%），"
                f"模拟净盈亏 {agent_advice_pnl_rmb:+,.0f} 元（较人为操作改善 {agent_advice_alpha_rmb:+,.0f} 元）。"
                f"其中【09:30-09:59 早盘追买】{len(morning_trades)} 笔（胜率 {morning_wr}%）"
                f" vs 【10:00后/尾盘买入】{len(post10_trades)} 笔（胜率 {post10_wr}%）；"
                f"【止损超限(<-4.5%)扛单】{len(over_sl_trades)} 笔（亏损 {over_sl_loss:,.0f} 元）。"
            )

            return {
                "ok": True,
                "days": days,
                "summary": {
                    "total_trades": total_n,
                    "win_count": len(wins),
                    "loss_count": len(losses),
                    "win_rate_pct": win_rate,
                    "total_pnl_rmb": total_pnl_rmb,
                    "avg_win_pct": avg_win_pct,
                    "avg_loss_pct": avg_loss_pct,
                    "win_loss_ratio": rr,
                    "profit_factor": pf,
                    "morning_count": len(morning_trades),
                    "morning_win_rate": morning_wr,
                    "morning_pnl_rmb": morning_pnl,
                    "post10_count": len(post10_trades),
                    "post10_win_rate": post10_wr,
                    "post10_pnl_rmb": post10_pnl,
                    "over_sl_count": len(over_sl_trades),
                    "over_sl_loss_rmb": over_sl_loss,
                    "agent_followed_count": len(agent_followed),
                    "agent_followed_win_count": agent_followed_wins,
                    "agent_followed_loss_count": agent_followed_losses,
                    "agent_followed_win_rate_pct": agent_followed_wr,
                    "agent_followed_pnl_rmb": agent_followed_pnl,
                    "agent_advice_total": sim_total,
                    "agent_advice_win_count": sim_wins,
                    "agent_advice_loss_count": sim_losses,
                    "agent_advice_win_rate_pct": agent_advice_wr,
                    "agent_advice_wr_delta": agent_advice_wr_delta,
                    "agent_advice_pnl_rmb": agent_advice_pnl_rmb,
                    "agent_advice_alpha_rmb": agent_advice_alpha_rmb,
                    "manual_count": len(manual_only),
                    "diagnosis": diagnosis,
                },
                "closed_trades": eval_trades,
                "recent_fills": raw_fills[:40],
            }

    def sync_from_mac_tonghuashun(self, live_ui_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Directly read and sync real Galaxy Securities positions and live account cash
        from the user's native macOS Tonghuashun client (/Applications/同花顺.app):
          - Priority 1 (REAL-TIME, 0-second delay): Direct JXA UI read from running Mac Tonghuashun window
            (runs OUTSIDE self._lock so status queries never block!).
          - Priority 2 (Fallback): Historical trade ledger XcsLscjDataFile_*.
        """
        # 0. Try REAL-TIME direct UI read OUTSIDE self._lock so /api/autotrader/status never freezes!
        live_ui = live_ui_override if live_ui_override is not None else self._read_live_mac_ths_ui()
        if live_ui:
            self._live_ui_cache_val = live_ui
            self._live_ui_cache_ts = time.time()
            try:
                self._record_live_closed_trades(live_ui)
            except Exception:
                pass

        today_str = datetime.date.today().isoformat()
        ui_acc_chk = (live_ui.get("account") or {}) if live_ui else {}
        is_live_cleared = (
            bool(live_ui)
            and (not live_ui.get("holdings"))
            and float(ui_acc_chk.get("总资产") or 0.0) > 0.0
            and float(ui_acc_chk.get("总市值") or 0.0) <= 0.01
        )
        if is_live_cleared:
            with self._lock:
                ui_cash = round(float(ui_acc_chk.get("可用金额") if "可用金额" in ui_acc_chk else ui_acc_chk.get("资金余额", 0.0)), 2)
                self.state["positions"] = []
                self.state["account"]["cash"] = ui_cash
                self.state["account"]["real_cash_balance"] = ui_cash
                self.state["account"]["total_assets"] = round(float(ui_acc_chk.get("总资产") or ui_cash), 2)
                self.state["account"]["market_value"] = 0.0
                if "当日盈亏" in ui_acc_chk:
                    self.state["account"]["day_pnl"] = round(float(ui_acc_chk["当日盈亏"]), 2)
                if "总盈亏" in ui_acc_chk:
                    self.state["account"]["holding_pnl"] = round(float(ui_acc_chk["总盈亏"]), 2)
                init_c = max(float(self.state["account"].get("initial_capital") or 100000.0), 1.0)
                ta_now = float(self.state["account"].get("total_assets") or ui_cash)
                self.state["account"]["total_pnl"] = round(ta_now - init_c, 2)
                self.state["account"]["total_pnl_pct"] = round(((ta_now / init_c) - 1.0) * 100.0, 2)
                self.state["account"]["calibrated_date"] = today_str
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.state["account"]["last_patrol_at"] = now_str
                self.state["account"]["last_patrol_summary"] = (
                    f"⚡ [{now_str}] 已从运行中的 Mac 同花顺窗口【秒级实时直读】当前已清仓空仓 (0 只) "
                    f"| 总资产 {self.state['account']['total_assets']:.2f} 元 | 可用资金 {ui_cash:.2f} 元"
                )
                self._save_state()
                return self.get_status()

        if live_ui and live_ui.get("holdings"):
            ui_acc = live_ui.get("account") or {}
            with self._lock:
                ui_cash = float(ui_acc.get("可用金额") if "可用金额" in ui_acc else ui_acc.get("资金余额", self.state["account"].get("cash", 0.0)))
                prev_pos_map = {p["code"]: p for p in self.state.get("positions", [])}
            # Look up each stock's true last BUY date from real Tonghuashun ledger so prior-day holdings
            # are NEVER miscounted as today's buys (fixing both today_buy_count and T+1 available_shares!)
            last_xcs_buy_date: Dict[str, str] = {}
            try:
                for rf in self._load_ths_real_fills(limit=200):
                    if rf.get("direction") == "BUY" and rf.get("code") and rf.get("date"):
                        if rf["code"] not in last_xcs_buy_date:
                            last_xcs_buy_date[rf["code"]] = str(rf["date"])
            except Exception:
                pass
            # Compute previous weekday string for prior-day T+1 sellable holdings whose XcsLscj hasn't settled yet
            prev_day_dt = datetime.date.today() - datetime.timedelta(days=1)
            while prev_day_dt.weekday() >= 5:
                prev_day_dt -= datetime.timedelta(days=1)
            prev_trade_day_str = prev_day_dt.isoformat()

            live_holdings_payload = []
            for h in live_ui["holdings"]:
                c = h["code"]
                prev_p = prev_pos_map.get(c)
                xcs_d = last_xcs_buy_date.get(c)
                avail_sh = int(h.get("avail_shares") or 0)
                stock_bal = int(h.get("stock_balance") or 0)
                is_prior_holding = (avail_sh > 0) or (stock_bal > 0)
                if xcs_d and xcs_d < today_str:
                    e_date = xcs_d
                elif prev_p and prev_p.get("entry_date") and prev_p.get("entry_date") < today_str:
                    e_date = prev_p["entry_date"]
                elif is_prior_holding:
                    e_date = prev_trade_day_str
                else:
                    e_date = today_str
                live_holdings_payload.append({
                    "code": c,
                    "name": str(h.get("name") or c),
                    "cur_p": round(float(h.get("cur_p") or h["cost_p"]), 3),
                    "shares": int(h["shares"]),
                    "entry_price": round(float(h["cost_p"]), 3),
                    "entry_date": e_date,
                    "entry_time": "同花顺实时直读",
                })
            # Parallel evaluation happens inside calibrate_real_positions OUTSIDE self._lock
            self.calibrate_real_positions(
                holdings=live_holdings_payload,
                cash_available=ui_cash,
                as_of_date=today_str,
            )
            with self._lock:
                # Override live account totals to match Tonghuashun UI to the exact cent
                if "总资产" in ui_acc and ui_acc["总资产"] > 0:
                    self.state["account"]["total_assets"] = round(float(ui_acc["总资产"]), 2)
                if "总市值" in ui_acc and ui_acc["总市值"] > 0:
                    self.state["account"]["market_value"] = round(float(ui_acc["总市值"]), 2)
                if "当日盈亏" in ui_acc:
                    self.state["account"]["day_pnl"] = round(float(ui_acc["当日盈亏"]), 2)
                if "总盈亏" in ui_acc:
                    self.state["account"]["holding_pnl"] = round(float(ui_acc["总盈亏"]), 2)
                init_c = max(float(self.state["account"].get("initial_capital") or 100000.0), 1.0)
                ta_now = float(self.state["account"].get("total_assets") or 0.0)
                if ta_now > 0:
                    self.state["account"]["total_pnl"] = round(ta_now - init_c, 2)
                    self.state["account"]["total_pnl_pct"] = round(((ta_now / init_c) - 1.0) * 100.0, 2)

                self.state["ths_watchlist"] = []
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                held_desc = "、".join(
                    f"{p['name']}({p['code']} {p['shares']}股 @成本{p['entry_price']})"
                    for p in self.state["positions"]
                )
                self.state["account"]["last_patrol_at"] = now_str
                self.state["account"]["last_patrol_summary"] = (
                    f"⚡ [{now_str}] 已从运行中的 Mac 同花顺窗口【秒级实时直读】持仓 {len(self.state['positions'])} 只：{held_desc} "
                    f"| 可用资金 {ui_cash:.2f} 元"
                )
                self._save_state()
                return self.get_status()

        with self._lock:
            container_docs = os.path.expanduser(
                "~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents"
            )
            xcs_dir = os.path.join(container_docs, "XcsFold")
            cloud_dir = os.path.join(container_docs, "cloud_store")

            # If live UI read returned None (e.g. Mac Tonghuashun is currently on Market Quote tab instead of Trade/Holdings tab),
            # do NOT overwrite newer positions with stale XcsLscjDataFile! Warn the user clearly.
            existing_pos = self.state.get("positions", [])
            has_live_synced = any(
                str(p.get("entry_time") or "") in ("同花顺实时直读", "实盘手动校准")
                for p in existing_pos
            )
            if has_live_synced:
                now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.state["account"]["last_patrol_at"] = now_str
                self.state["account"]["last_patrol_summary"] = (
                    f"⚠️ [{now_str}] 未在 Mac 同花顺当前窗口检测到【交易 → 持仓】列表（可能当前停留在行情/自选页），"
                    f"已保护当前持仓不被旧本地交割文件覆盖。请在 Mac 同花顺切换到【交易 → 持仓】界面后，再点一次【🍎 同步Mac同花顺实时持仓】即可 0 秒同步！"
                )
                self._save_state()
                return self.get_status()

            open_holdings: List[Dict[str, Any]] = []
            recent_real_trades: List[Dict[str, Any]] = []
            galaxy_client_id = ""

            # 1. Parse real Galaxy Securities trade ledger (XcsLscjDataFile_<galaxy_id>_<ths_uid>)
            xcs_files = self._safe_list_xcs_files(xcs_dir)
            if xcs_files:
                if xcs_files:
                    latest_xcs = xcs_files[0]
                    parts = os.path.basename(latest_xcs).split("_")
                    if len(parts) >= 2:
                        galaxy_client_id = parts[1]
                    try:
                        raw_json = subprocess.check_output(
                            ["/usr/bin/plutil", "-convert", "json", "-o", "-", latest_xcs],
                            stderr=subprocess.DEVNULL,
                        )
                        ledger = json.loads(raw_json.decode("utf-8"))
                        for code, dates_dict in ledger.items():
                            if not isinstance(dates_dict, dict) or not is_tradable_hushen_a_share(code):
                                continue
                            net_sh = 0
                            net_cost = 0.0
                            last_buy_date = ""
                            last_buy_time = "09:30:00"
                            for d in sorted(dates_dict.keys()):
                                day_list = dates_dict[d]
                                if not isinstance(day_list, list):
                                    continue
                                for tr in day_list:
                                    cz = str(tr.get("czmc") or "")
                                    sl = int(float(tr.get("cjsl") or 0))
                                    jg = float(tr.get("cjjg") or 0.0)
                                    rq = str(tr.get("cjrq") or d)
                                    sj = str(tr.get("cjsj") or "09:30:00")
                                    htbh = str(tr.get("htbh") or "")
                                    if rq >= "20261101" and sl > 0:
                                        recent_real_trades.append({
                                            "date": f"{rq[:4]}-{rq[4:6]}-{rq[6:8]}" if len(rq) == 8 else rq,
                                            "time": sj,
                                            "code": code,
                                            "action": "BUY" if "买" in cz else "SELL",
                                            "czmc": cz,
                                            "shares": sl,
                                            "price": round(jg, 3),
                                            "htbh": htbh,
                                        })
                                    if "买" in cz:
                                        if net_sh <= 0:
                                            net_sh = 0
                                            net_cost = 0.0
                                        amt = sl * jg
                                        fee = max(5.0, amt * 0.00025)
                                        net_sh += sl
                                        net_cost += amt + fee
                                        last_buy_date = rq
                                        last_buy_time = sj
                                    elif "卖" in cz:
                                        amt = sl * jg
                                        fee = max(5.0, amt * 0.00025) + amt * 0.0005
                                        net_sh -= sl
                                        net_cost -= (amt - fee)
                                        if net_sh <= 0:
                                            net_sh = 0
                                            net_cost = 0.0
                            if net_sh > 0 and net_cost > 0:
                                diluted_cost = round(net_cost / net_sh, 3)
                                fmt_date = (
                                    f"{last_buy_date[:4]}-{last_buy_date[4:6]}-{last_buy_date[6:8]}"
                                    if len(last_buy_date) == 8
                                    else datetime.date.today().isoformat()
                                )
                                open_holdings.append({
                                    "code": code,
                                    "shares": net_sh,
                                    "entry_price": diluted_cost,
                                    "entry_date": fmt_date,
                                    "entry_time": last_buy_time,
                                })
                    except Exception:
                        pass

            # 2. Parse user's Mac Tonghuashun Watchlist ("重点关注" / 自选股)
            watchlist_codes: List[str] = []
            if os.path.isdir(cloud_dir):
                import re
                for root, _, files in os.walk(cloud_dir):
                    for fn in files:
                        if fn.endswith(".dat"):
                            fpath = os.path.join(root, fn)
                            try:
                                raw_bytes = open(fpath, "rb").read()
                                txt = raw_bytes.decode("latin1")
                                found = re.findall(r"\b(00\d{4}|30\d{4}|60\d{4})\b", txt)
                                for c in found:
                                    if is_tradable_hushen_a_share(c) and c not in watchlist_codes:
                                        watchlist_codes.append(c)
                            except Exception:
                                pass

            # 3. Evaluate every held position & compute explicit profit targets (T1/T2) and stop-loss points
            today_str = datetime.date.today().isoformat()
            synced_positions: List[Dict[str, Any]] = []
            for h in open_holdings:
                code = h["code"]
                entry_p = float(h["entry_price"])
                sh = int(h["shares"])
                try:
                    ev = self.recommender.evaluate_stock(code, include_chart=False, fast_news=True)
                    q = ev["quote"]
                    tp = ev["trade_plan"]
                    tech = ev["technical"]
                    pa = ev["price_action"]
                except Exception:
                    continue

                cur_p = float(q["price"])
                atr_pct = float(tech.get("indicators", {}).get("atr_pct") or 3.2)
                is_cn = code.startswith("300") or code.startswith("301")

                # Compute personalized T1, T2, Dynamic Exit, and Hard Stop-Loss anchored on both Entry Cost & Live Structure
                t1_mult = max(0.045, min(0.11 if is_cn else 0.08, atr_pct * 1.35 / 100.0))
                t2_mult = max(0.095, min(0.22 if is_cn else 0.16, atr_pct * 2.7 / 100.0))
                sl_mult = max(0.038, min(0.075 if is_cn else 0.055, atr_pct * 1.15 / 100.0))

                cost_t1 = round(entry_p * (1.0 + t1_mult), 2)
                cost_t2 = round(entry_p * (1.0 + t2_mult), 2)
                t1_price = round(max(cost_t1, float(tp["sell_tp1_price"])), 2)
                t2_price = round(max(cost_t2, float(tp["sell_tp2_price"]), round(t1_price * 1.04, 2)), 2)

                # Stop loss: protect capital around entry_price * (1 - sl_mult) or structural support
                cost_sl = round(entry_p * (1.0 - sl_mult), 2)
                struct_sl = float(tp["stop_loss"])
                stop_loss_price = round(min(cur_p * 0.968, max(cost_sl, struct_sl)) if cur_p >= entry_p else max(cost_sl, min(struct_sl, entry_p * 0.955)), 2)
                breakeven_price = round(entry_p * 1.003, 2)
                dynamic_exit_price = round(max(float(tp.get("dynamic_exit_price") or 0.0), stop_loss_price), 2)

                mv = round(cur_p * sh, 2)
                cost_val = round(entry_p * sh, 2)
                pnl = round(mv - cost_val, 2)
                pnl_pct = round(((cur_p / max(entry_p, 0.01)) - 1.0) * 100.0, 2)

                # Actionable diagnosis for this position
                if cur_p >= t2_price:
                    pos_advice = f"🎯 已触及第二止盈目标 T2({t2_price}元)，建议立即止盈清仓落袋！"
                elif cur_p >= t1_price:
                    pos_advice = f"🎯 已达第一止盈位 T1({t1_price}元)，建议减半仓落袋，余仓止损上移至保本价 {breakeven_price}元！"
                elif cur_p <= stop_loss_price:
                    pos_advice = f"🚨 当前价({cur_p}元)已触及止损防守线({stop_loss_price}元)，建议逢反抽严格执行止损纪律！"
                elif pnl_pct > 0:
                    pos_advice = f"📈 持仓浮盈 +{pnl_pct:.2f}% | 第一止盈 T1: {t1_price}元(减半) | 目标 T2: {t2_price}元 | 保本线: {breakeven_price}元 | 止损: {stop_loss_price}元"
                else:
                    pos_advice = f"🛡️ 持仓震荡整理({pnl_pct:.2f}%) | 反攻止盈 T1: {t1_price}元 / 保本价: {breakeven_price}元 | 破位止损底线: {stop_loss_price}元"

                synced_positions.append({
                    "code": code,
                    "name": q["name"],
                    "sector": q["sector"],
                    "entry_date": h["entry_date"],
                    "entry_time": h["entry_time"],
                    "entry_price": entry_p,
                    "shares": sh,
                    "initial_shares": sh,
                    "available_shares": sh if h["entry_date"] != today_str else 0,
                    "current_price": cur_p,
                    "intraday_vwap": ev.get("intraday_vwap", cur_p),
                    "day_change_pct": q["change_pct"],
                    "market_value": mv,
                    "unrealized_pnl": pnl,
                    "unrealized_pnl_pct": pnl_pct,
                    "t1_price": t1_price,
                    "t2_price": t2_price,
                    "breakeven_price": breakeven_price,
                    "dynamic_exit_price": dynamic_exit_price,
                    "stop_loss_price": stop_loss_price,
                    "t1_triggered": False,
                    "consec_ride_days": 0,
                    "status_tag": pos_advice,
                    "limit_up_tag": ev.get("limit_up_tag", ""),
                    "pa_setup": pa.get("setup_type", ""),
                    "composite_score": ev.get("composite_score", 70),
                    "source": "银河证券×Mac同花顺实盘持仓",
                })

            # 4. Watchlist table removed from UI; skip serial 10-stock evaluation to keep sync fast
            watchlist_plans: List[Dict[str, Any]] = []

            # Update state with synced real positions and watchlist
            # 🛡️ 防 T+1 延迟覆写保护: 若当日已校准过当日实时持仓，则仅刷新当前持仓实时行情与自选股，不用昨日T+1历史单覆盖！
            is_calibrated_today = self.state["account"].get("calibrated_date") == today_str and len(self.state["positions"]) > 0
            if is_calibrated_today:
                self.calibrate_real_positions(
                    holdings=[
                        {
                            "code": p["code"],
                            "shares": p["shares"],
                            "entry_price": p["entry_price"],
                            "entry_date": p["entry_date"],
                            "entry_time": p.get("entry_time", "实时持仓"),
                        }
                        for p in self.state["positions"]
                    ],
                    cash_available=float(self.state["account"].get("cash", 0.0)),
                    as_of_date=today_str,
                )
                self.state["ths_watchlist"] = watchlist_plans
                self._save_state()
                return self.get_status()

            if synced_positions:
                self.state["positions"] = synced_positions
            self.state["ths_watchlist"] = watchlist_plans
            if galaxy_client_id and not self.state["config"].get("galaxy_account_id"):
                self.state["config"]["galaxy_account_id"] = galaxy_client_id

            # Keep user's real available cash (NEVER fabricate +20,000 RMB virtual cash!)
            # So total_assets == real market_value + real available cash, and total_pnl == real holding PnL!
            real_cash = round(float(self.state["account"].get("real_cash_balance", 24.62)), 2)
            self.state["account"]["real_cash_balance"] = real_cash
            self.state["account"]["cash"] = real_cash
            if not self.state["account"].get("initial_capital") or float(self.state["account"].get("initial_capital")) <= 0:
                self.state["account"]["initial_capital"] = 100000.0

            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            held_names = [f"{p['name']}({p['code']} {p['shares']}股 @成本{p['entry_price']}元)" for p in synced_positions]
            wl_names = [f"{w['name']}({w['code']})" for w in watchlist_plans]
            summary_msg = (
                f"⚠️ [{now_str}] 未在 Mac 同花顺当前界面检测到【交易 → 持仓】表格（可能停留在行情页），"
                f"暂回退到历史本地交割文件（存在 T+1~T+2 延迟）。请在 Mac 同花顺切到【交易 → 持仓】界面后，再点【🍎 同步Mac同花顺实时持仓】即可 0 秒更新实时持仓！"
            )
            self.state["account"]["last_patrol_at"] = now_str
            self.state["account"]["last_patrol_summary"] = summary_msg
            self._push_alert(
                "🍎 已同步 Mac 同花顺实盘持仓与自选股",
                summary_msg,
                "success",
            )
            self._recalc_account()
            self._save_state()
            return self.get_status()

    def reset_account(self, initial_capital: float = 100000.0) -> Dict[str, Any]:
        with self._lock:
            saved_cfg = dict(self.state["config"])
            self.state = self._default_state()
            self.state["config"] = saved_cfg
            self.state["account"]["initial_capital"] = float(initial_capital)
            self.state["account"]["cash"] = float(initial_capital)
            self.state["account"]["total_assets"] = float(initial_capital)
            self._push_alert("🔄 托管账户已重置", f"初始资金已重置为 {initial_capital:,.2f} 元，持仓与交割单已清空。", "info")
            self._save_state()
            return self.get_status()

    def execute_buy_stock(
        self,
        code: str,
        custom_price: Optional[float] = None,
        custom_shares: Optional[int] = None,
        reason: str = "🎯 盘中从容买点触发·自动委托建仓",
        force_now: bool = False,
        position_scale: float = 1.0,
    ) -> Dict[str, Any]:
        """Execute or queue a buy order for a specific stock with full 5-layer risk-lock checks."""
        with self._lock:
            code, _, _ = self.provider.resolve_stock_code(code)
            if not is_tradable_hushen_a_share(code):
                return {"ok": False, "error": f"股票 {code} 不属于可交易沪深A股（已剔除科创板/ST）"}

            cfg = self.state["config"]
            acc = self.state["account"]
            today_str = datetime.date.today().isoformat()

            # Risk Lock 1: Same-stock idempotency check (同股防重锁)
            if any(p["code"] == code for p in self.state["positions"]):
                return {"ok": False, "error": f"同股防重锁拦截：{code} 已在当前持仓中，顺势锁仓不重复追高建仓"}

            is_alert_only = (cfg.get("broker_channel") == "mac_ths_native")

            # Risk Lock 2: Max concurrent positions check (in mac_ths_native alert mode, still recommend buys so user can rotate/swap)
            if (not is_alert_only) and len(self.state["positions"]) >= int(cfg.get("max_positions", 3)):
                return {"ok": False, "error": f"持仓只数上限锁拦截：当前已持仓 {len(self.state['positions'])} 只（上限 {cfg['max_positions']} 只）"}

            # Evaluate stock to get live quote, VWAP, and T1/T2/Stop levels
            ev = self.recommender.evaluate_stock(code, include_chart=False, fast_news=True)
            q = ev["quote"]
            tp = ev["trade_plan"]

            exec_price = round(float(custom_price or q["price"]), 2)
            if exec_price <= 0:
                return {"ok": False, "error": "无效的委托价格"}

            # Risk Lock 3: Calculate 100-share lot size; in mac_ths_native alert mode, IGNORE remaining cash so valid buy alerts always fire
            eff_scale = max(0.0, min(1.0, float(position_scale)))
            if eff_scale <= 0.0:
                return {"ok": False, "error": "情绪冰点仓位系数为 0.0，暂停新开仓"}
            single_cap_budget = float(cfg.get("max_single_order_rmb", 25000.0)) * eff_scale
            max_order_budget = single_cap_budget if is_alert_only else min(single_cap_budget, float(acc["cash"]) * 0.98)
            if custom_shares and custom_shares >= 100:
                shares = (int(custom_shares) // 100) * 100
            else:
                shares = int(max_order_budget // (exec_price * 100.0)) * 100
                # If stock price is high (e.g. >200 RMB), allow 1 lot (100 shares) when alert-only or cash allows
                if shares < 100 and (is_alert_only or float(acc["cash"]) >= exec_price * 100.0 * 1.002):
                    shares = 100

            if shares < 100:
                return {
                    "ok": False,
                    "error": f"可用资金或单笔限额不足买入 1 手(100股) {q['name']}({code})，需约 {exec_price * 100:.0f} 元",
                }

            gross_amt = round(exec_price * shares, 2)
            fee = round(max(5.0, gross_amt * 0.00025), 2)
            total_cost = round(gross_amt + fee, 2)
            if (not is_alert_only) and total_cost > float(acc["cash"]):
                return {"ok": False, "error": f"可用资金不足：需要 {total_cost:.2f} 元，当前可用 {acc['cash']:.2f} 元"}

            now_dt = datetime.datetime.now()
            order_id = f"ORD_{now_dt.strftime('%Y%m%d_%H%M%S')}_{code}"

            # If semi_auto and not explicitly confirmed by user click, put into pending_orders
            if cfg.get("execution_mode") == "semi_auto" and not force_now:
                if any(po["code"] == code and po["status"] == "PENDING" for po in self.state["pending_orders"]):
                    return {"ok": False, "error": f"{q['name']}({code}) 已在待确认委托队列中"}
                pending_item = {
                    "order_id": order_id,
                    "created_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "direction": "BUY",
                    "code": code,
                    "name": q["name"],
                    "sector": q["sector"],
                    "price": exec_price,
                    "shares": shares,
                    "amount": gross_amt,
                    "t1_price": tp["sell_tp1_price"],
                    "t2_price": tp["sell_tp2_price"],
                    "dynamic_exit_price": tp.get("dynamic_exit_price", tp["breakeven_sell_price"]),
                    "stop_loss_price": tp["stop_loss"],
                    "reason": reason,
                    "status": "PENDING",
                }
                self.state["pending_orders"].insert(0, pending_item)
                self._push_alert(
                    f"🔔 待确认买单：{q['name']}({code})",
                    f"建议买入价 {exec_price:.2f} 元 × {shares} 股（约 {gross_amt:,.0f} 元），请点击【确认下单】发往同花顺/银河。",
                    "warning",
                )
                self._save_state()
                return {"ok": True, "queued": True, "order": pending_item, "status": self.get_status()}

            # Execute buy order immediately
            broker_res = self._forward_to_broker_bridge({
                "order_id": order_id,
                "action": "BUY",
                "code": code,
                "name": q["name"],
                "price": exec_price,
                "shares": shares,
            })

            # In Mac Native Tonghuashun mode (mac_ths_native), NEVER fabricate virtual positions or increment today_buy_count!
            # Only wake up Mac Tonghuashun + notify the user; actual positions & today_buy_count are strictly synced from real Tonghuashun trades.
            if cfg.get("broker_channel") == "mac_ths_native":
                notified_today = self.state["account"].get("notified_buy_codes_today")
                if not isinstance(notified_today, list) or self.state["account"].get("notified_date") != today_str:
                    notified_today = []
                    self.state["account"]["notified_date"] = today_str
                if code not in notified_today:
                    notified_today.append(code)
                self.state["account"]["notified_buy_codes_today"] = notified_today
                rec_hist = self.state.setdefault("agent_rec_history", [])
                rec_hist.insert(0, {
                    "order_id": order_id,
                    "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "code": code,
                    "name": q["name"],
                    "price": exec_price,
                    "shares": shares,
                    "reason": reason,
                })
                self.state["agent_rec_history"] = rec_hist[:150]
                self._append_pushed_signal(
                    sig_type="BUY",
                    title=f"🔔 买点提醒：{q['name']}({code})",
                    detail=f"建议买入价 {exec_price:.2f} 元 × {shares} 股 (约 {gross_amt:,.0f} 元) | T1:{tp['sell_tp1_price']}元 / 止损:{tp['stop_loss']}元 | {reason}",
                    level="info",
                )
                self._push_alert(
                    f"🔔 买点提醒（未自动计入持仓）：{q['name']}({code})",
                    f"建议买入价 {exec_price:.2f} 元 × {shares} 股 (约 {gross_amt:,.0f} 元) | T1:{tp['sell_tp1_price']}元 / 止损:{tp['stop_loss']}元 | {broker_res['msg']}（待您在同花顺实际成交后同步计入持仓）",
                    "info",
                )
                self._save_state()
                return {
                    "ok": True,
                    "queued": False,
                    "notified_only": True,
                    "order": {
                        "order_id": order_id,
                        "code": code,
                        "name": q["name"],
                        "price": exec_price,
                        "shares": shares,
                        "reason": reason,
                        "broker_result": broker_res["msg"],
                    },
                    "status": self.get_status(),
                }

            acc["cash"] = round(float(acc["cash"]) - total_cost, 2)
            acc["today_buy_count"] = int(acc.get("today_buy_count", 0)) + 1

            new_pos = {
                "code": code,
                "name": q["name"],
                "sector": q["sector"],
                "entry_date": today_str,
                "entry_time": now_dt.strftime("%H:%M:%S"),
                "entry_price": exec_price,
                "shares": shares,
                "initial_shares": shares,
                "available_shares": 0 if cfg.get("enforce_t1_rule", True) else shares,
                "current_price": exec_price,
                "intraday_vwap": ev.get("intraday_vwap", exec_price),
                "day_change_pct": q["change_pct"],
                "market_value": gross_amt,
                "unrealized_pnl": 0.0,
                "unrealized_pnl_pct": 0.0,
                "t1_price": tp["sell_tp1_price"],
                "t2_price": tp["sell_tp2_price"],
                "dynamic_exit_price": tp.get("dynamic_exit_price", tp["breakeven_sell_price"]),
                "stop_loss_price": tp["stop_loss"],
                "t1_triggered": False,
                "consec_ride_days": 0,
                "status_tag": "🔒 今日新仓(T+1锁定期)" if cfg.get("enforce_t1_rule", True) else "🛡️ 持仓盯盘中(可卖)",
                "limit_up_tag": ev.get("limit_up_tag", ""),
            }
            self.state["positions"].insert(0, new_pos)

            hist_entry = {
                "order_id": order_id,
                "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "direction": "BUY",
                "code": code,
                "name": q["name"],
                "price": exec_price,
                "shares": shares,
                "amount": gross_amt,
                "fee": fee,
                "realized_pnl": None,
                "realized_pnl_pct": None,
                "reason": reason,
                "broker_result": broker_res["msg"],
            }
            self.state["order_history"].insert(0, hist_entry)
            self.state["order_history"] = self.state["order_history"][:100]

            self._push_alert(
                f"📥 自动建仓成交：{q['name']}({code})",
                f"买入 {exec_price:.2f} 元 × {shares} 股 (金额 {gross_amt:,.0f} 元) | T1止盈:{tp['sell_tp1_price']}元 / T2:{tp['sell_tp2_price']}元 / 止损:{tp['stop_loss']}元 | {broker_res['msg']}",
                "success",
            )
            self._recalc_account()
            self._save_state()
            return {"ok": True, "queued": False, "order": hist_entry, "status": self.get_status()}

    def execute_sell_stock(
        self,
        code: str,
        sell_ratio: float = 1.0,
        custom_price: Optional[float] = None,
        reason: str = "📤 盘中策略触发平仓卖出",
        bypass_t1: bool = False,
    ) -> Dict[str, Any]:
        """Execute a partial (e.g. 50% T1) or full (100% T2/Stop) sell order on an existing position."""
        with self._lock:
            code, _, _ = self.provider.resolve_stock_code(code)
            pos_idx = next((i for i, p in enumerate(self.state["positions"]) if p["code"] == code), None)
            if pos_idx is None:
                return {"ok": False, "error": f"当前未持有 {code}，无法卖出"}

            pos = self.state["positions"][pos_idx]
            cfg = self.state["config"]
            acc = self.state["account"]
            today_str = datetime.date.today().isoformat()

            if cfg.get("enforce_t1_rule", True) and not bypass_t1 and pos.get("entry_date") == today_str:
                return {
                    "ok": False,
                    "error": f"A股 T+1 交收限制：{pos['name']}({code}) 为今日({today_str})新买入仓位，需次一交易日方可卖出（如需测试演练可关闭 T+1 限制开关）",
                }

            q = self.provider.get_realtime_quote(code)
            exec_price = round(float(custom_price or q.get("price") or pos["current_price"]), 2)
            total_sh = int(pos["shares"])
            if sell_ratio >= 0.99 or total_sh <= 100:
                sell_sh = total_sh
            else:
                sell_sh = max(100, (int(total_sh * sell_ratio) // 100) * 100)

            gross_amt = round(exec_price * sell_sh, 2)
            # Stamp duty (0.05%) + commission (0.025%)
            fee = round(max(5.0, gross_amt * 0.00075), 2)
            net_proceeds = round(gross_amt - fee, 2)

            entry_p = float(pos["entry_price"])
            cost_basis = round(entry_p * sell_sh, 2)
            realized_pnl = round(net_proceeds - cost_basis, 2)
            realized_pnl_pct = round(((exec_price / max(entry_p, 0.01)) - 1.0) * 100.0 - 0.08, 2)

            now_dt = datetime.datetime.now()
            order_id = f"ORD_{now_dt.strftime('%Y%m%d_%H%M%S')}_{code}_S"

            # In Mac Native Tonghuashun mode (mac_ths_native), when triggered by auto-patrol (not manual force close),
            # push a clear SELL reminder (Mac banner + voice + pushed_signals + webhook) without prematurely deleting the real holding!
            if cfg.get("broker_channel") == "mac_ths_native" and not bypass_t1:
                sell_tag = "T2" if "T2" in reason else ("T1" if "T1" in reason else ("SL" if ("止损" in reason or "保本" in reason) else "SELL"))
                sell_dedup_key = f"{code}_{sell_tag}"
                notified_sells = acc.get("notified_sell_keys_today")
                if not isinstance(notified_sells, list) or acc.get("notified_sell_date") != today_str:
                    notified_sells = []
                    acc["notified_sell_date"] = today_str
                if sell_dedup_key in notified_sells:
                    return {"ok": False, "error": f"{pos['name']}({code}) 今日已推送过 {sell_tag} 卖出提醒"}

                broker_res = self._forward_to_broker_bridge({
                    "order_id": order_id,
                    "action": "SELL",
                    "code": code,
                    "name": pos["name"],
                    "price": exec_price,
                    "shares": sell_sh,
                })
                notified_sells.append(sell_dedup_key)
                acc["notified_sell_keys_today"] = notified_sells
                pnl_sign = "+" if realized_pnl >= 0 else ""
                rec_hist = self.state.setdefault("agent_rec_history", [])
                rec_hist.insert(0, {
                    "order_id": order_id,
                    "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "direction": "SELL",
                    "code": code,
                    "name": pos["name"],
                    "price": exec_price,
                    "shares": sell_sh,
                    "reason": f"{reason} (预估盈亏 {pnl_sign}{realized_pnl:.2f}元 / {pnl_sign}{realized_pnl_pct:.2f}%)",
                })
                self.state["agent_rec_history"] = rec_hist[:150]
                self._append_pushed_signal(
                    sig_type="SELL",
                    title=f"📤 卖出提醒：{pos['name']}({code})",
                    detail=f"建议卖出价 {exec_price:.2f} 元 × {sell_sh} 股 | 预估盈亏: {pnl_sign}{realized_pnl:.2f} 元 ({pnl_sign}{realized_pnl_pct:.2f}%) | 原因: {reason}",
                    level="success" if realized_pnl >= 0 else "danger",
                )
                self._push_alert(
                    f"📤 卖出提醒：{pos['name']}({code})",
                    f"建议卖出价 {exec_price:.2f} 元 × {sell_sh} 股 | 预估盈亏: {pnl_sign}{realized_pnl:.2f} 元 ({pnl_sign}{realized_pnl_pct:.2f}%) | 原因: {reason} | {broker_res['msg']}",
                    "success" if realized_pnl >= 0 else "danger",
                )
                self._save_state()
                return {
                    "ok": True,
                    "notified_only": True,
                    "order": {
                        "order_id": order_id,
                        "code": code,
                        "name": pos["name"],
                        "price": exec_price,
                        "shares": sell_sh,
                        "reason": reason,
                    },
                    "status": self.get_status(),
                }

            broker_res = self._forward_to_broker_bridge({
                "order_id": order_id,
                "action": "SELL",
                "code": code,
                "name": pos["name"],
                "price": exec_price,
                "shares": sell_sh,
            })

            acc["cash"] = round(float(acc["cash"]) + net_proceeds, 2)
            if realized_pnl >= 0:
                acc["win_count"] = int(acc.get("win_count", 0)) + 1
            else:
                acc["loss_count"] = int(acc.get("loss_count", 0)) + 1

            rem_sh = total_sh - sell_sh
            if rem_sh <= 0:
                self.state["positions"].pop(pos_idx)
            else:
                pos["shares"] = rem_sh
                pos["available_shares"] = rem_sh
                pos["current_price"] = exec_price
                pos["t1_triggered"] = True
                # Raise stop loss to breakeven cost line after T1 50% partial take-profit!
                pos["stop_loss_price"] = round(entry_p * 1.002, 2)
                pos["status_tag"] = "🎯 已T1减半·底仓推保本奔跑"

            hist_entry = {
                "order_id": order_id,
                "time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "direction": "SELL",
                "code": code,
                "name": pos["name"],
                "price": exec_price,
                "shares": sell_sh,
                "amount": gross_amt,
                "fee": fee,
                "realized_pnl": realized_pnl,
                "realized_pnl_pct": realized_pnl_pct,
                "reason": reason,
                "broker_result": broker_res["msg"],
            }
            self.state["order_history"].insert(0, hist_entry)
            self.state["order_history"] = self.state["order_history"][:100]

            pnl_sign = "+" if realized_pnl >= 0 else ""
            self._push_alert(
                f"📤 自动卖出成交：{pos['name']}({code})",
                f"卖出 {exec_price:.2f} 元 × {sell_sh} 股 | 实现盈亏: {pnl_sign}{realized_pnl:.2f} 元 ({pnl_sign}{realized_pnl_pct:.2f}%) | 原因: {reason}",
                "success" if realized_pnl >= 0 else "danger",
            )
            self._recalc_account()
            self._save_state()
            return {"ok": True, "order": hist_entry, "status": self.get_status()}

    def confirm_pending_order(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            po_idx = next((i for i, o in enumerate(self.state["pending_orders"]) if o["order_id"] == order_id), None)
            if po_idx is None:
                return {"ok": False, "error": "未找到该待确认委托单"}
            po = self.state["pending_orders"].pop(po_idx)
            self._save_state()
            if po["direction"] == "BUY":
                return self.execute_buy_stock(
                    code=po["code"],
                    custom_price=po["price"],
                    custom_shares=po["shares"],
                    reason=f"✅ 人工确认执行：{po['reason']}",
                    force_now=True,
                )
            else:
                return self.execute_sell_stock(
                    code=po["code"],
                    sell_ratio=1.0,
                    custom_price=po["price"],
                    reason=f"✅ 人工确认执行：{po['reason']}",
                    bypass_t1=True,
                )

    def cancel_pending_order(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            self.state["pending_orders"] = [
                o for o in self.state["pending_orders"] if o["order_id"] != order_id
            ]
            self._save_state()
            return {"ok": True, "status": self.get_status()}

    def _check_entry_window(self, mode: str) -> tuple:
        """
        Check whether current local time falls inside A-share trading hours and the selected buy window:
          - Weekends & non-trading hours: ALWAYS False (prevents weekend/after-hours false buy alerts!)
          - golden_dual : 10:00~10:35 OR 14:00~14:57
          - tail_only   : 14:00~14:57
          - morning_only: 10:00~10:35
          - anytime     : All A-share trading hours (Mon-Fri 09:25~11:30 & 13:00~14:57)
        """
        now = datetime.datetime.now()
        hm = now.hour * 100 + now.minute
        is_trading_time = (now.weekday() < 5) and ((925 <= hm <= 1130) or (1300 <= hm <= 1457))
        if not is_trading_time:
            return False, "⏸️ 非A股交易时段(周末/休市)，暂停新开仓推送"
        if mode in ("anytime", "all_day"):
            return True, "⚡ 龙回头全时段允许开仓 (引擎B维持09:25~09:50早盘专窗)"
        in_morning = 1000 <= hm <= 1035
        in_tail = 1400 <= hm <= 1457
        if mode == "tail_only":
            return in_tail, "🌙 仅午盘确定性窗口(14:00~14:57)开仓，当前仅盯盘管理存量持仓"
        if mode == "morning_only":
            return in_morning, "☀️ 仅上午承接确认窗口(10:00~10:35)开仓，当前仅盯盘管理存量持仓"
        # default: golden_dual
        return (in_morning or in_tail), "🛡️ 黄金双窗保护生效(仅10:00~10:35及14:00~14:57新开仓，14:00自动二次扫池抓午后起跳龙)"

    def patrol_once(self, auto_buy_top: bool = True) -> Dict[str, Any]:
        """
        Run one full intraday patrol cycle serialized by PatrolRunner (non-blocking mutex + 10s throttle).
        """
        if not hasattr(self, "_patrol_runner"):
            self._patrol_runner = PatrolRunner(min_interval_sec=10.0)
        return self._patrol_runner.run_serialized(
            patrol_fn=lambda: self._patrol_once_inner(auto_buy_top=auto_buy_top),
            fallback_status_fn=self.get_status,
        )

    def _patrol_once_inner(self, auto_buy_top: bool = True) -> Dict[str, Any]:
        # 0. Auto-sync live holdings from running Mac Tonghuashun UI OUTSIDE self._lock (cached 20s, never blocks status!)
        try:
            now_ts = time.time()
            if self._live_ui_cache_val is None or (now_ts - self._live_ui_cache_ts) > 20.0:
                self._live_ui_cache_val = self._read_live_mac_ths_ui()
                self._live_ui_cache_ts = now_ts
            live_ui = self._live_ui_cache_val
            if live_ui and live_ui.get("holdings"):
                ui_sig = sorted((h["code"], int(h["shares"])) for h in live_ui["holdings"])
                with self._lock:
                    cur_sig = sorted((p["code"], int(p["shares"])) for p in self.state.get("positions", []))
                if ui_sig != cur_sig:
                    self.sync_from_mac_tonghuashun(live_ui_override=live_ui)
        except Exception:
            pass

        # Pre-evaluate current positions in parallel OUTSIDE self._lock
        with self._lock:
            pos_codes = [p["code"] for p in self.state.get("positions", [])]
        pos_eval_map: Dict[str, Dict[str, Any]] = {}
        if pos_codes:
            def _eval_pos(c_code: str):
                try:
                    return c_code, self.recommender.evaluate_stock(c_code, include_chart=False, fast_news=True)
                except Exception:
                    return c_code, None
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(pos_codes))) as ex:
                for c_code, ev_res in ex.map(_eval_pos, pos_codes):
                    if ev_res:
                        pos_eval_map[c_code] = ev_res

        with self._lock:
            cfg = self.state["config"]
            acc = self.state["account"]
            today_str = datetime.date.today().isoformat()
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if acc.get("today_date") != today_str:
                acc["today_date"] = today_str
                acc["today_buy_count"] = 0

            actions_taken: List[str] = []

            # 1. Patrol existing positions
            now_patrol_dt = datetime.datetime.now()
            patrol_hm = now_patrol_dt.hour * 100 + now_patrol_dt.minute
            in_continuous_session = (
                now_patrol_dt.weekday() < 5
                and ((930 <= patrol_hm <= 1130) or (1300 <= patrol_hm <= 1500))
            )
            in_open_washout_guard = (930 <= patrol_hm < 945)

            for pos in list(self.state["positions"]):
                code = pos["code"]
                ev = pos_eval_map.get(code)
                if not ev:
                    continue
                q = ev["quote"]
                tp = ev["trade_plan"]

                cur_p = float(q["price"])
                chg_pct = float(q.get("change_pct") or 0.0)
                high_p = float(q.get("high") or cur_p)
                pos["current_price"] = cur_p
                pos["intraday_vwap"] = ev.get("intraday_vwap", cur_p)
                pos["day_change_pct"] = chg_pct
                pos["dynamic_exit_price"] = max(
                    float(pos.get("dynamic_exit_price") or 0.0),
                    float(tp.get("dynamic_exit_price") or 0.0),
                )

                # 🛡️ 严禁集合竞价(09:15-09:29)及休市时段触发任何卖出/止损信号，彻底杜绝假跌停虚拟撮合价误报！
                if not in_continuous_session:
                    pos["sl_breach_count"] = 0
                    pos["status_tag"] = "⏸ 非连续竞价时段(集合竞价/休市防误报·09:30后自动盯盘)"
                    continue

                can_sell = (pos.get("entry_date") != today_str) or (not cfg.get("enforce_t1_rule", True))
                if not can_sell:
                    pos["status_tag"] = "🔒 今日新仓(T+1锁定期·次日盯盘止盈)"
                    continue

                is_chinext = code.startswith("300") or code.startswith("301")
                is_sealed_lu = (
                    (chg_pct >= 19.5 and cur_p >= high_p * 0.995)
                    if is_chinext
                    else (chg_pct >= 9.8 and cur_p >= high_p * 0.995)
                )

                # Rule A: Sealed Limit-Up -> Lock position & raise dynamic floor ("涨停不卖·顺势锁仓")
                if is_sealed_lu:
                    pos["consec_ride_days"] = int(pos.get("consec_ride_days") or 0) + 1
                    pos["dynamic_exit_price"] = round(max(float(pos["dynamic_exit_price"]), cur_p * 0.96), 2)
                    pos["status_tag"] = f"🔥 涨停封板·顺势锁仓中(防守线 {pos['dynamic_exit_price']}元)"
                    continue

                # 🛡️ 早盘 09:30-09:45 全面保护窗：常规止盈(T1/T2/冲高回落)与止损全部暂缓，
                # 彻底杜绝一开盘(09:31-09:33)剧烈换手就把强势连板股或洗盘股提醒卖飞！
                # （仅盘中极端暴跌接近跌停 主板<=-8.5% / 创业板<=-16.5% 才紧急预警）
                is_crash_emergency = chg_pct <= (-16.5 if is_chinext else -8.5)
                if in_open_washout_guard and not is_crash_emergency:
                    pos["sl_breach_count"] = 0
                    pos["status_tag"] = "🛡️ 早盘09:30-09:45保护窗(暂缓常规止盈/止损提醒·09:45后自动盯盘)"
                    continue

                # Rule B: If previously rode limit-up board(s) and today breaks board below dynamic_exit_price
                if int(pos.get("consec_ride_days") or 0) >= 1 and cur_p <= float(pos["dynamic_exit_price"]):
                    res = self.execute_sell_stock(
                        code=code,
                        sell_ratio=1.0,
                        custom_price=cur_p,
                        reason=f"🔥 连板锁仓后断板分歧/跌破动态防守点({pos['dynamic_exit_price']}元)止盈清仓",
                    )
                    if res.get("ok"):
                        actions_taken.append(f"清仓 {pos['name']}({code})")
                    continue

                # Rule C: Hit T2 Full Target Price
                if cur_p >= float(pos["t2_price"]):
                    res = self.execute_sell_stock(
                        code=code,
                        sell_ratio=1.0,
                        custom_price=cur_p,
                        reason=f"🎯 触及第二止盈目标 T2({pos['t2_price']}元)·全额止盈清仓",
                    )
                    if res.get("ok"):
                        actions_taken.append(f"T2清仓 {pos['name']}({code})")
                    continue

                # Rule D: Hit T1 First Take-Profit (sell 50% & move stop to breakeven)
                # 正在强攻冲板(主板>=+7.5%/创业板>=+14.5%且紧贴日内最高)时不打断封板，且与 D2 共享当日减半仓去重锁
                already_half_alerted = (pos.get("half_sell_alerted_date") == today_str)
                is_attacking_board = (
                    chg_pct >= (14.5 if is_chinext else 7.5)
                    and cur_p >= high_p * 0.988
                )
                if not pos.get("t1_triggered") and not already_half_alerted and not is_attacking_board and cur_p >= float(pos["t1_price"]):
                    res = self.execute_sell_stock(
                        code=code,
                        sell_ratio=0.5,
                        custom_price=cur_p,
                        reason=f"🎯 触及第一止盈点 T1({pos['t1_price']}元)·减半仓落袋并推保本",
                    )
                    if res.get("ok"):
                        pos["half_sell_alerted_date"] = today_str
                        actions_taken.append(f"T1减半仓 {pos['name']}({code})")
                    continue

                # Rule D2: Intraday Surge-and-Pullback Dynamic Profit Lock (冲高>=3.5%不封板且回撤>=1.5%或破VWAP，动态锁利防过山车)
                entry_p_val = max(float(pos["entry_price"]), 0.01)
                peak_intraday_gain = ((high_p / entry_p_val) - 1.0) * 100.0
                drawdown_from_high = ((high_p - cur_p) / max(high_p, 0.01)) * 100.0
                cur_gain_pct = ((cur_p / entry_p_val) - 1.0) * 100.0
                vwap_val = float(pos.get("intraday_vwap") or cur_p)
                if (
                    not pos.get("t1_triggered")
                    and not already_half_alerted
                    and peak_intraday_gain >= 3.5
                    and cur_gain_pct >= 1.5
                    and (drawdown_from_high >= 1.5 or cur_p < vwap_val * 0.996)
                ):
                    res = self.execute_sell_stock(
                        code=code,
                        sell_ratio=0.5,
                        custom_price=cur_p,
                        reason=f"📤 冲高+{peak_intraday_gain:.1f}%未封板回落·动态锁利减半仓并推保本",
                    )
                    if res.get("ok"):
                        pos["half_sell_alerted_date"] = today_str
                        actions_taken.append(f"冲高锁利减半 {pos['name']}({code})")
                    continue

                # Rule E: Hit Hard Stop-Loss (or Breakeven Stop after T1)
                # 🛡️ 早盘 09:30-09:45 防恐慌洗盘保护 + 连续 2 次有效破位确认（极端接近跌停 <=-8.5% 例外立即预警）
                if cur_p <= float(pos["stop_loss_price"]):
                    is_crash_emergency = chg_pct <= (-16.5 if is_chinext else -8.5)
                    if in_open_washout_guard and not is_crash_emergency:
                        pos["sl_breach_count"] = 0
                        pos["status_tag"] = (
                            f"🛡️ 早盘09:30-09:45防洗盘保护中(现价{cur_p}≤止损{pos['stop_loss_price']}·09:45后有效破位再止损)"
                        )
                        continue
                    breach_cnt = int(pos.get("sl_breach_count") or 0) + 1
                    pos["sl_breach_count"] = breach_cnt
                    if not is_crash_emergency and breach_cnt < 2:
                        pos["status_tag"] = (
                            f"⚠️ 初次触及止损线({pos['stop_loss_price']}元)·防瞬间毛刺二次确认中(1/2)"
                        )
                        continue
                    tag_reason = (
                        f"🛡️ T1减半后回落触及保本线({pos['stop_loss_price']}元)·底仓保本离场"
                        if pos.get("t1_triggered")
                        else f"🚨 09:45后连续确认有效跌破止损线({pos['stop_loss_price']}元)·纪律止损离场"
                    )
                    res = self.execute_sell_stock(
                        code=code,
                        sell_ratio=1.0,
                        custom_price=cur_p,
                        reason=tag_reason,
                    )
                    if res.get("ok"):
                        actions_taken.append(f"止损/保本平仓 {pos['name']}({code})")
                    continue
                else:
                    pos["sl_breach_count"] = 0

            # 2. Scan for new calm-window buy opportunities (in mac_ths_native alert mode, ignore remaining cash & max_positions so buy recommendations still fire)
            buy_skip_note = ""
            is_alert_only = (cfg.get("broker_channel") == "mac_ths_native")
            if (
                auto_buy_top
                and (is_alert_only or len(self.state["positions"]) < int(cfg.get("max_positions", 3)))
                and int(acc.get("today_buy_count", 0)) < int(cfg.get("daily_max_buys", 3))
            ):
                entry_mode = str(cfg.get("entry_window_mode") or "golden_dual").strip()
                is_anytime_mode = entry_mode in ("anytime", "all_day")
                in_win, win_note = self._check_entry_window(entry_mode)
                cfg_strategy_pre = str(cfg.get("strategy") or "limit_up")
                # ⚡ B2 昨涨停弱转强严格维持 09:25 ~ 09:50 早盘专窗（不随全时段放开，守住高胜率开盘买点）
                hhmm_now = now_patrol_dt.strftime("%H:%M")
                is_b2_auction_window = (
                    cfg_strategy_pre in ("dual_dragon", "chase_limit")
                    and now_patrol_dt.weekday() < 5
                    and ("09:25" <= hhmm_now <= "09:50")
                )
                if not in_win and not is_b2_auction_window:
                    buy_skip_note = win_note
                else:
                    cfg_strategy = str(cfg.get("strategy") or "limit_up")
                    is_dual_engine = (cfg_strategy == "dual_dragon")
                    # 🔥⚡ 双引擎并行：09:25-09:50 跑 B2 昨涨停弱转强(1只)；黄金窗(10:00-10:35 / 14:00-14:57)跑龙回头(1只)！
                    if is_dual_engine:
                        if is_b2_auction_window and not in_win:
                            sub_engines = [("chase_limit", 1)]
                        elif in_win and not is_b2_auction_window:
                            sub_engines = [("limit_up", 1)]
                        else:
                            sub_engines = [("limit_up", 1), ("chase_limit", 1)]
                    else:
                        sub_engines = [(cfg_strategy, None)]
                    skip_notes_sub: List[str] = []
                    session_tag = "PM" if now_patrol_dt.hour >= 14 else "AM"
                    sess_map = acc.setdefault("notified_buy_codes_by_session", {})
                    for k_old in list(sess_map.keys()):
                        if not str(k_old).startswith(today_str):
                            sess_map.pop(k_old, None)

                    for sub_strat, forced_cap in sub_engines:
                        if (not is_alert_only) and len(self.state["positions"]) >= int(cfg.get("max_positions", 3)):
                            break
                        if int(acc.get("today_buy_count", 0)) >= int(cfg.get("daily_max_buys", 3)):
                            break

                        rec_data = self.recommender.screen_recommendations(
                            strategy=sub_strat, top_n=6, force_unlock=False
                        )
                        thermo = rec_data.get("sentiment_thermometer") or {}
                        regime_mult = float(rec_data.get("regime_mult", thermo.get("regime_mult", 1.0)))
                        thermo_score = float(rec_data.get("sentiment_score_0_100", thermo.get("score_0_100", 60.0)))
                        sub_label = "龙回头" if sub_strat == "limit_up" else ("扫板接力" if sub_strat == "chase_limit" else sub_strat)

                        if rec_data.get("sentiment_freeze") or regime_mult <= 0.0:
                            skip_notes_sub.append(
                                rec_data.get("sentiment_freeze_msg")
                                or f"🛡️ [{sub_label}] 情绪温度 {thermo_score:.1f}/100 触发冰点空仓熔断，暂停新开仓"
                            )
                            continue

                        session_key = f"{today_str}_{session_tag}_{sub_strat}" if is_dual_engine else f"{today_str}_{session_tag}"
                        sess_notified = sess_map.setdefault(session_key, [])
                        if not is_dual_engine and session_tag == "AM" and not sess_notified and acc.get("notified_date") == today_str:
                            prev_today_notified = list(acc.get("notified_buy_codes_today") or [])
                            if prev_today_notified:
                                sess_notified.extend(prev_today_notified)

                        sh_below_ma5 = bool(rec_data.get("sh_below_ma5", False))
                        is_ebb_defense = (sub_strat == "limit_up") and (sh_below_ma5 or regime_mult <= 0.5)
                        max_push_per_session = forced_cap if forced_cap is not None else (1 if is_ebb_defense else 2)

                        if is_ebb_defense and session_tag == "AM" and not is_anytime_mode:
                            skip_notes_sub.append(
                                f"🟡【{sub_label}·情绪分级防守({thermo_score:.1f}/100 · ×{regime_mult:.1f})】上证({rec_data.get('sh_price')}) vs 5日线({rec_data.get('sh_ma5')})，上午暂停低吸，保留14:00精选"
                            )
                            continue
                        if len(sess_notified) >= max_push_per_session:
                            skip_notes_sub.append(
                                f"✅ [{sub_label}] 本时段({session_tag}窗)已推满 {len(sess_notified)}/{max_push_per_session} 只"
                            )
                            continue

                        # Top 6 内部择优推送：先剔除 LLM 公告排雷一票否决(risk_veto=True)标的！
                        raw_recs = [x for x in rec_data.get("recommendations", []) if not x.get("risk_veto")]
                        if sub_strat == "limit_up":
                            # 🏆 A3 三池验证过滤：严格锁定低位首波龙 (ret_20d<=28%) + 温和缩量 (prev_vr<=0.95)，优先严缩量(<0.85)
                            cand_pool = [
                                x for x in raw_recs[:6]
                                if float(x.get("ret_20d_pct") or 0.0) <= 28.0
                                and (x.get("is_shrink_wash", False) or float(x.get("prev_vol_ratio_5d") or 9.9) <= 0.95)
                            ]
                            scan_recs = sorted(
                                cand_pool,
                                key=lambda x: (1 if x.get("is_shrink_wash", False) else 0, -int(x.get("rank", 9))),
                                reverse=True,
                            )
                        elif sub_strat == "chase_limit":
                            # ⚡ B2 昨涨停弱转强开盘低吸：优先已满足 is_b2_w2s_ready 的昨日涨停健康高开股
                            scan_recs = sorted(
                                raw_recs[:6],
                                key=lambda x: (
                                    1 if x.get("is_b2_w2s_ready") else 0,
                                    -int(x.get("rank", 9)),
                                ),
                                reverse=True,
                            )
                        else:
                            scan_recs = raw_recs[:2]

                        for r in scan_recs:
                            if len(sess_notified) >= max_push_per_session:
                                break
                            if (not is_alert_only) and len(self.state["positions"]) >= int(cfg.get("max_positions", 3)):
                                break
                            if int(acc.get("today_buy_count", 0)) >= int(cfg.get("daily_max_buys", 3)):
                                break
                            if r.get("risk_veto"):
                                continue
                            c_code = r["code"]
                            if any(p["code"] == c_code for p in self.state["positions"]):
                                continue
                            if any(po["code"] == c_code and po["status"] == "PENDING" for po in self.state["pending_orders"]):
                                continue
                            notified_today = (
                                acc.get("notified_buy_codes_today", [])
                                if acc.get("notified_date") == today_str
                                else []
                            )
                            if c_code in notified_today:
                                continue

                            # Check that stock is in target buy window (chase_limit: halfway board-attack +7.0%~+9.35% / +13.5%~+18.2%; others: +0.5%~+6.2%/+9.2%)
                            is_cn = c_code.startswith("300") or c_code.startswith("301")
                            r_chg = float(r.get("change_pct") or 0.0)
                            r_price = float(r.get("price") or 0.0)
                            r_vwap = float(r.get("intraday_vwap") or r_price)
                            if sub_strat == "chase_limit":
                                # ⚡ B2 强高开+非天量+防高开低走：仅限 09:25-09:50，昨日涨停(昨量比<=2.2) + 开盘+1.5%~+3.5%(创业板+6.5%) + 现价>=开盘价 + 站稳均线
                                max_b2_open = 6.5 if is_cn else 3.5
                                max_b2_chg = 12.0 if is_cn else 6.5
                                r_og = float(r.get("open_gap_pct") or 0.0)
                                r_open = float(r.get("open") or r_price)
                                r_pvr = float(r.get("prev_vol_ratio_5d") or 1.0)
                                buy_cond = (
                                    is_b2_auction_window
                                    and bool(r.get("is_b2_w2s_ready", False))
                                    and (r_pvr <= 2.20)
                                    and (1.5 <= r_og <= max_b2_open)
                                    and (r_open * 0.999 <= r_price <= r_open * 1.018)
                                    and (0.0 <= r_chg <= max_b2_chg)
                                    and (r_price >= r_vwap * 0.995)
                                )
                            else:
                                max_chg = 9.2 if is_cn else 6.2
                                # 🏆 A3 三池250日验证硬锁：低位首波龙(ret_20d<=28%) + 真涨停基因 + 温和缩量(prev_vr<=0.95) + RND#1(剔除放量收阴 + 开盘[-0.5%,+3.0%])
                                gene_ok = bool(r.get("has_limit_up_gene", False)) if sub_strat == "limit_up" else True
                                low_wave_ok = (float(r.get("ret_20d_pct") or 0.0) <= 28.0) if sub_strat == "limit_up" else True
                                shrink_a3_ok = (
                                    bool(r.get("is_shrink_wash", False)) or float(r.get("prev_vol_ratio_5d") or 1.0) <= 0.95
                                ) if sub_strat == "limit_up" else True
                                rnd1_ok = (
                                    (not r.get("is_prev_vol_bear", False))
                                    and bool(r.get("open_gap_ok", True))
                                ) if sub_strat == "limit_up" else True
                                buy_cond = (
                                    (0.5 <= r_chg <= max_chg)
                                    and (r_price >= r_vwap * 0.996)
                                    and gene_ok
                                    and low_wave_ok
                                    and shrink_a3_ok
                                    and rnd1_ok
                                    and (r.get("intraday_tradable_rank", 1) >= 3)
                                )

                            if buy_cond:
                                is_friday_guard = (now_patrol_dt.weekday() == 4)
                                eff_pos_scale = round(regime_mult * 0.5, 2) if is_friday_guard else regime_mult
                                fri_tag = "·周五半仓防护" if is_friday_guard else ""
                                prefix_tag = (
                                    "⚡【昨涨停弱转强·B2双引擎】"
                                    if (is_dual_engine and sub_strat == "chase_limit")
                                    else (
                                        "🎯【低位缩量首波龙·双引擎】"
                                        if (is_dual_engine and sub_strat == "limit_up")
                                        else ("⚡【昨涨停弱转强·B2】" if sub_strat == "chase_limit" else "🤖 自动巡检命中")
                                    )
                                )
                                buy_res = self.execute_buy_stock(
                                    code=c_code,
                                    custom_price=r_price,
                                    reason=(
                                        f"{prefix_tag} Top#{r['rank']} 竞价健康高开({r.get('open_gap_pct', 0):+.2f}%)从容低吸 [情绪{thermo_score:.0f}分·仓位×{eff_pos_scale:.2f}{fri_tag}] ({r.get('top_pa_signal') or ''})"
                                        if sub_strat == "chase_limit"
                                        else f"{prefix_tag} Top#{r['rank']} 低位缩量首波龙买点(20日{r.get('ret_20d_pct', 0):+.1f}%·量比{r.get('prev_vol_ratio_5d', 1.0):.2f}) [情绪{thermo_score:.0f}分·仓位×{eff_pos_scale:.2f}{fri_tag}] ({r.get('limit_up_tag') or r.get('pa_setup', '')[:24]})"
                                    ),
                                    force_now=False,
                                    position_scale=eff_pos_scale,
                                )
                                if buy_res.get("ok"):
                                    if c_code not in sess_notified:
                                        sess_notified.append(c_code)
                                    act_verb = (
                                        "买点弹窗提醒(未计仓)"
                                        if buy_res.get("notified_only")
                                        else ("生成待确认买单" if buy_res.get("queued") else "自动建仓买入")
                                    )
                                    actions_taken.append(f"{act_verb} [{sub_label}] {r['name']}({c_code}) @{r_price}元")
                                    break  # Open at most 1 new position per sub-engine per patrol cycle

                    if skip_notes_sub and not actions_taken:
                        buy_skip_note = " ｜ ".join(skip_notes_sub)

            self._check_bridge_health()
            self._recalc_account()
            acc["last_patrol_at"] = now_str
            if actions_taken:
                acc["last_patrol_summary"] = f"⚡ [{now_str}] 巡检执行动作：{'；'.join(actions_taken)}"
            elif buy_skip_note:
                acc["last_patrol_summary"] = f"🛡️ [{now_str}] {buy_skip_note}（当前持仓 {len(self.state['positions'])}/{cfg['max_positions']} 只正常盯盘）"
            else:
                acc["last_patrol_summary"] = (
                    f"✅ [{now_str}] 盘中自动巡检完成：当前持仓 {len(self.state['positions'])}/{cfg['max_positions']} 只，"
                    f"所有持仓均在安全防守线之上运行。"
                )
            self._save_state()
            return self.get_status()
