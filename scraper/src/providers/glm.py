"""
GLM (智谱) Coding Plan quota provider — MULTI-ACCOUNT.

Each GLM subscription is a separate account: its own token, its own plan
tier (lite/pro/max), its own quota pools and its own renewal date. This
module therefore exposes one *provider* per configured account, e.g.
`glm_pro` and `glm_max`, rather than merging them into one.

Quota endpoint
    GET https://open.bigmodel.cn/api/monitor/usage/quota/limit
    (international: https://api.z.ai/api/monitor/usage/quota/limit)
    Authorization: <API token>

The auth header takes the token bare OR with a `Bearer ` prefix — both
were verified to return identical data. We send it bare, which is what
the upstream docs specify.

Response shape (verified live against two accounts, 2026-11-25):

    {"code": 200, "msg": "操作成功", "success": true,
     "data": {"level": "pro", "limits": [
       {"type": "CREDIT_LIMIT", "unit": 3, "number": 5,
        "usage": 12000, "currentValue": 2849, "remaining": 9150,
        "percentage": 23, "nextResetTime": 1795611347778},
       {"type": "CREDIT_LIMIT", "unit": 6, "number": 1,
        "usage": 60000, "currentValue": 2849, "remaining": 57150,
        "percentage": 4, "nextResetTime": 1796198143983}]}}

IMPORTANT — the failure shape is HTTP 200 with the error in the body:

    {"code": 401, "msg": "令牌已过期或验证不正确", "success": false}

So `raise_for_status()` cannot detect an auth failure; the `code` /
`success` fields must be checked explicitly.

Window mapping
    type CREDIT_LIMIT / TOKENS_LIMIT, unit=3 → "5h"      (5-hour pool)
    type CREDIT_LIMIT / TOKENS_LIMIT, unit=6 → "weekly"  (7-day pool)
    type TIME_LIMIT,                     unit=5 → "mcp_monthly"

Both `CREDIT_LIMIT` (current plan tiers) and `TOKENS_LIMIT` (older tiers)
appear in the wild and mean the same thing here, so both are accepted —
filtering on only one of them makes the other tier's accounts report
nothing at all.

`percentage` is NOT authoritative: the server floors it to an integer and
clamps it at 100, so an account that has actually overrun its weekly cap
(currentValue 140076 / usage 140000 = 100.05%) still reports exactly 100.
We therefore compute the percentage from `currentValue / usage` ourselves
and keep the real value, including the over-100% case.

The subscription endpoint adds the lifecycle facts a quota window cannot
express: plan tier, renewal date and whether auto-renew is on. A quota
window recovers on its own schedule; a subscription that lapses does not.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from loguru import logger

from scraper.src.config import settings
from scraper.src.models import ProviderResult, SubscriptionInfo, WindowQuota


# Beijing time — the subscription API reports local timestamps with no
# timezone suffix.
_CST = timezone(timedelta(hours=8))


# ─── Account configuration ──────────────────────────────────────────
@dataclass(frozen=True)
class GlmAccount:
    """One GLM Coding Plan subscription."""

    name: str     # "pro" — becomes the provider label glm_pro
    token: str


def parse_accounts(raw: str) -> list[GlmAccount]:
    """Parse `name:token,name:token` into accounts.

    Malformed entries are skipped with a warning rather than raising —
    one bad line in .env must not take down every other provider.
    """
    out: list[GlmAccount] = []
    seen: set[str] = set()
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, sep, token = chunk.partition(":")
        name = name.strip()
        token = token.strip()
        if not sep or not name or not token:
            logger.warning(
                f"glm: ignoring malformed GLM_ACCOUNTS entry "
                f"(expected 'name:token'): {chunk[:24]!r}..."
            )
            continue
        if name in seen:
            logger.warning(f"glm: duplicate account name {name!r}, ignoring it")
            continue
        seen.add(name)
        out.append(GlmAccount(name=name, token=token))
    return out


def configured_accounts() -> list[GlmAccount]:
    """Accounts from .env, in configured order."""
    return parse_accounts(settings.GLM_ACCOUNTS)


def provider_name(account: GlmAccount) -> str:
    """`glm_pro` — the provider label for an account."""
    return f"glm_{account.name}"


def is_configured(account: GlmAccount) -> bool:
    return bool(account.token)


# ─── Small parsing helpers ──────────────────────────────────────────
def _num(value) -> float | None:
    """Coerce a JSON number-or-numeric-string to float. None on failure."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _parse_ts_ms(value) -> datetime | None:
    """Parse an epoch-milliseconds timestamp to UTC.

    `nextResetTime` is milliseconds since the epoch (not seconds) — a
    seconds interpretation would land in 1970.
    """
    ms = _num(value)
    if ms is None or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _reset_in_seconds(dt: datetime | None) -> int | None:
    """Seconds until `dt` (UTC). None when unknown or already past."""
    if dt is None:
        return None
    return max(0, int((dt - datetime.now(timezone.utc)).total_seconds()))


