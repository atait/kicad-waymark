"""The checks behind the `diagnose` tool (docs/TOOLS.md §2.11): read-only, milliseconds to seconds, before any
search. Each one predicts a kind of failure routing a 428-connection board found the hard way.

- bus_order: open connections that join one part to another part (or to a tight group of parts), 3+ nets: the
  order of their pads across the gap on each side; inversions are crossings. Pins whose functions look
  interchangeable (GPIOn, IOn, ESD channels Dn+/-…) are named, marked "needs confirmation".
- escape: per open pad, the octilinear directions a track of the net's width can leave it at its clearance, and
  whether a via of its class fits at the end; pads with one or none, and neighbours that share their only one.
- netclass_fit: each net's width and clearance against the gaps it must use: its own pads' exits and the gaps
  between other pins on its straight path (header pitch), compared with the narrowest class.
- impact: given a plan, the open connections whose cheap coarse-grid path it cuts or lengthens.

Findings: {check, kind, severity (high | medium | low), parts, pads, region, evidence {numbers}, suggestion
{who (human | Konnect | Waymark), text}}.
"""
import heapq
import math
import re
import time

import numpy as np
import shapely
from shapely.geometry import LineString, Point, box
from shapely.prepared import prep
from shapely.strtree import STRtree

import octiroute

DIRS = [(1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1)]
DIR_NAMES = ['E', 'NE', 'N', 'NW', 'W', 'SW', 'S', 'SE']           # y points down, as in KiCad
TOL = octiroute.CLEARANCE_TOL
SEVERITY = {'high': 0, 'medium': 1, 'low': 2}


# ---------------------------------------------------------------------------- exact clearance, shared by the checks
class Space:
    """The board's copper as obstacles, built once per board state: exact pairwise clearances as octiroute's
    Router applies them, but for any net (an item of the asking net is never an obstacle)."""

    def __init__(self, octi, layers):
        self.b = octi
        self.layers = layers
        self.trees = {}
        for l in octi.copper:
            items = [it for it in octi.items if l in it.layers]
            self.trees[l] = (STRtree([it.geom for it in items]) if items else None, items)
        allc = list(octi.items)
        self.tree_all = (STRtree([it.geom for it in allc]) if allc else None, allc)
        self.npth = [h for h in octi.holes if h[4]]
        self.outline = prep(octi.outline)
        self.boundary = octi.outline.boundary
        self.reach = max([it.own[0] for it in octi.items if it.own] + [octi.rules['clearance'], octi.rules['hole']])

    def need(self, it, c):
        """Edge-to-edge gap our copper (clearance c) must keep from item it."""
        r = self.b.rules
        if it.clr == 'hole':
            return r['hole']
        if it.kind == 'mask_aperture':
            return r['mask_clearance']
        return max(c, (it.own or self.b.own_clearance(it))[0], r['min_clearance'])

    def _edge_gap(self, g, half):
        if not self.outline.contains(g):
            return -1.0
        return self.boundary.distance(g) - half

    def seg_block(self, layer, p, q, w, nets, c):
        """The first thing a track p->q (width w, clearance c, of `nets`) would violate on layer:
        (label, item or None, gap, need), or None when it is legal."""
        line = LineString([p, q]) if math.dist(p, q) > 0 else Point(p)
        eg = self._edge_gap(line, w / 2)
        if eg < self.b.rules['edge'] - TOL:
            return ('board edge', None, round(eg, 4), self.b.rules['edge'])
        tree, items = self.trees[layer]
        if tree is not None:
            best = None
            for i in tree.query(line.buffer(self.reach + w / 2)):
                it = items[i]
                if it.net in nets:
                    continue
                need = self.need(it, c)
                gap = it.dist(line) - w / 2
                if gap < need - TOL and (best is None or gap - need < best[2] - best[3]):
                    best = (it.label, it, round(gap, 4), need)
            if best:
                return best
        for h in self.npth:
            hx, hy, hd, lab, _ = h
            gap = line.distance(Point(hx, hy)) - hd / 2 - w / 2
            if gap < self.b.hole_clearance(h) - TOL:
                return (lab, None, round(gap, 4), self.b.hole_clearance(h))
        return None

    def via_block(self, p, vd, vdr, nets, c):
        """The first thing a through via at p would violate, as seg_block, or None."""
        pt = Point(p)
        eg = self._edge_gap(pt, vd / 2)
        if eg < self.b.rules['edge'] - TOL:
            return ('board edge', None, round(eg, 4), self.b.rules['edge'])
        tree, items = self.tree_all
        best = None
        for i in tree.query(pt.buffer(self.reach + vd / 2)):
            it = items[i]
            if it.net in nets:
                continue
            need = self.need(it, c)
            gap = it.dist(pt) - vd / 2
            if gap < need - TOL and (best is None or gap - need < best[2] - best[3]):
                best = (it.label, it, round(gap, 4), need)
        if best:
            return best
        for h in self.b.holes:
            hx, hy, hd, lab, npth = h
            dd = math.hypot(hx - p[0], hy - p[1])
            if dd > 1e-6 and dd - hd / 2 - vdr / 2 < self.b.rules['hole_to_hole'] - TOL:
                return (f'hole-to-hole to {lab}', None, round(dd - hd / 2 - vdr / 2, 4), self.b.rules['hole_to_hole'])
            if npth and dd - hd / 2 - vd / 2 < self.b.hole_clearance(h) - TOL:
                return (f'hole clearance to {lab}', None, round(dd - hd / 2 - vd / 2, 4), self.b.hole_clearance(h))
        size = self.b.via_size_problem(vd, vdr)
        if size:
            return (size, None, 0.0, 0.0)
        return None


def signal_layers(octi):
    """Copper layers not given over to pours: a layer where zones cover half the board or more is a plane."""
    area = octi.outline.area or 1.0
    out = []
    for l in octi.copper:
        zs = [z['outline'] for z in octi.zones if l in z['layers']]
        covered = 0.0
        if zs:
            from shapely.ops import unary_union
            covered = unary_union(zs).intersection(octi.outline).area
        if covered < 0.5 * area:
            out.append(l)
    return out or list(octi.copper)


