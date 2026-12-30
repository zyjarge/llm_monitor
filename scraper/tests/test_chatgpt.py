"""Tests for the ChatGPT (OpenAI) provider.

Covers wham/usage window parsing (never inventing a monthly pool, classifying
by `limit_window_seconds` rather than position), OAuth token refresh + cache
safety (container `cookie/` is read-only), Google-login guidance, and the
browser-cookie session fallback including NextAuth chunked cookies.
"""
from __future__ import annotations

import base64
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import respx

from scraper.src import alerts, main as main_mod
from scraper.src.config import settings
from scraper.src.metrics import build_metrics
from scraper.src.models import EXPECTED_WINDOWS, expected_windows
from scraper.src.providers import chatgpt

NOW_TS = 1_800_000_000.0
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
SESSION_URL = "https://chatgpt.com/api/auth/session"
TOKEN_URL = "https://auth.openai.com/oauth/token"


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def make_jwt(payload: dict) -> str:
    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(payload)}.sig"


ACCESS_TOKEN = make_jwt({
    "exp": int(NOW_TS + 3600),
    "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"},
})
NEW_ACCESS_TOKEN = make_jwt({
    "exp": int(NOW_TS + 7200),
    "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"},
})
EXPIRED_TOKEN = make_jwt({
    "exp": int(NOW_TS - 100),
    "https://api.openai.com/auth": {"chatgpt_account_id": "acct_123"},
})

STANDARD_USAGE = {
    "plan_type": "plus",
    "rate_limit": {
        "primary_window": {
            "limit_window_seconds": 18000,
            "used_percent": 12.5,
            "reset_at": int(NOW_TS + 3600),
        },
        "secondary_window": {
            "limit_window_seconds": 604800,
            "used_percent": 40,
            "reset_after_seconds": 86400,
        },
    },
}


@pytest.fixture(autouse=True)
def clean_chatgpt_settings(monkeypatch, tmp_path: Path) -> Path:
    """Isolate every ChatGPT setting so neither host .env nor real cookie/ leaks in."""
    monkeypatch.setattr(settings, "CHATGPT_AUTH_TOKEN", "")
    monkeypatch.setattr(settings, "CHATGPT_ACCOUNT_ID", "")
    monkeypatch.setattr(settings, "CHATGPT_PROXY", "")
    monkeypatch.setattr(settings, "CHATGPT_CLIENT_ID", "app_test_client")
    monkeypatch.setattr(settings, "CHATGPT_AUTH_BASE_URL", "https://auth.openai.com")
    monkeypatch.setattr(settings, "CHATGPT_USAGE_URL", USAGE_URL)
    monkeypatch.setattr(settings, "CHATGPT_SESSION_URL", SESSION_URL)
    monkeypatch.setattr(settings, "CHATGPT_AUTH_FILE", str(tmp_path / "chatgpt_auth.json"))
    monkeypatch.setattr(settings, "CHATGPT_TOKEN_CACHE_FILE", str(tmp_path / "data" / "chatgpt_tokens.json"))
    monkeypatch.setattr(settings, "CHATGPT_COOKIE_FILE", str(tmp_path / "chatgpt_cookie"))
    monkeypatch.setattr(chatgpt, "_now_ts", lambda: NOW_TS)
    return tmp_path


def write_auth_file(tmp_path: Path, access: str = ACCESS_TOKEN, refresh: str = "rt_1", account: str = "") -> Path:
    path = tmp_path / "chatgpt_auth.json"
    tokens = {"access_token": access, "refresh_token": refresh, "id_token": ""}
    if account:
        tokens["account_id"] = account
    path.write_text(json.dumps({"tokens": tokens}), encoding="utf-8")
    return path


# ─── Pure parsing tests ─────────────────────────────────────────────

def test_parse_standard_shape():
    windows = chatgpt._parse_usage(STANDARD_USAGE, now_ts=NOW_TS)
    assert [w.window for w in windows] == ["5h", "weekly"]
    assert windows[0].percent == 12.5
    assert windows[0].reset_in_seconds == 3600
    assert windows[1].percent == 40.0
    assert windows[1].reset_in_seconds == 86400
    assert chatgpt._parse_usage({"credits": {"balance": 50}, "rate_limit": STANDARD_USAGE["rate_limit"]}, NOW_TS)


