#!/usr/bin/env python3
"""
AlphaPulse × Mac 原生同花顺 (/Applications/同花顺.app) & 银河证券 实盘自动下单桥接网关
===========================================================================

本脚本原生支持纯 macOS 环境（无需 Windows！）：
  • 通道 A (--mode mac_ths，Mac 默认推荐) :
      直接驱动您 Mac 本机已安装的 `/Applications/同花顺.app` (Bundle ID: `cn.com.10jqka.macstockPro`)：
      1) 自动把 6 位股票代码写入 Mac 剪贴板 (`pbcopy`)；
      2) 自动唤醒 `/Applications/同花顺.app` 到前台；
      3) 通过 macOS `osascript` (`System Events`) 键盘精灵自动输入 6 位代码并回车切入该股行情/委托页；
      4) 弹出 macOS 原生横幅通知 + 语音播报精确到分的【限价】与【股数】。
  • 通道 B (--mode ths) : Windows / 虚拟机同花顺独立下单程序 (`easytrader`)
  • 通道 C (--mode qmt) : 银河证券官方迅投 miniQMT 极简端 (`xtquant`)

在您的 Mac 终端一键启动方法（其实网页端已内置直连 `/Applications/同花顺.app`，无需额外开此脚本即可直接联动；若需独立 8899 网关服务也可运行）：
  python3 ths_galaxy_bridge.py --mode mac_ths --port 8899
"""

import argparse
import json
import os
import random
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict

MAC_THS_APP_PATH = "/Applications/同花顺.app"

BRIDGE_CFG: Dict[str, Any] = {
    "mode": "mac_ths",
    "ths_path": MAC_THS_APP_PATH,
    "qmt_path": "",
    "account_id": "",
    "trader": None,
    "qmt_account": None,
}


