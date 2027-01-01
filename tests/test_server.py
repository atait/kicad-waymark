"""Unit tests on saved board strings: no KiCad needed (FakeLive, FakeDrc in conftest.py)."""
import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from waymark import CONTRACT
from waymark.boardtext import BoardText
from waymark.drc import KICAD_CLI, new_violations, run_refill_drc
from waymark.envelope import WaymarkError
from waymark.live import AsBusy, LiveBoard, busy_retry, guard_write, to_local

from conftest import DATA, STEM

TOOL_NAMES = ['board_status', 'get_selection', 'highlight', 'render', 'route_batch', 'check_copper', 'commit_copper',
              'rip_up', 'refill_zones', 'snapshot_to_disk', 'query', 'diagnose']
ENVELOPE_KEYS = ['contract', 'server', 'tool', 'ok', 'error', 'partial', 'summary', 'board', 'board_changed',
                 'changes', 'progress', 'truncated']
PROGRESS_KEYS = ['open_problems', 'start', 'best']


# The tests below were written against the JSON replies; brief (the default) has tests of its own.
OLD_DETAIL = {'board_status': 'full', 'route_batch': 'full', 'commit_copper': 'ids'}
ALL_SECTIONS = ['open', 'drc', 'rules', 'capabilities', 'routes']


def call(c, tool, **params):
    params.setdefault('board', c.board)
    if tool in OLD_DETAIL and params.pop('brief', False) is False:
        params.setdefault('detail', OLD_DETAIL[tool])
        if tool == 'board_status':
            params.setdefault('sections', ALL_SECTIONS)
    env, img = c.call(tool, params)
    json.dumps(env)                                       # always serialisable
    for k in ENVELOPE_KEYS:
        assert k in env, k
    assert env['ok'] == (env['error'] is None)
    assert env['contract'] == CONTRACT
    assert list(env['progress']) == PROGRESS_KEYS
    return env, img


# ---------------------------------------------------------------------------- envelope and errors
def test_unknown_parameter_is_bad_input(server):
    env, _ = call(server, 'board_status', bogus=1)
    assert env['error']['code'] == 'BAD_INPUT' and 'bogus' in env['error']['message']


def test_unknown_tool_is_bad_input(server):
    env, _ = call(server, 'route_trace')
    assert env['error']['code'] == 'BAD_INPUT'


def test_relative_board_is_bad_input(server):
    env, _ = call(server, 'board_status', board='boards/x.kicad_pcb')
    assert env['error']['code'] == 'BAD_INPUT'


def test_wrong_board(server, tmp_path):
    env, _ = call(server, 'board_status', board=str(tmp_path / 'other.kicad_pcb'))
    assert env['error']['code'] == 'WRONG_BOARD'
    assert env['error']['details']['open_board'] == server.board


def test_path_map():
    """WAYMARK_PATH_MAP: whole folder names, the longest match, anything else unchanged."""
    m = '/Volumes/devbox=/home/me, /Volumes/devbox/big = /data/big'
    assert str(to_local('/Volumes/devbox/p/b.kicad_pcb', m)) == '/home/me/p/b.kicad_pcb'
    assert str(to_local('/Volumes/devbox/big/b.kicad_pcb', m)) == '/data/big/b.kicad_pcb'
    assert str(to_local('/Volumes/devbox', m)) == '/home/me'
    assert str(to_local('/Volumes/devbox2/b.kicad_pcb', m)) == '/Volumes/devbox2/b.kicad_pcb'
    assert str(to_local('/x/b.kicad_pcb', '')) == '/x/b.kicad_pcb'
    for bad in ('/Volumes/devbox', '/a=', 'a=/b', '=/b'):
        with pytest.raises(WaymarkError, match='WAYMARK_PATH_MAP'):
            to_local('/x/b.kicad_pcb', bad)


def test_open_board_on_another_computer(server, monkeypatch):
    """KiCad names the board by its own machine's path; LiveBoard gives this machine's, and `board` may be either."""
    here = Path(server.board)
    doc = SimpleNamespace(project=SimpleNamespace(path='/Volumes/devbox/proj'), board_filename=here.name)
    live = LiveBoard()
    monkeypatch.setattr(live, '_call', lambda fn: fn(SimpleNamespace(document=doc)))
    monkeypatch.setattr(server.live, 'doc_path', live.doc_path)
    theirs = f'/Volumes/devbox/proj/{here.name}'
    for asked in (theirs, server.board):                      # unmapped: refused, whichever path is asked for
        env, _ = server.call('board_status', {'board': asked})
        assert env['error']['code'] == 'NO_BOARD' and 'WAYMARK_PATH_MAP' in env['error']['message']
        assert env['error']['details']['open_board'] == theirs
    monkeypatch.setenv('WAYMARK_PATH_MAP', f'/Volumes/devbox/proj={here.parent}')
    for asked in (theirs, server.board):
        env, _ = server.call('board_status', {'board': asked, 'sections': ['rules']})
        assert env['ok'] and env['board'] == server.board
        assert any(r.startswith('Power:') for r in env['rules'])       # the .kicad_pro was read