def test_lone_weekly_pool_in_primary_window_is_not_labeled_5h():
    payload = {
        "plan_type": "team",
        "rate_limit": {
            "primary_window": {"limit_window_seconds": 604800, "used_percent": 77, "reset_after_seconds": 120},
            "secondary_window": None,
        },
    }
    windows = chatgpt._parse_usage(payload, now_ts=NOW_TS)
    assert [w.window for w in windows] == ["weekly"]
    assert windows[0].percent == 77.0


def test_swapped_positional_windows_classified_by_duration():
    payload = {
        "rate_limit": {
            "primary_window": {"limit_window_seconds": 604800, "used_percent": 30},
            "secondary_window": {"limit_window_seconds": 18000, "used_percent": 9},
        }
    }
    windows = chatgpt._parse_usage(payload, now_ts=NOW_TS)
    assert {w.window: w.percent for w in windows} == {"5h": 9.0, "weekly": 30.0}


def test_legacy_percent_left_and_reset_time_ms():
    payload = {
        "rate_limits": {
            "five_hour": {"percent_left": 75, "reset_time_ms": int((NOW_TS + 1800) * 1000)},
            "weekly": {"percent_left": 10, "reset_at": "2030-01-08T00:00:00Z"},
        }
    }
    # 2030-01-08T00:00:00Z epoch:
    expected_weekly_reset = int(datetime(2030, 1, 8, tzinfo=timezone.utc).timestamp() - NOW_TS)
    windows = chatgpt._parse_usage(payload, now_ts=NOW_TS)
    assert {w.window: (w.percent, w.reset_in_seconds) for w in windows} == {
        "5h": (25.0, 1800),
        "weekly": (90.0, expected_weekly_reset),
    }


def test_reset_at_accepts_epoch_ms_and_naive_iso():
    payload = {
        "rate_limit": {
            "primary_window": {"limit_window_seconds": 18000, "used_percent": "5", "reset_at": int((NOW_TS + 60) * 1000)},
            "secondary_window": {"limit_window_seconds": 604800, "used_percent": 1, "reset_at": "2030-01-08T00:00:00"},
        }
    }
    windows = {w.window: w for w in chatgpt._parse_usage(payload, now_ts=NOW_TS)}
    assert windows["5h"].percent == 5.0
    assert windows["5h"].reset_in_seconds == 60
    expected = int(datetime(2030, 1, 8, tzinfo=timezone.utc).timestamp() - NOW_TS)
    assert windows["weekly"].reset_in_seconds == expected


def test_past_reset_time_clamped_to_zero():
    payload = {"rate_limit": {"primary_window": {"used_percent": 50, "reset_at": int(NOW_TS - 500)}}}
    assert chatgpt._parse_usage(payload, now_ts=NOW_TS)[0].reset_in_seconds == 0


@pytest.mark.parametrize("payload", [
    {},
    {"rate_limit": None},
    {"rate_limit": {"primary_window": {"limit_window_seconds": 18000, "used_percent": None}}},
    {"rate_limit": {"primary_window": {"limit_window_seconds": 18000, "used_percent": 250}}},
    "not a dict",
])
def test_invalid_usage_payload_raises_value_error(payload):
    with pytest.raises(ValueError):
        chatgpt._parse_usage(payload, now_ts=NOW_TS)


def test_partial_windows_keeps_only_valid_pool():
    payload = {
        "rate_limit": {
            "primary_window": {"limit_window_seconds": 18000, "used_percent": None},
            "secondary_window": {"limit_window_seconds": 604800, "used_percent": 22},
        }
    }
    assert [w.window for w in chatgpt._parse_usage(payload, now_ts=NOW_TS)] == ["weekly"]


def test_expected_windows_contract_has_no_monthly():
    assert expected_windows("chatgpt") == ("5h", "weekly")
    assert "chatgpt" not in EXPECTED_WINDOWS


# ─── Registry / alerts / metrics integration ───────────────────────

def test_registry_and_kill_switch(monkeypatch):
    names = [entry[0] for entry in main_mod.build_registry()]
    assert "chatgpt" in names
    monkeypatch.setattr(settings, "CHATGPT_ENABLED", False)
    assert main_mod._enabled_chatgpt() is False
    monkeypatch.setattr(settings, "CHATGPT_ENABLED", True)
    assert main_mod._enabled_chatgpt() is True


