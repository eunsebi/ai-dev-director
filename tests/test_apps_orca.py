"""Apps development on the Mac with a fake Orca, fake usage reader, fake build tools and a moved clock."""

import base64
import hashlib
import importlib.util
import json
import os
import re
import struct
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core import apps_guard, apps_orca, apps_runners, apps_work as work
from core.apps_design_render import render
from core.apps_mac_exchange import digest, read_json, write_json
from core.apps_mac_runner import TrialRunner

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mac_test = load("mac_test_apps", "deploy/apps-director/mac_test.py")
work_tick = load("apps_work_tick", "deploy/apps-director/apps_work_tick.py")
START = datetime(2026, 12, 24, 1, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 1024, 1024) + b"\0" * 9
SCREENS = [PNG + b"one", PNG + b"two"]
PACK = json.dumps({"app": "물준날", "rules": {"색": {"강조": "#1F8A5B"}}}, ensure_ascii=False).encode()
PLAN = "기획".encode()
DESIGN = ("물준날 iPhone 앱 만들어줘.\n앱 이름: 물준날\n화면: 오늘|할 일|날짜|물 줬어요|설정\n화면: 설정|알림|처리방침|바꾸기|오늘\n"
          f"디자인 규칙 SHA256: {digest(PACK)}\n기획서 SHA256: {digest(PLAN)}\n기획 확정: 초기 시안\n목업 SHA256: " + " ".join(digest(s) for s in SCREENS))
MEMO = "글자를 크게 해 줘"


class Server:
    """The approval server: Mac-use decisions and the owner's recorded decisions."""

    def __init__(self):
        self.mac, self.decisions, self.requests, self.paused = "wait", {}, {}, False

    def decide(self, approval, text, decision, memo=""):
        self.decisions[(approval, digest(text.encode()), decision)] = digest(memo.encode())

    def post(self, action, body):
        if action == "evidence":
            memo = self.decisions.get((body["approval"], body["sha256"], body["decision"]))
            return {"confirmed": memo is not None, "approval": body["approval"], "memo_sha256": memo}
        if action == "paused":
            return {"paused": self.paused}
        if body.get("sourceApproval"):
            return {"sourceApproval": 1}
        if action == "request":
            self.requests[body["request"]] = body
            return body
        row = self.requests[body["request"]]
        return {**row, "decision": self.mac, "authorization": "discord", "approvedAt": "2026-12-24T01:00:00+00:00"}


class Orca:
    """Behaves like the Orca CLI wrapper, with workers the test plays itself."""

    def __init__(self):
        self.levels = []
        self.up, self.jobs, self.live, self.added, self.notes, self.halted = True, [], {}, [], {}, []
        self.slow = False  # a closed terminal whose worker has not ended yet

    def available(self):
        return self.up

    def add(self, path):
        self.added.append(str(path))

    def branch(self, path, name):
        target = path.parent / "worktrees" / name
        subprocess.run(["git", "worktree", "add", "-q", "-b", name, str(target), "main"], cwd=path, check=True)

    def remove(self, path):
        subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=Path(path).parents[1] / "sample", check=True)

    def working(self, path):
        return self.live.get(str(path)) == "working"

    def ended(self, path, nonce):
        return self.notes.get(nonce)

    def halt(self, path, nonce):
        self.halted.append(str(path))
        self.notes[nonce] = {"code": 143, "stopped": True}
        self.live.pop(str(path))

    def stop(self, path):
        if not self.slow:
            self.live.pop(str(path), None)

    def launch(self, agent, path, prompt, nonce, signal, title, level):
        assert not self.working(path), "two workers in one folder"
        assert str(signal) in prompt and nonce in signal.name
        self.jobs.append((agent, Path(path), prompt))
        self.levels.append(level)
        self.live[str(path)] = "working"


class Limits(apps_orca.Limits):
    def __init__(self, clock):
        self.clock, self.used = clock, {"ANTHROPIC": (10, 10), "OPENAI": (10, 20)}

    def read(self):
        now = self.clock().timestamp()
        return {name: {"checked_at": now, "status": "ok", "windows": [
            {"label": "5시간", "used_percent": five, "resets_at": now + 3600}, {"label": "주간", "used_percent": week, "resets_at": now + 86400}]}
            for name, (five, week) in self.used.items()}


class Tools:
    def __init__(self, state):
        self.state, self.runs, self.builds, self.broken, self.error = state, 0, 0, [], None

    def test(self, folder):
        self.runs += 1
        failures = self.broken.pop(0) if self.broken else []
        passed = [name for name in (*apps_orca.REQUIRED, apps_orca.LAYOUT_TEST) if name not in failures]
        return {"passed": passed, "failures": failures, "ok": not failures, "errors": []}

    def simulate(self, folder, app, name, numbers, out):
        self.opened = getattr(self, "opened", 0) + 1
        if getattr(self, "simulator", None):
            return self.simulator.pop(0)
        out.mkdir(parents=True, exist_ok=True)
        for number in ("first", *numbers):
            (out / f"{number}.png").write_bytes(PNG)
        return {"shots": numbers}

    def build(self, folder, app, bundle, name):
        assert name == "물준날"  # the Home Screen name
        self.builds += 1
        if self.error:
            return {"error": self.error, "detail": "Sources/InstallCore/A.swift:3:5: error: cannot find 'x' in scope"}
        sha = hashlib.sha256(apps_orca.git(folder, "rev-parse", "HEAD").encode()).hexdigest()
        path = self.state / "ios-install-builds" / app / bundle / sha / "install.zip"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"signed app")
        return {"artifact_path": str(path), "artifact_sha256": digest(b"signed app"), "source_sha256": sha}


