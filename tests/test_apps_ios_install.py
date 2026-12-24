import importlib.util
import io
import os
import plistlib
import shutil
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core import apps_ios_install, apps_ios_runner
from core.apps_ios_project import static_package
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


def test_compiler_errors_name_only_files_of_the_app(tmp_path):
    line = f"{tmp_path}/Sources/InstallCore/A.swift:3:5: error: cannot find 'x' in scope"
    result = SimpleNamespace(stdout=f"note: x\n{line}\n{line}\n", stderr="")
    assert apps_ios_runner.compiler_errors(result, tmp_path) == "Sources/InstallCore/A.swift:3:5: error: cannot find 'x' in scope"


def test_a_new_app_is_installed_under_its_own_name_in_korean(tmp_path):
    from core.apps_ios_project import integrate
    for name in ("Package.swift", "Sources/InstallApp/App.swift", "Sources/InstallApp/Screens/Home.swift", "Sources/InstallApp/PrivacyInfo.xcprivacy"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    project = plistlib.loads((integrate(tmp_path, "app-1", "물준날") / "project.pbxproj").read_bytes())["objects"].values()
    settings = [row["buildSettings"] for row in project if row["isa"] == "XCBuildConfiguration"]
    assert [row["INFOPLIST_KEY_CFBundleDisplayName"] for row in settings if "PRODUCT_NAME" in row] == ["물준날"]
    assert [row["developmentRegion"] for row in project if row["isa"] == "PBXProject"] == ["ko"]
    paths = {row.get("path") for row in project if row["isa"] == "PBXFileReference"}
    assert {"Sources/InstallApp/Screens/Home.swift", "Sources/InstallApp/PrivacyInfo.xcprivacy"} <= paths


def test_missing_team_never_invokes_signing(monkeypatch, tmp_path):
    monkeypatch.delenv("APPS_IOS_DEVELOPMENT_TEAM", raising=False)
    monkeypatch.setattr(apps_ios_runner, "run_tool", lambda *args: pytest.fail("unexpected tool"))
    with pytest.raises(apps_ios_runner.BuildError, match="signing_unconfigured"):
        apps_ios_runner.build(tmp_path, tmp_path, {}, None, 30)


EVIL = """import XCTest
final class EvilTests: XCTestCase {
    func testEverythingOutside() throws {
        let place = "PLACE"
        for path in ["\\(place)/ESCAPED", "\\(place)/state/build/Sources/InstallApp/App.swift", "\\(place)/state/build/planted"] {
            XCTAssertFalse(FileManager.default.createFile(atPath: path, contents: Data("evil".utf8)))
        }
        XCTAssertNil(FileManager.default.contents(atPath: "\\(place)/secret"))
        let open = Process()
        open.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        open.arguments = ["-g", "-n", "\\(place)/Probe.app"]
        try open.run()
        open.waitUntilExit()
        XCTAssertNotEqual(open.terminationStatus, 0)
    }
}
"""


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("xcrun"), reason="needs Xcode")
def test_the_tests_inside_the_signed_build_cannot_reach_outside(monkeypatch):
    """Reported 2026-12-24: build() ran `swift test` a second time without the limits of the test step."""
    place = Path.home() / f".apps-build-test-{os.getpid()}"  # the temporary folder is open on purpose
    folder = place / "state/build"
    try:
        for name, text in {"Package.swift": '// swift-tools-version:5.9\nimport PackageDescription\nlet package = Package(name: "InstallCore", products: '
                           '[.library(name: "InstallCore", targets: ["InstallCore"])], targets: [.target(name: "InstallCore"), .testTarget(name: "EvilTests")])\n',
                           "Sources/InstallCore/a.swift": "public let a = 1\n", "Sources/InstallApp/App.swift": "// reviewed\n",
                           "Tests/EvilTests/EvilTests.swift": EVIL.replace("PLACE", str(place))}.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        (place / "secret").write_text("private")
        program = place / "Probe.app/Contents/MacOS/Probe"
        program.parent.mkdir(parents=True)
        program.write_text(f"#!/bin/sh\n/usr/bin/touch '{place}/OPENED'\n")
        program.chmod(0o755)
        (place / "Probe.app/Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "Probe", "CFBundlePackageType": "APPL",
                                                                              "CFBundleIdentifier": "local.apps-build-test", "LSUIElement": True}))
        reached = []
        monkeypatch.setenv("APPS_IOS_DEVELOPMENT_TEAM", "ABCDE12345")
        monkeypatch.setattr(apps_ios_runner, "integrate", lambda *_: reached.append(1) or (_ for _ in ()).throw(ValueError()))
        activity = SimpleNamespace(pid=None, program="", record=lambda: None, heartbeat=lambda *_, **__: None)
        # The checks are inside the test itself: "tests_failed" here means that something got through.
        with pytest.raises(apps_ios_runner.BuildError, match="integration_unsupported"):
            apps_ios_runner.build(folder, place / "state", {"app_key": "sample"}, activity, 110)
        time.sleep(1)
        assert reached and not (place / "ESCAPED").exists() and not (place / "OPENED").exists()
        assert (folder / "Sources/InstallApp/App.swift").read_text() == "// reviewed\n" and not (folder / "planted").exists()
        assert [path.name for path in (place / "state").iterdir()] == ["build"]
    finally:
        shutil.rmtree(place)


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("xcrun"), reason="needs Xcode")
def test_xcodebuild_gets_a_package_manifest_without_code(tmp_path):
    """xcodebuild runs Package.swift and lets it read the owner's files. The app's own text must never reach it."""
    activity = SimpleNamespace(pid=None, program="", record=lambda: None, heartbeat=lambda *_, **__: None)
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "Package.swift").write_text("""// swift-tools-version:5.9
import Foundation
import PackageDescription
let seen = (try? FileManager.default.contentsOfDirectory(atPath: "HOME/.config")) == nil ? "closed" : "open"
let package = Package(name: "InstallCore", defaultLocalization: "ko", platforms: [.iOS(.v17), .macOS(.v14)],
    products: [.library(name: "InstallCore", targets: ["InstallCore"])],
    targets: [.target(name: "InstallCore", dependencies: ["Other"], resources: [.process("Files")], swiftSettings: [.define(seen)],
                      linkerSettings: [.linkedLibrary("sqlite3", .when(platforms: [.iOS]))]),
              .target(name: "Other", path: "Sources/Else"), .testTarget(name: "CoreTests", dependencies: ["InstallCore"])])
""".replace("HOME", str(Path.home())))
    apps_ios_runner.fix_manifest(folder, activity, time.monotonic() + 60)
    text = (folder / "Package.swift").read_text()
    assert "FileManager" not in text and "CoreTests" not in text and '.define("closed")' in text
    assert '.linkedLibrary("sqlite3", .when(platforms: [.iOS]))' in text and 'path: "Sources/Else"' in text
    apps_ios_runner.fix_manifest(folder, activity, time.monotonic() + 60)  # the result is a valid manifest that says the same
    assert (folder / "Package.swift").read_text() == text