def test_alert_guidance_points_to_google_login():
    title, steps = alerts._failure_title_and_steps("chatgpt")
    assert "Google" in steps
    assert "chatgpt_login.py" in steps
    assert title
    assert alerts._disable_env_var("chatgpt") == "CHATGPT_ENABLED=false"


def test_metrics_lone_weekly_emits_minus_one_for_5h_and_no_monthly(tmp_path):
    result = chatgpt._result_from_response(
        httpx.Response(200, json={
            "plan_type": "team",
            "rate_limit": {"primary_window": {"limit_window_seconds": 604800, "used_percent": 42}},
        }),
        datetime.now(timezone.utc),
    )
    assert result.success
    registry = build_metrics([result])
    samples = {
        (s.labels.get("provider"), s.labels.get("window")): s.value
        for m in registry.collect() if m.name == "llm_quota_percent"
        for s in m.samples
    }
    assert samples[("chatgpt", "weekly")] == 42.0
    assert samples[("chatgpt", "5h")] == -1
    assert ("chatgpt", "monthly") not in samples
    status = {
        s.labels["provider"]: s.value
        for m in registry.collect() if m.name == "llm_scraper_status"
        for s in m.samples
    }
    assert status["chatgpt"] == 1


# ─── Auth + fetch flow ──────────────────────────────────────────────

async def test_unconfigured_fetch_returns_helpful_error_without_network():
    with respx.mock(assert_all_called=False) as router:
        r = await chatgpt.fetch()
        assert r.success is False
        assert "chatgpt_login.py" in (r.error or "")
        assert "Google" in (r.error or "")
        assert len(router.calls) == 0


async def test_env_token_fetch_success_sends_account_id_and_sources():
    settings.CHATGPT_AUTH_TOKEN = ACCESS_TOKEN
    assert chatgpt.is_configured() is True
    with respx.mock(assert_all_called=False) as router:
        route = router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()
    assert r.success is True
    assert r.subscription is None
    assert r.sources == {"5h": "wham_usage", "weekly": "wham_usage"}
    req = route.calls.last.request
    assert req.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert req.headers["chatgpt-account-id"] == "acct_123"


async def test_codex_auth_file_format_loaded_and_explicit_account_id(tmp_path):
    write_auth_file(tmp_path, account="acct_explicit")
    assert chatgpt.is_configured() is True
    with respx.mock(assert_all_called=False) as router:
        route = router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()
    assert r.success is True
    assert route.calls.last.request.headers["chatgpt-account-id"] == "acct_explicit"


async def test_env_account_id_overrides_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CHATGPT_ACCOUNT_ID", "acct_env_override")
    write_auth_file(tmp_path, account="acct_explicit")
    with respx.mock(assert_all_called=False) as router:
        route = router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        await chatgpt.fetch()
    assert route.calls.last.request.headers["chatgpt-account-id"] == "acct_env_override"


async def test_expired_access_token_refreshes_with_json_and_caches_tokens(tmp_path):
    auth_file = write_auth_file(tmp_path, access=EXPIRED_TOKEN, refresh="rt_old")
    auth_mtime = auth_file.stat().st_mtime

    def handle_refresh(request: httpx.Request) -> httpx.Response:
        assert request.headers["content-type"].startswith("application/json")
        body = json.loads(request.content)
        assert body == {
            "grant_type": "refresh_token",
            "client_id": "app_test_client",
            "refresh_token": "rt_old",
        }
        return httpx.Response(200, json={
            "access_token": NEW_ACCESS_TOKEN,
            "refresh_token": "rt_new",
            "id_token": make_jwt({"exp": int(NOW_TS + 9000)}),
        })

    with respx.mock(assert_all_called=False) as router:
        refresh_route = router.post(TOKEN_URL).mock(side_effect=handle_refresh)
        usage_route = router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()

    assert r.success is True
    assert refresh_route.call_count == 1
    assert usage_route.call_count == 1
    assert usage_route.calls.last.request.headers["authorization"] == f"Bearer {NEW_ACCESS_TOKEN}"

    cache_file = tmp_path / "data" / "chatgpt_tokens.json"
    assert cache_file.is_file()
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    cached = json.loads(cache_file.read_text())
    assert cached["access_token"] == NEW_ACCESS_TOKEN
    assert cached["refresh_token"] == "rt_new"
    assert abs(cached["auth_file_mtime"] - auth_mtime) < 1e-3


