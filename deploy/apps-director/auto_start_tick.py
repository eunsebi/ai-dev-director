"""Short NAS cron entry point for owner-approved automatic Apps starts.

On by default. CONTROL_DIR/paused stops new launches. Each run remembers what the
pending Apps approval cards show. When the owner has confirmed one of them and
the company is waiting for its start, it runs one Director container, which
checks the queued request against that evidence. A transient systemd worker
keeps the cron process free to handle later console updates.
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import auto_start
import buttons
import console_tick
import quota_tick
import retry_wait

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
            'approval', payload->>'approval', 'decision', payload->>'decision', 'status', status,
            'memo', payload->>'memo', 'body_sha256', payload->>'body_sha256', 'requested_at', extract(epoch FROM requested_at))), '[]'::json)
        FROM ops_actions
        WHERE kind = 'company_decision' AND status <> 'failed'
          AND requested_at > now() - interval '30 days')
)
"""


def paused(control):
    try:
        (control / "paused").lstat()
    except FileNotFoundError:
        return False
    return True


def activation_time(control):
    """Remember the first deployment tick so historical decisions cannot launch."""
    path = control / "auto-start-baseline.json"
    try:
        since = json.loads(path.read_bytes())["since"]
    except FileNotFoundError:
        since = time.time()
        staging = path.with_suffix(".tmp")
        staging.write_text(json.dumps({"since": since}), encoding="utf-8")
        os.replace(staging, path)
    if type(since) not in (int, float) or not 0 < since <= time.time():
        raise ValueError("invalid auto-start baseline")
    return since


def enough_memory():
    try:
        status = Path("/proc/meminfo").read_text(encoding="ascii")
    except OSError:
        return False
    available = re.search(r"^MemAvailable:\s+(\d+)\s+kB$", status, re.M)
    return bool(available and int(available[1]) >= 3 * 1024 * 1024)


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


def confirmed(approvals, decisions, development, pins, activated_at):
    """Only accept a post-cutover decision with a digest of the displayed body."""
    waiting = set()
    for row in _rows(development):
        blocked, history = row.get("blocked"), row.get("history")
        if not isinstance(blocked, str) or not isinstance(history, str) or "시작 대기" not in blocked:
            continue
        demand = re.match(r"^Apps 한도 갱신 대기 \((A-\d{8}-\d{3})\)(?:$| · )", blocked)
        if demand and auto_start.history_lines(demand[1]).intersection(history.split(" / ")):
            waiting.add(demand[1])
    result = []
    for row in approvals:
        aid = row.get("id")
        needed, status = auto_start.required_decision(row.get("stage"))
        if not isinstance(aid, str) or aid not in waiting or row.get("status") != status:
            continue
        # A hold leaves the card open, so it is not a decision about starting.
        made = [d for d in decisions if d.get("approval") == aid and d.get("decision") != "hold"]
        if len(made) != 1 or made[0].get("decision") != needed or made[0].get("status") != "done":
            continue
        sha, requested = made[0].get("body_sha256"), made[0].get("requested_at")
        if (not isinstance(sha, str) or not auto_start.SHA.fullmatch(sha)
                or type(requested) not in (int, float) or not activated_at <= requested <= time.time()
                or aid in pins and pins[aid] != auto_start.fingerprint(row)):
            continue
        card = {key: row.get(key) for key in ("id", "mission", "title", "stage", "detail")}
        change = {"decision": needed, "memo": made[0].get("memo")} if needed != "confirm" else {}
        result.append(dict(card, body_sha256=sha, **change))
    return result


def work_state(work):
    if not isinstance(work, dict):
        return {}
    clean = {key: work.get(key) for key in ("checked_at", "generated_at", "received_at", "state", "pending")}
    return dict(clean, active=True)


def schedule(private_compose, control, env_file):
    # TrueNAS sudo traces subprocesses. A fork outliving its traced parent can
    # lose Docker/Compose before launch. Let systemd own the short-lived worker.
    command = ["sudo", "-n", "/usr/bin/systemd-run",
               "--quiet", "--no-block", "--collect", f"--unit={JOB}-worker",
               f"--uid={os.getuid()}", f"--gid={os.getgid()}",
               sys.executable, str(Path(__file__).resolve()),
               str(private_compose), str(control), str(env_file), "--launch-only"]
    return subprocess.run(command, stdin=subprocess.DEVNULL).returncode


