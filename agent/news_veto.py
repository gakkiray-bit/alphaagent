"""
LLM Announcement Risk Veto (一票否决式公告排雷器).
Evaluates recent (7-day) real announcements & news for Stage-2 Top candidates
and returns structured JSON: {"risk_veto": bool, "reason": str}.

Checks for A-share short-term nuclear landmines:
  1. 大股东/实控人/高管减持计划
  2. 证监会立案调查 / 交易所监管函・问询函・关注函 / 行政处罚
  3. 大额限售股解禁将至
  4. 业绩预亏 / 业绩大幅下修 / 巨额商誉减值
  5. 退市风险警示 / 被实施ST / 停牌核查

Uses configured LLM (Gemini or OpenAI-compatible from config.json / env) when
available, with a fast deterministic regex/keyword fallback when no API key is
configured or on network timeout (never blocks or crashes radar screening).
"""

import datetime
import json
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"

# In-memory TTL cache: (code, today_str) -> (timestamp, result_dict)
_VETO_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_VETO_CACHE_TTL_SEC = 1800.0  # 30 minutes

# Positive / negation exemptions so we don't falsely veto benign announcements
_BENIGN_EXEMPT_PATTERNS = [
    r"承诺不减持",
    r"不减持公司股份",
    r"终止减持",
    r"提前终止减持",
    r"未减持",
    r"决定不减持",
    r"撤销退市风险警示",
    r"撤销其他风险警示",
    r"摘帽",
    r"扭亏为盈",
    r"业绩预增",
    r"大幅预增",
]

# Hard A-share red-flag rules: (category_label, regex_pattern)
_HARD_RED_FLAG_RULES: List[Tuple[str, str]] = [
    (
        "大股东/高管减持",
        r"(拟减持|减持计划|减持不超过|清仓式减持|违规减持|减持股份预披露|大股东减持|股东拟减持|高管拟减持)",
    ),
    (
        "立案调查/监管问询",
        r"(立案调查|立案告知书|证监会立案|涉嫌信息披露违法违规|行政处罚事先告知|收到.*(问询函|关注函|监管函|警示函)|责令改正)",
    ),
    (
        "大额限售股解禁",
        r"(大额解禁|巨额解禁|限售股解禁|限售股上市流通|首发限售股.*流通|解禁比例.*[1-9][0-9]?\s*%)",
    ),
    (
        "业绩预亏/下修/减值",
        r"(业绩预亏|预计亏损|净利润亏损|业绩预告修正.*亏|业绩下修|业绩快报下修|巨额亏损|大额商誉减值|计提大额减值)",
    ),
    (
        "退市/ST/停牌核查",
        r"(退市风险警示|实施退市|被实施ST|实施其他风险警示|重大违法强制退市|停牌核查|终止上市风险)",
    ),
]


def _load_llm_config() -> Dict[str, str]:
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
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if v is not None and str(v).strip() != "":
                        cfg[k] = str(v).strip()
        except Exception:
            pass
    return cfg


def _is_within_lookback(pub_str: str, lookback_days: int = 7) -> bool:
    """Return True if pub_str is within `lookback_days` of today (or unparseable -> conservative keep)."""
    s = str(pub_str or "").strip()
    if not s:
        return True
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if not m:
        return True
    try:
        d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        delta = (datetime.date.today() - d).days
        return delta <= lookback_days
    except Exception:
        return True


