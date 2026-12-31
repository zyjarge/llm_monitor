"""Tests for scripts/build_dashboard.py — ChatGPT panels, GLM accounts and layout."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_DASHBOARD = REPO_ROOT / "grafana" / "dashboards" / "llm_monitor.json"


@pytest.fixture()
def builder(monkeypatch, tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "build_dashboard", Path(__file__).with_name("build_dashboard.py")
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    seed = tmp_path / "dash.json"
    # Seed with an already-generated output to prove stale chatgpt/glm panels
    # are replaced rather than duplicated on repeated runs.
    seed.write_text(REPO_DASHBOARD.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(mod, "DASHBOARD", seed)
    return mod


def _all_panels(dash: dict) -> list[dict]:
    out: list[dict] = []
    for p in dash["panels"]:
        out.append(p)
        out.extend(p.get("panels", []))
    return out


def test_chatgpt_panels_present_with_5h_weekly_and_no_monthly(builder):
    dash = builder.build()
    by_id = {p["id"]: p for p in _all_panels(dash)}
    chatgpt_panels = [p for p in by_id.values() if "chatgpt" in p.get("title", "").lower()
                      or any('provider="chatgpt"' in t.get("expr", "") for t in p.get("targets", []))]

    exprs = [t.get("expr", "") for p in chatgpt_panels for t in p.get("targets", [])]
    joined = "\n".join(exprs)
    assert 'llm_quota_percent{provider="chatgpt",window="5h"}' in exprs
    assert 'llm_quota_percent{provider="chatgpt",window="weekly"}' in exprs
    assert 'llm_quota_reset_seconds{provider="chatgpt",window="5h"}' in joined
    assert 'llm_quota_reset_seconds{provider="chatgpt",window="weekly"}' in joined
    assert 'llm_scraper_status{provider="chatgpt"}' in exprs
    assert not any('provider="chatgpt"' in e and 'window="monthly"' in e for e in exprs)

    # Inside ChatGPT's half-width (12-col) block, the 5h and weekly gauges
    # sit side by side at 6 columns each.
    gauges = [p for p in chatgpt_panels if p["type"] == "gauge"]
    assert len(gauges) == 2
    for g in gauges:
        assert g["fieldConfig"]["defaults"]["max"] == 100
        assert g["gridPos"]["w"] == 6


def _apply_reset_mappings(panel: dict, seconds: int) -> tuple[str, str]:
    """Simulate convertFieldType(number -> string) + first-match regex mappings.

    Returns `(display_text, result_color)`.
    """
    import re

    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    packed_str = str(10_000_000 + d * 10000 + h * 100 + m)
    assert len(packed_str) == 8
    for mapping in panel["fieldConfig"]["defaults"]["mappings"]:
        assert mapping["type"] == "regex"
        pat = mapping["options"]["pattern"]
        assert pat.startswith("/") and pat.endswith("/")
        match = re.match(pat[1:-1], packed_str)
        if match:
            result = mapping["options"]["result"]
            text = re.sub(
                r"\$(\d+)",
                lambda m: match.group(int(m.group(1))) or "",
                result["text"],
            )
            return text, result["color"]
    raise AssertionError(f"no value mapping matched packed value {packed_str}")


def test_reset_panels_render_one_region_full_remaining_time(builder):
    dash = builder.build()
    assert "duration_min" not in json.dumps(dash)
    resets = [p for p in _all_panels(dash) if p.get("title") == "↻"]
    # minimaxi 3 + kimi_code 3 + glm_max 2 + chatgpt 2
    assert len(resets) == 10
    for r in resets:
        # Single value region: exactly one query and no per-target overrides.
        assert len(r["targets"]) == 1
        assert r["targets"][0]["refId"] == "A"
        assert r.get("fieldConfig", {}).get("overrides", []) == []
        assert r["options"]["textMode"] == "value"
        assert r["options"]["orientation"] != "horizontal"
        assert r["options"]["colorMode"] == "background"
        assert r["fieldConfig"]["defaults"]["thresholds"]["steps"][0]["color"] == "gray"

        # Numeric packing -> convertFieldType -> regex mappings pipeline.
        field_name = r["targets"][0]["legendFormat"]
        assert r["options"]["reduceOptions"]["fields"] == f"/^{field_name}$/"
        conv = r["transformations"]
        assert conv and conv[0]["id"] == "convertFieldType"
        assert conv[0]["options"]["conversions"] == [
            {"targetField": field_name, "destinationType": "string"}
        ]
        expr = r["targets"][0]["expr"]
        assert "10000000" in expr and "86400" in expr and "% 3600" in expr
        assert "clamp_min(" in expr
        assert "llm_quota_reset_seconds{" in expr

        # Formatting + dynamic background color (<1min gray, <1h red, <1d orange, >=1d green).
        assert _apply_reset_mappings(r, 0) == ("0分钟", "gray")
        assert _apply_reset_mappings(r, 59) == ("0分钟", "gray")
        assert _apply_reset_mappings(r, 60) == ("1分钟", "red")
        assert _apply_reset_mappings(r, 5 * 60) == ("5分钟", "red")
        assert _apply_reset_mappings(r, 59 * 60 + 59) == ("59分钟", "red")
        assert _apply_reset_mappings(r, 3600) == ("1小时0分", "orange")
        assert _apply_reset_mappings(r, 5 * 3600 + 10 * 60) == ("5小时10分", "orange")
        assert _apply_reset_mappings(r, 86399) == ("23小时59分", "orange")
        assert _apply_reset_mappings(r, 86400) == ("1天0小时0分", "green")
        assert _apply_reset_mappings(r, 2 * 86400 + 5 * 3600 + 10 * 60) == ("2天5小时10分", "green")
        assert _apply_reset_mappings(r, 123 * 86400 + 4 * 3600 + 7 * 60) == ("123天4小时7分", "green")

        # Exhaustive check over full days/hours/minutes never misclassifies color.
        for minutes in range(0, 3 * 24 * 60 + 1, 1):
            _t, color = _apply_reset_mappings(r, minutes * 60)
            expected = "gray" if minutes < 1 else "red" if minutes < 60 else "orange" if minutes < 1440 else "green"
            assert color == expected, (minutes, _t, color)


def test_chatgpt_status_in_status_row_and_usage_in_quota_section(builder):
    dash = builder.build()
    top = dash["panels"]
    top_by_id = {p["id"]: p for p in top}

    # 1) ChatGPT status lives inside the collapsed Status row (100), not top-level.
    status_row = top_by_id[100]
    status_row_title = status_row["title"]
    assert status_row_title == "📊 Status"
    nested = status_row["panels"]
    chatgpt_status = [p for p in nested if p.get("title") == "chatgpt — status"]
    assert len(chatgpt_status) == 1
    assert chatgpt_status[0]["targets"][0]["expr"] == 'llm_scraper_status{provider="chatgpt"}'
    assert not any(
        t.get("expr") == 'llm_scraper_status{provider="chatgpt"}'
        for p in top for t in p.get("targets", [])
    )

    # 2) ChatGPT quota usage curve lives in the Quota % curve band under row 101.
    quota_row = top_by_id[101]
    assert quota_row["title"].startswith("📈 Quota %")
    curves = [
        p for p in top
        if p["type"] == "timeseries" and p.get("gridPos", {}).get("y", 0) > quota_row["gridPos"]["y"]
        and p.get("gridPos", {}).get("y", 0) < status_row["gridPos"]["y"]
    ]
    curve_titles = {p["title"] for p in curves}
    assert "chatgpt — Quota usage (%)" in curve_titles
    assert len(curves) == 4
    assert {p["gridPos"]["y"] for p in curves} == {curves[0]["gridPos"]["y"]}
    assert sorted(p["gridPos"]["x"] for p in curves) == [0, 6, 12, 18]
    assert all(p["gridPos"]["w"] == 6 for p in curves)

    # 3) GLM and ChatGPT quota blocks share rows: GLM on left 12 cols, ChatGPT
    # on right 12 cols, each with a half-width header, 2 gauges and 2 resets.
    assert top_by_id[600]["gridPos"] == {"x": 0, "y": top_by_id[600]["gridPos"]["y"], "w": 12, "h": 2}
    assert top_by_id[700]["gridPos"] == {"x": 12, "y": top_by_id[600]["gridPos"]["y"], "w": 12, "h": 2}

    header_y = top_by_id[600]["gridPos"]["y"]
    expected_grid = {
        600: (0, header_y, 12), 700: (12, header_y, 12),
        601: (0, header_y + 2, 6), 602: (6, header_y + 2, 6),
        701: (12, header_y + 2, 6), 702: (18, header_y + 2, 6),
        603: (0, header_y + 9, 6), 604: (6, header_y + 9, 6),
        704: (12, header_y + 9, 6), 705: (18, header_y + 9, 6),
    }
    for pid, (x, y, w) in expected_grid.items():
        gp = top_by_id[pid]["gridPos"]
        assert (gp["x"], gp["y"], gp["w"]) == (x, y, w), (pid, gp)

    combined_block = [
        p for p in top
        if header_y <= p["gridPos"]["y"] < quota_row["gridPos"]["y"]
    ]
    assert sorted(p["id"] for p in combined_block) == sorted(expected_grid)


def test_generator_is_idempotent(builder):
    first = builder.build()
    builder.DASHBOARD.write_text(json.dumps(first, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    second = builder.build()
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_grid_has_no_overlap_and_no_out_of_bounds_columns(builder):
    dash = builder.build()
    rects = []
    for p in dash["panels"]:
        gp = p["gridPos"]
        assert gp["x"] >= 0 and gp["w"] > 0
        assert gp["x"] + gp["w"] <= 24, f"panel {p['id']} exceeds 24-col grid: {gp}"
        for other_id, ox, oy, ow, oh in rects:
            overlap_x = gp["x"] < ox + ow and ox < gp["x"] + gp["w"]
            overlap_y = gp["y"] < oy + oh and oy < gp["y"] + gp["h"]
            assert not (overlap_x and overlap_y), f"panel {p['id']} overlaps {other_id}"
        rects.append((p["id"], gp["x"], gp["y"], gp["w"], gp["h"]))

        # Nested panels of a collapsed row live in row-local y coordinates;
        # check their geometry separately from the top-level grid.
        if p.get("panels"):
            nested_rects = []
            for np in p["panels"]:
                ngp = np["gridPos"]
                assert ngp["x"] >= 0 and ngp["w"] > 0 and ngp["x"] + ngp["w"] <= 24
                for oid, ox, oy, ow, oh in nested_rects:
                    overlap_x = ngp["x"] < ox + ow and ox < ngp["x"] + ngp["w"]
                    overlap_y = ngp["y"] < oy + oh and oy < ngp["y"] + ngp["h"]
                    assert not (overlap_x and overlap_y), f"nested {np['id']} overlaps {oid}"
                nested_rects.append((np["id"], ngp["x"], ngp["y"], ngp["w"], ngp["h"]))


def test_decommissioned_glm_account_is_removed_everywhere_and_layout_fills_24(builder):
    # Simulate a dirty seed that still contains glm_pro panels at top level
    # and inside the collapsed Status row.
    seed_dash = json.loads(builder.DASHBOARD.read_text(encoding="utf-8"))
    seed_dash["panels"].append({
        "id": 601, "type": "gauge", "title": "glm_pro — 5-hour",
        "gridPos": {"x": 0, "y": 0, "w": 6, "h": 7},
        "targets": [{"expr": 'llm_quota_percent{provider="glm_pro",window="5h"}', "refId": "A"}],
    })
    for p in seed_dash["panels"]:
        if p.get("id") == 100:
            p["panels"].append({
                "id": 613, "type": "stat", "title": "glm_pro — status",
                "gridPos": {"x": 0, "y": 0, "w": 4, "h": 4},
                "targets": [{"expr": 'llm_scraper_status{provider="glm_pro"}', "refId": "A"}],
            })
    builder.DASHBOARD.write_text(json.dumps(seed_dash, ensure_ascii=False), encoding="utf-8")

    dash = builder.build()
    assert "glm_pro" not in json.dumps(dash, ensure_ascii=False)

    all_panels = _all_panels(dash)
    titles = [p.get("title", "") for p in all_panels]
    assert "glm_max — 5-hour" in titles
    assert "glm_max — Weekly" in titles
    assert "glm_max — 订阅" in titles
    assert "glm_max — status" in titles

    # Every horizontal band of top-level panels (and the Status row's nested
    # panels) must span exactly 24 columns without gaps.
    bands: dict[int, int] = {}
    for p in dash["panels"]:
        gp = p["gridPos"]
        bands[gp["y"]] = bands.get(gp["y"], 0) + gp["w"]
    assert all(total == 24 for total in bands.values()), f"unfilled bands: {bands}"

    for p in dash["panels"]:
        if p.get("panels"):
            assert sum(np["gridPos"]["w"] for np in p["panels"]) == 24
