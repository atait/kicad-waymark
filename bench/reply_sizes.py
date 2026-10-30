"""Reply sizes of a replay of typical calls (Part B of the helmut_mainboard improvements).

Runs one fixed sequence of calls on a board copy with the unit tests' fake KiCad (tests/conftest.py FakeLive) and
kicad-cli's real refill DRC, and prints the size of each reply: the JSON text the agent reads, and the PNG it is
sent, if any. Point it at another checkout to measure that code (the "before"):

    python bench/reply_sizes.py BOARD.kicad_pcb [--later LATER.kicad_pcb] [--src /path/to/checkout] [--json out.json]

--later: after the first board_status (the session's DRC baseline), the fake KiCad's board becomes LATER (the
same board further routed), as in a long session: DRC problems new since the start then show in every reply.

The board needs its .kicad_pro beside it. Nothing is written next to the board: the copy goes to a temp folder.
"""
import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('board')
    ap.add_argument('--src', default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument('--json')
    ap.add_argument('--later')
    ap.add_argument('--dump', help='a folder: each reply is written there as JSON')
    ap.add_argument('--conns', help='a JSON file of the connections to route; written on the first run if missing, '
                                    'so a second run (other code) routes the same ones')
    a = ap.parse_args()
    src = Path(a.src).resolve()
    sys.path[:0] = [str(src), str(src / 'tests')]
    from conftest import FakeLive
    from waymark.drc import run_refill_drc
    from waymark.server import Waymark

    tmp = Path(tempfile.mkdtemp(prefix='wm-sizes-'))
    proj = tmp / 'proj'
    proj.mkdir()
    board = Path(a.board)
    for ext in ('.kicad_pcb', '.kicad_pro', '.kicad_dru'):
        if board.with_suffix(ext).exists():
            shutil.copyfile(board.with_suffix(ext), proj / (board.stem + ext))
    pcb = proj / (board.stem + '.kicad_pcb')
    w = Waymark(live=FakeLive(pcb, pcb.read_text()), run_root=tmp / 'runs', drc_runner=run_refill_drc, frozen=[],
                sleep=lambda s: None)
    rows = []

    def call(label, tool, **params):
        params['board'] = str(pcb.resolve())
        env, png = w.call(tool, params)
        text = json.dumps(env, separators=(',', ':'))
        img = Path(png).stat().st_size if png else 0
        if a.dump:
            Path(a.dump).mkdir(parents=True, exist_ok=True)
            Path(a.dump, f'{len(rows):02d}_{tool}.json').write_text(json.dumps(env, indent=1))
        rows.append({'call': label, 'tool': tool, 'ok': env['ok'], 'chars': len(text), 'png_bytes': img})
        print(f'{label:<34} {len(text):>8} chars  {img:>8} png bytes  {env["summary"][:90]}', flush=True)
        return env

    call('board_status', 'board_status')
    if a.later:
        w.live.text = Path(a.later).read_text()
        call('board_status (later board)', 'board_status')
    # the connections to route: short ones between two pads on signal nets, from a full listing
    full = w.call('board_status', {'board': str(pcb.resolve()), 'detail': 'full'})[0]
    conns = sorted((u for u in full['unconnected'] if u['from']['pad'] and u['to']['pad']
                    and not u['net'].startswith(('GND', '+'))), key=lambda u: u['distance_mm'])
    picked, used = [], set()
    for u in conns:
        if u['distance_mm'] > 2 and u['net'] not in used:
            picked.append({'from': u['from']['pad'], 'to': u['to']['pad']})
            used.add(u['net'])
        if len(picked) == 7:
            break
    if a.conns and Path(a.conns).exists():
        picked = json.loads(Path(a.conns).read_text())
    elif a.conns:
        Path(a.conns).write_text(json.dumps(picked))
    nets = sorted({u['net'] for u in full['unconnected'] for c in picked[:2] if u['from']['pad'] == c['from']})[:2]
    call('board_status nets=[2]', 'board_status', nets=nets)
    call('render around a pad', 'render', region={'around': picked[0]['from'], 'margin': 5})
    dry = call('route_batch dry_run (4)', 'route_batch', connections=picked[:4], dry_run=True)
    ids = [ln.split('check_id ')[1].split(',')[0] for ln in dry.get('lines', []) if 'check_id ' in ln]
    if not ids:
        ids = [r['check_id'] for r in dry.get('connections', []) if r.get('check_id')]
    if ids:
        call('commit_copper check_id=[..]', 'commit_copper', check_id=ids)
    call('route_batch commit (3)', 'route_batch', connections=picked[4:7])
    full = w.call('board_status', {'board': str(pcb.resolve()), 'detail': 'full'})[0]
    pad = next((u['from'] for u in full['unconnected'] if u['from']['pad']), None)
    if pad:
        stub = {'net': next(u['net'] for u in full['unconnected'] if u['from'] is pad or u['from'] == pad),
                'tracks': [{'layer': pad['layers'][0], 'x1': pad['x'], 'y1': pad['y'], 'x2': pad['x'] + 0.5,
                            'y2': pad['y'], 'width': 0.2}], 'vias': []}
        chk = call('check_copper (a stub)', 'check_copper', **stub)
        call('commit_copper copper+check_id', 'commit_copper', **stub, check_id=chk['check_id'])
    call('rip_up route_id', 'rip_up', route_id='r1')
    call('board_status (after edits)', 'board_status')
    tot = sum(r['chars'] for r in rows)
    print(f'{"total":<34} {tot:>8} chars  {sum(r["png_bytes"] for r in rows):>8} png bytes')
    if a.json:
        Path(a.json).write_text(json.dumps(rows, indent=1))


if __name__ == '__main__':
    main()
