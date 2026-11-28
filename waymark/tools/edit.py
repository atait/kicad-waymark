"""Edit tools: check_copper, commit_copper, rip_up, refill_zones (docs/TOOLS.md §2).

check_copper is read-only: octiroute's exact checker on a fresh model of the live board, then a refill DRC
on a temp copy with the copper added (the board-only DRC is reused by fingerprint). commit_copper
re-runs the check (reusing the DRC when a check_id covers the same copper on the same board) and writes
the copper through kipy as one commit, so one undo step; it writes nothing when the check fails or the
editor is busy. rip_up removes tracks and vias in one commit, keeps locked and frozen items, and lists them.
refill_zones is KiCad's own Fill All Zones. None of them saves the board.
"""
import math
import re
from collections import deque

from shapely.geometry import LineString, Point, box

from ..boardtext import BoardText, fingerprint
from ..connectivity import closes as closes_of, closes_text, islands_text, pour_islands, unconnected
from ..copper import copper_key, insert_copper, matches, routes_from_params
from ..drc import new_violations, problem as drc_problem, resolved_violations
from ..envelope import WaymarkError
from ..live import materialize
from ..nets import cut as net_cut
from . import BOARD, Result, Tool, schema
from .read import measure

ROUTE_ID = re.compile(r'r\d+')
NUM = {'type': 'number'}
TRACK = {'type': 'object', 'properties': {'layer': {'type': 'string'}, 'x1': NUM, 'y1': NUM, 'x2': NUM, 'y2': NUM,
                                          'width': {'type': 'number', 'exclusiveMinimum': 0}},
         'required': ['layer', 'x1', 'y1', 'x2', 'y2', 'width'], 'additionalProperties': False}
VIA = {'type': 'object', 'properties': {'x': NUM, 'y': NUM, 'size': {'type': 'number', 'exclusiveMinimum': 0},
                                        'drill': {'type': 'number', 'exclusiveMinimum': 0}},
       'required': ['x', 'y', 'size', 'drill'], 'additionalProperties': False}
COPPER = {
    'net': {'type': 'string'},
    'tracks': {'type': 'array', 'items': TRACK},
    'vias': {'type': 'array', 'items': VIA},
    'routes': {'type': 'array', 'minItems': 1, 'description': 'Instead of net/tracks/vias: several routes.',
               'items': {'type': 'object', 'properties': {'net': {'type': 'string'}, 'name': {'type': 'string'},
                                                          'tracks': {'type': 'array', 'items': TRACK},
                                                          'vias': {'type': 'array', 'items': VIA}},
                         'required': ['net'], 'additionalProperties': False}},
}
LIMITS = {'problems': 100, 'warnings': 50, 'new': 50, 'resolved': 20, 'closes': 50, 'listed': 200}

# §3.4 / §3.5: every key always present, in this order.
REFUSAL_KEYS = ('reason', 'cause', 'cause_text', 'net', 'leg', 'illegal_target', 'closest', 'enclosed', 'blockers',
                'vias_tried', 'vias_legal_nearby', 'allowed', 'timed_out', 'budget_s', 'expanded',
                'expansion_cap_hit', 'problems', 'note')
BLOCKER_KEYS = ('kind', 'ref', 'net', 'layer', 'uuid', 'at', 'distance', 'clearance', 'rule', 'planned', 'route',
                'locked', 'found')


def _plural(n, word):
    return f'{n} {word}' + ('' if n == 1 else 's')


def _label(routes):
    return routes[0]['net'] if len(routes) == 1 else f'{len(routes)} routes ({", ".join(r["net"] for r in routes)})'


def _counts(routes):
    return sum(len(r['tracks']) for r in routes), sum(len(r['vias']) for r in routes)


# ---------------------------------------------------------------------------- the check (shared)
def _drc_with_copper(ctx, routes, cid):
    """Refill DRC of the live board plus `routes`, compared with the board alone (check_copper's drc block)."""
    run, idx = ctx.run, ctx.index()
    before = measure(ctx, record=False)                   # the board alone: cached by fingerprint
    text, created = insert_copper(ctx.text, routes, idx.copper)
    d = run.dir / 'check' / cid
    files = materialize(text, ctx.board, d, project_dir=ctx.project_dir, pro=ctx.rules['pro'])
    after, secs = ctx.server.drc_runner(files['pcb'], d / 'drc.json')
    run.drc_runs += 1
    run.drc_seconds += secs
    planned = {c['uuid']: c for c in created}
    mine = ctx.created_uuids | set(planned)
    idx2 = BoardText(text)

    def prob(v, new):
        p = drc_problem(v, idx2, new)
        for it in p['items']:
            c = planned.get(it['uuid'])
            if c is not None:
                it['ref'] = f'planned {c["kind"]} of {c["route"]}'
                p['route'] = p['route'] or c['route']
        return p
    new = [prob(v, True) for v in new_violations(after, before.drc, created_uuids=mine)]
    resolved = [prob(v, False) for v in resolved_violations(before.drc, after)]
    unc_after = unconnected(after, idx2)

    nets = {r['net'] for r in routes}                     # a projection: counts only; names come after a commit
    _, closes, _ = closes_of(before.open, unc_after, nets, lambda u: None)
    vs_base = new_violations(after, run.baseline, created_uuids=mine)
    open_if = len(unc_after) + sum(1 for v in vs_base if v.get('severity') == 'error')
    cap = ctx.cap
    return {'ran': True, 'seconds': secs, 'reused': None, 'new': cap(new, LIMITS['new']),
            'resolved': cap(resolved, LIMITS['resolved']), 'closes': closes,
            'landed': _landed(files['pcb'], routes, closes, before.open),
            'unconnected_after': len(unc_after),
            'pour_islands': cap(pour_islands(before.open, unc_after, new, idx2), LIMITS['closes'])}, open_if, before.now