async def test_refresh_falls_back_to_form_on_415(tmp_path):
    write_auth_file(tmp_path, access=EXPIRED_TOKEN, refresh="rt_form")

    def handle_refresh(request: httpx.Request) -> httpx.Response:
        if request.headers["content-type"].startswith("application/json"):
            return httpx.Response(415, json={"error": "unsupported_media_type"})
        assert "application/x-www-form-urlencoded" in request.headers["content-type"]
        body = request.content.decode()
        assert "grant_type=refresh_token" in body and "refresh_token=rt_form" in body
        return httpx.Response(200, json={"access_token": NEW_ACCESS_TOKEN, "refresh_token": "rt_form2"})

    with respx.mock(assert_all_called=False) as router:
        refresh_route = router.post(TOKEN_URL).mock(side_effect=handle_refresh)
        router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()

    assert r.success is True
    assert refresh_route.call_count == 2


async def test_401_on_access_token_triggers_refresh_and_retry(tmp_path):
    write_auth_file(tmp_path, access=ACCESS_TOKEN, refresh="rt_1")
    calls = {"usage": 0}

    def usage_side_effect(request: httpx.Request) -> httpx.Response:
        calls["usage"] += 1
        if calls["usage"] == 1:
            assert request.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
            return httpx.Response(401, json={"detail": "expired"})
        assert request.headers["authorization"] == f"Bearer {NEW_ACCESS_TOKEN}"
        return httpx.Response(200, json=STANDARD_USAGE)

    with respx.mock(assert_all_called=False) as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": NEW_ACCESS_TOKEN}))
        router.get(USAGE_URL).mock(side_effect=usage_side_effect)
        r = await chatgpt.fetch()

    assert r.success is True
    assert calls["usage"] == 2


async def test_cache_used_while_matching_auth_mtime_but_new_login_overrides_cache(tmp_path):
    auth_file = write_auth_file(tmp_path, access=EXPIRED_TOKEN, refresh="rt_old")
    mtime = auth_file.stat().st_mtime

    cache_file = Path(settings.CHATGPT_TOKEN_CACHE_FILE)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps({
        "access_token": ACCESS_TOKEN,
        "refresh_token": "rt_cached",
        "auth_file_mtime": mtime,
    }), encoding="utf-8")

    assert chatgpt._load_oauth_tokens().access_token == ACCESS_TOKEN

    # Simulate re-running chatgpt_login.py: auth file gets a newer mtime.
    newer = mtime + 100.0
    os.utime(auth_file, (newer, newer))
    tokens = chatgpt._load_oauth_tokens()
    assert tokens.access_token == EXPIRED_TOKEN
    assert tokens.refresh_token == "rt_old"


async def test_sharded_cookie_session_exchange_sends_shards_separately(tmp_path):
    cookie_file = tmp_path / "chatgpt_cookie"
    cookie_file.write_text(
        "Cookie: __Secure-next-auth.session-token=STALE_FULL; "
        "__Secure-next-auth.session-token.0=part0; "
        "__Secure-next-auth.session-token.1=part1; "
        "cf_clearance=cfval",
        encoding="utf-8",
    )
    session_jwt = make_jwt({"exp": int(NOW_TS + 600), "chatgpt_account_id": "acct_cookie"})
    seen: dict = {}

    def session_handler(request: httpx.Request) -> httpx.Response:
        seen["cookie_header"] = request.headers.get("cookie", "")
        return httpx.Response(200, json={"accessToken": session_jwt})

    with respx.mock(assert_all_called=False) as router:
        router.get(SESSION_URL).mock(side_effect=session_handler)
        usage_route = router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()

    assert r.success is True
    hdr = seen["cookie_header"]
    assert "__Secure-next-auth.session-token.0=part0" in hdr
    assert "__Secure-next-auth.session-token.1=part1" in hdr
    assert "cf_clearance=cfval" in hdr
    assert "STALE_FULL" not in hdr
    assert "part0part1" not in hdr
    # Session token (not OAuth token) used as Bearer, account id derived from it.
    assert usage_route.calls.last.request.headers["authorization"] == f"Bearer {session_jwt}"
    assert usage_route.calls.last.request.headers["chatgpt-account-id"] == "acct_cookie"


