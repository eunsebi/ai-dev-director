"""The one-shot worker: command lines, write limits, one worker per folder, stop between two commands."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import apps_worker

ROOT = Path(__file__).resolve().parents[1]
FAKE = """#!{python}
import json, sys, time
def say(kind, part): print(json.dumps({{"type": kind, "message": {{"content": [part]}}}}), flush=True)
sys.stdin.read()
for n in range(60):
    say("assistant", {{"type": "tool_use", "id": str(n), "name": "Bash", "input": {{"command": "x"}}}})
    open("half", "w").write("x"); time.sleep(.6); open("half", "w").write("whole")
    say("user", {{"type": "tool_result", "tool_use_id": str(n)}})
    time.sleep(1.2)
"""


def job(tmp_path, agent="claude"):
    folder = tmp_path / "app"
    folder.mkdir(exist_ok=True)
    row = {"agent": agent, "path": str(folder), "prompt": "일", **{name: str(tmp_path / name) for name in ("signal", "lock", "stop", "ended")}}
    (tmp_path / "job").write_text(json.dumps(row))
    return row


def start(tmp_path):
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from core import apps_worker as w; w.PATH = {str(tmp_path / 'bin')!r} + ':/usr/bin:/bin'; sys.exit(w.main({str(tmp_path / 'job')!r}))"
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True)


@pytest.fixture
def fake(tmp_path):
    (tmp_path / "bin").mkdir()
    tool = tmp_path / "bin/claude"
    tool.write_text(FAKE.format(python=sys.executable))
    tool.chmod(0o755)
    return job(tmp_path)


def wait(check):
    for _ in range(100):
        if check():
            return True
        time.sleep(.1)


def test_a_second_worker_is_refused_and_a_stop_waits_for_the_running_command(tmp_path, fake):
    half = tmp_path / "app/half"
    first = start(tmp_path)
    assert wait(half.exists)
    second = start(tmp_path)
    assert second.wait(15) == 3
    (tmp_path / "stop").touch()
    assert first.wait(15) == 0
    assert half.read_text() == "whole" and json.loads((tmp_path / "ended").read_text())["stopped"] is True
    # The stop file stays, so a late start of the same job does nothing.
    assert start(tmp_path).wait(15) == 3


def test_closing_the_terminal_ends_the_ai_too(tmp_path, fake):
    first = start(tmp_path)
    assert wait((tmp_path / "app/half").exists)
    first.terminate()
    first.wait(15)
    alive = subprocess.run(["/usr/bin/pgrep", "-f", str(tmp_path / "bin/claude")], capture_output=True, text=True).stdout
    assert not alive and not (tmp_path / "ended").exists()


def test_no_ai_runs_without_its_limits(tmp_path):
    row = job(tmp_path)
    claude = apps_worker.claude(row, "claude", tmp_path)
    settings = json.loads((tmp_path / "settings.json").read_text())
    box = settings["sandbox"]
    assert box["enabled"] and box["failIfUnavailable"] and not box["allowUnsandboxedCommands"] and not box["network"]["allowedDomains"]
    assert f"{row['path']}/.git" in box["filesystem"]["denyWrite"] and claude[claude.index("--setting-sources") + 1] == ""
    codex = " ".join(apps_worker.codex(row, "/opt/homebrew/bin/codex", tmp_path))
    assert "--ignore-user-config" in codex and "network={enabled=false}" in codex and 'approval_policy="never"' in codex
    agy = " ".join(apps_worker.antigravity(row, "agy", tmp_path))
    assert "(deny file-write*)" in agy and row["path"] not in agy.split("(allow file-write*")[1].split(")(")[0] and "--mode plan" in agy
    assert not any("dangerously" in text or "bypass" in text for text in (" ".join(claude), codex, agy))


BYPASSES = """echo x > ../redirect; cp seed ../copied; git -C ../other commit --allow-empty -qm x; {python} -c "open('../python','w')"; echo x > .git/planted; echo ok > inside; cat ../other/secret"""


def check_outside(tmp_path):
    left = sorted(path.name for path in tmp_path.iterdir() if path.name in ("redirect", "copied", "python"))
    count = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=tmp_path / "other", capture_output=True, text=True).stdout.strip()
    return left, count, (tmp_path / "app/.git/planted").exists()


@pytest.fixture
def outside(tmp_path):
    # Not under the temporary folder: that one is open on purpose.
    place = Path.home() / f".apps-worker-test-{os.getpid()}"
    place.mkdir()
    job(place)
    for name in ("app", "other"):
        (place / name).mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=place / name, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "--allow-empty", "-m", "a"], cwd=place / name, check=True)
    (place / "app/seed").write_text("x")
    (place / "other/secret").write_text("비밀")
    yield place
    shutil.rmtree(place)


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("codex"), reason="needs the Codex sandbox of this Mac")
def test_the_codex_sandbox_stops_the_reported_bypasses(outside):
    """Reported 2026-12-24: a redirect, cp and git -C passed the text check. This runs them for real, without a model."""
    binary = shutil.which("codex")
    row = json.loads((outside / "job").read_text())
    line = apps_worker.codex(row, binary, outside)
    limits = [part for at, part in enumerate(line) if part == "-c" or line[at - 1] == "-c"]
    done = subprocess.run([binary, "sandbox", *limits, "-P", "apps", "-C", row["path"], "--", "/bin/sh", "-c", BYPASSES.format(python="/usr/bin/python3")],
                          cwd=row["path"], env=apps_worker.environment(row["path"]), capture_output=True, text=True, timeout=60)
    assert (outside / "app/inside").exists(), done.stderr
    assert check_outside(outside) == ([], "1", False) and "비밀" not in done.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
def test_the_review_only_ai_cannot_write_even_in_the_app(outside):
    row = json.loads((outside / "job").read_text())
    line = apps_worker.antigravity(row, "agy", outside)
    subprocess.run([*line[:3], "/bin/sh", "-c", BYPASSES.format(python="/usr/bin/python3")], cwd=row["path"], capture_output=True, timeout=60)
    assert check_outside(outside) == ([], "1", False) and not (outside / "app/inside").exists()
