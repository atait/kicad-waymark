"""Whole-net entries of route_batch (docs/TOOLS.md §4.17): the pieces a net is in now, and the legs that join them.

A net entry {net, topology} becomes legs, each an ordinary connection planned on the call's model, so every leg
sees the copper planned before it:
- steiner (default): grow from the net's largest piece. Each leg starts from the whole tree (its pads, vias and
  points along its tracks) and ends on the nearest piece not yet joined;
- chain: pads[i] -> pads[i+1], pad to pad;
- star: each pad -> the hub;
- trunk: the trunk first (a connection, or route ids already committed); then each other piece from the trunk's
  tracks and vias only.
Pieces are found on the model's copper and zone fills: a fill joins the pads it touches, as in KiCad, but a leg
never starts or ends on a fill (a refill may move it). A leg's `tee` is the tree copper it starts on; when that
is copper planned earlier in the call, the leg depends on that route (route_batch drops it if that one is dropped).
"""
import math

import numpy as np
import shapely
from shapely.strtree import STRtree

TOPOLOGIES = ('steiner', 'chain', 'star', 'trunk')
SPACING = 0.5        # mm between the start points taken along a tree's tracks
SEEDS = 60           # at most this many start points per leg, those nearest the target
TARGETS = 12         # at most this many end points on a piece that has copper
LEG_FIELDS = ('layers', 'lanes', 'width', 'via', 'vias', 'via_in_pad', 'time_budget_s')


def unfilled(board, net):
    """The net's copper zones with no fill on the board: [(name, layer, outline)] (a zone not yet filled)."""
    have = {lay for n, lay, _ in board.fills() if n == net}
    return [(z['name'] or net, lay, z['outline']) for z in board.zones if z['net'] == net
            for lay in z['layers'] if lay not in have]


