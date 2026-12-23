"""One-shot automatic start of a NAS Apps request linked to an owner approval.

The host tick (auto_start_tick.py) supplies approval evidence read from the
PaperCode database. This module checks it against the queued request and
allows one automatic attempt per approval. Standard library only at import
time, because the host tick imports it too.
"""

import hashlib
import json
import os
import re
import time
import unicodedata

# Must stay identical to the text the company client appends to a request.
SUFFIX = "격리 구현과 독립 검토. 맥 시험은 별도 Discord 승인 경유. 원본 적용·배포·제출 금지."
GATES = {"APPS-PRD": ("A4 UI 구성 결재", "A4 PRD 착수"), "APPS-DEMO": ("A4 중간 시연",),
         "APPS-DESIGN": ("A4 초기 시안",), "APPS-FINAL": ("A5 최종 완성",)}
# New apps are developed by Orca workers on the Mac (core/apps_orca.py). The Director is the reserve:
# these two stages start here only when the owner put this file in the control directory.
RESERVE_STAGES, RESERVE_FLAG = ("APPS-DESIGN", "APPS-FINAL"), "director-reserve-on"
# The final card starts work only when the owner asks for changes. Confirming it never does.
DECISION = {"APPS-FINAL": ("revise", "수정 요청")}
# Must stay identical to company_apps_flow.REVISION, which writes the change request.
REVISION = re.compile(r"최종 완성 수정 요청 · 결재 본문 SHA256 ([0-9a-f]{64})\n수정 내용:\n((?:> [^\n]*\n)+)승인 시안:\n(.+)", re.S)
APPROVAL_ID = re.compile(r"A-\d{8}-\d{3}")
SHA = re.compile(r"[0-9a-f]{64}")
DETAIL_MAX = 2500


def normalize(text):
    """The line cleanup PaperCode ingest applies to an approval body."""
    lines = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [re.sub(r"[ \t]+", " ", re.sub(r"[\x00-\x08\x0b-\x1f\x7f]+", " ", line)).strip() for line in lines]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:DETAIL_MAX]


