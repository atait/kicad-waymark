"""Unit tests of route_batch (contract §2.5) on saved board strings (FakeLive, no KiCad). The fixture board is
konnect-multivibraror L2 (6 open connections); the CHOICE cases use a small made-up board."""
import json
import uuid
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point
from shapely.ops import unary_union

from waymark.boardtext import BoardText
from waymark.server import Waymark
from waymark.tools.edit import BLOCKER_KEYS, REFUSAL_KEYS

from conftest import FakeDrc, FakeLive
from test_octiroute import footprint, make_board, pad
from test_server import call

ROUTE_KEYS = ['connection', 'choice', 'name', 'net', 'from', 'to', 'from_pad', 'to_pad', 'status', 'error', 'width', 'via',
              'layers', 'landmarks', 'lanes', 'tracks', 'vias', 'segments', 'via_count', 'length_mm', 'cost', 'problems',
              'refusal', 'via_free', 'drc', 'committed', 'route_id', 'undo_message', 'created', 'search', 'seconds']


def opens(server):
    env, _ = call(server, 'board_status')
    return [{'from': u['from']['pad'], 'to': u['to']['pad']} for u in env['unconnected']]


def copper(text):
    idx = BoardText(text)
    return set(idx.tracks) | set(idx.vias)


def check_route_keys(r):
    for k in ROUTE_KEYS:
        assert k in r, k
    if r['refusal'] is not None:
        assert list(r['refusal']) == list(REFUSAL_KEYS)
        assert r['refusal']['blockers'] and all(list(b) == list(BLOCKER_KEYS) for b in r['refusal']['blockers'])


# ---------------------------------------------------------------------------- the fixture board
def test_route_batch_commits_each_route_as_its_own_undo_step(server):
    conns = opens(server)
    assert len(conns) == 6
    env, _ = call(server, 'route_batch', connections=conns)
    assert env['ok'] and env['committed'] == 6 and env['undo_steps'] == 6 and env['blocked'] == 0
    assert len(server.live.commits) == 6
    for r, msg in zip(env['connections'], server.live.commits):
        check_route_keys(r)
        assert r['status'] == 'REACHED' and r['committed'] and r['undo_message'] == msg
        assert msg == f"Waymark: route {r['net']} {r['from_pad']} -> {r['to_pad']}"
        assert len(r['created']['tracks']) == r['segments'] and len(r['created']['vias']) == r['via_count']
    assert [r['route_id'] for r in env['connections']] == [f'r{k}' for k in range(1, 7)]
    assert env['verified']['ok'] and env['drc']['runs'] == 1
    made = {u for r in env['connections'] for u in r['created']['tracks'] + r['created']['vias']}
    assert made <= copper(server.live.text) and made == server.run.created
    env2, _ = call(server, 'board_status')
    assert not env2['board_changed']                     # our own commits are not the human's change
    assert [r['route_id'] for r in env2['routes']] == [f'r{k}' for k in range(1, 7)]
    env3, _ = call(server, 'rip_up', route_id='r3')       # each route id rips up on its own
    assert env3['ok'] and env3['removed']['tracks'] == env['connections'][2]['segments']


def test_route_batch_dry_run_commits_nothing(server):
    before = server.live.text
    env, _ = call(server, 'route_batch', connections=opens(server), dry_run=True)
    assert env['ok'] and env['dry_run'] and env['committed'] == 0 and server.live.commits == []
    assert server.live.text == before
    assert all(r['status'] == 'REACHED' and not r['committed'] and r['tracks'] and r['route_id'] is None
               for r in env['connections'])
    assert env['summary'].startswith('6 connections: dry run: 6 would commit')
    assert env['pane_updated'] and Path(env['png_path']).exists()
    env2, _ = call(server, 'route_batch', connections=opens(server))       # then commit it: the same copper
    assert [r['tracks'] for r in env2['connections']] == [r['tracks'] for r in env['connections']]


