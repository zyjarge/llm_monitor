"""
Tests for the provider kill switch and the tick loop's skip behaviour.

A provider whose *_ENABLED flag is off must be skipped entirely: no
fetch, no browser launch, no Telegram failure alerts.
"""
from datetime import datetime, timezone

from scraper.src import main as main_mod
from scraper.src.config import settings
from scraper.src.models import ProviderResult


class FakeScheduler:
    """tick() only passes this through; nothing else touches it."""


def _enabled_flags():
    return {name: enabled for name, enabled, _, _ in main_mod.PROVIDERS}


async def test_disabled_provider_is_skipped_without_fetching(monkeypatch):
    """A disabled provider must not be fetched at all."""
    called = []

    async def fake_fetch():
        called.append("fetched")
        return ProviderResult(
            provider="opencode_go",
            fetched_at=datetime.now(timezone.utc),
            windows=(),
            success=False,
            error="should not happen",
        )

    # Replace the registry with one where opencode_go is disabled and its
    # fetch would blow up if it were called.
    monkeypatch.setattr(settings, "OPENCODE_GO_ENABLED", False)
    monkeypatch.setattr(
        main_mod,
        "PROVIDERS",
        [
            ("opencode_go", main_mod._enabled_opencode_go,
             lambda: True, fake_fetch),
        ],
    )

    results = await main_mod.tick(FakeScheduler())

    assert called == [], "disabled provider must not be fetched"
    assert len(results) == 1
    assert results[0].provider == "opencode_go"
    assert results[0].success is False
    assert "disabled" in (results[0].error or "")


async def test_disabled_provider_does_not_alert(monkeypatch):
    """Skipping a disabled provider must not fire a Telegram failure."""
    sent = []

    class FakeAlerter:
        def record_success(self, provider):
            sent.append(("success", provider))

        async def record_failure(self, provider, error):
            sent.append(("failure", provider))

    monkeypatch.setattr(settings, "OPENCODE_GO_ENABLED", False)
    monkeypatch.setattr(main_mod, "get_alerter", lambda: FakeAlerter())
    monkeypatch.setattr(
        main_mod,
        "PROVIDERS",
        [
            ("opencode_go", main_mod._enabled_opencode_go,
             lambda: True, None),
        ],
    )

    await main_mod.tick(FakeScheduler())

    assert sent == [], f"disabled provider must not alert, got {sent}"


async def test_enabled_provider_is_fetched(monkeypatch):
    """The switch defaults to on — an enabled provider still runs."""
    called = []

    async def fake_fetch():
        called.append("fetched")
        return ProviderResult(
            provider="kimi_code",
            fetched_at=datetime.now(timezone.utc),
            windows=(),
            success=True,
        )

    class FakeAlerter:
        def record_success(self, provider):
            pass

        async def record_failure(self, provider, error):
            pass

    monkeypatch.setattr(settings, "KIMI_CODE_ENABLED", True)
    monkeypatch.setattr(main_mod, "get_alerter", lambda: FakeAlerter())
    monkeypatch.setattr(
        main_mod,
        "PROVIDERS",
        [
            ("kimi_code", main_mod._enabled_kimi_code, lambda: True, fake_fetch),
        ],
    )

    results = await main_mod.tick(FakeScheduler())

    assert called == ["fetched"]
    assert results[0].success is True


def test_enable_flags_default_to_true():
    """All providers ship enabled by default.

    Assert the *declared* default, not the live value: the local .env may
    legitimately turn one off.

    The registry also expands with one entry per configured GLM account,
    so the assertion covers the fixed providers and any glm_* entries
    that happen to be configured.
    """
    from scraper.src.config import Settings

    defaults = {
        name: field.default
        for name, field in Settings.model_fields.items()
        if name.endswith("_ENABLED")
    }
    assert defaults == {
        "MINIMAXI_ENABLED": True,
        "OPENCODE_GO_ENABLED": True,
        "KIMI_CODE_ENABLED": True,
        "GLM_ENABLED": True,
        "CHATGPT_ENABLED": True,
    }
    flags = _enabled_flags()
    # The four fixed providers are always present.
    assert {"minimaxi", "opencode_go", "kimi_code", "chatgpt"} <= set(flags)
    # Every registry entry exposes an enabled-check callable.
    for name, is_enabled in flags.items():
        assert callable(is_enabled), f"{name} has no enabled check"


async def test_every_provider_resolves_to_enabled_when_configured(monkeypatch):
    """With every switch on, every registry entry is enabled.

    Checks the RESOLVED state, unlike the test above which checks the
    declared default — the local .env may legitimately disable one.
    """
    from scraper.src.config import settings

    for flag in ("MINIMAXI_ENABLED", "OPENCODE_GO_ENABLED", "KIMI_CODE_ENABLED", "GLM_ENABLED", "CHATGPT_ENABLED"):
        monkeypatch.setattr(settings, flag, True)

    for name, is_enabled in _enabled_flags().items():
        assert is_enabled() is True, f"{name} should be enabled"


def test_enabled_flag_reads_from_config(monkeypatch):
    """Flipping the config value flips the switch (no code change needed)."""
    monkeypatch.setattr(settings, "OPENCODE_GO_ENABLED", False)
    assert main_mod._enabled_opencode_go() is False
    monkeypatch.setattr(settings, "OPENCODE_GO_ENABLED", True)
    assert main_mod._enabled_opencode_go() is True


# ─── GLM multi-account registry ────────────────────────────────────

def test_registry_expands_one_entry_per_glm_account(monkeypatch):
    """Each GLM subscription is its own provider, not a merged one.

    Merging would hide the account about to hit its cap behind an
    average of healthy ones.
    """
    monkeypatch.setattr(settings, "GLM_ACCOUNTS", "pro:tok1,max:tok2")
    names = [name for name, *_ in main_mod.build_registry()]
    assert "glm_pro" in names
    assert "glm_max" in names


def test_registry_has_no_glm_entries_without_accounts(monkeypatch):
    monkeypatch.setattr(settings, "GLM_ACCOUNTS", "")
    names = [name for name, *_ in main_mod.build_registry()]
    assert not any(n.startswith("glm_") for n in names)


def test_glm_accounts_have_their_own_fetch(monkeypatch):
    """Two accounts must not share one fetch closure.

    A shared closure would make both providers report the same numbers.
    """
    monkeypatch.setattr(settings, "GLM_ACCOUNTS", "pro:tok1,max:tok2")
    entries = {name: fetch for name, _enabled, _configured, fetch
               in main_mod.build_registry() if name.startswith("glm_")}
    assert entries["glm_pro"] is not entries["glm_max"]
