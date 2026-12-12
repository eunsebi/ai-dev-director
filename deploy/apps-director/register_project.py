"""Create an empty Apps repository and record the registry transaction."""

import argparse
import fcntl
import json
import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4

from core.apps_mac_exchange import APP, atomic_write, read_json, write_json


def git(path, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "core.hooksPath=/dev/null", *args],
        env=env, timeout=10, stderr=subprocess.PIPE, text=True).strip()


# Filled in when the company registers a new app and the operator has not set its own values.
# The command is the Director-owned script in the job image, not a file the builder can edit.
TEMPLATE = "apps-default-v1"
DEFAULT_VERIFICATION = ["python3", "/opt/director/deploy/apps-director/verify_app.py"]
# Narrow Mac handoff patterns for a Swift package or an Android Gradle app. The bundle
# still drops credential files and the Mac applies its own allowlist.
DEFAULT_MAC_SOURCE = [
    "Package.swift", "Package.resolved", "Sources/*", "Tests/*",
    "settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts",
    "gradle/libs.versions.toml", "app/build.gradle", "app/build.gradle.kts", "app/src/*",
]
DEFAULT_MAC_PLATFORM = "ios"


def with_template(entry):
    """Add the default verification settings that are missing. Operator values are kept."""
    filled = dict(entry)
    added = False
    if not filled.get("verification_command"):
        filled["verification_command"] = list(DEFAULT_VERIFICATION)
        added = True
    if not filled.get("mac_source"):
        filled["mac_source"] = list(DEFAULT_MAC_SOURCE)
        added = True
    if not filled.get("mac_platform"):
        # Company apps ship to iOS and Android. The Mac trial covers the Xcode side the NAS cannot build;
        # the Mac receiver entry itself is added only after the app's Mac-use approval.
        filled["mac_platform"] = DEFAULT_MAC_PLATFORM
        added = True
    if added:
        filled.setdefault("verification_template", TEMPLATE)
    return filled


def registry_data(state):
    path = state / "data/projects.json"
    if path.parent.resolve() != path.parent or path.is_symlink():
        raise ValueError("unsafe registry path")
    try:
        before = path.read_bytes()
    except FileNotFoundError:
        return path, None, {}
    registry = json.loads(before)
    if not isinstance(registry, dict):
        raise ValueError("invalid project registry")
    return path, before, registry


