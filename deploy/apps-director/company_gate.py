"""Restricted company transport for Apps registration, intake and status."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from core.subscription_limits import read_apps_snapshot
from core.apps_flow import APPS_CAPS, quota_hold
from core.apps_mac_exchange import export_development_result

SSH_COMMAND = "apps-company-v1"
MAX_MESSAGE = 24 * 1024
ROOT = Path(__file__).resolve().parents[2]


def dispatch(message, state, snapshot):
    action, key = message.get("action"), message.get("key")
    if action == "limits" and key == "snapshot" and "body" not in message:
        return {**read_apps_snapshot(snapshot, 900), "apps_caps": APPS_CAPS}
    if action == "register":
        body = message.get("body")
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,29}", key)
                or not isinstance(body, dict) or body.keys() != {"dry_run"} or type(body["dry_run"]) is not bool):
            raise ValueError("invalid registration request")
        reply = subprocess.run(
            [sys.executable, str(ROOT / "deploy/apps-director/register_project.py"), str(state), key,
             "--dry-run" if body["dry_run"] else "--apply"],
            env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=40)
        return json.loads(reply.stdout)
    if action == "submit":
        body = message["body"]
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,29}", key)
                or not isinstance(body, dict) or body.get("from") != "paperCode Apps"):
            raise ValueError("invalid submit request")
        payload = json.dumps(body, ensure_ascii=False)
    elif action == "status":
        if not isinstance(key, str) or not re.fullmatch(r"REQ-\d{14}-[a-f0-9]{6}", key) or "body" in message:
            raise ValueError("invalid status request")
        payload = ""
        item = json.loads((state / "data/intake" / (key + ".json")).read_bytes())
        if item.get("from") != "paperCode Apps":
            raise ValueError("request outside Apps intake")
    else:
        raise ValueError("unknown action")
    env = dict(os.environ, DIRECTOR_HOME=str(state), DIRECTOR_INTAKE_DIR=str(state / "data/intake"),
               DIRECTOR_INTAKE_PROJECTS=str(state / "data/projects.json"))
    env.pop("SSH_ORIGINAL_COMMAND", None)
    env.pop("DIRECTOR_APPS_INTAKE_HOLD", None)
    if action == "submit" and "request_sha256" in body:
        current = read_apps_snapshot(snapshot, 900)
        if current.get("claude_probe") == "leave-or-pending":
            env["DIRECTOR_APPS_INTAKE_HOLD"] = "vacation"
        elif hold := quota_hold(current, time.time()):
            env["DIRECTOR_APPS_INTAKE_HOLD"] = "usage-limit:" + hold
    try:
        with (state / "data/company-intake.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reply = subprocess.run([sys.executable, str(ROOT / "tools/director-intake.py"), action, key],
                                   input=payload, capture_output=True, text=True, timeout=10, env=env)
    except BlockingIOError:
        return {"ok": False, "reason": "intake-busy", "error": "Director 접수 처리 중입니다"}
    result = json.loads(reply.stdout)
    if action == "submit" and result.get("ok"):
        result["message"] = "NAS Apps Director에서 사람 시작 대기"
    if action == "status" and result.get("status") == "waiting":
        if item.get("auto_start"):
            result["say"] = "NAS 자동 시작 실패(재시도 없음) · 사람 확인 필요"
        else:
            result["say"] = "NAS Apps Director에서 사람 시작 대기"
            try:
                entry = json.loads((state / "data/projects.json").read_bytes()).get(item["project"], {})
                if not entry.get("verification_command"):
                    result.update(start_reason="verification-unconfigured", say="NAS Apps Director 검증 명령 설정 대기")
            except (OSError, KeyError, ValueError, AttributeError, TypeError):
                result["start_reason"] = "project-registry-unavailable"
    if action == "status" and isinstance(item.get("mission_id"), str):
        try:
            result["development_result"] = export_development_result(
                state, item["mission_id"], app=item["project"], intake_id=key)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            result["development_result"] = None
            result["result_reason"] = "development-evidence-unavailable"
        from core.apps_ios_install import OWNER_GUIDE, status as ios_install_status

        try:
            mailbox = Path(os.environ.get("DIRECTOR_APPS_MAC_MAILBOX") or os.environ.get("COMPANY_MAC_MAILBOX") or state / "mac-mailbox")
            install = ios_install_status(state, mailbox, result["development_result"])
            if install is not None:
                result["ios_install_build"] = install
                if install["status"] == "needs_owner":
                    result["ios_install_build_owner_guide"] = OWNER_GUIDE
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            result["ios_install_build_reason"] = "install-build-evidence-unavailable"
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if os.environ.get("SSH_ORIGINAL_COMMAND") != SSH_COMMAND:
        parser.exit(2, "company intake command required\n")
    raw = sys.stdin.buffer.read(MAX_MESSAGE + 1)
    if len(raw) > MAX_MESSAGE:
        parser.exit(2, "company intake request too large\n")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        reply = dispatch(data, args.state, args.snapshot)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(2, "company intake request failed\n")
    print(json.dumps(reply, ensure_ascii=False))


if __name__ == "__main__":
    main()
