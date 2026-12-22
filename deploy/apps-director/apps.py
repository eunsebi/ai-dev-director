"""Foreground entry point for a registered Apps project."""

import argparse
import fcntl
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from core.apps_flow import project, quota_hold
from core.apps_mac_exchange import export_development_result
from core.discord_intake import projects
from core.subscription_limits import APPS_LIMITS_ENV, external_apps_snapshot


def await_mission(result, store):
    if result["status"] != "started":
        return result
    mission_id = result["mission_id"]
    worker = next((thread for thread in threading.enumerate()
                   if thread.name == f"director-mission-{mission_id}"), None)
    if worker:
        worker.join()
    mission = store.load(mission_id)
    return dict(result, status=mission["status"], blocked_reason=mission.get("blocked_reason"))


# Exit status of auto-start when nothing was tried, so the host may try again.
HELD = 75
ROOT = Path(__file__).resolve().parents[2]


def with_development_result(result, app, intake_id=None):
    mission_id = result.get("mission_id")
    if mission_id:
        try:
            result["development_result"] = export_development_result(ROOT, mission_id, app=app, intake_id=intake_id)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            result.update(development_result=None, result_reason="development-evidence-unavailable")
        mailbox = os.environ.get("DIRECTOR_APPS_MAC_MAILBOX")
        if mailbox:
            from core.apps_ios_install import status as ios_install_status

            try:
                install = ios_install_status(ROOT, Path(mailbox), result["development_result"])
                if install is not None:
                    result["ios_install_build"] = install
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                result["ios_install_build_reason"] = "install-build-evidence-unavailable"
    return result


def start_intake(ident, store, start_goal_mission):
    from core import discord_intake
    item = discord_intake.load(ident)
    app = project({"source": "apps:" + item["project"]})
    entry = projects().get(app) or {}
    path = Path(entry.get("path", "")).resolve()
    if item.get("from") != "paperCode Apps" or not app or Path("/projects") not in path.parents:
        raise ValueError("등록된 Apps 접수만 시작할 수 있습니다.")
    previous = next((mission for mission in store.all() if mission.get("request_id") == ident), None)
    if previous and item["status"] == "waiting":
        item.update(status="started", mission_id=previous["mission_id"], started_at=previous["created_at"])
        discord_intake._save(item)
    if previous:
        return with_development_result({"status": previous["status"], "mission_id": previous["mission_id"]}, app, ident)
    return with_development_result(await_mission(discord_intake.start(ident, start_goal_mission), store), app, ident)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("limits")
    quota = commands.add_parser("refresh-limits")
    quota.add_argument("--probe-claude", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("app")
    run.add_argument("goal")
    resume = commands.add_parser("resume")
    resume.add_argument("mission_id")
    resume.add_argument("--automatic", action="store_true")
    intake = commands.add_parser("start-intake")
    intake.add_argument("request_id")
    commands.add_parser("auto-start", help="evidence on standard input from auto_start_tick.py")
    args = parser.parse_args()

    if args.command == "refresh-limits":
        from nas_limits import refresh
        try:
            work = None
            if args.probe_claude and not sys.stdin.isatty():
                raw = sys.stdin.buffer.read(4097)
                if 0 < len(raw) <= 4096:
                    try:
                        work = json.loads(raw)
                    except ValueError:
                        pass
            snapshot = refresh(Path(os.environ[APPS_LIMITS_ENV]), args.probe_claude, work)
        except (OSError, KeyError):
            parser.exit(1, "NAS 한도 스냅샷 기록 실패\n")
    else:
        snapshot = external_apps_snapshot()
    if args.command == "refresh-limits":
        print(json.dumps(snapshot, ensure_ascii=False))
        return 0
    if args.command == "auto-start":
        from auto_start import quota_reason
        reason = quota_reason(snapshot, time.time())
    else:
        reason = quota_hold(snapshot, time.time())
    if reason:
        parser.exit(HELD if args.command == "auto-start" or getattr(args, "automatic", False) else 1, "USAGE_LIMIT_GUARD: " + reason + "\n")
    if args.command == "limits":
        print(json.dumps(snapshot, ensure_ascii=False))
        return 0

    from core.mission import MissionStore
    from dashboard_server import _mission_runner, active_session_id, start_goal_mission
    from core.discord_intake import intake_dir

    intake_dir().mkdir(parents=True, exist_ok=True)
    with (intake_dir().parent / "operator.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(HELD if args.command == "auto-start" or getattr(args, "automatic", False) else 1, "NAS Apps Director 실행 중\n")
        if args.command == "start-intake":
            try:
                result = start_intake(args.request_id, MissionStore(), start_goal_mission)
            except (OSError, ValueError, KeyError):
                parser.exit(1, "NAS Apps 접수 시작 실패\n")
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] == "DONE" else 1
        if args.command == "auto-start":
            return run_auto_start(parser, MissionStore(), start_goal_mission)
        return run_or_resume(args, parser, MissionStore(), start_goal_mission, _mission_runner, active_session_id)


def run_auto_start(parser, store, start_goal_mission):
    import auto_start
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError
        outcome = auto_start.run(json.loads(raw), store,
                                 lambda ident: start_intake(ident, store, start_goal_mission))
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(1, "NAS Apps 자동 시작 실패\n")
    print(json.dumps(outcome, ensure_ascii=False))
    if outcome["auto_start"] not in ("attempted", "no-eligible-request", "invalid-evidence"):
        return HELD
    result = outcome.get("result")
    return 0 if not result or result["status"] == "DONE" else 1


def limit_resume_allowed(mission, now):
    """An automatic resume of an approved retry waits for its reset and stays inside the approval.

    Weekly holds and an approval that ended first never resume automatically (the owner can still resume).
    """
    wait = mission.get("limit_wait") or {}
    if not wait.get("reason_code"):
        return True
    try:
        return wait.get("auto_resume") is True and wait["resume_after"] <= now < wait["approval_expires_at"]
    except (KeyError, TypeError):
        return False


def run_or_resume(args, parser, store, start_goal_mission, mission_runner, active_session_id):
    if args.command == "resume" and not re.fullmatch(r"MSN-\d{12}-[0-9A-F]{8}", args.mission_id):
        parser.error("잘못된 미션 식별자입니다.")
    existing = store.load(args.mission_id) if args.command == "resume" else None
    if args.command == "resume" and not existing:
        parser.error("등록된 Apps 미션을 지정하세요.")
    if existing and getattr(args, "automatic", False) and not limit_resume_allowed(existing, time.time()):
        return HELD
    source = existing["source"] if existing else "apps:" + args.app
    app = project({"source": source})
    entry = projects().get(app) or {}
    path = Path(entry.get("path", "")).resolve()
    if not app or Path("/projects") not in path.parents or (existing and existing["project_path"] != str(path)):
        parser.error("등록된 Apps 프로젝트를 지정하세요.")
    if existing:
        result = {"status": existing["status"], "mission_id": existing["mission_id"]}
        if existing["status"] == "RUNNING" or (
            existing["status"] == "BLOCKED" and (existing.get("apps_mac_wait") or existing.get("limit_wait"))
        ):
            runner = mission_runner(active_session_id())
            runner.reopen(existing["mission_id"])
            mission = runner.run(existing["mission_id"])
            result.update(status=mission["status"], blocked_reason=mission.get("blocked_reason"))
    else:
        result = await_mission(start_goal_mission(str(path), args.goal, profile="quick", source=source), store)
    print(json.dumps(with_development_result(result, app), ensure_ascii=False))
    return 0 if result["status"] == "DONE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
