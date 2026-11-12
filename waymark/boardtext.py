"""A light index of the board text: what has a uuid, where it is, its net, and whether it is locked.

Built from the live string (get_as_string) or a saved file; the two differ in formatting only (S1.1).
Used to map DRC items to pads, resolve highlight items, count locked items and diff two board states.
Geometry for clearance and rendering comes from octiroute.Board instead.
"""
import hashlib
import math
import re

import octiroute
from octiroute import kid, kids, nums, xy

_NUMERIC = re.compile(r'\d+')


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _net_of(node):
    """Net name as written in the file (octiroute's form): (net_name ...), (net N "name") or (net "name")."""
    nn = kid(node, 'net_name')
    if nn and len(nn) > 1:
        return nn[1] or None
    n = kid(node, 'net')
    if not n or len(n) < 2:
        return None
    v = n[-1]
    return None if (v == '' or _NUMERIC.fullmatch(v) and len(n) == 2) else v


def _locked(node):
    """KiCad 10 writes (locked yes); older footprints carry a bare `locked` atom."""
    k = kid(node, 'locked')
    return bool(k and len(k) > 1 and k[1] == 'yes') or any(c == 'locked' for c in node[1:] if isinstance(c, str))


def _uuid(node):
    u = kid(node, 'uuid') or kid(node, 'tstamp')
    return u[1] if u and len(u) > 1 else None


def _r(v):
    return round(v, 6)