def _landed(pcb, routes, closes, open_before):
    """Why copper meant to tie a pour together closed nothing (docs/TOOLS.md §4.11): for each via of a net that has
    an open pour connection and that this copper doesn't close, the fill it touches on each layer of the refilled
    check copy, and the piece it ended up in. [] when there is nothing to explain."""
    import octiroute
    from shapely.geometry import Point
    from ..nets import pour_pieces
    pour_nets = {e['net'] for e in open_before if 'zone' in (e['from']['kind'], e['to']['kind'])}
    todo = [(r['net'], v) for r in routes for v in r['vias'] if r['net'] in pour_nets and not closes.get(r['net'])]
    if not todo:
        return []
    try:
        board = octiroute.Board(str(pcb))
    except SystemExit:
        return []
    out, pieces = [], {}
    for net, v in todo[:8]:
        ps = pieces.setdefault(net, pour_pieces(board, net))
        disc = Point(v['x'], v['y']).buffer(v['size'] / 2, 8)
        fills = [(lay, poly) for n, lay, poly in board.fills() if n == net]
        touch = [l for l in board.copper if any(lay == l and poly.intersects(disc) for lay, poly in fills)]
        miss = {l: round(min((poly.distance(disc) for lay, poly in fills if lay == l), default=-1.0), 3)
                for l in board.copper if l not in touch}
        mine = next((p for p in ps if any(it.kind == 'via' and it.geom.distance(Point(v['x'], v['y'])) < 1e-3
                                          for it in p['items'])), None)
        text = (f"via ({v['x']:g}, {v['y']:g}): touches {net} fill on {' and '.join(touch) or 'no layer'}"
                + ''.join(f'; on {l} ' + ('there is no fill of the net' if d < 0 else f'the nearest fill is {d:g} mm away')
                          for l, d in miss.items()))
        if mine is not None:
            text += ('; it is on the main piece, so it joins nothing new' if mine['main'] else
                     f"; its piece is still an island (holds {', '.join(mine['pads'][:4]) or 'no pad'})")
        out.append({'net': net, 'x': v['x'], 'y': v['y'], 'touches': touch, 'nearest_fill_mm': miss,
                    'piece': None if mine is None else 'main' if mine['main'] else 'island', 'text': text})
    return out


def run_check(ctx, routes, drc=True, reuse=None):
    """The check of copper the agent designed. reuse = (check_id, stored check) covering this exact copper on
    this exact board: its DRC is reused, the exact checker always runs."""
    import octiroute
    run = ctx.run
    cid = run.next_id('c', run.checks)
    pcb = ctx.materialized()['pcb']
    model = octiroute.Board(pcb)                          # fresh: check_plan adds the routes to it
    res = octiroute.check_plan(model, routes)
    problems = [p for r in res['routes'] for p in r['problems']]
    warnings = [p for r in res['routes'] for p in r['warnings'] + r['notes']]
    now = run.now
    drc_block = {'ran': False, 'seconds': 0, 'reused': None, 'new': [], 'resolved': [], 'closes': {},
                 'unconnected_after': None, 'pour_islands': []}
    open_if = None
    if reuse is not None:
        rid, stored = reuse
        drc_block = dict(stored['drc'], seconds=0, reused=rid)
        open_if = stored['open_if']
    elif drc:
        if run.baseline is None:
            measure(ctx)                                  # the first DRC is the baseline (§4.3)
        drc_block, open_if, now = _drc_with_copper(ctx, routes, cid)
    ok_copper = not any(p['severity'] == 'error' for p in problems + drc_block['new'])
    problems_at = [(p['at']['x'], p['at']['y']) for p in problems + drc_block['new'] if p['at']]
    run.checks[cid] = {'fp': ctx.key, 'key': copper_key(routes), 'drc': drc_block if drc_block['ran'] else None,
                       'problems_at': problems_at, 'digest': digest(problems, warnings, drc_block['new']),
                       'open_if': open_if, 'ok_copper': ok_copper, 'routes': routes, 'call': ctx.call,
                       'source': 'check_copper'}
    if open_if is not None and reuse is None:
        run.measure(open_if, source='projected')
    run.last_copper = {'routes': routes, 'check_id': cid, 'ok_copper': ok_copper, 'problems_at': problems_at}
    notes = []
    if ctx.has_dru():
        notes.append('custom rules not modelled; the refill DRC judges')
    frozen = sorted({r['net'] for r in routes} & ctx.frozen)
    if frozen:
        notes.append(f'frozen net(s) {", ".join(frozen)}: commit_copper will refuse (FROZEN)')
    cap = ctx.cap
    return {'check_id': cid, 'ok_copper': ok_copper, 'pour_islands': drc_block['pour_islands'],
            'problems': cap(problems, LIMITS['problems']),
            'warnings': cap(warnings, LIMITS['warnings']), 'drc': drc_block, 'open_problems_if_committed': open_if,
            'open_problems_now': now, 'notes': notes, 'fingerprint': ctx.fp}


def digest(problems, warnings, drc_new):
    """What a check found, by kind: commit_copper leaves out a check block that says the same as the one the
    agent already read (the dry run's or check_copper's)."""
    return [sorted(p['kind'] for p in problems if p['severity'] == 'error'), sorted(w['kind'] for w in warnings),
            sorted(p['kind'] for p in drc_new)]


def _verdict(check):
    """'OK' or 'NOT OK: ...' for a summary line."""
    errs = [p for p in check['problems'] if p['severity'] == 'error']
    dnew = [p for p in check['drc']['new'] if p['severity'] == 'error']
    if check['ok_copper']:
        return 'OK'
    parts = []
    if errs:
        kinds = sorted({p['kind'] for p in errs})
        parts.append(f'{_plural(len(errs), "checker problem")} ({", ".join(kinds)})')
    if dnew:
        kinds = sorted({p['kind'] for p in dnew})
        parts.append(f'{_plural(len(dnew), "new DRC error")} ({", ".join(kinds)})')
    return 'NOT OK: ' + ', '.join(parts)


