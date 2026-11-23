"""Unit tests of the writing tools on saved board strings (FakeLive, no KiCad): check_copper, commit_copper,
rip_up. The tests marked drc run kicad-cli's real refill DRC on the temp copies (skipped without kicad-cli)."""
import json
import os
import re

import pytest

from waymark.boardtext import BoardText
from waymark.copper import insert_copper, remove_uuids, top_level_spans
from waymark.drc import KICAD_CLI, run_refill_drc
from waymark.tools.edit import BLOCKER_KEYS, REFUSAL_KEYS

from conftest import DATA, STEM
from test_server import call


def T(x1, y1, x2, y2, layer='F.Cu', w=0.2):
    return {'layer': layer, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'width': w}


# /LED_A R3.2 -> D1.2 under the gap on B.Cu: 5 tracks, 2 vias (octiroute's plan with two layered waypoints)
LED_A = {'net': '/LED_A',
         'tracks': [T(114.825, 116.5, 115.6, 117.275), T(115.6, 117.275, 115.6, 118.2), T(115.6, 118.2, 118.0, 118.2, 'B.Cu'),
                    T(118.0, 118.2, 118.7875, 117.4125), T(118.7875, 117.4125, 118.7875, 116.5)],
         'vias': [{'x': 115.6, 'y': 118.2, 'size': 0.6, 'drill': 0.3}, {'x': 118.0, 'y': 118.2, 'size': 0.6, 'drill': 0.3}]}
# /CC1 straight down from J1.A5 into J1.B5 (/CC2): a clearance violation
BAD = {'net': '/CC1', 'tracks': [T(106.48, 109.5, 106.48, 110.3)], 'vias': []}
SHORT = {'net': '/DIS', 'tracks': [T(120.665, 109.175, 125.5, 109.175)], 'vias': []}       # U1.7 -> R2.1


def copper_of(text):
    idx = BoardText(text)
    return set(idx.tracks), set(idx.vias)


# ---------------------------------------------------------------------------- copper text helpers
def test_insert_and_remove_copper_round_trip():
    text = (DATA / f'{STEM}.kicad_pcb').read_text()
    idx0 = BoardText(text)
    routes = [dict(LED_A, name='led')]
    new, created = insert_copper(text, routes, idx0.copper)
    idx = BoardText(new)
    assert len(created) == 7 and [c['kind'] for c in created] == ['track'] * 5 + ['via'] * 2
    v = idx.by_uuid[created[5]['uuid']]
    assert (v['x'], v['y'], v['size'], v['drill'], v['net'], v['layers']) == (115.6, 118.2, 0.6, 0.3, '/LED_A', ['F.Cu', 'B.Cu'])
    t = idx.by_uuid[created[2]['uuid']]
    assert (t['layer'], t['width'], t['net']) == ('B.Cu', 0.2, '/LED_A')
    back, removed = remove_uuids(new, [c['uuid'] for c in created])
    assert sorted(removed) == sorted(c['uuid'] for c in created) and back == text


def test_top_level_spans_skip_strings_with_parens():
    text = '(kicad_pcb (net "a (b)") (segment (uuid "x")) (via (net "q\\"(")))'
    assert [h for _, _, h in top_level_spans(text)] == ['net', 'segment', 'via']


# ---------------------------------------------------------------------------- check_copper
def test_check_copper_ok_is_read_only(server):
    before = server.live.text
    env, _ = call(server, 'check_copper', **LED_A)
    assert env['ok'] and env['ok_copper'] is True and env['check_id'] == 'c1'
    assert env['problems'] == [] and env['warnings'] == []
    assert env['drc']['ran'] and env['drc']['new'] == [] and env['open_problems_if_committed'] == 6
    assert env['fingerprint'] and env['summary'].startswith('/LED_A: 5 tracks, 2 vias; OK')
    assert server.live.text == before and server.live.commits == []
    assert server.run.last_copper['check_id'] == 'c1'
    assert env['progress']['best'] == 6


def test_check_copper_reports_the_clearance_problem(server):
    env, _ = call(server, 'check_copper', **BAD, drc=False)
    assert env['ok'] and env['ok_copper'] is False and env['drc']['ran'] is False
    p = env['problems'][0]
    assert p['kind'] == 'clearance' and p['source'] == 'checker' and p['severity'] == 'error'
    assert p['items'][0]['ref'] == 'J1.B5' and p['items'][0]['net'] == '/CC2' and p['clearance'] == pytest.approx(0.2)
    assert 'NOT OK: 1 checker problem (clearance)' in env['summary'] and 'exact checker only' in env['summary']


