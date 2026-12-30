"""
Scraper entry point: runs an async loop that scrapes all enabled providers,
stores history, pushes metrics, fires alerts.
"""
from __future__ import annotations

import asyncio
import signal
import traceback
from datetime import datetime, timezone
from typing import cast

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from scraper.src.alerts import get_alerter
from scraper.src.config import settings
from scraper.src.metrics import push_metrics
from scraper.src.models import ProviderResult
from scraper.src.providers import chatgpt, glm, kimi_code, minimaxi, opencode_go
from scraper.src.providers._base import shutdown_browser
from scraper.src.storage import get_store


# ─── Provider kill switches ─────────────────────────────────────────
# Read from config on every call so flipping the env var (and restarting)
# takes effect without a code change.
def _enabled_minimaxi() -> bool:
    return settings.MINIMAXI_ENABLED


def _enabled_opencode_go() -> bool:
    return settings.OPENCODE_GO_ENABLED


def _enabled_kimi_code() -> bool:
    return settings.KIMI_CODE_ENABLED


def _enabled_glm() -> bool:
    return settings.GLM_ENABLED


def _enabled_chatgpt() -> bool:
    return settings.CHATGPT_ENABLED


# ─── Logging setup ─────────────────────────────────────────────────
logger.remove()
logger.add(
    settings.LOG_DIR / "scraper.log",
    rotation="10 MB",
    retention="7 days",
    level="INFO",
)
logger.add(lambda msg: print(msg, end=""), level="INFO")


# ─── Provider registry (drives main loop) ──────────────────────────
# kimi_code re-enabled: uses Kimi Code Platform API
# (api.kimi.com/coding/v1/usages, Bearer auth). See providers/kimi_code.py.
#
# Each entry is (name, is_enabled, is_configured, fetch). A provider with
# its *_ENABLED flag off is skipped entirely — no HTTP call, no Playwright
# browser launch, no Telegram failure alerts. Its metrics simply go stale
# on the dashboard, which is the intent when you turn one off.
#
# GLM contributes ONE ENTRY PER CONFIGURED ACCOUNT: each subscription is
# an independent account with its own token, plan tier and quota pools,
# so they are tracked as separate providers (`glm_pro`, `glm_max`, ...)
# rather than merged. Merging would hide the account that is about to hit
# its cap behind an average of healthy ones.
def _glm_entries() -> list[tuple]:
    """One registry entry per configured GLM account."""
    entries = []
    for account in glm.configured_accounts():
        entries.append((
            glm.provider_name(account),
            _enabled_glm,
            (lambda a=account: glm.is_configured(a)),
            (lambda a=account: glm.fetch_account(a)),
        ))
    return entries


def build_registry() -> list[tuple]:
    """The full provider list: fixed providers plus one entry per GLM account."""
    return [
        ("minimaxi",    _enabled_minimaxi,    minimaxi.is_configured,    minimaxi.fetch),
        ("opencode_go", _enabled_opencode_go, opencode_go.is_configured, opencode_go.fetch),
        ("kimi_code",   _enabled_kimi_code,   kimi_code.is_configured,   kimi_code.fetch),
        ("chatgpt",     _enabled_chatgpt,     chatgpt.is_configured,     chatgpt.fetch),
    ] + _glm_entries()


PROVIDERS = build_registry()

# Hard ceiling on a single provider fetch. If a provider hangs (e.g. a
# crashed Playwright context waiting forever on a network call), we cut it
# off here so the rest of the tick — push, persist, other providers —
# still completes. Without this, one hung provider locks APScheduler via
# max_instances=1 and the dashboard silently freezes.
PROVIDER_FETCH_TIMEOUT_SECONDS = 120


