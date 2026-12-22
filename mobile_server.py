"""
AlphaPulse 独立手机端伴侣服务 (Mobile Companion Server · Port 8081)
- 零修改原桌面版源代码：通过本机内网反向代理 127.0.0.1:8080/api/*
- 独立访问口令 / 密码登录保护 (HMAC-SHA256 HttpOnly Cookie，7天免重登)
- 内置后台 15 秒买卖信号监听器，自动推送至 飞书 / 钉钉 / 企业微信 群机器人 Webhook
- 配合 Cloudflare Tunnel 提供公网 HTTPS 安全访问（不暴露桌面 8080 端口）
"""

import argparse
import hashlib
import hmac
import http.cookies
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MOBILE_STATIC_DIR = os.path.join(BASE_DIR, "mobile_static")
CONFIG_PATH = os.path.join(BASE_DIR, "mobile_config.json")
UPSTREAM_BASE = "http://127.0.0.1:8080"
COOKIE_NAME = "ap_mobile_session"
SESSION_TTL_SEC = 7 * 24 * 3600  # 7 days

_cfg_lock = threading.RLock()
_login_attempts_lock = threading.Lock()
_login_fail_map: Dict[str, List[float]] = {}
LOGIN_WINDOW_SEC = 300.0
LOGIN_MAX_FAILS = 5
PBKDF2_ITERS = 200_000


def _hash_password_legacy(password: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERS)
    return f"pbkdf2_sha256${PBKDF2_ITERS}${dk.hex()}"


def _verify_password(password: str, salt: str, stored_hash: str) -> Tuple[bool, bool]:
    """Verify password against PBKDF2 (or legacy SHA256). Returns (is_valid, needs_upgrade)."""
    if not password or not stored_hash:
        return False, False
    if stored_hash.startswith("pbkdf2_sha256$"):
        return hmac.compare_digest(_hash_password(password, salt), stored_hash), False
    # Backward-compatible transparent migration for pre-existing mobile_config.json
    if hmac.compare_digest(_hash_password_legacy(password, salt), stored_hash):
        return True, True
    return False, False


def _check_login_rate_limit(client_ip: str) -> Tuple[bool, int]:
    """Sliding-window per-IP rate limiter (5 failed attempts / 5 min)."""
    now_ts = time.time()
    with _login_attempts_lock:
        hist = [ts for ts in _login_fail_map.get(client_ip, []) if (now_ts - ts) < LOGIN_WINDOW_SEC]
        _login_fail_map[client_ip] = hist
        if len(hist) >= LOGIN_MAX_FAILS:
            retry_after = max(1, int(LOGIN_WINDOW_SEC - (now_ts - hist[0])))
            return False, retry_after
        return True, 0


def _record_login_failure(client_ip: str) -> None:
    now_ts = time.time()
    with _login_attempts_lock:
        hist = [ts for ts in _login_fail_map.get(client_ip, []) if (now_ts - ts) < LOGIN_WINDOW_SEC]
        hist.append(now_ts)
        _login_fail_map[client_ip] = hist


def _clear_login_failures(client_ip: str) -> None:
    with _login_attempts_lock:
        _login_fail_map.pop(client_ip, None)


def _load_or_init_config() -> Dict[str, Any]:
    with _cfg_lock:
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict) and cfg.get("password_hash") and cfg.get("secret_key"):
                    return cfg
            except Exception:
                pass
        salt = secrets.token_hex(16)
        # First-time startup generates a cryptographically random password instead of hardcoded default
        random_pwd = secrets.token_urlsafe(8)
        cfg = {
            "salt": salt,
            "password_hash": _hash_password(random_pwd, salt),
            "secret_key": secrets.token_hex(32),
            "push_enabled": False,
            "push_channel": "feishu",  # feishu | dingtalk | wecom
            "webhook_url": "",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_config(cfg)
        print(f"🔐 首次初始化手机端访问口令（随机生成，请妥善保存）: {random_pwd}", flush=True)
        return cfg


def _save_config(cfg: Dict[str, Any]) -> None:
    with _cfg_lock:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)


MOBILE_CFG = _load_or_init_config()


