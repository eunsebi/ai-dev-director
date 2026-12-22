from core import apps_retry
from core.apps_mac_setup import scope_policy
from datetime import datetime, timezone
import json
from uuid import uuid4


def test_hard_caps():
    m = dict(max_steps=18, max_consecutive_failures=3, approved_retry={"start":16},
             steps=[{"result":{"final_state":"FAIL"}}] * 18)
    assert apps_retry.extend(m) and m["max_steps"] == 20
    m["steps"].append(m["steps"][-1])
    assert apps_retry.exhausted(m) and not apps_retry.extend(m)
    m["steps"].append({"result":{"final_state":"PASS"}})
    assert apps_retry.extend(m) and m["max_steps"] == 22
    assert not apps_retry.extend(m)


def test_scope_limits(tmp_path):
    mid, app, rid = 'MSN-261221175624-3EA53B30', 'app-abc', str(uuid4())
    now = datetime.now(timezone.utc)
    (tmp_path/rid).mkdir()
    (tmp_path/rid/'result.json').write_text(json.dumps(dict(app='apps-mac-setup', request=rid,
        sourceSha256='abc', status='passed', approvedAt=now.isoformat())))
    t = dict(mailbox=tmp_path, app=app, allow=['Sources/*'])
    m = dict(mission_id=mid, source='apps:'+app, auto_apply='off', goal='x\n기획 확정: x\n목업 SHA256: x',
             max_steps=18, approved_retry=dict(approval=rid, approvalSha='abc', mission=mid,
             policy=scope_policy(app, 'ios', t['allow'], mid)))
    ts = now.timestamp()
    item = dict(checked_at=ts, status='allowed', windows=[
        dict(label=k, used_percent=70, resets_at=ts+100) for k in ('5시간','주간')])
    snapshot = dict(providers=dict(ANTHROPIC=item, OPENAI=item))
    assert not apps_retry.hold(m,t,snapshot,ts)
    assert apps_retry.hold(m,t,snapshot,ts+86400)
    assert apps_retry.hold(m,t,None,ts)
    assert apps_retry.hold(m,dict(t,allow=['Tests/*']),snapshot,ts)
    for w, limit in zip(item['windows'], [85,90]):
        w['used_percent'] = limit
        assert apps_retry.hold(m,t,snapshot,ts)
        w['used_percent'] = 70


def _snap(now, five=70, week=70, checked=None, status='allowed', five_reset=None, week_reset=None):
    item = lambda: dict(checked_at=now if checked is None else checked, status=status, windows=[
        dict(label='5시간', used_percent=five, resets_at=five_reset or now + 7000, status=status),
        dict(label='주간', used_percent=week, resets_at=week_reset or now + 380000)])
    return {'providers': {'ANTHROPIC': dict(item(), status='allowed', windows=[
        dict(label='5시간', used_percent=39, resets_at=now + 6500), dict(label='주간', used_percent=72, resets_at=now + 90000)]),
        'OPENAI': item()}}


def _waits():
    from importlib import import_module
    return import_module("deploy.apps-director.retry_wait")


def test_weekly_prevents_automatic_resume_and_alerts_once(tmp_path, monkeypatch):
    waits = _waits()
    calls = []
    monkeypatch.setattr(waits.runpy, 'run_path', lambda _: {'send': lambda *args: calls.append(args)})
    for pct in (85, 90):
        snapshot = {'providers': {p: dict(checked_at=10, windows=[
            dict(label='5시간', used_percent=85, resets_at=50),
            dict(label='주간', used_percent=pct, resets_at=500)]) for p in ('ANTHROPIC','OPENAI')}}
        wait = waits.waiting(snapshot, 11, 100)
        assert wait['reason_code'] == ('WEEKLY_GUARD' if pct == 85 else 'WEEKLY_LIMIT')
        assert wait['resume_after'] is None and not wait['auto_resume']
        waits.notify_manual(tmp_path, "MSN-test", dict(wait, reason_code='WEEKLY_GUARD'), "dummy")
    assert len(calls) == 1 and calls[0][-1] == 'apps' and '주간' in calls[0][0]