def test_check_copper_several_routes_are_obstacles_to_each_other(server):
    env, _ = call(server, 'check_copper', drc=False, routes=[
        {'net': '/DIS', 'name': 'a', 'tracks': [T(112, 104, 118, 104)], 'vias': []},
        {'net': '/CC1', 'name': 'b', 'tracks': [T(115, 101, 115, 106)], 'vias': []}])
    assert env['ok_copper'] is False
    assert {p['route'] for p in env['problems']} == {'a', 'b'}
    assert any(p['items'][0]['ref'] == 'planned /CC1' for p in env['problems'] if p['route'] == 'a')


@pytest.mark.parametrize('params,msg', [
    ({'net': '/NOPE', 'tracks': [T(110, 110, 111, 110)]}, 'unknown net'),
    ({'net': '/DIS', 'tracks': [T(110, 110, 111, 110, 'In1.Cu')]}, 'not a copper layer'),
    ({'net': '/DIS', 'tracks': [T(110, 110, 110, 110)]}, 'zero length'),
    ({'net': '/DIS', 'vias': [{'x': 110, 'y': 110, 'size': 0.3, 'drill': 0.3}]}, 'drill < size'),
    ({'net': '/DIS'}, 'no tracks and no vias'),
    ({'tracks': [T(110, 110, 111, 110)]}, 'net is required'),
    ({'net': '/DIS', 'tracks': [T(110, 110, 111, 110)], 'routes': [{'net': '/DIS'}]}, 'not both'),
    ({}, 'give the copper'),
    ({'net': '/DIS', 'tracks': [{'layer': 'F.Cu', 'x1': 1, 'y1': 1, 'x2': 2, 'y2': 2}]}, 'width'),
])
def test_check_copper_bad_input(server, params, msg):
    env, _ = call(server, 'check_copper', **params)
    assert env['error']['code'] == 'BAD_INPUT' and msg in env['error']['message']


# ---------------------------------------------------------------------------- commit_copper
def test_commit_copper_writes_one_commit_and_verifies(server):
    t0, v0 = copper_of(server.live.text)
    env, _ = call(server, 'commit_copper', **LED_A)
    assert env['ok'] and env['status'] == 'COMMITTED' and env['refusal'] is None
    assert server.live.commits == ['Waymark: copper /LED_A'] and env['undo_message'] == 'Waymark: copper /LED_A'
    assert env['route_ids'] == ['r1'] and len(env['created']['tracks']) == 5 and len(env['created']['vias']) == 2
    assert env['verified'] == {'ok': True, 'mismatches': []}
    idx = BoardText(server.live.text)
    for u in env['created']['vias']:
        v = idx.by_uuid[u]
        assert (v['size'], v['drill'], v['net'], v['layers']) == (0.6, 0.3, '/LED_A', ['F.Cu', 'B.Cu'])
    t1, v1 = copper_of(server.live.text)
    assert t1 - t0 == set(env['created']['tracks']) and v1 - v0 == set(env['created']['vias'])
    assert server.run.created == set(env['created']['tracks']) | set(env['created']['vias'])
    assert '1 undo step' in env['summary']
    env2, _ = call(server, 'board_status')
    assert env2['board_changed'] is False                 # the server's own write is not the human's change
    assert [r['route_id'] for r in env2['routes']] == ['r1'] and env2['routes'][0]['items'] == 7


def test_commit_copper_brief_gives_ids_and_counts_and_no_repeated_check(server):
    env, _ = call(server, 'check_copper', **LED_A)
    env2, _ = call(server, 'commit_copper', check_id=env['check_id'], brief=True)
    assert env2['status'] == 'COMMITTED' and env2['route_ids'] == ['r1'] and env2['created'] == {'tracks': 5, 'vias': 2}
    assert env2['check'] == {'check_id': 'c2', 'ok_copper': True, 'same_as': ['c1'], 'drc_reused': 'c1'}
    assert len(json.dumps(env2)) < 1500


