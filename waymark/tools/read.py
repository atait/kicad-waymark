"""Read tools: board_status, render, snapshot_to_disk (docs/TOOLS.md §2). None of them needs an idle editor:
they use only the live string and temp copies."""
from pathlib import Path
from types import SimpleNamespace

from ..connectivity import by_net, unconnected
from ..drc import all_problems, new_violations, problem
from ..envelope import WaymarkError
from ..live import guard_write, materialize
from ..render import board_bounds, render as draw, update_pane
from ..rules import capabilities, rules
from . import BOARD, Result, Tool, schema

NET_LIST = {'type': 'array', 'items': {'type': 'string'}}


# ---------------------------------------------------------------------------- open problems (§4.3)
def measure(ctx, record=True):
    """Open problems of the live board now: unconnected items + new DRC errors, from a refill DRC (reused
    while the board is unchanged). record: count it as this call's measurement."""
    drc, secs, reused = ctx.board_drc()
    run = ctx.run
    if run.baseline is None:
        run.baseline = drc
    new = new_violations(drc, run.baseline, created_uuids=ctx.created_uuids)
    open_all = unconnected(drc, ctx.index(), ctx.octi())
    new_err = sum(1 for v in new if v.get('severity') == 'error')
    now = len(open_all) + new_err
    if record:
        run.measure(now)
    return SimpleNamespace(drc=drc, seconds=secs, reused=reused, new=new, open=open_all, new_errors=new_err, now=now)


# ---------------------------------------------------------------------------- board_status
def _where(e, copper):
    lays = e['layers'] or []
    lay = 'all layers' if len(lays) > 1 and len(lays) == len(copper) else '+'.join(lays) or '?'
    return f"{e['pad'] or e['kind']} ({e['x']:g}, {e['y']:g} {lay})"


def _brief(ctx, open_all, rows, new, idx, want):
    """board_status detail brief (the default): one line per net with open connections, one line per open
    connection, one per new DRC problem."""
    cap = ctx.cap
    rows = [r for r in rows if r['open'] or want]
    rules_of = {}
    for r in rows:                                    # the class rules once, then each net by its class
        key = (r['net_class'], r['width'], r['clearance'], tuple(r['via']))
        rules_of[key] = rules_of.get(key, 0) + 1
    classes = [f"{c}: width {w:g}, clearance {cl:g}, via {v[0]:g}/{v[1]:g} ({n} net{'s' if n != 1 else ''} below)"
               for (c, w, cl, v), n in rules_of.items()]
    nets = [f"{r['net']} [{r['net_class']}]: {r['open']} open, {r['done']} done" + ('; FROZEN' if r['frozen'] else '')
            for r in rows]
    shown = [e for e in open_all if not want or e['net'] in want]
    opens = [f"{e['net']}: {_where(e['from'], idx.copper)} -> {_where(e['to'], idx.copper)}, {e['distance_mm']:g} mm"
             for e in shown]
    drc = [f"{q['kind']} ({q['severity']})" + (f" at ({q['at']['x']:g}, {q['at']['y']:g})" if q['at'] else '')
           + f": {q['message'][:160]}" for q in (problem(v, idx, True) for v in new)]
    return {'classes': classes, 'nets': cap(nets, 300), 'open': cap(opens, 400), 'new_drc': cap(drc, 30)}