def _percent_window(name: str, pct: float, reset_dt: datetime | None) -> WindowQuota:
    """Build a window from a percentage (ratio pools carry no absolute counts).

    `used`/`limit` are expressed in percentage points (used=pct, limit=100)
    so `WindowQuota.percent` stays correct; the dashboard renders
    `llm_quota_percent` for this window.
    """
    return WindowQuota(
        window=name,
        used=pct,
        limit=100.0,
        reset_in_seconds=_reset_in_seconds(reset_dt),
    )


# ─── Quota parsing ──────────────────────────────────────────────────
# unit -> window name. unit=3 is hours (number=5 → a 5-hour window),
# unit=6 is weeks (number=1 → 7 days), unit=5 is months (number=1).
_UNIT_TO_WINDOW = {
    3: "5h",
    6: "weekly",
}

# The MCP / tool-call quota is a COUNT of calls, not tokens — it is a
# different quantity from the token pools and must never be reported as
# the monthly token balance.
_TIME_LIMIT_WINDOW = "mcp_monthly"


def _parse_limits(data: dict) -> list[WindowQuota]:
    """Turn `data.limits[]` into quota windows.

    Accepts both CREDIT_LIMIT and TOKENS_LIMIT for the token pools.
    """
    windows: list[WindowQuota] = []
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        typ = lim.get("type")
        unit = _num(lim.get("unit"))

        if typ in ("CREDIT_LIMIT", "TOKENS_LIMIT"):
            name = _UNIT_TO_WINDOW.get(int(unit) if unit is not None else -1)
            if name is None:
                continue
        elif typ == "TIME_LIMIT":
            name = _TIME_LIMIT_WINDOW if unit == 5 else None
            if name is None:
                continue
        else:
            continue

        used = _num(lim.get("currentValue"))
        limit = _num(lim.get("usage"))
        reset_dt = _parse_ts_ms(lim.get("nextResetTime"))

        if used is not None and limit is not None and limit > 0:
            # Absolute counts are available: report them and let
            # WindowQuota.percent compute the ratio. This preserves the
            # over-100% case that the server's clamped `percentage`
            # field hides.
            windows.append(
                WindowQuota(
                    window=name,
                    used=used,
                    limit=limit,
                    reset_in_seconds=_reset_in_seconds(reset_dt),
                )
            )
            continue

        # Only a percentage is available (older response shape).
        pct = _num(lim.get("percentage"))
        if pct is None or not (0.0 <= pct <= 100.0):
            continue
        windows.append(_percent_window(name, round(pct, 2), reset_dt))

    return windows


