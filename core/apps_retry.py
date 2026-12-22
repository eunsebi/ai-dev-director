"""Bounded continuation for explicitly opted-in Apps missions."""
from datetime import datetime, timezone
from pathlib import Path
import json

MAX_STEPS = 22
FAILURES = 3


def hold(mission, transfer, snapshot, now):
    from core.apps_flow import quota_hold
    from core.apps_mac_setup import scope_policy
    from core.apps_mac_exchange import request_id
    from core.apps_release import commercial
    try:
        policy = mission["approved_retry"]
        app = transfer["app"]
        if (mission["source"] != "apps:" + app or mission["auto_apply"] != "off"
                or mission.get("stop_requested") or not commercial(mission["goal"])
                or policy["mission"] != mission["mission_id"] or mission["max_steps"] > MAX_STEPS
                or policy["policy"] != scope_policy(app, "ios", transfer["allow"], mission["mission_id"])):
            return "미션 승인 범위 확인 필요"
        path = Path(transfer["mailbox"]) / request_id(policy["approval"])
        result = json.loads((path / "result.json").read_text())
        approved = datetime.fromisoformat(result["approvedAt"]).timestamp()
        if (result["app"] != "apps-mac-setup" or result["request"] != policy["approval"]
                or result["sourceSha256"] != policy["approvalSha"] or result["status"] != "passed"
                or (path / "superseded").exists() or not 0 <= now - approved < 86400):
            return "맥 승인 갱신 필요"
        # A usage hold is written to the mission as a structured `limit_wait` (reason, AI, reset, resume time),
        # so the NAS scheduler resumes it after the reset and the company board can show it.
        from importlib import import_module
        waits = import_module("deploy.apps-director.retry_wait")
        expires = approved + 86400
        try:
            wait = waits.waiting(snapshot, now, expires)
        except (TypeError, KeyError, ValueError, AttributeError) as exc:
            wait = waits.recheck(now, expires, exc)
        if wait:
            return waits.record(mission, wait)
        reason = quota_hold(snapshot, now)
        for provider in ("ANTHROPIC", "OPENAI"):
            item = snapshot["providers"][provider]
            values = {w["label"]: w["used_percent"] for w in item["windows"]}
            if now - item["checked_at"] > 900 or not (0 <= values["5시간"] < 85 and 0 <= values["주간"] < 90):
                reason = reason or provider + " 사용량 상한 또는 갱신 필요"
        if reason:
            return waits.record(mission, waits.recheck(now, expires, reason))
    except (TypeError, KeyError, ValueError, OSError, AttributeError):
        return "재개 근거 확인 필요"


def exhausted(mission):
    # The explicit recovery starts after the archived failed attempts.
    recent = mission["steps"][mission["approved_retry"]["start"]:]
    cap = min(FAILURES, mission["max_consecutive_failures"])
    return len(recent) >= cap and all((s.get("result") or {}).get("final_state") != "PASS"
                                       for s in recent[-cap:])


def extend(mission):
    old = mission["max_steps"]
    if old >= MAX_STEPS or exhausted(mission):
        return False
    mission["max_steps"] = min(MAX_STEPS, old + 2)
    mission.setdefault("budget_history", []).append(dict(
        previous=old, limit=mission["max_steps"], at=datetime.now(timezone.utc).isoformat(),
        reason="승인 범위 내 시험 보완 및 독립 검토, 최대 22단계·연속 실패 3회"))
    return True
