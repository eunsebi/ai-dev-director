"""Refresh NAS subscription evidence using the already signed-in CLIs."""

import fcntl
import json
import os
import select
import subprocess
import time
from pathlib import Path

from core import subscription_limits as limits
from core.apps_mac_exchange import write_json
from core.env_utils import get_sanitized_env

CLI = Path("/opt/cli/node_modules/.bin")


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
                        return message["result"]
                if not select.select([proc.stdout], [], [], max(0, until - time.monotonic()))[0]:
                    break
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk or len(pending) + len(chunk) > 1024 * 1024:
                    break
                pending += chunk
            raise ValueError("Codex limits response missing")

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
    return {"status": "rejected" if rejected else "allowed", "checked_at": now, "windows": windows}


def claude_probe_due(entry, now):
    last = max(entry.get("checked_at") or 0, entry.get("error_at") or 0)
    if now - last < 600:
        return False
    for window in entry.get("windows", []):
        cap = {"5시간": 90, "주간": 85}.get(window.get("label"))
        used, reset = window.get("used_percent"), window.get("resets_at")
        if (cap is not None and type(reset) in (int, float) and reset > now
                and (window.get("status") == "rejected" or type(used) in (int, float) and used >= cap)):
            return False
    return True


def refresh(path, probe_claude=False):
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            codex = codex_windows(codex_account(CLI / "codex"), time.time())
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            codex = {"error": "Codex 사용량 미확인"}
        claude = limits.claude_limits(0)
        caps = {"5시간": 90, "주간": 85}
        codex_windows_by_label = {window["label"]: window for window in codex.get("windows", [])}
        codex_clear = codex.get("status") == "allowed" and all(
            0 <= codex_windows_by_label.get(label, {}).get("used_percent", 100) < cap
            and codex_windows_by_label[label]["resets_at"] > time.time() for label, cap in caps.items()
        )
        if probe_claude and codex_clear and claude_probe_due(claude, time.time()):
            limits._probe_claude(CLI / "claude")
            claude = limits.claude_limits(0)
        snapshot = {"now": time.time(), "providers": {"ANTHROPIC": claude, "OPENAI": codex}}
        write_json(path, snapshot)
        return snapshot