def transaction(state, app, *, dry_run=False, rollback=False):
    if not isinstance(app, str) or not APP.fullmatch(app):
        raise ValueError("앱 키는 영문 소문자로 시작하며 숫자·하이픈 포함 최대 30자입니다")
    state = state.resolve(strict=True)
    root = state / "projects"
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Director projects 마운트 확인 필요")
    target = root / app
    log = state / "data/project-registrations"
    entry = {"name": app, "path": f"/projects/{app}"}
    if log.is_symlink() or target.is_symlink():
        raise ValueError("unsafe registration path")
    if dry_run:
        _, _, registry = registry_data(state)
        if app in registry:
            check_registered(registry[app], entry, target)
            status = "already-registered"
        elif target.exists() or ((log / f"{app}.json").exists()
                                 and read_json(log / f"{app}.json").get("status") != "rolled-back"):
            raise ValueError("기존 폴더 또는 미완료 등록 기록 확인 필요")
        else:
            status = "would-register"
        return reply(app, entry, status)
    registry_data(state)
    with (state / "data/company-intake.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path, before, registry = registry_data(state)
        log.mkdir(mode=0o700, exist_ok=True)
        record_path = log / f"{app}.json"
        if record_path.is_symlink():
            raise ValueError("unsafe registration record")
        record = read_json(record_path) if record_path.is_file() else None
        if record is not None and (not isinstance(record, dict)
                                   or not re.fullmatch(r"[a-f0-9]{32}", str(record.get("token")))
                                   or record.get("entry") != entry):
            raise ValueError("invalid registration record")
        if rollback:
            return undo(app, entry, target, path, registry, record_path, record)
        if app in registry:
            check_registered(registry[app], entry, target)
            if record and record["status"] in ("prepared", "registered"):
                # Only entries this tool created receive the template on a retry.
                completed = with_template(registry[app])
                if completed != registry[app]:
                    write_json(path, dict(registry, **{app: completed}))
            if record and record["status"] == "prepared":
                write_json(record_path, dict(record, status="registered"))
            return reply(app, entry, "already-registered")
        if record is None or record["status"] == "rolled-back":
            if target.exists():
                raise ValueError("등록되지 않은 기존 프로젝트 폴더 확인 필요")
            token = uuid4().hex
            staging = root / f".register-{app}-{token}"
            staging.mkdir(mode=0o700)
            git(staging, "init", "--quiet", "--template=", "--initial-branch=main")
            git(staging, "-c", "user.name=Apps Director", "-c", "user.email=director@localhost",
                "-c", "commit.gpgsign=false", "commit", "--quiet", "--no-verify", "--allow-empty", "-m", "Initialize project")
            backup = log / f"{app}-{token}.before.json"
            if before is not None:
                atomic_write(backup, before)
            record = {"status": "prepared", "token": token, "head": git(staging, "rev-parse", "HEAD"),
                      "backup": backup.name if before is not None else None, "entry": entry}
            write_json(record_path, record)
        if record["status"] != "prepared":
            raise ValueError("등록 기록과 프로젝트 목록이 일치하지 않습니다")
        staging = root / f".register-{app}-{record['token']}"
        if target.exists() and staging.exists():
            raise ValueError("기존 프로젝트 폴더 확인 필요")
        check_seed(target if target.exists() else staging, record["head"])
        if not target.exists():
            staging.rename(target)
        write_json(path, dict(registry, **{app: with_template(entry)}))
        write_json(record_path, dict(record, status="registered"))
        return reply(app, entry, "registered")


def check_registered(existing, entry, target):
    if (not isinstance(existing, dict) or existing.get("path") != entry["path"]
            or not target.is_dir() or not (target / ".git").is_dir()
            or (target / ".git").is_symlink()):
        raise ValueError("기존 등록 또는 프로젝트 폴더가 일치하지 않습니다")


def check_seed(path, head):
    if (path.is_symlink() or not (path / ".git").is_dir() or (path / ".git").is_symlink()
            or git(path, "rev-parse", "HEAD") != head or any(item.name != ".git" for item in path.iterdir())
            or git(path, "worktree", "list", "--porcelain").count("worktree ") != 1):
        raise ValueError("프로젝트가 등록 당시 상태와 달라 수동 확인이 필요합니다")


def undo(app, entry, target, path, registry, record_path, record):
    if not record:
        raise ValueError("등록 도구의 되돌리기 기록이 없습니다")
    if record["status"] == "rolled-back":
        if app in registry or target.exists():
            raise ValueError("되돌리기 이후의 변경을 확인해야 합니다")
        return reply(app, entry, "rolled-back")
    if app in registry and registry[app] not in (record["entry"], with_template(record["entry"])):
        raise ValueError("등록 항목이 변경되어 수동 확인이 필요합니다")
    for request in (path.parent / "intake").glob("REQ-*.json"):
        if read_json(request).get("project") == app:
            raise ValueError("접수 기록이 있는 프로젝트는 운영자 확인이 필요합니다")
    quarantine = target.parent / f".rolled-back-{app}-{record['token']}"
    staging = target.parent / f".register-{app}-{record['token']}"
    source = target if target.exists() else staging if staging.exists() else quarantine
    check_seed(source, record["head"])
    if app in registry:
        del registry[app]
        write_json(path, registry)
    if source != quarantine:
        source.rename(quarantine)
    rolled_back = dict(record, status="rolled-back", quarantine=quarantine.name)
    write_json(record_path.parent / f"{app}-{record['token']}.rollback.json", rolled_back)
    write_json(record_path, rolled_back)
    return reply(app, entry, "rolled-back")


def reply(app, entry, status):
    return {"ok": True, "app_key": app, "path": entry["path"], "registration": status}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("app")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(transaction(args.state, args.app, dry_run=args.dry_run,
                                     rollback=args.rollback), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Director 프로젝트 등록 상태 확인 필요"
        print(json.dumps({"ok": False, "reason": "registration-failed", "error": detail}, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
