"""Foreground entry point for a registered Apps project."""

import argparse
import json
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
    args = parser.parse_args()

    snapshot = external_apps_snapshot()
    reason = quota_hold(snapshot, time.time())
    if reason:
        parser.exit(1, "USAGE_LIMIT_GUARD: " + reason + "\n")
    if args.command == "limits":
        print(json.dumps(snapshot, ensure_ascii=False))
        return 0

    source = "apps:" + args.app
    entry = projects().get(args.app) or {}
    path = Path(entry.get("path", "")).resolve()
    if not project({"source": source}) or Path("/projects") not in path.parents:
        parser.error("등록된 Apps 프로젝트를 지정하세요.")

    from core.mission import MissionStore
    from dashboard_server import start_goal_mission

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
