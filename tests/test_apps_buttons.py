import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "deploy/apps-director"
sys.path.insert(0, str(HERE))

import buttons  # noqa: E402

AID = "A-20261212-001"
REQ = "REQ-20261212010101-abcdef"
MSN = "MSN-261212010101-ABCDEF12"
ACTION = "0193b3c0-0000-7000-8000-000000000001"


@pytest.fixture
def nas(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "data/intake").mkdir(parents=True)
    (home / "data/missions").mkdir(parents=True)
    (home / "runs" / "RUN-261212010101-X/logs").mkdir(parents=True)
    limits = tmp_path / "limits"
    limits.mkdir()
    env = tmp_path / "paths.env"
    env.write_text(f"APPS_DIRECTOR_HOME={home}\nAPPS_DIRECTOR_COMPANY_LIMITS_DIR={limits}\n")
    state = {"home": home, "limits": limits, "env": env, "control": tmp_path / "control", "writes": [],
             "queued": [], "ps": "", "runs": []}

    def usage(five=10, week=20, age=0):
        (limits / "snapshot.json").write_text(json.dumps({"now": time.time() - age, "providers": {"ANTHROPIC": {
            "windows": [{"label": "5시간", "used_percent": five}, {"label": "주간", "used_percent": week}]}}}))

    def intake(status="waiting", approval=AID):
        (home / "data/intake" / (REQ + ".json")).write_text(json.dumps({
            "id": REQ, "project": "sample", "from": "paperCode Apps", "status": status,
            "request": f"[{approval}] ## 목표\n토큰 sk-abcdefghijklmnop 을 쓰지 않게 고친다"}))

    def write(sql):
        state["writes"].append(sql)
        if "SET status = 'running'" in sql:
            return ACTION
        return ""

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=state["ps"].encode())

    class Process:
        def __init__(self, command, **kwargs):
            state["runs"].append(command)
            item = home / "data/intake" / (REQ + ".json")
            if item.exists():
                data = json.loads(item.read_text())
                item.write_text(json.dumps(dict(data, status="started", mission_id=MSN)))

        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(buttons, "write_database", write)
    monkeypatch.setattr(buttons.quota_tick, "read_database", lambda sql: state["queued"])
    monkeypatch.setattr(buttons.subprocess, "run", run)
    monkeypatch.setattr(buttons.subprocess, "Popen", Process)
    usage()
    state.update(usage=usage, intake=intake,
                 once=lambda: buttons.tick(Path("/private/compose.yaml"), state["control"], env))
    return state


def queue(kind="apps_director_start", target=REQ, approval=AID, confirmed=True):
    return [{"id": ACTION, "kind": kind, "payload": {"target": target, "approval": approval}, "confirmed": confirmed}]


def statuses(state):
    return [w for w in state["writes"] if w.startswith("UPDATE ops_actions")]


def test_confirmed_start_runs_one_container_and_settles(nas):
    nas["intake"]()
    nas["queued"] = queue()
    nas["once"]()
    command = nas["runs"][0]
    assert command[-3:] == ["director", "start-intake", REQ] and buttons.JOB in command and "--rm" in command
    done = statuses(nas)
    assert "status = 'running'" in done[0] and "status = 'done'" in done[1] and MSN in done[1]


@pytest.mark.parametrize("change", [{"confirmed": False}, {"approval": "A-20261212-002"}])
def test_start_needs_the_owner_confirmation_of_its_own_approval(nas, change):
    nas["intake"]()
    nas["queued"] = queue(**change)
    nas["once"]()
    assert not nas["runs"] and "status = 'failed'" in statuses(nas)[-1]


def test_started_request_is_not_started_again(nas):
    nas["intake"](status="started")
    nas["queued"] = queue()
    nas["once"]()
    assert not nas["runs"] and "status = 'failed'" in statuses(nas)[-1]


@pytest.mark.parametrize("usage", [{"five": 85}, {"week": 90}, {"age": 3600}])
def test_limits_hold_the_request_queued(nas, usage):
    nas["intake"]()
    nas["usage"](**usage)
    nas["queued"] = queue()
    nas["once"]()
    assert not nas["runs"] and not statuses(nas)


def test_other_director_container_holds_everything(nas):
    nas["intake"]()
    nas["ps"] = "papercode-postgres\napps-director-auto-start\n"
    nas["queued"] = queue()
    nas["once"]()
    assert not nas["runs"] and not statuses(nas)


def test_resume_only_for_waiting_missions(nas):
    path = nas["home"] / "data/missions" / (MSN + ".json")
    path.write_text(json.dumps({"mission_id": MSN, "status": "DONE", "project_path": "/projects/sample"}))
    nas["queued"] = queue("apps_director_resume", MSN)
    nas["once"]()
    assert not nas["runs"] and "status = 'failed'" in statuses(nas)[-1]
    path.write_text(json.dumps({"mission_id": MSN, "status": "BLOCKED", "apps_mac_wait": {"id": "x"},
                                "project_path": "/projects/sample"}))
    nas["writes"].clear()
    nas["once"]()
    assert nas["runs"][0][-2:] == ["resume", MSN]


def test_snapshot_lists_items_and_masks_the_log(nas):
    nas["intake"]()
    (nas["home"] / "data/missions" / (MSN + ".json")).write_text(json.dumps({
        "mission_id": MSN, "status": "BLOCKED", "limit_wait": True, "project_path": "/projects/sample",
        "created_at": "2026-12-12T01:01:01", "request_id": REQ}))
    (nas["home"] / "runs/RUN-261212010101-X/logs/run.log").write_text(
        "".join(f"line {i}\n" for i in range(30)) + "Authorization: Bearer abc.def at 192.168.0.9 /mnt/data/x\n")
    nas["once"]()
    sql = next(w for w in nas["writes"] if w.startswith("INSERT INTO ops_snapshots"))
    body = json.loads(sql[sql.index("$", sql.index("VALUES")):].split("$", 2)[2].rsplit("$", 2)[0].rsplit("$", 1)[0])
    assert body["intakes"][0] == {"id": REQ, "project": "sample", "approval": AID, "status": "waiting",
                                  "received_at": None, "mission_id": None, "summary": "목표", "auto_start": False}
    assert body["missions"][0]["wait"] == "limit" and body["missions"][0]["resumable"] is True
    lines = body["log"]["lines"]
    assert len(lines) == buttons.LOG_LINES and "Bearer" not in lines[-1] and "192.168" not in lines[-1]
    assert "/mnt" not in lines[-1]
    nas["writes"].clear()
    nas["once"]()
    assert not nas["writes"]  # unchanged within a few minutes: no write