# ─── Subscription parsing ───────────────────────────────────────────
def _parse_dt_local(value) -> datetime | None:
    """Parse a `YYYY-MM-DD HH:MM:SS` local (UTC+8) timestamp to UTC.

    The subscription endpoint returns Beijing-local timestamps with no
    timezone suffix.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return naive.replace(tzinfo=_CST).astimezone(timezone.utc)
    return None


def _parse_subscription(payload: dict) -> SubscriptionInfo | None:
    """Extract lifecycle facts from the subscription endpoint.

    The endpoint returns a LIST of subscriptions (a history of orders).
    We take the one that is currently in period.
    """
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None

    chosen = None
    for sub in data:
        if not isinstance(sub, dict):
            continue
        if sub.get("inCurrentPeriod") or sub.get("status") == "VALID":
            chosen = sub
            break
    if chosen is None:
        chosen = next((s for s in data if isinstance(s, dict)), None)
    if chosen is None:
        return None

    renew_dt = _parse_dt_local(chosen.get("nextRenewTime"))
    expires_in = None
    if renew_dt is not None:
        expires_in = max(
            0.0, (renew_dt - datetime.now(timezone.utc)).total_seconds()
        )

    return SubscriptionInfo(
        tier=chosen.get("productName") or chosen.get("productBigTitle") or "",
        status=chosen.get("status") or "",
        auto_renew=bool(chosen.get("autoRenew")),
        renew_at=renew_dt.isoformat() if renew_dt else "",
        expires_in_seconds=expires_in,
        price=_num(chosen.get("actualPrice")),
        billing_cycle=chosen.get("billingCycle") or "",
    )


# ─── Fetch ──────────────────────────────────────────────────────────
async def fetch_account(account: GlmAccount) -> ProviderResult:
    """Fetch quota (and subscription) for one GLM account."""
    provider = provider_name(account)
    now = datetime.now(timezone.utc)

    if not account.token:
        return ProviderResult(
            provider=provider,
            fetched_at=now,
            windows=(),
            success=False,
            error="no token configured for this GLM account",
        )

    headers = {
        "Authorization": account.token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    # ── Quota ─────────────────────────────────────────────────────
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(settings.GLM_API_URL, headers=headers)
        payload = resp.json()
    except httpx.HTTPStatusError as e:
        return ProviderResult(
            provider=provider,
            fetched_at=now,
            windows=(),
            success=False,
            error=f"http {e.response.status_code}",
        )
    except Exception as e:
        logger.exception(f"{provider} fetch failed")
        return ProviderResult(
            provider=provider,
            fetched_at=now,
            windows=(),
            success=False,
            error=str(e),
        )

    # The endpoint answers HTTP 200 even for auth failures — the error
    # lives in the body's `code`/`success` fields.
    if not payload.get("success") or payload.get("code") not in (200, None):
        code = payload.get("code")
        msg = payload.get("msg") or ""
        if code == 401:
            return ProviderResult(
                provider=provider,
                fetched_at=now,
                windows=(),
                success=False,
                error=f"auth 401 — check the GLM token for {account.name!r}",
            )
        return ProviderResult(
            provider=provider,
            fetched_at=now,
            windows=(),
            success=False,
            error=f"api code={code} msg={msg}",
        )

    data = payload.get("data") or {}
    windows = _parse_limits(data)

    if not windows:
        return ProviderResult(
            provider=provider,
            fetched_at=now,
            windows=(),
            success=False,
            error="no quota limits in response — API may have changed",
        )

    # ── Subscription (best effort) ────────────────────────────────
    # A failure here must not fail the quota scrape: the windows are
    # still valid, we just lose the lifecycle facts.
    subscription = None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            sresp = await client.get(settings.GLM_SUBSCRIPTION_URL, headers=headers)
        subscription = _parse_subscription(sresp.json())
        if subscription is None:
            logger.warning(f"{provider}: no subscription record found")
    except Exception as e:
        logger.warning(f"{provider}: subscription lookup failed: {e}")

    tier = subscription.tier if subscription else ""
    level = data.get("level") or ""
    logger.info(
        f"{provider}: 5h/weekly quota fetched"
        + (f" (plan={tier or level})" if (tier or level) else "")
    )
    if subscription and subscription.expires_in_seconds is not None:
        logger.info(
            f"{provider}: subscription {subscription.status} "
            f"renew_at={subscription.renew_at} "
            f"auto_renew={subscription.auto_renew} "
            f"cycle={subscription.billing_cycle}"
        )

    return ProviderResult(
        provider=provider,
        fetched_at=now,
        windows=tuple(windows),
        success=True,
        subscription=subscription,
    )
