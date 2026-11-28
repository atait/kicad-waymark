"""query: what copper and pads are where (docs/TOOLS.md §2.10). Read-only, from the live string.

Near a point (within a radius of the item's copper, exact shapes from octiroute's model), in a rectangle, or of
one part (its pads, and the tracks and vias that touch them). Every item comes with its kind, net, layers,
position, size and uuid; pads with their number, pin function and pin type; tracks and vias with the route id
Waymark committed them under, if any.
"""
from shapely.geometry import Point, box

from ..envelope import WaymarkError
from . import BOARD, Result, Tool, schema

KINDS = ('pad', 'track', 'via', 'zone', 'footprint')
LIMIT = 100
NUM = {'type': 'number'}


def _r(v):
    return round(v, 4)


class Geometry:
    """octiroute's exact shapes, by the board index's items: pads by (name, position), tracks and vias by uuid."""

    def __init__(self, octi):
        self.pads, self.by_uuid = {}, {}
        for it in octi.items:
            if it.kind == 'pad':
                self.pads[(it.label, round(it.pos[0], 4), round(it.pos[1], 4))] = it.geom
            elif it.kind in ('track', 'via') and getattr(it, 'uuid', None):
                g = self.by_uuid.get(it.uuid)
                self.by_uuid[it.uuid] = it.geom if g is None else g.union(it.geom)
        self.zones = octi.zones

    def pad(self, p):
        return self.pads.get((p['ref'], round(p['x'], 4), round(p['y'], 4))) or \
            Point(p['x'], p['y']).buffer(max(p['radius'], 1e-3))


def pad_out(p, idx):
    return {'kind': 'pad', 'ref': idx.pad_name(p), 'number': p['number'], 'net': p['net'], 'function': p['function'],
            'pintype': p['pintype'], 'layers': p['layers'], 'x': _r(p['x']), 'y': _r(p['y']),
            'size': p['size'], 'angle': p['angle'], 'shape': p['shape'], 'uuid': p['uuid']}


NO_NET = '<no net>'


def copper_out(d, route_of):
    if d['kind'] == 'via':
        out = {'kind': 'via', 'net': d['net'], 'x': _r(d['x']), 'y': _r(d['y']), 'size': d['size'], 'drill': d['drill']}
    else:
        out = {'kind': d['kind'], 'net': d['net'], 'layer': d['layer'], 'x1': _r(d['x1']), 'y1': _r(d['y1']),
               'x2': _r(d['x2']), 'y2': _r(d['y2']), 'width': d['width']}
    out.update(uuid=d['uuid'], route=route_of.get(d['uuid']), locked=d['locked'])
    return out