def test_route_batch_editor_busy_mid_batch_says_what_was_committed(server, monkeypatch):
    real = server.live.create_copper

    def create(tracks, vias, message):
        if len(server.live.commits) == 2:                  # the human arms the router after two commits
            server.live.busy = 3
        return real(tracks, vias, message)
    monkeypatch.setattr(server.live, 'create_copper', create)
    env, _ = call(server, 'route_batch', connections=opens(server))
    assert env['error']['code'] == 'EDITOR_BUSY' and env['partial']
    assert env['error']['details']['committed'] == ['r1', 'r2']
    assert len(env['error']['details']['not_committed']) == 4 and 'commit_copper' in env['error']['message']
    rs = env['connections']
    assert [r['committed'] for r in rs] == [True, True, False, False, False, False]
    assert all(r['tracks'] and r['status'] == 'REACHED' for r in rs)
    assert len(server.live.commits) == 2 and env['committed'] == 2
    assert {u for r in rs[:2] for u in r['created']['tracks']} <= copper(server.live.text)
    assert server.run.routes.keys() == {'r1', 'r2'}


def test_route_batch_error_connection_does_not_stop_the_rest(server):
    server.frozen.add('/CC2')
    conns = opens(server) + [{'from': 'U9.1', 'to': 'R2.1'}, {'from': 'U1.7', 'to': 'R2.1', 'layers': ['X.Cu']}]
    env, _ = call(server, 'route_batch', connections=conns)
    st = {r['name']: (r['status'], r['error']) for r in env['connections']}
    assert st['J1.B5 -> R4.1'][0] == 'ERROR' and 'FROZEN' in st['J1.B5 -> R4.1'][1]
    assert st['U9.1 -> R2.1'][0] == 'ERROR' and "no pad 'U9.1'" in st['U9.1 -> R2.1'][1]
    assert 'not a copper layer' in env['connections'][-1]['error']
    assert env['committed'] == 5 and env['errors'] == 3


def test_route_batch_bad_input_is_refused_whole(server):
    env, _ = call(server, 'route_batch', connections=[])
    assert env['error']['code'] == 'BAD_INPUT'
    env, _ = call(server, 'route_batch', connections=[{'from': 'U1.7', 'to': 'R2.1', 'colour': 'red'}])
    assert env['error']['code'] == 'BAD_INPUT' and server.live.commits == []


def test_route_batch_stop_at_first_blocked(server):
    conns = [{'from': 'U1.7', 'to': 'R2.1', 'landmarks': [{'x': 106.48, 'y': 110.0}]}] + opens(server)[:2]
    env, _ = call(server, 'route_batch', connections=conns, stop_at_first='blocked', dry_run=True)
    rs = env['connections']
    assert rs[0]['status'] == 'BLOCKED' and rs[0]['refusal']['cause'] == 'landmark'
    assert [r['status'] for r in rs[1:]] == ['NOT_TRIED', 'NOT_TRIED'] and env['not_tried'] == 2
    check_route_keys(rs[0])


def test_route_batch_drc_error_blocks_that_route_and_reruns_once(server, drc_result):
    """A route named in a new DRC error is BLOCKED (reason drc), dropped, and the DRC re-run once on the rest."""
    def drc(pcb, out_json):
        text = Path(pcb).read_text()
        res = json.loads(json.dumps(drc_result))
        idx = BoardText(text)
        mine = [d for d in idx.tracks.values() if d['net'] == '/LED_A' and d['uuid'] not in BoardText(server.live.text).by_uuid]
        if mine:
            res['violations'].append({'type': 'clearance', 'severity': 'error', 'description': 'Clearance violation '
                                      '(netclass Default clearance 0.2000 mm; actual 0.1000 mm)',
                                      'items': [{'description': 'Track [/LED_A] on F.Cu', 'uuid': mine[0]['uuid'],
                                                 'pos': {'x': mine[0]['x1'], 'y': mine[0]['y1']}}]})
        drc.calls += 1
        Path(out_json).parent.mkdir(parents=True, exist_ok=True)
        return res, 1.0
    drc.calls = 0
    call(server, 'board_status')
    server.drc_runner = drc
    env, _ = call(server, 'route_batch', connections=opens(server))
    led = next(r for r in env['connections'] if r['net'] == '/LED_A')
    assert led['status'] == 'BLOCKED' and led['refusal']['reason'] == 'drc' and led['refusal']['cause'] == 'drc'
    assert led['refusal']['problems'][0]['kind'] == 'clearance' and not led['committed']
    assert env['drc']['runs'] == 2 and env['committed'] == 5 and drc.calls == 2
    check_route_keys(led)


