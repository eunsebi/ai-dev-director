import fcntl
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "deploy/apps-director"
sys.path.insert(0, str(HERE))

import apps  # noqa: E402
import auto_start  # noqa: E402
import auto_start_tick as tick  # noqa: E402

AID = "A-20261205-001"
SPEC = "## 목표\n  시험용 화면 하나를   고친다.\n\n\n\n- 원본 적용 없음"


def card(status="확정", **override):
    row = {"id": AID, "mission": "sample", "title": "[sample] A4 PRD 착수", "stage": "APPS-PRD",
           "status": status, "detail": auto_start.normalize(SPEC)}
    return dict(row, **override)


def request_text(spec=SPEC, aid=AID):
    return f"[{aid}] {spec}\n{auto_start.SUFFIX}"


class Store:
    def __init__(self, missions=()):
        self.missions = list(missions)

    def all(self):
        return self.missions


@pytest.fixture
def intake(tmp_path, monkeypatch):
    folder = tmp_path / "data/intake"
    folder.mkdir(parents=True)
    monkeypatch.setenv("DIRECTOR_INTAKE_DIR", str(folder))

    def add(suffix="aaaaaa", **override):
        ident = "REQ-20261205000000-" + suffix
        item = {"id": ident, "project": "sample", "request": request_text(),
                "from": "paperCode Apps", "status": "waiting"}
        item.update(override)
        (folder / (ident + ".json")).write_text(json.dumps(item))
        return ident

    add.folder = folder
    return add


def evidence(**work):
    now = time.time()
    state = {"active": True, "checked_at": now, "generated_at": now, "received_at": now,
             "state": "working", "pending": False}
    return {"work": dict(state, **work), "approvals": [card()]}


def starter(folder, events, status="started"):
    def start(ident):
        events.append(ident)
        path = folder / (ident + ".json")
        item = json.loads(path.read_text())
        assert item["auto_start"]["approval"] == AID
        item["status"] = status
        path.write_text(json.dumps(item))
        return {"status": "DONE", "mission_id": "MSN-fixture"}
    return start


def test_matching_request_starts_once(intake):
    first, events = intake(), []
    second = intake("bbbbbb")
    outcome = auto_start.run(evidence(), Store(), starter(intake.folder, events))
    assert outcome["request_id"] == first and events == [first]
    # The approval is used up, even for another identical request.
    assert auto_start.run(evidence(), Store(), pytest.fail)["auto_start"] == "no-eligible-request"
    assert second not in events


def test_failed_start_is_not_retried(intake):
    ident = intake()

    def broken(_):
        raise ValueError("fixture")

    with pytest.raises(ValueError):
        auto_start.run(evidence(), Store(), broken)
    assert auto_start.run(evidence(), Store(), pytest.fail)["auto_start"] == "no-eligible-request"
    item = json.loads((intake.folder / (ident + ".json")).read_text())
    assert item["status"] == "waiting" and item["auto_start"]
    # Clearing the item alone does not give a second attempt.
    del item["auto_start"]
    (intake.folder / (ident + ".json")).write_text(json.dumps(item))
    assert auto_start.run(evidence(), Store(), pytest.fail)["auto_start"] == "no-eligible-request"


@pytest.mark.parametrize("override", [
    {"request": request_text(SPEC + " 그리고 배포")},
    {"request": request_text() + " 추가 지시"},
    {"request": SPEC},
    {"request": request_text(aid="A-20261205-002")},
    {"project": "other"},
    {"from": "openclaw"},
    {"status": "discarded"},
])
def test_unapproved_request_is_left_alone(intake, override):
    intake(**override)
    assert auto_start.run(evidence(), Store(), pytest.fail)["auto_start"] == "no-eligible-request"
    assert not (intake.folder.parent / "auto-start").exists()


@pytest.mark.parametrize("override", [
    {"stage": "APPS-RELEASE"},
    {"title": "[sample] A4 중간 시연"},
    {"mission": "other"},
    {"detail": ""},
    {"detail": "(가림)"},
])
def test_card_must_describe_the_request(override):
    item = {"project": "sample", "request": request_text()}
    assert auto_start.matches(item, card())
    assert not auto_start.matches(item, card(**override))


