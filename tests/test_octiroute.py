"""Tests for octiroute.py. Synthetic boards are written to tmp.

    python -m pytest tests/test_octiroute.py

OCTIROUTE=/path/to/an/older/octiroute.py runs the same tests against another version (to show that a
negative test fails on the old code).
"""
import importlib.util
import json
import math
import os
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
_spec = importlib.util.spec_from_file_location('octiroute_under_test', os.environ.get('OCTIROUTE', ROOT / 'octiroute.py'))
O = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(O)


# ----------------------------------------------------------------------------- synthetic boards
PRO = {'board': {'design_settings': {'rules': {'min_clearance': 0.0, 'min_copper_edge_clearance': 0.3,
                                               'min_hole_clearance': 0.25, 'min_hole_to_hole': 0.25}}},
       'net_settings': {'classes': [{'name': 'Default', 'clearance': 0.2, 'track_width': 0.2,
                                     'via_diameter': 0.6, 'via_drill': 0.3}]}}


def footprint(ref, x, y, pads, rot=0, extra=''):
    return (f'(footprint "t:{ref}" (layer "F.Cu") (at {x} {y} {rot}) (property "Reference" "{ref}" (at 0 0 0) '
            f'(layer "F.SilkS")) {extra} {" ".join(pads)})')


def pad(num, kind, shape, x, y, sx, sy, net, layers='"F.Cu"', extra=''):
    drill = '(drill 0.8)' if kind == 'thru_hole' else ''
    return (f'(pad "{num}" {kind} {shape} (at {x} {y}) (size {sx} {sy}) {drill} (layers {layers}) '
            f'(net "{net}") {extra})')


def segment(x1, y1, x2, y2, net, layer='F.Cu', w=0.2):
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net "{net}") '
            f'(uuid "{uuid.uuid4()}"))')


def make_board(tmp_path, items, size=(20, 20), pro=None, name='t', dru=None):
    nets = sorted({n for it in items for n in __import__('re').findall(r'\(net "([^"]*)"\)', it)})
    text = ('(kicad_pcb (version 20240108) (generator "test")\n'
            '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            + ''.join(f'(net {i + 1} "{n}")\n' for i, n in enumerate(nets))
            + f'(gr_rect (start 0 0) (end {size[0]} {size[1]}) (stroke (width 0.1) (type solid)) (fill none) '
              f'(layer "Edge.Cuts"))\n'
            + '\n'.join(items) + '\n)\n')
    path = tmp_path / f'{name}.kicad_pcb'
    path.write_text(text)
    (tmp_path / f'{name}.kicad_pro').write_text(json.dumps(pro or PRO))
    if dru is not None:
        (tmp_path / f'{name}.kicad_dru').write_text(dru)
    return path


def router(board, net, w=0.2, layers=None):
    return O.Router(board, net, w, 0.6, 0.3, layers or board.copper)


# ----------------------------------------------------------------------------- B1: model
def test_b1_tolerance_accepts_a_gap_50nm_short(tmp_path):
    """KiCad passes a gap up to ~500 nm short of the rule (DRCEpsilon); octiroute accepts 100 nm."""
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B')])))
    rt = router(b, 'A')
    y_ok = 10 + 0.4 - 50e-6                    # centre-to-centre 0.4 = 0.2 gap + two half widths
    assert rt.seg_ok('F.Cu', (4, y_ok), (16, y_ok))


def test_b1_tolerance_rejects_a_gap_200nm_short(tmp_path):
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B')])))
    rt = router(b, 'A')
    y_bad = 10 + 0.4 - 200e-6
    assert not rt.seg_ok('F.Cu', (4, y_bad), (16, y_bad))


def _mid_chord_point(cx, cy, r, quad_segs, gap):
    """A point `gap` outside a circle of radius r, at the angle where shapely's inscribed polygon is
    furthest inside the true circle (half way between two vertices)."""
    a = math.pi / (4 * quad_segs)
    return cx + (r + gap) * math.cos(a), cy + (r + gap) * math.sin(a)


def test_b1_round_pad_measured_exactly(tmp_path):
    """A track end 150 nm inside the rule from a round pad: the old 128-gon measured it 150 nm outside."""
    b = O.Board(str(make_board(tmp_path, [footprint('U1', 10, 10, [pad('1', 'smd', 'circle', 0, 0, 2, 2, 'B')])])))
    rt = router(b, 'A')
    p = _mid_chord_point(10, 10, 1.0, 32, 0.2 + 0.1 - 150e-6)
    assert not rt.seg_ok('F.Cu', p, (p[0] + 3, p[1]))


def test_b1_track_cap_measured_exactly(tmp_path):
    """110 nm inside the rule from another net's round track cap: outside the 100 nm tolerance. The old
    64-gon cap was 120 nm small, so it measured this as 10 nm clear."""
    b = O.Board(str(make_board(tmp_path, [segment(5, 10, 10, 10, 'B')])))
    rt = router(b, 'A')
    p = _mid_chord_point(10, 10, 0.1, 16, 0.2 + 0.1 - 110e-6)
    assert not rt.seg_ok('F.Cu', p, (p[0] + 3, p[1] + 3))


def test_b1_roundrect_pad_measured_exactly(tmp_path):
    """A roundrect's corner arc: inner rectangle minus the corner radius, exactly."""
    b = O.Board(str(make_board(tmp_path, [footprint('U1', 10, 10, [pad('1', 'smd', 'roundrect', 0, 0, 2, 1, 'B',
                                                                          extra='(roundrect_rratio 0.25)')])])))
    rt = router(b, 'A')
    r = 0.25
    a = math.radians(-45 - 90 / 32)            # top-right corner, between two of the old polygon's vertices
    cx, cy = 10 + 1 - r, 10 - 0.5 + r
    d = r + 0.2 + 0.1 - 150e-6
    p = (cx + d * math.cos(a), cy + d * math.sin(a))
    assert not rt.seg_ok('F.Cu', p, (p[0] + 2, p[1] - 2))
    d = r + 0.2 + 0.1 + 150e-6
    p = (cx + d * math.cos(a), cy + d * math.sin(a))
    assert rt.seg_ok('F.Cu', p, (p[0] + 2, p[1] - 2))


def test_b1_custom_pad_polygon_is_circumscribed(tmp_path):
    """Polygonized curves that remain (custom pads) must contain the true shape."""
    from shapely.geometry import Point
    b = O.Board(str(make_board(tmp_path, [footprint('U1', 10, 10, [pad(
        '1', 'smd', 'custom', 0, 0, 1.0, 1.0, 'B',
        extra='(options (clearance outline) (anchor circle)) (primitives (gr_circle (center 1 0) (end 1.5 0) '
              '(width 0) (fill yes)))')])])))
    g = b.pads['U1.1'].geom
    for k in range(720):
        a = 2 * math.pi * k / 720
        for (cx, cy, r) in ((10, 10, 0.5), (11, 10, 0.5)):
            assert g.buffer(1e-9).contains(Point(cx + r * math.cos(a), cy + r * math.sin(a)))


def test_b1_plan_coordinates_round_to_1nm():
    assert O.r4(1.23456789) == 1.234568


# ----------------------------------------------------------------------------- B2: pairwise clearance
PRO_CLASSES = {'board': {'design_settings': {'rules': {'min_clearance': 0.0, 'min_copper_edge_clearance': 0.3,
                                                       'min_hole_clearance': 0.25, 'min_hole_to_hole': 0.25}}},
               'net_settings': {'classes': [
                   {'name': 'Default', 'clearance': 0.2, 'track_width': 0.2, 'via_diameter': 0.6, 'via_drill': 0.3},
                   {'name': 'Power', 'clearance': 0.5, 'track_width': 0.5, 'via_diameter': 0.8, 'via_drill': 0.4}],
                   'netclass_patterns': [{'netclass': 'Power', 'pattern': 'P*'}]}}


def _gap_ok(b, net, other_y, gap, w=0.2):
    """Is a track of `net` legal at `gap` (edge to edge) above a horizontal obstacle at y=other_y?"""
    rt = router(b, net, w)
    y = other_y - 0.1 - w / 2 - gap
    return rt.seg_ok('F.Cu', (4, y), (16, y))


def test_b2_pair_of_default_nets_uses_default_not_the_largest_class(tmp_path):
    """MAXEVAL's refusals: the old code applied the largest class (here 0.5) to every pair."""
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B'), segment(2, 15, 18, 15, 'PWR')],
                               pro=PRO_CLASSES)))
    assert _gap_ok(b, 'A', 10, 0.25)