def _drc_text(check):
    d = check['drc']
    if not d['ran']:
        return '; exact checker only (drc false)'
    s = ''
    if d['closes']:
        s += f"; would close {sum(d['closes'].values())} ({', '.join(f'{k} {v}' for k, v in list(d['closes'].items())[:4])})"
    warn = [p for p in d['new'] if p['severity'] == 'warning']
    if warn:
        s += f'; {_plural(len(warn), "new DRC warning")} ({", ".join(sorted({p["kind"] for p in warn}))})'
    s += islands_text(d.get('pour_islands'))
    if d.get('landed'):
        s += '; closes nothing: ' + '; '.join(x['text'] for x in d['landed'][:2])
    if check['open_problems_if_committed'] is not None:
        s += f"; open problems {check['open_problems_now']} -> {check['open_problems_if_committed']} if committed"
    if d['reused']:
        s += f" (DRC reused from {d['reused']})"
    return s


def _pane(ctx, routes, check):
    """Redraw the human's viewer pane around the checked copper, problems marked (§4.2)."""
    from pathlib import Path
    from ..render import render as draw, update_pane
    xs = [v for r in routes for t in r['tracks'] for v in (t['x1'], t['x2'])] + [v['x'] for r in routes for v in r['vias']]
    ys = [v for r in routes for t in r['tracks'] for v in (t['y1'], t['y2'])] + [v['y'] for r in routes for v in r['vias']]
    m = 3.0
    region = {'x1': min(xs) - m, 'y1': min(ys) - m, 'x2': max(xs) + m, 'y2': max(ys) + m}
    run = ctx.run
    run.renders += 1
    png = run.dir / f'render_{run.renders:04d}.png'
    title = (f"{Path(ctx.board).name}  {check['check_id']} {_label(routes)} "
             f"({'ok' if check['ok_copper'] else 'NOT ok'}; problems marked x)")
    draw(ctx.octi(), region, list(ctx.octi().copper), sorted({r['net'] for r in routes}), png, title=title,
         overlay=run.last_copper)
    return update_pane(ctx.run_root, png, title), str(png)


def check_copper(ctx):
    idx = ctx.index()
    routes = routes_from_params(ctx.params, idx.nets, idx.copper)
    c = run_check(ctx, routes, drc=ctx.params.get('drc', True))
    c['pane_updated'], c['png_path'] = _pane(ctx, routes, c)
    nt, nv = _counts(routes)
    summary = f'{_label(routes)}: {_plural(nt, "track")}, {_plural(nv, "via")}; {_verdict(c)}{_drc_text(c)}'
    if c['ok_copper']:
        summary += f"; commit_copper(check_id {c['check_id']}) commits it while the board is unchanged"
    if c['notes']:
        summary += '; ' + '; '.join(c['notes'])
    return Result(summary, c, nets=tuple(sorted({r['net'] for r in routes})))


# ---------------------------------------------------------------------------- refusals (§3.4)
def _blocker(item, p, idx):
    d = idx.by_uuid.get(item.get('uuid')) if item.get('uuid') else None
    kind = item['kind'] if item['kind'] in ('pad', 'track', 'arc', 'via', 'zone', 'graphic', 'keepout', 'hole',
                                            'board_edge', 'mask_aperture') else 'unknown'
    return {'kind': kind, 'ref': item['ref'], 'net': item['net'], 'layer': item['layer'], 'uuid': item.get('uuid'),
            'at': p['at'], 'distance': p['distance'], 'clearance': p['clearance'], 'rule': p['rule'],
            'planned': False, 'route': None, 'locked': bool(d and d.get('locked')), 'found': None}


def copper_refusal(check, routes, idx):
    errs = [p for p in check['problems'] if p['severity'] == 'error']
    dnew = [p for p in check['drc']['new'] if p['severity'] == 'error']
    reason = 'check_failed' if errs else 'drc'
    probs = errs or dnew
    blockers = []
    for p in probs:
        for it in p['items']:
            if not str(it.get('ref', '')).startswith('planned '):
                blockers.append(_blocker(it, p, idx))
    if any(b['kind'] == 'mask_aperture' for b in blockers) or any(p['kind'] in ('mask_aperture', 'solder_mask_bridge')
                                                                   for p in probs):
        cause = 'mask_aperture'
        text = ('the copper crosses a board-level mask aperture, which would expose it and bridge it to other nets '
                '(KiCad: solder_mask_bridge): keep the copper outside the aperture outline')
    elif reason == 'drc':
        cause = 'drc'
        hint = next((p['hint'] for p in dnew if p.get('hint')), None)
        text = (f'the refill DRC finds {", ".join(sorted({p["kind"] for p in dnew}))} with this copper: '
                + (hint or 'read check.drc.new and move the copper'))
    else:
        cause = 'space'
        first = probs[0]
        short = (f' by at least {round(first["clearance"] - first["distance"], 4)} mm'
                 if first['clearance'] is not None and first['distance'] is not None else '')
        text = f'{first["kind"]}: {first["message"]}; move the copper{short}'
    nets = sorted({r['net'] for r in routes})
    return {'reason': reason, 'cause': cause, 'cause_text': text, 'net': nets[0] if len(nets) == 1 else ', '.join(nets),
            'leg': None, 'illegal_target': None, 'closest': None, 'enclosed': None, 'blockers': blockers[:12],
            'vias_tried': [], 'vias_legal_nearby': None, 'allowed': None, 'timed_out': False, 'budget_s': None,
            'expanded': None, 'expansion_cap_hit': False, 'problems': probs[:20],
            'note': 'custom rules not modelled; the refill DRC judges' if check['notes'] and
            check['notes'][0].startswith('custom') else None}


# ---------------------------------------------------------------------------- commit_copper
def register_plan(run, fp, call, routes, source, found=None):
    """A check id for copper the engine planned but didn't commit (a CHOICE side, a dry-run plan), so
    commit_copper can take it by id alone. Its DRC is not reused: the batch DRC held other plans too.
    found: the plan's digest (what the batch's checks found), or None when unknown."""
    cid = run.next_id('c', run.checks)
    run.checks[cid] = {'fp': fp, 'key': copper_key(routes), 'drc': None, 'open_if': None, 'ok_copper': True,
                       'routes': routes, 'call': call, 'source': source, 'digest': found}
    return cid