def test_long_project_name_matches_on_the_full_title():
    name = "a" * 28
    row = card(mission=name[:20], title=f"[{name}] A4 PRD 착수")
    assert auto_start.matches({"project": name, "request": request_text()}, row)
    assert not auto_start.matches({"project": name[:-1] + "b", "request": request_text()}, row)


@pytest.mark.parametrize("work", [
    {"state": "vacation"}, {"state": "finishing"}, {"pending": True}, {"generated_at": 1}, {"active": False},
])
def test_vacation_and_stale_state_block(intake, work):
    intake()
    assert auto_start.run(evidence(**work), Store(), pytest.fail)["auto_start"] != "attempted"
    assert not (intake.folder.parent / "auto-start").exists()


def test_running_mission_blocks(intake):
    intake()
    assert auto_start.run(evidence(), Store([{"status": "RUNNING"}]), pytest.fail) == {
        "auto_start": "mission-running"}


def test_quota_gate_precedes_the_attempt(intake, monkeypatch):
    intake()
    monkeypatch.setattr(apps, "external_apps_snapshot", lambda: {})
    monkeypatch.setattr(sys, "argv", ["apps.py", "auto-start"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(evidence()).encode())))
    monkeypatch.setattr(auto_start, "run", pytest.fail)
    with pytest.raises(SystemExit) as stopped:
        apps.main()
    assert stopped.value.code == tick.HELD == apps.HELD
    assert not (intake.folder.parent / "auto-start").exists()


def database(status="확정", blocked="Apps 한도 갱신 대기 (%s) · NAS Apps Director에서 사람 시작 대기" % AID,
             decisions=(("confirm", "done"),), **work):
    now = time.time()
    state = {"checked_at": now, "generated_at": now, "received_at": now, "state": "working", "pending": False,
             "development": [{"blocked": blocked, "history": f"A4 PRD 착수: {AID} · 확정"}]}
    return {"work": dict(state, **work), "approvals": [card(status)],
            "decisions": [{"approval": AID, "decision": d, "status": s} for d, s in decisions]}


