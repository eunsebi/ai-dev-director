"""Typed Apps work that the NAS hands to the owner's Mac through the existing mailbox.

Two kinds: rendering an app's initial design, and developing one app with Orca workers.
One request is one work bundle with one Mac-use approval (auto-accepted after 20 minutes on the
server). The NAS publishes and reads; the Mac receiver (mac_test.py) executes and reports.
"""

import base64
import binascii
import fcntl
import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from core.apps_mac_exchange import APP, MAX_SOURCE, SHA, atomic_write, digest, read_json, request_id, scan, write_json

DESIGN, DEVELOP = "apps-mac-design", "apps-mac-dev"
STAGES = {DESIGN: "apps-design", DEVELOP: "apps-dev"}
# Must stay identical to appsMacJobs in the site's apps/ingest/src/app.ts.
JOBS = {
    DESIGN: "앱 초기 시안 화면을 맥에서 실제 크기로 캡처해요. 예상 3분 이내, 화면을 가리지 않아요.",
    DEVELOP: "승인한 시안대로 맥의 Orca에서 개발·시험·설치 파일까지 이어서 진행해요. 맥을 켜 둔 동안 진행하고 꺼지면 이어서 해요.",
}
DAYS = 7
ALLOW = ["*.html", "pages.json", "order.json", "approval.md", "design.md", "plan.md", "design.json", "screens/*.png"]
ARTIFACT_MAX = 14 * 1024 * 1024
BUNDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{3,80}")
NAME = re.compile(r"[^·\r\n<>|]{1,20}")
APPROVAL = re.compile(r"A-\d{8}-\d{3}")
STATES = ("waiting", "working", "limit", "blocked", "held")
RESULTS = ("passed", "failed", "expired", "consumed")
# The Mac reports every two minutes; one tick with tests, simulator and install build can take close to this.
SILENT = timedelta(minutes=45)
PROGRESS_KEYS = {"state", "step", "detail", "updated", "percent", "limits", "problem", "index", "total", "agent", "since", "done", "next", "action", "todo", "paused"}
TEXTS = {"step": 40, "detail": 300, "problem": 600, "agent": 40, "next": 60, "action": 200, "todo": 200}


def summary(kind, app, name):
    if not APP.fullmatch(app) or not NAME.fullmatch(name) or name != name.strip():
        raise ValueError("invalid Apps work scope")
    return f"{app} · {name} · {JOBS[kind]}"