def test_route_batch_says_what_it_committed_when_the_board_is_switched(server):
    from waymark.envelope import WaymarkError
    todo, real, n = opens(server), server.live.create_copper, []

    def create(tracks, vias, message):
        if n:
            raise WaymarkError('WRONG_BOARD', 'KiCad switched boards')
        n.append(message)
        return real(tracks, vias, message)
    server.live.create_copper = create
    env, _ = call(server, 'route_batch', connections=todo)
    assert env['error']['code'] == 'WRONG_BOARD' and len(server.live.commits) == 1
    assert n[0] in env['error']['message']


def test_route_batch_rechecks_when_the_human_edits_while_it_plans(server, drc_result):
    """§2.5 step 4: a track the human draws across a planned route during the batch's DRC blocks that route."""
    fake = FakeDrc(drc_result)
    call(server, 'board_status')

    def drc(pcb, out_json):
        from waymark.copper import insert_copper
        idx = BoardText(server.live.text)
        t = {'layer': 'F.Cu', 'x1': 113.0, 'y1': 117.0, 'x2': 121.0, 'y2': 117.0, 'width': 0.25}   # across /LED_A's way
        server.live.text, _ = insert_copper(server.live.text, [{'net': '/CTRL', 'name': 'h', 'tracks': [t], 'vias': []}],
                                           idx.copper)
        return fake(pcb, out_json)
    server.drc_runner = drc
    env, _ = call(server, 'route_batch', connections=[{'from': 'R3.2', 'to': 'D1.2', 'layers': ['F.Cu']}])
    r = env['connections'][0]
    assert 'the board changed while planning' in env['notes'][0]
    assert r['status'] == 'BLOCKED' and r['refusal']['reason'] == 'check_failed' and not r['committed']
    assert 'board changed' in r['refusal']['note'] and server.live.commits == []


def test_route_batch_landmarks_with_layers_after_reach_the_engine(server):
    """/LED_A through B.Cu under the gap: B.Cu only after landmark 0, back to F.Cu at landmark 1 (vias exactly there)."""
    c = {'from': 'R3.2', 'to': 'D1.2',
         'landmarks': [{'x': 115.6, 'y': 118.2, 'layers_after': ['B.Cu']}, {'x': 118.0, 'y': 118.2, 'layer': 'F.Cu'}]}
    env, _ = call(server, 'route_batch', connections=[c], dry_run=True)
    r = env['connections'][0]
    assert r['status'] == 'REACHED', r['refusal']
    assert [(v['x'], v['y']) for v in r['vias']] == [(115.6, 118.2), (118.0, 118.2)]
    between = [t for t in r['tracks'] if 115.6 < (t['x1'] + t['x2']) / 2 < 118.0 and min(t['y1'], t['y2']) >= 118.2 - 1e-6]
    assert between and {t['layer'] for t in between} == {'B.Cu'}           # landmark 0 -> landmark 1 on B.Cu
    assert r['landmarks'] == c['landmarks']


