import importlib.util
import io
import stat
import subprocess
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.apps_mac_exchange import MacTestPending, bundle, digest, extract, read_json, verify_remote
from core.apps_mac_runner import TrialRunner

spec = importlib.util.spec_from_file_location(
    "mac_test", Path(__file__).resolve().parents[1] / "deploy/apps-director/mac_test.py",
)
mac_test = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mac_test)


def test_ssh_diagnostic_only_reports_allowlisted_type(monkeypatch):
    private_details = b"ssh: connect to host fixture.invalid port 22: Operation not permitted"
    monkeypatch.setattr(mac_test.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        args=[], returncode=255, stdout=b"", stderr=private_details,
    ))
    with pytest.raises(mac_test.MailboxSSHError, match=r"^network-access-denied$"):
        mac_test.ssh_call("private-alias", {"action": "list"})
    assert mac_test.ssh_failure_type(b"unspecified private content") == "ssh-exit-unknown"


def test_remote_waits_reuses_request_and_only_runs_approved_source(tmp_path, monkeypatch):
    repo, mailbox, run, state = (tmp_path / name for name in ("repo", "mail", "run", "mac"))
    for path in (repo, mailbox, run, state):
        path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "main.py").write_text("print('known source')\n")
    subprocess.run(["git", "add", "main.py"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Trial", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "seed"], cwd=repo, check=True)
    (repo / "main.py").write_text("print('changed source')\n")
    (repo / ".env").write_text("TEST_TOKEN=fixture-only\n")

    def verify():
        return verify_remote(mailbox, "sample", "changed", repo, ["*.py"], run)

    for _ in range(2):
        with pytest.raises(MacTestPending, match="결과 대기"):
            verify()
    assert len(list(mailbox.iterdir())) == 1
    manifest = read_json(run / "mac-changed.json")
    assert manifest["changeSummary"] == "변경 파일: main.py"
    trial = TrialRunner("https://fixture.invalid", "fixture-only", state / "consumed.db")
    decisions = iter(["hold", "wait", "run"])
    runs = []

    def post(action, payload):
        assert payload["sourceSha256"] == manifest["sourceSha256"]
        if action == "request":
            return manifest
        assert payload["idle"] is False
        decision = next(decisions)
        return {**manifest, "decision": decision, "authorization": "discord",
                "approvedAt": "2026-12-04T04:00:00+09:00"}

    def execute(app, cwd, activity=None):
        runs.append(cwd)
        assert sorted(p.name for p in cwd.iterdir()) == ["main.py"]
        assert (cwd / "main.py").read_text() == "print('changed source')\n"
        assert activity is not None
        activity.program = "swift-test"
        activity.record()
        activity.finish(0)
        return {"status": "passed", "passed": 1, "failed": 0}

    monkeypatch.setattr(trial, "post", post)
    monkeypatch.setattr(mac_test, "execute", execute)
    apps = {"sample": {"source": ["*.py"]}}
    call = lambda msg: mac_test.mailbox_call(mailbox, msg)
    for decision in ("hold", "wait", "run", "uploaded"):
        assert mac_test.receive_one(manifest, apps, state, trial, call) == decision
    assert len(runs) == 1
    recorded = read_json(mailbox / manifest["request"] / "activity.json")
    assert recorded["status"] == "finished"
    assert recorded["exit_code"] == 0
    assert recorded["program"] == "swift-test"
    assert recorded["pid"] > 0 and recorded["receiver_pid"] > 0
    assert "command_summary" not in recorded
    assert "인자·경로 가림" in read_json(state / (manifest["request"] + ".activity.json"))["command_summary"]
    assert call({"action": "list"}) == []
    assert verify()["test_counts"] == {"passed": 1, "failed": 0, "total": 1}
    assert verify()["mac_trial"]["approvedAt"] is not None
    (repo / "main.py").write_text("print('different source')\n")
    with pytest.raises(MacTestPending, match="결과 대기"):
        verify()


@pytest.mark.parametrize("name,mode", [("../escape", 0), ("file.py", stat.S_IFLNK), ("dir\\escape", 0)])
def test_extract_rejects_invalid_paths_and_links(tmp_path, name, mode):
    target = tmp_path / "extract"
    target.mkdir()
    contents = io.BytesIO()
    entry = zipfile.ZipInfo(name)
    entry.external_attr = mode << 16
    with zipfile.ZipFile(contents, "w") as archive:
        archive.writestr(entry, b"test")
    data = contents.getvalue()
    with pytest.raises(ValueError, match="hash mismatch"):
        extract(data, "0" * 64, target, ["*"])
    with pytest.raises(ValueError):
        extract(data, digest(data), target, ["*"])
    assert not list(target.iterdir())


def test_publisher_refuses_tracked_symlinks_and_credentials(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "secret.py").write_text("TOKEN = 'fixture-looks-like-secret'\n")
    with pytest.raises(ValueError, match="credential"):
        bundle(tmp_path, ["*.py"])
    (tmp_path / "secret.py").write_text("x = 1\n")
    (tmp_path / "link.py").symlink_to("secret.py")
    with pytest.raises(OSError):
        bundle(tmp_path, ["*.py"])


def test_unbound_or_invalid_approval_never_executes(tmp_path, monkeypatch):
    from uuid import uuid4

    trial = TrialRunner("https://fixture.invalid", "fixture-only", tmp_path / "consumed.db")
    rid = str(uuid4())
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    sha = "a" * 64
    calls = []
    monkeypatch.setattr(trial, "post", lambda action, body: calls.append((action, body)) or {"sourceApproval": 1})
    trial.require_source_approval()
    assert calls == [("request", {"sourceApproval": True})]
    monkeypatch.setattr(trial, "post", lambda action, body: {"request": rid})
    with pytest.raises(ValueError, match="did not bind"):
        trial.request("sample", rid, deadline, source={"sourceSha256": sha, "changeSummary": "sample"})
    assert trial.claim("sample", rid, deadline, lambda: False, pytest.fail, source_sha=sha) == "invalid"
    monkeypatch.setattr(trial, "post", lambda action, body: {"request": rid, "decision": "expired"})
    assert trial.claim("sample", rid, deadline, lambda: False, pytest.fail, source_sha=sha) == "expired"
    monkeypatch.setattr(trial, "post", lambda action, body: {
        "request": rid, "sourceSha256": sha, "decision": "run", "authorization": "idle",
        "expiresAt": deadline.isoformat(),
    })
    assert trial.claim("sample", rid, deadline, lambda: False, pytest.fail, source_sha=sha) == "invalid"


def test_linux_mission_resumes_from_both_mac_waits(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core import apps_flow, mission
    from core.state_machine import State
    from schemas.order import OrderSchema
    from tests.test_v306_head_proxy_autonomy import ORDER, git_project, mission_factory

    repo = git_project(tmp_path / "work", {"feature.py": "def double(x):\n    return x + x\n"})
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    builds = []
    factory = mission_factory(monkeypatch, [{"status": "DONE", "summary": "done"}], builds)
    runner = mission.MissionRunner(factory, mission.MissionStore(tmp_path / "missions"))
    job = runner.create(repo, "double", OrderSchema(**ORDER), source="apps:sample", auto_apply="off")
    monkeypatch.setattr(mission, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(apps_flow, "hold", lambda config: None)
    monkeypatch.setattr(apps_flow, "verification_command", lambda *args: ["fixture"])
    monkeypatch.setattr(apps_flow, "mac_transfer", lambda app: {
        "mailbox": mailbox, "app": app, "allow": ["feature.py", "tests/*.py"],
    })
    monkeypatch.setattr(mission.MissionRunner, "_alert", staticmethod(lambda *args, **kwargs: None))

    def approve(stage):
        manifests = mac_test.mailbox_call(mailbox, {"action": "list"})
        assert len(manifests) == 1 and manifests[0]["stage"] == stage
        manifest = manifests[0]
        proof = {k: manifest[k] for k in ("app", "request", "sourceSha256")}
        proof.update(status="passed", passed=1, failed=0, approvedAt="2026-12-04T04:00:00+09:00")
        mac_test.mailbox_call(mailbox, {"action": "result", "result": proof,
                                      "request": proof["request"], "sourceSha256": proof["sourceSha256"]})

    job_id = job["mission_id"]
    baseline = runner.run(job_id)
    assert baseline["status"] == "BLOCKED" and baseline["apps_mac_wait"]
    run_id = baseline["steps"][0]["run_id"]
    assert factory().sm.get_run(run_id)["current_state"] == State.ORDER_READY
    assert not builds
    approve("baseline")
    runner.reopen(job_id)
    changed = runner.run(job_id)
    assert changed["status"] == "BLOCKED" and changed["apps_mac_wait"]
    assert changed["steps"][0]["run_id"] == run_id
    assert factory().sm.get_run(run_id)["current_state"] == State.VERIFYING
    assert len(builds) == 1
    approve("changed")
    runner.reopen(job_id)
    done = runner.run(job_id)
    assert done["status"] == "DONE" and done["steps"][0]["result"]["final_state"] == State.PASS
    assert len(builds) == 1

def test_mailbox_publishes_only_accepted_activity_and_keeps_local_record(tmp_path, monkeypatch):
    from core.apps_mac_exchange import write_json

    request = "00000000-0000-4000-8000-000000000001"
    sha = "a" * 64
    folder = tmp_path / request
    folder.mkdir()
    write_json(folder / "request.json", dict(request=request, app="sample", stage="baseline", sourceSha256=sha))
    now = mac_test.time.time()
    sent = []

    def publish(config, row):
        sent.append((config, row))
        raise OSError("simulated timeout")

    monkeypatch.setattr(mac_test, "publish_activity", publish)
    event = dict(program="swift-frontend", pid=70902, receiver_pid=70708, started_at=now - 40,
                 updated_at=now, status="finished", exit_code=0, command="hidden")
    message = dict(action="activity", request=request, sourceSha256=sha, activity=event)
    conf = tmp_path / "ops.env"
    assert mac_test.mailbox_call(tmp_path, message, conf) == {"stored": True}
    assert mac_test.mailbox_call(tmp_path, message, conf) == {"stored": True}
    assert len(sent) == 1
    assert sent[0][0] == conf
    assert sent[0][1]["pid"] == 70902
    assert "command" not in sent[0][1]
    assert read_json(folder / "activity.json")["exit_code"] == 0
