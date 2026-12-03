import importlib.util
import json
import time
from pathlib import Path

import pytest

from core.apps_flow import quota_hold


def load(name):
    path = Path(__file__).resolve().parents[1] / f"deploy/apps-director/{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load("company_gate")
limits = load("nas_limits")


def test_nas_intake_has_no_start_and_reuses_request(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "projects.json").write_text(json.dumps({"sample": {"path": "/projects/sample"}}))
    body = {"from": "paperCode Apps", "request": "Review the fixture", "profile": "quick"}
    request = {"action": "submit", "key": "sample", "body": body}
    first = gate.dispatch(request, tmp_path, tmp_path / "snapshot.json")
    second = gate.dispatch(request, tmp_path, tmp_path / "snapshot.json")
    assert second["duplicate"] and second["id"] == first["id"]
    key = first["id"]
    reply = gate.dispatch({"action": "status", "key": key}, tmp_path, tmp_path / "snapshot.json")
    assert reply["status"] == "waiting" and not reply["mission"]
    with pytest.raises(ValueError):
        gate.dispatch({"action": "start", "key": key}, tmp_path, tmp_path / "snapshot.json")


def test_native_limits_do_not_probe_models_by_default(tmp_path, monkeypatch):
    now = time.time()
    raw = {"rateLimitsByLimitId": {"codex": {"primary": {
        "usedPercent": 20, "windowDurationMins": 300, "resetsAt": now + 1800,
    }, "secondary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": now + 1800}}}}
    claude = limits.codex_windows(raw, now)
    monkeypatch.setattr(limits, "codex_account", lambda executable: raw)
    monkeypatch.setattr(limits.limits, "claude_limits", lambda period: claude)
    monkeypatch.setattr(limits.limits, "_probe_claude", pytest.fail)
    path = tmp_path / "snapshot.json"
    snapshot = limits.refresh(path)
    assert quota_hold(snapshot, time.time()) is None
    assert gate.dispatch({"action": "limits", "key": "snapshot"}, tmp_path, path) == snapshot
    snapshot["now"] -= 901
    path.write_text(json.dumps(snapshot))
    assert gate.dispatch({"action": "limits", "key": "snapshot"}, tmp_path, path)["error"]
