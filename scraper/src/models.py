"""
Shared data models for provider output.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class WindowQuota:
    """A single quota window (e.g. 5h, weekly, monthly)."""
    window: str                       # "5h" | "weekly" | "monthly"
    used: float                       # absolute usage (dollars or tokens depending on provider)
    limit: float                      # absolute limit for the window
    reset_in_seconds: int | None = None  # seconds until window resets

    @property
    def percent(self) -> float:
        if self.limit <= 0:
            return 0.0
        return round(self.used / self.limit * 100, 2)


@dataclass(frozen=True)
class SubscriptionInfo:
    """Subscription lifecycle facts for a provider that has a subscription.

    Separate from the quota windows on purpose: a quota window says "how
    much of the pool is used", this says "is the subscription still paid
    for". A quota window resets on its own schedule; a subscription that
    lapses does NOT come back — so they are different failure modes and
    deserve different alerting.
    """
    tier: str = ""            # "GLM Coding Pro"
    status: str = ""          # "VALID"
    auto_renew: bool = False  # 0 = manual renewal, 1 = auto
    renew_at: str = ""        # ISO date of the next renewal deadline
    expires_in_seconds: float | None = None   # seconds until that deadline
    price: float | None = None
    billing_cycle: str = ""   # "monthly" | "quarterly"


@dataclass(frozen=True)
class ProviderResult:
    """Result of a single provider scrape."""
    provider: str                                    # "minimaxi" | "opencode_go" | "kimi_code"
    fetched_at: datetime
    windows: tuple[WindowQuota, ...]                 # 1..N windows
    success: bool = True
    error: str | None = None
    # True when the provider was switched off via config rather than
    # failing. A disabled provider is NOT broken — it must not be
    # reported as a failure on the dashboard.
    disabled: bool = False
    # Subscription lifecycle facts, for providers that have a subscription
    # (GLM). None for the others. This is deliberately NOT a quota window:
    # a quota window recovers on its own schedule, a lapsed subscription
    # does not.
    subscription: SubscriptionInfo | None = None
    # Which upstream each window came from, when a provider has more than
    # one candidate source (kimi_code: membership API / Code API pools /
    # booster wallet). Keyed by window name, because different windows can
    # come from different upstreams — kimi_code's monthly balance and its
    # booster spend are separate quantities from separate endpoints.
    # Surfaced as a metric so the dashboard can explain a number that
    # differs from the vendor console.
    sources: dict[str, str] = field(default_factory=dict)

    def get(self, window: str) -> WindowQuota | None:
        for w in self.windows:
            if w.window == window:
                return w
        return None

    @property
    def windows_dict(self) -> dict[str, WindowQuota]:
        return {w.window: w for w in self.windows}


# Provider -> expected windows (used as contract)
EXPECTED_WINDOWS: dict[str, tuple[str, ...]] = {
    "minimaxi":     ("5h", "weekly", "monthly"),
    "opencode_go":  ("5h", "weekly", "monthly"),
    # "monthly" is the 月度余额 (monthly balance) and needs the membership
    # API; "booster" is the 加速包 spend — a different quantity, reported
    # separately so the two are never confused.
    "kimi_code":    ("5h", "weekly", "monthly", "booster"),
}

# GLM accounts are dynamic — one provider per configured subscription
# (glm_pro, glm_max, ...) — so they are matched by prefix rather than
# being listed individually.
#
# GLM has NO monthly token pool: the plan grants a 5-hour and a weekly
# credit window only. "mcp_monthly" is a COUNT of MCP/tool calls, a
# different quantity from a token balance, so it is never called
# "monthly" — the same separation kimi_code makes between "monthly" and
# "booster".
GLM_EXPECTED_WINDOWS: tuple[str, ...] = ("5h", "weekly", "mcp_monthly")

# ChatGPT likewise has NO monthly token pool — only a 5-hour and a weekly
# rate-limit window. Credits are pay-as-you-go balance, not a monthly pool,
# so "monthly" is never listed or synthesized for chatgpt.
CHATGPT_EXPECTED_WINDOWS: tuple[str, ...] = ("5h", "weekly")


def expected_windows(provider: str) -> tuple[str, ...]:
    """The windows a provider is expected to report.

    Used to emit the -1 sentinel for a window that did not arrive, so
    PromQL `absent()` can still detect it.
    """
    if provider in EXPECTED_WINDOWS:
        return EXPECTED_WINDOWS[provider]
    if provider.startswith("glm_"):
        return GLM_EXPECTED_WINDOWS
    if provider == "chatgpt":
        return CHATGPT_EXPECTED_WINDOWS
    return ()