def test_cookie_file_formats_supported(tmp_path):
    # Netscape format with #HttpOnly_ prefix
    netscape = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.chatgpt.com\tTRUE\t/\tTRUE\t1900000000\t__Secure-next-auth.session-token\tns_tok\n"
        ".chatgpt.com\tTRUE\t/\tFALSE\t1900000000\tother\tval\n"
    )
    parsed = chatgpt._parse_cookie_text(netscape)
    assert parsed == {"__Secure-next-auth.session-token": "ns_tok", "other": "val"}

    # Cookie-Editor JSON
    json_fmt = json.dumps([{"name": "__Secure-next-auth.session-token.0", "value": "abc"}])
    assert chatgpt._parse_cookie_text(json_fmt) == {"__Secure-next-auth.session-token.0": "abc"}


async def test_cookies_never_sent_to_auth_domain(tmp_path):
    (tmp_path / "chatgpt_cookie").write_text(
        "__Secure-next-auth.session-token=tok123", encoding="utf-8"
    )
    write_auth_file(tmp_path, access=EXPIRED_TOKEN, refresh="rt_bad")
    seen_hosts_with_cookies = []

    def capture(request: httpx.Request) -> httpx.Response:
        if "cookie" in request.headers:
            seen_hosts_with_cookies.append(str(request.url))
        if request.url.host == "auth.openai.com":
            return httpx.Response(400, json={"error": "invalid_grant"})
        if request.url.path == "/api/auth/session":
            return httpx.Response(200, json={"accessToken": ACCESS_TOKEN})
        return httpx.Response(200, json=STANDARD_USAGE)

    with respx.mock(assert_all_called=False) as router:
        router.route().mock(side_effect=capture)
        r = await chatgpt.fetch()

    assert r.success is True
    assert all(h.startswith("https://chatgpt.com/") for h in seen_hosts_with_cookies)


async def test_invalid_grant_does_not_retry_form_and_falls_back_to_cookie(tmp_path):
    write_auth_file(tmp_path, access=EXPIRED_TOKEN, refresh="rt_dead")
    (tmp_path / "chatgpt_cookie").write_text(
        "__Secure-next-auth.session-token=oktok", encoding="utf-8"
    )
    refresh_posts = 0

    def refresh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_posts
        refresh_posts += 1
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "revoked"})

    with respx.mock(assert_all_called=False) as router:
        router.post(TOKEN_URL).mock(side_effect=refresh_handler)
        router.get(SESSION_URL).mock(return_value=httpx.Response(200, json={"accessToken": ACCESS_TOKEN}))
        router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()

    assert r.success is True
    assert refresh_posts == 1


async def test_http_429_surfaces_rate_limit_without_cookie_fallback(tmp_path):
    settings.CHATGPT_AUTH_TOKEN = ACCESS_TOKEN
    (tmp_path / "chatgpt_cookie").write_text("__Secure-next-auth.session-token=x", encoding="utf-8")
    with respx.mock(assert_all_called=False) as router:
        router.get(USAGE_URL).mock(return_value=httpx.Response(429, json={"error": "too many"}))
        session_route = router.get(SESSION_URL).mock(return_value=httpx.Response(200, json={"accessToken": "y"}))
        r = await chatgpt.fetch()

    assert r.success is False
    assert "429" in (r.error or "")
    assert session_route.call_count == 0


async def test_cloudflare_403_has_actionable_message():
    settings.CHATGPT_AUTH_TOKEN = ACCESS_TOKEN
    with respx.mock(assert_all_called=False) as router:
        router.get(USAGE_URL).mock(return_value=httpx.Response(
            403, headers={"server": "cloudflare", "content-type": "text/html"}, text="<html>cf</html>"
        ))
        r = await chatgpt.fetch()
    assert r.success is False
    assert "403" in (r.error or "")


async def test_missing_rate_limit_over_http_returns_failure():
    settings.CHATGPT_AUTH_TOKEN = ACCESS_TOKEN
    with respx.mock(assert_all_called=False) as router:
        router.get(USAGE_URL).mock(return_value=httpx.Response(200, json={"plan_type": "plus"}))
        r = await chatgpt.fetch()
    assert r.success is False
    assert "rate_limit" in (r.error or "")


async def test_proxy_setting_still_fetches(monkeypatch):
    monkeypatch.setattr(settings, "CHATGPT_PROXY", "http://127.0.0.1:7890")
    settings.CHATGPT_AUTH_TOKEN = ACCESS_TOKEN
    with respx.mock(assert_all_called=False) as router:
        router.get(USAGE_URL).mock(return_value=httpx.Response(200, json=STANDARD_USAGE))
        r = await chatgpt.fetch()
    assert r.success is True
