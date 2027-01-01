"""Unit tests of route_batch (contract §2.5) on saved board strings (FakeLive, no KiCad). The fixture board is
konnect-multivibraror L2 (6 open connections); the D7 cases use a copy of LSHM-breakout-v4 L1 from the
stripped corpus (read only), skipped if it isn't there."""
import gzip
import json
import shutil
from pathlib import Path

import pytest

from waymark.boardtext import BoardText
from waymark.server import Waymark
from waymark.tools.edit import BLOCKER_KEYS, REFUSAL_KEYS

from conftest import FakeDrc, FakeLive
from test_server import call

ROUTE_KEYS = ['connection', 'choice', 'name', 'net', 'from', 'to', 'from_pad', 'to_pad', 'status', 'error', 'width', 'via',
              'layers', 'landmarks', 'lanes', 'tracks', 'vias', 'segments', 'via_count', 'length_mm', 'cost', 'problems',
              'refusal', 'via_free', 'drc', 'committed', 'route_id', 'undo_message', 'created', 'search', 'seconds']
LSHM = Path(__file__).resolve().parent / 'data' / 'lshm-breakout-L1'      # a benchmark board, its copper partly stripped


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


# ---------------------------------------------------------------------------- D7 on LSHM-breakout-v4 L1
@pytest.fixture
def lshm(tmp_path):
    proj = tmp_path / 'lshm'
    proj.mkdir()
    b = proj / 'LSHM-breakout-v4.kicad_pcb'
    b.write_bytes(gzip.decompress((LSHM / 'LSHM-breakout-v4.kicad_pcb.gz').read_bytes()))
    shutil.copyfile(LSHM / 'LSHM-breakout-v4.kicad_pro', proj / 'LSHM-breakout-v4.kicad_pro')
    drc = json.loads(gzip.decompress((LSHM / 'drc_refill.json.gz').read_bytes()))
    c = Waymark(live=FakeLive(b, b.read_text()), run_root=tmp_path / 'runs', drc_runner=FakeDrc(drc), frozen=[],
                sleep=lambda s: None)
    c.board = str(b.resolve())
    return c


PIN20 = {'from': 'J5.39', 'to': 'J1.20'}
PIN19 = {'from': 'J5.37', 'to': 'J1.19'}      # its neighbour: routed first, it leaves PIN20 a via or a 142 mm detour


def test_d7_held_as_choice_then_chosen_with_commit_copper(lshm):
    alone, _ = call(lshm, 'route_batch', connections=[PIN20], dry_run=True)
    assert alone['connections'][0]['via_count'] == 0 and alone['connections'][0]['choice'] is None
    env, _ = call(lshm, 'route_batch', connections=[PIN19, PIN20])
    r = env['connections'][1]
    check_route_keys(r)
    assert env['connections'][0]['committed'] and len(lshm.live.commits) == 1
    assert r['status'] == 'CHOICE' and r['choice'] == 'held' and not r['committed']
    assert r['via_count'] == 1 and r['length_mm'] == pytest.approx(8.792)     # 8.783 on the per-route grids
    vf = r['via_free']
    assert vf['status'] == 'found, not used' and vf['length_mm'] == pytest.approx(141.874) and vf['route']['tracks']
    assert vf['pours_cut'] and 'CHOICE J5.39 -> J1.20 (via-free 141.874 mm vs 8.792 mm with 1 via)' in env['summary']
    env2, _ = call(lshm, 'commit_copper', net=r['net'], tracks=r['tracks'], vias=r['vias'])   # the agent picks the default
    assert env2['status'] == 'COMMITTED'


def test_d7_past_max_holds_the_default_commits_and_the_alternative_is_reported(lshm):
    env, _ = call(lshm, 'route_batch', connections=[PIN19, PIN20], max_holds=0)
    r = env['connections'][1]
    assert r['status'] == 'REACHED' and r['choice'] == 'default_committed_at_cap' and r['committed']
    assert r['via_free']['route']['tracks'] and 'past max_holds' in env['summary'] and env['choices_past_cap'] == 1


def test_d7_use_default_authorises_it(lshm):
    env, _ = call(lshm, 'route_batch', connections=[PIN19, PIN20], on_choice='use_default', dry_run=True)
    r = env['connections'][1]
    assert r['status'] == 'REACHED' and r['choice'] == 'default_authorised' and r['via_free']['length_mm']


def test_d7_holds_stay_a_single_line_of_plans(lshm):
    """The bench order on LSHM-breakout L1 (§2.5 example): the held default's copper is reserved, later connections
    are planned once around it, and J5.31 -> J1.16 is refused by order, naming the route to rip up."""
    conns = [{'from': u, 'to': v} for u, v in (('J1.14', 'J2.27'), ('J5.27', 'J1.14'), ('J1.16', 'J2.31'),
                                              ('J5.31', 'J1.16'), ('J1.19', 'J2.37'), ('J5.37', 'J1.19'),
                                              ('J1.20', 'J2.39'), ('J5.39', 'J1.20'))]
    env, _ = call(lshm, 'route_batch', connections=conns)
    st = [r['status'] for r in env['connections']]
    assert st == ['REACHED', 'REACHED', 'REACHED', 'BLOCKED', 'REACHED', 'REACHED', 'REACHED', 'CHOICE']
    blocked = env['connections'][3]['refusal']
    assert blocked['cause'] == 'order' and blocked['blockers'][0]['planned']
    assert blocked['blockers'][0]['route'] == 'J5.27 -> J1.14' and 'rip up r2' in blocked['cause_text']
    assert env['committed'] == 6 and len(lshm.live.commits) == 6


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