def _routes_by_check_id(ctx, ids):
    """commit_copper with check_id and no copper: exactly the copper those checks passed, on the board they
    passed it on. Anything else is refused with the reason."""
    run, routes = ctx.run, []
    for cid in ids:
        c = run.checks.get(cid)
        if c is None:
            known = ', '.join(list(run.checks)[-5:]) or 'none yet'
            raise WaymarkError('BAD_INPUT', f'check_id {cid} is unknown to this server (latest: {known}); nothing written')
        if not c['ok_copper']:
            raise WaymarkError('BAD_INPUT', f"{cid} did not pass (ok_copper false): fix the copper and check it again; "
                             'nothing written', details={'check_id': cid})
        if c['fp'] != ctx.key:
            raise WaymarkError('BAD_INPUT', f"the board changed since {cid} (call {c['call']}): its copper was checked on "
                             'an earlier board. Check it again (check_copper), or give the copper with the check_id; '
                             'nothing written', details={'check_id': cid, 'checked_at_call': c['call']})
        routes += [dict(r) for r in c['routes']]
    names = set()
    for i, r in enumerate(routes):                        # several ids may reuse a route name
        if r['name'] in names:
            r['name'] = f"{r['name']} #{i + 1}"
        names.add(r['name'])
    return routes


def commit_copper(ctx):
    p, run = ctx.params, ctx.run
    idx = ctx.index()
    ids = [p['check_id']] if isinstance(p.get('check_id'), str) else list(p.get('check_id') or [])
    by_id = not any(k in p for k in ('net', 'tracks', 'vias', 'routes'))
    if by_id and not ids:
        raise WaymarkError('BAD_INPUT', 'give the copper (net with tracks and/or vias, or routes), or a check_id that '
                         'passed')
    if not by_id and len(ids) > 1:
        raise WaymarkError('BAD_INPUT', 'several check_ids only without copper (each id commits its own copper)')
    routes = _routes_by_check_id(ctx, ids) if by_id else routes_from_params(p, idx.nets, idx.copper)
    nets = sorted({r['net'] for r in routes})
    frozen = [n for n in nets if n in ctx.frozen]
    if frozen:
        raise WaymarkError('FROZEN', f'net(s) {", ".join(frozen)} are frozen (WAYMARK_FROZEN_NETS); nothing written',
                         details={'nets': frozen})
    message = p.get('message') or f'Waymark: copper {", ".join(nets)}'
    key, reuse, notes = copper_key(routes), None, []
    cid = ids[0] if len(ids) == 1 else None
    if cid:
        c = run.checks.get(cid)
        if c is None:
            notes.append(f'check_id {cid} is unknown; checked again')
        elif c['fp'] != ctx.key:
            notes.append(f'the board changed since {cid}; checked again')
        elif c['key'] != key:
            notes.append(f'the copper differs from {cid}; checked again')
        elif not c['drc']:
            notes.append(f'{cid} ran without the DRC; ran it now')
        else:
            reuse = (cid, c)
    check = run_check(ctx, routes, drc=True, reuse=reuse)
    if check['ok_copper']:
        now_text = ctx.live.get_string()                  # the human may have edited during the DRC
        if fingerprint(now_text) != ctx.fp:
            ctx.adopt(now_text)
            notes.append('the board changed during the check; checked again on the new board')
            check = run_check(ctx, routes, drc=True)
    nt, nv = _counts(routes)
    label = _label(routes)
    note = (' (' + '; '.join(notes) + ')') if notes else ''
    empty = {'tracks': [], 'vias': []}
    detail = p.get('detail', 'brief')
    seen = [run.checks[i].get('digest') for i in ids if i in run.checks]
    covered = by_id or (cid in run.checks and run.checks[cid]['key'] == key)    # the ids hold exactly this copper
    same = (check['ok_copper'] and detail != 'full' and covered and seen and None not in seen and
            [sorted(k for d in seen for k in d[j]) for j in range(3)] == run.checks[check['check_id']]['digest'])
    shown_check = {'check_id': check['check_id'], 'ok_copper': True, 'same_as': ids,
                   'drc_reused': check['drc']['reused']} if same else check
    if not check['ok_copper']:
        ref = copper_refusal(check, routes, ctx.index())
        summary = f'REFUSED {label}: {_plural(nt, "track")}, {_plural(nv, "via")}; {_verdict(check)}; nothing written{note}'
        return Result(summary, {'status': 'REFUSED', 'route_ids': [], 'created': empty, 'undo_message': None,
                                'pour_islands': [], 'check': check, 'refusal': ref, 'verified': None,
                                'open_problems': {'before': run.now, 'after': run.now}}, nets=tuple(nets))
    m0 = measure(ctx, record=False)
    before = m0.now
    tracks = [dict(t, net=r['net']) for r in routes for t in r['tracks']]
    vias = [dict(v, net=r['net']) for r in routes for v in r['vias']]
    try:
        made = ctx.live.create_copper(tracks, vias, message)
        run.fill_stale = True
    except WaymarkError as e:
        if e.code == 'EDITOR_BUSY':
            e.message += ' Nothing was written; the check result is in the reply.'
            e.fields = {'route_ids': [], 'created': empty, 'undo_message': None, 'check': check}
        raise
    after_text = ctx.live.get_string()
    ctx.adopt(after_text)
    idx2 = ctx.index()
    specs = [('track', t) for t in tracks] + [('via', v) for v in vias]
    mismatches = []
    for (kind, spec), m in zip(specs, made):
        d = idx2.by_uuid.get(m['uuid'])
        if not (matches(spec, kind, d, idx2.copper) and d['net'] == spec['net']):
            mismatches.append({'uuid': m['uuid'], 'kind': kind, 'asked': spec, 'on_board': d})
    if len(made) != len(specs):
        mismatches.append({'uuid': None, 'kind': None, 'asked': f'{len(specs)} items', 'on_board': f'{len(made)} created'})
    # one route id per route; `made` is in the order asked: every route's tracks, then every route's vias
    owner = [i for i, r in enumerate(routes) for _ in r['tracks']] + [i for i, r in enumerate(routes) for _ in r['vias']]
    route_ids = []
    for r in routes:
        rid = run.next_id('r', run.routes)
        route_ids.append(rid)
        run.routes[rid] = {'nets': [r['net']], 'name': r['name'], 'items': [], 'undo_message': message}
    for i, m in zip(owner, made):
        run.routes[route_ids[i]]['items'].append({'uuid': m['uuid'], 'kind': m['kind'], 'net': routes[i]['net'],
                                                  'sig': _sig(idx2.by_uuid.get(m['uuid']))})
    run.created |= {m['uuid'] for m in made}
    m1 = measure(ctx)
    after = m1.now
    created = {'tracks': [m['uuid'] for m in made if m['kind'] == 'track'],
               'vias': [m['uuid'] for m in made if m['kind'] == 'via']}
    closes, closed, verified = closes_of(m0.open, m1.open, nets, ctx.live_connected)
    if detail == 'brief':
        created = {'tracks': len(created['tracks']), 'vias': len(created['vias'])}
    summary = (f'committed {label}: {_plural(nt, "track")}, {_plural(nv, "via")} as {", ".join(route_ids)} '
               f'(1 undo step, "{message}")')
    summary += closes_text(closes, closed, verified)
    summary += islands_text(check['pour_islands'])
    summary += f'; open problems {before} -> {after}{note}'
    if mismatches:
        summary += f'; WARNING: {len(mismatches)} created item(s) differ from what was asked (see verified)'
    return Result(summary, {'status': 'COMMITTED', 'route_ids': route_ids, 'created': created, 'undo_message': message,
                            'closes': closes, 'closed': closed, 'closes_verified': verified,
                            'pour_islands': check['pour_islands'], 'check': shown_check, 'refusal': None,
                            'verified': {'ok': not mismatches, 'mismatches': mismatches[:20]},
                            'open_problems': {'before': before, 'after': after}}, nets=tuple(nets))


