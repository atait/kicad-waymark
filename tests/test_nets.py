"""Whole-net entries of route_batch (Part F, docs/TOOLS.md §4.17): steiner, chain, star and trunk, on the fixture
board with a net's copper stripped and the fake DRC told the net is open."""
import copy
import json
import re
import shutil

import pytest

import octiroute
from conftest import DATA, STEM, FakeDrc, FakeLive
from test_server import call
from waymark.boardtext import BoardText
from waymark.nets import pieces
from waymark.server import Waymark
from waymark.tools.routing import DEPENDS


def strip(text, net):
    """The board without `net`'s tracks and vias."""
    return re.sub(r'\n\t\((?:segment|via|arc)\n(?:\t\t[^\n]*\n)*?\t\)',
                  lambda m: '' if f'(net "{net}")' in m.group(0) else m.group(0), text)


def open_on(drc, text, net):
    """The refill DRC result with `net`'s pads listed open, pad to pad."""
    drc = copy.deepcopy(drc)
    pads = [p for p in BoardText(text).pads if p['net'] == net]
    for a, b in zip(pads, pads[1:]):
        drc['unconnected_items'].append({
            'description': 'Missing connection between items', 'severity': 'error', 'type': 'unconnected_items',
            'items': [{'description': f"Pad {q['number']} [{net}] of {q['footprint']} on F.Cu",
                       'pos': {'x': q['x'], 'y': q['y']}, 'uuid': q['uuid']} for q in (a, b)]})
    return drc


@pytest.fixture
def stripped(tmp_path, drc_result):
    """make(net): a server on the fixture board with `net`'s copper gone and the DRC listing it open."""
    def make(net):
        proj = tmp_path / 'proj'
        proj.mkdir(exist_ok=True)
        shutil.copyfile(DATA / f'{STEM}.kicad_pro', proj / f'{STEM}.kicad_pro')
        text = strip((DATA / f'{STEM}.kicad_pcb').read_text(), net)
        pcb = proj / f'{STEM}.kicad_pcb'
        pcb.write_text(text)
        w = Waymark(live=FakeLive(pcb, text), run_root=tmp_path / 'runs', drc_runner=FakeDrc(open_on(drc_result, text, net)),
                    frozen=[], sleep=lambda s: None)
        w.board = str(pcb.resolve())
        return w
    return make


def batch(server, conns, **kw):
    env, _ = call(server, 'route_batch', connections=conns, **kw)
    assert env['ok'], env['error']
    return env


# ---------------------------------------------------------------------------- steiner
def test_steiner_joins_every_pad_from_the_whole_tree(stripped):
    s = stripped('+5V')
    env = batch(s, [{'net': '+5V'}])
    rows = env['connections']
    assert len(rows) == 7 and all(r['status'] == 'REACHED' and r['committed'] for r in rows)
    assert [r['connection'] for r in rows] == [0] * 7 and [r['leg'] for r in rows] == list(range(7))
    assert all(r['from'] == 'tree' and r['name'].startswith('+5V tree -> ') and r['tee'] for r in rows)
    # each leg after the first may start anywhere on the tree, mid-track included
    assert any(r['tee']['kind'] == 'track' and r['tee']['route'] for r in rows)
    assert len({r['to_pad'] for r in rows}) == 7                # one leg per pad not on the tree's root
    assert all(r['joined'] is True for r in rows)              # KiCad joins each leg to the copper it tees into
    assert env['committed'] == 7 and len(s.live.commits) == 7
    assert s.live.commits[0].startswith('Waymark: route +5V ')
    # the board's own connectivity: one piece now
    assert len(pieces(octiroute.Board(_saved(s)), '+5V')) == 1


def _saved(server):
    from pathlib import Path
    p = Path(server.board).with_name('after.kicad_pcb')
    p.write_text(server.live.text)
    return str(p)


def test_a_brief_reply_has_a_line_per_leg(stripped):
    env = batch(stripped('+5V'), [{'net': '+5V'}], dry_run=True, brief=True)
    assert len(env['lines']) == 7 and env['lines'][0].startswith('0.0 +5V tree -> ')
    assert any('; tees into track of +5V tree -> ' in ln for ln in env['lines'])


def test_a_leg_teeing_into_a_dropped_route_is_not_committed(stripped, monkeypatch):
    s = stripped('+5V')
    real = octiroute.check_plan
    first = []

    def check(board, routes):                     # the exact checker objects to the first leg only
        out = real(board, routes)
        for rt, cr in zip(routes, out['routes']):
            if len(routes) > 1 and rt['name'] == routes[0]['name']:
                first.append(rt['name'])
                cr['problems'] = [{'kind': 'clearance', 'message': 'test: objected to', 'severity': 'error',
                                   'layer': 'F.Cu', 'at': None, 'items': [], 'rule': 'test', 'distance': None,
                                   'clearance': None}]
        return out
    monkeypatch.setattr(octiroute, 'check_plan', check)
    env = batch(s, [{'net': '+5V'}])
    rows = env['connections']
    assert rows[0]['status'] == 'BLOCKED' and rows[0]['refusal']['reason'] == 'check_failed'
    dropped = [r for r in rows if r['status'] == 'NOT_TRIED']
    assert dropped and all(r['error'].startswith(DEPENDS) and not r['tracks'] and not r['committed'] for r in dropped)
    # down the tree: a leg whose tee route was dropped is dropped too; one that tees into a pad stays
    gone = {rows[0]['name']} | {r['name'] for r in dropped}
    for r in rows[1:]:
        if r['tee']['route'] in gone:
            assert r['status'] == 'NOT_TRIED'
        elif r['status'] == 'REACHED':
            assert r['committed']
    assert env['not_tried_estimate'] is None                   # not a matter of call time


