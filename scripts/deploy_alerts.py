#!/usr/bin/env python3
"""
Deploy the Grafana alert rules to the Grafana instance.

The instance provisions alerting from FILES in
/etc/grafana/provisioning/alerting/, so this script writes the `groups:`
section of docs/alerting/full.yml to the live rules.yaml and triggers a
provisioning reload — it does NOT use the alert-rules API.

(Using the API would be wrong here: Grafana's file provisioner marks its
rules with provenance 'file', and the API refuses to delete them
("cannot delete with provided provenance 'api', needs 'file'"). A rule
removed from the file therefore lingers — the generator keeps it,
paused, instead.)

Usage:
    python scripts/deploy_alerts.py \
        --url http://192.168.3.17:3000 --user admin --password admin \
        --target /opt/grafana/provisioning/alerting/rules.yaml
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

import httpx
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE = PROJECT_ROOT / "docs" / "alerting" / "full.yml"
DEFAULT_TARGET = Path("/opt/grafana/provisioning/alerting/rules.yaml")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://192.168.3.17:3000")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="admin")
    ap.add_argument("--target", default=str(DEFAULT_TARGET),
                    help="the live rules.yaml to write")
    ap.add_argument("--dry-run", action="store_true",
                    help="validate and print, but do not write or reload")
    args = ap.parse_args()

    text = SOURCE.read_text(encoding="utf-8")
    match = re.search(r"^groups:\n.*", text, re.S | re.M)
    if not match:
        print("no groups section in the source file", file=sys.stderr)
        return 1
    groups = match.group(0)

    # Validate before touching the live file: every rule needs a title, a
    # folder, and the A → B → C pipeline that Grafana's file provisioner
    # requires. A rule missing any of these fails the whole reload.
    doc = yaml.safe_load(groups)
    rules = doc["groups"][0]["rules"]
    for rule in rules:
        assert rule.get("title"), f"{rule.get('uid')} has no title"
        assert rule.get("folderUID"), f"{rule.get('uid')} has no folderUID"
        refs = {d["refId"] for d in rule["data"]}
        assert refs == {"A", "B", "C"}, f"{rule['uid']} has refs {refs}"
        assert rule["condition"] == "C", f"{rule['uid']} condition is not C"
    print(f"validated {len(rules)} rules")

    if args.dry_run:
        print(groups)
        return 0

    target = Path(args.target)
    if target.exists():
        shutil.copy(target, target.with_suffix(".yaml.bak"))

    # The live file keeps the `apiVersion: 1` header the provisioner expects.
    target.write_text("apiVersion: 1\n\n" + groups, encoding="utf-8")
    print(f"wrote {target}")

    with httpx.Client(timeout=30) as client:
        resp = client.post(
            f"{args.url.rstrip('/')}/api/admin/provisioning/alerting/reload",
            auth=(args.user, args.password),
        )
        resp.raise_for_status()
        print(f"reload: {resp.json()}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
