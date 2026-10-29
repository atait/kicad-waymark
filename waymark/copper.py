"""Copper the agent proposes, as data and as board text.

- `routes_from_params`: the `net`/`tracks`/`vias` or `routes` parameters of check_copper and commit_copper,
  validated against the board (BAD_INPUT), as [{net, name, tracks, vias}].
- `insert_copper`: the board text with planned tracks and vias added (KiCad 10 syntax, nets by name), for
  the temp copy the refill DRC runs on (`write_temp`), and for the fake KiCad in the unit tests.
- `remove_uuids`: the board text without the top-level items of these uuids (the fake KiCad's removal).
- `copper_key`: a canonical form of the copper, so commit_copper can tell that a check_id covers it.
"""
import json
import math
import re
import uuid as uuidlib

from .envelope import WaymarkError


def q(s):
    """A KiCad s-expression string."""
    return '"' + str(s).replace('\\', '\\\\').replace('"', '\\"') + '"'


def fmt(v):
    """mm to 1 nm, without trailing zeros (KiCad's own form)."""
    s = f'{round(float(v) + 0.0, 6):.6f}'.rstrip('0').rstrip('.')
    return '0' if s in ('-0', '') else s


def segment_text(t, net, uid):
    return (f'(segment (start {fmt(t["x1"])} {fmt(t["y1"])}) (end {fmt(t["x2"])} {fmt(t["y2"])}) '
            f'(width {fmt(t["width"])}) (layer {q(t["layer"])}) (net {q(net)}) (uuid {q(uid)}))')


def via_text(v, net, uid, copper):
    return (f'(via (at {fmt(v["x"])} {fmt(v["y"])}) (size {fmt(v["size"])}) (drill {fmt(v["drill"])}) '
            f'(layers {q(copper[0])} {q(copper[-1])}) (net {q(net)}) (uuid {q(uid)}))')


def insert_copper(text, routes, copper, uid=None):
    """(new text, created) with every route's tracks and vias appended before the board's closing paren.
    created: [{uuid, kind ('track' | 'via'), route, net, spec}] in route order."""
    uid = uid or (lambda: str(uuidlib.uuid4()))
    nodes, created = [], []
    for r in routes:
        for t in r['tracks']:
            u = uid()
            nodes.append(segment_text(t, r['net'], u))
            created.append({'uuid': u, 'kind': 'track', 'route': r['name'], 'net': r['net'], 'spec': t})
        for v in r['vias']:
            u = uid()
            nodes.append(via_text(v, r['net'], u, copper))
            created.append({'uuid': u, 'kind': 'via', 'route': r['name'], 'net': r['net'], 'spec': v})
    at = text.rstrip().rfind(')')
    if at < 0:
        raise WaymarkError('INTERNAL', 'board text has no closing paren')
    block = ''.join(f'\t{n}\n' for n in nodes)
    return text[:at] + block + text[at:], created


_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]')


def top_level_spans(text):
    """(start, end, head) of every direct child node of the root s-expression."""
    out, depth, start = [], 0, None
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if tok == '(':
            depth += 1
            if depth == 2:
                start = m.start()
        elif tok == ')':
            if depth == 2:
                head = re.match(r'\(\s*([^\s()"]+)', text[start:start + 64])
                out.append((start, m.end(), head.group(1) if head else ''))
            depth -= 1
    return out


_UUID = re.compile(r'\(uuid\s+"([^"]+)"\)')


def remove_uuids(text, uuids, heads=('segment', 'arc', 'via')):
    """The text without the top-level tracks and vias whose own uuid is in `uuids`; returns (text, removed)."""
    want, cut, removed = set(uuids), [], []
    for s, e, head in top_level_spans(text):
        if head in heads:
            m = _UUID.search(text, s, e)
            if m and m.group(1) in want:
                end = e + 1 if text[e:e + 1] == '\n' else e
                begin = text.rfind('\n', 0, s) + 1 if text[text.rfind('\n', 0, s) + 1:s].strip() == '' else s
                cut.append((begin, end))
                removed.append(m.group(1))
    for s, e in reversed(cut):
        text = text[:s] + text[e:]
    return text, removed


