"""Routing tools: route_batch (docs/TOOLS.md §2).

route_batch plans connections in the order given with octiroute, on a model of the live board to which
each planned route is added, so later connections walk around earlier ones (a refusal names them `planned`).
Then:
- the exact checker on every plan (octiroute check_plan, each route an obstacle to the others);
- one refill DRC on a temp copy holding every plan; a route whose copper is in a new DRC error is BLOCKED
  (reason drc), dropped, and the DRC re-run once on the rest: at most two refill DRCs per call;
- a material alternative (a via-free route found but not used, §4.4) is held as CHOICE, uncommitted, its
  default copper reserved for the rest of the call; at most max_holds per call, past it the default commits
  and the alternative is reported (§4.4). on_choice "use_default" authorises defaults in advance;
- each remaining REACHED route is committed as its own kipy commit, so its own undo step. The first
  EDITOR_BUSY stops committing: what was committed stays, the rest come back uncommitted (`partial`);
- open problems are measured once at the end (§4.3), from the call's own DRC when that DRC holds exactly
  the committed copper, else with the second DRC if one is left, else projected (and said so).
dry_run plans and checks everything and commits nothing. Nothing here saves the board.
A net entry {net, topology} becomes legs (../nets.py), planned one after another as connections of the call; a
leg that tees into a route dropped later in the call is dropped with it.
"""
import math
import time

from ..boardtext import BoardText, fingerprint
from ..connectivity import closes as closes_of, closes_text, islands_text, pour_islands, unconnected
from ..copper import insert_copper, matches
from ..drc import new_violations, problem as drc_problem
from ..envelope import WaymarkError
from ..live import materialize
from ..nets import TOPOLOGIES, NetEntry, tee_of, unfilled
from . import BOARD, Result, Tool, schema
from .edit import BLOCKER_KEYS, REFUSAL_KEYS, _plural, _sig, digest, register_plan
from .read import measure

NUM = {'type': 'number'}
POINT = {'type': 'object', 'properties': {'x': NUM, 'y': NUM, 'layer': {'type': 'string'}}, 'required': ['x', 'y'],
         'additionalProperties': False}
ENDPOINT = {'oneOf': [{'type': 'string'}, POINT], 'description': 'REF.PAD, REF.PAD@x,y, or {x, y, layer?} on net copper.'}
TO_END = {'oneOf': [{'type': 'string'}, POINT], 'description': 'As from, or "copper": the nearest copper of the net not '
          'yet joined to from (a via or a point on a track); or "pour": one stitch (a short track, and a via when the '
          "pour is on another layer) into the net's main pour as the last DRC refilled it."}
LANDMARK = {'type': 'object', 'properties': {'x': NUM, 'y': NUM, 'layer': {'type': 'string'},
                                             'layers_after': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1}},
            'required': ['x', 'y'], 'additionalProperties': False}
LANE = {'type': 'object', 'properties': {'path': {'type': 'array', 'minItems': 2, 'items': {
    'type': 'array', 'items': NUM, 'minItems': 2, 'maxItems': 2}}, 'layer': {'type': 'string'},
    'half_width': {'type': 'number', 'exclusiveMinimum': 0}, 'strength': {'type': 'number', 'minimum': 0, 'maximum': 1}},
    'required': ['path'], 'additionalProperties': False}
FIELDS = {
    'net': {'type': 'string', 'description': 'Only when neither end is a pad. Alone (no from/to): the whole net.'},
    'name': {'type': 'string', 'description': 'Default "FROM -> TO".'},
    'landmarks': {'type': 'array', 'items': LANDMARK, 'description': 'Pinned points in order. layer: leave on it (a via '
                  'there if needed); layers_after: allowed up to the next landmark.'},
    'layers': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'description': 'Allowed layers.'},
    'lanes': {'type': 'array', 'items': LANE, 'description': 'Soft corridors: a mm inside costs (1 - strength, default '
              '0.5); half_width defaults to width + clearance; leaving one is reported, not refused.'},
    'width': {'type': 'number', 'exclusiveMinimum': 0},
    'via': {'type': 'array', 'items': {'type': 'number', 'exclusiveMinimum': 0}, 'minItems': 2, 'maxItems': 2,
            'description': '[size, drill].'},
    'vias': {'type': 'boolean', 'description': 'false = no vias.'},
    'via_in_pad': {'type': 'boolean'},
    'time_budget_s': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 60, 'description': 'Default 10.'},
}
NET_FIELDS = {                                         # a whole-net entry (§4.17): {net, topology, ...}, no from/to
    'topology': {'type': 'string', 'enum': list(TOPOLOGIES), 'description': 'Net entry: steiner (default), chain, star, '
                 'trunk.'},
    'pads': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Net entry: these pads only; chain: in order.'},
    'hub': {'type': ['string', 'object'], 'description': 'star: a pad, or {x, y, layer}.'},
    'trunk': {'type': 'object', 'description': 'trunk: {route_ids} or a connection {from, to, landmarks...}.'},
}
CONNECTION = {'type': 'object', 'properties': {'from': ENDPOINT, 'to': TO_END, **FIELDS, **NET_FIELDS},
              'additionalProperties': False}
PAIR = dict(CONNECTION, properties={'from': ENDPOINT, 'to': TO_END, **FIELDS}, required=['from', 'to'])
DEFAULTS = {'type': 'object', 'additionalProperties': False,                      # the same fields, described once
            'properties': {k: {'type': 'array'} if k in ('landmarks', 'lanes') else         # items: checked merged
                           {kk: vv for kk, vv in v.items() if kk != 'description'} for k, v in FIELDS.items()}}
CALL_BUDGET_S, CALL_BUDGET_MAX_S = 110, 300         # the whole call, under the client's ~120 s tool-call limit
VIA_FREE_S = 2.0                                     # the via-free attempt after a route with vias (§4.4)
DETAIL = {'type': 'string', 'enum': ['brief', 'ids', 'full'],
          'description': 'brief (default): a line per connection; ids: + created uuids by route; full: every route '
                         'result with its copper.'}
VIA_FREE_KEYS = {'layer': None, 'found': False, 'used': False, 'status': None, 'seconds': 0.0, 'budget_s': None,
                 'result': None, 'stopped_by': None, 'cost': None, 'length_mm': None, 'allowance': None,
                 'with_vias': None, 'pours_cut': [], 'route': None, 'check_id': None}
KINDS = {'pad', 'track', 'arc', 'via', 'zone', 'graphic', 'keepout', 'hole', 'board_edge', 'mask_aperture',
         'thermal_spoke', 'layer'}
FOUND = {'wall': 'wall', 'near the target': 'near_target', 'near the closest point or the target': 'near_closest',
         'relaxed corridor': 'relaxed_corridor', 'landmark': 'landmark'}
LIMITS = {'blockers': 12, 'problems': 20, 'drc_new': 20}
CALL_TIME = 'not started: the call budget'           # NOT_TRIED for time; DEPENDS: a leg whose tee route was dropped
DEPENDS = 'not committed: it tees into '


# ---------------------------------------------------------------------------- shapes: docs/TOOLS.md <- octiroute
def _blocker(b, idx):
    """An octiroute blocker as the contract's (§3.5): enum kind and found, locked from the live board."""
    kind, ref = b.get('kind') or 'unknown', b.get('ref') or ''
    if kind not in KINDS:
        low = f'{kind} {ref}'.lower()
        kind = ('board_edge' if 'edge' in low else 'hole' if 'hole' in low or 'npth' in low else
                'keepout' if 'keepout' in low else 'pad' if 'pad' in low else 'unknown')
    d = idx.by_uuid.get(b.get('uuid')) if b.get('uuid') else None
    out = {k: b.get(k) for k in BLOCKER_KEYS}
    out.update(kind=kind, ref=ref, at=b.get('at'), planned=bool(b.get('planned')),
               locked=bool(d and d.get('locked')), found=FOUND.get(b.get('found'), None))
    if out['planned'] and out['route']:
        out['ref'] = f"planned {'via' if kind == 'via' else 'track'} of {out['route']}"
    return out


