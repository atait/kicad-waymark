#!/usr/bin/env python3
"""octiroute: an octilinear (0/45/90 degree) walkaround router for KiCad boards, built for
LLM agents that draw tracks through Konnect (`route_trace` / `add_via`).

It reads a .kicad_pcb (plus the .kicad_pro next to it for the rules), finds a clearance-correct path
for one connection at a time with A* on an 8-direction grid, slides it into exact slots where the grid
is too coarse, straightens it into as few 45-degree-clean segments as possible, and re-checks every
segment against the exact copper geometry. It never writes the board: it prints a plan (JSON) that
lists the Konnect calls to make.

What it does NOT do: shove existing tracks, tune length, route differential pairs, model thermal
reliefs, know about pours that will be refilled (zone fills are ignored unless --respect-fills), or
apply custom .kicad_dru rules (the plan says model.custom_rules = "not modelled" when the project has
one). It is a planner; KiCad DRC after drawing is still the authority.

---------------------------------------------------------------------------------------
QUICK START (agent workflow)
  0. octiroute reads the board file you give it (in the pilot, tools/octi feeds it the live board).
  1. One connection:
       python3 octiroute.py route board.kicad_pcb --from U2.26 --to J8.5 --png /tmp/r.png
     Endpoints (board mm, y down, like KiCad):
       REF.PAD        a pad; if several pads share that name, any of them (the plan's from_pad/to_pad
                      says which, as REF.PAD@x,y)
       REF.PAD@x,y    one copy of a shared pad name: the one at (x, y)
       x,y[,LAYER]    a point; it takes the layers of the net's copper under it (pad, track, via, fill),
                      or LAYER if given. A point with no copper and no LAYER is an error.
     Options worth knowing:
       --layers F.Cu,B.Cu        layers it may use (default: all copper layers)
       --via 0.6/0.3             via diameter/drill (default: netclass)  --no-vias
       --waypoint 146.2,110      a point the route passes exactly through, in order ("x,y[,LAYER]").
                                 With LAYER the route leaves the waypoint on LAYER; if it arrives on
                                 another layer the via is at the waypoint. A waypoint inside another
                                 item's clearance is refused at once (refusal.reason target_illegal).
       --width 0.25              track width (default: the net's netclass)
       --extra-clearance 0.05    keep a little air beyond the rule
       --out plan.json           write the plan; --png draws it over the obstacles
  2. Many connections, each later route avoiding the earlier ones:
       python3 octiroute.py batch spec.json --out plan.json --png plan.png
     spec.json:
       {"board": "board.kicad_pcb",
        "defaults": {"layers": ["F.Cu", "B.Cu"], "via": [0.6, 0.3]},
        "routes": [{"from": "R7.2", "to": "J5.1", "name": "R7 to J5"},
                   {"from": "U2.6", "to": "R6.1", "waypoints": [[147.6, 125.0]], "width": 0.3}]}
     A waypoint is [x, y], [x, y, LAYER] or {"x", "y", "layer"?, "layers_after"?}. layers_after limits the
     leg from that waypoint to the next one (or the end) to those layers: "B.Cu only after this waypoint".
     If the route arrives on a layer it may not leave on, the via is exactly at the waypoint.
     "lanes": [{"path": [[x, y], ...], "layer"?, "half_width"?, "strength"?}] (per route or in defaults):
     soft corridors. Inside one (path +- half_width, default track width + clearance; on its layer, or any
     layer), a mm of track costs (1 - strength) x normal (strength 0..1, default 0.5; 1 counts as 0.95).
     Leaving a lane is never a refusal. The route's "lanes" says, per lane, inside_mm (track inside the
     corridor), lane_mm (its centreline), followed_mm (centreline the route runs along) and left (a gap
     inside the lane longer than a corner cut, an end it falls well short of, or a lane it never entered).
  3. Read the result (OUTPUT below): "status" is ok, ok_with_problems, unreachable or error. Look at the
     PNG. Then draw it: every route has "konnect_calls" - one route_trace per segment and one add_via
     per via, with exact arguments. Then save and run DRC.
  4. Verify a hand-written or partly drawn plan without routing:
       python3 octiroute.py check board.kicad_pcb plan.json [--text] [--compact]
     Prints JSON: {schema_version, board, model, ok, error, counts {errors, warnings, notes},
     routes [{name, net, tracks, vias, ok, problems [], warnings [], notes []}]}. Each problem is an
     object {kind, severity, source, new, message, layer, at, items, rule, distance, clearance, route};
     kinds: clearance, edge, keepout, mask_aperture, not_45, acute_corner, via (errors);
     same_net_overlap, hygiene_collinear, hygiene_short, hygiene_pad_entry (warnings); via_in_pad (note).
     Exit 0 whenever the check ran, problems or not ("ok" says which); --text adds one line per problem
     on stderr.
  5. Just the 45-degree elbow between two points (KiCad's "diagonal then straight"):
       python3 octiroute.py elbow 150.45 131.31 124 110.1

OUTPUT (schema_version 2)
  route: plan.json is the route object. batch: {"schema_version", "board", "model", "routes": [...]}.
  Every route object has the same keys, whatever its status:
    schema_version, name, net, from, to, from_pad, to_pad, status, error (null unless status=error),
    width, via, layers, tracks [], vias [], segments 0, via_count 0, length_mm 0, cost 0 (the router's
    cost: length x layer cost + turns + via_cost per via), problems [],
    refusal (null, or an object when unreachable), via_free (null, or an object when the route has
    vias), search [per leg: strict / relaxed outcome], seconds, model, konnect_calls [],
    lanes [per lane given: path, layer, half_width, strength, inside_mm, lane_mm, followed_mm, left].
  refusal: every key always present, whatever the reason (null / [] / false when it doesn't apply):
           {reason: start_illegal | target_illegal | walled_off | search_exhausted,
            leg {index, from, to}, illegal_target {what: to | from | landmark, index, x, y, layer},
            closest {x, y, layer}, enclosed (start | target),
            blockers: [{kind, ref (REF.PAD@x,y or a label), net, layer, uuid, distance (gap in mm),
                        clearance (required), rule (which netclass pair, local override, board minimum,
                        edge, hole or mask aperture rule set it), planned, route (copper planned earlier
                        in this batch: the order case; listed first), found}],   never empty
            vias_tried [{x, y, hit}], vias_legal_nearby, allowed {layers, vias, via, via_in_pad, width,
            clearance}, timed_out, budget_s, expanded, expansion_cap_hit, note}
    walled_off comes from a fast connected-free-space check (no search) and says which side is
    enclosed; note says when a corridor exists with slightly smaller clearances but can't be made legal.
  via_free: {layer, found, used, seconds, budget_s, result, cost, length_mm, allowance, pours_cut,
    with_vias {cost, length_mm, via_count, pours_cut}, status, route}: a route with vias gets a bounded
    via-free attempt on its start layer (default 2 s in all, --via-free-budget). "no via-free path found
    on F.Cu (...)" means only that this search found none, not that none exists. octiroute never makes
    that trade-off silently: a via-free route is used only if its cost is within the via route's cost
    plus the allowance (default two vias, --via-free-allowance). Otherwise the via route is returned and
    the via-free one is under via_free.route, status "found, not used": you choose. pours_cut lists
    other-net copper zones a route would split (estimated from the zone outline, not a refill), with
    how many islands would have no copper of the zone's net.
  Time: every call has a wall-time budget (default 10 s, --time-budget, spec "time_budget"; 0 = none)
    covering grid builds and search. Past it the route is refused: reason search_exhausted, timed_out
    true, the closest point reached (if the search had started) and the blockers there.
    Or a node budget (--node-budget, spec "node_budget"): grid nodes explored by every search of the call
    (strict and relaxed, every leg), and then no wall-time limit; the via-free attempt gets its own
    (--via-free-nodes, default 400 000). Past it: search_exhausted, expansion_cap_hit true, note "stopped
    at the node budget". Plans under a node budget don't depend on machine speed or load, so they repeat
    exactly; the bench and regression scripts use it. search[] gives the call's nodes so far per leg.

NOTES / LIMITS
  * Clearance is pairwise, as KiCad: the larger of the two items' clearances (netclass, or a local
    override on the pad, footprint or zone; net-less copper such as logos uses Default), never below
    the board minimum. --clearance forces one value for every pair. A gap may be 100 nm short of its
    rule (KiCad's DRC allows 500 nm: ADVANCED_CFG DRCEpsilon). Copper-to-edge, hole clearance and
    hole-to-hole come from the .kicad_pro board rules.
  * Shapes are exact where KiCad's are round: tracks, arcs, vias, circle, oval and roundrect pads.
    Rect pads are exact polygons; trapezoid and chamfered pads are their bounding (round)rect; custom
    pads and copper art are polygons that contain the true curves. Plan coordinates are 1 nm.
  * Other-net copper = pads, tracks, arcs, vias, copper graphics (logos count, net or not),
    and zone fills only with --respect-fills. Same-net copper is free to cross.
  * Mask apertures: board-level shapes on F.Mask / B.Mask (not footprint pad openings) are obstacles
    for copper on F.Cu / B.Cu, whatever its net (kind mask_aperture, rule "mask aperture"; the gap is
    the project's solder_mask_to_copper_clearance, default 0). A track crossing one would be exposed
    and KiCad would report solder_mask_bridge. Text on a mask layer is not modelled (a warning).
  * Rule areas (keepouts) that forbid tracks/vias are honoured, including footprint ones.
  * Vias are through vias (all copper layers). SMD pads of any net block vias unless
    --allow-via-in-pad.
  * Search: --step (default 0.1 mm) grid aligned to the route start; pads are entered and left with
    exact (off-grid) hops within --seed-radius. A grid can't hit a slot exactly one track wide (what
    KiCad's router leaves in a packed bus), so when the strict search fails or needs a via, a relaxed
    search (clearances about half a step smaller) finds the corridor and each segment is slid into its
    exact slot; the cheaper strictly checked route wins. search[] says which one was used.
  * Vias already on the board with "remove unused layers" are modelled as a ring only on
    layers where something of their net connects, and a bare hole (hole clearance) elsewhere.
    Vias in a plan are plain through vias (ring on every layer), as Konnect's add_via makes.
  * `check` treats every route in the plan as an obstacle to the others. Via-in-pad is
    reported as a "note:", same-net overlap as a "warning:"; neither counts as a problem.
  * Exit codes: route/batch: 0 all ok; 2 some route unreachable, in error or with problems.
    check: 0 whenever the check ran (problems are in the JSON); 2 when it couldn't read its input.
  * Python 3.10+, shapely >= 2.0, numpy; matplotlib only for --png.

VALIDATION
  * 2026-10-10 (CoinPhysicsBall rev B + CoinProgrammer): the copper model contains KiCad's plotted
    copper; `check` agrees with KiCad DRC on both boards' routing; negative tests (a track into another
    net's pad, an off-angle segment, two crossing routes) are reported.
  * 2026-10-12 (tools/test_octiroute.py): exact round shapes and the 100 nm tolerance against a 150 nm
    violation the old polygons passed; pairwise clearance (MAXEVAL's coil nets); duplicate pad names;
    pinned waypoints; refusals; via-free attempts; on the corpus, the 8 legs octiroute used to miss
    route on the original's layers with its via count, KiCad DRC clean.
"""
__version__ = '2.1'                    # plan schema 2; 2.1: board-wide shared grids

import argparse
import heapq
import json
import math
import os
import re
import sys
import time

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import polygonize, unary_union
from shapely.prepared import prep
from shapely.strtree import STRtree

SQ2 = math.sqrt(2.0)
DIRS = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
EPS = 1e-6
# Clearance tolerance: a gap may be this much short of its rule and still pass. KiCad's DRC does the same
# with ADVANCED_CFG::m_DRCEpsilon (kicad_advanced key DRCEpsilon, default 0.0005 mm, common/advanced_config.cpp
# on the 10.0 branch). Measured on kicad-cli 10.0.7: 498 nm short passes, 502 nm is flagged, and the limit
# moves with DRCEpsilon (eval/diagnosis/drc_epsilon.py). KiCad's router packs buses at the rule to within a
# few nm, so a checker with no tolerance rejects the slots it leaves (eval/diagnosis/missed_paths.md).
# 100 nm is a fifth of KiCad's, so a plan that passes here passes DRC even after 1 nm coordinate rounding.
CLEARANCE_TOL = 1e-4
MASK_LAYERS = ('F.Mask', 'B.Mask')
MASK_RULE = 'mask aperture'


# ----------------------------------------------------------------------------- s-expressions
_TOK = re.compile(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+')


def parse_sexpr(text):
    stack = [[]]
    for m in _TOK.finditer(text):
        t = m.group(0)
        if t == '(':
            stack.append([])
        elif t == ')':
            node = stack.pop()
            stack[-1].append(node)
        elif t[0] == '"':
            stack[-1].append(t[1:-1].replace('\\"', '"').replace('\\\\', '\\'))
        else:
            stack[-1].append(t)
    return stack[0][0]


def kids(node, key):
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == key]


def kid(node, key):
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == key:
            return c
    return None


def nums(node, n=None):
    out = []
    for c in node[1:]:
        if isinstance(c, str):
            try:
                out.append(float(c))
            except ValueError:
                pass
    return out if n is None else out[:n]


def xy(node):
    v = nums(node)
    return v[0], v[1]


# ----------------------------------------------------------------------------- geometry utils
def kicad_rot(x, y, deg):
    """KiCad rotation (y down, angle CCW on screen) of a local offset."""
    a = math.radians(deg)
    return x * math.cos(a) + y * math.sin(a), -x * math.sin(a) + y * math.cos(a)


def cbuffer(g, r, quad_segs=16, **kw):
    """g.buffer(r) whose polygon circumscribes the true round shape (vertices at r / cos(half a step)), so
    a distance to it is never larger than to the true shape. Shapely's own buffer is inscribed: up to
    r * (1 - cos(pi / (4 * quad_segs))) too small (120 nm on a 0.2 mm track's cap)."""
    if r <= 0:
        return g.buffer(r, quad_segs, **kw)
    return g.buffer(r / math.cos(math.pi / (4 * quad_segs)), quad_segs, **kw)