def test_board_without_its_files_is_refused(server):
    """A missing .kicad_pro alone is a board with no project; with the board file missing too, we can't see it."""
    board = Path(server.board)
    board.with_suffix('.kicad_pro').unlink()
    assert server.call('board_status', {'board': server.board})[0]['ok']
    board.unlink()
    env, _ = server.call('board_status', {'board': server.board})
    assert env['error']['code'] == 'NO_BOARD' and 'save it once' in env['error']['message']


def test_no_board(server):
    server.live.reachable = False
    env, _ = call(server, 'render')
    assert env['error']['code'] == 'NO_BOARD' and env['progress']['open_problems'] is None


def test_internal_error_never_raises(server, monkeypatch):
    monkeypatch.setattr(server.tools['render'], 'handler', lambda ctx: 1 / 0)
    env, _ = call(server, 'render')
    assert env['error']['code'] == 'INTERNAL' and env['error']['details']['trace_id']
    assert 'ZeroDivisionError' in (server.run.dir / 'errors.log').read_text()


# ---------------------------------------------------------------------------- board_status
def test_board_status_maps_unconnected_to_pads(server):
    env, img = call(server, 'board_status')
    assert img is None and env['ok']
    u = env['unconnected']
    assert len(u) == 6
    pairs = {(e['net'], e['from']['pad'], e['to']['pad']) for e in u}
    assert ('/DIS', 'U1.7', 'R2.1') in pairs and ('/CC1', 'J1.A5', 'R5.1') in pairs
    assert all(e['from']['layers'] == ['F.Cu'] for e in u)
    assert env['open_problems'] == {'now': 6, 'unconnected': 6, 'new_drc_errors': 0, 'start': 6, 'best': 6}
    dis = next(r for r in env['by_net'] if r['net'] == '/DIS')
    assert dis['open'] == 2 and dis['done'] == 0 and dis['width'] == 0.2 and dis['via'] == [0.6, 0.3]
    assert env['rules']['board']['edge'] is not None and env['rules']['netclasses'][0]['name'] == 'Default'
    assert env['capabilities']['engine'].startswith('octiroute ')
    assert env['capabilities']['mask_apertures'] == 'board-level F.Mask/B.Mask shapes are obstacles'
    assert env['routes'] == [] and env['kicad'] == 'KiCad 10.0.7 (fake) at fake'
    assert env['drc_seconds'] == 1.5 and env['drc_reused_from_call'] is None
    assert env['progress'] == {'open_problems': 6, 'start': 6, 'best': 6}


def test_board_status_reuses_drc_while_board_unchanged(server):
    call(server, 'board_status')
    env, _ = call(server, 'board_status')
    assert env['drc_seconds'] == 0 and env['drc_reused_from_call'] == 1
    assert server.drc_runner.calls == 1
    assert 'reused from call 1' in env['summary']


def test_board_status_nets_filter_and_full(server):
    env, _ = call(server, 'board_status', nets=['/DIS'])
    assert {e['net'] for e in env['unconnected']} == {'/DIS'} and [r['net'] for r in env['by_net']] == ['/DIS']
    env, _ = call(server, 'board_status', detail='full')
    assert 'drc_problems' in env and len(env['by_net']) >= 5
    env, _ = call(server, 'board_status', nets=['/NOPE'])
    assert env['error']['code'] == 'BAD_INPUT'


def test_new_drc_against_baseline(server, drc_result):
    call(server, 'board_status')                           # baseline: lib_footprint_mismatch only
    server.live.text += ' '                                # a new fingerprint, so a fresh DRC
    extra = {'type': 'clearance', 'severity': 'error', 'description': "Clearance violation (netclass 'Default' "
             'clearance 0.2000 mm; actual 0.1500 mm)', 'items': [
                 {'description': 'Pad 7 [/DIS] of U1 on F.Cu', 'pos': {'x': 120.475, 'y': 109.365},
                  'uuid': drc_result['unconnected_items'][3]['items'][0]['uuid']}]}
    server.drc_runner.result['violations'].append(extra)
    env, _ = call(server, 'board_status')
    assert env['open_problems']['new_drc_errors'] == 1 and env['open_problems']['now'] == 7
    p = env['new_drc'][0]
    assert p['kind'] == 'clearance' and p['new'] and p['clearance'] == 0.2 and p['distance'] == 0.15
    assert p['items'][0]['kind'] == 'pad' and p['items'][0]['ref'].startswith('U1.') and p['layer'] == 'F.Cu'
    assert env['open_problems']['best'] == 6 and env['progress'] == {'open_problems': 7, 'start': 6, 'best': 6}