def test_commit_copper_reuses_the_checks_drc(server):
    drc = server.drc_runner
    env, _ = call(server, 'check_copper', **LED_A)
    assert drc.calls == 2                                 # the board alone, then with the copper
    env2, _ = call(server, 'commit_copper', **LED_A, check_id=env['check_id'])
    assert env2['status'] == 'COMMITTED' and env2['check']['drc_reused'] == 'c1' and env2['check']['same_as'] == ['c1']
    assert drc.calls == 3                                 # only the measurement after the commit


def test_commit_copper_with_a_stale_check_id_checks_again(server):
    env, _ = call(server, 'check_copper', **LED_A)
    env2, _ = call(server, 'commit_copper', **SHORT, check_id=env['check_id'])
    assert env2['status'] == 'COMMITTED' and env2['check']['drc']['reused'] is None
    assert 'the copper differs from c1' in env2['summary']


def test_commit_copper_by_check_id_alone_commits_exactly_that_copper(server):
    drc = server.drc_runner
    env, _ = call(server, 'check_copper', **LED_A)
    assert env['ok_copper'] and 'commit_copper(check_id' in env['summary']
    env2, _ = call(server, 'commit_copper', check_id=env['check_id'])
    assert env2['status'] == 'COMMITTED' and env2['check']['drc_reused'] == env['check_id']
    assert len(env2['created']['tracks']) == 5 and len(env2['created']['vias']) == 2
    assert env2['verified']['ok'] and drc.calls == 3        # no repeat DRC: only the measurement after the commit


def test_commit_copper_by_check_id_refuses_after_the_board_changed(server):
    env, _ = call(server, 'check_copper', **LED_A)
    call(server, 'commit_copper', **SHORT)                  # any change to the board, ours or the human's
    before = server.live.text
    env2, _ = call(server, 'commit_copper', check_id=env['check_id'])
    assert env2['error']['code'] == 'BAD_INPUT' and 'the board changed since c1' in env2['error']['message']
    assert 'nothing written' in env2['error']['message'] and server.live.text == before


def test_commit_copper_by_check_id_refuses_a_failed_or_unknown_check(server):
    env, _ = call(server, 'check_copper', **BAD)
    assert env['ok_copper'] is False
    env2, _ = call(server, 'commit_copper', check_id=env['check_id'])
    assert env2['error']['code'] == 'BAD_INPUT' and 'did not pass' in env2['error']['message']
    env3, _ = call(server, 'commit_copper', check_id='c99')
    assert env3['error']['code'] == 'BAD_INPUT' and 'unknown' in env3['error']['message']
    env4, _ = call(server, 'commit_copper')
    assert env4['error']['code'] == 'BAD_INPUT' and 'check_id' in env4['error']['message']
    assert server.live.commits == []


def test_commit_copper_several_check_ids_are_one_commit(server):
    a, _ = call(server, 'check_copper', **LED_A)
    b, _ = call(server, 'check_copper', **SHORT)
    env, _ = call(server, 'commit_copper', check_id=[a['check_id'], b['check_id']])
    assert env['status'] == 'COMMITTED' and len(env['route_ids']) == 2 and len(server.live.commits) == 1
    assert env['check']['drc_reused'] is None               # the two together were never DRC'd: run it


def test_commit_copper_refused_writes_nothing(server):
    before = server.live.text
    env, _ = call(server, 'commit_copper', **BAD)
    assert env['ok'] and env['status'] == 'REFUSED' and env['route_ids'] == [] and env['undo_message'] is None
    assert server.live.text == before and server.live.commits == []
    r = env['refusal']
    assert list(r) == list(REFUSAL_KEYS) and r['reason'] == 'check_failed' and r['cause'] == 'space'
    assert r['net'] == '/CC1' and r['problems'] and r['blockers']
    assert all(list(b) == list(BLOCKER_KEYS) for b in r['blockers'])
    assert r['blockers'][0]['ref'] == 'J1.B5' and r['blockers'][0]['locked'] is False
    assert 'move the copper by at least 0.45 mm' in r['cause_text']


def test_commit_copper_editor_busy_writes_nothing(server):
    before = server.live.text
    call(server, 'board_status')
    server.live.busy = 3                                   # every try of the commit answers AS_BUSY
    env, _ = call(server, 'commit_copper', **LED_A)
    assert env['error']['code'] == 'EDITOR_BUSY' and env['error']['retry_after_s'] == 5
    assert env['partial'] is True and env['check']['ok_copper'] is True and env['created'] == {'tracks': [], 'vias': []}
    assert 'Nothing was written' in env['error']['message']
    assert server.live.text == before and server.live.commits == [] and server.live.log.count('begin_commit') == 3


