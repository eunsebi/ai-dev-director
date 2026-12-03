"""Foreground entry point for a registered Apps project."""

import argparse
import json
import re
import threading
import time
from pathlib import Path

from core.apps_flow import project, quota_hold
from core.discord_intake import projects
from core.subscription_limits import external_apps_snapshot


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("limits")
    run = commands.add_parser("run")
    run.add_argument("app")
    run.add_argument("goal")
    resume = commands.add_parser("resume")
    resume.add_argument("mission_id")
    args = parser.parse_args()

    snapshot = external_apps_snapshot()
    reason = quota_hold(snapshot, time.time())
    if reason:
        parser.exit(1, "USAGE_LIMIT_GUARD: " + reason + "\n")
    if args.command == "limits":
        print(json.dumps(snapshot, ensure_ascii=False))
        return 0

    from core.mission import MissionStore
    from dashboard_server import _mission_runner, active_session_id, start_goal_mission

    if args.command == "resume" and not re.fullmatch(r"MSN-\d{12}-[0-9A-F]{8}", args.mission_id):
        parser.error("잘못된 미션 식별자입니다.")
    existing = MissionStore().load(args.mission_id) if args.command == "resume" else None
    if args.command == "resume" and not existing:
        parser.error("등록된 Apps 미션을 지정하세요.")
    source = existing["source"] if existing else "apps:" + args.app
    app = project({"source": source})
    entry = projects().get(app) or {}
    path = Path(entry.get("path", "")).resolve()
    if not app or Path("/projects") not in path.parents or (existing and existing["project_path"] != str(path)):
        parser.error("등록된 Apps 프로젝트를 지정하세요.")
    if existing:
        result = {"status": existing["status"], "mission_id": existing["mission_id"]}
        if existing["status"] == "BLOCKED" and existing.get("apps_mac_wait"):
            runner = _mission_runner(active_session_id())
            runner.reopen(existing["mission_id"])
            mission = runner.run(existing["mission_id"])
            result.update(status=mission["status"], blocked_reason=mission.get("blocked_reason"))
    else:
        result = start_goal_mission(str(path), args.goal, profile="quick", source=source)
    if result["status"] == "started":
        mission_id = result["mission_id"]
        worker = next((thread for thread in threading.enumerate()
                       if thread.name == f"director-mission-{mission_id}"), None)
        if worker:
            worker.join()
        mission = MissionStore().load(mission_id)
        result.update(status=mission["status"], blocked_reason=mission.get("blocked_reason"))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "DONE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