def test_new_violation_rules():
    v = lambda t, sev='error', d='x', uu=None: {'type': t, 'severity': sev, 'description': d,
                                               'items': [{'description': d, 'pos': {'x': 1, 'y': 2}, 'uuid': uu}]}
    base = {'violations': [v('shorting_items')]}
    now = {'violations': [v('clearance'), v('lib_footprint_mismatch'), v('solder_mask_bridge'),
                          v('solder_mask_bridge', d='y', uu='mine'), v('starved_thermal', 'warning')]}
    got = [x['type'] for x in new_violations(now, base, created_uuids={'mine'})]
    # F18 pairing hides the re-filed clearance; lib_footprint excluded; one bridge is on our copper
    assert got == ['solder_mask_bridge', 'starved_thermal']


# ---------------------------------------------------------------------------- board changes (§4.9)
def test_board_changed_reports_by_net(server):
    call(server, 'board_status')
    text = server.live.text
    # a human edit: move R5, add a /CC1 track
    text = re.sub(r'(\(property "Reference" "R5")', r'\1', text)
    m = re.search(r'\(footprint "[^"]*"\s*\(layer "F.Cu"\)\s*\(uuid "[^"]*"\)\s*\(at ([\d.]+) ([\d.]+)', text)
    assert m
    seg = ('\t(segment (start 106.48 109.5) (end 110 107.325) (width 0.2) (layer "F.Cu") (net "/CC1") '
           '(uuid "aaaaaaaa-0000-0000-0000-000000000001"))\n')
    text = text[:m.start(1)] + str(float(m.group(1)) + 1) + text[m.end(1):]
    text = text.rstrip()[:-1] + seg + ')\n'
    server.live.text = text
    env, _ = call(server, 'render', image=False)
    assert env['board_changed'] is True
    assert env['changes']['by_net']['/CC1'] == {'tracks': [1, 0], 'vias': [0, 0]}
    assert len(env['changes']['footprints_moved']) == 1
    env, _ = call(server, 'render', image=False)
    assert env['board_changed'] is False and env['changes'] is None


def test_boardtext_index():
    idx = BoardText((DATA / f'{STEM}.kicad_pcb').read_text())
    assert idx.copper == ['F.Cu', 'B.Cu']
    assert len(idx.pads) == 38 and len(idx.tracks) == 29 and len(idx.vias) == 17
    assert idx.pad_name(idx.find_pads('U1.7')[0]) == 'U1.7'
    sh = idx.find_pads('J1.SH')
    assert len(sh) == 4 and idx.pad_name(sh[0]).startswith('J1.SH@')
    assert idx.find_pads(f"J1.SH@{sh[1]['x']},{sh[1]['y']}") == [sh[1]]
    assert idx.locked_count() >= 0


# ---------------------------------------------------------------------------- render
def test_render_whole_board_and_pane(server):
    env, img = call(server, 'render')
    assert env['ok'] and img is None and Path(env['png_path']).exists() and 'image: true' in env['summary']
    env, img = call(server, 'render', image=True)
    assert env['ok'] and img and Path(img).exists() and env['png_path'] == img
    assert max(env['size_px']) <= 1000 and env['overlay'] == 'none' and env['pane_updated']
    root = server.run_root
    assert (root / 'pane.png').read_bytes() == Path(img).read_bytes()
    assert 'waymarkPane' in (root / 'pane.js').read_text() and (root / 'pane.html').exists()
    assert env['ratsnest'] == 0                            # no DRC yet
    call(server, 'board_status')
    env, _ = call(server, 'render', image=False)
    assert env['ratsnest'] == 6


def test_render_region_around_layers(server):
    env, img = call(server, 'render', region={'around': 'U1.7', 'margin': 2}, layers=['F.Cu'], nets=['/DIS'])
    assert env['ok'] and env['region'] == {'x1': 118.475, 'y1': 107.365, 'x2': 122.475, 'y2': 111.365}
    assert env['layers'] == ['F.Cu']
    env, img = call(server, 'render', region={'x1': 120, 'y1': 110, 'x2': 110, 'y2': 100}, image=False)
    assert env['ok'] and img is None and env['region'] == {'x1': 110, 'y1': 100, 'x2': 120, 'y2': 110}


