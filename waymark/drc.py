"""The DRC runner: kicad-cli refill DRC on a temp copy, never --save-board (docs/TOOLS.md §2.0, §4.6).

Also: the fingerprint cache, the baseline, matching of new violations (§4.3) and DRC violations as problem
objects (§3.6).
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .envelope import WaymarkError

_CLI_PLACES = ('/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli', '/usr/bin/kicad-cli', '/usr/local/bin/kicad-cli')
KICAD_CLI = (os.environ.get('WAYMARK_KICAD_CLI') or shutil.which('kicad-cli')
             or next((c for c in _CLI_PLACES if os.path.exists(c)), _CLI_PLACES[-1]))
TIMEOUT_S = 60
SEVERITIES = ('error', 'warning')
_ESC = {'{slash}': '/', '{backslash}': '\\', '{lt}': '<', '{gt}': '>', '{colon}': ':', '{dblquote}': '"',
        '{quote}': "'", '{space}': ' ', '{tab}': '\t', '{return}': '\n', '{brace}': '{', '{brace_close}': '}'}
_ON_LAYER = re.compile(r' on (\S+\.\w+)\s*$')
_NET = re.compile(r'\[(.*?)\]')
_CLEARANCE = re.compile(r"\((.*?)\s+clearance\s+([\d.]+)\s*mm;\s*actual\s+(-?[\d.]+)\s*mm\)")
PAIRED = {'shorting_items', 'clearance'}            # KiCad re-files a violation between these
# DRC categories about copper and its rules (docs/TOOLS.md §4.3): board_status lists these in full; every other
# category (silkscreen, text, courtyards, footprints and libraries, schematic parity, the outline) is counted.
ROUTING = frozenset((
    'shorting_items', 'clearance', 'creepage', 'tracks_crossing', 'items_not_allowed', 'copper_edge_clearance',
    'zones_intersect', 'isolated_copper', 'starved_thermal', 'via_dangling', 'track_dangling', 'hole_clearance',
    'hole_to_hole', 'holes_co_located', 'connection_width', 'track_width', 'track_angle', 'track_segment_length',
    'annular_width', 'drill_out_of_range', 'via_diameter', 'padstack', 'microvia_drill_out_of_range',
    'net_conflict', 'copper_sliver', 'solder_mask_bridge', 'item_on_disabled_layer', 'length_out_of_range',
    'skew_out_of_range', 'too_many_vias', 'diff_pair_gap_out_of_range', 'diff_pair_uncoupled_length_too_long',
    'track_on_post_machined_layer', 'track_not_centered_on_via', 'tuning_profile_track_geometries'))


def unescape(net):
    for k, v in _ESC.items():
        net = net.replace(k, v)
    return net


def run_refill_drc(pcb, out_json, timeout=TIMEOUT_S):
    """kicad-cli DRC with --refill-zones on `pcb` (a temp copy). Returns (parsed JSON, seconds)."""
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    if out_json.exists():
        out_json.unlink()
    cmd = [KICAD_CLI, 'pcb', 'drc', '--format', 'json', '--severity-all', '--units', 'mm', '--refill-zones',
           '-o', str(out_json), str(pcb)]
    assert '--save-board' not in cmd
    t0 = time.perf_counter()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise WaymarkError('TIMEOUT', f'the refill DRC took over {timeout} s', details={'step': 'drc', 'limit_s': timeout})
    except FileNotFoundError:
        raise WaymarkError('INTERNAL', f'kicad-cli not found at {KICAD_CLI}; set WAYMARK_KICAD_CLI')
    secs = round(time.perf_counter() - t0, 2)
    if not out_json.exists():
        raise WaymarkError('INTERNAL', f'kicad-cli DRC failed (exit {r.returncode}): {(r.stdout + r.stderr)[-300:]}')
    return json.loads(out_json.read_text()), secs


class DrcCache:
    """A board-only refill DRC is reused while the board's fingerprint is unchanged."""

    def __init__(self):
        self._by_fp = {}

    def get(self, fp):
        return self._by_fp.get(fp)

    def put(self, fp, result, call, seconds):
        self._by_fp = {fp: {'result': result, 'call': call, 'seconds': seconds}}   # keep only the latest


# ---------------------------------------------------------------------------- matching (§4.3)
def _sig(v):
    t = v.get('type')
    t = 'clearance|shorting_items' if t in PAIRED else t
    return (t, tuple(sorted((i.get('description', ''), round(i['pos']['x'], 3), round(i['pos']['y'], 3))
                            for i in v.get('items', []))))


