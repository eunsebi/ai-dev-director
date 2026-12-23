"""Private mailbox shared by Director and an SSH forced command."""

import fnmatch
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

MAX_SOURCE = 16 * 1024 * 1024
MAX_MESSAGE = 24 * 1024 * 1024
MAX_FILES = 2000
APP = re.compile(r"[a-z][a-z0-9-]{0,29}")
SHA = re.compile(r"[0-9a-f]{64}")
MISSION = re.compile(r"MSN-\d{12}-[0-9A-F]{8}")
RUN = re.compile(r"RUN-\d{12}-[0-9A-F]{32}")
MOBILE_PLATFORMS = {"ios", "android"}
SENSITIVE = re.compile(r"(?im)-----BEGIN [^-\r\n]*PRIVATE KEY-----|\b(?:gh[pousr]_[a-z\d]{20,}|sk-[a-z\d_-]{20,}|AKIA[A-Z\d]{16})\b|^\s*(?:[a-z\d_]*(?:token|password|secret|api_key|private_key))\s*=\s*['\"][^'\"\n]{8,}['\"]")


class MacTestPending(Exception):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_path(name):
    parts = name.split("/")
    reserved = {".git", ".env", ".ssh", ".aws", ".claude", ".codex", ".npmrc", ".netrc",
                ".docker", ".kube", "node_modules",
                ".director_worktrees", "google-services.json", "googleservice-info.plist",
                "local.properties", "credentials.json", "secrets.json", "auth.json", "claude.md",
                "agents.md", ".director-test", ".director-test.sh"}
    if ("\\" in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            or any(part in ("", ".", "..") or part.casefold() in reserved
                   or part.casefold().startswith(".env.")
                   or PurePosixPath(part).suffix.casefold() in
                   {".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".keystore", ".mobileprovision"}
                   for part in parts)):
        raise ValueError("unsafe source path")
    return parts


def read_regular(root, parts, limit):
    """Read through directory file descriptors without following symlinks."""
    no_links = os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open(root, os.O_RDONLY | no_links | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | no_links | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | no_links | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise ValueError("unsafe or oversized source file")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("oversized source file")
            return data
    finally:
        os.close(directory)


def scan(data):
    if SENSITIVE.search(data.decode("utf-8", errors="replace")):
        raise ValueError("possible credential in source")


def bundle(root, allow):
    if not isinstance(allow, list) or not allow or any(
        not isinstance(pattern, str) or pattern in ("*", "**") for pattern in allow
    ):
        raise ValueError("explicit Mac source allowlist required")
    listing = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root, timeout=15,
    )
    names = sorted({os.fsdecode(raw) for raw in listing.split(b"\0") if raw
                    and any(fnmatch.fnmatchcase(os.fsdecode(raw), pattern) for pattern in allow)})
    if not 0 < len(names) <= MAX_FILES:
        raise ValueError("invalid source file count")
    out = io.BytesIO()
    remaining = MAX_SOURCE
    with zipfile.ZipFile(out, "w") as archive:
        seen = set()
        for name in names:
            parts = source_path(name)
            key = unicodedata.normalize("NFD", name).casefold()
            if key in seen:
                raise ValueError("case-colliding source paths")
            seen.add(key)
            try:
                data = read_regular(root, parts, remaining)
            except FileNotFoundError:
                continue  # A tracked file deleted in the current isolated worktree.
            scan(data)
            remaining -= len(data)
            archive.writestr(zipfile.ZipInfo(name), data)
    result = out.getvalue()
    if len(result) > MAX_SOURCE:
        raise ValueError("oversized bundle")
    return result


def extract(data, expected, destination, allow):
    if len(data) > MAX_SOURCE or digest(data) != expected:
        raise ValueError("source hash mismatch")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        items = archive.infolist()
        if not 0 < len(items) <= MAX_FILES or sum(i.file_size for i in items) > MAX_SOURCE:
            raise ValueError("invalid bundle size")
        seen = set()
        for item in items:
            name = item.orig_filename
            parts = source_path(name)
            key = unicodedata.normalize("NFD", name).casefold()
            mode = stat.S_IFMT(item.external_attr >> 16)
            if (key in seen or mode not in (0, stat.S_IFREG) or item.compress_type != zipfile.ZIP_STORED
                    or item.flag_bits & 1 or not any(fnmatch.fnmatchcase(name, pattern) for pattern in allow)):
                raise ValueError("unsupported or unapproved bundle entry")
            seen.add(key)
            contents = archive.read(item)
            scan(contents)
            target = destination.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(contents)


def request_id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("invalid request")
    return value


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False).encode())