@pytest.mark.parametrize('params', [
    {'region': {'x1': 1, 'y1': 1, 'x2': 1, 'y2': 5}},
    {'region': {'around': 'Q99.1'}},
    {'layers': ['In7.Cu']},
    {'nets': ['/NOPE']},
    {'region': {'x1': 1, 'y1': 1}},
])
def test_render_bad_input(server, params):
    env, _ = call(server, 'render', **params)
    assert env['error']['code'] == 'BAD_INPUT'


# ---------------------------------------------------------------------------- highlight
def test_highlight_next_call_cleared_at_next_call(server):
    env, _ = call(server, 'highlight', items=['U1.7', 'R2.1'])
    assert env['ok'] and env['selected'] == 2 and env['hold'] == 'next_call'
    assert [i['ref'] for i in env['items']] == ['U1.7', 'R2.1'] and env['replaced_human_selection'] is False
    assert len(server.live.selection) == 2
    call(server, 'render', image=False)
    assert server.live.selection == []


def test_highlight_keeps_what_the_human_selected_since(server):
    call(server, 'highlight', items=['U1.7'])
    server.live.selection.append('human-item')
    call(server, 'render', image=False)
    assert server.live.selection == ['human-item']


def test_highlight_hold_call(server):
    env, _ = call(server, 'highlight', items=['U1.7'], hold='call', seconds=2)
    assert env['ok'] and server.live.selection == [] and 'for 2 s' in env['summary']
    assert server.own_highlight is None


def test_highlight_replaces_human_selection(server):
    server.live.selection = ['human-item']
    env, _ = call(server, 'highlight', items=['U1.7'])
    assert env['replaced_human_selection'] is True and 'human-item' not in server.live.selection


def test_highlight_region(server):
    env, _ = call(server, 'highlight', region={'x1': 119, 'y1': 108.5, 'x2': 122, 'y2': 110.2, 'layers': ['F.Cu']})
    refs = {i['ref'] for i in env['items']}
    assert 'U1.7' in refs and env['selected'] == len(env['items'])
    env, _ = call(server, 'highlight', region={'x1': 101, 'y1': 118, 'x2': 102, 'y2': 119})
    assert env['ok'] and env['selected'] == 0


@pytest.mark.parametrize('params,code', [
    ({'items': ['Q9.1']}, 'BAD_INPUT'),
    ({'items': ['r3']}, 'UNKNOWN_ROUTE'),
    ({}, 'BAD_INPUT'),
    ({'items': ['U1.7'], 'region': {'x1': 0, 'y1': 0, 'x2': 1, 'y2': 1}}, 'BAD_INPUT'),
    ({'items': ['U1.7'], 'seconds': 2}, 'BAD_INPUT'),
    ({'items': ['U1.7'], 'hold': 'call', 'seconds': 11}, 'BAD_INPUT'),
])
def test_highlight_bad_input(server, params, code):
    env, _ = call(server, 'highlight', **params)
    assert env['error']['code'] == code


def test_highlight_editor_busy(server):
    server.live.busy = 3                                   # every retry answers AS_BUSY
    env, _ = call(server, 'highlight', items=['U1.7'])
    assert env['error']['code'] == 'EDITOR_BUSY' and env['error']['retry_after_s'] == 5
    assert server.live.log.count('get_selection') == 3
    server.live.busy = 2                                   # busy twice, then idle: the retry succeeds
    env, _ = call(server, 'highlight', items=['U1.7'])
    assert env['ok']


def test_highlight_not_cleared_when_busy_is_reported(server):
    call(server, 'highlight', items=['U1.7'])
    server.live.busy = 3
    env, _ = call(server, 'render', image=False)
    assert env['ok'] and 'could not be removed' in env['summary'] and server.own_highlight
    env, _ = call(server, 'render', image=False)          # idle again: removed at the next call
    assert server.live.selection == [] and server.own_highlight is None


def test_highlight_left_by_a_previous_server_is_removed(server, project, drc_result, tmp_path):
    from waymark.server import Waymark
    from conftest import FakeDrc
    call(server, 'highlight', items=['U1.7'])
    live = server.live                                     # the same KiCad, a new server process
    c2 = Waymark(live=live, run_root=server.run_root, drc_runner=FakeDrc(drc_result), frozen=[], sleep=lambda s: None)
    c2.board = server.board
    call(c2, 'render', image=False)
    assert live.selection == []


