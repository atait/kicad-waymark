"""highlight and get_selection: the editor's selection, both ways (docs/TOOLS.md §2, §4.2).

highlight: items are resolved from the live string's uuids, so no GetItems call is needed; the selection
calls themselves need an idle editor (AS_BUSY otherwise, retried briefly, then EDITOR_BUSY). A highlight
never outlives the next Waymark call: the frame removes it at the start of every call (§4.2), and gives the
human back the selection it replaced unless they have selected something else since.
get_selection: what the human has selected, as Waymark references; KiCad answers it in every editor state.
"""
import re

from shapely.geometry import LineString, Point, box

from ..envelope import WaymarkError
from . import BOARD, Result, Tool, schema

ROUTE_ID = re.compile(r'r\d+')
MAX_ITEMS = 500


def _resolve_items(idx, specs):
    out, missing = [], []
    for s in specs:
        if ROUTE_ID.fullmatch(s):
            raise WaymarkError('UNKNOWN_ROUTE', f'{s} is a route id: highlight takes pads and uuids (rip_up dry_run '
                               'highlights a route)')
        d = idx.by_uuid.get(s)
        if d is not None:
            out.append(d)
            continue
        pads = idx.find_pads(s)
        if pads:
            out.extend(pads)
        else:
            missing.append(s)
    if missing:
        raise WaymarkError('BAD_INPUT', f'no such item: {", ".join(missing)} (pads as REF.PAD, tracks and vias by uuid)',
                         details={'missing': missing})
    return out


def _resolve_region(idx, r, copper):
    if not all(k in r for k in ('x1', 'y1', 'x2', 'y2')):
        raise WaymarkError('BAD_INPUT', 'region needs x1, y1, x2, y2')
    x1, x2 = sorted((r['x1'], r['x2']))
    y1, y2 = sorted((r['y1'], r['y2']))
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        raise WaymarkError('BAD_INPUT', 'region is empty (zero width or height)')
    layers = set(r.get('layers') or copper)
    bad = layers - set(copper)
    if bad:
        raise WaymarkError('BAD_INPUT', f'not a copper layer of this board: {", ".join(sorted(bad))}')
    nets = set(r.get('nets') or [])
    unknown = nets - idx.nets
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(sorted(unknown))}')
    rect = box(x1, y1, x2, y2)
    out = []

    def keep(d, lays):
        return (not nets or d.get('net') in nets) and bool(set(lays) & layers)
    for t in idx.tracks.values():
        if keep(t, [t['layer']]) and LineString([(t['x1'], t['y1']), (t['x2'], t['y2'])]).buffer(t['width'] / 2).intersects(rect):
            out.append(t)
    for v in idx.vias.values():
        if keep(v, v['layers']) and Point(v['x'], v['y']).buffer(v['size'] / 2).intersects(rect):
            out.append(v)
    for p in idx.pads:
        if keep(p, p['layers']) and Point(p['x'], p['y']).buffer(max(p['radius'], 0.01)).intersects(rect):
            out.append(p)
    return out


def highlight(ctx):
    p = ctx.params
    if ('items' in p) == ('region' in p):
        raise WaymarkError('BAD_INPUT', 'give exactly one of items or region')
    hold = p.get('hold', 'next_call')
    seconds = p.get('seconds', 3)
    if 'seconds' in p and hold != 'call':
        raise WaymarkError('BAD_INPUT', 'seconds applies only with hold: "call"')
    idx = ctx.index()
    found = _resolve_items(idx, p['items']) if 'items' in p else _resolve_region(idx, p['region'], idx.copper)
    seen, items = set(), []
    for d in found:
        if d.get('uuid') and d['uuid'] not in seen:
            seen.add(d['uuid'])
            items.append(d)
    items = ctx.cap(items, MAX_ITEMS)
    uuids = [d['uuid'] for d in items]
    listed = [{'kind': d['kind'], 'ref': idx.ref_of(d), 'uuid': d['uuid']} for d in items]
    if not uuids:
        return Result('nothing to highlight in that region', {'selected': 0, 'items': [], 'hold': hold,
                                                               'replaced_human_selection': False})
    shown = ctx.show(uuids)
    selected, replaced = shown['selected'], shown['replaced_human_selection']
    if hold == 'call':
        ctx.sleep(seconds)
        back = ctx.unshow()
        until = f'for {seconds:g} s (cleared before this reply' + (f'; {back})' if back else ')')
    else:
        until = 'until the next Waymark call'
    names = ', '.join(x['ref'] for x in listed[:6]) + (f', … {len(listed) - 6} more' if len(listed) > 6 else '')
    summary = f'highlighted {selected} items ({names}) {until}'
    if selected < len(uuids):
        summary += f'; KiCad selected {selected} of {len(uuids)}'
    if replaced:
        summary += "; it replaced the human's selection, which comes back when the highlight clears"
    return Result(summary, {'selected': selected, 'items': ctx.cap(listed, 100), 'hold': hold,
                            'replaced_human_selection': replaced, 'human_selection_saved': shown['saved']},
                  nets=tuple(sorted({d['net'] for d in items if d.get('net')})))


