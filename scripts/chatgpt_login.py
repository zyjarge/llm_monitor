#!/usr/bin/env python3
"""
ChatGPT (OpenAI) login helper — Google account via OAuth device code.

Usage (from the project root; Python 3.10+ stdlib only, no pip install needed):

    python3 scripts/chatgpt_login.py
        → Prints a URL (https://auth.openai.com/codex/device) and a code.
          Open the URL in any browser, click **Continue with Google**, sign
          in with your Google account, and enter the code. The script polls
          until authorized, exchanges the code for OAuth tokens, verifies
          them against chatgpt.com quota, and writes cookie/chatgpt_auth.json.

    python3 scripts/chatgpt_login.py --from-codex ~/.codex/auth.json
        → Import an existing Codex CLI login (e.g. already Google-authenticated
          on your laptop) into cookie/chatgpt_auth.json.

    python3 scripts/chatgpt_login.py --session-cookie - < cookies.txt
        → Save chatgpt.com browser cookies (raw `Cookie:` header or Netscape
          export) to cookie/chatgpt_cookie and verify via session exchange.
          Alternative fallback when OAuth device auth is unavailable.

The scraper refreshes `refresh_token` automatically and caches rotated tokens
in data/chatgpt_tokens.json (writable inside the Docker container, where
cookie/ is mounted read-only). Re-running this script writes a fresh
chatgpt_auth.json whose newer mtime immediately supersedes the old cache.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_AUTH_BASE = "https://auth.openai.com"
DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEFAULT_VERIFY_URL = "https://auth.openai.com/codex/device"
DEFAULT_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"
DEFAULT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
DEFAULT_SESSION_URL = "https://chatgpt.com/api/auth/session"
DEFAULT_TIMEOUT_SECONDS = 900  # 15 minutes, matching official Codex CLI

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# transport(method, url, *, json_body, form_body, headers, timeout, proxy)
#     -> (status_code, parsed_json_dict)
Transport = Callable[..., tuple[int, dict]]


# ─── HTTP transport (stdlib urllib) ─────────────────────────────────

def _safe_error_summary(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code") or ""
        return str(msg)[:200]
    if isinstance(err, str):
        desc = data.get("error_description") or ""
        return (err + (f": {desc}" if desc else ""))[:200]
    detail = data.get("detail") or data.get("message") or ""
    return str(detail)[:200]


def default_transport(
    method: str,
    url: str,
    *,
    json_body: dict | None = None,
    form_body: dict | None = None,
    headers: dict | None = None,
    timeout: float = 15.0,
    proxy: str = "",
) -> tuple[int, dict]:
    hdrs = {"Accept": "application/json", "User-Agent": _UA}
    if headers:
        hdrs.update(headers)

    body: bytes | None = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    elif form_body is not None:
        body = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if proxy
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        status = e.code
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise RuntimeError(f"network error contacting {urllib.parse.urlparse(url).netloc}: {reason}") from e

    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return status, parsed


# ─── JWT helpers ────────────────────────────────────────────────────

def decode_jwt_payload(token: str) -> dict:
    if not token or not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def extract_account_id(id_token: str = "", access_token: str = "") -> str:
    for tok in (id_token, access_token):
        claims = decode_jwt_payload(tok)
        auth = claims.get("https://api.openai.com/auth")
        if isinstance(auth, dict) and isinstance(auth.get("chatgpt_account_id"), str):
            if auth["chatgpt_account_id"]:
                return auth["chatgpt_account_id"]
        val = claims.get("chatgpt_account_id")
        if isinstance(val, str) and val:
            return val
    return ""


# ─── OAuth device-code flow ─────────────────────────────────────────

def request_device_code(
    transport: Transport,
    auth_base: str,
    client_id: str,
    *,
    proxy: str = "",
) -> dict:
    status, data = transport(
        "POST",
        f"{auth_base.rstrip('/')}/api/accounts/deviceauth/usercode",
        json_body={"client_id": client_id},
        proxy=proxy,
    )
    if status == 404:
        raise RuntimeError(
            "device code login is not enabled for this account/workspace (HTTP 404). "
            "Enable device code auth in workspace settings, or use --from-codex / --session-cookie."
        )
    if status != 200:
        raise RuntimeError(f"requesting device code failed: HTTP {status} {_safe_error_summary(data)}")

    device_auth_id = data.get("device_auth_id")
    user_code = data.get("user_code") or data.get("usercode")
    if not device_auth_id or not user_code:
        raise RuntimeError(f"device code response missing fields: keys={sorted(data)}")

    try:
        interval = float(data.get("interval", 5))
    except (TypeError, ValueError):
        interval = 5.0
    interval = min(max(interval, 1.0), 60.0)

    expires_in = 900.0
    if data.get("expires_in") is not None:
        try:
            expires_in = float(data["expires_in"])
        except (TypeError, ValueError):
            pass
    elif data.get("expires_at"):
        exp = data["expires_at"]
        try:
            expires_in = float(exp) - time.time()
        except (TypeError, ValueError):
            pass

    return {
        "device_auth_id": str(device_auth_id),
        "user_code": str(user_code),
        "interval": interval,
        "expires_in": max(60.0, min(expires_in, DEFAULT_TIMEOUT_SECONDS)),
    }


def poll_device_authorization(
    transport: Transport,
    auth_base: str,
    device: dict,
    *,
    deadline: float,
    proxy: str = "",
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict:
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    url = f"{auth_base.rstrip('/')}/api/accounts/deviceauth/token"
    interval = device["interval"]
    while clock() < deadline:
        status, data = transport(
            "POST",
            url,
            json_body={
                "device_auth_id": device["device_auth_id"],
                "user_code": device["user_code"],
            },
            proxy=proxy,
        )
        if status == 200:
            if data.get("authorization_code"):
                return data
            raise RuntimeError(f"device token response missing authorization_code: keys={sorted(data)}")
        if status in (403, 404):
            # Pending user authorization — keep polling at server interval.
            sys.stdout.write(".")
            sys.stdout.flush()
            sleep(interval)
            continue
        if status == 429:
            wait = max(interval, 10.0)
            print(f"\n(rate limited, waiting {wait:.0f}s)", flush=True)
            sleep(wait)
            continue
        raise RuntimeError(f"device token polling failed: HTTP {status} {_safe_error_summary(data)}")

    print("", flush=True)
    raise RuntimeError("device code expired before login completed — re-run scripts/chatgpt_login.py")


def exchange_code_for_tokens(
    transport: Transport,
    auth_base: str,
    client_id: str,
    code_bundle: dict,
    *,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    proxy: str = "",
) -> dict:
    status, data = transport(
        "POST",
        f"{auth_base.rstrip('/')}/oauth/token",
        form_body={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code_bundle["authorization_code"],
            "redirect_uri": redirect_uri,
            "code_verifier": code_bundle["code_verifier"],
        },
        proxy=proxy,
    )
    if status != 200 or not data.get("access_token"):
        raise RuntimeError(f"code exchange failed: HTTP {status} {_safe_error_summary(data)}")
    return data


def refresh_tokens(
    transport: Transport,
    auth_base: str,
    client_id: str,
    refresh_token: str,
    *,
    proxy: str = "",
) -> dict:
    status, data = transport(
        "POST",
        f"{auth_base.rstrip('/')}/oauth/token",
        json_body={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
        },
        proxy=proxy,
    )
    if status != 200 or not data.get("access_token"):
        raise RuntimeError(f"refresh token exchange failed: HTTP {status} {_safe_error_summary(data)}")
    return data


# ─── Persistence & verification ─────────────────────────────────────

def build_auth_file_payload(tokens: dict) -> dict:
    """Codex CLI-compatible `auth.json` structure."""
    inner: dict[str, Any] = {}
    for k in ("id_token", "access_token", "refresh_token", "account_id"):
        if tokens.get(k):
            inner[k] = tokens[k]
    return {
        "OPENAI_API_KEY": None,
        "tokens": inner,
        "last_refresh": datetime.now(timezone.utc).isoformat(),
    }


def write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def load_existing_auth(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} is not a JSON object")
    inner = data.get("tokens") if isinstance(data.get("tokens"), dict) else data
    return {
        "id_token": inner.get("id_token") or "",
        "access_token": inner.get("access_token") or "",
        "refresh_token": inner.get("refresh_token") or "",
        "account_id": inner.get("account_id") or "",
    }


def _is_jwt_expired(token: str, leeway: float = 60.0) -> bool:
    exp = decode_jwt_payload(token).get("exp")
    if not isinstance(exp, (int, float)):
        return False
    return float(exp) <= time.time() + leeway


def verify_usage(
    transport: Transport,
    usage_url: str,
    access_token: str,
    account_id: str = "",
    *,
    proxy: str = "",
) -> tuple[bool, str]:
    headers = {"Authorization": f"Bearer {access_token}"}
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    status, data = transport("GET", usage_url, headers=headers, proxy=proxy)
    if status != 200:
        return False, f"HTTP {status} {_safe_error_summary(data)}".strip()

    plan = data.get("plan_type") or data.get("planType") or "unknown"
    rate = data.get("rate_limit")
    if not isinstance(rate, dict):
        rate = data.get("rate_limits")
    lines = [f"plan_type={plan}"]
    if isinstance(rate, dict):
        found: set[str] = set()
        for fallback, key in (
            ("5h", "five_hour"), ("weekly", "weekly"),
            ("5h", "primary_window"), ("5h", "primary"),
            ("weekly", "secondary_window"), ("weekly", "secondary"),
        ):
            block = rate.get(key)
            if not isinstance(block, dict):
                continue
            span = block.get("limit_window_seconds")
            target = ("weekly" if float(span) >= 172800 else "5h") if isinstance(span, (int, float)) and span else fallback
            if target in found:
                continue
            used = block.get("used_percent")
            if used is None and block.get("percent_left") is not None:
                used = round(100.0 - float(block["percent_left"]), 2)
            if used is None:
                continue
            found.add(target)
            lines.append(f"{target} 已用 {used}%")
    return True, ", ".join(lines)


# ─── Modes ──────────────────────────────────────────────────────────

def run_device_login(
    args: argparse.Namespace,
    transport: Transport,
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    clock = clock or time.monotonic
    auth_base = args.auth_base.rstrip("/")
    device = request_device_code(transport, auth_base, args.client_id, proxy=args.proxy)
    verify_url = args.verify_url or f"{auth_base}/codex/device"
    if args.auth_base.rstrip("/") == DEFAULT_AUTH_BASE:
        verify_url = args.verify_url or DEFAULT_VERIFY_URL

    print("=" * 62)
    print("ChatGPT 登录（Google 账号）")
    print("=" * 62)
    print(f"1. 在浏览器打开:  {verify_url}")
    print("2. 点击「Continue with Google」，登录你的 Google 账号")
    print(f"3. 输入验证码:    {device['user_code']}")
    print("=" * 62)
    print(f"验证码约 {int(device['expires_in'] // 60)} 分钟内有效，正在等待授权（Ctrl+C 取消）...", flush=True)

    if args.open_browser:
        try:
            webbrowser.open(verify_url)
        except Exception:
            pass

    deadline = clock() + min(device["expires_in"], args.timeout)
    code_bundle = poll_device_authorization(
        transport, auth_base, device, deadline=deadline, proxy=args.proxy,
        sleep=sleep, clock=clock,
    )
    print("\n已收到授权，正在换取 token...", flush=True)
    tokens = exchange_code_for_tokens(
        transport, auth_base, args.client_id, code_bundle, proxy=args.proxy
    )
    return _verify_and_save(args, tokens, transport)


def run_from_codex(args: argparse.Namespace, transport: Transport) -> int:
    src = Path(args.from_codex).expanduser()
    if not src.is_file():
        print(f"找不到文件: {src}", file=sys.stderr)
        return 1
    existing = load_existing_auth(src)
    access = existing["access_token"]
    if (not access or _is_jwt_expired(access)) and existing["refresh_token"]:
        refreshed = refresh_tokens(
            transport, args.auth_base.rstrip("/"), args.client_id,
            existing["refresh_token"], proxy=args.proxy,
        )
        tokens = {
            "access_token": refreshed["access_token"],
            "refresh_token": refreshed.get("refresh_token") or existing["refresh_token"],
            "id_token": refreshed.get("id_token") or existing["id_token"],
            "account_id": existing["account_id"],
        }
    else:
        tokens = existing
    if not tokens.get("access_token"):
        print("文件中既没有有效 access_token 也没有 refresh_token", file=sys.stderr)
        return 1
    return _verify_and_save(args, tokens, transport)


def run_session_cookie(args: argparse.Namespace, transport: Transport) -> int:
    raw = args.session_cookie
    if raw == "-":
        text = sys.stdin.read()
    elif Path(raw).is_file():
        text = Path(raw).read_text(encoding="utf-8")
    else:
        text = raw
    text = text.strip()
    if not text:
        print("cookie 内容为空", file=sys.stderr)
        return 1

    session_url = args.session_url or DEFAULT_SESSION_URL
    cookie_header = text
    if "\t" in text or text.startswith("#"):
        # Convert Netscape lines to a Cookie header without joining shards.
        pairs = []
        for line in text.splitlines():
            line = line.strip()
            if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                continue
            parts = line.removeprefix("#HttpOnly_").split("\t", 6)
            if len(parts) >= 7:
                pairs.append(f"{parts[5].strip()}={parts[6].strip()}")
        cookie_header = "; ".join(pairs)

    status, data = transport(
        "GET", session_url, headers={"Cookie": cookie_header}, proxy=args.proxy
    )
    if status != 200 or not data.get("accessToken"):
        print(
            f"session cookie 换取 accessToken 失败: HTTP {status} "
            f"（确认 cookie 来自 chatgpt.com 且包含 __Secure-next-auth.session-token）",
            file=sys.stderr,
        )
        return 1

    access = data["accessToken"]
    account_id = extract_account_id(access_token=access)
    ok, summary = verify_usage(transport, args.usage_url, access, account_id, proxy=args.proxy)
    if not ok and not args.no_verify:
        print(f"额度接口校验失败: {summary}（可加 --no-verify 跳过）", file=sys.stderr)
        return 1

    out = Path(args.cookie_out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    os.chmod(out, 0o600)
    print(f"已写入网页 cookie: {out}（权限 0600）")
    print(f"额度校验: {summary}")
    print("提示: 网页 cookie 有固定有效期、不会自动续期；推荐不带参数运行本脚本使用 OAuth refresh_token 自动续期。")
    return 0


def _verify_and_save(args: argparse.Namespace, tokens: dict, transport: Transport) -> int:
    account_id = (
        tokens.get("account_id")
        or extract_account_id(tokens.get("id_token", ""), tokens.get("access_token", ""))
    )
    if account_id:
        tokens["account_id"] = account_id

    if not args.no_verify:
        ok, summary = verify_usage(
            transport, args.usage_url, tokens["access_token"], account_id, proxy=args.proxy
        )
        if not ok:
            print(
                f"token 额度接口校验失败，未写入文件: {summary}\n"
                "（若确认是网络临时故障，可加 --no-verify 强制写入）",
                file=sys.stderr,
            )
            return 1
        print(f"额度校验通过: {summary}")
    else:
        print("已按 --no-verify 跳过额度接口校验")

    out = Path(args.out).expanduser()
    write_private_json(out, build_auth_file_payload(tokens))
    print(f"已写入 OAuth 凭证: {out}（权限 0600，含 refresh_token 自动续期）")
    print("现在重启/重建 scraper 即可生效: docker compose up -d --force-recreate scraper")
    return 0


def main(
    argv: list[str] | None = None,
    transport: Transport | None = None,
    *,
    sleep: Callable[[float], None] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="ChatGPT (OpenAI) Google 账号登录工具")
    parser.add_argument("--auth-base", default=os.environ.get("CHATGPT_AUTH_BASE_URL", DEFAULT_AUTH_BASE))
    parser.add_argument("--client-id", default=os.environ.get("CHATGPT_CLIENT_ID", DEFAULT_CLIENT_ID))
    parser.add_argument("--proxy", default=os.environ.get("CHATGPT_PROXY", ""))
    parser.add_argument("--verify-url", default="", help="覆盖浏览器验证页 URL（一般不需要）")
    parser.add_argument("--usage-url", default=os.environ.get("CHATGPT_USAGE_URL", DEFAULT_USAGE_URL))
    parser.add_argument("--session-url", default="", help="覆盖网页 session 接口 URL（测试用）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="等待授权最长秒数")
    parser.add_argument("--open-browser", action="store_true", help="尝试自动打开本机浏览器")
    parser.add_argument("--no-verify", action="store_true", help="跳过写入前的 wham/usage 额度校验")
    parser.add_argument(
        "--out",
        default=str(PROJECT_ROOT / "cookie/chatgpt_auth.json"),
        help="OAuth 凭证输出路径（Codex auth.json 格式）",
    )
    parser.add_argument("--from-codex", default="", help="从已有的 Codex auth.json 导入 token")
    parser.add_argument("--session-cookie", default="", help="浏览器 Cookie 字符串、文件路径，或 '-' 从 stdin 读取")
    parser.add_argument(
        "--cookie-out",
        default=str(PROJECT_ROOT / "cookie/chatgpt_cookie"),
        help="网页 cookie 保存路径（配合 --session-cookie）",
    )
    args = parser.parse_args(argv)

    tr = transport or default_transport
    try:
        if args.session_cookie:
            return run_session_cookie(args, tr)
        if args.from_codex:
            return run_from_codex(args, tr)
        return run_device_login(args, tr, sleep=sleep)
    except KeyboardInterrupt:
        print("\n已取消登录", file=sys.stderr)
        return 130
    except RuntimeError as e:
        print(f"登录失败: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
