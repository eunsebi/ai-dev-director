import importlib.util
import fcntl
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.apps_flow import quota_hold


def load(name):
    path = Path(__file__).resolve().parents[1] / f"deploy/apps-director/{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load("company_gate")
limits = load("nas_limits")
tick = load("quota_tick")


def test_nas_intake_has_no_start_and_reuses_request(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "projects.json").write_text(json.dumps({"sample": {"path": "/projects/sample"}}))
    body = {"from": "paperCode Apps", "request": "Review the fixture", "profile": "quick"}
    request = {"action": "submit", "key": "sample", "body": body}
    first = gate.dispatch(request, tmp_path, tmp_path / "snapshot.json")
    second = gate.dispatch(request, tmp_path, tmp_path / "snapshot.json")
    assert second["duplicate"] and second["id"] == first["id"]
    key = first["id"]
    reply = gate.dispatch({"action": "status", "key": key}, tmp_path, tmp_path / "snapshot.json")
    assert reply["status"] == "waiting" and not reply["mission"]
    with pytest.raises(ValueError):
        gate.dispatch({"action": "start", "key": key}, tmp_path, tmp_path / "snapshot.json")


def test_native_limits_do_not_probe_models_by_default(tmp_path, monkeypatch):
    now = time.time()
    raw = {"rateLimitsByLimitId": {"codex": {"primary": {
        "usedPercent": 20, "windowDurationMins": 300, "resetsAt": now + 1800,
    }, "secondary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": now + 1800}}}}
    claude = limits.codex_windows(raw, now)
    monkeypatch.setattr(limits, "codex_account", lambda executable: raw)
    monkeypatch.setattr(limits.limits, "claude_limits", lambda period: claude)
    monkeypatch.setattr(limits.limits, "_probe_claude", pytest.fail)
    path = tmp_path / "snapshot.json"
    snapshot = limits.refresh(path)
    assert quota_hold(snapshot, time.time()) is None
    assert gate.dispatch({"action": "limits", "key": "snapshot"}, tmp_path, path) == snapshot
    snapshot["now"] -= 901
    path.write_text(json.dumps(snapshot))
    assert gate.dispatch({"action": "limits", "key": "snapshot"}, tmp_path, path)["error"]


@pytest.mark.parametrize("override, expected", [
    ({"active": False}, "idle"),
    ({"generated_at": 1}, "unknown-work-state"),
    ({"state": "vacation"}, "leave-or-pending"),
    ({"state": "finishing"}, "leave-or-pending"),
    ({"pending": True}, "leave-or-pending"),
])
def test_work_state_blocks_haiku(override, expected):
    now = time.time()
    work = {"active": True, "generated_at": now, "received_at": now, "checked_at": now,
            "state": "working", "pending": False}
    assert limits.work_permission(work, now) is None
    assert limits.work_permission(dict(work, **override), now) == expected


def test_probe_reserves_budget_and_records_numeric_usage(tmp_path, monkeypatch):
    ledger = tmp_path / "quota-probes.sqlite3"
    now = time.time()
    counts = {"input_tokens": 120, "output_tokens": 5}
    events = []

    def probe(executable, timeout):
        with sqlite3.connect(ledger) as db:
            assert db.execute("SELECT status FROM quota_probe ORDER BY started_at DESC LIMIT 1").fetchone()[0] == "started"
        assert timeout == 55
        events.append(1)
        return {"status": "ok", "usage": counts}

    monkeypatch.setattr(limits.limits, "_probe_claude", probe)
    assert limits.run_claude_probe(ledger, now) == "ok"
    assert limits.run_claude_probe(ledger, now + 1799) == "probe-budget"
    with sqlite3.connect(ledger) as db:
        assert json.loads(db.execute("SELECT usage_json FROM quota_probe").fetchone()[0]) == counts
        db.executemany("INSERT INTO quota_probe VALUES (?, 'started', NULL)",
                       [(now - offset * 1400,) for offset in range(1, 48)])
    assert limits.run_claude_probe(ledger, now + 1800) == "probe-budget"
    assert events == [1]


