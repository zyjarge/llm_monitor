"""
ChatGPT (OpenAI) quota provider.

Login method: Google account through OpenAI's official OAuth device-code
flow — open `https://auth.openai.com/codex/device`, click **Continue with
Google**, and enter the verification code. `scripts/chatgpt_login.py` runs
that handshake and writes OAuth tokens (including a long-lived
`refresh_token`) to `cookie/chatgpt_auth.json` in Codex `auth.json` format.
This provider never sees or stores a Google password.

Quota upstream: `GET https://chatgpt.com/backend-api/wham/usage` with a
Bearer access token (`ChatGPT-Account-Id` when known).

Windows reported: `5h` and `weekly` only. ChatGPT has no monthly token pool
(credits are pay-as-you-go balance, not a quota pool), so a monthly window
is never synthesized. Classification prefers `limit_window_seconds`
(`>= 172800` → weekly, otherwise 5h) over field position, because some
plans (e.g. Team) return a lone weekly pool in `primary_window` with
`secondary_window: null`.
"""
from __future__ import annotations

import base64
import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from scraper.src.config import settings
from scraper.src.models import ProviderResult, WindowQuota

# Half of a week in seconds (2 days): separates short windows (5h) from
# weekly ones without hardcoding exact durations.
WEEKLY_THRESHOLD_SECONDS = 172800
# Treat a JWT access token as expired slightly before its real `exp` so it
# does not expire mid-request. Refreshing proactively only when expired or
# on HTTP 401 avoids needless refresh-token rotation (which can trigger
# `refresh_token_reused` revocation when two clients race).
EXPIRY_LEEWAY_SECONDS = 60

SESSION_TOKEN_NAME = "__Secure-next-auth.session-token"
_FALLBACK_SESSION_TOKEN_NAME = "next-auth.session-token"
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class _OAuthTokens:
    access_token: str = ""
    refresh_token: str = ""
    id_token: str = ""
    account_id: str = ""
    origin: str = ""


# ─── Small helpers ──────────────────────────────────────────────────

def _now_ts() -> float:
    return time.time()