class World:
    def __init__(self, tmp_path):
        self.now, self.server, self.orca, self.played = START, Server(), Orca(), 0
        self.slept, self.boot = 0, "first"
        self.mailbox, self.nas, self.state, self.root = (tmp_path / n for n in ("mailbox", "nas", "mac", "Apps"))
        for path in (self.mailbox, self.nas, self.state, self.root):
            path.mkdir(mode=0o700)
        self.limits, self.tools = Limits(lambda: self.now), Tools(self.state)
        self.trial = TrialRunner("https://fixture.invalid", "fixture-only", self.state / "consumed.db")
        self.trial.post = self.server.post
        self.server.decide("A-20261224-001", DESIGN, "confirm")

    def call(self, message):
        return mac_test.mailbox_call(self.mailbox, json.loads(json.dumps(message)))

    def publish(self, bundle="A-20261224-001", app="sample", *, order=None, **files):
        order = {"app": app, "name": "물준날", "bundle": bundle, "kind": "new", "approval": "A-20261224-001",
                 "approval_sha256": digest(DESIGN.encode()), "design_approval": "A-20261224-001",
                 "design_sha256": digest(DESIGN.encode()), "memo": "", "round": 0, **(order or {})}
        content = {"order.json": json.dumps(order, ensure_ascii=False).encode(), "approval.md": DESIGN.encode(), "plan.md": PLAN,
                   "design.json": PACK, "screens/01.png": SCREENS[0], "screens/icon.png": SCREENS[1], **files}
        return work_tick.handle({"action": "publish", "kind": work.DEVELOP, "bundle": bundle, "app": app, "name": "물준날",
                                 "files": {name: base64.b64encode(body).decode() for name, body in content.items()}},
                                self.mailbox, self.nas, lambda _: self.trial)

    def revision(self, final, bundle="A-20261225-001"):
        self.server.decide("A-20261225-001", final, "revise", MEMO)
        return self.publish(bundle, order={"kind": "revision", "approval": "A-20261225-001", "approval_sha256": digest(final.encode()), "memo": MEMO, "round": 1},
                            **{"approval.md": final.encode(), "design.md": DESIGN.encode()})

    def step(self, minutes=2):
        self.now += timedelta(minutes=minutes)
        results = []
        for manifest in self.call({"action": "list"}):
            results.append(self.receive(manifest))
        return results

    def receive(self, manifest):
        path = self.state / (manifest["request"] + ".json")
        if path.exists():
            return apps_orca.upload(work.validate(read_json(path), manifest), manifest, self.call)
        return apps_orca.develop(manifest, {"root": str(self.root)}, self.state, self.trial, self.call,
                                 runner=self.orca, limits=self.limits, tools=self.tools, now=self.now)

    def status(self, bundle="A-20261224-001"):
        return work.status(self.mailbox, self.nas, work.DEVELOP, bundle, self.now)

    def finish(self, change=True, **result):
        """The newest worker does its job and reports."""
        agent, path, prompt = self.orca.jobs[-1]
        self.played = len(self.orca.jobs)
        self.play(agent, path, prompt, change, **result)

    def play(self, agent, path, prompt, change=True, **result):
        signal = Path(re.search(r"넘어간다: (.+)", prompt)[1])
        if "커밋도 하지 않는다" in prompt:
            change = False
        if change:
            (path / f"{signal.stem}.swift").write_text("// 오늘 설정\n")
            icon = path / "Sources/InstallApp/Assets.xcassets/AppIcon.appiconset/icon.png"
            icon.parent.mkdir(parents=True, exist_ok=True)
            icon.write_bytes(PNG)
            (path / "Sources/InstallApp/PrivacyInfo.xcprivacy").write_text("ok")
            (path / "Sources/InstallApp/App.swift").write_text('let names = ["오늘", "설정"]\n')
        if "작업을 나눈다" in prompt:
            result.setdefault("features", [{"id": "records", "title": "기록 저장", "work": "기록 화면과 시험"}, {"id": "settings", "title": "설정 화면", "work": "설정과 결제"}])
        if "만들지 않은 검토자" in prompt:
            result.setdefault("verdict", "pass")
            result.setdefault("findings", [])
            result.setdefault("repeated", "true")
            result.setdefault("criteria", {key: "Sources/InstallApp/App.swift:1 확인" for key in apps_orca.CRITERIA})
        if "만들지 않은 화면 검사자" in prompt:
            result.setdefault("verdict", "pass")
            result.setdefault("findings", [])
            result.setdefault("screens", {"first": "시작", "01": "오늘 목록"})
        signal.write_text(json.dumps({"status": "done", "summary": "완료", **result}, ensure_ascii=False))
        self.orca.live[str(path)] = "done"

    def run(self, limit=60, until=None):
        """Every worker succeeds at once until the bundle ends."""
        for _ in range(limit):
            self.step()
            if until and until():
                return
            for job in self.orca.jobs[self.played:]:
                self.play(*job)
            self.played = len(self.orca.jobs)
            if self.status()["state"] == "passed":
                return
        raise AssertionError(self.status())


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = World(tmp_path)
    # The Mac of the test: awake as long as its clock runs, unless a test puts it to sleep or restarts it.
    monkeypatch.setattr(apps_orca.Run, "awake", lambda _: (world.now - START).total_seconds() - world.slept)
    monkeypatch.setattr(apps_orca.Run, "boot", lambda _: world.boot)
    return world


def phase(world, app="sample"):
    return read_json(world.state / "apps-dev" / f"{app}.json")["phase"]


def test_one_app_goes_from_the_approved_design_to_an_install_file(world):
    world.publish()
    assert world.step() == ["step"]
    assert world.status()["state"] == "waiting" and "20분" in world.status()["detail"]
    assert not world.orca.jobs and not (world.root / "sample").exists()
    world.server.mac = "run"
    world.run()
    row = world.status()
    build = row["build"]
    assert Path(build["artifact_path"]).is_file() and build["source_path"] == str(world.root / "sample")
    assert set(apps_orca.CRITERIA) == set(build["criteria"]) and set(apps_orca.REQUIRED) <= set(build["tests"])
    # Makers never review their own part, and both AIs made something.
    data = read_json(world.state / "apps-dev/sample.json")
    assert set(data["reviews"]) == {"claude", "codex"} and all(maker != row["reviewer"] for maker, row in data["reviews"].items())
    # One worker per task: no key was launched twice.
    names = [re.search(r"\.orca-work/(.+)-[0-9a-f]{12}\.json", prompt)[1] for _, _, prompt in world.orca.jobs]
    assert len(names) == len(set(names)) and names[:2] == ["plan", "skeleton"]
    rules = (world.root / "sample/docs/RULES.md").read_text()
    assert "설정 화면이 있고" in rules and "저장한 결과가 화면에" in rules and "삭제한 결과가 화면에" in rules
    assert (world.root / "sample/docs/design.json").read_bytes() == PACK
    assert all(str(path).startswith(str(world.root)) for _, path, _ in world.orca.jobs)
    # Nothing is left to do, and publishing the same bundle again starts nothing.
    assert world.step() == [] and world.publish()["request"] == row["request"]
    assert world.step() == []


def test_the_mac_refuses_an_order_whose_fingerprint_or_decision_does_not_match(world):
    world.server.mac = "run"
    world.server.decisions.clear()
    world.publish()
    world.step()
    assert "확정 결재 기록을 서버에서 확인하지 못함" in world.status()["detail"] and not world.orca.jobs
    # A design the owner did not see: the picture differs from the signed fingerprint.
    world.server.decide("A-20261224-001", DESIGN, "confirm")
    world.publish("A-20261224-009", "other", **{"screens/01.png": PNG + b"swapped"})
    manifest = next(m for m in world.call({"action": "list"}) if m["target"] == "other")
    world.receive(manifest)
    assert not world.orca.jobs and not (world.root / "other").exists()
    assert work.status(world.mailbox, world.nas, work.DEVELOP, "A-20261224-009")["state"] == "waiting"
    changed = DESIGN.replace("할 일", "광고")
    world.publish("A-20261224-010", "third", order={"approval_sha256": digest(changed.encode()), "design_sha256": digest(changed.encode())},
                  **{"approval.md": changed.encode()})
    world.receive(next(m for m in world.call({"action": "list"}) if m["target"] == "third"))
    assert not world.orca.jobs


def test_mac_off_orca_closed_or_a_dead_worker_never_starts_a_second_worker(world):
    world.server.mac = "run"
    world.publish()
    world.step()
    assert len(world.orca.jobs) == 1
    world.step()
    assert len(world.orca.jobs) == 1 and world.status()["state"] == "working"
    # Orca is closed: wait, do not guess.
    world.orca.up = False
    world.step(600)
    assert len(world.orca.jobs) == 1 and "Orca가 꺼져" in world.status()["detail"]
    world.orca.up = True
    # Orca came back but its workers are gone: the same step goes on with one new worker.
    world.orca.live.clear()
    world.step()
    assert len(world.orca.jobs) == 2 and "앞선 작업자가 중간에 멈췄을 수" in world.orca.jobs[1][2]
    # The old worker's late result file is not used for the new attempt.
    agent, path, prompt = world.orca.jobs[0]
    Path(re.search(r"넘어간다: (.+)", prompt)[1]).write_text('{"status": "done"}')
    world.step()
    assert phase(world) == "plan" and len(world.orca.jobs) == 2


