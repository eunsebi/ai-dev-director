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


def test_product_review_requires_same_mac_snapshot(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import io
    import zipfile
    import pytest
    from core import apps_mac_exchange as exchange
    from schemas.review_result import ReviewResultSchema
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Sources/App.swift", "actual product")
    monkeypatch.setattr(exchange, "bundle", lambda *_: source.getvalue())
    common = dict(app="memo", request="rid", sourceSha256=exchange.digest(source.getvalue()))
    trial = dict(common, status="passed", passed=18, failed=0, approvedAt="2026-12-22T00:00:00Z")
    files = {"mac-changed.json": dict(common, stage="changed"),
             "verification.json": dict(mac_trial=trial, passed=True)}
    def inspect(order, diff, *args, **kwargs):
        assert "actual product" in diff and "구성안 대조" in order.goal
        return ReviewResultSchema(verdict="pass", summary="insufficient")
    orch = SimpleNamespace(config={"apps_mac_transfer": {"app": "memo", "allow": []}},
                           reviewer=SimpleNamespace(review=inspect), sm=SimpleNamespace(log_audit=lambda *_: None),
                           _load_json=lambda _, key: files.get(key),
                           _save_json=lambda _, key, val: files.update({key: val}))
    step = dict(run_id="id", order={"goal": "step"}, result=dict(worktree_path=str(tmp_path), mac_trial=trial))
    assert not release.review_ok(release.final_review(orch, step, "goal", {"summary": "step"}))
    assert files["step_review.json"]["summary"] == "step"
    monkeypatch.setattr(exchange, "bundle", lambda *_: b"changed")
    with pytest.raises(ValueError, match="Source changed"):
        release.final_review(orch, step, "goal", {})


def test_memo_install_face_id_only_for_memo(tmp_path):
    for app in ("app-99ee7b96c18418", "app-aaaaaaaaaaaaaa"):
        folder = tmp_path / app
        entry = folder / 'Sources/InstallApp'
        entry.mkdir(parents=True)
        (entry / 'Main.swift').write_text('import SwiftUI')
        (folder / 'Package.swift').touch()
        project = plistlib.loads((integrate(folder, app) / 'project.pbxproj').read_bytes())
        settings = [v['buildSettings'] for v in project['objects'].values() if 'buildSettings' in v]
        assert any(v.get('TARGETED_DEVICE_FAMILY') == '1' and v.get('IPHONEOS_DEPLOYMENT_TARGET') == '17.0' for v in settings)
        assert any(v.get('GENERATE_INFOPLIST_FILE') == 'YES' and v.get('INFOPLIST_KEY_NSFaceIDUsageDescription')
                   for v in settings) == (app == "app-99ee7b96c18418")
