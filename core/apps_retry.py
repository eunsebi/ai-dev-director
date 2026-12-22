"""Bounded continuation for explicitly opted-in Apps missions."""
from datetime import datetime, timedelta, timezone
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
        for attempt in range(2):
            path = Path(transfer["mailbox"]) / request_id(policy["approval"])
            result = json.loads((path / "result.json").read_text())
            approved = datetime.fromisoformat(result["approvedAt"]).timestamp()
            if (result["app"] == "apps-mac-setup" and result["request"] == policy["approval"]
                    and result["sourceSha256"] == policy["approvalSha"] and result["status"] == "passed"
                    and not (path / "superseded").exists() and 0 <= now - approved < 86400):
                break
            # The 24-hour Mac approval ended: ask for the same scope again (a new Discord/결재함 button)
            # and continue with the renewed approval once the owner approves it.
            waiting = renew(mission, transfer, now) if attempt == 0 else None
            if waiting:
                return waiting
            if attempt or mission["approved_retry"]["approval"] == result["request"]:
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


def renew(mission, transfer, now):
    """Publish (or pick up) a renewed Mac-use approval for the same mission scope.

    Returns a blocking reason while the owner has not approved it; None once the mission uses the renewal.
    """
    from core.apps_mac_setup import SetupPending, ensure
    policy = mission["approved_retry"]
    try:
        grant = ensure(transfer["mailbox"], transfer["app"], "ios", transfer["allow"],
                       datetime.fromtimestamp(now, timezone.utc), mission=mission["mission_id"],
                       max_age=timedelta(hours=24))
    except SetupPending as exc:
        mission["apps_mac_wait"] = True     # the NAS scheduler resumes the mission when this request is approved
        return "맥 승인 갱신 대기 · " + str(exc)
    if grant.get("policy") != policy["policy"] or grant["request"] == policy["approval"]:
        return None
    mission.setdefault("approval_history", []).append(dict(
        approval=policy["approval"], approvalSha=policy["approvalSha"],
        replaced_by=grant["request"], at=datetime.fromtimestamp(now, timezone.utc).isoformat()))
    policy.update(approval=grant["request"], approvalSha=grant["sourceSha256"])
    return None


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