def test_a_crash_right_after_claiming_continues(world, monkeypatch):
    world.server.mac = "run"
    world.publish()
    monkeypatch.setattr(apps_orca.Run, "layout", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        world.step()
    monkeypatch.undo()
    world.step()
    assert phase(world) == "plan" and len(world.orca.jobs) == 1


def test_one_ai_at_its_limit_hands_over_and_both_wait_for_the_reset(world):
    world.server.mac = "run"
    world.limits.used["ANTHROPIC"] = (95, 10)
    world.publish()
    world.step()
    assert world.orca.jobs[0][0] == "codex"
    world.finish()
    world.limits.used["OPENAI"] = (20, 86)
    world.step()
    row = world.status()
    assert row["state"] == "limit" and {x["name"] for x in row["limits"]} == {"Claude", "Codex"} and len(world.orca.jobs) == 1
    # No answer: the reset alone resumes the work.
    world.limits.used = {"ANTHROPIC": (1, 10), "OPENAI": (1, 86)}
    world.step()
    assert len(world.orca.jobs) == 2 and world.orca.jobs[1][0] == "claude"


def test_while_the_other_ai_is_at_its_limit_a_new_session_reviews(world):
    world.server.mac = "run"
    world.limits.used["OPENAI"] = (1, 87)
    world.publish()
    world.run(until=lambda: phase(world) == "review" and "만들지 않은 검토자" in world.orca.jobs[-1][2])
    assert {agent for agent, _, prompt in world.orca.jobs if "만들지 않은 검토자" not in prompt} == {"claude"}
    # Another AI comes first. Only when that fails twice, the same AI looks at the code in a new session.
    for expected in ("antigravity", "antigravity", "claude"):
        assert world.orca.jobs[-1][0] == expected and "만들지 않은 검토자" in world.orca.jobs[-1][2]
        if expected == "antigravity":
            world.finish(status="blocked", summary="응답 없음")
            world.step()
    world.run()
    build = world.status()["build"]
    assert build["makers"] == ["claude"] and build["reviewers"] == ["claude"]


def test_a_maker_never_reviews_itself_while_another_ai_is_free(world):
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "review" and "만들지 않은 검토자" in world.orca.jobs[-1][2])
    for _ in range(8):
        if world.status()["state"] == "blocked":
            break
        assert "claude가" not in world.orca.jobs[-1][2] and world.orca.jobs[-1][0] != "claude"
        world.finish(status="blocked", summary="응답 없음")
        world.step()
    assert world.status()["state"] == "blocked"


def test_a_compile_error_only_seen_for_the_iphone_reaches_the_worker(world):
    world.tools.error = "build_failed"
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: "문제를 고친다" in world.orca.jobs[-1][2])
    assert "cannot find 'x' in scope" in world.orca.jobs[-1][2]


def test_ignoring_the_limit_needs_the_owners_recorded_decision_and_is_used_once(world):
    world.server.mac = "run"
    world.limits.used = {"ANTHROPIC": (95, 10), "OPENAI": (95, 10)}
    world.publish()
    world.step()
    body = "두 AI 한도"
    order = {"use": "limit", "approval": "A-20261224-005", "sha256": digest(body.encode()), "decision": "confirm", "memo": ""}
    send = lambda: work_tick.handle({"action": "control", "kind": work.DEVELOP, "bundle": "A-20261224-001", "orders": [order]}, world.mailbox, world.nas)
    send()
    for _ in range(3):
        world.step()
    assert not world.orca.jobs, "the server never confirmed it"
    world.server.decide("A-20261224-005", body, "confirm")
    world.step()
    world.step()
    assert len(world.orca.jobs) == 1
    assert read_json(world.state / "apps-dev/sample.json")["used"] == ["A-20261224-005"]
    # A provider that really refuses still stops, whatever the owner chose.
    world.finish()
    world.limits.used = {"ANTHROPIC": (100, 10), "OPENAI": (100, 10)}
    world.step()
    assert world.status()["state"] == "waiting" and len(world.orca.jobs) == 1


def test_two_failures_switch_the_ai_and_then_ask_the_owner(world):
    world.server.mac = "run"
    world.publish()
    world.step()
    for _ in range(4):
        world.finish(status="blocked", summary="화면 명세 충돌")
        world.step()
    assert [job[0] for job in world.orca.jobs] == ["claude", "claude", "codex", "codex"]
    assert world.status()["state"] == "blocked" and "화면 명세 충돌" in world.status()["problem"]
    world.step()
    assert len(world.orca.jobs) == 4
    body = "예외 결재"
    world.server.decide("A-20261224-006", body, "revise", "설정 먼저 만들어")
    work.control(world.mailbox, world.nas, "A-20261224-001", [{"use": "retry", "approval": "A-20261224-006", "sha256": digest(body.encode()),
                                                             "decision": "revise", "memo": "설정 먼저 만들어"}])
    world.step()
    world.step()
    assert len(world.orca.jobs) == 5 and "대표님 추가 지시: 설정 먼저 만들어" in world.orca.jobs[-1][2]


def test_failed_tests_are_fixed_and_the_same_problem_changes_the_ai(world):
    world.server.mac = "run"
    world.tools.broken = [["testSaveShowsOnScreen"]] * 3
    world.publish()
    world.run()
    fixes = [(agent, prompt) for agent, _, prompt in world.orca.jobs if "문제를 고친다" in prompt]
    assert len(fixes) == 3 and "testSaveShowsOnScreen" in fixes[0][1]
    assert fixes[0][0] == fixes[1][0] != fixes[2][0]
    assert world.tools.runs == 4


def test_a_review_finding_goes_back_to_a_worker(world):
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "review" and "만들지 않은 검토자" in world.orca.jobs[-1][2])
    assert world.status()["state"] != "passed"
    world.finish(verdict="fail", findings=["Settings.swift:3 설정 화면에서 저장 결과가 보이지 않음"])
    world.run()
    assert any("저장 결과가 보이지 않음" in prompt and "문제를 고친다" in prompt for _, _, prompt in world.orca.jobs)


def test_missing_install_file_is_built_again_and_then_reported(world):
    world.server.mac = "run"
    world.tools.error = "signing_unconfigured"
    world.publish()
    world.run(until=lambda: world.status()["state"] == "blocked")
    assert "설치 파일을 만들지 못함" in world.status()["problem"] and "build" not in world.status()


def test_two_apps_run_side_by_side_and_one_app_has_one_owner(world):
    world.server.mac = "run"
    world.publish()
    world.publish("A-20261224-002", "second")
    world.step()
    assert {path.name for _, path, _ in world.orca.jobs} == {"sample", "second"}
    # A second bundle for the same app waits for the first one.
    final = f"승인 시안: A-20261224-001 SHA256 {digest(DESIGN.encode())}\n결과"
    world.revision(final)
    world.step()
    waiting = work.status(world.mailbox, world.nas, work.DEVELOP, "A-20261225-001", world.now)
    assert "앞 작업" in waiting["detail"] and len(world.orca.jobs) == 2