def test_commit_copper_frozen_net(server):
    server.frozen.add('/LED_A')
    env, _ = call(server, 'commit_copper', **LED_A)
    assert env['error']['code'] == 'FROZEN' and server.live.commits == []


def test_commit_copper_rechecks_when_the_human_edits_during_the_check(server, monkeypatch):
    real = server.live.get_string
    n = {'k': 0}

    def edited():
        n['k'] += 1
        if n['k'] == 2:                                   # the read just before writing sees a human edit
            server.live.text = server.live.text.replace('(kicad_pcb', '(kicad_pcb ', 1)
        return real()
    monkeypatch.setattr(server.live, 'get_string', edited)
    env, _ = call(server, 'commit_copper', **LED_A)
    assert env['status'] == 'COMMITTED' and 'checked again on the new board' in env['summary']


# ---------------------------------------------------------------------------- rip_up
def test_rip_up_route_id_restores_the_copper(server):
    t0, v0 = copper_of(server.live.text)
    env, _ = call(server, 'commit_copper', **LED_A)
    env, _ = call(server, 'rip_up', route_id='r1')
    assert env['ok'] and env['removed']['tracks'] == 5 and env['removed']['vias'] == 2
    assert env['removed']['by_net'] == {'/LED_A': {'tracks': 5, 'vias': 2}}
    assert env['undo_message'] == 'Waymark: rip up r1' and server.live.commits[-1] == 'Waymark: rip up r1'
    assert len(server.live.commits) == 2 and copper_of(server.live.text) == (t0, v0)
    assert env['kept_locked'] == [] and env['skipped'] == []
    assert server.run.created == set()
    env, _ = call(server, 'rip_up', route_id='r1')         # again: everything is gone
    assert len(env['skipped']) == 7 and env['undo_message'] is None and len(server.live.commits) == 2


@pytest.mark.parametrize('params,code', [
    ({'route_id': 'r9'}, 'UNKNOWN_ROUTE'),
    ({'net': '/OUT'}, 'BAD_INPUT'),
    ({'between': ['U1.3', 'D1.1']}, 'BAD_INPUT'),
    ({'items': ['U1.3']}, 'BAD_INPUT'),
    ({'route_id': 'r1', 'items': ['x']}, 'BAD_INPUT'),
    ({}, 'BAD_INPUT'),
    ({'net': '/OUT', 'between': ['U1.3', 'R2.1']}, 'BAD_INPUT'),
    ({'region': {'x1': 1, 'y1': 1, 'x2': 1, 'y2': 5}}, 'BAD_INPUT'),
])
def test_rip_up_bad_input(server, params, code):
    env, _ = call(server, 'rip_up', **params)
    assert env['error']['code'] == code and server.live.commits == []


def test_rip_up_between_two_pads(server):
    idx = BoardText(server.live.text)
    out = {u for u, d in {**idx.tracks, **idx.vias}.items() if d['net'] == '/OUT'}
    env, _ = call(server, 'rip_up', net='/OUT', between=['U1.3', 'D1.1'], detail='ids')
    assert env['removed']['tracks'] == 4 and env['removed']['vias'] == 2 and set(env['removed']['uuids']) == out
    assert env['undo_message'] == 'Waymark: rip up /OUT U1.3-D1.1'
    assert not {u for u, d in {**BoardText(server.live.text).tracks, **BoardText(server.live.text).vias}.items()
                if d['net'] == '/OUT'}


def test_rip_up_between_refuses_when_the_path_serves_a_third_pad(server):
    env, _ = call(server, 'rip_up', net='/THR_TRIG', between=['U1.2', 'U1.6'])
    assert env['error']['code'] == 'BAD_INPUT' and 'also serves' in env['error']['message']
    assert env['error']['details']['serving'] and server.live.commits == []


def _lock(server, uid):
    server.live.text = server.live.text.replace(f'(uuid "{uid}")', f'(locked yes) (uuid "{uid}")', 1)
    assert BoardText(server.live.text).by_uuid[uid]['locked']


