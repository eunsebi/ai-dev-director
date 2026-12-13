"""Install-build mailbox contract. Only evidence from the reviewed Mac trial is reused."""

import fcntl
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from core.apps_mac_exchange import (
    APP, MISSION, RUN, SHA, atomic_write, digest, read_json, request_id, validate_result, write_json,
)

KIND = "ios_install_build"
IDENTITY = ("app_key", "mission_id", "platform", "request_id", "approval_id",
            "source_sha256", "build_fingerprint")
OWNER_GUIDE = ("Xcode에 Apple 계정으로 로그인하고 아이폰을 연결해 이 컴퓨터를 신뢰한 뒤 개발자 모드를 켜 주세요. "
               "앱과 위젯의 서명 팀을 같은 Personal Team으로 확인하고 설치·실행해 주세요. "
               "무료 프로파일은 7일마다 재빌드·재설치해야 합니다.")
OWNER_ERRORS = {"approval_expired", "signing_unconfigured", "device_unavailable", "personal_team_required"}
BUILD_ERRORS = {"source_invalid", "integration_unsupported", "tests_failed", "build_failed",
                "verification_failed", "timeout", "interrupted"}


def identity(manifest):
    return {key: manifest[key] for key in IDENTITY}


def check_manifest(manifest):
    scope = manifest["scope"]
    app, mission, sha = (manifest[k] for k in ("app_key", "mission_id", "source_sha256"))
    if (manifest["kind"] != KIND or manifest["stage"] != KIND or manifest["platform"] != "ios"
            or not APP.fullmatch(app) or not MISSION.fullmatch(mission) or not SHA.fullmatch(sha)
            or (manifest["app"], manifest["request"], manifest["sourceSha256"]) !=
               (app, manifest["request_id"], sha)
            or manifest["build_fingerprint"] != sha
            or (scope["approval"], scope["mission"], scope["platform"]) != (manifest["approval_id"], mission, "ios")):
        raise ValueError("wrong iOS build request identity")
    for key in ("request_id", "approval_id", "trial_id"):
        request_id(manifest[key])
    if not all(SHA.fullmatch(scope[key]) for key in ("policy", "approvalSha")):
        raise ValueError("wrong iOS approval scope")


def validate(result, manifest):
    check_manifest(manifest)
    expected = identity(manifest)
    fields = {"status", "artifact_sha256", "artifact_path", "signing", "error_kind",
              "started_at", "finished_at", "pid"}
    if (not isinstance(result, dict) or result.keys() != expected.keys() | fields
            or any(result[k] != v for k, v in expected.items())
            or result["signing"] != "personal_team" or type(result["pid"]) is not int
            or not 0 < result["pid"] < 2**31):
        raise ValueError("invalid iOS build result")
    start, finish = (datetime.fromisoformat(result[k]) for k in ("started_at", "finished_at"))
    if start.tzinfo is None or finish.tzinfo is None or start > finish:
        raise ValueError("invalid iOS build times")
    status, error = result["status"], result["error_kind"]
    sha, path = result["artifact_sha256"], result["artifact_path"]
    if status == "succeeded":
        suffix = ("ios-install-builds", expected["app_key"], expected["mission_id"],
                  expected["build_fingerprint"], "install.zip")
        if (error is not None or not isinstance(sha, str) or not SHA.fullmatch(sha)
                or not isinstance(path, str) or len(path) > 1024 or any(ord(c) < 32 for c in path)
                or not Path(path).is_absolute() or ".." in Path(path).parts
                or Path(path).parts[-5:] != suffix):
            raise ValueError("invalid iOS artifact")
    elif (sha is not None or path is not None or not isinstance(error, str)
          or not (status == "needs_owner" and error in OWNER_ERRORS or status == "failed" and error in BUILD_ERRORS)):
        raise ValueError("invalid iOS build failure")
    return result


def status(state, mailbox, development):
    """Publish once per final reviewed trial. The status gate also backfills completed missions."""
    if not development or development["passed"] is not True:
        return None
    app, mission = (development[key] for key in ("app_key", "mission_id"))
    proof = next((row for row in development["evidence"] if row["platform"] == "ios" and row["passed"]), None)
    if not proof or not mailbox.is_dir():
        return None
    item = read_json(state / "data/missions" / f"{mission}.json")
    if item.get("stop_requested") or item.get("status") != "DONE":
        return None
    run = item["steps"][-1]["run_id"]
    if not RUN.fullmatch(run):
        raise ValueError("invalid reviewed run")
    changed = read_json(state / "runs" / run / "mac-changed.json")
    scope = changed.get("scope")
    if not scope or scope["mission"] != mission:
        return None
    sha = proof["build_fingerprint"]
    trial_dir = mailbox / request_id(changed["request"])
    if (read_json(trial_dir / "request.json") != changed
            or validate_result(read_json(trial_dir / "result.json"), changed)["status"] != "passed"):
        raise ValueError("missing reviewed Mac trial")
    folder = mailbox / ".ios-install-builds"
    folder.mkdir(mode=0o700, exist_ok=True)
    index = folder / f"{app}-{mission}-{sha}.json"
    with index.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if index.exists():
            manifest = read_json(index)
        else:
            rid = str(uuid4())
            manifest = dict(kind=KIND, stage=KIND, app=app, request=rid, sourceSha256=sha,
                            app_key=app, mission_id=mission, platform="ios", request_id=rid,
                            approval_id=scope["approval"], source_sha256=sha, build_fingerprint=sha,
                            trial_id=changed["request"], scope=scope, expiresAt=changed["expiresAt"],
                            changeSummary="iOS 설치 빌드 만들기")
            check_manifest(manifest)
            data = (trial_dir / "source.zip").read_bytes()
            if digest(data) != sha:
                raise ValueError("reviewed source changed")
            directory = mailbox / rid
            directory.mkdir(mode=0o700)
            atomic_write(directory / "source.zip", data)
            write_json(index, manifest)
        check_manifest(manifest)
        directory = mailbox / manifest["request_id"]
        if not (directory / "request.json").exists():
            write_json(directory / "request.json", manifest)
        result = directory / "result.json"
        if result.exists():
            return validate(read_json(result), manifest)
        return dict(identity(manifest), status="pending")