def test_a_change_request_continues_in_the_same_folder(world):
    world.server.mac = "run"
    world.publish()
    world.run()
    before = len(world.orca.jobs)
    final = f"승인 시안: A-20261224-001 SHA256 {digest(DESIGN.encode())}\n결과"
    world.revision(final)
    world.step()
    agent, path, prompt = world.orca.jobs[before]
    assert path == world.root / "sample" and "수정 요청(docs/revisions/A-20261225-001.md)" in prompt
    assert MEMO in (path / "docs/revisions/A-20261225-001.md").read_text()
    world.finish()
    for _ in range(20):
        world.step()
        if len(world.orca.jobs) > before + 1 and world.orca.live.get(str(path)) == "working":
            world.finish()
    row = work.status(world.mailbox, world.nas, work.DEVELOP, "A-20261225-001", world.now)
    assert row["state"] == "passed"


def test_a_change_request_with_another_memo_or_design_is_refused(world):
    world.server.mac = "run"
    world.publish()
    world.run()
    final = f"승인 시안: A-20261224-001 SHA256 {'b' * 64}\n결과"
    before = len(world.orca.jobs)
    world.revision(final)
    world.step()
    assert len(world.orca.jobs) == before


def test_the_owner_can_refuse_or_let_the_request_expire(world):
    world.publish()
    world.server.mac = "hold"
    world.step()
    assert world.status()["state"] == "held" and "재개" in world.status()["detail"]
    world.server.mac = "expired"
    world.step()
    assert world.status()["state"] == "expired" and not world.orca.jobs
    first = world.status()["request"]
    # The next publish asks again with a new request and the old one disappears.
    assert world.publish()["request"] != first
    assert len(world.call({"action": "list"})) == 1


def test_a_cancelled_bundle_disappears_from_the_mac(world):
    world.publish()
    work_tick.handle({"action": "cancel", "kind": work.DEVELOP, "bundle": "A-20261224-001"}, world.mailbox, world.nas)
    assert world.step() == []


def test_apps_never_live_directly_in_the_home_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "PaperCode").mkdir()
    assert apps_orca.app_root({"root": str(tmp_path / "PaperCode")}) == tmp_path / "PaperCode"
    for bad in (tmp_path, tmp_path / "missing", Path("relative")):
        with pytest.raises(ValueError):
            apps_orca.app_root({"root": str(bad)})


def test_an_unrelated_folder_is_never_touched(world):
    world.server.mac = "run"
    (world.root / "sample").mkdir()
    (world.root / "sample/keep.txt").write_text("mine")
    world.publish()
    world.step()
    assert world.status()["state"] == "blocked" and "다른 자료가 있어" in world.status()["problem"]
    assert [p.name for p in (world.root / "sample").iterdir()] == ["keep.txt"] and not world.orca.jobs


@pytest.mark.parametrize("tool,value,ok", [
    ("Write", {"file_path": "Sources/A.swift"}, True), ("Write", {"file_path": "../other/A.swift"}, False),
    ("Edit", {"file_path": "/etc/hosts"}, False), ("Bash", {"command": "swift test && git commit -m a"}, True),
    ("Bash", {"command": "git push origin main"}, False), ("Bash", {"command": "rm -rf ~/x"}, False), ("Read", {"file_path": "/x"}, False),
    ("Write", {"file_path": ".git/hooks/x"}, False), ("Grep", {"pattern": "a"}, True), ("Glob", {"pattern": "../*"}, False)])
def test_the_worker_fence(tmp_path, tool, value, ok):
    done = subprocess.run([sys.executable, str(ROOT / "core/apps_guard.py"), str(tmp_path)], text=True, capture_output=True,
                          input=json.dumps({"tool_name": tool, "tool_input": value}))
    assert (done.returncode == 0) is ok
    assert apps_guard.problem(tmp_path.resolve(), "Write", {}) in ("", "앱 폴더 밖의 파일은 다룰 수 없습니다")


def test_design_capture_reaches_the_nas_and_unsafe_pages_do_not(world, monkeypatch):
    pages = [["01.html", 390, 844, 2], ["icon.html", 1024, 1024, 1]]

    def browser(command, **_):
        size = re.search(r"--window-size=(\d+),(\d+)", " ".join(command))
        scale = int(re.search(r"scale-factor=(\d)", " ".join(command))[1])
        Path(re.search(r"--screenshot=(\S+)", " ".join(command))[1]).write_bytes(
            b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", int(size[1]) * scale, int(size[2]) * scale) + b"\0" * 9)
    import core.apps_design_render as renderer
    real = renderer.render
    monkeypatch.setattr(renderer, "render", lambda b, p, f: real(b, p, f, run=browser))
    chrome = world.state / "chrome"
    chrome.write_text("")

    def send(bundle, html):
        files = {"01.html": html, "icon.html": b"<svg></svg>", "pages.json": json.dumps(pages).encode()}
        work.publish(world.mailbox, world.nas, world.trial, work.DESIGN, "sample", "물준날", bundle, files)
        return next(m for m in world.call({"action": "list"}) if m.get("bundle") == bundle)
    settings = {"browser": str(chrome)}
    manifest = send("draft-1", b"<div>ok</div>")
    assert apps_orca.receive(manifest, settings, world.state, world.trial, world.call) == "step"
    assert "20분" in work.status(world.mailbox, world.nas, work.DESIGN, "draft-1")["detail"]
    world.server.mac = "run"
    assert apps_orca.receive(manifest, settings, world.state, world.trial, world.call) == "uploaded"
    row = work.status(world.mailbox, world.nas, work.DESIGN, "draft-1")
    assert set(work.artifact(row)) == {"01.png", "icon.png"}
    manifest = send("draft-2", b"<script>1</script>")
    apps_orca.receive(manifest, settings, world.state, world.trial, world.call)
    assert work.status(world.mailbox, world.nas, work.DESIGN, "draft-2")["state"] == "failed"
    with pytest.raises(ValueError):
        render(chrome, [["../x.html", 390, 844, 2]], world.state)


def test_progress_from_the_mac_is_limited_to_short_typed_fields(world):
    world.publish()
    manifest, = world.call({"action": "list"})
    send = lambda **row: world.call({"action": "progress", "request": manifest["request"], "sourceSha256": manifest["sourceSha256"],
                                     "progress": {"state": "working", "step": "시험", "updated": START.isoformat(), **row}})
    assert send(detail="진행")["control"] == []
    for bad in ({"state": "root"}, {"extra": 1}, {"detail": "x" * 301}, {"updated": "2026-12-24T01:00:00"}, {"state": "blocked"}):
        with pytest.raises(ValueError):
            send(**bad)


def test_requests_expire_only_before_the_mac_starts(world):
    world.publish()
    path = world.nas / f"{work.DEVELOP}-A-20261224-001.json"
    write_json(path, dict(read_json(path), expiresAt=(START - timedelta(minutes=1)).isoformat()))
    assert world.status()["state"] == "expired"


def test_taking_turns_between_test_and_review_failures_ends_in_an_exception(world):
    """Reported 2026-12-24: every switch between two kinds of problem started the count again."""
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "review")
    for turn in range(40):
        world.step()
        if world.status()["state"] == "blocked":
            break
        for agent, path, prompt in world.orca.jobs[world.played:]:
            if "만들지 않은 검토자" in prompt:
                world.play(agent, path, prompt, verdict="fail", findings=[f"A.swift:{turn} 문제"])
                world.tools.broken = [[], ["testSaveShowsOnScreen"]] if turn % 2 else [["testSaveShowsOnScreen"]]
            else:
                world.play(agent, path, prompt)
        world.played = len(world.orca.jobs)
    fixes = [job for job in world.orca.jobs if "문제를 고친다" in job[2]]
    assert world.status()["state"] == "blocked" and len(fixes) <= apps_orca.FIXES
    assert "완료한 곳: 작업 분할, 뼈대" in world.status()["problem"] and "고친 횟수" in world.status()["problem"]


