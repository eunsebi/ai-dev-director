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
    assert console_tick.tick(env, tmp_path, tmp_path) is True and calls[-1][-1] == "apps-director-console"
    assert published == [True, False]
