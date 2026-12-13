"""Admin page buttons for the NAS Apps Director, run from the short auto-start cron.

The PaperCode admin app only records a request (ops_actions apps_director_start
or apps_director_resume). This step, on the NAS host, takes one request when
the owner's approval, the usage limits and the idle state allow it, runs one
`compose run --rm director start-intake|resume` container, and writes a small
status snapshot (requests, missions, recent log lines) for the admin page.
No long-running process, no Docker access for the admin app. Standard library only.
"""

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import quota_tick

JOB = "apps-director-button"
OTHER_JOBS = ("apps-director-auto-start", JOB)
RUNNER = "nas-apps-director"
CONSOLE = "apps-director-console"
KINDS = {"apps_director_start": "start-intake", "apps_director_resume": "resume"}
REQUEST_ID = re.compile(r"REQ-\d{14}-[a-f0-9]{6}")
MISSION_ID = re.compile(r"MSN-\d{12}-[0-9A-F]{8}")
APPROVAL_ID = re.compile(r"A-\d{8}-\d{3}")
ACTION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Same policy module in host scripts and the Director container.
if __package__:
    from .apps_caps import CAPS
else:
    from apps_caps import CAPS
LIMITS_MAX_AGE = 900
CONFIRM_SECONDS = 90
SNAPSHOT_EVERY = 240
LOG_LINES = 20

PEEK_SQL = """
SELECT coalesce(json_agg(json_build_object('id', a.id, 'kind', a.kind, 'payload', a.payload,
    'confirmed', EXISTS (SELECT FROM ops_actions d WHERE d.kind = 'company_decision'
        AND d.payload->>'approval' = a.payload->>'approval'
        AND d.payload->>'decision' = 'confirm' AND d.status = 'done')) ORDER BY a.requested_at), '[]'::json)
FROM (SELECT * FROM ops_actions WHERE status = 'queued'
      AND kind IN ('apps_director_start', 'apps_director_resume') ORDER BY requested_at LIMIT 1) a
"""

SECRET = re.compile(
    r"(?i)(sk-[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9]{8,}|xox[a-z]-[a-z0-9-]{8,}|bearer\s+\S+"
    r"|(?:token|secret|password|passwd|api[_-]?key)\s*[=:]\s*\S+|[a-f0-9]{32,}|[a-z0-9+/_-]{40,}={0,2})")
ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|(?:/mnt|/Users|/home|/root)/\S*")


def clean(text, limit):
    text = SECRET.sub("[가림]", str(text or ""))
    text = ADDRESS.sub("[경로]", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text)
    return text[:limit]


def env_values(env_file):
    values = {}
    for line in Path(env_file).read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and re.fullmatch(r"[A-Z_][A-Z0-9_]*", key.strip()):
            values[key.strip()] = value.strip().strip('"')
    return values


def write_database(sql):
    """Run one statement as the ingest role (status columns of ops_actions, ops_snapshots)."""
    result = subprocess.run(
        [*quota_tick.DOCKER, "exec", "-i", "--env", "PGOPTIONS=-c statement_timeout=5000",
         "papercode-postgres", "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "pc_owner",
         "-d", "papercode", "-At", "-f", "-"],
        input=("BEGIN; SET LOCAL ROLE pc_ingest;\n" + sql + ";\nCOMMIT;\n").encode(),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=True,
    )
    return result.stdout.decode().strip()


def literal(text):
    """A dollar-quoted SQL literal whose tag cannot occur in the text."""
    tag = "q" + secrets.token_hex(6)
    return f"${tag}${text}${tag}$"


def finish(action_id, ok, summary):
    if not ACTION_ID.fullmatch(action_id):
        raise ValueError("invalid action id")
    write_database(
        f"UPDATE ops_actions SET status = '{'done' if ok else 'failed'}', finished_at = now(), "
        f"summary = {literal(clean(summary, 200))} WHERE id = '{action_id}' AND status = 'running'")


def claim(action_id):
    if not ACTION_ID.fullmatch(action_id):
        raise ValueError("invalid action id")
    return write_database(
        f"UPDATE ops_actions SET status = 'running', claimed_at = now(), runner = '{RUNNER}' "
        f"WHERE id = '{action_id}' AND status = 'queued' RETURNING id") == action_id


def load(path):
    try:
        value = json.loads(Path(path).read_bytes())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def container_names():
    result = subprocess.run([*quota_tick.DOCKER, "ps", "--format", "{{.Names}}"], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=10, check=True)
    return set(result.stdout.decode().split())


def containers_running(names=None):
    return bool((container_names() if names is None else names) & set(OTHER_JOBS))