def test_route_batch_reports_lanes(server):
    plain, _ = call(server, 'route_batch', connections=[{'from': 'R3.2', 'to': 'D1.2'}], dry_run=True)
    t = max(plain['connections'][0]['tracks'], key=lambda t: abs(t['x2'] - t['x1']) + abs(t['y2'] - t['y1']))
    lane = {'path': [[t['x1'], t['y1']], [t['x2'], t['y2']]], 'layer': t['layer']}         # along its longest track
    env, _ = call(server, 'route_batch', connections=[{'from': 'R3.2', 'to': 'D1.2', 'lanes': [lane]}], dry_run=True)
    r = env['connections'][0]
    ln = r['lanes'][0]
    assert r['status'] == 'REACHED'
    assert set(ln) == {'path', 'layer', 'half_width', 'strength', 'inside_mm', 'lane_mm', 'followed_mm', 'left'}
    assert ln['inside_mm'] >= ln['lane_mm'] - 1e-3 and not ln['left'] and r['cost'] < plain['connections'][0]['cost']
    far = {'path': [[100.0, 100.5], [104.0, 100.5]], 'strength': 0.1}            # a weak lane far away: ignored
    env, _ = call(server, 'route_batch', connections=[{'from': 'R3.2', 'to': 'D1.2', 'lanes': [far]}], dry_run=True)
    ln = env['connections'][0]['lanes'][0]
    assert ln['left'] and ln['inside_mm'] == 0 and 'left lane 0' in env['summary']


def test_route_batch_call_budget_leaves_the_rest_not_tried(server, monkeypatch):
    import waymark.tools.routing as R
    clock = iter([0.0] + [0.0, 0.0] + [500.0] * 50)
    monkeypatch.setattr(R.time, 'perf_counter', lambda: next(clock))
    env, _ = call(server, 'route_batch', connections=opens(server)[:3], dry_run=True, time_budget_s=1)
    assert [r['status'] for r in env['connections']][1:] == ['NOT_TRIED', 'NOT_TRIED']
    assert 'call budget' in env['connections'][1]['error']


# ---------------------------------------------------------------------------- CHOICE (§4.4), on a made-up board
def pads(ref, x, y, net):
    return footprint(ref, x, y, [pad(1, 'smd', 'rect', 0, 0, 1, 1, net, extra=f'(uuid "{uuid.uuid4()}")')])


@pytest.fixture
def walls(tmp_path, drc_result):
    """A 12 x 18 board, small so the searches end well inside their time. WALL, once routed, is a track on F.Cu from
    the top edge down to y = 9: LINK must cross it with two vias or go round its end. BAR, once routed, spans the width."""
    items = [pads('W1', 6, 1, 'WALL'), pads('W2', 6, 9, 'WALL'), pads('L1', 3, 3, 'LINK'), pads('L2', 9, 3, 'LINK'),
             pads('D1', 7.6, 1, 'LATE'), pads('D2', 7.6, 7, 'LATE'), pads('B1', 1, 14, 'BAR'), pads('B2', 11, 14, 'BAR'),
             pads('C1', 3, 12, 'CROSS'), pads('C2', 3, 16, 'CROSS')]
    (tmp_path / 'proj').mkdir()
    b = make_board(tmp_path / 'proj', items, size=(12, 18), name='walls')
    c = Waymark(live=FakeLive(b, b.read_text()), run_root=tmp_path / 'runs', frozen=[], sleep=lambda s: None,
                drc_runner=FakeDrc(dict(drc_result, violations=[], unconnected_items=[])))
    c.board = str(b.resolve())
    return c


WALL = {'from': 'W1.1', 'to': 'W2.1'}
LINK = {'from': 'L1.1', 'to': 'L2.1'}      # straight across until WALL is there


def test_choice_held_then_chosen_with_commit_copper(walls):
    alone, _ = call(walls, 'route_batch', connections=[LINK], dry_run=True)
    assert alone['connections'][0]['via_count'] == 0 and alone['connections'][0]['choice'] is None
    env, _ = call(walls, 'route_batch', connections=[WALL, LINK])
    r = env['connections'][1]
    check_route_keys(r)
    assert env['connections'][0]['committed'] and len(walls.live.commits) == 1
    assert r['status'] == 'CHOICE' and r['choice'] == 'held' and not r['committed']
    assert r['via_count'] == 2 and r['length_mm'] < 8
    vf = r['via_free']
    assert vf['status'] == 'found, not used' and 14 < vf['length_mm'] < 25 and vf['route']['tracks']
    assert (f"CHOICE L1.1 -> L2.1 (via-free {vf['length_mm']} mm vs {r['length_mm']} mm with 2 vias)") in env['summary']
    env2, _ = call(walls, 'commit_copper', net=r['net'], tracks=r['tracks'], vias=r['vias'])   # the agent picks the default
    assert env2['status'] == 'COMMITTED'


