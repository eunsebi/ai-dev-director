"""Restricted company transport: submit, status and a passive usage snapshot."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from core.subscription_limits import read_apps_snapshot

SSH_COMMAND = "apps-company-v1"
MAX_MESSAGE = 24 * 1024
ROOT = Path(__file__).resolve().parents[2]


def dispatch(message, state, snapshot):
    action, key = message.get("action"), message.get("key")
    if action == "limits" and key == "snapshot" and "body" not in message:
        return read_apps_snapshot(snapshot, 900)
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
    with (state / "data/company-intake.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reply = subprocess.run([sys.executable, str(ROOT / "tools/director-intake.py"), action, key],
                               input=payload, capture_output=True, text=True, timeout=10, env=env)
    result = json.loads(reply.stdout)
    if action == "submit" and result.get("ok"):
        result["message"] = "NAS Apps Director에서 사람 시작 대기"
    if action == "status" and result.get("status") == "waiting":
        result["say"] = ("NAS 자동 시작 실패(재시도 없음) · 사람 확인 필요" if item.get("auto_start")
                         else "NAS Apps Director에서 사람 시작 대기")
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
