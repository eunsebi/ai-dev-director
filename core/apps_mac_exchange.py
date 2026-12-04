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


def publish(mailbox, app, stage, root, allow, manifest_path, goal=""):
    if not APP.fullmatch(app) or stage not in ("baseline", "changed"):
        raise ValueError("invalid Mac verification scope")
    data = bundle(root, allow)
    sha = digest(data)
    old = read_json(manifest_path) if manifest_path.exists() else None
    if old and old["sourceSha256"] == sha:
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
    scan(manifest["changeSummary"].encode())
    directory = mailbox / manifest["request"]
    directory.mkdir(mode=0o700)
    atomic_write(directory / "source.zip", data)
    write_json(manifest_path, manifest)
    write_json(directory / "request.json", manifest)
    return manifest


def validate_result(result, manifest):
    keys = {"app", "request", "sourceSha256", "status", "passed", "failed", "approvedAt"}
    if manifest.get("stage") == "company" and isinstance(result, dict) and result.get("status") == "passed":
        from core.company_mac_jobs import artifact

        keys.add("artifact")
        artifact(result)
    statuses = {"passed", "failed", "expired", "consumed", "timeout"}
    if manifest.get("stage") == "company":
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


def verify_remote(mailbox, app, stage, worktree, allow, run_dir, goal=""):
    try:
        manifest = publish(Path(mailbox), app, stage, Path(worktree), allow,
                           Path(run_dir) / f"mac-{stage}.json", goal=goal)
        path = Path(mailbox) / manifest["request"] / "result.json"
        if not path.exists():
            raise MacTestPending(f"맥 시험 Discord 승인·결과 대기 ({stage}, {manifest['request']})")
        result = validate_result(read_json(path), manifest)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise MacTestPending(f"맥 시험 전달 확인 필요 ({type(exc).__name__})") from exc
    if result["status"] in ("expired", "consumed"):
        raise MacTestPending(f"맥 시험 {result['status']} ({manifest['request']}) · 운영자 확인 필요")
    passed, failed = result["passed"], result["failed"]
    ok = result["status"] == "passed"
    return {
        "passed": ok, "summary": f"Mac test: {result['status']}",
        "test_counts": {"passed": passed, "failed": failed, "total": passed + failed},
        "build_errors": [], "build_errors_source": None,
        "build": {"executed": False, "passed": True},
        "lint": {"executed": False, "passed": True},
        "test": {"executed": True, "passed": ok, "output": ""},
        "mac_trial": result,
    }