def limits_reason(snapshot_path, now=None):
    """None when every reported window is under the button caps and the record is fresh."""
    now = time.time() if now is None else now
    data = load(snapshot_path)
    if not data or type(data.get("now")) not in (int, float) or not 0 <= now - data["now"] <= LIMITS_MAX_AGE:
        return "한도 기록 없음·오래됨"
    providers = data.get("providers")
    if not isinstance(providers, dict) or not providers:
        return "한도 기록 없음·오래됨"
    for provider in providers.values():
        for window in (provider or {}).get("windows") or []:
            cap = CAPS.get(window.get("label"))
            used = window.get("used_percent")
            if cap is not None and (type(used) not in (int, float) or used >= cap):
                return f"한도 대기({window.get('label')} {used}% ≥ {cap}%)"
    return None


def mission_view(mission, busy):
    status = str(mission.get("status") or "")
    reason = str(mission.get("blocked_reason") or "")
    wait = ("mac" if mission.get("apps_mac_wait") else
            "limit" if mission.get("limit_wait") or reason.startswith("USAGE_LIMIT") else None)
    return {
        "id": mission.get("mission_id"), "project": Path(str(mission.get("project_path") or "")).name,
        "status": status, "request_id": mission.get("request_id"), "created_at": mission.get("created_at"),
        "updated_at": mission.get("updated_at"), "blocked_reason": clean(reason, 200) or None, "wait": wait,
        # Same rule as apps.py run_or_resume; a RUNNING record without a container is a stopped run.
        "resumable": not busy and ((status == "BLOCKED" and wait is not None) or status == "RUNNING"),
    }


def intake_view(item):
    request = str(item.get("request") or "")
    match = re.match(r"\[(A-\d{8}-\d{3})\] ", request)
    body = request[match.end():] if match else request
    first = next((line.strip(" #-") for line in body.splitlines() if line.strip(" #-")), "")
    return {
        "id": item.get("id"), "project": item.get("project"), "approval": match[1] if match else None,
        "status": item.get("status"), "received_at": item.get("received_at"), "mission_id": item.get("mission_id"),
        "summary": clean(first, 120), "auto_start": bool(item.get("auto_start")),
    }


def run_dir(home, mission_id):
    """The run folder shares the mission's timestamp (MSN-<ts>-… ↔ RUN-<ts>-…)."""
    stamp = mission_id.split("-")[1]
    found = sorted((home / "runs").glob(f"RUN-{stamp}-*"))
    return found[-1] if found else None


def tail(path, count):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 64 * 1024))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return [clean(line, 240) for line in lines[-count:]]


def collect(home, busy, console=False):
    intakes = [load(path) for path in sorted((home / "data/intake").glob("REQ-*.json"), reverse=True)[:30]]
    missions = [load(path) for path in (home / "data/missions").glob("MSN-*.json")]
    missions = sorted((m for m in missions if m and MISSION_ID.fullmatch(str(m.get("mission_id")))),
                      key=lambda m: str(m.get("created_at")), reverse=True)[:30]
    log = None
    if missions:
        latest = missions[0]["mission_id"]
        folder = run_dir(home, latest)
        log = {"mission_id": latest, "run_id": folder.name if folder else None,
               "lines": tail(folder / "logs/run.log", LOG_LINES) if folder else []}
    return {
        "busy": busy,
        # Read-only web console (console_tick.py): the admin page links to it only while it is up.
        "console": console,
        "intakes": [intake_view(i) for i in intakes
                    if i and REQUEST_ID.fullmatch(str(i.get("id"))) and i.get("from") == "paperCode Apps"],
        "missions": [mission_view(m, busy) for m in missions],
        "log": log,
    }


