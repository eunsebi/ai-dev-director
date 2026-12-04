"""Forced SSH command that serves numeric quota data from a fixed file only."""

import argparse
import json
import os
import time
from pathlib import Path

from core.subscription_limits import read_apps_snapshot

SSH_COMMAND = "apps-limits-v1"
STATES = ("allowed", "allowed_warning", "rejected")
WINDOWS = {"5시간": "five_hour", "주간": "seven_day"}


def quota_view(path, now):
    snapshot = read_apps_snapshot(path, 900)
    providers = {}
    for name in ("ANTHROPIC", "OPENAI"):
        entry = snapshot["providers"].get(name)
        if not isinstance(entry, dict):
            continue
        checked = entry.get("checked_at")
        status = entry.get("status")
        if type(checked) not in (int, float) or not 0 <= now - checked <= 3600 or status not in STATES:
            continue
        windows = {}
        raw_windows = entry.get("windows")
        for window in raw_windows if isinstance(raw_windows, list) else []:
            if not isinstance(window, dict):
                continue
            label = window.get("label")
            if not isinstance(label, str) or label not in WINDOWS:
                continue
            pct, reset = window.get("used_percent"), window.get("resets_at")
            if type(pct) not in (float, int) or not 0 <= pct <= 100:
                continue
            if type(reset) not in (float, int) or not now < reset < now + 90 * 86400:
                continue
            state = window.get("status")
            windows[label] = {"key": WINDOWS[label], "label": label, "used_percent": pct,
                              "resets_at": reset, "status": state if state in STATES else None}
        if status == "rejected" or (not entry.get("error") and windows.keys() == WINDOWS.keys()):
            providers[name] = {"status": status, "windows": list(windows.values()), "checked_at": checked}
    return {"now": snapshot["now"], "providers": providers}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    if os.environ.get("SSH_ORIGINAL_COMMAND") != SSH_COMMAND:
        parser.exit(2, "read-only quota command required\n")
    print(json.dumps(quota_view(args.snapshot, time.time()), ensure_ascii=False))


if __name__ == "__main__":
    main()
