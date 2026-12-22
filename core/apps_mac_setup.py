"""One Mac-use approval per new app that adds it to the Mac receiver config.

The NAS publishes a source-bound request in the existing mailbox. The Mac receiver registers it
with the same Discord approval service, and only after approval writes the app's entry
(`source` from the request, `command` from the Mac's own per-platform template) into its config.
"""

import fcntl
import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from core.apps_mac_exchange import (
    APP, MOBILE_PLATFORMS, atomic_write, digest, read_json, request_id, validate_result, write_json,
)

SETUP = "apps-mac-setup"
STAGE = "setup"
PAYLOAD = "setup.json"
MAC_APPS = {"ios": "Xcode", "android": "Android Studio(Gradle)"}
WAIT = "거절하거나 대기하면 설정하지 않아요. 맥이 꺼져 있으면 켜질 때까지 기다리고, 24시간이 지나면 다시 결재가 필요해요."
TEMPLATE_KEYS = ("command", "trusted_script", "timeout", "trusted_pass_line")


def summary(app, platform):
    if not APP.fullmatch(app) or app == SETUP or platform not in MAC_APPS:
        raise ValueError("invalid Mac setup scope")
    label = "iOS" if platform == "ios" else "Android"
    return (f"{app} · 새 앱 {app}의 맥 시험 설정을 추가해요. 이유: 회사가 만든 앱의 {label} 빌드·시험은 "
            f"NAS에서 할 수 없어 맥에서 해야 해요. 사용하는 맥 앱: {MAC_APPS[platform]}. 승인하면 맥 수신기 설정에 "
            f"이 앱의 허용 파일과 시험 명령을 넣고, 이후 시험은 시험마다 따로 승인을 받아요. {WAIT}")


MISSION = re.compile(r"MSN-\d{12}-[A-F0-9]{8}")
HOURS = 24


def scope_policy(app, platform, source, mission):
    if not MISSION.fullmatch(mission):
        raise ValueError("invalid Mac mission")
    return digest(json.dumps([app, platform, check_source(source), "app-v2" if platform == "ios" else mission],
                             ensure_ascii=False, separators=(",", ":")).encode())


def scoped_summary(app, platform, source, mission):
    policy = scope_policy(app, platform, source, mission)
    return approval_text(app, platform, mission, policy)


def approval_text(app, platform, mission, policy):
    if platform != "ios":
        return (f"{app} · 이 앱의 맥 작업 전체 승인. {mission}의 설정·격리 빌드·시험과 허용 소스에만 적용. "
                f"원본 적용·배포·제출·업로드 금지. 요청 후 최대 {HOURS}시간, 미션 종료나 취소 시 만료. "
                f"플랫폼 {platform} · 범위 {policy}")
    return (f"{app} · 이 앱 전체 승인. 허용 소스 읽기·맥 설정·격리 빌드·시험·개인 서명 설치본 생성. "
            f"원본 적용·배포·제출·업로드 금지. 같은 앱의 후속 작업 포함. 범위 변경 시 재승인. "
            f"플랫폼 {platform} · 범위 {policy}")



def check_source(source):
    if (not isinstance(source, list) or not 0 < len(source) <= 50 or any(
            not isinstance(item, str) or not 0 < len(item) <= 100 or item in ("*", "**")
            or item.startswith("/") or ".." in item.split("/") or any(ord(ch) < 32 for ch in item)
            for item in source)):
        raise ValueError("explicit Mac source allowlist required")
    return list(source)


def payload(app, platform, source):
    body = json.dumps({"app": app, "mac_platform": platform, "source": check_source(source)},
                      ensure_ascii=False, sort_keys=True).encode()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr(zipfile.ZipInfo(PAYLOAD), body)
    return archive.getvalue()


class SetupPending(Exception):
    pass


