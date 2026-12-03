import time

from core import apps_flow


def test_apps_quota_windows_and_roles(monkeypatch):
    now = time.time()
    config = {role: {"provider": provider} for role, provider in
              (("head", "claude"), ("builder", "openai"), ("reviewer", "claude"))}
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
    config["reviewer"]["provider"] = "openai"
    assert "독립 검토" in apps_flow.hold(config)
    config["reviewer"]["provider"] = "claude"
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
    monkeypatch.setattr(apps_flow, "verification_command", lambda *args: None)
    missing = runner.run(mission["mission_id"])
    assert missing["blocked_reason"] == "검증 명령 미지정"
    assert missing["steps"][0]["run_id"] is None
    monkeypatch.setattr(apps_flow, "verification_command", lambda *args: ["swift", "test"])
    runner.reopen(mission["mission_id"])
    paused = runner.run(mission["mission_id"])
    assert paused["status"] == "BLOCKED"
    assert "85%" in paused["blocked_reason"]
    assert paused["steps"][0]["run_id"] is None


def test_apps_stale_codex_record_is_probed_once(monkeypatch):
    """Codex 기록은 Codex를 써야 갱신된다. 낡았으면 짧은 확인 뒤 새 기록으로 판단하고, 그래도 낡으면 대기한다."""
    now = time.time()
    config = {role: {"provider": provider} for role, provider in
              (("head", "claude"), ("builder", "openai"), ("reviewer", "claude"))}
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


def test_external_apps_limits_fail_closed_without_model_probes(tmp_path, monkeypatch):
    import json
    from core import subscription_limits

    config = {"head": {"provider": "claude"}, "builder": {"provider": "openai", "mode": "proposal"},
              "reviewer": {"provider": "claude"}}
    path = tmp_path / "snapshot.json"
    monkeypatch.setenv(subscription_limits.APPS_LIMITS_ENV, str(path))

    def unexpected_probe():
        raise AssertionError("External quota checks must not start a model")

    monkeypatch.setattr(subscription_limits, "_probe_claude", unexpected_probe)
    monkeypatch.setattr(subscription_limits, "probe_codex", unexpected_probe)
    now = time.time()
    entry = {"checked_at": now, "status": "allowed", "windows": [
        {"label": label, "used_percent": 25, "resets_at": now + 600} for label in ("5시간", "주간")
    ]}
    payload = {"now": now, "providers": dict.fromkeys(("ANTHROPIC", "OPENAI"), entry)}
    assert apps_flow.hold(config)
    path.write_text(json.dumps(payload))
    assert apps_flow.hold(config) is None
    assert subscription_limits.snapshot(config) == payload
    payload["now"] -= 61
    path.write_text(json.dumps(payload))
    assert apps_flow.hold(config)
    assert subscription_limits.snapshot(config)["error"]


def test_registered_command_replaces_global_verification_and_requires_path(tmp_path, monkeypatch):
    import json
    from core.orchestrator import Orchestrator

    registry = tmp_path / "projects.json"
    monkeypatch.setenv("DIRECTOR_INTAKE_PROJECTS", str(registry))
    registry.write_text(json.dumps({"greeting": {"path": str(tmp_path), "verification_command": ["swift", "test"]}}))
    command = apps_flow.verification_command("greeting", tmp_path)
    assert command == ["swift", "test"]
    assert apps_flow.verification_command("greeting", tmp_path / "another") is None
    orch = Orchestrator.__new__(Orchestrator)
    orch.config = {"apps_mission": True, "apps_verification_command": command,
                   "verification": {"test_command": ["pytest"], "build_command": ["make"]}}
    assert orch._verification_cmds() == (None, ["swift", "test"], None)


def test_mac_claim_records_approved_at_before_execution(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.apps_mac_runner import TrialRunner

    runner = TrialRunner("http://localhost", "fixture", tmp_path / "ledger.sqlite")
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr(runner, "post", lambda *args: {
        "decision": "run", "request": "fixture", "expiresAt": expires.isoformat(),
        "authorization": "discord", "approvedAt": "2026-12-03T18:04:00+09:00"})
    events = []
    claim = lambda: runner.claim("greeting", "fixture", expires, lambda: False,
                                 lambda: events.append("execute"), record=events.append)
    assert claim() == "run"
    assert events == [{"request": "fixture", "authorization": "discord",
                       "approved_at": "2026-12-03T09:04:00+00:00"}, "execute"]
    assert claim() == "consumed"
    assert len(events) == 2


def test_codex_proposal_provenance_matches_cli(monkeypatch):
    from agents.proposal_builder import ProposalBuilder

    builder = ProposalBuilder(provider="openai", executable="/fixture/codex", model="antigravity-cli")
    monkeypatch.setattr(builder, "get_version", lambda: "fixture")
    provenance = builder.get_provenance()
    assert provenance.model == provenance.runtime == "codex-cli"


def test_apps_run_sends_claim_and_verification_to_builder_and_head(tmp_path, monkeypatch):
    import subprocess
    import sys
    from core.mission import MissionRunner, MissionStore
    from schemas.order import OrderSchema
    from tests.test_v306_head_proxy_autonomy import ORDER, MockHead, mission_factory, write

    project = tmp_path / "greeting"
    project.mkdir()
    for args in (["init"], ["add", "."], ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                           "commit", "-m", "fixture"]):
        if args[0] == "add":
            write(project, "tests/test_existing.py", "def test_exists(): assert True\n")
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)
    command = ["python3", "-m", "pytest", "tests", "-q"]
    monkeypatch.setattr(apps_flow, "verification_command", lambda *args: command)
    monkeypatch.setattr(apps_flow, "hold", lambda config: None)
    monkeypatch.setattr(MissionRunner, "_alert", staticmethod(lambda *args, **kwargs: None))
    monkeypatch.setattr(sys, "platform", "darwin")
    evidence = {"request": "fixture", "authorization": "discord", "approved_at": "2026-12-03T09:04:00+00:00"}

    def claim(app, step, save, execute):
        step["mac_authorization"] = evidence
        save()
        execute()
        return "run"

    monkeypatch.setattr(apps_flow, "mac_step", claim)
    create = mission_factory(monkeypatch, [], [])
    seen = {}

    def factory():
        orch = create()
        build = orch.builder.run

        def builder(order, *args, **kwargs):
            seen["builder"] = order.apps_trial
            return build(order, *args, **kwargs)

        monkeypatch.setattr(orch.builder, "run", builder)
        return orch

    def plan(self, goal, history, context, cwd=None):
        seen["head"] = history[-1]["result"]["mac_trial"]
        return {"status": "DONE"}

    monkeypatch.setattr(MockHead, "plan_next", plan)
    runner = MissionRunner(factory, MissionStore(tmp_path / "missions"))
    mission = runner.create(str(project), "greeting", OrderSchema(**ORDER), source="apps:greeting", auto_apply="off")
    result = runner.run(mission["mission_id"])
    assert result["status"] == "DONE"
    assert seen["builder"] == {"command": command, "authorization": evidence}
    assert seen["head"] == {**evidence, "execution_result": "PASS", "test_counts": {"passed": 2, "failed": 0, "total": 2}}
    assert not (project / "feature.py").exists()
