"""Company-side entry for Apps Mac work: publish a bundle, read its state, pass owner decisions.

Reads one JSON message on stdin and prints one JSON reply. Runs once per call, like company_mac_tick.py.
"""

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from core import apps_work as work
from core.apps_mac_exchange import MAX_SOURCE, atomic_write, read_json, request_id
from core.apps_mac_runner import TrialRunner


def client(state):
    origin = os.environ["COMPANY_MAC_APPROVAL_ORIGIN"]
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("trusted HTTPS approval origin required")
    token = Path(os.environ["COMPANY_MAC_REQUEST_TOKEN_FILE"]).read_text().strip()
    return TrialRunner(origin, token, state / "unused-claim.sqlite3")


def cancel(mailbox, state, kind, bundle):
    """The owner ended this work. The Mac stops seeing the request."""
    manifest = read_json(state / f"{kind}-{bundle}.json")
    directory = mailbox / request_id(manifest["request"])
    if directory.is_dir() and not (directory / "superseded").exists():
        atomic_write(directory / "superseded", b"")


def handle(message, mailbox, state, connect=client):
    action, kind, bundle = message["action"], message["kind"], message["bundle"]
    if kind not in work.STAGES or not work.BUNDLE.fullmatch(bundle):
        raise ValueError("unknown Apps work")
    if action == "publish":
        files = {name: base64.b64decode(body, validate=True) for name, body in message["files"].items()}
        try:
            work.pack(files)
        except ValueError:
            return {"state": "rejected"}  # a credential-like text or an oversized bundle; retrying cannot help
        manifest = work.publish(mailbox, state, connect(state), kind, message["app"], message["name"], bundle, files)
        return {"state": "published", "request": manifest["request"], "expires": manifest["expiresAt"]}
    if action == "control":
        work.control(mailbox, state, bundle, message["orders"])
    elif action == "cancel":
        cancel(mailbox, state, kind, bundle)
    elif action != "status":
        raise ValueError("unknown Apps work action")
    return work.status(mailbox, state, kind, bundle)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mailbox", type=Path)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    raw = sys.stdin.buffer.read(2 * MAX_SOURCE + 1)
    try:
        if len(raw) > 2 * MAX_SOURCE:
            raise ValueError("oversized Apps work")
        reply = handle(json.loads(raw), args.mailbox, args.state)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        # The reason is one of the fixed messages of this module or an exception type, never remote text.
        print(f"Apps 맥 작업 확인 필요({type(error).__name__})", file=sys.stderr)
        return 1
    print(json.dumps(reply, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
