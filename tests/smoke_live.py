"""Live smoke test: start waymark-mcp over stdio (a real MCP client), call every tool against the board open in
KiCad 10.0.x, and check the replies. The board's copper is the same at the end, and its file on disk is never
written (Waymark never saves). Undo steps are added to KiCad's history; nothing is saved.

  python tests/smoke_live.py                # the board open in KiCad (a copy: open board copies only)
  python tests/smoke_live.py --busy         # + EDITOR_BUSY: you arm the router in KiCad when asked, then Esc
  python tests/smoke_live.py --no-write     # reads only

The board needs at least one open connection that octiroute can route (tests/data/konnect-multivibraror-v1 is
the one the unit tests use). KICAD_API_SOCKET picks the KiCad instance when more than one is running.
Exit status 0 when every check passed.
"""
import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

RESULTS = []


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{': ' + str(detail) if detail else ''}")
    return ok


def kipy_board():
    from kipy import KiCad
    sock = os.environ.get('KICAD_API_SOCKET')
    return (KiCad(socket_path=sock, timeout_ms=5000) if sock else KiCad(timeout_ms=5000)).get_board()


def board_path():
    """The open board's path on this machine, as the server sees it (WAYMARK_PATH_MAP applied)."""
    from waymark.live import LiveBoard
    return LiveBoard().doc_path()


def file_state(p):
    return (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)


def copper(kb):
    """{uuid: signature} of every track and via on the live board."""
    from waymark.boardtext import BoardText
    idx = BoardText(kb.get_as_string())
    return {u: (d['net'], d.get('layer'), d.get('x1', d.get('x')), d.get('y1', d.get('y')), d.get('x2'), d.get('y2'))
            for u, d in {**idx.tracks, **idx.vias}.items()}


def wait_editor(kb, busy, timeout=180):
    """Poll until KiCad's item queries answer AS_BUSY (busy=True) or answer again (busy=False)."""
    from kipy.errors import ApiError, ApiStatusCode
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            kb.get_pads()
            state = False
        except ApiError as e:
            state = e.code == ApiStatusCode.AS_BUSY
        if state == busy:
            return True
        time.sleep(0.3)
    return False


