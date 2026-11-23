"""Pours: where a refill left the pieces of a net (nets.pour_pieces, nets.islands), on a synthetic board whose
F.Cu ground pour a signal track splits in two. The real kicad-cli refills it when installed."""
import uuid
from pathlib import Path

import pytest

from test_octiroute import O, footprint, make_board, pad, segment
from waymark.drc import KICAD_CLI, run_refill_drc
from waymark.live import materialize
from waymark.nets import islands, pour_pieces

real_drc = pytest.mark.skipif(not Path(KICAD_CLI).exists(), reason='kicad-cli not installed')


def zone(net, layer, x1, y1, x2, y2, fill=()):
    """A zone over a rectangle; `fill` [(x1, y1, x2, y2)] writes filled polygons as a refill would."""
    fp = ''.join(f'(filled_polygon (layer "{layer}") (pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d})))'
                 for a, b, c, d in fill)
    return (f'(zone (net "{net}") (net_name "{net}") (layer "{layer}") (uuid "{uuid.uuid4()}") (hatch edge 0.5) '
            f'(connect_pads yes (clearance 0.2)) (min_thickness 0.2) (fill yes (thermal_gap 0.3) '
            f'(thermal_bridge_width 0.3)) (polygon (pts (xy {x1} {y1}) (xy {x2} {y1}) (xy {x2} {y2}) (xy {x1} {y2}))) {fp})')


def via(x, y, net):
    return (f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "{net}") (uuid "{uuid.uuid4()}"))')


def split_board(tmp_path, filled=True):
    """30 x 20 mm, ground poured on both layers. A SIG track down x = 15 cuts the F.Cu pour in two; a via at
    (5, 5) ties the left half to the B.Cu pour. P1 (left) is on the main piece, P2 (right) on an island."""
    f = [(0.5, 0.5, 14.6, 19.5), (15.4, 0.5, 29.5, 19.5)] if filled else []
    b = [(0.5, 0.5, 29.5, 19.5)] if filled else []
    return make_board(tmp_path, [
        footprint('P1', 5, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'GND')]),
        footprint('P2', 25, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'GND')]),
        footprint('J1', 15, 0, [pad('1', 'smd', 'rect', 0, 1, 0.6, 0.6, 'SIG'), pad('2', 'smd', 'rect', 0, 19, 0.6, 0.6, 'SIG')]),
        segment(15, 1, 15, 19, 'SIG'),
        via(5, 5, 'GND'),
        zone('GND', 'F.Cu', 0.5, 0.5, 29.5, 19.5, f), zone('GND', 'B.Cu', 0.5, 0.5, 29.5, 19.5, b)], size=(30, 20))


def check_split(board):
    ps = pour_pieces(board, 'GND')
    assert [p['pads'] for p in ps] == [['P1.1'], ['P2.1']] and ps[0]['main'] and not ps[1]['main']
    assert ps[0]['layers'] == ['F.Cu', 'B.Cu'] and ps[0]['vias'] == 1 and ps[1]['layers'] == ['F.Cu']
    rep = islands(board, 'GND')
    assert rep['pieces'] == 2 and len(rep['islands']) == 1
    isl = rep['islands'][0]
    assert isl['pads'] == ['P2.1'] and isl['at'][0] > 15.3                     # inside the right half, not the zone's corner
    st = isl['stitch']
    assert st and st['layers'] == ['F.Cu', 'B.Cu'] and st['x'] > 15.6          # a via here joins it to the B.Cu pour
    assert 'one via at' in isl['text'] and 'P2.1' in isl['text']
    return st


def test_pieces_and_islands_from_the_fills_in_the_file(tmp_path):
    check_split(O.Board(str(split_board(tmp_path))))
    whole = O.Board(str(make_board(tmp_path, [footprint('P1', 5, 10, [pad('1', 'smd', 'rect', 0, 0, 1, 1, 'GND')]),
                                              zone('GND', 'F.Cu', 0.5, 0.5, 19.5, 19.5, [(0.5, 0.5, 19.5, 19.5)])], name='w')))
    assert islands(whole, 'GND') is None


@real_drc
def test_kicad_refill_gives_the_same_pieces(tmp_path):
    src = split_board(tmp_path / 'proj' if (tmp_path / 'proj').mkdir() is None else tmp_path, filled=False)
    files = materialize(src.read_text(), src, tmp_path / 'scratch')
    res, _ = run_refill_drc(files['pcb'], tmp_path / 'scratch' / 'drc.json')
    assert any('GND' in i['description'] for u in res['unconnected_items'] for i in u['items'])
    assert 'filled_polygon' not in src.read_text()                             # the project's file: untouched
    check_split(O.Board(files['pcb']))


# ---------------------------------------------------------------------------- through the server
def _server(tmp_path, board):
    from conftest import FakeDrc, FakeLive
    from waymark.server import Waymark
    drc = {'violations': [], 'unconnected_items': [{'type': 'unconnected_items', 'severity': 'error', 'description': '',
           'items': [{'description': 'Zone [GND] on F.Cu', 'pos': {'x': 0.5, 'y': 0.5}, 'uuid': 'z1'},
                     {'description': 'Zone [GND] on F.Cu', 'pos': {'x': 0.5, 'y': 0.5}, 'uuid': 'z1'}]}]}
    w = Waymark(live=FakeLive(board, board.read_text()), run_root=tmp_path / 'runs', drc_runner=FakeDrc(drc), frozen=[],
                sleep=lambda s: None)
    w.board = str(board.resolve())
    return w


