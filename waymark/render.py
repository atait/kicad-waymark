"""render: a PNG of a board region, copper layers overlaid (docs/TOOLS.md §2), and the viewer pane (§4.2).

Geometry is octiroute.Board's (exact pad and track shapes), from the live string. The pane is a static
pane.html in the runs root that polls pane.js and swaps in pane.png when it changes; it works over file://.
"""
import json
import os
import shutil
import time
from pathlib import Path

import octiroute
from octiroute import kid

LAYER_COLORS = {'F.Cu': '#c8102e', 'B.Cu': '#1f5fbf', 'In1.Cu': '#2e8b57', 'In2.Cu': '#d48a00',
                'In3.Cu': '#8e44ad', 'In4.Cu': '#16a085', 'In5.Cu': '#b9770e', 'In6.Cu': '#5d6d7e'}
MAX_PX = 2000                      # the viewer pane's renders
AGENT_PX = 1000                    # render's default, for an image the agent reads
MARGIN = (64, 16, 34, 40)          # left, right, top, bottom, in px (axes ticks and title)


def layer_color(layer):
    return LAYER_COLORS.get(layer, '#7f8c8d')


def _rings(g):
    """Exterior rings of a shapely geometry, as coordinate arrays."""
    t = g.geom_type
    if t == 'Polygon':
        return [] if g.is_empty else [list(g.exterior.coords)]
    if t in ('MultiPolygon', 'GeometryCollection'):
        return [r for gg in g.geoms for r in _rings(gg)]
    return []


def board_bounds(octi, margin=1.0):
    x1, y1, x2, y2 = octi.outline.bounds
    return {'x1': round(x1 - margin, 3), 'y1': round(y1 - margin, 3), 'x2': round(x2 + margin, 3), 'y2': round(y2 + margin, 3)}