async def run(args):
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    from waymark.server import TOOL_MODULES

    kb = kipy_board()
    board = board_path()
    print(f'board open in KiCad: {board}')
    on_disk = file_state(board)
    root = Path(args.run_root or tempfile.mkdtemp(prefix='waymark-smoke-'))
    env = dict(os.environ, WAYMARK_RUN_ROOT=str(root))
    params = StdioServerParameters(command=sys.executable, args=['-m', 'waymark.server'], env=env)

    async with Client(params, read_timeout_seconds=180) as client:
        async def call(tool, **kw):
            kw.setdefault('board', str(board))
            t0 = time.perf_counter()
            r = await client.call_tool(tool, kw)
            dt = time.perf_counter() - t0
            text = next(c.text for c in r.content if c.type == 'text')
            e = json.loads(text)
            imgs = [c for c in r.content if c.type == 'image']
            print(f"\n> {tool} {json.dumps({k: v for k, v in kw.items() if k != 'board'})[:200]}  ({dt:.2f} s, "
                  f"{len(text.encode())} bytes{', 1 image' if imgs else ''})\n    {e['summary'][:300]}")
            check(f'{tool}: structured content equals the JSON text, isError matches ok',
                  r.structured_content == e and r.is_error == (not e['ok']))
            return e, imgs

        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        tools_here = {t.name for m in TOOL_MODULES for t in m.TOOLS}
        check(f'the {len(tools_here)} tools are published', names == tools_here, sorted(names ^ tools_here))
        check('the server sends its instructions', 'refill_zones' in (client.instructions or ''))

        # ---- reads
        e, _ = await call('board_status', detail='full')
        if not check('board_status ok', e['ok'], (e['error'] or {}).get('message')):
            return
        check('KiCad is 10.0.x', ' 10.0.' in (e['kicad'] or ''), e['kicad'])
        check('board_status ran a refill DRC', (e['drc_seconds'] or 0) > 0, f"{e['drc_seconds']} s")
        opens = e['unconnected']
        start = e['open_problems']['now']
        check('the board has open connections', opens, f'{len(opens)} open')
        e, _ = await call('board_status')
        check('board_status brief reuses the DRC while the board is unchanged', e['drc_reused_from_call'] == 1)
        e, imgs = await call('render', image=True)
        check('render returns a PNG', e['ok'] and imgs and imgs[0].mime_type == 'image/png' and Path(e['png_path']).exists())
        e, _ = await call('get_selection')
        check('get_selection ok', e['ok'], e['summary'])
        e, _ = await call('board_status', board=str(board.parent / 'not-this-one.kicad_pcb'))
        check('another board path is WRONG_BOARD', e['error'] and e['error']['code'] == 'WRONG_BOARD')
        pad = next((o['from']['pad'] for o in opens if o['from']['pad']), None)
        if pad:
            e, _ = await call('highlight', items=[pad])
            check('highlight selects the pad in KiCad', e['ok'] and e['selected'] >= 1, e['summary'])
            await call('board_status')
            left = {i.id.value for i in kb.get_selection() if hasattr(i, 'id')}
            check("the next call removes Waymark's highlight", not (left & {x['uuid'] for x in e['items']}))
            e, _ = await call('query', part=pad.split('.')[0])
            check('query lists the part\'s pads', e['ok'] and pad in json.dumps(e), e['summary'][:120])
        e, _ = await call('diagnose')
        check('diagnose ok', e['ok'], e['summary'][:120])
        snap = root / 'snapshot'
        e, _ = await call('snapshot_to_disk', path=str(snap))
        check('snapshot_to_disk writes the live board outside the project', e['ok'] and Path(e['files']['pcb']).exists())
        e, _ = await call('snapshot_to_disk', path=str(board.parent / 'snap'))
        check('snapshot_to_disk refuses the project folder', e['error'] and e['error']['code'] == 'BAD_INPUT')

        conns = [{'from': o['from']['pad'], 'to': o['to']['pad']} for o in opens if o['from']['pad'] and o['to']['pad']]
        e, _ = await call('route_batch', connections=conns[:20], dry_run=True, detail='full')
        reached = [r for r in e['connections'] if r['status'] == 'REACHED']
        check('route_batch dry_run plans and commits nothing', e['ok'] and e['committed'] == 0, e['summary'][:120])
        if args.no_write or not check('route_batch dry_run reaches at least one connection', reached):
            return finish(board, on_disk)

        # ---- writes: every one is undone, so the copper is the same at the end
        first = reached[0]
        conn = {'from': first['from'], 'to': first['to']}
        before = copper(kb)
        e, _ = await call('route_batch', connections=[conn], detail='full')
        r = e['connections'][0]
        made = set(r['created']['tracks'] + r['created']['vias'])
        check('route_batch commits one route as one undo step, read back as asked',
              e['committed'] == 1 and e['verified']['ok'] and made <= set(copper(kb)), r['undo_message'])
        e, _ = await call('board_status')
        check('board_status counts the connection closed', e['open_problems']['now'] < start,
              f"{start} -> {e['open_problems']['now']}")
        e, _ = await call('rip_up', route_id=r['route_id'], dry_run=True)
        check('rip_up dry_run lists the route and removes nothing',
              e['ok'] and e['removed']['tracks'] == len(r['tracks']) and copper(kb).keys() >= made)
        e, _ = await call('rip_up', route_id=r['route_id'])
        check('rip_up route_id removes it in one undo step', e['ok'] and copper(kb) == before, e['undo_message'])

        net, tracks, vias = r['net'], r['tracks'], r['vias']
        e, _ = await call('check_copper', net=net, tracks=tracks, vias=vias)
        check('check_copper passes the same copper', e['ok'] and e['ok_copper'] and e['drc']['ran'], e['check_id'])
        e2, _ = await call('commit_copper', check_id=e['check_id'])
        check('commit_copper(check_id) writes it as one undo step', e2['ok'] and e2['status'] == 'COMMITTED'
              and e2['verified']['ok'], e2['undo_message'])
        e3, _ = await call('rip_up', net=net, between=[r['from_pad'], r['to_pad']])
        check('rip_up net + between removes it', e3['ok'] and copper(kb) == before, e3['summary'][:120])

        fat = [dict(t, width=5.0) for t in tracks]               # far too wide: clearance problems on any board
        e, _ = await call('commit_copper', net=net, tracks=fat, vias=vias)
        check('commit_copper refuses failing copper and writes nothing',
              e['ok'] and e['status'] == 'REFUSED' and copper(kb) == before, (e['refusal'] or {}).get('cause'))

        if args.busy:
            print('\n>>> In KiCad: arm the interactive router (press X over the board, no click). Waiting up to 3 min...')
            if check('the editor became busy', wait_editor(kb, True)):
                e, _ = await call('commit_copper', net=net, tracks=tracks, vias=vias)
                check('commit_copper under a busy editor: EDITOR_BUSY, check in the reply, nothing written',
                      e['error'] and e['error']['code'] == 'EDITOR_BUSY' and e['partial'] and e['check']['ok_copper']
                      and copper(kb) == before)
                e, _ = await call('route_batch', connections=[conn])
                check('route_batch under a busy editor: plans, EDITOR_BUSY at the commit, nothing written',
                      e['error'] and e['error']['code'] == 'EDITOR_BUSY' and e['partial'] and copper(kb) == before)
                e, _ = await call('board_status')
                check('board_status still works while the editor is busy', e['ok'])
                print('>>> In KiCad: press Esc to disarm the router. Waiting...')
                check('the editor is idle again', wait_editor(kb, False))

        e, _ = await call('refill_zones')
        check('refill_zones ok (one undo step, or nothing to fill)', e['ok'], e['summary'])
        check('the copper is as it was at the start', copper(kb) == before)
    return finish(board, on_disk)


def finish(board, on_disk):
    check('the board file on disk was never written', file_state(board) == on_disk)


def main(argv=None):
    import anyio
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--busy', action='store_true', help='also test EDITOR_BUSY (needs you at KiCad)')
    ap.add_argument('--no-write', action='store_true', help='reads only')
    ap.add_argument('--run-root', help='scratch directory (default: a new temp directory)')
    args = ap.parse_args(argv)
    RESULTS.clear()
    anyio.run(run, args)
    bad = [r for r in RESULTS if not r[1]]
    print(f'\n{len(RESULTS) - len(bad)} of {len(RESULTS)} checks passed')
    for name, _, detail in bad:
        print(f'  FAIL {name}: {detail}')
    return 0 if RESULTS and not bad else 1


if __name__ == '__main__':
    sys.exit(main())