def arc_sagitta(s, m, e, max_seg=0.1):
    """Largest gap between the arc and arc_points' chords (add it to a radius to stay conservative)."""
    pts = arc_points(s, m, e, max_seg)
    if len(pts) < 3:
        return 0.0
    c = max(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
    (x1, y1), (x2, y2), (x3, y3) = s, m, e
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    return r - math.sqrt(max(r * r - c * c / 4, 0.0))


def arc_points(s, m, e, max_seg=0.1):
    (x1, y1), (x2, y2), (x3, y3) = s, m, e
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return [s, e]
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1, a2, a3 = (math.atan2(p[1] - uy, p[0] - ux) for p in (s, m, e))

    def ccw_span(a, b):
        return (b - a) % (2 * math.pi)
    if ccw_span(a1, a2) <= ccw_span(a1, a3):
        span = ccw_span(a1, a3)
    else:
        span = -ccw_span(a3, a1)
    n = max(4, int(math.ceil(abs(span) * r / max_seg)))
    pts = [(ux + r * math.cos(a1 + span * i / n), uy + r * math.sin(a1 + span * i / n)) for i in range(1, n)]
    return [tuple(s)] + pts + [tuple(e)]          # exact ends, so outlines close


def pts_list(pts_node, T=lambda x, y: (x, y)):
    out = []
    for c in pts_node[1:]:
        if not isinstance(c, list):
            continue
        if c[0] == 'xy':
            out.append(T(*xy(c)))
        elif c[0] == 'arc':
            s, m, e = xy(kid(c, 'start')), xy(kid(c, 'mid')), xy(kid(c, 'end'))
            out.extend(T(*p) for p in arc_points(s, m, e)[:-1])
            out.append(T(*e))
    return out


def stroke_width(node):
    st = kid(node, 'stroke')
    w = kid(st, 'width') if st else kid(node, 'width')
    return nums(w)[0] if w else 0.0


def is_filled(node, default):
    f = kid(node, 'fill')
    if not f or len(f) < 2:
        return default
    v = f[1] if isinstance(f[1], str) else (f[1][1] if isinstance(f[1], list) and len(f[1]) > 1 else 'none')
    return v not in ('none', 'no', 'false')


def shape_geoms(node, T):
    """(copper area, edge linework) of a gr_*/fp_* graphic, via the transform T. Curves in the copper
    area are circumscribed (cbuffer, plus the chord sagitta of arcs), so the area is never too small.
    The linework is the plain outline (Edge.Cuts; see Board.edge_sag)."""
    kind = node[0].split('_', 1)[1]
    w = stroke_width(node)
    area, line = None, None
    if kind == 'line':
        line = LineString([T(*xy(kid(node, 'start'))), T(*xy(kid(node, 'end')))])
        area = cbuffer(line, max(w, 1e-4) / 2)
    elif kind == 'arc':
        s3 = xy(kid(node, 'start')), xy(kid(node, 'mid')), xy(kid(node, 'end'))
        line = LineString([T(*p) for p in arc_points(*s3)])
        area = cbuffer(line, max(w, 1e-4) / 2 + arc_sagitta(*s3))
    elif kind == 'rect':
        (x1, y1), (x2, y2) = xy(kid(node, 'start')), xy(kid(node, 'end'))
        poly = Polygon([T(x1, y1), T(x2, y1), T(x2, y2), T(x1, y2)])
        line = poly.exterior
        area = cbuffer(poly, w / 2) if is_filled(node, False) else cbuffer(line, max(w, 1e-4) / 2)
    elif kind == 'circle':
        c, e = xy(kid(node, 'center')), xy(kid(node, 'end'))
        r = math.hypot(e[0] - c[0], e[1] - c[1])
        line = Point(T(*c)).buffer(r, 64).exterior
        if is_filled(node, False):
            area = cbuffer(Point(T(*c)), r + w / 2, 64)
        else:                                      # a ring: circumscribe outside, inscribe the hole
            outer = cbuffer(Point(T(*c)), r + max(w, 1e-4) / 2, 64)
            inner = Point(T(*c)).buffer(max(r - max(w, 1e-4) / 2, 0.0), 64)
            area = outer.difference(inner) if r > max(w, 1e-4) / 2 else outer
    elif kind == 'poly':
        p = pts_list(kid(node, 'pts'), T)
        if len(p) >= 3:
            sag = 0.0
            for c in kid(node, 'pts')[1:]:
                if isinstance(c, list) and c and c[0] == 'arc':
                    sag = max(sag, arc_sagitta(xy(kid(c, 'start')), xy(kid(c, 'mid')), xy(kid(c, 'end'))))
            poly = shapely.make_valid(Polygon(p))
            line = Polygon(p).exterior
            if is_filled(node, True):
                area = cbuffer(poly, w / 2 + sag) if (w > 0 or sag > 0) else poly
            else:
                area = cbuffer(line, max(w, 1e-4) / 2 + sag)
    return area, line


def expand_layers(names, copper):
    out = []
    for n in names:
        if n == '*.Cu':
            out.extend(copper)
        elif n == 'F&B.Cu':
            out.extend([copper[0], copper[-1]])
        elif n in copper:
            out.append(n)
    return list(dict.fromkeys(out))


# ----------------------------------------------------------------------------- board model
class Item:
    """One piece of copper (or a bare plated hole) on some layers. geom is its area as a polygon whose
    curves are circumscribed (never too small). Where the shape is a capsule or a rounded rectangle, core and
    rad describe it exactly: the copper is every point within rad of core (a Point, LineString or Polygon),
    and dist() uses that instead of the polygon."""
    __slots__ = ('kind', 'net', 'layers', 'geom', 'label', 'smd', 'clr', 'core', 'rad', 'local', 'own', 'route', 'pos', 'uuid')

    def __init__(self, kind, net, layers, geom, label, smd=False, clr=None, core=None, rad=0.0, local=None):
        self.kind, self.net, self.layers, self.geom, self.label, self.smd = kind, net, set(layers), geom, label, smd
        self.clr = clr          # 'hole': a bare plated hole, held off by the hole clearance
        self.core, self.rad = core, rad
        self.local = local      # (value, where) of a local clearance override (pad, footprint, zone)
        self.own = None         # (clearance, source): this item's side of the pairwise rule (Board.own_clearance)
        self.route = None       # name of the planned route it belongs to (Board.add_route)
        self.pos = None         # a pad's anchor point (its position in the footprint)
        self.uuid = None        # tracks and vias from the file

    def dist(self, g):
        """Edge-to-geometry distance (0 or negative if they overlap)."""
        if self.core is not None:
            return self.core.distance(g) - self.rad
        return self.geom.distance(g)


def local_clearance(node, where):
    """(value, 'local override on <where>') for a node's own (clearance x) child, or None."""
    c = kid(node, 'clearance') if node else None
    if c and len(c) > 1:
        try:
            return float(c[1]), f'local override on {where}'
        except ValueError:
            return None
    return None


def capsule(core, rad, quad_segs=16):
    """Item(geom=..., core=..., rad=...) arguments for the copper within rad of core."""
    return {'geom': cbuffer(core, rad, quad_segs), 'core': core, 'rad': rad}


class Board:
    def __init__(self, path, respect_fills=False):
        self.path = path
        root = parse_sexpr(open(path).read())
        self.copper = [c[1] for c in kid(root, 'layers')[1:] if isinstance(c, list) and len(c) > 1 and str(c[1]).endswith('.Cu')]
        self.items, self.keepouts, self.holes, self.pads, self.warnings = [], [], [], {}, []
        self.hole_local = {}     # (x, y) of an NPTH -> its local clearance (pad or footprint override)
        self.pads_all = {}       # REF.PAD -> every pad with that name (pad numbers can repeat)
        self._fill_nodes, self._fills = [], None     # zone fills, built on demand for copper_under()
        self.zones = []          # copper zones (not rule areas): {net, layers, outline, clearance, name}
        edge_lines = []
        edge_sag = 0.0           # the outline's arcs are chords: up to this far inside or outside the true edge
        cu = self.copper

        def net_of(node):
            nn = kid(node, 'net_name')
            if nn and len(nn) > 1:
                return nn[1] or None
            n = kid(node, 'net')
            if not n or len(n) < 2:
                return None
            v = n[-1]
            return None if (v == '' or re.fullmatch(r'\d+', v) and len(n) == 2) else v

        def add_zone(z, label):
            names = kid(z, 'layers') or kid(z, 'layer')
            layers = expand_layers(names[1:] if names else [], cu)
            ko = kid(z, 'keepout')
            if ko:
                rules = {c[0]: c[1] for c in ko[1:] if isinstance(c, list) and len(c) > 1}
                pg = kid(z, 'polygon')
                if pg:
                    poly = shapely.make_valid(Polygon(pts_list(kid(pg, 'pts'))))
                    self.keepouts.append({'layers': set(layers), 'geom': poly, 'label': label,
                                          'tracks': rules.get('tracks') == 'not_allowed',
                                          'vias': rules.get('vias') == 'not_allowed'})
            else:
                for fp in kids(z, 'filled_polygon'):
                    lay = kid(fp, 'layer')[1]
                    if lay in cu:
                        self._fill_nodes.append((net_of(z), lay, fp))
                pg = kid(z, 'polygon')
                if pg and layers:
                    cp = kid(z, 'connect_pads')
                    zc = local_clearance(cp, label) if cp else None
                    nm = kid(z, 'name')
                    self.zones.append({'net': net_of(z), 'layers': layers, 'name': nm[1] if nm and len(nm) > 1 else None,
                                       'outline': shapely.make_valid(Polygon(pts_list(kid(pg, 'pts')))),
                                       'clearance': zc[0] if zc else None})
            if not ko and respect_fills:
                net = net_of(z)
                cp = kid(z, 'connect_pads')
                zl = local_clearance(cp, f'{label} clearance') if cp else None
                for fp in kids(z, 'filled_polygon'):
                    lay = kid(fp, 'layer')[1]
                    if lay in cu:
                        self.items.append(Item('zone', net, [lay], shapely.make_valid(Polygon(pts_list(kid(fp, 'pts')))), f'{label} fill',
                                               local=zl))

        # footprints
        for fp in kids(root, 'footprint'):
            fx, fy, *fr = nums(kid(fp, 'at'))
            frot = fr[0] if fr else 0.0
            ref = next((p[2] for p in kids(fp, 'property') if len(p) > 2 and p[1] == 'Reference'), None)
            if ref is None:
                t = next((t for t in kids(fp, 'fp_text') if len(t) > 2 and t[1] == 'reference'), None)
                ref = t[2] if t else '?'

            def T(x, y, fx=fx, fy=fy, frot=frot):
                dx, dy = kicad_rot(x, y, frot)
                return fx + dx, fy + dy
            fp_local = local_clearance(fp, f'footprint {ref}')
            for pad in kids(fp, 'pad'):
                num, ptype, shape = pad[1], pad[2], pad[3]
                at = nums(kid(pad, 'at'))
                px, py, pa = at[0], at[1], (at[2] if len(at) > 2 else 0.0)
                sx, sy = nums(kid(pad, 'size'), 2)
                bx, by = T(px, py)
                lay_node = kid(pad, 'layers')
                layers = expand_layers(lay_node[1:] if lay_node else [], cu)
                dr = kid(pad, 'drill')
                drill = 0.0
                if dr:
                    dv = nums(dr)
                    drill = max(dv[:2]) if dv else 0.0
                if ptype == 'np_thru_hole':
                    if drill:
                        self.holes.append((bx, by, drill, f'{ref} NPTH', True))
                        lc = local_clearance(pad, f'pad {ref} NPTH') or fp_local
                        if lc:                     # KiCad holds copper off an NPTH by its local clearance too
                            self.hole_local[(round(bx, 4), round(by, 4))] = lc[0]
                    continue
                if drill:
                    self.holes.append((bx, by, drill, f'{ref}.{num}', False))
                if not layers:
                    continue
                g, core, rad = self._pad_shape(pad, shape, sx, sy)
                g = affinity.translate(affinity.rotate(g, -pa, origin=(0, 0)), bx, by)
                if core is not None:
                    core = affinity.translate(affinity.rotate(core, -pa, origin=(0, 0)), bx, by)
                net = net_of(pad) or f'<nc {ref}.{num}>'
                it = Item('pad', net, layers, g, f'{ref}.{num}', smd=(ptype == 'smd'), core=core, rad=rad,
                          local=local_clearance(pad, f'pad {ref}.{num}') or fp_local)
                it.pos = (round(bx, 6), round(by, 6))
                self.items.append(it)
                self.pads.setdefault(f'{ref}.{num}', it)
                self.pads_all.setdefault(f'{ref}.{num}', []).append(it)
            for g in fp[1:]:
                if isinstance(g, list) and g and g[0] in ('fp_line', 'fp_arc', 'fp_rect', 'fp_circle', 'fp_poly'):
                    lay = kid(g, 'layer')[1]
                    if lay in cu or lay == 'Edge.Cuts':
                        area, line = shape_geoms(g, T)
                        if lay == 'Edge.Cuts' and line is not None:
                            edge_lines.append(line)
                            edge_sag = max(edge_sag, self._edge_sag(g))
                        elif area is not None:
                            self.items.append(Item('graphic', net_of(g) or f'<art {ref}>', [lay], area, f'{ref} {g[0]} on {lay}'))
                elif isinstance(g, list) and g and g[0] == 'fp_text':
                    lay = kid(g, 'layer')
                    if lay and lay[1] in cu:
                        self.warnings.append(f'text on copper in {ref} ignored')
                elif isinstance(g, list) and g and g[0] == 'zone':
                    add_zone(g, f'{ref} rule area')       # footprint zones are stored absolute
        # board graphics
        self.mask_apertures = []                     # board-level F.Mask / B.Mask shapes (contract 4.12)
        for g in root[1:]:
            if isinstance(g, list) and g and g[0] == 'gr_text':
                lay = kid(g, 'layer')
                if lay and lay[1] in MASK_LAYERS:
                    self.warnings.append(f'text on {lay[1]} ignored (not modelled as a mask aperture)')
            if isinstance(g, list) and g and g[0] in ('gr_line', 'gr_arc', 'gr_rect', 'gr_circle', 'gr_poly'):
                lay = kid(g, 'layer')
                lay = lay[1] if lay else None
                if lay in MASK_LAYERS:
                    # An opening in the solder mask exposes the copper under it; a track of another net
                    # crossing it is a solder_mask_bridge (a logo's frame did this once). An obstacle
                    # for copper on the matching outer layer, whatever the net.
                    area, _ = shape_geoms(g, lambda x, y: (x, y))
                    if area is not None and not area.is_empty:
                        layer = cu[0] if lay == 'F.Mask' else cu[-1]
                        it = Item('mask_aperture', f'<mask {lay}>', [layer], area, f'{g[0]} on {lay}')
                        it.uuid = kid(g, 'uuid')[1] if kid(g, 'uuid') else None
                        self.items.append(it)
                        self.mask_apertures.append(it)
                    continue
                if lay == 'Edge.Cuts' or lay in cu:
                    area, line = shape_geoms(g, lambda x, y: (x, y))
                    if lay == 'Edge.Cuts' and line is not None:
                        edge_lines.append(line)
                        edge_sag = max(edge_sag, self._edge_sag(g))
                    elif area is not None:
                        self.items.append(Item('graphic', net_of(g) or '<art board>', [lay], area, f'{g[0]} on {lay}'))
        # tracks, arcs, vias, zones
        via_raw = []
        for s in kids(root, 'segment'):
            w = nums(kid(s, 'width'))[0]
            a, b = xy(kid(s, 'start')), xy(kid(s, 'end'))
            line = LineString([a, b]) if math.dist(a, b) > 0 else Point(a)
            self.items.append(Item('track', net_of(s), [kid(s, 'layer')[1]], label=f'track {kid(s, "uuid")[1][:8] if kid(s, "uuid") else ""}',
                                   **capsule(line, w / 2)))
            self.items[-1].uuid = kid(s, 'uuid')[1] if kid(s, 'uuid') else None
        for s in kids(root, 'arc'):
            w = nums(kid(s, 'width'))[0]
            s3 = xy(kid(s, 'start')), xy(kid(s, 'mid')), xy(kid(s, 'end'))
            line = LineString(arc_points(*s3))
            self.items.append(Item('track', net_of(s), [kid(s, 'layer')[1]], label=f'arc track {kid(s, "uuid")[1][:8] if kid(s, "uuid") else ""}',
                                   **capsule(line, w / 2 + arc_sagitta(*s3))))
            self.items[-1].uuid = kid(s, 'uuid')[1] if kid(s, 'uuid') else None
        for v in kids(root, 'via'):
            x, y = xy(kid(v, 'at'))
            d = nums(kid(v, 'size'))[0]
            dr = nums(kid(v, 'drill'))[0]
            names = kid(v, 'layers')[1:]
            idx = sorted(cu.index(n) for n in names if n in cu)
            layers = cu[idx[0]:idx[-1] + 1] if idx else cu
            flag = lambda key: bool(kid(v, key)) and kid(v, key)[1] == 'yes'
            zl = kid(v, 'zone_layer_connections')
            via_raw.append((x, y, d, dr, net_of(v), layers, flag('remove_unused_layers'), flag('keep_end_layers'),
                            set(zl[1:]) if zl else set(), kid(v, 'uuid')[1] if kid(v, 'uuid') else None))
            self.holes.append((x, y, dr, f'via ({x:g},{y:g})', False))
        for z in kids(root, 'zone'):
            add_zone(z, 'zone')
        # Vias with "remove unused layers" only have a ring where something of their net
        # connects (track end, pad, zone); elsewhere there is just the plated hole.
        hole_clr = None
        for x, y, d, dr, net, layers, remove, keep_ends, zone_layers, vu in via_raw:
            label = f'via {net} ({x:g},{y:g})'
            n_before = len(self.items)
            if not remove:
                self.items.append(Item('via', net, layers, label=label, **capsule(Point(x, y), d / 2, 32)))
                self.items[-1].uuid = vu
                continue
            ring = Point(x, y).buffer(d / 2, 32)
            conn = set(zone_layers) | ({layers[0], layers[-1]} if keep_ends else set())
            for it in self.items:
                if it.net == net and it.kind in ('track', 'pad') and it.geom.intersects(ring):
                    conn |= it.layers
            conn &= set(layers)
            if conn:
                self.items.append(Item('via', net, sorted(conn), label=label, **capsule(Point(x, y), d / 2, 32)))
            bare = [l for l in layers if l not in conn]
            if bare:
                self.items.append(Item('via', net, bare, label=label + ' (hole only)', clr='hole', **capsule(Point(x, y), dr / 2)))
            for it in self.items[n_before:]:
                it.uuid = vu
        for it in self.items:
            if it.net is None:
                it.net = f'<nonet {it.label}>'
        # outline
        edge = unary_union([shapely.set_precision(g, 1e-4) for g in edge_lines]) if edge_lines else None
        polys = list(polygonize(edge)) if edge is not None else []
        if not polys:
            raise SystemExit('octiroute: no closed Edge.Cuts outline found')
        self.outline = max(polys, key=lambda p: p.area)
        self.edge_sag = edge_sag
        # rules
        self.rules = {'clearance': 0.2, 'edge': 0.5, 'hole': 0.25, 'hole_to_hole': 0.25, 'min_clearance': 0.0,
                      'width': 0.2, 'via_d': 0.6, 'via_drill': 0.3, 'net_class': {}, 'mask_clearance': 0.0,
                      'min_hole': 0.0, 'min_via_d': 0.0, 'min_annular': 0.0}
        pro = os.path.splitext(path)[0] + '.kicad_pro'
        dru = os.path.splitext(path)[0] + '.kicad_dru'
        self.model = {'clearance': 'pairwise: the larger of the two items\' clearances (netclass, or a local '
                                    'override on the pad, footprint or zone; net-less copper uses Default), '
                                    'never below the board minimum',
                      'tolerance_mm': CLEARANCE_TOL,
                      'mask_apertures': 'board-level F.Mask/B.Mask shapes are obstacles for F.Cu/B.Cu copper'}
        if os.path.exists(dru):
            self.model['custom_rules'] = 'not modelled'
        if os.path.exists(pro):
            p = json.load(open(pro))
            r = p.get('board', {}).get('design_settings', {}).get('rules', {})
            self.rules['min_clearance'] = r.get('min_clearance', 0.0) or 0.0
            self.rules['edge'] = r.get('min_copper_edge_clearance', 0.5)
            self.rules['hole'] = r.get('min_hole_clearance', 0.25)
            self.rules['hole_to_hole'] = r.get('min_hole_to_hole', 0.25)
            self.rules['mask_clearance'] = r.get('solder_mask_to_copper_clearance', 0.0) or 0.0
            self.rules['min_hole'] = r.get('min_through_hole_diameter', 0.0) or 0.0
            self.rules['min_via_d'] = r.get('min_via_diameter', 0.0) or 0.0
            self.rules['min_annular'] = r.get('min_via_annular_width', 0.0) or 0.0
            classes = {c['name']: c for c in p.get('net_settings', {}).get('classes', [])}
            if classes:
                self.rules['clearance'] = max(c.get('clearance', 0.2) for c in classes.values())
                self.rules['classes'] = classes
                d = classes.get('Default', next(iter(classes.values())))
                self.rules.update(width=d.get('track_width', 0.2), via_d=d.get('via_diameter', 0.6), via_drill=d.get('via_drill', 0.3))
            self.rules['net_class'] = p.get('net_settings', {}).get('netclass_assignments') or {}
            self.rules['patterns'] = p.get('net_settings', {}).get('netclass_patterns') or []
        for it in self.items:
            it.own = self.own_clearance(it)
        self._index = None          # ItemIndex: STRtrees shared by every Router on this board
        self._grids = {}            # SharedGrid per profile (track width, clearances, relax, step; via size)

    def index(self):
        if self._index is None:
            self._index = ItemIndex(self)
        return self._index

    GRIDS = 8                       # profiles kept per board (a big board's profile is tens of MB)

    def grid(self, key, make):
        g = self._grids.pop(key, None)              # most recently used last
        if g is None:
            g = make()
        self._grids[key] = g
        while len(self._grids) > self.GRIDS:
            self._grids.pop(next(iter(self._grids)))
        return g

    def hole_clearance(self, h):
        """Copper-to-hole clearance of an NPTH hole (x, y, drill, label, npth): the board's hole clearance, or the
        hole's own local clearance when larger."""
        return max(self.rules['hole'], self.hole_local.get((round(h[0], 4), round(h[1], 4)), 0.0))

    def via_size_problem(self, d, drill):
        """Why a through via of this size breaks the board's minimums (Board Setup > Constraints), or None."""
        r = self.rules
        if drill < r['min_hole'] - 1e-6:
            return f'via drill {drill:g} mm is under the board minimum hole {r["min_hole"]:g} mm'
        if d < r['min_via_d'] - 1e-6:
            return f'via diameter {d:g} mm is under the board minimum via diameter {r["min_via_d"]:g} mm'
        if (d - drill) / 2 < r['min_annular'] - 1e-6:
            return f'via annular ring {(d - drill) / 2:g} mm is under the board minimum {r["min_annular"]:g} mm'
        return None

    def max_item_clearance(self):
        n = len(self.items)
        if getattr(self, '_max_own', (None,))[0] != n:
            self._max_own = (n, max([it.own[0] for it in self.items if it.own] + [0.0]))
        return self._max_own[1]

    @staticmethod
    def _edge_sag(g):
        """Chord sagitta of an Edge.Cuts arc or circle (0 for straight lines)."""
        if g[0].endswith('_arc'):
            return arc_sagitta(xy(kid(g, 'start')), xy(kid(g, 'mid')), xy(kid(g, 'end')))
        if g[0].endswith('_circle'):
            c, e = xy(kid(g, 'center')), xy(kid(g, 'end'))
            return math.hypot(e[0] - c[0], e[1] - c[1]) * (1 - math.cos(math.pi / 128))
        return 0.0

    @staticmethod
    def _pad_shape(pad, shape, sx, sy):
        """(polygon, exact core, radius) in pad coordinates. Circle, oval and roundrect are exact (core +
        radius); rect is an exact polygon; trapezoid and chamfered pads are their bounding rectangle or
        rounded rectangle (more copper than the pad, so conservative); custom pads are the union of their
        anchor and primitives with every curve circumscribed."""
        if shape == 'circle':
            c = Point(0, 0)
            return cbuffer(c, sx / 2, 32), c, sx / 2
        if shape == 'oval':
            r = min(sx, sy) / 2
            h = max(sx, sy) / 2 - r
            line = LineString([(-h, 0), (h, 0)]) if sx > sy else LineString([(0, -h), (0, h)]) if sy > sx else Point(0, 0)
            return cbuffer(line, r, 32), line, r
        if shape == 'roundrect':
            rr = kid(pad, 'roundrect_rratio')
            r = (nums(rr)[0] if rr else 0.25) * min(sx, sy)
            if r > 1e-6:
                hx, hy = sx / 2 - r, sy / 2 - r
                inner = Polygon([(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]) if hx > 0 and hy > 0 else \
                    LineString([(-hx, 0), (hx, 0)]) if hx > 0 else LineString([(0, -hy), (0, hy)]) if hy > 0 else Point(0, 0)
                return cbuffer(inner, r), inner, r
        if shape == 'custom':
            parts = [Polygon([(-sx / 2, -sy / 2), (sx / 2, -sy / 2), (sx / 2, sy / 2), (-sx / 2, sy / 2)])]
            opts = kid(pad, 'options')
            if opts and kid(opts, 'anchor') and kid(opts, 'anchor')[1] == 'circle':
                parts = [cbuffer(Point(0, 0), sx / 2, 32)]
            prim = kid(pad, 'primitives')
            for g in (prim[1:] if prim else []):
                if isinstance(g, list) and g and g[0].startswith('gr_'):
                    area, _ = shape_geoms(['fp_' + g[0][3:]] + g[1:], lambda x, y: (x, y))
                    if area is not None:
                        parts.append(area)
            return unary_union(parts), None, 0.0
        # rect, trapezoid, chamfered: the bounding rectangle (exact for rect, conservative otherwise)
        return Polygon([(-sx / 2, -sy / 2), (sx / 2, -sy / 2), (sx / 2, sy / 2), (-sx / 2, sy / 2)]), None, 0.0

    def net_classes(self, net):
        """The netclasses of a net, highest priority first: explicit assignments, then every matching
        pattern (KiCad 9+ lets a net have several; a lower 'priority' number wins), then Default."""
        out = []
        a = self.rules['net_class'].get(net)
        for c in ([a] if isinstance(a, str) else (a or [])):
            out.extend(x.strip() for x in c.split(','))
        for pat in self.rules.get('patterns', []):
            rx = '^' + re.escape(pat.get('pattern', '')).replace(r'\*', '.*').replace(r'\?', '.') + '$'
            if re.match(rx, net or '') and pat.get('netclass') not in out:
                out.append(pat.get('netclass'))
        classes = self.rules.get('classes', {})
        known = [c for c in out if c in classes and c != 'Default']
        known.sort(key=lambda c: classes[c].get('priority') if classes[c].get('priority') is not None else 0)
        return known + (['Default'] if 'Default' in classes else [])

    def class_value(self, net, key, fallback):
        """(value, class name) of a netclass field for a net, from its highest-priority class that sets it."""
        if net is None or str(net).startswith('<'):
            net = None                                    # net-less copper: the Default class
        classes = self.rules.get('classes', {})
        for c in (self.net_classes(net) if net else ['Default'] if 'Default' in classes else []):
            v = classes[c].get(key)
            if v is not None:
                return v, c
        return fallback, 'Default'

    def net_clearance(self, net):
        return self.class_value(net, 'clearance', 0.2)

    def own_clearance(self, it):
        """This item's side of the pairwise clearance: (value, source)."""
        if it.kind == 'mask_aperture':
            return self.rules['mask_clearance'], MASK_RULE
        if it.local is not None:
            return it.local
        v, c = self.net_clearance(it.net)
        return v, f'netclass {c}'

    def net_rules(self, net):
        return (self.class_value(net, 'track_width', self.rules['width'])[0],
                self.class_value(net, 'via_diameter', self.rules['via_d'])[0],
                self.class_value(net, 'via_drill', self.rules['via_drill'])[0])

    def endpoint(self, spec):
        """'REF.PAD' or 'x,y' -> (x, y, net or None, layers or None, label): the first copy of a pad. Kept
        for scripts; routing uses target(), which knows about duplicated pads and copper under points."""
        if isinstance(spec, (list, tuple)):
            return float(spec[0]), float(spec[1]), None, None, f'({spec[0]},{spec[1]})'
        m = re.fullmatch(r'\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*(?:,\s*(\S+)\s*)?', spec)
        if m:
            return float(m.group(1)), float(m.group(2)), None, ([m.group(3)] if m.group(3) else None), spec
        t = self.target(spec)
        it = t['anchors'][0][2]
        return it.pos[0], it.pos[1], it.net, sorted(it.layers, key=self.copper.index), spec

    def pad_name(self, it):
        """REF.PAD, or REF.PAD@x,y when the name is shared by several pads."""
        return it.label if len(self.pads_all.get(it.label, [])) <= 1 else f'{it.label}@{it.pos[0]:g},{it.pos[1]:g}'

    def copper_under(self, p, net):
        """Layers where copper of `net` covers point p (pads, tracks, vias, zone fills)."""
        pt = Point(p)
        out = set()
        for it in self.items:
            if it.net == net and it.kind in ('pad', 'track', 'via', 'zone') and it.clr != 'hole' \
                    and (it.dist(pt) <= 1e-6 if it.core is not None else it.geom.distance(pt) <= 1e-6):
                out |= it.layers
        for n, lay, poly in self.fills():
            if n == net and poly.distance(pt) <= 1e-6:
                out.add(lay)
        return [l for l in self.copper if l in out]

    def fills(self):
        """The zone fills in the file, [(net, layer, polygon)], as KiCad last filled them."""
        if self._fills is None:
            self._fills = [(n, lay, shapely.make_valid(Polygon(pts_list(kid(fp, 'pts'))))) for n, lay, fp in self._fill_nodes]
        return self._fills

    def target(self, spec, net=None):
        """An endpoint as a target: {'label', 'net', 'anchors': [(point, layers or None, pad Item or None)]}.
          REF.PAD        every pad with that name; the route may end on any of them
          REF.PAD@x,y    the copy at (x, y) (the pad whose copper contains it, else the nearest within 0.05)
          x,y[,layer]    a point; its layers are those of `net`'s copper under it, or the given layer
                         (or layers, as A|B: any of them). With no copper there and no layer it is an error
                         (layers None = resolve later).
          P;P;...        several such points or pads: the route may start or end on any of them (as on the
                         copies of a pad; the server uses it for "the nearest copper already on this net" and
                         for the pieces of a net it joins). A trailing ';' keeps a lone pad name a list.
        Raises SystemExit on a bad endpoint."""
        if isinstance(spec, (list, tuple)):
            spec = ','.join(str(v) for v in spec)
        if ';' in spec:
            parts = [self.target(q, net) for q in spec.split(';') if q.strip()]
            nets = {t['net'] for t in parts} - {None}
            if not parts or len(nets) > 1:
                raise SystemExit(f'octiroute: {spec!r}: several targets must be points x,y[,layer] or pads of one net')
            return {'label': spec, 'net': nets.pop() if nets else None, 'anchors': [a for t in parts for a in t['anchors']],
                    'point': all(t.get('point') for t in parts)}
        m = re.fullmatch(r'\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*(?:,\s*(\S+)\s*)?', spec)
        if m:
            p = (float(m.group(1)), float(m.group(2)))
            lay = m.group(3).split('|') if m.group(3) else None
            for l in lay or []:
                if l not in self.copper:
                    raise SystemExit(f'octiroute: {spec!r}: {l} is not a copper layer of this board')
            lay = [l for l in self.copper if l in lay] if lay else None
            return {'label': spec, 'net': None, 'anchors': [(p, lay, None)], 'point': True}
        name, at = (spec.split('@', 1) + [None])[:2]
        cands = self.pads_all.get(name)
        if not cands:
            if spec in self.pads:                       # an alias registered by a script (old bench style)
                it = self.pads[spec]
                return {'label': spec, 'net': it.net, 'anchors': [(it.pos, sorted(it.layers, key=self.copper.index), it)]}
            raise SystemExit(f'octiroute: no pad {name!r} (use REF.PAD, e.g. U2.26)')
        if at is not None:
            mm = re.fullmatch(r'\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*', at)
            if not mm:
                raise SystemExit(f'octiroute: {spec!r}: write REF.PAD@x,y')
            q = Point(float(mm.group(1)), float(mm.group(2)))
            hit = min(cands, key=lambda it: (it.geom.distance(q), Point(it.pos).distance(q)))
            if hit.geom.distance(q) > 0.05:
                raise SystemExit(f'octiroute: no copy of {name} at {at}; copies at '
                                 + ', '.join(f'{c.pos[0]:g},{c.pos[1]:g}' for c in cands))
            cands = [hit]
        nets = {c.net for c in cands}
        if len(nets) > 1:
            raise SystemExit(f'octiroute: the pads named {name} are on different nets ({sorted(nets)}); '
                             f'pick one with {name}@x,y')
        return {'label': spec, 'net': cands[0].net,
                'anchors': [(c.pos, sorted(c.layers, key=self.copper.index), c) for c in cands]}

    def add_route(self, net, tracks, vias, name=None):
        n0 = len(self.items)
        for t in tracks:
            a, b = (t['x1'], t['y1']), (t['x2'], t['y2'])
            self.items.append(Item('track', net, [t['layer']], label=f'planned {net}',
                                   **capsule(LineString([a, b]) if math.dist(a, b) > 0 else Point(a), t['width'] / 2)))
        for v in vias:
            self.items.append(Item('via', net, self.copper, label=f'planned via {net}', **capsule(Point(v['x'], v['y']), v['size'] / 2, 32)))
            self.holes.append((v['x'], v['y'], v['drill'], f'planned via {net}', False))
        for it in self.items[n0:]:
            it.own, it.route = self.own_clearance(it), name


# ----------------------------------------------------------------------------- shared search structures
class ItemIndex:
    """STRtrees over the board's items, per copper layer and over all layers, shared by every Router on the
    board. Items added since the trees were built (planned routes) are kept as a short tail, checked by bounding
    box, and folded into new trees when the tail grows."""
    TAIL = 200

    def __init__(self, board):
        self.b = board
        self.build()

    def build(self):
        items = list(self.b.items)
        self.n = len(items)
        self.trees = {l: [it for it in items if l in it.layers] for l in self.b.copper}
        self.trees['all'] = items
        self.trees = {k: (STRtree([it.geom for it in v]) if v else None, v) for k, v in self.trees.items()}

    def view(self, key, net):
        if len(self.b.items) - self.n > self.TAIL:
            self.build()
        tree, items = self.trees[key]
        tail = [it for it in self.b.items[self.n:] if key == 'all' or key in it.layers]
        v = NetView(tree, items, tail, net)
        return v, v.items


class NetView:
    """An STRtree-like view of the board's items without one net's own: query(g) returns indices into .items
    (the tree's items, then the tail) of the items of other nets whose bounding box meets g's."""

    def __init__(self, tree, items, tail, net):
        self.tree, self.net, self.n = tree, net, len(items)
        self.items = items + tail if tail else items
        self.tail = [(self.n + k, it.geom.bounds) for k, it in enumerate(tail)]

    def query(self, g):
        net, items = self.net, self.items
        out = [int(i) for i in self.tree.query(g) if items[i].net != net] if self.tree is not None else []
        if self.tail:
            x1, y1, x2, y2 = g.bounds
            out += [k for k, (a, b, c, d) in self.tail if a <= x2 and c >= x1 and b <= y2 and d >= y1
                    and items[k].net != net]
        return out


def need_value(b, it, own_c, override, extra, relax):
    """Router.need() for any profile: the edge-to-edge gap our copper (own clearance own_c) keeps from it."""
    if it.clr == 'hole':
        v = b.rules['hole']
    elif it.kind == 'mask_aperture':
        v = b.rules['mask_clearance'] + extra
    elif override is not None:
        v = override + extra
    else:
        v = max(own_c, (it.own or b.own_clearance(it))[0], b.rules['min_clearance']) + extra
    return max(v - relax, 0.0)


class SharedGrid:
    """A board-wide search grid for one profile, built once per board and kept up to date as routes are added.

    Track grids ('track': width, the net's own clearance, extra, relax, step): per copper layer, how many items
    cover each node with their clearance zone (the item grown by the pairwise clearance, half the width and the
    grid margin, as Router.build_grid always drew it), plus a static mask (inside the board edge, outside track
    keepouts and NPTH hole clearances). Via grids ('via': via size and drill, …): the same over all layers, and
    the holes' hole-to-hole zones. A node is free for a net when every item covering it is the net's own: the
    Router subtracts a count of its own items (own_counts), so one grid serves every net of the profile, and
    the pairwise netclass clearance is exact because the profile fixes the net's side of each pair.
    The origin is fixed at the board's lower-left corner in grid steps, so grids are shared; the endpoints are
    joined to the grid by exact hops."""

    def __init__(self, board, rt, kind):
        b, s = board, rt.step
        self.b, self.kind, self.step = b, kind, s
        self.own_c, self.override, self.extra, self.relax = rt.own[0], rt.override, rt.extra, rt.relax
        minx, miny, maxx, maxy = b.outline.bounds
        i0, i1 = math.floor(minx / s), math.ceil(maxx / s)
        j0, j1 = math.floor(miny / s), math.ceil(maxy / s)
        self.gx0, self.gy0, self.nx, self.ny = i0 * s, j0 * s, i1 - i0 + 1, j1 - j0 + 1
        clr = (rt.override if rt.override is not None else rt.own[0]) + rt.extra
        infl = clr + rt.w / 2
        self.margin = (s * SQ2) ** 2 / (8 * max(infl, 0.05)) + 0.002      # sagitta between grid nodes
        self.half = rt.w / 2 if kind == 'track' else rt.vd / 2
        self.vdr = rt.vdr
        self.counts, self.static = {}, {}
        self.applied = 0                 # items of b.items drawn into every layer built so far
        self.holes_n, self.hole_count = 0, None
        self._xy = None
        self.built_s = 0.0               # seconds spent building layers (shared by the batch, not one route's)

    def xy(self):
        if self._xy is None:
            X, Y = np.meshgrid(self.gx0 + self.step * np.arange(self.nx), self.gy0 + self.step * np.arange(self.ny))
            self._xy = (X.ravel(), Y.ravel())
        return self._xy

    TILE = 64                        # nodes: a long thin item is drawn tile by tile, not over its whole box

    def _draw(self, arr, geom, r, sign=1):
        """Add sign to every node within r of geom."""
        g = geom.buffer(r, 8)
        x1, y1, x2, y2 = g.bounds
        s = self.step
        i1, i2 = max(0, math.ceil((x1 - self.gx0) / s)), min(self.nx - 1, math.floor((x2 - self.gx0) / s))
        j1, j2 = max(0, math.ceil((y1 - self.gy0) / s)), min(self.ny - 1, math.floor((y2 - self.gy0) / s))
        if i2 < i1 or j2 < j1:
            return
        T = self.TILE
        tiles = [(j1, j2, i1, i2)]
        if (i2 - i1 + 1) * (j2 - j1 + 1) > 4 * T * T:
            pg = prep(g)
            tiles = [(ja, min(ja + T - 1, j2), ia, min(ia + T - 1, i2)) for ja in range(j1, j2 + 1, T)
                     for ia in range(i1, i2 + 1, T)]
            tiles = [t for t in tiles if pg.intersects(box(self.gx0 + s * t[2], self.gy0 + s * t[0],
                                                           self.gx0 + s * t[3], self.gy0 + s * t[1]))]
        A = arr.reshape(self.ny, self.nx)
        for ja, jb, ia, ib in tiles:
            X, Y = np.meshgrid(self.gx0 + s * np.arange(ia, ib + 1), self.gy0 + s * np.arange(ja, jb + 1))
            hit = shapely.contains_xy(g, X, Y)
            if hit.any():
                A[ja:jb + 1, ia:ib + 1][hit] += sign

    def _reach(self, it):
        return need_value(self.b, it, self.own_c, self.override, self.extra, self.relax) + self.half + self.margin

    def _on(self, key, it):
        return key == 'all' or key in it.layers

    def count_layer(self, key, rt=None):
        """The count array of a layer ('all' for vias), built on first use (budget-checked) and current."""
        if key not in self.counts:
            t0 = time.perf_counter()
            b = self.b
            X, Y = self.xy()
            if key == 'all':
                inside = b.outline.buffer(-(b.rules['edge'] + b.edge_sag + self.half + self.margin))
                ok = shapely.contains_xy(inside, X, Y)
                ko = unary_union([k['geom'] for k in b.keepouts if k['vias']])
                if not ko.is_empty:
                    ok &= ~shapely.contains_xy(ko.buffer(self.half + self.margin), X, Y)
                ok &= ~self._npth_zone(X, Y)
            else:
                inside = b.outline.buffer(-(b.rules['edge'] + b.edge_sag + self.half + self.margin))
                ok = shapely.contains_xy(inside, X, Y)
                ko = unary_union([k['geom'] for k in b.keepouts if k['tracks'] and key in k['layers']])
                if not ko.is_empty:
                    ok &= ~shapely.contains_xy(ko.buffer(self.half + self.margin), X, Y)
                ok &= ~self._npth_zone(X, Y)
            cnt = np.zeros(self.nx * self.ny, dtype=np.int16)
            for it in b.items[:self.applied]:
                if self._on(key, it):
                    self._draw(cnt, it.geom, self._reach(it))
            self.counts[key], self.static[key] = cnt, ok
            self.built_s += time.perf_counter() - t0
        return self.counts[key]

    def _npth_zone(self, X, Y):
        """Nodes too close to an NPTH hole: its hole clearance (or local override) plus half our width."""
        out = np.zeros(len(X), dtype=bool)
        by = {}
        for h in (h for h in self.b.holes if h[4]):
            by.setdefault(self.b.hole_clearance(h), []).append(Point(h[0], h[1]).buffer(h[2] / 2))
        for c, disks in by.items():
            out |= shapely.contains_xy(unary_union(disks).buffer(c + self.half + self.margin), X, Y)
        return out

    def update(self, rt=None):
        """Draw the items added to the board since (planned routes) into every layer built so far."""
        items = self.b.items
        if self.applied == 0 and not self.counts:
            self.applied = len(items)             # nothing built yet: layers draw every item when first used
            return
        for it in items[self.applied:]:
            for key, cnt in self.counts.items():
                if self._on(key, it):
                    self._draw(cnt, it.geom, self._reach(it))
        self.applied = len(items)

    def own_counts(self, rt, keys):
        """Per layer, how many of the router's own net's items cover each node (drawn as count_layer does)."""
        out = {key: np.zeros(self.nx * self.ny, dtype=np.int16) for key in keys}
        for it in self.b.items[:self.applied]:
            if it.net == rt.net:
                for key in keys:
                    if self._on(key, it):
                        self._draw(out[key], it.geom, self._reach(it))
        return out

    def holes_layer(self, rt=None):
        """Vias: how many holes' hole-to-hole zones cover each node (any net: the rule is between holes)."""
        t0 = time.perf_counter()
        if self.hole_count is None:
            self.hole_count = np.zeros(self.nx * self.ny, dtype=np.int16)
        for h in self.b.holes[self.holes_n:]:
            self._draw(self.hole_count, Point(h[0], h[1]).buffer(h[2] / 2), self.b.rules['hole_to_hole'] + self.vdr / 2
                       + self.margin)
        self.holes_n = len(self.b.holes)
        self.built_s += time.perf_counter() - t0
        return self.hole_count


# ----------------------------------------------------------------------------- connected areas of a grid
def join(n, a, b):
    """Connected components of n nodes, where edge i joins a[i] and b[i]: each node's component number, counted in
    the order of their first nodes. (scipy's connected_components.)"""
    root = np.arange(n)
    while len(a):
        ra, rb = root[a], root[b]
        apart = ra != rb
        a, b, ra, rb = a[apart], b[apart], ra[apart], rb[apart]
        np.minimum.at(root, np.maximum(ra, rb), np.minimum(ra, rb))
        while True:                                       # follow the links down to the roots
            up = root[root]
            if (up == root).all():
                break
            root = up
    return np.unique(root, return_inverse=True)[1]


def label(free):
    """The 8-connected areas of a 2D bool array: (each cell's area from 1, 0 where False; how many areas).
    Works on the runs of True in each row, joined to the runs they touch in the row above. (scipy's ndimage.label.)"""
    ny, nx = free.shape
    step = np.diff(np.pad(free, ((0, 0), (1, 1))).astype(np.int8), axis=1)
    row, first = np.nonzero(step == 1)
    end = np.nonzero(step == -1)[1]                       # one past the run's last column
    n, W = len(row), nx + 2
    lo = np.searchsorted(row * W + end, (row - 1) * W + first, 'left')
    hi = np.searchsorted(row * W + first, (row - 1) * W + end, 'right')
    k = np.maximum(hi - lo, 0)                            # run i touches runs lo[i] ... lo[i] + k[i] - 1
    below = np.repeat(np.arange(n), k)
    above = np.arange(k.sum()) - np.repeat(np.cumsum(k) - k, k) + np.repeat(lo, k)
    area = join(n, below, above) + 1
    out = np.zeros(ny * nx, np.int64)
    out[free.ravel()] = np.repeat(area, end - first)
    return out.reshape(ny, nx), int(area.max()) if n else 0


def erode(mask):
    """The cells of a 2D bool array whose 8 neighbours are all True too; outside the array is False."""
    m = np.pad(mask, 1)
    m = m[:-2] & m[1:-1] & m[2:]
    return m[:, :-2] & m[:, 1:-1] & m[:, 2:]


def grid_components(planes, via=None):
    """Per layer, each cell's component number, flat (-1 = blocked): 8-connected within a layer (planes: a 2D bool
    array each), and joined between layers wherever `via` (flat bool) is True and both are free."""
    labs, n = [], 0
    for a in planes:
        lab, k = label(a)
        lab = lab.ravel()
        lab[lab > 0] += n
        labs.append(lab)
        n += k
    root = np.arange(n + 1)
    if via is not None and len(labs) > 1 and n:
        E = []
        for i in range(len(labs)):
            for j in range(i + 1, len(labs)):
                m = via & (labs[i] > 0) & (labs[j] > 0)
                if m.any():                               # the distinct label pairs, as one int64 key each (a fast unique)
                    key = np.unique(labs[i][m] * (n + 1) + labs[j][m])
                    E.append(np.stack([key // (n + 1), key % (n + 1)], 1))
        if E:
            E = np.concatenate(E)
            root = join(n + 1, E[:, 0], E[:, 1])
    return [np.where(lab > 0, root[lab], -1) for lab in labs]


# ----------------------------------------------------------------------------- the router
class BudgetExceeded(Exception):
    """The call's wall-time budget ran out (raised between grid-building steps)."""


class NodeBudget:
    """A search budget in grid nodes explored (A* expansions), shared by every search of one call: the strict
    and relaxed routers, every leg. Unlike the wall-time budget it doesn't depend on machine speed or load, so
    a plan made under it is the same on every run (the bench and regression scripts use it)."""

    def __init__(self, limit=None):
        self.limit, self.used, self.hit = (int(limit) if limit else None), 0, False

    def left(self):
        return math.inf if self.limit is None else max(self.limit - self.used, 0)



def dir_index(dx, dy):
    if abs(dx) < EPS and abs(dy) < EPS:
        return None
    if abs(dx) < EPS or abs(dy) < EPS or abs(abs(dx) - abs(dy)) < 1e-4:
        sx = 0 if abs(dx) < EPS else (1 if dx > 0 else -1)
        sy = 0 if abs(dy) < EPS else (1 if dy > 0 else -1)
        return DIRS.index((sx, sy))
    return None


def turn_steps(d1, d2):
    if d1 is None or d2 is None or d1 == 8 or d2 == 8:
        return 0
    t = abs(d1 - d2) % 8
    return min(t, 8 - t)


def elbows(p, q):
    """Octilinear ways from p to q: the straight segment if it is 0/45/90, else the two
    KiCad-style elbows (diagonal first, straight first)."""
    dx, dy = q[0] - p[0], q[1] - p[1]
    if dir_index(dx, dy) is not None:
        return [[p, q]]
    m = min(abs(dx), abs(dy))
    ddx, ddy = math.copysign(m, dx), math.copysign(m, dy)
    a = (p[0] + ddx, p[1] + ddy)
    b = (q[0] - ddx, q[1] - ddy)
    return [[p, a, q], [p, b, q]]


def _dedupe(path):
    out = [path[0]]
    for v in path[1:]:
        if math.dist(v, out[-1]) > EPS:
            out.append(v)
    return out


class Router:
    def __init__(self, board, net, width, via_d, via_drill, layers, clearance=None, extra=0.0,
                 step=0.1, t45=0.15, t90=0.5, via_cost=1.5, layer_cost=None, seed_radius=1.5,
                 allow_vias=True, allow_via_in_pad=False, max_expand=4_000_000, relax=0.0, lanes=None):
        b = board
        self.b, self.net, self.w, self.vd, self.vdr = b, net, width, via_d, via_drill
        self.layers = [l for l in b.copper if l in layers]
        self.override = clearance                         # --clearance: one value for every pair (old behaviour)
        self.own = (clearance, '--clearance') if clearance is not None else b.net_clearance(net)
        self.own = (self.own[0], self.own[1] if clearance is not None else f'netclass {self.own[1]}')
        self.extra = extra
        self.clr = self.own[0] + extra
        self.relax = relax      # >0: a relaxed router (copper clearances reduced by this), for search only
        self.edge, self.hclr, self.h2h = b.rules['edge'], b.rules['hole'], b.rules['hole_to_hole']
        self.step, self.t45, self.t90, self.via_cost = step, t45, t90, via_cost
        self.layer_cost = {l: (layer_cost or {}).get(l, 1.0) for l in self.layers}
        self.seed_r, self.allow_vias, self.max_expand = seed_radius, allow_vias, max_expand
        self.allow_via_in_pad = allow_via_in_pad
        self.deadline = None             # perf_counter() time after which A* gives up (bounded attempts)
        self.nodes = None                # NodeBudget shared by the call's searches, or None
        ix = b.index()                    # the board's STRtrees, shared; views leave this net's own items out
        self.trees = {l: ix.view(l, net) for l in b.copper}
        self.tree_all = ix.view('all', net)
        self.npth = [h for h in b.holes if h[4]]
        self._outline = prep(b.outline)
        self._boundary = b.outline.boundary
        self._edge_fast = {}
        self.ko_track = {l: unary_union([k['geom'] for k in b.keepouts if k['tracks'] and l in k['layers']]) for l in self.layers}
        self.ko_via = unary_union([k['geom'] for k in b.keepouts if k['vias']])
        self.smd_same = unary_union([it.geom for it in b.items if it.kind == 'pad' and it.smd and it.net == net])
        self.last_block = []
        # Lanes (P16): soft corridors [{geom, layer or None, factor}]; inside one, on its layer (or any layer if it
        # has none), a mm of track costs `factor` (= 1 - strength) times normal. No lanes: the costs are untouched.
        self.lanes = [ln for ln in (lanes or []) if ln['layer'] is None or ln['layer'] in self.layers]
        self.lane_mult = None
        self.leg_layers = None           # the layer limit of the leg being searched (route_leg's `layers`)

    # -- costs -------------------------------------------------------------------------
    def length_cost(self, layer, pts):
        """Length x layer cost of a polyline on layer; inside lanes each mm costs the lane's factor (the
        lowest where lanes overlap)."""
        if not self.lanes:
            return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1)) * self.layer_cost.get(layer, 1.0)
        lanes = sorted((ln for ln in self.lanes if ln['layer'] in (None, layer)), key=lambda ln: ln['factor'])
        total = 0.0
        for i in range(len(pts) - 1):
            if math.dist(pts[i], pts[i + 1]) <= 0:
                continue
            rest = LineString([pts[i], pts[i + 1]])
            for ln in lanes:
                if rest.is_empty:
                    break
                total += rest.intersection(ln['geom']).length * ln['factor']
                rest = rest.difference(ln['geom'])
            total += rest.length
        return total * self.layer_cost.get(layer, 1.0)

    def lane_floor(self):
        """The lowest cost factor of any lane: the A* heuristic is scaled by it so it stays admissible."""
        return min([ln['factor'] for ln in self.lanes] + [1.0])

    # -- exact checks ------------------------------------------------------------------
    def set_width(self, w):
        self.w = w

    def rule(self, it):
        """(required edge-to-edge gap, which rule set it) between our copper and item it. Pairwise, as
        KiCad: the larger of the two items' clearances, never below the board minimum."""
        if it.clr == 'hole':
            return self.b.rules['hole'], 'hole clearance'
        if it.kind == 'mask_aperture':                   # not a copper-to-copper rule: no pairing, no floor
            return self.b.rules['mask_clearance'] + self.extra, MASK_RULE
        if self.override is not None:
            return self.override + self.extra, '--clearance'
        theirs = it.own or self.b.own_clearance(it)
        if self.own[0] == theirs[0] and self.own[1] == theirs[1]:
            v, src = self.own[0], f'{self.own[1]} (both)'
        elif self.own[0] >= theirs[0]:
            v, src = self.own[0], f'{self.own[1]} (this net)'
        else:
            v, src = theirs[0], f'{theirs[1]} ({it.label})'
        if self.b.rules['min_clearance'] > v:
            v, src = self.b.rules['min_clearance'], 'board minimum clearance'
        return v + self.extra, src

    def need(self, it):
        """Required edge-to-edge gap between our copper and item it (minus relax for a relaxed router)."""
        return max(self.rule(it)[0] - self.relax, 0.0)

    def max_need(self):
        """An upper bound of need() over the board's items: how far to look for a blocker."""
        if not hasattr(self, '_max_need'):
            r = self.b.rules
            own = self.override if self.override is not None else max(self.own[0], self.b.max_item_clearance(),
                                                                     r['min_clearance'])
            self._max_need = max(own + self.extra, r['hole'], r['mask_clearance'] + self.extra, self.clr)
        return self._max_need

    def edge_ok(self, g, half):
        """g (centreline or point) with copper `half` wide on each side keeps the copper-to-edge rule."""
        edge = self.edge + half + self.b.edge_sag
        fast = self._edge_fast.get(half)
        if fast is None:
            fast = self._edge_fast[half] = prep(self.b.outline.buffer(-(edge + 0.005)))
        if fast.contains(g):
            return True
        return self._outline.contains(g) and self._boundary.distance(g) >= edge - CLEARANCE_TOL

    def seg_blocks(self, layer, p, q, first=True):
        """What a track p->q of width self.w on layer would violate: [(label, item or None, gap, needed)],
        gap and needed edge to edge in mm. Empty = legal. first=True stops at the first one."""
        line = LineString([p, q]) if math.dist(p, q) > 0 else Point(p)
        out = []
        if not self.edge_ok(line, self.w / 2):
            out.append(('board edge', None, round(self._boundary.distance(line) - self.w / 2, 4), self.edge))
            if first:
                return out
        reach = self.max_need() + self.w / 2
        tree, items = self.trees[layer]
        if tree is not None:
            for i in tree.query(line.buffer(reach)):
                it = items[i]
                need = self.need(it)
                gap = it.dist(line) - self.w / 2
                if gap < need - CLEARANCE_TOL:
                    out.append((it.label, it, gap, need))
                    if first:
                        return out
        ko = self.ko_track.get(layer)
        if ko is not None and not ko.is_empty and line.distance(ko) < self.w / 2 - EPS:
            out.append(('keepout', None, line.distance(ko) - self.w / 2, 0.0))
            if first:
                return out
        for h in self.npth:
            hx, hy, hd, lab, _ = h
            gap = line.distance(Point(hx, hy)) - hd / 2 - self.w / 2
            need = self.b.hole_clearance(h)
            if gap < need - CLEARANCE_TOL:
                out.append((lab, None, gap, need))
                if first:
                    return out
        return out

    def seg_ok(self, layer, p, q, record=False):
        bl = self.seg_blocks(layer, p, q)
        if bl and record:
            self.last_block.append(bl[0][0])
        return not bl

    def via_blocks(self, p, first=True):
        """What a through via at p would violate, as seg_blocks."""
        pt = Point(p)
        out = []
        if not self.edge_ok(pt, self.vd / 2):
            out.append(('board edge', None, round(self._boundary.distance(pt) - self.vd / 2, 4), self.edge))
            if first:
                return out
        reach = self.max_need() + self.vd / 2
        tree, items = self.tree_all
        if tree is not None:
            for i in tree.query(pt.buffer(reach)):
                it = items[i]
                need = self.need(it)
                gap = it.dist(pt) - self.vd / 2
                if gap < need - CLEARANCE_TOL:
                    out.append((it.label, it, gap, need))
                    if first:
                        return out
        for h in self.b.holes:
            hx, hy, hd, lab, npth = h
            dd = math.hypot(hx - p[0], hy - p[1])
            if dd > 1e-6 and dd - hd / 2 - self.vdr / 2 < self.h2h - CLEARANCE_TOL:
                out.append((f'hole-to-hole to {lab}', None, dd - hd / 2 - self.vdr / 2, self.h2h))
                if first:
                    return out
            if npth and dd - hd / 2 - self.vd / 2 < self.b.hole_clearance(h) - CLEARANCE_TOL:
                out.append((f'hole clearance to {lab}', None, dd - hd / 2 - self.vd / 2, self.b.hole_clearance(h)))
                if first:
                    return out
        size = self.b.via_size_problem(self.vd, self.vdr)
        if size:
            out.append((size, None, 0.0, 0.0))
            if first:
                return out
        if not self.ko_via.is_empty and pt.distance(self.ko_via) < self.vd / 2 - EPS:
            out.append(('via keepout', None, pt.distance(self.ko_via) - self.vd / 2, 0.0))
            if first:
                return out
        if not self.allow_via_in_pad and not self.smd_same.is_empty and self.smd_same.distance(pt) < self.vd / 2:
            out.append(('via in SMD pad', None, 0.0, 0.0))
        return out

    def via_check(self, p):
        """None if a through via fits at p, else the reason."""
        bl = self.via_blocks(p)
        if not bl:
            return None
        lab, it = bl[0][0], bl[0][1]
        return f'clearance to {lab}' if it is not None else lab

    def via_ok(self, p):
        return self.via_check(p) is None

    def path_ok(self, layer, pts, record=False):
        return all(self.seg_ok(layer, pts[i], pts[i + 1], record) for i in range(len(pts) - 1))

    # -- raster ------------------------------------------------------------------------
    def _check_budget(self):
        if self.deadline is not None and time.perf_counter() > self.deadline:
            raise BudgetExceeded()

    def grid_key(self):
        """What the track grid depends on besides the board: the profile SharedGrid is keyed by."""
        return ('track', self.step, round(self.w, 6), round(self.own[0], 6), self.override, round(self.extra, 6),
                round(self.relax, 6))

    def via_key(self):
        return ('via', self.step, round(self.w, 6), round(self.vd, 6), round(self.vdr, 6), round(self.own[0], 6), self.override,
                round(self.extra, 6), round(self.relax, 6))

    def build_grid(self, origin=None):
        """The search grid: the board-wide grids of this profile (shared by every route on this board and updated
        as routes are added; SharedGrid), less this net's own items. `origin` is ignored: the grid is the
        board's, so the endpoints are joined to it by exact hops (connections())."""
        self._check_budget()
        s = self.step
        tg = self.b.grid(self.grid_key(), lambda: SharedGrid(self.b, self, 'track'))
        vg = self.b.grid(self.via_key(), lambda: SharedGrid(self.b, self, 'via')) \
            if self.allow_vias and len(self.layers) > 1 else None
        built0 = tg.built_s + (vg.built_s if vg else 0.0)
        tg.update(self)
        self.gx0, self.gy0, self.nx, self.ny, self.margin = tg.gx0, tg.gy0, tg.nx, tg.ny, tg.margin
        own = tg.own_counts(self, self.layers)
        self.free = {}
        for l in self.layers:
            cnt = tg.count_layer(l, self)
            ok = tg.static[l] & (cnt == own[l])
            self.free[l] = ok.tobytes()
        self.viaok = None
        if vg is not None:
            vg.update(self)
            cnt = vg.count_layer('all', self)
            ok = vg.static['all'] & (vg.holes_layer(self) == 0) & (cnt == vg.own_counts(self, ['all'])['all'])
            if not self.allow_via_in_pad and not self.smd_same.is_empty:
                X, Y = tg.xy()
                ok &= ~shapely.contains_xy(self.smd_same.buffer(self.vd / 2 + vg.margin), X, Y)
            self.viaok = ok.tobytes()
        shared = tg.built_s + (vg.built_s if vg else 0.0) - built0
        if shared and self.deadline is not None:      # a board-wide grid serves the whole batch: not this route's time
            self.deadline += shared
        self.lane_mult = None
        if self.lanes:
            from array import array
            X, Y = tg.xy()
            self.lane_mult = {}
            for l in self.layers:
                m = np.ones(len(X))
                for ln in self.lanes:
                    if ln['layer'] in (None, l):
                        m = np.where(shapely.contains_xy(ln['geom'], X, Y), np.minimum(m, ln['factor']), m)
                self.lane_mult[l] = array('d', m.tobytes())

    def node_xy(self, idx):
        iy, ix = divmod(idx, self.nx)
        return (self.gx0 + ix * self.step, self.gy0 + iy * self.step)

    def nodes_near(self, p, r):
        s = self.step
        ix0, iy0 = (p[0] - self.gx0) / s, (p[1] - self.gy0) / s
        k = int(math.ceil(r / s))
        out = []
        for iy in range(max(0, int(iy0) - k), min(self.ny, int(iy0) + k + 2)):
            for ix in range(max(0, int(ix0) - k), min(self.nx, int(ix0) + k + 2)):
                x, y = self.gx0 + ix * s, self.gy0 + iy * s
                d = math.hypot(x - p[0], y - p[1])
                if d <= r:
                    out.append((d, iy * self.nx + ix, (x, y)))
        out.sort()
        return out

    def connections(self, p, layer, reverse, limit=60, scan=600):
        """Exact octilinear hops between point p and nearby free grid nodes on layer.
        Returns {node_idx: (cost, pts p->node or node->p, dir at the node end)}."""
        free = self.free[layer]
        found = {}
        for d, idx, q in self.nodes_near(p, self.seed_r)[:scan]:
            if not free[idx]:
                continue
            if math.dist(p, q) < EPS:                     # the node is the point itself
                found[idx] = (0.0, [p, p], 8)
                continue
            best = None
            for path in elbows(q, p) if reverse else elbows(p, q):
                path = _dedupe(path)
                if not self.path_ok(layer, path):
                    continue
                length = sum(math.dist(path[i], path[i + 1]) for i in range(len(path) - 1))
                dirs = [dir_index(path[i + 1][0] - path[i][0], path[i + 1][1] - path[i][1]) for i in range(len(path) - 1)]
                turns = sum(turn_steps(dirs[i], dirs[i + 1]) for i in range(len(dirs) - 1))
                if any(turn_steps(dirs[i], dirs[i + 1]) > 2 for i in range(len(dirs) - 1)):
                    continue
                cost = (length * self.layer_cost[layer] if not self.lanes else self.length_cost(layer, path)) + turns * self.t45
                ndir = dirs[0] if reverse else dirs[-1]
                if best is None or cost < best[0]:
                    best = (cost, path, ndir)
            if best:
                found[idx] = best
                if len(found) >= limit:
                    break
        return found

    # -- search ------------------------------------------------------------------------
    def route_leg(self, start, end, start_layers=None, end_layers=None, layers=None):
        """A* from a start to an end (exact points). start/end are a point with its layers, or a list of
        (point, layers) anchors: the copies of a pad, any of which will do. Returns a list of (x, y, layer)
        from one start anchor's point to one end anchor's point, or None. layers: the layers this leg may use
        (P16 per-leg limits; the anchors' layers must already be within it); None = all of the router's."""
        starts = [(start, start_layers)] if start_layers is not None else [a[:2] for a in start]
        ends = [(end, end_layers, {})] if end_layers is not None else [(a[0], a[1], a[2] if len(a) > 2 else {}) for a in end]
        self.last_block = []
        L = len(self.layers)
        for sp, sl in (starts if not self.lanes else ()):   # direct hop? (with lanes, the search weighs it)
            for ep, el, ext in ends:
                for l in sl:
                    if l in el and not ext.get(l):
                        for path in elbows(sp, ep):
                            if self.path_ok(l, path):
                                return [(x, y, l) for x, y in path]
        N, s = self.nx * self.ny, self.step
        hk = self.lane_floor() if self.lanes else 1.0
        self.leg_layers = layers
        lok = None if layers is None else [l in layers for l in self.layers]
        heap, g, parent = [], {}, {}
        epts = [e[0] for e in ends]
        ex, ey = epts[0]

        def h(x, y):
            best = 1e18
            for qx, qy in epts:
                dx, dy = abs(x - qx), abs(y - qy)
                best = min(best, max(dx, dy) + (SQ2 - 1) * min(dx, dy))
            return best * hk if hk != 1.0 else best
        goals = {}
        for ep, el, ext in ends:                        # ext: extra cost of arriving on a layer
            for l in el:
                li = self.layers.index(l)
                for idx, (cost, path, ndir) in self.connections(ep, l, reverse=True).items():
                    cost += ext.get(l, 0.0)
                    if (li, idx) not in goals or cost < goals[(li, idx)][0]:
                        goals[(li, idx)] = (cost, path, ndir)
        self.fail = None
        if not goals:
            self.path_ok(ends[0][1][0], [ends[0][0], ends[0][0]], record=True)
            self.fail = {'reason': 'target_illegal'}
            return None
        cnt = 0
        for sp, sl in starts:
            for l in sl:
                li = self.layers.index(l)
                for idx, (cost, path, ndir) in self.connections(sp, l, reverse=False).items():
                    st = (li * 9 + ndir) * N + idx
                    if cost < g.get(st, 1e18):
                        g[st] = cost
                        parent[st] = ('seed', path, l)
                        x, y = self.node_xy(idx)
                        heapq.heappush(heap, (cost + h(x, y), cnt, st))
                        cnt += 1
        if not heap:
            self.path_ok(starts[0][1][0], [starts[0][0], starts[0][0]], record=True)
            self.fail = {'reason': 'start_illegal'}
            return None
        # Fast refusal (plan 2.3): free space labelled per layer, vias joining layers. If no start node
        # shares a component with a goal node, A* can't succeed: say walled_off now, not after the search.
        comp = self.components()
        sc = {int(comp[(st // N) // 9][st % N]) for st in g} - {-1}
        gcs = {int(comp[li][idx]) for li, idx in goals} - {-1}
        if not sc & gcs:
            self.fail = {'reason': 'walled_off', 'start_comps': sc, 'goal_comps': gcs}
            self.closest = self._closest_in(sc, epts)
            self.expanded = 0
            return None
        free = [self.free[l] for l in self.layers]
        lc = [self.layer_cost[l] for l in self.layers]
        lm = [self.lane_mult[l] for l in self.layers] if self.lane_mult is not None else None
        viaok = self.viaok
        nx, ny = self.nx, self.ny
        closed = set()
        expanded = 0
        best_goal = None
        closest = (1e18, None)
        cap = self.max_expand if self.nodes is None else min(self.max_expand, self.nodes.left())
        self.node_capped = False
        while heap:
            f, _, st = heapq.heappop(heap)
            if st == -1:
                break
            if st in closed:
                continue
            closed.add(st)
            expanded += 1
            if expanded > cap:
                if cap < self.max_expand:
                    self.node_capped = self.nodes.hit = True
                break
            if self.deadline is not None and not expanded & 4095 and time.perf_counter() > self.deadline:
                self.timed_out = True
                break
            gst = g[st]
            idx = st % N
            rest = st // N
            d, li = rest % 9, rest // 9
            iy, ix = divmod(idx, nx)
            x, y = self.gx0 + ix * s, self.gy0 + iy * s
            dist_e = min(math.hypot(x - qx, y - qy) for qx, qy in epts) if len(epts) > 1 else math.hypot(x - ex, y - ey)
            if dist_e < closest[0]:
                closest = (dist_e, (x, y, self.layers[li]))
            gk = (li, idx)
            if gk in goals:
                gc, gpath, gdir = goals[gk]
                if turn_steps(d, gdir) <= 2:
                    tot = gst + gc + turn_steps(d, gdir) * (self.t45 if turn_steps(d, gdir) == 1 else self.t90 / 2)
                    if best_goal is None or tot < best_goal[0]:
                        best_goal = (tot, st, gpath)
                        heapq.heappush(heap, (tot, cnt, -1))
                        cnt += 1
            fl = free[li]
            for nd, (ddx, ddy) in enumerate(DIRS):
                t = turn_steps(d, nd)
                if t > 2:
                    continue
                jx, jy = ix + ddx, iy + ddy
                if jx < 0 or jy < 0 or jx >= nx or jy >= ny:
                    continue
                j = jy * nx + jx
                if not fl[j]:
                    continue
                if lm is None:
                    c = gst + (SQ2 if ddx and ddy else 1.0) * s * lc[li] + (0 if t == 0 else (self.t45 if t == 1 else self.t90))
                else:
                    c = gst + (SQ2 if ddx and ddy else 1.0) * s * lc[li] * lm[li][j] + (0 if t == 0 else (self.t45 if t == 1 else self.t90))
                ns = (li * 9 + nd) * N + j
                if c < g.get(ns, 1e18):
                    g[ns] = c
                    parent[ns] = st
                    if len(epts) == 1:
                        hx, hy = abs(self.gx0 + jx * s - ex), abs(self.gy0 + jy * s - ey)
                        hh = max(hx, hy) + (SQ2 - 1) * min(hx, hy)
                        if hk != 1.0:
                            hh *= hk
                    else:
                        hh = h(self.gx0 + jx * s, self.gy0 + jy * s)
                    heapq.heappush(heap, (c + hh, cnt, ns))
                    cnt += 1
            if viaok is not None and viaok[idx]:
                for lj in range(L):
                    if lj != li and free[lj][idx] and (lok is None or lok[lj]):
                        ns = (lj * 9 + 8) * N + idx
                        c = gst + self.via_cost
                        if c < g.get(ns, 1e18):
                            g[ns] = c
                            parent[ns] = st
                            heapq.heappush(heap, (c + dist_e * 0.9 * hk, cnt, ns))
                            cnt += 1
        self.expanded = expanded
        if self.nodes is not None:
            self.nodes.used += min(expanded, cap)
        if best_goal is None:
            self.fail = {'reason': 'search_exhausted', 'expanded': expanded, 'capped': expanded > cap,
                         'timed_out': bool(getattr(self, 'timed_out', False)), 'node_budget': self.node_capped}
            self.closest = closest
            if closest[1]:
                cx, cy, cl = closest[1]
                tree, items = self.trees[cl]
                if tree is not None:
                    near = sorted(((items[i].geom.distance(Point(cx, cy)), items[i].label) for i in tree.query(Point(cx, cy).buffer(1.0))))
                    self.last_block = [lab for _, lab in near[:4]]
            return None
        _, st, gpath = best_goal
        chain = []
        while True:
            p = parent[st]
            idx = st % N
            li = (st // N) // 9
            chain.append((*self.node_xy(idx), self.layers[li]))
            if isinstance(p, tuple):
                seed_path, seed_layer = p[1], p[2]
                break
            st = p
        chain.reverse()
        out = [(x, y, seed_layer) for x, y in seed_path[:-1]] + chain
        out += [(x, y, chain[-1][2]) for x, y in gpath[1:]]
        return out

    # -- refusal diagnostics ------------------------------------------------------------
    def components(self, layers='leg'):
        """Per layer, the connected-component id of every grid node (-1 = blocked); 8-connected within a
        layer as A* moves, and joined across layers wherever a via fits (viaok). layers: only these layers
        (default: the current leg's limit, leg_layers); the others are all blocked."""
        if layers == 'leg':
            layers = self.leg_layers
        if layers is not None and set(layers) >= set(self.layers):
            layers = None
        if layers is not None:
            key = tuple(l for l in self.layers if l in layers)
            cache = self.__dict__.setdefault('_comp_by_layers', {})
            if key not in cache:
                full, self._comp = getattr(self, '_comp', None), None
                saved = self.free
                self.free = {l: (v if l in key else bytes(len(v))) for l, v in saved.items()}
                try:
                    cache[key] = self.components(None)
                finally:
                    self.free, self._comp = saved, full
            return cache[key]
        if getattr(self, '_comp', None) is not None:
            return self._comp
        planes = [np.frombuffer(self.free[l], dtype=bool).reshape(self.ny, self.nx) for l in self.layers]
        via = None if self.viaok is None else np.frombuffer(self.viaok, dtype=bool)
        self._comp = grid_components(planes, via)
        return self._comp

    def _nodes_xy(self):
        if getattr(self, '_xy', None) is None:
            X, Y = np.meshgrid(self.gx0 + self.step * np.arange(self.nx), self.gy0 + self.step * np.arange(self.ny))
            self._xy = (X.ravel(), Y.ravel())
        return self._xy

    def _closest_in(self, comps, pts):
        """(distance, (x, y, layer)): the node of those components nearest any of pts."""
        X, Y = self._nodes_xy()
        best = (1e18, None)
        for li, c in enumerate(self.components()):
            m = np.isin(c, list(comps))
            if not m.any():
                continue
            d = np.min([np.hypot(X[m] - px, Y[m] - py) for px, py in pts], axis=0)
            k = int(np.argmin(d))
            if d[k] < best[0]:
                best = (float(d[k]), (float(X[m][k]), float(Y[m][k]), self.layers[li]))
        return best

    def wall_blockers(self, comps, limit=8):
        """What walls in the free space of these components: items within a couple of grid steps of its
        boundary nodes. distance = the item's gap to that boundary, less half the track width."""
        comp = self.components()
        X, Y = self._nodes_xy()
        found = {}
        slack = 2 * self.step + getattr(self, 'margin', 0.0)
        reach = self.max_need() + self.w / 2 + slack
        for li, l in enumerate(self.layers):
            mask = np.isin(comp[li], list(comps)).reshape(self.ny, self.nx)
            if not mask.any():
                continue
            rim = mask & ~erode(mask)
            idx = np.flatnonzero(rim.ravel())
            if len(idx) > 400:
                idx = idx[np.linspace(0, len(idx) - 1, 400).astype(int)]
            tree, items = self.trees[l]
            for k in idx:
                pt = Point(float(X[k]), float(Y[k]))
                for i in (tree.query(pt.buffer(reach)) if tree is not None else []):
                    it = items[i]
                    need = self.need(it)
                    gap = it.dist(pt) - self.w / 2
                    if gap < need + slack:
                        key = (id(it), l)
                        if key not in found or gap < found[key][2]:
                            found[key] = (it.label, it, gap, need, l)
                bd = self._boundary.distance(pt) - self.w / 2
                if bd < self.edge + self.b.edge_sag + slack:
                    key = ('edge', l)
                    if key not in found or bd < found[key][2]:
                        found[key] = ('board edge', None, bd, self.edge, l)
        out = sorted(found.values(), key=lambda f: f[2] - f[3])[:limit]
        return [blocker_info(self, f[4], f[:4]) for f in out]

    def near_blockers(self, p, layers, radius, limit=6):
        """Other-net items on `layers` whose gap to p is within `radius` beyond their rule, nearest first."""
        pt = Point(p)
        found = []
        for l in layers:
            tree, items = self.trees.get(l, (None, []))
            for i in (tree.query(pt.buffer(self.max_need() + self.w / 2 + radius)) if tree is not None else []):
                it = items[i]
                need = self.need(it)
                gap = it.dist(pt) - self.w / 2
                if gap < need + radius:
                    found.append((gap - need, blocker_info(self, l, (it.label, it, gap, need))))
        found.sort(key=lambda f: f[0])
        out, seen = [], set()
        for _, bi in found:
            key = (bi.get('uuid') or bi['ref'], bi['layer'])
            if key not in seen:
                seen.add(key)
                out.append(bi)
        return out[:limit]

    def nearest_items(self, p, layers, limit=3):
        """Fallback so a refusal never has an empty blocker list: the nearest other-net items."""
        pt = Point(p)
        cands = []
        for l in layers:
            tree, items = self.trees.get(l, (None, []))
            if tree is None:
                continue
            for i in tree.query(pt.buffer(5.0)):
                it = items[i]
                cands.append((it.dist(pt), l, it))
        cands.sort(key=lambda c: c[0])
        return [blocker_info(self, l, (it.label, it, d - self.w / 2, self.need(it))) for d, l, it in cands[:limit]]

    def vias_tried(self, p, radius=1.0, res=0.2, limit=6):
        """Through-via spots within radius of p that fail, with the item each hits; and how many fit."""
        out, legal = [], 0
        n = int(radius / res)
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                q = (p[0] + i * res, p[1] + j * res)
                if math.dist(q, p) > radius:
                    continue
                bl = self.via_blocks(q)
                if not bl:
                    legal += 1
                    continue
                out.append((math.dist(q, p), {'x': round(q[0], 4), 'y': round(q[1], 4),
                                              'hit': blocker_info(self, 'all', bl[0])}))
        out.sort(key=lambda o: o[0])
        return [o for _, o in out[:limit]], legal

    def allowed(self):
        """What the search was allowed (a refusal's `allowed`)."""
        return {'layers': list(self.layers), 'vias': bool(self.allow_vias), 'via': [self.vd, self.vdr],
                'via_in_pad': self.allow_via_in_pad, 'width': self.w,
                'clearance': f'{self.own[0]} ({self.own[1]}), pairwise'}

    def refusal(self, starts, ends, fail, extra_blockers=()):
        """The refusal object for a leg this router could not route (fail = self.fail of its search)."""
        reason = (fail or {}).get('reason', 'search_exhausted')
        epts = [e[0] for e in ends]
        blockers = []
        if reason == 'walled_off':
            sc, gc = fail['start_comps'], fail['goal_comps']
            X, _ = self._nodes_xy()
            size = lambda cs: sum(int(np.isin(c, list(cs)).sum()) for c in self.components())
            pocket = gc if size(gc) <= size(sc) else sc
            blockers += self.wall_blockers(pocket)
            enclosed = 'target' if pocket is gc else 'start'
        elif reason in ('target_illegal', 'start_illegal'):
            pts = ends if reason == 'target_illegal' else starts
            for a in pts:
                for l in a[1]:
                    blockers += [blocker_info(self, l, bb) for bb in self.seg_blocks(l, a[0], a[0], first=False)]
                blockers += self.near_blockers(a[0], a[1], self.seed_r)
        else:
            c = getattr(self, 'closest', (None, None))[1]
            if c:
                blockers += self.near_blockers(c[:2], [c[2]], 0.5)
            for a in ends:
                blockers += self.near_blockers(a[0], a[1], 0.3)
        for bi in blockers:
            bi.setdefault('found', 'wall' if reason == 'walled_off' else 'near the target' if reason.endswith('illegal')
                          else 'near the closest point or the target')
        for bi in extra_blockers:
            bi.setdefault('found', 'relaxed corridor')
        # planned copper of this batch first (the order case), then what the search met, then the rest
        blockers = sorted(blockers + list(extra_blockers), key=lambda bi: (not bi.get('planned'), bi['found'] == 'relaxed corridor'))
        uniq, seen = [], set()
        for bi in blockers:
            key = (bi.get('uuid') or bi['ref'], bi['layer'])
            if key not in seen:
                seen.add(key)
                uniq.append(bi)
        if not uniq:
            for a in ends:
                uniq += self.nearest_items(a[0], a[1])
        if not uniq:
            uniq = [{'kind': 'unknown', 'ref': 'nothing within 5 mm of the target', 'net': None, 'layer': None,
                     'distance': None, 'clearance': None, 'rule': None}]
        c = getattr(self, 'closest', (None, None))[1]
        out = {'reason': reason, 'blockers': uniq[:12],
               'closest': {'x': round(c[0], 4), 'y': round(c[1], 4), 'layer': c[2]} if c else None,
               'vias_tried': [], 'vias_legal_nearby': None, 'allowed': self.allowed()}
        if reason in ('target_illegal', 'start_illegal'):
            pts = ends if reason == 'target_illegal' else starts
            if pts:
                (x, y), lay = pts[0][0], pts[0][1]
                out['illegal_target'] = {'what': 'to' if reason == 'target_illegal' else 'from', 'index': None,
                                         'x': r4(x), 'y': r4(y), 'layer': lay[0] if len(lay) == 1 else None}
        if reason == 'walled_off':
            out['enclosed'] = enclosed
        if reason == 'search_exhausted' and fail:
            out['expanded'] = fail.get('expanded')
            out['expansion_cap_hit'] = fail.get('capped')
            out['timed_out'] = fail.get('timed_out', False)
            out['budget_s'] = fail.get('budget_s')
            if fail.get('timed_out') and self.deadline is not None:
                out['note'] = 'stopped at the time budget' + (f" ({fail['budget_s']} s)" if fail.get('budget_s') else '')
            elif fail.get('node_budget'):
                out['note'] = f'stopped at the node budget ({self.nodes.limit} nodes)'

        if self.allow_vias:
            tried, legal = [], 0
            for p in epts:
                t, n = self.vias_tried(p)
                tried += t
                legal += n
            out['vias_tried'], out['vias_legal_nearby'] = tried[:6], legal
        return out

    # -- straightening -----------------------------------------------------------------
    def simplify(self, pts):
        """pts: [(x, y, layer)], with a layer change = via at equal x, y. Greedy farthest-first
        octilinear shortcuts within each layer run, exact-checked, no acute corners."""
        runs, cur = [], [pts[0]]
        for p in pts[1:]:
            if p[2] != cur[-1][2]:
                runs.append(cur)
                cur = [(cur[-1][0], cur[-1][1], p[2]), p] if (abs(p[0] - cur[-1][0]) > EPS or abs(p[1] - cur[-1][1]) > EPS) else [p]
            else:
                cur.append(p)
        runs.append(cur)
        out_runs = []
        for run in runs:
            layer = run[0][2]
            P = [(x, y) for x, y, _ in run]
            Q = [P[0]]
            for p in P[1:]:                              # drop duplicates and collinear points
                if math.dist(p, Q[-1]) < EPS:
                    continue
                if len(Q) >= 2:
                    d1 = dir_index(Q[-1][0] - Q[-2][0], Q[-1][1] - Q[-2][1])
                    d2 = dir_index(p[0] - Q[-1][0], p[1] - Q[-1][1])
                    if d1 is not None and d1 == d2:
                        Q[-1] = p
                        continue
                Q.append(p)
            res, i, prev_dir = [Q[0]], 0, None
            while i < len(Q) - 1:
                done = False
                for j in range(len(Q) - 1, i, -1):
                    nxt_dir = dir_index(Q[j + 1][0] - Q[j][0], Q[j + 1][1] - Q[j][1]) if j + 1 < len(Q) else None
                    for path in elbows(Q[i], Q[j]):
                        dirs = [dir_index(path[k + 1][0] - path[k][0], path[k + 1][1] - path[k][1]) for k in range(len(path) - 1)]
                        if any(dd is None for dd in dirs):
                            continue
                        seq = [prev_dir] + dirs + [nxt_dir]
                        if any(turn_steps(seq[k], seq[k + 1]) > 2 for k in range(len(seq) - 1)):
                            continue
                        if self.path_ok(layer, path) and (not self.lanes or self.length_cost(layer, path) <=
                                                          self.length_cost(layer, Q[i:j + 1]) + 1e-9):
                            res.extend(path[1:])
                            prev_dir, i, done = dirs[-1], j, True
                            break
                    if done:
                        break
                if not done:                              # keep the original hop
                    res.append(Q[i + 1])
                    prev_dir = dir_index(Q[i + 1][0] - Q[i][0], Q[i + 1][1] - Q[i][1])
                    i += 1
            out_runs.append((layer, res))
        return out_runs


# ----------------------------------------------------------------------------- legalizing a relaxed path
# A uniform grid can't put a node in a slot exactly one track wide, which is what KiCad's router leaves
# when one net of a bus is stripped (eval/diagnosis/missed_paths.md). So, when the strict search fails or
# needs a via, a relaxed router (copper clearances reduced by about half a grid step) finds the corridor,
# and legalize() slides each segment of that path sideways into its exact slot against the true rules.
def _line(p, q):
    L = math.dist(p, q)
    u = ((q[0] - p[0]) / L, (q[1] - p[1]) / L)
    return (u, -u[1] * p[0] + u[0] * p[1])          # direction u, offset c along the normal n = (-uy, ux)


def _meet(l1, l2):
    (u1, c1), (u2, c2) = l1, l2
    n1, n2 = (-u1[1], u1[0]), (-u2[1], u2[0])
    det = n1[0] * n2[1] - n1[1] * n2[0]
    if abs(det) < 1e-9:
        return None
    return ((c1 * n2[1] - c2 * n1[1]) / det, (n1[0] * c2 - n2[0] * c1) / det)


def _proj(l, p):
    (ux, uy), c = l
    t = ux * p[0] + uy * p[1]
    return (t * ux - c * uy, t * uy + c * ux)


def _through(u, p):
    return (u, -u[1] * p[0] + u[0] * p[1])


def _merge_collinear(pts):
    pts = _dedupe([tuple(p) for p in pts])
    out = [pts[0]]
    for p in pts[1:]:
        if len(out) >= 2:
            d1 = dir_index(out[-1][0] - out[-2][0], out[-1][1] - out[-2][1])
            d2 = dir_index(p[0] - out[-1][0], p[1] - out[-1][1])
            if d1 is not None and d1 == d2:
                out[-1] = p
                continue
        out.append(p)
    return out


def _inside(region, p, layer):
    """p lies inside the copper of region (a pad Item) on layer."""
    if region is None or layer not in region.layers:
        return False
    if region.core is not None:
        return region.core.distance(Point(p)) < region.rad - 1e-6
    return region.geom.contains(Point(p))


def _push_for(rt, layer, a, b, k_line):
    """Signed offset change that moves line k_line (through a->b) clear of its worst violation, or None."""
    bl = rt.seg_blocks(layer, a, b, first=False)
    if not bl:
        return 0.0
    lab, it, gap, need = max(bl, key=lambda x: x[3] - x[2])
    seg = LineString([a, b]) if math.dist(a, b) > 0 else Point(a)
    if it is not None:
        other = it.core if it.core is not None else it.geom
    elif lab == 'board edge':
        other = rt._boundary
    else:
        return None                                   # keepouts, holes: no push, the caller gives up
    from shapely.ops import nearest_points
    pa, pb = nearest_points(seg, other)
    (ux, uy), _ = k_line
    side = (-uy) * (pa.x - pb.x) + ux * (pa.y - pb.y)
    if abs(side) < 1e-12:                             # touching: push away from the item's centre
        cen = other.centroid
        side = (-uy) * (seg.centroid.x - cen.x) + ux * (seg.centroid.y - cen.y)
    if lab == 'board edge':
        side = -side                                  # move away from the edge, towards the board
    deficit = need - gap + 2e-6
    return deficit if side >= 0 else -deficit


def _legalize_run(rt, layer, pts, start, end, budget, rounds=40):
    """Slide the segments of one same-layer run into legal positions. start/end = (point, region): region
    a pad Item the end may move within, or None for a fixed point (via, waypoint). A fixed end whose line
    must move gets a 45-degree stub. Returns the new point list, or None."""
    pts = _merge_collinear(pts)
    if len(pts) < 2:
        return pts
    lines = [_line(pts[k], pts[k + 1]) for k in range(len(pts) - 1)]
    moved = [0.0] * len(lines)
    (A, ra), (B, rb) = start, end

    def build(ls):
        P = []
        if ra is not None and _inside(ra, _proj(ls[0], A), layer):
            P.append(_proj(ls[0], A))
        elif abs(math.dist(_proj(ls[0], A), A)) < 1e-7:
            P.append(A)
        else:
            return None
        for k in range(len(ls) - 1):
            c = _meet(ls[k], ls[k + 1])
            if c is None:
                return None
            P.append(c)
        if rb is not None and _inside(rb, _proj(ls[-1], B), layer):
            P.append(_proj(ls[-1], B))
        elif abs(math.dist(_proj(ls[-1], B), B)) < 1e-7:
            P.append(B)
        else:
            return None
        for k in range(len(ls)):                      # no segment may flip
            (ux, uy), _ = ls[k]
            if (P[k + 1][0] - P[k][0]) * ux + (P[k + 1][1] - P[k][1]) * uy < -1e-9:
                return None
        return P

    def stub_start(ls, mv, side):
        u, _ = ls[0]
        n = (-u[1], u[0])
        su = ((u[0] + side * n[0]) / SQ2, (u[1] + side * n[1]) / SQ2)
        return [_through(su, A)] + ls, [0.0] + mv

    def stub_end(ls, mv, side):
        u, _ = ls[-1]
        n = (-u[1], u[0])
        su = ((u[0] - side * n[0]) / SQ2, (u[1] - side * n[1]) / SQ2)
        return ls + [_through(su, B)], mv + [0.0]

    # a fixed end that is off its line (a moved via): put the line through it, or add a stub
    if build(lines) is None:
        for k_end, P_end, reg in ((0, A, ra), (len(lines) - 1, B, rb)):
            if reg is None or not _inside(reg, _proj(lines[k_end], P_end), layer):
                lines[k_end] = _through(lines[k_end][0], P_end)
    def deficit(P):
        tot = 0.0
        for k in range(len(P) - 1):
            for _, _, gap, need in rt.seg_blocks(layer, P[k], P[k + 1], first=False):
                tot += max(need - gap, 0.0) + 1e-9
        return tot

    def pushed(ls, mv, j, push):
        u, c = ls[j]
        trial, tm = list(ls), list(mv)
        trial[j], tm[j] = (u, c + push), tm[j] + push
        if abs(tm[j]) > budget:
            return None
        if build(trial) is None:                      # the end can't follow: add a stub at that end
            side = 1 if push > 0 else -1
            if j == 0:
                trial, tm = stub_start(trial, tm, side)
            if j == len(ls) - 1:
                trial, tm = stub_end(trial, tm, side)
            if build(trial) is None:
                return None
        return trial, tm

    P = build(lines)
    if P is None:
        return None
    score = deficit(P)
    for _ in range(rounds):
        if score == 0.0:
            return _merge_collinear(P)
        bad = [k for k in range(len(lines)) if rt.seg_blocks(layer, P[k], P[k + 1])]
        best = None
        for k in bad:                                 # the violating segment, or a neighbour, may need to move
            for j in (k, k - 1, k + 1):
                if not 0 <= j < len(lines):
                    continue
                push = _push_for(rt, layer, P[k], P[k + 1], lines[j]) if j == k else None
                if j != k:                            # push the neighbour away from the same blocker
                    lab, it, gap, need = max(rt.seg_blocks(layer, P[k], P[k + 1], first=False), key=lambda x: x[3] - x[2])
                    push = _push_for_item(rt, lines[j], P[j], P[j + 1], it, lab, need - gap) if it is not None else None
                if not push:
                    continue
                t = pushed(lines, moved, j, push)
                if t is None:
                    continue
                Pt = build(t[0])
                sc = deficit(Pt)
                if sc < score - 1e-9 and (best is None or sc < best[0]):
                    best = (sc, t, Pt)
            if best is not None:
                break
        if best is None:
            return None
        score, (lines, moved), P = best
    return None


def _push_for_item(rt, line, a, b, it, lab, deficit):
    """Offset change that moves `line` (through a->b) away from item it by `deficit`."""
    seg = LineString([a, b]) if math.dist(a, b) > 0 else Point(a)
    other = it.core if it.core is not None else it.geom
    from shapely.ops import nearest_points
    pa, pb = nearest_points(seg, other)
    (ux, uy), _ = line
    side = (-uy) * (pa.x - pb.x) + ux * (pa.y - pb.y)
    if abs(side) < 1e-12:
        return None
    d = deficit + 2e-6
    return d if side > 0 else -d


def _relocate_via(rt, p, radius, res=0.01):
    """Nearest legal through-via spot to p within radius (p itself if legal), or None."""
    if rt.via_ok(p):
        return p
    n = int(radius / res)
    cands = sorted(((i * res) ** 2 + (j * res) ** 2, i, j) for i in range(-n, n + 1) for j in range(-n, n + 1)
                   if (i * res) ** 2 + (j * res) ** 2 <= radius * radius)
    for _, i, j in cands:
        q = (p[0] + i * res, p[1] + j * res)
        if rt.via_ok(q):
            return q
    return None


def legalize(rt, runs, start_region, end_region, budget):
    """runs (from Router.simplify of a relaxed path) -> runs legal against rt's true rules, or None.
    Vias first move to the nearest legal spot; then each run is slid into its slots."""
    runs = [(l, [tuple(p) for p in pts]) for l, pts in runs]
    vias = []
    for k in range(len(runs) - 1):
        v = _relocate_via(rt, runs[k][1][-1], 2 * budget + rt.vd / 2)
        if v is None:
            return None
        vias.append(v)
    out = []
    for k, (layer, pts) in enumerate(runs):
        a = (pts[0], start_region) if k == 0 else (vias[k - 1], None)
        b = (pts[-1], end_region) if k == len(runs) - 1 else (vias[k], None)
        new = _legalize_run(rt, layer, pts, a, b, budget)        # lines keep the relaxed path's directions
        if new is None:
            return None
        out.append((layer, new))
    return out


# ----------------------------------------------------------------------------- geometry hygiene (B8)
def _merge_keep(pts, keep):
    """_merge_collinear, but points in `keep` (waypoints) stay as vertices."""
    pts = _dedupe([tuple(p) for p in pts])
    out = [pts[0]]
    for p in pts[1:]:
        if len(out) >= 2 and out[-1] not in keep:
            d1 = dir_index(out[-1][0] - out[-2][0], out[-1][1] - out[-2][1])
            d2 = dir_index(p[0] - out[-1][0], p[1] - out[-1][1])
            if d1 is not None and d1 == d2:
                out[-1] = p
                continue
        out.append(p)
    return out


def _shape_ok(rt, layer, pts, changed):
    """Octilinear, no turn sharper than 90 degrees, and the changed segments pass the exact check."""
    dirs = [dir_index(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1)]
    if any(d is None for d in dirs) or any(turn_steps(dirs[i], dirs[i + 1]) > 2 for i in range(len(dirs) - 1)):
        return False
    return all(rt.seg_ok(layer, pts[i], pts[i + 1]) for i in changed if 0 <= i < len(pts) - 1)


def _drop_short(rt, layer, pts, i, keep):
    """Remove short segment i (pts[i] -> pts[i+1]) without moving a kept point: meet the neighbouring
    lines, or join around it with an elbow. Returns new points or None."""
    n = len(pts)
    opts = []
    if 0 < i and i + 2 < n and pts[i] not in keep and pts[i + 1] not in keep:
        x = _meet(_line(pts[i - 1], pts[i]), _line(pts[i + 1], pts[i + 2]))
        if x is not None:
            opts.append((pts[:i] + [x] + pts[i + 2:], [i - 1, i]))
    if i + 2 < n and pts[i + 1] not in keep:
        for el in elbows(pts[i], pts[i + 2]):
            new = pts[:i + 1] + list(el[1:-1]) + pts[i + 2:]
            opts.append((new, list(range(i, i + len(el) - 1))))
    if i >= 1 and pts[i] not in keep:
        for el in elbows(pts[i - 1], pts[i + 1]):
            new = pts[:i] + list(el[1:-1]) + pts[i + 1:]
            opts.append((new, list(range(i - 1, i - 1 + len(el) - 1))))
    # a jog between two parallel runs (A6): move the run after it onto the line before it, or the run before it onto
    # the line after it, meeting the next line along
    if 0 < i and i + 3 < n and not {pts[i], pts[i + 1], pts[i + 2]} & keep:
        x = _meet(_line(pts[i - 1], pts[i]), _line(pts[i + 2], pts[i + 3]))
        if x is not None:
            opts.append((pts[:i] + [(r4(x[0]), r4(x[1]))] + pts[i + 3:], [i - 1, i]))
    if 1 < i and i + 2 < n and not {pts[i - 1], pts[i], pts[i + 1]} & keep:
        x = _meet(_line(pts[i - 2], pts[i - 1]), _line(pts[i + 1], pts[i + 2]))
        if x is not None:
            opts.append((pts[:i - 1] + [(r4(x[0]), r4(x[1]))] + pts[i + 2:], [i - 2, i - 1]))
    # an unavoidable jog (two necks offset by less than a track width): widen it to a track width, moving the run
    # after it (or before it) further over, as far as its clearances allow (A6)
    d = [dir_index(pts[j + 1][0] - pts[j][0], pts[j + 1][1] - pts[j][1]) for j in range(n - 1)]
    if 0 < i and i + 1 < n - 1 and d[i - 1] is not None and d[i - 1] == d[i + 1] and d[i] != d[i - 1]:
        L = math.dist(pts[i], pts[i + 1])
        j = ((pts[i + 1][0] - pts[i][0]) / L, (pts[i + 1][1] - pts[i][1]) / L)
        want = rt.w + 1e-4
        if i + 3 < n and not {pts[i + 1], pts[i + 2]} & keep:          # move the run after the jog
            b = (r4(pts[i][0] + j[0] * want), r4(pts[i][1] + j[1] * want))
            line = _through(_line(pts[i + 1], pts[i + 2])[0], b)
            c = _meet(line, _line(pts[i + 2], pts[i + 3]))
            if c is not None:
                opts.append((pts[:i + 1] + [b, (r4(c[0]), r4(c[1]))] + pts[i + 3:], [i, i + 1, i + 2]))
        if i > 1 and not {pts[i - 1], pts[i]} & keep:                  # move the run before it
            a = (r4(pts[i + 1][0] - j[0] * want), r4(pts[i + 1][1] - j[1] * want))
            line = _through(_line(pts[i - 1], pts[i])[0], a)
            c = _meet(_line(pts[i - 2], pts[i - 1]), line)
            if c is not None:
                opts.append((pts[:i - 1] + [(r4(c[0]), r4(c[1])), a] + pts[i + 1:], [i - 2, i - 1, i]))
    for new, changed in opts:
        new = _dedupe(new)
        if len(new) >= 2 and _shape_ok(rt, layer, new, changed) and \
                sum(math.dist(new[q], new[q + 1]) < rt.w - 1e-9 for q in range(len(new) - 1)) < \
                sum(math.dist(pts[q], pts[q + 1]) < rt.w - 1e-9 for q in range(n - 1)):
            return new
    return None


def _shorts(rt, pts, k, last, start_pad, end_pad):
    """Indices of the segments of run k shorter than the track width, except the one that reaches a pad."""
    return [i for i in range(len(pts) - 1) if math.dist(pts[i], pts[i + 1]) < rt.w - 1e-9
            and not (k == 0 and i == 0 and start_pad is not None)
            and not (k == last and i == len(pts) - 2 and end_pad is not None)]


def _tidy_run(rt, k, last, layer, pts, keep, start_pad, end_pad):
    pts = _merge_keep(pts, keep)
    if k == 0 and start_pad is not None:
        while len(pts) > 2 and pts[0] not in keep and _inside(start_pad, pts[1], layer):
            pts = pts[1:]
    if k == last and end_pad is not None:
        while len(pts) > 2 and pts[-1] not in keep and _inside(end_pad, pts[-2], layer):
            pts = pts[:-1]
    for _ in range(4 * len(pts) + 4):
        new = None
        for i in _shorts(rt, pts, k, last, start_pad, end_pad):
            new = _drop_short(rt, layer, pts, i, keep | {pts[0], pts[-1]})
            if new is not None:
                break
        if new is None:
            break
        pts = _merge_keep(new, keep)
    return pts


def _same_dir(p, q, r, s):
    """Segment p->q points the same way as r->s."""
    return math.dist(p, q) > 1e-9 and dir_index(q[0] - p[0], q[1] - p[1]) == dir_index(s[0] - r[0], s[1] - r[1])


def _slide_via(rt, runs, keep, start_pad, end_pad):
    """A short segment next to a via (A6, Phase 2 close): move the via to where the lines on either side of the
    short segment(s) meet, dropping them; the via must fit there and keep its distance from the route's other
    vias. Returns new runs for the first slide that leaves fewer short segments, else None."""
    last = len(runs) - 1
    vias = [r[1][-1] for r in runs[:-1]]
    for k in range(last):
        (la, a), (lb, b) = runs[k], runs[k + 1]
        v = a[-1]
        before = len(_shorts(rt, a, k, last, start_pad, end_pad)) + len(_shorts(rt, b, k + 1, last, start_pad, end_pad))
        if v in keep or not before:
            continue
        for sa, sb in ((0, 1), (1, 0), (1, 1), (2, 0), (0, 2), (2, 1), (1, 2), (3, 0), (0, 3)):
            if len(a) < 2 + sa or len(b) < 2 + sb:
                continue
            gone = a[len(a) - 1 - sa:-1] + b[1:sb + 1]
            if any(q in keep for q in gone):
                continue
            p0, p1, q0, q1 = a[-2 - sa], a[-1 - sa], b[sb], b[sb + 1]
            x = _meet(_line(p0, p1), _line(q0, q1))
            if x is None:
                continue
            x = (r4(x[0]), r4(x[1]))
            if not (_same_dir(p0, x, p0, p1) and _same_dir(x, q1, q0, q1)):
                continue
            na, nb = a[:len(a) - 1 - sa] + [x], [x] + b[sb + 1:]
            if not (_shape_ok(rt, la, na, [len(na) - 2]) and _shape_ok(rt, lb, nb, [0]) and rt.via_ok(x)):
                continue
            if any(j != k and math.dist(x, o) < rt.vd + rt.clr for j, o in enumerate(vias)):
                continue
            if len(_shorts(rt, na, k, last, start_pad, end_pad)) + len(_shorts(rt, nb, k + 1, last, start_pad,
                                                                                end_pad)) >= before:
                continue
            return runs[:k] + [(la, na), (lb, nb)] + runs[k + 2:]
    return None


DIRS8 = [(math.cos(k * math.pi / 4), math.sin(k * math.pi / 4)) for k in range(8)]


def _land(rt, pts, layer, pad, keep):
    """A short segment just before a pad end (A6): from the start of the first such segment, run straight into
    the pad instead, ending where the pad's anchor projects onto that line inside the pad. pts ends on the pad.
    Returns new points or None."""
    shorts = [i for i in range(len(pts) - 2) if math.dist(pts[i], pts[i + 1]) < rt.w - 1e-9]
    if pad is None or layer not in pad.layers or not shorts or any(q in keep for q in pts[shorts[0] + 1:-1]):
        return None
    i = shorts[0]
    p, e = pts[i], pts[-1]
    best = None
    for u in DIRS8:
        t = (e[0] - p[0]) * u[0] + (e[1] - p[1]) * u[1]
        if t < rt.w:
            continue
        q = (r4(p[0] + t * u[0]), r4(p[1] + t * u[1]))
        if not _inside(pad, q, layer):
            continue
        new = pts[:i + 1] + [q]
        if _shape_ok(rt, layer, new, [len(new) - 2]) and (best is None or math.dist(q, e) < math.dist(best[-1], e)):
            best = new
    return best


def tidy(rt, runs, keep, start_pad, end_pad):
    """Plan hygiene (P9, contract 4.14): no collinear consecutive segments; no pad-entry jog (a first or last corner
    that is already inside its pad becomes the track's end); no segment shorter than the track width unless it
    is the one that reaches a pad. Waypoints (keep) and pad ends don't move. A short segment that can't go by
    meeting its neighbours goes by moving a via (to where the lines beside it meet) or by running straight into
    the end pad (A6). A short segment to a point target (not a pad) can stay: the end is fixed and no via can
    sit at it."""
    last = len(runs) - 1
    out = [(layer, _tidy_run(rt, k, last, layer, pts, keep, start_pad, end_pad)) for k, (layer, pts) in enumerate(runs)]
    for _ in range(2 * len(out) + 2):
        new = _slide_via(rt, out, keep, start_pad, end_pad)
        if new is None:
            break
        out = [(layer, _tidy_run(rt, k, last, layer, pts, keep, start_pad, end_pad)) for k, (layer, pts) in enumerate(new)]
    for k, pad, flip in ((last, end_pad, False), (0, start_pad, True)):
        layer, pts = out[k]
        seq = pts[::-1] if flip else pts
        landed = _land(rt, seq, layer, pad, keep)
        if landed is not None:
            landed = _merge_keep(landed, keep)
            out[k] = (layer, landed[::-1] if flip else landed)
    return out


def _tee_trunk(board, net, layer, e, p, w):
    """The straight same-net track that point e lies on (mid-copper) and that p also touches, or None. Pads and
    vias of the net at e mean the end is not a tee onto a track."""
    pe, pp = Point(e), Point(p)
    best = None
    for it in board.items:
        if it.net != net or layer not in it.layers or it.core is None:
            continue
        if it.kind in ('pad', 'via'):
            if it.dist(pe) <= 0:
                return None
            continue
        if it.kind != 'track' or it.core.geom_type != 'LineString' or len(it.core.coords) != 2:
            continue
        if it.core.distance(pe) <= 1e-4 and it.core.distance(pp) <= it.rad + w / 2 and (best is None or it.rad > best.rad):
            best = it
    return best


def land_on_tracks(rt, board, net, runs, keep, start_pad, end_pad):
    """A route end that tees onto a track through a segment so short that both its ends touch the trunk: KiCad
    then counts the trunk for one end only, picked by which is nearer the trunk's own end, and about half of such
    segments are reported as track_dangling though they connect. Run the segment before it straight on to the
    trunk's centreline instead (same direction, so still octilinear), or, if that line never meets the trunk,
    end where it already stands inside the trunk's copper."""
    out = list(runs)
    last = len(out) - 1
    for k, pad, flip in ((last, end_pad, False), (0, start_pad, True)):
        layer, pts = out[k]
        seq = pts[::-1] if flip else pts
        if pad is not None or len(seq) < 3 or seq[-2] in keep:
            continue
        e, p, n = seq[-1], seq[-2], seq[-3]
        t = _tee_trunk(board, net, layer, e, p, rt.w)
        if t is None:
            continue
        (ax, ay), (bx, by) = t.core.coords
        ux, uy = p[0] - n[0], p[1] - n[1]
        d = math.hypot(ux, uy)
        ux, uy = ux / d, uy / d
        den = ux * (by - ay) - uy * (bx - ax)
        new = None
        if abs(den) > 1e-9:                               # where n -> p, carried on, crosses the centreline
            s_ = ((ax - p[0]) * (by - ay) - (ay - p[1]) * (bx - ax)) / den
            q = (r4(p[0] + s_ * ux), r4(p[1] + s_ * uy))
            if -d + rt.w < s_ <= 2 * (t.rad + rt.w) and t.core.distance(Point(q)) <= 1e-4:
                new = seq[:-2] + [q]
        if new is None and t.core.distance(Point(p)) <= t.rad - rt.w / 4:
            new = seq[:-1]                                # p is well inside the trunk's copper already
        if new is not None and _shape_ok(rt, layer, new, [len(new) - 2]):
            out[k] = (layer, new[::-1] if flip else new)
    return out


def route_cost(rt, runs):
    """The router's own cost of a finished route: length x layer cost, turns, vias."""
    cost = 0.0
    for layer, pts in runs:
        dirs = [dir_index(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1)]
        if rt.lanes:                                     # lane copper costs (1 - strength) per mm
            cost += rt.length_cost(layer, pts)
        else:
            cost += sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1)) * rt.layer_cost.get(layer, 1.0)
        for i in range(len(dirs) - 1):
            t = turn_steps(dirs[i], dirs[i + 1])
            cost += 0 if t == 0 else (rt.t45 if t == 1 else rt.t90)
    return cost + rt.via_cost * (len(runs) - 1)


def runs_legal(rt, runs):
    octi = all(dir_index(p[i + 1][0] - p[i][0], p[i + 1][1] - p[i][1]) is not None
               for _, p in runs for i in range(len(p) - 1))
    joined = all(math.dist(runs[k][1][-1], runs[k + 1][1][0]) < 1e-7 for k in range(len(runs) - 1))
    return octi and joined and all(rt.path_ok(l, p) for l, p in runs) and all(rt.via_ok(p[-1]) for _, p in runs[:-1])


# ----------------------------------------------------------------------------- plan assembly
def r4(v):
    """Plan coordinates: KiCad's own resolution, 1 nm."""
    return round(v + 0.0, 6)


def blocker_info(rt, layer, b):
    """A refusal's blocker entry from a seg_blocks / via_blocks tuple."""
    lab, it, gap, need = b
    d = {'kind': it.kind if it is not None else lab, 'ref': lab, 'net': None, 'layer': layer,
         'distance': round(gap, 4), 'clearance': round(need, 4),
         'rule': rt.rule(it)[1] if it is not None else ('board edge clearance' if lab == 'board edge' else
                                                         'hole clearance' if 'hole' in lab or 'NPTH' in lab else lab)}
    if it is not None:
        d['net'] = None if str(it.net).startswith('<') else it.net
        if it.uuid:
            d['uuid'] = it.uuid
        if it.kind == 'pad':
            d['ref'] = rt.b.pad_name(it)
        if it.route is not None or str(it.label).startswith('planned'):
            d['planned'], d['route'] = True, it.route
    return d


def resolve_ends(board, spec):
    """(net, start target, end target) with every anchor's layers known; raises SystemExit if not."""
    ts, te = board.target(spec['from']), board.target(spec['to'])
    net = spec.get('net') or ts['net'] or te['net']
    if not net:
        nets = {it.net for t in (ts, te) for p, _, _ in t['anchors'] for it in board.items
                if it.kind in ('pad', 'track', 'via') and it.dist(Point(p)) <= 1e-6}
        if len(nets) != 1:
            raise SystemExit('octiroute: give --net when neither end is a pad'
                             + (f' (copper of {sorted(nets)} under the points)' if nets else ''))
        net = nets.pop()
    if ts['net'] and te['net'] and ts['net'] != te['net']:
        raise SystemExit(f"octiroute: {ts['label']} is on {ts['net']} but {te['label']} is on {te['net']}")
    for t in (ts, te):
        if t['net'] and t['net'] != net:
            raise SystemExit(f"octiroute: {t['label']} is on {t['net']}, not {net}")
        for k, (p, lay, it) in enumerate(t['anchors']):
            if lay is None:                             # x,y with no layer: the copper of the net under it
                lay = board.copper_under(p, net)
                if not lay:
                    raise SystemExit(f"octiroute: no {net} copper under {t['label']}; give its layer as x,y,LAYER")
                t['anchors'][k] = (p, lay, it)
    return net, ts, te


SCHEMA_VERSION = 2
VIA_FREE_NODES = 400_000          # the via-free attempt's own node budget in node_budget mode
# Every route object has exactly these keys, in this order, whatever its status (B7). Defaults for a
# route that has no copper: empty lists, zeros, None.
ROUTE_KEYS = {'schema_version': SCHEMA_VERSION, 'name': None, 'net': None, 'from': None, 'to': None,
              'from_pad': None, 'to_pad': None, 'status': None, 'error': None, 'width': None, 'via': None,
              'layers': [], 'tracks': [], 'vias': [], 'segments': 0, 'via_count': 0, 'length_mm': 0, 'cost': 0,
              'problems': [], 'refusal': None, 'via_free': None, 'search': [], 'seconds': 0.0,
              'model': None, 'konnect_calls': [], 'lanes': []}


# One refusal schema (contract 3.4): every refusal has exactly these keys, whatever its reason. One run
# crashed summary() on a target_illegal refusal that had no 'closest'.
REFUSAL_KEYS = {'reason': None, 'leg': None, 'illegal_target': None, 'closest': None, 'enclosed': None,
                'blockers': [], 'vias_tried': [], 'vias_legal_nearby': None, 'allowed': None, 'timed_out': False,
                'budget_s': None, 'expanded': None, 'expansion_cap_hit': False, 'note': None}
BLOCKER_KEYS = {'kind': 'unknown', 'ref': None, 'net': None, 'layer': None, 'uuid': None, 'distance': None,
                'clearance': None, 'rule': None, 'planned': False, 'route': None, 'found': None}


def full_blocker(bi):
    return {k: bi.get(k, v) for k, v in BLOCKER_KEYS.items()}


def full_refusal(ref):
    """A refusal with every key of REFUSAL_KEYS, in that order (blockers and vias_tried hits too)."""
    out = {k: ref.get(k, json.loads(json.dumps(v))) for k, v in REFUSAL_KEYS.items()}
    out['timed_out'] = bool(out['timed_out'])
    out['expansion_cap_hit'] = bool(out['expansion_cap_hit'])
    out['blockers'] = [full_blocker(b) for b in out['blockers'] or []]
    out['vias_tried'] = [dict(v, hit=full_blocker(v['hit'])) if v.get('hit') else v for v in out['vias_tried'] or []]
    return out


def waypoint(wp):
    """A waypoint as (point, layer or None, layers_after or None): [x, y], [x, y, LAYER] or
    {x, y, layer?, layers_after?}."""
    if isinstance(wp, dict):
        after = wp.get('layers_after')
        return (float(wp['x']), float(wp['y'])), wp.get('layer'), (list(after) if after is not None else None)
    return (float(wp[0]), float(wp[1])), (wp[2] if len(wp) > 2 else None), None


LANE_MIN_FACTOR = 0.05          # strength 1 would make lane copper free; it is treated as 0.95


def parse_lanes(raw, board, default_half):
    """Lanes (P16) as given -> [{path, layer, half_width, strength, geom, factor}]. A lane is a soft corridor
    around `path` (two or more points), `half_width` each side (default: track width + clearance, about one
    track pitch), on `layer` or every layer. Inside it, a mm of track costs (1 - strength) x normal."""
    out = []
    for i, ln in enumerate(raw or []):
        if not isinstance(ln, dict) or 'path' not in ln:
            raise SystemExit(f'octiroute: lane {i}: give {{path: [[x, y], ...], layer?, half_width?, strength?}}')
        try:
            path = [(float(p[0]), float(p[1])) for p in ln['path']]
        except (TypeError, ValueError, IndexError, KeyError):
            raise SystemExit(f'octiroute: lane {i}: path must be a list of [x, y] points')
        if len(path) < 2 or LineString(path).length <= 0:
            raise SystemExit(f'octiroute: lane {i}: path needs two or more distinct points')
        layer = ln.get('layer')
        if layer is not None and layer not in board.copper:
            raise SystemExit(f'octiroute: lane {i}: {layer} is not a copper layer of this board')
        half = float(ln.get('half_width', default_half))
        strength = float(ln.get('strength', 0.5))
        if half <= 0:
            raise SystemExit(f'octiroute: lane {i}: half_width must be > 0')
        if not 0 <= strength <= 1:
            raise SystemExit(f'octiroute: lane {i}: strength runs 0 to 1')
        out.append({'path': [[r4(x), r4(y)] for x, y in path], 'layer': layer, 'half_width': r4(half),
                    'strength': strength, 'geom': LineString(path).buffer(half, 16),
                    'factor': max(1.0 - strength, LANE_MIN_FACTOR)})
    return out


def lane_report(lanes, tracks):
    """Per lane: the route's track length inside the corridor (inside_mm), the lane's centreline length
    (lane_mm), how much of that centreline the route follows, i.e. runs within half_width of (followed_mm), and
    whether it left the lane (left)."""
    out = []
    for ln in lanes:
        mine = [t for t in tracks if ln['layer'] in (None, t['layer'])]
        lines = [LineString([(t['x1'], t['y1']), (t['x2'], t['y2'])]) for t in mine
                 if math.hypot(t['x2'] - t['x1'], t['y2'] - t['y1']) > 0]
        inside = sum(g.intersection(ln['geom']).length for g in lines)
        centre = LineString(ln['path'])
        reach = unary_union([g.buffer(ln['half_width'] + 1e-6, 8) for g in lines]) if lines else None
        followed = centre.intersection(reach).length if reach is not None else 0.0
        # Left the lane: a stretch of the centreline the route doesn't run along, inside the lane longer than an
        # octilinear corner cut (2 x half_width), or at an end longer than turning off towards a pad needs
        # (2 x half_width + 0.5 mm). Never entered it: left.
        gaps = centre.difference(reach) if reach is not None else centre
        gaps = [g for g in getattr(gaps, 'geoms', [gaps]) if not g.is_empty and g.length > 1e-3]
        a, b = Point(centre.coords[0]), Point(centre.coords[-1])
        cut, end_ok = 2 * ln['half_width'], 2 * ln['half_width'] + 0.5
        left = followed <= 1e-3 or any(g.length > (end_ok if (g.distance(a) < 1e-6 or g.distance(b) < 1e-6) else cut)
                                       for g in gaps)
        out.append({'path': ln['path'], 'layer': ln['layer'], 'half_width': ln['half_width'],
                    'strength': ln['strength'], 'inside_mm': round(inside, 3), 'lane_mm': round(centre.length, 3),
                    'followed_mm': round(followed, 3), 'left': left})
    return out


def route_one(board, spec, defaults, args):
    """Plan one connection. Returns (route object, Router or None). Never raises on bad input: the route
    comes back with status 'error' and the message in 'error'."""
    t0 = time.perf_counter()
    try:
        res, rt = _route_one(board, spec, defaults, args)
    except SystemExit as e:
        msg = str(e)
        res, rt = {'status': 'error', 'error': msg[len('octiroute: '):] if msg.startswith('octiroute: ') else msg,
                   'name': spec.get('name') or f"{spec.get('from')} -> {spec.get('to')}", 'net': spec.get('net'),
                   'from': spec.get('from'), 'to': spec.get('to')}, None
    out = {k: res.get(k, json.loads(json.dumps(v))) for k, v in ROUTE_KEYS.items()}
    if not out['lanes'] and spec.get('lanes', defaults.get('lanes')) and rt is not None:
        try:                                   # a refusal still reports its lanes, with nothing inside them
            out['lanes'] = lane_report(parse_lanes(spec.get('lanes', defaults.get('lanes')), board, rt.w + rt.clr), [])
        except SystemExit:
            pass
    if out['refusal'] is not None:
        out['refusal'] = full_refusal(out['refusal'])
    note = board.via_size_problem(*out['via']) if out.get('via') and spec.get('vias', defaults.get('vias', True)) \
        and len(spec.get('layers', defaults.get('layers', board.copper))) > 1 else None
    if note:                                      # _route_one routed without vias: the route says why
        note = f'vias not used: {note}; give a via size the board allows'
        if out['refusal'] is not None:
            out['refusal']['note'] = f"{out['refusal']['note']}; {note}" if out['refusal'].get('note') else note
        elif out['status'] in ('ok', 'ok_with_problems'):
            out['problems'] = list(out['problems']) + [f'note: {note}']
    out['schema_version'] = SCHEMA_VERSION
    out['seconds'] = round(time.perf_counter() - t0, 3)
    out['model'] = board.model
    return out, rt


def _route_one(board, spec, defaults, args):
    net, ts, te = resolve_ends(board, spec)
    slab, elab = ts['label'], te['label']
    w0, vd0, vdr0 = board.net_rules(net)
    width = spec.get('width', defaults.get('width', w0))
    via = spec.get('via', defaults.get('via', [vd0, vdr0]))
    layers = spec.get('layers', defaults.get('layers', board.copper))
    allow_vias = spec.get('vias', defaults.get('vias', True)) and len(layers) > 1
    via_note = board.via_size_problem(via[0], via[1]) if allow_vias else None
    if via_note:                                  # never place a via the board's rules forbid (route_one says so)
        allow_vias = False
    rkw = dict(clearance=spec.get('clearance', defaults.get('clearance')),
               extra=spec.get('extra_clearance', defaults.get('extra_clearance', 0.0)),
               step=spec.get('step', defaults.get('step', 0.1)),
               via_cost=spec.get('via_cost', defaults.get('via_cost', 1.5)),
               layer_cost=spec.get('layer_cost', defaults.get('layer_cost')),
               seed_radius=spec.get('seed_radius', defaults.get('seed_radius', 1.5)),
               allow_vias=allow_vias,
               allow_via_in_pad=spec.get('allow_via_in_pad', defaults.get('allow_via_in_pad', False)),
               max_expand=spec.get('max_expand', defaults.get('max_expand', 4_000_000)))
    rt = Router(board, net, width, via[0], via[1], layers, **rkw)
    # One budget per call: wall time, grid builds included (default 10 s; time_budget 0 = none), or, when
    # node_budget is given, grid nodes explored by every search of the call, and no wall-time limit (results
    # then don't depend on machine speed or load). The via-free attempt passes its own deadline or nodes.
    nodes = spec.get('node_budget', defaults.get('node_budget'))
    budget = None if nodes else spec.get('time_budget', defaults.get('time_budget', 10.0))
    rt.deadline = None if nodes else spec.get('_deadline') or (time.perf_counter() + budget if budget else None)
    if spec.get('_deadline') and not nodes:
        budget = spec.get('_budget_s', budget)
    rt.nodes = NodeBudget(nodes)              # counts the call's nodes; a limit only with node_budget
    sx, sy = ts['anchors'][0][0]

    lanes = parse_lanes(spec.get('lanes', defaults.get('lanes')) or [], board, width + rt.clr)
    rt.lanes = [ln for ln in lanes if ln['layer'] is None or ln['layer'] in rt.layers]

    def anchors(t):
        return [(p, [l for l in lay if l in rt.layers], it, {}) for p, lay, it in t['anchors']]
    # stops: the start, each waypoint, the end. wp_leave[k]: the layers the route may leave stop k on (None =
    # the layer it arrived on). leg_layers[k]: the layers leg k (stop k -> stop k+1) may use (None = all of
    # rt.layers); a waypoint's layers_after limits the leg after it, up to the next waypoint (P16).
    stops, wp_leave, wp_blocked, leg_layers = [anchors(ts)], [None], [None], [None]
    result = {'name': spec.get('name') or f'{slab} -> {elab}', 'net': net, 'from': slab, 'to': elab,
              'width': width, 'via': via, 'layers': rt.layers}
    for wi, wp in enumerate(spec.get('waypoints', [])):
        p, wl, after = waypoint(wp)
        if wl is not None and wl not in rt.layers:
            raise SystemExit(f'octiroute: waypoint {wp}: {wl} is not an allowed layer ({rt.layers})')
        if after is not None:
            bad = [l for l in after if l not in board.copper]
            if bad:
                raise SystemExit(f'octiroute: waypoint {wp}: layers_after {bad} are not copper layers of this board')
            after = [l for l in rt.layers if l in after]
            if not after:
                raise SystemExit(f'octiroute: waypoint {wp}: layers_after has none of the allowed layers ({rt.layers})')
            if wl is not None and wl not in after:
                raise SystemExit(f'octiroute: waypoint {wp}: its layer {wl} is not in its layers_after {after}')
        # pinned: the route passes exactly through it. A waypoint that is itself inside another item's
        # clearance (on its layer, or on every allowed layer if it has none) is refused before any search.
        blocked = {l: rt.seg_blocks(l, p, p, first=False) for l in rt.layers}
        leave = [wl] if wl else after
        check = leave or rt.layers
        arrive = [l for l in rt.layers if not blocked[l] and (leg_layers[-1] is None or l in leg_layers[-1])]
        if leave is None:
            lays, ext = arrive, {}
        else:                       # arriving on a layer it can't leave on means a via exactly here, if one fits
            other = [l for l in arrive if l not in leave] if rt.allow_vias and rt.via_ok(p) else []
            lays, ext = [l for l in arrive if l in leave] + other, {l: rt.via_cost for l in other}
        if all(blocked[l] for l in check) or not lays:
            prev = stops[-1][0][0]
            bl = [dict(blocker_info(rt, l, bb), found='landmark') for l in check for bb in blocked[l]]
            if not bl:
                why = rt.via_check(p) if rt.allow_vias else 'vias not allowed'
                bl = [{'kind': 'layer', 'ref': f'landmark {wi}: the route may arrive on {leg_layers[-1]} and leave on '
                       f'{leave}, but no via fits here ({why})', 'net': net, 'layer': None, 'distance': None,
                       'clearance': None, 'rule': f'layers_after {leave}', 'found': 'landmark'}]
            result.update(status='unreachable', refusal={
                'reason': 'target_illegal',
                'illegal_target': {'what': 'landmark', 'index': wi, 'x': r4(p[0]), 'y': r4(p[1]), 'layer': wl},
                'leg': {'index': wi, 'from': [round(v, 4) for v in prev], 'to': [round(v, 4) for v in p]},
                'allowed': rt.allowed(), 'blockers': bl})
            return result, rt
        stops.append([(p, lays, None, ext)])
        wp_leave.append(leave)
        wp_blocked.append(blocked)
        leg_layers.append(after)
    end = anchors(te)
    if leg_layers[-1] is not None:
        end = [(p, [l for l in lay if l in leg_layers[-1]], it, ext) for p, lay, it, ext in end]
    stops.append(end)
    wp_leave.append(None)
    stops = [[a for a in st if a[1]] for st in stops]
    if not stops[0] or not stops[-1]:
        t = ts if not stops[0] else te
        on = sorted({l for _, lay, _ in t['anchors'] for l in (lay or [])}, key=board.copper.index)
        lim = leg_layers[-1] if stops[0] and leg_layers[-1] is not None else rt.layers
        ref = rt.refusal([], [], {'reason': 'start_illegal' if not stops[0] else 'target_illegal'},
                         extra_blockers=[{'kind': 'layer', 'ref': f"{t['label']} is on {on}, none of them allowed",
                                          'net': net, 'layer': None, 'distance': None, 'clearance': None,
                                          'rule': f'allowed layers {lim}' + (' (layers_after of the last landmark)'
                                                                             if lim is not rt.layers else '')}])
        (x, y) = t['anchors'][0][0]
        ref['illegal_target'] = {'what': 'from' if not stops[0] else 'to', 'index': None, 'x': r4(x), 'y': r4(y),
                                 'layer': on[0] if len(on) == 1 else None}
        result.update(status='unreachable', refusal=ref)
        return result, rt

    def used_anchor(st, p):
        return min(st, key=lambda a: math.dist(a[0], p))
    relaxed = []

    def relaxed_router():
        if not relaxed:
            rx = Router(board, net, width, via[0], via[1], layers, relax=rt.step / 2 + rt.margin + 0.01, **rkw)
            rx.lanes = rt.lanes
            rx.deadline, rx.nodes = rt.deadline, rt.nodes
            rx.build_grid((sx, sy))
            relaxed.append(rx)
        return relaxed[0]
    try:
        rt.build_grid((sx, sy))
    except BudgetExceeded:
        ref = rt.refusal(stops[0], stops[-1], {'reason': 'search_exhausted', 'timed_out': True, 'budget_s': budget})
        ref['note'] = f'the time budget ({budget} s) ran out while building the search grid'
        result.update(status='unreachable', refusal=ref, search=[{'leg': 0, 'strict': 'time budget'}])
        return result, rt
    legs, search = [], []
    cur = [(a[0], a[1]) for a in stops[0]]
    for k in range(len(stops) - 1):
        leave = wp_leave[k + 1]
        # A layer change at a layered waypoint (layer, or layers_after): make arriving already on a layer it may
        # leave on (a via inside the leg) cost more than arriving on our own layer and changing at the waypoint.
        # A via in the grid resets the direction, so it can save up to one 90-degree turn: the margin must beat t90.
        tie = {l: rt.t90 + 0.01 for l in leave if not any(l in c[1] for c in cur)} if leave else {}
        nxt = [(a[0], a[1], {**a[3], **tie}) for a in stops[k + 1]]
        a, b = cur[0][0], nxt[0][0]
        leg = rt.route_leg(cur, nxt, layers=leg_layers[k])
        info = {'leg': k, 'strict': 'none' if leg is None else 'ok'}
        if leg is None and (rt.fail or {}).get('timed_out'):
            rt.fail['budget_s'] = budget
            info['strict'] = 'time budget'
        elif leg is None and (rt.fail or {}).get('node_budget'):
            info['strict'] = 'node budget'
        cands = []
        if leg is not None:
            runs = rt.simplify(leg)
            info['strict_vias'] = len(runs) - 1
            cands.append(('strict', runs))
        relaxed_violations, relaxed_walls = [], []
        if leg is None or len(cands[0][1]) > 1:
            fail = (rt.last_block, getattr(rt, 'closest', (None, None)), rt.fail)
            try:
                rx = relaxed_router()
                rleg = rx.route_leg(cur, nxt, layers=leg_layers[k])
                timed = (rx.fail or {}).get('timed_out') if rleg is None else False
            except BudgetExceeded:
                rleg, timed = None, True
            info['relaxed'] = 'none' if rleg is None else 'found'
            if rleg is None:
                info['relaxed_reason'] = ('time budget' if timed else 'node budget' if (rx.fail or {}).get('node_budget')
                                          else (rx.fail or {}).get('reason'))
                if leg is None and not timed and (rx.fail or {}).get('reason') == 'walled_off':
                    # The relaxed grid sees the true walls of a zero-slack escape (the strict grid's nodes may
                    # miss its channel), so its walls, planned copper among them, go into the refusal too.
                    sc, gc = rx.fail['start_comps'], rx.fail['goal_comps']
                    size = lambda cs: sum(int(np.isin(c, list(cs)).sum()) for c in rx.components())
                    relaxed_walls += [dict(bi, found='wall') for bi in
                                      rx.wall_blockers(gc if size(gc) <= size(sc) else sc)]
            else:
                ra = used_anchor(stops[0], rleg[0][:2])[2] if k == 0 else None
                rb = used_anchor(stops[-1], rleg[-1][:2])[2] if k == len(stops) - 2 else None
                rruns = rx.simplify(rleg)
                lr = legalize(rt, rruns, ra, rb, 2 * rx.relax)
                if lr is not None and runs_legal(rt, lr):
                    info['relaxed'] = 'legal'
                    info['relaxed_vias'] = len(lr) - 1
                    cands.append(('relaxed', lr))
                else:
                    info['relaxed'] = 'not legalized'
                    if leg is None:         # what the relaxed corridor violates at the true rules
                        for lay, pts in rruns:
                            for i in range(len(pts) - 1):
                                relaxed_violations += [blocker_info(rt, lay, bb) for bb in rt.seg_blocks(lay, pts[i], pts[i + 1], first=False)]
                        relaxed_violations += [blocker_info(rt, 'all', bb) for _, pts in rruns[:-1] for bb in rt.via_blocks(pts[-1])]
            rt.last_block, rt.closest, rt.fail = fail
        if not cands:
            info['nodes'] = rt.nodes.used
            search.append(info)
            rt.leg_layers = leg_layers[k]
            ref = rt.refusal(cur, nxt, rt.fail, extra_blockers=relaxed_violations + relaxed_walls)
            ref['leg'] = {'index': k, 'from': [round(v, 4) for v in a], 'to': [round(v, 4) for v in b]}
            if leg_layers[k] is not None:
                ref['allowed']['layers'] = list(leg_layers[k])
            it = ref.get('illegal_target')
            if it and it['what'] == 'to' and k + 1 < len(stops) - 1:       # the leg's end is a waypoint
                it.update(what='landmark', index=k)
            elif it and it['what'] == 'from' and k > 0:
                it.update(what='landmark', index=k - 1)
            if relaxed_violations:
                ref['note'] = (f'a corridor exists with clearances {rx.relax:.3f} mm smaller, but it could not be '
                               f'made legal; its violations are the blockers found in the relaxed corridor')
            result.update(status='unreachable', refusal=ref, search=search)
            return result, rt
        used, runs = min(cands, key=lambda c: route_cost(rt, c[1]))
        info['used'] = used
        info['nodes'] = rt.nodes.used
        search.append(info)
        legs.append(runs)
        arr = runs[-1][0]
        if leave is None or arr in leave:
            cur = [(runs[-1][1][-1], [arr])]
        else:                                     # a layered waypoint: leave on its layer (a via here)
            cur = [(runs[-1][1][-1], [l for l in leave if not wp_blocked[k + 1][l]])]
    runs = []
    for lr in legs:                 # legs meet at waypoints; a layer change there is a via at the waypoint
        if runs and runs[-1][0] == lr[0][0]:
            runs[-1] = (runs[-1][0], runs[-1][1] + lr[0][1][1:])
            runs.extend(lr[1:])
        else:
            runs.extend(lr)
    fa, ta = used_anchor(stops[0], runs[0][1][0]), used_anchor(stops[-1], runs[-1][1][-1])
    keep = {tuple(st[0][0]) for st in stops[1:-1]}
    tidied = tidy(rt, runs, keep, fa[2], ta[2])
    if runs_legal(rt, tidied):
        runs = tidied
    landed = land_on_tracks(rt, board, net, runs, keep, fa[2], ta[2])
    if landed != runs and runs_legal(rt, landed):
        runs = landed
    tracks, vias = [], []
    for k, (layer, pl) in enumerate(runs):
        for i in range(len(pl) - 1):
            tracks.append({'layer': layer, 'x1': r4(pl[i][0]), 'y1': r4(pl[i][1]), 'x2': r4(pl[i + 1][0]), 'y2': r4(pl[i + 1][1]), 'width': width})
        if k + 1 < len(runs):
            vx, vy = pl[-1]
            vias.append({'x': r4(vx), 'y': r4(vy), 'size': via[0], 'drill': via[1]})
    result['search'] = search
    result['from_pad'] = board.pad_name(fa[2]) if fa[2] is not None else slab
    result['to_pad'] = board.pad_name(ta[2]) if ta[2] is not None else elab
    problems = verify(rt, tracks, vias)
    length = sum(math.hypot(t['x2'] - t['x1'], t['y2'] - t['y1']) for t in tracks)
    result.update(status='ok' if not [x for x in problems if not x.startswith('note:')] else 'ok_with_problems', length_mm=round(length, 3),
                  segments=len(tracks), via_count=len(vias), problems=problems, tracks=tracks, vias=vias,
                  konnect_calls=konnect_calls(board.path, net, tracks, vias))
    result['cost'] = plan_cost(rt, tracks, vias)
    result['lanes'] = lane_report(lanes, tracks)
    if vias and not spec.get('_via_free_attempt') and spec.get('via_free_budget', defaults.get('via_free_budget', 2.0)):
        info, alt = via_free_attempt(board, spec, defaults, args, tracks[0]['layer'], result)
        result['via_free'] = info
        if alt is not None:
            # The engine doesn't make a design trade-off silently (plan 2.1): the via-free route replaces the
            # via route only if it costs at most via_free_allowance more (default two vias' worth). Otherwise
            # both come back: the via route as the route, the via-free one under via_free, "found, not used".
            allowance = spec.get('via_free_allowance', defaults.get('via_free_allowance', 2 * rt.via_cost))
            with_vias = {'cost': result['cost'], 'length_mm': result['length_mm'], 'via_count': result['via_count'],
                         'pours_cut': pours_cut(board, net, tracks, vias)}
            info.update(cost=alt['cost'], length_mm=alt['length_mm'], allowance=allowance, with_vias=with_vias,
                        pours_cut=pours_cut(board, net, alt['tracks'], []))
            if alt['cost'] <= result['cost'] + allowance:
                info.update(used=True, result=f"via-free route on {layer_name(alt)}: {alt['length_mm']} mm, cost "
                                              f"{alt['cost']} against {result['cost']} with {result['via_count']} vias; used")
                alt['via_free'] = info
                return alt, rt
            info.update(used=False, status='found, not used', route={k: alt[k] for k in ('tracks', 'vias', 'segments', 'konnect_calls')},
                        result=f"via-free route found on {layer_name(alt)} but not used: {alt['length_mm']} mm, cost "
                               f"{alt['cost']} against {result['cost']} with {result['via_count']} vias "
                               f"(allowance {allowance}); it is under via_free.route if you want it")
    return result, rt


def layer_name(route):
    return route['tracks'][0]['layer'] if route.get('tracks') else '?'


def via_free_attempt(board, spec, defaults, args, layer, routed):
    """Plan 2.1 / P14: a route with vias says whether a via-free one exists on its start layer. A bounded
    second search (strict, then relaxed + legalize) on that layer alone, no vias: at most `via_free_budget`
    seconds in all (default 2, grid builds included) and `via_free_expand` nodes (default 500 000) per search.
    Returns (info, the via-free route object or None)."""
    budget = spec.get('via_free_budget', defaults.get('via_free_budget', 2.0))
    t0 = time.perf_counter()
    sub = dict(spec, layers=[layer], vias=False, _via_free_attempt=True, _deadline=t0 + budget, _budget_s=budget,
               max_expand=spec.get('via_free_expand', defaults.get('via_free_expand', 500_000)))
    if spec.get('node_budget', defaults.get('node_budget')):      # node mode: its own node budget, no deadline
        budget = None
        sub['node_budget'] = spec.get('via_free_nodes', defaults.get('via_free_nodes', VIA_FREE_NODES))
    sub.pop('name', None)
    info = {'layer': layer, 'budget_s': budget, 'found': False}
    wps = [waypoint(w) for w in spec.get('waypoints', [])]
    wl = [w for w, (_, lay, after) in zip(spec.get('waypoints', []), wps)
          if (lay is not None and lay != layer) or (after is not None and layer not in after)]
    if wl:
        info.update(seconds=0.0, result=f'not tried: waypoints on other layers ({wl})')
        return info, None
    res, _ = route_one(board, sub, dict(defaults, layers=[layer]), args)
    info['seconds'] = round(time.perf_counter() - t0, 3)
    info['nodes'] = max((x.get('nodes', 0) for x in res.get('search') or []), default=0)
    if res['status'] == 'error':                          # e.g. an end not on this layer
        info['result'] = f"not tried: {res['error']}"
        return info, None
    if res['status'] == 'ok':
        info['found'] = True
        res['name'] = routed.get('name')
        return info, res
    ref = res.get('refusal') or {}
    why = ref.get('reason', 'unreachable')
    if ref.get('expansion_cap_hit') or ref.get('timed_out'):
        why = 'search stopped at its bound'
    info['result'] = f'no via-free path found on {layer} ({why})'
    info['stopped_by'] = why
    return info, None


def plan_cost(rt, tracks, vias):
    """route_cost of a finished plan (tracks in order; consecutive same-layer tracks that meet form a run)."""
    runs = []
    for t in tracks:
        p, q = (t['x1'], t['y1']), (t['x2'], t['y2'])
        if runs and runs[-1][0] == t['layer'] and math.dist(runs[-1][1][-1], p) < 1e-6:
            runs[-1][1].append(q)
        else:
            runs.append((t['layer'], [p, q]))
    return round(route_cost(rt, runs) - rt.via_cost * (len(runs) - 1) + rt.via_cost * len(vias), 3)


def pours_cut(board, net, tracks, vias, min_area=0.05):
    """Copper zones of other nets that this copper would split, estimated without a refill: each zone's
    fill ~ its outline (inside the board edge) minus other-net copper held off by the zone's clearance,
    counted in islands of at least min_area mm2 before and after adding this copper. Islands with no
    copper of the zone's own net are the ones DRC would call isolated."""
    out = []
    if not board.zones or not (tracks or vias):
        return out
    from shapely.geometry import LineString as LS
    route = {}
    for t in tracks:
        a, b = (t['x1'], t['y1']), (t['x2'], t['y2'])
        route.setdefault(t['layer'], []).append((LS([a, b]) if a != b else Point(a), t['width'] / 2))
    for v in vias:
        for l in board.copper:
            route.setdefault(l, []).append((Point(v['x'], v['y']), v['size'] / 2))
    cache = board.__dict__.setdefault('_fill_estimates', {})
    for zi, z in enumerate(board.zones):
        if z['net'] == net:
            continue
        clr = z['clearance'] if z['clearance'] is not None else board.net_clearance(z['net'])[0]
        for l in z['layers']:
            if l not in route:
                continue
            mine = unary_union([g.buffer(r + clr, 8) for g, r in route[l]])
            if not mine.intersects(z['outline']):
                continue
            key = (zi, l, len(board.items))
            if key not in cache:
                others = [it.geom for it in board.items if l in it.layers and it.net != z['net']
                          and it.geom.intersects(z['outline'])]
                fill = z['outline'].intersection(board.outline.buffer(-board.rules['edge']))
                if others:
                    fill = fill.difference(unary_union(others).buffer(clr, 8))
                own = unary_union([it.geom for it in board.items if l in it.layers and it.net == z['net']] or [Point()])
                cache[key] = (fill, own)
            fill, own = cache[key]
            islands = lambda g: [p for p in getattr(g, 'geoms', [g]) if p.geom_type == 'Polygon' and p.area >= min_area]
            before, after = islands(fill), islands(fill.difference(mine))
            if len(after) > len(before):
                isolated = [p for p in after if own.is_empty or not p.intersects(own)]
                out.append({'zone': z['name'] or z['net'], 'net': z['net'], 'layer': l, 'islands_before': len(before),
                            'islands_after': len(after), 'islands_without_' + 'own_net_copper': len(isolated),
                            'estimate': 'zone outline minus other-net copper, not a refill'})
    return out


def verify(rt, tracks, vias):
    probs = []
    for t in tracks:
        p, q = (t['x1'], t['y1']), (t['x2'], t['y2'])
        if dir_index(q[0] - p[0], q[1] - p[1]) is None:
            probs.append(f"not 45-degree: {t['layer']} {p}->{q}")
        rt.last_block = []
        if not rt.seg_ok(t['layer'], p, q, record=True):
            probs.append(f"clearance: {t['layer']} {p}->{q} near {rt.last_block[:3]}")
    by_end = {}
    for t in tracks:
        for a, b in (((t['x1'], t['y1']), (t['x2'], t['y2'])), ((t['x2'], t['y2']), (t['x1'], t['y1']))):
            by_end.setdefault((t['layer'], round(a[0], 3), round(a[1], 3)), []).append(dir_index(b[0] - a[0], b[1] - a[1]))
    for (layer, x, y), dirs in by_end.items():
        if len(dirs) == 2 and None not in dirs:
            if turn_steps(dirs[0], (dirs[1] + 4) % 8) > 2:
                probs.append(f'acute corner on {layer} at ({x}, {y})')
    for v in vias:
        why = rt.via_check((v['x'], v['y']))
        if why == 'via in SMD pad':
            probs.append(f"note: via in SMD pad at ({v['x']}, {v['y']})")
        elif why:
            probs.append(f"via at ({v['x']}, {v['y']}): {why}")
    return probs


def same_net_overlaps(routes, tol=1e-3):
    """Warnings for segments of one net on one layer that lie on top of each other: collinear (within
    tol) and overlapping by more than tol, whether in one route or in two (pilot 2 F17: separate
    J1->J2 and J2->TP routes drawn over the same stretch). Returns {route index: [warning, ...]}."""
    segs = []
    for ri, rr in enumerate(routes):
        for t in rr.get('tracks') or []:
            segs.append((ri, rr['net'], t))
    out = {}
    for i in range(len(segs)):
        ri, net, a = segs[i]
        p, q = (a['x1'], a['y1']), (a['x2'], a['y2'])
        L = math.dist(p, q)
        if L < tol:
            continue
        u = ((q[0] - p[0]) / L, (q[1] - p[1]) / L)
        for j in range(i + 1, len(segs)):
            rj, net2, b = segs[j]
            if net2 != net or b['layer'] != a['layer']:
                continue
            r, s2 = (b['x1'], b['y1']), (b['x2'], b['y2'])
            off = [abs(-u[1] * (x - p[0]) + u[0] * (y - p[1])) for x, y in (r, s2)]
            if max(off) > tol:                          # not on the same line
                continue
            t0, t1 = sorted(u[0] * (x - p[0]) + u[1] * (y - p[1]) for x, y in (r, s2))
            ov = min(L, t1) - max(0.0, t0)
            if ov > tol:
                w = (f"warning: same-net overlap on {a['layer']}: {p}->{q} and {r}->{s2} share {ov:.3f} mm"
                     + (f" (route {rj}: {routes[rj].get('name') or routes[rj].get('from')})" if rj != ri else ''))
                out.setdefault(ri, []).append(w)
    return out


# ----------------------------------------------------------------------------- check: problems as objects
# Contract 3.6: one object per problem, every key present. message is the human-readable line; the CLI
# `check` prints these as JSON, and the server's check_copper returns them unchanged.
PROBLEM_KEYS = ('kind', 'severity', 'source', 'new', 'message', 'layer', 'at', 'items', 'rule', 'distance',
                'clearance', 'route')
_ITEM_KINDS = {'pad', 'track', 'via', 'zone', 'graphic', 'mask_aperture'}


def problem(kind, message, severity='error', layer=None, at=None, items=(), rule=None, distance=None,
            clearance=None, route=None):
    return {'kind': kind, 'severity': severity, 'source': 'checker', 'new': True, 'message': message,
            'layer': layer, 'at': at, 'items': list(items), 'rule': rule, 'distance': distance,
            'clearance': clearance, 'route': route}


def _xy(p):
    return {'x': r4(p[0]), 'y': r4(p[1])}


def _what(t=None, v=None):
    if t is not None:
        return f"{t['layer']} track ({r4(t['x1'])}, {r4(t['y1'])})->({r4(t['x2'])}, {r4(t['y2'])})"
    return f"via at ({r4(v['x'])}, {r4(v['y'])})"


def block_problem(rt, layer, geom, b, what, route):
    """A seg_blocks / via_blocks tuple as a problem object."""
    from shapely.ops import nearest_points
    lab, it, gap, need = b
    bi = blocker_info(rt, layer, b)
    gap, need = round(gap, 4), round(need, 4)
    if it is not None:
        kind = 'mask_aperture' if it.kind == 'mask_aperture' else 'clearance'
        other = it.core if it.core is not None else it.geom
        if gap < 0 and geom.geom_type == 'LineString':      # overlap: where the track first enters the item
            inter = geom.intersection(it.geom)
            pts = [c for g in getattr(inter, 'geoms', [inter]) for c in getattr(g, 'coords', [])] or \
                [nearest_points(geom, other)[0].coords[0]]
            at = _xy(min(pts, key=lambda c: geom.project(Point(c))))
        else:
            at = _xy(nearest_points(geom, other)[0].coords[0])
        if kind == 'mask_aperture':
            ilayer = 'F.Mask' if rt.b.copper[0] in it.layers else 'B.Mask'
        elif layer != 'all':
            ilayer = layer
        else:
            ilayer = next(iter(it.layers)) if len(it.layers) == 1 else 'all'
        items = [{'kind': it.kind if it.kind in _ITEM_KINDS else 'unknown', 'ref': bi['ref'], 'net': bi['net'],
                  'layer': ilayer, 'uuid': it.uuid}]
        if kind == 'mask_aperture':
            msg = f'mask aperture: {what} crosses the board {bi["ref"]} (overlap {-gap} mm; it would expose this copper)'
        else:
            msg = f"clearance: {what} near {bi['ref']} [{bi['net']}]: gap {gap} < {need} ({bi['rule']})"
        return problem(kind, msg, layer=None if layer == 'all' else layer, at=at, items=items, rule=bi['rule'],
                       distance=gap, clearance=need, route=route)
    if lab == 'board edge':
        return problem('edge', f'board edge: {what}: gap {gap} < {need}', layer=None if layer == 'all' else layer,
                       items=[{'kind': 'board_edge', 'ref': 'board edge', 'net': None, 'layer': 'Edge.Cuts', 'uuid': None}],
                       rule='board edge clearance', distance=gap, clearance=need, route=route)
    if 'keepout' in lab:
        return problem('keepout', f'{lab}: {what} is inside a rule area that forbids it',
                       layer=None if layer == 'all' else layer,
                       items=[{'kind': 'keepout', 'ref': lab, 'net': None, 'layer': layer, 'uuid': None}],
                       rule=lab, distance=gap, clearance=need, route=route)
    if lab == 'via in SMD pad':
        return problem('via_in_pad', f'note: via in SMD pad: {what}', severity='note', route=route)
    kind = 'via' if lab.startswith('hole-to-hole') else 'clearance'
    return problem(kind, f'{bi["rule"]}: {what} near {lab}: gap {gap} < {need}', layer=None if layer == 'all' else layer,
                   items=[{'kind': 'hole', 'ref': lab, 'net': None, 'layer': 'all', 'uuid': None}],
                   rule=bi['rule'], distance=gap, clearance=need, route=route)


def verify_objects(rt, tracks, vias, route=None):
    """verify(), as problem objects: one per violation (a track crossing two items gives two), plus acute
    corners over the whole track list, and via problems. Severity: error, except via_in_pad (note)."""
    probs = []
    for t in tracks:
        rt.set_width(t['width'])
        p, q = (t['x1'], t['y1']), (t['x2'], t['y2'])
        line = LineString([p, q]) if math.dist(p, q) > 0 else Point(p)
        if dir_index(q[0] - p[0], q[1] - p[1]) is None:
            probs.append(problem('not_45', f"not 45-degree: {t['layer']} {p}->{q}", layer=t['layer'],
                                 at=_xy(p), route=route))
        for b in rt.seg_blocks(t['layer'], p, q, first=False):
            probs.append(block_problem(rt, t['layer'], line, b, _what(t=t), route))
    by_end = {}
    for t in tracks:
        for a, b in (((t['x1'], t['y1']), (t['x2'], t['y2'])), ((t['x2'], t['y2']), (t['x1'], t['y1']))):
            by_end.setdefault((t['layer'], round(a[0], 3), round(a[1], 3)), []).append(dir_index(b[0] - a[0], b[1] - a[1]))
    for (layer, x, y), dirs in by_end.items():
        if len(dirs) == 2 and None not in dirs and turn_steps(dirs[0], (dirs[1] + 4) % 8) > 2:
            probs.append(problem('acute_corner', f'acute corner on {layer} at ({x}, {y})', layer=layer,
                                 at={'x': x, 'y': y}, route=route))
    for v in vias:
        for b in rt.via_blocks((v['x'], v['y']), first=False):
            probs.append(block_problem(rt, 'all', Point(v['x'], v['y']), b, _what(v=v), route))
    return probs


def hygiene_warnings(board, net, tracks, vias, route=None):
    """Contract 4.14 for copper an agent designed: collinear consecutive segments, segments shorter than
    the track width (unless one reaches a pad), and pad-entry jogs (a segment wholly inside its pad, joined
    to the rest of the track). Warnings only; nothing is changed."""
    out = []
    pads = [it for it in board.items if it.kind == 'pad' and it.net == net]
    via_at = {(round(v['x'], 4), round(v['y'], 4)) for v in vias}

    def key(layer, p):
        return layer, round(p[0], 4), round(p[1], 4)
    ends = {}
    for i, t in enumerate(tracks):
        for p, q in (((t['x1'], t['y1']), (t['x2'], t['y2'])), ((t['x2'], t['y2']), (t['x1'], t['y1']))):
            ends.setdefault(key(t['layer'], p), []).append((i, dir_index(q[0] - p[0], q[1] - p[1])))

    def in_pad(layer, p):
        return next((it for it in pads if layer in it.layers and it.geom.distance(Point(p)) <= 1e-6), None)
    for (layer, x, y), hits in ends.items():
        if len(hits) == 2 and (x, y) not in via_at and hits[0][1] is not None and hits[1][1] is not None \
                and hits[0][1] == (hits[1][1] + 4) % 8 and not in_pad(layer, (x, y)):
            out.append(problem('hygiene_collinear', f'collinear consecutive segments on {layer} meet at ({x}, {y}): '
                               'merge them', severity='warning', layer=layer, at={'x': x, 'y': y}, route=route))
    for i, t in enumerate(tracks):
        p, q = (t['x1'], t['y1']), (t['x2'], t['y2'])
        pa, pb = in_pad(t['layer'], p), in_pad(t['layer'], q)
        if math.dist(p, q) < t['width'] - 1e-9 and not (pa or pb):
            out.append(problem('hygiene_short', f"segment shorter than the track width ({math.dist(p, q):.4f} < "
                               f"{t['width']}): {_what(t=t)}", severity='warning', layer=t['layer'], at=_xy(p), route=route))
        if pa is not None and pa is pb:
            joined = any(j != i for e in (p, q) for j, _ in ends.get(key(t['layer'], e), []))
            if joined:
                out.append(problem('hygiene_pad_entry', f'pad-entry jog: {_what(t=t)} lies wholly inside '
                                   f'{board.pad_name(pa)}; end the track at its first corner inside the pad',
                                   severity='warning', layer=t['layer'], at=_xy(p), route=route))
    return out


def check_plan(board, routes, clearance=None):
    """The exact check of planned routes against the board, each route an obstacle to the others (this adds
    them to `board`). routes: [{net, name?, tracks, vias, via?}]. Returns
    {'ok', 'counts' {errors, warnings, notes}, 'routes': [{name, net, tracks, vias, ok, problems, warnings,
    notes}]}: problems are error-severity, warnings are same-net overlap and hygiene, notes via-in-pad."""
    for rr in routes:
        board.add_route(rr['net'], rr.get('tracks', []), rr.get('vias', []), name=rr.get('name') or rr['net'])
    overlaps = same_net_overlaps(routes)
    out = []
    for ri, rr in enumerate(routes):
        name = rr.get('name') or rr['net']
        tracks, vias = rr.get('tracks', []), rr.get('vias', [])
        w = tracks[0]['width'] if tracks else board.rules['width']
        via = rr.get('via') or ([vias[0]['size'], vias[0]['drill']] if vias else [board.rules['via_d'], board.rules['via_drill']])
        rt = Router(board, rr['net'], w, via[0], via[1], board.copper, clearance=clearance)
        probs = []
        for v in vias:                          # each via with its own size and drill
            rt.vd, rt.vdr = v['size'], v['drill']
            probs += verify_objects(rt, [], [v], route=name)
        probs = verify_objects(rt, tracks, [], route=name) + probs
        warns = hygiene_warnings(board, rr['net'], tracks, vias, route=name)
        warns += [problem('same_net_overlap', w_[len('warning: '):], severity='warning', route=name)
                  for w_ in overlaps.get(ri, [])]
        out.append({'name': name, 'net': rr['net'], 'tracks': len(tracks), 'vias': len(vias),
                    'ok': not any(p['severity'] == 'error' for p in probs),
                    'problems': [p for p in probs if p['severity'] == 'error'], 'warnings': warns,
                    'notes': [p for p in probs if p['severity'] == 'note']})
    counts = {k: sum(len(r[k]) for r in out) for k in ('problems', 'warnings', 'notes')}
    return {'ok': counts['problems'] == 0, 'counts': {'errors': counts['problems'], 'warnings': counts['warnings'],
                                                      'notes': counts['notes']}, 'routes': out}


def konnect_calls(board_path, net, tracks, vias):
    calls = [{'tool': 'route_trace', 'args': {'board': os.path.abspath(board_path), 'net_name': net, 'layer': t['layer'],
                                              'x1': t['x1'], 'y1': t['y1'], 'x2': t['x2'], 'y2': t['y2'], 'width': t['width']}} for t in tracks]
    calls += [{'tool': 'add_via', 'args': {'board': os.path.abspath(board_path), 'net_name': net, 'x': v['x'], 'y': v['y'],
                                           'pad_size': v['size'], 'drill': v['drill']}} for v in vias]
    return calls


# ----------------------------------------------------------------------------- rendering
def render(board, results, out_png, focus_net=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Polygon as MPoly
    ok = [r for r in results if r.get('tracks')]
    pts = [(t[k], t[k + 1]) for r in ok for t in ([[t['x1'], t['y1'], t['x2'], t['y2']] for t in r['tracks']]) for k in (0, 2)]
    pts += [(v['x'], v['y']) for r in ok for v in r['vias']]
    if not pts:
        minx, miny, maxx, maxy = board.outline.bounds
    else:
        xs, ys = zip(*pts)
        minx, miny, maxx, maxy = min(xs) - 3, min(ys) - 3, max(xs) + 3, max(ys) + 3
    layers = [l for l in board.copper if any(t['layer'] == l for r in ok for t in r['tracks'])] or board.copper[:1]
    fig, axes = plt.subplots(1, len(layers), figsize=(7 * len(layers), 7), squeeze=False)
    colors = {}
    for ax, l in zip(axes[0], layers):
        def draw(g, **kw):
            for gg in getattr(g, 'geoms', [g]):
                if gg.geom_type == 'Polygon' and not gg.is_empty:
                    ax.add_patch(MPoly(list(gg.exterior.coords), closed=True, **kw))
        draw(board.outline, fill=False, ec='k', lw=1)
        for hole in board.outline.interiors:
            ax.plot(*hole.xy, 'k-', lw=1)
        for it in board.items:
            if l in it.layers and it.geom.bounds[2] > minx and it.geom.bounds[0] < maxx and it.geom.bounds[3] > miny and it.geom.bounds[1] < maxy:
                c = colors.setdefault(it.net, plt.get_cmap('tab20')(len(colors) % 20))
                draw(it.geom, fc=c, ec='none', alpha=0.35)
                if it.kind == 'pad':
                    ax.text(it.geom.centroid.x, it.geom.centroid.y, it.label, fontsize=4, ha='center', va='center')
        for k in board.keepouts:
            if l in k['layers']:
                draw(k['geom'], fill=False, ec='r', hatch='//', lw=0.5)
        for r in ok:
            for t in r['tracks']:
                if t['layer'] == l:
                    ax.plot([t['x1'], t['x2']], [t['y1'], t['y2']], '-', lw=max(1.0, t['width'] * 12), color='crimson', solid_capstyle='round', alpha=0.9)
            for v in r['vias']:
                ax.add_patch(plt.Circle((v['x'], v['y']), v['size'] / 2, color='black', alpha=0.8))
            if r['tracks']:
                t0 = r['tracks'][len(r['tracks']) // 2]
                ax.text((t0['x1'] + t0['x2']) / 2, (t0['y1'] + t0['y2']) / 2, r['net'].lstrip('/'), fontsize=6, color='crimson')
        ax.set_xlim(minx, maxx)
        ax.set_ylim(maxy, miny)
        ax.set_aspect('equal')
        ax.set_title(l)
        ax.grid(True, lw=0.2)
    fig.tight_layout()
    fig.savefig(out_png, dpi=170)
    plt.close(fig)


# ----------------------------------------------------------------------------- CLI
def summary(r):
    s = f"{r['net']}: {r['from']} -> {r['to']}: {r['status']}"
    if r['status'] == 'error':
        return s + f": {r['error']}"
    if r['tracks']:
        s += f", {r['segments']} segments, {r['via_count']} vias, {r['length_mm']} mm"
        if r['to_pad'] != r['to'] or r['from_pad'] != r['from']:
            s += f" ({r['from_pad']} -> {r['to_pad']})"
    if r['problems']:
        s += '\n    ' + '\n    '.join(r['problems'])
    if r['via_free']:
        s += f"\n    via-free: {r['via_free']['result']} ({r['via_free']['seconds']} s)"
    f = r['refusal']
    if f:
        s += f"\n    refused: {f['reason']}; closest reached {f['closest']}"
        if f['illegal_target']:
            t = f['illegal_target']
            s += f"; illegal {t['what']}{'' if t['index'] is None else ' ' + str(t['index'])} at ({t['x']}, {t['y']})"
        for bl in f['blockers'][:5]:
            s += (f"\n      {'PLANNED (' + str(bl['route']) + ') ' if bl['planned'] else ''}{bl['kind']} {bl['ref']}"
                  f" [{bl['net']}] on {bl['layer']}: gap {bl['distance']} < {bl['clearance']} ({bl['rule']})")
        if f['vias_tried']:
            s += f"\n      vias near the target: {f['vias_legal_nearby']} fit; e.g. " + '; '.join(
                f"({v['x']}, {v['y']}) hits {v['hit']['ref']}" for v in f['vias_tried'][:3])
        if f['note']:
            s += f"\n      {f['note']}"
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--out', help='write the plan JSON here')
    common.add_argument('--png', help='render the plan over the obstacles')
    common.add_argument('--respect-fills', action='store_true', help='treat existing zone fills of other nets as obstacles')
    r = sub.add_parser('route', parents=[common], help='route one connection')
    r.add_argument('board')
    r.add_argument('--from', dest='frm', required=True)
    r.add_argument('--to', required=True)
    r.add_argument('--net')
    r.add_argument('--layers')
    r.add_argument('--width', type=float)
    r.add_argument('--via', help='diameter/drill, e.g. 0.6/0.3')
    r.add_argument('--no-vias', action='store_true')
    r.add_argument('--waypoint', action='append', default=[], help='x,y[,layer]; repeatable, in order')
    r.add_argument('--clearance', type=float)
    r.add_argument('--extra-clearance', type=float, default=0.0)
    r.add_argument('--step', type=float, default=0.1)
    r.add_argument('--via-cost', type=float, default=1.5, help='mm of track a via is worth')
    r.add_argument('--layer-cost', help='e.g. B.Cu=1.3,In1.Cu=1.1')
    r.add_argument('--seed-radius', type=float, default=1.5)
    r.add_argument('--allow-via-in-pad', action='store_true')
    r.add_argument('--time-budget', type=float, default=10.0, help='seconds for the whole call, grid builds included (0 = none)')
    r.add_argument('--via-free-budget', type=float, default=2.0, help='seconds for the via-free attempt (0 = skip it)')
    r.add_argument('--node-budget', type=int, default=0, help='grid nodes explored for the whole call, instead of the '
                   'time budgets (0 = use the time budgets)')
    r.add_argument('--via-free-nodes', type=int, default=VIA_FREE_NODES, help='with --node-budget: nodes for the '
                   'via-free attempt')
    r.add_argument('--via-free-allowance', type=float, help='extra cost a via-free route may have and still be used '
                                                            '(default: two vias, 2 x --via-cost)')
    b = sub.add_parser('batch', parents=[common], help='route a JSON spec of connections in order')
    b.add_argument('spec')
    c = sub.add_parser('check', help='verify a plan JSON against the saved board')
    c.add_argument('board')
    c.add_argument('plan')
    c.add_argument('--clearance', type=float)
    c.add_argument('--text', action='store_true', help='also print one line per problem on stderr')
    c.add_argument('--compact', action='store_true', help='JSON on one line')
    e = sub.add_parser('elbow', help='print the octilinear elbows between two points')
    e.add_argument('coords', nargs=4, type=float)
    a = ap.parse_args(argv)

    if a.cmd == 'elbow':
        for path in elbows((a.coords[0], a.coords[1]), (a.coords[2], a.coords[3])):
            print(' -> '.join(f'({r4(x)}, {r4(y)})' for x, y in path))
        return 0

    if a.cmd == 'check':
        # Problems are data, not an exit code: JSON on stdout, exit 0 whenever the check itself ran (a
        # pipeline once read check's old exit 1 as a grep failure). A broken input is exit 2.
        try:
            board = Board(a.board)
            plan = json.load(open(a.plan))
            routes = plan.get('routes', [plan]) if isinstance(plan, dict) else plan
            routes = [rr for rr in routes if rr.get('net')]
        except (OSError, ValueError, SystemExit) as e:
            print(json.dumps({'schema_version': SCHEMA_VERSION, 'ok': None, 'error': str(e)}))
            return 2
        res = check_plan(board, routes, clearance=a.clearance)
        out = {'schema_version': SCHEMA_VERSION, 'board': os.path.abspath(board.path), 'model': board.model,
               'ok': res['ok'], 'error': None, 'counts': res['counts'], 'routes': res['routes']}
        if a.text:
            for rr in res['routes']:
                print(f"{rr['name']}: {rr['tracks']} tracks, {rr['vias']} vias, {len(rr['problems'])} problems, "
                      f"{len(rr['warnings'])} warnings", file=sys.stderr)
                for p in rr['problems'] + rr['warnings'] + rr['notes']:
                    print('   ', p['message'] if p['severity'] == 'error' else f"{p['severity']}: {p['message']}",
                          file=sys.stderr)
        print(json.dumps(out, indent=None if a.compact else 1))
        return 0

    if a.cmd == 'route':
        board = Board(a.board, respect_fills=a.respect_fills)
        spec = {'from': a.frm, 'to': a.to, 'step': a.step, 'via_cost': a.via_cost, 'seed_radius': a.seed_radius,
                'extra_clearance': a.extra_clearance, 'allow_via_in_pad': a.allow_via_in_pad, 'vias': not a.no_vias,
                'time_budget': a.time_budget, 'via_free_budget': a.via_free_budget}
        if a.node_budget:
            spec.update(node_budget=a.node_budget, via_free_nodes=a.via_free_nodes)
        if a.via_free_allowance is not None:
            spec['via_free_allowance'] = a.via_free_allowance
        if a.net:
            spec['net'] = a.net
        if a.layers:
            spec['layers'] = a.layers.split(',')
        if a.width:
            spec['width'] = a.width
        if a.via:
            spec['via'] = [float(v) for v in a.via.split('/')]
        if a.clearance is not None:
            spec['clearance'] = a.clearance
        if a.layer_cost:
            spec['layer_cost'] = {k: float(v) for k, v in (kv.split('=') for kv in a.layer_cost.split(','))}
        spec['waypoints'] = [[float(p) if i < 2 else p for i, p in enumerate(w.split(','))] for w in a.waypoint]
        specs, defaults = [spec], {}
    else:
        sp = json.load(open(a.spec))
        bpath = sp['board'] if os.path.isabs(sp['board']) else os.path.join(os.path.dirname(os.path.abspath(a.spec)), sp['board'])
        board = Board(bpath, respect_fills=a.respect_fills or sp.get('respect_fills', False))
        specs, defaults = sp['routes'], sp.get('defaults', {})
    for wmsg in dict.fromkeys(board.warnings):
        print('warning:', wmsg, file=sys.stderr)
    results = []
    for spec in specs:
        res, _ = route_one(board, spec, defaults, a)
        results.append(res)
        print(summary(res))
        if res.get('tracks'):
            board.add_route(res['net'], res['tracks'], res['vias'], name=res.get('name'))
    out = {'schema_version': SCHEMA_VERSION, 'board': os.path.abspath(board.path), 'model': board.model,
           'routes': results} if a.cmd == 'batch' else results[0]
    if a.out:
        with open(a.out, 'w') as f:
            json.dump(out, f, indent=1)
        print('plan written to', a.out)
    elif a.cmd == 'route' and results[0].get('tracks'):
        print(json.dumps({k: results[0][k] for k in ('tracks', 'vias')}, indent=None))
    if a.png:
        render(board, results, a.png)
        print('render written to', a.png)
    return 0 if all(r['status'] == 'ok' for r in results) else 2


if __name__ == '__main__':
    sys.exit(main())