def _cause(ref):
    """§3.4: the first match, in this order."""
    bl = ref['blockers']
    if any(b['planned'] for b in bl):
        return 'order'
    it = ref.get('illegal_target') or {}
    if it.get('what') == 'landmark':
        return 'landmark'
    if any(b['kind'] == 'layer' for b in bl):
        return 'layers'
    if ref['reason'] in ('start_illegal', 'target_illegal'):
        return 'endpoint'
    if ref.get('timed_out') or ref.get('expansion_cap_hit'):
        return 'budget'
    if any(b['kind'] == 'mask_aperture' for b in bl) or any(p.get('kind') in ('mask_aperture', 'solder_mask_bridge')
                                                            for p in ref.get('problems') or []):
        return 'mask_aperture'
    if ref['reason'] == 'drc':
        return 'drc'
    return 'space'


def _cause_text(ref, cause, rid_of):
    bl = ref['blockers']
    first = bl[0] if bl else None
    side = {'start': 'the start side is walled off', 'target': 'the target side is walled off'}.get(ref.get('enclosed'))
    lead = side or {'walled_off': 'walled off', 'search_exhausted': 'no path found',
                    'start_illegal': 'the start is illegal', 'target_illegal': 'the target is illegal',
                    'check_failed': 'the plan fails the exact check', 'drc': 'the refill DRC objects'}[ref['reason']]
    if cause == 'order':
        p = next(b for b in bl if b['planned'])
        rid = rid_of.get(p['route'])
        return (f"{lead}; the nearest wall is the {p['ref']} (this call): reorder"
                + (f', or rip up {rid}' if rid else ''))
    if cause == 'landmark':
        it = ref['illegal_target']
        what = f"{first['ref']} on {first['layer']}" if first else 'another item'
        return f"landmark {it['index']} ({it['x']}, {it['y']}) is not usable ({what}); move the landmark"
    if cause == 'layers':
        lb = next(b for b in bl if b['kind'] == 'layer')
        return f"{lb['ref']}; check the pad's layers and the allowed layers ({lb['rule']})"
    if cause == 'endpoint':
        what = f"{first['ref']} ({first['net']}) on {first['layer']}, gap {first['distance']} mm, needs {first['clearance']}" \
            if first and first['distance'] is not None else (first['ref'] if first else 'another item')
        return f'{lead}: inside the clearance of {what}'
    if cause == 'budget':
        return f"{lead} within the time budget ({ref.get('budget_s')} s): raise time_budget_s (at most 60) or add landmarks"
    if cause == 'mask_aperture':
        return f'{lead}: a board-level mask aperture is in the way; keep the copper outside its outline'
    if cause == 'drc':
        kinds = sorted({p['kind'] for p in ref['problems']})
        hint = next((p['hint'] for p in ref['problems'] if p.get('hint')), None)
        if hint:
            return f"{lead} ({', '.join(kinds)}): {hint}"
        return f"{lead} ({', '.join(kinds)}): read refusal.problems and move the copper"
    near = ', '.join(f"{b['ref']} ({b['net']})" if b['net'] else b['ref'] for b in bl[:3])
    return f'{lead}; near {near}: a new landmark, another layer, or rip up' if near else f'{lead}: a new landmark or another layer'


def _refusal(raw, net, budget, idx, rid_of, note=None):
    """octiroute's refusal (or a server one) as the contract's (§3.4): every key, cause and cause_text."""
    ref = {k: raw.get(k) for k in REFUSAL_KEYS}
    ref.update(net=net, blockers=[_blocker(b, idx) for b in raw.get('blockers') or []][:LIMITS['blockers']],
               vias_tried=[dict(v, hit=_blocker(v['hit'], idx) if v.get('hit') else None)
                           for v in raw.get('vias_tried') or []],
               timed_out=bool(raw.get('timed_out')), expansion_cap_hit=bool(raw.get('expansion_cap_hit')),
               budget_s=raw.get('budget_s') if raw.get('budget_s') is not None else budget,
               problems=raw.get('problems') or [])
    if note:
        ref['note'] = f"{ref['note']}; {note}" if ref.get('note') else note
    ref['cause'] = _cause(ref)
    ref['cause_text'] = _cause_text(ref, ref['cause'], rid_of)
    return {k: ref[k] for k in REFUSAL_KEYS}


def _via_free(vf):
    if not vf:
        return None
    out = {k: vf.get(k, v) for k, v in VIA_FREE_KEYS.items()}
    out['found'], out['used'] = bool(out['found']), bool(out['used'])
    if out['route']:
        out['route'] = {k: out['route'].get(k) for k in ('tracks', 'vias', 'segments')}
    return out


def _lanes(rows):
    """Lane adherence, as octiroute reports it (inside_mm, lane_mm, followed_mm, left)."""
    return [dict(r) for r in rows]


def _check_raw(cr, c):
    """A check_failed refusal from the exact checker's problems. Problems that name no item (an acute corner,
    a segment off 45 degrees) become a blocker of their own; a problem at a landmark flags that landmark."""
    probs = cr['problems'][:LIMITS['problems']]
    bl = [dict(it, distance=pr['distance'], clearance=pr['clearance'], rule=pr['rule'], at=pr['at'])
          for pr in probs for it in pr['items']]
    bl += [{'kind': 'unknown', 'ref': pr['message'], 'net': None, 'layer': pr['layer'], 'at': pr['at'],
            'rule': pr['kind']} for pr in probs if not pr['items']]
    raw = {'reason': 'check_failed', 'problems': probs, 'blockers': bl}
    for k, lm in enumerate(c.get('landmarks', [])):
        if any(pr['at'] and abs(pr['at']['x'] - lm['x']) < 1e-4 and abs(pr['at']['y'] - lm['y']) < 1e-4 for pr in probs):
            raw['illegal_target'] = {'what': 'landmark', 'index': k, 'x': lm['x'], 'y': lm['y'], 'layer': lm.get('layer')}
            break
    return raw


# ---------------------------------------------------------------------------- "copper": the nearest copper of the net
COPPER_TARGET = 'copper'
COPPER_ANCHORS = 6


