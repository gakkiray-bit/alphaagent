"""
Portfolio Ledger & Atomic Persistence Module (账本与绩效模块).
Handles atomic JSON writes, anchor-capital MTM recalculation, and live closed-trade win/loss accounting.
"""

import datetime
import json
import os
import threading
from typing import Any, Dict, List


def atomic_write_json(file_path: str, payload: Any) -> None:
    """Write JSON atomically via temp file + fsync + os.replace()."""
    tmp_path = f"{file_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, file_path)


def get_anchor_capital(state: Dict[str, Any]) -> float:
    cfg_cap = float((state.get("config") or {}).get("anchor_initial_capital") or 0.0)
    acc_cap = float((state.get("account") or {}).get("initial_capital") or 0.0)
    return max(acc_cap if acc_cap > 0 else (cfg_cap if cfg_cap > 0 else 100000.0), 1.0)


def sync_win_loss_from_journal(state: Dict[str, Any], base_dir: str) -> None:
    """Compute historical win_count / loss_count strictly from config.win_loss_start_date onward."""
    try:
        start_d = str((state.get("config") or {}).get("win_loss_start_date") or "2026-01-01")
        journal_path = os.path.join(base_dir, "live_trade_journal.json")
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
        state["account"]["win_count"] = wins
        state["account"]["loss_count"] = losses
    except Exception:
        pass


def recalc_account_mtm(state: Dict[str, Any], base_dir: str) -> None:
    """Recalculate open positions MTM, total equity, and cumulative net PnL vs anchor capital."""
    acc = state["account"]
    today_str = datetime.date.today().isoformat()
    mkt_val = 0.0
    enforce_t1 = bool((state.get("config") or {}).get("enforce_t1_rule", True))
    for pos in state.get("positions", []):
        cur_p = float(pos["current_price"])
        sh = int(pos["shares"])
        mv = round(cur_p * sh, 2)
        cost_val = round(float(pos["entry_price"]) * sh, 2)
        pnl = round(mv - cost_val, 2)
        pnl_pct = round(((cur_p / max(float(pos["entry_price"]), 0.01)) - 1.0) * 100.0, 2)
        pos["market_value"] = mv
        pos["unrealized_pnl"] = pnl
        pos["unrealized_pnl_pct"] = pnl_pct
        pos["available_shares"] = (sh if pos.get("entry_date") != today_str else 0) if enforce_t1 else sh
        mkt_val += mv

    acc["market_value"] = round(mkt_val, 2)
    acc["total_assets"] = round(float(acc.get("cash") or 0.0) + mkt_val, 2)
    init_cap = get_anchor_capital(state)
    acc["total_pnl"] = round(acc["total_assets"] - init_cap, 2)
    acc["total_pnl_pct"] = round(((acc["total_assets"] / init_cap) - 1.0) * 100.0, 2)
    sync_win_loss_from_journal(state, base_dir)
