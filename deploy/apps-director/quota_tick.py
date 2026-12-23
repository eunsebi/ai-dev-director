"""Short NAS cron entry point. It passes only distilled work state to quota."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
JOB = "apps-director-quota-tick"
DOCKER = ["sudo", "-n", "docker"]

# One statement, one database snapshot. A vacation request arriving after the
# company snapshot (or still pending) makes the snapshot unsafe for a probe.
WORK_SQL = """
WITH latest AS (
    SELECT generated_at, received_at, data
    FROM ops_snapshots
    WHERE kind = 'company' AND source = 'papercode-company'
    ORDER BY received_at DESC LIMIT 1
), divisions_state AS (
    SELECT division->>'id' AS id, division->>'state' AS state
    FROM latest, LATERAL jsonb_array_elements(
      CASE WHEN jsonb_typeof(data #> '{vacation,divisions}') = 'array'
      THEN data #> '{vacation,divisions}' ELSE '[]'::jsonb END
    ) AS divisions(division)
    WHERE division->>'id' IN ('apps', 'pictures')
), pending_vacation AS (
    SELECT payload->>'division' AS id
    FROM ops_actions, latest
    WHERE kind = 'company_vacation' AND payload->>'division' IN ('apps', 'pictures', 'all')
      AND (status IN ('queued', 'running') OR requested_at > latest.generated_at
           OR finished_at > latest.generated_at)
)
SELECT json_build_object(
    'checked_at', extract(epoch FROM statement_timestamp()),
    'generated_at', extract(epoch FROM latest.generated_at),
    'received_at', extract(epoch FROM latest.received_at),
    'state', (SELECT CASE WHEN count(*) = 1 THEN min(state) END FROM divisions_state WHERE id = 'apps'),
    'development', latest.data #> '{app_team,development}',
    'pending', EXISTS (SELECT FROM pending_vacation WHERE id IN ('apps', 'all')),
    'pictures_state', (SELECT CASE WHEN count(*) = 1 THEN min(state) END FROM divisions_state WHERE id = 'pictures'),
    'pictures_pending', EXISTS (SELECT FROM pending_vacation WHERE id IN ('pictures', 'all')),
    'pictures_wait', latest.data->>'pictures_quota_wait'
) FROM latest
"""


def approved_demand(rows):
    if not isinstance(rows, list):
        return set()
    approvals = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        blocked = row.get("blocked")
        if not isinstance(blocked, str) or not isinstance(row.get("history"), str):
            continue
        match = re.match(r"^Apps 한도 갱신 대기 \((A-\d{8}-\d{3})\)(?:$| · )", blocked)
        if match:
            approval = match[1]
            lines = [f"{stage}: {approval} · 확정" for stage in ("A4 PRD 착수", "A4 중간 시연", "A4 초기 시안")]
            lines.append(f"A5 최종 완성: {approval} · 수정 요청")
            if any(line in lines for line in row["history"].split(" / ")):
                approvals.add(approval)
    return approvals


def automatic_window(path, approvals, now):
    """Only current demand uses a window, and it never extends its original deadline."""
    try:
        leases = json.loads(path.read_bytes())
    except FileNotFoundError:
        leases = {}
    if not isinstance(leases, dict) or any(type(until) is not int for until in leases.values()):
        raise ValueError("invalid automatic window ledger")
    deadline = max((leases[approval] for approval in approvals & leases.keys()
                    if 0 < leases[approval] - now <= 43200), default=int(now) + 43200)
    updated = dict(leases)
    for approval in approvals:
        updated.setdefault(approval, deadline)
    if updated != leases:
        staging = path.with_suffix(".tmp")
        staging.write_text(json.dumps(updated), encoding="utf-8")
        os.replace(staging, path)
    return max((updated[approval] for approval in approvals
                if 0 < updated[approval] - now <= 43200), default=0)


def read_database(sql):
    """Run one fixed statement against the PaperCode database, read-only."""
    result = subprocess.run(
        [*DOCKER, "exec", "--env", "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000",
         "papercode-postgres", "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "pc_owner",
         "-d", "papercode", "-Atc", "BEGIN READ ONLY; SET LOCAL ROLE pc_admin;" + sql + "; COMMIT;"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=True,
    )
    return json.loads(result.stdout)


def read_work_state(active_until, auto=False):
    if not auto:
        try:
            until = int(active_until.read_text(encoding="utf-8").strip())
            if not 0 < until - time.time() <= 43200:
                return {"active": False}
        except (OSError, ValueError):
            return {"active": False}
    try:
        raw = read_database(WORK_SQL)
        if not isinstance(raw, dict):
            return {}
        clean = {key: raw[key] if type(raw.get(key)) in (int, float) else None
                 for key in ("checked_at", "generated_at", "received_at")}
        clean["state"] = raw["state"] if raw.get("state") in ("working", "vacation", "finishing") else None
        clean["pending"] = raw["pending"] if type(raw.get("pending")) is bool else None
        if auto:
            now = time.time()
            fresh = all(clean[key] is not None and 0 <= now - clean[key] <= max_age
                        for key, max_age in (("checked_at", 120), ("generated_at", 900), ("received_at", 900)))
            if not fresh:
                return dict(clean, active=False)
            approvals = approved_demand(raw.get("development")) if (
                clean["state"] == "working" and clean["pending"] is False
            ) else set()
            pictures = raw.get("pictures_wait")
            if (raw.get("pictures_state") == "working" and raw.get("pictures_pending") is False
                    and isinstance(pictures, str) and re.fullmatch(r"(?:A-\d{8}-\d{3}|(?:NEXT|S5)-C-\d{3})", pictures)):
                approvals.add("pictures:" + pictures)
            if not approvals:
                return dict(clean, active=False)
            until = automatic_window(active_until.with_name("work-windows.json"),
                                     approvals, now)
            return dict(clean, state="working", pending=False, active=bool(until), active_until=until)
        return dict(clean, active=bool(until), active_until=until)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def tick(private_compose, active_until, env_file, auto=False):
    with active_until.with_name("quota-cron.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        work = read_work_state(active_until, auto=True) if auto else read_work_state(active_until)
        command = [*DOCKER, "compose", "--env-file", str(env_file), "-f", str(HERE / "compose.yaml"),
                   "-f", str(HERE / "compose.company.yaml"), "-f", str(private_compose),
                   "run", "--rm", "-T", "--interactive", "--name", JOB, "quota", "refresh-limits", "--probe-claude"]
        try:
            result = subprocess.run(command, input=json.dumps(work).encode(), stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=105)
            return result.returncode
        except subprocess.TimeoutExpired:
            subprocess.run([*DOCKER, "stop", "--time", "3", JOB], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10, check=False)
            print("quota tick timed out", file=sys.stderr)
            return 1


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("private_compose", type=Path)
    parser.add_argument("active_until", type=Path)
    parser.add_argument("env_file", type=Path)
    parser.add_argument("--auto", action="store_true", help="open a bounded window for eligible company work")
    args = parser.parse_args()
    if not all(path.is_absolute() for path in (args.private_compose, args.active_until, args.env_file)):
        parser.error("use absolute private configuration paths")
    try:
        return tick(args.private_compose, args.active_until, args.env_file, args.auto)
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, "quota tick failed\n")


if __name__ == "__main__":
    raise SystemExit(main())
