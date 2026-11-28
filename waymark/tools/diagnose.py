"""diagnose: read-only checks before any search (docs/TOOLS.md §2.11); the checks are in ../diagnose.py."""
import time

from .. import diagnose as D
from ..envelope import WaymarkError
from . import BOARD, Result, Tool, schema
from .read import measure

CHECKS = ('bus_order', 'escape', 'netclass_fit', 'dead_copper', 'impact')
LIMIT = 30
NUM = {'type': 'number'}


def _plan(run, ids):
    routes = []
    for cid in ids:
        if cid == 'last':
            if not run.last_copper:
                raise WaymarkError('BAD_INPUT', 'plan "last": nothing checked or batched yet')
            routes += [dict(r, net=r.get('net'), name=r.get('name')) for r in run.last_copper['routes']]
        elif cid in run.checks:
            routes += run.checks[cid]['routes']
        else:
            raise WaymarkError('BAD_INPUT', f'plan: no check {cid!r} (latest: {", ".join(list(run.checks)[-5:]) or "none"})')
    if any(r.get('net') is None for r in routes):
        raise WaymarkError('BAD_INPUT', 'plan "last" is a batch: give its check ids (c<n>) instead')
    return routes


def diagnose(ctx):
    p = ctx.params
    t0 = time.perf_counter()
    idx, octi, run = ctx.index(), ctx.octi(), ctx.run
    scopes = [k for k in ('nets', 'parts', 'region') if k in p]
    if len(scopes) > 1:
        raise WaymarkError('BAD_INPUT', 'give at most one scope: nets, parts or region')
    plan_ids = [p['plan']] if isinstance(p.get('plan'), str) else list(p.get('plan') or [])
    checks = list(dict.fromkeys(p.get('checks') or [c for c in CHECKS if c != 'impact' or plan_ids]))
    if 'impact' in checks and not plan_ids:
        raise WaymarkError('BAD_INPUT', 'impact needs plan: the check ids of the copper to assess (or "last")')
    unknown = set(p.get('nets') or []) - idx.nets
    if unknown:
        raise WaymarkError('BAD_INPUT', f'unknown net(s): {", ".join(sorted(unknown))}')
    refs = {f['ref'] for f in idx.footprints.values()}
    if set(p.get('parts') or []) - refs:
        raise WaymarkError('BAD_INPUT', f'unknown part(s): {", ".join(sorted(set(p["parts"]) - refs))}')
    routes = _plan(run, plan_ids) if plan_ids else []
    m = measure(ctx, record=False)
    r = p.get('region')
    region = (min(r['x1'], r['x2']), min(r['y1'], r['y2']), max(r['x1'], r['x2']), max(r['y1'], r['y2'])) if r else None
    scope = D.Scope(octi, idx, m.open, nets=set(p['nets']) if 'nets' in p else None,
                    parts=p.get('parts'), region=region)
    layers = ctx.server.cached('signal_layers', ctx.key, lambda: D.signal_layers(octi))
    seconds = {}
    t = time.perf_counter()
    space = ctx.server.cached('diag_space', ctx.key, lambda: D.Space(octi, layers))
    seconds['setup'] = round(time.perf_counter() - t, 3)
    findings, esc = [], {}
    if 'bus_order' in checks:
        f, seconds['bus_order'] = D.bus_order(scope)
        findings += f
    if 'escape' in checks:
        f, seconds['escape'] = D.escape(scope, space, layers, cache=esc)
        findings += f
    if 'netclass_fit' in checks:
        f, seconds['netclass_fit'] = D.netclass_fit(scope, space, layers, escapes=esc)
        findings += f
    if 'dead_copper' in checks:
        f, seconds['dead_copper'] = D.dead_copper(ctx.refilled() or octi, nets=set(p['nets']) if 'nets' in p else None,
                                                  parts=p.get('parts'), region=region, skip=ctx.frozen)
        findings += f
    tried = 0
    if 'impact' in checks:
        t = time.perf_counter()
        coarse = ctx.server.cached('diag_coarse', ctx.key, lambda: D.Coarse(octi, layers))
        seconds['impact_grid'] = round(time.perf_counter() - t, 3)
        f, seconds['impact'], tried = D.impact(scope, coarse, routes, space, esc)
        findings += f
        f, seconds['pour_cut'] = D.pour_cut(ctx.refilled() or octi, routes)     # pads the plan fences off their pour
        findings += f
    findings.sort(key=lambda f: (D.SEVERITY[f['severity']], CHECKS.index(f['check'])))
    counts = {}
    for f in findings:
        k = f"{f['check']}/{f['kind']}"
        counts[k] = counts.get(k, 0) + 1
    seconds['total'] = round(time.perf_counter() - t0, 3)
    limit = p.get('limit', LIMIT)
    shown = ctx.cap(findings, limit)
    high = sum(1 for f in findings if f['severity'] == 'high')
    summary = (f"{len(findings)} finding{'s' if len(findings) != 1 else ''} ({high} high) on {len(scope.conns)} open "
               f"connections, {len(scope.ends)} pads: " + (', '.join(f'{v} {k}' for k, v in counts.items()) or 'nothing')
               + f"; {seconds['total']} s" + (f'; first {limit} listed' if len(findings) > limit else ''))
    fields = {'findings': shown, 'counts': counts, 'seconds': seconds, 'checks': checks,
              'scope': {'connections': len(scope.conns), 'pads': len(scope.ends),
                        'nets': len({c['net'] for c in scope.conns}), 'layers': layers,
                        'impact_connections_tried': tried if 'impact' in checks else None}}
    return Result(summary, fields)


TOOLS = [
    Tool('diagnose',
         'Read-only checks before routing, in seconds: bus_order (crossing buses, swappable pins), escape (pads '
         'with 0-1 ways out, neighbours sharing one), netclass_fit (class width vs the gaps it must pass), impact '
         '(open connections a plan cuts or lengthens, pads it fences off their pour), dead_copper (tracks and vias that '
         'lead to no pad or pour, e.g. after a footprint change). Findings with evidence and who should act.',
         schema({'board': BOARD,
                 'checks': {'type': 'array', 'items': {'type': 'string', 'enum': list(CHECKS)},
                            'description': 'Default: all but impact; impact with plan.'},
                 'plan': {'type': ['string', 'array'], 'items': {'type': 'string'},
                          'description': 'For impact: check ids (c<n>) of planned copper.'},
                 'nets': {'type': 'array', 'items': {'type': 'string'}},
                 'parts': {'type': 'array', 'items': {'type': 'string'}},
                 'region': {'type': 'object', 'properties': {'x1': NUM, 'y1': NUM, 'x2': NUM, 'y2': NUM},
                            'required': ['x1', 'y1', 'x2', 'y2'], 'additionalProperties': False},
                 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500, 'description': 'Default 30.'}}),
         diagnose),
]