def copper_targets(board, net, start, extra=(), k=COPPER_ANCHORS):
    """Where a route to "copper" may end: the k pieces of `net`'s copper (vias, and the nearest point of
    each track) nearest the start that are not already joined to it, nearest first. `board` is an octiroute
    model (in route_batch it holds the call's earlier plans); `start` a pad spec or (x, y) point; `extra`
    [(geom, layers)] more copper joined to the start. Zone fills are not counted as
    joining (a refill decides them). Returns [{spec, kind, x, y, layer, uuid, route, distance_mm}]; raises
    ValueError when nothing qualifies."""
    from shapely.geometry import Point
    from shapely.ops import nearest_points
    from shapely.strtree import STRtree
    if isinstance(start, str):
        t = board.target(start)
        pts = [Point(p) for p, _, _ in t['anchors']]
        seeds = [(it.geom if it is not None else Point(p).buffer(1e-4), set(lay or [])) for p, lay, it in t['anchors']]
    else:
        pts = [Point(start[0], start[1])]
        seeds = [(pts[0].buffer(1e-4), set(board.copper_under(start, net)))]
    items = [it for it in board.items if it.net == net and it.kind in ('pad', 'track', 'arc', 'via')]
    geoms = [it.geom for it in items] + [g for g, _ in seeds] + [g for g, _ in extra]
    layers = [set(it.layers) for it in items] + [l for _, l in seeds] + [set(l) for _, l in extra]
    parent = list(range(len(geoms)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    tree = STRtree(geoms)
    for i, g in enumerate(geoms):
        for j in tree.query(g, predicate='intersects'):
            j = int(j)
            if j > i and layers[i] & layers[j]:
                parent[find(i)] = find(j)
    joined = {find(len(items) + i) for i in range(len(seeds) + len(extra))}
    cands = []
    for i, it in enumerate(items):
        if it.kind == 'pad' or find(i) in joined:
            continue
        ref = min(pts, key=lambda q: it.geom.distance(q))
        if it.kind == 'via':
            x, y, layer = it.core.x, it.core.y, None
        else:
            line = it.core if it.core is not None else it.geom.boundary
            q = nearest_points(line, ref)[0]
            x, y, layer = q.x, q.y, sorted(it.layers)[0]
        cands.append({'spec': f'{x:.6f},{y:.6f}' + (f',{layer}' if layer else ''), 'kind': it.kind, 'x': round(x, 6),
                      'y': round(y, 6), 'layer': layer, 'uuid': it.uuid, 'route': it.route,
                      'distance_mm': round(ref.distance(Point(x, y)), 3)})
    if not cands:
        raise ValueError(f'no copper of {net} outside what is already joined to the start: route to a pad instead')
    cands.sort(key=lambda c: c['distance_mm'])
    return cands[:k]


# ---------------------------------------------------------------------------- "pour": one stitch to the net's main pour
POUR_TARGET = 'pour'
POUR_REACH = 8.0          # mm from the start searched for a stitch spot
POUR_STEP = 0.25
POUR_ANCHORS = 10
POUR_VIA_COST = 1.0       # a spot that needs a via ranks as if this many mm further


def pour_targets(board, refilled, net, start, width, via):
    """Where one stitch may land to join `start` (a pad spec or (x, y)) to the net's main pour, as the refill DRC
    filled it: a point inside the main piece's fill on a layer the start is on (a track into the fill), or on
    another layer where a through via fits (a track, then one via). Nearest first, at most POUR_ANCHORS:
    [{spec, x, y, layer, via, distance_mm}]. Raises ValueError with what it found when there is nowhere."""
    import numpy as np
    import shapely
    import octiroute
    from ..nets import pour_pieces
    if refilled is None:
        raise ValueError('to "pour" needs the refilled board of the last DRC, which is gone: call board_status first')
    ps = pour_pieces(refilled, net)
    main = ps[0] if ps else None
    if main is None or not main['fills']:
        raise ValueError(f'{net} has no filled pour to stitch to (zones are made with Konnect, then refill_zones)')
    t = board.target(start) if isinstance(start, str) else None
    if t is not None:
        if board.pad_name(t['anchors'][0][2]) in main['pads'] and len(t['anchors']) == 1:
            raise ValueError(f'{start} is already on the main piece of the {net} pour')
        (sx, sy), lays = t['anchors'][0][0], set(t['anchors'][0][1] or board.copper)
    else:
        (sx, sy), lays = start, set(board.copper_under(start, net)) or set(board.copper)
    n = int(POUR_REACH / POUR_STEP)
    gx, gy = np.meshgrid(sx + POUR_STEP * np.arange(-n, n + 1), sy + POUR_STEP * np.arange(-n, n + 1))
    gx, gy = gx.ravel(), gy.ravel()
    d = np.hypot(gx - sx, gy - sy)
    keep = d <= POUR_REACH
    gx, gy, d = gx[keep], gy[keep], d[keep]
    rt = octiroute.Router(board, net, width, via[0], via[1], board.copper)
    track_layer = next(l for l in board.copper if l in lays)
    cands = []
    for lay, poly in main['fills']:
        same = lay in lays
        inner = poly.buffer(-((width if same else via[0]) / 2 + 0.05))
        if inner.is_empty:
            continue
        hit = shapely.contains_xy(inner, gx, gy)
        cands += [(float(d[i]) + (0.0 if same else POUR_VIA_COST), float(gx[i]), float(gy[i]), lay, not same)
                  for i in np.flatnonzero(hit)]
    cands.sort()
    out, seen = [], set()
    for rank, x, y, lay, needs_via in cands:
        if len(out) >= POUR_ANCHORS or len(seen) > 400:
            break
        if (round(x, 3), round(y, 3)) in seen:
            continue
        seen.add((round(x, 3), round(y, 3)))
        if needs_via and not rt.via_ok((x, y)):
            continue
        on = lay if not needs_via else track_layer
        out.append({'spec': f'{x:.6f},{y:.6f},{on}', 'x': round(x, 6), 'y': round(y, 6), 'layer': lay, 'via': needs_via,
                    'distance_mm': round(math.hypot(x - sx, y - sy), 3)})
    if not out:
        near = min((poly.distance(shapely.Point(sx, sy)), lay) for lay, poly in main['fills'])
        raise ValueError(f"no stitch spot within {POUR_REACH:g} mm of the start: the main piece of the {net} pour is "
                         f"{near[0]:.2f} mm away on {near[1]}" + ('' if not cands else
                         ', but no via fits where it is whole (clearances, holes or pads in the way)')
                         + '. Route to "copper", or see board_status islands')
    return out


def reached_copper(cands, tracks, vias, start):
    """Which of the copper targets a route reached: the one nearest its far end."""
    if tracks:
        a, b = (tracks[0]['x1'], tracks[0]['y1']), (tracks[-1]['x2'], tracks[-1]['y2'])
        end = b if math.dist(b, start) >= math.dist(a, start) else a
    elif vias:
        end = (vias[-1]['x'], vias[-1]['y'])
    else:
        return None
    c = min(cands, key=lambda c: math.dist((c['x'], c['y']), end))
    return {k: c[k] for k in ('kind', 'x', 'y', 'layer', 'uuid', 'route')}


def copper_text(tc):
    if not tc:
        return 'copper'
    where = f"({tc['x']:g}, {tc['y']:g}" + (f" {tc['layer']})" if tc['layer'] else ')')
    whose = f" of {tc['route']}" if tc['route'] else (f" {tc['uuid'][:8]}" if tc['uuid'] else '')
    return f"{tc['kind']}{whose} at {where}"


# ---------------------------------------------------------------------------- one connection
def _end_label(e):
    if isinstance(e, str):
        return e
    return f"({e['x']:g}, {e['y']:g})" + (f" {e['layer']}" if e.get('layer') else '')


def _end_spec(e):
    if isinstance(e, str):
        return e
    return f"{e['x']},{e['y']}" + (f",{e['layer']}" if e.get('layer') else '')


def engine_budget(spec, budget, nodes):
    """Wall-time budget, or (WAYMARK_NODE_BUDGET) nodes per 10 s of it: repeatable plans."""
    if nodes:
        spec.pop('time_budget', None)
        spec['node_budget'] = max(1, int(nodes * budget / 10.0))
        spec['via_free_nodes'] = max(1, nodes // 5)
    return spec


def _spec(c, idx, copper, budget):
    """The octiroute spec of one connection, or raise ValueError(message) for this connection's ERROR."""
    bad = [l for l in (c.get('layers') or []) + [lm['layer'] for lm in c.get('landmarks', []) if lm.get('layer')]
           + [l for lm in c.get('landmarks', []) for l in lm.get('layers_after') or []]
           + [ln['layer'] for ln in c.get('lanes', []) if ln.get('layer')] if l not in copper]
    if bad:
        raise ValueError(f'not a copper layer of this board: {", ".join(sorted(set(bad)))} (board has {", ".join(copper)})')
    if c['from'] == COPPER_TARGET:
        raise ValueError('"copper" is a target only (to), not a start')
    for e in (c['from'], c['to']):
        if isinstance(e, str) and ';' not in e and not idx.find_pads(e):
            raise ValueError(f'no pad {e!r} (use REF.PAD, e.g. U1.3, or REF.PAD@x,y)')
    if c.get('net') is not None and c['net'] not in idx.nets:
        raise ValueError(f"unknown net {c['net']!r}")
    spec = {'from': _end_spec(c['from']), 'to': _end_spec(c['to']), 'name': c['_name'],
            'waypoints': [{k: lm[k] for k in ('x', 'y', 'layer', 'layers_after') if k in lm}
                          for lm in c.get('landmarks', [])],
            'time_budget': budget}
    for k, o in (('net', 'net'), ('layers', 'layers'), ('lanes', 'lanes'), ('width', 'width'), ('via', 'via'),
                 ('vias', 'vias'), ('via_in_pad', 'allow_via_in_pad')):
        if k in c:
            spec[o] = c[k]
    return spec


def _net_of(c, idx):
    if c.get('net'):
        return c['net']
    for e in (c['from'], c['to']):
        if isinstance(e, str):
            pads = idx.find_pads(e)
            if pads and pads[0]['net']:
                return pads[0]['net']
    return None


def _empty(i, c, net):
    """A route result (§3.3) with every key, no copper."""
    return {'connection': i, 'leg': None, 'choice': None, 'name': c['_name'], 'net': net,
            'from': c.get('_from_label') or _end_label(c['from']), 'to': c.get('_to_label') or _end_label(c['to']),
            'from_pad': None,
            'to_pad': None, 'status': None, 'error': None,
            'width': c.get('width'), 'via': c.get('via'), 'layers': c.get('layers') or [],
            'landmarks': c.get('landmarks', []), 'lanes': [], 'tracks': [], 'vias': [], 'segments': 0, 'via_count': 0,
            'length_mm': 0, 'cost': 0, 'problems': [], 'refusal': None, 'via_free': None, 'drc': None,
            'committed': False, 'route_id': None, 'undo_message': None, 'created': {'tracks': [], 'vias': []},
            'pour_islands': [], 'check_id': None, 'to_copper': None, 'tee': None, 'joined': None, 'search': [],
            'seconds': 0.0}


def _joined(ctx, r, idx, tee_uuid=None):
    """True when KiCad's connectivity joins a committed route's two ends (pads, or the copper it ended on; for a
    net's leg, the copper it tees into), False when it doesn't, None when KiCad can't say."""
    def uuid_of(spec):
        pads = idx.find_pads(spec) if isinstance(spec, str) else []
        return pads[0]['uuid'] if len(pads) == 1 else None
    a = tee_uuid or uuid_of(r['from_pad'])
    b = uuid_of(r['to_pad']) if r['to_pad'] else (r['to_copper'] or {}).get('uuid')
    if not a or not b:
        return None
    group = ctx.live_connected(a)
    return None if group is None else b in group


# ---------------------------------------------------------------------------- the DRC of planned copper
def _drc(ctx, routes, tag):
    """Refill DRC of the live board plus `routes` (each {net, name, tracks, vias}). Returns the new problems per
    route name (errors and warnings; vs the board alone), the problems no item names a route for (attributed to
    the route whose copper is nearest), open problems if exactly this copper were committed, and seconds."""
    from shapely.geometry import LineString, Point
    run, idx = ctx.run, ctx.index()
    before = measure(ctx, record=False)
    text, created = insert_copper(ctx.text, routes, idx.copper)
    d = run.dir / 'batch' / f'{ctx.call:04d}_{tag}'
    files = materialize(text, ctx.board, d, project_dir=ctx.project_dir, pro=ctx.rules['pro'])
    after, secs = ctx.server.drc_runner(files['pcb'], d / 'drc.json')
    run.drc_runs += 1
    run.drc_seconds += secs
    planned = {c['uuid']: c for c in created}
    mine = ctx.created_uuids | set(planned)
    idx2 = BoardText(text)
    geo = {r['name']: [LineString([(t['x1'], t['y1']), (t['x2'], t['y2'])]).buffer(t['width'] / 2) for t in r['tracks']]
           + [Point(v['x'], v['y']).buffer(v['size'] / 2) for v in r['vias']] for r in routes}
    per = {r['name']: [] for r in routes}
    for v in new_violations(after, before.drc, created_uuids=mine):
        p = drc_problem(v, idx2, True)
        owners = []
        for it in p['items']:
            c = planned.get(it['uuid'])
            if c is not None:
                it['ref'] = f"planned {c['kind']} of {c['route']}"
                owners.append(c['route'])
        if not owners and p['at'] and geo:             # e.g. starved_thermal names a pad and a zone, not our copper
            at = Point(p['at']['x'], p['at']['y'])
            near = min(geo, key=lambda n: min((g.distance(at) for g in geo[n]), default=1e9))
            owners = [near]
            p['message'] += f' (attributed to {near}, the planned copper nearest it)'
        for o in dict.fromkeys(owners):
            per[o].append(dict(p, route=o))
    vs_base = new_violations(after, run.baseline, created_uuids=mine)
    unc_after = unconnected(after, idx2)
    open_if = len(unc_after) + sum(1 for v in vs_base if v.get('severity') == 'error')
    islands = {r['name']: [] for r in routes}             # pour islands, each to the planned copper nearest it
    for isl in pour_islands(before.open, unc_after, [p for lst in per.values() for p in lst], idx2):
        if isl['at'].get('x') is not None and geo:
            at = Point(isl['at']['x'], isl['at']['y'])
            near = min(geo, key=lambda n: min((g.distance(at) for g in geo[n]), default=1e9))
            if not any(i['message'] == isl['message'] for i in islands[near]):
                islands[near].append(dict(isl, route=near))
    return {'per': per, 'open_if': open_if, 'seconds': secs, 'names': {r['name'] for r in routes},
            'islands': islands, 'open': unc_after}


# ---------------------------------------------------------------------------- route_batch
def route_batch(ctx):
    import octiroute
    p, run = ctx.params, ctx.run
    t_call = time.perf_counter()
    dry = bool(p.get('dry_run'))
    call_budget = min(p.get('time_budget_s', CALL_BUDGET_S), CALL_BUDGET_MAX_S)
    max_holds = p.get('max_holds', 3)
    on_choice = p.get('on_choice', 'hold')
    stop_at = p.get('stop_at_first', 'never')
    idx = ctx.index()
    if run.baseline is None:
        measure(ctx)                                       # the first DRC is the baseline (§4.3)
    m0 = measure(ctx, record=False)
    before = m0.now
    defaults = p.get('defaults', {})
    entries = []
    names = {}
    import jsonschema
    for i, c in enumerate(p['connections']):
        whole = 'from' not in c and 'to' not in c
        c = {**defaults, **c}
        if whole:                                          # a whole-net entry (§4.17)
            if 'net' not in c:
                raise WaymarkError('BAD_INPUT', f'connections.{i}: give from and to, or net (a whole net)')
            c.pop('from', None), c.pop('to', None)
            schema_ = CONNECTION
        else:
            extra = sorted(k for k in NET_FIELDS if k in c)
            if extra:
                raise WaymarkError('BAD_INPUT', f'connections.{i}: {", ".join(extra)} only on a net entry (net, no from/to)')
            schema_ = PAIR
        err = next(jsonschema.Draft202012Validator(schema_).iter_errors(c), None)
        if err is not None:                                # a default's landmarks or lanes (the schema has them loose)
            where = '.'.join(str(x) for x in err.path)
            raise WaymarkError('BAD_INPUT', f'connections.{i} (with defaults) {where}: {err.message}')
        if whole:
            t, hub = c.get('trunk'), c.get('hub')
            for what, val, sch in (('trunk', t, PAIR), ('hub', hub, POINT)):
                if isinstance(val, dict) and (what == 'hub' or 'from' in val or 'to' in val):
                    err = next(jsonschema.Draft202012Validator(sch).iter_errors(val), None)
                    if err is not None:
                        raise WaymarkError('BAD_INPUT', f"connections.{i}.{what} {'.'.join(map(str, err.path))}: {err.message}")
            entries.append(dict(c, _name=c.get('name') or f"{c['net']} ({c.get('topology', 'steiner')})", _whole=True))
            continue
        name = c.get('name') or f"{_end_label(c['from'])} -> {_end_label(c['to'])}"
        if name in names:
            name = f'{name} #{i}'
        names[name] = i
        entries.append(dict(c, _name=name))
    board = octiroute.Board(ctx.materialized()['pcb'])     # this call's own model: planned routes are added to it
    rid_of = {}                                            # planned routes of this call get no route id until committed
    conns, results, plans, flagged = [], [], {}, {}        # conns[i]: the connection of results[i] (legs included)
    held, deps = set(), {}                                 # CHOICE route names; row -> names of the routes it tees into
    st = {'holds': 0, 'stopped': None, 'over': 1.0}        # holds so far; why the rest isn't started; worst overrun
    notes, took = [], []
    # Time (§2.5 step 0): after planning come the DRC (up to two), the commits and the pane, so planning stops early
    # enough for them; a connection starts only if its own budget fits what is left (the first always starts).
    drc_s = (run.drc_seconds / run.drc_runs) if run.drc_runs else 5.0
    reserve = min(2 * drc_s + 0.3 * len(entries) + 2.0, 0.3 * call_budget)
    plan_by = call_budget - reserve

    def plan(c, entry, leg=None):
        """Plan one connection (a pair, or a leg of a net entry) as results[len(results)]."""
        i = len(results)
        if c['_name'] in names and names[c['_name']] != i and leg is not None:
            c = dict(c, _name=f"{c['_name']} #{i}")
        names[c['_name']] = i
        conns.append(c)
        net = _net_of(c, idx)
        r = _empty(entry, c, net)
        r['leg'] = leg
        results.append(r)
        left = plan_by - (time.perf_counter() - t_call)
        need = c.get('time_budget_s', 10.0) + VIA_FREE_S + st['over']
        if not st['stopped'] and (left <= 0 or (left < need and i > 0)):
            st['stopped'] = (f'{CALL_TIME} ({call_budget:g} s, of which {reserve:.0f} s kept for the DRC '
                             f'and commits) had {max(left, 0):.0f} s left for planning, and a connection needs up to its '
                             'time_budget_s + via-free try')
        if st['stopped']:
            r['status'] = 'NOT_TRIED'
            r['error'] = st['stopped']
            return r
        if net is not None and net in ctx.frozen:
            r.update(status='ERROR', error=f'FROZEN: {net} is frozen (WAYMARK_FROZEN_NETS)')
            return r
        budget = min(c.get('time_budget_s', 10.0), max(left, 1.0))
        cands = pour = None
        try:
            if c['to'] == POUR_TARGET:                       # one stitch into the net's main pour (§4.11)
                if net is None:
                    raise ValueError('to "pour" needs from to be a pad of the net, or net')
                start = c['from'] if isinstance(c['from'], str) else (c['from']['x'], c['from']['y'])
                w0, vd0, vdr0 = board.net_rules(net)
                try:
                    pour = pour_targets(board, ctx.refilled(), net, start, c.get('width', w0), c.get('via', [vd0, vdr0]))
                except SystemExit as e:
                    raise ValueError(str(e).replace('octiroute: ', ''))
                c = dict(c, to=';'.join(t['spec'] for t in pour) + ';', net=net, vias=False)
            elif c['to'] == COPPER_TARGET:                   # the nearest copper of the net not joined to from
                if net is None:
                    raise ValueError('to "copper" needs from to be a pad of the net, or net')
                start = c['from'] if isinstance(c['from'], str) else (c['from']['x'], c['from']['y'])
                try:
                    cands = copper_targets(board, net, start)
                except SystemExit as e:
                    raise ValueError(str(e).replace('octiroute: ', ''))
                c = dict(c, to=';'.join(t['spec'] for t in cands) + ';', net=net)     # ';': points, never a pad
            spec = engine_budget(_spec(c, idx, idx.copper, budget), c.get('time_budget_s', 10.0), ctx.server.node_budget)
        except ValueError as e:
            r.update(status='ERROR', error=str(e))
            return r
        t_conn = time.perf_counter()
        res, _ = octiroute.route_one(board, spec, {}, None)
        took.append(time.perf_counter() - t_conn)
        st['over'] = max(st['over'], took[-1] - budget - VIA_FREE_S)
        if pour is not None and res['status'] in ('ok', 'ok_with_problems') and res['tracks']:
            a, b = (res['tracks'][0]['x1'], res['tracks'][0]['y1']), (res['tracks'][-1]['x2'], res['tracks'][-1]['y2'])
            hit = min(pour, key=lambda t: min(math.dist((t['x'], t['y']), a), math.dist((t['x'], t['y']), b)))
            if hit['via']:                                 # the stitch itself
                w0, vd0, vdr0 = board.net_rules(net)
                vd, vdr = c.get('via', [vd0, vdr0])
                res['vias'] = res['vias'] + [{'x': hit['x'], 'y': hit['y'], 'size': vd, 'drill': vdr}]
                res['via_count'] = len(res['vias'])
            res['to_pad'] = None
            r['to_copper'] = {'kind': 'pour', 'x': hit['x'], 'y': hit['y'], 'layer': hit['layer'], 'uuid': None, 'route': None}
        elif pour is not None:
            res['to_pad'] = None
        if cands is not None:
            t0 = res['tracks'][0] if res['tracks'] else None
            res['to_pad'] = None
            r['to_copper'] = reached_copper(cands, res['tracks'], res['vias'], (t0['x1'], t0['y1']) if t0 else
                                            (0.0, 0.0)) if res['status'] in ('ok', 'ok_with_problems') else None
            if res['status'] == 'unreachable':
                r['to_copper'] = None
        r.update({k: res[k] for k in ('net', 'from_pad', 'to_pad', 'width', 'via', 'layers', 'tracks', 'vias', 'segments',
                                      'via_count', 'length_mm', 'cost', 'search', 'seconds')})
        if c.get('_seeds') is not None:                    # a leg from a tree: where it tees in, not the list of starts
            r['tee'] = tee_of(board, c['_seeds'], res['tracks'], res['vias'])
            r['from_pad'] = r['from_pad'] if r['from_pad'] and ';' not in r['from_pad'] else None
            if r['to_pad'] and ';' in r['to_pad']:
                r['to_pad'] = None
            if r['tee'] and r['tee']['route']:
                deps[i] = {r['tee']['route']}
        r['lanes'] = _lanes(res['lanes'])
        r['via_free'] = _via_free(res['via_free'])
        if res['status'] == 'error':
            r.update(status='ERROR', error=res['error'], tracks=[], vias=[])
        elif res['status'] == 'unreachable':
            r.update(status='BLOCKED', refusal=_refusal(res['refusal'], r['net'], budget, idx, rid_of))
        elif res['status'] == 'ok_with_problems':          # the engine flags its own plan: not reserved, not REACHED
            r['status'] = 'BLOCKED'
            flagged[i] = {'net': r['net'], 'name': r['name'], 'tracks': r['tracks'], 'vias': r['vias']}
        else:
            r['status'] = 'REACHED'
            if r['via_free'] and r['via_free']['status'] == 'found, not used':
                if on_choice == 'use_default':
                    r['choice'] = 'default_authorised'
                elif st['holds'] < max_holds:
                    st['holds'] += 1
                    r.update(status='CHOICE', choice='held')
                    held.add(r['name'])
                else:
                    r['choice'] = 'default_committed_at_cap'
            board.add_route(r['net'], r['tracks'], r['vias'], name=r['name'])     # reserved for later connections
            plans[i] = {'net': r['net'], 'name': r['name'], 'tracks': r['tracks'], 'vias': r['vias']}
        if stop_at == 'blocked' and r['status'] not in ('REACHED', 'CHOICE'):
            st['stopped'] = f'stop_at_first: connection {entry} ({r["name"]}) was {r["status"]}'
        return r

    for e, c in enumerate(entries):
        if not c.get('_whole'):
            plan(c, e)
            continue
        try:
            if c['net'] not in idx.nets:
                raise ValueError(f"unknown net {c['net']!r}")
            if c['net'] in ctx.frozen:
                raise ValueError(f"FROZEN: {c['net']} is frozen (WAYMARK_FROZEN_NETS)")
            if not any(o['net'] == c['net'] for o in m0.open):
                notes.append(f"{c['_name']}: nothing to route (the refill DRC finds nothing open on {c['net']})")
                continue
            ne = NetEntry(board, c, run.routes)
            zs = sorted({f'{z} ({lay})' for z, lay, _ in unfilled(board, c['net'])})
            if zs:
                notes.append(f"{c['_name']}: {', '.join(zs)} has no fill on the board, so its outline was taken as "
                             'joining what it covers: refill_zones first for the true pieces')
        except ValueError as err:
            r = _empty(e, {**c, 'from': c['net'], 'to': c.get('topology', 'steiner')}, c['net'])
            r.update(status='ERROR', error=str(err), name=c['_name'])
            conns.append(c)
            results.append(r)
            continue
        k = 0
        while True:
            if st['stopped'] or ne.stop:
                why = st['stopped'] or f'not started: {ne.stop}'
                for name in ne.remaining():
                    r = _empty(e, {'from': name.split(' -> ')[0], 'to': name.split(' -> ')[-1], '_name': name}, c['net'])
                    r.update(status='NOT_TRIED', error=why, leg=k)
                    conns.append(dict(ne.fields, _name=name, net=c['net']))
                    results.append(r)
                    k += 1
                break
            leg = ne.next_leg(held)
            if leg is None:
                break
            r = plan(leg, e, k)
            ne.planned(leg, r)
            k += 1
        if k == 0:
            notes.append(f"{c['_name']}: nothing to route (its pads are already joined)")

    def drop_dependents():
        """A net's leg tees into copper planned earlier in the call; if that route was dropped, the leg would hang
        in the air: it isn't committed either (NOT_TRIED, error naming the route), and so on down the tree."""
        gone = {r['name'] for r in results if r['status'] in ('BLOCKED', 'NOT_TRIED', 'ERROR')}
        changed = True
        while changed:
            changed = False
            for i in list(plans):
                lost = deps.get(i, set()) & gone
                if lost:
                    r = results[i]
                    why = next(iter(sorted(lost)))
                    r.update(status='NOT_TRIED', choice=None, tracks=[], vias=[], segments=0, via_count=0,
                             error=f'{DEPENDS}{why}, which was not committed: route the net again')
                    del plans[i]
                    gone.add(r['name'])
                    changed = True

    # ---- the exact checker: plans the engine flagged, each alone; then every other plan, each an obstacle to the rest
    for i, fr in flagged.items():
        cr = octiroute.check_plan(octiroute.Board(ctx.materialized()['pcb']), [fr])['routes'][0]
        r = results[i]
        r['problems'] = cr['problems'][:LIMITS['problems']]
        r['warnings'] = (cr['warnings'] + cr['notes'])[:LIMITS['problems']]
        r['refusal'] = _refusal(_check_raw(cr, conns[i]), r['net'], None, idx, rid_of)
    if plans:
        chk = octiroute.check_plan(octiroute.Board(ctx.materialized()['pcb']), list(plans.values()))
        for i, cr in zip(list(plans), chk['routes']):
            r = results[i]
            r['problems'] = cr['problems'][:LIMITS['problems']]
            r['warnings'] = (cr['warnings'] + cr['notes'])[:LIMITS['problems']]
            if cr['problems']:
                r.update(status='BLOCKED', choice=None, refusal=_refusal(_check_raw(cr, conns[i]), r['net'], None, idx,
                                                                         rid_of))
                del plans[i]
    drop_dependents()

    # ---- the refill DRC: once on every plan; drop the routes it objects to, then once more on the rest
    drc_runs, drc_secs, last = 0, 0.0, None
    for attempt in (1, 2):
        if not plans:
            break
        last = _drc(ctx, list(plans.values()), f'drc{attempt}')
        drc_runs += 1
        drc_secs += last['seconds']
        bad = []
        for i in list(plans):
            r = results[i]
            mine = last['per'][r['name']]
            r['drc'] = {'ran': True, 'new': mine[:LIMITS['drc_new']]}
            r['pour_islands'] = last['islands'][r['name']]
            if any(pr['severity'] == 'error' for pr in mine):
                bad.append(i)
        if not bad:
            break
        for i in bad:
            r = results[i]
            errs = [pr for pr in r['drc']['new'] if pr['severity'] == 'error']
            raw = {'reason': 'drc', 'problems': errs,
                   'blockers': [dict(it, distance=pr['distance'], clearance=pr['clearance'], rule=pr['rule'])
                                for pr in errs for it in pr['items'] if not str(it.get('ref', '')).startswith('planned ')]
                   or [{'kind': 'unknown', 'ref': pr['message'], 'layer': pr['layer']} for pr in errs]}
            r.update(status='BLOCKED', choice=None, refusal=_refusal(raw, r['net'], None, idx, rid_of))
            del plans[i]
        drop_dependents()
        if attempt == 2:                                   # the rest was in a DRC whose errors were all theirs
            last = None
    drc_set = last['names'] if last else set()

    # ---- the human may have edited while we planned: check the plans again on the board as it is now (§2.5 step 5)
    commit_ids = [i for i in plans if results[i]['status'] == 'REACHED']
    if commit_ids and not dry:
        now_text = ctx.live.get_string()
        if fingerprint(now_text) != ctx.fp:
            notes.append('the board changed while planning; the plans were checked again on the new board')
            ctx.adopt(now_text)
            idx = ctx.index()
            chk = octiroute.check_plan(octiroute.Board(ctx.materialized()['pcb']), [plans[i] for i in commit_ids])
            for i, cr in zip(list(commit_ids), chk['routes']):
                if cr['problems']:
                    r = results[i]
                    r.update(status='BLOCKED', choice=None, refusal=_refusal(
                        _check_raw(cr, conns[i]), r['net'], None, idx, rid_of, note='the board changed while planning'))
                    commit_ids.remove(i)
                    del plans[i]
            drop_dependents()
            commit_ids = [i for i in commit_ids if i in plans]

    # ---- commit each REACHED route as its own undo step
    busy, committed = None, []
    if not dry:
        for i in commit_ids:
            r = results[i]
            msg = f"Waymark: route {r['net']} {r['from_pad'] or r['from']} -> {r['to_pad'] or r['to']}"
            try:
                made = ctx.live.create_copper([dict(t, net=r['net']) for t in r['tracks']],
                                              [dict(v, net=r['net']) for v in r['vias']], msg)
                run.fill_stale = True
            except WaymarkError as e:
                if e.code != 'EDITOR_BUSY':
                    if committed:                          # say what is on the board: this error is the whole reply
                        e.message += ('. Committed before that in this call: '
                                      + '; '.join(results[j]['undo_message'] for j in committed))
                    raise
                busy = e
                break
            rid = run.next_id('r', run.routes)
            run.routes[rid] = {'nets': [r['net']], 'name': r['name'], 'items': [], 'undo_message': msg, '_made': made}
            r.update(committed=True, route_id=rid, undo_message=msg,
                     created={'tracks': [m['uuid'] for m in made if m['kind'] == 'track'],
                              'vias': [m['uuid'] for m in made if m['kind'] == 'via']})
            rid_of[r['name']] = rid
            committed.append(i)
    verified = None
    if committed:
        ctx.adopt(ctx.live.get_string())
        idx2 = ctx.index()
        mism = []
        for i in committed:
            r = results[i]
            rec = run.routes[r['route_id']]
            made = rec.pop('_made')
            specs = [('track', t) for t in r['tracks']] + [('via', v) for v in r['vias']]
            for (kind, sp), m in zip(specs, made):
                d = idx2.by_uuid.get(m['uuid'])
                if not (matches(sp, kind, d, idx2.copper) and d['net'] == r['net']):
                    mism.append({'route_id': r['route_id'], 'uuid': m['uuid'], 'kind': kind, 'asked': sp, 'on_board': d})
                rec['items'].append({'uuid': m['uuid'], 'kind': m['kind'], 'net': r['net'], 'sig': _sig(d)})
            if len(made) != len(specs):
                mism.append({'route_id': r['route_id'], 'uuid': None, 'kind': None, 'asked': f'{len(specs)} items',
                             'on_board': f'{len(made)} created'})
            run.created |= {m['uuid'] for m in rec['items']}
        verified = {'ok': not mism, 'mismatches': mism[:20]}
    for r in results:                                      # refusals now name the committed routes' ids
        if r['refusal'] and r['refusal']['cause'] == 'order':
            r['refusal']['cause_text'] = _cause_text(r['refusal'], 'order', rid_of)


    # ---- open problems, once, at the end (§4.3)
    committed_names = {results[i]['name'] for i in committed}
    after, after_source, after_open = before, None, None
    if committed:
        if not busy and last is not None and drc_set == committed_names:
            after, after_source, after_open = last['open_if'], 'measured', last['open']   # exactly the committed copper
            run.measure(after)
        elif drc_runs < 2:
            m = measure(ctx)
            drc_runs += 1
            drc_secs += m.seconds
            after, after_source, after_open = m.now, 'measured', m.open
        else:
            held = len(drc_set - committed_names)
            after = (last['open_if'] + held) if last is not None else before - len(committed)
            after_source = 'projected'
            run.measure(after, source='projected')
            notes.append('open problems after is projected (the call\'s two DRCs are used); board_status measures it')
    closes, closed, named_ok = [], {}, True
    if committed:
        nets_done = {results[i]['net'] for i in committed}
        if after_open is not None:
            closes, closed, named_ok = closes_of(m0.open, after_open, nets_done, ctx.live_connected)
        for i in committed:                                # did KiCad join the two ends of each route?
            tee = results[i]['tee']
            if tee and tee['route'] in rid_of:             # it tees into a route of this call: that route's first item
                tee = dict(tee, uuid=next((m['uuid'] for m in run.routes[rid_of[tee['route']]]['items']), None))
            results[i]['joined'] = _joined(ctx, results[i], idx2, tee and tee['uuid'])

    # ---- the pane: the batch's copper over the live board
    pane, png = _pane(ctx, results)
    run.last_copper = {'routes': [{'net': r['net'], 'name': r['name'], 'tracks': r['tracks'], 'vias': r['vias']}
                                  for r in results if r['tracks']],
                       'check_id': f'batch (call {ctx.call})', 'ok_copper': not any(r['status'] == 'BLOCKED' for r in results),
                       'problems_at': [(pr['at']['x'], pr['at']['y']) for r in results for pr in r['problems'] + ((r['drc'] or {}).get('new') or [])
                                       if pr.get('at')]}

    # ---- check ids for what was planned but not committed (a CHOICE's two sides, a dry run, a busy editor), so
    # commit_copper(check_id) commits it without the copper being pasted back
    for r in results:
        if r['committed'] or r['status'] not in ('REACHED', 'CHOICE'):
            continue
        r['check_id'] = register_plan(run, ctx.key, ctx.call, [{'net': r['net'], 'name': r['name'], 'tracks': r['tracks'],
                                                               'vias': r['vias']}], 'route_batch',
                                      digest(r['problems'], r.get('warnings') or [], (r['drc'] or {}).get('new') or []))
        vf = r['via_free']
        if r['status'] == 'CHOICE' and vf and vf['route']:
            vf['check_id'] = register_plan(run, ctx.key, ctx.call, [{'net': r['net'], 'name': r['name'],
                                                                    'tracks': vf['route']['tracks'] or [],
                                                                    'vias': vf['route']['vias'] or []}], 'route_batch')
    islands = [i for r in results if r['committed'] or (dry and r['status'] == 'REACHED') for i in r['pour_islands']]
    counts = {s: sum(1 for r in results if r['status'] == s) for s in ('REACHED', 'CHOICE', 'BLOCKED', 'ERROR', 'NOT_TRIED')}
    rest = [conns[j] for j, r in enumerate(results) if r['status'] == 'NOT_TRIED' and r['error'].startswith(CALL_TIME)]
    if rest:
        notes.append(next(r['error'] for r in results if r['status'] == 'NOT_TRIED' and r['error'].startswith(CALL_TIME)))
    estimate = None
    if rest:
        typical = sorted(took)[len(took) // 2] if took else 10.0
        worst = sum(c.get('time_budget_s', 10.0) + VIA_FREE_S for c in rest)
        estimate = {'connections': len(rest), 'typical_s': round(min(typical * len(rest), worst), 1),
                    'at_most_s': round(worst, 1), 'calls': max(1, math.ceil(worst / max(plan_by, 1.0)))}
    fields = {'connections': results, 'committed': len(committed), 'undo_steps': len(committed),
              'choices': counts['CHOICE'], 'choices_past_cap': sum(1 for r in results if r['choice'] == 'default_committed_at_cap'),
              'blocked': counts['BLOCKED'], 'errors': counts['ERROR'], 'not_tried': counts['NOT_TRIED'],
              'drc': {'runs': drc_runs, 'seconds': round(drc_secs, 2)},
              'open_problems': {'before': before, 'after': after, 'after_source': after_source},
              'closes': closes, 'closed': closed, 'closes_verified': named_ok,
              'seconds': round(time.perf_counter() - t_call, 2), 'dry_run': dry, 'verified': verified,
              'notes': notes, 'pane_updated': pane, 'png_path': png, 'pour_islands': islands,
              'not_tried_estimate': estimate}
    summary = _summary(results, fields, dry, busy)
    detail = p.get('detail', 'brief')
    fields['route_ids'] = [results[i]['route_id'] for i in committed]
    if detail == 'ids':                                    # the created uuids, by route
        fields['created'] = {r['route_id']: r['created'] for r in results if r['committed']}
    if detail != 'full':                                   # one line per connection; the objects with full
        fields = {k: v for k, v in fields.items() if k not in ('connections', 'closes')}   # closes: in the summary
        fields['lines'] = [_line(r, dry) for r in results]
    fields['detail'] = detail
    nets = tuple(sorted({r['net'] for r in results if r['net']}))
    if busy is not None:
        not_done = [r['name'] for r in results if r['status'] == 'REACHED' and not r['committed']]
        busy.message = (f"{busy.message} Committed {len(committed)} of {len(commit_ids)} routes before the editor was "
                        f"busy; not committed: {', '.join(not_done)}. Their copper is in the reply: commit it with "
                        'commit_copper when the editor is idle (or route_batch again).')
        busy.details = dict(busy.details, committed=[results[i]['route_id'] for i in committed], not_committed=not_done)
        busy.fields = dict(fields, summary_detail=summary)
        raise busy
    return Result(summary, fields, nets=nets)


def _summary(results, f, dry, busy):
    n = len(results)
    parts = []
    if dry:
        reached = [r for r in results if r['status'] == 'REACHED']
        parts.append(f'dry run: {len(reached)} would commit ({_plural(len(reached), "undo step")}); nothing committed')
    else:
        parts.append(f"{f['committed']} committed ({_plural(f['undo_steps'], 'undo step')})")
    for r in results:
        if r['status'] == 'CHOICE':
            vf = r['via_free']
            parts.append(f"CHOICE {r['name']} (via-free {vf['length_mm']} mm vs {r['length_mm']} mm with "
                         f"{_plural(r['via_count'], 'via')})")
        if r['choice'] == 'default_committed_at_cap':
            parts.append(f"{r['name']}: default with {_plural(r['via_count'], 'via')} past max_holds; via-free "
                         f"{r['via_free']['length_mm']} mm reported")
    blocked = [r for r in results if r['status'] == 'BLOCKED']
    if blocked:
        parts.append(f'{len(blocked)} BLOCKED (' + '; '.join(f"{r['name']}: {r['refusal']['cause']}" for r in blocked[:3])
                     + (' …' if len(blocked) > 3 else '') + ')')
    for s in ('ERROR', 'NOT_TRIED'):
        k = sum(1 for r in results if r['status'] == s)
        if k:
            parts.append(f'{k} {s}')
    est = f.get('not_tried_estimate')
    if est:
        parts.append(f"the {est['connections']} not tried need about {est['typical_s']:g} s at this call's pace (at most "
                     f"{est['at_most_s']:g} s): {_plural(est['calls'], 'more call')}")
    left = [(r['name'], i, ln) for r in results for i, ln in enumerate(r['lanes']) if ln['left'] and r['tracks']]
    for name, i, ln in left[:3]:
        parts.append(f"{name} left lane {i} (followed {ln['followed_mm']} of {ln['lane_mm']} mm)")
    op = f['open_problems']
    tail = ''
    if not dry and f['committed']:
        tail = f"; open problems {op['before']} -> {op['after']}" + (' (projected)' if op['after_source'] == 'projected' else '')
        if op['after_source'] == 'measured':                # name only what isn't a committed route's own pair
            own = {frozenset((r['from_pad'], r['to_pad'])) for r in results if r['committed']}
            others = [c for c in f['closes'] if frozenset((c['from'], c['to'])) not in own]
            tail += closes_text(others, f['closed'], f['closes_verified'] or len(others) < len(f['closes']))
    if busy is not None:
        tail += '; stopped committing: EDITOR_BUSY'
    tail += islands_text(f['pour_islands'])
    return f"{_plural(n, 'connection')}: " + ', '.join(parts) + tail


def _line(r, dry):
    """One connection of a route_batch as one line (detail brief)."""
    head = f"{r['connection']}{'' if r['leg'] is None else '.' + str(r['leg'])} {r['name']}" + (
        f" ({r['net']})" if r['net'] and r['leg'] is None else '')
    st = r['status']

    def shape(tracks, vias, length):
        lays = sorted({t['layer'] for t in tracks})
        return f"{_plural(len(tracks), 'segment')}, {_plural(len(vias), 'via')}, {length} mm on {'+'.join(lays) or '-'}"
    if st == 'REACHED':
        out = f"{head}: REACHED " + (f"{r['route_id']}, " if r['committed'] else
                                     f"not committed{' (dry run)' if dry else ''}, check_id {r['check_id']}, ")
        out += shape(r['tracks'], r['vias'], r['length_mm'])
        if r['to_copper']:
            out += f"; ends on {copper_text(r['to_copper'])}"
        if r['tee']:
            out += f"; tees into {copper_text(r['tee']) if r['tee']['kind'] != 'pad' else r['from_pad']}"
        if r['joined'] is False:
            out += '; NOT joined in KiCad (its ends are not connected after the commit: see board_status)'
        if r['choice'] in ('default_authorised', 'default_committed_at_cap'):
            vf = r['via_free']
            out += f"; via-free {vf['length_mm']} mm on {vf['layer']} not taken ({r['choice']})"
    elif st == 'CHOICE':
        vf = r['via_free']
        out = (f"{head}: CHOICE: default {shape(r['tracks'], r['vias'], r['length_mm'])} (check_id {r['check_id']}) "
               f"or via-free {vf['length_mm']} mm on {vf['layer']} (check_id {vf['check_id']}): commit_copper your pick")
        cut = [c for c in vf['pours_cut'] or [] if c.get('islands_after', 0) > c.get('islands_before', 0)]
        if cut:
            out += '; the via-free one cuts ' + ', '.join(f"{c['zone']} {c['islands_before']}->{c['islands_after']} islands"
                                                        for c in cut[:2])
    elif st == 'BLOCKED':
        ref = r['refusal']
        out = f"{head}: BLOCKED {ref['reason']}/{ref['cause']}: {ref['cause_text']}"
    elif st == 'NOT_TRIED':
        out = f"{head}: NOT_TRIED " + ('(stop_at_first)' if r['error'].startswith('stop_at') else '(call time: see notes)'
                                       if r['error'].startswith(CALL_TIME) else r['error'])
    else:
        out = f"{head}: {st}: {r['error']}"
    warn = [w['kind'] for w in r.get('warnings') or []] + [d['kind'] for d in (r['drc'] or {}).get('new') or []
                                                            if d['severity'] == 'warning']
    if warn and st in ('REACHED', 'CHOICE'):
        out += f"; warnings: {', '.join(sorted(set(warn)))}"
    left = [i for i, ln in enumerate(r['lanes']) if ln['left'] and r['tracks']]
    if left:
        out += f"; left lane {', '.join(map(str, left))}"
    if r['pour_islands']:
        out += '; ' + '; '.join(i['message'] for i in r['pour_islands'][:2])
    return out


def _pane(ctx, results):
    """Redraw the viewer pane around the batch's copper (committed, held and dry-run alike)."""
    from pathlib import Path
    from ..render import board_bounds, render as draw, update_pane
    routes = [{'tracks': r['tracks'], 'vias': r['vias']} for r in results if r['tracks']]
    octi = ctx.octi()
    xs = [v for r in routes for t in r['tracks'] for v in (t['x1'], t['x2'])]
    ys = [v for r in routes for t in r['tracks'] for v in (t['y1'], t['y2'])]
    region = ({'x1': min(xs) - 3, 'y1': min(ys) - 3, 'x2': max(xs) + 3, 'y2': max(ys) + 3} if xs else board_bounds(octi))
    run = ctx.run
    run.renders += 1
    png = run.dir / f'render_{run.renders:04d}.png'
    st = {}
    for r in results:
        st[r['status']] = st.get(r['status'], 0) + 1
    title = f"{Path(ctx.board).name}  route_batch (call {ctx.call}): " + ', '.join(f'{v} {k}' for k, v in st.items())
    probs = [(pr['at']['x'], pr['at']['y']) for r in results for pr in r['problems'] + ((r['drc'] or {}).get('new') or [])
             if pr.get('at')]
    draw(octi, region, list(octi.copper), sorted({r['net'] for r in results if r['net'] and r['tracks']}), png,
         title=title, overlay={'routes': routes, 'problems_at': probs})
    return update_pane(ctx.run_root, png, title), str(png)


TOOLS = [
    Tool('route_batch',
         'Routes connections in order, each around the earlier ones; each REACHED route is checked (exact + '
         'refill DRC) and committed as its own undo step. A via-free detour alternative is held as CHOICE, not '
         'committed: commit_copper(check_id) your pick. dry_run commits nothing. {net, topology} routes a whole '
         'net, a leg per piece.',
         schema({'board': BOARD,
                 'connections': {'type': 'array', 'items': CONNECTION, 'minItems': 1, 'maxItems': 100},
                 'defaults': {**DEFAULTS, 'description': 'Fields for every connection that doesn\'t set its own.'},
                 'dry_run': {'type': 'boolean', 'description': 'Plan, check and DRC; commit nothing.'},
                 'stop_at_first': {'type': 'string', 'enum': ['never', 'blocked']},
                 'on_choice': {'type': 'string', 'enum': ['hold', 'use_default'], 'description': 'Default hold.'},
                 'max_holds': {'type': 'integer', 'minimum': 0, 'maximum': 100, 'description': 'Default 3.'},
                 'time_budget_s': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': CALL_BUDGET_MAX_S,
                                   'description': 'Whole call, default 120.'},
                 'detail': DETAIL},
                required=('board', 'connections')),
         route_batch),
]
