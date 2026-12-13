import json
import plistlib
from core import apps_release as release
from core.apps_ios_project import integrate


def test_release_evidence(tmp_path):
    goal = """iPhone
출시 범위: 서울시 전역
확보 방법: 공개 자료 수집
화면: 홈|a
화면: 일정|b
화면: 구독|c
기획 확정: 기획
목업 SHA256: a b c"""
    result = dict(final_state="PASS", tests=dict(passed=len(release.TESTS), failed=0), mac_trial={"cases": dict.fromkeys(release.TESTS, "PASS")}, worktree_path=str(tmp_path))
    review = dict(verdict="pass", summary=release.REVIEW+"\n구성안 대조: 홈 일정 구독 모두 일치\n검토 근거: App.swift 이동 확인")
    assert len(release.missing(goal, result, review)) >= 5
    icon = tmp_path / "Sources/InstallApp/Assets.xcassets/AppIcon.appiconset"
    icon.mkdir(parents=True)
    (icon / "Contents.json").write_text(json.dumps({"images":[{"filename":"icon.png","size":"1024x1024"}]}))
    (icon / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(8) + b"\0\0\4\0" * 2)
    (tmp_path / "Package.swift").touch()
    (tmp_path / "Sources/InstallApp/App.swift").write_text("홈 일정 구독")
    (tmp_path / "Tests").mkdir()
    (tmp_path / "Tests/Test.swift").write_text("\n".join("func "+name+"() {}" for name in release.TESTS))
    assert not release.missing(goal, result, review)
    assert release.missing(goal, result, {})
    assert release.missing(goal.replace("출시 범위:", ""), result, review)
    assert release.missing(goal.replace("홈", "상세보기"), result, review)
    data = plistlib.loads((integrate(tmp_path, "sample") / "project.pbxproj").read_bytes())
    assert "ASSETCATALOG_COMPILER_APPICON_NAME" in str(data)
    assert "InstallWidget.appex" not in str(data)


def test_named_xctest_proof(tmp_path, monkeypatch):
    import importlib
    from types import SimpleNamespace
    from core.process_runner import ProcessTreeRunner
    mac = importlib.import_module("deploy.apps-director.mac_test")
    lines = ["Test Case '-[ReleaseTests.App " + case + "]' passed (0.01 seconds)." for case in release.TESTS]
    output = "\n".join(lines + ["Executed 8 tests, with 0 failures (0 unexpected) in 0.1 seconds"])
    monkeypatch.setattr(ProcessTreeRunner, "run", lambda **kw: SimpleNamespace(
        exit_code=0, timed_out=False, stdout=output, stderr=""))
    result = mac.execute({"command":["/usr/bin/xcrun"]}, tmp_path)
    assert result["cases"] == dict.fromkeys(release.TESTS, "PASS")
    assert result["status"] == "passed"
    assert not release.review_ok(dict(verdict="pass", summary=release.REVIEW))