def fingerprint(approval):
    value = [approval.get(key) for key in ("id", "mission", "title", "stage", "detail")]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def body_fingerprint(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def quota_reason(snapshot, now):
    from core.apps_flow import quota_hold

    return quota_hold(snapshot, now)


def required_decision(stage):
    """(decision, card status) that lets this stage start a mission."""
    return DECISION.get(stage, ("confirm", "확정"))


def title_label(stage, project, title):
    """The gate label of a card title, or None. New cards put the app name before the label."""
    if not isinstance(title, str) or not isinstance(project, str):
        return None
    return next((label for label in GATES.get(stage, ())
                 if re.fullmatch(rf"\[{re.escape(project)}\] (?:[^\r\n·]{{1,20}} · )?{re.escape(label)}", title)), None)


def history_lines(approval_id):
    """Board history entries that prove the company processed the owner's decision."""
    return {f"{label}: {approval_id} · {required_decision(stage)[1]}"
            for stage, labels in GATES.items() for label in labels}


def quote_memo(memo):
    """Same rule as company_apps_flow.quote_memo."""
    lines = [line.strip() for line in memo.splitlines() if line.strip()]
    quoted = "\n".join("> " + line for line in lines)
    return quoted if len(quoted) <= 1200 else "> " + " / ".join(lines)


def revision_matches(spec, approval):
    """A change request repeats the owner's memo and the design the card names, nothing else."""
    parts, memo, detail = REVISION.fullmatch(spec), approval.get("memo"), approval["detail"]
    if not parts or not isinstance(memo, str) or not memo.strip():
        return False
    sha, quoted, design = parts.groups()
    named = re.search(r"^승인 시안: A-\d{8}-\d{3} SHA256 ([0-9a-f]{64})$", detail, re.M)
    return (sha == approval.get("body_sha256") == body_fingerprint(detail)
            and quoted == quote_memo(memo) + "\n"
            and named is not None and named[1] == body_fingerprint(design))


def matches(item, approval):
    """True only when the queued request is exactly what the approval card showed."""
    aid, stage = approval.get("id"), approval.get("stage")
    project, detail = item.get("project"), approval.get("detail")
    request = item.get("request")
    if not (isinstance(aid, str) and APPROVAL_ID.fullmatch(aid) and stage in GATES
            and isinstance(project, str) and isinstance(detail, str) and detail
            and isinstance(request, str)):
        return False
    # The snapshot shortens the mission to 20 characters. The title keeps the full name.
    if (approval.get("mission") not in (project, project[:20])
            or title_label(stage, project, approval.get("title")) is None):
        return False
    head, tail = f"[{aid}] ", "\n" + SUFFIX
    if not (request.startswith(head) and request.endswith(tail)):
        return False
    spec = request[len(head):-len(tail)]
    if approval.get("decision", "confirm") != required_decision(stage)[0]:
        return False
    if stage == "APPS-FINAL":
        return len(detail) < DETAIL_MAX and revision_matches(spec, approval)
    # A body at the snapshot limit may have been cut, so it cannot prove equality.
    return (len(detail) < DETAIL_MAX and normalize(spec) == detail
            and approval.get("body_sha256") == body_fingerprint(spec))


def claim(ledger, approval_id, record):
    """Reserve the single automatic attempt. False when it was already used."""
    ledger.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(ledger / (approval_id + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
        handle.flush()
        os.fsync(handle.fileno())
    return True


def registered(item):
    from pathlib import Path
    from core.discord_intake import projects

    app = item.get("project")
    path = Path("/projects") / str(app)
    entry = projects().get(app) or {}
    return (entry.get("path") == str(path) and item.get("project_path") == str(path)
            and path.is_dir() and not path.is_symlink()
            and verification_ready(entry, bool(os.environ.get("DIRECTOR_APPS_MAC_MAILBOX"))))


def verification_ready(entry, mac):
    command = entry.get("verification_command")
    if (not isinstance(command, list) or not command
            or not all(isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in command)):
        return False
    if not mac:
        return True
    allow = entry.get("mac_source")
    return (isinstance(allow, list) and bool(allow)
            and all(isinstance(pattern, str) and pattern and pattern not in ("*", "**") for pattern in allow))


def run(evidence, store, start_intake):
    """Start at most one request. The caller holds the operator lock."""
    from core import discord_intake
    from nas_limits import work_permission

    if not isinstance(evidence, dict) or not isinstance(evidence.get("approvals"), list):
        return {"auto_start": "invalid-evidence"}
    reason = work_permission(evidence.get("work"), time.time())
    if reason:
        return {"auto_start": reason}
    if any(mission.get("status") == "RUNNING" for mission in store.all()):
        return {"auto_start": "mission-running"}
    ledger = discord_intake.intake_dir().parent / "auto-start"
    approvals = [row for row in evidence["approvals"] if isinstance(row, dict)]
    for path in sorted(discord_intake.intake_dir().glob("REQ-*.json")):
        try:
            item = discord_intake.load(path.stem)
        except (OSError, ValueError):
            continue
        if (item.get("id") != path.stem or item.get("status") != "waiting"
                or item.get("from") != "paperCode Apps" or item.get("auto_start")):
            continue
        approval = next((row for row in approvals if matches(item, row)), None)
        if not approval:
            continue
        if not registered(item):
            return {"auto_start": "project-verification-unavailable", "request_id": item["id"]}
        record = {"request_id": item["id"], "at": time.time(), "detail_sha256": fingerprint(approval)}
        if not claim(ledger, approval["id"], record):
            continue
        # Visible to the company status reply if the start does not go through.
        item["auto_start"] = {"approval": approval["id"], "at": record["at"]}
        discord_intake._save(item)
        result = start_intake(item["id"])
        return {"auto_start": "attempted", "request_id": item["id"], "result": result}
    return {"auto_start": "no-eligible-request"}