def test_b2_the_larger_class_of_the_pair_wins(tmp_path):
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'PWR')], pro=PRO_CLASSES)))
    assert not _gap_ok(b, 'A', 10, 0.45)
    assert _gap_ok(b, 'A', 10, 0.5)
    rt = router(b, 'A')
    it = next(i for i in b.items if i.net == 'PWR')
    assert rt.rule(it) == (0.5, 'netclass Power (track ' + it.label.split(' ', 1)[1] + ')')


def test_b2_netless_copper_uses_default(tmp_path):
    art = ('(gr_line (start 2 10) (end 18 10) (stroke (width 0.2) (type solid)) (layer "F.Cu"))')
    b = O.Board(str(make_board(tmp_path, [art, segment(2, 15, 18, 15, 'PWR')], pro=PRO_CLASSES)))
    assert _gap_ok(b, 'A', 10, 0.21)
    assert not _gap_ok(b, 'A', 10, 0.19)


def test_b2_pad_local_override(tmp_path):
    b = O.Board(str(make_board(tmp_path, [footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 16, 0.2, 'B',
                                                                         extra='(clearance 0.4)')])],
                               pro=PRO_CLASSES)))
    assert not _gap_ok(b, 'A', 10, 0.35)
    assert _gap_ok(b, 'A', 10, 0.4)
    assert 'local override on pad U1.1' in router(b, 'A').rule(b.pads['U1.1'])[1]


def test_b2_footprint_local_override(tmp_path):
    b = O.Board(str(make_board(tmp_path, [footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 16, 0.2, 'B')],
                                                    extra='(clearance 0.4)')])))
    assert not _gap_ok(b, 'A', 10, 0.35)
    assert _gap_ok(b, 'A', 10, 0.4)


def test_b2_board_minimum_is_a_floor(tmp_path):
    pro = json.loads(json.dumps(PRO_CLASSES))
    pro['board']['design_settings']['rules']['min_clearance'] = 0.3
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B')], pro=pro)))
    assert not _gap_ok(b, 'A', 10, 0.25)
    assert router(b, 'A').rule(next(i for i in b.items if i.net == 'B'))[1] == 'board minimum clearance'


def test_b2_custom_rules_flagged_as_not_modelled(tmp_path):
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B')], dru='(version 1)\n')))
    assert b.model.get('custom_rules') == 'not modelled'
    (tmp_path / 'u').mkdir()
    b = O.Board(str(make_board(tmp_path / 'u', [segment(2, 10, 18, 10, 'B')])))
    assert 'custom_rules' not in b.model


# ----------------------------------------------------------------------------- B3: endpoints are pads
def _box(cx, cy, r, net):
    """A closed square ring of `net` track around (cx, cy) on F.Cu."""
    c = [(cx - r, cy - r), (cx + r, cy - r), (cx + r, cy + r), (cx - r, cy + r)]
    return [segment(*c[i], *c[(i + 1) % 4], net) for i in range(4)]


def _dup_board(tmp_path):
    return O.Board(str(make_board(tmp_path, [
        footprint('J1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, -5, 1, 1, 'A'),      # boxed in, listed first
                                 pad('1', 'smd', 'rect', 0, 5, 1, 1, 'A')]),
        *_box(10, 5, 1.2, 'B')])))


def test_b3_duplicate_pad_numbers_are_one_target(tmp_path):
    b = _dup_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'J1.1', 'to': 'U1.1', 'layers': ['F.Cu']}, {}, None)
    assert res['status'] == 'ok'
    assert res['to_pad'] == 'U1.1@10,15'
    last = res['tracks'][-1]
    assert (last['x2'], last['y2']) == (10, 15)


def test_b3_ref_pad_at_xy_picks_one_copy(tmp_path):
    b = _dup_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'J1.1', 'to': 'U1.1@10,15', 'layers': ['F.Cu']}, {}, None)
    assert res['status'] == 'ok' and res['to_pad'] == 'U1.1@10,15'
    res, _ = O.route_one(b, {'from': 'J1.1', 'to': 'U1.1@10,5', 'layers': ['F.Cu']}, {}, None)
    assert res['status'] == 'unreachable'
    res, _ = O.route_one(b, {'from': 'J1.1', 'to': 'U1.1@4,4', 'layers': ['F.Cu']}, {}, None)
    assert res['status'] == 'error' and 'copies at' in res['error']


def _wall_board(tmp_path):
    """THT pad P1 at (3,10); an F.Cu-only SMD pad T1.1 at (17,10); an F.Cu wall of net B at x=10."""
    return O.Board(str(make_board(tmp_path, [
        footprint('P1', 3, 10, [pad('1', 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', layers='"*.Cu"')]),
        footprint('T1', 17, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        segment(10, 0.6, 10, 19.4, 'B')])))


def test_b3_xy_endpoint_takes_the_layers_of_the_copper_under_it(tmp_path):
    """Pilot 2 F12: an x,y endpoint got every layer, so a route ended on B.Cu at an F.Cu-only pad."""
    b = _wall_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'P1.1', 'to': '17,10'}, {}, None)
    assert res['status'] == 'ok'
    assert res['tracks'][-1]['layer'] == 'F.Cu'
    assert res['via_count'] >= 1


def test_b3_xy_endpoint_off_copper_needs_a_layer(tmp_path):
    b = _wall_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'P1.1', 'to': '15,5', 'net': 'A'}, {}, None)
    assert res['status'] == 'error' and 'x,y,LAYER' in res['error']
    res, _ = O.route_one(b, {'from': 'P1.1', 'to': '15,5,B.Cu', 'net': 'A'}, {}, None)
    assert res['status'] == 'ok' and res['tracks'][-1]['layer'] == 'B.Cu'


# ----------------------------------------------------------------------------- B4: waypoints are pinned
def _wp_board(tmp_path, extra=()):
    return O.Board(str(make_board(tmp_path, [
        footprint('S1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('P2', 17, 10, [pad('1', 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', layers='"*.Cu"')]),
        *extra])))


def _vertices(res):
    return {(t['x1'], t['y1'], t['layer']) for t in res['tracks']} | {(t['x2'], t['y2'], t['layer']) for t in res['tracks']}


def test_b4_route_passes_exactly_through_a_waypoint(tmp_path):
    """Pilot 1 F4: simplify shortcut across waypoints. A waypoint just off the straight line must stay."""
    b = _wp_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [[10, 10.3]], 'layers': ['F.Cu']}, {}, None)
    assert res['status'] == 'ok'
    assert (10, 10.3, 'F.Cu') in _vertices(res)


def test_b4_layered_waypoint_puts_the_via_there(tmp_path):
    """Pilot 2 F4: a forced-layer waypoint's via landed 0.1 mm away, with a jog."""
    b = _wp_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [[10, 12, 'B.Cu']]}, {}, None)
    assert res['status'] == 'ok'
    assert [(v['x'], v['y']) for v in res['vias']] == [(10, 12)]
    assert (10, 12, 'F.Cu') in _vertices(res) and (10, 12, 'B.Cu') in _vertices(res)


def test_b4_illegal_waypoint_refused_before_search(tmp_path):
    b = _wp_board(tmp_path, [segment(10, 5, 10, 15, 'B')])
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [[10.2, 10, 'F.Cu']]}, {}, None)
    assert res['status'] == 'unreachable'
    r = res['refusal']
    assert r['reason'] == 'target_illegal'
    assert r['blockers'] and r['blockers'][0]['net'] == 'B' and r['blockers'][0]['kind'] == 'track'
    assert r['blockers'][0]['clearance'] == pytest.approx(0.2)


# ----------------------------------------------------------------------------- B5: refusals explain themselves
def _run_batch(tmp_path, board, routes, defaults=None):
    spec = tmp_path / 'spec.json'
    spec.write_text(json.dumps({'board': str(board), 'defaults': defaults or {}, 'routes': routes}))
    out = tmp_path / 'plan.json'
    O.main(['batch', str(spec), '--out', str(out)])
    return json.loads(out.read_text())['routes']