def publish(mailbox, app, stage, root, allow, manifest_path, goal="", platform=None, *, scope=None):
    if not APP.fullmatch(app) or stage not in ("baseline", "changed"):
        raise ValueError("invalid Mac verification scope")
    data = bundle(root, allow)
    sha = digest(data)
    old = read_json(manifest_path) if manifest_path.exists() else None
    if old and (old["sourceSha256"], old.get("platform"), old.get("scope")) == (sha, platform, scope):
        directory = mailbox / request_id(old["request"])
        if not (directory / "request.json").exists():
            write_json(directory / "request.json", old)
        return old
    if old:
        atomic_write(mailbox / request_id(old["request"]) / "superseded", b"")
    files = subprocess.check_output(
        ["git", "diff", "--name-only", "-z", "HEAD"], cwd=root, timeout=15,
    )
    changes = [os.fsdecode(file) for file in files.split(b"\0") if file
               and any(fnmatch.fnmatchcase(os.fsdecode(file), pattern) for pattern in allow)]
    if stage == "changed":
        untracked = subprocess.check_output(
            ["git", "ls-files", "-z", "--others", "--exclude-standard"], cwd=root, timeout=15,
        )
        changes.extend(os.fsdecode(file) for file in untracked.split(b"\0") if file
                       and any(fnmatch.fnmatchcase(os.fsdecode(file), pattern) for pattern in allow))
    for name in changes:
        source_path(name)
    goal = " ".join(goal.split())[:200]
    summary = "기준 소스 시험" if stage == "baseline" else (
        (f"목표: {goal} · " if goal else "") + "변경 파일: " + (", ".join(sorted(set(changes))) or "없음")
    )
    manifest = {"app": app, "request": str(uuid4()), "stage": stage, "sourceSha256": sha,
                "changeSummary": summary[:500],
                "expiresAt": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()}
    if platform in MOBILE_PLATFORMS:
        manifest["platform"] = platform
    if scope:
        manifest["scope"] = scope
    scan(manifest["changeSummary"].encode())
    directory = mailbox / manifest["request"]
    directory.mkdir(mode=0o700)
    atomic_write(directory / "source.zip", data)
    write_json(manifest_path, manifest)
    write_json(directory / "request.json", manifest)
    return manifest


MAX_FAILURE_NAMES = 20
FAILURE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,199}")
BUILD_OR_RUN_ERROR = "BUILD_OR_RUN_ERROR"


def failure_names(output):
    """Failing XCTest/swift-testing names, e.g. 'ReleaseComplianceTests.testStoreKitConfiguration'."""
    names = []
    for match in re.finditer(r"^Test Case '(?:-\[)?([^'\]\n]+?)\]?' failed \(", output, re.M):
        parts = match[1].replace(" ", ".").split(".")
        names.append(".".join(parts[-2:]))
    for match in re.finditer(r"^\S+ Test (\w+)\(\)(?: \S+)* failed after", output, re.M):
        names.append(match[1])
    names = [n for n in dict.fromkeys(names) if FAILURE_NAME.fullmatch(n)]
    return names[:MAX_FAILURE_NAMES]


