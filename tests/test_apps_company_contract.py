import hashlib
import json
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from core.apps_mac_exchange import export_development_result

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy/apps-director"))
import company_gate
import register_project


@pytest.fixture
def state(tmp_path):
    (tmp_path / "projects").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


def register(state, app="sample", dry_run=False):
    return company_gate.dispatch({"action": "register", "key": app, "body": {"dry_run": dry_run}},
                                 state, state / "limits.json")


def test_registration_is_dry_runnable_idempotent_and_reversible(state):
    path = state / "data/projects.json"
    original = b'{"existing":{"path":"/projects/existing"}}\n'
    path.write_bytes(original)
    assert register(state, dry_run=True)["registration"] == "would-register"
    assert path.read_bytes() == original
    assert list((state / "data").iterdir()) == [path]
    assert list((state / "projects").iterdir()) == []
    assert register(state)["registration"] == "registered"
    assert json.loads(path.read_bytes())["sample"]["path"] == "/projects/sample"
    assert (state / "projects/sample/.git").is_dir()
    assert register(state)["registration"] == "already-registered"
    assert register(state, dry_run=True)["registration"] == "already-registered"
    record_path = state / "data/project-registrations/sample.json"
    record = json.loads(record_path.read_bytes())
    assert (record_path.parent / record["backup"]).read_bytes() == original
    assert register(state, "another")["registration"] == "registered"
    assert register_project.transaction(state, "sample", rollback=True)["registration"] == "rolled-back"
    assert set(json.loads(path.read_bytes())) == {"existing", "another"}
    assert not (state / "projects/sample").exists()
    assert register_project.transaction(state, "sample", rollback=True)["registration"] == "rolled-back"
    assert register(state)["registration"] == "registered"


def test_registration_fills_default_verification_but_keeps_operator_values(state):
    import auto_start

    path = state / "data/projects.json"
    assert register(state)["registration"] == "registered"
    entry = json.loads(path.read_bytes())["sample"]
    assert entry["verification_command"] == register_project.DEFAULT_VERIFICATION
    assert entry["mac_source"] == register_project.DEFAULT_MAC_SOURCE
    assert entry["verification_template"] == register_project.TEMPLATE
    assert auto_start.verification_ready(entry, mac=True)
    # An entry from an earlier tool version is completed on retry, without replacing operator values.
    registry = json.loads(path.read_bytes())
    registry["sample"] = {"name": "sample", "path": "/projects/sample", "mac_source": ["App/*"]}
    path.write_text(json.dumps(registry))
    assert register(state)["registration"] == "already-registered"
    entry = json.loads(path.read_bytes())["sample"]
    assert entry["mac_source"] == ["App/*"] and entry["verification_command"] == register_project.DEFAULT_VERIFICATION
    # Operator-registered projects (no tool record) are never edited.
    (state / "projects/manual/.git").mkdir(parents=True)
    registry = json.loads(path.read_bytes())
    registry["manual"] = {"path": "/projects/manual"}
    path.write_text(json.dumps(registry))
    assert register(state, "manual")["registration"] == "already-registered"
    assert json.loads(path.read_bytes())["manual"] == {"path": "/projects/manual"}
    # An operator-edited entry needs a manual check; a template-only entry rolls back.
    with pytest.raises(ValueError):
        register_project.transaction(state, "sample", rollback=True)
    assert register(state, "fresh")["registration"] == "registered"
    assert register_project.transaction(state, "fresh", rollback=True)["registration"] == "rolled-back"


def _repo(path, files):
    import subprocess
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    return path


def _verify(path):
    import subprocess
    from core.verifier import Verifier

    script = Path(__file__).resolve().parents[1] / "deploy/apps-director/verify_app.py"
    result = subprocess.run([sys.executable, str(script)], cwd=path, capture_output=True, text=True, timeout=120)
    return result.returncode, Verifier._parse_test_counts(result.stdout + result.stderr)


def test_default_verification_runs_nas_tests_and_reports_counts(tmp_path):
    ok = _repo(tmp_path / "ok", {
        "test_core.py": "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n",
        "logic.test.mjs": "import test from 'node:test';\ntest('x', () => {});\n"})
    code, counts = _verify(ok)
    assert code == 0 and counts["passed"] == 3 and counts["failed"] == 0
    bad = _repo(tmp_path / "bad", {"test_core.py": "import unittest\nclass T(unittest.TestCase):\n"
                                                   "    def test_a(self): self.fail('x')\n    def test_b(self): pass\n"})
    code, counts = _verify(bad)
    assert code == 1 and counts["failed"] == 1 and counts["passed"] == 1
    empty = _repo(tmp_path / "empty", {"Sources/App/main.swift": "print(1)\n"})
    code, counts = _verify(empty)
    assert code == 1 and counts["passed"] == 0
    leaked = _repo(tmp_path / "leaked", {"test_core.py": "import unittest\n", ".env": "X=1\n"})
    assert _verify(leaked)[0] == 1


