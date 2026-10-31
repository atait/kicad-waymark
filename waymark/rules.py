"""Design rules from the .kicad_pro (through octiroute.Board) and the engine's capabilities (docs/TOOLS.md §3.8)."""
import octiroute


def rules(octi, nets):
    """{netclasses [{name, width, clearance, via [d, drill], nets}], board {min_clearance, edge, hole, hole_to_hole}}."""
    classes = octi.rules.get('classes') or {}
    count = {}
    for n in nets:
        c = (octi.net_classes(n) or ['Default'])[0]
        count[c] = count.get(c, 0) + 1
    r = octi.rules
    rows = [{'name': name, 'width': c.get('track_width', r['width']), 'clearance': c.get('clearance', r['clearance']),
             'via': [c.get('via_diameter', r['via_d']), c.get('via_drill', r['via_drill'])], 'nets': count.get(name, 0)}
            for name, c in classes.items()]
    if not rows:
        rows = [{'name': 'Default', 'width': r['width'], 'clearance': r['clearance'],
                 'via': [r['via_d'], r['via_drill']], 'nets': len(nets)}]
    return {'netclasses': rows,
            'board': {'min_clearance': r['min_clearance'], 'edge': r['edge'], 'hole': r['hole'],
                      'hole_to_hole': r['hole_to_hole']}}


def capabilities(has_dru, kicad=None):
    """What the engine models and what it doesn't (docs/TOOLS.md §3.8); every key present even when the answer
    is no."""
    return {
        'engine': f'octiroute {octiroute.__version__}',
        'kicad': (kicad or {}).get('line'),
        'modes': ['walkaround'],
        'partial': False,
        'vias': 'through only',
        'preview_is_exact': True,
        'legality_is_exact': False,
        'clearance': "pairwise: the larger of the two items' clearances (netclass, or a local override on the pad, "
                     "footprint or zone; net-less copper uses Default), never below the board minimum",
        'tolerance_mm': 0.0001,
        'custom_rules': 'not modelled' if has_dru else 'none',
        'shapes': 'exact for tracks, arcs, vias, circle/oval/roundrect/rect pads; trapezoid and chamfered pads as '
                  'their bounding (round)rect; custom pads and copper art as containing polygons',
        'zone_fills': 'ignored while planning; the refill DRC judges',
        'thermals': 'refill DRC only',
        'mask_apertures': 'board-level F.Mask/B.Mask shapes are obstacles',
        'lanes': True,
        'layer_limits': True,
        'hygiene': True,
        'arcs': 'not produced',
        'diff_pairs': False,
        'length_tuning': False,
        'shove': False,
        'time_budget_s': {'default': 10, 'max': 60, 'via_free': 2},
        'via_minimums': "the board's minimum hole, via diameter and annular ring: a via under them is never placed",
        'search_grid': 'board-wide 0.1 mm grids, shared by every connection of a call and updated as it plans',
        'net_topologies': ['steiner', 'chain', 'star', 'trunk'],
    }
