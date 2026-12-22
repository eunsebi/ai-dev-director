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
