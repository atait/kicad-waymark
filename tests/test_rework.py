"""Rework: what a rip-up would disconnect (nets.cut), copper that leads nowhere (nets.dead_ends, diagnose
dead_copper), and query over several parts. A synthetic board: a +5V trunk A - B with a tee to C and a dead stub
ending in a via; SIG joins D and E by two paths (a loop: not dead)."""
import uuid

from test_octiroute import O, footprint, make_board, pad
from waymark.nets import cut, dead_ends

TRUNK1, TRUNK2, TEE, STUB, STUB_VIA = (f'00000000-0000-0000-0000-00000000000{k}' for k in range(1, 6))


def seg(x1, y1, x2, y2, net, uid, w=0.2):
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "F.Cu") (net "{net}") (uuid "{uid}"))'


def one(ref, x, y, net):
    return footprint(ref, x, y, [pad('1', 'smd', 'rect', 0, 0, 1, 1, net)], extra=f'(uuid "{uuid.uuid4()}")')


def rework_board(tmp_path):
    return make_board(tmp_path, [
        one('A', 2, 10, '+5V'), one('B', 18, 10, '+5V'), one('C', 10, 4, '+5V'),
        seg(2, 10, 10, 10, '+5V', TRUNK1), seg(10, 10, 18, 10, '+5V', TRUNK2), seg(10, 10, 10, 4, '+5V', TEE),
        seg(6, 10, 6, 14, '+5V', STUB),
        f'(via (at 6 14) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "+5V") (uuid "{STUB_VIA}"))',
        one('D', 2, 18, 'SIG'), one('E', 18, 18, 'SIG'),
        seg(2, 18, 18, 18, 'SIG', '00000000-0000-0000-0000-0000000000a1'),
        seg(2, 18, 2, 16, 'SIG', '00000000-0000-0000-0000-0000000000a2'),
        seg(2, 16, 18, 16, 'SIG', '00000000-0000-0000-0000-0000000000a3'),
        seg(18, 16, 18, 18, 'SIG', '00000000-0000-0000-0000-0000000000a4')])


def test_cut_names_the_pads_a_removal_cuts_off(tmp_path):
    b = O.Board(str(rework_board(tmp_path)))
    c = cut(b, '+5V', {TRUNK2})
    assert c['pieces'] == [1, 2] and c['cut_off'] == ['B.1'] and c['text'] == '+5V: 1 piece becomes 2, cuts off B.1'
    assert cut(b, '+5V', {TRUNK1})['cut_off'] == ['A.1']           # the larger part (B, C) stays
    assert cut(b, '+5V', {STUB, STUB_VIA}) is None                 # the stub served nothing
    assert cut(b, 'SIG', {'00000000-0000-0000-0000-0000000000a1'}) is None   # the other path still joins D and E


def test_dead_ends_are_the_stub_not_the_trunk_or_the_loop(tmp_path):
    b = O.Board(str(rework_board(tmp_path)))
    (grp,) = dead_ends(b, '+5V')
    assert {it.uuid for it in grp['items']} == {STUB, STUB_VIA} and grp['hangs_off'] == ['track']
    assert dead_ends(b, 'SIG') == []


def test_short_overlapping_segments_at_a_dead_end_are_still_dead(tmp_path):
    """Segments shorter than their width overlap their second neighbours: cycles in the graph, but no second pad."""
    ids = [f'00000000-0000-0000-0000-0000000000b{k}' for k in range(4)]
    board = make_board(tmp_path, [one('A', 2, 10, 'N'), one('B', 18, 10, 'N'), seg(2, 10, 18, 10, 'N', ids[0])]
                       + [seg(10, 10 + 0.05 * k, 10, 10.05 + 0.05 * k, 'N', ids[k + 1]) for k in range(3)])
    (grp,) = dead_ends(O.Board(str(board)), 'N')
    assert {it.uuid for it in grp['items']} == set(ids[1:])


def _server(tmp_path):
    from conftest import FakeDrc, FakeLive
    from waymark.server import Waymark
    proj = tmp_path / 'proj'
    proj.mkdir()
    board = rework_board(proj)
    w = Waymark(live=FakeLive(board, board.read_text()), run_root=tmp_path / 'runs',
                drc_runner=FakeDrc({'violations': [], 'unconnected_items': []}), frozen=[], sleep=lambda s: None)
    w.board = str(board.resolve())
    return w


def test_rip_up_says_what_it_disconnects(tmp_path):
    from test_server import call
    s = _server(tmp_path)
    env, _ = call(s, 'rip_up', items=[TRUNK2], dry_run=True)
    assert env['disconnects'] == [{'net': '+5V', 'pieces': [1, 2], 'cut_off': ['B.1'], 'more': 0,
                                   'text': '+5V: 1 piece becomes 2, cuts off B.1'}]
    assert 'disconnects +5V: 1 piece becomes 2, cuts off B.1' in env['summary']
    env, _ = call(s, 'rip_up', items=[STUB, STUB_VIA], dry_run=True)
    assert env['disconnects'] == [] and 'disconnects' not in env['summary']
    env, _ = call(s, 'rip_up', items=[TRUNK2])                     # the real removal says it too
    assert env['disconnects'][0]['cut_off'] == ['B.1']


def test_diagnose_lists_dead_copper(tmp_path):
    from test_server import call
    s = _server(tmp_path)
    env, _ = call(s, 'diagnose', checks=['dead_copper'])
    (f,) = env['findings']
    assert f['check'] == 'dead_copper' and f['kind'] == 'dead_end' and f['severity'] == 'low'
    ev = f['evidence']
    assert ev['net'] == '+5V' and ev['tracks'] == 1 and ev['vias'] == 1 and ev['length_mm'] == 4.0
    assert set(ev['items']) == {STUB, STUB_VIA} and 'lead to no other pad or pour' in f['suggestion']['text']
    assert call(s, 'diagnose', checks=['dead_copper'], nets=['SIG'])[0]['findings'] == []
    assert call(s, 'diagnose', checks=['dead_copper'], region={'x1': 12, 'y1': 0, 'x2': 20, 'y2': 20})[0]['findings'] == []
    env, _ = call(s, 'rip_up', items=ev['items'])                  # the finding's items are what rip_up takes
    assert env['removed']['tracks'] == 1 and env['removed']['vias'] == 1 and env['disconnects'] == []
    assert call(s, 'diagnose', checks=['dead_copper'])[0]['findings'] == []


def test_query_takes_several_parts(tmp_path):
    from test_server import call
    s = _server(tmp_path)
    env, _ = call(s, 'query', part=['A', 'B'])
    assert [i['ref'] for i in env['items'] if i['kind'] == 'footprint'] == ['A', 'B']
    assert {i['uuid'] for i in env['items'] if i['kind'] == 'track'} == {TRUNK1, TRUNK2}
    assert 'parts A, B' in env['summary']
    one_part, _ = call(s, 'query', part='A')
    assert 'part A' in one_part['summary']
    bad, _ = call(s, 'query', part=['A', 'ZZ'])
    assert bad['error']['code'] == 'BAD_INPUT' and 'ZZ' in bad['error']['message']
