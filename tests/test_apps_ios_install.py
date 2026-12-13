import importlib.util
import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from core import apps_ios_install, apps_ios_runner
from core.apps_mac_exchange import digest, read_json, write_json
from core.apps_mac_setup import scope_policy

spec = importlib.util.spec_from_file_location(
    "ios_mac_test", Path(__file__).resolve().parents[1] / "deploy/apps-director/mac_test.py",
)
mac_test = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mac_test)


@pytest.fixture
def approved(tmp_path):
    app = "sample"
    mission_id = "MSN-261213065620-26C51779"
    run = "RUN-261213065620-CFA2EE78D77A47FDBCBF58C6967DBA3F"
    mail, mac = tmp_path / "mac-mailbox", tmp_path / "receiver"
    for path in (mail, mac, tmp_path / "data/missions", tmp_path / "runs" / run):
        path.mkdir(parents=True, mode=0o700)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        output.writestr("Sources/File.swift", b"// reviewed\n")
    source = stream.getvalue()
    sha = digest(source)
    scope = dict(approval=str(uuid4()), approvalSha="a" * 64, mission=mission_id,
                 platform="ios", policy=scope_policy(app, "ios", ["Sources/*"], mission_id))
    now = datetime.now(timezone.utc)
    changed = dict(app=app, request=str(uuid4()), sourceSha256=sha, platform="ios",
                   stage="changed", scope=scope, expiresAt=(now + timedelta(hours=2)).isoformat())
    trial_dir = mail / changed["request"]
    trial_dir.mkdir()
    trial = dict(app=app, request=changed["request"], sourceSha256=sha,
                 status="passed", passed=3, failed=0, approvedAt=now.isoformat())
    write_json(trial_dir / "request.json", changed)
    write_json(trial_dir / "result.json", trial)
    (trial_dir / "source.zip").write_bytes(source)
    write_json(tmp_path / "runs" / run / "mac-changed.json", changed)
    mission = tmp_path / "data/missions" / f"{mission_id}.json"
    write_json(mission, dict(mission_id=mission_id, source=f"apps:{app}", status="DONE",
                            steps=[dict(run_id=run, result=dict(final_state="PASS", review_verdict="pass",
                                                                 mac_trial=trial))]))
    development = dict(app_key=app, mission_id=mission_id, passed=True,
                       evidence=[dict(platform="ios", passed=True, build_fingerprint=sha)])
    return mail, mac, mission, development


@pytest.mark.parametrize("outcome", ["succeeded", "needs_owner", "expired"])
def test_install_pins_reviewed_source_and_uploads_one_result(tmp_path, approved, monkeypatch, outcome):
    mail, mac, mission, record = approved
    assert apps_ios_install.status(tmp_path, mail, dict(record, passed=False)) is None
    pending = apps_ios_install.status(tmp_path, mail, record)
    assert pending == apps_ios_install.status(tmp_path, mail, record)
    assert pending["status"] == "pending"
    manifest, = mac_test.mailbox_call(mail, {"action": "list"})
    calls = []

    class Approval:
        def claim(self, app, request, expires, idle, run, *, record, source_sha, scope):
            calls.append(request)
            assert scope["approval"] == pending["approval_id"] and source_sha == pending["build_fingerprint"]
            assert expires > datetime.now(timezone.utc) and not idle()
            if outcome == "expired":
                return "expired"
            record({"expires_at": expires})
            run()
            return "run"

    def build(folder, state, request, activity, budget):
        assert (folder / "Sources/File.swift").read_bytes() == b"// reviewed\n"
        assert budget > 0
        if outcome == "needs_owner":
            raise apps_ios_runner.BuildError("signing_unconfigured")
        artifact = state / "ios-install-builds" / request["app_key"] / request["mission_id"] / request["build_fingerprint"]
        return dict(artifact_sha256="c" * 64, artifact_path=str(artifact / "install.zip"))

    monkeypatch.setattr(apps_ios_runner, "build", build)
    apps = {"sample": {"source": ["Sources/*"]}}
    call = lambda message: mac_test.mailbox_call(mail, message)
    assert mac_test.receive_one(manifest, apps, mac, Approval(), call) == ("expired" if outcome == "expired" else "run")
    assert mac_test.receive_one(manifest, apps, mac, Approval(), call) == "uploaded"
    result = apps_ios_install.status(tmp_path, mail, record)
    assert result["status"] == ("needs_owner" if outcome == "expired" else outcome)
    assert result["error_kind"] == {"expired": "approval_expired", "needs_owner": "signing_unconfigured",
                                    "succeeded": None}[outcome]
    assert result["signing"] == "personal_team" and result["pid"] > 0
    assert calls == [pending["request_id"]]
    with pytest.raises(ValueError):
        apps_ios_install.validate(dict(result, source_sha256="d" * 64), manifest)
    directory = mail / pending["request_id"]
    assert read_json(directory / "activity.json")["build_status"] == result["status"]
    write_json(mission, dict(read_json(mission), stop_requested=True))
    assert not mac_test.live_mission(mail, manifest)


def test_missing_team_never_invokes_signing(monkeypatch, tmp_path):
    monkeypatch.delenv("APPS_IOS_DEVELOPMENT_TEAM", raising=False)
    monkeypatch.setattr(apps_ios_runner, "run_tool", lambda *args: pytest.fail("unexpected tool"))
    with pytest.raises(apps_ios_runner.BuildError, match="signing_unconfigured"):
        apps_ios_runner.build(tmp_path, tmp_path, {}, None, 30)
