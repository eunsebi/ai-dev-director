from types import SimpleNamespace

from agents.proposal_builder import generate_icon
from core.orchestrator import Orchestrator


def test_retry_needs_failed_approved_mac_test_and_prior_work():
    orch = SimpleNamespace(_load_json=lambda *_: {'base_worktree': '/prior'})
    trial = dict(status='failed', approvedAt='now', failed=2)
    assert Orchestrator._mac_retry(orch, 'run', {'mac_trial': trial})
    for change in [dict(status='timeout'), dict(approvedAt=None), dict(failed=0)]:
        assert not Orchestrator._mac_retry(orch, 'run', {'mac_trial': trial | change})
    assert not Orchestrator._mac_retry(orch, 'run', {})
    orch._load_json = lambda *_: {}
    assert not Orchestrator._mac_retry(orch, 'run', {'mac_trial': trial})


def test_icon_requires_order_scope_and_isolation(tmp_path):
    root = tmp_path / '.director_worktrees' / 'run'
    (root / 'scripts').mkdir(parents=True)
    (root / 'scripts/make_icon.py').write_text('raise AssertionError')
    changed = []
    order = SimpleNamespace(apps_trial=True, goal='make_icon.py', allowed_paths=['Tests/**'],
                            protected_paths=[], max_files_changed=3)
    generate_icon(root, order, changed)
    order.allowed_paths = ['Sources/**']
    order.goal = 'edit screens'
    generate_icon(root, order, changed)
    order.goal = 'make_icon.py'
    order.apps_trial = None
    generate_icon(root, order, changed)
    assert not changed