def test_many_different_problems_still_stop_at_the_limit_of_repairs(world, monkeypatch):
    monkeypatch.setattr(apps_orca, "FIXES", 2)
    world.tools.broken = [["testSaveShowsOnScreen"]] * 9
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: world.status()["state"] == "blocked")
    assert "2번을 다 쓰고도 남은 문제: 실패한 시험: testSaveShowsOnScreen" in world.status()["problem"]


def test_each_commit_belongs_to_the_ai_that_made_it(world):
    """Reported 2026-12-24: work continued by another AI was credited to the last one, who could then review itself."""
    world.server.mac = "run"
    world.publish()
    world.step()
    world.finish()
    world.step()
    for _ in range(2):  # Claude writes something, then fails twice; Codex finishes.
        world.finish(status="blocked", summary="막힘")
        world.step()
    assert world.orca.jobs[-1][0] == "codex"
    world.finish()
    (world.root / "sample/late.swift").write_text("// codex\n")
    world.step()
    commits = read_json(world.state / "apps-dev/sample.json")["commits"]
    assert [row["agent"] for row in commits] == ["claude", "claude", "codex"] and commits[1]["to"] == commits[2]["from"]
    names = apps_orca.git(world.root / "sample", "log", "--format=%s", "-3").splitlines()
    assert names == ["skeleton · Codex", "skeleton · Claude", "skeleton · Claude"]


def test_a_worker_cannot_change_the_approved_documents_or_leave_links(world):
    world.server.mac = "run"
    world.publish()
    world.step()
    world.finish()
    world.step()
    folder = world.root / "sample"
    (folder / "docs/approval.md").write_text("바뀐 명세")
    (folder / "docs/screens/99.png").write_bytes(PNG)
    (folder / "outside").symlink_to("/etc/hosts")
    world.finish()
    world.step()
    row = read_json(world.state / "apps-dev/sample.json")["tasks"]["skeleton"]
    assert "result" not in row and "바로가기" in row["reason"] and not (folder / "outside").is_symlink()
    assert (folder / "docs/approval.md").read_text() == DESIGN and not (folder / "docs/screens/99.png").exists()


def test_a_conflict_is_solved_by_a_worker_and_committed_by_the_program(world):
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "features" and len(world.orca.live) == 2 and len([j for j in world.orca.jobs if "만 완성한다" in j[2]]) == 2)
    for agent, path, prompt in world.orca.jobs[-2:]:
        (path / "Shared.swift").write_text(f"// {path.name}\n")
        world.play(agent, path, prompt)
    world.played = len(world.orca.jobs)
    world.step()
    folder = world.root / "sample"
    assert "충돌" in world.orca.jobs[-1][2] and "<<<<<<<" in (folder / "Shared.swift").read_text()
    world.finish()
    world.step()  # markers are still there: refused, not committed
    assert "충돌 표시가 남음" in json.dumps(read_json(world.state / "apps-dev/sample.json")["tasks"], ensure_ascii=False)
    (folder / "Shared.swift").write_text("// both\n")
    for path in (folder / "Sources").rglob("*.swift"):
        path.write_text('let names = ["오늘", "설정"]\n')
    world.finish()
    world.step()
    assert phase(world) == "review" and apps_orca.git(folder, "log", "--merges", "--format=%s")


def test_the_owner_can_stop_and_start_again(world):
    world.server.mac = "run"
    world.publish()
    world.step()
    world.finish()
    world.step()
    world.server.paused = True
    (world.root / "sample/half.swift").write_text("// half\n")
    world.step()
    assert world.orca.halted == [str(world.root / "sample")] and "멈추는 중" in world.status()["detail"]
    world.step()
    status = world.status()
    assert (status["state"], status["paused"]) == ("held", True) and "다시 시작" in status["todo"]
    jobs = len(world.orca.jobs)
    world.step(60 * 24 * 9)  # a stopped run never expires and never starts by itself
    assert world.status()["state"] == "held" and len(world.orca.jobs) == jobs
    world.server.paused = False
    world.step()
    row = read_json(world.state / "apps-dev/sample.json")["tasks"]["skeleton"]
    assert len(world.orca.jobs) == jobs + 1 and row["restarts"] == 0 and "git log" in world.orca.jobs[-1][2]
    assert apps_orca.git(world.root / "sample", "show", "--format=", "--name-only", "HEAD") == "half.swift"


@pytest.mark.parametrize("late", (False, True))
def test_nothing_is_committed_before_the_worker_is_gone(world, monkeypatch, late):
    """Reported 2026-12-24: files changed after the inspection could enter the commit, or the next AI's."""
    monkeypatch.setattr(apps_orca.Run, "sleep", staticmethod(lambda _: None))
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "skeleton" and len(world.orca.jobs) == 2)
    folder = world.root / "sample"
    if late:
        (folder / "half.swift").write_text("// half\n")
    else:
        world.play(*world.orca.jobs[-1])
    world.orca.live[str(folder)], world.orca.slow = "working", True
    head = apps_orca.git(folder, "rev-parse", "HEAD")
    world.step(60 * 5 if late else 1)
    assert "끝나기를 기다리는 중" in world.status()["detail"]
    assert apps_orca.git(folder, "rev-parse", "HEAD") == head and len(world.orca.jobs) == 2
    (folder / "last.swift").write_text("// written while ending\n")
    world.orca.slow = False
    world.step()
    commits = read_json(world.state / "apps-dev/sample.json")["commits"]
    assert commits[-1]["key"] == "skeleton" and "last.swift" in apps_orca.git(folder, "show", "--format=", "--name-only", commits[-1]["to"])


def test_a_refusal_never_turns_into_a_new_request(world):
    """Reported 2026-12-24: after seven days a refused request came back and was accepted automatically."""
    world.publish()
    world.server.mac = "hold"
    world.step()
    before = world.status()
    world.now += timedelta(days=9)
    assert world.status()["state"] == "held"
    manifest = work.publish(world.mailbox, world.nas, world.trial, work.DEVELOP, "sample", "물준날", "A-20261224-001",
                            _files(world, before["request"]), world.now)
    assert manifest["request"] == before["request"]


def _files(world, request):
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO((world.mailbox / request / "source.zip").read_bytes())) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_a_changed_plan_is_refused(world):
    """Reported 2026-12-24: plan.md was not covered by any fingerprint."""
    world.server.mac = "run"
    world.publish(**{"plan.md": "몰래 바꾼 기획".encode()})
    world.step()
    assert not world.orca.jobs and not (world.root / "sample").exists()