def render(octi, region, layers, nets, out_png, px_per_mm=None, title='', ratsnest=(), overlay=None, max_px=MAX_PX,
           dim=False):
    """Draw `region` {x1, y1, x2, y2} of the board, with `ratsnest` [((x, y), (x, y))] as thin lines, and
    `overlay` {routes [{tracks, vias}], problems_at [(x, y)]}: proposed copper, outlined in black, with its
    problems marked. dim: the board's own copper faint, so the overlay stands out. The image fits max_px.
    Returns (size_px [w, h], seconds)."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.collections import PolyCollection
    from matplotlib.patches import Patch

    t0 = time.perf_counter()
    x1, y1, x2, y2 = region['x1'], region['y1'], region['x2'], region['y2']
    w_mm, h_mm = x2 - x1, y2 - y1
    room_w, room_h = max_px - MARGIN[0] - MARGIN[1], max_px - MARGIN[2] - MARGIN[3]
    ppm = px_per_mm or min(room_w / w_mm, room_h / h_mm)
    ppm = min(ppm, 2 * MAX_PX / max(w_mm, h_mm))         # an explicit px_per_mm is capped at 4000 px
    pw, ph = max(1, round(w_mm * ppm)), max(1, round(h_mm * ppm))
    W, H = pw + MARGIN[0] + MARGIN[1], ph + MARGIN[2] + MARGIN[3]
    fig = plt.figure(figsize=(W / 100, H / 100), dpi=100)
    ax = fig.add_axes([MARGIN[0] / W, MARGIN[3] / H, pw / W, ph / H])
    emph = set(nets or [])

    def visible(g):
        b = g.bounds
        return b[2] >= x1 and b[0] <= x2 and b[3] >= y1 and b[1] <= y2

    def alpha_for(net, base):
        if dim and net not in emph:
            return base * 0.22
        return base if not emph or net in emph else base * 0.25

    # zone fills, faint (the live board's fills, as last filled in the editor)
    for net, lay, fp in octi._fill_nodes:
        if lay not in layers:
            continue
        ring = octiroute.pts_list(kid(fp, 'pts'))
        if len(ring) >= 3:
            ax.add_collection(PolyCollection([ring], facecolors=layer_color(lay), edgecolors='none',
                                             alpha=alpha_for(net, 0.12), zorder=1))
    order = [l for l in reversed(octi.copper) if l in layers]        # F.Cu drawn last, on top
    for z, lay in enumerate(order):
        polys, alphas = [], []
        for it in octi.items:
            if lay not in it.layers or it.kind in ('via', 'mask_aperture') or getattr(it, 'clr', None) == 'hole' \
                    or not visible(it.geom):
                continue
            base = {'pad': 0.75, 'track': 0.85, 'graphic': 0.45}.get(it.kind, 0.5)
            for r in _rings(it.geom):
                polys.append(r)
                alphas.append(alpha_for(it.net, base))
        if polys:
            c = layer_color(lay)
            ax.add_collection(PolyCollection(polys, facecolors=[(*matplotlib.colors.to_rgb(c), a) for a in alphas],
                                             edgecolors='none', zorder=2 + z))
    # vias once, over every layer: ring + drill
    zv = 3 + len(order)
    for it in octi.items:
        if it.kind == 'via' and getattr(it, 'clr', None) != 'hole' and set(it.layers) & set(layers) and visible(it.geom):
            c = it.geom.centroid
            r = (it.geom.bounds[2] - it.geom.bounds[0]) / 2
            ax.add_patch(plt.Circle((c.x, c.y), r, color='#555555', alpha=alpha_for(it.net, 0.9), zorder=zv))
            ax.add_patch(plt.Circle((c.x, c.y), r * 0.45, color='white', zorder=zv + 1))
    for k in octi.keepouts:
        if set(k['layers']) & set(layers):
            for r in _rings(k['geom']):
                ax.add_collection(PolyCollection([r], facecolors='none', edgecolors='#c0392b', hatch='//',
                                                 linewidths=0.5, zorder=zv + 2))
    for it in getattr(octi, 'mask_apertures', []):        # board-level mask openings: magenta outline
        if set(it.layers) & set(layers) and visible(it.geom):
            for r in _rings(it.geom):
                ax.add_collection(PolyCollection([r], facecolors='none', edgecolors='#d01cd0', linewidths=0.8,
                                                 linestyles='--', zorder=zv + 2))
    if overlay:
        from shapely.geometry import LineString
        for route in overlay.get('routes', []):
            for t in route['tracks']:
                if t['layer'] not in layers:
                    continue
                g = LineString([(t['x1'], t['y1']), (t['x2'], t['y2'])]).buffer(t['width'] / 2, 8)
                ax.add_collection(PolyCollection(_rings(g), facecolors=layer_color(t['layer']), edgecolors='black',
                                                 linewidths=0.7, alpha=0.95, zorder=zv + 5))
            for v in route['vias']:
                ax.add_patch(plt.Circle((v['x'], v['y']), v['size'] / 2, facecolor='#555555', edgecolor='black',
                                        lw=0.7, zorder=zv + 6))
                ax.add_patch(plt.Circle((v['x'], v['y']), v['drill'] / 2, color='white', zorder=zv + 7))
        for x, y in overlay.get('problems_at', []):
            ax.plot([x], [y], marker='x', color='#e00000', ms=12, mew=2.5, zorder=zv + 8)
    for a, b in ratsnest:
        ax.plot([a[0], b[0]], [a[1], b[1]], color='#222222', lw=0.8, ls=(0, (4, 2)), alpha=0.8, zorder=zv + 3)
    for ring in [octi.outline.exterior] + list(octi.outline.interiors):
        xs, ys = ring.xy
        ax.plot(xs, ys, color='black', lw=1.0, zorder=zv + 3)
    # pad labels when there is room for them
    pads = [it for it in octi.items if it.kind == 'pad' and set(it.layers) & set(layers) and visible(it.geom)]
    if pads and len(pads) <= 250 and ppm >= 6:
        fs = max(4.0, min(9.0, ppm * 0.45))
        seen = set()
        for it in pads:
            key = (it.label, it.pos)
            if key in seen:
                continue
            seen.add(key)
            ax.text(it.pos[0], it.pos[1], it.label, fontsize=fs, ha='center', va='center', zorder=zv + 4,
                    color='black', alpha=1.0 if not emph or it.net in emph else 0.4)
    ax.set_xlim(x1, x2)
    ax.set_ylim(y2, y1)                     # KiCad y points down
    ax.set_aspect('equal', adjustable='box')
    ax.tick_params(labelsize=8)
    ax.grid(True, lw=0.3, alpha=0.5)
    ax.set_facecolor('#fbfbf8')
    handles = [Patch(color=layer_color(l), label=l) for l in octi.copper if l in layers]
    if handles:
        ax.legend(handles=handles, loc='upper right', fontsize=8, framealpha=0.8)
    fig.suptitle(title, fontsize=9, x=MARGIN[0] / W, ha='left', y=1 - 6 / H, va='top')
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=100)
    plt.close(fig)
    return [W, H], round(time.perf_counter() - t0, 3)


# ---------------------------------------------------------------------------- the viewer pane
PANE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Waymark pane</title>
<style>
 :root { --bg: #f4f4f1; --fg: #222; --muted: #666; --card: #fff; }
 @media (prefers-color-scheme: dark) { :root { --bg: #1b1c1e; --fg: #e8e8e6; --muted: #9a9a96; --card: #26272a; } }
 html, body { margin: 0; background: var(--bg); color: var(--fg); font: 13px -apple-system, system-ui, sans-serif; }
 header { padding: 8px 16px; display: flex; gap: 16px; align-items: baseline; flex-wrap: wrap; }
 header b { font-size: 14px; } #meta { color: var(--muted); }
 main { padding: 0 16px 16px; } img { max-width: 100%; height: auto; background: var(--card); display: block; }
 #empty { color: var(--muted); padding: 40px 0; }
</style></head>
<body><header><b>Waymark</b><span id="caption">waiting for the first render…</span><span id="meta"></span></header>
<main><div id="empty">No render yet. Ask the agent to render the board.</div><img id="img" alt="latest Waymark render" hidden></main>
<script>
let seq = -1;
window.waymarkPane = function (p) {
  if (!p || p.seq === seq) return;
  seq = p.seq;
  const img = document.getElementById('img');
  const next = new Image();
  next.onload = () => { img.src = next.src; img.hidden = false; document.getElementById('empty').hidden = true; };
  next.src = 'pane.png?seq=' + p.seq;
  document.getElementById('caption').textContent = p.caption || '';
  document.getElementById('meta').textContent = (p.time || '') + (p.png ? '  ·  ' + p.png : '');
};
function poll() {
  const s = document.createElement('script');
  s.src = 'pane.js?t=' + Date.now();
  s.onload = s.onerror = () => s.remove();
  document.head.appendChild(s);
}
poll(); setInterval(poll, 1000);
</script></body></html>
"""


def write_pane_html(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    p = root / 'pane.html'
    if not p.exists() or p.read_text() != PANE_HTML:
        p.write_text(PANE_HTML)
    return p


def update_pane(root, png, caption):
    """Copy png to <root>/pane.png and bump pane.js; both written atomically."""
    root = Path(root)
    write_pane_html(root)
    tmp = root / 'pane.png.tmp'
    shutil.copyfile(png, tmp)
    os.replace(tmp, root / 'pane.png')
    info = {'seq': time.time_ns(), 'caption': caption, 'time': time.strftime('%H:%M:%S'), 'png': str(png)}
    tmpj = root / 'pane.js.tmp'
    tmpj.write_text(f'window.waymarkPane && window.waymarkPane({json.dumps(info)});\n')
    os.replace(tmpj, root / 'pane.js')
    return True
