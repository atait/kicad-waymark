"""The live board: KiCad's open board over IPC (kipy, stock KiCad 10.0.x), never saved.

Reads go through get_as_string, which works in every editor state (S1, S2.6). Item queries and
selection changes get AS_BUSY while a tool or dialog is active (S2.5); they retry briefly and then
raise EDITOR_BUSY (docs/TOOLS.md §4.1). Nothing here saves, reverts or refills the board.
"""
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

from .drc import SCRATCH_MARK
from .envelope import WaymarkError, busy

BUSY_TRIES = 3
BUSY_INTERVAL_S = 0.5          # 3 tries over about 1.5 s


class AsBusy(Exception):
    """KiCad answered AS_BUSY."""


def busy_retry(fn, tries=BUSY_TRIES, interval=BUSY_INTERVAL_S, sleep=time.sleep):
    """Run fn; on AS_BUSY retry, then raise EDITOR_BUSY. Never waits longer than tries x interval."""
    for k in range(tries):
        try:
            return fn()
        except AsBusy:
            if k == tries - 1:
                raise busy({'tries': tries})
            sleep(interval)


def inside(path, folder):
    path, folder = Path(path).resolve(), Path(folder).resolve()
    return path == folder or folder in path.parents


def guard_write(path, project_dir):
    """Refuse any write inside the project folder (§2.0, §4.6)."""
    if project_dir is not None and inside(path, project_dir):
        raise WaymarkError('BAD_INPUT', f'{path} is inside the project folder {project_dir}; Waymark never writes there',
                         details={'path': str(path), 'project_dir': str(project_dir)})


def to_local(path, spec=None):
    """`path` as this machine sees it. WAYMARK_PATH_MAP ("/Volumes/devbox=/home/me", comma-separated pairs) says
    which folder here is which folder on KiCad's machine, for a KiCad on another computer (docs/TOOLS.md §4.18).
    The longest matching folder wins; a path under none of them is returned unchanged."""
    spec = os.environ.get('WAYMARK_PATH_MAP', '') if spec is None else spec
    pairs = []
    for pair in filter(None, (s.strip() for s in spec.split(','))):
        theirs, _, ours = (s.strip() for s in pair.partition('='))
        if not (theirs.startswith('/') and ours.startswith('/')):
            raise WaymarkError('BAD_INPUT', f'WAYMARK_PATH_MAP: {pair!r} is not "/folder/on/KiCad\'s/machine=/folder/here"',
                             details={'path_map': spec})
        pairs.append((Path(theirs), Path(ours)))
    path = Path(path)
    for theirs, ours in sorted(pairs, key=lambda p: -len(p[0].parts)):
        if path == theirs or theirs in path.parents:
            return ours / path.relative_to(theirs)
    return path


def check_visible(board):
    """Refuse a board whose files this machine can't see: its .kicad_pro would be missed without a word, and every
    net class and board minimum with it. A board beside neither file is on another machine, or never saved."""
    if not (board.is_file() or board.with_suffix('.kicad_pro').is_file()):
        raise WaymarkError('NO_BOARD', f"KiCad has {board} open, but that file isn't on this machine, so its net classes "
                           'and rules can\'t be read. If KiCad runs on another computer, set WAYMARK_PATH_MAP to '
                           '"/folder/on/KiCad\'s/machine=/folder/here"; if the board was never saved, save it once',
                           details={'open_board': str(board), 'path_map': os.environ.get('WAYMARK_PATH_MAP') or None})