def ensure(mailbox, app, platform, source, now=None, *, mission=None, max_age=None):
    """Return once the Mac applied this app's setup; otherwise publish or wait with a visible reason."""
    now = now or datetime.now(timezone.utc)
    mailbox = Path(mailbox)
    data = payload(app, platform, source)
    sha = digest(data)
    text = scoped_summary(app, platform, source, mission) if mission else summary(app, platform)
    folder = mailbox / ".apps-mac-setup"
    folder.mkdir(mode=0o700, exist_ok=True)
    state = folder / (f"{app}-scope.json" if mission and platform == "ios" else f"{app}-{mission}.json" if mission else f"{app}.json")
    with (folder / f"{app}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifest = read_json(state) if state.exists() else None
        result = None
        if manifest and (manifest.get("sourceSha256"), manifest.get("changeSummary")) == (sha, text):
            path = mailbox / request_id(manifest["request"]) / "result.json"
            if path.exists():
                result = validate_result(read_json(path), manifest)
                if result["status"] == "passed":
                    # max_age: an approved Apps retry (core/apps_retry.py) lasts 24 hours; after that the same scope
                    # is published again so the owner gets a new Discord/결재함 button. Plain Mac tests keep the grant.
                    if max_age is None or now - datetime.fromisoformat(result["approvedAt"]) < max_age:
                        return manifest
                if result["status"] in ("hold", "failed", "timeout"):
                    reason = "거절" if result["status"] == "hold" else "반영 실패"
                    raise SetupPending(f"맥 사용 결재 {reason} ({app} 맥 시험 설정, {manifest['request']}) · 운영자 확인 필요")
            elif now < datetime.fromisoformat(manifest["expiresAt"]):
                raise SetupPending(f"맥 사용 결재 대기 ({app} 맥 시험 설정, {manifest['request']}) · Discord 승인 필요")
        if manifest:
            directory = mailbox / request_id(manifest["request"])
            if directory.is_dir():
                atomic_write(directory / "superseded", b"")
        manifest = {"app": SETUP, "request": str(uuid4()), "stage": STAGE, "sourceSha256": sha,
                    "changeSummary": text, "expiresAt": (now + timedelta(hours=24)).isoformat()}
        if mission:
            manifest.update(mission=mission, target=app, platform=platform,
                            policy=scope_policy(app, platform, source, mission))
        directory = mailbox / manifest["request"]
        directory.mkdir(mode=0o700)
        atomic_write(directory / "source.zip", data)
        write_json(state, manifest)
        write_json(directory / "request.json", manifest)
        raise SetupPending(f"맥 사용 결재 대기 ({app} 맥 시험 설정, {manifest['request']}) · Discord 승인 필요")


def target(manifest, templates):
    """Validate a setup request on the Mac before asking for approval. Returns (app, platform)."""
    text = manifest.get("changeSummary")
    app = text.split(" · ", 1)[0] if isinstance(text, str) else ""
    if manifest.get("mission"):
        platform = manifest.get("platform")
        mission, policy = manifest["mission"], manifest.get("policy")
        if (platform in templates and manifest.get("target") == app and APP.fullmatch(app)
                and MISSION.fullmatch(mission) and isinstance(policy, str) and re.fullmatch(r"[a-f0-9]{64}", policy)
                and text == approval_text(app, platform, mission, policy)):
            return app, platform
        raise ValueError("wrong Mac mission approval description")
    for platform in MAC_APPS:
        if platform in templates and APP.fullmatch(app) and app != SETUP and text == summary(app, platform):
            return app, platform
    raise ValueError("wrong Mac setup approval description")


def apply(config_path, folder, app, platform, templates):
    """Write the approved app entry. An entry the operator wrote by hand is never replaced."""
    body = read_json(Path(folder) / PAYLOAD)
    if (not isinstance(body, dict) or set(body) != {"app", "mac_platform", "source"}
            or body["app"] != app or body["mac_platform"] != platform):
        raise ValueError("setup payload does not match its approval")
    template = templates[platform]
    command = template.get("command")
    if (not isinstance(command, list) or not command or not all(isinstance(x, str) for x in command)
            or not Path(command[0]).is_absolute()):
        raise ValueError("locally approved absolute command required")
    entry = {"source": check_source(body["source"]),
             **{key: template[key] for key in TEMPLATE_KEYS if key in template}, "setup": SETUP}
    config_path = Path(config_path)
    with config_path.with_name(config_path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = read_json(config_path)
        existing = config["apps"].get(app)
        if existing == entry:
            return entry
        if existing is not None and existing.get("setup") != SETUP:
            raise ValueError("operator-managed Mac app entry")
        config["apps"][app] = entry
        write_json(config_path, config)
    return entry
