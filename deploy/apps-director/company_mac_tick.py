"""Register a typed company job or collect its approved result."""

import argparse
import fcntl
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from core.apps_mac_exchange import atomic_write, read_json, read_regular, validate_result
from core.apps_mac_runner import TrialRunner
from core.company_mac_jobs import ARTIFACT_MAX, CAPTURE, JOBS, RENDER, artifact, publish, summary


def tick(args):
    summary(args.kind, args.mission)
    state = args.state / f"{args.mission}-{args.kind}.json"
    existing = read_json(state) if state.exists() else None
    registered = existing and (args.mailbox / existing["request"] / "request.json").exists()
    if args.request and not registered:
        if args.kind == RENDER:
            if existing is None:
                with Path("/proc/meminfo").open() as memory:
                    available = next(int(line.split()[1]) for line in memory if line.startswith("MemAvailable:"))
                if available >= 3 * 1024 * 1024:
                    return "nas-available"
            payload = read_regular(args.mission_dir, ["편집", "맥-렌더-입력.mp4"], ARTIFACT_MAX)
        else:
            payload = b""
        token_file = Path(os.environ["COMPANY_MAC_REQUEST_TOKEN_FILE"])
        origin = os.environ["COMPANY_MAC_APPROVAL_ORIGIN"]
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("trusted HTTPS approval origin required")
        client = TrialRunner(origin, token_file.read_text().strip(), args.state / "unused-claim.sqlite3")
        publish(args.mailbox, state, client, args.kind, args.mission, payload)
    if not state.exists():
        return "not-requested"
    manifest = read_json(state)
    result_file = args.mailbox / manifest["request"] / "result.json"
    if not result_file.exists():
        if datetime.now(timezone.utc) >= datetime.fromisoformat(manifest["expiresAt"]):
            return "expired"
        return "waiting" if (result_file.parent / "request.json").exists() else "registration-pending"
    result = validate_result(read_json(result_file), manifest)
    if result["status"] == "passed":
        destination = args.mission_dir / "편집" / ("맥-촬영.mov" if args.kind == CAPTURE else "맥-렌더.mp4")
        if not destination.parent.is_dir() or destination.parent.is_symlink():
            raise ValueError("trusted mission edit directory required")
        data = artifact(result)
        with state.with_suffix(".collect.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if destination.exists():
                if read_regular(args.mission_dir, ["편집", destination.name], ARTIFACT_MAX) != data:
                    raise ValueError("conflicting mission video already exists")
            else:
                atomic_write(destination, data)
    return result["status"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=JOBS)
    parser.add_argument("mission")
    parser.add_argument("mission_dir", type=Path)
    parser.add_argument("mailbox", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--request", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    print(tick(args))


if __name__ == "__main__":
    main()