def materialize(text, real_board, dest_dir, project_dir=None, name=None, pro=None):
    """Write the board text to dest_dir with the project's .kicad_pro and .kicad_dru beside it; `pro` (a dict)
    replaces the .kicad_pro (KiCad's live netclasses, project.live_pro).
    Returns {pcb, pro, dru} paths (pro/dru None when the project has none)."""
    dest_dir = Path(dest_dir)
    guard_write(dest_dir, project_dir if project_dir is not None else Path(real_board).parent)
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / SCRATCH_MARK).write_text('Waymark temp copies: the refill DRC may rewrite the board files here.\n')
    real = Path(real_board)
    pcb = dest_dir / (name or real.name)
    tmp = pcb.with_suffix('.kicad_pcb.tmp')
    tmp.write_text(text)
    os.replace(tmp, pcb)
    out = {'pcb': str(pcb), 'pro': None, 'dru': None}
    for ext, key in (('.kicad_pro', 'pro'), ('.kicad_dru', 'dru')):
        src = real.with_suffix(ext)
        if key == 'pro' and pro is not None:
            pcb.with_suffix(ext).write_text(json.dumps(pro, indent=2))
            out[key] = str(pcb.with_suffix(ext))
        elif src.exists():
            shutil.copyfile(src, pcb.with_suffix(ext))
            out[key] = str(pcb.with_suffix(ext))
    return out


