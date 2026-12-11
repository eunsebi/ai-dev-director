"""Read-only copy of the 8081 console for the NAS Apps Director, used for missions and time-limited previews.

console_tick.py starts it (compose.console.yaml) for an active job or an admin preview.
Automatic sessions exit after the mission lock has been free for a few minutes or after
a hard cap. Previews use a fixed deadline even when there is no mission. It serves the console files and the GET views the stage polls.
Every other request is refused: the admin page buttons stay the only way to act. Data and runs
are mounted read-only, the login home is not mounted, and every string that leaves is masked.
Reached only through the PaperCode admin proxy on an internal Docker network (no published port).
"""

import fcntl
import json
import os
import re
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

PORT = int(os.environ.get("DIRECTOR_CONSOLE_PORT", "8081"))
IDLE_EXIT = int(os.environ.get("DIRECTOR_CONSOLE_IDLE", "180"))
FORCED_UNTIL = int(os.environ.get("DIRECTOR_CONSOLE_FORCED_UNTIL", "0"))
MAX_AGE = int(os.environ.get("DIRECTOR_CONSOLE_MAX", str(8 * 3600)))
LOCK = Path(os.environ.get("DIRECTOR_CONSOLE_LOCK") or ROOT / "data" / "operator.lock")
STATIC = {"/": "index.html", "/console.js": "console.js", "/console.css": "console.css",
          "/stage.css": "stage.css", "/trinity.js": "trinity.js", "/stage.js": "stage.js"}
OWN = {"/readonly.js": "readonly.js", "/readonly.css": "readonly.css"}
TYPES = {"html": "text/html", "js": "text/javascript", "css": "text/css"}

SECRET = re.compile(
    r"(?i)(sk-[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9]{8,}|github_pat_[a-z0-9_]{8,}|xox[a-z]-[a-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{12,}|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]*|bearer\s+\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|(?:token|secret|password|passwd|api[_-]?key|authorization|cookie|csrf)[\"']?\s*[=:]\s*[\"']?(?:bearer\s+)?[^\s\"',}]+)")
ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|(?:/mnt|/Users|/home|/root)/[^\s\"']*")


def mask(value):
    """Mask secrets and host addresses in every string of a JSON value (keys included)."""
    if isinstance(value, str):
        return ADDRESS.sub("[경로]", SECRET.sub("[가림]", value))
    if isinstance(value, list):
        return [mask(v) for v in value]
    if isinstance(value, dict):
        return {mask(k): mask(v) for k, v in value.items() if not re.search(r"(?i)csrf|token|secret", str(k))}
    return value


_connect = sqlite3.connect


def readonly_connect(database, *args, **kwargs):
    """Open Director's SQLite files immutable: no lock files, no writes on the read-only mount."""
    if isinstance(database, (str, os.PathLike)) and str(database) != ":memory:" and not str(database).startswith("file:"):
        database, kwargs["uri"] = Path(database).resolve().as_uri() + "?immutable=1", True
    return _connect(database, *args, **kwargs)


