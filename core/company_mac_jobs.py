"""Typed company work using the existing source-bound Mac approval mailbox."""

import base64
import fcntl
import io
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from core.apps_mac_exchange import atomic_write, digest, read_json, write_json

RENDER = "company-video-render"
CAPTURE = "company-macos-capture"
ARTIFACT_MAX = 12 * 1024 * 1024
JOBS = {
    RENDER: ("NAS 메모리 부족으로 영상 렌더링을 보류했어요. 맥에서 FFmpeg로 승인된 영상 재료를 변환해요. 예상 10분 이내.", 600),
    CAPTURE: ("실제 macOS 화면이 필요한 영상이에요. 맥 화면 기록으로 미리 지정한 데모 창만 촬영해요. 예상 2분 이내.", 120),
}
WAIT = "거절하거나 대기하면 실행하지 않아요. 맥이 꺼져 있으면 켜질 때까지 기다리고, 24시간이 지나면 다시 결재가 필요해요."
MISSION = re.compile(r"C-[0-9]{3}")


def summary(kind, mission):
    if not MISSION.fullmatch(mission):
        raise ValueError("invalid company mission")
    return f"{mission} · {JOBS[kind][0]} {WAIT}"


def publish(mailbox, state, client, kind, mission, payload):
    """Register on NAS even while the Mac is off. Retry the same approval on network failure."""
    description = summary(kind, mission)
    if len(payload) > ARTIFACT_MAX or (kind == CAPTURE and payload):
        raise ValueError("invalid company Mac input")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr(zipfile.ZipInfo("input.mp4" if kind == RENDER else "capture.txt"), payload)
    data = archive.getvalue()
    sha = digest(data)
    with state.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if state.exists():
            manifest = read_json(state)
            if any(manifest[key] != value for key, value in (
                ("app", kind), ("sourceSha256", sha), ("changeSummary", description),
            )):
                raise ValueError("existing Mac request differs; review required")
        else:
            manifest = {"app": kind, "request": str(uuid4()), "stage": "company",
                        "sourceSha256": sha, "changeSummary": description,
                        "expiresAt": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()}
            write_json(state, manifest)
        directory = mailbox / manifest["request"]
        directory.mkdir(mode=0o700, exist_ok=True)
        if (directory / "request.json").exists():
            return manifest
        if datetime.now(timezone.utc) >= datetime.fromisoformat(manifest["expiresAt"]):
            return manifest
        atomic_write(directory / "source.zip", data)
        client.request(kind, manifest["request"], datetime.fromisoformat(manifest["expiresAt"]),
                       source={"sourceSha256": sha, "changeSummary": description}, company=True)
        write_json(directory / "request.json", manifest)
        return manifest


def artifact(result):
    encoded = result.get("artifact")
    if not isinstance(encoded, str) or len(encoded) > (ARTIFACT_MAX + 2) // 3 * 4:
        raise ValueError("invalid company video result size")
    data = base64.b64decode(encoded, validate=True)
    if not 12 <= len(data) <= ARTIFACT_MAX or data[4:8] != b"ftyp":
        raise ValueError("invalid company video result format")
    return data