def test_hold_records_structured_five_hour_wait(tmp_path):
    mid, app, rid = 'MSN-261221175624-3EA53B30', 'app-abc', str(uuid4())
    now = datetime.now(timezone.utc)
    (tmp_path/rid).mkdir()
    (tmp_path/rid/'result.json').write_text(json.dumps(dict(app='apps-mac-setup', request=rid,
        sourceSha256='abc', status='passed', approvedAt=now.isoformat())))
    t = dict(mailbox=tmp_path, app=app, allow=['Sources/*'])
    m = dict(mission_id=mid, source='apps:'+app, auto_apply='off', goal='x\n기획 확정: x\n목업 SHA256: x',
             max_steps=20, approved_retry=dict(approval=rid, approvalSha='abc', mission=mid,
             policy=scope_policy(app, 'ios', t['allow'], mid)))
    ts = now.timestamp()
    reason = apps_retry.hold(m, t, _snap(ts, five=100, week=82, status='rejected'), ts)
    w = m['limit_wait']
    assert reason.startswith('USAGE_LIMIT_GUARD: OPENAI 5시간 100') and m['blocked_reason'] == reason
    assert (w['reason_code'], w['provider'], w['auto_resume']) == ('FIVE_HOUR_LIMIT', 'OPENAI', True)
    assert w['resume_after'] == w['resets_at'] + 1 == ts + 7001 and w['approval_expires_at'] == ts + 86400
    # weekly 85%+: recorded, never automatic
    apps_retry.hold(m, t, _snap(ts, five=10, week=86), ts)
    assert m['limit_wait']['reason_code'] == 'WEEKLY_GUARD' and m['limit_wait']['resume_after'] is None
    # a stale or missing reading still leaves a structured wait
    for snap in (None, _snap(ts, checked=ts - 4000)):
        assert apps_retry.hold(m, t, snap, ts).startswith('USAGE_LIMIT_GUARD: 사용량 다시 확인')
        assert m['limit_wait']['reason_code'] == 'USAGE_RECHECK' and m['limit_wait']['auto_resume']
    m.pop('limit_wait')
    assert apps_retry.hold(m, t, _snap(ts), ts) is None and 'limit_wait' not in m


def _state(tmp_path, approved):
    rid = str(uuid4())
    state = tmp_path / 'state'
    (state / 'data/missions').mkdir(parents=True)
    (state / 'phase3-limits').mkdir()
    (state / 'mac-mailbox' / rid).mkdir(parents=True)
    (state / 'mac-mailbox' / rid / 'result.json').write_text(json.dumps(dict(
        app='apps-mac-setup', request=rid, sourceSha256='abc', status='passed',
        approvedAt=datetime.fromtimestamp(approved, timezone.utc).isoformat())))
    return state, rid


def _mission(state, mid, rid, **extra):
    m = dict(dict(mission_id=mid, source='apps:app-abc', status='BLOCKED',
             blocked_reason='OPENAI 사용량 상한 또는 갱신 필요', limit_wait=None,
             approved_retry=dict(approval=rid, approvalSha='abc', mission=mid)), **extra)
    (state / 'data/missions' / (mid + '.json')).write_text(json.dumps(m, ensure_ascii=False))
    return state / 'data/missions' / (mid + '.json')


