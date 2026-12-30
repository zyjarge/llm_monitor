#!/usr/bin/env python3
"""
Deploy grafana/dashboards/llm_monitor.json to the Grafana instance.

The repo copy stores a placeholder Prometheus datasource uid; the
deployed instance has its own uid. This script rewrites the datasource
on every panel (and the dashboard itself) to the instance's uid before
uploading, so the panels bind to the right datasource.

Usage:
    python scripts/deploy_dashboard.py \
        --url http://192.168.3.17:3000 \
        --user admin --password admin
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = PROJECT_ROOT / "grafana" / "dashboards" / "llm_monitor.json"


def discover_datasource_uid(client: httpx.Client, url: str, user: str, password: str) -> str:
    """Find the Prometheus datasource uid to bind the panels to.

    Prefer the uid the dashboard is ALREADY using — the instance may
    have several Prometheus datasources (the repo copy, a default one),
    and swapping uids would silently rebind every panel. Fall back to
    the default datasource, then to any Prometheus datasource.
    """
    resp = client.get(f"{url}/api/dashboards/uid/llm-monitor", auth=(user, password))
    if resp.status_code == 200:
        dash = resp.json().get("dashboard") or {}
        ds = dash.get("datasource")
        if isinstance(ds, dict) and ds.get("uid"):
            return ds["uid"]

    resp = client.get(f"{url}/api/datasources", auth=(user, password))
    resp.raise_for_status()
    datasources = resp.json()
    for ds in datasources:
        if ds.get("type") == "prometheus" and ds.get("isDefault"):
            return ds["uid"]
    for ds in datasources:
        if ds.get("type") == "prometheus":
            return ds["uid"]
    raise SystemExit(f"no prometheus datasource found on {url}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://192.168.3.17:3000")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="admin")
    ap.add_argument("--message", default="update: glm accounts + opencode paused")
    args = ap.parse_args()

    url = args.url.rstrip("/")
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))

    with httpx.Client(timeout=30) as client:
        uid = discover_datasource_uid(client, url, args.user, args.password)

        # Rewrite the datasource on the dashboard and on every panel.
        datasource = {"type": "prometheus", "uid": uid}
        dashboard["datasource"] = datasource
        for panel in dashboard.get("panels", []):
            if panel.get("datasource") is not None:
                panel["datasource"] = datasource

        payload = {
            "dashboard": dashboard,
            "overwrite": True,
            "message": args.message,
        }
        resp = client.post(
            f"{url}/api/dashboards/db",
            json=payload,
            auth=(args.user, args.password),
        )
        resp.raise_for_status()
        result = resp.json()

    print(f"deployed: uid={result.get('uid')} id={result.get('id')} "
          f"version={result.get('version')} datasource={uid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
