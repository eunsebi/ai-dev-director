"""Short NAS cron entry point for owner-approved automatic Apps starts.

Off unless CONTROL_DIR/enabled contains "on". Each run remembers what the
pending Apps approval cards show. When the owner has confirmed one of them and
the company is waiting for its start, it runs one Director container, which
checks the queued request against that evidence. The run is detached because
TrueNAS holds a cron job's next run until the current one ends.
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import auto_start
import buttons
import console_tick
import quota_tick

JOB = "apps-director-auto-start"
HELD = 75  # apps.py auto-start: nothing was tried

# One statement, so work state, approval cards and decisions share a snapshot.
EVIDENCE_SQL = """
SELECT json_build_object(
    'work', (""" + quota_tick.WORK_SQL + """),
    'approvals', (SELECT data->'approvals' FROM ops_snapshots
        WHERE kind = 'company' AND source = 'papercode-company'
        ORDER BY received_at DESC LIMIT 1),
    'decisions', (SELECT coalesce(json_agg(json_build_object(
            'approval', payload->>'approval', 'decision', payload->>'decision', 'status', status)), '[]'::json)
        FROM ops_actions
        WHERE kind = 'company_decision' AND status <> 'failed'
          AND requested_at > now() - interval '30 days')
)
"""


def enabled(control):
    try:
        return (control / "enabled").read_text(encoding="utf-8").strip() == "on"
    except (OSError, UnicodeError):
        return False


def _rows(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def pin_pending(control, approvals):
    """Record each Apps card the first time it is seen waiting for a decision."""
    path = control / "auto-start-pins.json"
    try:
        pins = json.loads(path.read_bytes())
    except FileNotFoundError:
        pins = {}
    if not isinstance(pins, dict):
        raise ValueError("invalid approval pin ledger")
    updated = dict(pins)
    for row in approvals:
        aid = row.get("id")
        if (isinstance(aid, str) and auto_start.APPROVAL_ID.fullmatch(aid)
                and row.get("stage") in auto_start.GATES and row.get("status") == "대기"):
            updated.setdefault(aid, auto_start.fingerprint(row))
    if updated != pins:
        staging = path.with_suffix(".tmp")
        staging.write_text(json.dumps(updated), encoding="utf-8")
        os.replace(staging, path)
    return updated


def confirmed(approvals, decisions, development, pins):
    """Cards the owner confirmed, unchanged since pending, whose request awaits a start."""
    waiting = quota_tick.approved_demand([
        row for row in _rows(development)
        if isinstance(row.get("blocked"), str) and "시작 대기" in row["blocked"]
    ])
    result = []
    for row in approvals:
        aid = row.get("id")
        if not isinstance(aid, str) or aid not in waiting or row.get("status") != "확정":
            continue
        made = {(d.get("decision"), d.get("status")) for d in decisions if d.get("approval") == aid}
        if made == {("confirm", "done")} and pins.get(aid) == auto_start.fingerprint(row):
            result.append({key: row.get(key) for key in ("id", "mission", "title", "stage", "detail")})
    return result


def work_state(work):
    if not isinstance(work, dict):
        return {}
    clean = {key: work.get(key) for key in ("checked_at", "generated_at", "received_at", "state", "pending")}
    return dict(clean, active=True)


def detached():
    """True in the background child. The parent returns so cron can finish."""
    if os.fork():
        return False
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    return True


def start(command, control, work, approval):
    """Run the container for one approval and remember that it was used."""
    # Kept here because the company container can write the Director data folder.
    used = control / "attempted"
    if not auto_start.claim(used, approval["id"], {"at": time.time()}):
        return 0
    # The mission runs in the foreground of this process; its record stays in the state directory.
    code = subprocess.run(command, input=json.dumps({"work": work, "approvals": [approval]}).encode(),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    if code == HELD:
        (used / (approval["id"] + ".json")).unlink()
        return 0
    with (control / "runs.log").open("a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%FT%T%z')} {approval['id']} exit={code}\n")
    return code


def tick(private_compose, control, env_file, detach=False):
    if not enabled(control):
        return 0
    with (control / "auto-start-pins.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        raw = quota_tick.read_database(EVIDENCE_SQL)
        if not isinstance(raw, dict) or not isinstance(raw.get("work"), dict):
            raise ValueError("company evidence missing")
        approvals = _rows(raw.get("approvals"))
        # Pins are kept during a running mission too, so a later card is not missed.
        pins = pin_pending(control, approvals)
    work = work_state(raw["work"])
    ready = [row for row in confirmed(approvals, _rows(raw.get("decisions")), raw["work"].get("development"), pins)
             if not (control / "attempted" / (row["id"] + ".json")).exists()]
    if not ready or work.get("state") != "working" or work.get("pending") is not False:
        return 0
    with (control / "auto-start-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if not enabled(control):
            return 0
        files = [quota_tick.HERE / "compose.yaml", quota_tick.HERE / "compose.mac.yaml",
                 quota_tick.HERE / "compose.company.yaml", private_compose]
        command = [*quota_tick.DOCKER, "compose", "--env-file", str(env_file),
                   *[part for path in files for part in ("-f", str(path))],
                   "run", "--rm", "-T", "--interactive", "--name", JOB, "director", "auto-start"]
        approval = min(ready, key=lambda row: row["id"])
        if not detach:
            return start(command, control, work, approval)
        if not detached():
            return 0  # the child keeps the run lock until the mission ends
        try:
            start(command, control, work, approval)
        finally:
            os._exit(0)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("private_compose", type=Path)
    parser.add_argument("control_dir", type=Path)
    parser.add_argument("env_file", type=Path)
    args = parser.parse_args()
    if not all(path.is_absolute() for path in (args.private_compose, args.control_dir, args.env_file)):
        parser.error("use absolute private configuration paths")
    # Admin page buttons first: they work whether or not the automatic start switch is on.
    try:
        buttons.tick(args.private_compose, args.control_dir, args.env_file, detach=True)
        button_failed = False
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        button_failed = True
    # Read-only web console: process manual requests and follow Director jobs.
    try:
        values = buttons.env_values(args.env_file)
        console_tick.tick(args.env_file, args.control_dir, Path(values["APPS_DIRECTOR_HOME"]))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print("console tick failed; will retry on the next tick", file=sys.stderr)
    try:
        code = tick(args.private_compose, args.control_dir, args.env_file, detach=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.exit(1, "auto start tick failed\n")
    if button_failed:
        parser.exit(1, "button tick failed\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