def _issue_session_token() -> str:
    exp = int(time.time()) + SESSION_TTL_SEC
    payload = f"ok:{exp}"
    sig = hmac.new(
        MOBILE_CFG["secret_key"].encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{sig}"


def _verify_session_token(token: str) -> bool:
    if not token:
        return False
    parts = token.split(":")
    if len(parts) != 3:
        return False
    flag, exp_str, sig = parts
    if flag != "ok":
        return False
    try:
        if int(exp_str) < int(time.time()):
            return False
    except ValueError:
        return False
    expected = hmac.new(
        MOBILE_CFG["secret_key"].encode("utf-8"),
        f"{flag}:{exp_str}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def send_webhook_push(title: str, content: str, cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """Send alert message to Feishu / DingTalk / WeCom group bot webhook."""
    c = cfg or MOBILE_CFG
    url = str(c.get("webhook_url") or "").strip()
    channel = str(c.get("push_channel") or "feishu").strip().lower()
    if not url or not url.startswith(("http://", "https://")):
        return False, "未配置有效的 Webhook 地址"

    full_text = f"【AlphaPulse 实盘信号】\n{title}\n{content}\n时间: {time.strftime('%Y-%m-%d %H:%M:%S')}"
    if channel == "feishu":
        body = {
            "msg_type": "text",
            "content": {"text": full_text},
        }
    elif channel == "dingtalk":
        body = {
            "msgtype": "text",
            "text": {"content": full_text},
        }
    elif channel == "wecom":
        body = {
            "msgtype": "text",
            "text": {"content": full_text},
        }
    else:
        body = {"msg_type": "text", "content": {"text": full_text}}

    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            resp_txt = resp.read().decode("utf-8", errors="ignore")[:200]
            return True, f"推送成功 ({resp.status}): {resp_txt}"
    except Exception as e:
        return False, f"推送失败: {e}"


def _start_push_watcher() -> None:
    """
    Background thread polling local 127.0.0.1:8080/api/autotrader/status every 15s.
    Detects newly generated buy/sell/stop-loss alerts and pushes them to Feishu/DingTalk/WeCom.
    """
    seen_keys: Set[str] = set()
    initialized = False

    def _loop():
        nonlocal initialized
        time.sleep(3.0)
        while True:
            try:
                req = urllib.request.Request(f"{UPSTREAM_BASE}/api/autotrader/status", method="GET")
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                sigs = data.get("pushed_signals") or []
                if not initialized:
                    for s in sigs:
                        seen_keys.add(str(s.get("id") or f"{s.get('time', '')}|{s.get('title', '')}"))
                    initialized = True
                else:
                    for s in reversed(sigs[:15]):
                        k = str(s.get("id") or f"{s.get('time', '')}|{s.get('title', '')}")
                        if k in seen_keys:
                            continue
                        seen_keys.add(k)
                        if len(seen_keys) > 500:
                            seen_keys.clear()
                            seen_keys.add(k)
                        if MOBILE_CFG.get("push_enabled") and MOBILE_CFG.get("webhook_url"):
                            title = str(s.get("title") or "AlphaPulse 信号")
                            msg = str(s.get("detail") or "")
                            send_webhook_push(title, msg)
            except Exception:
                pass
            time.sleep(15.0)

    t = threading.Thread(target=_loop, name="mobile-webhook-watcher", daemon=True)
    t.start()


class MobileHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[AlphaPulse-Mobile] {self.address_string()} - {format % args}", flush=True)

    def _get_cookie_token(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
            if COOKIE_NAME in c:
                return c[COOKIE_NAME].value
        except Exception:
            pass
        return ""

    def _is_authenticated(self) -> bool:
        return _verify_session_token(self._get_cookie_token())

    def _send_json(self, obj: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, filename: str, content_type: str) -> None:
        fpath = os.path.join(MOBILE_STATIC_DIR, filename)
        if not os.path.isfile(fpath):
            self._send_json({"error": "Not found"}, status=404)
            return
        with open(fpath, "rb") as f:
            raw = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        te = str(self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks = []
            total = 0
            while total < 2 * 1024 * 1024:
                line = self.rfile.readline().strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";", 1)[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                data = self.rfile.read(size)
                chunks.append(data)
                total += len(data)
                self.rfile.readline()
            return b"".join(chunks)
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        return self.rfile.read(min(length, 2 * 1024 * 1024))

    def _proxy_to_upstream(self, method: str) -> None:
        if not self._is_authenticated():
            self._send_json({"ok": False, "error": "未登录或会话已过期，请先输入访问口令"}, status=401)
            return

        target_url = f"{UPSTREAM_BASE}{self.path}"
        body = self._read_body() if method == "POST" else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = self.headers.get("Content-Type", "application/json")
        try:
            req = urllib.request.Request(target_url, data=body, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                resp_bytes = resp.read()
                ctype = resp.headers.get("Content-Type", "application/json; charset=utf-8")
                self.send_response(resp.status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(resp_bytes)
        except urllib.error.HTTPError as he:
            err_bytes = he.read()
            self.send_response(he.code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(err_bytes)))
            self.end_headers()
            self.wfile.write(err_bytes)
        except Exception as e:
            self._send_json({"ok": False, "error": f"上游桌面服务(8080)暂不可达: {e}"}, status=502)

    def do_GET(self) -> None:
        path_only = self.path.split("?", 1)[0]
        if path_only in ("/", "/index.html"):
            self._send_file("index.html", "text/html; charset=utf-8")
            return
        if path_only == "/manifest.json":
            self._send_file("manifest.json", "application/manifest+json; charset=utf-8")
            return
        if path_only == "/icon.svg":
            self._send_file("icon.svg", "image/svg+xml")
            return
        if path_only == "/mobile/auth_status":
            self._send_json({"authenticated": self._is_authenticated()})
            return
        if path_only == "/mobile/config":
            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "Unauthorized"}, status=401)
                return
            with _cfg_lock:
                self._send_json({
                    "ok": True,
                    "push_enabled": bool(MOBILE_CFG.get("push_enabled", False)),
                    "push_channel": MOBILE_CFG.get("push_channel", "feishu"),
                    "webhook_url": MOBILE_CFG.get("webhook_url", ""),
                })
            return
        if path_only.startswith("/api/"):
            self._proxy_to_upstream("GET")
            return
        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        path_only = self.path.split("?", 1)[0]
        if path_only == "/mobile/login":
            client_ip = (
                (self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                or (self.client_address[0] if self.client_address else "unknown")
            )
            allowed, retry_after = _check_login_rate_limit(client_ip)
            if not allowed:
                self._send_json(
                    {"ok": False, "error": f"尝试次数过多，请 {retry_after} 秒后再试"},
                    status=429,
                    extra_headers={"Retry-After": str(retry_after)},
                )
                return
            raw = self._read_body()
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            pwd = str(payload.get("password") or "").strip()
            with _cfg_lock:
                expected = MOBILE_CFG.get("password_hash", "")
                salt = MOBILE_CFG.get("salt", "")
            ok_pwd, needs_upgrade = _verify_password(pwd, salt, expected)
            if ok_pwd:
                _clear_login_failures(client_ip)
                if needs_upgrade:
                    with _cfg_lock:
                        new_salt = secrets.token_hex(16)
                        MOBILE_CFG["salt"] = new_salt
                        MOBILE_CFG["password_hash"] = _hash_password(pwd, new_salt)
                        _save_config(MOBILE_CFG)
                token = _issue_session_token()
                is_https = (self.headers.get("X-Forwarded-Proto", "").lower() == "https") or bool(self.headers.get("CF-Visitor"))
                sec_flag = "; Secure" if is_https else ""
                cookie_val = f"{COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_TTL_SEC}; HttpOnly; SameSite=Lax{sec_flag}"
                self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            else:
                _record_login_failure(client_ip)
                time.sleep(0.4)
                self._send_json({"ok": False, "error": "访问口令错误，请重试"}, status=401)
            return

        if path_only == "/mobile/logout":
            cookie_val = f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie_val})
            return

        if path_only == "/mobile/config":
            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "Unauthorized"}, status=401)
                return
            raw = self._read_body()
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            with _cfg_lock:
                if "push_enabled" in payload:
                    MOBILE_CFG["push_enabled"] = bool(payload["push_enabled"])
                if "push_channel" in payload and payload["push_channel"] in ("feishu", "dingtalk", "wecom"):
                    MOBILE_CFG["push_channel"] = payload["push_channel"]
                if "webhook_url" in payload:
                    MOBILE_CFG["webhook_url"] = str(payload["webhook_url"] or "").strip()
                new_pwd = str(payload.get("new_password") or "").strip()
                if new_pwd:
                    if len(new_pwd) < 4:
                        self._send_json({"ok": False, "error": "新口令至少需要 4 位"}, status=400)
                        return
                    salt = secrets.token_hex(12)
                    MOBILE_CFG["salt"] = salt
                    MOBILE_CFG["password_hash"] = _hash_password(new_pwd, salt)
                _save_config(MOBILE_CFG)
            self._send_json({"ok": True, "msg": "手机端配置已保存"})
            return

        if path_only == "/mobile/test_push":
            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "Unauthorized"}, status=401)
                return
            raw = self._read_body()
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            test_cfg = dict(MOBILE_CFG)
            if payload.get("webhook_url"):
                test_cfg["webhook_url"] = str(payload["webhook_url"]).strip()
            if payload.get("push_channel"):
                test_cfg["push_channel"] = str(payload["push_channel"]).strip()
            ok, msg = send_webhook_push(
                "🔔 手机端推送测试成功",
                "AlphaPulse A股智投手机伴侣服务已连通，盘中触发买点扫板/T1止盈/破位止损时将自动推送至此群。",
                cfg=test_cfg,
            )
            self._send_json({"ok": ok, "msg": msg}, status=200 if ok else 400)
            return

        if path_only.startswith("/api/"):
            self._proxy_to_upstream("POST")
            return

        self._send_json({"error": "Not found"}, status=404)


def main():
    parser = argparse.ArgumentParser(description="AlphaPulse Standalone Mobile Companion Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()

    _start_push_watcher()
    server = ThreadingHTTPServer((args.host, args.port), MobileHandler)
    print("=" * 66, flush=True)
    print(f"📱 AlphaPulse 独立手机端伴侣服务已启动: http://{args.host}:{args.port}", flush=True)
    print(f"🔗 反向代理本地桌面服务: {UPSTREAM_BASE} (零修改原桌面代码)", flush=True)
    print("🔐 已启用访问口令保护 + 飞书/钉钉/企业微信 Webhook 主动推送", flush=True)
    print("=" * 66, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
