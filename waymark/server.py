"""The waymark MCP server: the frame every tool runs in, and the stdio entry point.

Per call (docs/TOOLS.md §2.0): remove Waymark's own highlight; check parameters (BAD_INPUT); check the board
(WRONG_BOARD / NO_BOARD); read the live string and fingerprint it (board_changed, changes); run the tool; reply
with the envelope (§3.1) as structured content and as JSON text, plus an image for render. Nothing here saves
the board or writes into the project folder (§4.6).

Settings (environment): WAYMARK_RUN_ROOT (scratch directory; default ~/.cache/waymark/runs),
WAYMARK_FROZEN_NETS (comma-separated nets no tool may route, commit or rip up), WAYMARK_NODE_BUDGET (engine
budget in grid nodes instead of wall time, for repeatable plans), WAYMARK_PATH_MAP (KiCad on another computer: its
folders = this machine's), WAYMARK_KICAD_CLI, KICAD_API_SOCKET.

The agent's instructions are sent at connection time as the MCP server instructions (instructions.md).
"""
import base64
import json
import os
import sys
import time
import traceback
import uuid
from pathlib import Path

import jsonschema

from . import __version__
from .boardtext import BoardText, fingerprint
from .drc import DrcCache, run_refill_drc
from .envelope import Capped, WaymarkError, envelope
from .live import LiveBoard, check_visible, guard_write, materialize, to_local
from .project import rules_state
from .render import write_pane_html
from .run import Run, empty_progress
from .tools import diagnose, edit, published, query, read, routing, select

TOOL_MODULES = (read, select, edit, routing, query, diagnose)
HIGHLIGHT_FILE = '.waymark_highlight.json'
DETACHED_PADS = 20                 # board_changed: the pads listed in changes.detached
CHANGED_NETS = 20                  # board_changed: the nets listed in changes.by_net, most changed first
DEFAULT_RUN_ROOT = Path('~/.cache/waymark/runs')


class Context:
    """What a tool handler sees for one call."""

    def __init__(self, server, params, board, text, fp, call, rules=None):
        self.server, self.params, self.board, self.text, self.fp, self.call = server, params, board, text, fp, call
        self.rules = rules or {'key': '', 'pro': None, 'differs': [], 'live': False}
        self.project_dir = Path(board).parent
        self.run = server.run
        self.run_root = server.run_root
        self.live = server.live
        self.frozen = server.frozen
        self.sleep = server.sleep
        self.cap = Capped()

    @property
    def created_uuids(self):
        """Copper this server created (commit_copper, route_batch)."""
        return frozenset(self.run.created)

    def adopt(self, text):
        """The live board after this call's own write: later reads use it, and the next call doesn't report
        it as the human's change (board_changed is for edits the server didn't make)."""
        self.text, self.fp = text, fingerprint(text)
        self.server.last_fp, self.server.last_text = self.fp, text

    @property
    def key(self):
        """The board and its rules (project.py): what every cache, DRC reuse and check id depends on."""
        return fingerprint(self.fp + self.rules['key']) if self.rules['key'] else self.fp

    def live_connected(self, uuid):
        """KiCad's connectivity now: the uuids joined to this item, or None when KiCad can't say."""
        f = getattr(self.live, 'connected', None)
        return f(uuid) if f else None

    def index(self):
        return self.server.cached('index', self.fp, lambda: BoardText(self.text))

    def materialized(self):
        """The live string as a file in the scratch directory, with the .kicad_pro/.kicad_dru beside it."""
        return self.server.cached('live_file', self.key, lambda: materialize(
            self.text, self.board, self.run.dir / 'live', project_dir=self.project_dir, pro=self.rules['pro']))

    def octi(self):
        import octiroute

        def parse():
            try:
                return octiroute.Board(self.materialized()['pcb'])
            except SystemExit as e:                  # octiroute reports bad boards with SystemExit
                raise WaymarkError('INTERNAL', f'cannot model this board: {e}')
        return self.server.cached('octi', self.key, parse)

    def has_dru(self):
        return Path(self.board).with_suffix('.kicad_dru').exists()

    def board_drc(self):
        """Refill DRC of the board alone: (result, seconds, reused_from_call or None), reused by fingerprint."""
        hit = self.server.drc_cache.get(self.key)
        if hit is not None:
            return hit['result'], 0, hit['call']
        out = self.run.dir / 'drc' / f'drc_{self.call:04d}.json'
        guard_write(out, self.project_dir)
        # a copy of its own: the DRC writes the refilled fills into it, and the live copy must stay as KiCad has it
        pcb = materialize(self.text, self.board, self.run.dir / 'refilled', project_dir=self.project_dir,
                          pro=self.rules['pro'])['pcb']
        result, secs = self.server.drc_runner(pcb, out)
        self.run.drc_runs += 1
        self.run.drc_seconds += secs
        self.server.drc_cache.put(self.key, result, self.call, secs, pcb)
        return result, secs, None

    def refilled(self):
        """The board as the last refill DRC filled it (an octiroute model of the DRC's own copy): where the pours
        really are now, whatever the live board still shows. None when that copy is gone."""
        import octiroute
        self.board_drc()
        pcb = (self.server.drc_cache.get(self.key) or {}).get('pcb')
        if not pcb or not Path(pcb).exists():
            return None
        return self.server.cached('octi_refilled', self.key, lambda: octiroute.Board(pcb))

    def show(self, uuids):
        """Highlight existing items until the next call (§4.2), saving the human's selection first."""
        return self.server.show(uuids)

    def unshow(self):
        """Clear this call's highlight now (hold "call"), restoring the human's selection."""
        return self.server.clear_own_highlight()