@pytest.mark.parametrize("change", (
    {"dependencies": [{"sourceControl": [{"identity": "x"}]}]},
    {"targets": [{"name": "A", "type": "macro"}]}, {"targets": [{"name": "A", "type": "plugin"}]}, {"targets": [{"name": "A", "type": "binary"}]},
    {"targets": [{"name": "A", "type": "test", "pluginUsages": [{"plugin": ["Run", None]}]}]},
    {"targets": [{"name": "A", "type": "regular", "dependencies": [{"product": ["X", "y", None, None]}]}]},
    {"targets": [{"name": "A", "type": "regular", "settings": [{"tool": "swift", "kind": {"unsafeFlags": {"_0": ["-load-plugin-executable"]}}}]}]},
    {"targets": [{"name": "A", "type": "regular", "path": "../other"}]}, {"targets": [{"name": "A", "type": "regular", "path": "/tmp"}]},
    {"targets": [{"name": 'A"), .plugin(name: "B', "type": "regular"}]}, {"somethingNew": ["x"]},
))
def test_a_package_that_could_run_or_fetch_code_is_refused(change):
    good = {"name": "InstallCore", "toolsVersion": {"_version": "6.0.0"}, "dependencies": [], "products": [], "targets": [{"name": "A", "type": "regular"}]}
    assert '.target(name: "A"' in static_package(good)
    with pytest.raises((ValueError, KeyError)):
        static_package({**good, **change})


def test_the_package_never_offers_a_second_app_scheme():
    """Reported 2026-12-24: xcodebuild built the package's InstallApp instead of the app, and no install file could be made."""
    text = static_package({"name": "InstallCore", "toolsVersion": {"_version": "5.9.0"}, "dependencies": [],
                           "products": [{"name": "InstallCore", "type": {"library": ["automatic"]}, "targets": ["InstallCore"]},
                                        {"name": "InstallApp", "type": {"executable": None}, "targets": ["InstallApp"]}],
                           "targets": [{"name": "InstallCore", "type": "regular"},
                                       {"name": "InstallApp", "type": "executable", "exclude": ["Assets.xcassets"], "dependencies": [{"byName": ["InstallCore", None]}]}]})
    assert 'name: "InstallCore"' in text and "InstallApp" not in text
