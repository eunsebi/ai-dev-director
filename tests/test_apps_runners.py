"""The direct runner with the real worker program and a fake AI command: no Orca, no other application."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import apps_runners

ROOT = Path(__file__).resolve().parents[1]
# Stands in for the `claude` command: reads the prompt, changes a file, waits while `hold` exists, then reports.
FAKE_AI = """#!{python}
import json, os, re, sys, time
from pathlib import Path
answer = Path(re.search(r"ANSWER=(.+)", sys.stdin.read())[1])
Path("made.txt").write_text("half")
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "started"}}]}}}}), flush=True)
while (Path.home() / "hold").exists():
    time.sleep(0.1)
Path("made.txt").write_text("whole")
answer.parent.mkdir(exist_ok=True)
answer.write_text(json.dumps({{"status": "done"}}))
"""


def until(what, seconds=20):
    end = time.time() + seconds
    while not what():
        assert time.time() < end, "timed out"
        time.sleep(0.1)


def ais(folder):
    """Running fake AIs that work in this test."""
    return [int(pid) for pid, command in apps_runners.processes("pid", "command") if str(folder / "home/.local/bin/claude") in command]


@pytest.fixture
def place(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    fake = home / ".local/bin/claude"
    fake.write_text(FAKE_AI.format(python=sys.executable))
    fake.chmod(0o700)
    (home / "hold").write_text("")
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "Apps" / "sample"
    repo.mkdir(parents=True)
    for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"), ("config", "user.email", "t@localhost"),
                 ("commit", "-q", "--allow-empty", "-m", "start")):
        subprocess.run(["git", *args], cwd=repo, check=True)
    yield tmp_path, repo
    (home / "hold").unlink(missing_ok=True)
    for pid in ais(tmp_path):
        os.kill(pid, signal.SIGKILL)


def start(tmp_path, repo, nonce="one"):
    """Launch from a process that ends right away, then clear its process group as launchd does after a receiver run."""
    answer = repo / f"{nonce}.json"
    code = ("import sys; from pathlib import Path; from core import apps_runners as r\n"
            "state, repo, answer, nonce = sys.argv[1:]\n"
            "r.create({}, Path(state)).launch('claude', Path(repo), 'ANSWER=' + answer, nonce, Path(answer), 'test')\n")
    parent = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "state"), str(repo), str(answer), nonce],
                              cwd=ROOT, start_new_session=True)
    assert parent.wait(30) == 0
    try:
        os.killpg(parent.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    return answer


def test_direct_is_the_default_and_orca_stays_a_choice(tmp_path):
    assert type(apps_runners.create({}, tmp_path)) is apps_runners.Direct
    fake = tmp_path / "orca"
    fake.write_text("")
    assert type(apps_runners.create({"runner": "orca", "orca": str(fake)}, tmp_path)) is apps_runners.Orca
    with pytest.raises(ValueError):
        apps_runners.create({"runner": "paseo"}, tmp_path)


def test_a_worker_lives_on_after_the_receiver_and_ends_with_a_log(place):
    tmp_path, repo = place
    runner = apps_runners.Direct(tmp_path / "state")
    answer = start(tmp_path, repo)
    until(lambda: (repo / "made.txt").exists())
    assert runner.working(repo) and not answer.exists()
    (tmp_path / "home/hold").unlink()
    until(lambda: not runner.working(repo))
    assert json.loads(answer.read_text()) == {"status": "done"} and runner.ended(repo, "one") == {"code": 0, "stopped": False}
    (log,) = (tmp_path / "state/apps-dev/logs").iterdir()
    assert "started" in log.read_text()


@pytest.mark.parametrize("how", ["stop", "force-killed"])
def test_no_ai_is_left_beside_the_next_one(place, how):
    tmp_path, repo = place
    runner = apps_runners.Direct(tmp_path / "state")
    start(tmp_path, repo)
    until(lambda: (repo / "made.txt").exists() and runner.file(repo, "ai").exists())
    (ai,) = ais(tmp_path)
    if how == "stop":
        runner.stop(repo)
    else:
        (worker,) = [int(pid) for pid, command in apps_runners.processes("pid", "command") if command.endswith(str(runner.file(repo, "job")))]
        os.kill(worker, signal.SIGKILL)
        time.sleep(0.5)
        assert ai in ais(tmp_path)  # the AI outlives its wrapper until somebody looks
    until(lambda: not runner.working(repo))
    until(lambda: not ais(tmp_path))
    assert (repo / "made.txt").read_text() == "half" and runner.ended(repo, "one") is None

    (tmp_path / "home/hold").unlink()
    answer = start(tmp_path, repo, "two")  # the same folder is free again
    until(answer.exists)


def test_a_second_start_in_one_folder_does_nothing(place):
    tmp_path, repo = place
    runner = apps_runners.Direct(tmp_path / "state")
    start(tmp_path, repo)
    until(lambda: (repo / "made.txt").exists())
    start(tmp_path, repo, "two")
    time.sleep(5)  # the second worker tries the lock for 3 seconds
    assert len(ais(tmp_path)) == 1
    (tmp_path / "home/hold").unlink()
    until(lambda: not runner.working(repo))


def test_feature_folders_are_made_and_removed_with_git_alone(place):
    tmp_path, repo = place
    runner = apps_runners.Direct(tmp_path / "state")
    runner.branch(repo, "sample-one")
    folder = repo.parent / ".worktrees" / "sample-one"
    assert (folder / ".git").is_file()
    (folder / "unsaved.swift").write_text("x")
    runner.remove(folder)
    assert (folder / "unsaved.swift").exists()  # never forced
    (folder / "unsaved.swift").unlink()
    runner.remove(folder)
    assert not folder.exists()
    runner.branch(repo, "sample-one")  # the branch was kept and is used again
    assert (folder / ".git").is_file()