def test_busy_retry_counts():
    n = []

    def f():
        n.append(1)
        raise AsBusy()
    with pytest.raises(WaymarkError) as e:
        busy_retry(f, sleep=lambda s: None)
    assert e.value.code == 'EDITOR_BUSY' and len(n) == 3


# ---------------------------------------------------------------------------- snapshot_to_disk, never write in the project
def test_snapshot_to_dir_and_file(server, tmp_path):
    env, _ = call(server, 'snapshot_to_disk', path=str(tmp_path / 'snap'))
    f = env['files']
    assert env['ok'] and Path(f['pcb']).read_text() == server.live.text and Path(f['pro']).exists() and f['dru'] is None
    assert len(env['fingerprint']) == 64
    env, _ = call(server, 'snapshot_to_disk', path=str(tmp_path / 'snap2' / 'mine.kicad_pcb'))
    assert env['files']['pcb'].endswith('mine.kicad_pcb') and env['files']['pro'].endswith('mine.kicad_pro')


@pytest.mark.parametrize('rel', ['.', 'sub', 'x.kicad_pcb'])
def test_snapshot_refuses_project_folder(server, project, rel):
    env, _ = call(server, 'snapshot_to_disk', path=str(project.parent / rel))
    assert env['error']['code'] == 'BAD_INPUT' and 'project folder' in env['error']['message']


def test_snapshot_relative_path(server):
    env, _ = call(server, 'snapshot_to_disk', path='snap')
    assert env['error']['code'] == 'BAD_INPUT'


def test_guard_write(tmp_path):
    guard_write(tmp_path / 'b', tmp_path / 'a')
    with pytest.raises(WaymarkError):
        guard_write(tmp_path / 'a' / 'x', tmp_path / 'a')


def test_no_tool_writes_into_the_project_folder(server, project):
    before = {p: p.stat().st_mtime_ns for p in project.parent.rglob('*')}
    call(server, 'board_status')
    call(server, 'board_status', detail='full')
    call(server, 'render')
    call(server, 'highlight', items=['U1.7'])
    call(server, 'snapshot_to_disk', path=str(project.parent.parent / 'snap'))
    after = {p: p.stat().st_mtime_ns for p in project.parent.rglob('*')}
    assert before == after


def test_run_root_inside_project_is_refused(project, drc_result):
    from waymark.server import Waymark
    from conftest import FakeDrc, FakeLive
    c = Waymark(live=FakeLive(project, project.read_text()), run_root=project.parent / 'runs',
              drc_runner=FakeDrc(drc_result), frozen=[])
    env, _ = c.call('board_status', {'board': str(project)})
    assert env['error']['code'] == 'INTERNAL' and 'WAYMARK_RUN_ROOT' in env['error']['message']


def test_no_save_anywhere():
    """Static guard: no server code calls KiCad's save/revert or saves from kicad-cli. The live board is refilled in
    one place only (LiveBoard.refill_zones), reached through edit.refill: the refill_zones tool."""
    root = Path(__file__).parents[1] / 'waymark'
    src = '\n'.join(p.read_text() for p in root.rglob('*.py'))
    for bad in ('.save(', 'save_as(', '.revert('):
        assert bad not in src, bad
    # kicad-cli keeps the refilled board in one place only, and only for a copy that carries Waymark's marker
    drc_src = (root / 'drc.py').read_text()
    assert src.count('--save-board') == 1 and 'if is_scratch(pcb):\n        cmd.insert(-1, KEEP_REFILL)' in drc_src
    assert src.count('.refill_zones(block=True') == 1 and 'b.refill_zones(block=True' in (root / 'live.py').read_text()
    callers = [p.name for p in root.rglob('*.py') if 'live.refill_zones()' in p.read_text()]
    assert callers == ['edit.py']


# ---------------------------------------------------------------------------- truncation
def test_truncation_flag(server):
    from waymark.tools import select
    old = select.MAX_ITEMS
    select.MAX_ITEMS = 3
    try:
        env, _ = call(server, 'highlight', region={'x1': 100, 'y1': 100, 'x2': 130, 'y2': 120})
    finally:
        select.MAX_ITEMS = old
    assert env['truncated'] is True and env['selected'] == 3


# ---------------------------------------------------------------------------- the published tool list
def test_agent_text_within_limits(tmp_path):
    """Tool descriptions, their schemas and the server instructions together stay under 15 KB, and the
    instructions within the 4096 characters Claude Code passes on whole."""
    from waymark.server import Waymark, instructions

    class Dead:
        pass
    tools = Waymark(live=Dead(), run_root=tmp_path).mcp_tools()
    text = instructions()
    total = len(json.dumps(tools, separators=(',', ':')).encode()) + len(text.encode())
    assert total < 15 * 1024, total
    assert len(text) <= 4096, len(text)