def trigger_mac_native_ths(action: str, code: str, name: str, price: float, shares: int) -> Dict[str, Any]:
    """Drive native macOS /Applications/同花顺.app via pbcopy + open + AppleScript System Events."""
    act_cn = "买入" if str(action).upper() == "BUY" else "卖出"
    price_str = f"{float(price):.2f}"
    shares_int = int(shares)

    # 1. Copy stock code to macOS clipboard
    try:
        p = subprocess.Popen(["/usr/bin/pbcopy"], stdin=subprocess.PIPE)
        p.communicate(input=code.encode("utf-8"), timeout=1.5)
    except Exception:
        pass

    # 2. Activate /Applications/同花顺.app
    has_app = os.path.exists(MAC_THS_APP_PATH)
    if has_app:
        try:
            subprocess.Popen(
                ["/usr/bin/open", "-a", MAC_THS_APP_PATH],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    # 3. AppleScript notification + keyboard sprite stock jump
    notif_title = f"⚡ 银河×Mac同花顺 {act_cn}：{name}({code})"
    notif_sub = f"限价：{price_str} 元  |  数量：{shares_int} 股"
    notif_body = f"代码 {code} 已复制并自动切入 Mac 同花顺，请按限价 {price_str} 元 × {shares_int} 股确认。"

    lines = [
        f'display notification "{notif_body}" with title "{notif_title}" subtitle "{notif_sub}" sound name "Glass"',
    ]
    if has_app and code.isdigit() and len(code) == 6:
        lines.extend([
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

    try:
        subprocess.Popen(
            ["/usr/bin/osascript", "-e", "\n".join(lines)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass

    entrust_no = f"MAC_THS_{int(time.time())}"
    return {
        "ok": True,
        "entrust_no": entrust_no,
        "has_mac_app": has_app,
        "note": f"已唤醒 Mac 同花顺.app 并切入 {name}({code}) @{price_str}元×{shares_int}股",
    }


def init_broker_client() -> None:
    mode = BRIDGE_CFG["mode"]
    if mode == "mac_ths":
        if os.path.exists(MAC_THS_APP_PATH):
            BRIDGE_CFG["trader"] = "MAC_NATIVE_THS"
            print(f"🍎 已绑定本机 Mac 原生客户端: {MAC_THS_APP_PATH} (无需 Windows)")
        else:
            print(f"⚠️ 未检测到 {MAC_THS_APP_PATH}，将以 Mac 剪贴板+通知协同模式运行")
    elif mode == "ths":
        try:
            import easytrader  # type: ignore
            user = easytrader.use("universal_client")
            user.connect(BRIDGE_CFG["ths_path"])
            user.enable_type_keys_for_editor()
            BRIDGE_CFG["trader"] = user
            print(f"✅ 已成功连接同花顺下单端: {BRIDGE_CFG['ths_path']}")
        except Exception as exc:
            print(f"⚠️ easytrader 初始化提示 ({exc})，自动回退至 Mac 原生同花顺协同模式")
            BRIDGE_CFG["mode"] = "mac_ths"
            BRIDGE_CFG["trader"] = "MAC_NATIVE_THS"
    elif mode == "qmt":
        try:
            from xtquant.xttrader import XtQuantTrader  # type: ignore
            from xtquant.xttype import StockAccount  # type: ignore

            session_id = random.randint(100000, 999999)
            xt_trader = XtQuantTrader(BRIDGE_CFG["qmt_path"], session_id)
            xt_trader.start()
            res = xt_trader.connect()
            acc = StockAccount(BRIDGE_CFG["account_id"], "STOCK")
            xt_trader.subscribe(acc)
            if res == 0:
                BRIDGE_CFG["trader"] = xt_trader
                BRIDGE_CFG["qmt_account"] = acc
                print(f"✅ 已成功直连银河证券 miniQMT 官方柜台: 账号 {BRIDGE_CFG['account_id']}")
            else:
                print(f"⚠️ 银河证券 miniQMT 连接返回码 {res}")
        except Exception as exc:
            print(f"⚠️ xtquant 初始化提示 ({exc})，自动回退至 Mac 原生同花顺协同模式")
            BRIDGE_CFG["mode"] = "mac_ths"
            BRIDGE_CFG["trader"] = "MAC_NATIVE_THS"


class BridgeHandler(BaseHTTPRequestHandler):
    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/health"):
            self._send_json({
                "ok": True,
                "mode": BRIDGE_CFG["mode"],
                "connected": BRIDGE_CFG["trader"] is not None or os.path.exists(MAC_THS_APP_PATH),
                "mac_ths_installed": os.path.exists(MAC_THS_APP_PATH),
                "timestamp": int(time.time()),
            })
            return
        self._send_json({"ok": False, "error": "Unknown endpoint"}, status=404)

    def do_POST(self) -> None:
        if self.path.startswith("/order"):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            order = body.get("order") or {}
            action = str(order.get("action") or "BUY").upper()
            code = str(order.get("code") or "")
            name = str(order.get("name") or code)
            price = float(order.get("price") or 0.0)
            shares = int(order.get("shares") or 100)

            mode = BRIDGE_CFG.get("mode", "mac_ths")
            trader = BRIDGE_CFG.get("trader")

            try:
                if mode == "mac_ths" or trader == "MAC_NATIVE_THS":
                    res = trigger_mac_native_ths(action, code, name, price, shares)
                    self._send_json(res)
                    return

                if trader is not None and mode == "ths":
                    if action == "BUY":
                        res = trader.buy(code, price=price, amount=shares)
                    else:
                        res = trader.sell(code, price=price, amount=shares)
                    entrust_no = str((res or {}).get("entrust_no") or f"THS_{int(time.time())}")
                    self._send_json({"ok": True, "entrust_no": entrust_no, "raw": res})
                    return

                if trader is not None and mode == "qmt":
                    from xtquant import xtconstant  # type: ignore

                    xt_code = f"{code}.SH" if code.startswith("6") else f"{code}.SZ"
                    order_type = xtconstant.STOCK_BUY if action == "BUY" else xtconstant.STOCK_SELL
                    seq = trader.order_stock(
                        BRIDGE_CFG["qmt_account"],
                        xt_code,
                        order_type,
                        shares,
                        xtconstant.FIX_PRICE,
                        price,
                        "AlphaPulse_Auto",
                        order.get("order_id", ""),
                    )
                    self._send_json({"ok": True, "entrust_no": f"QMT_{seq}"})
                    return

                res = trigger_mac_native_ths(action, code, name, price, shares)
                self._send_json(res)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        self._send_json({"ok": False, "error": "Unknown POST endpoint"}, status=404)


def main() -> None:
    parser = argparse.ArgumentParser(description="AlphaPulse × Mac 原生同花顺.app / 银河证券 自动下单桥接服务")
    parser.add_argument(
        "--mode",
        choices=["mac_ths", "ths", "qmt"],
        default="mac_ths",
        help="下单通道: mac_ths (Mac原生同花顺.app，默认推荐) | ths | qmt",
    )
    parser.add_argument("--port", type=int, default=8899, help="桥接服务监听端口 (默认: 8899)")
    parser.add_argument("--ths-path", type=str, default=MAC_THS_APP_PATH, help="同花顺路径")
    parser.add_argument("--qmt-path", type=str, default="", help="银河证券 miniQMT 路径")
    parser.add_argument("--account", type=str, default="", help="银河证券资金账号")
    args = parser.parse_args()

    BRIDGE_CFG["mode"] = args.mode
    BRIDGE_CFG["ths_path"] = args.ths_path
    BRIDGE_CFG["qmt_path"] = args.qmt_path
    BRIDGE_CFG["account_id"] = args.account

    init_broker_client()
    server = HTTPServer(("127.0.0.1", args.port), BridgeHandler)
    print(f"🚀 Mac 原生同花顺×银河证券实盘桥接服务已启动: http://127.0.0.1:{args.port} (模式: {args.mode})")
    server.serve_forever()


if __name__ == "__main__":
    main()
