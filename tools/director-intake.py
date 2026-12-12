#!/usr/bin/python3
"""director-intake: OpenClaw VM → 맥 '접수 전용' SSH 명령 (2026-11-12).

맥 ~/.ssh/authorized_keys의 VM 열쇠 줄에 command="~/.local/bin/director-intake",restrict 로 묶는다.
그 열쇠로는 이 명령만 돈다(셸·포워딩 없음). 받은 요청은 Director 「디스코드 접수함」에 쌓이고,
사용자가 Director 콘솔에서 [시작]을 눌러야만 미션이 시작된다.

  ssh mac-intake projects            허용 프로젝트 목록
  ssh mac-intake submit <프로젝트>   표준입력(JSON {"request": "...", "from": "..."} 또는 글자)을 접수
  ssh mac-intake status <REQ-…>      접수 상태와 미션 진행
  ssh mac-intake list                최근 접수 10개
  ssh mac-intake files <프로젝트> [폴더]           git에 올라간 파일 목록(읽기 전용, 2026-11-13)
  ssh mac-intake read <프로젝트> <파일> [시작줄] [줄수]   파일 내용(줄 번호, 한 번에 최대 400줄)
  ssh mac-intake search <프로젝트> <낱말> [폴더]   git grep 결과(최대 80줄)

읽기는 git이 추적하는 파일만 된다(.gitignore에 있는 CLAUDE.md·.env 등은 못 읽음). 비밀 파일 이름은 막고,
비밀값처럼 보이는 글자는 [가림]으로 바꾼다. 쓰기·실행은 하지 않는다. 이름에 빈칸이 있으면 따옴표로 감싼다.

허용 프로젝트: ~/.config/director-intake/projects.json  {"eodiya": {"path": "/abs/path", "name": "어디야"}}
"""
import hashlib, json, os, re, secrets, shlex, subprocess, sys
from datetime import datetime
from pathlib import Path

HOME = Path.home()
DIRECTOR = Path(os.environ.get("DIRECTOR_HOME") or HOME / "work" / "ai-dev-director")
INTAKE = Path(os.environ.get("DIRECTOR_INTAKE_DIR") or DIRECTOR / "data" / "intake")
MISSIONS = DIRECTOR / "data" / "missions"
PROJECTS = Path(os.environ.get("DIRECTOR_INTAKE_PROJECTS") or HOME / ".config" / "director-intake" / "projects.json")
ID_RE = re.compile(r"^REQ-\d{14}-[0-9a-f]{6}$")
APPROVED_REQUEST = re.compile(r"^\[(A-\d{8}-\d{3})\] ")
MAX_WAITING, MAX_PER_DAY = 10, 20
SECRET = re.compile(r"Bearer [A-Za-z0-9_-]{20,}|(PASSWORD|[Pp]ass(word|wd)?|비밀번호|비번)\s*[:=]\s*\S{6,}|sk-[A-Za-z0-9_-]{20,}"
                    r"|gh[po]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|pcn_[A-Za-z0-9_-]{30,}|PRIVATE KEY-----|AKIA[0-9A-Z]{16}")
DENY_NAME = re.compile(r"(^|/)(CLAUDE\.md|AGENTS\.local\.md|\.env(\..*)?|\.netrc|\.npmrc|\.pypirc|id_[a-z0-9]+(\.pub)?|GoogleService-Info\.plist"
                       r"|google-services\.json|.*\.(pem|key|p12|p8|pfx|keystore|jks|mobileprovision|cer|der|sqlite|db))$"
                       r"|(^|/)[^/]*(secret|credential|password|passwd|token)[^/]*$", re.I)
MAX_READ_LINES, MAX_FILE_BYTES, MAX_SEARCH = 400, 2 * 1024 * 1024, 80
SAY = {"waiting": "시작 대기(맥 Director 콘솔에서 [시작]을 눌러야 시작)", "started": "시작함", "discarded": "버림"}