def _sig(d):
    """What a track or via looked like when committed (rip_up route_id skips items edited since)."""
    if d is None:
        return None
    if d['kind'] in ('track', 'arc'):
        return [d['layer'], d['x1'], d['y1'], d['x2'], d['y2'], d['width']]
    return [d['x'], d['y'], d['size'], d['drill']]


# ---------------------------------------------------------------------------- rip_up: selecting copper
def _geom(d):
    if d['kind'] in ('track', 'arc'):
        a, b = (d['x1'], d['y1']), (d['x2'], d['y2'])
        return (LineString([a, b]) if math.dist(a, b) > 0 else Point(a)).buffer(d['width'] / 2, 8)
    return Point(d['x'], d['y']).buffer(d['size'] / 2, 16)


def _layers(d):
    return {d['layer']} if d['kind'] in ('track', 'arc') else set(d['layers'])


class NetGraph:
    """The copper of one net as a graph: tracks, vias, pads and zones, joined where they touch on a shared layer."""

    def __init__(self, idx, octi, net):
        self.nodes = []
        for d in list(idx.tracks.values()) + list(idx.vias.values()):
            if d['net'] == net:
                self.nodes.append({'kind': d['kind'] if d['kind'] != 'arc' else 'track', 'uuid': d['uuid'],
                                   'layers': _layers(d), 'geom': _geom(d), 'd': d, 'name': idx.ref_of(d)})
        for it in octi.items:
            if it.kind == 'pad' and it.net == net:
                self.nodes.append({'kind': 'pad', 'uuid': None, 'layers': set(it.layers), 'geom': it.geom, 'd': None,
                                   'name': octi.pad_name(it), 'label': it.label, 'pos': it.pos})
        for z in octi.zones:
            if z['net'] == net:
                self.nodes.append({'kind': 'zone', 'uuid': None, 'layers': set(z['layers']), 'geom': z['outline'],
                                   'd': None, 'name': f'{net} zone' + (f' {z["name"]}' if z.get('name') else '')})
        n = len(self.nodes)
        self.adj = [set() for _ in range(n)]
        for i in range(n):
            a = self.nodes[i]
            for j in range(i + 1, n):
                b = self.nodes[j]
                if a['kind'] in ('pad', 'zone') and b['kind'] in ('pad', 'zone'):
                    continue
                if a['layers'] & b['layers'] and a['geom'].distance(b['geom']) <= 1e-6:
                    self.adj[i].add(j)
                    self.adj[j].add(i)

    def pads_named(self, spec, idx):
        want = [(p['ref'], p['x'], p['y']) for p in idx.find_pads(spec)]
        return {i for i, nd in enumerate(self.nodes) if nd['kind'] == 'pad' and any(
            nd['label'] == r and abs(nd['pos'][0] - x) < 1e-4 and abs(nd['pos'][1] - y) < 1e-4 for r, x, y in want)}

    def copper(self, i):
        return self.nodes[i]['kind'] in ('track', 'via')

    def path(self, A, B):
        """Shortest chain of tracks and vias from a pad of A to a pad of B (no other pad or zone inside it)."""
        start = {j for a in A for j in self.adj[a] if self.copper(j)}
        goal = {j for b in B for j in self.adj[b] if self.copper(j)}
        prev, q = {s: None for s in start}, deque(start)
        while q:
            i = q.popleft()
            if i in goal:
                out = []
                while i is not None:
                    out.append(i)
                    i = prev[i]
                return out[::-1]
            for j in self.adj[i]:
                if j not in prev and self.copper(j):
                    prev[j] = i
                    q.append(j)
        return None

    def component(self, start, blocked):
        seen, q = {start}, deque([start])
        while q:
            i = q.popleft()
            for j in self.adj[i]:
                if j not in seen and j not in blocked:
                    seen.add(j)
                    if self.nodes[j]['kind'] in ('track', 'via'):
                        q.append(j)
        return seen


