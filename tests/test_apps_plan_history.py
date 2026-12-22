import json
import hashlib
from agents.claude_head import ClaudeHead
from core.mission import _release_plan_inputs


def test_long_release_plan_preserves_recent_evidence_and_deadline(tmp_path):
    head = object.__new__(ClaudeHead)
    head.timeout, head.no_progress_timeout = 300, 180
    history = [dict(step=i, goal='가' * 4500, result={'final_state': 'FAIL'}) for i in range(11)]
    icon = tmp_path / 'Sources/InstallApp/Assets.xcassets/AppIcon.appiconset/AppIcon.png'
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b'icon')
    planner, steps, context = _release_plan_inputs(head, history, {}, tmp_path)
    assert planner.no_progress_timeout == planner.timeout == 300
    assert head.no_progress_timeout == 180
    assert steps[-2:] == history[-2:] and len(json.dumps(steps, ensure_ascii=False)) < 32000
    assert context['director_icon'] == {'sha256': hashlib.sha256(b'icon').hexdigest(), 'bytes': 4}
    icon.unlink()
    icon.symlink_to(tmp_path / 'other')
    (tmp_path / 'other').write_text('private')
    assert 'director_icon' not in _release_plan_inputs(head, history, {}, tmp_path)[2]
    assert _release_plan_inputs(head, history[:1], {}, tmp_path) == (head, history[:1], {})
