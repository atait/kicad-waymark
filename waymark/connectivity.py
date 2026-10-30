"""Open connections from the refill DRC's unconnected_items, mapped to pads (docs/TOOLS.md §2.1).

Same method as the bench (eval/bench_octiroute.py `connections`), but by item uuid through the board
index instead of parsing descriptions. Connections per net = same-net pad groups - 1, overlapping pads
counted once (as eval/corpus/strip.py counts them, which matches DRC).
"""
import math

from .drc import map_item


def _end(it, index):
    d = index.by_uuid.get(it.get('uuid'))
    x, y = it['pos']['x'], it['pos']['y']
    if d is not None and d['kind'] == 'pad':
        return {'pad': index.pad_name(d), 'kind': 'pad', 'x': d['x'], 'y': d['y'], 'layers': d['layers'],
                'uuid': it.get('uuid')}, d['net']
    m = map_item(it, index)
    layers = [m['layer']] if m['layer'] and m['layer'] != 'all' else (d['layers'] if d and 'layers' in d else [])
    return {'pad': None, 'kind': m['kind'], 'x': x, 'y': y, 'layers': layers, 'uuid': it.get('uuid')}, m['net']


def unconnected(drc, index, octi=None):
    """[{net, from, to, distance_mm, net_class}], grouped by net, DRC order within a net."""
    out = []
    for u in drc.get('unconnected_items', []):
        items = u.get('items', [])
        if len(items) < 2:
            continue
        a, na = _end(items[0], index)
        b, nb = _end(items[1], index)
        net = na if a['pad'] else nb if b['pad'] else (na or nb)
        cls = None
        if octi is not None and net:
            classes = octi.net_classes(net)
            cls = classes[0] if classes else None
        out.append({'net': net, 'from': a, 'to': b,
                    'distance_mm': round(math.hypot(a['x'] - b['x'], a['y'] - b['y']), 3), 'net_class': cls})
    out.sort(key=lambda e: str(e['net']))          # stable: DRC order within a net
    return out


def closes(before_open, after_open, nets, joined, limit=50):
    """What a commit closed (docs/TOOLS.md §2.6), from KiCad after it, never from the plan:
    - `closed` {net: n}: how many fewer connections of each of `nets` the refill DRC counts after the commit
      than before it (the same count board_status gives);
    - `closes` [{net, from, to}]: connections of the earlier list that KiCad's connectivity now joins
      (`joined(uuid)` -> the uuids connected to that item, or None when KiCad can't say). A pair the DRC still
      lists open is never named, nor more pairs on a net than its count went down by.
    Returns (closes, closed, verified): verified False when KiCad couldn't be asked (counts only)."""
    def label(e):
        return e['pad'] or f"({e['x']:g},{e['y']:g})"

    def key(e):
        return frozenset((label(e['from']), label(e['to'])))
    nets = set(nets)
    still = {key(e) for e in after_open}
    n_before, n_after = {}, {}
    for e in before_open:
        n_before[e['net']] = n_before.get(e['net'], 0) + 1
    for e in after_open:
        n_after[e['net']] = n_after.get(e['net'], 0) + 1
    closed = {n: n_before.get(n, 0) - n_after.get(n, 0) for n in sorted(nets, key=str)
              if n_before.get(n, 0) - n_after.get(n, 0) > 0}
    out, verified, clusters = [], True, {}
    for e in before_open:
        net = e['net']
        if net not in closed or key(e) in still or sum(1 for c in out if c['net'] == net) >= closed[net]:
            continue
        a, b = e['from'].get('uuid'), e['to'].get('uuid')
        if not a or not b:
            continue
        group = next((g for g in clusters.get(net, []) if a in g), None)
        if group is None:
            group = joined(a)
            if group is None:
                verified = False
                break
            clusters.setdefault(net, []).append(group)
        if b in group:
            out.append({'net': net, 'from': label(e['from']), 'to': label(e['to'])})
    return (out[:limit] if verified else []), closed, verified


def closes_text(closes, closed, verified):
    """'; closes 3: GND U1.3 -> C1.2, …' for a summary line, or ''."""
    n = sum(closed.values())
    if not n:
        return '; closes no connection'
    if verified and not closes:
        return f'; closes {n}'
    named = ', '.join(f"{c['from']} -> {c['to']}" for c in closes[:4])
    more = n - min(len(closes), 4)
    tail = (f' and {more} more' if named else '') if more > 0 else ''
    if named and len(closes) == n:
        return f'; closes {n}: {named}{tail}'
    by_net = ', '.join(f'{k} {v}' for k, v in list(closed.items())[:4])
    return f'; closes {n} ({by_net})' + (f': {named}{tail}' if named else '' if verified else
                                         ' (KiCad could not name them)')