def _between(ctx, net, a, b):
    """Copper on the path between pads a and b of `net` that serves no third pad (§2.7). Returns (uuids, notes)."""
    idx, octi = ctx.index(), ctx.octi()
    for spec in (a, b):
        pads = idx.find_pads(spec)
        if not pads:
            raise WaymarkError('BAD_INPUT', f'no pad {spec!r} (use REF.PAD or REF.PAD@x,y)')
        if any(p['net'] != net for p in pads):
            raise WaymarkError('BAD_INPUT', f'{spec} is on {pads[0]["net"]}, not {net}')
    g = NetGraph(idx, octi, net)
    A, B = g.pads_named(a, idx), g.pads_named(b, idx)
    path = g.path(A, B)
    if path is None:
        return [], [f'no track or via path joins {a} and {b} directly (they may be joined through another pad or a '
                    'zone, or not at all)']
    on = set(path)
    serving, stubs, parallel = [], set(), False
    for i in path:
        for j in g.adj[i]:
            if j in on or j in A or j in B:
                continue
            comp = g.component(j, on | A | B)
            hits_ab = any(k in g.adj[x] for x in comp for k in A | B)
            others = sorted({g.nodes[x]['name'] for x in comp if g.nodes[x]['kind'] in ('pad', 'zone')})
            if others:
                at = g.nodes[i]['d']
                where = f"({at['x2']:g}, {at['y2']:g})" if at['kind'] in ('track', 'arc') else f"({at['x']:g}, {at['y']:g})"
                serving.append({'junction': g.nodes[i]['name'], 'near': where, 'serves': others})
            elif hits_ab:
                parallel = True
            else:
                stubs |= {x for x in comp if g.copper(x)}
    if serving:
        third = sorted({s for x in serving for s in x['serves']})
        raise WaymarkError('BAD_INPUT', f'the copper between {a} and {b} also serves {", ".join(third)} (branch at '
                         f'{serving[0]["junction"]}); rip up between {a} or {b} and one of those, or give items',
                         details={'serving': serving})
    notes = []
    if parallel:
        notes.append(f'{a} and {b} stay joined by another path')
    if stubs:
        notes.append(f'{_plural(len(stubs), "dangling stub item")} on the path removed too')
    return [g.nodes[i]['uuid'] for i in path] + [g.nodes[i]['uuid'] for i in stubs], notes


def _region(ctx, r):
    idx = ctx.index()
    x1, x2 = sorted((r['x1'], r['x2']))
    y1, y2 = sorted((r['y1'], r['y2']))
    if x2 - x1 <= 0 or y2 - y1 <= 0:
        raise WaymarkError('BAD_INPUT', 'region is empty (zero width or height)')
    layers = set(r.get('layers') or idx.copper)
    bad = layers - set(idx.copper)
    if bad:
        raise WaymarkError('BAD_INPUT', f'not a copper layer of this board: {", ".join(sorted(bad))}')
    nets = set(r.get('nets') or [])
    if not nets and not r.get('all'):
        raise WaymarkError('BAD_INPUT', 'region: give nets (the nets to remove), or all: true to remove every '
                         'net\'s tracks and vias in it; dry_run first')
    if nets and r.get('all'):
        raise WaymarkError('BAD_INPUT', 'region: give nets or all: true, not both')
    unknown = nets - idx.nets
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(sorted(unknown))}')
    rect = box(x1, y1, x2, y2)
    out = []
    for d in idx.tracks.values():
        if (not nets or d['net'] in nets) and d['layer'] in layers and _geom(d).intersects(rect):
            out.append(d['uuid'])
    for d in idx.vias.values():
        if (not nets or d['net'] in nets) and set(d['layers']) & layers and rect.contains(Point(d['x'], d['y'])):
            out.append(d['uuid'])
    return out


def _orphan_vias(ctx, chosen):
    """Vias that this removal leaves with no track of their net, no pad and no zone of their net (§2.7)."""
    idx, octi = ctx.index(), ctx.octi()
    gone = [idx.by_uuid[u] for u in chosen if idx.by_uuid[u]['kind'] in ('track', 'arc')]
    out = []
    for v in idx.vias.values():
        if v['uuid'] in chosen:
            continue
        vg = _geom(v)
        if not any(t['net'] == v['net'] and t['layer'] in v['layers'] and _geom(t).intersects(vg) for t in gone):
            continue
        keep = any(t['uuid'] not in chosen and t['net'] == v['net'] and t['layer'] in v['layers'] and
                   _geom(t).intersects(vg) for t in idx.tracks.values())
        keep = keep or any(it.kind == 'pad' and it.net == v['net'] and set(it.layers) & set(v['layers']) and
                           it.geom.intersects(vg) for it in octi.items)
        keep = keep or any(z['net'] == v['net'] and set(z['layers']) & set(v['layers']) and
                           z['outline'].contains(Point(v['x'], v['y'])) for z in octi.zones)   # stitching via
        if not keep:
            out.append(v['uuid'])
    return out