def describe(idx, d):
    """A selected item as a Waymark reference."""
    k = d['kind']
    out = {'kind': k, 'ref': idx.ref_of(d), 'uuid': d.get('uuid'), 'net': d.get('net'), 'layer': None, 'layers': None}
    if k == 'pad':
        out.update(uuid=None, layers=d['layers'], x=d['x'], y=d['y'])
    elif k in ('track', 'arc'):
        out.update(layer=d['layer'], x1=d['x1'], y1=d['y1'], x2=d['x2'], y2=d['y2'], width=d['width'])
    elif k == 'via':
        out.update(layer='all', layers=d['layers'], x=d['x'], y=d['y'], size=d['size'], drill=d['drill'])
    elif k == 'zone':
        out.update(layers=d['layers'])
    return out


def get_selection(ctx):
    idx = ctx.index()
    uuids = ctx.live.selection_ids()
    items, other = [], []
    for u in uuids:
        d = idx.by_uuid.get(u)
        if d is None:
            other.append(u)
        else:
            items.append(describe(idx, d))
    items.sort(key=lambda e: ('pad', 'track', 'arc', 'via', 'footprint', 'zone').index(e['kind']))
    counts = {}
    for e in items:
        counts[e['kind']] = counts.get(e['kind'], 0) + 1
    if other:
        counts['other'] = len(other)
    pads = [e['ref'] for e in items if e['kind'] == 'pad']
    nets = sorted({e['net'] for e in items if e['net']})
    if not uuids:
        summary = 'nothing is selected in KiCad'
    else:
        parts = [f'{n} {k}{"s" if n != 1 else ""}' for k, n in counts.items()]
        summary = f'{len(uuids)} selected: ' + ', '.join(parts)
        if pads:
            summary += f" (pads {', '.join(pads[:8])}{' …' if len(pads) > 8 else ''})"
        if nets:
            summary += f"; nets {', '.join(nets[:6])}{' …' if len(nets) > 6 else ''}"
    return Result(summary, {'count': len(uuids), 'items': ctx.cap(items, 200), 'pads': ctx.cap(pads, 200),
                            'nets': nets, 'counts': counts, 'other': ctx.cap(other, 50)}, nets=tuple(nets))


TOOLS = [
    Tool('highlight',
         'Selects existing items in KiCad for the human: pads (REF.PAD), tracks and vias (uuid), or a region. '
         'hold "next_call" (default) clears at your next call, "call" after `seconds`; the human\'s selection '
         'comes back.',
         schema({'board': BOARD,
                 'items': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                           'description': 'REF.PAD, REF.PAD@x,y or uuid. Exactly one of items / region.'},
                 'region': {'type': 'object', 'description': '{x1, y1, x2, y2, layers?, nets?} in mm.',
                            'properties': {'x1': {'type': 'number'}, 'y1': {'type': 'number'},
                                           'x2': {'type': 'number'}, 'y2': {'type': 'number'},
                                           'layers': {'type': 'array', 'items': {'type': 'string'}},
                                           'nets': {'type': 'array', 'items': {'type': 'string'}}},
                            'additionalProperties': False},
                 'hold': {'type': 'string', 'enum': ['next_call', 'call']},
                 'seconds': {'type': 'number', 'minimum': 0, 'maximum': 10,
                             'description': 'With hold "call" only; default 3.'}}),
         highlight),
    Tool('get_selection',
         'What the human has selected in KiCad: pads as REF.PAD, tracks and vias by uuid, footprints by REF.',
         schema({'board': BOARD}),
         get_selection),
]