def test_choice_past_max_holds_the_default_commits_and_the_alternative_is_reported(walls):
    env, _ = call(walls, 'route_batch', connections=[WALL, LINK], max_holds=0)
    r = env['connections'][1]
    assert r['status'] == 'REACHED' and r['choice'] == 'default_committed_at_cap' and r['committed']
    assert r['via_free']['route']['tracks'] and 'past max_holds' in env['summary'] and env['choices_past_cap'] == 1


def test_choice_use_default_authorises_it(walls):
    env, _ = call(walls, 'route_batch', connections=[WALL, LINK], on_choice='use_default', dry_run=True)
    r = env['connections'][1]
    assert r['status'] == 'REACHED' and r['choice'] == 'default_authorised' and r['via_free']['length_mm']


def test_choice_held_copper_is_reserved_and_order_refusals_name_the_route(walls):
    """Later connections are planned once, around the held default's copper; one that an earlier route of the call
    walls in is refused by order, naming the route to rip up."""
    conns = [WALL, LINK, {'from': 'D1.1', 'to': 'D2.1'}, {'from': 'B1.1', 'to': 'B2.1'},
             {'from': 'C1.1', 'to': 'C2.1', 'layers': ['F.Cu']}]
    env, _ = call(walls, 'route_batch', connections=conns)
    held, late = env['connections'][1:3]
    assert [r['status'] for r in env['connections']] == ['REACHED', 'CHOICE', 'REACHED', 'REACHED', 'BLOCKED']
    line = {k: unary_union([LineString([(s['x1'], s['y1']), (s['x2'], s['y2'])]) for s in r['tracks'] if s['layer'] == k])
            for r, k in ((held, 'F.Cu'), (held, 'B.Cu'))}
    for s in late['tracks']:
        assert LineString([(s['x1'], s['y1']), (s['x2'], s['y2'])]).distance(line[s['layer']]) > 0.39   # two half widths + 0.2
        assert all(Point(v['x'], v['y']).distance(LineString([(s['x1'], s['y1']), (s['x2'], s['y2'])])) > 0.59
                   for v in held['vias'])                     # the straight path would pass 0.5 from a via
    blocked = env['connections'][4]['refusal']
    assert blocked['cause'] == 'order' and blocked['blockers'][0]['planned']
    assert blocked['blockers'][0]['route'] == 'B1.1 -> B2.1' and 'rip up r3' in blocked['cause_text']
    assert env['committed'] == 3 and len(walls.live.commits) == 3


# ---------------------------------------------------------------------------- detail brief and check ids
def test_route_batch_brief_is_one_line_per_connection(server):
    env, _ = call(server, 'route_batch', brief=True, dry_run=True, connections=[
        {'from': 'R3.2', 'to': 'D1.2'}, {'from': 'J1.A5', 'to': 'R5.1'}, {'from': 'NOPE.1', 'to': 'D1.2'}])
    assert env['detail'] == 'brief' and 'connections' not in env and len(env['lines']) == 3
    assert env['lines'][0].startswith('0 R3.2 -> D1.2 (/LED_A): REACHED not committed (dry run), check_id c')
    assert env['lines'][2].startswith("2 NOPE.1 -> D1.2 (/LED_A): ERROR: no pad 'NOPE.1'")
    full, _ = call(server, 'route_batch', dry_run=True, connections=[{'from': 'R3.2', 'to': 'D1.2'}])
    assert full['detail'] == 'full' and full['connections'][0]['tracks']


def test_route_batch_dry_run_plan_commits_by_check_id(server):
    env, _ = call(server, 'route_batch', dry_run=True, connections=[{'from': 'R3.2', 'to': 'D1.2'}])
    r = env['connections'][0]
    assert r['status'] == 'REACHED' and r['check_id'] and server.live.commits == []
    env2, _ = call(server, 'commit_copper', check_id=r['check_id'])
    assert env2['status'] == 'COMMITTED' and len(env2['created']['tracks']) == len(r['tracks'])
    assert env2['check']['drc_reused'] is None            # the batch DRC held other plans: run it for this copper
    assert env2['check']['same_as'] == [r['check_id']]    # and it found what the dry run found: not repeated