def pad_groups(octi):
    """{net: number of pad groups}: same-net pads that overlap on a shared layer count once."""
    by_net = {}
    for it in octi.items:
        if it.kind == 'pad' and it.net and not it.net.startswith('<'):
            by_net.setdefault(it.net, []).append(it)
    out = {}
    for net, pads in by_net.items():
        parent = list(range(len(pads)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i in range(len(pads)):
            for j in range(i + 1, len(pads)):
                if pads[i].layers & pads[j].layers and pads[i].geom.intersects(pads[j].geom):
                    parent[find(i)] = find(j)
        out[net] = len({find(i) for i in range(len(pads))})
    return out


def by_net(octi, open_list, frozen=(), given_up=()):
    """Per-net counts and rules for every net with at least one connection."""
    groups = pad_groups(octi)
    opened = {}
    for e in open_list:
        opened[e['net']] = opened.get(e['net'], 0) + 1
    rows = []
    for net in sorted(set(groups) | set(opened), key=str):
        if net is None:
            continue
        total = max(0, groups.get(net, 0) - 1)
        n_open = opened.get(net, 0)
        if total == 0 and n_open == 0:
            continue
        w, vd, vdr = octi.net_rules(net)
        clr, cls = octi.net_clearance(net)
        rows.append({'net': net, 'open': n_open, 'done': max(0, total - n_open), 'net_class': cls,
                     'width': w, 'clearance': clr, 'via': [vd, vdr], 'given_up': net in given_up,
                     'frozen': net in frozen})
    return rows


def _end_label(e):
    return e['pad'] or f"{e['kind']} ({e['x']:g}, {e['y']:g})"


def _near_pad(index, net, x, y, within=5.0):
    """The nearest pad of `net` to (x, y), within `within` mm: how a cut-off track or via end is named."""
    if index is None:
        return None
    best = min(((math.hypot(p['x'] - x, p['y'] - y), p) for p in index.pads if p['net'] == net), default=None,
               key=lambda t: t[0])
    return index.pad_name(best[1]) if best and best[0] <= within else None


def pour_islands(before_open, after_open, new_problems=(), index=None):
    """Pour islands a change created or cut off (docs/TOOLS.md §4.11), from two refill DRCs: the board before
    and the board with the change. Adding copper disconnects nothing except through a zone refill, so a net with
    more open connections after than before had copper cut off its pour: each new open pair of that net names
    where. A new `isolated_copper` problem is an island the refill kept with no connection.
    before_open, after_open: unconnected() lists; new_problems: problem objects new with the change.
    Returns [{kind: cut_off | isolated, net, at {x, y}, ends [label], message}]."""
    def sig(e):
        return frozenset((_end_label(x), round(x['x'], 3), round(x['y'], 3)) for x in (e['from'], e['to']))
    cnt_b, cnt_a = {}, {}
    for e in before_open:
        cnt_b[e['net']] = cnt_b.get(e['net'], 0) + 1
    for e in after_open:
        cnt_a[e['net']] = cnt_a.get(e['net'], 0) + 1
    seen = {sig(e) for e in before_open}
    out = []
    for net in sorted(cnt_a, key=str):
        extra = cnt_a[net] - cnt_b.get(net, 0)
        if extra <= 0:
            continue
        fresh = [e for e in after_open if e['net'] == net and sig(e) not in seen] or \
            [e for e in after_open if e['net'] == net]
        for e in fresh[:extra]:
            a, b = e['from'], e['to']
            ends = [x for x in (a, b) if x['kind'] != 'zone'] or [a]     # copper, not the pour itself
            near = [x['pad'] or _near_pad(index, net, x['x'], x['y']) for x in (a, b)]
            names = [_end_label(x) + (f' (near {n})' if n and not x['pad'] else '') for x, n in zip((a, b), near)]
            out.append({'kind': 'cut_off', 'net': net, 'at': {'x': round(ends[0]['x'], 4), 'y': round(ends[0]['y'], 4)},
                        'near_pads': [n for x, n in zip((a, b), near) if n and x['kind'] != 'zone'],
                        'ends': names,
                        'message': f"{net}: {names[0]} and {names[1]} are no longer joined: the refilled pour has "
                                   'cut one of them off (an island, or a pour neck closed)'})
    for p in new_problems:
        if p['kind'] == 'isolated_copper':
            net = next((i['net'] for i in p['items'] if i.get('net')), None)
            at = p['at'] or {'x': None, 'y': None}
            out.append({'kind': 'isolated', 'net': net, 'at': at, 'near_pads': [],
                        'ends': [i['ref'] for i in p['items']][:2],
                        'message': f"{net or 'a zone'}: an isolated island of copper" +
                                   (f" at ({at['x']:g}, {at['y']:g})" if at['x'] is not None else '') +
                                   (f" on {p['layer']}" if p['layer'] else '')})
    return out


def islands_text(islands, limit=3):
    """'; POUR: GND cut off at (x, y), …' for a summary line, or ''."""
    if not islands:
        return ''
    parts = [f"{i['net']} {'cut off' if i['kind'] == 'cut_off' else 'island'} at ({i['at']['x']:g}, {i['at']['y']:g})"
             + (f" ({'/'.join(i['near_pads'])})" if i.get('near_pads') else '')
             if i['at'].get('x') is not None else f"{i['net']} {i['kind']}" for i in islands[:limit]]
    more = f' and {len(islands) - limit} more' if len(islands) > limit else ''
    return f"; POUR ISLANDS: {', '.join(parts)}{more} (see pour_islands)"