def copper_key(routes):
    """Canonical JSON of the copper (net, name, tracks, vias), rounded to 1 nm."""
    def r6(d):
        return {k: (round(v, 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
                for k, v in sorted(d.items())}
    return json.dumps([{'net': r['net'], 'name': r['name'], 'tracks': [r6(t) for t in r['tracks']],
                        'vias': [r6(v) for v in r['vias']]} for r in routes], sort_keys=True)


def routes_from_params(p, nets, copper):
    """The copper of a check_copper / commit_copper call as [{net, name, tracks, vias}], validated."""
    single = any(k in p for k in ('net', 'tracks', 'vias'))
    if single and 'routes' in p:
        raise WaymarkError('BAD_INPUT', 'give either net/tracks/vias or routes, not both')
    if 'routes' in p:
        raw = p['routes']
        if not raw:
            raise WaymarkError('BAD_INPUT', 'routes is empty')
    elif single:
        if 'net' not in p:
            raise WaymarkError('BAD_INPUT', 'net is required with tracks/vias')
        raw = [{'net': p['net'], 'tracks': p.get('tracks', []), 'vias': p.get('vias', [])}]
    else:
        raise WaymarkError('BAD_INPUT', 'give the copper: net with tracks and/or vias, or routes')
    out, names = [], set()
    for i, r in enumerate(raw):
        where = f'routes[{i}]' if 'routes' in p else 'copper'
        net = r['net']
        if net not in nets:
            raise WaymarkError('BAD_INPUT', f'{where}: unknown net {net!r}', details={'net': net})
        tracks, vias = list(r.get('tracks') or []), list(r.get('vias') or [])
        if not tracks and not vias:
            raise WaymarkError('BAD_INPUT', f'{where}: no tracks and no vias for {net}')
        for k, t in enumerate(tracks):
            if t['layer'] not in copper:
                raise WaymarkError('BAD_INPUT', f'{where}.tracks[{k}]: {t["layer"]} is not a copper layer of this board '
                                 f'({", ".join(copper)})')
            if t['width'] <= 0:
                raise WaymarkError('BAD_INPUT', f'{where}.tracks[{k}]: width must be > 0')
            if math.dist((t['x1'], t['y1']), (t['x2'], t['y2'])) < 1e-6:
                raise WaymarkError('BAD_INPUT', f'{where}.tracks[{k}]: zero length')
        for k, v in enumerate(vias):
            if not 0 < v['drill'] < v['size']:
                raise WaymarkError('BAD_INPUT', f'{where}.vias[{k}]: need 0 < drill < size (got size {v["size"]}, '
                                 f'drill {v["drill"]})')
        name = r.get('name') or net
        if name in names:
            name = f'{name} #{i + 1}'
        names.add(name)
        out.append({'net': net, 'name': name,
                    'tracks': [{k: t[k] for k in ('layer', 'x1', 'y1', 'x2', 'y2', 'width')} for t in tracks],
                    'vias': [{k: v[k] for k in ('x', 'y', 'size', 'drill')} for v in vias]})
    return out


def matches(spec, kind, d, copper, tol=1e-6):
    """Does board item d (a BoardText entry) carry exactly the copper that was asked for?"""
    if d is None or d['kind'] != kind:
        return False
    if kind == 'track':
        same = all(abs(d[k] - spec[k]) <= tol for k in ('x1', 'y1', 'x2', 'y2')) or \
            all(abs(d[a] - spec[b]) <= tol for a, b in (('x1', 'x2'), ('y1', 'y2'), ('x2', 'x1'), ('y2', 'y1')))
        return same and abs(d['width'] - spec['width']) <= tol and d['layer'] == spec['layer']
    return (abs(d['x'] - spec['x']) <= tol and abs(d['y'] - spec['y']) <= tol and abs(d['size'] - spec['size']) <= tol
            and abs(d['drill'] - spec['drill']) <= tol and d['layers'] == list(copper))