def _counted(v):
    t = v.get('type', '')
    return not v.get('excluded') and v.get('severity') in SEVERITIES and not t.startswith('lib_footprint_')


def new_violations(drc, baseline, created_uuids=frozenset()):
    """Violations of `drc` not in the run's baseline, errors and warnings. lib_footprint_* is excluded;
    solder_mask_bridge counts only when one of its items is copper this server created (§4.3)."""
    base = {_sig(v) for v in (baseline or {}).get('violations', []) if _counted(v)}
    out = []
    for v in drc.get('violations', []):
        if not _counted(v) or _sig(v) in base:
            continue
        if v.get('type') == 'solder_mask_bridge' and not any(i.get('uuid') in created_uuids for i in v.get('items', [])):
            continue
        out.append(v)
    return out


def drc_difference(drc, baseline, created_uuids=frozenset()):
    """The DRC against the session's start (docs/TOOLS.md §4.3): {new_routing [v], new_other [v], unchanged [v],
    resolved [v]}, counted violations only."""
    new = new_violations(drc, baseline, created_uuids)
    ids = {id(v) for v in new}
    base = {_sig(v) for v in (baseline or {}).get('violations', []) if _counted(v)}
    return {'new_routing': [v for v in new if v.get('type') in ROUTING],
            'new_other': [v for v in new if v.get('type') not in ROUTING],
            'unchanged': [v for v in drc.get('violations', []) if _counted(v) and id(v) not in ids and _sig(v) in base],
            'resolved': resolved_violations(baseline or {}, drc)}


def counts_line(vs):
    """'12 (silk_over_copper 9 warnings, silk_overlap 3 warnings)' or '0'."""
    by = {}
    for v in vs:
        k = (v.get('type'), v.get('severity'))
        by[k] = by.get(k, 0) + 1
    parts = [f"{t} {n} {sev}{'s' if n != 1 else ''}" for (t, sev), n in sorted(by.items(), key=lambda kv: -kv[1])]
    return f"{len(vs)} ({', '.join(parts)})" if vs else '0'


def resolved_violations(before, after):
    """Counted violations of `before` that `after` no longer has (by signature)."""
    now = {_sig(v) for v in after.get('violations', []) if _counted(v)}
    return [v for v in before.get('violations', []) if _counted(v) and _sig(v) not in now]


# ---------------------------------------------------------------------------- problem objects (§3.6)
def map_item(it, index):
    """A DRC item -> {kind, ref, net, layer, uuid}, by uuid through the board index, else by its text."""
    desc = it.get('description', '')
    m = _ON_LAYER.search(desc)
    layer = m.group(1) if m else None
    d = index.by_uuid.get(it.get('uuid')) if index is not None else None
    if d is not None:
        lay = layer or d.get('layer') or ('all' if d['kind'] == 'via' else None)
        return {'kind': d['kind'] if d['kind'] != 'arc' else 'arc', 'ref': index.ref_of(d), 'net': d.get('net'),
                'layer': lay, 'uuid': d.get('uuid')}
    n = _NET.search(desc)
    word = desc.split(' ', 1)[0].lower() if desc else 'unknown'
    kind = {'pad': 'pad', 'track': 'track', 'via': 'via', 'zone': 'zone', 'arc': 'arc'}.get(word, 'unknown')
    return {'kind': kind, 'ref': desc, 'net': unescape(n.group(1)) if n else None, 'layer': layer,
            'uuid': it.get('uuid')}


def problem(v, index, new):
    items = v.get('items', [])
    first = items[0] if items else None
    m = _CLEARANCE.search(v.get('description', ''))
    mapped = [map_item(i, index) for i in items]
    return {'kind': v.get('type'), 'severity': v.get('severity'), 'source': 'drc', 'new': bool(new),
            'message': v.get('description', ''),
            'layer': next((i['layer'] for i in mapped if i['layer'] and i['layer'] != 'all'), None),
            'at': {'x': first['pos']['x'], 'y': first['pos']['y']} if first and 'pos' in first else None,
            'items': mapped, 'rule': m.group(1) if m else None,
            'distance': float(m.group(3)) if m else None, 'clearance': float(m.group(2)) if m else None,
            'route': None}


def all_problems(drc, index, new_list):
    """Every counted violation of `drc` as a problem object, flagged new or not."""
    new_ids = {id(v) for v in new_list}
    return [problem(v, index, id(v) in new_ids) for v in drc.get('violations', []) if _counted(v)]