def test_rip_up_connection_with_a_locked_item_is_refused(server):
    """net + between is one connection, removed whole or not at all."""
    idx = BoardText(server.live.text)
    uid = next(u for u, d in idx.tracks.items() if d['net'] == '/OUT')
    _lock(server, uid)
    before = server.live.text
    env, _ = call(server, 'rip_up', net='/OUT', between=['U1.3', 'D1.1'])
    assert env['error']['code'] == 'LOCKED' and not env['partial']
    assert [e['uuid'] for e in env['error']['details']['locked']] == [uid]
    assert 'nothing removed' in env['error']['message'] and f'track {uid[:8]}' in env['error']['message']
    assert server.live.text == before and server.live.commits == []
    env, _ = call(server, 'rip_up', net='/OUT', between=['U1.3', 'D1.1'], dry_run=True)   # a dry run says the same
    assert env['error']['code'] == 'LOCKED' and server.live.selection == []


def test_rip_up_region_keeps_locked_items_and_lists_them(server):
    """A region (or item list) removes the unlocked items and keeps the locked ones."""
    idx = BoardText(server.live.text)
    out = {u: d for u, d in idx.tracks.items() if d['net'] == '/OUT'}
    uid = next(iter(out))
    _lock(server, uid)
    env, _ = call(server, 'rip_up', region={'x1': 90, 'y1': 90, 'x2': 140, 'y2': 130, 'nets': ['/OUT']})
    assert env['ok'] and env['kept_locked'][0]['uuid'] == uid and env['kept_locked'][0]['why'] == 'locked'
    assert all(k['kind'] == 'via' and k['why'] == 'joins a locked track' for k in env['kept_locked'][1:])
    assert env['removed']['tracks'] == len(out) - 1 and env['removed']['vias'] == 2 - len(env['kept_locked'][1:])
    assert uid in BoardText(server.live.text).by_uuid and 'locked item' in env['summary']
    assert len(server.live.commits) == 1


def test_rip_up_keeps_frozen_nets(server):
    server.frozen.add('/OUT')
    env, _ = call(server, 'rip_up', region={'x1': 100, 'y1': 100, 'x2': 130, 'y2': 120, 'nets': ['/OUT']})
    assert len(env['kept_frozen']) == 6 and env['removed']['tracks'] == 0 and server.live.commits == []


def test_rip_up_region_with_layers_and_nets(server):
    call(server, 'commit_copper', **LED_A)
    env, _ = call(server, 'rip_up', region={'x1': 115, 'y1': 118, 'x2': 118.5, 'y2': 118.5, 'layers': ['B.Cu'],
                                            'all': True})
    # the B.Cu track; both vias are centred in the region too
    assert env['removed']['tracks'] == 1 and env['removed']['vias'] == 2


def test_rip_up_removes_vias_left_without_a_track(server):
    env, _ = call(server, 'commit_copper', **LED_A)
    tracks = env['created']['tracks']
    env, _ = call(server, 'rip_up', items=[tracks[2]])     # the B.Cu run: each via still meets an F.Cu track
    assert env['removed'] == {'tracks': 1, 'vias': 0, 'by_net': {'/LED_A': {'tracks': 1, 'vias': 0}}}   # no uuids unless asked
    env, _ = call(server, 'rip_up', items=[tracks[0], tracks[1], tracks[3], tracks[4]])
    assert env['removed']['tracks'] == 4 and env['removed']['vias'] == 2 and 'left with no track' in env['summary']


def test_rip_up_keeps_a_stitching_via(server):
    """A GND via inside the GND pour is kept when its last track goes (§2.8)."""
    idx = BoardText(server.live.text)
    import octiroute
    ob = octiroute.Board(str(DATA / f'{STEM}.kicad_pcb'))
    zone = next(z for z in ob.zones if z['net'] == 'GND')
    c = zone['outline'].representative_point()
    x, y = round(c.x, 2), round(c.y, 2)
    routes = [{'net': 'GND', 'name': 'g', 'tracks': [T(x, y, x + 0.5, y)], 'vias': [{'x': x, 'y': y, 'size': 0.6, 'drill': 0.3}]}]
    server.live.text, made = insert_copper(server.live.text, routes, idx.copper)
    env, _ = call(server, 'rip_up', items=[made[0]['uuid']])
    assert env['removed']['tracks'] == 1 and env['removed']['vias'] == 0
    assert made[1]['uuid'] in BoardText(server.live.text).by_uuid