def test_work_state_reads_fixed_query_and_returns_only_fields(tmp_path, monkeypatch):
    marker = tmp_path / "active-until"
    now = int(time.time())
    monkeypatch.setattr(tick.subprocess, "run", pytest.fail)
    assert tick.read_work_state(marker) == {"active": False}
    marker.write_text(str(now + 3600))
    row = {"checked_at": now, "generated_at": now, "received_at": now, "state": "working",
           "pending": False, "unneeded": "private payload"}

    def read_only(cmd, **kwargs):
        assert "default_transaction_read_only=on" in " ".join(cmd)
        assert "BEGIN READ ONLY" in cmd[-1] and "SET LOCAL ROLE pc_admin" in cmd[-1]
        assert "ops_snapshots" in cmd[-1] and "ops_actions" in cmd[-1]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(row).encode())

    monkeypatch.setattr(tick.subprocess, "run", read_only)
    work = tick.read_work_state(marker)
    assert "unneeded" not in work and limits.work_permission(work, now) is None


def test_probe_usage_uses_only_token_counters():
    raw = json.dumps({"type": "result", "result": "private output", "usage": {
        "input_tokens": 120, "output_tokens": 5, "cache_read_input_tokens": 700,
    }})
    assert limits.limits.claude_probe_usage(raw) == {
        "input_tokens": 120, "output_tokens": 5,
        "cache_read_input_tokens": 700, "cache_creation_input_tokens": 0,
    }


def test_refresh_never_probes_at_provider_caps(tmp_path, monkeypatch):
    now = time.time()
    openai = {"rateLimits": {
        "primary": {"usedPercent": 90, "windowDurationMins": 300, "resetsAt": now + 3600},
        "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": now + 3600},
    }}
    anthropic = {"checked_at": now - 2000, "status": "allowed", "windows": [
        {"label": "주간", "used_percent": 85, "resets_at": now + 3600},
    ]}
    monkeypatch.setattr(limits, "codex_account", lambda executable: openai)
    monkeypatch.setattr(limits.limits, "claude_limits", lambda period: anthropic)
    monkeypatch.setattr(limits, "run_claude_probe", pytest.fail)
    work = {"active": True, "generated_at": now, "received_at": now, "checked_at": now,
            "state": "working", "pending": False}
    path = tmp_path / "snapshot.json"
    assert limits.refresh(path, True, work)["claude_probe"] == "codex-limit-or-unknown"
    openai["rateLimits"]["primary"]["usedPercent"] = 20
    assert limits.refresh(path, True, work)["claude_probe"] == "claude-limit-or-cooldown"


def test_second_scheduled_job_does_not_start_work(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "read_work_state", pytest.fail)
    marker = tmp_path / "active-until"
    with (tmp_path / "quota-cron.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert tick.tick(tmp_path / "compose.yaml", marker, tmp_path / "env") == 0


def test_timed_out_tick_stops_only_its_own_container(tmp_path, monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if kwargs["timeout"] == 105:
            raise subprocess.TimeoutExpired(cmd, 105)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(tick.subprocess, "run", run)
    assert tick.tick(tmp_path / "compose.yaml", tmp_path / "active-until", tmp_path / "env") == 1
    assert json.loads(calls[0][1]["input"]) == {"active": False}
    assert calls[1][0][-4:] == ["stop", "--time", "3", tick.JOB]


def test_automatic_window_tracks_confirmed_live_demand_and_does_not_extend(tmp_path, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(tick.time, "time", lambda: now)
    marker = tmp_path / "active-until"
    approval = "A-20261204-001"
    board = {"blocked": f"Apps 한도 갱신 대기 ({approval}) · Claude 사용량 미확인",
             "history": f"A4 PRD 착수: {approval} · 확정"}
    reply = {"state": "working", "pending": False, "development": []}

    def query(cmd, **kwargs):
        times = dict.fromkeys(("generated_at", "received_at", "checked_at"), now)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(dict(reply, **times)).encode())

    monkeypatch.setattr(tick.subprocess, "run", query)
    assert tick.read_work_state(marker, auto=True)["active"] is False
    reply["development"] = [board]
    reply["pending"] = True
    assert tick.read_work_state(marker, auto=True)["active"] is False
    reply["pending"] = False
    work = tick.read_work_state(marker, auto=True)
    assert work["active"] is True and limits.work_permission(work, now) is None
    assert approval not in str(work) and work["active_until"] == now + 43200
    next_board = {key: value.replace(approval, "A-20261204-002") for key, value in board.items()}
    now += 3600
    reply["development"] = [board, next_board]
    assert tick.read_work_state(marker, auto=True)["active_until"] == work["active_until"]
    reply["state"] = "vacation"
    assert tick.read_work_state(marker, auto=True)["active"] is False
    reply.update(state="working", development=[])
    assert tick.read_work_state(marker, auto=True)["active"] is False
    reply["development"] = [board]
    now = work["active_until"]
    assert tick.read_work_state(marker, auto=True)["active"] is False


def test_read_only_gate_filters_quota_and_rejects_any_other_command(tmp_path, monkeypatch, capsys):
    reader = load("limits_gate")
    now = time.time()
    file = tmp_path / "snapshot.json"
    windows = [{"label": label, "used_percent": 20, "resets_at": now + 300, "private": "omitted"}
               for label in ("5시간", "주간")]
    file.write_text(json.dumps({"now": now, "providers": {
        "OPENAI": {"status": "allowed", "checked_at": now, "windows": windows},
        "ANTHROPIC": {"status": "allowed", "checked_at": now - 3700, "windows": windows},
        "GOOGLE": {"status": "allowed", "checked_at": now, "windows": windows},
    }}))
    monkeypatch.setattr(sys, "argv", ["limits_gate.py", str(file)])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "apps-company-v1")
    with pytest.raises(SystemExit) as rejected:
        reader.main()
    assert rejected.value.code == 2
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "apps-limits-v1")
    reader.main()
    report = json.loads(capsys.readouterr().out)
    assert list(report["providers"]) == ["OPENAI"]
    assert "private" not in str(report)