class LiveBoard:
    """The board open in KiCad's PCB editor. One instance per server; reconnects when KiCad restarts.

    Each request is a round trip, over 100 ms through an SSH tunnel, so a tool call asks which board is open once
    (start_call) and uses that answer for its reads. Every write asks again first, and raises WRONG_BOARD when the
    human has switched boards: KiCad itself compares only the file name, not the folder."""

    def __init__(self, socket_path=None, timeout_ms=5000):
        self.socket_path = socket_path or os.environ.get('KICAD_API_SOCKET') or None
        self.timeout_ms = timeout_ms
        self.client_name = f'waymark-{os.getpid()}'
        self._kicad = None
        self._info, self._info_for = None, None
        self._text = None
        self.start_call()

    # -------------------------------------------------------------- connection
    def start_call(self):
        """Forget what the last tool call knew: which board is open, and its nets."""
        self._pinned = self._doc = self._nets = None

    def _drop(self):
        """The connection or the board is gone: connect again at the next request."""
        self._kicad = self._pinned = self._nets = None

    def _pin(self, board):
        doc = (board.document.project.path, board.document.board_filename)
        if self._doc not in (None, doc):
            self._pinned = None
            was, now = (str(Path(*d)) for d in (self._doc, doc))
            raise WaymarkError('WRONG_BOARD', f'KiCad switched from {was} to {now} during this call; nothing more was '
                               'written: stop and ask the human', details={'open_board': now, 'asked': was})
        self._pinned, self._doc = board, doc
        return board

    def _board(self, fresh=False):
        """The open board: this call's, or (fresh) asked again and compared with it."""
        from kipy import KiCad
        from kipy.errors import ApiError, ApiStatusCode
        if self._pinned is not None and not fresh:
            return self._pinned
        for attempt in (0, 1):
            try:
                if self._kicad is None:
                    self._kicad = KiCad(socket_path=self.socket_path, timeout_ms=self.timeout_ms,
                                        client_name=self.client_name) if self.socket_path else \
                        KiCad(timeout_ms=self.timeout_ms, client_name=self.client_name)
                return self._pin(self._kicad.get_board())
            except ApiError as e:
                if e.code == ApiStatusCode.AS_BUSY:
                    raise AsBusy()
                self._drop()
                if attempt:
                    raise WaymarkError('NO_BOARD', 'KiCad has no board open in the PCB editor '
                                     f'({_msg(e)}); open the board in KiCad', details={'kicad': _msg(e)})
            except WaymarkError:
                raise
            except Exception as e:  # connection refused, timeout, socket gone
                self._drop()
                if attempt:
                    raise WaymarkError('NO_BOARD', f'KiCad is not reachable ({type(e).__name__}); start KiCad, open '
                                     'the board in the PCB editor, and enable the API (Preferences > Plugins)',
                                     details={'kicad': f'{type(e).__name__}: {e}'})
        raise AssertionError('unreachable')

    def _call(self, fn, write=False):
        """Run fn(board), turning AS_BUSY into AsBusy and other API errors into NO_BOARD. A write first makes sure
        that the call's board is still the open one. A read that finds the connection gone reconnects once."""
        from kipy.errors import ApiError, ApiStatusCode
        from kipy.errors import ConnectionError as Gone
        known = self._pinned is not None
        b = self._board(fresh=write)
        try:
            try:
                return fn(b)
            except Gone:
                self._drop()
                if write or not known:
                    raise
                return fn(self._board())
        except ApiError as e:
            if e.code == ApiStatusCode.AS_BUSY:
                raise AsBusy()
            self._drop()
            raise WaymarkError('NO_BOARD', f'KiCad refused the request: {_msg(e)}', details={'kicad': _msg(e)})

    # -------------------------------------------------------------- reads (work in every editor state)
    def info(self):
        """{'version', 'full_version', 'socket', 'line'}: which KiCad this is, asked once per connection."""
        self._board()                                 # (re)connects; NO_BOARD if there is no KiCad or board
        kicad = self._kicad
        if self._info is not None and self._info_for is kicad:
            return self._info
        try:
            v = kicad.get_version()
            version, full = f'{v.major}.{v.minor}.{v.patch}', v.full_version
        except Exception as e:                        # very old KiCads have no GetVersion
            version, full = 'unknown', type(e).__name__
        socket = self.socket_path or 'the default socket'
        line = f'KiCad {version} ({full}) at {socket}'
        if not version.startswith('10.'):
            line += '; NOTE: Waymark is built for KiCad 10.0.x'
        self._info = {'version': version, 'full_version': full, 'socket': socket, 'line': line}
        self._info_for = kicad
        return self._info

    def doc_path(self):
        """The open board's path on this machine (WAYMARK_PATH_MAP applied), symlinks resolved."""
        def f(b):
            doc = b.document
            proj = doc.project.path
            return to_local(Path(proj) / doc.board_filename if proj else Path(doc.board_filename)).resolve()
        return self._call(f)

    def get_string(self):
        text = self._call(lambda b: b.get_as_string())
        if text != self._text:                        # edited: its nets may be others now
            self._text, self._nets = text, None
        return text

    def _nets_of(self, b):
        """{name: net} of the open board, asked once per call and again after an edit."""
        if self._nets is None:
            self._nets = {n.name: n for n in b.get_nets()}
        return self._nets

    def netclasses(self):
        """{net: {name, track_width, clearance, via_diameter, via_drill}} (mm; None where the class sets
        nothing): each net's effective netclass as KiCad holds it now, Board Setup edits included before they
        are saved. Works in every editor state. None when this KiCad can't say (kipy or KiCad too old)."""
        def mm(v):
            return None if v is None else round(v / 1e6, 6)

        def f(b):
            nets = [n for name, n in self._nets_of(b).items() if name]
            out = {}
            for name, nc in b.get_netclass_for_nets(nets).items():
                out[name] = {'name': nc.name, 'track_width': mm(nc.track_width), 'clearance': mm(nc.clearance),
                             'via_diameter': mm(nc.via_diameter), 'via_drill': mm(nc.via_drill)}
            return out
        try:
            return self._call(f)
        except (AsBusy, AttributeError, WaymarkError):
            return None

    def connected(self, uuid):
        """The uuids KiCad's connectivity joins to this item (pads, tracks, vias, zones; the item itself
        included), from GetConnectedItems (KiCad 10.0.1+). None when this KiCad can't say or is busy."""
        from kipy.errors import ApiError
        from kipy.proto.common.types import KIID
        try:
            found = self._call(lambda b: b.get_connected_items(KIID(value=uuid)))
            return {i.id.value for i in found if hasattr(i, 'id')} | {uuid}
        except (ApiError, AsBusy, AttributeError, WaymarkError):
            return None

    # -------------------------------------------------------------- selection (AS_BUSY when a tool is active)
    def selection_ids(self):
        return busy_retry(lambda: self._call(lambda b: [i.id.value for i in b.get_selection() if hasattr(i, 'id')]))

    def select(self, uuids):
        """Add items to the selection by uuid; returns how many KiCad reports selected."""
        from kipy.proto.common.types import KIID
        stubs = [SimpleNamespace(id=KIID(value=u)) for u in uuids]
        return busy_retry(lambda: len(self._call(lambda b: b.add_to_selection(stubs))))

    def deselect(self, uuids):
        """Remove only these items from the selection, leaving anything the human selected since."""
        from kipy.proto.common.types import KIID
        stubs = [SimpleNamespace(id=KIID(value=u)) for u in uuids]
        return busy_retry(lambda: len(self._call(lambda b: b.remove_from_selection(stubs))))

    def clear_selection(self):
        return busy_retry(lambda: self._call(lambda b: b.clear_selection()))

    # -------------------------------------------------------------- writes: one commit = one undo step
    def _in_commit(self, b, work, message):
        """begin_commit, work(b), push_commit(message); dropped on any failure, so never left open (S2.3, S2.7)."""
        c = b.begin_commit()                          # AS_BUSY here when a tool or dialog is active (S2.5)
        try:
            out = work(b)
            b.push_commit(c, message)
            c = None
            return out
        finally:
            if c is not None:
                try:
                    b.drop_commit(c)
                except Exception:
                    pass

    def create_copper(self, tracks, vias, message):
        """Create tracks [{layer, x1, y1, x2, y2, width, net}] and through vias [{x, y, size, drill, net}] in ONE
        commit. Returns [{'kind', 'uuid'}] in the order given (tracks, then vias)."""
        from kipy.board_types import Track, Via
        from kipy.geometry import Vector2
        from kipy.proto.board.board_types_pb2 import BoardLayer

        def nm(v):
            return int(round(v * 1e6))

        def work(b):
            nets = self._nets_of(b)
            missing = sorted({x['net'] for x in tracks + vias} - set(nets))
            if missing:
                raise WaymarkError('BAD_INPUT', f'KiCad has no net {", ".join(missing)}')
            items = []
            for t in tracks:
                tr = Track()
                tr.start, tr.end = Vector2.from_xy(nm(t['x1']), nm(t['y1'])), Vector2.from_xy(nm(t['x2']), nm(t['y2']))
                tr.layer = BoardLayer.Value('BL_' + t['layer'].replace('.', '_'))
                tr.width, tr.net = nm(t['width']), nets[t['net']]
                items.append(tr)
            for v in vias:
                via = Via()                           # through via, normal padstack (verified 2026-10-13, S3)
                via.position = Vector2.from_xy(nm(v['x']), nm(v['y']))
                via.diameter, via.drill_diameter, via.net = nm(v['size']), nm(v['drill']), nets[v['net']]
                items.append(via)
            made = b.create_items(items)
            return [{'kind': 'via' if type(m).__name__ == 'Via' else 'track', 'uuid': m.id.value} for m in made]
        return busy_retry(lambda: self._call(lambda b: self._in_commit(b, work, message), write=True))

    def refill_zones(self, timeout_s=60.0):
        """Refill every zone of the live board (KiCad's own Fill All Zones: one undo step, which KiCad names
        "Fill Zone(s)"). AS_BUSY while a tool or dialog is active: the bounded retry, then EDITOR_BUSY."""
        return busy_retry(lambda: self._call(lambda b: b.refill_zones(block=True, max_poll_seconds=timeout_s), write=True))

    def remove(self, uuids, message):
        """Delete these tracks and vias by uuid in ONE commit."""
        from kipy.proto.common.types import KIID
        ids = [KIID(value=u) for u in uuids]
        return busy_retry(lambda: self._call(lambda b: self._in_commit(b, lambda bb: bb.remove_items_by_id(ids), message),
                                             write=True))


def _msg(e):
    # kipy 0.8.0: ApiError.raw_message recurses forever; use str(e) / e._raw_message.
    s = str(e) or getattr(e, '_raw_message', '') or repr(e)
    return s.splitlines()[0] if s else repr(e)