def test_rip_up_dry_run_highlights_and_removes_nothing(server):
    before = server.live.text
    env, _ = call(server, 'rip_up', net='/OUT', between=['U1.3', 'D1.1'], dry_run=True, detail='ids')
    assert env['dry_run'] and env['removed']['tracks'] == 4 and env['undo_message'] is None
    assert server.live.text == before and server.live.commits == []
    assert set(server.live.selection) == set(env['removed']['uuids'])
    call(server, 'render', image=False)
    assert server.live.selection == []                    # cleared at the next call


def test_rip_up_editor_busy(server):
    before = server.live.text
    call(server, 'board_status')
    server.live.busy = 3
    env, _ = call(server, 'rip_up', net='/OUT', between=['U1.3', 'D1.1'])
    assert env['error']['code'] == 'EDITOR_BUSY' and env['partial'] and env['removed']['tracks'] == 4
    assert 'Nothing was removed' in env['error']['message'] and server.live.text == before


# ---------------------------------------------------------------------------- with kicad-cli's real refill DRC
needs_cli = pytest.mark.skipif(not os.path.exists(KICAD_CLI), reason='kicad-cli not installed')


@pytest.fixture
def real(server):
    server.drc_runner = run_refill_drc
    return server


@needs_cli
def test_real_drc_check_and_commit_close_a_connection(real):
    env, _ = call(real, 'check_copper', **LED_A)
    assert env['ok_copper'] and env['drc']['closes'] == {'/LED_A': 1}     # a projection: counts, never names
    assert env['drc']['unconnected_after'] == 5 and env['open_problems_if_committed'] == 5
    assert 'open problems 6 -> 5 if committed' in env['summary']
    assert env['progress']['best'] == 5                   # a projected new low (D6)
    env, _ = call(real, 'commit_copper', **LED_A, check_id='c1')
    assert env['status'] == 'COMMITTED' and env['open_problems'] == {'before': 6, 'after': 5}
    assert env['closes'] == [{'net': '/LED_A', 'from': 'R3.2', 'to': 'D1.2'}]      # named from KiCad, after the commit
    env, _ = call(real, 'rip_up', route_id='r1')
    assert env['open_problems'] == {'before': 5, 'after': 6}


@needs_cli
def test_real_drc_refuses_a_short(real):
    env, _ = call(real, 'check_copper', **BAD)
    assert not env['ok_copper']
    assert {p['kind'] for p in env['drc']['new']} & {'clearance', 'shorting_items'}
    assert all(p['route'] == '/CC1' for p in env['drc']['new'] if p['kind'] in ('clearance', 'shorting_items'))


# ---------------------------------------------------------------------------- what the human sees
def test_check_copper_refreshes_the_pane_and_render_overlays_it(server):
    pane = server.run_root / 'pane.png'
    env, _ = call(server, 'check_copper', **BAD, drc=False)
    assert env['pane_updated'] is True and pane.exists() and env['png_path'].endswith('.png')
    env, img = call(server, 'render', overlay='last', region={'around': 'J1.A5', 'margin': 2})
    assert env['overlay'] == 'last' and img is None and "c1's copper" in env['summary']   # the file only, by default
    env, img = call(server, 'render', region={'plan': 'c1'}, image=True)
    assert env['overlay'] == 'plan' and img and 'over the dimmed board' in env['summary'] and max(env['size_px']) <= 1000
    assert env['region'] == {'x1': 104.48, 'y1': 107.5, 'x2': 108.48, 'y2': 112.3}
    env, _ = call(server, 'render', region={'plan': 'c9'})
    assert env['error']['code'] == 'BAD_INPUT'


def test_render_overlay_with_nothing_checked(server):
    env, _ = call(server, 'render', overlay='last', image=False)
    assert env['overlay'] == 'none' and 'nothing checked or batched yet' in env['summary']


