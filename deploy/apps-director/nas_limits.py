"""Refresh NAS subscription evidence using the already signed-in CLIs."""

import fcntl
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from core import subscription_limits as limits
from core.apps_mac_exchange import write_json
from core.env_utils import get_sanitized_env

CLI = Path("/opt/cli/node_modules/.bin")
MIN_PROBE_INTERVAL = 1800
DAILY_PROBE_LIMIT = 48
WORK_MAX_AGE = 900
if __package__:
    from .apps_caps import CAPS
else:
    from apps_caps import CAPS
# Antigravity has its own home, mounted into the quota service only, so Apps builders never see that Google login.
AGY_HOME = Path("/agy")
AGY_TIMEOUT = 10
SHARED_NAMES = (("ANTHROPIC", "Claude"), ("OPENAI", "Codex"), ("GOOGLE", "Antigravity"))


class CodexQuotaError(ValueError):
    pass


def codex_rpc_error(error):
    message = str(error.get("message", "")).lower() if isinstance(error, dict) else ""
    if re.search(r"auth|not logged|login|unauthor|token|401|403|sign in|invalid.grant", message):
        if re.search(r"expired|revoked|already used|invalid.grant", message):
            return "auth-expired"
        return "authentication"
    if re.search(r"timeout|timed out|deadline", message):
        return "timeout"
    return "response-format"


