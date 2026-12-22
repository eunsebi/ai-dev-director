"""Structured usage-limit waits for approved Apps retries.

Shared by the existing NAS scheduler (auto_start_tick.py, host side) and the
short-lived Apps runner (core/apps_retry.py, container side). The mission JSON
`limit_wait` keeps: reason_code, provider (the AI being waited on), label,
used_percent, resets_at, resume_after, approval_expires_at, auto_resume, since.

Only a five-hour hold resumes by itself, and only inside the approval's 24 hours.
A weekly reading of 85% or more never resumes automatically; the owner is told once.
"""
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import tempfile

FIVE_HOUR = 'FIVE_HOUR_LIMIT'      # 5시간 85% 이상 또는 거부: 초기화 뒤 자동 재개
WEEKLY_GUARD = 'WEEKLY_GUARD'      # 주간 85% 이상 90% 미만: 자동 재개 안 함, 알림
WEEKLY_LIMIT = 'WEEKLY_LIMIT'      # 주간 90% 이상: 자동 재개 안 함, 알림
RECHECK = 'USAGE_RECHECK'          # 사용량 미확인·낡음: 새 조회 뒤 다시 판단
APPROVAL_EXPIRED = 'APPROVAL_EXPIRED'  # 초기화 전에 맥 승인 24시간이 끝남: 알림
MANUAL = (WEEKLY_GUARD, WEEKLY_LIMIT, APPROVAL_EXPIRED)
KST = datetime.timezone(datetime.timedelta(hours=9))


def waiting(snapshot, now, expires):
    """Weekly safety holds take priority; the latest five-hour reset wins."""
    hits = []
    for provider in ('ANTHROPIC', 'OPENAI'):
        item = snapshot['providers'][provider]
        if not 0 <= now - item['checked_at'] <= 900:
            raise ValueError('stale usage')
        windows = {w['label']: w for w in item['windows']}
        for label in ('5시간', '주간'):
            w = windows[label]
            pct, reset = w['used_percent'], w['resets_at']
            if type(pct) not in (int, float) or not 0 <= pct <= 100:
                raise ValueError('invalid usage')
            if pct < 85 and w.get('status') != 'rejected':
                continue
            if type(reset) not in (int, float) or reset <= now:
                raise ValueError('awaiting fresh reading')
            weekly = label == '주간'
            after = reset + 1
            auto = not weekly and after < expires
            code = (WEEKLY_LIMIT if pct >= 90 else WEEKLY_GUARD) if weekly else FIVE_HOUR
            hits.append(dict(kind='guard', provider=provider, label=label, used_percent=pct,
                             reason_code=code, resets_at=reset, since=now, approval_expires_at=expires,
                             resume_after=after if auto else None, auto_resume=auto))
    return max(hits, key=lambda h: (h['label'] == '주간', h['resets_at']), default=None)


def recheck(now, expires, detail):
    """No usable reading: look again on a later tick, still inside the approval."""
    auto = now < expires
    return dict(kind='guard', provider=None, label=None, used_percent=None, reason_code=RECHECK,
                detail=str(detail)[:120], resets_at=None, since=now, approval_expires_at=expires,
                resume_after=now + 120 if auto else None, auto_resume=auto)


def record(mission, wait):
    prior = mission.get('limit_wait') or {}
    if prior.get('reason_code') == wait['reason_code'] and prior.get('provider') == wait['provider']:
        wait['since'] = prior.get('since', wait['since'])
    if wait['reason_code'] == RECHECK:
        reason = f"USAGE_LIMIT_GUARD: 사용량 다시 확인 ({wait.get('detail') or '미확인'})"
    elif wait['reason_code'] == APPROVAL_EXPIRED:
        reason = f"USAGE_LIMIT_GUARD: {wait['provider']} {wait['label']} 초기화 전 맥 승인 24시간 만료"
    else:
        reason = f"USAGE_LIMIT_GUARD: {wait['provider']} {wait['label']} {wait['used_percent']}%"
    if not wait['auto_resume']:
        reason += ' · 자동 재개 중지, 초기화 및 승인 확인 필요'
    mission.update(limit_wait=wait, apps_mac_wait=False, blocked_reason=reason)
    return reason


def expired(wait, now):
    """An automatic wait whose approval ended before it could resume."""
    return dict(wait, reason_code=APPROVAL_EXPIRED, auto_resume=False, resume_after=None,
                previous_reason_code=wait.get('reason_code'), since=now)


def _kst(ts):
    return f"{datetime.datetime.fromtimestamp(ts, KST):%m/%d %H:%M:%S}"


def notify_manual(control, mid, wait, sender):
    """Tell the owner once per mission, AI, reason and reset that no automatic resume follows."""
    code = wait.get('reason_code')
    if code not in MANUAL or not sender:
        return
    key = f"{mid}-{code}-{wait.get('provider')}-{int(wait.get('resets_at') or wait.get('approval_expires_at') or 0)}"
    sent = Path(control) / ('limit-alert-' + key)
    if sent.exists():
        return
    who = {'OPENAI': 'Codex(OpenAI)', 'ANTHROPIC': 'Claude'}.get(wait.get('provider'), '사용량 확인')
    if code == APPROVAL_EXPIRED:
        text = (f"Apps {mid} · {who} {wait.get('label') or ''} 대기 중 맥 승인 24시간이 "
                f"{_kst(wait['approval_expires_at'])}에 끝나 자동 재개하지 않습니다. 맥 사용 승인 갱신 후 재개 필요.")
    else:
        text = (f"Apps {mid} · {who} 주간 {wait['used_percent']}%(기준 85%)로 자동 재개 중지. "
                f"{_kst(wait['resets_at'])} 한국 시간 초기화 후 사용량과 맥 승인 확인 필요.")
    send = runpy.run_path(str(sender))['send']
    send(text, key, 'apps')
    sent.touch(mode=0o600)