def test_blocked_mission_waits_for_reset_then_resumes_inside_approval(tmp_path, monkeypatch):
    """Today's case: BLOCKED with the old reason, OpenAI 5h 100% resetting before the approval ends."""
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'deploy/apps-director'))
    import auto_start_tick as tick
    import retry_wait
    calls = []
    monkeypatch.setattr(retry_wait.runpy, 'run_path', lambda _: {'send': lambda *a: calls.append(a)})
    now = 1797958223.0
    state, rid = _state(tmp_path, now - 79000)          # approval ends now + 7400
    path = _mission(state, 'MSN-261221175624-3EA53B30', rid)
    mac = _mission(state, 'MSN-261221175624-3EA53B31', rid, apps_mac_wait=True,
                   blocked_reason='맥 시험 결과 대기 (baseline, x)')
    old = _snap(now, five=100, week=82, status='rejected', five_reset=now + 7048)
    tick.retry_wait.reconcile(state, tmp_path, old, now, 'alert.py')
    m = json.loads(path.read_text())
    w = m['limit_wait']
    assert m['blocked_reason'].startswith('USAGE_LIMIT_GUARD: OPENAI 5시간 100')
    assert (w['reason_code'], w['provider'], w['resets_at'], w['resume_after']) == (
        'FIVE_HOUR_LIMIT', 'OPENAI', now + 7048, now + 7049)
    assert json.loads(mac.read_text())['blocked_reason'].startswith('맥 시험') and not calls
    (state / 'phase3-limits/snapshot.json').write_text(json.dumps(old))
    for t in (now + 120, now + 7048, now + 7060):       # before the reset, or no reading after it
        assert tick.due_limit_resume(state, t) is None
    fresh = _snap(now + 7100, five=0, week=82)
    (state / 'phase3-limits/snapshot.json').write_text(json.dumps(fresh))
    assert tick.due_limit_resume(state, now + 7110) == path.stem
    from importlib import import_module
    apps = import_module('deploy.apps-director.apps')
    assert not apps.limit_resume_allowed(m, now + 7000) and apps.limit_resume_allowed(m, now + 7110)
    assert not apps.limit_resume_allowed(m, now + 7401)
    # Missed the window: no attempt, recorded as approval ended, owner told once.
    assert tick.due_limit_resume(state, now + 7401) is None
    for _ in range(2):
        tick.retry_wait.reconcile(state, tmp_path, fresh, now + 7401, 'alert.py')
    m = json.loads(path.read_text())
    assert m['limit_wait']['reason_code'] == 'APPROVAL_EXPIRED' and not m['limit_wait']['auto_resume']
    assert '자동 재개 중지' in m['blocked_reason'] and len(calls) == 1 and '24시간' in calls[0][0]
    assert not apps.limit_resume_allowed(m, now + 7110)


def test_weekly_wait_is_recorded_and_never_scheduled(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'deploy/apps-director'))
    import auto_start_tick as tick
    calls = []
    monkeypatch.setattr(tick.retry_wait.runpy, 'run_path', lambda _: {'send': lambda *a: calls.append(a)})
    now = 1797958223.0
    state, rid = _state(tmp_path, now - 1000)
    path = _mission(state, 'MSN-261221175624-3EA53B30', rid)
    snap = _snap(now, five=100, week=86, status='rejected')
    for _ in range(3):
        tick.retry_wait.reconcile(state, tmp_path, snap, now, 'alert.py')
    w = json.loads(path.read_text())['limit_wait']
    assert (w['reason_code'], w['auto_resume'], w['resume_after']) == ('WEEKLY_GUARD', False, None)
    assert len(calls) == 1
    (state / 'phase3-limits/snapshot.json').write_text(json.dumps(_snap(now + 400000, five=0, week=0)))
    assert tick.due_limit_resume(state, now + 400000) is None