def net_rules(octi, net):
    """(width, clearance, via [d, drill], class)"""
    w, vd, vdr = octi.net_rules(net)
    c, cls = octi.net_clearance(net)
    return w, c, [vd, vdr], cls


def narrowest(octi):
    """The narrowest class's (width, clearance, via, name): what a net could use instead of its own."""
    classes = octi.rules.get('classes') or {}
    r = octi.rules
    rows = [(c.get('track_width', r['width']), c.get('clearance', r['clearance']),
             [c.get('via_diameter', r['via_d']), c.get('via_drill', r['via_drill'])], n) for n, c in classes.items()]
    if not rows:
        return r['width'], r['clearance'], [r['via_d'], r['via_drill']], 'Default'
    return min(rows, key=lambda t: (t[0] + 2 * t[1], t[2][0]))


def class_source(octi, net):
    """How the net got its class: 'pattern "X"', 'assigned', or 'Default'."""
    a = octi.rules['net_class'].get(net)
    if a:
        return 'assigned in the project'
    cls = (octi.net_classes(net) or ['Default'])[0]
    for pat in octi.rules.get('patterns', []):
        rx = '^' + re.escape(pat.get('pattern', '')).replace(r'\*', '.*').replace(r'\?', '.') + '$'
        if pat.get('netclass') == cls and re.match(rx, net or ''):
            return f'pattern "{pat["pattern"]}" -> {cls}'
    return cls


# ---------------------------------------------------------------------------- the open connections in scope
class Scope:
    """The open connections and pads a diagnose call looks at, with their octiroute pad items."""

    def __init__(self, octi, idx, open_list, nets=None, parts=None, region=None):
        self.octi, self.idx = octi, idx
        pads = {}
        for it in octi.items:
            if it.kind == 'pad':
                pads.setdefault((it.label, round(it.pos[0], 4), round(it.pos[1], 4)), it)
        self.pad_items = pads
        rect = box(*region) if region else None

        def part(e):
            return e['pad'].split('.')[0] if e['pad'] else None

        def keep(c):
            if nets is not None and c['net'] not in nets:
                return False
            if parts is not None and not ({part(c['from']), part(c['to'])} & set(parts)):
                return False
            if rect is not None and not any(rect.covers(Point(e['x'], e['y'])) for e in (c['from'], c['to'])):
                return False
            return True
        self.conns = [c for c in open_list if c['net'] and keep(c)]
        self.ends = {}                                    # pad name -> (pad record, item, net)
        for c in self.conns:
            for e in (c['from'], c['to']):
                if not e['pad'] or e['pad'] in self.ends:
                    continue
                rec = next(iter(idx.find_pads(e['pad'])), None)
                it = self.item(rec) if rec else None
                if rec and it is not None:
                    self.ends[e['pad']] = (rec, it, c['net'])

    def item(self, rec):
        return self.pad_items.get((rec['ref'], round(rec['x'], 4), round(rec['y'], 4)))


def _bbox(points, m=1.0):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return {'x1': round(min(xs) - m, 3), 'y1': round(min(ys) - m, 3), 'x2': round(max(xs) + m, 3),
            'y2': round(max(ys) + m, 3)}


def _finding(check, kind, severity, parts, pads, points, evidence, who, text):
    return {'check': check, 'kind': kind, 'severity': severity, 'parts': sorted(set(parts)), 'pads': pads,
            'region': _bbox(points), 'evidence': evidence, 'suggestion': {'who': who, 'text': text}}


# ---------------------------------------------------------------------------- 1. bus_order
_SWAP = [  # (family, pattern on the pin function, after a trailing "_<pad number>" is dropped)
    ('GPIO', re.compile(r'^(?:GPIO|GP|PIO|IO|P[A-K])_?(\d+)$', re.I)),
    ('ESD channel', re.compile(r'^(?:D|IO|CH|I/O|IN)(\d+)([+-]?)$', re.I)),
    ('ADC input', re.compile(r'^(?:ADC|AIN|AN)(\d+)$', re.I)),
]


def swap_family(function, number):
    """The interchangeable-pin family of a pin function, or None: GPIO10 -> GPIO; D2+ -> ESD channel."""
    if not function:
        return None
    f = function
    if number and f.endswith(f'_{number}'):
        f = f[:-len(number) - 1]
    for fam, rx in _SWAP:
        if rx.match(f):
            return fam
    return None


def _inversions(order_a, order_b):
    """Pairs ordered one way on side A and the other on side B: the crossings of a straight bus."""
    pos = {n: i for i, n in enumerate(order_b)}
    seq = [pos[n] for n in order_a]
    return sum(1 for i in range(len(seq)) for j in range(i + 1, len(seq)) if seq[i] > seq[j])