# ---------------------------------------------------------------------------- to "copper"
def test_route_batch_to_copper_ends_on_the_calls_earlier_plan(server):
    env, _ = call(server, 'route_batch', connections=[{'from': 'U1.7', 'to': 'R2.1'}, {'from': 'R1.2', 'to': 'copper'}])
    a, b = env['connections']
    assert a['status'] == b['status'] == 'REACHED' and b['committed'] and b['to'] == 'copper' and b['to_pad'] is None
    tc = b['to_copper']
    assert tc['route'] == 'U1.7 -> R2.1' and tc['kind'] in ('track', 'via')
    end = (b['tracks'][-1]['x2'], b['tracks'][-1]['y2'])
    assert abs(end[0] - tc['x']) < 1e-6 and abs(end[1] - tc['y']) < 1e-6
    assert any(abs(end[1] - t['y1']) < 1e-6 or abs(end[0] - t['x1']) < 1e-6 for t in a['tracks'])  # on that copper
    assert server.live.commits[-1] == 'Waymark: route /DIS R1.2 -> copper'


def test_route_batch_to_copper_on_the_board_and_when_there_is_none(server):
    env, _ = call(server, 'route_batch', connections=[{'from': 'R1.2', 'to': 'copper'}])
    r = env['connections'][0]
    assert r['status'] == 'ERROR' and 'no copper of /DIS outside' in r['error']
    call(server, 'route_batch', connections=[{'from': 'U1.7', 'to': 'R2.1'}])
    env, _ = call(server, 'route_batch', brief=True, connections=[{'from': 'R1.2', 'to': 'copper'}])
    assert 'REACHED r2' in env['lines'][0] and 'ends on track ' in env['lines'][0]
    bad, _ = call(server, 'route_batch', connections=[{'from': 'copper', 'to': 'R1.2'}])
    assert bad['connections'][0]['status'] == 'ERROR' and 'target only' in bad['connections'][0]['error']


def test_node_budget_setting_replaces_wall_time(server, monkeypatch):
    """WAYMARK_NODE_BUDGET: the engine gets nodes per 10 s of time_budget_s, no wall-time limit."""
    import octiroute
    seen = []
    real = octiroute.route_one
    monkeypatch.setattr(octiroute, 'route_one', lambda b, spec, d, a: (seen.append(dict(spec)), real(b, spec, d, a))[1])
    server.node_budget = 2_000_000
    call(server, 'route_batch', dry_run=True, connections=[{'from': 'R3.2', 'to': 'D1.2', 'time_budget_s': 20}])
    assert seen[0]['node_budget'] == 4_000_000 and seen[0]['via_free_nodes'] == 400_000 and 'time_budget' not in seen[0]


def test_route_batch_stops_starting_connections_near_the_call_limit(server, monkeypatch):
    """Each connection takes 45 s (a fake clock): the second starts with 59 s left for planning, the third would
    not fit, so it and the rest are NOT_TRIED with an estimate of the time they need; the call stays under 110 s."""
    import octiroute
    import waymark.tools.routing as R
    now = [0.0]
    real = octiroute.route_one

    def slow(*a, **k):
        now[0] += 45.0
        return real(*a, **k)
    monkeypatch.setattr(R.time, 'perf_counter', lambda: now[0])
    monkeypatch.setattr(octiroute, 'route_one', slow)
    env, _ = call(server, 'route_batch', connections=opens(server)[:4], dry_run=True, brief=True)
    st = [ln.split(': ')[1].split(' ')[0] for ln in env['lines']]
    assert st[2:] == ['NOT_TRIED', 'NOT_TRIED'] and env['seconds'] < 110
    est = env['not_tried_estimate']
    assert est['connections'] == 2 and est['at_most_s'] == 24 and est['calls'] == 1
    assert 'the 2 not tried need about' in env['summary']