def test_board_status_says_where_the_island_is(tmp_path):
    from test_server import call
    proj = tmp_path / 'proj'
    proj.mkdir()
    s = _server(tmp_path, split_board(proj))
    env, _ = call(s, 'board_status', brief=True)
    assert env['open'] == ['GND: a piece of the pour (F.Cu) -> a piece of the pour (F.Cu), 0 mm']   # no zone-corner coordinates
    main, isl = env['islands']
    assert main.startswith('GND main piece') and 'P1.1' in main
    assert isl.startswith('GND island at (') and 'P2.1' in isl and 'one via at' in isl
    full, _ = call(s, 'board_status')
    assert full['islands'][0]['islands'][0]['stitch']['layers'] == ['F.Cu', 'B.Cu']


def test_route_to_pour_is_one_short_track_and_one_via(tmp_path):
    from test_server import call
    proj = tmp_path / 'proj'
    proj.mkdir()
    s = _server(tmp_path, split_board(proj))
    env, _ = call(s, 'route_batch', connections=[{'from': 'P2.1', 'to': 'pour'}], dry_run=True)
    r = env['connections'][0]
    assert r['status'] == 'REACHED', r
    assert len(r['vias']) == 1 and r['length_mm'] < 3 and {t['layer'] for t in r['tracks']} == {'F.Cu'}
    v = r['vias'][0]
    assert v['x'] > 15.4 and r['to_copper']['kind'] == 'pour' and r['to_copper']['layer'] == 'B.Cu'
    # a pad already on the main piece has nothing to stitch
    env, _ = call(s, 'route_batch', connections=[{'from': 'P1.1', 'to': 'pour'}], dry_run=True)
    assert env['connections'][0]['status'] == 'ERROR' and 'already on the main piece' in env['connections'][0]['error']


@real_drc
def test_a_stitch_closes_the_island_under_the_real_refill(tmp_path):
    """Unfilled zones, kicad-cli as the judge: the island is found from the DRC's refilled copy, one stitch is
    committed, and the next DRC counts the ground whole."""
    from conftest import FakeLive
    from test_server import call
    from waymark.server import Waymark
    proj = tmp_path / 'proj'
    proj.mkdir()
    board = split_board(proj, filled=False)
    s = Waymark(live=FakeLive(board, board.read_text()), run_root=tmp_path / 'runs', drc_runner=run_refill_drc, frozen=[],
                sleep=lambda s: None)
    s.board = str(board.resolve())
    env, _ = call(s, 'board_status', brief=True)
    assert env['open_problems']['unconnected'] == 1 and any('island' in ln and 'P2.1' in ln for ln in env['islands'])
    env, _ = call(s, 'route_batch', connections=[{'from': 'P2.1', 'to': 'pour'}])
    r = env['connections'][0]
    assert r['status'] == 'REACHED' and r['committed'] and len(r['vias']) == 1, r
    env, _ = call(s, 'board_status', brief=True)
    assert env['open_problems']['unconnected'] == 0 and 'islands' not in env
    assert 'filled_polygon' not in board.read_text()


def test_check_copper_says_where_a_stitch_that_closes_nothing_landed(tmp_path):
    from test_server import call
    proj = tmp_path / 'proj'
    proj.mkdir()
    s = _server(tmp_path, split_board(proj))
    # a via on the left half: that is the main piece already
    env, _ = call(s, 'check_copper', net='GND', tracks=[], vias=[{'x': 8, 'y': 8, 'size': 0.6, 'drill': 0.3}])
    (hit,) = env['drc']['landed']
    assert hit['piece'] == 'main' and hit['touches'] == ['F.Cu', 'B.Cu'] and 'joins nothing new' in env['summary']


def test_impact_names_the_pad_a_plan_fences_off_its_pour(tmp_path):
    from test_server import call
    proj = tmp_path / 'proj'
    proj.mkdir()
    s = _server(tmp_path, split_board(proj))
    # a SIG loop round P1 on F.Cu: legal copper that leaves P1 on its own scrap of pour
    box = [(3, 8), (7, 8), (7, 12), (3, 12), (3, 8)]
    tracks = [{'layer': 'F.Cu', 'x1': a[0], 'y1': a[1], 'x2': b[0], 'y2': b[1], 'width': 0.2} for a, b in zip(box, box[1:])]
    chk, _ = call(s, 'check_copper', net='SIG', tracks=tracks, vias=[])
    env, _ = call(s, 'diagnose', checks=['impact'], plan=chk['check_id'])
    cut = [f for f in env['findings'] if f['kind'] == 'pour_cut']
    assert len(cut) == 1 and cut[0]['pads'] == ['P1.1'] and cut[0]['severity'] == 'high'
    assert cut[0]['evidence']['layer'] == 'F.Cu' and 'to: "pour"' in cut[0]['suggestion']['text']
