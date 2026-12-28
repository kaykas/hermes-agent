import json
import logging

from tools.skills_tool import reset_skill_view_dedup, skill_view
from tools.skills_tool_dedup import record_missing_skill
from tools.terminal_heredoc_scratch_guard import reject_python_heredoc


def test_skill_view_resolver(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    for suffix in ('alpha', 'beta', 'gamma', 'delta', 'epsilon'):
        name = 'demo-' + suffix
        root = tmp_path / 'skills' / name
        (root / 'references').mkdir(parents=True)
        (root / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: Test.\n---\n# Demo')
        (root / 'references/real.md').write_text('fixture text')
    caplog.set_level(logging.INFO, logger='tools.skills_tool')
    reset_skill_view_dedup()
    try:
        for _ in range(2):
            miss = json.loads(skill_view('demo-alph', task_id='resolver'))
            assert not miss['success'] and miss['closest_matches'][0] == 'demo-alpha'
            assert len(miss['closest_matches']) <= 3
        result = json.loads(skill_view('demo-alpha', 'references/absent.md'))
        assert not result['success'] and 'references/real.md' in result['available_files']['references']
        assert json.loads(skill_view('demo-alpha', 'references/real.md'))['content'] == 'fixture text'
        assert sum('skill_view miss' in m and "'demo-alph'" in m for m in caplog.messages) == 2
        assert any('skill_view miss' in m and "'demo-alpha'" in m for m in caplog.messages)
    finally:
        reset_skill_view_dedup()


def test_blocked_probe_hint():
    reason = reject_python_heredoc('python3 - <<END\na=1\nb=2\nc=3\nd=4\nEND')
    assert reason and 'scratch-py.sh' in reason


def test_skill_view_resolver_ranking():
    names = ['repo-a', 'repo', 'repo-audit', 'rep', 'repo-b']
    assert record_missing_skill(None, 'repo', lambda: names) == ['repo', 'repo-a', 'repo-b']
    assert record_missing_skill(None, 'repz', lambda: ['rep', 'repzxyz', 'repzzz', 'repzqrs']) == ['repzzz', 'repzqrs', 'repzxyz']
    assert record_missing_skill(None, 'abcd', lambda: ['abxd', 'xabcdx']) == ['abxd', 'xabcdx']