def _num(value: Any) -> float | None:
    """Coerce a JSON number-or-numeric-string to finite float, else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            f = float(s)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _resolve_path(raw: str) -> Path | None:
    if not raw or not raw.strip():
        return None
    p = Path(raw.strip()).expanduser()
    if not p.is_absolute():
        p = settings.PROJECT_ROOT / p
    return p


def _read_json_dict(path: Path | None) -> tuple[dict, float | None]:
    """Read a JSON object and its mtime. Missing/corrupt → ({}, mtime|None)."""
    if path is None:
        return {}, None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning(f"chatgpt: failed to read {path}: {e}")
        return {}, mtime
    if not isinstance(data, dict):
        logger.warning(f"chatgpt: {path} does not contain a JSON object")
        return {}, mtime
    return data, mtime


def _b64url_json(segment: str) -> dict:
    try:
        padded = segment + "=" * (-len(segment) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _jwt_payload(token: str) -> dict:
    if not token or not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    return _b64url_json(parts[1])


def _account_id_from_token(token: str) -> str:
    claims = _jwt_payload(token)
    auth_claim = claims.get("https://api.openai.com/auth")
    if isinstance(auth_claim, dict):
        val = auth_claim.get("chatgpt_account_id")
        if isinstance(val, str) and val:
            return val
    val = claims.get("chatgpt_account_id")
    if isinstance(val, str) and val:
        return val
    return ""


def _account_id_for(tokens: _OAuthTokens) -> str:
    explicit = settings.CHATGPT_ACCOUNT_ID.strip()
    if explicit:
        return explicit
    return (
        tokens.account_id
        or _account_id_from_token(tokens.id_token)
        or _account_id_from_token(tokens.access_token)
    )


def _token_exp(token: str) -> float | None:
    return _num(_jwt_payload(token).get("exp"))


def _is_token_fresh(token: str) -> bool:
    """True if non-empty and (if a JWT with exp) not within leeway of expiry.

    Opaque non-JWT tokens have no `exp` — treat them as fresh and let the
    server decide (a 401 triggers refresh / cookie exchange).
    """
    if not token:
        return False
    exp = _token_exp(token)
    if exp is None:
        return True
    return exp > _now_ts() + EXPIRY_LEEWAY_SECONDS


# ─── Token storage (env / writable cache / auth file) ───────────────

def _tokens_from_blob(data: dict, origin: str) -> _OAuthTokens:
    """Accept Codex `auth.json` (`{"tokens": {...}}`) or a flat mapping."""
    inner = data.get("tokens")
    blob = inner if isinstance(inner, dict) else data
    access = blob.get("access_token") or ""
    refresh = blob.get("refresh_token") or ""
    id_tok = blob.get("id_token") or ""
    account = (
        blob.get("account_id")
        or data.get("account_id")
        or ""
    )
    if not isinstance(account, str):
        account = ""
    return _OAuthTokens(
        access_token=access if isinstance(access, str) else "",
        refresh_token=refresh if isinstance(refresh, str) else "",
        id_token=id_tok if isinstance(id_tok, str) else "",
        account_id=account,
        origin=origin,
    )


def _cache_matches_auth_file(cache: dict, auth_mtime: float | None) -> bool:
    """Decide whether the refreshed-token cache is newer than the login file.

    Every refresh persists the mtime of the auth file it came from. When the
    user re-runs `chatgpt_login.py`, `cookie/chatgpt_auth.json` gets a new
    mtime and immediately supersedes any older cached refresh token (whose
    rotated refresh_token would otherwise win forever).
    """
    if "auth_file_mtime" not in cache:
        # Hand-written cache without provenance: prefer an explicit auth file.
        return auth_mtime is None
    recorded = cache.get("auth_file_mtime")
    if recorded is None or auth_mtime is None:
        return recorded is None and auth_mtime is None
    rec_num = _num(recorded)
    return rec_num is not None and abs(rec_num - auth_mtime) < 1e-3


def _load_oauth_tokens() -> _OAuthTokens:
    auth_path = _resolve_path(settings.CHATGPT_AUTH_FILE)
    cache_path = _resolve_path(settings.CHATGPT_TOKEN_CACHE_FILE)
    auth_data, auth_mtime = _read_json_dict(auth_path)
    cache_data, _ = _read_json_dict(cache_path)

    tokens = _tokens_from_blob(auth_data, "auth_file") if auth_data else _OAuthTokens()
    if cache_data and (cache_data.get("access_token") or cache_data.get("refresh_token")):
        if _cache_matches_auth_file(cache_data, auth_mtime):
            cached = _tokens_from_blob(cache_data, "cache")
            # A cached refresh token is a rotated continuation of the same
            # login — prefer cache credentials, falling back to auth file
            # for any field missing in the cache (e.g. id_token/account_id).
            tokens = _OAuthTokens(
                access_token=cached.access_token or tokens.access_token,
                refresh_token=cached.refresh_token or tokens.refresh_token,
                id_token=cached.id_token or tokens.id_token,
                account_id=cached.account_id or tokens.account_id,
                origin="cache",
            )

    env_token = settings.CHATGPT_AUTH_TOKEN.strip()
    if env_token:
        tokens.access_token = env_token
        tokens.origin = "env"
    if not tokens.account_id:
        tokens.account_id = (
            _account_id_from_token(tokens.id_token)
            or _account_id_from_token(tokens.access_token)
        )
    return tokens


def _save_token_cache(tokens: _OAuthTokens) -> None:
    """Persist rotated tokens to the writable cache (best-effort)."""
    path = _resolve_path(settings.CHATGPT_TOKEN_CACHE_FILE)
    if path is None:
        return
    auth_path = _resolve_path(settings.CHATGPT_AUTH_FILE)
    auth_mtime: float | None = None
    if auth_path is not None:
        try:
            auth_mtime = auth_path.stat().st_mtime
        except OSError:
            auth_mtime = None
    payload = {
        "access_token": tokens.access_token,
        "refresh_token": tokens.refresh_token,
        "id_token": tokens.id_token,
        "account_id": tokens.account_id,
        "auth_file_mtime": auth_mtime,
        "updated_at": _now_ts(),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f"chatgpt: could not persist refreshed tokens to {path}: {e}")


# ─── Browser session cookies (fallback auth) ────────────────────────

def _parse_cookie_text(text: str) -> dict[str, str]:
    """Parse Netscape cookie export, raw `Cookie:` header, or JSON array.

    NextAuth session chunks (`__Secure-next-auth.session-token.0`, `.1`) are
    kept as separate cookie entries under their own names — joining their
    values corrupts the JWE and the session is rejected.
    """
    text = text.strip()
    if not text:
        return {}

    cookies: dict[str, str] = {}

    # Cookie-Editor JSON export: [{"name": ..., "value": ..., "domain": ...}]
    if text.startswith("["):
        try:
            arr = json.loads(text)
        except ValueError:
            arr = None
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                    cookies[str(item["name"])] = str(item["value"])
            return cookies

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_http_only = line.startswith("#HttpOnly_")
        if line.startswith("#") and not is_http_only:
            continue
        clean = line.removeprefix("#HttpOnly_") if is_http_only else line
        parts = clean.split("\t", 6)
        if len(parts) >= 7:
            name, value = parts[5].strip(), parts[6].strip()
            if name:
                cookies[name] = value
            continue
        # Raw `Cookie: a=1; b=2` header (or bare `a=1; b=2` line).
        if line.lower().startswith("cookie:"):
            line = line.split(":", 1)[1].strip()
        for piece in line.split(";"):
            piece = piece.strip()
            if not piece or "=" not in piece:
                continue
            name, value = piece.split("=", 1)
            name = name.strip()
            if name:
                cookies[name] = value.strip()

    # If both a full value and `.0` shards exist, `.0` shards are authoritative.
    for base in (SESSION_TOKEN_NAME, _FALLBACK_SESSION_TOKEN_NAME):
        if base + ".0" in cookies:
            cookies.pop(base, None)
    return cookies


def _read_session_cookies() -> dict[str, str]:
    path = _resolve_path(settings.CHATGPT_COOKIE_FILE)
    if path is None:
        return {}
    try:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    return _parse_cookie_text(text)


def _has_session_cookie(cookies: dict[str, str]) -> bool:
    for base in (SESSION_TOKEN_NAME, _FALLBACK_SESSION_TOKEN_NAME):
        if cookies.get(base):
            return True
        if any(k.startswith(base + ".") and v for k, v in cookies.items()):
            return True
    return False


# ─── Upstream calls ─────────────────────────────────────────────────

def _http_client() -> httpx.AsyncClient:
    proxy = settings.CHATGPT_PROXY.strip() or None
    return httpx.AsyncClient(timeout=15.0, proxy=proxy, follow_redirects=False)


async def _refresh_oauth(client: httpx.AsyncClient, tokens: _OAuthTokens) -> _OAuthTokens | None:
    """Exchange `refresh_token` for a fresh access token and cache it."""
    if not tokens.refresh_token:
        return None
    url = f"{settings.CHATGPT_AUTH_BASE_URL.rstrip('/')}/oauth/token"
    form = {
        "grant_type": "refresh_token",
        "client_id": settings.CHATGPT_CLIENT_ID,
        "refresh_token": tokens.refresh_token,
    }
    try:
        # Codex currently sends this grant as JSON; keep a form fallback for
        # gateways expecting classic form-encoded token endpoints.
        resp = await client.post(
            url,
            json=form,
            headers={"Accept": "application/json"},
        )
        if resp.status_code == 415 or (
            resp.status_code == 400 and "invalid_grant" not in resp.text.lower()
        ):
            resp = await client.post(
                url,
                data=form,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as e:
        logger.warning(f"chatgpt: token refresh network error: {type(e).__name__}: {e}")
        return None

    if resp.status_code != 200:
        logger.warning(f"chatgpt: token refresh failed: http {resp.status_code}")
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not data["access_token"]:
        return None

    new_tokens = _OAuthTokens(
        access_token=data["access_token"],
        refresh_token=(
            data.get("refresh_token")
            if isinstance(data.get("refresh_token"), str) and data.get("refresh_token")
            else tokens.refresh_token
        ),
        id_token=(
            data.get("id_token")
            if isinstance(data.get("id_token"), str) and data.get("id_token")
            else tokens.id_token
        ),
        account_id=tokens.account_id,
        origin="oauth_refresh",
    )
    if not new_tokens.account_id:
        new_tokens.account_id = (
            _account_id_from_token(new_tokens.id_token)
            or _account_id_from_token(new_tokens.access_token)
        )
    _save_token_cache(new_tokens)
    logger.info("chatgpt: refreshed OAuth access token")
    return new_tokens


async def _exchange_cookie_session(
    client: httpx.AsyncClient, cookies: dict[str, str]
) -> tuple[str, str]:
    """Exchange chatgpt.com web cookies for an `accessToken` via session API.

    Returns (access_token, error). Cookies are sent as an explicit per-request
    `Cookie` header (keeping `.0`/`.1` chunks separate and avoiding httpx's
    deprecated per-request `cookies=` jar merge), so they are never persisted
    on the client and never attached to requests to auth.openai.com.
    """
    cookie_header = "; ".join(f"{name}={value}" for name, value in cookies.items())
    try:
        resp = await client.get(
            settings.CHATGPT_SESSION_URL,
            headers={
                "Accept": "application/json",
                "User-Agent": _USER_AGENT,
                "Referer": "https://chatgpt.com/",
                "Cookie": cookie_header,
            },
        )
    except httpx.HTTPError as e:
        return "", f"session exchange network error: {type(e).__name__}"

    if resp.status_code != 200:
        return "", f"session cookie exchange http {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return "", "session endpoint returned non-JSON body"
    token = data.get("accessToken") if isinstance(data, dict) else None
    if isinstance(token, str) and token:
        return token, ""
    return "", "no accessToken in session response — log in with Google at chatgpt.com and refresh cookies"


def _http_failure_message(resp: httpx.Response, label: str) -> str:
    code = resp.status_code
    server = (resp.headers.get("server") or "").lower()
    if code in (401,):
        return f"{label}: http 401 (unauthorized — re-run scripts/chatgpt_login.py to log in with Google)"
    if code == 403:
        if "cloudflare" in server or "text/html" in (resp.headers.get("content-type") or "").lower():
            return f"{label}: http 403 (Cloudflare block — try CHATGPT_PROXY or refresh session)"
        return f"{label}: http 403 (forbidden)"
    if code == 429:
        return f"{label}: http 429 (rate limited)"
    return f"{label}: http {code}"


async def _fetch_usage(
    client: httpx.AsyncClient, access_token: str, account_id: str
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    return await client.get(settings.CHATGPT_USAGE_URL, headers=headers)


# ─── wham/usage parsing ─────────────────────────────────────────────

def _used_percent(block: dict) -> float | None:
    """Used percentage (0–100) from `used_percent` or legacy `percent_left`."""
    used = _num(block.get("used_percent"))
    if used is None:
        used = _num(block.get("usedPercent"))
    if used is not None:
        if -0.5 <= used <= 100.5:
            return round(min(100.0, max(0.0, used)), 2)
        return None
    left = _num(block.get("percent_left"))
    if left is None:
        left = _num(block.get("percentLeft"))
    if left is not None and -0.5 <= left <= 100.5:
        return round(min(100.0, max(0.0, 100.0 - left)), 2)
    return None


def _reset_in_seconds(block: dict, now_ts: float) -> int | None:
    for key in ("reset_at", "resets_at", "resetAt", "resetsAt"):
        raw = block.get(key)
        if raw is None:
            continue
        num = _num(raw)
        if num is not None:
            # Epoch milliseconds if suspiciously large, else epoch seconds.
            ts = num / 1000.0 if num > 1e11 else num
            return max(0, int(ts - now_ts))
        if isinstance(raw, str):
            s = raw.strip()
            if s:
                try:
                    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return max(0, int(dt.timestamp() - now_ts))
                except ValueError:
                    pass

    after = _num(block.get("reset_after_seconds"))
    if after is not None:
        return max(0, int(after))

    ms = _num(block.get("reset_time_ms"))
    if ms is None:
        ms = _num(block.get("resetTimeMs"))
    if ms is not None:
        return max(0, int(ms / 1000.0 - now_ts))
    return None


def _classify_target(block: dict, fallback_name: str) -> str:
    span = _num(block.get("limit_window_seconds"))
    if span is not None and span > 0:
        return "weekly" if span >= WEEKLY_THRESHOLD_SECONDS else "5h"
    return fallback_name


def _parse_usage(payload: Any, now_ts: float | None = None) -> tuple[WindowQuota, ...]:
    """Parse `wham/usage` into 5h / weekly windows (never invents monthly)."""
    if not isinstance(payload, dict):
        raise ValueError("wham/usage payload is not a JSON object")
    rate = payload.get("rate_limit")
    if not isinstance(rate, dict):
        rate = payload.get("rate_limits")
    if not isinstance(rate, dict):
        raise ValueError("no rate_limit object in wham/usage response")

    if now_ts is None:
        now_ts = _now_ts()

    # Explicit named keys first, then positional primary/secondary slots.
    # Classification still uses limit_window_seconds so a lone weekly
    # `primary_window` (secondary_window=null) lands in `weekly`, not `5h`.
    candidates: list[tuple[str, Any]] = [
        ("5h", rate.get("five_hour")),
        ("weekly", rate.get("weekly")),
        ("5h", rate.get("primary_window")),
        ("5h", rate.get("primary")),
        ("weekly", rate.get("secondary_window")),
        ("weekly", rate.get("secondary")),
    ]
    found: dict[str, WindowQuota] = {}
    for fallback_name, block in candidates:
        if not isinstance(block, dict):
            continue
        used_pct = _used_percent(block)
        if used_pct is None:
            continue
        target = _classify_target(block, fallback_name)
        if target in found:
            continue
        found[target] = WindowQuota(
            window=target,
            used=used_pct,
            limit=100.0,
            reset_in_seconds=_reset_in_seconds(block, now_ts),
        )

    windows = tuple(found[k] for k in ("5h", "weekly") if k in found)
    if not windows:
        raise ValueError("no usable quota windows in wham/usage response")
    return windows


# ─── Public interface ───────────────────────────────────────────────

def is_configured() -> bool:
    if settings.CHATGPT_AUTH_TOKEN.strip():
        return True
    tokens = _load_oauth_tokens()
    if tokens.access_token or tokens.refresh_token:
        return True
    return _has_session_cookie(_read_session_cookies())


def _result_from_response(resp: httpx.Response, now_iso: datetime) -> ProviderResult:
    if resp.status_code != 200:
        return ProviderResult(
            provider="chatgpt",
            fetched_at=now_iso,
            windows=(),
            success=False,
            error=_http_failure_message(resp, "wham/usage"),
        )
    try:
        payload = resp.json()
    except ValueError:
        return ProviderResult(
            provider="chatgpt",
            fetched_at=now_iso,
            windows=(),
            success=False,
            error="wham/usage returned invalid JSON",
        )
    try:
        windows = _parse_usage(payload)
    except ValueError as e:
        return ProviderResult(
            provider="chatgpt",
            fetched_at=now_iso,
            windows=(),
            success=False,
            error=str(e),
        )

    plan = payload.get("plan_type") or payload.get("planType") or "unknown"
    logger.info(
        f"chatgpt: plan={plan} "
        + ", ".join(f"{w.window}={w.percent:.1f}%" for w in windows)
    )
    return ProviderResult(
        provider="chatgpt",
        fetched_at=now_iso,
        windows=windows,
        success=True,
        sources={w.window: "wham_usage" for w in windows},
    )


async def fetch() -> ProviderResult:
    now_iso = datetime.now(timezone.utc)
    if not is_configured():
        return ProviderResult(
            provider="chatgpt",
            fetched_at=now_iso,
            windows=(),
            success=False,
            error=(
                "chatgpt not configured — run `python3 scripts/chatgpt_login.py` "
                "(Google login) or set CHATGPT_AUTH_TOKEN / CHATGPT_COOKIE_FILE"
            ),
        )

    errors: list[str] = []
    try:
        async with _http_client() as client:
            tokens = _load_oauth_tokens()
            account_id = _account_id_for(tokens)
            did_refresh = False

            # 1. OAuth path: use existing access token while fresh, refresh
            #    only when expired or rejected with 401/403.
            if tokens.access_token and _is_token_fresh(tokens.access_token):
                try:
                    resp = await _fetch_usage(client, tokens.access_token, account_id)
                except httpx.HTTPError as e:
                    errors.append(f"wham/usage network error: {type(e).__name__}")
                    resp = None
                if resp is not None and resp.status_code == 200:
                    return _result_from_response(resp, now_iso)
                if resp is not None and resp.status_code in (401, 403):
                    errors.append(_http_failure_message(resp, "access token"))
                elif resp is not None:
                    # Non-auth HTTP errors (429/5xx) are transient — surface directly.
                    return _result_from_response(resp, now_iso)
            elif tokens.access_token and tokens.refresh_token:
                # Access token known to be expired — refresh before calling usage.
                refreshed = await _refresh_oauth(client, tokens)
                did_refresh = True
                if refreshed is not None:
                    tokens = refreshed
                    account_id = _account_id_for(tokens)
                    try:
                        resp = await _fetch_usage(client, tokens.access_token, account_id)
                    except httpx.HTTPError as e:
                        errors.append(f"wham/usage network error: {type(e).__name__}")
                        resp = None
                    if resp is not None and resp.status_code == 200:
                        return _result_from_response(resp, now_iso)
                    if resp is not None:
                        errors.append(_http_failure_message(resp, "refreshed access token"))

            if tokens.refresh_token and not did_refresh:
                refreshed = await _refresh_oauth(client, tokens)
                if refreshed is not None:
                    tokens = refreshed
                    account_id = _account_id_for(tokens)
                    try:
                        resp = await _fetch_usage(client, tokens.access_token, account_id)
                    except httpx.HTTPError as e:
                        errors.append(f"wham/usage network error: {type(e).__name__}")
                        resp = None
                    if resp is not None and resp.status_code == 200:
                        return _result_from_response(resp, now_iso)
                    if resp is not None:
                        errors.append(_http_failure_message(resp, "refreshed access token"))
                elif tokens.access_token:
                    errors.append("OAuth token refresh failed")

            # 2. Browser session cookie fallback.
            cookies = _read_session_cookies()
            if _has_session_cookie(cookies):
                session_token, err = await _exchange_cookie_session(client, cookies)
                if session_token:
                    cookie_account = (
                        settings.CHATGPT_ACCOUNT_ID.strip()
                        or account_id
                        or _account_id_from_token(session_token)
                    )
                    try:
                        resp = await _fetch_usage(client, session_token, cookie_account)
                    except httpx.HTTPError as e:
                        errors.append(f"wham/usage (cookie session) network error: {type(e).__name__}")
                        resp = None
                    if resp is not None:
                        result = _result_from_response(resp, now_iso)
                        if result.success:
                            return result
                        errors.append(result.error or "cookie session usage failed")
                elif err:
                    errors.append(err)
    except Exception as e:
        logger.warning(f"chatgpt: unexpected error: {e!r}")
        return ProviderResult(
            provider="chatgpt",
            fetched_at=now_iso,
            windows=(),
            success=False,
            error=f"chatgpt fetch failed: {type(e).__name__}: {e}",
        )

    detail = "; ".join(dict.fromkeys(errors)) if errors else "no usable credentials"
    return ProviderResult(
        provider="chatgpt",
        fetched_at=now_iso,
        windows=(),
        success=False,
        error=detail[:500],
    )
