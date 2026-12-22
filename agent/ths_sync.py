"""
Mac Tonghuashun Synchronization Module (同花顺原生直读与交割同步模块).
Encapsulates:
  - Native Swift AXUIElement binary (`ths_ax_reader`) invocation
  - TCC-safe XcsFold ledger directory listing
  - Deduplicated live closed-trade journal persistence
"""

import datetime
import json
import os
import subprocess
from typing import Any, Dict, List, Optional

from .portfolio import atomic_write_json


def safe_list_xcs_files(xcs_dir: str) -> List[str]:
    """Safely list XcsLscjDataFile_* inside Mac Tonghuashun container (never crashes on macOS TCC)."""
    try:
        if not os.path.isdir(xcs_dir):
            return []
        return sorted(
            [
                os.path.join(xcs_dir, fn)
                for fn in os.listdir(xcs_dir)
                if fn.startswith("XcsLscjDataFile_")
            ],
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        )
    except Exception:
        return []


def read_swift_ax_reader(base_dir: str, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    """Invoke compiled native Swift `ths_ax_reader` binary (~0.8s read)."""
    ax_bin = os.path.join(base_dir, "ths_ax_reader")
    if not (os.path.exists(ax_bin) and os.access(ax_bin, os.X_OK)):
        return None
    try:
        out_bin = subprocess.check_output(
            [ax_bin],
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        ).decode("utf-8", errors="ignore").strip()
        if out_bin and out_bin.startswith("{"):
            parsed = json.loads(out_bin)
            if parsed.get("ok") and (
                parsed.get("holdings") or parsed.get("account") or parsed.get("closed_today")
            ):
                return parsed
    except Exception:
        pass
    return None


def record_live_closed_trades_atomic(
    live_ui: Optional[Dict[str, Any]],
    current_positions: List[Dict[str, Any]],
    base_dir: str,
) -> List[Dict[str, Any]]:
    """Persist live closed trades from Tonghuashun UI with active-holding & carryover deduplication."""
    journal_path = os.path.join(base_dir, "live_trade_journal.json")
    journal: List[Dict[str, Any]] = []
    if os.path.exists(journal_path):
        try:
            with open(journal_path, "r", encoding="utf-8") as f:
                journal = json.load(f)
            if not isinstance(journal, list):
                journal = []
        except Exception:
            journal = []

    if live_ui and live_ui.get("closed_today"):
        today_str = datetime.date.today().isoformat()
        now_hm = datetime.datetime.now().strftime("%H:%M:%S")
        prev_pos_map = {p["code"]: p for p in current_positions}
        active_codes = {
            str(h.get("code") or "")
            for h in (live_ui.get("holdings") or [])
            if int(h.get("shares") or 0) > 0
        }
        by_key = {(item.get("code"), item.get("sell_date")): item for item in journal}
        prior_sigs = {
            (str(item.get("code") or ""), round(float(item.get("pnl_rmb") or 0.0), 2))
            for item in journal
            if str(item.get("sell_date") or "") < today_str
        }
        changed = False
        for ct in live_ui["closed_today"]:
            code = str(ct.get("code") or "")
            name = str(ct.get("name") or code)
            cur_p = float(ct.get("cur_p") or 0.0)
            pnl_rmb = round(float(ct.get("pnl") or ct.get("day_pnl") or 0.0), 2)
            if not code or abs(pnl_rmb) < 0.01 or code in active_codes or (code, pnl_rmb) in prior_sigs:
                continue
            prev_p = prev_pos_map.get(code)
            est_shares = int(prev_p.get("shares") or 0) if prev_p else 0
            est_buy_p = float(prev_p.get("entry_price") or cur_p) if prev_p else cur_p
            est_buy_d = str(prev_p.get("entry_date") or today_str) if prev_p else today_str
            notional = (est_buy_p * est_shares) if (est_shares > 0 and est_buy_p > 0) else 20000.0
            pnl_pct = round((pnl_rmb / max(notional, 100.0)) * 100.0, 2)
            exec_tag = (
                "✅ 优质波段止盈" if pnl_pct >= 3.5 else
                ("⚡ 偏早微利落袋 (<3.5%)" if pnl_pct > 0 else
                 ("🚨 止损偏晚/超纪律扛单 (<-4.5%)" if pnl_pct <= -4.5 else "🛡️ 纪律止损控制良好"))
            )
            by_key[(code, today_str)] = {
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
            changed = True

        if changed:
            journal = list(by_key.values())
            journal.sort(key=lambda x: (x.get("sell_date", ""), x.get("sell_time", "")), reverse=True)
            try:
                atomic_write_json(journal_path, journal[:200])
            except Exception:
                pass
    return journal
