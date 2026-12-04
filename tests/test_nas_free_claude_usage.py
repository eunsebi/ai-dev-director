import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core import subscription_limits as limits

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "apps-director"


@pytest.fixture
def nas(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("nas_limits_free", DEPLOY / "nas_limits.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(limits, "CACHE", tmp_path / "limits.json")
    return module


def reply(five=(91, "2026-12-04T20:09:59.5+00:00"), week=(74, "2026-12-09T18:59:59+00:00")):
    rate = {key: {"utilization": used, "resets_at": reset} for key, (used, reset) in
            (("five_hour", five), ("seven_day", week))}
    return '{"type":"system"}\n' + json.dumps(
        {"type": "control_response", "response": {"request_id": "usage", "response": {"rate_limits": rate}}})


def test_parse_reads_both_windows_and_rejects_partial_replies():
    parsed = limits.parse_claude_usage(reply())
    assert [(w["label"], w["used_percent"]) for w in parsed["windows"]] == [("5시간", 91.0), ("주간", 74.0)]
    assert parsed["windows"][0]["resets_at"] == datetime(2026, 12, 4, 20, 9, 59, 500000, timezone.utc).timestamp()
    assert limits.parse_claude_usage(reply(week=(100, "2026-12-09T18:59:59+00:00")))["status"] == "rejected"
    assert limits.parse_claude_usage(reply(five=(0, None)))["windows"][0]["resets_at"] is None
    assert limits.parse_claude_usage(reply(five=(5, None))) is None
    assert limits.parse_claude_usage(reply(five=(None, None))) is None
    assert limits.parse_claude_usage('{"type":"control_response","response":{"subtype":"error","request_id":"usage"}}') is None


def test_failed_read_keeps_the_last_measurement(nas, monkeypatch):
    limits._write_cache({"claude": {"checked_at": 5, "status": "allowed", "windows": []}})
    monkeypatch.setattr(limits.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", ""))
    assert limits.refresh_claude_usage("claude") is False
    assert limits._read_cache()["claude"]["checked_at"] == 5


def test_refresh_reads_for_free_without_a_user_message(nas, monkeypatch, tmp_path):
    seen = []

    def run(command, **kwargs):
        seen.append(kwargs["input"])
        return subprocess.CompletedProcess(command, 0, reply(
            (10, "2099-01-01T00:00:00+00:00"), (20, "2099-01-01T00:00:00+00:00")), "")

    monkeypatch.setattr(limits.subprocess, "run", run)
    monkeypatch.setattr(nas, "codex_account", lambda exe: (_ for _ in ()).throw(OSError()))
    snapshot = nas.refresh(tmp_path / "snapshot.json")
    assert snapshot["providers"]["ANTHROPIC"]["windows"][1]["used_percent"] == 20.0
    assert snapshot["claude_probe"] == "passive"
    assert [json.loads(text)["type"] for text in seen] == ["control_request"]


def test_only_an_idle_free_reading_skips_the_probe_cooldown(nas):
    entry = {"checked_at": 1000, "source": "usage", "status": "allowed",
             "windows": [{"label": "5시간", "used_percent": 0.0, "resets_at": None}]}
    assert nas.claude_probe_due(entry, 1001)
    assert not nas.claude_probe_due(dict(entry, source=None), 1001)
    entry["windows"][0]["resets_at"] = 9000
    assert not nas.claude_probe_due(entry, 1001)


def agy_reply(tokens=0, left=0.25):
    return json.dumps({"usage": {"total_tokens": tokens}, "command": {"data": {"groups": [{
        "name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": left,
             "reset_time": "2099-01-01T00:00:00Z"}]}]}}})


@pytest.fixture
def agy(nas, monkeypatch, tmp_path):
    binary = tmp_path / "agy-home" / ".local" / "bin" / "agy"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    monkeypatch.setattr(nas, "AGY_HOME", tmp_path / "agy-home")
    return lambda stdout: monkeypatch.setattr(
        nas.subprocess, "run", lambda command, **k: subprocess.CompletedProcess(command, 0, stdout, ""))


def test_antigravity_is_shared_but_never_enters_the_gating_snapshot(nas, agy, monkeypatch, tmp_path):
    agy(agy_reply())
    monkeypatch.setattr(nas, "codex_account", lambda exe: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(limits, "refresh_claude_usage", lambda exe: False)
    snapshot = nas.refresh(tmp_path / "snapshot.json")
    assert set(snapshot["providers"]) == {"ANTHROPIC", "OPENAI"}
    shared = tmp_path / "share" / "usage.json"
    assert [(row["name"], row["windows"][0]["pct"]) for row in json.loads(shared.read_text())["limits"]] == [
        ("Antigravity", 75.0)]
    assert shared.stat().st_mode & 0o777 == 0o644 and shared.parent.stat().st_mode & 0o777 == 0o755


def test_shared_file_keeps_the_last_reading(nas, tmp_path):
    entry = {"status": "allowed", "checked_at": 2000,
             "windows": [{"label": "5시간", "used_percent": 40, "resets_at": None}]}
    nas.publish_usage(tmp_path, {"OPENAI": entry})
    nas.publish_usage(tmp_path, {"OPENAI": {"error": "미확인"}})
    nas.publish_usage(tmp_path, {"OPENAI": dict(entry, checked_at=1000, windows=[])})
    row = json.loads((tmp_path / "share" / "usage.json").read_text())["limits"][0]
    assert (row["checked_at"], row["windows"][0]["pct"], row["windows"][0]["resets"]) == (
        "1970-01-01T00:33:20Z", 40, None)


def test_antigravity_stops_itself_if_usage_ever_costs_tokens(nas, agy, tmp_path):
    agy("Authentication required")
    assert nas.antigravity_usage(tmp_path) is None and not (tmp_path / "agy-disabled").exists()
    agy(agy_reply(tokens=12))
    assert nas.antigravity_usage(tmp_path) is None and (tmp_path / "agy-disabled").exists()
    agy(agy_reply())
    assert nas.antigravity_usage(tmp_path) is None