def bus_order(scope):
    """Open connections grouped by the part on one side and the part (or tight group of parts) on the other,
    3+ nets; each side ordered across the bus; inversions reported."""
    t0 = time.perf_counter()
    groups = {}                                           # part A -> [(conn, end on A, far end)]
    for c in scope.conns:
        a, b = c['from'], c['to']
        if not a['pad'] or not b['pad']:
            continue
        pa, pb = a['pad'].split('.')[0], b['pad'].split('.')[0]
        if pa == pb:
            continue
        groups.setdefault(pa, []).append((c, a, b))
        groups.setdefault(pb, []).append((c, b, a))
    found, seen = [], set()
    for pa, rows in sorted(groups.items()):
        ca = np.mean([[e['x'], e['y']] for _, e, _ in rows], axis=0)
        # far parts in tight groups: single linkage on far-end positions, joined while closer than half the
        # distance from this part (a column of modules beside it, but not parts across the board)
        by_part = {}
        for c, e, f in rows:
            by_part.setdefault(f['pad'].split('.')[0], []).append((c, e, f))
        names = sorted(by_part)
        cent = {n: np.mean([[f['x'], f['y']] for _, _, f in by_part[n]], axis=0) for n in names}
        parent = {n: n for n in names}

        def find(n):
            while parent[n] != n:
                n = parent[n]
            return n
        for i, n in enumerate(names):
            for m in names[i + 1:]:
                d = float(np.linalg.norm(cent[n] - cent[m]))
                far = min(float(np.linalg.norm(cent[n] - ca)), float(np.linalg.norm(cent[m] - ca)))
                if d < 0.5 * far:
                    parent[find(n)] = find(m)
        clusters = {}
        for n in names:
            clusters.setdefault(find(n), []).append(n)
        for members in clusters.values():
            if any(len({c['net'] for c, _, _ in by_part[n]}) >= 2 for n in members):
                members = [n for n in members if len({c['net'] for c, _, _ in by_part[n]}) >= 2]   # strays out
            conns = [r for n in members for r in by_part[n]]
            nets = {c['net'] for c, _, _ in conns}
            key = frozenset(id(c) for c, _, _ in conns)
            if len(nets) < 3 or key in seen:
                continue
            seen.add(key)
            found.append(_bus(scope, pa, members, conns))
    findings = [f for f in found if f is not None]
    return findings, round(time.perf_counter() - t0, 3)