def validate_result(result, manifest):
    from core.apps_ios_install import KIND, validate as validate_install

    if manifest.get("stage") == KIND:
        return validate_install(result, manifest)
    if str(manifest.get("stage")).startswith("apps-"):
        from core.apps_work import validate as validate_work

        return validate_work(result, manifest)
    keys = {"app", "request", "sourceSha256", "status", "passed", "failed", "approvedAt"}
    if manifest.get("stage") == "company" and isinstance(result, dict) and result.get("status") == "passed":
        from core.company_mac_jobs import artifact

        keys.add("artifact")
        artifact(result)
    if isinstance(result, dict) and "cases" in result:
        from core.apps_release import TESTS
        cases = result["cases"]
        if (not isinstance(cases, dict) or not cases or not set(cases) <= set(TESTS)
                or any(value != "PASS" for value in cases.values()) or manifest["stage"] not in ("baseline", "changed")):
            raise ValueError("invalid named Mac test results")
        keys.add("cases")
    if isinstance(result, dict) and "failures" in result:
        # Names of failing tests (or the build/run marker) so a failed Mac run says what failed.
        failures = result["failures"]
        if (not isinstance(failures, list) or not 0 < len(failures) <= MAX_FAILURE_NAMES
                or len(set(failures)) != len(failures)
                or not all(isinstance(name, str) and FAILURE_NAME.fullmatch(name) for name in failures)
                or manifest.get("stage") not in ("baseline", "changed") or result.get("status") not in ("failed", "timeout")):
            raise ValueError("invalid Mac failure names")
        keys.add("failures")
    statuses = {"passed", "failed", "expired", "consumed", "timeout"}
    if manifest.get("stage") in ("company", "setup"):
        statuses.add("hold")
    if (not isinstance(result, dict) or result.keys() != keys
            or any(result[k] != manifest[k] for k in ("app", "request", "sourceSha256"))
            or result["status"] not in statuses
            or any(type(result[k]) is not int or not 0 <= result[k] <= 100000 for k in ("passed", "failed"))):
        raise ValueError("invalid Mac result")
    approval = result["approvedAt"]
    if result["status"] in ("passed", "failed", "timeout"):
        if not isinstance(approval, str) or datetime.fromisoformat(approval).tzinfo is None:
            raise ValueError("missing Discord approval timestamp")
    elif approval is not None or result["passed"] or result["failed"]:
        raise ValueError("unexpected test evidence")
    if result["status"] == "passed" and (not result["passed"] or result["failed"]):
        raise ValueError("a passing result requires passing tests")
    return result