class Waymark:
    def __init__(self, live=None, run_root=None, drc_runner=run_refill_drc, frozen=None, sleep=time.sleep):
        self.live = live if live is not None else LiveBoard()
        root = run_root or os.environ.get('WAYMARK_RUN_ROOT') or DEFAULT_RUN_ROOT
        self.run_root = Path(root).expanduser().resolve()
        self.run_root.mkdir(parents=True, exist_ok=True)
        self.drc_runner = drc_runner
        env_frozen = os.environ.get('WAYMARK_FROZEN_NETS', '')
        self.frozen = set(frozen if frozen is not None else [n.strip() for n in env_frozen.split(',') if n.strip()])
        self.sleep = sleep
        # WAYMARK_NODE_BUDGET: engine searches budgeted in grid nodes per 10 s of time_budget_s, not wall time, so
        # plans repeat on any machine and load; unset = wall time
        nb = os.environ.get('WAYMARK_NODE_BUDGET')
        self.node_budget = int(nb) if nb else None
        self.tools = {t.name: t for m in TOOL_MODULES for t in m.TOOLS}
        self.run = None
        self.drc_cache = DrcCache()
        self._cache = {}
        self.last_fp = self.last_text = self.last_board = self.last_rules = None
        self.own_highlight = None          # {'own': [uuid] asked, 'shown': [uuid] KiCad reported, 'saved': [uuid]}
        self._started = False
        self._announced = None             # the KiCad line last written to stderr
        write_pane_html(self.run_root)

    # ------------------------------------------------------------------ small helpers
    def kicad_info(self):
        """Which KiCad this is (version, socket), asked once per connection."""
        try:
            return self.live.info()
        except WaymarkError as e:
            return {'version': None, 'line': f'KiCad not reached ({e.message})'}
        except Exception as e:  # a fake or very old KiCad: no version
            return {'version': None, 'line': f'KiCad version unknown ({type(e).__name__})'}

    def cached(self, key, fp, make):
        hit = self._cache.get(key)
        if hit is not None and hit[0] == fp:
            return hit[1]
        value = make()
        self._cache[key] = (fp, value)
        return value

    def _record_highlight(self, h):
        self.own_highlight = h
        f = self.run_root / HIGHLIGHT_FILE
        if h:
            f.write_text(json.dumps(h))
        elif f.exists():
            f.unlink()

    def show(self, uuids):
        """Select `uuids` in the editor as Waymark's highlight. The human's selection is read first and saved, so
        clearing the highlight can give it back. Returns {selected, saved, replaced_human_selection}. Needs an
        idle editor (EDITOR_BUSY otherwise; reading the selection works in every state)."""
        self.clear_own_highlight()
        before = self.live.selection_ids()
        if before:
            self.live.clear_selection()
        n = self.live.select(uuids)
        try:
            shown = self.live.selection_ids()             # what KiCad reports, so a later clear can tell if the
        except WaymarkError:                              # human has changed the selection since
            shown = list(uuids)
        self._record_highlight({'own': list(uuids), 'shown': shown, 'saved': before})
        return {'selected': n, 'saved': len(before), 'replaced_human_selection': bool(set(before) - set(uuids))}

    def clear_own_highlight(self):
        """Remove Waymark's highlight (this server's, or one a previous server left) and give the human back the
        selection it replaced, unless the human has changed the selection since (then theirs wins and only
        Waymark's items are removed). Returns a note for the summary, or None."""
        if not self._started:
            self._started = True
            f = self.run_root / HIGHLIGHT_FILE
            if f.exists() and self.own_highlight is None:
                try:
                    h = json.loads(f.read_text()) or None
                    self.own_highlight = {'own': h, 'shown': h, 'saved': []} if isinstance(h, list) else h
                except ValueError:
                    f.unlink()
        h = self.own_highlight
        if not h:
            return None
        note = None
        try:
            now = self.live.selection_ids()
            untouched = set(now) == set(h['shown'])
            if untouched and now:
                self.live.clear_selection()
            elif now:
                self.live.deselect(h['own'])
            if untouched and h['saved']:
                self.live.select(h['saved'])
                note = f"gave back your selection ({len(h['saved'])} item{'s' if len(h['saved']) != 1 else ''})"
        except WaymarkError as e:
            if e.code == 'EDITOR_BUSY':
                return 'the previous highlight could not be removed (editor busy); it stays selected in KiCad'
            # NO_BOARD and the like: the selection went with the board
        self._record_highlight(None)
        return note

    def mcp_tools(self):
        return [{'name': t.name, 'description': t.description, 'inputSchema': published(t.schema)}
                for t in self.tools.values()]

    # ------------------------------------------------------------------ one call
    def call(self, name, args):
        """Run one tool call. Returns (envelope dict, png path or None)."""
        args = dict(args or {})
        tool = self.tools.get(name)
        note = rules_note = moved_note = None
        ctx = None
        board = changes = None
        changed = False
        try:
            self.live.start_call()
            note = self.clear_own_highlight()
            if tool is None:
                raise WaymarkError('BAD_INPUT', f'unknown tool {name!r}; tools: {", ".join(self.tools)}')
            errors = sorted(jsonschema.Draft202012Validator(tool.schema).iter_errors(args), key=lambda e: list(e.path))
            if errors:
                e = errors[0]
                where = '.'.join(str(p) for p in e.path) or 'parameters'
                raise WaymarkError('BAD_INPUT', f'{where}: {e.message}', details={'errors': [x.message for x in errors[:5]]})
            want = Path(args['board']).expanduser()
            if not want.is_absolute():
                raise WaymarkError('BAD_INPUT', f'board must be an absolute path: {args["board"]!r}')
            open_board = self.live.doc_path()
            board = str(open_board)
            line = self.kicad_info().get('line')
            if line != self._announced:      # say which KiCad this is, on every (re)connection
                self._announced = line
                print(f'[waymark] {line}; board {board}', file=sys.stderr, flush=True)
            check_visible(open_board)        # before WRONG_BOARD: an unmapped path would look like another board
            if to_local(want).resolve() != open_board:
                raise WaymarkError('WRONG_BOARD', f'KiCad has {open_board} open, not {want}; stop and ask the human',
                                   details={'open_board': str(open_board), 'asked': str(want)})
            text = self.live.get_string()
            fp = fingerprint(text)
            if self.run is None or self.run.board != board:
                try:
                    guard_write(self.run_root, open_board.parent)
                except WaymarkError:
                    raise WaymarkError('INTERNAL', f'the scratch directory {self.run_root} is inside the project folder; '
                                       'set WAYMARK_RUN_ROOT elsewhere (Waymark never writes into the project folder)')
                self.run = Run(board, self.run_root)
                self.drc_cache = DrcCache()
            call_no = self.run.begin_call()
            rules = rules_state(open_board, self.live)
            if self.last_fp is not None and self.last_board == board:
                if self.last_fp != fp:
                    changed = True
                    changes = self.cached('index', fp, lambda: BoardText(text)).diff(BoardText(self.last_text))
                    nets = sorted(changes['by_net'].items(), key=lambda kv: -sum(map(sum, kv[1].values())))
                    if len(nets) > CHANGED_NETS:              # a big edit: the nets that changed most, and a count
                        changes['by_net'] = dict(nets[:CHANGED_NETS])
                        changes['more_nets'] = len(nets) - CHANGED_NETS
                    if changes['by_net'] or changes['footprints_moved']:
                        self.run.fill_stale = True
                    if changes['detached']:                   # report, don't refuse: the agent decides (§4.7)
                        det = changes['detached']
                        moved_note = (f"{sum(len(d['items']) for d in det)} tracks and vias no longer reach "
                                      f"{', '.join(d['pad'] for d in det[:6])}{' …' if len(det) > 6 else ''} "
                                      '(moved or removed parts): rip them up or route them again')
                        changes['detached'] = det[:DETACHED_PADS]
                if self.last_rules is not None and self.last_rules != rules['key']:
                    changed = True
                    changes = changes or {'by_net': {}, 'footprints_moved': [], 'detached': []}
                    changes['rules'] = {'nets': rules['differs'][:50], 'live': rules['live']}
                    rules_note = ('net classes or design rules changed' + (
                        f" ({len(rules['differs'])} nets differ from the saved .kicad_pro: KiCad's live classes are used)"
                        if rules['differs'] else '') + '; plans and checks use them')
            if changes is not None:
                changes.setdefault('rules', None)
            self.last_fp, self.last_text, self.last_board, self.last_rules = fp, text, board, rules['key']
            ctx = Context(self, args, board, text, fp, call_no, rules)
            res = tool.handler(ctx)
            note = '; '.join(n for n in (note, moved_note, rules_note) if n) or None
            summary = res.summary if not note else f'{res.summary} ({note})'
            env = envelope(name, summary=summary, board=board, board_changed=changed, changes=changes,
                           progress=self.run.progress(), truncated=ctx.cap.truncated, fields=res.fields)
            return env, res.image
        except WaymarkError as e:
            return self._error(name, e, board, changed, changes, ctx, note), None
        except Exception as e:  # a server bug: never crash the session
            trace = uuid.uuid4().hex[:8]
            err = WaymarkError('INTERNAL', f'{type(e).__name__}: {e} (trace {trace})', details={'trace_id': trace})
            log = (self.run.dir if self.run else self.run_root) / 'errors.log'
            with open(log, 'a') as f:
                f.write(f'--- {trace} {name} {json.dumps(args, default=str)}\n{traceback.format_exc()}\n')
            return self._error(name, err, board, changed, changes, ctx, note), None

    def _error(self, name, e, board, changed, changes, ctx, note):
        summary = f'{e.code}: {e.message}' + (f' ({note})' if note else '')
        run = self.run if self.run is not None and board == self.run.board else None
        return envelope(name, summary=summary, board=board, board_changed=changed, changes=changes,
                        progress=run.progress() if run else empty_progress(),
                        truncated=ctx.cap.truncated if ctx else False, error=e, partial=bool(e.fields),
                        fields=e.fields)