def test_instructions_reach_the_client(server):
    """The MCP initialize result carries the instructions, so every client gets them (§6)."""
    import anyio
    from mcp import Client
    from waymark.server import build_server, instructions
    mcp_server, _ = build_server(server)

    async def go():
        async with Client(mcp_server) as client:
            assert client.instructions == instructions()
            assert 'refill_zones' in instructions() and 'Example' in instructions()
    anyio.run(go)


def test_every_schema_is_strict(tmp_path):
    from waymark.server import Waymark

    class Dead:
        pass
    for t in Waymark(live=Dead(), run_root=tmp_path).mcp_tools():
        s = t['inputSchema']
        assert s['additionalProperties'] is False, t['name']
        assert 'board' in s['required'], t['name']


# ---------------------------------------------------------------------------- the real DRC (kicad-cli), if present
@pytest.mark.skipif(not Path(KICAD_CLI).exists(), reason='kicad-cli not installed')
def test_real_refill_drc_on_fixture(tmp_path):
    for ext in ('.kicad_pcb', '.kicad_pro'):
        shutil.copyfile(DATA / f'{STEM}{ext}', tmp_path / f'{STEM}{ext}')
    before = (tmp_path / f'{STEM}.kicad_pcb').read_bytes()
    res, secs = run_refill_drc(tmp_path / f'{STEM}.kicad_pcb', tmp_path / 'out' / 'drc.json')
    assert len(res['unconnected_items']) == 6 and secs < 60
    assert (tmp_path / f'{STEM}.kicad_pcb').read_bytes() == before      # not Waymark's copy: left as it was


@pytest.mark.skipif(not Path(KICAD_CLI).exists(), reason='kicad-cli not installed')
def test_real_refill_drc_keeps_the_fills_only_in_a_scratch_copy(tmp_path):
    from waymark.live import materialize
    proj, scratch = tmp_path / 'proj', tmp_path / 'scratch'
    proj.mkdir()
    for ext in ('.kicad_pcb', '.kicad_pro'):
        shutil.copyfile(DATA / f'{STEM}{ext}', proj / f'{STEM}{ext}')
    before = (proj / f'{STEM}.kicad_pcb').read_bytes()
    files = materialize(before.decode(), proj / f'{STEM}.kicad_pcb', scratch)
    res, _ = run_refill_drc(files['pcb'], scratch / 'drc.json')
    assert len(res['unconnected_items']) == 6
    assert (proj / f'{STEM}.kicad_pcb').read_bytes() == before          # the project's file is never written
    assert BoardText(Path(files['pcb']).read_text()).by_uuid.keys() >= BoardText(before.decode()).by_uuid.keys()


# ---------------------------------------------------------------------------- the MCP wiring, in-process
def test_mcp_wire_shapes(server):
    """tools/list and tools/call through the SDK: envelope as structured content and as JSON text, image beside."""
    import anyio
    from mcp import Client
    from waymark.server import build_server
    mcp_server, _ = build_server(server)

    async def go():
        async with Client(mcp_server) as client:
            tools = await client.list_tools()
            assert sorted(t.name for t in tools.tools) == sorted(TOOL_NAMES)
            assert all(t.input_schema['additionalProperties'] is False for t in tools.tools)
            r = await client.call_tool('render', {'board': server.board, 'image': True})
            kinds = [c.type for c in r.content]
            assert kinds == ['text', 'image'] and r.content[1].mime_type == 'image/png'
            assert json.loads(r.content[0].text) == r.structured_content and r.is_error is False
            r = await client.call_tool('render', {'board': server.board, 'bogus': 1})
            assert r.is_error is True and r.structured_content['error']['code'] == 'BAD_INPUT'
    anyio.run(go)


def test_live_string_fixture_indexes_like_the_saved_file():
    """The live string (get_as_string, compact format, S1.1) indexes the same as the saved file."""
    live = BoardText((DATA / 'live_L2.kicad_pcb').read_text())
    saved = BoardText((DATA / f'{STEM}.kicad_pcb').read_text())
    assert set(live.by_uuid) == set(saved.by_uuid)
    assert [(p['ref'], p['x'], p['y'], p['net']) for p in live.pads] == \
        [(p['ref'], p['x'], p['y'], p['net']) for p in saved.pads]
    assert live.diff(saved) == {'by_net': {}, 'footprints_moved': [], 'detached': []}


