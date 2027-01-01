"""`kicad-waymark init` (waymark/cli.py): what it writes in a project, and what it leaves alone. No KiCad, no network."""
import json
import os
import sys
from pathlib import Path

import pytest

from waymark import __version__, cli

PIN = f'kicad-waymark=={__version__}'


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, 'kicad_cli_line', lambda: 'kicad-cli: 10.0.0')
    p = tmp_path / 'board'
    p.mkdir()
    return p


def init(p, *args):
    return cli.main(['init', str(p), '--runner', 'uvx', '--no-check', *args])


def snapshot(p):
    return {f.relative_to(p).as_posix(): f.read_bytes() for f in p.rglob('*') if f.is_file()}


def test_init_in_an_empty_project_and_again(proj, capsys):
    assert init(proj) == 0
    assert json.loads((proj / '.mcp.json').read_text()) == {'mcpServers': {'waymark': {'command': 'uvx', 'args': [PIN]}}}
    skill, link = proj / '.agents/skills/waymark/SKILL.md', proj / '.claude/skills/waymark'
    assert skill.read_bytes() == cli.SKILL.read_bytes()
    assert link.is_symlink() and not os.path.isabs(os.readlink(link)) and (link / 'SKILL.md').samefile(skill)
    assert not (proj / '.claude/settings.json').exists()         # permissions only when asked for
    before = snapshot(proj)
    capsys.readouterr()
    assert init(proj) == 0 and snapshot(proj) == before
    assert capsys.readouterr().out.count('already') == 3


def test_other_servers_and_this_ones_env_are_kept(proj):
    env = {'WAYMARK_PATH_MAP': '/Volumes/x=/home/x'}
    (proj / '.mcp.json').write_text(json.dumps({'mcpServers': {
        'other': {'command': 'x'}, 'waymark': {'command': '/old/python', 'args': ['-m', 'waymark.server'], 'env': env}}, 'more': 1}))
    assert init(proj) == 0
    assert json.loads((proj / '.mcp.json').read_text()) == {
        'mcpServers': {'other': {'command': 'x'}, 'waymark': {'command': 'uvx', 'args': [PIN], 'env': env}}, 'more': 1}


@pytest.mark.parametrize('text', ['{not json', '[]', '{"mcpServers": []}'])
def test_a_broken_mcp_json_is_refused_and_untouched(proj, text, capsys):
    (proj / '.mcp.json').write_text(text)
    assert init(proj) == 2 and 'run init again' in capsys.readouterr().err
    assert snapshot(proj) == {'.mcp.json': text.encode()}


def test_skill_updates_but_an_edited_one_is_left_alone(proj, tmp_path, monkeypatch, capsys):
    skill = proj / '.agents/skills/waymark/SKILL.md'
    assert init(proj) == 0
    newer = tmp_path / 'SKILL.md'
    newer.write_text('a newer version')
    monkeypatch.setattr(cli, 'SKILL', newer)
    assert init(proj) == 0 and skill.read_text() == 'a newer version'      # init's own copy: updated
    skill.write_text('my edits')
    newer.write_text('newer still')
    capsys.readouterr()
    assert init(proj) == 0 and skill.read_text() == 'my edits' and '--force' in capsys.readouterr().out
    assert init(proj, '--force') == 0 and skill.read_text() == 'newer still'


def test_claude_skills_already_linked_to_agents_skills(proj):
    (proj / '.agents/skills').mkdir(parents=True)
    (proj / '.claude').mkdir()
    (proj / '.claude/skills').symlink_to('../.agents/skills')
    assert init(proj) == 0
    assert not (proj / '.agents/skills/waymark').is_symlink()
    assert (proj / '.claude/skills/waymark/SKILL.md').read_bytes() == cli.SKILL.read_bytes()


def test_an_older_copied_skill_is_reported_not_removed(proj, capsys):
    old = proj / '.claude/skills/waymark/SKILL.md'
    old.parent.mkdir(parents=True)
    old.write_text('old copy')
    assert init(proj) == 0 and old.read_text() == 'old copy' and 'LEFT ALONE' in capsys.readouterr().out


def test_allow_reads_adds_only_read_only_tools(proj):
    f = proj / '.claude/settings.json'
    f.parent.mkdir()
    f.write_text('{"permissions": {"allow": ["Bash(ls)"], "deny": ["X"]}, "model": "m"}')
    assert init(proj, '--allow-reads') == 0
    d = json.loads(f.read_text())
    assert d['model'] == 'm' and d['permissions']['deny'] == ['X'] and d['permissions']['allow'][0] == 'Bash(ls)'
    allowed = {a.removeprefix('mcp__waymark__') for a in d['permissions']['allow'][1:]}
    assert allowed == set(cli.READ_TOOLS)
    assert not allowed & {'route_batch', 'commit_copper', 'rip_up', 'refill_zones', 'snapshot_to_disk'}
    from waymark.server import TOOL_MODULES
    assert allowed <= {t.name for m in TOOL_MODULES for t in m.TOOLS}


def test_runner_and_source(tmp_path):
    assert cli.pick_runner(lambda n: n) == 'uvx'
    assert cli.pick_runner(lambda n: n if n == 'pixi' else None) == 'pixi'
    with pytest.raises(cli.InitError, match='neither'):
        cli.pick_runner(lambda n: None)
    assert cli.server_command('pixi') == {'command': 'pixi', 'args': ['exec', '-s', 'uv', 'uvx', PIN]}
    assert cli.server_command('uvx', 'git+https://x/y')['args'] == ['--from', 'git+https://x/y', 'kicad-waymark']
    assert cli.server_command('uvx', str(tmp_path))['args'] == ['--with-editable', str(tmp_path), 'kicad-waymark']


def test_runner_env_starts_this_python(proj, capsys):
    assert cli.main(['init', str(proj), '--runner', 'env', '--no-check']) == 0
    assert json.loads((proj / '.mcp.json').read_text())['mcpServers']['waymark'] == {
        'command': sys.executable, 'args': ['-m', 'waymark.cli']}
    assert cli.main(['init', str(proj), '--runner', 'env', '--from', 'x.whl', '--no-check']) == 2
    assert '--from' in capsys.readouterr().err


def test_home_folder_is_refused(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    assert init(tmp_path) == 2 and 'home folder' in capsys.readouterr().err and not list(tmp_path.iterdir())


def test_check_server_answers_and_reports_a_failure(tmp_path, monkeypatch):
    monkeypatch.setenv('WAYMARK_RUN_ROOT', str(tmp_path / 'runs'))
    ok, text = cli.check_server({'command': sys.executable, 'args': ['-m', 'waymark.cli']}, tmp_path, timeout=60)
    assert ok and text == f'waymark {__version__} answers'
    ok, text = cli.check_server({'command': sys.executable, 'args': ['-c', 'raise SystemExit("broken on purpose")']}, tmp_path)
    assert not ok and 'broken on purpose' in text
    assert cli.check_server({'command': '/no/such/uvx', 'args': []}, tmp_path)[0] is False


def test_the_docs_and_examples_name_this_version():
    import re
    root = Path(__file__).resolve().parents[1]
    assert f'version = "{__version__}"' in (root / 'pyproject.toml').read_text()
    for f in ('docs/INSTALL.md', 'docs/REMOTE.md', 'examples/.mcp.json'):
        named = set(re.findall(r'kicad-waymark==([\w.]+)', (root / f).read_text()))
        assert named == {__version__}, f