# ---------------------------------------------------------------------------- MCP wiring (stdio)
def build_server(waymark=None):
    import anyio
    import mcp_types as types
    from mcp.server.lowlevel import Server

    waymark = waymark or Waymark()
    lock = anyio.Lock()

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=[types.Tool(name=t['name'], description=t['description'],
                                                       input_schema=t['inputSchema']) for t in waymark.mcp_tools()])

    async def call_tool(ctx, params):
        async with lock:
            env, png = await anyio.to_thread.run_sync(waymark.call, params.name, params.arguments or {})
        content = [types.TextContent(type='text', text=json.dumps(env, separators=(',', ':')))]
        if png:
            content.append(types.ImageContent(type='image', data=base64.b64encode(Path(png).read_bytes()).decode(),
                                              mime_type='image/png'))
        return types.CallToolResult(content=content, structured_content=env, is_error=not env['ok'])

    return Server('waymark', version=__version__, instructions=instructions(), on_list_tools=list_tools,
                  on_call_tool=call_tool), waymark


def instructions():
    """The agent's instructions, sent to every client at connection time."""
    return (Path(__file__).parent / 'instructions.md').read_text()


def main():
    import anyio
    from mcp.server.stdio import stdio_server

    server, _ = build_server()

    async def run():
        async with stdio_server() as (r, w):
            await server.run(r, w, server.create_initialization_options())
    anyio.run(run)


if __name__ == '__main__':
    main()
