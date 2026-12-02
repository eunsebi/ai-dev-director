import time

from core import apps_flow


def test_apps_quota_windows_and_roles(monkeypatch):
    now = time.time()
    config = {role: {"provider": provider} for role, provider in
              (("head", "claude"), ("builder", "claude"), ("reviewer", "openai"))}
    config["builder"]["mode"] = "proposal"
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


def test_apps_mission_waits_before_build(tmp_path, monkeypatch):
    from core.mission import MissionRunner, MissionStore
    from schemas.order import OrderSchema
    from tests.test_v306_head_proxy_autonomy import ORDER, mission_factory

    factory = mission_factory(monkeypatch, [], [])
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    mission = runner.create(str(tmp_path / "greeting"), "인사 앱", OrderSchema(**ORDER),
                            source="apps:greeting", auto_apply="off")
    monkeypatch.setattr(apps_flow, "hold", lambda config: "Claude 주간 85%")
    monkeypatch.setattr(MissionRunner, "_alert", staticmethod(lambda *args, **kwargs: None))
    paused = runner.run(mission["mission_id"])
    assert paused["status"] == "BLOCKED"
    assert "85%" in paused["blocked_reason"]
    assert paused["steps"][0]["run_id"] is None


def test_apps_stale_codex_record_is_probed_once(monkeypatch):
    """Codex 기록은 Codex를 써야 갱신된다. 낡았으면 짧은 확인 뒤 새 기록으로 판단하고, 그래도 낡으면 대기한다."""
    now = time.time()
    config = {role: {"provider": provider} for role, provider in
              (("head", "claude"), ("builder", "claude"), ("reviewer", "openai"))}
    config["builder"]["mode"] = "proposal"

    def item(checked, five=10):
        return {"checked_at": checked, "status": "allowed", "windows": [
            {"label": label, "used_percent": pct, "resets_at": now + 2000} for label, pct in (("5시간", five), ("주간", 10))]}

    stale = item(now - 7200, five=98)
    monkeypatch.setattr(apps_flow.limit_guard, "fresh_snapshot",
                        lambda *args: {"providers": {"ANTHROPIC": item(now), "OPENAI": dict(stale)}})
    from core import subscription_limits
    probes = []
    monkeypatch.setattr(subscription_limits, "probe_codex", lambda: probes.append(1))
    monkeypatch.setattr(subscription_limits, "codex_limits", lambda: item(now))
    assert apps_flow.hold(config) is None and probes == [1]
    monkeypatch.setattr(subscription_limits, "codex_limits", lambda: stale)
    assert "OPENAI 사용량 미확인" == apps_flow.hold(config) and probes == [1, 1]
    monkeypatch.setattr(subscription_limits, "codex_limits", lambda: item(now, five=95))
    assert apps_flow.hold(config) == "OPENAI 5시간 95%"
