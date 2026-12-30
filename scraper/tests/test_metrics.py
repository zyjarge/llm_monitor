"""
Tests for metrics building, including failure paths and missing windows.
"""
from datetime import datetime, timezone

from prometheus_client import generate_latest

from scraper.src.metrics import build_metrics
from scraper.src.models import ProviderResult, WindowQuota


def test_metrics_builds_for_success_and_failure():
    success = ProviderResult(
        provider="minimaxi",
        fetched_at=datetime.now(timezone.utc),
        windows=(
            WindowQuota(window="5h", used=25, limit=100),
            WindowQuota(window="weekly", used=45, limit=200),
            WindowQuota(window="monthly", used=150, limit=800),
        ),
        success=True,
    )
    failure = ProviderResult(
        provider="kimi_code",
        fetched_at=datetime.now(timezone.utc),
        windows=(),
        success=False,
        error="cookie expired",
    )

    registry = build_metrics([success, failure])
    text = generate_latest(registry).decode()

    # success: status=1
    assert 'llm_scraper_status{provider="minimaxi"} 1.0' in text
    assert 'llm_quota_percent{provider="minimaxi",window="5h"} 25.0' in text
    assert 'llm_quota_percent{provider="minimaxi",window="weekly"} 22.5' in text
    assert 'llm_quota_percent{provider="minimaxi",window="monthly"} 18.75' in text

    # failure: status=0
    assert 'llm_scraper_status{provider="kimi_code"} 0.0' in text


def test_missing_windows_get_sentinel_value():
    """A provider that only returned weekly should still emit monthly=-1."""
    result = ProviderResult(
        provider="opencode_go",
        fetched_at=datetime.now(timezone.utc),
        windows=(WindowQuota(window="weekly", used=50, limit=100),),
        success=True,
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()
    assert 'llm_quota_percent{provider="opencode_go",window="5h"} -1.0' in text
    assert 'llm_quota_percent{provider="opencode_go",window="monthly"} -1.0' in text


def test_reset_seconds_emitted_when_present():
    result = ProviderResult(
        provider="minimaxi",
        fetched_at=datetime.now(timezone.utc),
        windows=(
            WindowQuota(window="5h", used=10, limit=100, reset_in_seconds=4200),
            WindowQuota(window="weekly", used=20, limit=200, reset_in_seconds=None),
        ),
        success=True,
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()
    # 5h has reset
    assert 'llm_quota_reset_seconds{provider="minimaxi",window="5h"} 4200.0' in text
    # weekly doesn't → no metric line at all
    assert 'llm_quota_reset_seconds{provider="minimaxi",window="weekly"}' not in text


def test_window_sources_are_emitted_per_window():
    """llm_quota_source is labelled per window — different windows can come
    from different upstreams (kimi_code: monthly from the membership API,
    booster from the Code API)."""
    result = ProviderResult(
        provider="kimi_code",
        fetched_at=datetime.now(timezone.utc),
        windows=(
            WindowQuota(window="monthly", used=75, limit=100),
            WindowQuota(window="booster", used=7019, limit=10000),
        ),
        success=True,
        sources={"monthly": "membership", "booster": "code_api_booster_wallet"},
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()
    # Prometheus emits label sets in alphabetical order.
    assert (
        'llm_quota_source{provider="kimi_code",source="membership",window="monthly"} 1.0'
        in text
    )
    assert (
        'llm_quota_source{provider="kimi_code",source="code_api_booster_wallet",'
        'window="booster"} 1.0' in text
    )


def test_missing_windows_include_booster_for_kimi():
    """A kimi_code result without a booster window still emits the sentinel."""
    result = ProviderResult(
        provider="kimi_code",
        fetched_at=datetime.now(timezone.utc),
        windows=(WindowQuota(window="monthly", used=75, limit=100),),
        success=True,
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()
    assert 'llm_quota_percent{provider="kimi_code",window="booster"} -1.0' in text


def test_disabled_provider_is_not_reported_as_a_failure():
    """A provider switched off on purpose must not look broken.

    It gets status=-1 (disabled) and enabled=0 — NOT status=0, which the
    dashboard renders as a red FAIL.
    """
    result = ProviderResult(
        provider="opencode_go",
        fetched_at=datetime.now(timezone.utc),
        windows=(),
        success=False,
        error="disabled via config",
        disabled=True,
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()

    assert 'llm_scraper_status{provider="opencode_go"} -1.0' in text
    assert 'llm_provider_enabled{provider="opencode_go"} 0.0' in text
    # No quota series at all — a disabled provider has no windows.
    assert "llm_quota_percent{provider=\"opencode_go\"" not in text


def test_enabled_provider_reports_enabled_one():
    result = ProviderResult(
        provider="minimaxi",
        fetched_at=datetime.now(timezone.utc),
        windows=(WindowQuota(window="5h", used=5, limit=100),),
        success=True,
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()
    assert 'llm_provider_enabled{provider="minimaxi"} 1.0' in text
    assert 'llm_scraper_status{provider="minimaxi"} 1.0' in text


def test_glm_missing_windows_emit_sentinels():
    """A GLM account without a weekly window still reports -1 for it."""
    result = ProviderResult(
        provider="glm_pro",
        fetched_at=datetime.now(timezone.utc),
        windows=(WindowQuota(window="5h", used=10, limit=100),),
        success=True,
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()
    assert 'llm_quota_percent{provider="glm_pro",window="weekly"} -1.0' in text
    assert 'llm_quota_percent{provider="glm_pro",window="mcp_monthly"} -1.0' in text


def test_glm_subscription_metrics_are_emitted():
    """Subscription lifecycle is reported separately from the quota windows."""
    from scraper.src.models import SubscriptionInfo

    result = ProviderResult(
        provider="glm_max",
        fetched_at=datetime.now(timezone.utc),
        windows=(WindowQuota(window="5h", used=10, limit=100),),
        success=True,
        subscription=SubscriptionInfo(
            tier="GLM Coding Max",
            status="VALID",
            auto_renew=False,
            renew_at="2027-02-18T00:00:00+00:00",
            expires_in_seconds=86400.0,
            price=2587.2,
            billing_cycle="quarterly",
        ),
    )
    registry = build_metrics([result])
    text = generate_latest(registry).decode()

    assert 'llm_subscription_status{provider="glm_max",status="VALID",tier="GLM Coding Max"} 1.0' in text
    assert 'llm_subscription_renew_seconds{provider="glm_max"} 86400.0' in text
    assert 'llm_subscription_auto_renew{provider="glm_max"} 0.0' in text
    assert 'llm_subscription_price{provider="glm_max"} 2587.2' in text
