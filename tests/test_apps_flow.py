import time

from core import apps_flow


def test_apps_quota_windows_and_roles(monkeypatch):
    now = time.time()
    config = {role: {"provider": provider} for role, provider in
              (("head", "claude"), ("builder", "claude"), ("reviewer", "openai"))}
    item = {"checked_at": now, "status": "allowed", "windows": [
        {"label": label, "used_percent": pct, "resets_at": now + 2000}
        for label, pct in (("5시간", 89), ("주간", 84))]}
    providers = dict.fromkeys(("ANTHROPIC", "OPENAI"), item)
    monkeypatch.setattr(apps_flow.limit_guard, "fresh_snapshot", lambda *args: {"providers": providers})
    assert apps_flow.hold(config) is None
    for window, cap in zip(item["windows"], (90, 85)):
        window["used_percent"] = cap
        assert apps_flow.hold(config)
        window["used_percent"] = cap - 1
    config["reviewer"]["provider"] = "claude"
    assert "독립 검토" in apps_flow.hold(config)
    config["reviewer"]["provider"] = "openai"
    item["windows"].pop()
    assert "미확인" in apps_flow.hold(config)