def codex_account(executable):
    with subprocess.Popen([executable, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=get_sanitized_env()) as proc:
        pending = b""
        until = time.monotonic() + 20

        def send(message):
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            proc.stdin.flush()

        def response(reply_id):
            nonlocal pending
            while time.monotonic() < until:
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and message.get("id") == reply_id:
                        if "error" in message:
                            raise CodexQuotaError(codex_rpc_error(message["error"]))
                        if not isinstance(message.get("result"), dict):
                            raise CodexQuotaError("response-format")
                        return message["result"]
                if not select.select([proc.stdout], [], [], max(0, until - time.monotonic()))[0]:
                    raise CodexQuotaError("timeout")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk or len(pending) + len(chunk) > 1024 * 1024:
                    break
                pending += chunk
            raise CodexQuotaError("timeout" if time.monotonic() >= until else "response-format")

        try:
            send({"method": "initialize", "id": 1,
                  "params": {"clientInfo": {"name": "apps_director", "version": "1.0.0"}}})
            response(1)
            send({"method": "initialized"})
            send({"method": "account/rateLimits/read", "id": 2})
            return response(2)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()


def codex_windows(response, now):
    view = (response.get("rateLimitsByLimitId") or {}).get("codex") or response["rateLimits"]
    if view.get("limitId") not in (None, "codex"):
        raise ValueError("unexpected Codex limit bucket")
    windows = []
    for key in ("primary", "secondary"):
        window = view.get(key)
        if not isinstance(window, dict):
            continue
        minutes, used, reset = (window.get(k) for k in ("windowDurationMins", "usedPercent", "resetsAt"))
        if minutes in (300, 10080) and type(used) in (int, float) and type(reset) in (int, float):
            windows.append({"key": key, "label": "5시간" if minutes == 300 else "주간",
                            "used_percent": used, "resets_at": reset})
    rejected = bool(response.get("rateLimitReachedType") or view.get("rateLimitReachedType"))
    if not rejected and {w["label"] for w in windows} != {"5시간", "주간"}:
        raise CodexQuotaError("response-format")
    return {"status": "rejected" if rejected else "allowed", "checked_at": now, "windows": windows}


def claude_probe_due(entry, now):
    last = max(entry.get("checked_at") or 0, entry.get("error_at") or 0)
    # A free reading of an idle window has no reset time, which the gates need. Only a model call opens that window,
    # so the free reading's age must not postpone it. The probe ledger still spaces and caps the paid calls.
    idle = entry.get("source") == "usage" and any(w.get("resets_at") is None for w in entry.get("windows", []))
    if not idle and now - last < MIN_PROBE_INTERVAL:
        return False
    has_current_window = False
    for window in entry.get("windows", []):
        cap = CAPS.get(window.get("label"))
        used, reset = window.get("used_percent"), window.get("resets_at")
        current = cap is not None and type(reset) in (int, float) and reset > now
        has_current_window |= current
        if current and (window.get("status") == "rejected" or type(used) in (int, float) and used >= cap):
            return False
    if entry.get("status") == "rejected" and (has_current_window or not entry.get("windows")):
        return False
    return True


def work_permission(work, now):
    if not isinstance(work, dict):
        return "unknown-work-state"
    if work.get("active") is False:
        return "idle"
    if work.get("active") is not True:
        return "unknown-work-state"
    if "active_until" in work and (type(work["active_until"]) not in (float, int)
                                  or not 0 < work["active_until"] - now <= 43200):
        return "idle"
    for key in ("checked_at", "generated_at", "received_at"):
        at = work.get(key)
        age = 120 if key == "checked_at" else WORK_MAX_AGE
        if type(at) not in (int, float) or not 0 <= now - at <= age:
            return "unknown-work-state"
    if work.get("state") not in ("working", "vacation", "finishing") or type(work.get("pending")) is not bool:
        return "unknown-work-state"
    if work["state"] != "working" or work["pending"]:
        return "leave-or-pending"
    return None


def run_claude_probe(ledger, now):
    with closing(sqlite3.connect(ledger, timeout=2)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS quota_probe (
            started_at REAL PRIMARY KEY, status TEXT NOT NULL, usage_json TEXT)""")
        last, daily = db.execute(
            "SELECT MAX(started_at), COUNT(CASE WHEN started_at > ? THEN 1 END) FROM quota_probe",
            (now - 86400,),
        ).fetchone()
        if (last is not None and now - last < MIN_PROBE_INTERVAL) or daily >= DAILY_PROBE_LIMIT:
            return "probe-budget"
        with db:
            db.execute("INSERT INTO quota_probe VALUES (?, ?, NULL)", (now, "started"))
        result = limits._probe_claude(CLI / "claude", timeout=55)
        with db:
            db.execute("UPDATE quota_probe SET status=?, usage_json=? WHERE started_at=?",
                       (result["status"], json.dumps(result["usage"]) if result["usage"] is not None else None, now))
        return result["status"]


def antigravity_usage(state):
    """Weekly buckets from the local `/usage` command. None when not installed, not signed in or unreadable."""
    executable, stopped = AGY_HOME / ".local/bin/agy", state / "agy-disabled"
    if not executable.is_file() or stopped.exists():
        return None
    env = dict(get_sanitized_env(), HOME=str(AGY_HOME), TZ="UTC",
               AGY_CLI_FORCE_FILE_TOKEN_STORAGE="true", AGY_CLI_DISABLE_AUTO_UPDATE="true")
    try:
        out = subprocess.run([str(executable), "-p", "/usage", "--output-format", "json", "--mode", "plan"],
                             cwd=str(AGY_HOME), env=env, capture_output=True, text=True, timeout=AGY_TIMEOUT,
                             stdin=subprocess.DEVNULL)
        tokens = json.loads(out.stdout)["usage"]["total_tokens"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    if tokens != 0:
        # `/usage` reached a model: stop instead of spending quota every few minutes. Remove the file to retry.
        stopped.write_text("/usage used model tokens\n", encoding="utf-8")
        return None
    parsed = limits.parse_agy_usage(out.stdout)
    if not parsed:
        return None
    full = all(window["status"] == "rejected" for window in parsed["windows"])
    return dict(parsed, status="rejected" if full else "allowed", checked_at=time.time())


def iso(at):
    if type(at) not in (int, float):
        return None
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def usage_row(name, entry):
    checked, status = entry.get("checked_at"), entry.get("status")
    windows = [{"label": w["label"], "pct": w["used_percent"], "resets": iso(w.get("resets_at")),
                "status": w.get("status")}
               for w in entry.get("windows", []) if type(w.get("used_percent")) in (int, float)]
    if not iso(checked) or not (windows or status == "rejected"):
        return None
    return {"name": name, "status": status, "checked_at": iso(checked), "windows": windows}


def publish_usage(state, providers):
    """Numbers only, for the management home on this NAS. A provider without a new reading keeps its last one."""
    folder = state / "share"
    folder.mkdir(exist_ok=True)
    folder.chmod(0o755)
    target = folder / "usage.json"
    try:
        rows = {row["name"]: row for row in json.loads(target.read_bytes())["limits"]}
    except (OSError, ValueError, KeyError, TypeError):
        rows = {}
    for key, name in SHARED_NAMES:
        row = usage_row(name, providers.get(key) or {})
        if row and row["checked_at"] >= rows.get(name, {}).get("checked_at", ""):
            rows[name] = row
    staging = folder / "usage.tmp"
    staging.write_text(json.dumps({"limits": [rows[n] for _, n in SHARED_NAMES if n in rows]},
                                  ensure_ascii=False), encoding="utf-8")
    staging.chmod(0o644)
    os.replace(staging, target)


def share(state, providers):
    try:
        publish_usage(state, providers)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("usage share failed", file=sys.stderr)


def refresh(path, probe_claude=False, work=None):
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            codex = codex_windows(codex_account(CLI / "codex"), time.time())
        except CodexQuotaError as exc:
            codex = {"error": "Codex 사용량 미확인", "error_type": str(exc)}
        except OSError:
            codex = {"error": "Codex 사용량 미확인", "error_type": "unavailable"}
        except (ValueError, KeyError, TypeError, AttributeError):
            codex = {"error": "Codex 사용량 미확인", "error_type": "response-format"}
        limits.refresh_claude_usage(CLI / "claude")
        claude = limits.claude_limits(0)
        now = time.time()
        codex_windows_by_label = {window["label"]: window for window in codex.get("windows", [])}
        codex_clear = codex.get("status") == "allowed" and all(
            0 <= codex_windows_by_label.get(label, {}).get("used_percent", 100) < cap
            and codex_windows_by_label[label]["resets_at"] > now for label, cap in CAPS.items()
        )
        decision = "passive"
        if probe_claude:
            decision = work_permission(work, now)
            if not decision and not codex_clear:
                decision = "codex-limit-or-unknown"
            if not decision and not claude_probe_due(claude, now):
                decision = "claude-limit-or-cooldown"
            if not decision:
                try:
                    decision = run_claude_probe(path.with_name("quota-probes.sqlite3"), now)
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                    decision = "probe-record-error"
                claude = limits.claude_limits(0)
        snapshot = {"now": time.time(), "providers": {"ANTHROPIC": claude, "OPENAI": codex},
                    "claude_probe": decision}
        write_json(path, snapshot)
        # The gating snapshot is already saved. Antigravity is display only and never enters it.
        share(path.parent, snapshot["providers"])
        if decision not in ("ok", "error"):  # a paid probe already used most of the tick's time budget
            antigravity = antigravity_usage(path.parent)
            if antigravity:
                share(path.parent, {"GOOGLE": antigravity})
        return snapshot