@pytest.mark.parametrize("app", ["../escape", "9app", "A", "a" * 31])
def test_invalid_keys_cannot_register(state, app):
    with pytest.raises(ValueError):
        register(state, app)


def test_registration_guards_project_collisions_and_recovers_registry_write(state, monkeypatch):
    (state / "projects/existing").mkdir()
    assert register(state, "existing")["reason"] == "registration-failed"
    (state / "projects/linked").symlink_to(state / "projects/existing")
    assert register(state, "linked")["reason"] == "registration-failed"
    write = register_project.write_json

    def fail_registry(path, value):
        if path.name == "projects.json":
            raise OSError("fixture")
        write(path, value)

    monkeypatch.setattr(register_project, "write_json", fail_registry)
    with pytest.raises(OSError):
        register_project.transaction(state, "sample")
    assert (state / "projects/sample/.git").exists()
    monkeypatch.setattr(register_project, "write_json", write)
    assert register_project.transaction(state, "sample")["registration"] == "registered"
    (state / "projects/sample/new-source").touch()
    with pytest.raises(ValueError):
        register_project.transaction(state, "sample", rollback=True)


def limit_snapshot(state, *, used=0, probe="passive"):
    now = time.time()
    windows = [{"label": label, "used_percent": used, "resets_at": now + 600}
               for label in ("5시간", "주간")]
    provider = {"checked_at": now, "status": "allowed", "windows": windows}
    snapshot = state / "limits.json"
    snapshot.write_text(json.dumps({"now": now, "claude_probe": probe,
                                    "providers": {"ANTHROPIC": provider, "OPENAI": provider}}))
    return snapshot


def submit(state, snapshot, text, sha=None, app="sample"):
    body = {"from": "paperCode Apps", "request": text, "profile": "quick",
            "request_sha256": sha or hashlib.sha256(text.encode()).hexdigest()}
    return company_gate.dispatch({"action": "submit", "key": app, "body": body}, state, snapshot)


def test_intake_reports_unregistered_quota_vacation_duplicate_and_changed_body(state):
    text = "[A-20261212-001] 지시문 시험용"
    snapshot = limit_snapshot(state)
    assert submit(state, snapshot, text)["reason"] == "unregistered-project"
    register(state)
    assert submit(state, limit_snapshot(state, used=90), text)["reason"] == "usage-limit"
    assert submit(state, limit_snapshot(state, probe="leave-or-pending"), text)["reason"] == "vacation"
    snapshot = limit_snapshot(state)
    assert submit(state, snapshot, text, "0" * 64)["reason"] == "body-fingerprint-mismatch"
    first = submit(state, snapshot, text)
    assert first["ok"] and first["id"]
    again = submit(state, limit_snapshot(state, used=90), text)
    assert again["id"] == first["id"] and again["reason"] == "duplicate"
    assert submit(state, snapshot, text + " 바뀐 내용")["reason"] == "body-fingerprint-mismatch"
    with pytest.raises(ValueError):
        register_project.transaction(state, "sample", rollback=True)


MID = "MSN-261212000000-ABCDEF12"
RUN = "RUN-261212000000-" + "A" * 32


def mock_result(state, request_id=None, *, status="DONE", review="pass", trial_status="passed",
                mismatched=False, stage="changed", local=False):
    run = state / "runs" / RUN
    run.mkdir(parents=True, exist_ok=True)
    missions = state / "data/missions"
    missions.mkdir(exist_ok=True)
    sha, trial_id = "1" * 64, str(uuid4())
    trial = {"app": "sample", "request": trial_id, "sourceSha256": sha, "status": trial_status,
             "passed": 1, "failed": int(trial_status == "failed"), "approvedAt": "2026-12-12T08:00:00+00:00"}
    manifest = {"app": "sample", "request": trial_id, "sourceSha256": ("2" * 64 if mismatched else sha),
                "stage": stage, "platform": "android"}
    last = {"run_id": RUN, "final_state": "PASS", "review_verdict": review}
    verification = {"passed": True, "test": {"executed": True, "passed": True},
                    "test_counts": {"passed": 1, "failed": 0}}
    if not local:
        last["mac_trial"] = verification["mac_trial"] = trial
        (run / "mac-changed.json").write_text(json.dumps(manifest))
    mission = {"mission_id": MID, "source": "apps:sample", "status": status, "request_id": request_id,
               "steps": [{"run_id": RUN, "result": last}]}
    (run / "verification.json").write_text(json.dumps(verification))
    (missions / f"{MID}.json").write_text(json.dumps(mission))


