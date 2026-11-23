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
    """The board open in KiCad's PCB editor. One instance per server; reconnects when KiCad restarts."""

    def __init__(self, socket_path=None, timeout_ms=5000):
        self.socket_path = socket_path or os.environ.get('KICAD_API_SOCKET') or None
        self.timeout_ms = timeout_ms
        self.client_name = f'waymark-{os.getpid()}'
        self._kicad = None
        self._info, self._info_for = None, None

    # -------------------------------------------------------------- connection
    def _board(self):
        from kipy import KiCad
        from kipy.errors import ApiError, ApiStatusCode
        for attempt in (0, 1):
            try:
                if self._kicad is None:
                    self._kicad = KiCad(socket_path=self.socket_path, timeout_ms=self.timeout_ms,
                                        client_name=self.client_name) if self.socket_path else \
                        KiCad(timeout_ms=self.timeout_ms, client_name=self.client_name)
                return self._kicad.get_board()
            except ApiError as e:
                if e.code == ApiStatusCode.AS_BUSY:
                    raise AsBusy()
                self._kicad = None
                if attempt:
                    raise WaymarkError('NO_BOARD', 'KiCad has no board open in the PCB editor '
                                     f'({_msg(e)}); open the board in KiCad', details={'kicad': _msg(e)})
            except WaymarkError:
                raise
            except Exception as e:  # connection refused, timeout, socket gone
                self._kicad = None
                if attempt:
                    raise WaymarkError('NO_BOARD', f'KiCad is not reachable ({type(e).__name__}); start KiCad, open '
                                     'the board in the PCB editor, and enable the API (Preferences > Plugins)',
                                     details={'kicad': f'{type(e).__name__}: {e}'})
        raise AssertionError('unreachable')

    def _call(self, fn):
        """Run fn(board), turning AS_BUSY into AsBusy and other API errors into NO_BOARD."""
        from kipy.errors import ApiError, ApiStatusCode
        b = self._board()
        try:
            return fn(b)
        except ApiError as e:
            if e.code == ApiStatusCode.AS_BUSY:
                raise AsBusy()
            self._kicad = None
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
        def f(b):
            doc = b.document
            proj = doc.project.path
            return (Path(proj) / doc.board_filename if proj else Path(doc.board_filename)).resolve()
        return self._call(f)

    def get_string(self):
        return self._call(lambda b: b.get_as_string())

    def netclasses(self):
        """{net: {name, track_width, clearance, via_diameter, via_drill}} (mm; None where the class sets
        nothing): each net's effective netclass as KiCad holds it now, Board Setup edits included before they
        are saved. Works in every editor state. None when this KiCad can't say (kipy or KiCad too old)."""
        def mm(v):
            return None if v is None else round(v / 1e6, 6)

        def f(b):
            nets = [n for n in b.get_nets() if n.name]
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
            b = self._board()
            return {i.id.value for i in b.get_connected_items(KIID(value=uuid)) if hasattr(i, 'id')} | {uuid}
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
            nets = {n.name: n for n in b.get_nets()}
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
        return busy_retry(lambda: self._call(lambda b: self._in_commit(b, work, message)))

    def refill_zones(self, timeout_s=60.0):
        """Refill every zone of the live board (KiCad's own Fill All Zones: one undo step, which KiCad names
        "Fill Zone(s)"). AS_BUSY while a tool or dialog is active: the bounded retry, then EDITOR_BUSY."""
        return busy_retry(lambda: self._call(lambda b: b.refill_zones(block=True, max_poll_seconds=timeout_s)))

    def remove(self, uuids, message):
        """Delete these tracks and vias by uuid in ONE commit."""
        from kipy.proto.common.types import KIID
        ids = [KIID(value=u) for u in uuids]
        return busy_retry(lambda: self._call(lambda b: self._in_commit(b, lambda bb: bb.remove_items_by_id(ids), message)))


def _msg(e):
    # kipy 0.8.0: ApiError.raw_message recurses forever; use str(e) / e._raw_message.
    s = str(e) or getattr(e, '_raw_message', '') or repr(e)
    return s.splitlines()[0] if s else repr(e)
