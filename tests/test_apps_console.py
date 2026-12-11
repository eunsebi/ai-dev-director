import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "deploy/apps-director"
sys.path.insert(0, str(HERE))

import buttons  # noqa: E402
import console_ro  # noqa: E402
import console_tick  # noqa: E402


def test_mask_hides_secrets_addresses_and_token_keys():
    value = console_ro.mask({"log": "Authorization: Bearer abc.def from 192.168.0.9 /mnt/data/x sk-ant-abcdefghijk",
                             "diff": "+API_KEY=hunter2\n+ghp_abcdefghijkl", "csrf": "x", "path": "core/stage/very_long_module_name_for_tests.py"})
    text = repr(value)
    for leaked in ("abc.def", "192.168", "/mnt", "sk-ant", "hunter2", "ghp_", "'csrf'"):
        assert leaked not in text
    assert value["path"] == "core/stage/very_long_module_name_for_tests.py"


def test_index_uses_relative_assets_and_loads_readonly_first():
    body = console_ro.page("index.html").decode()
    assert 'src="/' not in body and 'href="/' not in body
    assert body.index("readonly.js") < body.index("stage.js")


def test_readonly_sqlite_never_writes(tmp_path):
    db = tmp_path / "d.db"
    with console_ro._connect(db) as conn:
        conn.execute("CREATE TABLE t (x)")
    conn = console_ro.readonly_connect(db)
    try:
        conn.execute("SELECT * FROM t").fetchall()
        try:
            conn.execute("INSERT INTO t VALUES (1)")
            raise AssertionError("write allowed")
        except console_ro.sqlite3.OperationalError:
            pass
    finally:
        conn.close()


def test_console_follows_director_jobs(tmp_path, monkeypatch):
    calls, published = [], []
    state = {"ps": ""}
    monkeypatch.setattr(console_tick.quota_tick, "read_database", lambda _: None)
    monkeypatch.setattr(buttons, "container_names", lambda: set(state["ps"].split()))
    monkeypatch.setattr(buttons, "publish", lambda *a, **k: published.append(k["console"]))
    monkeypatch.setattr(console_tick.subprocess, "run", lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    env = tmp_path / "paths.env"
    assert console_tick.tick(env, tmp_path, tmp_path) is False and not calls
    state["ps"] = "apps-director-director-run-1a2b"
    assert console_tick.tick(env, tmp_path, tmp_path) is True
    assert calls[-1][-6:] == ["run", "-d", "--rm", "--name", "apps-director-console", "console"]
    state["ps"] = "apps-director-button apps-director-console"
    assert console_tick.tick(env, tmp_path, tmp_path) is False
    state["ps"] = "apps-director-console apps-director-quota-run-9"
    # In automatic mode the watchdog handles the three-minute idle grace.
    assert console_tick.tick(env, tmp_path, tmp_path) is False
    assert published == [True]


def test_manual_console_is_bounded_and_stop_suppresses_current_mission(tmp_path, monkeypatch):
    started, stopped, published, finished = [], [], [], []
    names = set()
    now = 10_000
    action = None

    def start(_, until):
        started.append(until)
        names.add(buttons.CONSOLE)

    def stop():
        stopped.append(True)
        names.remove(buttons.CONSOLE)

    def claim(_):
        action.update(status="running", claimed_at=now)
        return True

    def finish(action_id, ok, summary):
        nonlocal action
        finished.append((action_id, ok, summary))
        action = None

    monkeypatch.setattr(console_tick.time, "time", lambda: now)
    monkeypatch.setattr(console_tick.quota_tick, "read_database", lambda _: action)
    monkeypatch.setattr(console_tick, "start", start)
    monkeypatch.setattr(console_tick, "stop", stop)
    monkeypatch.setattr(buttons, "container_names", names.copy)
    monkeypatch.setattr(buttons, "claim", claim)
    monkeypatch.setattr(buttons, "finish", finish)
    monkeypatch.setattr(buttons, "publish", lambda *a, **k: published.append(k["console"]))
    env = tmp_path / "paths.env"

    action = {"id": "one", "kind": "apps_director_console_on", "status": "queued"}
    assert console_tick.tick(env, tmp_path, tmp_path)
    assert started == [13_600]
    now += 600
    assert not console_tick.tick(env, tmp_path, tmp_path)
    action = {"id": "duplicate", "kind": "apps_director_console_on", "status": "queued"}
    assert not console_tick.tick(env, tmp_path, tmp_path)
    assert started == [13_600]
    names.add(buttons.JOB)
    now = 13_600
    assert console_tick.tick(env, tmp_path, tmp_path)
    assert not console_tick.tick(env, tmp_path, tmp_path)
    assert buttons.CONSOLE not in names
    assert len(stopped) == 1

    action = {"id": "two", "kind": "apps_director_console_on", "status": "queued"}
    assert console_tick.tick(env, tmp_path, tmp_path)
    action = {"id": "three", "kind": "apps_director_console_off", "status": "queued"}
    assert console_tick.tick(env, tmp_path, tmp_path)
    assert finished[-1] == ("three", True, "웹 콘솔 꺼짐")
    assert not console_tick.tick(env, tmp_path, tmp_path)
    names.clear()
    assert not console_tick.tick(env, tmp_path, tmp_path)
    names.add(buttons.JOB)
    assert console_tick.tick(env, tmp_path, tmp_path)
    assert started == [13_600, 17_200, None]
    assert published == [True, True, False, True, False, True]


def test_interrupted_console_start_reuses_claim_deadline(tmp_path, monkeypatch):
    action = {"id": "retry", "kind": "apps_director_console_on", "status": "running", "claimed_at": 100}
    now = 250
    calls = []
    monkeypatch.setattr(console_tick.time, "time", lambda: now)
    monkeypatch.setattr(console_tick.quota_tick, "read_database", lambda _: action)
    monkeypatch.setattr(console_tick, "start", lambda _, until: calls.append(until))
    monkeypatch.setattr(buttons, "container_names", set)
    monkeypatch.setattr(buttons, "publish", lambda *a, **k: None)
    monkeypatch.setattr(buttons, "finish", lambda *a: None)
    assert console_tick.tick(tmp_path / "paths.env", tmp_path, tmp_path)
    assert calls == [3700]


def test_watchdog_honors_forced_deadline_without_checking_mission(monkeypatch):
    class Server:
        stopped = False

        def shutdown(self):
            self.stopped = True

    server = Server()
    clock = iter([100, 115])
    monkeypatch.setattr(console_ro, "FORCED_UNTIL", 115)
    monkeypatch.setattr(console_ro.time, "time", lambda: next(clock))
    waits = []
    monkeypatch.setattr(console_ro.time, "sleep", waits.append)
    monkeypatch.setattr(console_ro, "mission_running", lambda: (_ for _ in ()).throw(AssertionError()))
    console_ro.watchdog(server, 0)
    assert server.stopped and waits == [15]
