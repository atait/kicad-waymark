"""Trust (Part A of the helmut_mainboard improvements): a commit's `closes` comes from KiCad after the commit, net
classes follow the project file and KiCad's live Board Setup, and a region rip-up names its nets."""
import copy
import json
from pathlib import Path

import pytest

from conftest import FakeDrc
from test_server import call
from test_edit import T

# /DIS has three pads: U1.7, R2.1, R1.2. The fixture's DRC lists U1.7 -> R2.1 and R2.1 -> R1.2 open.
R2_R1 = {'net': '/DIS', 'tracks': [T(125.5, 109.175, 125.5, 107.325)], 'vias': []}      # joins R2.1 to R1.2
U1_STUB = {'net': '/DIS', 'tracks': [T(120.665, 109.365, 121.5, 109.365)], 'vias': []}  # a stub off U1.7: joins nothing


def _dis_renamed(drc, pairs):
    """The fixture's DRC with /DIS's open connections named as `pairs` [(uuid_a, uuid_b)]."""
    out = copy.deepcopy(drc)
    keep = [u for u in out['unconnected_items'] if '[/DIS]' not in u['items'][0]['description']]
    items = {i['uuid']: i for u in drc['unconnected_items'] for i in u['items']}
    out['unconnected_items'] = keep + [{'items': [items[a], items[b]]} for a, b in pairs]
    return out


U17, R21, R12 = '219f1d47-c3ab-4f79-b050-2c3bd2fc2d3e', 'b7678acb-62d4-4beb-9d8c-3ca6b00f3864', \
    '6f771535-edd5-4b8b-8e69-280e17678d8a'


def test_commit_names_only_what_kicad_joins(server, drc_result):
    """After R2.1 -> R1.2 is joined, KiCad names the remaining /DIS link U1.7 -> R1.2. The old pairing claimed
    U1.7 -> R2.1 closed (it was the pair that vanished from the list); KiCad's connectivity says it isn't."""
    after = _dis_renamed(drc_result, [(U17, R12)])
    server.drc_runner = FakeDrc(drc_result, then=[drc_result, after, after])
    env, _ = call(server, 'commit_copper', **R2_R1)
    assert env['status'] == 'COMMITTED' and env['closed'] == {'/DIS': 1} and env['closes_verified']
    assert env['closes'] == [{'net': '/DIS', 'from': 'R2.1', 'to': 'R1.2'}]
    assert 'closes 1 (/DIS 1): R2.1 -> R1.2' in env['summary'] and 'U1.7 -> R2.1' not in env['summary']


def test_a_commit_that_closes_nothing_claims_nothing(server, drc_result):
    """A stub off U1.7, and a DRC that renames /DIS's links afterwards, and even counts one fewer: nothing is
    joined in KiCad, so nothing is named."""
    after = _dis_renamed(drc_result, [(U17, R12)])
    server.drc_runner = FakeDrc(drc_result, then=[drc_result, after, after])
    env, _ = call(server, 'commit_copper', **U1_STUB)
    assert env['status'] == 'COMMITTED' and env['closes'] == []
    assert 'U1.7 -> R2.1' not in env['summary'] and 'R2.1 -> R1.2' not in env['summary']


def test_without_kicad_connectivity_only_counts_are_given(server, drc_result):
    server.live.connectivity = False
    after = _dis_renamed(drc_result, [(U17, R12)])
    server.drc_runner = FakeDrc(drc_result, then=[drc_result, after, after])
    env, _ = call(server, 'commit_copper', **R2_R1)
    assert env['closes'] == [] and env['closed'] == {'/DIS': 1} and env['closes_verified'] is False
    assert 'KiCad could not name them' in env['summary']


def test_route_batch_says_whether_kicad_joined_each_route(server):
    env, _ = call(server, 'route_batch', connections=[{'from': 'R3.2', 'to': 'D1.2'}])
    r = env['connections'][0]
    assert r['committed'] and r['joined'] is True