def test_b5_walled_off_is_fast_and_names_the_wall(tmp_path):
    b = O.Board(str(make_board(tmp_path, [
        footprint('J1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]), *_box(10, 10, 1.2, 'B')])))
    res, rt = O.route_one(b, {'from': 'J1.1', 'to': 'U1.1', 'layers': ['F.Cu']}, {}, None)
    r = res['refusal']
    assert r['reason'] == 'walled_off' and r['enclosed'] == 'target'
    assert rt.expanded == 0                                  # no A* search was run
    assert r['blockers'] and all(x['net'] == 'B' and x['kind'] == 'track' for x in r['blockers'])
    assert all('uuid' in x for x in r['blockers'])
    assert r['allowed']['layers'] == ['F.Cu'] and r['allowed']['vias'] is False
    assert r['closest'] is not None


def test_b5_blocked_by_an_earlier_route_of_the_batch_says_planned(tmp_path):
    board = make_board(tmp_path, [
        footprint('A1', 10, 1.0, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('A2', 10, 19.0, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('C1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'C')]),
        footprint('C2', 17, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'C')])])
    routes = _run_batch(tmp_path, board, [{'name': 'wall', 'from': 'A1.1', 'to': 'A2.1'},
                                           {'from': 'C1.1', 'to': 'C2.1'}], {'layers': ['F.Cu']})
    assert routes[0]['status'] == 'ok'
    r = routes[1]['refusal']
    assert r['reason'] == 'walled_off'
    planned = [x for x in r['blockers'] if x.get('planned')]
    assert planned and planned[0]['route'] == 'wall' and planned[0]['net'] == 'A'


def test_b5_vias_tried_near_an_unreachable_target(tmp_path):
    """FFC-ride TP3/TP5 in the old bench: an F.Cu-only pad walled on F.Cu, no via fits nearby, and the
    refusal had an empty blocker list."""
    b = O.Board(str(make_board(tmp_path, [
        footprint('P1', 3, 10, [pad('1', 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', layers='"*.Cu"')]),
        footprint('T1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 0.6, 0.6, 'A')]), *_box(10, 10, 0.9, 'B')])))
    res, _ = O.route_one(b, {'from': 'P1.1', 'to': 'T1.1'}, {}, None)
    r = res['refusal']
    assert r['reason'] == 'walled_off' and r['blockers']
    assert r['vias_tried'] and all(v['hit']['ref'] for v in r['vias_tried'])
    assert r['allowed']['vias'] is True and r['allowed']['via'] == [0.6, 0.3]


def test_b5_start_inside_another_items_clearance(tmp_path):
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B'),
                                          footprint('T1', 17, 15, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')])])))
    res, _ = O.route_one(b, {'from': '5,10.25,F.Cu', 'to': 'T1.1', 'net': 'A', 'layers': ['F.Cu']}, {}, None)
    r = res['refusal']
    assert r['reason'] == 'start_illegal'
    assert r['blockers'][0]['net'] == 'B' and r['blockers'][0]['distance'] == pytest.approx(0.05, abs=1e-3)
    assert r['blockers'][0]['clearance'] == pytest.approx(0.2) and 'netclass Default' in r['blockers'][0]['rule']


def test_b5_pad_not_on_an_allowed_layer_still_has_a_blocker(tmp_path):
    b = _wall_board(tmp_path)
    res, _ = O.route_one(b, {'from': 'P1.1', 'to': 'T1.1', 'layers': ['B.Cu']}, {}, None)
    r = res['refusal']
    assert r['reason'] == 'target_illegal' and r['blockers'] and r['blockers'][0]['kind'] == 'layer'


def test_b5_add_route_keeps_every_planned_via_hole(tmp_path):
    """Regression from B2: add_route lost the holes of all planned vias but the last."""
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'B')])))
    n = len(b.holes)
    b.add_route('A', [], [{'x': 5, 'y': 5, 'size': 0.6, 'drill': 0.3}, {'x': 8, 'y': 5, 'size': 0.6, 'drill': 0.3}], 'r')
    b.add_route('A', [{'layer': 'F.Cu', 'x1': 1, 'y1': 1, 'x2': 2, 'y2': 1, 'width': 0.2}], [], 'r2')
    assert len(b.holes) == n + 2


# ----------------------------------------------------------------------------- B6: say when a cheaper route wasn't found
def _detour_board(tmp_path, gap_from=4.0, zone=False):
    """F.Cu pads either side of an F.Cu wall of net B from y=gap_from down (gap_from <= 0.4: no gap).
    zone: a GND pour over the top strip of the board, on F.Cu."""
    items = [footprint('S1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
             footprint('E1', 17, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
             segment(10, max(gap_from, 0.4), 10, 19.6, 'B')]
    if zone:
        items.append('(zone (net "GND") (layer "F.Cu") (name "GNDPOUR") (connect_pads (clearance 0.3)) '
                     '(polygon (pts (xy 0.5 0.5) (xy 19.5 0.5) (xy 19.5 6) (xy 0.5 6))))')
        items.append(footprint('G1', 2, 2, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'GND')]))
    return O.Board(str(make_board(tmp_path, items)))


def test_b6_via_free_route_within_the_allowance_is_used(tmp_path):
    b = _detour_board(tmp_path, gap_from=5.6)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1'}, {}, None)
    assert res['status'] == 'ok' and res['via_count'] == 0
    vf = res['via_free']
    assert vf['found'] and vf['used'] and vf['layer'] == 'F.Cu'
    assert vf['with_vias']['via_count'] == 2 and vf['cost'] <= vf['with_vias']['cost'] + vf['allowance']


def test_b6_long_via_free_route_is_returned_but_not_used(tmp_path):
    """Icerink_B: a 59 mm via-free detour replaced a 15 mm one-via route and cut the GND pour. Now the via
    route stays and the detour comes back as an option, with its cost and the pour it would split."""
    b = _detour_board(tmp_path, gap_from=1.5, zone=True)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1'}, {}, None)
    assert res['status'] == 'ok' and res['via_count'] == 2
    vf = res['via_free']
    assert vf['found'] and vf['used'] is False and vf['status'] == 'found, not used'
    assert vf['cost'] > vf['with_vias']['cost'] + vf['allowance'] and vf['length_mm'] > res['length_mm']
    assert vf['route']['tracks'] and vf['route']['konnect_calls']
    assert vf['pours_cut'] and vf['pours_cut'][0]['zone'] == 'GNDPOUR'
    assert vf['pours_cut'][0]['islands_after'] > vf['pours_cut'][0]['islands_before']


def test_b6_no_via_free_path_is_reported(tmp_path):
    b = _detour_board(tmp_path, gap_from=0)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1'}, {}, None)
    assert res['status'] == 'ok' and res['via_count'] == 2
    vf = res['via_free']
    assert vf['found'] is False and vf['result'].startswith('no via-free path found on F.Cu')
    assert 'seconds' in vf


def test_time_budget_covers_the_grid_and_refuses_with_closest_and_blockers(tmp_path):
    b = _detour_board(tmp_path, gap_from=0)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu'], 'time_budget': 1e-6}, {}, None)
    r = res['refusal']
    assert res['status'] == 'unreachable' and r['reason'] == 'search_exhausted' and 'time budget' in r['note']
    assert r['blockers']
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu'], 'time_budget': 0.05, 'step': 0.02}, {}, None)
    if res['status'] == 'unreachable':                    # stopped in the search: the closest point is known
        assert res['refusal']['reason'] in ('search_exhausted', 'walled_off')
    assert res['seconds'] < 2.0


def test_node_budget_refuses_by_nodes_not_time_and_repeats(tmp_path):
    """Phase 2 step 3: a budget in grid nodes explored, shared by the call's searches; no wall-time limit."""
    b = _detour_board(tmp_path, gap_from=1.5)
    spec = {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu']}
    res, _ = O.route_one(b, dict(spec, node_budget=50, time_budget=1e-6), {}, None)    # the time budget is ignored
    r = res['refusal']
    assert res['status'] == 'unreachable' and r['reason'] == 'search_exhausted' and r['expansion_cap_hit']
    assert not r['timed_out'] and 'node budget (50 nodes)' in r['note']
    assert res['search'][0]['strict'] == 'node budget' and res['search'][0]['nodes'] <= 50
    full, _ = O.route_one(b, dict(spec, node_budget=2_000_000), {}, None)
    assert full['status'] == 'ok' and 0 < full['search'][0]['nodes'] <= 2_000_000
    again, _ = O.route_one(b, dict(spec, node_budget=2_000_000), {}, None)
    assert (again['tracks'], again['vias'], again['search']) == (full['tracks'], full['vias'], full['search'])
    tight, _ = O.route_one(b, dict(spec, node_budget=full['search'][0]['nodes']), {}, None)
    assert tight['status'] == 'ok'                       # exactly the nodes it needed are enough


def test_node_budget_covers_the_via_free_attempt(tmp_path):
    b = _detour_board(tmp_path, gap_from=1.5)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'node_budget': 2_000_000, 'via_free_nodes': 20}, {}, None)
    assert res['status'] == 'ok' and res['via_count'] == 2
    vf = res['via_free']
    assert vf['budget_s'] is None and vf['stopped_by'] == 'search stopped at its bound' and vf['nodes'] <= 20


def test_point_endpoint_with_alternative_layers(tmp_path):
    """x,y,A|B: a landmark-like end on any of these layers (the session's landmark without a layer)."""
    b = _detour_board(tmp_path, gap_from=0)              # F.Cu wall all the way: only B.Cu gets through
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': '14,10,F.Cu|B.Cu', 'net': 'A'}, {}, None)
    assert res['status'] == 'ok' and res['tracks'][-1]['layer'] in ('F.Cu', 'B.Cu')
    assert (res['tracks'][-1]['x2'], res['tracks'][-1]['y2']) == (14, 10)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': '14,10,F.Cu|X.Cu', 'net': 'A'}, {}, None)
    assert res['status'] == 'error' and 'X.Cu' in res['error']


# ----------------------------------------------------------------------------- B7: one output shape
def test_b7_every_route_object_has_the_same_keys(tmp_path):
    board = make_board(tmp_path, [
        footprint('J1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('U2', 15, 15, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]), *_box(10, 10, 1.2, 'B')])
    routes = _run_batch(tmp_path, board, [{'from': 'J1.1', 'to': 'U2.1'},          # ok
                                           {'from': 'J1.1', 'to': 'U1.1'},          # unreachable
                                           {'from': 'J1.1', 'to': 'NOPE.1'}],       # error
                        {'layers': ['F.Cu']})
    assert [r['status'] for r in routes] == ['ok', 'unreachable', 'error']
    keys = list(routes[0])
    for r in routes:
        assert list(r) == keys
        assert r['schema_version'] == 2
    ok, unr, err = routes
    assert ok['refusal'] is None and ok['tracks'] and ok['error'] is None
    assert unr['tracks'] == [] and unr['vias'] == [] and unr['via_count'] == 0 and unr['length_mm'] == 0
    assert unr['problems'] == [] and unr['refusal']['reason'] == 'walled_off'
    assert err['error'] and err['refusal'] is None and err['tracks'] == []
    plan = json.loads((tmp_path / 'plan.json').read_text())
    assert plan['schema_version'] == 2 and 'clearance' in plan['model']


def test_b7_help_documents_the_output(capsys):
    with pytest.raises(SystemExit):
        O.main(['--help'])
    out = capsys.readouterr().out
    for word in ('REF.PAD@x,y', 'schema_version 2', 'refusal', 'via_free', 'walled_off', 'x,y[,LAYER]'):
        assert word in out


# ----------------------------------------------------------------------------- B8: geometry hygiene
def _empty(tmp_path, items=()):
    b = O.Board(str(make_board(tmp_path, list(items))))
    return b, router(b, 'A')


def test_b8_collinear_segments_merge_but_waypoints_stay(tmp_path):
    b, rt = _empty(tmp_path)
    runs = O.tidy(rt, [('F.Cu', [(1, 1), (2, 1), (3, 1), (4, 1), (4, 3)])], {(3, 1)}, None, None)
    assert runs == [('F.Cu', [(1, 1), (3, 1), (4, 1), (4, 3)])]


def test_b8_no_segment_shorter_than_the_track_width(tmp_path):
    """Pilot 2 F9: a 0.02 mm stub (FFC TP9) and a 0.1 mm jog (LSHM-breakout), merged by hand."""
    b, rt = _empty(tmp_path)
    runs = O.tidy(rt, [('F.Cu', [(1, 1), (5, 1), (5.05, 1.05), (5.05, 5)])], set(), None, None)
    pts = runs[0][1]
    assert all(math.dist(pts[i], pts[i + 1]) >= 0.2 for i in range(len(pts) - 1))
    assert pts[0] == (1, 1) and pts[-1] == (5.05, 5)


def test_b8_no_jog_at_the_pad_entry(tmp_path):
    b, rt = _empty(tmp_path, [footprint('U1', 2, 2, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')])])
    runs = O.tidy(rt, [('F.Cu', [(2, 2), (2.05, 2.05), (2.05, 6)])], set(), b.pads['U1.1'], None)
    assert runs == [('F.Cu', [(2.05, 2.05), (2.05, 6)])]


def test_b8_short_segment_needed_to_reach_a_pad_stays(tmp_path):
    b, rt = _empty(tmp_path, [footprint('U1', 2, 2, [pad('1', 'smd', 'rect', 0, 0, 0.1, 0.1, 'A')])])
    runs = O.tidy(rt, [('F.Cu', [(2, 2), (2.12, 2), (2.12, 6)])], set(), b.pads['U1.1'], None)
    assert runs == [('F.Cu', [(2, 2), (2.12, 2), (2.12, 6)])]


# ----------------------------------------------------------------------------- B9: check flags same-net overlaps
def _check(tmp_path, board, routes, capsys):
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps({'routes': routes}))
    rc = O.main(['check', str(board), str(plan)])
    return rc, json.loads(capsys.readouterr().out)


def _t(x1, y1, x2, y2, layer='F.Cu'):
    return {'layer': layer, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'width': 0.2}


def test_b9_check_warns_on_same_net_overlap(tmp_path, capsys):
    """Pilot 2 F17: FFC's J1->J2 and J2->TP routes overlapped on F.Cu and check said nothing."""
    board = make_board(tmp_path, [])
    rc, out = _check(tmp_path, board, [{'net': 'A', 'name': 'one', 'tracks': [_t(2, 2, 8, 2)], 'vias': []},
                                       {'net': 'A', 'name': 'two', 'tracks': [_t(5, 2, 12, 2), _t(12, 2, 12, 8)], 'vias': []}],
                       capsys)
    w = [x for r in out['routes'] for x in r['warnings']]
    assert [x['kind'] for x in w] == ['same_net_overlap'] and w[0]['severity'] == 'warning'
    assert w[0]['message'].startswith('same-net overlap on F.Cu') and '3.000 mm' in w[0]['message']
    assert rc == 0 and out['ok'] is True                # a warning, not a problem


def test_b9_no_warning_for_segments_that_only_meet(tmp_path, capsys):
    board = make_board(tmp_path, [])
    rc, out = _check(tmp_path, board, [{'net': 'A', 'tracks': [_t(2, 2, 8, 2), _t(8, 2, 12, 2), _t(8, 2, 8, 8)], 'vias': []},
                                       {'net': 'A', 'tracks': [_t(2, 2, 8, 2, 'B.Cu')], 'vias': []}], capsys)
    assert out['counts'] == {'errors': 0, 'warnings': 0, 'notes': 0} and rc == 0


# ----------------------------------------------------------------------------- Phase 2 fix 1: one refusal schema
def _refusals(tmp_path):
    """One refusal of every kind octiroute makes, by name."""
    out = {}
    b = O.Board(str(make_board(tmp_path / 'a', [segment(2, 10, 18, 10, 'B'),
                                                footprint('T1', 17, 15, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')])])))
    out['start_illegal'] = O.route_one(b, {'from': '5,10.25,F.Cu', 'to': 'T1.1', 'net': 'A', 'layers': ['F.Cu']}, {}, None)[0]
    out['target_illegal'] = O.route_one(b, {'from': 'T1.1', 'to': '5,10.25,F.Cu', 'net': 'A', 'layers': ['F.Cu']}, {}, None)[0]
    b = _wp_board(tmp_path / 'b', [segment(10, 5, 10, 15, 'B')])
    out['target_illegal_landmark'] = O.route_one(
        b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [[10.2, 10, 'F.Cu']]}, {}, None)[0]
    out['target_illegal_layer'] = O.route_one(_wall_board(tmp_path / 'c'), {'from': 'P1.1', 'to': 'T1.1', 'layers': ['B.Cu']},
                                              {}, None)[0]
    b = O.Board(str(make_board(tmp_path / 'd', [
        footprint('J1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]), *_box(10, 10, 1.2, 'B')])))
    out['walled_off'] = O.route_one(b, {'from': 'J1.1', 'to': 'U1.1', 'layers': ['F.Cu']}, {}, None)[0]
    b = _detour_board(tmp_path / 'e', gap_from=0)
    out['search_exhausted_budget'] = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu'],
                                                     'time_budget': 1e-6}, {}, None)[0]
    b = _detour_board(tmp_path / 'f', gap_from=5.6)
    out['search_exhausted_cap'] = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu'], 'max_expand': 5},
                                              {}, None)[0]
    return out


def test_every_refusal_has_every_key(tmp_path):
    """The third LSHM run: summary() crashed with KeyError 'closest' on a target_illegal refusal."""
    for d in 'abcdef':
        (tmp_path / d).mkdir()
    rs = _refusals(tmp_path)
    reasons = {}
    for name, res in rs.items():
        r = res['refusal']
        assert res['status'] == 'unreachable', (name, res['status'], res['error'])
        assert list(r) == list(O.REFUSAL_KEYS), name
        assert r['blockers'], name
        for bl in r['blockers'] + [v['hit'] for v in r['vias_tried']]:
            assert list(bl) == list(O.BLOCKER_KEYS), (name, bl)
        assert isinstance(r['timed_out'], bool) and isinstance(r['expansion_cap_hit'], bool)
        assert r['allowed'] and r['allowed']['layers'], name
        json.dumps(r)
        O.summary(res)                                    # never a KeyError
        reasons[r['reason']] = reasons.get(r['reason'], 0) + 1
    assert set(reasons) == {'start_illegal', 'target_illegal', 'walled_off', 'search_exhausted'}
    assert rs['start_illegal']['refusal']['illegal_target'] == {'what': 'from', 'index': None, 'x': 5, 'y': 10.25,
                                                               'layer': 'F.Cu'}
    assert rs['target_illegal']['refusal']['illegal_target']['what'] == 'to'
    lm = rs['target_illegal_landmark']['refusal']
    assert lm['illegal_target'] == {'what': 'landmark', 'index': 0, 'x': 10.2, 'y': 10, 'layer': 'F.Cu'}
    assert lm['leg']['index'] == 0 and lm['blockers'][0]['found'] == 'landmark' and 'waypoint' not in lm
    assert rs['target_illegal_layer']['refusal']['illegal_target']['what'] == 'to'
    assert rs['walled_off']['refusal']['enclosed'] == 'target' and rs['walled_off']['refusal']['illegal_target'] is None
    tb = rs['search_exhausted_budget']['refusal']
    assert tb['timed_out'] and tb['budget_s'] == 1e-6
    assert rs['search_exhausted_cap']['refusal']['reason'] in ('search_exhausted', 'walled_off')


def test_batch_survives_an_illegal_landmark_refusal(tmp_path, capsys):
    """The third run's batch aborted in summary() before writing --out."""
    board = make_board(tmp_path, [footprint('S1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
                                  footprint('P2', 17, 10, [pad('1', 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', layers='"*.Cu"')]),
                                  segment(10, 5, 10, 15, 'B')])
    routes = _run_batch(tmp_path, board, [{'from': 'S1.1', 'to': 'P2.1', 'waypoints': [[10.2, 10, 'F.Cu']]}])
    assert routes[0]['refusal']['reason'] == 'target_illegal'
    assert 'illegal landmark 0 at (10.2, 10.0)' in capsys.readouterr().out


# ----------------------------------------------------------------------------- Phase 2 fix 2: mask apertures
def _frame(x1, y1, x2, y2, layer='F.Mask', w=0.15):
    return (f'(gr_rect (start {x1} {y1}) (end {x2} {y2}) (stroke (width {w}) (type default)) (fill no) '
            f'(layer "{layer}") (uuid "{uuid.uuid4()}"))')


def _mask_board(tmp_path, frame):
    return O.Board(str(make_board(tmp_path, [footprint('S1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
                                             footprint('E1', 17, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]), frame])))


def test_mask_aperture_is_an_obstacle_on_its_copper_layer_only(tmp_path):
    b = _mask_board(tmp_path, _frame(8, 5, 12, 15))
    ap = [it for it in b.items if it.kind == 'mask_aperture']
    assert len(ap) == 1 and ap[0].layers == {'F.Cu'} and b.mask_apertures == ap and ap[0].uuid
    res = O.check_plan(b, [{'net': 'A', 'tracks': [_t(3, 10, 17, 10)], 'vias': []},
                           {'net': 'A', 'name': 'back', 'tracks': [_t(3, 12, 17, 12, 'B.Cu')], 'vias': []}])
    front, back = res['routes']
    kinds = [p['kind'] for p in front['problems']]
    assert kinds == ['mask_aperture'] and not res['ok']              # one problem per track and aperture
    p = front['problems'][0]
    assert p['rule'] == 'mask aperture' and p['clearance'] == 0 and p['distance'] < 0 and p['source'] == 'checker'
    assert p['items'][0]['kind'] == 'mask_aperture' and p['items'][0]['layer'] == 'F.Mask' and p['items'][0]['uuid']
    assert p['at']['x'] == pytest.approx(7.925, abs=1e-3) and list(p) == list(O.PROBLEM_KEYS)
    assert back['ok'] and not back['problems']


def test_unfilled_mask_shape_exposes_only_its_stroke(tmp_path):
    b = _mask_board(tmp_path, _frame(8, 5, 12, 15))
    res = O.check_plan(b, [{'net': 'A', 'tracks': [_t(9, 10, 11, 10)], 'vias': []}])         # inside the frame
    assert res['ok']


def test_b_mask_blocks_b_cu(tmp_path):
    b = _mask_board(tmp_path, _frame(8, 5, 12, 15, layer='B.Mask'))
    res = O.check_plan(b, [{'net': 'A', 'tracks': [_t(3, 12, 17, 12, 'B.Cu')], 'vias': []},
                           {'net': 'A', 'name': 'f', 'tracks': [_t(3, 13, 17, 13)], 'vias': []}])
    assert [p['kind'] for p in res['routes'][0]['problems']] == ['mask_aperture'] and res['routes'][1]['ok']


def test_router_walks_around_a_mask_aperture_and_names_it_when_walled(tmp_path):
    b = _mask_board(tmp_path, _frame(8, 5, 12, 15))
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu']}, {}, None)
    assert res['status'] == 'ok' and O.check_plan(_mask_board(tmp_path, _frame(8, 5, 12, 15)), [res])['ok']
    b = _mask_board(tmp_path, _frame(8, -1, 12, 21))                                  # spans the board
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'E1.1', 'layers': ['F.Cu']}, {}, None)
    r = res['refusal']
    assert res['status'] == 'unreachable'
    assert any(x['kind'] == 'mask_aperture' and x['rule'] == 'mask aperture' and x['net'] is None for x in r['blockers'])


# ----------------------------------------------------------------------------- Phase 2 fix 3: check prints JSON, exits 0
def test_check_prints_json_and_exits_0_with_problems(tmp_path, capsys):
    board = make_board(tmp_path, [segment(2, 10, 18, 10, 'B')])
    rc, out = _check(tmp_path, board, [{'net': 'A', 'tracks': [_t(5, 9, 5, 11), _t(5, 11, 8, 12)], 'vias': [
        {'x': 5, 'y': 10.4, 'size': 0.6, 'drill': 0.3}]}], capsys)
    assert rc == 0 and out['ok'] is False and out['error'] is None and out['schema_version'] == 2
    probs = out['routes'][0]['problems']
    assert {p['kind'] for p in probs} == {'clearance', 'not_45'}
    clr = next(p for p in probs if p['kind'] == 'clearance' and p['layer'] == 'F.Cu')
    assert clr['items'][0]['net'] == 'B' and clr['items'][0]['uuid'] and clr['clearance'] == pytest.approx(0.2)
    assert out['counts']['errors'] == len(probs)
    assert all(list(p) == list(O.PROBLEM_KEYS) for p in probs)


def test_check_clean_plan_and_bad_input(tmp_path, capsys):
    board = make_board(tmp_path, [segment(2, 10, 18, 10, 'B')])
    rc, out = _check(tmp_path, board, [{'net': 'A', 'tracks': [_t(5, 2, 8, 2)], 'vias': []}], capsys)
    assert rc == 0 and out['ok'] is True
    rc = O.main(['check', str(board), str(tmp_path / 'missing.json')])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out['ok'] is None and out['error']


def test_check_hygiene_warnings(tmp_path, capsys):
    board = make_board(tmp_path, [footprint('U1', 10, 10, [pad('1', 'smd', 'rect', 0, 0, 1.5, 1.5, 'A')])])
    rc, out = _check(tmp_path, board, [{'net': 'A', 'tracks': [
        _t(2, 2, 4, 2), _t(4, 2, 6, 2),                    # collinear
        _t(6, 2, 6, 2.1), _t(6, 2.1, 8, 4.1),              # short (0.1 < 0.2), not at a pad
        _t(10, 10, 10.4, 10), _t(10.4, 10, 12, 10)],        # jog wholly inside U1.1
        'vias': []}], capsys)
    kinds = sorted(w['kind'] for w in out['routes'][0]['warnings'])
    assert kinds == ['hygiene_collinear', 'hygiene_pad_entry', 'hygiene_short'] and out['ok'] and rc == 0
    assert all(w['severity'] == 'warning' for w in out['routes'][0]['warnings'])


# ----------------------------------------------------------------------------- P16: lanes and per-leg layer limits
def _lane_board(tmp_path, extra=()):
    """Two parallel connections, A above B, 1 mm apart, pads 24 mm apart on F.Cu."""
    return O.Board(str(make_board(tmp_path, [
        footprint('A1', 3, 6, [pad('1', 'smd', 'rect', 0, 0, 1, 0.6, 'A')]),
        footprint('A2', 27, 6, [pad('1', 'smd', 'rect', 0, 0, 1, 0.6, 'A')]),
        footprint('B1', 3, 7, [pad('1', 'smd', 'rect', 0, 0, 1, 0.6, 'B')]),
        footprint('B2', 27, 7, [pad('1', 'smd', 'rect', 0, 0, 1, 0.6, 'B')]), *extra], size=(30, 20))))


LANE_A = {'path': [[7, 10], [23, 10]], 'strength': 0.8}
LANE_B = {'path': [[7, 10.4], [23, 10.4]], 'strength': 0.8}      # one track pitch (0.2 + 0.2) below LANE_A


def _batch(board, routes, defaults=None):
    out = []
    for spec in routes:
        res, _ = O.route_one(board, spec, defaults or {}, None)
        out.append(res)
        if res['tracks']:
            board.add_route(res['net'], res['tracks'], res['vias'], name=res['name'])
    return out


def _run_y(res, x1=9, x2=21):
    """The y of the route's horizontal run between x1 and x2 (one value, or None if it isn't one run)."""
    ys = {t['y1'] for t in res['tracks'] if t['y1'] == t['y2'] and min(t['x1'], t['x2']) <= x1 and max(t['x1'], t['x2']) >= x2}
    return ys.pop() if len(ys) == 1 else None


def test_lanes_two_parallel_connections_come_out_in_their_lanes(tmp_path):
    b = _lane_board(tmp_path)
    plain = _batch(_lane_board(tmp_path), [{'from': 'A1.1', 'to': 'A2.1'}, {'from': 'B1.1', 'to': 'B2.1'}],
                   {'layers': ['F.Cu']})
    assert [_run_y(r, 5, 25) for r in plain] == [6, 7]              # without lanes: straight across
    a, bb = _batch(b, [{'from': 'A1.1', 'to': 'A2.1', 'lanes': [LANE_A]},
                       {'from': 'B1.1', 'to': 'B2.1', 'lanes': [LANE_B]}], {'layers': ['F.Cu']})
    assert a['status'] == bb['status'] == 'ok'
    ya, yb = _run_y(a), _run_y(bb)
    # inside each corridor (half_width 0.4 by default: track width + clearance), in order; the cost inside is flat,
    # so a route may ride its corridor's edge
    assert ya is not None and yb is not None and abs(ya - 10) <= 0.4 + 1e-6 and abs(yb - 10.4) <= 0.4 + 1e-6 and ya < yb
    for r, lane in ((a, LANE_A), (bb, LANE_B)):
        rep = r['lanes'][0]
        assert rep['path'] == lane['path'] and rep['strength'] == 0.8 and rep['half_width'] == pytest.approx(0.4)
        assert rep['lane_mm'] == 16 and rep['followed_mm'] >= 15.9 and rep['inside_mm'] >= 15.5 and not rep['left']
        assert r['cost'] < r['length_mm']                               # lane copper costs less per mm
    assert plain[0]['lanes'] == []


def test_lanes_blocked_lane_is_left_and_the_result_says_so(tmp_path):
    wall = segment(12, 10, 18, 10, 'C', w=1.2)                          # another net's wide track over lane A
    b = _lane_board(tmp_path, [wall])
    a, = _batch(b, [{'from': 'A1.1', 'to': 'A2.1', 'lanes': [LANE_A]}], {'layers': ['F.Cu']})
    assert a['status'] == 'ok' and a['refusal'] is None                 # soft: leaving the lane is no refusal
    rep = a['lanes'][0]
    assert rep['followed_mm'] < rep['lane_mm'] - 5 and rep['left']     # it left the lane around the wall
    assert 0 < rep['inside_mm'] < a['length_mm']


def test_lanes_on_a_layer_apply_on_that_layer_only(tmp_path):
    b = _lane_board(tmp_path)
    a, = _batch(b, [{'from': 'A1.1', 'to': 'A2.1', 'lanes': [dict(LANE_A, layer='B.Cu')], 'layers': ['F.Cu']}])
    assert _run_y(a, 5, 25) == 6 and a['lanes'][0]['inside_mm'] == 0   # a B.Cu lane doesn't pull F.Cu copper
    assert a['lanes'][0]['left']


@pytest.mark.parametrize('lane,msg', [({'path': [[1, 1]]}, 'two or more'), ({'path': [[1, 1], [2, 2]], 'layer': 'X.Cu'},
                                                                         'not a copper layer'),
                                      ({'path': [[1, 1], [2, 2]], 'strength': 2}, 'strength'), ({'x': 1}, 'path')])
def test_lanes_bad_input_is_an_error(tmp_path, lane, msg):
    res, _ = O.route_one(_lane_board(tmp_path), {'from': 'A1.1', 'to': 'A2.1', 'lanes': [lane]}, {}, None)
    assert res['status'] == 'error' and msg in res['error']


def _leg_board(tmp_path, end='thru_hole'):
    shape = ('thru_hole', 'circle', 1.6, 1.6, '"*.Cu"') if end == 'thru_hole' else ('smd', 'rect', 1, 1, '"F.Cu"')
    return O.Board(str(make_board(tmp_path, [
        footprint('S1', 3, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'A')]),
        footprint('P2', 27, 10, [pad('1', shape[0], shape[1], 0, 0, shape[2], shape[3], 'A', layers=shape[4])])],
        size=(30, 20))))


def _layer_at(res, x):
    """Layers of the tracks that cover x (strictly inside a track's x span)."""
    return {t['layer'] for t in res['tracks'] if min(t['x1'], t['x2']) < x < max(t['x1'], t['x2'])}


def test_layers_after_b_cu_only_after_landmark_1_puts_the_via_at_the_landmark(tmp_path):
    """'B.Cu only after landmark 1': landmark 1 limits the leg after it to B.Cu; the route arrives on F.Cu, so the
    via is exactly at the landmark."""
    b = _leg_board(tmp_path)
    lm = [{'x': 9, 'y': 10.5}, {'x': 20, 'y': 10, 'layers_after': ['B.Cu']}]
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': lm}, {}, None)
    assert res['status'] == 'ok'
    assert [(v['x'], v['y']) for v in res['vias']] == [(20, 10)]
    assert _layer_at(res, 15) == {'F.Cu'} and _layer_at(res, 23) == {'B.Cu'}
    assert (9, 10.5, 'F.Cu') in _vertices(res)


def test_layers_after_holds_only_until_the_next_landmark(tmp_path):
    b = _leg_board(tmp_path, end='smd')
    lm = [{'x': 10, 'y': 10, 'layers_after': ['B.Cu']}, {'x': 20, 'y': 10}]
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': lm}, {}, None)
    vias = [(v['x'], v['y']) for v in res['vias']]
    assert res['status'] == 'ok' and _layer_at(res, 15) == {'B.Cu'} and len(vias) == 2
    assert vias[0] == (10, 10) and vias[1][0] >= 20          # back to F.Cu anywhere after landmark 1 (P2.1 is F.Cu)


def test_layers_after_that_excludes_the_target_pad_is_refused_with_a_layer_blocker(tmp_path):
    b = _leg_board(tmp_path, end='smd')                                 # P2.1 is F.Cu only
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [{'x': 20, 'y': 10, 'layers_after': ['B.Cu']}]},
                         {}, None)
    r = res['refusal']
    assert res['status'] == 'unreachable' and r['reason'] == 'target_illegal'
    assert any(bl['kind'] == 'layer' and 'layers_after' in bl['rule'] for bl in r['blockers'])


def test_layers_after_limits_the_search_not_just_the_ends(tmp_path):
    """A wall across F.Cu after the landmark: with layers_after [F.Cu] there is no way round on B.Cu."""
    b = O.Board(str(make_board(tmp_path, [
        footprint('S1', 3, 10, [pad('1', 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', layers='"*.Cu"')]),
        footprint('P2', 27, 10, [pad('1', 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', layers='"*.Cu"')]),
        segment(22, 0.5, 22, 19.5, 'W', w=0.5)], size=(30, 20))))
    free, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [{'x': 12, 'y': 10}]}, {}, None)
    assert free['status'] == 'ok' and 'B.Cu' in _layer_at(free, 22)
    res, _ = O.route_one(b, {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [{'x': 12, 'y': 10, 'layers_after': ['F.Cu']}]},
                         {}, None)
    assert res['status'] == 'unreachable' and res['refusal']['allowed']['layers'] == ['F.Cu']
    assert res['refusal']['reason'] in ('walled_off', 'search_exhausted')


@pytest.mark.parametrize('wp,msg', [({'x': 9, 'y': 10, 'layers_after': ['X.Cu']}, 'not copper layers'),
                                    ({'x': 9, 'y': 10, 'layer': 'F.Cu', 'layers_after': ['B.Cu']}, 'not in its layers_after')])
def test_layers_after_bad_input_is_an_error(tmp_path, wp, msg):
    res, _ = O.route_one(_leg_board(tmp_path), {'from': 'S1.1', 'to': 'P2.1', 'waypoints': [wp]}, {}, None)
    assert res['status'] == 'error' and msg in res['error']


# ----------------------------------------------------------------------------- A6 (Phase 2 close): short segments
def _shorts_in(runs, w):
    return [(l, p[i], p[i + 1]) for l, p in runs for i in range(len(p) - 1) if math.dist(p[i], p[i + 1]) < w - 1e-9]


def test_a6_a_via_slides_to_where_the_lines_beside_it_meet(tmp_path):
    """Gate run +5V R103.1 -> U101.1: a 0.014 mm F.Cu stub between a via and the run into the pad."""
    b, rt = _empty(tmp_path)
    runs = O.tidy(rt, [('F.Cu', [(1, 1), (5, 1), (5.05, 1.05)]), ('B.Cu', [(5.05, 1.05), (5.05, 5)])], set(), None, None)
    assert runs == [('F.Cu', [(1, 1), (5.05, 1.0)]), ('B.Cu', [(5.05, 1.0), (5.05, 5)])]
    assert O.runs_legal(rt, runs)


def test_a6_a_via_at_a_waypoint_never_moves(tmp_path):
    b, rt = _empty(tmp_path)
    runs = [('F.Cu', [(1, 1), (5, 1), (5.05, 1.05)]), ('B.Cu', [(5.05, 1.05), (5.05, 5)])]
    assert O.tidy(rt, runs, {(5.05, 1.05)}, None, None) == runs


def test_a6_an_unavoidable_jog_is_widened_to_a_track_width(tmp_path):
    """Gate run PA7: two necks 0.1 mm apart force a jog; it can't go, so it becomes a track width long."""
    items = [segment(2, 1.4, 7, 1.4, 'B'), segment(9, 0.7, 14, 0.7, 'B')]    # one above the first run, one below the second
    b, rt = _empty(tmp_path, items)
    pts = [(1, 1), (8, 1), (8.1, 1.1), (15, 1.1), (15, 5)]
    assert rt.path_ok('F.Cu', pts)
    runs = O.tidy(rt, [('F.Cu', pts)], set(), None, None)
    assert not _shorts_in(runs, rt.w) and O.runs_legal(rt, runs)
    p = runs[0][1]
    assert p[0] == (1, 1) and p[-1] == (15, 5) and p[1] == (8, 1)            # the first run stays under its neck


def test_a6_a_short_segment_before_the_end_pad_lands_straight_in_it(tmp_path):
    """Gate run DRV U1.5 -> R6.1: a 0.106 mm diagonal from a via, then into the resistor pad."""
    b, rt = _empty(tmp_path, [footprint('R1', 6.74, 0.925, [pad('1', 'smd', 'rect', 0, 0, 0.6, 0.9, 'A')])])
    runs = O.tidy(rt, [('B.Cu', [(1, 1), (6, 1)]), ('F.Cu', [(6, 1), (6.075, 0.925), (6.74, 0.925)])], set(), None,
                  b.pads['R1.1'])
    assert runs[1] == ('F.Cu', [(6, 1), (6.74, 1.0)]) and not _shorts_in(runs, rt.w)


def test_a6_targets_may_be_several_points(tmp_path):
    """A5: "copper" targets reach the engine as several points, any of which will do."""
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 8, 10, 'A'), segment(12, 10, 18, 10, 'A')])))
    r, _ = O.route_one(b, {'from': '9,10,F.Cu', 'to': '8,10,F.Cu;12,10,F.Cu;', 'net': 'A'}, {}, None)
    assert r['status'] == 'ok' and r['length_mm'] == 1.0
    r, _ = O.route_one(b, {'from': '9,10,F.Cu', 'to': '8,10;U1.1', 'net': 'A'}, {}, None)
    assert r['status'] == 'error' and 'no pad' in r['error']                # a pad name is not a point


@pytest.mark.parametrize('case,conns', [
    ('0017', [({'from': 'SW1.1', 'to': 'U101.5', 'via': [0.5, 0.3]})]),
    ('0026', [({'from': 'U101.1', 'to': 'C102.1'}), ({'from': 'R103.1', 'to': 'U101.1'})]),
])
def test_a6_gate_run_routes_have_no_short_segments(tmp_path, case, conns):
    """The Phase 2 gate run (konnect-LEDmatrix L3) replayed from the boards its route_batch calls saw: the plans had
    a 0.141 mm jog (PA7) and a 0.014 mm stub at a via (+5V); planned under the node budget, none is left."""
    import gzip
    import shutil
    pcb = tmp_path / 'konnect-LEDmatrix.kicad_pcb'
    pcb.write_bytes(gzip.decompress((HERE / 'data' / 'octiroute' / f'gate_{case}.kicad_pcb.gz').read_bytes()))
    shutil.copyfile(HERE / 'data' / 'octiroute' / 'gate.kicad_pro', tmp_path / 'konnect-LEDmatrix.kicad_pro')
    b = O.Board(str(pcb))
    for c in conns:
        r, _ = O.route_one(b, dict(c, node_budget=2_000_000), {}, None)
        assert r['status'] == 'ok', r['refusal']
        b.add_route(r['net'], r['tracks'], r['vias'])
    for i, t in enumerate(r['tracks']):
        reaches_pad = i in (0, len(r['tracks']) - 1)
        assert reaches_pad or math.hypot(t['x2'] - t['x1'], t['y2'] - t['y1']) >= t['width'] - 1e-9, t


# ----------------------------------------------------------------------------- board-wide grids
def _reference_free(rt):
    """The search grid as Router.build_grid drew it before the grids were shared: per route, the other nets'
    items grouped by required clearance, unioned and grown, on the shared grid's nodes."""
    from shapely.geometry import Point as P
    from shapely.ops import unary_union as U
    s, margin = rt.step, rt.margin
    X, Y = np.meshgrid(rt.gx0 + s * np.arange(rt.nx), rt.gy0 + s * np.arange(rt.ny))
    X, Y = X.ravel(), Y.ravel()
    other = [it for it in rt.b.items if it.net != rt.net]
    free = {}
    for l in rt.layers:
        items = [it for it in other if l in it.layers]
        ok = O.shapely.contains_xy(rt.b.outline.buffer(-(rt.edge + rt.b.edge_sag + rt.w / 2 + margin)), X, Y)
        for cval in {rt.need(it) for it in items}:
            grp = [it.geom for it in items if rt.need(it) == cval]
            ok &= ~O.shapely.contains_xy(U(grp).buffer(cval + rt.w / 2 + margin, 8), X, Y)
        for h in (h for h in rt.b.holes if h[4]):
            hz = P(h[0], h[1]).buffer(h[2] / 2).buffer(rt.b.hole_clearance(h) + rt.w / 2 + margin)
            ok &= ~O.shapely.contains_xy(hz, X, Y)
        free[l] = ok
    via = O.shapely.contains_xy(rt.b.outline.buffer(-(rt.edge + rt.b.edge_sag + rt.vd / 2 + margin)), X, Y)
    for cval in {rt.need(it) for it in other}:
        grp = [it.geom for it in other if rt.need(it) == cval]
        via &= ~O.shapely.contains_xy(U(grp).buffer(cval + rt.vd / 2 + margin, 8), X, Y)
    if not rt.smd_same.is_empty:
        via &= ~O.shapely.contains_xy(rt.smd_same.buffer(rt.vd / 2 + margin), X, Y)
    hz = U([P(h[0], h[1]).buffer(h[2] / 2) for h in rt.b.holes]).buffer(rt.h2h + rt.vdr / 2 + margin)
    via &= ~O.shapely.contains_xy(hz, X, Y)
    for h in (h for h in rt.b.holes if h[4]):
        via &= ~O.shapely.contains_xy(P(h[0], h[1]).buffer(h[2] / 2).buffer(rt.b.hole_clearance(h) + rt.vd / 2 + margin), X, Y)
    return free, via


np = O.np


def _mixed_board(tmp_path, name='g'):
    """Two nets of different classes, SMD and THT pads, tracks on both layers, an NPTH hole."""
    pro = json.loads(json.dumps(PRO))
    pro['net_settings']['classes'].append({'name': 'Wide', 'clearance': 0.35, 'track_width': 0.5,
                                           'via_diameter': 0.8, 'via_drill': 0.4})
    pro['net_settings']['netclass_patterns'] = [{'netclass': 'Wide', 'pattern': 'PWR'}]
    items = [footprint('U1', 5, 5, [pad(k, 'smd', 'rect', 0, (k - 2) * 0.65, 1.2, 0.4, n)
                                    for k, n in ((1, 'A'), (2, 'B'), (3, 'PWR'), (4, 'A'))]),
             footprint('J1', 14, 10, [pad(1, 'thru_hole', 'circle', 0, 0, 1.6, 1.6, 'A', '"*.Cu"'),
                                      pad(2, 'thru_hole', 'circle', 0, 2.54, 1.6, 1.6, 'PWR', '"*.Cu"')]),
             footprint('H1', 10, 16, [pad('', 'np_thru_hole', 'circle', 0, 0, 1.0, 1.0, '', '"*.Cu"', '(drill 1.0)')]),
             footprint('H2', 16, 4, [pad('', 'np_thru_hole', 'circle', 0, 0, 1.0, 1.0, '', '"*.Cu"',
                                         '(drill 1.0) (clearance 1.5)')]),
             segment(5, 6.3, 12, 6.3, 'B'), segment(8, 2, 8, 14, 'PWR', 'B.Cu', 0.5)]
    return O.Board(str(make_board(tmp_path, items, pro=pro, name=name)))


@pytest.mark.parametrize('net,w', [('A', 0.2), ('PWR', 0.5), ('B', 0.3)])
def test_e_shared_grid_equals_the_per_route_grid(tmp_path, net, w):
    b = _mixed_board(tmp_path)
    for n in ('A', 'B', 'PWR'):                       # other nets' routers first: the grids are shared
        router(b, n).build_grid()
    rt = router(b, net, w)
    rt.build_grid()
    free, via = _reference_free(rt)
    for l in rt.layers:
        assert (np.frombuffer(rt.free[l], bool) == free[l]).all(), l
    assert (np.frombuffer(rt.viaok, bool) == via).all()


def test_e_grids_follow_added_routes_exactly(tmp_path):
    """A grid built before a route was added, then updated, equals one built after it."""
    b1, b2 = _mixed_board(tmp_path, 'g1'), _mixed_board(tmp_path, 'g2')
    router(b1, 'A').build_grid()                      # b1's grids exist before the route
    route = ([{'layer': 'F.Cu', 'x1': 2, 'y1': 12, 'x2': 12, 'y2': 12, 'width': 0.5}], [{'x': 12, 'y': 12, 'size': 0.8, 'drill': 0.4}])
    for b in (b1, b2):
        b.add_route('PWR', *route, name='p')
    r1, r2 = router(b1, 'A'), router(b2, 'A')
    r1.build_grid()
    r2.build_grid()
    assert all(r1.free[l] == r2.free[l] for l in r1.layers) and r1.viaok == r2.viaok
    free, via = _reference_free(r1)
    assert all((np.frombuffer(r1.free[l], bool) == free[l]).all() for l in r1.layers)
    assert (np.frombuffer(r1.viaok, bool) == via).all()


def test_e_a_nets_own_copper_is_free_only_for_it(tmp_path):
    b = _mixed_board(tmp_path)
    ra, rb = router(b, 'A'), router(b, 'B')
    ra.build_grid()
    rb.build_grid()
    i = round((6.3 - ra.gy0) / ra.step) * ra.nx + round((10 - ra.gx0) / ra.step)     # on B's track
    assert ra.free['F.Cu'][i] == 0 and rb.free['F.Cu'][i] == 1


def _min_hole_pro(min_hole=0.3):
    pro = json.loads(json.dumps(PRO))
    pro['board']['design_settings']['rules']['min_through_hole_diameter'] = min_hole
    pro['net_settings']['classes'][0]['via_drill'] = 0.2
    return pro


def test_e_a_via_under_the_board_minimum_hole_is_never_placed(tmp_path):
    """The Default class's via drill (0.2) is under the board's minimum hole (0.3): the route goes without vias,
    and says so; a route that needs a via is refused, with the same reason. (Found on a real board: DRC
    drill_out_of_range on such vias was a FALSE-OK.)"""
    wall = [segment(10, 0, 10, 20, 'X')]                # F.Cu wall between the pads; B.Cu is free
    items = [footprint('R1', 5, 10, [pad(1, 'smd', 'rect', 0, 0, 1, 1, 'A')]),
             footprint('R2', 15, 10, [pad(1, 'smd', 'rect', 0, 0, 1, 1, 'A')])] + wall
    b = O.Board(str(make_board(tmp_path, items, pro=_min_hole_pro())))
    res, _ = O.route_one(b, {'from': 'R1.1', 'to': 'R2.1'}, {}, None)
    assert res['status'] == 'unreachable' and res['vias'] == []
    assert 'under the board minimum hole 0.3' in res['refusal']['note'] and res['refusal']['allowed']['vias'] is False
    res, _ = O.route_one(b, {'from': 'R1.1', 'to': 'R2.1', 'via': [0.6, 0.3]}, {}, None)
    assert res['status'] == 'ok' and res['via_count'] == 2
    chk = O.check_plan(O.Board(str(make_board(tmp_path, items, pro=_min_hole_pro(), name='c'))),
                       [{'net': 'A', 'tracks': [], 'vias': [{'x': 7, 'y': 10, 'size': 0.6, 'drill': 0.2}]}])
    assert any('minimum hole' in p['message'] for p in chk['routes'][0]['problems'])


def test_e_an_npth_holds_copper_off_by_its_own_clearance(tmp_path):
    """An NPTH with a local clearance (1.5) keeps tracks and vias that far from its hole, not just the board's hole
    clearance (found on a real board: DRC hole_clearance "pad clearance 1.5240 mm" was a FALSE-OK)."""
    items = [footprint('H1', 10, 10, [pad('', 'np_thru_hole', 'circle', 0, 0, 1.0, 1.0, '', '"*.Cu"',
                                          '(drill 1.0) (clearance 1.5)')]),
             footprint('R1', 5, 10, [pad(1, 'smd', 'rect', 0, 0, 1, 1, 'A')])]
    b = O.Board(str(make_board(tmp_path, items)))
    rt = router(b, 'A')
    assert rt.seg_blocks('F.Cu', (5, 11.6), (15, 11.6))         # 1.1 mm from the hole's edge: too close
    assert not rt.seg_blocks('F.Cu', (5, 12.2), (15, 12.2))     # 1.6 mm
    assert rt.via_blocks((10, 12.0)) and not rt.via_blocks((10, 12.9))


# ----------------------------------------------------------------------------- tees that KiCad calls dangling
def _kicad_dangling(seg, others):
    """KiCad's TestTrackEndpointDangling for one straight segment against other same-layer tracks
    [((ax, ay), (bx, by), width)]: an end needs an item of its own; an item touching both ends counts for the end
    nearer one of that item's own ends."""
    from shapely.geometry import LineString, Point
    (s, e, w) = seg
    start = end = 0
    for a, b, ow in others:
        line = LineString([a, b])
        hs, he = (line.distance(Point(q)) <= ow / 2 + w / 2 for q in (s, e))
        if hs and he:
            if min(math.dist(a, s), math.dist(b, s)) < min(math.dist(a, e), math.dist(b, e)):
                start += 1
            else:
                end += 1
        else:
            start, end = start + hs, end + he
    return not (start and end)


def test_a_short_tee_segment_is_run_onto_the_trunk(tmp_path):
    b = O.Board(str(make_board(tmp_path, [segment(2, 10, 18, 10, 'A')])))
    rt = router(b, 'A')
    # a leg coming down x = 5.9 that jogs 0.1 mm onto the trunk at (6, 10), away from the trunk's nearer end:
    # trunk and neighbour both count for the jog's inner end, so KiCad reports its end on the trunk as dangling
    pts = [(5.9, 4.0), (5.9, 9.9), (6.0, 10.0)]
    trunk = ((2, 10), (18, 10), 0.2)
    assert _kicad_dangling((pts[1], pts[2], 0.2), [trunk, (pts[0], pts[1], 0.2)])
    for runs, flip in (([('F.Cu', pts)], False), ([('F.Cu', pts[::-1])], True)):
        out = O.land_on_tracks(rt, b, 'A', runs, set(), None, None)
        new = out[0][1][::-1] if flip else out[0][1]
        assert new == [(5.9, 4.0), (5.9, 10.0)]              # straight on to the centreline, no jog
        assert not _kicad_dangling((new[0], new[1], 0.2), [trunk, ((5.9, 3.0), (5.9, 4.0), 0.2)])   # + its far end's copper
    # an end on a pad, or a last segment of full length, is left alone
    far = [('F.Cu', [(6.0, 4.0), (8.0, 6.0), (8.0, 10.0)])]
    assert O.land_on_tracks(rt, b, 'A', far, set(), None, None) == far