@pytest.fixture
def host(tmp_path, monkeypatch):
    control = tmp_path / "control"
    control.mkdir()
    (control / "enabled").write_text("on\n")
    state = {"row": database("대기", decisions=()), "runs": []}
    monkeypatch.setattr(tick.quota_tick, "read_database", lambda sql: state["row"])

    def run(command, **kwargs):
        state["runs"].append((command, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(command, state.get("code", 0))

    monkeypatch.setattr(tick.subprocess, "run", run)

    def once():
        return tick.tick(Path("/private/compose.yaml"), control, Path("/private/env"))

    state.update(control=control, once=once)
    return state


@pytest.mark.parametrize("switch", [None, "", "off", "1"])
def test_switch_is_off_by_default(host, monkeypatch, switch):
    path = host["control"] / "enabled"
    path.unlink() if switch is None else path.write_text(switch)
    monkeypatch.setattr(tick.quota_tick, "read_database", pytest.fail)
    assert host["once"]() == 0 and not host["runs"]


def test_confirmed_card_seen_pending_runs_one_container(host):
    assert host["once"]() == 0 and not host["runs"]
    host["row"] = database()
    assert host["once"]() == 0
    command, sent = host["runs"][0]
    assert command[-2:] == ["director", "auto-start"] and tick.JOB in command
    assert [Path(command[i + 1]).name for i, part in enumerate(command) if part == "-f"] == [
        "compose.yaml", "compose.mac.yaml", "compose.company.yaml", "compose.yaml"]
    assert sent["work"]["active"] is True and sent["approvals"][0]["id"] == AID


@pytest.mark.parametrize("change", [
    {"decisions": ()},
    {"decisions": (("confirm", "queued"),)},
    {"decisions": (("reject", "done"),)},
    {"decisions": (("confirm", "done"), ("discard", "queued"))},
    {"status": "대기"},
    {"blocked": "휴가 중 — 복귀 뒤 Director 접수"},
    {"blocked": "NAS 자동 시작 실패(재시도 없음) · 사람 확인 필요"},
    {"state": "vacation"},
    {"pending": True},
])
def test_host_requires_owner_confirmation_and_waiting_work(host, change):
    host["once"]()
    host["row"] = database(**change)
    host["once"]()
    assert not host["runs"]


def test_card_changed_or_never_seen_pending_is_refused(host):
    host["row"] = database()
    host["once"]()
    assert not host["runs"]
    host["row"] = database("대기", decisions=())
    host["once"]()
    host["row"] = database()
    host["row"]["approvals"] = [card(detail="바뀐 본문")]
    host["once"]()
    assert not host["runs"]


def test_busy_run_keeps_pinning_but_starts_nothing(host):
    host["once"]()
    host["row"] = database()
    with (host["control"] / "auto-start-run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert host["once"]() == 0
    assert not host["runs"] and AID in json.loads((host["control"] / "auto-start-pins.json").read_text())


def test_each_approval_gets_one_run_but_a_hold_is_retried(host):
    host["once"]()
    host["row"] = database()
    host["code"] = tick.HELD
    assert host["once"]() == 0 and len(host["runs"]) == 1
    host["code"] = 1
    assert host["once"]() == 1 and len(host["runs"]) == 2
    assert host["once"]() == 0 and len(host["runs"]) == 2
    assert f"{AID} exit=1" in (host["control"] / "runs.log").read_text()


def test_detached_run_returns_at_once_and_keeps_the_run_lock(host, monkeypatch, tmp_path):
    release, done = tmp_path / "release", tmp_path / "done"

    def slow(command, **kwargs):
        deadline = time.time() + 20
        while not release.exists() and time.time() < deadline:
            time.sleep(0.05)
        done.touch()
        return subprocess.CompletedProcess(command, 0)

    host["once"]()
    host["row"] = database()
    monkeypatch.setattr(tick.subprocess, "run", slow)
    assert tick.tick(Path("/private/compose.yaml"), host["control"], Path("/private/env"), detach=True) == 0
    assert not done.exists()
    with (host["control"] / "auto-start-run.lock").open("a") as lock:
        with pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.touch()
        fcntl.flock(lock, fcntl.LOCK_EX)
    assert done.exists()


@pytest.mark.skipif(not shutil.which("initdb"), reason="local PostgreSQL unavailable")
def test_evidence_statement_runs_on_postgres(tmp_path):
    import tempfile
    base = Path(tempfile.mkdtemp(prefix="pg", dir="/tmp"))
    data = base / "data"
    run = lambda *cmd: subprocess.run(cmd, check=True, capture_output=True, text=True,
                                      env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "LC_ALL": "C"})
    try:
        run("initdb", "-D", str(data), "-U", "fixture", "-A", "trust", "-E", "UTF8", "--locale=C")
        run("pg_ctl", "-D", str(data), "-l", str(base / "log"), "-o", f"-k {base} -h ''", "-w", "start")
        try:
            psql = ("psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", str(base), "-U", "fixture", "-d", "postgres")
            snapshot = json.dumps({"approvals": [card()], "vacation": {"divisions": [{"id": "apps", "state": "working"}]},
                                   "app_team": {"development": []}}, ensure_ascii=False)
            run(*psql, "-c", "CREATE TABLE ops_snapshots(kind text, source text, data jsonb,"
                " generated_at timestamptz, received_at timestamptz);"
                " CREATE TABLE ops_actions(kind text, payload jsonb, status text,"
                " requested_at timestamptz DEFAULT now(), finished_at timestamptz);"
                f" INSERT INTO ops_snapshots VALUES ('company','papercode-company','{snapshot}',now(),now());"
                " INSERT INTO ops_actions(kind,payload,status) VALUES ('company_decision',"
                f" '{{\"approval\":\"{AID}\",\"decision\":\"confirm\"}}','done')")
            raw = json.loads(run(*psql, "-Atc", tick.EVIDENCE_SQL).stdout)
        finally:
            run("pg_ctl", "-D", str(data), "-m", "immediate", "stop")
    finally:
        shutil.rmtree(base, ignore_errors=True)
    assert raw["work"]["state"] == "working" and raw["work"]["pending"] is False
    assert raw["approvals"] == [card()]
    assert raw["decisions"] == [{"approval": AID, "decision": "confirm", "status": "done"}]