def board_status(ctx):
    p = ctx.params
    detail = p.get('detail', 'brief')
    full = detail == 'full'
    idx, octi = ctx.index(), ctx.octi()
    want = list(p.get('nets') or [])
    unknown = [n for n in want if n not in idx.nets]
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(unknown)}', details={'nets': unknown})
    m = measure(ctx)
    drc, secs, reused, new, open_all, new_err, now = m.drc, m.seconds, m.reused, m.new, m.open, m.new_errors, m.now
    run = ctx.run
    want = set(want)
    rows = by_net(octi, open_all, frozen=ctx.frozen)
    if want:
        rows = [r for r in rows if r['net'] in want]
    elif not full:
        rows = [r for r in rows if r['open']]
    shown = [e for e in open_all if not want or e['net'] in want]
    cap = ctx.cap
    kicad = ctx.server.kicad_info()
    common = {'open_problems': {'now': now, 'unconnected': len(open_all), 'new_drc_errors': new_err,
                                'start': run.start, 'best': run.best},
              'kicad': kicad.get('line'), 'drc_seconds': secs, 'drc_reused_from_call': reused, 'detail': detail}
    if detail == 'brief':
        fields = dict(_brief(ctx, open_all, rows, new, idx, want), **common)
    else:
        fields = {
        'unconnected': cap(shown, 500 if full else 100),
        'by_net': cap(rows, 2000 if full else 200),
        'new_drc': cap([problem(v, idx, True) for v in new], 200 if full else 20),
        'rules': rules(octi, idx.nets),
        'capabilities': capabilities(ctx.has_dru(), kicad),
        'frozen': {'nets': sorted(ctx.frozen), 'locked_items': idx.locked_count()},
        'routes': [{'route_id': rid, 'name': r['name'], 'nets': r['nets'], 'items': len(r['items'])}
                   for rid, r in list(run.routes.items())[-(200 if full else 50):]],
        **common,
        }
    if full:
        fields['drc_problems'] = cap(all_problems(drc, idx, new), 500)
    nets_open = len({e['net'] for e in open_all})
    warn = len(new) - new_err
    drc_txt = 'no new DRC' if not new else f'{new_err} new DRC errors, {warn} new DRC warnings'
    summary = (f'{len(open_all)} connections open on {nets_open} nets; open problems {now} '
               f'(start {run.start}, best {run.best}); {drc_txt}')
    summary += f'; DRC reused from call {reused}' if reused else f'; refill DRC {secs} s'
    summary += f"; {kicad.get('line')}"
    return Result(summary, fields, nets=tuple(sorted(want)))


# ---------------------------------------------------------------------------- render
def _center(ctx, ref):
    idx = ctx.index()
    d = idx.by_uuid.get(ref)
    if d is None:
        pads = idx.find_pads(ref)
        if not pads:
            raise WaymarkError('BAD_INPUT', f'no pad or item {ref!r} (use REF.PAD, e.g. U1.3, or a uuid)')
        d = pads[0]
    if d['kind'] in ('track', 'arc'):
        return (d['x1'] + d['x2']) / 2, (d['y1'] + d['y2']) / 2
    if d['kind'] == 'footprint':
        return d['at'][0], d['at'][1]
    if 'x' in d:
        return d['x'], d['y']
    raise WaymarkError('BAD_INPUT', f'{ref!r} is a {d["kind"]}, which has no single position; give a region')


def _region(ctx, octi, r):
    if r is None:
        return board_bounds(octi), 'the whole board'
    if 'around' in r:
        if set(r) - {'around', 'margin'}:
            raise WaymarkError('BAD_INPUT', 'region: give either {x1, y1, x2, y2} or {around, margin}, not both')
        m = r.get('margin', 3.0)
        if m <= 0:
            raise WaymarkError('BAD_INPUT', 'region.margin must be > 0')
        x, y = _center(ctx, r['around'])
        return {'x1': round(x - m, 3), 'y1': round(y - m, 3), 'x2': round(x + m, 3), 'y2': round(y + m, 3)}, \
            f"around {r['around']}"
    if not all(k in r for k in ('x1', 'y1', 'x2', 'y2')):
        raise WaymarkError('BAD_INPUT', 'region needs x1, y1, x2, y2 (or around)')
    x1, x2 = sorted((r['x1'], r['x2']))
    y1, y2 = sorted((r['y1'], r['y2']))
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        raise WaymarkError('BAD_INPUT', 'region is empty (zero width or height)')
    return {'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2}, f'({x1:g}, {y1:g})-({x2:g}, {y2:g})'


def render(ctx):
    p = ctx.params
    octi, idx = ctx.octi(), ctx.index()
    region, where = _region(ctx, octi, p.get('region'))
    layers = p.get('layers') or list(octi.copper)
    bad = [l for l in layers if l not in octi.copper]
    if bad:
        raise WaymarkError('BAD_INPUT', f'not a copper layer of this board: {", ".join(bad)} (board has '
                         f'{", ".join(octi.copper)})')
    nets = p.get('nets') or []
    unknown = [n for n in nets if n not in idx.nets]
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(unknown)}')
    asked = p.get('overlay') or 'last'
    last = ctx.run.last_copper
    overlay = 'last' if asked == 'last' and last else 'none'
    run = ctx.run
    run.renders += 1
    png = run.dir / f'render_{run.renders:04d}.png'
    w, h = region['x2'] - region['x1'], region['y2'] - region['y1']
    title = f'{Path(ctx.board).name}  {where}  ({w:.1f} x {h:.1f} mm)  {", ".join(layers)}'
    hit = ctx.server.drc_cache.get(ctx.key)          # the open connections, if the last DRC is of this board
    rats = [((e['from']['x'], e['from']['y']), (e['to']['x'], e['to']['y']))
            for e in unconnected(hit['result'], idx)] if hit else []
    if overlay == 'last':
        title += f"  + {last['check_id']} ({'ok' if last['ok_copper'] else 'NOT ok'})"
        ov = last
    else:
        ov = None
    size, secs = draw(octi, region, layers, nets, png, px_per_mm=p.get('px_per_mm'), title=title, ratsnest=rats,
                      overlay=ov)
    pane = update_pane(ctx.run_root, png, title)
    if overlay == 'last':
        note = f" ({last['check_id']}'s copper, problems marked x)"
    elif p.get('overlay') == 'last':
        note = ' (nothing checked or batched yet)'
    else:
        note = ''
    summary = f'rendered {w:.1f} x {h:.1f} mm {where} on {", ".join(layers)}; overlay: {overlay}{note}'
    fields = {'png_path': str(png), 'pane_updated': pane, 'region': region, 'layers': layers, 'overlay': overlay,
              'size_px': size, 'ratsnest': len(rats), 'seconds': secs}
    return Result(summary, fields, image=str(png) if p.get('image', True) else None, nets=tuple(nets))