def pack(files):
    """Deterministic zip, so the same work always has the same hash."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as out:
        for name in sorted(files):
            if not name.endswith(".png"):
                scan(files[name])
            out.writestr(zipfile.ZipInfo(name), files[name])
    data = archive.getvalue()
    if len(data) > MAX_SOURCE:
        raise ValueError("oversized Apps work")
    return data


def publish(mailbox, state, client, kind, app, name, bundle, files, now=None):
    """Publish one bundle once. An expired, never started request is replaced by a new one."""
    now = now or datetime.now(timezone.utc)
    if not BUNDLE.fullmatch(bundle):
        raise ValueError("invalid Apps work bundle")
    text, data = summary(kind, app, name), pack(files)
    sha = digest(data)
    path = state / f"{kind}-{bundle}.json"
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifest = read_json(path) if path.exists() else None
        if manifest and (manifest["sourceSha256"], manifest["changeSummary"]) != (sha, text):
            raise ValueError("existing Apps work differs; review required")
        if manifest and expired(mailbox, manifest, now):
            directory = mailbox / request_id(manifest["request"])
            if directory.is_dir():
                atomic_write(directory / "superseded", b"")
            manifest = None
        if manifest is None:
            manifest = {"app": kind, "request": str(uuid4()), "stage": STAGES[kind], "target": app, "bundle": bundle,
                        "sourceSha256": sha, "changeSummary": text, "expiresAt": (now + timedelta(days=DAYS)).isoformat()}
            write_json(path, manifest)
        directory = mailbox / manifest["request"]
        directory.mkdir(mode=0o700, exist_ok=True)
        if not (directory / "request.json").exists():
            atomic_write(directory / "source.zip", data)
            # The card appears even while the Mac is off. A network failure retries the same request.
            client.request(kind, manifest["request"], datetime.fromisoformat(manifest["expiresAt"]),
                           source={"sourceSha256": sha, "changeSummary": text}, company=True)
            write_json(directory / "request.json", manifest)
        return manifest


def expired(mailbox, manifest, now):
    directory = mailbox / request_id(manifest["request"])
    result = directory / "result.json"
    if result.exists():
        return read_json(result).get("status") == "expired"
    # Once the Mac has started, the server approval was used and the bundle has no deadline. A refusal has none
    # either: the server keeps it until the owner presses resume, and a new request could be auto-accepted.
    row = read_json(directory / "progress.json") if (directory / "progress.json").exists() else {}
    return "percent" not in row and row.get("state") != "held" and now >= datetime.fromisoformat(manifest["expiresAt"])


def clean_progress(row):
    """Only short, typed fields leave the Mac. The company checks them again before showing them."""
    if (not isinstance(row, dict) or not {"state", "step", "updated"} <= row.keys() <= PROGRESS_KEYS or row["state"] not in STATES
            or datetime.fromisoformat(row["updated"]).tzinfo is None
            or any(not isinstance(row.get(k, ""), str) or len(row.get(k, "")) > n for k, n in TEXTS.items())
            or any(type(row.get(k, 0)) is not int or not 0 <= row.get(k, 0) <= 100 for k in ("percent", "index", "total"))
            or row.get("index", 0) > row.get("total", 0) or type(row.get("paused", False)) is not bool
            or "since" in row and datetime.fromisoformat(row["since"]).tzinfo is None
            or not isinstance(row.get("done", []), list) or len(row.get("done", [])) > 16
            or any(not isinstance(item, str) or not 0 < len(item) <= 60 for item in row.get("done", []))):
        raise ValueError("invalid Apps work progress")
    limits = row.get("limits", [])
    if (not isinstance(limits, list) or len(limits) > 3 or any(
            not isinstance(x, dict) or x.keys() != {"name", "reason", "resets_at"} or not isinstance(x["name"], str) or len(x["name"]) > 20
            or not isinstance(x["reason"], str) or len(x["reason"]) > 80 or type(x["resets_at"]) not in (int, float, type(None)) for x in limits)):
        raise ValueError("invalid Apps limit report")
    if row["state"] == "limit" and not limits or row["state"] == "blocked" and not row.get("problem"):
        raise ValueError("missing Apps wait reason")
    scan(json.dumps(row, ensure_ascii=False).encode())
    return row


def artifact(result):
    """PNG captures as {name: bytes}."""
    try:
        data = base64.b64decode(result["artifact"], validate=True)
        if len(data) > ARTIFACT_MAX:
            raise ValueError
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            items = archive.infolist()
            if not 0 < len(items) <= 20 or sum(item.file_size for item in items) > ARTIFACT_MAX:
                raise ValueError
            files = {item.filename: archive.read(item) for item in items}
    except (KeyError, TypeError, binascii.Error, zipfile.BadZipFile, ValueError):
        raise ValueError("invalid Apps captures") from None
    if any(not re.fullmatch(r"(?:\d{2}|icon)\.png", name) or not body.startswith(b"\x89PNG\r\n\x1a\n") for name, body in files.items()):
        raise ValueError("invalid Apps captures")
    return files


BUILD_KEYS = {"run", "commit", "source_path", "source_sha256", "artifact_path", "artifact_sha256", "tests", "criteria", "review_sha256", "makers", "reviewers", "built_at"}


def check_build(build, manifest):
    """The final evidence. Paths must belong to this app, so a card can never point elsewhere."""
    if not isinstance(build, dict) or build.keys() != BUILD_KEYS:
        raise ValueError("invalid Apps build evidence")
    source, install = Path(str(build["source_path"])), Path(str(build["artifact_path"]))
    if (build["run"] != manifest["bundle"] or not re.fullmatch(r"[0-9a-f]{40}", str(build["commit"]))
            or any(not SHA.fullmatch(str(build[k])) for k in ("source_sha256", "artifact_sha256", "review_sha256"))
            or any(not p.is_absolute() or ".." in p.parts or len(str(p)) > 400 or any(ord(c) < 32 for c in str(p)) for p in (source, install))
            or source.name != manifest["target"]
            or install.parts[-5:] != ("ios-install-builds", manifest["target"], manifest["bundle"], build["source_sha256"], "install.zip")
            or datetime.fromisoformat(build["built_at"]).tzinfo is None):
        raise ValueError("invalid Apps build evidence")
    for key in ("tests", "criteria", "makers", "reviewers"):
        rows = build[key]
        if (not isinstance(rows, list) or not 0 < len(rows) <= 60 or len(set(rows)) != len(rows)
                or any(not isinstance(row, str) or not re.fullmatch(r"[A-Za-z0-9_-]{2,60}", row) for row in rows)):
            raise ValueError("invalid Apps build evidence")
    return build


def validate(result, manifest):
    keys = {"app", "request", "sourceSha256", "status", "approvedAt"}
    if manifest["stage"] not in STAGES.values() or not isinstance(result, dict):
        raise ValueError("invalid Apps work result")
    status = result.get("status")
    if status == "passed":
        keys.add("artifact" if manifest["stage"] == STAGES[DESIGN] else "build")
    if status == "failed":
        keys.add("problem")
    if (result.keys() != keys or status not in RESULTS or any(result[k] != manifest[k] for k in ("app", "request", "sourceSha256"))
            or "problem" in keys and (not isinstance(result["problem"], str) or not 0 < len(result["problem"]) <= 600)):
        raise ValueError("invalid Apps work result")
    if status in ("passed", "failed"):
        if not isinstance(result["approvedAt"], str) or datetime.fromisoformat(result["approvedAt"]).tzinfo is None:
            raise ValueError("missing Mac approval timestamp")
    elif result["approvedAt"] is not None:
        raise ValueError("unexpected Mac approval timestamp")
    if "artifact" in keys:
        artifact(result)
    if "build" in keys:
        check_build(result["build"], manifest)
    return result


def silent(progress, now):
    """Show a Mac that stopped answering as switched off. A state the company acts on (a decision or a limit
    card of the owner) stays as it is, or the company would close that card."""
    if progress["state"] in ("held", "blocked", "limit") or now - datetime.fromisoformat(progress["updated"]) < SILENT:
        return progress
    return {**progress, "state": "waiting", "detail": "맥이 꺼져 있어 대기 중 · 켜고 로그인하면 자동으로 이어서 진행"}


def status(mailbox, state, kind, bundle, now=None):
    """What the NAS knows: {"state": none|published|expired|<progress state>|passed|failed, ...}."""
    path = state / f"{kind}-{bundle}.json"
    if not BUNDLE.fullmatch(bundle) or not path.exists():
        return {"state": "none"}
    manifest = read_json(path)
    directory = mailbox / request_id(manifest["request"])
    now = now or datetime.now(timezone.utc)
    row = {"state": "published", "request": manifest["request"], "expires": manifest["expiresAt"]}
    if not (directory / "request.json").exists():
        return dict(row, state="none")
    if (directory / "progress.json").exists():
        progress = clean_progress(read_json(directory / "progress.json"))
        row.update(progress if (directory / "result.json").exists() else silent(progress, now), seen=progress["updated"])
    if (directory / "result.json").exists():
        result = validate(read_json(directory / "result.json"), manifest)
        row.update({k: result[k] for k in ("build", "problem", "artifact") if k in result}, state=result["status"])
    elif expired(mailbox, manifest, now):
        row["state"] = "expired"
    return row


def control(mailbox, state, bundle, orders):
    """Owner decisions for a running bundle. The Mac proves each one with the server before using it."""
    if not isinstance(orders, list) or len(orders) > 20:
        raise ValueError("invalid Apps control")
    for row in orders:
        if (not isinstance(row, dict) or row.keys() != {"use", "approval", "sha256", "decision", "memo"} or not isinstance(row["memo"], str) or len(row["memo"]) > 1000 or not APPROVAL.fullmatch(str(row["approval"]))
                or not SHA.fullmatch(str(row["sha256"])) or (row["use"], row["decision"]) not in
                (("limit", "confirm"), ("retry", "confirm"), ("retry", "revise"))):
            raise ValueError("invalid Apps control")
    manifest = read_json(state / f"{DEVELOP}-{bundle}.json")
    path = mailbox / request_id(manifest["request"]) / "control.json"
    if not path.exists() or read_json(path) != orders:
        write_json(path, orders)


def board(mailbox, now=None):
    """Every unfinished development bundle, for the live board. Only the typed progress leaves the NAS."""
    rows = []
    for path in sorted(mailbox.glob("*/progress.json")):
        directory = path.parent
        if (directory / "result.json").exists() or (directory / "superseded").exists():
            continue
        manifest = read_json(directory / "request.json")
        if manifest["app"] == DEVELOP:
            rows.append({"app": manifest["target"], "name": manifest["changeSummary"].split(" · ")[1], "bundle": manifest["bundle"],
                         "request": manifest["request"], **silent(clean_progress(read_json(path)), now or datetime.now(timezone.utc))})
    return rows[:8]