def _bus(scope, pa, members, conns):
    # one pad per net and side (a net may have two links into the group; the first is enough for order)
    per_net = {}
    for c, e, f in conns:
        per_net.setdefault(c['net'], (e, f))
    A = np.array([[e['x'], e['y']] for e, _ in per_net.values()])
    B = np.array([[f['x'], f['y']] for _, f in per_net.values()])
    d = B.mean(axis=0) - A.mean(axis=0)
    if float(np.linalg.norm(d)) < 1e-6:
        return None
    side = np.array([-d[1], d[0]]) / np.linalg.norm(d)   # across the bus
    nets = list(per_net)
    order_a = [n for _, n in sorted(zip(A @ side, nets))]
    order_b = [n for _, n in sorted(zip(B @ side, nets))]
    k = len(nets)
    crossings, worst = _inversions(order_a, order_b), k * (k - 1) // 2
    if crossings == 0:
        return None
    pads = [per_net[n][0]['pad'] for n in order_a] + [per_net[n][1]['pad'] for n in order_b]
    pts = [(p[0], p[1]) for p in np.vstack([A, B])]
    ev = {'nets': k, 'crossings': crossings, 'max_crossings': worst, 'order_a': order_a, 'order_b': order_b,
          'side_a': pa, 'side_b': members, 'distance_mm': round(float(np.linalg.norm(d)), 1)}
    sev = 'high' if crossings >= max(2, worst // 2) else 'medium'
    # interchangeable pins: the nets on such pads may be permuted; the best order removes their crossings
    text = (f'{crossings} of {worst} possible crossings between {pa} and {", ".join(members)}: route the bus with '
            'lanes and vias planned, or reorder pins.')
    who = 'human'
    for side_name, idx_side in (('a', 0), ('b', 1)):
        recs = []
        for n in nets:
            pad = per_net[n][idx_side]['pad']
            rec = next(iter(scope.idx.find_pads(pad)), None)
            recs.append((n, rec))
        fams = {swap_family(r['function'], r['number']) if r else None for _, r in recs}
        if len(fams) == 1 and None not in fams:
            fam = fams.pop()
            other = order_b if idx_side == 0 else order_a
            ev[f'swappable_{side_name}'] = {'family': fam, 'functions': [r['function'] for _, r in recs],
                                            'crossings_after_swap': 0, 'needs_confirmation': True}
            part = per_net[nets[0]][idx_side]['pad'].split('.')[0]
            text = (f'{crossings} of {worst} possible crossings. The {fam} pins on {part} look interchangeable '
                    f'(needs confirmation): reassigning their nets in the order of the other side removes all '
                    f'{crossings}; a firmware pin-map or schematic change, then F8 in KiCad.')
            sev = 'high'
            break
    return _finding('bus_order', 'crossing_bus', sev, [pa] + members, pads, pts, ev, who, text)


# ---------------------------------------------------------------------------- 2. escape
def _exit(geom, p, d):
    """How far from p along unit direction d the pad's copper ends."""
    far = (p[0] + d[0] * 20, p[1] + d[1] * 20)
    hit = LineString([p, far]).intersection(geom.boundary)
    if hit.is_empty:
        return 0.0
    pts = [hit] if hit.geom_type == 'Point' else [g for g in getattr(hit, 'geoms', []) if g.geom_type == 'Point']
    return min((Point(p).distance(q) for q in pts), default=0.0)


def pad_escapes(space, it, net, w, c, via, layers):
    """[{dir, free, layers, blocker, via_fits, end}] for the 8 octilinear directions out of pad item `it`."""
    p = it.pos
    lays = [l for l in layers if l in it.layers]
    esc = max(0.6, 2 * (w + c))
    out = []
    for k, (dx, dy) in enumerate(DIRS):
        n = math.hypot(dx, dy)
        u = (dx / n, dy / n)
        L = _exit(it.geom, p, u) + esc
        end = (p[0] + u[0] * L, p[1] + u[1] * L)
        free, block = [], None
        for l in lays:
            bl = space.seg_block(l, p, end, w, {net}, c)
            if bl is None:
                free.append(l)
            elif block is None:
                block = bl
        vb = space.via_block(end, via[0], via[1], {net}, c) if free else None
        out.append({'dir': DIR_NAMES[k], 'u': u, 'free': bool(free), 'layers': free, 'end': end,
                    'blocker': None if block is None else {'ref': _label(block), 'gap': block[2], 'need': block[3]},
                    'via_fits': free and vb is None,
                    'via_block': None if vb is None else {'ref': _label(vb), 'gap': vb[2], 'need': vb[3]}})
    return out


def _label(bl):
    lab, it = bl[0], bl[1]
    if it is not None and it.route:
        return f'planned {it.kind} of {it.route}'
    return lab


def escape(scope, space, layers, cache=None):
    """Open pads with one escape direction or none, and neighbours that share their only one."""
    t0 = time.perf_counter()
    octi = scope.octi
    res = {}
    for name, (rec, it, net) in scope.ends.items():
        w, c, via, _ = net_rules(octi, net)
        res[name] = (rec, it, net, w, c, via, pad_escapes(space, it, net, w, c, via, layers))
    if cache is not None:
        cache.update(res)
    findings = []
    for name, (rec, it, net, w, c, via, dirs) in sorted(res.items()):
        free = [d for d in dirs if d['free']]
        if len(free) > 1:
            continue
        blockers = _blockers(dirs)
        ev = {'free_directions': [d['dir'] for d in free], 'width': w, 'clearance': c, 'layers': sorted(it.layers & set(layers)),
              'blocked_by': blockers[:4]}
        if free:
            ev['via_at_end'] = 'fits' if free[0]['via_fits'] else free[0]['via_block']
        two_pad = sum(1 for q in scope.idx.pads if q['footprint'] == rec['footprint']) == 2
        who, text = _escape_advice(name, free, blockers, two_pad)
        fam = swap_family(rec['function'], rec['number'])
        mates = [n for n, r in res.items() if n != name and r[0]['footprint'] == rec['footprint'] and r[2] != net
                 and fam and swap_family(r[0]['function'], r[0]['number']) == fam
                 and math.dist(r[1].pos, it.pos) < 1.5] if fam else []
        if mates:
            ev['swappable_with'] = {'pads': mates, 'family': fam, 'functions': [rec['function']] + [
                res[m][0]['function'] for m in mates], 'needs_confirmation': True}
            who, text = 'human', (text + f' Its pin and {", ".join(mates)} look interchangeable ({fam}, needs '
                                  'confirmation): swapping their nets may let each leave the way its net goes.')
        findings.append(_finding('escape', 'no_escape' if not free else 'one_escape', 'high' if not free else 'medium',
                                 [rec['footprint']], [name], [it.pos], ev, who, text))
    # neighbours sharing their only escape: same single direction, and the corridor past their stubs holds one
    names = sorted(n for n, r in res.items() if sum(d['free'] for d in r[6]) == 1)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ra, rb = res[a], res[b]
            if ra[2] == rb[2] or math.dist(ra[1].pos, rb[1].pos) > 2.5:
                continue
            da = next(d for d in ra[6] if d['free'])
            db = next(d for d in rb[6] if d['free'])
            if da['dir'] != db['dir']:
                continue
            width, need = _corridor(space, ra, rb, da, db)
            if width >= need:
                continue
            parts = [ra[0]['footprint'], rb[0]['footprint']]
            fams = {swap_family(r[0]['function'], r[0]['number']) for r in (ra, rb)}
            swap = (len(fams) == 1 and None not in fams and parts[0] == parts[1])
            ev = {'direction': da['dir'], 'corridor_mm': round(width, 3), 'two_tracks_need_mm': round(need, 3),
                  'widths': [ra[3], rb[3]], 'clearances': [ra[4], rb[4]],
                  'via_at_end': {a: 'fits' if da['via_fits'] else da['via_block'],
                                 b: 'fits' if db['via_fits'] else db['via_block']}}
            if swap:
                ev['swappable'] = {'family': fams.pop(), 'functions': [ra[0]['function'], rb[0]['function']],
                                   'needs_confirmation': True}
                who, text = ('human', f'{a} and {b} share one escape ({da["dir"]}) that holds one track: whichever '
                             'routes first walls in the other. Their pins look interchangeable (needs confirmation): '
                             'a swap that sends each net the way it goes, or route the one with the longer path first.')
            elif all(sum(1 for q in scope.idx.pads if q['footprint'] == p) == 2 for p in parts) and parts[0] != parts[1]:
                who, text = ('Konnect', f'{a} and {b} share one escape ({da["dir"]}) that holds one track. Both are '
                             '2-pad parts: rotating one 180° (a free pin swap) or moving it opens a second way out.')
            else:
                who, text = ('Waymark', f'{a} and {b} share one escape ({da["dir"]}) that holds one track: route the '
                             'one with the longer path first and give the other a landmark another way, or move a part.')
            findings.append(_finding('escape', 'shared_escape', 'high', parts, [a, b], [ra[1].pos, rb[1].pos], ev, who,
                                     text))
    return findings, round(time.perf_counter() - t0, 3)


def _blockers(dirs):
    out = []
    for d in dirs:
        if not d['free'] and d['blocker'] and d['blocker']['ref'] not in out:
            out.append(d['blocker']['ref'])
    return out


def _escape_advice(name, free, blockers, two_pad):
    planned = [b for b in blockers if b.startswith('planned') or b.startswith('track ') or b.startswith('via ')]
    if planned:
        return 'Waymark', (f'{name} is walled in by copper ({", ".join(planned[:3])}): route {name} before more copper '
                           'goes round it, or rip up the copper in the way and route it first.')
    if two_pad:
        return 'Konnect', (f'{name} is walled in by parts ({", ".join(blockers[:3])}): rotate its part 180° or move it a '
                           'little to open a way out.')
    if not free:
        return 'human', f'{name} has no way out at its width and clearance ({", ".join(blockers[:3])}): a narrower class or a placement change.'
    return 'Waymark', f'{name} has one way out ({free[0]["dir"]}): route it early, before its neighbours take it.'


def _corridor(space, ra, rb, da, db):
    """Free width across the shared escape direction, past both stubs: (width, what two tracks need)."""
    u = da['u']
    perp = (-u[1], u[0])
    ea, eb = da['end'], db['end']
    mid = ((ea[0] + eb[0]) / 2 + u[0] * 0.2, (ea[1] + eb[1]) / 2 + u[1] * 0.2)
    lay = (set(da['layers']) & set(db['layers'])) or set(da['layers'])
    layer = sorted(lay)[0]
    nets = {ra[2], rb[2]}
    w = max(ra[3], rb[3])
    c = max(ra[4], rb[4])

    def reach(sign):
        lo, hi = 0.0, 5.0
        if space.seg_block(layer, mid, (mid[0] + sign * perp[0] * 0.01, mid[1] + sign * perp[1] * 0.01), 0.01, nets, c):
            return 0.0
        for _ in range(14):
            m = (lo + hi) / 2
            q = (mid[0] + sign * perp[0] * m, mid[1] + sign * perp[1] * m)
            if space.seg_block(layer, mid, q, 0.01, nets, c):
                hi = m
            else:
                lo = m
        return lo
    width = reach(1) + reach(-1) + 2 * c            # the probe kept clearance c to the walls on both sides
    need = ra[3] + rb[3] + ra[4] + rb[4] + c          # two tracks: each its clearance to a wall, one between
    return width, need


# ---------------------------------------------------------------------------- 3. netclass_fit
def netclass_fit(scope, space, layers, escapes=None):
    t0 = time.perf_counter()
    octi = scope.octi
    nw, nc, nvia, ncls = narrowest(octi)
    findings = []
    nets = sorted({c['net'] for c in scope.conns})
    pads_tree = [(it, set(it.layers) & set(layers)) for it in octi.items if it.kind == 'pad' and set(it.layers) & set(layers)]
    tree = STRtree([it.geom for it, _ in pads_tree]) if pads_tree else None
    for net in nets:
        w, c, via, cls = net_rules(octi, net)
        if w <= nw + 1e-9 and c <= nc + 1e-9 and via[0] <= nvia[0] + 1e-9:
            continue                                      # already the narrowest class: nothing to compare
        src = class_source(octi, net)
        mine = [(n, e) for n, e in scope.ends.items() if e[2] == net]
        # (a) the net's own pads: ways out at its width vs the narrowest class's
        for name, (rec, it, _) in mine:
            dirs = (escapes or {}).get(name, (None,) * 7)[6] or pad_escapes(space, it, net, w, c, via, layers)
            narrow = pad_escapes(space, it, net, nw, nc, nvia, layers)
            k, kn = sum(d['free'] for d in dirs), sum(d['free'] for d in narrow)
            vk = sum(1 for d in dirs if d['via_fits'])
            vn = sum(1 for d in narrow if d['via_fits'])
            if k <= 1 < kn or (k == 0 < kn):
                findings.append(_finding(
                    'netclass_fit', 'pad_exit', 'high' if k == 0 else 'medium', [rec['footprint']], [name], [it.pos],
                    {'net': net, 'class': cls, 'class_from': src, 'width': w, 'clearance': c, 'exits': k,
                     'narrow_class': ncls, 'narrow_width': nw, 'narrow_exits': kn},
                    'human', f'{net} ({src}, width {w:g}) leaves {name} {k} way{"s" if k != 1 else ""}; at {ncls} '
                    f'(width {nw:g}) it has {kn}: give this connection width {nw:g} (Waymark `width`), or change the '
                    'class in Board Setup.'))
            elif via[0] > nvia[0] and k and vk == 0 and vn > 0:
                findings.append(_finding(
                    'netclass_fit', 'via', 'medium', [rec['footprint']], [name], [it.pos],
                    {'net': net, 'class': cls, 'class_from': src, 'via': via, 'via_fits': vk, 'narrow_via': nvia,
                     'narrow_via_fits': vn},
                    'human', f'no {via[0]:g}/{via[1]:g} via ({cls}) fits near {name}; a {nvia[0]:g}/{nvia[1]:g} via fits '
                    f'at {vn} of its exits: per-connection `via` [{nvia[0]:g}, {nvia[1]:g}], or change the class.'))
        # (b) gates between other pins on the straight path
        for conn in [x for x in scope.conns if x['net'] == net]:
            a, b = (conn['from']['x'], conn['from']['y']), (conn['to']['x'], conn['to']['y'])
            if math.dist(a, b) < 1e-6 or tree is None:
                continue
            seg = LineString([a, b])
            near = [pads_tree[i] for i in tree.query(seg.buffer(1.5)) if pads_tree[i][0].net != net]
            gates = []
            for i in range(len(near)):
                p, lp = near[i]
                for q, lq in near[i + 1:]:
                    if not (lp & lq) or math.dist(p.pos, q.pos) > 3.0:
                        continue
                    if not seg.intersects(LineString([p.pos, q.pos])):
                        continue
                    gap = p.geom.distance(q.geom)
                    need = w + space.need(p, c) + space.need(q, c)
                    narrow = nw + space.need(p, nc) + space.need(q, nc)
                    gates.append((gap, need, narrow, p.label, q.label))
            bad = [g for g in gates if g[2] <= g[0] < g[1] - TOL]
            if bad and (len(bad) >= 2 or len(bad) == len(gates)):     # one narrow gap among many is a detour, not a wall
                g = min(bad)
                ends = [e['pad'] for e in (conn['from'], conn['to']) if e['pad']]
                findings.append(_finding(
                    'netclass_fit', 'gap', 'high' if len(bad) >= 3 or 2 * len(bad) >= len(gates) else 'medium', [x.split('.')[0] for x in ends + [g[3], g[4]]], ends, [a, b],
                    {'net': net, 'class': cls, 'class_from': src, 'width': w, 'clearance': c,
                     'gates_on_path': len(gates), 'gates_too_narrow': len(bad), 'example': f'{g[3]} / {g[4]}',
                     'gap_mm': round(g[0], 3), 'needs_mm': round(g[1], 3), 'narrow_class': ncls,
                     'narrow_needs_mm': round(g[2], 3)},
                    'human', f'{net} ({src}) needs {g[1]:.2f} mm between pins; {len(bad)} of the {len(gates)} pin gaps on '
                    f'its straight path are narrower (e.g. {g[3]} / {g[4]}: {g[0]:.2f} mm), and {ncls} (width {nw:g}) '
                    f'would pass them: a Board Setup edit, or a per-connection `width` {nw:g} and `via` '
                    f'[{nvia[0]:g}, {nvia[1]:g}].'))
    return findings, round(time.perf_counter() - t0, 3)


# ---------------------------------------------------------------------------- 4. impact
def shortest(free, g, src, dst, via=1.5):
    """A* over a grid, free[layer, row, column]: the length of the shortest path from any cell of src to any of dst,
    each a list of (layer, row, column); inf when there is none. A step costs g, a diagonal one 1.4142 g, and a move
    to the next layer `via`, where the cell is free on every layer."""
    L, H, W = free.shape
    P = W + 2                                             # a blocked border, so a step never leaves the grid
    A = (H + 2) * P
    grid = np.pad(free, ((0, 0), (1, 1), (1, 1)))
    through = grid.all(axis=0).tobytes()
    grid = grid.tobytes()
    goals = {k * A + (j + 1) * P + i + 1 for k, j, i in dst}
    j1, j2 = min(c[1] for c in dst) + 1, max(c[1] for c in dst) + 1
    i1, i2 = min(c[2] for c in dst) + 1, max(c[2] for c in dst) + 1
    diag = 1.4142 * g

    def left(n):                                          # never more than what is left: free steps to the goals' box
        j, i = n % A // P, n % P
        y = j1 - j if j < j1 else j - j2 if j > j2 else 0
        x = i1 - i if i < i1 else i - i2 if i > i2 else 0
        return x * g + y * (diag - g) if x > y else y * g + x * (diag - g)

    best = {k * A + (j + 1) * P + i + 1: 0.0 for k, j, i in src}
    heap = [(left(n), 0.0, n) for n in best]
    heapq.heapify(heap)
    steps = ((1, g), (-1, g), (P, g), (-P, g), (P + 1, diag), (P - 1, diag), (1 - P, diag), (-P - 1, diag))
    done = set()
    while heap:
        _, d, n = heapq.heappop(heap)
        if n in goals:
            return d
        if n in done:
            continue
        done.add(n)
        moves = [(n + o, d + c) for o, c in steps if grid[n + o]]
        if through[n % A]:
            moves += [(m, d + via) for m in (n - A, n + A) if 0 <= m < L * A]
        for m, t in moves:
            if m not in done and t < best.get(m, math.inf):
                best[m] = t
                heapq.heappush(heap, (t + left(m), t, m))
    return math.inf


class Coarse:
    """A coarse occupancy grid of the board (cell `g` mm, one plane per layer): for each cell, the net whose
    copper (grown by the narrowest class's half width plus clearance) covers it, -1 free, -2 several nets."""

    def __init__(self, octi, layers, g=0.5):
        self.g, self.layers = g, list(layers)
        x1, y1, x2, y2 = octi.outline.bounds
        self.x0, self.y0 = x1, y1
        self.nx, self.ny = int(math.ceil((x2 - x1) / g)) + 1, int(math.ceil((y2 - y1) / g)) + 1
        nw, nc, _, _ = narrowest(octi)
        self.grow = nw / 2 + nc
        self.nets = {}
        self.owner = np.full((len(self.layers), self.ny, self.nx), -1, dtype=np.int32)
        xs = self.x0 + np.arange(self.nx) * g
        ys = self.y0 + np.arange(self.ny) * g
        X, Y = np.meshgrid(xs, ys)
        inside = shapely.contains_xy(octi.outline.buffer(-(octi.rules['edge'] + nw / 2)), X, Y)
        self.owner[:, ~inside] = -2
        for it in octi.items:
            if it.kind == 'mask_aperture':
                continue
            self.paint(it.geom, it.net if it.clr != 'hole' else None, it.layers)

    def net_id(self, net):
        if net is None or str(net).startswith('<'):
            return -2
        return self.nets.setdefault(net, len(self.nets))

    def paint(self, geom, net, layers, owner=None):
        owner = self.owner if owner is None else owner
        g = geom.buffer(self.grow, 4)
        bx1, by1, bx2, by2 = g.bounds
        i1, i2 = max(0, int((bx1 - self.x0) / self.g)), min(self.nx - 1, int((bx2 - self.x0) / self.g) + 1)
        j1, j2 = max(0, int((by1 - self.y0) / self.g)), min(self.ny - 1, int((by2 - self.y0) / self.g) + 1)
        if i2 < i1 or j2 < j1:
            return
        xs = self.x0 + np.arange(i1, i2 + 1) * self.g
        ys = self.y0 + np.arange(j1, j2 + 1) * self.g
        X, Y = np.meshgrid(xs, ys)
        hit = shapely.contains_xy(g, X, Y)
        nid = self.net_id(net)
        for k, l in enumerate(self.layers):
            if l not in layers:
                continue
            sub = owner[k, j1:j2 + 1, i1:i2 + 1]
            cur = sub[hit]
            sub[hit] = np.where(cur == -1, nid, np.where(cur == nid, nid, -2))

    def cell(self, x, y):
        return (min(self.ny - 1, max(0, int(round((y - self.y0) / self.g)))),
                min(self.nx - 1, max(0, int(round((x - self.x0) / self.g)))))

    def length(self, owner, net, a, b, margin):
        """Shortest coarse path (mm) between two ends for `net` in a window around them, vias 1.5 mm; inf when
        there is none in the window. An end is [(polyline [(x, y), ...], layers)]: its exact escape stubs (or
        just its point), whose cells are open to this net; the path may start anywhere on them."""
        nid = self.nets.get(net, -3)
        pts = [q for end in (a, b) for line, _ in end for q in line]
        cells = [self.cell(*q) for q in pts]
        m = int(math.ceil(margin / self.g))
        j1, j2 = max(0, min(c[0] for c in cells) - m), min(self.ny - 1, max(c[0] for c in cells) + m)
        i1, i2 = max(0, min(c[1] for c in cells) - m), min(self.nx - 1, max(c[1] for c in cells) + m)
        sub = owner[:, j1:j2 + 1, i1:i2 + 1]
        free = (sub == -1) | (sub == nid)
        L, H, W = free.shape
        ends = []
        for end in (a, b):
            mine = []
            for line, lays in end:
                ks = [k for k, l in enumerate(self.layers) if l in lays]
                for p, q in zip(line, line[1:] or line):
                    n = max(1, int(math.dist(p, q) / (self.g / 2)))
                    for t in range(n + 1):
                        j, i = self.cell(p[0] + (q[0] - p[0]) * t / n, p[1] + (q[1] - p[1]) * t / n)
                        for k in ks:
                            free[k, j - j1, i - i1] = True
                            mine.append((k, j - j1, i - i1))
            ends.append(mine)
        if not ends[0] or not ends[1]:
            return math.inf
        comp = octiroute.grid_components(free, free.all(axis=0).ravel())
        if not {int(comp[k][j * W + i]) for k, j, i in ends[0]} & {int(comp[k][j * W + i]) for k, j, i in ends[1]}:
            return math.inf                               # known at once, without searching the whole window
        return shortest(free, self.g, ends[0], ends[1])


def _end_lines(scope, space, e, layers, esc, plan_by_layer=None):
    """An end of a connection for Coarse.length: a pad's free escape stubs (those the plan leaves free when
    plan_by_layer is given), or the point itself."""
    lays = [l for l in layers if l in (e['layers'] or layers)] or list(layers)
    if not e['pad'] or e['pad'] not in scope.ends or space is None:
        return [([(e['x'], e['y'])], lays)]
    rec, it, net = scope.ends[e['pad']]
    if e['pad'] not in esc:
        w, c, via, _ = net_rules(scope.octi, net)
        esc[e['pad']] = (rec, it, net, w, c, via, pad_escapes(space, it, net, w, c, via, layers))
    w, c = esc[e['pad']][3], esc[e['pad']][4]
    out = []
    for d in esc[e['pad']][6]:
        if not d['free']:
            continue
        stub = LineString([it.pos, d['end']])
        ok = [l for l in d['layers'] if plan_by_layer is None or l not in plan_by_layer
              or plan_by_layer[l][0].distance(stub) >= w / 2 + max(c, plan_by_layer[l][1]) - TOL]
        if ok:
            out.append(([it.pos, d['end']], ok))
    return out


def impact(scope, coarse, plan_routes, space=None, esc=None, threshold=0.2, min_mm=2.0):
    """Open connections whose coarse path the plan cuts or lengthens by more than threshold (and min_mm). Pads
    start from their exact escape stubs (`space`); a stub the plan's copper comes too close to is closed."""
    t0 = time.perf_counter()
    octi = scope.octi
    esc = {} if esc is None else esc
    after = coarse.owner.copy()
    shapes, by_layer = [], {}
    for r in plan_routes:
        for t in r['tracks']:
            a, b = (t['x1'], t['y1']), (t['x2'], t['y2'])
            g = (LineString([a, b]) if math.dist(a, b) > 0 else Point(a)).buffer(t['width'] / 2, 4)
            coarse.paint(g, r['net'], [t['layer']], owner=after)
            shapes.append(g)
            by_layer.setdefault(t['layer'], []).append((g, r['net']))
        for v in r['vias']:
            g = Point(v['x'], v['y']).buffer(v['size'] / 2, 8)
            coarse.paint(g, r['net'], octi.copper, owner=after)
            shapes.append(g)
            for l in octi.copper:
                by_layer.setdefault(l, []).append((g, r['net']))
    if not shapes:
        return [], round(time.perf_counter() - t0, 3), 0
    from shapely.ops import unary_union
    plan_area = unary_union(shapes)
    plan_layers = {l: (unary_union([g for g, _ in v]), max(octi.net_clearance(n)[0] for _, n in v))
                   for l, v in by_layer.items()}
    pb = plan_area.bounds
    plan_nets = {r['net'] for r in plan_routes}
    names = ', '.join(sorted({r['name'] for r in plan_routes if r.get('name')}))[:200]
    findings, tried = [], 0
    for conn in scope.conns:
        if conn['net'] in plan_nets:
            continue
        a, b = conn['from'], conn['to']
        pa, pb2 = (a['x'], a['y']), (b['x'], b['y'])
        margin = max(5.0, 0.3 * math.dist(pa, pb2))
        win = box(min(pa[0], pb2[0]) - margin, min(pa[1], pb2[1]) - margin, max(pa[0], pb2[0]) + margin,
                  max(pa[1], pb2[1]) + margin)
        if not win.intersects(box(*pb)):
            continue
        tried += 1
        ea0, eb0 = (_end_lines(scope, space, e, coarse.layers, esc) for e in (a, b))
        if not ea0 or not eb0:
            continue                                      # no way out even now: the escape check reports it
        before = coarse.length(coarse.owner, conn['net'], ea0, eb0, margin)
        if not math.isfinite(before):
            continue
        ea1, eb1 = (_end_lines(scope, space, e, coarse.layers, esc, plan_layers) for e in (a, b))
        aft = coarse.length(after, conn['net'], ea1, eb1, margin) if ea1 and eb1 else math.inf
        cut = not math.isfinite(aft)
        if not cut and (aft - before < min_mm or aft < before * (1 + threshold)):
            continue
        ends = [e['pad'] or f"({e['x']:g}, {e['y']:g})" for e in (a, b)]
        ev = {'net': conn['net'], 'before_mm': round(before, 1), 'after_mm': None if cut else round(aft, 1),
              'ratio': None if cut else round(aft / before, 2), 'window_mm': round(margin, 1), 'plan': names}
        parts = [e['pad'].split('.')[0] for e in (a, b) if e['pad']]
        findings.append(_finding(
            'impact', 'cut' if cut else 'lengthened', 'high' if cut else 'medium', parts, ends, [pa, pb2], ev, 'Waymark',
            (f'the plan cuts {ends[0]} -> {ends[1]} ({conn["net"]}) off within {margin:.0f} mm of its ends'
             if cut else f'the plan lengthens {ends[0]} -> {ends[1]} ({conn["net"]}) from about {before:.0f} to '
             f'{aft:.0f} mm') + ': route that connection first, or move the planned copper (a landmark, another layer).'))
    return findings, round(time.perf_counter() - t0, 3), tried


POUR_NECK = 0.13          # mm: half of KiCad's default minimum fill width; a gap narrower than this closes


def pour_cut(board, plan_routes):
    """Pads the plan would fence off from their pour (impact, kind `pour_cut`). `board` holds the fills to judge
    (the refilled copy when there is one). Each fill the plan's copper of another net crosses is cut by that copper
    grown by its clearance and POUR_NECK; pads of the pour's net left on a piece other than the largest are named.
    An estimate from geometry, not a refill: the check and the commit still run the real one."""
    from shapely.ops import unary_union
    t0 = time.perf_counter()
    by_layer = {}
    for r in plan_routes:
        for t in r['tracks']:
            a, b = (t['x1'], t['y1']), (t['x2'], t['y2'])
            g = (LineString([a, b]) if math.dist(a, b) > 0 else Point(a)).buffer(t['width'] / 2, 4)
            by_layer.setdefault(t['layer'], []).append((g, r['net']))
        for v in r['vias']:
            for l in board.copper:
                by_layer.setdefault(l, []).append((Point(v['x'], v['y']).buffer(v['size'] / 2, 8), r['net']))
    names = ', '.join(sorted({r['name'] for r in plan_routes if r.get('name')}))[:200]
    findings = []
    for net, lay, poly in board.fills():
        cutters = [g.buffer(board.net_clearance(n)[0] + POUR_NECK, 4) for g, n in by_layer.get(lay, [])
                   if n != net and g.distance(poly) <= board.net_clearance(n)[0] + POUR_NECK]
        if not cutters:
            continue
        rest = poly.difference(unary_union(cutters))
        parts = [g for g in getattr(rest, 'geoms', [rest]) if g.geom_type == 'Polygon' and g.area > 0.01]
        if len(parts) < 2:
            continue
        big = max(parts, key=lambda g: g.area)
        pads = [it for it in board.items if it.kind == 'pad' and it.net == net and lay in it.layers and it.geom.intersects(poly)]
        for part in parts:
            lost = [it for it in pads if part is not big and it.geom.intersects(part) and not it.geom.intersects(big)]
            if not lost:
                continue
            refs = sorted(board.pad_name(it) for it in lost)
            only = [board.pad_name(it) for it in lost if len(it.layers) == 1]
            c = part.representative_point()
            findings.append(_finding(
                'impact', 'pour_cut', 'high' if only else 'medium', [r.split('.')[0] for r in refs], refs[:12],
                [(c.x, c.y)], {'net': net, 'layer': lay, 'piece_mm2': round(part.area, 2), 'pads': len(refs), 'plan': names},
                'Waymark',
                f"the plan cuts the {net} pour on {lay}: {', '.join(refs[:6])}{' …' if len(refs) > 6 else ''} would be left "
                f"on a {part.area:.1f} mm² piece near ({c.x:.1f}, {c.y:.1f})"
                + ('' if only else ' (their other layers may still join them)')
                + ': move the planned copper, or add a stitch for them (to: "pour") in the same plan.'))
    return findings, round(time.perf_counter() - t0, 3)



# ---------------------------------------------------------------------------- 6. dead_copper
DEAD_ITEMS = 20       # uuids listed per finding


def dead_copper(board, nets=None, parts=None, region=None, skip=()):
    """Tracks and vias that lead nowhere (nets.dead_ends): what a footprint swap, a moved part or a half rip-up
    leaves behind. `board` holds the fills to judge (the refilled copy when there is one). Scope: `nets`; `parts`
    (dead copper within 1 mm of a pad of theirs); `region`. Nets in `skip` (frozen) are left out."""
    from shapely.ops import unary_union

    from .nets import dead_ends
    t0 = time.perf_counter()
    have = {it.net for it in board.items if it.kind in ('track', 'arc', 'via') and it.net}
    rect = box(*region) if region else None
    near = None
    if parts is not None:
        near = unary_union([it.geom for it in board.items if it.kind == 'pad' and it.label in set(parts)]).buffer(1.0)
    findings = []
    for net in sorted(have - set(skip)):
        if nets is not None and net not in nets:
            continue
        for grp in dead_ends(board, net):
            its = grp['items']
            shape = unary_union([it.geom for it in its])
            if (rect is not None and not shape.intersects(rect)) or (near is not None and not shape.intersects(near)):
                continue
            nt = sum(1 for it in its if it.kind != 'via')
            nv = len(its) - nt
            length = sum(it.core.length for it in its if it.kind != 'via' and it.core is not None)
            x1, y1, x2, y2 = shape.bounds
            pads = [h for h in grp['hangs_off'] if h not in ('track', 'via') and ' fill on ' not in h]
            off = grp['hangs_off']
            what = ', '.join(f'{n} {w}{"s" if n != 1 else ""}' for n, w in ((nt, 'track'), (nv, 'via')) if n)
            c = shape.representative_point()
            uuids = [it.uuid for it in its if it.uuid]
            findings.append(_finding(
                'dead_copper', 'dead_end' if off else 'floating', 'low', [h.split('.')[0] for h in pads], pads,
                [(x1, y1), (x2, y2)],
                {'net': net, 'tracks': nt, 'vias': nv, 'length_mm': round(length, 2), 'hangs_off': off,
                 'items': uuids[:DEAD_ITEMS], 'more_items': max(0, len(uuids) - DEAD_ITEMS)},
                'Waymark',
                f"{net}: {what} ({length:.1f} mm) near ({c.x:.1f}, {c.y:.1f}) "
                + (f"hang off {', '.join(off[:4])} and lead to no other pad or pour" if off else 'touch no pad or pour')
                + ': rip_up(items) removes them (dry_run first); keep them if the dead end is meant (a stub, an antenna).'))
    return findings, round(time.perf_counter() - t0, 3)