def _approval_expiry(state, m):
    from uuid import UUID
    approval = str(UUID(m['approved_retry']['approval']))
    result = json.loads((state / 'mac-mailbox' / approval / 'result.json').read_bytes())
    if result['status'] != 'passed' or result['sourceSha256'] != m['approved_retry']['approvalSha']:
        return None
    return datetime.datetime.fromisoformat(result['approvedAt']).timestamp() + 86400


def _save(path, m, now):
    m['updated_at'] = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).replace(tzinfo=None).isoformat()
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf-8') as out:
        json.dump(m, out, ensure_ascii=False, indent=2)
    os.replace(out.name, path)


def reconcile(state, control, snapshot, now, sender):
    """Record a structured wait for approved retries before the scheduler decides to start a container.

    Missions waiting for a Mac result keep their own wait (and request id) untouched.
    """
    with (state / 'data/operator.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for path in sorted((state / 'data/missions').glob('MSN-*.json')):
            if path.is_symlink() or not re.fullmatch(r'MSN-\d{12}-[A-F0-9]{8}', path.stem):
                continue
            try:
                m = json.loads(path.read_bytes())
                if (not m.get('approved_retry') or m.get('status') != 'BLOCKED' or m.get('stop_requested')
                        or m.get('apps_mac_wait') or m.get('mission_id') != path.stem
                        or not str(m.get('source', '')).startswith('apps:')):
                    continue
                old = m.get('limit_wait') or {}
                reason = str(m.get('blocked_reason') or '')
                if not (old.get('reason_code') or '사용량 상한 또는 갱신 필요' in reason):
                    continue
                if old.get('auto_resume') is False:
                    notify_manual(control, path.stem, old, sender)
                    continue
                expires = _approval_expiry(state, m)
                if expires is None:
                    continue
                wait = None
                if old.get('reason_code') and now >= old.get('approval_expires_at', expires):
                    wait = expired(old, now)
                else:
                    try:
                        wait = waiting(snapshot, now, expires)
                    except (ValueError, TypeError, KeyError) as exc:
                        wait = None if old.get('reason_code') else recheck(now, expires, exc)
                if not wait:
                    continue      # keep the recorded wait; the scheduler checks the reset
                before = json.dumps(m, sort_keys=True)
                record(m, wait)
                if json.dumps(m, sort_keys=True) != before:
                    _save(path, m, now)
                notify_manual(control, path.stem, wait, sender)
            except (OSError, ValueError, TypeError, KeyError):
                continue


RENEWAL = re.compile(r"^맥 승인 갱신 대기 · .*?([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")


def renewal_text(mid, m, rid):
    step, budget = len(m.get('steps') or []), m.get('max_steps')
    return (f"🔑 Apps 미션 {mid}: 맥 사용 승인 24시간이 끝나 {step}단계에서 멈췄어요.\n"
            f"할 일: 디스코드 Apps 채널의 「맥 사용 결재」 카드(요청 {rid[:8]})에서 승인을 누르거나, "
            f"관리 화면 결재함의 같은 맥 사용 승인 건을 승인해 주세요. 카드는 맥이 켜져 있을 때 올라와요.\n"
            f"누르면: 이 앱의 맥 빌드·시험을 다시 24시간 허용하고, 2분 안에 같은 미션이 {step}단계부터 자동으로 이어져요"
            f"(현재 {budget}단계 예산, 최대 22단계·연속 3회 실패 시 중단). 원본 적용·배포·제출은 하지 않아요.\n"
            f"거절하거나 두면: 미션은 멈춘 채로 기다려요.")


def notify_renewals(state, control, sender):
    """Tell the owner once, in plain words, where to approve a renewed Mac-use approval and what follows."""
    if not sender:
        return
    for path in sorted((state / 'data/missions').glob('MSN-*.json')):
        try:
            if path.is_symlink() or not re.fullmatch(r'MSN-\d{12}-[A-F0-9]{8}', path.stem):
                continue
            m = json.loads(path.read_bytes())
            found = RENEWAL.match(str(m.get('blocked_reason') or ''))
            if (not found or not m.get('approved_retry') or m.get('status') != 'BLOCKED' or not m.get('apps_mac_wait')
                    or m.get('stop_requested') or m.get('mission_id') != path.stem):
                continue
            rid = found[1]
            folder = state / 'mac-mailbox' / rid
            request = json.loads((folder / 'request.json').read_bytes())
            if (request.get('stage') != 'setup' or request.get('mission') != path.stem
                    or (folder / 'result.json').exists() or (folder / 'superseded').exists()):
                continue
            sent = Path(control) / ('mac-renewal-' + rid)
            if sent.exists():
                continue
            runpy.run_path(str(sender))['send'](renewal_text(path.stem, m, rid), 'mac-renewal-' + rid, 'apps')
            sent.touch(mode=0o600)
        except (OSError, ValueError, TypeError, KeyError):
            continue