def out(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


def projects():
    try:
        raw = json.loads(PROJECTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if re.fullmatch(r"[a-z0-9-]{1,30}", str(k)) and isinstance(v, dict) and v.get("path")}


def items():
    if not INTAKE.exists():
        return []
    res = []
    for p in sorted(INTAKE.glob("REQ-*.json"), reverse=True):
        try:
            res.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return res


def mission_info(mid):
    if not mid or not re.fullmatch(r"MSN-[0-9A-Za-z-]{6,60}", mid):
        return None
    try:
        m = json.loads((MISSIONS / f"{mid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    steps = m.get("steps") or []
    last = steps[-1] if steps else {}
    result = last.get("result") or {}
    return {"independent_review": result.get("review_verdict"), "step_state": result.get("final_state"),
            "mission_id": mid, "status": m.get("status"), "steps": len(steps), "last_step": {k: last.get(k) for k in ("title", "state", "verdict") if last.get(k)},
            "blocked_reason": (m.get("blocked_reason") or "")[:1500] or None, "updated_at": m.get("updated_at")}


def submit(project):
    proj = projects().get(project)
    if not proj:
        out({"ok": False, "reason": "unregistered-project", "error": "Director에 등록되지 않은 프로젝트입니다",
             "allowed": sorted(projects())}, 2)
    raw = sys.stdin.read(16 * 1024 + 1)
    if len(raw) > 16 * 1024:
        out({"ok": False, "error": "요청이 너무 깁니다(16KB)"}, 2)
    try:
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        body = {"request": raw}
    text = re.sub(r"[\u0000-\u0008\u000b-\u001f\u007f]", " ", str(body.get("request") or "")).strip()
    sender = re.sub(r"[^\w .@#:-]", "", str(body.get("from") or ""))[:60]
    if not 5 <= len(text) <= 4000:
        out({"ok": False, "error": "요청은 5~4000자여야 합니다"}, 2)
    if SECRET.search(text):
        out({"ok": False, "error": "비밀값(토큰·비밀번호 등)으로 보이는 내용이 있어 받지 않았습니다"}, 2)
    profile = body.get("profile") if sender == "paperCode Apps" else None
    if profile is not None and profile not in ("quick", "standard", "deep"):
        out({"ok": False, "error": "Apps profile: quick, standard 또는 deep 필요"}, 2)
    request_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    approval = APPROVED_REQUEST.match(text) if sender == "paperCode Apps" else None
    if sender == "paperCode Apps" and "request_sha256" in body and body["request_sha256"] != request_sha:
        out({"ok": False, "reason": "body-fingerprint-mismatch", "error": "확정한 요청과 접수 본문의 지문이 다릅니다"}, 2)
    all_items = items()
    if approval:
        previous = next((i for i in all_items if i.get("from") == sender and
                         str(i.get("request", "")).startswith(approval[0])), None)
        if previous and (previous.get("request") != text or previous.get("project") != project
                         or previous.get("profile") != profile):
            out({"ok": False, "reason": "body-fingerprint-mismatch",
                 "error": "이미 접수된 결재의 앱·본문 또는 실행 설정이 다릅니다"}, 2)
    # 같은 요청을 한 번 더 보내면(재시도 등) 새로 만들지 않고 기다리는 접수 번호를 돌려준다
    same = next((i for i in all_items if (i.get("status") == "waiting" or sender == i.get("from") == "paperCode Apps") and i.get("project") == project and i.get("request") == text), None)
    if same:
        out({"ok": True, "id": same["id"], "duplicate": True, "reason": "duplicate", "project": proj.get("name", project),
             "message": f"이미 접수된 요청입니다({same['id']}). 맥 Director 작업실 「디스코드 접수함」에서 [시작]을 누르면 됩니다."})
    hold = os.environ.get("DIRECTOR_APPS_INTAKE_HOLD") if sender == "paperCode Apps" else None
    if hold == "vacation":
        out({"ok": False, "reason": "vacation", "error": "Apps 휴가 중이거나 휴가 요청이 대기 중입니다"}, 3)
    if hold and hold.startswith("usage-limit:"):
        out({"ok": False, "reason": "usage-limit", "error": hold.split(":", 1)[1]}, 3)
    today = datetime.now().strftime("%Y%m%d")
    if sum(1 for i in all_items if i.get("status") == "waiting") >= MAX_WAITING:
        out({"ok": False, "reason": "waiting-limit", "error": f"시작을 기다리는 접수가 {MAX_WAITING}개입니다. Director에서 먼저 처리하세요"}, 3)
    if sum(1 for i in all_items if str(i.get("id", "")).startswith(f"REQ-{today}")) >= MAX_PER_DAY:
        out({"ok": False, "reason": "daily-limit", "error": f"오늘은 {MAX_PER_DAY}개까지 접수할 수 있습니다"}, 3)
    ident = f"REQ-{datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    item = {"id": ident, "project": project, "project_path": str(Path(proj["path"]).resolve()), "request": text, "from": sender or None,
            "received_at": datetime.now().isoformat(timespec="seconds"), "status": "waiting", "via": "openclaw-vm"}
    if profile is not None:
        item["profile"] = profile
    INTAKE.mkdir(parents=True, exist_ok=True)
    tmp = INTAKE / f"{ident}.tmp"
    tmp.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, INTAKE / f"{ident}.json")
    out({"ok": True, "id": ident, "project": proj.get("name", project),
         "message": f"접수했습니다({ident}). 맥 Director 작업실 탭 「디스코드 접수함」(위쪽 「디스코드 접수 N」 버튼)에서 [시작]을 누르면 미션이 시작됩니다."})


def status(ident):
    if not ID_RE.fullmatch(ident or ""):
        out({"ok": False, "error": "접수 번호 형식이 아닙니다(REQ-…)"}, 2)
    try:
        it = json.loads((INTAKE / f"{ident}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        out({"ok": False, "error": "없는 접수 번호입니다"}, 2)
    out({"ok": True, "id": ident, "project": it.get("project"), "status": it.get("status"), "say": SAY.get(it.get("status"), it.get("status")),
         "received_at": it.get("received_at"), "started_at": it.get("started_at"), "last_result": it.get("last_result"),
         "mission": mission_info(it.get("mission_id"))})


def _proj_root(project):
    proj = projects().get(project)
    if not proj:
        out({"ok": False, "error": "허용되지 않은 프로젝트입니다", "allowed": sorted(projects())}, 2)
    root = Path(proj["path"]).resolve()
    if not (root / ".git").exists():
        out({"ok": False, "error": "git 저장소가 아니라 읽을 수 없습니다"}, 2)
    return root


def _tracked(root):
    r = subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=off", "ls-files", "-z"], capture_output=True, timeout=20)
    if r.returncode != 0:
        out({"ok": False, "error": "git 파일 목록을 읽지 못했습니다"}, 4)
    return [f for f in r.stdout.decode("utf-8", "replace").split("\0") if f and not DENY_NAME.search(f)]


def _clean_prefix(prefix):
    prefix = (prefix or "").strip().strip("/")
    if prefix.startswith("-") or ".." in prefix.split("/"):
        out({"ok": False, "error": "폴더 이름이 올바르지 않습니다"}, 2)
    return prefix


def _mask(text):
    return SECRET.sub("[가림]", text)


def files_cmd(project, prefix=""):
    root, prefix = _proj_root(project), _clean_prefix(prefix)
    fs = [f for f in _tracked(root) if not prefix or f == prefix or f.startswith(prefix + "/")]
    out({"ok": True, "project": project, "prefix": prefix or None, "total": len(fs), "files": fs[:500], "truncated": len(fs) > 500})


def read_cmd(project, rel, start="1", count=str(MAX_READ_LINES)):
    root = _proj_root(project)
    rel = rel.strip().removeprefix("./")
    try:
        start_i, count_i = max(1, int(start)), max(1, min(MAX_READ_LINES, int(count)))
    except ValueError:
        out({"ok": False, "error": "시작줄·줄수는 숫자여야 합니다"}, 2)
    if rel not in set(_tracked(root)):
        out({"ok": False, "error": "읽을 수 없는 파일입니다(git에 없거나 막힌 이름). files 명령으로 경로를 확인하세요"}, 2)
    path = (root / rel)
    real = path.resolve()
    if path.is_symlink() or root not in real.parents or not real.is_file():
        out({"ok": False, "error": "읽을 수 없는 파일입니다"}, 2)
    if real.stat().st_size > MAX_FILE_BYTES:
        out({"ok": False, "error": "파일이 너무 큽니다(2MB 초과)"}, 2)
    data = real.read_bytes()
    if b"\0" in data[:8192]:
        out({"ok": False, "error": "글자 파일이 아닙니다"}, 2)
    lines = data.decode("utf-8", "replace").splitlines()
    chunk = lines[start_i - 1:start_i - 1 + count_i]
    body = "\n".join(f"{start_i + i}\t{_mask(l)[:2000]}" for i, l in enumerate(chunk))
    out({"ok": True, "project": project, "file": rel, "total_lines": len(lines), "start": start_i, "end": start_i + len(chunk) - 1,
         "more": start_i - 1 + len(chunk) < len(lines), "content": body})


def search_cmd(project, word, prefix=""):
    root, prefix = _proj_root(project), _clean_prefix(prefix)
    if not 2 <= len(word) <= 200:
        out({"ok": False, "error": "낱말은 2~200자여야 합니다"}, 2)
    allowed = set(_tracked(root))
    cmd = ["git", "-C", str(root), "-c", "core.quotepath=off", "grep", "-n", "-I", "-F", "--no-color", "-e", word, "--"] + ([prefix] if prefix else [])
    r = subprocess.run(cmd, capture_output=True, timeout=20)
    hits = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        f = line.split(":", 1)[0]
        if f in allowed:
            hits.append(_mask(line)[:300])
        if len(hits) >= MAX_SEARCH:
            break
    out({"ok": True, "project": project, "word": word, "hits": hits, "truncated": len(hits) >= MAX_SEARCH})


def main():
    raw = os.environ.get("SSH_ORIGINAL_COMMAND") or " ".join(shlex.quote(a) for a in sys.argv[1:])
    try:
        args = shlex.split(raw)
    except ValueError:
        out({"ok": False, "error": "따옴표가 맞지 않습니다"}, 2)
    cmd, rest = (args[0], args[1:]) if args else ("", [])
    if cmd == "projects" and not rest:
        out({"ok": True, "projects": {k: v.get("name", k) for k, v in projects().items()}})
    if cmd == "submit" and len(rest) == 1:
        submit(rest[0])
    if cmd == "status" and len(rest) == 1:
        status(rest[0])
    if cmd == "list" and not rest:
        out({"ok": True, "items": [{"id": i.get("id"), "project": i.get("project"), "status": i.get("status"), "request": str(i.get("request", ""))[:80],
                                     "mission_id": i.get("mission_id")} for i in items()[:10]]})
    if cmd == "files" and 1 <= len(rest) <= 2:
        files_cmd(*rest)
    if cmd == "read" and 2 <= len(rest) <= 4:
        read_cmd(*rest)
    if cmd == "search" and 2 <= len(rest) <= 3:
        search_cmd(*rest)
    out({"ok": False, "error": "할 수 있는 명령: projects | submit <프로젝트> | status <REQ-…> | list | files <프로젝트> [폴더] | read <프로젝트> <파일> [시작줄] [줄수] | search <프로젝트> <낱말> [폴더]"}, 2)


if __name__ == "__main__":
    main()
