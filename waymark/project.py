"""The project's rules as KiCad holds them now (docs/TOOLS.md §4.14).

Net classes live in the .kicad_pro, which KiCad writes when the board is saved; a Board Setup edit stays in
KiCad's memory until then. Every call reads the .kicad_pro and .kicad_dru (a few KB) and asks KiCad for each
net's effective netclass (one IPC call, any editor state), and folds both into the key that every cache, DRC
reuse and check id depends on, so a netclass edit, saved or not, reaches the next plan and check.

When KiCad's netclasses differ from what the file's classes and patterns give, the temp copies (the engine's
model and the refill DRC) get a .kicad_pro that assigns every net its live class explicitly (`live_pro`).
Board minimums (min_clearance and the like) come from the file only: KiCad's API doesn't expose them.
"""
import copy
import hashlib
import json
from pathlib import Path

import octiroute

FIELDS = ('track_width', 'clearance', 'via_diameter', 'via_drill')


class _Classes:
    """octiroute's netclass resolution (assignments, patterns, priority) over a .kicad_pro's net_settings."""
    net_classes = octiroute.Board.net_classes
    class_value = octiroute.Board.class_value

    def __init__(self, pro):
        ns = pro.get('net_settings', {})
        self.rules = {'classes': {c['name']: c for c in ns.get('classes', [])},
                      'net_class': ns.get('netclass_assignments') or {}, 'patterns': ns.get('netclass_patterns') or []}

    def values(self, net):
        return {k: self.class_value(net, k, None)[0] for k in FIELDS}


def _same(live, values):
    return all(live[k] is None or (values.get(k) is not None and abs(live[k] - values[k]) < 1e-6) for k in FIELDS)


def live_pro(pro, live):
    """(patched .kicad_pro dict, [nets whose class differs]) or (None, []) when KiCad's netclasses are the
    file's. The patch keeps every class of the file, updates a class whose definition was edited, adds a
    class for values no class has, assigns every net explicitly and drops the patterns."""
    files = _Classes(pro)
    differs = sorted(n for n, lv in live.items() if not _same(lv, files.values(n)))
    if not differs:
        return None, []
    out = copy.deepcopy(pro)
    ns = out.setdefault('net_settings', {})
    classes = {c['name']: c for c in ns.get('classes', [])}
    default = classes.get('Default', {})
    assign = {}
    for net, lv in sorted(live.items()):
        named = lv['name'] if lv['name'] in classes else (files.net_classes(net) or ['Default'])[0]
        if named in classes and _same(lv, classes[named]):
            name = named
        elif lv['name'] == named:                         # the class itself was edited in Board Setup
            name = named
            classes[name].update({k: lv[k] for k in FIELDS if lv[k] is not None})
        else:
            name = next((c for c in classes if c != 'Default' and _same(lv, classes[c])), None) or \
                ('Default' if _same(lv, default) else None)
            if name is None:
                name = 'live ' + '/'.join(f'{lv[k]:g}' for k in FIELDS if lv[k] is not None)
                classes[name] = dict(default, name=name, priority=0, **{k: lv[k] for k in FIELDS if lv[k] is not None})
        if name != 'Default':
            assign[net] = [name]
    ns['classes'] = list(classes.values())
    ns['netclass_assignments'] = assign
    ns['netclass_patterns'] = []
    return out, differs


def rules_state(board, live):
    """{key, pro (patched dict or None), differs [net], live (bool)}: what the rules depend on now."""
    h = hashlib.sha256()
    pro_path, dru_path = Path(board).with_suffix('.kicad_pro'), Path(board).with_suffix('.kicad_dru')
    raw = pro_path.read_bytes() if pro_path.exists() else b''
    h.update(raw + b'\0' + (dru_path.read_bytes() if dru_path.exists() else b''))
    get = getattr(live, 'netclasses', None)
    nc = get() if get else None
    patched, differs = None, []
    if nc and raw:
        try:
            patched, differs = live_pro(json.loads(raw), nc)
        except ValueError:
            pass
    if patched is not None:
        h.update(json.dumps(patched, sort_keys=True).encode())
    return {'key': h.hexdigest(), 'pro': patched, 'differs': differs, 'live': nc is not None}