def verify_remote(mailbox, app, stage, worktree, allow, run_dir, goal="", *, empty_baseline=False, mission=None):
    from core.discord_intake import projects_file

    try:
        registry = read_json(projects_file())
        configured = registry[app].get("mac_platform")
        platform = configured if isinstance(configured, str) and configured in MOBILE_PLATFORMS else None
        templated = bool(registry[app].get("verification_template"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        platform, templated = None, False
    scope = None
    if templated:
        from core.apps_mac_setup import SetupPending, ensure, scope_policy
        try:
            platform = platform or "ios"
            if mission:
                policy = scope_policy(app, platform, allow, mission)
                migrated = Path(mailbox) / ".apps-mac-setup" / f"{app}-{mission}.migration.json"
                if migrated.is_file() and read_json(migrated).get("policy") == policy:
                    scope = read_json(migrated)
                    if (scope.get("mission"), scope.get("policy"), scope.get("platform")) != (mission, policy, platform):
                        raise ValueError("wrong migrated Mac scope")
                else:
                    grant = ensure(mailbox, app, platform, allow, mission=mission)
                    scope = {"approval": grant["request"], "approvalSha": grant["sourceSha256"],
                             "mission": mission, "policy": policy, "platform": platform}
            else:
                ensure(mailbox, app, platform, allow)
        except SetupPending as exc:
            raise MacTestPending(str(exc)) from None
        except (OSError, ValueError, KeyError) as exc:
            raise MacTestPending(f"맥 사용 결재 확인 필요 ({type(exc).__name__})") from exc
    if templated and stage == "baseline" and empty_baseline:
        # The Mac setup approval still applies. There is no source to hand off yet.
        from core.apps_flow import empty_baseline_result
        return empty_baseline_result()
    try:
        manifest = publish(Path(mailbox), app, stage, Path(worktree), allow,
                           Path(run_dir) / f"mac-{stage}.json", goal=goal, platform=platform, scope=scope)
        path = Path(mailbox) / manifest["request"] / "result.json"
        if not path.exists():
            raise MacTestPending(f"맥 시험 {'결과 대기' if scope else 'Discord 승인·결과 대기'} ({stage}, {manifest['request']})")
        result = validate_result(read_json(path), manifest)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise MacTestPending(f"맥 시험 전달 확인 필요 ({type(exc).__name__})") from exc
    if result["status"] in ("expired", "consumed"):
        raise MacTestPending(f"맥 시험 {result['status']} ({manifest['request']}) · 운영자 확인 필요")
    passed, failed = result["passed"], result["failed"]
    ok = result["status"] == "passed"
    return {
        "passed": ok, "summary": f"Mac test: {result['status']}" + (
            " (실패: " + ", ".join(result["failures"]) + ")" if result.get("failures") else ""),
        "test_counts": {"passed": passed, "failed": failed, "total": passed + failed},
        "build_errors": [], "build_errors_source": None,
        "build": {"executed": False, "passed": True},
        "lint": {"executed": False, "passed": True},
        "test": {"executed": True, "passed": ok, "output": ""},
        "mac_trial": result,
    }


def export_development_result(state, mission_id, *, app, intake_id=None):
    """Rebuild the company result from the identified mission's current evidence."""
    from core.apps_mac_runner import source_test_evidence

    if not isinstance(mission_id, str) or not MISSION.fullmatch(mission_id) or not APP.fullmatch(app):
        return None
    try:
        mission = read_json(state / "data/missions" / f"{mission_id}.json")
    except FileNotFoundError:
        return None
    if (mission.get("mission_id") != mission_id or mission.get("source") != f"apps:{app}"
            or (intake_id is not None and mission.get("request_id") != intake_id)):
        return None
    steps = mission.get("steps") or []
    step = steps[-1] if steps else {}
    last = step.get("result") or {}
    run_id = step.get("run_id")
    verification, manifest = {}, {}
    if isinstance(run_id, str) and RUN.fullmatch(run_id) and last.get("run_id") == run_id:
        run = state / "runs" / run_id
        try:
            verification = read_json(run / "verification.json")
            manifest = read_json(run / "mac-changed.json")
        except (FileNotFoundError, ValueError):
            pass
    test = verification.get("test") or {}
    counts = verification.get("test_counts") or {}
    test_pass = (verification.get("passed") is True and test.get("executed") is True
                 and test.get("passed") is True and type(counts.get("passed")) is int
                 and counts["passed"] > 0 and type(counts.get("failed")) is int and counts["failed"] == 0)
    passed = (mission.get("status") == "DONE" and last.get("review_verdict") == "pass"
              and last.get("final_state") == "PASS" and test_pass)
    evidence = []
    platform, sha = manifest.get("platform"), manifest.get("sourceSha256")
    if "mac_trial" in verification or "mac_trial" in last:
        try:
            trial = verification["mac_trial"]
            if (manifest["stage"] != "changed" or manifest["app"] != app or last.get("mac_trial") != trial
                    or not isinstance(sha, str) or not SHA.fullmatch(sha)):
                raise ValueError("Mac trial does not match the changed source manifest")
            request_id(manifest["request"])
            validate_result(trial, manifest)
        except (ValueError, KeyError, TypeError):
            passed = False
        else:
            passed = passed and trial["status"] == "passed"
            if isinstance(platform, str) and platform in MOBILE_PLATFORMS:
                proof = source_test_evidence(platform, sha, trial)
                evidence.append(dict(proof, app_key=app, mission_id=mission_id, passed=passed))
    from core.apps_release import TESTS, review_ok
    mac = verification.get("mac_trial")
    cases = mac.get("cases", {}) if isinstance(mac, dict) else {}
    try:
        review = read_json(state / "runs" / run_id / "review.json") if verification else {}
    except (OSError, ValueError):
        review = {}
    if platform == "ios" or not evidence:
        passed = bool(passed and evidence and review_ok(review) and counts["passed"] >= len(TESTS)
                      and mac["passed"] == counts["passed"] and mac["failed"] == counts["failed"]
                      and cases == dict.fromkeys(TESTS, "PASS"))
        for proof in evidence:
            proof["passed"] = passed
    record = {"schema": 2, "cases": cases, "review_summary": review.get("summary", "") if passed else "",
              "device_status": "실기기 대기" if passed else "증빙 확인 필요", "app_key": app, "mission_id": mission_id, "status": mission.get("status"),
              "intake_id": mission.get("request_id"), "independent_review": last.get("review_verdict"),
              "test_status": "PASS" if passed else "FAIL" if test.get("executed") is True else "UNVERIFIED",
              "passed": passed, "updated_at": mission.get("updated_at"), "evidence": evidence}
    folder = state / "data/apps-results"
    folder.mkdir(mode=0o700, exist_ok=True)
    write_json(folder / f"{mission_id}.json", record)
    return record