# ---------------------------------------------------------------------------- rip_up
def rip_up(ctx):
    p, run = ctx.params, ctx.run
    idx = ctx.index()
    given = [k for k in ('route_id', 'items', 'region', 'net') if k in p]
    if 'between' in p and 'net' not in p:
        raise WaymarkError('BAD_INPUT', 'between needs net')
    if 'net' in p and 'between' not in p:
        raise WaymarkError('BAD_INPUT', 'net alone would remove every link of the net; give net with between [padA, padB]')
    if len(given) != 1:
        raise WaymarkError('BAD_INPUT', 'give exactly one selector: route_id, net + between, items or region')
    skipped, notes, chosen = [], [], []
    rids = []
    if 'route_id' in p:
        rids = [p['route_id']] if isinstance(p['route_id'], str) else list(p['route_id'])
        for rid in rids:
            if rid not in run.routes:
                raise WaymarkError('UNKNOWN_ROUTE', f'no route {rid} on this server'
                                 + (f' (routes: {", ".join(run.routes)})' if run.routes else ' (none committed yet)'))
            for it in run.routes[rid]['items']:
                d = idx.by_uuid.get(it['uuid'])
                if d is None:
                    skipped.append({'uuid': it['uuid'], 'kind': it['kind'], 'why': 'gone'})
                elif _sig(d) != it['sig']:
                    skipped.append({'uuid': it['uuid'], 'kind': it['kind'], 'why': 'edited since it was committed'})
                else:
                    chosen.append(it['uuid'])
        what = f'rip up {", ".join(rids)}'
    elif 'items' in p:
        for u in p['items']:
            d = idx.by_uuid.get(u)
            if d is None:
                if idx.find_pads(u):
                    raise WaymarkError('BAD_INPUT', f'{u} is a pad: pads are never removed (give track and via uuids)')
                skipped.append({'uuid': u, 'kind': None, 'why': 'gone'})
            elif d['kind'] not in ('track', 'arc', 'via'):
                raise WaymarkError('BAD_INPUT', f'{u} is a {d["kind"]}: only tracks and vias are removed')
            else:
                chosen.append(u)
        what = f'rip up {_plural(len(chosen), "item")}'
    elif 'region' in p:
        chosen = _region(ctx, p['region'])
        r = p['region']
        what = f'rip up region ({r["x1"]:g},{r["y1"]:g})-({r["x2"]:g},{r["y2"]:g})'
    else:
        net, (a, b) = p['net'], p['between']
        if net not in idx.nets:
            raise WaymarkError('BAD_INPUT', f'unknown net {net!r}')
        chosen, notes = _between(ctx, net, a, b)
        what = f'rip up {net} {a}-{b}'
    chosen = list(dict.fromkeys(chosen))
    orphans = _orphan_vias(ctx, set(chosen))
    if orphans:
        notes.append(f'{_plural(len(orphans), "via")} left with no track removed too')
    # One connection (route_id, net + between) is removed whole or not at all: a locked item in it
    # refuses the call. A net-wide, region or item list removes the unlocked items and keeps the locked ones.
    if 'route_id' in p or 'net' in p:
        locked = [idx.by_uuid[u] for u in chosen + orphans if idx.by_uuid[u]['locked']]
        if locked:
            items = [{'uuid': d['uuid'], 'kind': 'via' if d['kind'] == 'via' else 'track', 'net': d['net'],
                      'ref': idx.ref_of(d), 'layer': d.get('layer') or 'all'} for d in locked]
            names = ', '.join(f"{e['ref']} on {e['layer']}" for e in items[:4]) + (' …' if len(items) > 4 else '')
            raise WaymarkError('LOCKED', f'{what}: {_plural(len(items), "locked item")} in this connection ({names}); '
                             'nothing removed. A connection is removed whole or not at all: ask the human to unlock '
                             'it in KiCad, or give items or region to remove the unlocked part only',
                             details={'locked': items[:LIMITS['listed']], 'target': what})
    kept_locked, kept_frozen, go = [], [], []
    for u in chosen + orphans:
        d = idx.by_uuid[u]
        entry = {'uuid': u, 'kind': 'via' if d['kind'] == 'via' else 'track', 'net': d['net'], 'ref': idx.ref_of(d)}
        if d['locked']:
            kept_locked.append(dict(entry, why='locked'))
        elif d['net'] in ctx.frozen:
            kept_frozen.append(dict(entry, why='frozen net'))
        else:
            go.append(entry)
    # A via that a kept (locked) track still runs into stays too: removing it would leave that copper dangling.
    kept_tracks = [idx.by_uuid[e['uuid']] for e in kept_locked if e['kind'] == 'track']
    for e in [e for e in go if e['kind'] == 'via']:
        v = idx.by_uuid[e['uuid']]
        if any(t['net'] == v['net'] and t['layer'] in v['layers'] and _geom(t).intersects(_geom(v)) for t in kept_tracks):
            go.remove(e)
            kept_locked.append(dict(e, why='joins a locked track'))
    by_net = {}
    for e in go:
        n = by_net.setdefault(e['net'], {'tracks': 0, 'vias': 0})
        n['tracks' if e['kind'] == 'track' else 'vias'] += 1
    nt = sum(1 for e in go if e['kind'] == 'track')
    nv = len(go) - nt
    cap = ctx.cap
    removed = {'tracks': nt, 'vias': nv, 'by_net': by_net}
    if p.get('detail') == 'ids':
        removed['uuids'] = cap([e['uuid'] for e in go], LIMITS['listed'])
    octi, gone = ctx.octi(), {e['uuid'] for e in go}
    cuts = [c for c in (net_cut(octi, n, gone) for n in sorted(by_net)) if c]
    fields = {'removed': removed, 'disconnects': cuts,
              'kept_locked': cap(kept_locked, LIMITS['listed']), 'kept_frozen': cap(kept_frozen, LIMITS['listed']),
              'skipped': cap(skipped, LIMITS['listed']), 'undo_message': None, 'dry_run': bool(p.get('dry_run')),
              'notes': notes, 'open_problems': {'before': run.now, 'after': run.now}}
    kept = ''
    if kept_locked:
        joined = sum(1 for e in kept_locked if e['why'] != 'locked')
        kept += f'; kept {_plural(len(kept_locked) - joined, "locked item")}'
        kept += f' and {_plural(joined, "via")} joining it' if joined else ''
    if kept_frozen:
        kept += f'; kept {_plural(len(kept_frozen), "item")} of frozen nets'
    if skipped:
        kept += f'; skipped {len(skipped)} (gone or edited)'
    extra = ('; ' + '; '.join(notes)) if notes else ''
    if cuts:
        extra += '; disconnects ' + '; '.join(c['text'] for c in cuts[:4]) + (' …' if len(cuts) > 4 else '')
    nets = tuple(sorted(by_net))
    if p.get('dry_run'):
        if go:
            ctx.show([e['uuid'] for e in go])
        summary = (f'dry run, {what}: would remove {_plural(nt, "track")}, {_plural(nv, "via")} (highlighted until '
                   f'your next Waymark call){kept}{extra}; nothing removed')
        return Result(summary, fields, nets=nets)
    if not go:
        return Result(f'{what}: nothing to remove{kept}{extra}', fields, nets=nets)
    before = measure(ctx, record=False).now
    message = f'Waymark: {what}'
    try:
        ctx.live.remove([e['uuid'] for e in go], message)
    except WaymarkError as e:
        if e.code == 'EDITOR_BUSY':
            e.message += ' Nothing was removed.'
            e.fields = {k: v for k, v in fields.items() if k != 'open_problems'}
        raise
    ctx.adopt(ctx.live.get_string())
    left = [e['uuid'] for e in go if e['uuid'] in ctx.index().by_uuid]
    run.fill_stale = True
    after = measure(ctx).now
    run.created -= {e['uuid'] for e in go}
    fields.update(undo_message=message, open_problems={'before': before, 'after': after})
    summary = (f'{what}: removed {_plural(nt, "track")}, {_plural(nv, "via")}, 1 undo step ("{message}"); open problems '
               f'{before} -> {after}{kept}{extra}')
    if left:
        summary += f'; WARNING: {len(left)} item(s) still on the board'
        fields['still_there'] = left
    return Result(summary, fields, nets=nets)