def test_the_board_gets_one_short_message_per_change_and_a_refusal_is_repeated(world, monkeypatch):
    sent, refuse = [], [True]

    def send(config, kind, stamp, data, timeout=1):
        if refuse and refuse.pop():
            raise OSError("429")
        sent.append((kind, data))
    monkeypatch.setattr(mac_test, "send_snapshot", send)
    monkeypatch.setattr(apps_orca.Run, "sleep", staticmethod(lambda seconds: None))
    world.call = lambda message: mac_test.mailbox_call(world.mailbox, json.loads(json.dumps(message)), "ops.env")
    world.server.mac = "run"
    world.publish()
    world.step()
    assert len(sent) == 1 and sent[0][0] == "apps_progress"  # refused once, then repeated in the same run
    row, = sent[0][1]["apps"]
    assert (row["app"], row["name"], row["index"], row["total"], row["agent"], row["next"]) == ("sample", "물준날", 1, 9, "Claude", "뼈대")
    world.step()
    world.step()
    count = len(sent)
    world.step()
    assert len(sent) == count <= 2  # nothing changed: nothing is sent
    world.finish()
    world.step()
    assert sent[-1][1]["apps"][0]["done"] == ["작업 분할"] and sent[-1][1]["apps"][0]["index"] == 2


def test_the_real_wrapper_never_uses_the_permission_free_launch(tmp_path):
    fake = tmp_path / "orca"
    fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > " + str(tmp_path / "args") + "\necho '{\"ok\": true, \"result\": {}}'\n")
    fake.chmod(0o755)
    orca = apps_orca.Orca(fake, tmp_path, {"codex": {"model": "light", "effort": "low"}})
    orca.launch("codex", tmp_path, "글", "abc", tmp_path / "s.json", "제목")
    args = (tmp_path / "args").read_text()
    assert args.startswith("terminal\ncreate") and "apps_worker.py" in args and "글" not in args
    job = read_json(orca.file(tmp_path, "job"))
    assert (job["model"], job["agent"]) == ("light", "codex") and not orca.working(tmp_path) and orca.ended(tmp_path, "abc") is None


def test_a_screen_that_deletes_records_by_itself_needs_its_own_tests(world, tmp_path):
    docs = tmp_path / "one/docs"
    (docs / "revisions").mkdir(parents=True)
    (docs / "approval.md").write_text("설정 화면", encoding="utf-8")
    assert apps_orca.required(tmp_path / "one") == apps_orca.REQUIRED
    (docs / "design.json").write_text("90일 지난 기록 자동 비우기", encoding="utf-8")
    assert apps_orca.required(tmp_path / "one") == apps_orca.REQUIRED + apps_orca.AUTO_TESTS
    # The owner asked to take it out: its tests can no longer be demanded.
    (docs / "revisions/A-1.md").write_text("자동 비우기를 빼 줘", encoding="utf-8")
    assert apps_orca.required(tmp_path / "one") == apps_orca.REQUIRED


def test_the_confirmed_screens_win_over_the_plan(world, monkeypatch):
    pack = json.dumps({"app": "물준날", "screens": ["90일이 지난 기록은 자동으로 비워져요"]}, ensure_ascii=False).encode()
    text = DESIGN.replace(digest(PACK), digest(pack))
    world.server.mac = "run"
    world.server.decide("A-20261224-001", text, "confirm")
    world.publish(order={"approval_sha256": digest(text.encode()), "design_sha256": digest(text.encode())}, **{"approval.md": text.encode(), "design.json": pack})
    world.run(until=lambda: phase(world) == "fix")
    rules = (world.root / "sample/docs/RULES.md").read_text()
    assert "기획서에 없어도 승인된 기능" in rules and all(name in rules for name in apps_orca.AUTO_TESTS)
    assert "testAutoDeleteOff" in world.orca.jobs[-1][2]  # the usual tests alone are not enough
    monkeypatch.setattr(apps_orca, "REQUIRED", apps_orca.REQUIRED + apps_orca.AUTO_TESTS)  # the worker adds them
    world.run()
    assert set(apps_orca.AUTO_TESTS) <= set(world.status()["build"]["tests"])
    assert any("확정한 화면에 보이는 기능은 기획서에 없어도" in prompt for _, _, prompt in world.orca.jobs)


def test_the_app_is_opened_and_compared_before_the_install_file(world):
    world.server.mac = "run"
    world.publish()
    world.tools.simulator = [{"error": "simctl bootstatus 실패", "app": False}, {"error": "시뮬레이터에서 앱이 바로 꺼짐", "detail": "01", "app": True}]
    world.run(until=lambda: "시뮬레이터 준비 다시" in world.status().get("detail", ""))
    assert world.tools.builds == 0
    world.run(until=lambda: phase(world) == "fix")
    assert "앱이 바로 꺼짐: 01" in world.orca.jobs[-1][2]
    # A screen that differs goes back to a worker, and the app is opened again after the repair.
    world.run(until=lambda: "화면 검사자" in world.orca.jobs[-1][2])
    world.finish(verdict="fail", findings=["01: 추가 버튼이 없음"])
    world.step()
    assert phase(world) == "fix" and "추가 버튼이 없음" in world.orca.jobs[-1][2] and world.tools.builds == 0
    opened = world.tools.opened
    world.run()
    data = read_json(world.state / "apps-dev/sample.json")
    assert world.tools.opened == opened + 1 and world.tools.builds == 1
    assert data["simulator"]["commit"] == data["build"]["commit"] and (Path(data["simulator"]["path"]) / "01.png").is_file()