def test_expired_retry_approval_asks_again_and_resumes_after_approval(tmp_path, monkeypatch):
    """24h approval ended: a renewal card is published once, the owner is told once, approval resumes the mission."""
    from datetime import timedelta
    from pathlib import Path
    from core import apps_mac_setup
    from core.apps_mac_exchange import read_json, write_json
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'deploy/apps-director'))
    import auto_start_tick as tick
    calls = []
    monkeypatch.setattr(tick.retry_wait.runpy, 'run_path', lambda _: {'send': lambda *a: calls.append(a)})
    mid, app = 'MSN-261221175624-3EA53B30', 'app-abc'
    state = tmp_path / 'state'
    mailbox = state / 'mac-mailbox'
    (state / 'data/missions').mkdir(parents=True)
    mailbox.mkdir()
    allow = ['Sources/*']
    now = datetime.now(timezone.utc)
    try:
        apps_mac_setup.ensure(mailbox, app, 'ios', allow, now - timedelta(hours=26), mission=mid)
    except apps_mac_setup.SetupPending:
        pass
    old = read_json(mailbox / '.apps-mac-setup' / f'{app}-scope.json')
    proof = {k: old[k] for k in ('app', 'request', 'sourceSha256')}
    write_json(mailbox / old['request'] / 'result.json', dict(proof, status='passed', passed=1, failed=0,
               approvedAt=(now - timedelta(hours=25)).isoformat()))
    t = dict(mailbox=mailbox, app=app, allow=allow)
    m = dict(mission_id=mid, source='apps:' + app, auto_apply='off', goal='x\n기획 확정: x\n목업 SHA256: x',
             max_steps=20, status='BLOCKED', steps=[{}] * 19,
             approved_retry=dict(approval=old['request'], approvalSha=old['sourceSha256'], mission=mid,
                                 policy=scope_policy(app, 'ios', allow, mid), start=16))
    ts = now.timestamp()
    reason = apps_retry.hold(m, t, _snap(ts), ts)
    new = read_json(mailbox / '.apps-mac-setup' / f'{app}-scope.json')
    assert reason.startswith('맥 승인 갱신 대기 · ') and new['request'] in reason and m['apps_mac_wait'] is True
    assert new['request'] != old['request'] and new['sourceSha256'] == old['sourceSha256']
    assert (new['stage'], new['mission'], new['target']) == ('setup', mid, app)
    assert new['changeSummary'] == old['changeSummary'] and (mailbox / old['request'] / 'superseded').exists()
    assert apps_retry.hold(m, t, _snap(ts), ts) == reason            # no second card while waiting
    m['blocked_reason'] = reason
    (state / 'data/missions' / f'{mid}.json').write_text(json.dumps(m, ensure_ascii=False))
    for _ in range(2):
        tick.retry_wait.notify_renewals(state, tmp_path, 'alert.py')
    assert len(calls) == 1 and calls[0][2] == 'apps' and '24시간' in calls[0][0] and '19단계부터' in calls[0][0]
    assert tick.scoped_resume(state) is None                          # nothing to resume before approval
    write_json(mailbox / new['request'] / 'result.json', dict({k: new[k] for k in ('app', 'request', 'sourceSha256')},
               status='passed', passed=1, failed=0, approvedAt=now.isoformat()))
    assert tick.scoped_resume(state) == (mid, new['request'])
    assert apps_retry.hold(m, t, _snap(ts), ts) is None
    assert m['approved_retry']['approval'] == new['request'] and m['approval_history'][0]['approval'] == old['request']
    # a plain Mac test keeps using the (renewed) app grant without asking again
    assert apps_mac_setup.ensure(mailbox, app, 'ios', allow, now + timedelta(hours=30), mission=mid) == new


def test_mac_failure_names_are_recorded_and_validated():
    from importlib import import_module
    from core.apps_mac_exchange import validate_result
    mac = import_module('deploy.apps-director.mac_test')
    out = ("Test Case '-[InstallCoreTests.ReleaseComplianceTests testStoreKitConfiguration]' failed (0.004 seconds).\n"
           "Test Case '-[InstallCoreTests.ReleaseComplianceTests testReleaseIcon]' passed (0.1 seconds).\n")
    assert mac.failure_names(out) == ['ReleaseComplianceTests.testStoreKitConfiguration']
    manifest = dict(app='app-abc', request='r', sourceSha256='s', stage='baseline')
    result = dict(app='app-abc', request='r', sourceSha256='s', status='failed', passed=27, failed=1,
                  approvedAt='2026-12-23T03:52:00+00:00', failures=['ReleaseComplianceTests.testStoreKitConfiguration'])
    assert validate_result(result, manifest) == result
    import pytest
    for bad in (dict(result, status='passed', failed=0), dict(result, failures=['a b']), dict(result, failures=[])):
        with pytest.raises(ValueError):
            validate_result(bad, manifest)

