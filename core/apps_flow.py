"""Apps 개발 미션에서만 적용하는 한도와 맥 시험 승인."""
from importlib import import_module
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from core import limit_guard, role_settings
from core.apps_mac_runner import TrialRunner


APPS_CAPS = import_module("deploy.apps-director.apps_caps").CAPS
DEFAULT_VERIFICATION = ["python3", "/opt/director/deploy/apps-director/verify_app.py"]


def empty_baseline_result():
    # Registration creates no product tests. The changed-source gate still requires real tests.
    return {"passed": True, "summary": "Empty Apps registration baseline (zero tests)",
            "test_counts": {"passed": 0, "failed": 0, "total": 0},
            "test": {"executed": False, "passed": False, "output": ""}}


def project(mission):
    source = mission.get("source") or ""
    return source[5:] if re.fullmatch(r"apps:[a-z][a-z0-9-]{0,29}", source) else None


def verification_command(app, path):
    from core.discord_intake import projects
    from pathlib import Path
    entry = projects().get(app) or {}
    command = entry.get("verification_command")
    if (entry.get("path") and Path(entry["path"]).resolve() == Path(path).resolve()
            and isinstance(command, list) and command
            and all(isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in command)):
        return command
    return None


def mac_transfer(app):
    mailbox = os.environ.get("DIRECTOR_APPS_MAC_MAILBOX")
    if not mailbox:
        return None
    from core.discord_intake import projects
    return {"mailbox": mailbox, "app": app, "allow": (projects().get(app) or {}).get("mac_source")}


def fresh(item, now):
    checked = item.get("checked_at")
    return (isinstance(checked, (int, float)) and 0 <= now - checked <= 3600 and bool(item.get("windows"))
            and all(isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] > now for w in item["windows"]))


def hold(config):
    try:
        roles = role_settings.current(config)
        if roles != {"head": "claude", "builder": "openai", "reviewer": "claude"}:
            return "Apps 역할 설정 확인 필요 (기획 Claude, 구현 Codex, 독립 검토 Claude)"
        if config["builder"].get("mode") != "proposal":
            return "Apps 격리 구현안 모드 확인 필요"
        from core import subscription_limits
        snapshot = limit_guard.fresh_snapshot(config, limit_guard.settings(config), ["ANTHROPIC", "OPENAI"])
        now = time.time()
        if not os.environ.get(subscription_limits.APPS_LIMITS_ENV) and not fresh(snapshot["providers"].get("OPENAI") or {}, now):
            # Codex 기록은 Codex를 써야만 새로 생긴다. 낡았으면 한 번만 짧게 확인하고 다시 읽는다.
            subscription_limits.probe_codex()
            snapshot["providers"]["OPENAI"] = subscription_limits.codex_limits()
            now = time.time()
        return quota_hold(snapshot, now)
    except (KeyError, TypeError, OSError, ValueError, AttributeError):
        return "사용량 미확인"


def quota_hold(snapshot, now):
    from core.subscription_limits import valid_apps_window

    try:
        for name in ("ANTHROPIC", "OPENAI"):
            item = snapshot["providers"][name]
            if (item.get("error") or item.get("status") not in ("allowed", "allowed_warning")
                    or not 0 <= now - item["checked_at"] <= 3600):
                return name + " 사용량 미확인"
            windows = {w["label"]: w for w in item["windows"]}
            for label, cap in APPS_CAPS.items():
                w = windows[label]
                pct = w["used_percent"]
                if not valid_apps_window(name, w, now):
                    return name + " " + label + " 미확인"
                if pct >= cap or w.get("status") == "rejected":
                    return f"{name} {label} {pct}%"
    except (KeyError, TypeError, OSError, ValueError, AttributeError):
        return "사용량 미확인"
    return None


def idle():
    # 관리자가 정한 유휴 기준과 시스템 측정값 둘 다 확인된 경우에만 자동 실행 허용.
    threshold = os.environ.get("APPS_MAC_IDLE_SECONDS", "")
    if not threshold.isdigit() or int(threshold) <= 0:
        return False
    result = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "1"],
                            capture_output=True, timeout=5, text=True)
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', result.stdout)
    return bool(result.returncode == 0 and match and int(match[1]) >= int(threshold) * 10**9)


def mac_step(app, step, save, execute):
    try:
        runner = TrialRunner(os.environ["APPS_MAC_INGEST"], os.environ["APPS_MAC_TOKEN"], os.environ["APPS_MAC_LEDGER"])
        if "mac_request" not in step:
            step["mac_request"] = {"id": str(uuid4()), "expires": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()}
            save()
        request = step["mac_request"]
        args = (app, request["id"], datetime.fromisoformat(request["expires"]))
        runner.request(*args)
        def record(evidence):
            step["mac_authorization"] = evidence
            save()

        return runner.claim(*args, idle, execute, record=record)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        return "승인 서비스 확인 필요"
