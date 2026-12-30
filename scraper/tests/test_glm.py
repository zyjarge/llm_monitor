from datetime import datetime, timedelta, timezone
"""
Tests for the GLM (智谱) Coding Plan provider — multi-account.

Covers the account-config parsing, the quota response variants (both
CREDIT_LIMIT and TOKENS_LIMIT, absolute and percentage-only), the
subscription parsing, and the multi-account registry behaviour.
"""
import time

import pytest
import respx
from httpx import Response

from scraper.src.providers import glm
from scraper.src.config import settings


# ─── Account configuration ──────────────────────────────────────────

def test_parse_accounts_splits_name_and_token():
    accounts = glm.parse_accounts("pro:tok1,max:tok2")
    assert [(a.name, a.token) for a in accounts] == [
        ("pro", "tok1"),
        ("max", "tok2"),
    ]


def test_parse_accounts_ignores_blank_and_whitespace():
    accounts = glm.parse_accounts(" pro:tok1 , , max:tok2 ")
    assert [a.name for a in accounts] == ["pro", "max"]


def test_parse_accounts_skips_malformed_entries():
    """One bad line must not take down the good accounts."""
    accounts = glm.parse_accounts("pro:tok1,garbage,max:tok2,:tok3")
    assert [a.name for a in accounts] == ["pro", "max"]


def test_parse_accounts_rejects_duplicate_names():
    accounts = glm.parse_accounts("pro:tok1,pro:tok2")
    assert len(accounts) == 1
    assert accounts[0].token == "tok1"


def test_parse_accounts_empty_input():
    assert glm.parse_accounts("") == []
    assert glm.parse_accounts("   ") == []


def test_provider_name_is_prefixed():
    assert glm.provider_name(glm.GlmAccount("pro", "t")) == "glm_pro"


def test_configured_accounts_reads_settings(monkeypatch):
    monkeypatch.setattr(settings, "GLM_ACCOUNTS", "pro:t1,max:t2")
    assert [a.name for a in glm.configured_accounts()] == ["pro", "max"]


def test_is_configured_requires_a_token():
    assert glm.is_configured(glm.GlmAccount("pro", "tok")) is True
    assert glm.is_configured(glm.GlmAccount("pro", "")) is False


# ─── Quota parsing ──────────────────────────────────────────────────

def _quota_payload(limits, level="pro"):
    return {"code": 200, "msg": "操作成功", "success": True,
            "data": {"level": level, "limits": limits}}


def test_parses_credit_limit_absolute_counts():
    """The current plan shape: CREDIT_LIMIT with absolute counts."""
    payload = _quota_payload([
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 12000,
         "currentValue": 2849, "remaining": 9150, "percentage": 23,
         "nextResetTime": 1795611347778},
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 60000,
         "currentValue": 2849, "remaining": 57150, "percentage": 4,
         "nextResetTime": 1796198143983},
    ])
    windows = {w.window: w for w in glm._parse_limits(payload["data"])}

    assert set(windows) == {"5h", "weekly"}
    assert windows["5h"].used == 2849
    assert windows["5h"].limit == 12000
    assert windows["5h"].percent == 23.74
    assert windows["weekly"].limit == 60000


def test_parses_tokens_limit_percentage_only():
    """The older shape: TOKENS_LIMIT with only a percentage.

    Filtering on CREDIT_LIMIT alone would make these accounts report
    nothing at all, so both types must be accepted.
    """
    payload = _quota_payload([
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 8,
         "nextResetTime": 1783049703178},
        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 7,
         "nextResetTime": 1783496744998},
    ])
    windows = {w.window: w for w in glm._parse_limits(payload["data"])}

    assert set(windows) == {"5h", "weekly"}
    # Percentage-only windows carry the percentage as used/100.
    assert windows["5h"].percent == 8.0
    assert windows["5h"].limit == 100


def test_over_cap_usage_is_not_clamped():
    """currentValue may exceed usage — the real ratio must survive.

    The server's `percentage` field is clamped at 100 and floors to an
    integer, so an account at 100.05% would be reported as exactly 100.
    Computing the ratio from currentValue/usage keeps the truth.
    """
    payload = _quota_payload([
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 140000,
         "currentValue": 140076, "remaining": 0, "percentage": 100,
         "nextResetTime": 1795683971984},
    ])
    windows = {w.window: w for w in glm._parse_limits(payload["data"])}
    assert windows["weekly"].percent == 100.05


def test_time_limit_is_a_separate_mcp_window():
    """TIME_LIMIT counts MCP/tool calls — never a monthly token balance."""
    payload = _quota_payload([
        {"type": "TIME_LIMIT", "unit": 5, "number": 1, "usage": 1000,
         "currentValue": 147, "remaining": 853, "percentage": 14,
         "nextResetTime": 1784706344993},
    ])
    windows = {w.window: w for w in glm._parse_limits(payload["data"])}
    assert "mcp_monthly" in windows
    assert "monthly" not in windows
    assert windows["mcp_monthly"].percent == 14.7


def test_unknown_types_and_units_are_ignored():
    payload = _quota_payload([
        {"type": "SOMETHING_ELSE", "unit": 3, "percentage": 50},
        {"type": "CREDIT_LIMIT", "unit": 99, "percentage": 50},
    ])
    assert glm._parse_limits(payload["data"]) == []