# ---------------------------------------------------------------------------- refill_zones
REFILL_UNDO = 'Fill Zone(s)'           # KiCad names the undo step itself; the API (10.0) can't rename it


def refill(ctx):
    """Refill the live board's zones as one undo step (KiCad's Fill All Zones), so the pours the human sees match
    the copper. Raises EDITOR_BUSY after the bounded retry; writes nothing else. Returns the facts."""
    import time
    zones = len(ctx.index().zones)
    if not zones:
        return {'refilled': False, 'zones': 0, 'seconds': 0.0, 'undo_message': None, 'board_changed_by_fill': False}
    t0 = time.perf_counter()
    before = ctx.fp
    ctx.live.refill_zones()
    ctx.adopt(ctx.live.get_string())                   # the new fills are Waymark's change, not the human's
    ctx.run.fill_stale = False
    secs = round(time.perf_counter() - t0, 2)
    return {'refilled': True, 'zones': zones, 'seconds': secs, 'undo_message': REFILL_UNDO,
            'board_changed_by_fill': ctx.fp != before}


def refill_zones(ctx):
    try:
        f = refill(ctx)
    except WaymarkError as e:
        if e.code == 'EDITOR_BUSY':
            e.message += ' Nothing was refilled.'
        raise
    if not f['refilled']:
        return Result('no zones on this board: nothing to refill', f)
    summary = (f"refilled {_plural(f['zones'], 'zone')} in {f['seconds']} s: one undo step (KiCad names it "
               f"\"{REFILL_UNDO}\")" + ('' if f['board_changed_by_fill'] else '; the fills were already current'))
    return Result(summary, f)


TOOLS = [
    Tool('check_copper',
         'Checks copper you designed: exact checker (clearance, edge, keepouts, mask apertures, 45 degrees, vias; '
         'hygiene warnings) and a refill DRC on a temp copy. ok_copper is the verdict. Writes nothing.',
         schema({'board': BOARD, **COPPER,
                 'drc': {'type': 'boolean', 'description': 'Run the refill DRC (default true); false: exact checker only.'}}),
         check_copper),
    Tool('commit_copper',
         'Writes copper you designed as ONE undo step, only if it passes check_copper (DRC reused via '
         'check_id). Fails: REFUSED, nothing written.',
         schema({'board': BOARD, **COPPER,
                 'check_id': {'type': ['string', 'array'], 'items': {'type': 'string'},
                              'description': 'Alone: commits exactly that check\'s copper (refused if the board '
                                             'changed). With copper: reuses its DRC.'},
                 'message': {'type': 'string', 'description': 'Undo text (default "Waymark: copper <net>").'},
                 'detail': {'type': 'string', 'enum': ['brief', 'ids', 'full'],
                            'description': 'brief (default): route ids and counts; ids: + created uuids; full: + the '
                                           'whole check.'}}),
         commit_copper),
    Tool('refill_zones',
         "Refills the live board's zones as one undo step (KiCad's own). EDITOR_BUSY: nothing refilled.",
         schema({'board': BOARD}),
         refill_zones),
    Tool('rip_up',
         'Removes tracks and vias as ONE undo step. One selector: route_id, net + between, items or region. A '
         'connection with a locked item: LOCKED; items and region keep locked items. dry_run lists only.',
         schema({'board': BOARD,
                 'route_id': {'type': ['string', 'array'], 'items': {'type': 'string'}, 'description': 'r<n>, or a list.'},
                 'net': {'type': 'string', 'description': 'With between.'},
                 'between': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 2, 'maxItems': 2,
                             'description': '[REF.PAD, REF.PAD] of net.'},
                 'items': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                           'description': 'Track and via uuids.'},
                 'region': {'type': 'object', 'description': '{x1, y1, x2, y2, layers?, nets | all: true}: tracks '
                            'touching it, vias centred in it.',
                            'properties': {'x1': NUM, 'y1': NUM, 'x2': NUM, 'y2': NUM,
                                           'layers': {'type': 'array', 'items': {'type': 'string'}},
                                           'nets': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
                                           'all': {'type': 'boolean'}},
                            'required': ['x1', 'y1', 'x2', 'y2'], 'additionalProperties': False},
                 'dry_run': {'type': 'boolean', 'description': 'Highlight and count what would go; remove nothing.'},
                 'detail': {'type': 'string', 'enum': ['brief', 'ids'],
                            'description': 'ids: also removed.uuids. Default brief: counts by net.'}}),
         rip_up),
]