# ---------------------------------------------------------------------------- chain, star
def test_chain_goes_pad_to_pad_in_order_and_skips_joined_pairs(stripped):
    s = stripped('+5V')
    env = batch(s, [{'net': '+5V', 'topology': 'chain', 'pads': ['R1.1', 'C2.1', 'U1.8']}], dry_run=True)
    rows = env['connections']
    assert [(r['from_pad'], r['to_pad']) for r in rows] == [('R1.1', 'C2.1'), ('C2.1', 'U1.8')]
    assert all(r['tee'] is None for r in rows)
    env2 = batch(s, [{'from': 'R1.1', 'to': 'C2.1'}, {'net': '+5V', 'topology': 'chain', 'pads': ['R1.1', 'C2.1', 'U1.8']}],
                 dry_run=True)
    assert [r['name'] for r in env2['connections']] == ['R1.1 -> C2.1', 'C2.1 -> U1.8']      # joined by the first


def test_star_runs_every_pad_to_the_hub(stripped):
    env = batch(stripped('/THR_TRIG'), [{'net': '/THR_TRIG', 'topology': 'star', 'hub': 'U1.6'}], dry_run=True)
    rows = env['connections']
    assert len(rows) == 3 and all(r['status'] == 'REACHED' and r['to_pad'] == 'U1.6' for r in rows)
    lengths = [r['length_mm'] for r in rows]
    assert {r['from_pad'] for r in rows} == {'U1.2', 'C4.1', 'R2.2'}
    assert lengths[0] <= lengths[-1]                            # nearest the hub first


# ---------------------------------------------------------------------------- trunk
def test_trunk_from_committed_routes_takes_tees_into_it_only(stripped):
    s = stripped('+5V')
    env = batch(s, [{'from': 'J1.A9', 'to': 'U1.8'}])
    rid = env['route_ids'][0]
    env2 = batch(s, [{'net': '+5V', 'topology': 'trunk', 'trunk': {'route_ids': [rid]}}], dry_run=True)
    rows = env2['connections']
    assert rows and all(r['from'] == 'trunk' and r['name'].startswith('+5V trunk -> ') for r in rows)
    trunk_uuids = set(env['connections'][0]['created']['tracks'])
    assert all(r['tee']['uuid'] in trunk_uuids for r in rows if r['status'] == 'REACHED')


def test_a_trunk_that_is_not_reached_stops_the_entry(stripped):
    s = stripped('+5V')
    env = batch(s, [{'net': '+5V', 'topology': 'trunk', 'layers': ['B.Cu'],
                     'trunk': {'from': 'J1.A9', 'to': 'U1.8', 'vias': False}}], dry_run=True)
    rows = env['connections']
    assert rows[0]['name'] == '+5V trunk' and rows[0]['status'] in ('BLOCKED', 'ERROR')
    assert rows[1:] and all(r['status'] == 'NOT_TRIED' and 'the trunk is' in r['error'] for r in rows[1:])


# ---------------------------------------------------------------------------- input, and nothing to do
def test_a_net_the_refill_drc_finds_complete_has_nothing_to_route(server):
    env = batch(server, [{'net': 'GND'}, {'net': '/DIS'}], dry_run=True)
    assert any('GND (steiner): nothing to route' in n for n in env['notes'])
    assert {r['net'] for r in env['connections']} == {'/DIS'} and len(env['connections']) == 2


def test_net_entry_input_errors(stripped):
    s = stripped('+5V')
    env, _ = call(s, 'route_batch', connections=[{'from': 'R1.1', 'to': 'C2.1', 'topology': 'chain'}])
    assert env['error']['code'] == 'BAD_INPUT' and 'only on a net entry' in env['error']['message']
    env, _ = call(s, 'route_batch', connections=[{'pads': ['R1.1']}])
    assert env['error']['code'] == 'BAD_INPUT'
    env, _ = call(s, 'route_batch', connections=[{'net': '+5V', 'topology': 'star', 'hub': {'x': 1}}])
    assert env['error']['code'] == 'BAD_INPUT' and 'hub' in env['error']['message']
    env = batch(s, [{'net': '+5V', 'topology': 'chain', 'pads': ['R1.1']}, {'net': '+5V', 'pads': ['C9.9']},
                    {'net': '+5V', 'topology': 'star', 'hub': 'C9.9'}, {'net': '+5V', 'topology': 'trunk'},
                    {'net': '+5V', 'topology': 'trunk', 'trunk': {'route_ids': ['r99']}},
                    {'net': '+5V', 'landmarks': [{'x': 1, 'y': 1}]}, {'net': 'NOPE'}], dry_run=True)
    errs = [r['error'] for r in env['connections']]
    assert all(r['status'] == 'ERROR' for r in env['connections']) and len(errs) == 7
    assert 'chain needs pads' in errs[0] and 'C9.9 is not a pad of +5V' in errs[1] and 'hub C9.9' in errs[2]
    assert 'trunk needs trunk' in errs[3] and 'r99' in errs[4] and 'landmarks' in errs[5] and "'NOPE'" in errs[6]


def test_pieces_count_an_unfilled_zone_by_its_outline():
    b = octiroute.Board(str(DATA / f'{STEM}.kicad_pcb'))          # GND pours on F.Cu and B.Cu, never filled
    assert not b.fills()
    assert len(pieces(b, 'GND')) < 9


def test_several_targets_may_mix_pads_and_points():
    b = octiroute.Board(str(DATA / f'{STEM}.kicad_pcb'))
    t = b.target('U1.6;R2.2;120,110,F.Cu')
    assert t['net'] == '/THR_TRIG' and len(t['anchors']) == 3 and not t['point']
    with pytest.raises(SystemExit):
        b.target('U1.6;C1.1')                                     # pads of two nets