def start(command, control, work, approval):
    """Run the container for one approval and remember that it was used."""
    # Kept here because the company container can write the Director data folder.
    if paused(control) or not enough_memory():
        return 0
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


def project_ready(state, approval):
    title = approval.get("title")
    if not isinstance(title, str):
        return False
    found = re.match(r"\[([a-z][a-z0-9-]{0,29})\] ", title)
    if not found or auto_start.title_label(approval.get("stage"), found[1], title) is None:
        return False
    app = found[1]
    try:
        entry = json.loads((state / "data/projects.json").read_bytes())[app]
    except (OSError, ValueError, TypeError, KeyError):
        return False
    path = state / "projects" / app
    return (isinstance(entry, dict) and entry.get("path") == f"/projects/{app}"
            and path.is_dir() and not path.is_symlink() and auto_start.verification_ready(entry, mac=True))


def scoped_resume(state):
    """Discover one blocked Apps mission with a completed, scope-bound Mac request."""
    if state is None:
        return None
    for path in sorted((state / "data/missions").glob("MSN-*.json")):
        try:
            mission = json.loads(path.read_bytes())
            reason = mission.get("blocked_reason") or ""
            match = re.search(r"([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})", reason)
            source = mission.get("source", "")
            if (mission.get("status") != "BLOCKED" or not mission.get("apps_mac_wait")
                    or not isinstance(source, str) or not source.startswith("apps:") or not match or mission.get("mission_id") != path.stem):
                continue
            request = match[1]
            folder = state / "mac-mailbox" / request
            item = json.loads((folder / "request.json").read_bytes())
            result = json.loads((folder / "result.json").read_bytes())
            if (item.get("request") == result.get("request") == request
                    and result.get("sourceSha256") == item.get("sourceSha256")
                    and result.get("status") in ("passed", "failed", "timeout")
                    and (((item.get("scope") or {}).get("mission") == path.stem and item.get("app") == source[5:])
                         or (item.get("stage") == "setup" and item.get("mission") == path.stem
                             and item.get("target") == source[5:] and result["status"] == "passed"))):
                return path.stem, request
        except (OSError, ValueError, TypeError):
            continue
    return None


def due_limit_resume(state, now):
    if state is None:
        return None
    for path in sorted((state / "data/missions").glob("MSN-*.json")):
        if not buttons.MISSION_ID.fullmatch(path.stem):
            continue
        mission = buttons.load(path)
        if not isinstance(mission, dict) or mission.get("mission_id") != path.stem:
            continue
        wait = mission.get("limit_wait")
        if (mission.get("status") != "BLOCKED" or mission.get("stop_requested")
                or mission.get("apps_mac_wait") or not isinstance(wait, dict)
                or wait.get("auto_resume") is not True
                or not re.fullmatch(r"apps:[a-z][a-z0-9-]{0,29}", str(mission.get("source", "")))
                or not str(mission.get("blocked_reason") or "").startswith("USAGE_LIMIT")):
            continue
        after = wait.get("resume_after")
        if type(after) in (int, float) and 0 < after <= now:
            if wait.get("reason_code") is not None:
                # Approved retry (retry_wait.py): only after the reset, inside the approval, and only when a
                # reading taken after the reset shows no hold. Nothing is started before that.
                if wait.get("reason_code") not in (retry_wait.FIVE_HOUR, retry_wait.RECHECK):
                    continue
                try:
                    since = wait["resets_at"] if wait["reason_code"] == retry_wait.FIVE_HOUR else wait["since"]
                    if not since < now < wait["approval_expires_at"]:
                        continue
                    snapshot = buttons.load(state / "phase3-limits/snapshot.json") or {}
                    if (any(snapshot["providers"][p]["checked_at"] <= since for p in ("OPENAI", "ANTHROPIC"))
                            or retry_wait.waiting(snapshot, now, wait["approval_expires_at"])):
                        continue
                except (ValueError, TypeError, KeyError):
                    continue
            return path.stem
    return None


