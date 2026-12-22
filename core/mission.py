"""Goal-oriented missions (HEAD proxy autonomy).

One user request becomes a MISSION. HEAD turns it into milestone ORDERs; each ORDER runs through the normal
pipeline (worktree -> Builder -> Director tests -> independent Reviewer -> HEAD) and every new milestone starts
from a private snapshot of the latest PASSED milestone's worktree. After each milestone HEAD re-plans from the
real evidence until the goal is DONE, BLOCKED on a delegated exception (money / credentials / irreversible
external action), or the step budget is spent. The user's project is never modified; the deliverable is the
final worktree. Missions are persisted so a restart continues where it stopped.
"""
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core import autopilot
from core.state_machine import State, TERMINAL_STATES
from schemas.order import OrderSchema

def _release_plan_inputs(head, history, context, where):
    """Keep recent evidence intact when an Apps history would be cut mid-JSON."""
    import copy
    import hashlib
    from agents.claude_head import ClaudeHead
    from core import apps_release

    if len(json.dumps(history, ensure_ascii=False, default=str)) <= 32000:
        return head, history, context
    if isinstance(head, ClaudeHead):
        head = copy.copy(head)
        # --print --output-format json can stay silent until exit. Keep the hard deadline.
        head.no_progress_timeout = head.timeout
    compact = []
    for item in history[:-2]:
        result = item.get('result') or {}
        compact.append({'step': item['step'], 'goal': str(item.get('goal'))[:140],
                        'result': {k: result.get(k) for k in ('final_state', 'tests', 'review_verdict')}})
    history = compact + history[-2:]
    while len(history) > 1 and len(json.dumps(history, ensure_ascii=False, default=str)) > 32000:
        history.pop(0)
    evidence = {'release_requirements': apps_release.INSTRUCTIONS,
                'planning_note': 'Use the latest evidence. Include Director measurements in ORDER.context. '
                'Do not ask the text Builder to run commands. Cover missing release tests with real behaviors '
                'including verified exclusions for out-of-scope capabilities. Do not add unrequested features.'}
    root = Path(where).resolve()
    icon = root / 'Sources/InstallApp/Assets.xcassets/AppIcon.appiconset/AppIcon.png'
    if icon.resolve() == icon and icon.is_file() and icon.stat().st_size <= 5242880:
        data = icon.read_bytes()
        evidence['director_icon'] = {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
    return head, history, {**evidence, **context}


END_STATES = {"DONE", "BLOCKED", "INCOMPLETE", "FAILED"}


def _now() -> str:
    return datetime.utcnow().isoformat()


def default_mission_dir() -> Path:
    """Next to the DB, so test isolation (TEST_DB_PATH) also isolates missions."""
    from core.db_path import get_db_path
    return get_db_path().parent / "missions"


class MissionStore:
    def __init__(self, base: Optional[Path] = None):
        self.base = Path(base or default_mission_dir())

    def _path(self, mission_id: str) -> Path:
        return self.base / f"{mission_id}.json"

    def save(self, mission: Dict[str, Any], force: bool = False) -> None:
        """A stop request written by the operator (status STOPPED on disk) survives saves from the running mission
        thread, which still holds a RUNNING copy in memory. Only reopen() (force=True) may clear it."""
        if not force and mission.get("status") == "RUNNING":
            current = self.load(mission["mission_id"])
            if current and current.get("status") == "STOPPED":
                mission["status"] = "STOPPED"
                mission["blocked_reason"] = current.get("blocked_reason")
                mission["stopped_at"] = current.get("stopped_at")
        mission["updated_at"] = _now()
        self.base.mkdir(parents=True, exist_ok=True)
        tmp = self._path(mission["mission_id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(mission, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self._path(mission["mission_id"]))

    def load(self, mission_id: str) -> Optional[Dict[str, Any]]:
        p = self._path(mission_id)
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def all(self) -> List[Dict[str, Any]]:
        if not self.base.exists():
            return []
        out = []
        for p in sorted(self.base.glob("MSN-*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def by_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        for m in self.all():
            if any(s.get("run_id") == run_id for s in m.get("steps", [])):
                return m
        return None


def _same_path(a: str, b: str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, ValueError):
        return str(a).lower() == str(b).lower()


def latest_deliverable(project_path: str, store: Optional["MissionStore"] = None) -> Optional[str]:
    """The newest existing worktree a previous mission on this project delivered (last PASSED milestone). Nothing is
    merged into the user's project automatically, so follow-up requests continue from here instead of from scratch."""
    store = store or MissionStore()
    found = [m for m in store.all() if m.get("base_worktree") and _same_path(m.get("project_path", ""), project_path)
             and m.get("status") != "RUNNING" and Path(m["base_worktree"]).is_dir()]
    found.sort(key=lambda m: m.get("updated_at", ""))
    return found[-1]["base_worktree"] if found else None


def deliverable_run_id(mission: Dict[str, Any]) -> Optional[str]:
    """The run whose worktree is the mission's deliverable (the last PASSED milestone)."""
    base = mission.get("base_worktree")
    for step in reversed(mission.get("steps", [])):
        res = step.get("result") or {}
        if res.get("final_state") == State.PASS and (not base or res.get("worktree_path") == base) and step.get("run_id"):
            return step["run_id"]
    return None


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        import psutil
        return psutil.pid_exists(int(pid))
    except Exception:
        return False


class MissionRunner:
    def __init__(self, orchestrator_factory: Callable[[], Any], store: Optional[MissionStore] = None,
                 notify: Optional[Callable[..., None]] = None):
        self.factory = orchestrator_factory
        self.store = store or MissionStore()
        self.notify = notify or (lambda text, run_id=None, role="SYSTEM": None)

    @staticmethod
    def _alert(kind: str, mission: Dict[str, Any], title: str, lines, dedupe: str = "", mac: bool = False) -> None:
        """Mission progress to Discord (core.alerts.mission_event, fork 2026-11-17). Never breaks the mission."""
        try:
            from core import alerts
            alerts.mission_event(kind, mission, title, lines, dedupe=dedupe, mac=mac)
        except Exception:
            pass

    # ------------------------------------------------------------------ lifecycle
    def create(self, project_path: str, goal: str, first_order: OrderSchema, config: Optional[dict] = None,
               notes: Optional[List[str]] = None, base_worktree: Optional[str] = None, profile: Optional[str] = None,
               source: str = "chat", request_id: Optional[str] = None, auto_apply: Optional[str] = None) -> Dict[str, Any]:
        if base_worktree is None and autopilot.setting(config, "continue_from_last_deliverable", True):
            base_worktree = latest_deliverable(project_path, self.store)
        knobs = autopilot.profile_overrides(config, profile)
        mission = {
            "mission_id": "MSN-" + datetime.now().strftime("%y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8].upper(),
            "project_path": str(project_path), "goal": goal, "status": "RUNNING",
            "created_at": _now(), "updated_at": _now(),
            "max_steps": int(knobs.get("max_steps", autopilot.setting(config, "max_steps", 6))),
            "max_consecutive_failures": int(knobs.get("max_consecutive_failures", autopilot.setting(config, "max_consecutive_failures", 3))),
            "profile": profile, "source": source, "request_id": request_id,            # None: the config budgets as they are
            # off | on_done | on_pass: whether the finished deliverable is applied to the project automatically
            "auto_apply": auto_apply or autopilot.setting(config, "auto_apply", "on_pass"),
            "base_worktree": base_worktree, "continued_from": base_worktree,
            "summary": "", "blocked_reason": None, "owner_pid": None, "applied": None,
            "steps": [{"index": 1, "order": first_order.model_dump(), "entry_notes": list(notes or []),
                       "run_id": None, "result": None}],
        }
        self.store.save(mission)
        return mission

    def run(self, mission_id: str) -> Dict[str, Any]:
        """Blocking mission loop. Safe to call again after a crash/restart: it continues from persisted state."""
        mission = self.store.load(mission_id)
        if not mission:
            raise ValueError(f"mission {mission_id} not found")
        mission["owner_pid"] = os.getpid()
        self.store.save(mission)
        from core import usage
        usage.set_context(mission_id=mission_id)
        try:
            while mission["status"] == "RUNNING":
                mission = self._advance(mission)
                fresh = self.store.load(mission_id)
                if fresh and fresh.get("status") == "STOPPED":      # the operator pressed 작업 정지 during this step
                    mission = fresh
                    self._alert("stopped", mission, "🛑 미션 정지", [f"목표: {mission['goal'][:300]}",
                                "작업 정지로 멈췄습니다. 다시 시작하지 않습니다."], dedupe="stop")
                    break
        finally:
            latest = self.store.load(mission_id) or mission
            latest["owner_pid"] = None
            self.store.save(latest)
        return self.store.load(mission_id)

    def reopen(self, mission_id: str) -> Optional[Dict[str, Any]]:
        """A BLOCKED/INCOMPLETE mission continues (e.g. after the user approved the blocking run)."""
        mission = self.store.load(mission_id)
        if not mission or mission["status"] == "DONE":
            return mission
        mission["status"], mission["blocked_reason"] = "RUNNING", None
        mission["stopped_at"] = None
        if mission.get("limit_wait"):
            mission.setdefault("limit_history", []).append(mission["limit_wait"])
            mission["limit_history"] = mission["limit_history"][-10:]
            mission["limit_wait"] = None
        self.store.save(mission, force=True)
        return mission

    # ------------------------------------------------------------------ one step
    def _advance(self, mission: Dict[str, Any]) -> Dict[str, Any]:
        step = mission["steps"][-1]
        total = mission["max_steps"]
        from core import apps_flow
        app = apps_flow.project(mission)
        orch = self.factory()
        if app:
            command = apps_flow.verification_command(app, mission["project_path"])
            if not command:
                return self._finish(mission, "BLOCKED", blocked="검증 명령 미지정")
            orch.config.update(apps_mission=True, manual_roles=True, apps_verification_command=command)
            if sys.platform == "linux":
                orch.config["apps_mac_transfer"] = apps_flow.mac_transfer(app)
                if orch.config["apps_mac_transfer"]:
                    orch.config["apps_mac_transfer"]["mission"] = mission["mission_id"]
        retry = bool(app and mission.get("approved_retry"))
        if retry:
            from core import apps_retry
            from core.subscription_limits import external_apps_snapshot
            reason = apps_retry.hold(mission, orch.config.get("apps_mac_transfer"), external_apps_snapshot(),
                                     datetime.now(timezone.utc).timestamp())
            if reason:
                return self._finish(mission, "BLOCKED", blocked=reason)
        knobs = autopilot.profile_overrides(orch.config, mission.get("profile"))
        if knobs:                                              # the profile's budgets apply to every run of this mission
            orch.config.setdefault("autonomy", {}).update({k: v for k, v in knobs.items() if k != "max_steps"})
        if (step.get("result") is None and (app or not step.get("run_id"))) or step.get("limit_paused"):
            paused = self._limit_guard(orch, mission, f"단계 {step['index']} 실행")
            if paused:
                return paused
        if step.get("limit_paused") and (step.get("result") or {}).get("final_state") != State.PASS:
            # Resumed after a usage-limit pause (2026-11-13): the step never really ran, so run the SAME ORDER again
            # in a fresh run instead of re-reading the old result (which would pause the mission again at once).
            step.setdefault("limit_retries", []).append(step.get("run_id"))
            step["limit_paused"], step["run_id"], step["result"] = False, None, None
            self.store.save(mission)
            self.notify(f"[미션 {step['index']}/{total}] 한도가 풀려 같은 단계를 다시 실행합니다", run_id=None)
        row = orch.sm.get_run(step["run_id"]) if step.get("run_id") else None
        # a recorded result goes stale when the run moved on afterwards (e.g. the user approved a blocked step)
        stale = step.get("result") is not None and row is not None and row["current_state"] != step["result"].get("final_state")
        if step.get("result") is None or stale:
            if app and sys.platform == "darwin" and not (row and row["current_state"] in TERMINAL_STATES):
                decision = apps_flow.mac_step(app, step, lambda: self.store.save(mission),
                                              lambda: self._execute(orch, mission, step))
                if decision != "run":
                    mission["apps_mac_wait"] = decision in ("wait", "hold")
                    return self._finish(mission, "BLOCKED", blocked=f"맥 시험 Discord 승인 · {decision}")
            else:
                from core.apps_mac_exchange import MacTestPending
                try:
                    self._execute(orch, mission, step)
                except MacTestPending as pending:
                    mission["apps_mac_wait"] = True
                    return self._finish(mission, "BLOCKED", blocked=str(pending))
            mission.pop("apps_mac_wait", None)
            step["result"] = self._evidence(orch, step["run_id"])
            if step.get("mac_authorization"):
                step["result"]["mac_trial"] = {
                    **step["mac_authorization"],
                    "execution_result": step["result"]["final_state"],
                    "test_counts": step["result"]["tests"],
                }
            self.store.save(mission)
            r = step["result"]
            self.notify(f"[미션 {step['index']}/{total}] 결과 {r['final_state']} - "
                        f"{self._one_line(r)}", run_id=step["run_id"])
            mark = {State.PASS: ("✅", "통과"), State.HUMAN_REQUIRED: ("⚠️", "확인 필요")}.get(
                r["final_state"], ("❌", "실패"))
            self._alert("step", mission, f"{mark[0]} 단계 {step['index']}/{total} {mark[1]}",
                        [f"단계 목표: {str((step.get('order') or {}).get('goal', ''))[:300]}",
                         f"결과: {self._one_line(r)[:600]}"], dedupe=f"{step['index']}:{step.get('run_id')}")
        result = step["result"]
        if result["final_state"] == State.PASS:
            mission["base_worktree"] = result.get("worktree_path") or mission.get("base_worktree")
        elif result["final_state"] not in (State.FAIL, State.TIMEOUT):
            # Only a delegated exception (money / credentials / irreversible) or a security stop waits for the user;
            # any other halted milestone is treated as failed and HEAD re-plans (a new milestone gets a fresh worktree).
            detail = result.get("stop_detail") or ""
            treated = "FAIL (not a delegated exception; HEAD re-plans)"
            if step.get("operator_replan"):
                # The operator looked at the stop and sent it back to planning (e.g. a guard false positive that
                # was fixed). Nothing is approved or applied: the stopped run stays stopped, and the next
                # milestone's own Scope Guard checks every file again.
                treated = "FAIL (operator re-plan: " + str(step["operator_replan"])[:300] + "; HEAD re-plans)"
            elif autopilot.run_stop_needs_user(detail):
                if not (autopilot.head_decision_only(detail) and step.get("user_decision_review") != "ESCALATE"):
                    return self._finish(mission, "BLOCKED", blocked=detail or result["final_state"])
                # Second look as the user's proxy: only money, credentials, irreversible external actions or
                # security wait for the user. HEAD's verdict is recorded; if it escalates, the mission blocks.
                ok, why, source = autopilot.proxy_verdict(orch.head, (
                    "A milestone's final decision asked the user (USER_DECISION). Under the user's delegation only "
                    "payments/paid services, credentials, live-money trading, irreversible external actions or security "
                    "violations may go to the user. APPROVE if this can instead be resolved by re-planning the next "
                    "milestone (e.g. widening its scope or fixing a test fixture); ESCALATE only if it is truly one of "
                    "those categories."), {"stop_detail": detail[:4000], "scan_text": detail}, cwd=mission["project_path"])
                step["user_decision_review"] = "APPROVE" if ok else "ESCALATE"
                orch.sm.log_audit(step["run_id"], "ORCHESTRATOR", "MISSION_USER_DECISION_REVIEW",
                                  f"{source}: {'re-plan' if ok else 'escalate'} - {why}")
                if not ok:
                    self.store.save(mission)
                    return self._finish(mission, "BLOCKED", blocked=detail)
                treated = f"FAIL (USER_DECISION reviewed by {source} as not a delegated exception: {why[:300]}; HEAD re-plans)"
                self.notify(f"[미션 {step['index']}/{total}] 사용자 확인 요청을 HEAD가 재검토: 위임 예외(결제·자격증명·"
                            f"실자금·보안)가 아니므로 계획을 다시 세웁니다.", run_id=step["run_id"])
            result["treated_as"] = treated
            self.store.save(mission)

        limit = self._usage_limit_stop(result)
        if limit:
            step["limit_paused"] = True
            mission["limit_wait"] = self._hit_wait(orch)
            self.store.save(mission)
            self.notify(f"[미션 {step['index']}/{total}] AI 사용 한도로 멈춤: {limit[:160]} — 한도가 풀리면 「이어서 진행」",
                        run_id=step.get("run_id"))
            return self._finish(mission, "BLOCKED", blocked=f"USAGE_LIMIT: {limit} (한도가 풀리면 「이어서 진행」)")

        if retry and apps_retry.exhausted(mission):
            return self._finish(mission, "INCOMPLETE", blocked="재개 후 연속 실패 상한 도달")
        paused = self._limit_guard(orch, mission, "다음 단계 계획")
        if paused:
            return paused
        plan = self._plan(orch, mission)
        status = str(plan.get("status", "")).upper()
        if status == "DONE":
            if app:
                from core import apps_release
                if apps_release.commercial(mission["goal"]):
                    review = orch._load_json(step["run_id"], "review.json") or {}
                    missing = apps_release.missing(mission["goal"], result, review)
                    if (missing == ["아이콘·화면·데이터 독립 검토"] and review.get("verdict") == "pass"
                            and not any(review.get(k) for k in ("p0", "p1", "forbidden_deletions"))
                            and orch.config.get("apps_mac_transfer")):
                        try:
                            review = apps_release.final_review(orch, step, mission["goal"], review)
                        except Exception as exc:
                            return self._finish(mission, "INCOMPLETE", blocked="출시 재검토 오류 · " + type(exc).__name__)
                        missing = apps_release.missing(mission["goal"], result, review)
                    if missing:
                        return self._finish(mission, "INCOMPLETE", blocked="출시 검증 실패 · " + ", ".join(missing))
            return self._finish(mission, "DONE", summary=plan.get("summary") or plan.get("reason", ""))
        if status == "BLOCKED":
            return self._finish(mission, "BLOCKED", summary=plan.get("summary", ""), blocked=plan.get("reason", ""))
        if status != "CONTINUE":
            return self._finish(mission, "INCOMPLETE", summary=plan.get("summary", ""),
                                blocked=f"HEAD could not plan the next step: {plan.get('reason', '')}")
        if retry and len(mission["steps"]) >= total and apps_retry.extend(mission):
            total = mission["max_steps"]
            self.store.save(mission)
        if len(mission["steps"]) >= total:
            return self._finish(mission, "INCOMPLETE", summary=plan.get("summary", ""),
                                blocked=f"step budget ({total}) used; next step was: {plan['order'].get('goal', '')}")
        # Consecutive failures end a mission - but an attempt HEAD chose to build on is progress, not a dead end
        # (the step budget still bounds the mission).
        streak, steps = 0, mission["steps"]
        for i in range(len(steps) - 1, -1, -1):
            res = steps[i].get("result") or {}
            if res.get("final_state") == State.PASS:
                break
            if i + 1 < len(steps) and steps[i + 1].get("builds_on_failed_attempt") == res.get("worktree_path"):
                break
            if i + 1 == len(steps) and plan.get("build_on_last_attempt") is True and res.get("worktree_path"):
                break
            streak += 1
        if streak >= mission["max_consecutive_failures"]:
            return self._finish(mission, "FAILED", summary=plan.get("summary", ""),
                                blocked=f"{streak} consecutive milestones failed")

        order = OrderSchema(**plan["order"])
        from core import usage
        usage.set_context(stage="ENTRY_REVIEW")
        builds_on = None
        attempt_wt = result.get("worktree_path")
        if (plan.get("build_on_last_attempt") is True and result["final_state"] != State.PASS
                and attempt_wt and Path(attempt_wt).is_dir()):
            # HEAD judged the failed attempt worth keeping: continue from it rather than starting over
            mission["base_worktree"] = builds_on = attempt_wt
        gate = autopilot.entry_gate(order, mission["project_path"], orch.head,
                                    cwd=mission.get("base_worktree") or mission["project_path"])
        nxt = {"index": len(mission["steps"]) + 1, "order": gate["order"].model_dump(),
               "entry_notes": gate["notes"], "plan_summary": plan.get("summary", ""), "run_id": None, "result": None,
               "builds_on_failed_attempt": builds_on}
        mission["steps"].append(nxt)
        if gate["escalate"]:
            nxt["run_id"] = self._record_escalation(orch, mission, gate["order"], gate["escalate"])
            nxt["result"] = self._evidence(orch, nxt["run_id"])
            return self._finish(mission, "BLOCKED", summary=plan.get("summary", ""), blocked=gate["escalate"])
        self.store.save(mission)
        self.notify(f"[미션 {nxt['index']}/{total}] HEAD 계획: {plan.get('summary', '')[:400]}\n다음 단계: {order.goal[:300]}",
                    role="HEAD")
        return mission

    def _execute(self, orch, mission: Dict[str, Any], step: Dict[str, Any]) -> None:
        order = OrderSchema(**step["order"])
        project = mission["project_path"]
        rid = step.get("run_id")
        row = orch.sm.get_run(rid) if rid else None
        if row and row["current_state"] in TERMINAL_STATES:
            return
        if orch.config.get("apps_mission"):
            from core import apps_release
            if apps_release.commercial(mission["goal"]):
                order.acceptance_criteria.append(apps_release.INSTRUCTIONS)
                order.context = (order.context or "") + "\n" + mission["goal"]
            evidence = {"command": orch.config["apps_verification_command"],
                        "authorization": step.get("mac_authorization")}
            if rid:
                orch._save_json(rid, "apps_trial.json", evidence)
        if row and row["current_state"] != State.IDLE:
            orch.resume(rid)                              # interrupted mid-pipeline (e.g. reboot)
            return
        if not rid:
            rid = orch.reserve_run_id(project, order.goal)
            step["run_id"] = rid
            if orch.config.get("apps_mission"):
                orch._save_json(rid, "apps_trial.json", evidence)
            orch._save_json(rid, "mission_base.json", {"mission_id": mission["mission_id"],
                                                        "base_worktree": mission.get("base_worktree")})
            self.store.save(mission)
        else:
            orch._reserved_run_ids = set(getattr(orch, "_reserved_run_ids", set())) | {rid}
        self.notify(f"[미션 {step['index']}/{mission['max_steps']}] 실행 시작: {order.goal[:300]}", run_id=rid)
        if step["index"] == 1:
            self._alert("mission_start", mission, "▶️ 미션 시작",
                        [f"목표: {mission['goal'][:400]}", f"첫 단계: {order.goal[:300]}",
                         f"단계 예산 {mission['max_steps']} · 자동 적용 {mission.get('auto_apply') or 'off'}"],
                        dedupe=rid)
        from core.apps_mac_exchange import MacTestPending
        try:
            orch.run(project, order.goal, run_id=rid, order=order, base_worktree=mission.get("base_worktree"))
        except MacTestPending:
            raise
        except Exception as exc:
            row = orch.sm.get_run(rid) or {}
            if row.get("current_state") not in TERMINAL_STATES:
                orch.sm.transition_to(rid, State.FAIL, details=f"MISSION_STEP_EXCEPTION: {str(exc)[:500]}")

    @staticmethod
    def _record_escalation(orch, mission, order: OrderSchema, reason: str) -> str:
        rid = orch._create_run_with_retry(None, mission["project_path"], order.goal)
        orch._save_json(rid, "order.json", order)
        # if the user approves, the resumed run must still build on the previous milestone
        orch._save_json(rid, "mission_base.json", {"mission_id": mission["mission_id"],
                                                    "base_worktree": mission.get("base_worktree")})
        orch.sm.log_audit(rid, "HEAD", "MISSION_ESCALATION", reason)
        orch.sm.transition_to(rid, State.HUMAN_REQUIRED, details=reason)
        return rid

    # ------------------------------------------------------------------ HEAD planning
    def _plan(self, orch, mission: Dict[str, Any]) -> Dict[str, Any]:
        history = [{"step": s["index"], "goal": s["order"].get("goal"),
                    "acceptance_criteria": s["order"].get("acceptance_criteria"),
                    "result": s.get("result")} for s in mission["steps"]]
        where = mission.get("base_worktree") or mission["project_path"]
        try:
            context = orch._read_project_context(where)
        except Exception:
            context = {"project_path": where}
        if orch.config.get("apps_mission"):
            context["apps_verification_command"] = orch.config["apps_verification_command"]
        last_run = mission["steps"][-1].get("run_id") or mission["mission_id"]
        from core import usage
        usage.set_context(stage="MISSION_PLANNING", run_id=None)
        tried, err = set(), None
        for attempt in range(4):
            tried.add(orch._get_agent_domain(orch.head))
            try:
                planner, steps, inputs = orch.head, history, context
                if orch.config.get("apps_mission"):
                    from core import apps_release
                    if apps_release.commercial(mission["goal"]):
                        planner, steps, inputs = _release_plan_inputs(planner, steps, inputs, where)
                plan = planner.plan_next(mission["goal"], steps, inputs, cwd=where) or {}
                status = str(plan.get("status", "")).upper()
                if status == "CONTINUE":
                    order = OrderSchema(**(plan.get("order") or {}))
                    problems = autopilot.order_conflicts(order)
                    infra = self._infra_paths(orch, mission)
                    off = autopilot.off_goal_infra(order, mission["goal"], infra)
                    if off and not problems:
                        err = "OFF_GOAL: " + ", ".join(off)
                        context["previous_plan_rejected"] = (
                            f"{err}. This ORDER changes the project's verification files ({', '.join(off)}), which the "
                            "MISSION GOAL does not ask for. Plan the goal's own work instead (build on the last attempt "
                            "if its code is good) or answer BLOCKED if the goal cannot proceed without that change.")
                        orch.sm.log_audit(last_run, "ORCHESTRATOR", "MISSION_PLAN_RETRY", f"attempt {attempt + 1}: {err}")
                        continue
                    if not problems:
                        plan["order"] = autopilot.protect_infra(order, mission["goal"], infra).model_dump()
                        return plan
                    # HEAD's own ORDER contradicts itself (e.g. "create data/x.json" while protecting data/*.json):
                    # it would fail in the Builder every time, so HEAD gets it back with the exact conflict.
                    err = "ORDER_CONFLICT: " + "; ".join(problems)[:600]
                    context["previous_plan_rejected"] = (
                        err + ". Fix the ORDER: every required output must be inside allowed_paths and must not match "
                        "protected_paths. To protect existing files next to a new one, list them by exact name instead "
                        "of a wildcard that also covers the new file.")
                    orch.sm.log_audit(last_run, "ORCHESTRATOR", "MISSION_PLAN_RETRY", f"attempt {attempt + 1}: {err}")
                    continue
                if status in ("DONE", "BLOCKED"):
                    return plan
                err = f"invalid plan status {status!r}"
            except Exception as exc:
                err = str(exc)[:300]
            orch.sm.log_audit(last_run, "ORCHESTRATOR", "MISSION_PLAN_RETRY", f"attempt {attempt + 1}: {err}")
            if attempt == 0 and _timed_out(orch, err):
                # fork 2026-11-15: a planner that hung is not asked again (see Orchestrator._run_decision_autonomous);
                # with no other provider the same HEAD gets its one retry as before.
                orch._swap_agent("head", last_run, _NullLogger(), tried, "MISSION_PLANNING", err)
            elif attempt >= 1 and not orch._swap_agent("head", last_run, _NullLogger(), tried, "MISSION_PLANNING", err):
                break
        return {"status": "STALLED", "reason": err, "summary": ""}

    @staticmethod
    def _infra_paths(orch, mission: Dict[str, Any]) -> List[str]:
        try:
            cmds = orch._verification_cmds()
        except Exception:
            cmds = ()
        try:
            return autopilot.verification_infra_paths(cmds, mission["project_path"])
        except Exception:
            return list(autopilot.INFRA_PATTERNS)

    # ------------------------------------------------------------------ evidence / reporting
    @staticmethod
    def _evidence(orch, run_id: str) -> Dict[str, Any]:
        row = orch.sm.get_run(run_id) or {}
        trans = orch.sm.get_transitions(run_id)
        ver = orch._load_json(run_id, "verification.json") or {}
        rev = orch._load_json(run_id, "review.json") or {}
        dec = orch._load_json(run_id, "decision.json") or {}
        bld = orch._load_json(run_id, "builder.json") or {}
        return {
            "run_id": run_id, "final_state": row.get("current_state"), "worktree_path": row.get("worktree_path"),
            "stop_detail": ((trans[-1].get("details") if trans else "") or "")[:1500],
            "tests": ver.get("test_counts"), "verification": (ver.get("summary") or "")[:600],
            "review_verdict": rev.get("verdict"),
            "review_findings": (list(rev.get("p0") or []) + list(rev.get("p1") or []) + list(rev.get("p2") or []))[:10],
            "head_rationale": (dec.get("rationale") or "")[:1200],
            "files_changed": bld.get("files_modified"),
            "repair_rounds": len(orch._load_json(run_id, "repair_history.json") or []),
            **({"mac_trial": ver["mac_trial"]} if ver.get("mac_trial") else {}),
        }

    @staticmethod
    def _one_line(result: Dict[str, Any]) -> str:
        tests = result.get("tests") or {}
        parts = []
        if tests:
            parts.append(f"테스트 {tests.get('passed', 0)} 통과/{tests.get('failed', 0)} 실패")
        if result.get("review_verdict"):
            parts.append(f"리뷰 {result['review_verdict']}")
        if result.get("repair_rounds"):
            parts.append(f"자동 수정 {result['repair_rounds']}회")
        if result["final_state"] != State.PASS:
            parts.append((result.get("stop_detail") or "")[:200])
        return ", ".join(parts)

    @staticmethod
    def _usage_limit_stop(result: Dict[str, Any]) -> Optional[str]:
        """2026-11-13: a step that produced no change because the subscription limit was hit (Claude 5-hour limit, then a
        fallback builder that returned nothing) is not a failed milestone. Stop the mission (BLOCKED, resumable)
        instead of letting HEAD re-plan and burn the step budget. A step whose fallback still produced work goes on."""
        if not result or result.get("final_state") == State.PASS or result.get("files_changed"):
            return None
        run_id = result.get("run_id")
        if not run_id:
            return None
        try:
            from core import usage
            rows = usage._rows("run_id=? AND error_code='USAGE_LIMIT'", (run_id,))
        except Exception:
            return None
        if not rows:
            return None
        last = rows[-1]
        return f"{last['provider']} {last['role']}: {(last['error_detail'] or '')[:200]}".strip()

    def _limit_guard(self, orch, mission: Dict[str, Any], before: str) -> Optional[Dict[str, Any]]:
        """fork 2026-11-20: 남은 구독 한도가 문턱(limit_guard) 아래면 이 단계·계획을 시작하기 전에 미리 멈춘다.
        미션은 BLOCKED(USAGE_LIMIT_GUARD)가 되고, 콘솔 서버의 감시 스레드가 풀리는 시각 뒤에 이어서 진행한다."""
        try:
            from core import limit_guard
            config = getattr(orch, "config", None) or {}
            from core import apps_flow
            if apps_flow.project(mission):
                reason = apps_flow.hold(config)
                if reason:
                    mission["limit_wait"] = limit_guard.wait_record(None, limit_guard.settings(config), "guard")
                    return self._finish(mission, "BLOCKED", blocked=f"{limit_guard.GUARD_PREFIX}: {reason}")
                return None
            hit = limit_guard.check(config)
            if not hit:
                return None
            mission["limit_wait"] = dict(limit_guard.wait_record(hit, limit_guard.settings(config), "guard"), before=before)
        except Exception:
            return None
        self.notify(f"[미션] 한도 초과 예상으로 {before} 전에 멈춤: {hit['reason']}", run_id=None)
        return self._finish(mission, "BLOCKED", blocked=f"{limit_guard.GUARD_PREFIX}: {hit['reason']} ({before} 전에 미리 멈춤)")

    @staticmethod
    def _hit_wait(orch) -> Dict[str, Any]:
        """실제 한도에 걸려 멈췄을 때: 지금 아는 풀리는 시각으로 다시 볼 시각을 정한다(모르면 retry_minutes 뒤)."""
        try:
            from core import limit_guard
            config = getattr(orch, "config", None) or {}
            opts = limit_guard.settings(config)
            hit = None
            if opts["enabled"]:
                providers = limit_guard.providers_in_use(config)
                from core import subscription_limits as sl
                snap = {"providers": {"ANTHROPIC": sl._read_cache().get("claude") or {}, "OPENAI": sl.codex_limits(),
                                      "GOOGLE": sl._read_cache().get("antigravity") or {}}}
                hit = limit_guard.over_limit(snap, providers, dict(opts, five_hour_percent=0, weekly_percent=100))
            return limit_guard.wait_record(hit, opts, "hit")
        except Exception:
            return {"kind": "hit", "resume_after": None, "auto_resume": True}

    def _finish(self, mission: Dict[str, Any], status: str, summary: str = "", blocked: Optional[str] = None):
        mission["status"] = status
        mission["summary"] = summary or mission.get("summary", "")
        mission["blocked_reason"] = blocked
        self.store.save(mission)
        passed = sum(1 for s in mission["steps"] if (s.get("result") or {}).get("final_state") == State.PASS)
        where = mission.get("base_worktree") or "(아직 통과한 단계 없음)"
        head_line = {"DONE": "미션 완료", "BLOCKED": "미션 보류 - 사용자 결정 필요",
                     "INCOMPLETE": "미션 중단 - 단계 예산 소진 또는 계획 불가", "FAILED": "미션 실패"}[status]
        # fork 2026-11-17: say which INCOMPLETE it is (the dashboard showed "예산 소진" for a planning failure too)
        plan_failed = status == "INCOMPLETE" and str(blocked or "").startswith("HEAD could not plan")
        if status == "INCOMPLETE":
            head_line = "미션 중단 - 다음 단계 계획 실패" if plan_failed else "미션 중단 - 단계 예산 소진"
        limit_pause = status == "BLOCKED" and str(blocked or "").startswith("USAGE_LIMIT")
        guard_pause = limit_pause and str(blocked or "").startswith("USAGE_LIMIT_GUARD")
        wait = mission.get("limit_wait") or {}
        auto_resume = limit_pause and wait.get("auto_resume") is not False and self._auto_resume_on()
        if limit_pause:
            head_line = "미션 일시정지 - AI 사용 한도 (결정할 것 없음, 한도가 풀리면 「이어서 진행」)"
            if guard_pause:
                head_line = "미션 일시정지 - 한도 초과 예상 (결정할 것 없음)"
        text = (f"{head_line} ({passed}/{len(mission['steps'])} 단계 통과)\n"
                f"목표: {mission['goal'][:300]}\n{mission['summary'][:1500]}\n결과물 위치(작업본): {where}")
        if blocked:
            text += f"\n사유: {blocked[:600]}"
        self.notify(text, run_id=mission["steps"][-1].get("run_id"), role="HEAD")
        icon = {"DONE": "🎉 미션 완료", "BLOCKED": "🙋 미션 보류 · 사용자 결정 필요",
                "INCOMPLETE": "⏹️ 미션 중단", "FAILED": "❌ 미션 실패"}[status]
        if plan_failed:
            icon = "⏹️ 미션 중단 · 다음 단계 계획 실패"
        if limit_pause:
            icon = "⏸️ 미션 일시정지 · 한도 초과 예상" if guard_pause else "⏸️ 미션 일시정지 · AI 사용 한도"
        lines = [f"목표: {mission['goal'][:300]}", f"단계: {passed}/{len(mission['steps'])} 통과"]
        if mission["summary"]:
            lines.append(f"요약: {mission['summary'][:700]}")
        if blocked:
            lines.append(f"사유: {str(blocked)[:400]}")
        if limit_pause and auto_resume:
            from core.limit_guard import when
            at = when(wait.get("resume_after")) if wait.get("resume_after") else "한도 확인 뒤"
            lines.append(f"결정할 것은 없어요. {at} 이후 한도가 풀린 게 확인되면 자동으로 이어서 진행하고 다시 알려 드려요.")
        elif limit_pause:
            lines.append("결정할 것은 없어요. 한도가 풀리면 콘솔에서 「이어서 진행」을 누르세요.")
        lines.append(f"작업본: {where}")
        self._alert("mission_end", mission, icon, lines, dedupe=f"{status}:{len(mission['steps'])}", mac=True)
        if limit_pause:
            return mission                          # 일시정지: 검수·자동 적용은 미션이 끝난 뒤에
        from core import apps_flow
        if status == "DONE":
            app = apps_flow.project(mission)
            if app:
                from core import pre_apply_review
                config = self._config()
                if pre_apply_review.review_settings(config, mission.get("project_path", "")):
                    reason = apps_flow.hold(config)
                    if reason:
                        return self._finish(mission, "BLOCKED", blocked=reason)
                    if sys.platform == "darwin":
                        decision = apps_flow.mac_step(app, mission.setdefault("apps_review", {}),
                                                      lambda: self.store.save(mission), lambda: self._review(mission))
                        if decision != "run":
                            return self._finish(mission, "BLOCKED", blocked=f"적용 전 검수 Discord 승인 · {decision}")
                    else:
                        self._review(mission)
            else:
                self._review(mission)
        self._auto_apply(mission)
        return mission

    def _config(self) -> Dict[str, Any]:
        try:
            return getattr(self.factory(), "config", None) or {}
        except Exception:
            return {}

    def _auto_resume_on(self) -> bool:
        from core import limit_guard
        opts = limit_guard.settings(self._config())
        return opts["enabled"] and opts["auto_resume"]

    def _review(self, mission: Dict[str, Any]) -> None:
        """fork 2026-11-20: 완료된 미션의 결과물을 적용 전에 검수(명령 검사 + Claude 검수 보고서)해 디스코드로 보낸다.
        프로젝트 config에 pre_apply_review가 있을 때만. 실패해도 미션 결과는 그대로다."""
        from core import pre_apply_review
        config = self._config()
        if not pre_apply_review.review_settings(config, mission.get("project_path", "")):
            return
        try:
            pre_apply_review.run_for_mission(mission, config, self.store, alert=self._alert, notify=self.notify)
        except Exception as exc:
            rid = deliverable_run_id(mission)
            self.notify(f"검수 보고서를 만들지 못했습니다: {str(exc)[:300]}", run_id=rid)
            # fork 2026-11-21: 실패도 상태로 남기고 디스코드로 알린다(전에는 콘솔 채팅에만 남아 몰랐음)
            try:
                pre_apply_review.mark_state(self.store, mission, {"status": "error", "run_id": rid, "at": _now(),
                                                                  "summary": str(exc)[:300]})
            except Exception:
                pass
            self._alert("review", mission, "⚠️ 검수 보고서를 만들지 못했어요",
                        [str(exc)[:300], "보고서 없이 적용하려면 콘솔에서 결과를 직접 확인한 뒤 「원본에 적용」을 눌러 주세요."],
                        dedupe=f"review-error:{rid}")

    def _auto_apply(self, mission: Dict[str, Any]) -> None:
        """Deliver the finished work into the project when the mission's policy says so. Only PASSED milestones
        are ever applied; a conflict with the user's own edits blocks instead of overwriting."""
        policy = mission.get("auto_apply") or "off"
        rid = deliverable_run_id(mission)
        if policy == "off" or not rid or (policy == "on_done" and mission["status"] != "DONE"):
            return
        if (mission.get("review") or {}).get("status") == "fail":       # fork 2026-11-20: 검수 실패면 자동 적용 안 함
            self._alert("apply", mission, "⚠️ 결과물 자동 적용 안 함",
                        ["검수 보고서가 「적용 비권장」이라 자동 적용하지 않았어요.",
                         f"보고서: {(mission.get('review') or {}).get('report')}"], dedupe=f"review-blocked:{rid}")
            return
        try:
            from core.result_manager import ResultManager
            orch = self.factory()
            result = ResultManager(config=getattr(orch, "config", {}) or {}).apply_tree(
                rid, request_id="auto-" + mission["mission_id"], applied_by="DIRECTOR_AUTO", on_conflict="block")
        except Exception as exc:
            result = {"status": "error", "error": str(exc)[:500]}
        mission["applied"] = {"run_id": rid, "at": _now(), **{k: v for k, v in result.items() if k != "request_id"}}
        self.store.save(mission)
        if result.get("status") == "applied":
            self.notify(f"결과물을 프로젝트에 적용했습니다: {len(result.get('files', []))}개 파일 "
                        f"({mission['project_path']}). 적용 후 테스트: {result.get('verification')}", run_id=rid)
            self._alert("apply", mission, "📦 결과물 자동 적용",
                        [f"{len(result.get('files', []))}개 파일을 프로젝트에 적용했습니다.",
                         f"적용 후 테스트: {result.get('verification')}"], dedupe=f"applied:{rid}")
        else:
            why = "; ".join(result.get("blocks") or []) or result.get("reason") or result.get("error") or result.get("status")
            self.notify(f"결과물을 자동 적용하지 않았습니다 ({result.get('status')}): {str(why)[:400]}. "
                        f"작업본: {mission.get('base_worktree')}", run_id=rid)
            self._alert("apply", mission, "⚠️ 결과물 자동 적용 안 함",
                        [f"상태: {result.get('status')}", f"사유: {str(why)[:400]}",
                         f"작업본: {mission.get('base_worktree')}"], dedupe=f"blocked:{rid}")


def _timed_out(orch, err: Optional[str]) -> bool:
    try:
        from core.provider_manager import ErrorCategory
        return orch.pm.classify_error(err or "") == ErrorCategory.TIMEOUT
    except Exception:
        return "TIMEOUT" in (err or "").upper()


class _NullLogger:
    def __getattr__(self, name):
        return lambda *a, **k: None


def stop_request(mission_id: str, reason: str = "", by: str = "사용자", store: Optional[MissionStore] = None) -> Optional[Dict[str, Any]]:
    """Mark a RUNNING mission STOPPED. The mission loop exits after the current step (or at once if the step's CLI
    is killed by the caller); resume-on-start never picks a STOPPED mission up; reopen() continues it later."""
    store = store or MissionStore()
    m = store.load(mission_id)
    if not m or m.get("status") != "RUNNING":
        return m
    m["status"] = "STOPPED"
    m["stopped_at"] = _now()
    m["blocked_reason"] = f"{by} 지시로 정지" + (f": {reason[:300]}" if reason else "") + " · 이어가려면 '재개'"
    store.save(m, force=True)
    return m


def missions_to_resume(store: Optional[MissionStore] = None) -> List[Dict[str, Any]]:
    """RUNNING missions whose owning process is gone (restart / crash)."""
    store = store or MissionStore()
    return [m for m in store.all() if m.get("status") == "RUNNING"
            and (not m.get("owner_pid") or (m["owner_pid"] != os.getpid() and not _pid_alive(m["owner_pid"])))]