def test_reset_time_is_parsed_from_milliseconds():
    """nextResetTime is epoch MILLISECONDS — a seconds reading lands in 1970."""
    # Relative to now: a hard-coded timestamp makes this test fail once
    # that moment has passed (the reset time is in the past by then).
    future_ms = int(time.time() * 1000) + 3600_000  # one hour ahead
    payload = _quota_payload([
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 100,
         "currentValue": 10, "percentage": 10, "nextResetTime": future_ms},
    ])
    window = glm._parse_limits(payload["data"])[0]
    assert window.reset_in_seconds is not None
    # An hour in the future, i.e. a plausible time, not 1970.
    assert 3500 < window.reset_in_seconds < 3700


# ─── Subscription parsing ───────────────────────────────────────────

def test_parses_subscription_lifecycle():
    # Keep nextRenewTime relative to now so the test never expires into the past.
    renew_date = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
    payload = {"code": 200, "success": True, "data": [{
        "productName": "GLM Coding Pro",
        "status": "VALID",
        "autoRenew": 0,
        "nextRenewTime": renew_date,
        "actualPrice": 538.0,
        "billingCycle": "monthly",
        "inCurrentPeriod": True,
    }]}
    sub = glm._parse_subscription(payload)

    assert sub is not None
    assert sub.tier == "GLM Coding Pro"
    assert sub.status == "VALID"
    assert sub.auto_renew is False
    assert sub.price == 538.0
    assert sub.billing_cycle == "monthly"
    assert sub.expires_in_seconds is not None
    assert 28 * 86400 < sub.expires_in_seconds < 31 * 86400


def test_subscription_with_no_records_returns_none():
    assert glm._parse_subscription({"code": 200, "data": []}) is None
    assert glm._parse_subscription({"code": 200}) is None


# ─── Fetch (mocked) ─────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def configure_glm(monkeypatch):
    """Point the provider at the live-looking default URLs."""
    monkeypatch.setattr(settings, "GLM_API_URL", "https://open.bigmodel.cn/api/monitor/usage/quota/limit")
    monkeypatch.setattr(settings, "GLM_SUBSCRIPTION_URL", "https://open.bigmodel.cn/api/biz/subscription/list")


async def test_fetch_account_reports_auth_failure():
    """Auth failure comes back as HTTP 200 with code=401 in the body.

    raise_for_status() cannot see it — the body must be checked.
    """
    account = glm.GlmAccount("pro", "bad-token")
    with respx.mock(base_url="https://open.bigmodel.cn") as router:
        router.get("/api/monitor/usage/quota/limit").mock(
            return_value=Response(200, json={
                "code": 401, "msg": "令牌已过期或验证不正确", "success": False})
        )
        result = await glm.fetch_account(account)

    assert result.success is False
    assert result.provider == "glm_pro"
    assert "401" in result.error


async def test_fetch_account_succeeds_and_carries_subscription():
    account = glm.GlmAccount("max", "good-token")
    with respx.mock(base_url="https://open.bigmodel.cn") as router:
        router.get("/api/monitor/usage/quota/limit").mock(
            return_value=Response(200, json=_quota_payload([
                {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 28000,
                 "currentValue": 21885, "remaining": 6114, "percentage": 78,
                 "nextResetTime": 1795602959084},
                {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 140000,
                 "currentValue": 140076, "remaining": 0, "percentage": 100,
                 "nextResetTime": 1795683971984},
            ], level="max"))
        )
        router.get("/api/biz/subscription/list").mock(
            return_value=Response(200, json={"code": 200, "success": True, "data": [{
                "productName": "GLM Coding Max", "status": "VALID",
                "autoRenew": 0, "nextRenewTime": "2027-02-18",
                "actualPrice": 2587.2, "billingCycle": "quarterly",
                "inCurrentPeriod": True,
            }]})
        )
        result = await glm.fetch_account(account)

    assert result.success is True
    assert result.provider == "glm_max"
    assert result.get("5h").percent == 78.16
    assert result.get("weekly").percent == 100.05
    assert result.subscription is not None
    assert result.subscription.tier == "GLM Coding Max"


async def test_fetch_account_survives_subscription_failure():
    """A subscription lookup failure must not fail the quota scrape."""
    account = glm.GlmAccount("pro", "good-token")
    with respx.mock(base_url="https://open.bigmodel.cn") as router:
        router.get("/api/monitor/usage/quota/limit").mock(
            return_value=Response(200, json=_quota_payload([
                {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 12000,
                 "currentValue": 2849, "remaining": 9150, "percentage": 23,
                 "nextResetTime": 1795611347778},
            ]))
        )
        router.get("/api/biz/subscription/list").mock(
            return_value=Response(500, json={"code": 500})
        )
        result = await glm.fetch_account(account)

    assert result.success is True
    assert result.subscription is None
    assert result.get("5h") is not None


async def test_fetch_account_without_token_fails_cleanly():
    result = await glm.fetch_account(glm.GlmAccount("pro", ""))
    assert result.success is False
    assert "token" in result.error


async def test_fetch_account_with_empty_limits_fails():
    account = glm.GlmAccount("pro", "good-token")
    with respx.mock(base_url="https://open.bigmodel.cn") as router:
        router.get("/api/monitor/usage/quota/limit").mock(
            return_value=Response(200, json=_quota_payload([]))
        )
        result = await glm.fetch_account(account)

    assert result.success is False
    assert "no quota limits" in result.error
