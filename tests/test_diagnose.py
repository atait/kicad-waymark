"""diagnose (Part D): read-only checks before routing."""
import json
from types import SimpleNamespace

from waymark import diagnose as D
from test_server import call
from test_edit import T

FINDING_KEYS = ['check', 'kind', 'severity', 'parts', 'pads', 'region', 'evidence', 'suggestion']


def _check_shape(env):
    for f in env['findings']:
        assert list(f) == FINDING_KEYS and f['suggestion']['who'] in ('human', 'Konnect', 'Waymark')
        assert f['severity'] in ('high', 'medium', 'low') and set(f['region']) == {'x1', 'y1', 'x2', 'y2'}


# ---------------------------------------------------------------------------- bus_order, on a synthetic bus
class _Idx:
    def __init__(self, functions):
        self.f = functions

    def find_pads(self, name):
        ref, num = name.split('.')
        return [{'ref': name, 'number': num, 'function': self.f.get(name), 'footprint': ref}]


def _bus(order_b, functions=None):
    """U1 pads 1..4 in a column at x = 0; U2 pads at x = 30 in the column order `order_b` (pad numbers)."""
    conns = []
    for k in range(4):
        a = {'pad': f'U1.{k + 1}', 'x': 0.0, 'y': 2.54 * k, 'layers': ['F.Cu'], 'kind': 'pad'}
        j = order_b.index(k + 1)
        b = {'pad': f'U2.{k + 1}', 'x': 30.0, 'y': 2.54 * j, 'layers': ['F.Cu'], 'kind': 'pad'}
        conns.append({'net': f'N{k + 1}', 'from': a, 'to': b, 'distance_mm': 30})
    return SimpleNamespace(conns=conns, idx=_Idx(functions or {}))


def test_bus_order_counts_the_crossings_of_a_reversed_bus():
    f, _ = D.bus_order(_bus([4, 3, 2, 1]))
    assert len(f) == 1 and f[0]['kind'] == 'crossing_bus' and f[0]['severity'] == 'high'
    ev = f[0]['evidence']
    assert ev['nets'] == 4 and ev['crossings'] == ev['max_crossings'] == 6
    assert f[0]['parts'] == ['U1', 'U2'] and f[0]['suggestion']['who'] == 'human'
    assert D.bus_order(_bus([1, 2, 3, 4]))[0] == []                       # in order: nothing to say
    f, _ = D.bus_order(_bus([2, 1, 3, 4]))
    assert f[0]['evidence']['crossings'] == 1 and f[0]['severity'] == 'medium'


def test_bus_order_names_interchangeable_pins_needing_confirmation():
    fn = {f'U1.{k}': f'GPIO{9 + k}_{k}' for k in range(1, 5)}               # KiCad's "name_number" form too
    f, _ = D.bus_order(_bus([4, 3, 2, 1], fn))
    sw = f[0]['evidence']['swappable_a']
    assert sw['family'] == 'GPIO' and sw['needs_confirmation'] and sw['crossings_after_swap'] == 0
    assert 'look interchangeable (needs confirmation)' in f[0]['suggestion']['text']
    assert D.swap_family('D2+_4', '4') == 'ESD channel' and D.swap_family('VCC_8', '8') is None


# ---------------------------------------------------------------------------- on the fixture board
def test_diagnose_reports_escapes_and_timings(server):
    env, _ = call(server, 'diagnose')
    assert env['ok'] and env['checks'] == ['bus_order', 'escape', 'netclass_fit', 'dead_copper']
    assert env['scope']['connections'] == 6 and env['scope']['layers'] == ['F.Cu', 'B.Cu']
    assert set(env['seconds']) >= {'bus_order', 'escape', 'netclass_fit', 'total'}
    _check_shape(env)
    env, _ = call(server, 'diagnose', checks=['impact'])
    assert env['error']['code'] == 'BAD_INPUT' and 'plan' in env['error']['message']
    env, _ = call(server, 'diagnose', nets=['/DIS'], parts=['U1'])
    assert env['error']['code'] == 'BAD_INPUT'


def test_escape_flags_a_walled_pad(server):
    """A ring of /OUT copper round R5.1 (/CC1): the pad has no way out on F.Cu."""
    x, y = 110.0, 107.325
    ring = [T(x - 1.1, y - 1.1, x + 1.1, y - 1.1), T(x + 1.1, y - 1.1, x + 1.1, y + 1.1),
            T(x + 1.1, y + 1.1, x - 1.1, y + 1.1), T(x - 1.1, y + 1.1, x - 1.1, y - 1.1)]
    server.live.text = server.live.text  # the board as it is
    from waymark.copper import insert_copper
    from waymark.boardtext import BoardText
    server.live.text, _ = insert_copper(server.live.text, [{'net': '/OUT', 'name': 'ring', 'tracks': ring, 'vias': []}],
                                        BoardText(server.live.text).copper)
    env, _ = call(server, 'diagnose', checks=['escape'], parts=['R5'])
    f = next(f for f in env['findings'] if f['pads'] == ['R5.1'])
    assert f['kind'] == 'no_escape' and f['severity'] == 'high' and f['evidence']['free_directions'] == []
    assert any(b.startswith('track ') for b in f['evidence']['blocked_by']) and f['suggestion']['who'] == 'Waymark'


def test_netclass_fit_names_the_pattern_that_made_a_net_too_wide(server, project):
    pro = json.loads(project.with_suffix('.kicad_pro').read_text())
    ns = pro['net_settings']
    ns['classes'].append(dict(ns['classes'][0], name='Fat', track_width=2.0, clearance=0.2, priority=0))
    ns['netclass_patterns'].append({'netclass': 'Fat', 'pattern': '/DI?'})
    project.with_suffix('.kicad_pro').write_text(json.dumps(pro))
    env, _ = call(server, 'diagnose', checks=['netclass_fit'], nets=['/DIS'])
    f = next(f for f in env['findings'] if f['kind'] == 'pad_exit' and f['pads'] == ['U1.7'])
    ev = f['evidence']
    assert ev['class'] == 'Fat' and ev['class_from'] == 'pattern "/DI?" -> Fat' and ev['narrow_exits'] > ev['exits']
    assert f['suggestion']['who'] == 'human' and 'Board Setup' in f['suggestion']['text']


def test_impact_finds_the_connection_a_plan_cuts_off(server):
    """A planned /OUT box round R5.1 cuts J1.A5 -> R5.1 (/CC1) off; the other open connections keep their path."""
    x, y = 110.0, 107.325
    ring = [T(x - 1.1, y - 1.1, x + 1.1, y - 1.1), T(x + 1.1, y - 1.1, x + 1.1, y + 1.1),
            T(x + 1.1, y + 1.1, x - 1.1, y + 1.1), T(x - 1.1, y + 1.1, x - 1.1, y - 1.1)]
    env, _ = call(server, 'check_copper', net='/OUT', tracks=ring, drc=False)
    env, _ = call(server, 'diagnose', checks=['impact'], plan=env['check_id'])
    _check_shape(env)
    cut = [f for f in env['findings'] if f['kind'] == 'cut']
    assert [f['evidence']['net'] for f in cut] == ['/CC1'] and set(cut[0]['pads']) == {'J1.A5', 'R5.1'}
    assert cut[0]['suggestion']['who'] == 'Waymark' and env['scope']['impact_connections_tried'] >= 1