def query(ctx):
    p = ctx.params
    idx, octi, run = ctx.index(), ctx.octi(), ctx.run
    given = [k for k in ('near', 'region', 'part') if k in p]
    if not given and p.get('nets'):                        # nets alone: the whole board
        x1, y1, x2, y2 = octi.outline.bounds
        p = dict(p, region={'x1': x1 - 1, 'y1': y1 - 1, 'x2': x2 + 1, 'y2': y2 + 1})
        given = ['region']
    if len(given) != 1:
        raise WaymarkError('BAD_INPUT', 'give exactly one of near {x, y, radius}, region {x1, y1, x2, y2} or part '
                           '(or nets alone, for the whole board)')
    layers = set(p.get('layers') or idx.copper)
    bad = layers - set(idx.copper)
    if bad:
        raise WaymarkError('BAD_INPUT', f'not a copper layer of this board: {", ".join(sorted(bad))}')
    nets = set(p.get('nets') or [])
    if nets - idx.nets - {NO_NET}:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(sorted(nets - idx.nets - {NO_NET}))}')
    kinds = set(p.get('kinds') or KINDS)
    limit = p.get('limit', LIMIT)
    geo = ctx.server.cached('query_geometry', ctx.key, lambda: Geometry(octi))
    route_of = {it['uuid']: rid for rid, r in run.routes.items() for it in r['items']}

    def wanted(net, lays):
        return (not nets or (net or NO_NET) in nets) and bool(set(lays) & layers)
    tracks = list(idx.tracks.values())
    vias = list(idx.vias.values())
    found = []                                            # (sort key, item)
    if 'part' in p:
        refs = list(dict.fromkeys([p['part']] if isinstance(p['part'], str) else p['part']))
        missing = [r for r in refs if not any(f['ref'] == r for f in idx.footprints.values())]
        if missing or not refs:
            raise WaymarkError('BAD_INPUT', f'no part {", ".join(map(repr, missing)) or "given"} on the board')
        listed = set()                                    # copper joining two of the parts is listed once
        for ref in refs:
            f = next(f for f in idx.footprints.values() if f['ref'] == ref)
            pads = [q for q in idx.pads if q['footprint'] == ref]
            if 'footprint' in kinds:
                found.append(((0, len(found)), {'kind': 'footprint', 'ref': ref, 'x': f['at'][0], 'y': f['at'][1],
                                                'angle': f['at'][2], 'side': f['side'], 'locked': f['locked'],
                                                'uuid': f['uuid'], 'pads': len(pads)}))
            for q in sorted(pads, key=lambda q: _natural(q['number'])):
                if 'pad' in kinds and wanted(q['net'], q['layers']):
                    found.append(((1, len(found)), pad_out(q, idx)))
            shapes = [(geo.pad(q), set(q['layers']), q['net']) for q in pads]
            for d in tracks + vias:
                lays = [d['layer']] if d['kind'] != 'via' else d['layers']
                if d['uuid'] not in listed and (d['kind'] in kinds or (d['kind'] == 'arc' and 'track' in kinds)):
                    if wanted(d['net'], lays) and any(n == d['net'] and s & set(lays) and _geom(d, geo).intersects(g)
                                                      for g, s, n in shapes):
                        listed.add(d['uuid'])
                        found.append(((2, len(found)), copper_out(d, route_of)))
        where = f'part {refs[0]}' if len(refs) == 1 else f'parts {", ".join(refs)}'
    else:
        if 'near' in p:
            n = p['near']
            if n.get('radius', 1.0) <= 0:
                raise WaymarkError('BAD_INPUT', 'near.radius must be > 0')
            at, r = Point(n['x'], n['y']), n.get('radius', 1.0)
            area = at.buffer(r, 32)
            where = f"within {r:g} mm of ({n['x']:g}, {n['y']:g})"

            def key(g):
                return (round(g.distance(at), 4),)
        else:
            q = p['region']
            x1, x2 = sorted((q['x1'], q['x2']))
            y1, y2 = sorted((q['y1'], q['y2']))
            if x2 - x1 <= 0 or y2 - y1 <= 0:
                raise WaymarkError('BAD_INPUT', 'region is empty (zero width or height)')
            area = box(x1, y1, x2, y2)
            at = None
            where = f'in ({x1:g}, {y1:g})-({x2:g}, {y2:g})'

            def key(g):
                c = g.centroid
                return (round(c.y, 3), round(c.x, 3))
        if 'pad' in kinds:
            for q in idx.pads:
                g = geo.pad(q)
                if wanted(q['net'], q['layers']) and g.intersects(area):
                    item = pad_out(q, idx)
                    if at is not None:
                        item['distance'] = _r(g.distance(at))
                    found.append((key(g), item))
        for d in tracks + vias:
            lays = [d['layer']] if d['kind'] != 'via' else d['layers']
            if (d['kind'] in kinds or (d['kind'] == 'arc' and 'track' in kinds)) and wanted(d['net'], lays):
                g = _geom(d, geo)
                if g.intersects(area):
                    item = copper_out(d, route_of)
                    if at is not None:
                        item['distance'] = _r(g.distance(at))
                    found.append((key(g), item))
        if 'zone' in kinds:
            for z in geo.zones:
                if wanted(z['net'], z['layers']) and z['outline'].intersects(area):
                    found.append(((9e9,), {'kind': 'zone', 'net': z['net'], 'layers': z['layers'], 'name': z['name'],
                                           'contains': bool(at is not None and z['outline'].contains(at))}))
        if 'footprint' in kinds:
            for f in idx.footprints.values():
                if area.covers(Point(f['at'][0], f['at'][1])):
                    found.append(((9e9 + 1,), {'kind': 'footprint', 'ref': f['ref'], 'x': f['at'][0], 'y': f['at'][1],
                                               'angle': f['at'][2], 'side': f['side'], 'locked': f['locked'],
                                               'uuid': f['uuid']}))
        found.sort(key=lambda kv: kv[0])
    items = [it for _, it in found]
    counts = {}
    for it in items:
        counts[it['kind']] = counts.get(it['kind'], 0) + 1
    shown = ctx.cap(items, limit)
    summary = (f"{len(items)} item{'s' if len(items) != 1 else ''} {where}: "
               + (', '.join(f'{v} {k}{"s" if v != 1 else ""}' for k, v in counts.items()) or 'nothing')
               + (f'; first {limit} listed (limit)' if len(items) > limit else ''))
    return Result(summary, {'items': shown, 'counts': counts}, nets=tuple(sorted(nets)))


def _geom(d, geo):
    g = geo.by_uuid.get(d['uuid'])
    if g is not None:
        return g
    from shapely.geometry import LineString
    if d['kind'] == 'via':
        return Point(d['x'], d['y']).buffer(d['size'] / 2, 16)
    a, b = (d['x1'], d['y1']), (d['x2'], d['y2'])
    return (LineString([a, b]) if a != b else Point(a)).buffer(d['width'] / 2, 8)


def _natural(s):
    """Pad numbers in natural order: 2 before 10, A2 before A10."""
    import re
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', str(s))]


TOOLS = [
    Tool('query',
         'What is where: pads (number, net, pin function), tracks, vias, zones and parts near a point, in a '
         'rectangle, or of one part (its pads and the copper touching them), with positions, sizes and uuids. '
         'Read-only.',
         schema({'board': BOARD,
                 'near': {'type': 'object', 'description': '{x, y, radius (1)}: items whose copper is within radius; '
                          'nearest first, with distance.',
                          'properties': {'x': NUM, 'y': NUM, 'radius': NUM}, 'required': ['x', 'y'],
                          'additionalProperties': False},
                 'region': {'type': 'object', 'properties': {'x1': NUM, 'y1': NUM, 'x2': NUM, 'y2': NUM},
                            'required': ['x1', 'y1', 'x2', 'y2'], 'additionalProperties': False},
                 'part': {'type': ['string', 'array'], 'items': {'type': 'string'},
                          'description': 'A reference, e.g. U6, or a list of them.'},
                 'layers': {'type': 'array', 'items': {'type': 'string'}},
                 'nets': {'type': 'array', 'items': {'type': 'string'},
                          'description': 'Only these nets; "<no net>" for copper with none. Alone: the whole board.'},
                 'kinds': {'type': 'array', 'items': {'type': 'string', 'enum': list(KINDS)}},
                 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000, 'description': 'Default 100.'}}),
         query),
]
