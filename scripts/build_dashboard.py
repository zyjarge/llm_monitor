#!/usr/bin/env python3
"""
Regenerate grafana/dashboards/llm_monitor.json.

The dashboard is generated rather than hand-edited so that the GLM
panels follow the same structure as the existing ones, and so that
adding a GLM account is a matter of re-running this script.

What it does:
  1. rewrites the opencode_go panels to reflect the "disabled" state
     (status -1 → "已停用" in grey instead of a red FAIL), and replaces
     its empty quota panels with one explanatory note;
  2. emits a gauge / reset / timeseries / status / subscription panel set
     per GLM account (glm_pro, glm_max, ...);
  3. emits the ChatGPT panel set (5h + weekly gauges, status, reset
     countdowns, usage curve — ChatGPT has no monthly token pool, so no
     monthly gauge);
  4. lays everything out on the 24-column grid.

Usage:
    python scripts/build_dashboard.py            # write the repo copy
    python scripts/build_dashboard.py --check    # verify it is up to date
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = PROJECT_ROOT / "grafana" / "dashboards" / "llm_monitor.json"

# The GLM accounts to render. Keep in sync with GLM_ACCOUNTS in .env.
# The `pro` account was decommissioned and removed; only `max` remains.
GLM_ACCOUNTS = [
    {"name": "max", "tier": "GLM Coding Max"},
]

# The dashboard is 24 columns wide.
COLS = 24

# Prometheus datasource uid as stored in the repo copy. The deployment
# step rewrites this to the .17 instance's uid (see scripts/deploy_dashboard.py).
DATASOURCE = {"type": "prometheus", "uid": "aejrdo9v8hz40c"}


# ─── Panel templates ────────────────────────────────────────────────
def gauge_panel(pid, title, expr, x, y, w=8, h=7):
    return {
        "id": pid,
        "title": title,
        "type": "gauge",
        "datasource": DATASOURCE,
        "maxDataPoints": 100,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "options": {
            "orientation": "auto",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "showThresholdLabels": False,
            "showThresholdMarkers": True,
            "textMode": "value_and_name",
        },
        "fieldConfig": {
            "defaults": {
                "min": 0,
                "max": 100,
                "unit": "percent",
                "thresholds": {
                    "mode": "absolute",
                    "steps": [
                        {"color": "green", "value": None},
                        {"color": "orange", "value": 80},
                        {"color": "red", "value": 95},
                    ],
                },
            },
            "overrides": [],
        },
        "targets": [{"expr": expr, "legendFormat": title, "refId": "A"}],
    }


def reset_panel(pid, title, expr, x, y, w=8, h=3):
    """The '↻' countdown panel rendered as ONE value region (`2天5小时10分`).

    Formatting and background color rules (per-hour/day three-tier scheme):
    - remaining >= 1 day           -> `{D}天{H}小时{M}分` / green (`green`)
    - 1 hour <= remaining < 1 day  -> `{H}小时{M}分`       / orange (`orange`)
    - 1 min <= remaining < 1 hour  -> `{M}分钟`            / red (`red`)
    - remaining < 1 minute         -> `0分钟`              / grey (`gray`)

    How it renders a single string in one Stat value area (verified against
    Grafana 11.6.5 source):
    1. A single query packs D/H/M into an 8-digit integer
       `N = 10_000_000 + D*10000 + H*100 + M` (always `"1" + DDD + HH + MM`,
       so leading zeros inside DDD/HH/MM never get lost).
    2. `convertFieldType` turns that number into the plain string `"10020510"`
       (required: Grafana's Regex value mapping skips non-string values).
    3. Four ordered `regex` value mappings (first match wins) strip leading
       zeros via `0*` bounded by lookaheads and substitute `$1/$2/$3` into
       Chinese text, while each mapping's own `result.color` overrides the
       fallback `thresholds` color even on a string field.
    """
    packed = (
        f"10000000"
        f" + floor(clamp_min(({expr}), 0) / 86400) * 10000"
        f" + floor((clamp_min(({expr}), 0) % 86400) / 3600) * 100"
        f" + floor((clamp_min(({expr}), 0) % 3600) / 60)"
    )
    field_name = "reset_value"
    return {
        "id": pid,
        "title": "↻",
        "description": f"{title} 剩余时间（<1小时红 / 1~24小时橙 / ≥1天绿，<1分钟灰；如 2天5小时10分 / 5小时10分 / 5分钟）",
        "type": "stat",
        "datasource": DATASOURCE,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {
            "defaults": {
                "decimals": 0,
                "unit": "none",
                "mappings": [
                    {
                        "type": "regex",
                        "options": {
                            "pattern": r"/^10000000$/",
                            "result": {"text": "0分钟", "color": "gray"},
                        },
                    },
                    {
                        "type": "regex",
                        "options": {
                            "pattern": r"/^100000(?!00)0*(\d{1,2})$/",
                            "result": {"text": "$1分钟", "color": "red"},
                        },
                    },
                    {
                        "type": "regex",
                        "options": {
                            "pattern": r"/^1000(?!00)0*(\d{1,2})(?=\d{2}$)0*(\d{1,2})$/",
                            "result": {"text": "$1小时$2分", "color": "orange"},
                        },
                    },
                    {
                        "type": "regex",
                        "options": {
                            "pattern": r"/^1(?!000)0*(\d{1,3})(?=\d{4}$)0*(\d{1,2})(?=\d{2}$)0*(\d{1,2})$/",
                            "result": {"text": "$1天$2小时$3分", "color": "green"},
                        },
                    },
                ],
                # Fallback color for non-mapped cases (notably `No data`, which
                # takes thresholds[0].color in Stat) — grey, never an alarm red.
                "thresholds": {
                    "mode": "absolute",
                    "steps": [
                        {"color": "gray", "value": None},
                        {"color": "red", "value": 1},
                    ],
                },
            },
            "overrides": [],
        },
        "transformations": [
            {
                "id": "convertFieldType",
                "options": {
                    "conversions": [
                        {"targetField": field_name, "destinationType": "string"}
                    ],
                    "fields": {},
                },
            }
        ],
        "options": {
            "colorMode": "background",
            "graphMode": "none",
            "justifyMode": "center",
            "orientation": "auto",
            # Default `fields: ""` restricts reduce to numeric-only fields and
            # drops our converted string field (renders `No data`); match the
            # named string field explicitly via byRegexp on display name.
            "reduceOptions": {
                "calcs": ["lastNotNull"],
                "fields": f"/^{field_name}$/",
                "values": False,
            },
            "text": {"mode": "auto"},
            "textMode": "value",
        },
        "targets": [
            {"expr": packed, "legendFormat": field_name, "refId": "A"},
        ],
    }


def status_panel(pid, title, provider, x, y, w=4, h=4):
    """A provider status stat.

    The value mapping covers the three states the scraper reports:
    1 = ok, 0 = failed, -1 = disabled via config.
    """
    return {
        "id": pid,
        "title": title,
        "type": "stat",
        "datasource": DATASOURCE,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {
            "defaults": {
                "mappings": [
                    {"type": "value", "options": {"0": {"text": "FAIL", "color": "red"}}},
                    {"type": "value", "options": {"1": {"text": "OK", "color": "green"}}},
                    {"type": "value", "options": {"-1": {"text": "已停用", "color": "gray"}}},
                ],
                "thresholds": {
                    "mode": "absolute",
                    "steps": [
                        {"color": "red", "value": None},
                        {"color": "green", "value": 1},
                    ],
                },
            },
            "overrides": [],
        },
        "options": {
            "colorMode": "background",
            "graphMode": "none",
            "justifyMode": "center",
            "orientation": "auto",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "textMode": "value_and_name",
        },
        "targets": [
            {"expr": f'llm_scraper_status{{provider="{provider}"}}', "legendFormat": title, "refId": "A"}
        ],
    }


def timeseries_panel(pid, title, expr, legend, x, y, w=8, h=9):
    return {
        "id": pid,
        "title": title,
        "type": "timeseries",
        "datasource": DATASOURCE,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "options": {
            "legend": {
                "displayMode": "table",
                "placement": "bottom",
                "showLegend": True,
                "calcs": ["lastNotNull", "max"],
            },
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
        "fieldConfig": {
            "defaults": {
                "custom": {
                    "drawStyle": "line",
                    "lineInterpolation": "linear",
                    "fillOpacity": 15,
                    "spanNulls": True,
                    "showPoints": "auto",
                },
                "unit": "percent",
                "min": 0,
                "max": 100,
                "thresholds": {
                    "mode": "absolute",
                    "steps": [
                        {"color": "green", "value": None},
                        {"color": "orange", "value": 80},
                        {"color": "red", "value": 95},
                    ],
                },
            }
        },
        "targets": [{"expr": expr, "legendFormat": legend, "refId": "A"}],
    }


def text_panel(pid, content, x, y, w=24, h=2):
    return {
        "id": pid,
        "title": "",
        "type": "text",
        "datasource": DATASOURCE,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "options": {"mode": "markdown", "content": content},
    }


def header_panel(pid, label, x, y, w=24, h=2):
    return text_panel(
        pid,
        f'<div style="text-align:center;font-size:24px;font-weight:700;'
        f'background:#6495ED;border-radius:6px;padding:4px 0;color:#ffffff;'
        f'font-family:sans-serif;">{label}</div>',
        x, y, w, h,
    )


def subscription_panel(pid, title, provider, x, y, w=12, h=4):
    """Subscription lifecycle: plan tier, status, days to renewal.

    Deliberately separate from the quota panels — a quota window recovers
    on its own schedule, a lapsed subscription does not.
    """
    return {
        "id": pid,
        "title": title,
        "type": "stat",
        "datasource": DATASOURCE,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {
            "defaults": {
                "unit": "none",
                "color": {"mode": "fixed", "fixedColor": "text"},
                "mappings": [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"color": "green", "value": None}],
                },
            },
            "overrides": [],
        },
        "options": {
            "colorMode": "none",
            "graphMode": "none",
            "justifyMode": "center",
            "orientation": "horizontal",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "textMode": "value_and_name",
        },
        "targets": [
            {
                "expr": f'llm_subscription_renew_seconds{{provider="{provider}"}} / 86400',
                "legendFormat": "天后续费",
                "refId": "A",
            },
            {
                "expr": f'llm_subscription_status{{provider="{provider}"}}',
                "legendFormat": "{{tier}} {{status}}",
                "refId": "B",
            },
            {
                "expr": f'llm_subscription_auto_renew{{provider="{provider}"}}',
                "legendFormat": "自动续费",
                "refId": "C",
            },
        ],
    }


# ─── Layout ─────────────────────────────────────────────────────────
# The dashboard is a vertical stack of bands. Each band holds panels side
# by side; the generator lays every band out on the 24-column grid, so
# deleting a panel shifts everything below it up instead of leaving a
# hole. Band membership is by panel id, so the order in the JSON file
# does not matter.

# Panels that must not be rendered.
#
# The opencode_go quota panels (gauges, reset counters, timeseries) are
# gone because the provider is disabled — see OPENCODE_GO_ENABLED in
# .env. Its status panel (id 2) was removed by hand in the Grafana UI as
# well, so opencode_go no longer appears anywhere on the dashboard; put
# 2 back in this set to bring its status panel (and the "已停用" mapping
# that goes with it) back.
#
# 309 (kimi monthly data source), 310 (kimi booster spend) and 401 (the
# opencode_go section header) were also removed by hand in the Grafana UI;
# 500/501 were the "已停用" notes that used to stand in for the missing
# opencode_go panels.
REMOVED_IDS = {2, 12, 203, 204, 205, 303, 304, 305, 309, 310, 401, 500, 501}

# The GLM panels are rebuilt from scratch on every run, so they are
# dropped from the source before rebuilding — otherwise each run would
# append another copy.
GLM_ID_BASE = 600
GLM_IDS = set(range(GLM_ID_BASE, GLM_ID_BASE + 100))

# The GLM status panels live inside the collapsed Status row; their ids
# sit after the GLM quota panels (600 + 13 for two accounts).
GLM_STATUS_ID_BASE = GLM_ID_BASE + 13

# The ChatGPT panels are also rebuilt from scratch on every run so the
# generator stays idempotent.
CHATGPT_ID_BASE = 700
CHATGPT_IDS = set(range(CHATGPT_ID_BASE, CHATGPT_ID_BASE + 100))


def band_width(count: int) -> int:
    """Width of each panel in a band of `count` panels filling the grid."""
    return COLS // count


def build() -> dict:
    with DASHBOARD.open(encoding="utf-8") as fh:
        dash = json.load(fh)

    # Start from a clean slate: drop the panels that must not exist and
    # the GLM panels, which are rebuilt below. Reading them back in would
    # duplicate them on every run — the generator has to be idempotent,
    # because its output is also its input.
    #
    # The panels of a collapsed row live inside that row's own "panels"
    # list, so they have to be collected from there too — otherwise the
    # second run would not find them.
    def _keep(pid: int) -> bool:
        return pid not in REMOVED_IDS and pid not in GLM_IDS and pid not in CHATGPT_IDS

    panels = [p for p in dash["panels"] if _keep(p["id"])]
    by_id = {p["id"]: p for p in panels}
    for row in panels:
        for nested in row.get("panels", []):
            if _keep(nested["id"]):
                by_id[nested["id"]] = nested

    # ── 1. GLM panels ───────────────────────────────────────────────
    #
    # Each account is its own provider (currently only glm_max), so each gets
    # its own panels. GLM exposes two token windows — 5h and weekly —
    # and no monthly token pool, so there is no monthly gauge.
    #
    # Two accounts share a row, each owning 12 columns: a 5-hour and a
    # Weekly gauge side by side (6 + 6), with their reset counters
    # underneath. A third account wraps onto the next row.
    next_id = GLM_ID_BASE

    glm_bands: list[list[dict]] = []

    glm_bands.append([header_panel(next_id, "GLM (智谱) Coding Plan", 0, 0)])
    next_id += 1

    # Ids are allocated in two passes so that they stay stable across
    # runs: first every account's gauges and counters, then every
    # account's subscription and timeseries. The bands are grouped by
    # visual row, so the two accounts' gauges sit side by side.
    account_gauges: list[list[dict]] = []
    account_resets: list[list[dict]] = []
    account_subs: list[dict] = []
    account_series: list[dict] = []

    for account in GLM_ACCOUNTS:
        provider = f"glm_{account['name']}"

        account_gauges.append([
            gauge_panel(
                next_id, f"{provider} — 5-hour",
                f'llm_quota_percent{{provider="{provider}",window="5h"}}',
                0, 0, 6, 7,
            ),
            gauge_panel(
                next_id + 1, f"{provider} — Weekly",
                f'llm_quota_percent{{provider="{provider}",window="weekly"}}',
                0, 0, 6, 7,
            ),
        ])
        next_id += 2

        account_resets.append([
            reset_panel(
                next_id, f"{provider} 5-hour reset",
                f'llm_quota_reset_seconds{{provider="{provider}",window="5h"}}',
                0, 0, 6, 3,
            ),
            reset_panel(
                next_id + 1, f"{provider} Weekly reset",
                f'llm_quota_reset_seconds{{provider="{provider}",window="weekly"}}',
                0, 0, 6, 3,
            ),
        ])
        next_id += 2

    for account in GLM_ACCOUNTS:
        provider = f"glm_{account['name']}"

        account_subs.append(
            subscription_panel(
                next_id, f"{provider} — 订阅", provider, 0, 0, 12, 4,
            )
        )
        next_id += 1

        account_series.append(
            timeseries_panel(
                next_id, f"{provider} — Quota usage (%)",
                f'llm_quota_percent{{provider="{provider}"}}',
                "{{window}}", 0, 0, 12, 9,
            )
        )
        next_id += 1

    # Group the accounts into rows of two. The gauges and the reset
    # counters form one band each; the subscription and the usage curve
    # are placed further down, next to the other providers' curves.
    rows = [
        list(range(i, min(i + 2, len(GLM_ACCOUNTS))))
        for i in range(0, len(GLM_ACCOUNTS), 2)
    ]
    for idx in rows:
        glm_bands.append([p for i in idx for p in account_gauges[i]])
        glm_bands.append([p for i in idx for p in account_resets[i]])

    glm_subs = [account_subs[i] for idx in rows for i in idx]
    glm_series = [account_series[i] for idx in rows for i in idx]

    # ── 2. ChatGPT panels ───────────────────────────────────────────
    #
    # ChatGPT exposes only two rate-limit windows — 5h and weekly — and
    # no monthly token pool (credits are pay-as-you-go balance, not a
    # quota window), so there is deliberately no monthly gauge/reset.
    # The status card (703) lives in the collapsed Status row and the
    # usage curve (706) lives in the shared Quota % curve row, so the
    # provider block itself holds only gauges and reset counters.
    provider = "chatgpt"
    chatgpt_series = timeseries_panel(
        706, f"{provider} — Quota usage (%)",
        f'llm_quota_percent{{provider="{provider}"}}',
        "{{window}}", 0, 0, 24, 8,
    )
    chatgpt_bands = [
        [header_panel(700, "ChatGPT (OpenAI)", 0, 0)],
        [
            gauge_panel(
                701, f"{provider} — 5-hour",
                f'llm_quota_percent{{provider="{provider}",window="5h"}}',
                0, 0, 12, 7,
            ),
            gauge_panel(
                702, f"{provider} — Weekly",
                f'llm_quota_percent{{provider="{provider}",window="weekly"}}',
                0, 0, 12, 7,
            ),
        ],
        [
            reset_panel(
                704, f"{provider} 5-hour reset",
                f'llm_quota_reset_seconds{{provider="{provider}",window="5h"}}',
                0, 0, 12, 3,
            ),
            reset_panel(
                705, f"{provider} Weekly reset",
                f'llm_quota_reset_seconds{{provider="{provider}",window="weekly"}}',
                0, 0, 12, 3,
            ),
        ],
    ]

    # ── 4. Lay the bands out on the 24-column grid ─────────────────
    # Each band is one horizontal strip; the y of every band is derived
    # from the bands above it, so removing a panel closes the gap
    # instead of leaving a hole.
    #
    # The order below is the order the panels appear in the UI: the
    # provider gauges first, then the GLM block, then one row per
    # provider for the usage curves.
    out_panels: list[dict] = []
    y = 0

    def place(band: list[dict], width: int | None = None,
              height: int | None = None) -> None:
        if not band:
            return
        nonlocal y
        x = 0
        for p in band:
            gp = p["gridPos"]
            if width is not None:
                gp["w"] = width
            if height is not None:
                gp["h"] = height
            gp["x"] = x
            gp["y"] = y
            x += gp["w"]
        out_panels.extend(band)
        y += max(p["gridPos"]["h"] for p in band)

    # Minimaxi and Kimi Code legacy reset cards carried the same broken
    # `duration_min` unit; rebuild them with the shared single-value
    # X天Y小时Z分 / X小时Y分 / X分钟 format while keeping their ids and slots.
    legacy_resets = [
        (300, "minimaxi", "5h", "5-hour"),
        (301, "minimaxi", "weekly", "Weekly"),
        (302, "minimaxi", "monthly", "Monthly"),
        (306, "kimi_code", "5h", "5-hour"),
        (307, "kimi_code", "weekly", "Weekly"),
        (308, "kimi_code", "monthly", "Monthly"),
    ]
    for pid, prov, win, label in legacy_resets:
        by_id[pid] = reset_panel(
            pid, f"{prov} {label} reset",
            f'llm_quota_reset_seconds{{provider="{prov}",window="{win}"}}',
            0, 0, by_id[pid]["gridPos"]["w"], by_id[pid]["gridPos"]["h"],
        )

    # The provider quota gauges.
    place([by_id[103]], 24)                   # row: per-provider quota %
    place([by_id[400]], 24)                   # minimaxi header
    place([by_id[200], by_id[201], by_id[202]], 8)
    place([by_id[300], by_id[301], by_id[302]], 8)
    place([by_id[402]], 24)                   # kimi_code header
    place([by_id[206], by_id[207], by_id[208]], 8)
    place([by_id[306], by_id[307], by_id[308]], 8)

    def _place_in_band(band: list[dict], start_x: int, col_w: int, band_y: int) -> int:
        """Place `band` horizontally inside [start_x, start_x + col_w) at band_y.

        Returns the vertical space consumed by the band.
        """
        if not band:
            return 0
        base, extra = divmod(col_w, len(band))
        x = start_x
        for i, p in enumerate(band):
            w = base + (1 if i < extra else 0)
            p["gridPos"].update({"x": x, "y": band_y, "w": w})
            x += w
        out_panels.extend(band)
        return max(p["gridPos"]["h"] for p in band)

    def place_side_by_side(left_bands: list[list[dict]], right_bands: list[list[dict]],
                          left_w: int = 12, right_w: int = 12) -> None:
        """Stack left_bands in [0, left_w) and right_bands in [left_w, left_w + right_w).

        Band i on both sides shares the same top y; the next pair of bands
        starts below the taller one of the two.
        """
        nonlocal y
        left_y = right_y = y
        for i in range(max(len(left_bands), len(right_bands))):
            lh = _place_in_band(left_bands[i], 0, left_w, left_y) if i < len(left_bands) else 0
            rh = _place_in_band(right_bands[i], left_w, right_w, right_y) if i < len(right_bands) else 0
            step = max(lh, rh)
            left_y += step
            right_y += step
        y = max(left_y, right_y)

    # GLM and ChatGPT quota blocks sit side by side on the same rows: GLM
    # owns the left half (cols 0..11) and ChatGPT the right half (cols 12..23).
    # Each half's title banner takes 12 columns, and its gauges and reset
    # counters are scaled into its 12-column half (w=6 each for 2 windows).
    place_side_by_side(glm_bands, chatgpt_bands, left_w=12, right_w=12)

    # One usage curve per provider, side by side, with the GLM
    # subscriptions above them.
    place([by_id[101]], 24)                   # row: quota % over time
    place(glm_subs, band_width(len(glm_subs)) if glm_subs else None)
    curve_band = [by_id[11], by_id[13], *glm_series, chatgpt_series]
    place(curve_band, band_width(len(curve_band)), 8)

    # ── 5. The Status row ──────────────────────────────────────────
    # The row is collapsed, so its panels live in the row's own "panels"
    # list rather than at the top level — that is how Grafana stores a
    # collapsed row.
    status_row = by_id[100]
    status_row["gridPos"]["x"] = 0
    status_row["gridPos"]["w"] = 24
    status_row["gridPos"]["h"] = 1
    status_row["gridPos"]["y"] = y
    status_row["title"] = "📊 Status"
    status_row["collapsed"] = True

    # The provider status panels continue the row: minimaxi, kimi_code,
    # one per GLM account, and ChatGPT. The meta panels follow.
    status_band = [
        by_id[1], by_id[3],
        *[
            status_panel(
                GLM_STATUS_ID_BASE + i, f"glm_{a['name']} — status",
                f"glm_{a['name']}", 0, 0, 4, 4,
            )
            for i, a in enumerate(GLM_ACCOUNTS)
        ],
        status_panel(703, f"{provider} — status", provider, 0, 0, 4, 4),
    ]

    # The narrow "Active providers" counter leads the row, then the
    # provider statuses, then the two meta panels.
    # Status blocks share the space between the leading counter (2 cols)
    # and the trailing meta blocks (3 + 3 cols), summing to COLS exactly.
    avail = COLS - 2 - 3 - 3
    base, extra = divmod(avail, len(status_band))
    status_widths = [base + (1 if i < extra else 0) for i in range(len(status_band))]

    nested = []
    x = 0
    for p, width in (
        [(by_id[5], 2)]
        + [(p, w) for p, w in zip(status_band, status_widths)]
        + [(by_id[4], 3), (by_id[6], 3)]
    ):
        gp = p["gridPos"]
        gp["w"] = width
        gp["x"] = x
        gp["y"] = 0
        x += width
        nested.append(p)

    status_row["panels"] = nested
    out_panels.append(status_row)

    dash["panels"] = out_panels
    return dash


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="fail if the committed dashboard differs from the generated one")
    args = ap.parse_args()

    generated = json.dumps(build(), ensure_ascii=False, indent=2) + "\n"

    if args.check:
        current = DASHBOARD.read_text(encoding="utf-8")
        if current != generated:
            print("dashboard is out of date — run scripts/build_dashboard.py", file=sys.stderr)
            return 1
        print("dashboard is up to date")
        return 0

    DASHBOARD.write_text(generated, encoding="utf-8")
    print(f"wrote {DASHBOARD}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