def _rule_based_veto(recent_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Deterministic regex/keyword red-flag detector (zero latency, zero external dependency)."""
    for item in recent_items:
        title = str(item.get("title") or "")
        summary = str(item.get("summary") or "")
        text = f"{title} {summary}"
        # Skip if clearly a benign exemption in the title
        if any(re.search(pat, title) for pat in _BENIGN_EXEMPT_PATTERNS):
            continue
        for label, pat in _HARD_RED_FLAG_RULES:
            m = re.search(pat, text)
            if m:
                snippet = title[:36] if title else m.group(0)
                return {
                    "risk_veto": True,
                    "reason": f"触发【{label}】一票否决: {snippet}",
                    "category": label,
                    "source": "rule_fallback",
                    "checked_count": len(recent_items),
                }
    return {
        "risk_veto": False,
        "reason": f"近7日 {len(recent_items)} 条资讯/公告未检出重大雷点",
        "category": "",
        "source": "rule_fallback",
        "checked_count": len(recent_items),
    }


def _extract_json_obj(raw_text: str) -> Optional[Dict[str, Any]]:
    s = str(raw_text or "").strip()
    if not s:
        return None
    # Strip markdown ```json ... ``` fences
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict) and "risk_veto" in obj:
            return obj
    except Exception:
        pass
    m = re.search(r"\{[^{}]*\"risk_veto\"[^{}]*\}", s, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and "risk_veto" in obj:
                return obj
        except Exception:
            pass
    return None


def _call_llm_json_veto(
    code: str,
    name: str,
    recent_items: List[Dict[str, Any]],
    cfg: Dict[str, str],
    timeout: int = 10,
) -> Optional[Dict[str, Any]]:
    """Invoke configured Gemini or OpenAI-compatible LLM for strict JSON risk veto."""
    pref = cfg.get("provider", "auto")
    use_gemini = (pref == "gemini" and bool(cfg.get("gemini_api_key"))) or (
        pref == "auto" and bool(cfg.get("gemini_api_key"))
    )
    use_openai = (pref == "openai" and bool(cfg.get("openai_api_key"))) or (
        pref == "auto" and not use_gemini and bool(cfg.get("openai_api_key"))
    )
    if not use_gemini and not use_openai:
        return None

    lines = []
    for idx, it in enumerate(recent_items[:6], start=1):
        dt = str(it.get("published_at") or "")[:16]
        title = str(it.get("title") or "").strip()
        summ = str(it.get("summary") or "").strip()[:120]
        lines.append(f"{idx}. [{dt}] {title}" + (f" — {summ}" if summ and summ != title else ""))
    news_block = "\n".join(lines)

    prompt = (
        f"你是A股短线风控排雷器。请审阅股票【{name}({code})】近7日的真实公告/新闻：\n"
        f"{news_block}\n\n"
        f"判断规则（严格一票否决）：\n"
        f"仅当存在以下明确重大利空时，risk_veto 设为 true：\n"
        f"1) 大股东/实控人/高管拟减持计划（注意：承诺不减持/终止减持不算）；\n"
        f"2) 证监会立案调查、行政处罚、交易所问询函/关注函/监管函；\n"
        f"3) 大额限售股解禁将至；\n"
        f"4) 业绩预亏、业绩大幅下修、巨额商誉减值；\n"
        f"5) 退市风险警示、被实施ST、停牌核查。\n"
        f"普通股价波动提示、常规互动易问答或无上述利空时，risk_veto 必须为 false。\n"
        f"请只输出一行合法 JSON，不要任何多余解释：\n"
        f'{{"risk_veto": false, "reason": "简短中文原因(20字内)"}}'
    )

    try:
        if use_gemini:
            api_key = cfg["gemini_api_key"]
            model = cfg.get("gemini_model") or "gemini-2.5-flash"
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={api_key}"
            )
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": 128,
                    "responseMimeType": "application/json",
                },
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                cands = data.get("candidates") or []
                if cands:
                    parts = cands[0].get("content", {}).get("parts") or []
                    txt = "".join(p.get("text", "") for p in parts).strip()
                    obj = _extract_json_obj(txt)
                    if obj is not None:
                        return {
                            "risk_veto": bool(obj.get("risk_veto", False)),
                            "reason": str(obj.get("reason") or "")[:60],
                            "source": f"llm_gemini({model})",
                            "checked_count": len(recent_items),
                        }
        elif use_openai:
            api_key = cfg["openai_api_key"]
            base_url = (cfg.get("openai_base_url") or "https://api.deepseek.com/v1").rstrip("/")
            model = cfg.get("openai_model") or "deepseek-chat"
            url = f"{base_url}/chat/completions"
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": "你是严谨的A股公告风控JSON分类器，只输出合法JSON。"},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
                "max_tokens": 128,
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
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                choices = data.get("choices") or []
                if choices:
                    txt = str(choices[0].get("message", {}).get("content", "")).strip()
                    obj = _extract_json_obj(txt)
                    if obj is not None:
                        return {
                            "risk_veto": bool(obj.get("risk_veto", False)),
                            "reason": str(obj.get("reason") or "")[:60],
                            "source": f"llm_openai({model})",
                            "checked_count": len(recent_items),
                        }
    except Exception as e:
        print(f"[NewsVeto] LLM call failed for {code}: {e}", flush=True)
    return None


def evaluate_announcement_risk_veto(
    code: str,
    name: str,
    news_items: List[Dict[str, Any]],
    lookback_days: int = 7,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Evaluate recent announcements/news for a candidate stock and return:
      {"risk_veto": bool, "reason": str, "source": str, "checked_count": int}
    """
    today_str = datetime.date.today().isoformat()
    cache_key = (str(code), today_str)
    now_ts = time.time()
    if use_cache and cache_key in _VETO_CACHE:
        ts, cached = _VETO_CACHE[cache_key]
        if now_ts - ts < _VETO_CACHE_TTL_SEC:
            return dict(cached)

    recent_items = [
        it for it in (news_items or [])
        if _is_within_lookback(str(it.get("published_at") or ""), lookback_days=lookback_days)
    ]
    if not recent_items:
        res = {
            "risk_veto": False,
            "reason": "近7日无重大风险公告",
            "source": "no_news",
            "checked_count": 0,
        }
        _VETO_CACHE[cache_key] = (now_ts, dict(res))
        return res

    # Try configured LLM first for context-aware structured JSON judgement
    cfg = _load_llm_config()
    llm_res = _call_llm_json_veto(code, name, recent_items, cfg)
    if llm_res is not None:
        _VETO_CACHE[cache_key] = (now_ts, dict(llm_res))
        return llm_res

    # Fast deterministic regex/keyword fallback (always works out-of-the-box)
    rule_res = _rule_based_veto(recent_items)
    _VETO_CACHE[cache_key] = (now_ts, dict(rule_res))
    return rule_res