# ---------------------------------------------------------------------------- net classes
def _plan(server, **kw):
    env, _ = call(server, 'route_batch', connections=[{'from': 'R3.2', 'to': 'D1.2'}], dry_run=True, **kw)
    r = env['connections'][0]
    return env, r['width'], r['via']


def test_a_netclass_pattern_changed_mid_session_reaches_the_next_plan(server, project):
    env, w, via = _plan(server)
    assert (w, via) == (0.2, [0.6, 0.3])
    pro = json.loads(project.with_suffix('.kicad_pro').read_text())
    ns = pro['net_settings']
    ns['classes'].append(dict(ns['classes'][0], name='Wide', track_width=0.3, via_diameter=0.7, via_drill=0.35,
                              priority=0))
    ns['netclass_patterns'].append({'netclass': 'Wide', 'pattern': '/LED_*'})
    project.with_suffix('.kicad_pro').write_text(json.dumps(pro))         # the human saved a Board Setup edit
    env, w, via = _plan(server)
    assert (w, via) == (0.3, [0.7, 0.35])
    assert env['board_changed'] and env['changes']['rules'] is not None and 'net classes' in env['summary']
    env, _ = call(server, 'board_status', nets=['/LED_A'])
    assert env['by_net'][0]['net_class'] == 'Wide' and env['board_changed'] is False


def test_kicads_live_netclasses_win_over_the_saved_file(server, project):
    """A Board Setup edit not yet saved: KiCad's live class for /LED_A (an effective class of its own) is used for
    the plan and written into the temp copies' .kicad_pro, so the refill DRC judges with it too."""
    live = {n: {'name': 'Default', 'track_width': 0.2, 'clearance': 0.2, 'via_diameter': 0.6, 'via_drill': 0.3}
            for n in ('/LED_A', '/DIS', '/OUT')}
    live.update({n: {'name': 'Power', 'track_width': 0.4, 'clearance': 0.2, 'via_diameter': 0.6, 'via_drill': 0.3}
                 for n in ('GND', '+5V')})
    server.live.live_classes = live
    env, w, via = _plan(server)
    assert (w, via) == (0.2, [0.6, 0.3]) and server.drc_runner.calls      # the same as the file: no patch
    live['/LED_A'] = {'name': 'Effective for net: /LED_A', 'track_width': 0.35, 'clearance': 0.25,
                      'via_diameter': 0.8, 'via_drill': 0.4}
    env, w, via = _plan(server)
    assert (w, via) == (0.35, [0.8, 0.4]) and env['changes']['rules']['nets'] == ['/LED_A']
    pro = json.loads((server.drc_runner.pcbs[-1]).with_suffix('.kicad_pro').read_text())
    assigned = pro['net_settings']['netclass_assignments']
    assert pro['net_settings']['netclass_patterns'] == [] and assigned['GND'] == ['Power']
    cls = {c['name']: c for c in pro['net_settings']['classes']}[assigned['/LED_A'][0]]
    assert (cls['track_width'], cls['clearance'], cls['via_diameter']) == (0.35, 0.25, 0.8)
    assert json.loads(project.with_suffix('.kicad_pro').read_text())['net_settings']['netclass_patterns']  # untouched


# ---------------------------------------------------------------------------- rip_up region
def test_region_rip_up_needs_nets_or_all(server):
    env, _ = call(server, 'rip_up', region={'x1': 100, 'y1': 100, 'x2': 130, 'y2': 120})
    assert env['error']['code'] == 'BAD_INPUT' and 'all: true' in env['error']['message']
    env, _ = call(server, 'rip_up', region={'x1': 100, 'y1': 100, 'x2': 130, 'y2': 120, 'nets': ['/OUT'], 'all': True})
    assert env['error']['code'] == 'BAD_INPUT'
    env, _ = call(server, 'rip_up', region={'x1': 100, 'y1': 100, 'x2': 130, 'y2': 120, 'all': True}, dry_run=True)
    assert env['ok'] and env['removed']['tracks'] > 0
