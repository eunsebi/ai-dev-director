"""Where an Apps worker runs. The setting `runner` picks one; nothing else in a run depends on the choice.

direct  a git worktree and a detached process, so no other application has to be open (default)
orca    the same worker inside an Orca terminal

Every runner starts core/apps_worker.py, which holds the lock and the permission limits. A new way of running
(for example Paseo) is one more class with branch, remove, stop and launch, added to RUNNERS.
"""

import fcntl
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

from core.apps_mac_exchange import read_json, write_json

WORKER = Path(__file__).with_name("apps_worker.py")


def awake():
    """Seconds this Mac has been running since it started. Time asleep or switched off is not in it."""
    return time.clock_gettime(time.CLOCK_UPTIME_RAW) if hasattr(time, "CLOCK_UPTIME_RAW") else time.monotonic()


def boot():
    """Changes on every restart of the computer."""
    linux = Path("/proc/sys/kernel/random/boot_id")
    if linux.exists():
        return linux.read_text().strip()
    return subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], capture_output=True, text=True, timeout=20, check=True).stdout.strip()


def processes(*columns):
    done = subprocess.run(["/bin/ps", "-axww", "-o", ",".join(f"{name}=" for name in columns)], capture_output=True, text=True, timeout=20,
                          env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"}, errors="replace")
    return [line.split(None, len(columns) - 1) for line in done.stdout.splitlines() if line.strip()]


def receiver():
    """launchd names the running job in its environment. Empty when started by hand."""
    name = os.environ.get("XPC_SERVICE_NAME", "")
    return name if re.fullmatch(r"[A-Za-z0-9._-]{3,120}", name) and not name.startswith("application.") else ""


def repo_git(folder, *args):
    return subprocess.run(["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args], cwd=folder,
                          capture_output=True, text=True, timeout=120)


# Which model does what: `high` plans, lays the skeleton and reviews the whole app once; `light` does the rest and moves
# up after it failed. The setting `models` changes either level per AI; a flat {ai: {...}} applies to both.
MODELS = {"high": {"claude": {"model": "opus"}, "codex": {"effort": "high"}},
          "light": {"claude": {"model": "sonnet"}, "codex": {"effort": "medium"}}}


def levels(models):
    models = models or {}
    if not models.keys() & MODELS.keys():
        models = {level: models for level in MODELS}
    return {level: {**rows, **models.get(level, {})} for level, rows in MODELS.items()}


class Workers:
    """What every runner shares: the job file, the lock that shows a worker lives, and its end note."""

    def __init__(self, state, models=None):
        self.state, self.models = Path(state), levels(models)

    def available(self):
        return True

    def add(self, path):
        pass

    def file(self, path, kind):
        folder = self.state / "apps-dev" / "workers"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return folder / f"{hashlib.sha256(str(path).encode()).hexdigest()[:20]}.{kind}"

    def working(self, path):
        """The worker holds this lock for exactly as long as it lives (core/apps_worker.py)."""
        with open(self.file(path, "lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            self.reap(path)
        return False

    def reap(self, path):
        """A worker that was force-killed leaves its AI running without a lock. End it before anyone else starts."""
        note = self.file(path, "ai")
        if not note.exists():
            return
        row = read_json(note)
        group = row["group"]
        if row["boot"] == boot():
            members = [p for p in processes("pid", "pgid", "lstart") if p[1] == str(group)]
            # A leader with another start time is a new process that got the same number.
            if members and all(" ".join(born.split()) == row["born"] for pid, _, born in members if pid == str(group)):
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(group, sig)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(1)
        note.unlink(missing_ok=True)

    def ended(self, path, nonce):
        """How this worker ended, or None when it left no note (still starting, or killed)."""
        note = self.file(path, f"{nonce}.end")
        return read_json(note) if note.exists() else None

    def halt(self, path, nonce):
        """Ask the worker to end between two commands."""
        self.file(path, f"{nonce}.stop").touch(mode=0o600)

    def job(self, agent, path, prompt, nonce, answer, level):
        """Write what the worker must do and return the command that starts it."""
        job = self.file(path, "job")
        for old in job.parent.glob(f"{job.stem}.*"):
            if old.suffix in (".end", ".stop"):
                old.unlink()
        write_json(job, {"agent": agent, "path": str(path), "prompt": prompt, "signal": str(answer), "lock": str(self.file(path, "lock")),
                         "stop": str(self.file(path, f"{nonce}.stop")), "ended": str(self.file(path, f"{nonce}.end")),
                         "ai": str(self.file(path, "ai")), "receiver": receiver(), **self.models[level].get(agent, {})})
        return [sys.executable, str(WORKER), str(job)]


class Direct(Workers):
    """No application in between. A worker has its own session, so it lives on when the receiver ends."""

    def branch(self, path, name):
        folder = path.parent / ".worktrees" / name
        folder.parent.mkdir(mode=0o700, exist_ok=True)
        repo_git(path, "worktree", "prune")  # a folder that was removed by hand must not block its branch
        exists = repo_git(path, "rev-parse", "-q", "--verify", f"refs/heads/{name}").returncode == 0
        repo_git(path, "worktree", "add", "-q", *([str(folder), name] if exists else ["-b", name, str(folder), "main"]))

    def remove(self, path):
        """Never forced: a folder with files nobody committed stays. The branch stays for the merge record."""
        common = repo_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        if common:
            repo_git(Path(common).parent, "worktree", "remove", str(path))

    def stop(self, path):
        job = str(self.file(path, "job"))
        for pid, command in processes("pid", "command"):
            if "apps_worker.py" in command and command.endswith(job):
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        self.working(path)  # also ends an AI that outlived its worker

    def launch(self, agent, path, prompt, nonce, answer, title, level="light"):
        command = self.job(agent, path, prompt, nonce, answer, level)
        logs = self.state / "apps-dev" / "logs"
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(logs / f"{Path(path).name}-{answer.stem}.log", "ab") as log:
            log.write(f"{title} · {agent} · {level}\n".encode())
            log.flush()
            subprocess.Popen(command, cwd=path, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, env={**os.environ, "PYTHONUTF8": "1"})


class Orca(Workers):
    """The few Orca CLI calls a run needs. Selectors are paths, so no Orca id has to be remembered."""

    def __init__(self, binary, state, models=None):
        super().__init__(state, models)
        self.binary = str(binary)
        if not Path(self.binary).is_absolute() or not Path(self.binary).is_file():
            raise ValueError("local Orca command required")

    def call(self, *args, timeout=60):
        try:
            done = subprocess.run([self.binary, *args, "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
            reply = json.loads(done.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        return reply.get("result") or {} if isinstance(reply, dict) and reply.get("ok") is True else None

    def available(self):
        reply = self.call("status", timeout=20)
        return bool(reply) and (reply.get("runtime") or {}).get("reachable") is True

    def add(self, path):
        if self.call("repo", "show", "--repo", f"path:{path}") is None and self.call("repo", "add", "--path", str(path)) is None:
            return False
        return True

    def branch(self, path, name):
        self.call("worktree", "create", "--repo", f"path:{path}", "--name", name, "--branch", name, "--base-branch", "main",
                  "--no-parent", "--setup", "skip", timeout=120)

    def remove(self, path):
        self.call("worktree", "rm", "--worktree", f"path:{path}", timeout=120)

    def stop(self, path):
        """Close every terminal in this workspace, so a new worker never works beside an old one."""
        self.call("terminal", "close", "--worktree", f"path:{path}", "--all")

    def launch(self, agent, path, prompt, nonce, answer, title, level="light"):
        """Not `orca agent launch`: that starts every AI with its permission checks off."""
        command = shlex.join(self.job(agent, path, prompt, nonce, answer, level))
        self.call("terminal", "create", "--worktree", f"path:{path}", "--title", title[:60], "--command", command, timeout=120)


RUNNERS = {
    "direct": lambda settings, state: Direct(state, settings.get("models")),
    "orca": lambda settings, state: Orca(settings["orca"], state, settings.get("models")),
}


def create(settings, state):
    name = settings.get("runner", "direct")
    if name not in RUNNERS:
        raise ValueError("unknown Apps runner")
    return RUNNERS[name](settings, state)