# ---------------------------------------------------------------------------- the human's selection
def _uuid_of_pad(server, ref):
    from waymark.boardtext import BoardText
    return BoardText(server.live.text).find_pads(ref)[0]['uuid']


def test_highlight_gives_back_the_human_selection_at_the_next_call(server):
    mine = _uuid_of_pad(server, 'R2.1')
    server.live.selection = [mine, 'human-graphic']
    env, _ = call(server, 'highlight', items=['U1.7'])
    assert env['replaced_human_selection'] and env['human_selection_saved'] == 2
    assert server.live.selection == [_uuid_of_pad(server, 'U1.7')]
    env, _ = call(server, 'render', image=False)
    assert sorted(server.live.selection) == sorted([mine, 'human-graphic'])
    assert 'gave back your selection (2 items)' in env['summary'] and server.own_highlight is None


def test_highlight_hold_call_gives_back_the_selection_before_replying(server):
    server.live.selection = ['human-graphic']
    env, _ = call(server, 'highlight', items=['U1.7'], hold='call', seconds=1)
    assert server.live.selection == ['human-graphic'] and 'gave back your selection' in env['summary']


def test_highlight_does_not_restore_over_a_new_human_selection(server):
    server.live.selection = ['old-human']
    call(server, 'highlight', items=['U1.7'])
    server.live.selection.append('new-human')             # the human clicked something else meanwhile
    env, _ = call(server, 'render', image=False)
    assert server.live.selection == ['new-human'] and 'gave back' not in env['summary']


def test_highlight_does_not_restore_after_the_human_cleared_it(server):
    server.live.selection = ['old-human']
    call(server, 'highlight', items=['U1.7'])
    server.live.selection = []                              # Esc, or arming a tool, drops the selection
    call(server, 'render', image=False)
    assert server.live.selection == []


def test_get_selection_maps_items_to_references(server):
    from waymark.boardtext import BoardText
    idx = BoardText(server.live.text)
    track = next(iter(idx.tracks.values()), None)
    pads = [_uuid_of_pad(server, 'U1.7'), _uuid_of_pad(server, 'R2.1')]
    server.live.selection = pads + ([track['uuid']] if track else []) + ['some-graphic']
    env, _ = call(server, 'get_selection')
    assert env['ok'] and env['count'] == len(server.live.selection)
    assert env['pads'] == ['U1.7', 'R2.1'] and env['other'] == ['some-graphic']
    p = env['items'][0]
    assert p['kind'] == 'pad' and p['ref'] == 'U1.7' and p['net'] and p['layers']
    if track:
        t = next(e for e in env['items'] if e['kind'] == 'track')
        assert t['uuid'] == track['uuid'] and t['layer'] == track['layer'] and t['net'] == track['net']
    assert server.live.selection == pads + ([track['uuid']] if track else []) + ['some-graphic']   # read-only
    server.live.selection = []
    env, _ = call(server, 'get_selection')
    assert env['count'] == 0 and env['summary'] == 'nothing is selected in KiCad'


def test_get_selection_sees_the_human_selection_not_waymarks_highlight(server):
    server.live.selection = [_uuid_of_pad(server, 'R2.1')]
    call(server, 'highlight', items=['U1.7'])
    env, _ = call(server, 'get_selection')
    assert env['pads'] == ['R2.1']


# ---------------------------------------------------------------------------- detail brief
def test_board_status_brief_is_the_default_one_line_per_connection(server):
    env, _ = call(server, 'board_status', brief=True)
    assert env['detail'] == 'brief' and env['sections'] == ['open', 'drc']
    for k in ('unconnected', 'by_net', 'rules', 'capabilities', 'routes', 'nets'):
        assert k not in env                               # rules and capabilities only when asked; JSON in full
    assert len(env['open']) == env['open_problems']['unconnected'] == 6 and env['open_summarised'] is False
    assert all(isinstance(x, str) for x in env['open'] + env['drc'])
    assert any(x.startswith('/LED_A: R3.2 (') and '-> D1.2 (' in x for x in env['open'])
    full, _ = call(server, 'board_status', detail='full')
    assert len(json.dumps(env)) < len(json.dumps(full)) / 2
    one, _ = call(server, 'board_status', brief=True, nets=['/DIS'])
    assert len(one['open']) == 2
    more, _ = call(server, 'board_status', brief=True, sections=['rules', 'capabilities', 'routes'])
    assert 'open' not in more and 'drc' not in more and any(x.startswith('Default: width ') for x in more['rules'])
    assert more['capabilities']['shove'] is False and more['routes'] == []