def test_company_receives_the_button_caps(state):
    import buttons
    result = company_gate.dispatch({"action":"limits", "key":"snapshot"}, state, limit_snapshot(state))
    assert result["apps_caps"] == buttons.CAPS == {"5시간":90, "주간":85}


def test_matching_result_is_exported_and_visible_on_company_status(state):
    register(state)
    snapshot = limit_snapshot(state)
    request_id = submit(state, snapshot, "[A-20261212-001] 지시문 시험용")["id"]
    intake = state / "data/intake" / f"{request_id}.json"
    intake.write_text(json.dumps(dict(json.loads(intake.read_bytes()), mission_id=MID, status="started")))
    mock_result(state, request_id)
    result = company_gate.dispatch({"action": "status", "key": request_id}, state, snapshot)["development_result"]
    assert result["passed"] is True and result["test_status"] == "PASS"
    assert result["evidence"] == [{"app_key": "sample", "mission_id": MID, "platform": "android",
                                   "build_fingerprint": "1" * 64, "passed": True, "real_device_confirmed": False}]
    file = state / "data/apps-results" / f"{MID}.json"
    assert json.loads(file.read_bytes()) == result
    assert export_development_result(state, MID, app="other") is None
    assert export_development_result(state, MID, app="sample", intake_id="unrelated") is None


@pytest.mark.parametrize("override", [{"status": "BLOCKED"}, {"review": "fail"}, {"mismatched": True},
                                       {"stage": "baseline"}, {"trial_status": "failed"}])
def test_failed_or_unbound_evidence_replaces_prior_pass(state, override):
    mock_result(state)
    assert export_development_result(state, MID, app="sample")["passed"]
    mock_result(state, **override)
    result = export_development_result(state, MID, app="sample")
    assert result["passed"] is False and not any(row["passed"] for row in result["evidence"])
    assert json.loads((state / "data/apps-results" / f"{MID}.json").read_bytes()) == result


def test_local_development_pass_does_not_assert_platform_or_device_testing(state):
    mock_result(state, local=True)
    result = export_development_result(state, MID, app="sample")
    assert not result["passed"] and result["evidence"] == []


def test_empty_registered_project_can_build_but_cannot_report_a_test_pass(state, monkeypatch):
    from core.apps_flow import DEFAULT_VERIFICATION
    from core.orchestrator import Orchestrator

    assert register(state)["ok"]
    app = state / "projects/sample"
    orch = Orchestrator.__new__(Orchestrator)
    orch.config = {"apps_mission": True, "apps_verification_command": DEFAULT_VERIFICATION}
    fallback = {"passed": False}
    monkeypatch.setattr(orch, "_verify", lambda *_: fallback)
    baseline = orch._verification_for_stage("fixture", str(app), "baseline")
    assert baseline["passed"] and baseline["test_counts"]["passed"] == 0
    assert baseline["test"]["executed"] is False
    assert orch._verification_for_stage("fixture", str(app), "changed") is fallback
    (app / "app.py").write_text("value = 1")
    assert orch._verification_for_stage("fixture", str(app), "baseline") is fallback


def test_iphone_needs_named_cases_and_review_evidence(state):
    from core.apps_release import REVIEW, TESTS
    mock_result(state)
    run = state / "runs" / RUN
    path = run / "mac-changed.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"platform":"ios"}))
    assert not export_development_result(state, MID, app="sample")["passed"]
    mission = state / "data/missions" / (MID+".json")
    current = json.loads(mission.read_text())
    verification = json.loads((run / "verification.json").read_text())
    verification["test_counts"]["passed"] = len(TESTS)
    verification["mac_trial"].update(passed=len(TESTS), cases=dict.fromkeys(TESTS, "PASS"))
    current["steps"][-1]["result"]["mac_trial"] = verification["mac_trial"]
    mission.write_text(json.dumps(current))
    (run / "verification.json").write_text(json.dumps(verification))
    assert not export_development_result(state, MID, app="sample")["passed"]
    (run / "review.json").write_text(json.dumps(dict(verdict="pass", summary=REVIEW+
        "\n구성안 대조: 홈·상세·설정 순서 일치\n검토 근거: 저장 후 재실행 설정 유지")))
    result = export_development_result(state, MID, app="sample")
    assert result["passed"] and result["device_status"] == "실기기 대기"