class BoardText:
    def __init__(self, text):
        root = octiroute.parse_sexpr(text)
        self.copper = [c[1] for c in kid(root, 'layers')[1:]
                       if isinstance(c, list) and len(c) > 1 and str(c[1]).endswith('.Cu')]
        cu = self.copper
        self.footprints, self.pads, self.tracks, self.vias, self.zones = {}, [], {}, {}, {}
        self.by_uuid = {}
        self.nets = set()
        for fp in kids(root, 'footprint'):
            fx, fy, *fr = nums(kid(fp, 'at'))
            frot = fr[0] if fr else 0.0
            ref = next((p[2] for p in kids(fp, 'property') if len(p) > 2 and p[1] == 'Reference'), None)
            if ref is None:
                t = next((t for t in kids(fp, 'fp_text') if len(t) > 2 and t[1] == 'reference'), None)
                ref = t[2] if t else '?'
            fu = _uuid(fp)
            side = kid(fp, 'layer')
            f = {'kind': 'footprint', 'ref': ref, 'uuid': fu, 'at': (_r(fx), _r(fy), _r(frot)), 'locked': _locked(fp),
                 'side': 'B' if side and side[1] == 'B.Cu' else 'F'}
            if fu:
                self.footprints[fu] = f
                self.by_uuid[fu] = f
            for pad in kids(fp, 'pad'):
                num = pad[1]
                at = nums(kid(pad, 'at'))
                dx, dy = octiroute.kicad_rot(at[0], at[1], frot)
                size = nums(kid(pad, 'size'), 2) if kid(pad, 'size') else (0.0, 0.0)
                lay = kid(pad, 'layers')
                layers = octiroute.expand_layers(lay[1:] if lay else [], cu)
                pf, pt = kid(pad, 'pinfunction'), kid(pad, 'pintype')
                p = {'kind': 'pad', 'ref': f'{ref}.{num}', 'uuid': _uuid(pad), 'net': _net_of(pad),
                     'x': _r(fx + dx), 'y': _r(fy + dy), 'layers': [l for l in cu if l in layers],
                     'radius': max(size) / 2 if size else 0.0, 'footprint': ref, 'locked': f['locked'],
                     'number': num, 'size': [_r(size[0]), _r(size[1])] if size else [0.0, 0.0],
                     'angle': _r(at[2]) if len(at) > 2 else _r(frot), 'shape': pad[3] if len(pad) > 3 else None,
                     'smd': pad[2] == 'smd' if len(pad) > 2 else False,
                     'function': pf[1] if pf and len(pf) > 1 else None, 'pintype': pt[1] if pt and len(pt) > 1 else None}
                self.pads.append(p)
                if p['uuid']:
                    self.by_uuid[p['uuid']] = p
                if p['net']:
                    self.nets.add(p['net'])
        for kind in ('segment', 'arc'):
            for s in kids(root, kind):
                a, b = xy(kid(s, 'start')), xy(kid(s, 'end'))
                t = {'kind': 'track' if kind == 'segment' else 'arc', 'uuid': _uuid(s), 'net': _net_of(s),
                     'layer': kid(s, 'layer')[1], 'x1': _r(a[0]), 'y1': _r(a[1]), 'x2': _r(b[0]), 'y2': _r(b[1]),
                     'width': nums(kid(s, 'width'))[0], 'locked': _locked(s)}
                self._add(self.tracks, t)
        for v in kids(root, 'via'):
            x, y = xy(kid(v, 'at'))
            names = kid(v, 'layers')[1:]
            idx = sorted(cu.index(n) for n in names if n in cu)
            d = {'kind': 'via', 'uuid': _uuid(v), 'net': _net_of(v), 'x': _r(x), 'y': _r(y),
                 'size': nums(kid(v, 'size'))[0], 'drill': nums(kid(v, 'drill'))[0],
                 'layers': cu[idx[0]:idx[-1] + 1] if idx else list(cu), 'locked': _locked(v)}
            self._add(self.vias, d)
        for z in kids(root, 'zone'):
            if kid(z, 'keepout'):
                continue
            names = kid(z, 'layers') or kid(z, 'layer')
            d = {'kind': 'zone', 'uuid': _uuid(z), 'net': _net_of(z),
                 'layers': octiroute.expand_layers(names[1:] if names else [], cu), 'locked': _locked(z)}
            self._add(self.zones, d)
        self.pads_by_ref = {}
        for p in self.pads:
            self.pads_by_ref.setdefault(p['ref'], []).append(p)

    def _add(self, table, d):
        if d['uuid']:
            table[d['uuid']] = d
            self.by_uuid[d['uuid']] = d
        if d['net']:
            self.nets.add(d['net'])

    # ------------------------------------------------------------------ naming
    def pad_name(self, p):
        """REF.PAD, or REF.PAD@x,y when several pads share the name (as octiroute names them)."""
        return p['ref'] if len(self.pads_by_ref.get(p['ref'], [])) <= 1 else f"{p['ref']}@{p['x']:g},{p['y']:g}"

    def ref_of(self, d):
        k = d['kind']
        if k == 'pad':
            return self.pad_name(d)
        if k in ('track', 'arc'):
            return f"{'arc ' if k == 'arc' else ''}track {d['uuid'][:8]}"
        if k == 'via':
            return f"via {d['net']} ({d['x']:g},{d['y']:g})"
        if k == 'zone':
            return f"{d['net'] or 'no-net'} zone"
        if k == 'footprint':
            return d['ref']
        return d.get('uuid') or '?'

    def find_pads(self, spec):
        """'REF.PAD' -> every pad with that name; 'REF.PAD@x,y' -> the nearest copy (within 0.05 mm)."""
        name, at = (spec.split('@', 1) + [None])[:2]
        cands = self.pads_by_ref.get(name, [])
        if at is None or not cands:
            return cands
        try:
            qx, qy = (float(v) for v in at.split(','))
        except ValueError:
            return []
        best = min(cands, key=lambda p: math.hypot(p['x'] - qx, p['y'] - qy))
        return [best] if math.hypot(best['x'] - qx, best['y'] - qy) <= max(0.05, best['radius']) else []

    def locked_count(self):
        return sum(1 for t in (self.footprints, self.tracks, self.vias, self.zones) for d in t.values() if d['locked'])

    # ------------------------------------------------------------------ diff (§4.7)
    def _copper_sigs(self):
        out = {}
        for d in self.tracks.values():
            out[d['uuid']] = ('tracks', d['net'], (d['layer'], d['x1'], d['y1'], d['x2'], d['y2'], d['width']))
        for d in self.vias.values():
            out[d['uuid']] = ('vias', d['net'], (d['x'], d['y'], d['size'], d['drill']))
        return out

    def diff(self, old):
        """Changes from `old` to self: {by_net {net: {tracks [+, -], vias [+, -]}}, footprints_moved [ref], detached}.
        A track or via edited in place counts as one removed and one added."""
        a, b = old._copper_sigs(), self._copper_sigs()
        by_net = {}

        def bump(sig, i):
            what, net, _ = sig
            e = by_net.setdefault(net or '<no net>', {'tracks': [0, 0], 'vias': [0, 0]})
            e[what][i] += 1
        for u, sig in b.items():
            if a.get(u) != sig:
                bump(sig, 0)
        for u, sig in a.items():
            if b.get(u) != sig:
                bump(sig, 1)
        moved = sorted(f['ref'] for u, f in self.footprints.items()
                       if u in old.footprints and old.footprints[u]['at'] != f['at'])
        added = sorted(f['ref'] for u, f in self.footprints.items() if u not in old.footprints)
        removed = sorted(f['ref'] for u, f in old.footprints.items() if u not in self.footprints)
        return {'by_net': by_net, 'footprints_moved': moved + added + removed,
                'detached': self._detached(old, set(moved + removed))}

    @staticmethod
    def _on_pad(p, x, y, layers):
        dx, dy = octiroute.kicad_rot(x - p['x'], y - p['y'], -p['angle'])
        return bool(set(layers) & set(p['layers'])) and abs(dx) <= p['size'][0] / 2 + 1e-6 and abs(dy) <= p['size'][1] / 2 + 1e-6

    def _detached(self, old, refs):
        """Copper the moved or removed parts `refs` left behind: [{pad, net, at [x, y], items [uuid]}], one per pad
        of `old` whose tracks and vias (same net, an end on the pad where it was) no longer end on a pad of the net."""
        out = []
        if not refs:
            return out
        now = {}
        for p in self.pads:
            now.setdefault(p['net'], []).append(p)
        ends = [(t, t['layer'], [(t['x1'], t['y1']), (t['x2'], t['y2'])]) for t in self.tracks.values()] + \
               [(v, None, [(v['x'], v['y'])]) for v in self.vias.values()]
        for p in old.pads:
            if p['footprint'] not in refs or not p['net']:
                continue
            items = [d['uuid'] for d, layer, pts in ends if d['net'] == p['net'] and any(
                self._on_pad(p, x, y, [layer] if layer else d['layers'])
                and not any(self._on_pad(q, x, y, [layer] if layer else d['layers']) for q in now.get(p['net'], []))
                for x, y in pts)]
            if items:
                out.append({'pad': old.pad_name(p), 'net': p['net'], 'at': [p['x'], p['y']], 'items': items})
        return out
