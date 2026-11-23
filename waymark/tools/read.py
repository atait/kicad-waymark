"""Read tools: board_status, render, snapshot_to_disk (docs/TOOLS.md §2). None of them needs an idle editor:
they use only the live string and temp copies."""
from pathlib import Path
from types import SimpleNamespace

from ..connectivity import by_net, unconnected
from ..drc import all_problems, counts_line, drc_difference, new_violations, problem
from ..envelope import WaymarkError
from ..live import guard_write, materialize
from ..render import AGENT_PX, MAX_PX, board_bounds, render as draw, update_pane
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
    if e['kind'] == 'zone':                        # KiCad gives the zone's anchor, not the cut-off piece: see islands
        return f'a piece of the pour ({lay})'
    return f"{e['pad'] or e['kind']} ({e['x']:g}, {e['y']:g} {lay})"


SECTIONS = ('open', 'drc', 'rules', 'capabilities', 'routes')
FULL_LIST = 100                    # detail full: entries per list (a reply must fit the agent's context)
OPEN_LINES = 40                    # more open connections than this (and no nets filter): summarised by net
NET_LINES = 25                     # nets with a line of their own in a summary; the rest by name and count


ISLAND_NETS = 4                    # nets whose pour pieces are located in one reply


def _islands(ctx, nets):
    """nets.islands for each of `nets` on the refilled copy of the board; [] when there is none or nothing is cut off."""
    from ..nets import islands
    if not nets:
        return []
    board = ctx.refilled()
    if board is None:
        return []
    return [f for f in (islands(board, n) for n in nets) if f]


def _open_line(e, copper):
    return f"{e['net']}: {_where(e['from'], copper)} -> {_where(e['to'], copper)}, {e['distance_mm']:g} mm"


def _net_line(r, shown):
    """'GND [Power]: 85 open, 2 done; shortest U1.3 -> C4.2 1.2 mm'."""
    mine = [e for e in shown if e['net'] == r['net']]
    head = f"{r['net']} [{r['net_class']}]: {r['open']} open, {r['done']} done" + ('; FROZEN' if r['frozen'] else '')
    if mine:
        e = min(mine, key=lambda e: e['distance_mm'])
        head += (f"; shortest {e['from']['pad'] or e['from']['kind']} -> {e['to']['pad'] or e['to']['kind']} "
                 f"{e['distance_mm']:g} mm")
    return head


def _drc_lines(diff, idx):
    """The DRC against the session's start as lines: each new routing problem in full, the rest counted."""
    out = [f"NEW {q['kind']} ({q['severity']})" + (f" at ({q['at']['x']:g}, {q['at']['y']:g})" if q['at'] else '')
           + f": {q['message'][:160]}" for q in (problem(v, idx, True) for v in diff['new_routing'][:30])]
    if len(diff['new_routing']) > 30:
        out.append(f"… and {len(diff['new_routing']) - 30} more new routing problems (detail: \"full\")")
    if diff['new_other']:
        out.append(f"new, not routing: {counts_line(diff['new_other'])}")
    if diff['unchanged']:
        out.append(f"unchanged since the session start: {counts_line(diff['unchanged'])}")
    if diff['resolved']:
        out.append(f"resolved since the session start: {counts_line(diff['resolved'])}")
    return out


def _unconnected_out(e):
    """An open connection as published (§2.1): the ends without the internal uuid."""
    return dict(e, **{k: {kk: vv for kk, vv in e[k].items() if kk != 'uuid'} for k in ('from', 'to')})