# ─── Main scrape tick ──────────────────────────────────────────────
async def tick(scheduler: AsyncIOScheduler) -> list[ProviderResult]:
    """One scrape pass across all providers."""
    logger.info("─" * 60)
    logger.info("scrape tick starting")

    tasks = []
    for name, enabled, configured, fetch_fn in PROVIDERS:
        if not enabled():
            logger.info(f"{name}: disabled via config, skipping")
            tasks.append(_skip(name, "disabled via config", disabled=True))
            continue
        if not configured():
            logger.warning(f"{name}: not configured (missing env), skipping")
            tasks.append(_skip(name))
            continue
        tasks.append(_run_one(name, fetch_fn))

    # return_exceptions=True so one hung provider doesn't poison the whole
    # tick. _run_one already catches its own exceptions; this is a belt-
    # and-braces guarantee that a runaway wait_for() or Future leak
    # can't take down the schedule.
    raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    # Normalize any escaped exception into a failure result so push/store
    # downstream never sees a raw exception object.
    normalized: list[ProviderResult] = []
    for r in raw_results:
        if isinstance(r, BaseException):
            logger.error(f"provider task escaped with exception: {r!r}")
            normalized.append(
                ProviderResult(
                    provider="<unknown>",
                    fetched_at=datetime.now(timezone.utc),
                    windows=(),
                    success=False,
                    error=f"task escaped: {r!r}",
                )
            )
        else:
            normalized.append(r)
    results = cast(list[ProviderResult], normalized)

    # ── Push to Prometheus ───────────────────────────────────────
    try:
        push_metrics(results)
    except Exception as e:
        logger.error(f"metrics push failed: {e}")

    # ── Persist history (best-effort) ────────────────────────────
    try:
        store = await get_store()
        for r in results:
            if r.success:
                await store.record(r)
    except Exception as e:
        logger.error(f"history persist failed: {e}")

    # ── Telegram alerts (thresholds + cookie expiry) ─────────────
    # Quota threshold alerts are now handled by Grafana (alert rules),
    # so we skip the scraper's daily threshold check to avoid duplicate
    # notifications every scrape cycle.
    # Cookie failure alerting is still active (via record_success/failure).
    # try:
    #     alerter = get_alerter()
    #     await alerter.check_quota_thresholds(results)
    # except Exception as e:
    #     logger.error(f"alert check failed: {e}")

    # ── Heartbeat file (for docker healthcheck) ──────────────────
    settings.HEARTBEAT_FILE.touch()

    ok = sum(1 for r in results if r.success)
    logger.info(f"scrape tick done: {ok}/{len(results)} providers ok")
    return results


async def _run_one(name: str, fetch_fn) -> ProviderResult:
    alerter = get_alerter()
    try:
        # Hard ceiling: if a provider hangs (e.g. playwright waiting on
        # a dead chromium process), cancel it and report failure rather
        # than letting it block the whole tick.
        result = await asyncio.wait_for(
            fetch_fn(), timeout=PROVIDER_FETCH_TIMEOUT_SECONDS
        )
        if result.success:
            alerter.record_success(name)
        else:
            await alerter.record_failure(name, result.error or "unknown error")
        return result
    except asyncio.TimeoutError:
        msg = f"timeout after {PROVIDER_FETCH_TIMEOUT_SECONDS}s"
        logger.error(f"{name}: {msg}")
        await alerter.record_failure(name, msg)
        return ProviderResult(
            provider=name,
            fetched_at=datetime.now(timezone.utc),
            windows=(),
            success=False,
            error=msg,
        )
    except Exception as e:
        tb = traceback.format_exc(limit=3)
        logger.error(f"{name}: exception: {e}\n{tb}")
        await alerter.record_failure(name, str(e))
        return ProviderResult(
            provider=name,
            fetched_at=datetime.now(timezone.utc),
            windows=(),
            success=False,
            error=str(e),
        )


async def _skip(name: str, reason: str = "not configured", disabled: bool = False) -> ProviderResult:
    """A provider that was not fetched.

    `disabled=True` marks a provider the user switched off on purpose —
    it is reported as "disabled" rather than as a failure, so the
    dashboard does not show a red FAIL for it.
    """
    return ProviderResult(
        provider=name,
        fetched_at=datetime.now(timezone.utc),
        windows=(),
        success=False,
        error=reason,
        disabled=disabled,
    )


# ─── Daily maintenance ─────────────────────────────────────────────
async def daily_prune() -> None:
    store = await get_store()
    deleted = await store.prune()
    logger.info(f"pruned {deleted} old history rows")


# ─── Lifecycle ─────────────────────────────────────────────────────
async def main() -> None:
    logger.info("llm-monitor starting up")

    # initialize sqlite once
    await get_store()

    scheduler = AsyncIOScheduler()

    # Run first tick immediately, then every SCRAPE_INTERVAL seconds.
    # Pass the coroutine directly (don't wrap in lambda) so APScheduler
    # dispatches it on its own event loop — avoids the
    # "no running event loop" RuntimeError from a worker thread.
    scheduler.add_job(
        tick,
        "interval",
        seconds=settings.SCRAPE_INTERVAL,
        id="scrape",
        next_run_time=datetime.now(timezone.utc),
        max_instances=1,
        coalesce=True,
        kwargs={"scheduler": scheduler},
    )
    scheduler.add_job(
        daily_prune,
        "cron",
        hour=3,
        minute=0,
        id="prune",
    )

    scheduler.start()
    logger.info(f"scheduler started, interval={settings.SCRAPE_INTERVAL}s")

    # Graceful shutdown
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        await stop_event.wait()
    finally:
        scheduler.shutdown(wait=False)
        # Close the playwright singleton so docker stop doesn't have to
        # wait for SIGKILL on orphaned chromium helpers.
        try:
            await shutdown_browser()
        except Exception as e:
            logger.warning(f"shutdown_browser error: {e}")
        logger.info("llm-monitor stopped")


if __name__ == "__main__":
    asyncio.run(main())