def test_board_status_summarises_a_long_open_list_by_net(server, monkeypatch):
    import waymark.tools.read as R
    monkeypatch.setattr(R, 'OPEN_LINES', 3)
    env, _ = call(server, 'board_status', brief=True)
    assert env['open_summarised'] and 'open' not in env and 'summarised by net' in env['summary']
    assert any(x.startswith('/DIS [Default]: 2 open, 0 done; shortest ') for x in env['nets'])
    env, _ = call(server, 'board_status', brief=True, nets=['/DIS', '/CC1', '/CC2', '/LED_A'])
    assert len(env['open']) == 5 and not env['open_summarised']        # a nets filter lists every connection


def test_board_status_drc_is_a_difference_against_the_session_start(server, drc_result):
    pad = drc_result['unconnected_items'][3]['items'][0]
    server.drc_runner.result['violations'].append({'type': 'silk_overlap', 'severity': 'warning',
                                                   'description': 'Silkscreen overlap', 'items': [pad]})
    call(server, 'board_status')                           # the baseline: one silk warning
    server.live.text += ' '
    silk = [{'type': 'silk_over_copper', 'severity': 'warning', 'description': f'Silkscreen clipped {k}',
             'items': [dict(pad, pos={'x': 100 + k, 'y': 100})]} for k in range(12)]
    clr = {'type': 'clearance', 'severity': 'error', 'description': "Clearance violation (netclass 'Default' "
           'clearance 0.2000 mm; actual 0.1500 mm)', 'items': [pad]}
    server.drc_runner.result['violations'] += silk + [clr]
    env, _ = call(server, 'board_status', brief=True)
    lines = env['drc']
    assert lines[0].startswith('NEW clearance (error) at (') and len(lines) == 3
    assert lines[1] == 'new, not routing: 12 (silk_over_copper 12 warnings)'
    assert lines[2] == 'unchanged since the session start: 1 (silk_overlap 1 warning)'
    assert '1 new routing DRC errors' in env['summary'] and '12 other new DRC items' in env['summary']
    assert env['open_problems']['new_drc_errors'] == 1


# ---------------------------------------------------------------------------- moved parts and starved thermals
def test_moved_part_reports_detached_copper(server):
    """A part moved with copper on its pads (through Konnect, or by hand): the reply lists what it left behind."""
    call(server, 'board_status')
    old = BoardText(server.live.text)
    ends = {}
    for t in old.tracks.values():
        for x, y in ((t['x1'], t['y1']), (t['x2'], t['y2'])):
            for p in old.pads:
                if p['net'] == t['net'] and t['layer'] in p['layers'] and BoardText._on_pad(p, x, y, [t['layer']]):
                    ends.setdefault(p['footprint'], set()).add(t['uuid'])
    ref, uuids = max(ends.items(), key=lambda kv: len(kv[1]))
    text = server.live.text
    i = text.index(f'(property "Reference" "{ref}"')
    start = text.rindex('(footprint ', 0, i)
    m = re.compile(r'\(at ([-\d.]+) ([-\d.]+)').search(text, start)
    server.live.text = text[:m.start(1)] + str(float(m.group(1)) + 40) + text[m.end(1):]
    env, _ = call(server, 'render', image=False)
    ch = env['changes']
    assert ch['footprints_moved'] == [ref]
    assert {u for d in ch['detached'] for u in d['items']} == uuids
    assert all(d['pad'].startswith(ref + '.') for d in ch['detached'])
    assert 'no longer reach' in env['summary']
    env, _ = call(server, 'render', image=False)
    assert env['changes'] is None


def test_starved_thermal_problem_has_a_hint():
    from waymark.drc import problem
    v = {'type': 'starved_thermal', 'severity': 'error',
         'description': 'Thermal relief connection to zone incomplete (layer B.Cu; zone min spoke count 2; actual 1)',
         'items': [{'description': 'Zone [GND] on F.Cu and B.Cu, priority 0', 'pos': {'x': -8.89, 'y': -37.39}, 'uuid': 'z'},
                   {'description': 'PTH pad 6 [GND] of J2', 'pos': {'x': 13.45, 'y': -25.77}, 'uuid': 'p'}]}
    p = problem(v, None, True)
    assert p['at'] == {'x': 13.45, 'y': -25.77}                 # the pad, not the zone's anchor
    assert 'keeps 1 of the 2 thermal spokes' in p['hint'] and "zone's pad connection" in p['hint']
    assert problem(dict(v, type='clearance'), None, True)['hint'] is None