def resume_limit(command, control, state):
    if not enough_memory():
        return 0
    with (control / "button-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        mission = due_limit_resume(state, time.time())
        if mission is None:
            return 0
        code = subprocess.run([*command, "resume", mission, "--automatic"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        if code == HELD:
            return 0
        with (control / "runs.log").open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%FT%T%z')} Limit resume {mission} exit={code}\n")
        return code


def resume_scoped(command, control, mission, request):
    used = control / "resumed-mac"
    if not enough_memory() or not auto_start.claim(used, request, {"mission": mission, "at": time.time()}):
        return 0
    code = subprocess.run([*command, "resume", mission, "--automatic"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    if code == HELD:
        (used / (request + ".json")).unlink()
        return 0
    with (control / "runs.log").open("a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%FT%T%z')} Mac resume {mission} {request} exit={code}\n")
    return code


def tick(private_compose, control, env_file, delegate=False, state=None):
    if paused(control):
        return 0
    control.mkdir(mode=0o700, exist_ok=True)
    with (control / "auto-start-pins.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        activated_at = activation_time(control)
        raw = quota_tick.read_database(EVIDENCE_SQL)
        if not isinstance(raw, dict) or not isinstance(raw.get("work"), dict):
            raise ValueError("company evidence missing")
        approvals = _rows(raw.get("approvals"))
        # Pins are kept during a running mission too, so a later card is not missed.
        pins = pin_pending(control, approvals)
    work = work_state(raw["work"])
    ready = [row for row in confirmed(approvals, _rows(raw.get("decisions")),
                                     raw["work"].get("development"), pins, activated_at)
             if not (control / "attempted" / (row["id"] + ".json")).exists()
             and (row["stage"] not in auto_start.RESERVE_STAGES or (control / auto_start.RESERVE_FLAG).is_file())
             and (state is None or project_ready(state, row))]
    resume = scoped_resume(state)
    if resume and (control / "resumed-mac" / (resume[1] + ".json")).exists():
        resume = None
    limit_resume = due_limit_resume(state, time.time())
    if not (ready or resume or limit_resume) or work.get("state") != "working" or work.get("pending") is not False:
        return 0
    with (control / "auto-start-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        if paused(control):
            return 0
        if not delegate:
            files = [quota_tick.HERE / "compose.yaml", quota_tick.HERE / "compose.mac.yaml",
                     quota_tick.HERE / "compose.company.yaml", private_compose]
            command = [*quota_tick.DOCKER, "compose", "--env-file", str(env_file),
                       *[part for path in files for part in ("-f", str(path))],
                       "run", "--rm", "-T", "--interactive", "--name", JOB, "director"]
            if resume:
                return resume_scoped(command, control, *resume)
            if limit_resume:
                return resume_limit(command, control, state)
            command.append("auto-start")
            approval = min(ready, key=lambda row: row["id"])
            return start(command, control, work, approval)
    # Release the probe lock before the transient worker attempts to acquire it.
    return schedule(private_compose, control, env_file)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("private_compose", type=Path)
    parser.add_argument("control_dir", type=Path)
    parser.add_argument("env_file", type=Path)
    parser.add_argument("--launch-only", action="store_true")
    args = parser.parse_args()
    if not all(path.is_absolute() for path in (args.private_compose, args.control_dir, args.env_file)):
        parser.error("use absolute private configuration paths")
    args.control_dir.mkdir(mode=0o700, exist_ok=True)
    try:
        values = buttons.env_values(args.env_file)
        state = Path(values["APPS_DIRECTOR_HOME"])
        if not state.is_absolute():
            raise ValueError("APPS_DIRECTOR_HOME must be absolute")
    except (OSError, ValueError, KeyError):
        parser.exit(1, "auto start environment invalid\n")
    if not args.launch_only:
        # Approved Apps retries: record the usage wait (reason, AI, reset, next resume) in the mission and
        # tell the owner once when no automatic resume follows (weekly 85%+, approval ended first).
        try:
            retry_wait.reconcile(state, args.control_dir, buttons.load(state / "phase3-limits/snapshot.json"),
                                 time.time(), values.get("APPS_RETRY_ALERT_SCRIPT"))
            retry_wait.notify_renewals(state, args.control_dir, values.get("APPS_RETRY_ALERT_SCRIPT"))
        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
            print("Apps quota reconciliation deferred", file=sys.stderr)
    button_failed = False
    if not args.launch_only:
        # The pause only affects new automatic launches.
        try:
            buttons.tick(args.private_compose, args.control_dir, args.env_file, detach=True)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            button_failed = True
        try:
            console_tick.tick(args.env_file, args.control_dir, state)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            print("console tick failed; will retry on the next tick", file=sys.stderr)
    try:
        code = tick(args.private_compose, args.control_dir, args.env_file,
                    delegate=not args.launch_only, state=state)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        parser.exit(1, "auto start tick failed\n")
    if button_failed:
        parser.exit(1, "button tick failed\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