def mission_running():
    """True while apps.py holds the operator lock (another container, same host file)."""
    try:
        with open(LOCK, "rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def views():
    """GET path -> function(query) returning a JSON-able value. Failures become empty panels."""
    import dashboard_server as d
    from core.subscription_limits import external_apps_snapshot
    from core.role_settings import current

    first = lambda q, key: (q.get(key) or [""])[0][:80]

    def result(q):
        run_id = first(q, "run_id")
        if not run_id:
            return {"error": "run_id required"}
        payload = d._result_manager().summary(run_id, with_diffs=True)
        payload["preconditions"] = {"ok": False, "blocks": ["읽기 전용 콘솔"]}
        return payload

    def approval(q):
        run_id = first(q, "run_id")
        run = d.StateMachine().get_run(run_id) if run_id else None
        if not run:
            return {"required": False, "run_id": run_id}
        trans = d.StateMachine().get_transitions(run_id)
        info = d.approval_info(run_id, run["current_state"], (trans[-1]["details"] or "") if trans else "")
        return dict(info, readonly=True)

    def status(_):
        payload = d.cached_status_payload()
        return dict(payload, readonly=True) if isinstance(payload, dict) else payload

    return {
        "/status": status,
        "/ops/activity": lambda q: d.build_activity_payload(),
        "/ops/digest": lambda q: d.build_digest_payload(),
        "/ops/replay": lambda q: d.build_replay_payload(first(q, "mission_id")),
        "/research": lambda q: d.build_research_status_payload(session_id=first(q, "session_id") or None),
        "/result": result,
        "/run/approval": approval,
        "/run/inspect": lambda q: d.inspect_run(first(q, "run_id")),
        "/ops/limits": lambda q: external_apps_snapshot() or {"providers": {}},
        "/ops/roles": lambda q: {"roles": current(d.load_config()), "csrf": ""},
        "/ops/projects": lambda q: {"projects": [], "current": (d.cached_status_payload() or {}).get("project_path") or ""},
        # Chat, Discord intake and Solomon orders belong to the Mac console; the NAS uses the admin buttons.
        "/chat/messages": lambda q: {"messages": [], "head_busy": False},
        "/chat/history": lambda q: {"messages": [], "projects": []},
        "/ops/intake": lambda q: {"items": [], "projects": {}},
        "/ops/state": lambda q: {"orders": [], "allowed_projects": [], "diagnostics": None, "status": None},
    }


def page(name):
    body = (ROOT / "console" / name).read_text(encoding="utf-8")
    if name == "index.html":
        # Relative asset paths so the page works under the admin proxy prefix; readonly.js goes first.
        body = re.sub(r'(href|src)="/(?=[a-z])', r'\1="./', body)
        body = body.replace("<head>", '<head>\n<link rel="stylesheet" href="./readonly.css">\n'
                            '<script src="./readonly.js"></script>', 1)
    return body.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "director-console"
    sys_version = ""

    def log_message(self, *args):
        pass

    def send(self, code, body, kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, value):
        self.send(code, json.dumps(mask(value), ensure_ascii=False, default=str).encode("utf-8"))

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in STATIC or path in OWN:
            name = STATIC.get(path) or OWN[path]
            body = page(name) if path in STATIC else (Path(__file__).parent / "console" / name).read_bytes()
            return self.send(200, body, TYPES[name.rsplit(".", 1)[1]])
        view = self.server.views.get(path)
        if not view:
            return self.send_json(404, {"error": "읽기 전용 콘솔에 없는 화면입니다."})
        try:
            value = view(parse_qs(urlsplit(self.path).query))
        except Exception:  # noqa: BLE001 - one failing panel stays empty, the page keeps working
            value = {"error": "읽기 전용 콘솔에서 이 칸을 읽지 못했습니다."}
        return self.send_json(200, value)

    def refuse(self):
        self.send_json(405, {"error": "읽기 전용 콘솔입니다. 조작은 관리 화면 버튼으로 하세요."})

    do_POST = do_PUT = do_PATCH = do_DELETE = refuse


def watchdog(server, started):
    idle_since = None
    while True:
        now = time.time()
        if FORCED_UNTIL:
            if now >= FORCED_UNTIL:
                server.shutdown()
                return
            time.sleep(min(30, FORCED_UNTIL - now))
            continue
        time.sleep(30)
        now = time.time()
        if mission_running():
            idle_since = None
        else:
            idle_since = idle_since or now
        if (idle_since and now - idle_since >= IDLE_EXIT) or now - started >= MAX_AGE:
            server.shutdown()
            return


def main():
    sqlite3.connect = readonly_connect  # before Director modules open anything
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    server.views = views()
    threading.Thread(target=watchdog, args=(server, time.time()), daemon=True).start()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
