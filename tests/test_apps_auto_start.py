import fcntl
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import threading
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
    monkeypatch.setattr(auto_start, "registered", lambda item: True)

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
    return {"work": dict(state, **work), "approvals": [card(body_sha256=auto_start.body_fingerprint(SPEC))]}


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
    assert auto_start.matches(item, evidence()["approvals"][0])
    assert not auto_start.matches(item, dict(evidence()["approvals"][0], **override))


def test_long_project_name_matches_on_the_full_title():
    name = "a" * 28
    row = card(mission=name[:20], title=f"[{name}] A4 PRD 착수", body_sha256=auto_start.body_fingerprint(SPEC))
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
            "decisions": [{"approval": AID, "decision": d, "status": s, "requested_at": now,
                           "body_sha256": auto_start.body_fingerprint(SPEC)} for d, s in decisions]}


@pytest.fixture
def host(tmp_path, monkeypatch):
    control = tmp_path / "control"
    control.mkdir()
    state = {"row": database("대기", decisions=()), "runs": []}
    monkeypatch.setattr(tick.quota_tick, "read_database", lambda sql: state["row"])
    monkeypatch.setattr(tick, "enough_memory", lambda: True)

    def run(command, **kwargs):
        state["runs"].append((command, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(command, state.get("code", 0))

    monkeypatch.setattr(tick.subprocess, "run", run)

    def once():
        return tick.tick(Path("/private/compose.yaml"), control, Path("/private/env"))

    state.update(control=control, once=once)
    return state


def test_pause_stops_work_before_reading_database(host, monkeypatch):
    (host["control"] / "paused").touch()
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


def test_fast_confirmation_uses_decision_body_digest_without_a_pending_pin(host):
    host["row"] = database()
    host["row"]["decisions"][0].pop("body_sha256")
    host["once"]()
    assert not host["runs"]
    host["row"] = database()
    host["once"]()
    assert len(host["runs"]) == 1
    assert not (host["control"] / "auto-start-pins.json").exists()


def test_card_changed_since_pending_is_refused(host):
    host["row"] = database("대기", decisions=())
    host["once"]()
    host["row"] = database()
    host["row"]["approvals"] = [card(detail="바뀐 본문")]
    host["once"]()
    assert not host["runs"]


def test_pause_resumes_only_live_demand_and_never_replays_a_used_decision(host):
    host["once"]()
    host["row"] = database()
    pause = host["control"] / "paused"
    pause.touch()
    assert host["once"]() == 0
    pause.unlink()
    live = host["row"]
    host["row"] = database(blocked="개발 완료")
    assert host["once"]() == 0
    assert not host["runs"]
    host["row"] = live
    assert host["once"]() == 0 and len(host["runs"]) == 1
    pause.touch()
    host["once"]()
    pause.unlink()
    assert host["once"]() == 0 and len(host["runs"]) == 1


def test_old_confirmations_are_not_replayed_on_first_unpaused_tick(host):
    host["row"] = database()
    host["row"]["decisions"][0]["requested_at"] -= 1
    assert host["once"]() == 0 and not host["runs"]


def test_ui_card_title_and_current_history_are_accepted(host):
    host["row"]["approvals"] = [card("대기", title="[sample] A4 UI 구성 결재")]
    host["once"]()
    host["row"] = database()
    host["row"]["work"]["development"][0]["history"] = f"A4 UI 구성 결재: {AID} · 확정"
    host["row"]["approvals"] = [card(title="[sample] A4 UI 구성 결재")]
    assert host["once"]() == 0 and len(host["runs"]) == 1
    assert auto_start.matches({"project": "sample", "request": request_text()}, host["runs"][0][1]["approvals"][0])


def test_low_memory_blocks_launch_without_consuming_the_decision(host, monkeypatch):
    host["once"]()
    host["row"] = database()
    monkeypatch.setattr(tick, "enough_memory", lambda: False)
    assert host["once"]() == 0 and not host["runs"]
    assert not (host["control"] / "attempted").exists()


def test_unregistered_or_unconfigured_project_cannot_be_claimed(intake, monkeypatch):
    ident = intake()
    monkeypatch.setattr(auto_start, "registered", lambda item: False)
    assert auto_start.run(evidence(), Store(), pytest.fail) == {
        "auto_start": "project-verification-unavailable", "request_id": ident}
    assert not (intake.folder.parent / "auto-start").exists()


def test_host_requires_verification_setup_before_selecting_project(tmp_path):
    (tmp_path / "data").mkdir()
    project = tmp_path / "projects/sample"
    project.mkdir(parents=True)
    registry = tmp_path / "data/projects.json"
    entry = {"path": "/projects/sample", "verification_command": ["test-tool"]}
    registry.write_text(json.dumps({"sample": entry}))
    assert not tick.project_ready(tmp_path, card())
    registry.write_text(json.dumps({"sample": dict(entry, mac_source=["Sources/**"])}))
    assert tick.project_ready(tmp_path, card())


@pytest.mark.parametrize("short,weekly,allowed", [(84, 84, True), (89, 84, True), (90, 0, False), (0, 85, False)])
def test_automatic_quota_uses_stricter_intersection(short, weekly, allowed):
    now = time.time()
    provider = {"checked_at": now, "status": "allowed", "windows": [
        {"label": label, "used_percent": used, "resets_at": now + 60}
        for label, used in (("5시간", short), ("주간", weekly))]}
    snapshot = {"providers": {"OPENAI": provider, "ANTHROPIC": provider}}
    assert (auto_start.quota_reason(snapshot, now) is None) is allowed


def test_exact_decision_digest_rejects_normalization_equivalent_body(intake):
    changed = SPEC.replace("하나를   고친다", "하나를 고친다")
    assert auto_start.normalize(changed) == auto_start.normalize(SPEC)
    intake(request=request_text(changed))
    assert auto_start.run(evidence(), Store(), pytest.fail)["auto_start"] == "no-eligible-request"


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


def test_worker_holds_the_run_lock_until_the_container_exits(host, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(command, **kwargs):
        started.set()
        assert release.wait(5)
        return subprocess.CompletedProcess(command, 0)

    host["once"]()
    host["row"] = database()
    monkeypatch.setattr(tick.subprocess, "run", slow)
    worker = threading.Thread(target=host["once"])
    worker.start()
    try:
        assert started.wait(5)
        with (host["control"] / "auto-start-run.lock").open("a") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert (host["control"] / "runs.log").is_file()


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
    assert raw["decisions"][0] == {"approval": AID, "decision": "confirm", "status": "done",
                                   "body_sha256": None, "memo": None, "requested_at": raw["decisions"][0]["requested_at"]}
    assert type(raw["decisions"][0]["requested_at"]) in (float, int)



def test_cron_delegates_after_releasing_the_run_lock(host, monkeypatch):
    host["once"]()
    host["row"] = database()
    control = host["control"]
    called = []

    def delegate(*arguments):
        with (control / "auto-start-run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        called.append(arguments)
        return 0

    monkeypatch.setattr(tick, "schedule", delegate)
    paths = Path("/private/compose.yaml"), control, Path("/private/env")
    assert tick.tick(*paths, delegate=True) == 0
    assert called == [paths]
    assert not (control / "attempted").exists()
    assert host["once"]() == 0 and len(host["runs"]) == 1


def test_delegation_uses_one_transient_unit_without_approval_payload(tmp_path, monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs == {"stdin": subprocess.DEVNULL}
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(tick.subprocess, "run", run)
    paths = [tmp_path / name for name in ("compose.yaml", "control", "env")]
    assert tick.schedule(*paths) == 0
    command, = calls
    assert command[:3] == ["sudo", "-n", "/usr/bin/systemd-run"]
    assert "--collect" in command and "--no-block" in command
    assert f"--unit={tick.JOB}-worker" in command
    assert command[-4:] == [*map(str, paths), "--launch-only"]



def test_scoped_mac_resume_requires_matching_mission_and_result(tmp_path):
    mission = "MSN-261212111230-927ADEAE"
    request = "dc284078-1274-4b53-bd15-55562a64603e"
    missions = tmp_path / "data/missions"
    missions.mkdir(parents=True)
    record = missions / (mission + ".json")
    record.write_text(json.dumps({"mission_id": mission, "status": "BLOCKED", "apps_mac_wait": True,
                                  "source": "apps:sample", "blocked_reason": f"Mac wait ({request})"}))
    folder = tmp_path / "mac-mailbox" / request
    folder.mkdir(parents=True)
    item = {"request": request, "app": "sample", "sourceSha256": "a" * 64}
    (folder / "request.json").write_text(json.dumps(item))
    (folder / "result.json").write_text(json.dumps({**item, "status": "passed"}))
    assert tick.scoped_resume(tmp_path) is None
    item["scope"] = {"mission": mission}
    (folder / "request.json").write_text(json.dumps(item))
    assert tick.scoped_resume(tmp_path) == (mission, request)
    (folder / "result.json").write_text(json.dumps({**item, "status": "passed", "sourceSha256": "b" * 64}))
    assert tick.scoped_resume(tmp_path) is None

def test_tick_resumes_one_due_apps_limit_mission(tmp_path, host, monkeypatch):
    folder = tmp_path / "data/missions"
    folder.mkdir(parents=True)
    make = lambda n: f"MSN-26121211123{n}-927ADEAE"

    def record(n, after, **fields):
        mid = make(n)
        row = dict(mission_id=mid, source="apps:sample", status="BLOCKED",
                   blocked_reason="USAGE_LIMIT_GUARD: OPENAI 5시간 90%",
                   limit_wait={"resume_after": after, "auto_resume": True})
        (folder / (mid + ".json")).write_text(json.dumps(dict(row, **fields)))

    now = time.time()
    record(0, now + 3600)
    record(1, now - 60, stop_requested=True)
    record(2, now - 60, source="discord")
    record(3, now - 60)
    record(4, now - 60)
    assert tick.due_limit_resume(tmp_path, now) == make(3)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, tick.HELD)

    monkeypatch.setattr(tick.subprocess, "run", run)
    args = (Path("/private/compose.yaml"), host["control"], Path("/private/env"))
    with (host["control"] / "button-run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert tick.tick(*args, state=tmp_path) == 0
        assert not commands
    assert tick.tick(*args, state=tmp_path) == 0
    assert [command[-4:] for command in commands] == [["director", "resume", make(3), "--automatic"]]

def test_plan_alone_cannot_start():
    item = {"project": "sample", "request": request_text()}
    assert not auto_start.matches(item, card(title="[sample] A4 기획 승인"))
    assert not auto_start.matches(item, card(stage="APPS-PLAN"))


DESIGN = "기획 확정: 초기 시안\n화면: 전체|목록\n목업 SHA256: " + "a" * 64
FINAL = f"승인 시안: A-20261224-001 SHA256 {auto_start.body_fingerprint(DESIGN)}\nDirector 미션: MSN-1"
MEMO = "글자를 크게\n\n  목록 간격 넓게"


def final_card(status="수정 요청", **override):
    return card(status, stage="APPS-FINAL", title="[sample] A5 최종 완성", detail=FINAL, **override)


def revision_text(memo=MEMO, design=DESIGN, final=FINAL):
    return (f"최종 완성 수정 요청 · 결재 본문 SHA256 {auto_start.body_fingerprint(final)}\n수정 내용:\n"
            f"{auto_start.quote_memo(memo)}\n승인 시안:\n{design}")


def test_design_confirmation_starts_and_other_decisions_do_not():
    detail = auto_start.normalize(SPEC)
    row = card(stage="APPS-DESIGN", title="[sample] A4 초기 시안", detail=detail, body_sha256=auto_start.body_fingerprint(SPEC))
    item = {"project": "sample", "request": request_text()}
    assert auto_start.matches(item, row)
    assert not auto_start.matches(item, dict(row, decision="revise"))


def test_final_revision_must_repeat_the_owner_memo_and_the_approved_design():
    row = final_card(body_sha256=auto_start.body_fingerprint(FINAL), decision="revise", memo=MEMO)
    item = lambda **change: {"project": "sample", "request": request_text(revision_text(**change))}
    assert auto_start.matches(item(), row)
    assert not auto_start.matches(item(memo=MEMO + "\n배포도 해 줘"), row)
    assert not auto_start.matches(item(design=DESIGN + "\n화면: 추가"), row)
    assert not auto_start.matches(item(final=FINAL + " "), row)
    assert not auto_start.matches(item(), dict(row, decision="confirm"))
    assert not auto_start.matches(item(), dict(row, memo=None))
    # A confirmed final card can never start a mission, even with a matching body.
    assert not auto_start.matches({"project": "sample", "request": request_text(FINAL)}, dict(row, decision="confirm"))


def test_host_accepts_only_the_decision_that_starts_work():
    now = time.time()
    def decide(kind, status="done", **extra):
        return dict({"approval": AID, "decision": kind, "status": status, "requested_at": now, "memo": MEMO,
                     "body_sha256": auto_start.body_fingerprint(FINAL)}, **extra)
    def board(said):
        return [{"blocked": f"Apps 한도 갱신 대기 ({AID}) · Director 자동 시작 대기", "history": f"A4 초기 시안: A-20261224-001 · 확정 / A5 최종 완성: {AID} · {said}"}]
    ask = lambda row, made, said="수정 요청": tick.confirmed([row], made, board(said), {}, now - 60)
    found = ask(final_card(), [decide("hold"), decide("revise")])
    assert [(row["decision"], row["memo"]) for row in found] == [("revise", MEMO)]
    assert ask(final_card("확정"), [decide("confirm")], "확정") == []
    assert ask(final_card(), [decide("revise"), decide("revise")]) == []
    assert ask(final_card(), [decide("revise", "running")]) == []
    assert ask(final_card("대기"), [decide("hold")]) == []
    assert tick.quota_tick.approved_demand(board("수정 요청")) == {AID}
    assert tick.quota_tick.approved_demand(board("확정")) == set()


def test_new_stages_start_here_only_when_the_owner_turns_the_reserve_on(host):
    design = dict(stage="APPS-DESIGN", title="[sample] 물준날 · A4 초기 시안")

    def renamed(row):
        row["approvals"][0].update(design)
        history = row["work"]["development"][0]
        history["history"] = history["history"].replace("A4 PRD 착수", "A4 초기 시안")
        return row
    host["row"] = renamed(database("대기", decisions=()))
    assert host["once"]() == 0
    host["row"] = renamed(database())
    assert host["once"]() == 0 and not host["runs"]
    (host["control"] / auto_start.RESERVE_FLAG).touch()
    assert host["once"]() == 0 and len(host["runs"]) == 1


def test_title_label_accepts_the_app_name_and_nothing_else():
    label = auto_start.title_label
    assert label("APPS-DESIGN", "sample", "[sample] 물준날 · A4 초기 시안") == label("APPS-DESIGN", "sample", "[sample] A4 초기 시안") == "A4 초기 시안"
    assert label("APPS-DESIGN", "sample", "[other] 물준날 · A4 초기 시안") is None
    assert label("APPS-FINAL", "sample", "[sample] 물준날 · A4 초기 시안") is None