def publish(control, home, busy, force=False, console=None):
    """Write the status snapshot when it changed or every few minutes (the page treats 10 minutes as stale)."""
    data = collect(home, busy, CONSOLE in container_names() if console is None else console)
    policy = load(control / "console-policy.json") or {}
    data["console_forced_until"] = policy.get("until") if data["console"] else None
    body = json.dumps(data, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(body.encode()).hexdigest()
    mark = control / "button-snapshot.sha256"
    try:
        same = mark.read_text() == digest and time.time() - mark.stat().st_mtime < SNAPSHOT_EVERY
    except OSError:
        same = False
    if same and not force:
        return False
    write_database(
        "INSERT INTO ops_snapshots (kind, source, generated_at, received_at, data) "
        f"VALUES ('apps_director', '{RUNNER}', now(), now(), {literal(body)}::jsonb) "
        "ON CONFLICT (kind) DO UPDATE SET source = EXCLUDED.source, generated_at = EXCLUDED.generated_at, "
        "received_at = EXCLUDED.received_at, data = EXCLUDED.data")
    mark.write_text(digest)
    return True


def check(action, home, limits_path):
    """(hold, reason): hold keeps the request queued for the next tick; otherwise reason fails it."""
    kind, payload = action.get("kind"), action.get("payload") or {}
    target = str(payload.get("target") or "")
    if kind == "apps_director_start":
        if not REQUEST_ID.fullmatch(target):
            return False, "잘못된 접수 번호"
        item = load(home / "data/intake" / (target + ".json"))
        if not item or item.get("from") != "paperCode Apps":
            return False, "등록된 Apps 접수가 아님"
        if item.get("status") != "waiting":
            return False, f"시작 대기 상태가 아님({clean(item.get('status'), 20)})"
        approval = intake_view(item)["approval"]
        if not approval or approval != payload.get("approval") or action.get("confirmed") is not True:
            return False, "대표 확정된 결재와 이어진 접수가 아님"
    elif kind == "apps_director_resume":
        if not MISSION_ID.fullmatch(target):
            return False, "잘못된 미션 번호"
        mission = load(home / "data/missions" / (target + ".json"))
        if not mission or not mission_view(mission, False)["resumable"]:
            return False, "재개할 수 있는 미션이 아님"
    else:
        return False, "알 수 없는 요청"
    reason = limits_reason(limits_path)
    return (True, reason) if reason else (False, None)


def started(kind, target, home, before):
    """True once Director has visibly taken the request."""
    if kind == "apps_director_start":
        item = load(home / "data/intake" / (target + ".json")) or {}
        return item.get("status") != "waiting", item.get("mission_id")
    mission = load(home / "data/missions" / (target + ".json")) or {}
    return mission.get("updated_at") != before, target


def execute(command, kind, target, action_id, home, control):
    """Run one container. The request is settled once Director has taken it or the run ended."""
    before = (load(home / "data/missions" / (target + ".json")) or {}).get("updated_at")
    with (control / "button-last.log").open("wb") as output:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
    settled, deadline = False, time.time() + CONFIRM_SECONDS
    while process.poll() is None and time.time() < deadline:
        ok, mission = started(kind, target, home, before)
        if ok:
            finish(action_id, True, f"NAS 실행 시작 · {mission or target}")
            settled = True
            break
        time.sleep(3)
    if not settled and process.poll() is None:
        finish(action_id, True, f"NAS 실행 중 · {target}")
        settled = True
    code = process.wait()
    if not settled:
        ok, mission = started(kind, target, home, before)
        finish(action_id, ok, f"NAS 실행 끝(종료 {code}) · {mission or target}" if ok else f"NAS 실행 실패(종료 {code})")
    with (control / "runs.log").open("a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%FT%T%z')} button {kind} {target} exit={code}\n")
    return code


def detached():
    if os.fork():
        return False
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    return True


def tick(private_compose, control, env_file, detach=False):
    """One pass: publish status, then take at most one queued button request."""
    values = env_values(env_file)
    home = Path(values["APPS_DIRECTOR_HOME"])
    limits_path = Path(values["APPS_DIRECTOR_COMPANY_LIMITS_DIR"]) / "snapshot.json"
    control.mkdir(mode=0o700, exist_ok=True)
    with (control / "button-run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A button run is still going: keep the page fresh, take nothing new.
            publish(control, home, True)
            return 0
        names = container_names()
        busy = containers_running(names)
        publish(control, home, busy, console=CONSOLE in names)
        actions = quota_tick.read_database(PEEK_SQL)
        if busy or not isinstance(actions, list) or not actions or not isinstance(actions[0], dict):
            return 0
        action = actions[0]
        action_id = str(action.get("id"))
        hold, reason = check(action, home, limits_path)
        if hold:
            return 0  # stays queued; the page shows the request as waiting
        if not claim(action_id):
            return 0
        if reason:
            finish(action_id, False, reason)
            return 0
        target = action["payload"]["target"]
        files = [quota_tick.HERE / "compose.yaml", quota_tick.HERE / "compose.mac.yaml",
                 quota_tick.HERE / "compose.company.yaml", private_compose]
        command = [*quota_tick.DOCKER, "compose", "--env-file", str(env_file),
                   *[part for path in files for part in ("-f", str(path))],
                   "run", "--rm", "-T", "--name", JOB, "director", KINDS[action["kind"]], target]
        if detach and not detached():
            return 0  # the child keeps the button lock until the container ends
        try:
            try:
                execute(command, action["kind"], target, action_id, home, control)
            except (OSError, ValueError, subprocess.SubprocessError):
                try:
                    finish(action_id, False, "NAS 실행 오류")
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
            try:
                publish(control, home, False, force=True)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        finally:
            if detach:
                os._exit(0)
    return 0
