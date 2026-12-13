"""Bounded, argument-free Mac receiver activity messages."""
import math
import os
import re
import threading
import time
from pathlib import Path

PROGRAMS = frozenset(("mac-test", "xcrun", "xcodebuild", "swift", "swift-test", "swift-build",
                      "swift-frontend", "gradle", "gradlew", "java", "빌드 도구"))
STAGES = frozenset(("setup", "baseline", "changed", "ios_install_build"))
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
MISSION = re.compile(r"MSN-\d{12}-[A-F0-9]{8}")
APP = re.compile(r"[a-z][a-z0-9-]{0,29}")


def identity(manifest):
    stage = manifest.get("stage")
    if stage not in STAGES:
        raise ValueError("not Apps Mac activity")
    scope = manifest.get("scope") or {}
    return dict(request=manifest["request"], stage=stage,
                app=(manifest.get("target") or manifest["changeSummary"].split(" · ", 1)[0])
                    if stage == "setup" else manifest["app"],
                mission=scope.get("mission") or manifest.get("mission"),
                approval=scope.get("approval") or manifest["request"])


def clean(value, manifest):
    fixed = identity(manifest)
    if (not UUID.fullmatch(fixed["request"]) or not UUID.fullmatch(fixed["approval"])
            or not APP.fullmatch(fixed["app"])
            or fixed["mission"] is not None and not MISSION.fullmatch(fixed["mission"])):
        raise ValueError("invalid Mac activity identity")
    status = value.get("status")
    program = value.get("program")
    if status not in ("running", "finished") or not isinstance(program, str) or program not in PROGRAMS:
        raise ValueError("invalid Mac activity state")
    pid, parent = value.get("pid"), value.get("receiver_pid")
    if not all(type(v) is int and 0 < v < 2**31 for v in (pid, parent)):
        raise ValueError("invalid Mac activity PID")
    start, updated = value.get("started_at"), value.get("updated_at")
    if (not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in (start, updated))
            or not start <= updated <= time.time() + 120 or updated - start > 3600):
        raise ValueError("invalid Mac activity time")
    code = value.get("exit_code")
    if status == "running" and code is not None or code is not None and (type(code) is not int or abs(code) > 65535):
        raise ValueError("invalid Mac activity exit code")
    return {**fixed, "status": status, "program": program, "pid": pid, "receiver_pid": parent,
            "started_at": start, "updated_at": updated, "elapsed": int(updated - start), "exit_code": code}


class Activity:
    def __init__(self, manifest, state, send):
        self.manifest, self.send = manifest, send
        self.file = state / (manifest["request"] + ".activity.json")
        self.started = time.time()
        self.pid = os.getpid()
        self.program = "mac-test"
        self.pending = None
        self.worker = None
        self.lock = threading.Lock()

    def record(self, status="running", code=None):
        from core.apps_mac_exchange import write_json

        try:
            row = clean(dict(status=status, program=self.program, pid=self.pid, receiver_pid=os.getpid(),
                             started_at=self.started, updated_at=time.time(), exit_code=code), self.manifest)
            row["command_summary"] = f"{self.program} [인자·경로 가림]"
            write_json(self.file, row)
            with self.lock:
                self.pending = row
                if self.worker is None:
                    self.worker = threading.Thread(target=self.flush, daemon=True)
                    self.worker.start()
        except (OSError, ValueError):
            pass

    def flush(self):
        sent = None
        while True:
            with self.lock:
                row = self.pending
                if row is sent:
                    self.worker = None
                    return
            try:
                self.send({"action": "activity", "request": row["request"],
                           "sourceSha256": self.manifest["sourceSha256"], "activity": row})
            except Exception:
                # Telemetry transport failure never affects a trial.
                pass
            sent = row

    def heartbeat(self, pid, _elapsed):
        import psutil
        try:
            self.pid = pid
            process = psutil.Process(pid)
            for child in [process, *process.children(recursive=True)]:
                name = child.name()
                if name in PROGRAMS:
                    self.pid, self.program = child.pid, name
                    break
        except psutil.Error:
            pass
        self.record()

    def finish(self, code):
        self.record("finished", code)
        with self.lock:
            worker = self.worker
        if worker is not None:
            worker.join(timeout=4.5)