def test_the_simulator_run_makes_and_removes_only_its_own_device(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from core import apps_simulator
    from core.apps_ios_runner import BuildError
    monkeypatch.setattr(apps_simulator, "integrate", lambda *a: tmp_path / "x")
    monkeypatch.setattr(apps_simulator, "fix_manifest", lambda *a: None)
    source = tmp_path / "source"
    (source / "Sources").mkdir(parents=True)
    (source / "derived/Build/Products/Release-iphonesimulator/InstallApp.app").mkdir(parents=True)
    calls = []
    devices = {"devices": {"iOS": [{"name": "PaperDock 검증", "udid": "OWNER"}, {"name": "paperCode Apps app-old", "udid": "LEFT"}]}}
    kinds = {"runtimes": [{"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-0", "version": "27.0", "isAvailable": True, "supportedDeviceTypes": [{"name": "iPhone 17e", "identifier": "17e"}]},
                          {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-9-0", "version": "9.0", "isAvailable": True, "supportedDeviceTypes": []}]}

    def tool(argv, *_):
        calls.append(argv)
        text = json.dumps(devices if "devices" in argv else kinds) if "-j" in argv else "NEW\n" if "create" in argv else "app.papercode.sample: 42\n"
        return SimpleNamespace(exit_code=0, stdout=text, stderr="")
    options = {"tool": tool, "sleep": lambda _: None}
    apps_simulator.show(source, "sample", "물준날", ["01"], tmp_path / "out", 60, running=lambda pid: pid == 42, **options)
    assert [row[-1] for row in calls if "delete" in row] == ["LEFT", "NEW"]
    assert any("-approvedScreen" in row and "01" in row for row in calls)
    calls.clear()
    with pytest.raises(BuildError, match="바로 꺼짐"):
        apps_simulator.show(source, "sample", "물준날", ["01"], tmp_path / "out", 60, running=lambda _: False, **options)
    assert calls[-1][-2:] == ["delete", "NEW"]
    (source / "Sources/A.swift").write_text('let path = "/Users/someone/file"')
    with pytest.raises(BuildError, match="앱 밖"):
        apps_simulator.show(source, "sample", "물준날", ["01"], tmp_path / "out", 60, **options)


def test_a_detailed_split_is_accepted_and_a_wrong_one_says_why(world):
    """Reported 2026-12-24: limits the worker was never told about failed a good split twice, which stops the app."""
    world.publish()
    world.server.mac = "run"
    world.run(until=lambda: world.orca.jobs)
    assert f"{apps_orca.WORK_MAX // 2}자" in world.orca.jobs[-1][2] and "2~21자" in world.orca.jobs[-1][2]
    world.finish(features=[{"id": "records", "title": "기록", "work": "가" * (apps_orca.WORK_MAX + 1)}])
    world.step()
    again = world.orca.jobs[-1][2]
    assert len(world.orca.jobs) == 2 and "「records」의 work" in again and f"지금 {apps_orca.WORK_MAX + 1}자" in again
    world.finish(features=[{"id": "detail_returned", "title": "상세·돌려받은 기록", "work": "나" * 1700}, {"id": "settings", "title": "설정", "work": "설정 화면"}])
    world.step()
    data = read_json(world.state / "apps-dev/sample.json")
    assert data["phase"] == "skeleton" and [row["id"] for row in data["features"]] == ["detail-returned", "settings"]


def test_every_review_finding_reaches_the_worker(world):
    world.publish()
    world.server.mac = "run"
    findings = [f"App.swift:{n} " + "문제 설명 " * 20 for n in range(12)]
    world.run(until=lambda: "만들지 않은 검토자" in (world.orca.jobs or [("", "", "")])[-1][2])
    for job in world.orca.jobs[world.played:]:
        world.play(*job, verdict="fail", findings=findings)
    world.played = len(world.orca.jobs)
    world.run(until=lambda: "앱의 문제를 고친다" in world.orca.jobs[-1][2])
    assert "App.swift:0 " in world.orca.jobs[-1][2] and "App.swift:11 " in world.orca.jobs[-1][2]


@pytest.mark.parametrize("text, launches", [("App.swift:1 확인, testReleaseIcon(swift test 직접 실행은 미확인)", 0), ("미확인 · App.swift:1", 1), ("설정 화면은 아직 미확인 상태임", 1)])
def test_a_review_with_evidence_is_kept_even_if_the_reviewer_could_not_run_tests(world, text, launches):
    """Reported 2026-12-24: a read-only reviewer named files and tests, and one honest word threw the whole review away."""
    world.publish()
    world.server.mac = "run"
    world.run(until=lambda: "만들지 않은 검토자" in (world.orca.jobs or [("", "", "")])[-1][2])
    job, before = world.orca.jobs[-1], len(world.orca.jobs)
    assert "이미 돌려 모두 통과" in job[2]
    world.finish(verdict="pass", criteria={**{key: "Sources/InstallApp/App.swift:1 확인" for key in apps_orca.CRITERIA}, "release_ready": text})
    world.step()
    again = [row for row in world.orca.jobs[before:] if "release_ready" in row[2] and "지난번 실패 이유" in row[2]]
    assert len(again) == launches


@pytest.mark.parametrize("answer", ["done", "blocked"])
def test_a_worker_may_answer_that_the_app_had_nothing_to_repair_when_it_did_not_open(world, answer):
    """Reported 2026-12-24: one unexplained build failure was given to a worker that had nothing to change."""
    world.publish()
    world.server.mac = "run"
    world.tools.simulator = [{"error": "시뮬레이터에서 앱이 바로 꺼짐", "detail": "01", "app": True}]
    world.run(until=lambda: phase(world) == "fix")
    opened = world.tools.opened
    world.finish(change=False, status=answer)
    world.run()
    data = read_json(world.state / "apps-dev/sample.json")
    assert world.tools.opened == opened + 1 and world.tools.builds == 1 and data["fixes"] == 1
    assert not any(data["misses"].get("simulate", {}).values()) and not data["tasks"]["fix-1"]["fails"]


def test_a_build_that_stops_without_a_compile_error_is_the_tools_fault(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from core import apps_simulator
    from core.apps_ios_runner import BuildError
    monkeypatch.setattr(apps_simulator, "integrate", lambda *a: tmp_path / "x")
    monkeypatch.setattr(apps_simulator, "fix_manifest", lambda *a: None)
    (tmp_path / "Sources").mkdir()
    said = ["Command failed", "A.swift:3:1: error: cannot find 'x'"]
    for text, kind in zip(said, (apps_simulator.ToolError, BuildError)):
        with pytest.raises(kind) as caught:
            apps_simulator.show(tmp_path, "sample", "물준날", ["01"], tmp_path / "out", 60, tool=lambda *_: SimpleNamespace(exit_code=65, stdout=text, stderr=""))
        assert text in (tmp_path / "simulator-build.log").read_text()
    assert "A.swift:3:1" in caught.value.detail


def test_an_app_that_waits_for_another_ai_after_empty_repairs_is_opened_again(world):
    """The state of 2026-12-24 14:33: both tries of one AI found nothing and the other AI was at its weekly limit."""
    world.publish()
    world.server.mac = "run"
    world.tools.simulator = [{"error": "시뮬레이터용 빌드 실패", "detail": "", "app": True}]
    world.run(until=lambda: phase(world) == "fix")
    path = world.state / "apps-dev/sample.json"
    data = read_json(path)
    row = data["tasks"]["fix-1"]
    row.pop("nonce")
    row["reason"] = "고칠 오류를 찾지 못함"
    data["misses"] = {"simulate": {row["agent"]: 2}}
    path.write_text(json.dumps(data, ensure_ascii=False))
    world.orca.live.clear()
    world.played = len(world.orca.jobs)
    world.run()
    data = read_json(path)
    assert world.tools.builds == 1 and data["fixes"] == 1 and not data["misses"]["simulate"]


def test_workers_are_told_not_to_measure_pixels(world):
    """Reported 2026-12-24: a worker's test of drawn colours passed for the worker and failed in the program's own run."""
    world.publish()
    world.server.mac = "run"
    world.tools.broken = [["testScreenColours"]]
    world.run(until=lambda: phase(world) == "fix")
    assert apps_orca.PIXELS in (world.root / "sample/docs/RULES.md").read_text()
    assert "앱의 문제를 고친다" in world.orca.jobs[-1][2] and apps_orca.PIXELS in world.orca.jobs[-1][2]


@pytest.mark.parametrize("repeated", [False, True])
def test_new_findings_are_not_the_same_problem(world, repeated):
    """Reported 2026-12-24: every review found something else, and two good repairs would have stopped the app for days."""
    world.publish()
    world.server.mac = "run"
    data, asked = {}, {}
    for _ in range(80):
        world.step()
        data = read_json(world.state / "apps-dev/sample.json") if (world.state / "apps-dev/sample.json").exists() else {}
        rounds = data.get("fixes", 0)
        if rounds == 3:
            break
        for job in world.orca.jobs[world.played:]:
            if "만들지 않은 검토자" in job[2]:
                asked[rounds] = job[2]
                world.play(*job, verdict="fail", findings=[f"문제 {rounds}번"], repeated=repeated)
            else:
                world.play(*job)
        world.played = len(world.orca.jobs)
    assert "한 번에 모두 적는다" in asked[0]
    assert "지난번에 지적해 고치게 한 문제" not in asked[0] and "문제 0번" in asked[1] and "문제 1번" in asked[2]
    assert sum(data["misses"].get("review", {}).values()) == (2 if repeated else 0)


def test_suggestions_are_kept_and_do_not_stop_the_app(world):
    """Reported 2026-12-24: reviews kept finding awkward line breaks at the largest text sizes until the repairs ran out."""
    world.publish()
    world.server.mac = "run"
    world.run(until=lambda: "만들지 않은 검토자" in (world.orca.jobs or [("", "", "")])[-1][2])
    assert "출시를 막을 문제만" in world.orca.jobs[-1][2]
    for job in world.orca.jobs[world.played:]:
        world.play(*job, suggestions=["App.swift:1 AX5에서 줄바꿈이 어색함"])
    world.played = len(world.orca.jobs)
    world.run()
    data = read_json(world.state / "apps-dev/sample.json")
    assert world.tools.builds == 1 and not data.get("fixes")
    assert any(row["suggestions"] == ["App.swift:1 AX5에서 줄바꿈이 어색함"] for row in data["reviews"].values())


@pytest.mark.parametrize("empty, stops", [(0, True), (1, False), (5, True)])
def test_a_repair_that_changed_nothing_does_not_use_up_a_try(world, empty, stops):
    world.publish()
    world.server.mac = "run"
    world.tools.broken = [["testSave"]] * 3
    world.run(until=lambda: phase(world) == "fix")
    path = world.state / "apps-dev/sample.json"
    data = read_json(path)
    data["tasks"] = {key: row for key, row in data["tasks"].items() if not key.startswith("fix-")}
    data["tasks"].update({f"fix-{n}": {"fails": {}, "restarts": 0, "result": {"agent": "claude"}} for n in range(1, 1 + empty)})
    count = apps_orca.FIXES + (3 if empty == 5 else 0)
    data["fixes"], data["problem"]["round"] = count, count + 1
    path.write_text(json.dumps(data, ensure_ascii=False))
    world.step()
    assert bool(read_json(path).get("blocked")) == stops


@pytest.mark.parametrize("how", ["sleep", "restart"])
def test_time_the_mac_was_off_is_neither_a_failure_nor_working_time(world, how):
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "skeleton" and len(world.orca.jobs) == 2)
    folder = world.root / "sample"
    for _ in range(apps_orca.RESTARTS + 2):  # the worker is gone after every time, with half a file left
        (folder / f"half{len(world.orca.jobs)}.swift").write_text("// half\n")
        world.orca.live.pop(str(folder))
        world.now += timedelta(hours=8)
        if how == "sleep":
            world.slept += 8 * 3600
        else:
            world.boot = f"boot{len(world.orca.jobs)}"
        world.step()
    row = read_json(world.state / "apps-dev/sample.json")["tasks"]["skeleton"]
    assert row["restarts"] == 0 and row["fails"] == {} and phase(world) == "skeleton"
    assert apps_orca.git(folder, "status", "--porcelain") == "" and "half2.swift" in apps_orca.git(folder, "ls-files")


def test_four_hours_of_work_while_awake_is_still_the_limit(world, monkeypatch):
    monkeypatch.setattr(apps_orca.Run, "sleep", staticmethod(lambda _: None))
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "skeleton" and len(world.orca.jobs) == 2)
    world.step(5 * 60)
    row = read_json(world.state / "apps-dev/sample.json")["tasks"]["skeleton"]
    assert list(row["fails"].values()) == [1] and row["reason"] == "작업 시간 초과"


def test_a_lock_git_left_at_shutdown_does_not_stop_the_work(tmp_path):
    apps_orca.git(tmp_path, "init", "-q", "-b", "main")
    old, new = tmp_path / ".git/index.lock", tmp_path / ".git/HEAD.lock"
    old.write_text("")
    new.write_text("")
    os.utime(old, (0, 0))
    apps_orca.unlock(tmp_path)
    assert not old.exists() and new.exists()


def test_a_mac_that_stopped_answering_is_shown_as_switched_off_until_it_returns(world):
    world.server.mac = "run"
    world.publish()
    world.step()
    world.now += timedelta(minutes=44)
    assert "꺼져" not in world.status()["detail"]
    world.now += timedelta(minutes=2)
    assert world.status()["state"] == "waiting" and world.status()["detail"].startswith("맥이 꺼져 있어 대기 중")
    assert work.board(world.mailbox, world.now)[0]["detail"] == world.status()["detail"]
    world.step()
    assert "꺼져" not in world.status()["detail"]


def reviews(world):
    return [(agent, prompt, level) for (agent, _, prompt), level in zip(world.orca.jobs, world.orca.levels) if "만들지 않은 검토자" in prompt]


def test_the_whole_app_is_reviewed_once_and_then_only_what_was_repaired(world):
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "review" and reviews(world))
    full = len(reviews(world))
    world.finish(verdict="fail", findings=["Settings.swift:3 저장 결과가 보이지 않음"])
    world.run()
    rows = reviews(world)
    again = [prompt for _, prompt, _ in rows if "전체 검토는 이미 끝났으니" in prompt]
    assert len(again) == 1 and "저장 결과가 보이지 않음" in again[0] and "git diff" in again[0]
    # one full review for each AI that made something, and no second full review
    assert len(rows) - len(again) <= 2 and len(rows) >= full + 1
    assert [level for _, prompt, level in rows if "전체 검토는 이미 끝났으니" in prompt] == ["light"]


def test_the_high_model_is_for_the_plan_the_skeleton_and_the_full_review(world):
    world.server.mac = "run"
    world.publish()
    world.run()
    for (_, _, prompt), level in zip(world.orca.jobs, world.orca.levels):
        high = "작업을 나눈다" in prompt or "뼈대를 만든다" in prompt or "이 코드를 처음 보는" in prompt
        assert level == ("high" if high else "light"), prompt[:80]


def test_a_repair_of_the_same_problem_by_the_same_ai_uses_the_high_model_once(world):
    world.server.mac = "run"
    world.tools.broken = [["testSaveShowsOnScreen"]] * 3
    world.publish()
    world.run()
    fixes = [level for (_, _, prompt), level in zip(world.orca.jobs, world.orca.levels) if "문제를 고친다" in prompt]
    assert fixes == ["light", "high", "light"]  # then the other AI, again starting light


def test_text_that_does_not_fit_is_caught_by_a_required_test(world):
    world.server.mac = "run"
    world.publish()
    world.run(until=lambda: phase(world) == "skeleton")
    folder = world.root / "sample"
    assert apps_orca.LAYOUT_TEST in apps_orca.required(folder) and "320·375·390·440" in (folder / "docs/RULES.md").read_text()
    (folder / "docs/RULES.md").write_text("an app made before the rule")
    assert apps_orca.LAYOUT_TEST not in apps_orca.required(folder)


def test_each_level_takes_its_model_from_the_settings(tmp_path):
    assert apps_runners.levels(None)["light"]["claude"] == {"model": "sonnet"}
    chosen = apps_runners.levels({"light": {"claude": {"model": "haiku"}}})
    assert (chosen["light"]["claude"], chosen["high"]["claude"]) == ({"model": "haiku"}, {"model": "opus"})
    flat = apps_runners.levels({"claude": {"model": "one"}})
    assert flat["light"]["claude"] == flat["high"]["claude"] == {"model": "one"}


@pytest.mark.parametrize("state", ["limit", "blocked", "held"])
def test_a_silent_mac_keeps_the_states_the_company_acts_on(state):
    row = {"state": state, "detail": "d", "updated": START.isoformat()}
    assert work.silent(row, START + timedelta(hours=3)) == row