def pieces(board, net):
    """The net's copper as it stands, in joined pieces: [{'pads', 'copper', 'fill', 'length'}]. Pads, tracks and
    vias join where they overlap on a shared layer; a zone fill joins what it touches on its layer, and a zone with
    no fill yet joins by its outline (what a refill would roughly give). A piece made only of fill is left out."""
    items = [it for it in board.items if it.net == net and it.kind in ('pad', 'track', 'arc', 'via') and it.clr != 'hole']
    fills = [(poly, {lay}) for n, lay, poly in board.fills() if n == net]
    fills += [(outline, {lay}) for _, lay, outline in unfilled(board, net)]
    geoms = [it.geom for it in items] + [p for p, _ in fills]
    layers = [it.layers for it in items] + [l for _, l in fills]
    parent = list(range(len(geoms)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    if geoms:
        tree = STRtree(geoms)
        for i, g in enumerate(geoms):
            for j in tree.query(g, predicate='intersects'):
                j = int(j)
                if j > i and layers[i] & layers[j]:
                    parent[find(i)] = find(j)
    groups = {}
    for i, it in enumerate(items):
        groups.setdefault(find(i), []).append(it)
    filled = {find(len(items) + k) for k in range(len(fills))}
    out = []
    for root, its in groups.items():
        pads = [it for it in its if it.kind == 'pad']
        copper = [it for it in its if it.kind != 'pad']
        out.append({'pads': pads, 'copper': copper, 'fill': root in filled,
                    'length': sum(it.core.length for it in copper if it.kind != 'via' and it.core is not None)})
    return out


def points(board, piece, keep=lambda it: True, pads=True):
    """Where a leg may start or end on a piece: [(x, y, spec, item)]: pad anchors (as pad names), via centres and
    points every SPACING mm along track centrelines (as x,y,LAYER). keep(item) filters the tracks and vias."""
    out = []
    if pads:
        out += [(it.pos[0], it.pos[1], board.pad_name(it), it) for it in piece['pads']]
    for it in piece['copper']:
        if not keep(it) or it.core is None:
            continue
        if it.kind == 'via':
            out.append((it.core.x, it.core.y, f'{it.core.x:.4f},{it.core.y:.4f},' + '|'.join(board.copper), it))
            continue
        line, lay = it.core, '|'.join(l for l in board.copper if l in it.layers)
        n = max(1, int(line.length / SPACING))
        for k in range(n + 1):
            q = line.interpolate(k / n, normalized=True)
            out.append((q.x, q.y, f'{q.x:.4f},{q.y:.4f},{lay}', it))
    return out


def distances(src, dst):
    """The distance from each point of src to the nearest point of dst."""
    a, b = (shapely.points([(p[0], p[1]) for p in pts]) for pts in (src, dst))
    return STRtree(b).query_nearest(a, return_distance=True, all_matches=False)[1]


def nearest(src, dst, k):
    """The k points of src nearest any point of dst, nearest first, within reach of the closest: [(d, point)]."""
    if not src or not dst:
        return []
    d = distances(src, dst)
    order = np.argsort(d, kind='stable')
    reach = d[order[0]] + max(5.0, d[order[0]])
    return [(float(d[i]), src[i]) for i in order[:k] if d[i] <= reach]


def gap(a, b):
    """The shortest distance between two point lists."""
    if not a or not b:
        return math.inf
    return float(distances(a, b).min())


def tee_of(board, seeds, tracks, vias):
    """The seed a planned leg starts on (the route end nearest a seed), as {kind, x, y, layer, uuid, route}."""
    if tracks:
        ends = [(tracks[0]['x1'], tracks[0]['y1']), (tracks[-1]['x2'], tracks[-1]['y2'])]
    elif vias:
        ends = [(vias[0]['x'], vias[0]['y'])]
    else:
        return None
    from shapely.geometry import Point
    best = min(((math.dist(e, (s[0], s[1])), s) for e in ends for s in seeds), key=lambda t: t[0], default=None)
    if best is None or best[0] > 0.05:            # the route lands inside the seed's copper (a pad entry is tidied)
        inside = [(math.dist(e, (s[0], s[1])), s) for e in ends for s in seeds if s[3].dist(Point(e)) <= 1e-4]
        best = min(inside, key=lambda t: t[0], default=None)
        if best is None:
            return None
    x, y, _, it = best[1]
    layer = sorted(it.layers, key=board.copper.index)[0] if it.kind in ('track', 'arc') else None
    return {'kind': 'track' if it.kind == 'arc' else it.kind, 'x': round(x, 4), 'y': round(y, 4), 'layer': layer,
            'uuid': it.uuid, 'route': it.route}


class NetEntry:
    """One {net, topology} entry of a route_batch: next_leg() gives the next connection to plan (or None),
    planned() takes its result. Raises ValueError for a bad entry (that entry's ERROR)."""

    def __init__(self, board, entry, routes):
        self.board, self.net = board, entry['net']
        self.topo = entry.get('topology', 'steiner')
        self.fields = {k: entry[k] for k in LEG_FIELDS if k in entry}
        if entry.get('landmarks'):
            raise ValueError('landmarks belong to one connection: give them to the trunk, or route that link alone')
        self.k, self.done = 0, set()                  # legs given; piece keys tried (failed, or not tried)
        self.target = None                            # the piece key of the last leg given
        self.trunk_name, self.trunk_uuids, self.stop = None, None, None
        self.root = None                              # the pad (name) the tree grows from
        self.walled = set()                           # roots of trees found walled in: the tree can't grow
        self.pads = list(entry.get('pads') or [])
        known = {board.pad_name(it) for it in board.items if it.kind == 'pad' and it.net == self.net}
        if not known:
            raise ValueError(f'{self.net} has no pads')
        for p in self.pads:
            if p not in known:
                hits = [n for n in known if n == p or n.startswith(p + '@')]
                if not hits:
                    raise ValueError(f'{p} is not a pad of {self.net}')
        self.hub = entry.get('hub')
        if self.topo == 'chain' and len(self.pads) < 2:
            raise ValueError('chain needs pads, in order (at least two)')
        if self.topo == 'star' and self.hub is None:
            raise ValueError('star needs hub: a pad or a point {x, y, layer}')
        if self.topo == 'trunk':
            t = entry.get('trunk')
            if not isinstance(t, dict) or not (t.get('route_ids') or ('from' in t and 'to' in t)):
                raise ValueError('trunk needs trunk: {route_ids: [...]}, or a connection {from, to, landmarks?, ...}')
            if t.get('route_ids'):
                bad = [r for r in t['route_ids'] if r not in routes or self.net not in routes[r]['nets']]
                if bad:
                    raise ValueError(f'trunk route_ids not committed routes of {self.net} in this session: {", ".join(bad)}')
                self.trunk_uuids = {m['uuid'] for r in t['route_ids'] for m in routes[r]['items']}
                if not any(it.uuid in self.trunk_uuids for it in board.items):
                    raise ValueError('the trunk routes are no longer on the board')
            else:
                self.trunk = dict(self.fields, **t, net=self.net)
        self.chain = list(zip(self.pads, self.pads[1:])) if self.topo == 'chain' else None
        self.order = None
        if self.topo == 'star':
            self._star()                              # a bad hub is this entry's ERROR now

    # ---- pieces
    def _key(self, piece):
        return min((self.board.pad_name(p) for p in piece['pads']), default=None) or f"copper {id(piece['copper'][0])}"

    def _wanted(self, piece):
        return not self.pads or any(self._is(p, self.pads) for p in piece['pads'])

    def _is(self, pad, names):
        n = self.board.pad_name(pad)
        return n in names or n.split('@')[0] in names

    def _piece_of(self, ps, name):
        return next((p for p in ps if any(self._is(q, [name]) for q in p['pads'])), None)

    def _hub_piece(self, ps):
        if isinstance(self.hub, str):
            return self._piece_of(ps, self.hub)
        from shapely.geometry import Point
        at = Point(self.hub['x'], self.hub['y'])
        return next((p for p in ps if any(it.geom.distance(at) <= 1e-6 for it in p['pads'] + p['copper'])), None)

    def _label(self, piece, near):
        """A piece by its pad nearest `near` (a point list), else 'copper at (x, y)'."""
        pts = [(it.pos[0], it.pos[1], self.board.pad_name(it), it) for it in piece['pads']]
        if pts:
            return min(pts, key=lambda p: gap([p], near) if near else 0)[2]
        it = piece['copper'][0]
        return f'copper at ({it.geom.centroid.x:.2f}, {it.geom.centroid.y:.2f})'

    def _tree(self, ps):
        """steiner: the piece the tree is (the root's). The root is the piece with copper and the most pads, else
        the pad nearest the middle of the net; when its tree is found walled in, the next such piece starts a tree
        of its own (a forest: the agent joins the trees once the wall is dealt with)."""
        if self.root is None:
            cands = [p for p in ps if self._wanted(p) and self._key(p) not in self.done
                     and not any(self._is(it, self.walled) for it in p['pads'])]
            if not cands:
                return None
            with_cu = [p for p in cands if p['copper'] or p['fill']]
            if with_cu:
                best = max(with_cu, key=lambda p: (len(p['pads']), p['length']))
            else:
                allp = [it.pos for p in cands for it in p['pads']]
                mid = (sum(x for x, _ in allp) / len(allp), sum(y for _, y in allp) / len(allp))
                best = min(cands, key=lambda p: min(math.dist(it.pos, mid) for it in p['pads']))
            self.root = min(self.board.pad_name(it) for it in best['pads'])
        return self._piece_of(ps, self.root)

    # ---- legs
    def next_leg(self, held):
        """The next connection to plan, or None when the entry is done. held: names of routes held as CHOICE
        (their copper is reserved but no leg starts on it)."""
        if self.stop:
            return None
        b, ps = self.board, pieces(self.board, self.net)
        if self.topo == 'chain':
            while self.k < len(self.chain):
                a, z = self.chain[self.k]
                self.k += 1
                pa = self._piece_of(ps, a)
                if pa is not None and pa is self._piece_of(ps, z):
                    continue
                return self._leg(a, z, f'{a} -> {z}')
            return None
        if self.topo == 'star':
            hp = self._hub_piece(ps)
            while self.k < len(self._star()):
                n = self._star()[self.k]
                self.k += 1
                if hp is not None and hp is self._piece_of(ps, n):
                    continue
                return self._leg(n, self.hub, f'{n} -> {self._hub_label()}')
            return None
        if self.topo == 'trunk' and self.trunk_uuids is None and self.trunk_name is None:
            self.trunk_name = f'{self.net} trunk'
            return dict(self.trunk, _name=self.trunk_name, _trunk=True)
        if self.topo == 'trunk':
            mine = (lambda it: it.uuid in self.trunk_uuids) if self.trunk_uuids else (lambda it: it.route == self.trunk_name)
            tree = next((p for p in ps if any(mine(it) for it in p['copper'])), None)
            if tree is None:
                return None
            seeds = points(b, tree, keep=mine, pads=False)
            via = 'trunk'
        else:
            tree = self._tree(ps)
            if tree is None:
                return None
            seeds = points(b, tree, keep=lambda it: it.route not in held)
            via = 'tree'
        cands = [p for p in ps if p is not tree and self._wanted(p) and self._key(p) not in self.done]
        if not cands or not seeds:
            return None
        pts = {id(p): points(b, p) for p in cands}
        target = min(cands, key=lambda p: gap(pts[id(p)], seeds))
        self.k += 1
        self.done.add(self._key(target))
        self.target = self._key(target)
        near = nearest(seeds, pts[id(target)], SEEDS)
        use = [s for _, s in near]
        if len(target['pads']) == 1 and not target['copper']:
            to = b.pad_name(target['pads'][0])
        else:
            to = ';'.join(s[2] for _, s in nearest(pts[id(target)], use, TARGETS)) + ';'
        label = self._label(target, use)
        return dict(self.fields, net=self.net, _name=f'{self.net} {via} -> {label}', _from_label=via, _to_label=label,
                    _seeds=use,
                    **{'from': ';'.join(s[2] for s in use) + ';', 'to': to})

    def _hub_label(self):
        return self.hub if isinstance(self.hub, str) else f"({self.hub['x']:g}, {self.hub['y']:g})"

    def _star(self):
        """star: the pads to join to the hub, in order: as given, else nearest the hub first (fixed once)."""
        if self.order is None:
            b = self.board
            if isinstance(self.hub, dict):
                at = (self.hub['x'], self.hub['y'])
            else:
                hp = next((it for it in b.items if it.kind == 'pad' and it.net == self.net and self._is(it, [self.hub])), None)
                if hp is None:
                    raise ValueError(f'hub {self.hub} is not a pad of {self.net}')
                at = hp.pos
            pads = [it for it in b.items if it.kind == 'pad' and it.net == self.net and not
                    (isinstance(self.hub, str) and self._is(it, [self.hub]))]
            self.order = self.pads or [b.pad_name(it) for it in sorted(pads, key=lambda it: math.dist(it.pos, at))]
        return self.order

    def _leg(self, a, z, name):
        return dict(self.fields, net=self.net, _name=name, **{'from': a, 'to': z})

    def planned(self, leg, r):
        """Take a planned leg's result. A trunk that isn't REACHED stops the entry (the rest are NOT_TRIED). A steiner
        leg refused because the tree's side is walled in (or illegal) means the tree can't grow: the next leg starts
        a new tree, and the target, not at fault, is tried again from it."""
        ref = r.get('refusal') or {}
        if self.topo == 'steiner' and r['status'] == 'BLOCKED' and (ref.get('enclosed') == 'start'
                                                                    or ref.get('reason') == 'start_illegal'):
            self.walled.add(self.root)
            self.root = None
            self.done.discard(self.target)
        if leg.get('_trunk') and r['status'] != 'REACHED':
            self.stop = (f"the trunk is {r['status']}" + (': commit your pick, then route the net again with trunk: '
                                                          '{route_ids: [it]}' if r['status'] == 'CHOICE' else ''))

    def remaining(self):
        """Names of the legs not yet given, for NOT_TRIED rows."""
        b = self.board
        ps = pieces(b, self.net)
        if self.topo == 'chain':
            return [f'{a} -> {z}' for a, z in self.chain[self.k:]]
        if self.topo == 'star':
            hp = self._hub_piece(ps)
            return [f'{n} -> {self._hub_label()}' for n in self._star()[self.k:]
                    if hp is None or hp is not self._piece_of(ps, n)]
        via = 'trunk' if self.topo == 'trunk' else 'tree'
        if self.topo == 'trunk' and self.trunk_uuids is None and self.trunk_name is None:
            return [f'{self.net} trunk']
        tree = self._tree(ps) if self.topo != 'trunk' else None
        return [f'{self.net} {via} -> {self._label(p, [])}' for p in ps
                if p is not tree and self._wanted(p) and self._key(p) not in self.done
                and not (self.topo == 'trunk' and any(it.route == self.trunk_name or (self.trunk_uuids and it.uuid in self.trunk_uuids)
                                                      for it in p['copper']))]


# ---------------------------------------------------------------------------- pours: the pieces a refill left
def pour_pieces(board, net):
    """The net's copper and zone fills as the board holds them, in joined pieces, largest first:
    [{main, pads [name], vias, tracks, layers, area_mm2, at [x, y], fills [(layer, polygon)], items}].
    `board` should be a refilled model (Context.refilled) so the fills are what DRC judged. The main piece is the
    one with the most pads (then the most fill). `at` is a point inside the piece's largest fill, or on its copper
    when it has no fill: somewhere to look, and to start a route from. A piece of fill touching no pad, via or
    track is listed too (`pads` empty): KiCad may drop such islands or flag them isolated_copper."""
    items = [it for it in board.items if it.net == net and it.kind in ('pad', 'track', 'arc', 'via') and it.clr != 'hole']
    fills = [(lay, poly) for n, lay, poly in board.fills() if n == net and not poly.is_empty]
    geoms = [it.geom for it in items] + [p for _, p in fills]
    layers = [it.layers for it in items] + [{lay} for lay, _ in fills]
    parent = list(range(len(geoms)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    if geoms:
        tree = STRtree(geoms)
        for i, g in enumerate(geoms):
            for j in tree.query(g, predicate='intersects'):
                j = int(j)
                if j > i and layers[i] & layers[j]:
                    parent[find(i)] = find(j)
    groups = {}
    for i in range(len(geoms)):
        groups.setdefault(find(i), []).append(i)
    out = []
    for members in groups.values():
        its = [items[i] for i in members if i < len(items)]
        fl = [fills[i - len(items)] for i in members if i >= len(items)]
        pads = [it for it in its if it.kind == 'pad']
        area = sum(p.area for _, p in fl)
        if fl:
            q = max(fl, key=lambda f: f[1].area)[1].representative_point()
        else:
            first = (pads or its)[0]
            q = first.geom.representative_point()
        out.append({'pads': sorted(board.pad_name(it) for it in pads), 'vias': sum(1 for it in its if it.kind == 'via'),
                    'tracks': sum(1 for it in its if it.kind in ('track', 'arc')),
                    'layers': [l for l in board.copper if any(l == lay for lay, _ in fl) or any(l in it.layers for it in its)],
                    'area_mm2': round(area, 2), 'at': [round(q.x, 3), round(q.y, 3)], 'fills': fl, 'items': its})
    out.sort(key=lambda p: (-len(p['pads']), -p['area_mm2']))
    for k, p in enumerate(out):
        p['main'] = k == 0
    return out


def piece_text(p, net):
    """One piece in a line: where it is, how big, what it holds."""
    holds = (', '.join(p['pads'][:6]) + (f' and {len(p["pads"]) - 6} more pads' if len(p['pads']) > 6 else '')) or 'no pad'
    extra = ', '.join(f'{n} {w}{"s" if n != 1 else ""}' for n, w in ((p['vias'], 'via'), (p['tracks'], 'track')) if n)
    fill = f"{p['area_mm2']:g} mm² of fill" if p['area_mm2'] else 'no fill'
    return (f"{net} {'main piece' if p['main'] else 'island'} at ({p['at'][0]:g}, {p['at'][1]:g}) on "
            f"{'+'.join(p['layers']) or '?'}: {fill}, holds {holds}" + (f' ({extra})' if extra else ''))


def stitch_spot(piece, main, via_d, margin=0.05):
    """A place for one via that would join `piece` to `main`: inside the fill of each on different layers, with the
    via's whole pad in both (so the refill keeps them joined). (x, y, layer of piece, layer of main) or None. The
    spot is a candidate: check_copper (or route_batch to "pour") still judges it."""
    r = via_d / 2 + margin
    best = None
    for la, pa in piece['fills']:
        a = pa.buffer(-r)
        if a.is_empty:
            continue
        for lb, pb in main['fills']:
            if lb == la or not pa.intersects(pb):
                continue
            both = a.intersection(pb.buffer(-r))
            if not both.is_empty and both.area > 0 and (best is None or both.area > best[0]):
                q = both.representative_point()
                best = (both.area, (round(q.x, 3), round(q.y, 3), la, lb))
    return best[1] if best else None


def islands(board, net, limit=12):
    """What is cut off from the net's main piece (docs/TOOLS.md §4.11): {net, pieces, main (text), islands
    [{at, layers, area_mm2, pads, vias, tracks, nearest_main {mm, at, layer}, stitch {x, y, layers} | None, text}]},
    nearest the main piece first. None when the net is in one piece."""
    from shapely.ops import nearest_points, unary_union
    ps = pour_pieces(board, net)
    if len(ps) < 2:
        return None
    main = ps[0]
    via_d = board.net_rules(net)[1]
    main_shapes = [(lay, poly) for lay, poly in main['fills']] + [(sorted(it.layers)[0], it.geom) for it in main['items']]
    out = []
    for p in ps[1:]:
        shape = unary_union([poly for _, poly in p['fills']] + [it.geom for it in p['items']])
        near = None
        for lay, g in main_shapes:
            d = shape.distance(g)
            if near is None or d < near[0]:
                near = (d, lay, g)
        q = nearest_points(shape, near[2])[1] if near else None
        st = stitch_spot(p, main, via_d)
        e = {'at': p['at'], 'layers': p['layers'], 'area_mm2': p['area_mm2'], 'pads': p['pads'][:12], 'vias': p['vias'],
             'tracks': p['tracks'],
             'nearest_main': {'mm': round(near[0], 3), 'at': [round(q.x, 3), round(q.y, 3)], 'layer': near[1]} if near else None,
             'stitch': {'x': st[0], 'y': st[1], 'layers': [st[2], st[3]]} if st else None}
        e['text'] = piece_text(p, net) + (
            f"; one via at ({st[0]:g}, {st[1]:g}) would join its {st[2]} fill to the main piece's {st[3]} fill"
            if st else f"; nearest main-piece copper {near[0]:.2f} mm away at ({q.x:g}, {q.y:g}) on {near[1]}"
            if near else '')
        out.append(e)
    out.sort(key=lambda e: (e['nearest_main'] or {}).get('mm', 0))
    return {'net': net, 'pieces': len(ps), 'main': piece_text(main, net), 'islands': out[:limit],
            'more': max(0, len(out) - limit)}


# ---------------------------------------------------------------------------- a net as a graph: cuts and dead ends
def net_graph(board, net, without=()):
    """The net's pads, tracks and vias (less the uuids in `without`) and its zone fills (a zone not yet filled
    stands in by its outline), joined where they overlap on a shared layer: (items, fills [(layer, polygon)], adj).
    Node i is items[i], or fills[i - len(items)]."""
    items = [it for it in board.items if it.net == net and it.kind in ('pad', 'track', 'arc', 'via')
             and it.clr != 'hole' and it.uuid not in without]
    fills = [(lay, poly) for n, lay, poly in board.fills() if n == net and not poly.is_empty]
    fills += [(lay, outline) for _, lay, outline in unfilled(board, net)]
    geoms = [it.geom for it in items] + [p for _, p in fills]
    layers = [it.layers for it in items] + [{lay} for lay, _ in fills]
    adj = [set() for _ in geoms]
    if geoms:
        tree = STRtree(geoms)
        for i, g in enumerate(geoms):
            for j in tree.query(g, predicate='intersects'):
                j = int(j)
                if j > i and layers[i] & layers[j]:
                    adj[i].add(j)
                    adj[j].add(i)
    return items, fills, adj


def _pad_groups(board, items, adj):
    """The pads of each joined piece: [frozenset of pad names], pieces with no pad left out."""
    seen, out = set(), []
    for s in range(len(adj)):
        if s in seen:
            continue
        seen.add(s)
        comp, stack = [s], [s]
        while stack:
            for j in adj[stack.pop()]:
                if j not in seen:
                    seen.add(j)
                    comp.append(j)
                    stack.append(j)
        pads = frozenset(board.pad_name(items[i]) for i in comp if i < len(items) and items[i].kind == 'pad')
        if pads:
            out.append(pads)
    return out


def cut(board, net, gone, limit=12):
    """What removing the tracks and vias `gone` (uuids) does to the net's pads (rip_up, docs/TOOLS.md §2.7):
    {net, pieces [before, after], cut_off [pad], more, text}, or None when the pads stay joined as they were. Of each
    piece that splits, the part with the most pads is taken as staying; the pads of the other parts are cut off.
    Fills are judged as the board holds them (a refill may change them)."""
    before = _pad_groups(board, *net_graph(board, net)[::2])
    after = _pad_groups(board, *net_graph(board, net, without=gone)[::2])
    if len(after) == len(before):
        return None
    lost = []
    for b in before:
        parts = sorted((a for a in after if a <= b), key=lambda a: (-len(a), min(a)))
        lost += [n for a in parts[1:] for n in a]
    lost.sort()
    text = (f"{net}: {len(before)} piece{'s' if len(before) != 1 else ''} becomes {len(after)}, cuts off "
            + ', '.join(lost[:limit]) + (f' and {len(lost) - limit} more' if len(lost) > limit else ''))
    return {'net': net, 'pieces': [len(before), len(after)], 'cut_off': lost[:limit],
            'more': max(0, len(lost) - limit), 'text': text}


def _blocks(adj, root):
    """The biconnected components (node sets) of the part of a graph reachable from root (Tarjan, no recursion)."""
    disc, low, t, out, edges = {root: 1}, {root: 1}, 1, [], []
    stack = [(root, None, iter(adj[root]))]
    while stack:
        v, parent, it = stack[-1]
        for w in it:
            if w == parent:
                continue
            if w not in disc:
                edges.append((v, w))
                t += 1
                disc[w] = low[w] = t
                stack.append((w, v, iter(adj[w])))
                break
            if disc[w] < disc[v]:
                edges.append((v, w))
                low[v] = min(low[v], disc[w])
        else:
            stack.pop()
            if stack:
                u = stack[-1][0]
                low[u] = min(low[u], low[v])
                if low[v] >= disc[u]:
                    comp = set()
                    while True:
                        e = edges.pop()
                        comp.update(e)
                        if e == (u, v):
                            break
                    out.append(comp)
    return out


def dead_ends(board, net):
    """Tracks and vias of the net that lead nowhere (diagnose dead_copper, docs/TOOLS.md §4.11): copper that is on
    no path between two of the net's pads or fills. A loop or a second tie between two pads is on such a path and is
    kept; so is a via joining fills on two layers. Returns the dead copper in touching groups:
    [{items [Item], hangs_off [name]}], where hangs_off names the live copper, pads or fill the group touches
    (empty: it floats)."""
    items, fills, adj = net_graph(board, net)
    n = len(adj)
    copper = [i for i in range(len(items)) if items[i].kind != 'pad']
    if not copper:
        return []
    anchors = [i for i in range(n) if i >= len(items) or items[i].kind == 'pad']
    # A node is live when a cycle runs through it and a hub joined to every pad and fill: its two hub edges are the
    # two different pads or fills it lies between.
    hub = n
    g = [set(a) for a in adj] + [set(anchors)]
    for a in anchors:
        g[a].add(hub)
    live = set()
    for comp in _blocks(g, hub):
        if hub in comp and len(comp) > 2:
            live |= comp
    dead = [i for i in copper if i not in live]
    seen, out = set(), []

    def name(j):
        if j >= len(items):
            return f'{net} fill on {fills[j - len(items)][0]}'
        it = items[j]
        return board.pad_name(it) if it.kind == 'pad' else 'via' if it.kind == 'via' else 'track'
    deadset = set(dead)
    for s in dead:
        if s in seen:
            continue
        seen.add(s)
        comp, stack = [s], [s]
        while stack:
            for j in adj[stack.pop()]:
                if j in deadset and j not in seen:
                    seen.add(j)
                    comp.append(j)
                    stack.append(j)
        off = sorted({name(j) for i in comp for j in adj[i] if j not in deadset})
        out.append({'items': [items[i] for i in comp], 'hangs_off': off})
    return out