def board_status(ctx):
    p = ctx.params
    detail = p.get('detail', 'brief')
    full = detail == 'full'
    sections = list(dict.fromkeys(p.get('sections') or ('open', 'drc')))
    idx, octi = ctx.index(), ctx.octi()
    want = list(p.get('nets') or [])
    unknown = [n for n in want if n not in idx.nets]
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(unknown)}', details={'nets': unknown})
    m = measure(ctx)
    drc, secs, reused, open_all, new_err, now = m.drc, m.seconds, m.reused, m.open, m.new_errors, m.now
    run = ctx.run
    want = set(want)
    cap = ctx.cap
    kicad = ctx.server.kicad_info()
    fields = {'open_problems': {'now': now, 'unconnected': len(open_all), 'new_drc_errors': new_err,
                                'start': run.start, 'best': run.best},
              'kicad': kicad.get('line'), 'drc_seconds': secs, 'drc_reused_from_call': reused, 'detail': detail,
              'sections': sections}
    shown = [e for e in open_all if not want or e['net'] in want]
    notes = []
    if 'open' in sections:
        rows = by_net(octi, open_all, frozen=ctx.frozen)
        rows = [r for r in rows if r['net'] in want] if want else [r for r in rows if r['open'] or full]
        if full:
            fields['unconnected'] = cap([_unconnected_out(e) for e in shown], FULL_LIST)
            fields['by_net'] = cap(rows, FULL_LIST)
        elif len(shown) > OPEN_LINES and not want:
            rows.sort(key=lambda r: (-r['open'], str(r['net'])))
            lines = [_net_line(r, shown) for r in rows[:NET_LINES]]
            if rows[NET_LINES:]:
                lines.append(f'{len(rows) - NET_LINES} more nets: ' + ', '.join(f"{r['net']} {r['open']}"
                                                                              for r in rows[NET_LINES:]))
            fields['nets'] = lines
            fields['open_summarised'] = True
            notes.append(f'open list summarised by net ({len(shown)} > {OPEN_LINES}): nets=[…] or detail "full" lists '
                         'every connection')
        else:
            fields['open'] = cap([_open_line(e, idx.copper) for e in shown], 400)
            fields['open_summarised'] = False
    if 'open' in sections:                             # where the cut-off pour pieces are (§4.11)
        zone_nets = list(dict.fromkeys(e['net'] for e in shown if 'zone' in (e['from']['kind'], e['to']['kind'])))
        found = _islands(ctx, zone_nets[:ISLAND_NETS])
        if found:
            fields['islands'] = ([{k: v for k, v in f.items()} for f in found] if full else
                                 [ln for f in found for ln in [f['main']] + [i['text'] for i in f['islands']]
                                  + ([f"{f['more']} more {f['net']} islands"] if f['more'] else [])])
    diff = drc_difference(drc, run.baseline, ctx.created_uuids)
    if 'drc' in sections:
        if full:
            def of_nets(ps):                               # with nets: only problems naming one of them
                return [q for q in ps if not want or any(i['net'] in want for i in q['items'])]
            new = diff['new_routing'] + diff['new_other']
            fields['new_drc'] = cap(of_nets([problem(v, idx, True) for v in new]), FULL_LIST)
            fields['drc_problems'] = cap(of_nets([q for q in all_problems(drc, idx, new) if not q['new']]), FULL_LIST)
            fields['drc_resolved'] = cap(of_nets([problem(v, idx, False) for v in diff['resolved']]), FULL_LIST // 2)
            if ctx.cap.truncated:
                notes.append(f'lists capped at {FULL_LIST}: narrow with nets, or read snapshot_to_disk')
        else:
            fields['drc'] = _drc_lines(diff, idx)
    if 'rules' in sections:
        r = rules(octi, idx.nets)
        if full:
            fields['rules'] = r
            fields['frozen'] = {'nets': sorted(ctx.frozen), 'locked_items': idx.locked_count()}
        else:
            b = r['board']
            fields['rules'] = [f"{c['name']}: width {c['width']:g}, clearance {c['clearance']:g}, via "
                               f"{c['via'][0]:g}/{c['via'][1]:g} ({c['nets']} nets)" for c in r['netclasses']] + [
                f"board: min clearance {b['min_clearance']:g}, edge {b['edge']:g}, hole {b['hole']:g}, hole to hole "
                f"{b['hole_to_hole']:g}; {idx.locked_count()} locked items"
                + (f"; frozen nets {', '.join(sorted(ctx.frozen))}" if ctx.frozen else '')]
    if 'capabilities' in sections:
        fields['capabilities'] = capabilities(ctx.has_dru(), kicad)
    if 'routes' in sections:
        live = [(rid, r, sum(1 for it in r['items'] if it['uuid'] in idx.by_uuid)) for rid, r in run.routes.items()]
        recs = [(rid, r, n) for rid, r, n in live if n and (not want or want & set(r['nets']))][-(500 if full else 100):]
        fields['routes'] = ([{'route_id': rid, 'name': r['name'], 'nets': r['nets'], 'items': n}
                             for rid, r, n in recs] if full else
                            [f"{rid} {r['name']} ({', '.join(map(str, r['nets']))}; {n} items)"
                             for rid, r, n in recs])
        gone = sum(1 for _, _, n in live if not n)
        if gone:
            notes.append(f'{gone} ripped-up routes not listed')
    nets_open = len({e['net'] for e in open_all})
    nr = diff['new_routing']
    nr_err = sum(1 for v in nr if v.get('severity') == 'error')
    other_err = new_err - nr_err
    drc_txt = (f'{nr_err} new routing DRC errors, {len(nr) - nr_err} new routing DRC warnings' if nr else
               'no new routing DRC problems')
    if diff['new_other']:
        drc_txt += f"; {len(diff['new_other'])} other new DRC items" + (f' ({other_err} errors)' if other_err else '')
    summary = (f'{len(open_all)} connections open on {nets_open} nets; open problems {now} '
               f'(start {run.start}, best {run.best}); {drc_txt}')
    summary += f'; DRC reused from call {reused}' if reused else f'; refill DRC {secs} s'
    if notes:
        summary += '; ' + '; '.join(notes)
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


def _plan(ctx, which):
    """The copper of a plan for render: 'last' (the last check or batch) or a check id. Returns an overlay
    {routes, problems_at, check_id, ok_copper}."""
    run = ctx.run
    if which == 'last':
        if not run.last_copper:
            raise WaymarkError('BAD_INPUT', 'region.plan "last": nothing checked or batched yet')
        return run.last_copper
    c = run.checks.get(which)
    if c is None:
        raise WaymarkError('BAD_INPUT', f'region.plan: no check {which!r} (latest: {", ".join(list(run.checks)[-5:]) or "none"})')
    return {'routes': c['routes'], 'problems_at': c.get('problems_at', []), 'check_id': which, 'ok_copper': c['ok_copper']}


def _region(ctx, octi, r):
    if r is None:
        return board_bounds(octi), 'the whole board'
    if 'plan' in r:
        if set(r) - {'plan', 'margin'}:
            raise WaymarkError('BAD_INPUT', 'region: give {plan, margin?} alone')
        ov = _plan(ctx, r['plan'])
        xs = [v for rt in ov['routes'] for t in rt['tracks'] for v in (t['x1'], t['x2'])] + \
            [v['x'] for rt in ov['routes'] for v in rt['vias']]
        ys = [v for rt in ov['routes'] for t in rt['tracks'] for v in (t['y1'], t['y2'])] + \
            [v['y'] for rt in ov['routes'] for v in rt['vias']]
        if not xs:
            raise WaymarkError('BAD_INPUT', f"region.plan {r['plan']}: the plan has no copper")
        m = r.get('margin', 2.0)
        return {'x1': round(min(xs) - m, 3), 'y1': round(min(ys) - m, 3), 'x2': round(max(xs) + m, 3),
                'y2': round(max(ys) + m, 3)}, f"plan {ov['check_id']}"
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
        raise WaymarkError('BAD_INPUT', 'region needs x1, y1, x2, y2 (or around, or plan)')
    x1, x2 = sorted((r['x1'], r['x2']))
    y1, y2 = sorted((r['y1'], r['y2']))
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        raise WaymarkError('BAD_INPUT', 'region is empty (zero width or height)')
    return {'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2}, f'({x1:g}, {y1:g})-({x2:g}, {y2:g})'


def render(ctx):
    p = ctx.params
    octi, idx = ctx.octi(), ctx.index()
    r = p.get('region')
    region, where = _region(ctx, octi, r)
    layers = p.get('layers') or list(octi.copper)
    bad = [l for l in layers if l not in octi.copper]
    if bad:
        raise WaymarkError('BAD_INPUT', f'not a copper layer of this board: {", ".join(bad)} (board has '
                         f'{", ".join(octi.copper)})')
    nets = p.get('nets') or []
    unknown = [n for n in nets if n not in idx.nets]
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(unknown)}')
    run = ctx.run
    plan = _plan(ctx, r['plan']) if r and 'plan' in r else None
    asked = p.get('overlay') or 'last'
    ov = plan or (run.last_copper if asked == 'last' else None)
    overlay = 'plan' if plan else 'last' if ov else 'none'
    run.renders += 1
    png = run.dir / f'render_{run.renders:04d}.png'
    w, h = region['x2'] - region['x1'], region['y2'] - region['y1']
    title = f'{Path(ctx.board).name}  {where}  ({w:.1f} x {h:.1f} mm)  {", ".join(layers)}'
    hit = ctx.server.drc_cache.get(ctx.key)         # the open connections, if the last DRC is of this board
    rats = [((e['from']['x'], e['from']['y']), (e['to']['x'], e['to']['y']))
            for e in unconnected(hit['result'], idx)] if hit else []
    if ov:
        title += f"  + {ov['check_id']} ({'ok' if ov['ok_copper'] else 'NOT ok'})"
    stale = bool(run.fill_stale and idx.zones)
    if stale:
        title += '  [zone fills OLD: refill_zones]'
    image = p.get('image', False)
    size, secs = draw(octi, region, layers, nets, png, px_per_mm=p.get('px_per_mm'), title=title, ratsnest=rats,
                      overlay=ov, max_px=AGENT_PX if image else MAX_PX, dim=bool(plan))
    pane = update_pane(ctx.run_root, png, title)
    if ov:
        note = f" ({ov['check_id']}'s copper" + (' over the dimmed board' if plan else '') + ', problems marked x)'
    elif p.get('overlay') == 'last':
        note = ' (nothing checked or batched yet)'
    else:
        note = ''
    summary = (f'rendered {w:.1f} x {h:.1f} mm {where} on {", ".join(layers)}; overlay: {overlay}{note}; '
               + ('image attached' if image else f'viewer pane updated, image not returned (image: true to see it)')
               + ('; the zone fills drawn are from before the last copper change (DRC refills a copy): refill_zones '
                  'to see them as DRC does' if stale else ''))
    fields = {'fill_stale': stale, 'png_path': str(png), 'pane_updated': pane, 'region': region, 'layers': layers, 'overlay': overlay,
              'size_px': size, 'ratsnest': len(rats), 'seconds': secs}
    return Result(summary, fields, image=str(png) if image else None, nets=tuple(nets))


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
         'What is open and what changed in DRC since the session start. Refill DRC on a temp copy (reused while the '
         'board is unchanged); never saves.',
         schema({'board': BOARD,
                 'nets': {**NET_LIST, 'description': 'Only these nets (lists every connection).'},
                 'sections': {'type': 'array', 'items': {'type': 'string', 'enum': list(SECTIONS)},
                              'description': 'Default [open, drc]; also rules, capabilities, routes.'},
                 'detail': {'type': 'string', 'enum': ['brief', 'full'],
                            'description': 'brief (default): lines, a long open list by net; full: JSON objects, '
                                           'everything.'}}),
         board_status),
    Tool('render',
         'Draws a board region (layers overlaid, open connections dashed, the last plan outlined) to a PNG and the '
         "human's viewer pane. The image comes back only with image: true.",
         schema({'board': BOARD,
                 'region': {'type': 'object', 'description': '{x1, y1, x2, y2}, {around: REF.PAD or uuid, margin (3)}, '
                            'or {plan: "last" or check id, margin (2)}: that plan over the dimmed board. Default: '
                            'whole board.',
                            'properties': {'x1': {'type': 'number'}, 'y1': {'type': 'number'},
                                           'x2': {'type': 'number'}, 'y2': {'type': 'number'},
                                           'around': {'type': 'string'}, 'plan': {'type': 'string'},
                                           'margin': {'type': 'number'}},
                            'additionalProperties': False},
                 'layers': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Default: all copper.'},
                 'nets': {**NET_LIST, 'description': 'Nets to emphasise; others are dimmed.'},
                 'overlay': {'type': 'string', 'enum': ['last', 'none'],
                             'description': 'last (default): the last checked or batched copper.'},
                 'image': {'type': 'boolean', 'description': 'Return the PNG (fits 1000 px); default false.'},
                 'px_per_mm': {'type': 'number', 'exclusiveMinimum': 0}}),
         render),
    Tool('snapshot_to_disk',
         'Writes the live board with its .kicad_pro/.kicad_dru to `path` (outside the project folder) for your '
         'own scripts.',
         schema({'board': BOARD, 'path': {'type': 'string', 'description': 'Absolute directory or .kicad_pcb path.'}},
                required=('board', 'path')),
         snapshot_to_disk),
]