def test_render_draws_mask_apertures_as_outlines(server, tmp_path):
    """A board-level F.Mask rect is drawn as an outline, not as copper (octiroute models it as an obstacle)."""
    frame = ('(gr_rect (start 102.5 101) (end 104.5 103) (stroke (width 0.15) (type default)) (fill no) '
             '(layer "F.Mask") (uuid "0c0ffee0-0000-4000-8000-000000000001"))')
    at = server.live.text.rstrip().rfind(')')
    server.live.text = server.live.text[:at] + frame + '\n' + server.live.text[at:]
    env, _ = call(server, 'render', image=False)
    assert env['ok']
    env, _ = call(server, 'check_copper', net='/DIS', tracks=[T(101.6, 102, 105.4, 102)], drc=False)
    assert [p['kind'] for p in env['problems']] == ['mask_aperture']
    assert env['problems'][0]['items'][0]['uuid'] == '0c0ffee0-0000-4000-8000-000000000001'


def test_rip_up_route_with_a_locked_track(server):
    """route_id is one connection: a locked track refuses it. Found in a live smoke test: the old
    keep-and-remove-the-rest removed both vias of a route whose locked B.Cu track was kept, leaving it dangling.
    items keeps the locked track and the vias it joins."""
    env, _ = call(server, 'commit_copper', **LED_A)
    made = env['created']
    b_cu = made['tracks'][2]
    _lock(server, b_cu)
    env, _ = call(server, 'rip_up', route_id='r1')
    assert env['error']['code'] == 'LOCKED' and [e['uuid'] for e in env['error']['details']['locked']] == [b_cu]
    assert len(server.live.commits) == 1
    env, _ = call(server, 'rip_up', route_id=['r1'])               # a list of routes is connections too
    assert env['error']['code'] == 'LOCKED'
    env, _ = call(server, 'rip_up', items=made['tracks'] + made['vias'])
    assert env['removed']['tracks'] == 4 and env['removed']['vias'] == 0
    assert [(k['kind'], k['why']) for k in env['kept_locked']] == [('track', 'locked'), ('via', 'joins a locked track'),
                                                                     ('via', 'joins a locked track')]
    server.live.text = server.live.text.replace('(locked yes) ', '', 1)
    env, _ = call(server, 'rip_up', items=[b_cu])
    assert env['removed']['tracks'] == 1 and env['removed']['vias'] == 2


# ---------------------------------------------------------------------------- pour islands
def _gz(name):
    import gzip
    return gzip.decompress((DATA / 'gate' / name).read_bytes()).decode()


def test_pour_islands_names_the_gate_runs_cut_off_gnd():
    """The Phase 2 gate run (konnect-LEDmatrix L3): PA7 and the TP2 +5V run on B.Cu closed a strip of the GND
    pour around R102.2. Only a later board_status showed it. From that call's two DRCs it is named at once."""
    from waymark.connectivity import pour_islands, unconnected
    text = _gz('islands_after.kicad_pcb.gz')
    idx_after = BoardText(text)
    idx_before = BoardText(re.sub(r'\t\((segment|via) \((start|at) [^\n]*\n', '', text))   # without the planned copper
    before = unconnected(json.loads(_gz('islands_before_drc.json.gz')), idx_before)
    after = unconnected(json.loads(_gz('islands_after_drc.json.gz')), idx_after)
    assert len(after) < len(before)                       # the call closed connections overall ...
    isl = pour_islands(before, after, index=idx_after)
    assert [(i['kind'], i['net'], i['near_pads']) for i in isl] == [('cut_off', 'GND', ['R101.2', 'R102.2'])]
    assert isl[0]['at'] == {'x': 158.825, 'y': 103.5} and 'cut one of them off' in isl[0]['message']


def test_pour_islands_ignores_a_rechosen_pair_and_reports_isolated_copper():
    from waymark.connectivity import islands_text, pour_islands

    def e(net, a, b):
        return {'net': net, 'from': {'pad': a, 'kind': 'pad', 'x': 0, 'y': 0, 'layers': []},
                'to': {'pad': b, 'kind': 'pad', 'x': 1, 'y': 1, 'layers': []}}
    before = [e('N', 'A.1', 'B.1'), e('N', 'B.1', 'C.1')]
    after = [e('N', 'A.1', 'C.1')]                        # A-B joined; KiCad names another pair: not an island
    assert pour_islands(before, after) == []
    iso = {'kind': 'isolated_copper', 'items': [{'ref': 'GND zone', 'net': 'GND'}], 'at': {'x': 2.0, 'y': 3.0},
           'layer': 'B.Cu'}
    out = pour_islands(before, before, [iso])
    assert [(i['kind'], i['net'], i['at']) for i in out] == [('isolated', 'GND', {'x': 2.0, 'y': 3.0})]
    assert islands_text(out).startswith('; POUR ISLANDS: GND island at (2, 3)')