def test_pictures_window_requires_own_fresh_work_state_and_shares_apps_deadline(tmp_path, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(tick.time, "time", lambda: now)
    marker = tmp_path / "active-until"
    row = {"state": "vacation", "pending": True, "pictures_state": "working", "pictures_pending": False,
           "pictures_wait": "NEXT-C-009"}

    def query(cmd, **kwargs):
        times = dict.fromkeys(("generated_at", "received_at", "checked_at"), now)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(dict(times, **row)).encode())

    monkeypatch.setattr(tick.subprocess, "run", query)
    work = tick.read_work_state(marker, auto=True)
    assert limits.work_permission(work, now) is None
    assert "NEXT-C-009" not in str(work)
    now += 3600
    approval = "A-20261204-001"
    row.update(state="working", pending=False, development=[{
        "blocked": f"Apps 한도 갱신 대기 ({approval})", "history": f"A4 PRD 착수: {approval} · 확정",
    }])
    assert tick.read_work_state(marker, auto=True)["active_until"] == work["active_until"]
    row.update(state="vacation", pictures_pending=True)
    assert tick.read_work_state(marker, auto=True)["active"] is False
    row.update(pictures_pending=False, pictures_state=None)
    assert tick.read_work_state(marker, auto=True)["active"] is False
    row.update(pictures_state="working", generated_at=now - 901)
    assert tick.read_work_state(marker, auto=True)["active"] is False


def test_status_reports_a_failed_automatic_start(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "projects.json").write_text(json.dumps({"sample": {"path": "/projects/sample"}}))
    body = {"from": "paperCode Apps", "request": "Review the fixture", "profile": "quick"}
    key = gate.dispatch({"action": "submit", "key": "sample", "body": body}, tmp_path, tmp_path / "s.json")["id"]
    path = data / "intake" / (key + ".json")
    path.write_text(json.dumps(dict(json.loads(path.read_text()), auto_start={"at": 1})))
    reply = gate.dispatch({"action": "status", "key": key}, tmp_path, tmp_path / "s.json")
    assert "자동 시작 실패" in reply["say"] and "시작 대기" not in reply["say"]

def test_idle_claude_window_and_categorized_codex_error(tmp_path):
    now = time.time()
    day = {"label": "주간", "used_percent": 30, "resets_at": now + 1800}
    idle = {"label": "5시간", "used_percent": 0, "resets_at": None, "status": "allowed"}
    claude = {"status": "allowed", "checked_at": now, "windows": [idle, day]}
    codex = {"status": "allowed", "checked_at": now,
             "windows": [{**idle, "resets_at": now + 1800}, day]}
    snapshot = {"now": now, "providers": {"ANTHROPIC": claude, "OPENAI": codex}}
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot))
    assert load("limits_gate").quota_view(path, now)["providers"]["ANTHROPIC"]["windows"][0]["resets_at"] is None
    assert quota_hold(snapshot, now) is None
    idle["used_percent"] = 1
    assert quota_hold(snapshot, now) == "ANTHROPIC 5시간 미확인"
    assert limits.codex_rpc_error({"message": "refresh token expired: private fixture"}) == "auth-expired"
    assert limits.codex_rpc_error({"message": "network timed out"}) == "timeout"
    assert limits.codex_rpc_error({"message": "unknown fields"}) == "response-format"