# ---------------------------------------------------------------------------- snapshot_to_disk
def snapshot_to_disk(ctx):
    raw = ctx.params['path']
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise WaymarkError('BAD_INPUT', f'path must be absolute: {raw!r}')
    if path.suffix == '.kicad_pcb':
        dest, name = path.parent, path.name
    else:
        dest, name = path, Path(ctx.board).name
    guard_write(dest, ctx.project_dir)
    try:
        files = materialize(ctx.text, ctx.board, dest, project_dir=ctx.project_dir, name=name, pro=ctx.rules['pro'])
    except OSError as e:
        raise WaymarkError('BAD_INPUT', f'cannot write to {dest}: {e.strerror or e}')
    summary = f'live board written to {files["pcb"]} ({len(ctx.text)} chars, fingerprint {ctx.fp[:12]})' + \
        (' with its .kicad_pro' if files['pro'] else '') + (' and .kicad_dru' if files['dru'] else '')
    return Result(summary, {'files': files, 'fingerprint': ctx.fp})


TOOLS = [
    Tool('board_status',
         'What is open: connections, open problems (unconnected + new DRC errors), new DRC problems. Refill DRC '
         'on a temp copy (reused while the board is unchanged); never saves.',
         schema({'board': BOARD,
                 'nets': {**NET_LIST, 'description': 'Only these nets.'},
                 'detail': {'type': 'string', 'enum': ['brief', 'summary', 'full'],
                            'description': 'brief (default): a line per open net and connection; summary: JSON with '
                                           'rules, capabilities, route ids; full: also every net and DRC problem.'}}),
         board_status),
    Tool('render',
         'PNG of a board region from the live board, layers overlaid, open connections dashed; refreshes the '
         "human's viewer pane.",
         schema({'board': BOARD,
                 'region': {'type': 'object', 'description': '{x1, y1, x2, y2}, or {around: REF.PAD or uuid, margin '
                            '(3)}. Default: whole board.',
                            'properties': {'x1': {'type': 'number'}, 'y1': {'type': 'number'},
                                           'x2': {'type': 'number'}, 'y2': {'type': 'number'},
                                           'around': {'type': 'string'}, 'margin': {'type': 'number'}},
                            'additionalProperties': False},
                 'layers': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Default: all copper.'},
                 'nets': {**NET_LIST, 'description': 'Nets to emphasise; others are dimmed.'},
                 'overlay': {'type': 'string', 'enum': ['last', 'none'],
                             'description': 'last (default): the last checked or batched copper.'},
                 'image': {'type': 'boolean', 'description': 'Return the PNG inline (default true); false: path only.'},
                 'px_per_mm': {'type': 'number', 'exclusiveMinimum': 0,
                               'description': 'Default: fits within 2000 px.'}}),
         render),
    Tool('snapshot_to_disk',
         'Writes the live board with its .kicad_pro/.kicad_dru to `path` (outside the project folder) for your '
         'own scripts.',
         schema({'board': BOARD, 'path': {'type': 'string', 'description': 'Absolute directory or .kicad_pcb path.'}},
                required=('board', 'path')),
         snapshot_to_disk),
]