def test_check_and_commit_report_pour_islands(server, drc_result):
    """A refill that leaves a pour net with one more open connection is reported by check_copper, commit_copper
    and in their summaries (the fake DRC adds one open GND pair to every DRC of board plus copper)."""
    import copy
    drc = server.drc_runner
    base = copy.deepcopy(drc_result)
    cut = copy.deepcopy(drc_result)
    cut['unconnected_items'] = cut['unconnected_items'] + [{
        'description': 'Missing connection between items', 'severity': 'error', 'type': 'unconnected_items',
        'items': [{'description': 'Zone [GND] on B.Cu', 'pos': {'x': 110.0, 'y': 120.0}, 'uuid': 'z-1'},
                  {'description': 'Via [GND] on F.Cu - B.Cu', 'pos': {'x': 112.0, 'y': 121.0}, 'uuid': 'v-1'}]}]

    def runner(pcb, out_json):
        drc.calls += 1
        res = cut if '/check/' in str(out_json) else base
        return copy.deepcopy(res), 1.0
    server.drc_runner = runner
    env, _ = call(server, 'check_copper', **LED_A)
    assert [(i['kind'], i['net']) for i in env['pour_islands']] == [('cut_off', 'GND')]
    assert env['pour_islands'][0]['at'] == {'x': 112.0, 'y': 121.0}        # the via, not the pour
    assert 'POUR ISLANDS: GND cut off at (112, 121)' in env['summary']
    env2, _ = call(server, 'commit_copper', check_id=env['check_id'])
    assert env2['status'] == 'COMMITTED' and env2['pour_islands'] == env['pour_islands']
    assert 'POUR ISLANDS' in env2['summary']


# ---------------------------------------------------------------------------- refill_zones
def test_refill_zones_is_one_undo_step_and_not_a_human_edit(server):
    env, _ = call(server, 'refill_zones')
    assert env['ok'] and env['refilled'] and env['zones'] >= 1 and env['undo_message'] == 'Fill Zone(s)'
    assert server.live.commits == ['Fill Zone(s)'] and 'one undo step' in env['summary']
    env2, _ = call(server, 'board_status')
    assert env2['board_changed'] is False                 # the new fills are Waymark's change


def test_refill_zones_editor_busy_refills_nothing(server):
    before = server.live.text
    server.live.busy = 3
    env, _ = call(server, 'refill_zones')
    assert env['error']['code'] == 'EDITOR_BUSY' and 'Nothing was refilled' in env['error']['message']
    assert server.live.text == before and server.live.commits == [] and server.live.log.count('refill_zones') == 3


# ---------------------------------------------------------------------------- smaller replies, live route list
def test_ripped_up_routes_leave_the_route_list_and_nets_filters_it(server):
    env, _ = call(server, 'commit_copper', **LED_A)
    rid = env['route_ids'][0]
    st, _ = call(server, 'board_status', sections=['routes'], nets=['/OUT'])
    assert st['routes'] == []                                    # the nets filter applies
    st, _ = call(server, 'board_status', sections=['routes'], nets=['/LED_A'])
    assert [r['route_id'] for r in st['routes']] == [rid]
    r = call(server, 'render', image=False)[0]
    assert r['fill_stale'] == bool(BoardText(server.live.text).zones)
    call(server, 'rip_up', route_id=rid)
    st, _ = call(server, 'board_status', sections=['routes'])
    assert st['routes'] == [] and '1 ripped-up routes not listed' in st['summary']


def test_query_by_net_alone_covers_the_board(server):
    idx = BoardText(server.live.text)
    env, _ = call(server, 'query', nets=['/OUT'], kinds=['track', 'via'], limit=1000)
    assert {i['uuid'] for i in env['items']} == {u for u, d in {**idx.tracks, **idx.vias}.items() if d['net'] == '/OUT'}
    env, _ = call(server, 'query', nets=['<no net>'], kinds=['track', 'via'])
    assert env['ok'] and all(i['net'] in (None, '') for i in env['items'])
    env, _ = call(server, 'query')
    assert env['error']['code'] == 'BAD_INPUT'
