"""Fixtures: a fake KiCad over saved board strings (no KiCad needed) and a fake DRC runner."""
import copy
import json
import shutil
from pathlib import Path

import pytest

from waymark.live import AsBusy
from waymark.server import Waymark

DATA = Path(__file__).parent / 'data'
STEM = 'konnect-multivibraror-v1'


class FakeLive:
    """The LiveBoard interface over a board string. `busy` = how many selection calls answer AS_BUSY."""

    def __init__(self, board_path, text):
        self.path, self.text = Path(board_path).resolve(), text
        self.selection, self.busy, self.log, self.reachable = [], 0, [], True
        self.commits = []                  # undo messages, one per pushed commit
        self.live_classes = None           # netclasses(): KiCad's live netclasses, None = this KiCad can't say
        self.connectivity = True           # connected(): False = this KiCad can't say

    def start_call(self):
        pass

    def netclasses(self):
        return self.live_classes

    def connected(self, uuid):
        """KiCad's connectivity, faked from the board text: same-net pads (as discs), tracks and vias joined
        where they touch on a shared layer. Zones are ignored."""
        if not self.connectivity:
            return None
        from shapely.geometry import LineString, Point
        from waymark.boardtext import BoardText
        idx = BoardText(self.text)
        items = [(p['uuid'], p['net'], set(p['layers']), Point(p['x'], p['y']).buffer(p['radius'] * 0.7))
                 for p in idx.pads if p['uuid']]
        items += [(t['uuid'], t['net'], {t['layer']}, LineString([(t['x1'], t['y1']), (t['x2'], t['y2'])])
                   .buffer(t['width'] / 2)) for t in idx.tracks.values()]
        items += [(v['uuid'], v['net'], set(v['layers']), Point(v['x'], v['y']).buffer(v['size'] / 2))
                  for v in idx.vias.values()]
        start = next((i for i, it in enumerate(items) if it[0] == uuid), None)
        if start is None:
            return {uuid}
        seen, todo = {start}, [start]
        while todo:
            a = items[todo.pop()]
            for j, b in enumerate(items):
                if j not in seen and b[1] == a[1] and a[2] & b[2] and a[3].intersects(b[3]):
                    seen.add(j)
                    todo.append(j)
        return {items[j][0] for j in seen}

    def _check(self):
        from waymark.envelope import WaymarkError
        if not self.reachable:
            raise WaymarkError('NO_BOARD', 'KiCad is not reachable (fake)')

    def _maybe_busy(self, what):
        self.log.append(what)
        if self.busy:
            self.busy -= 1
            raise AsBusy()

    def doc_path(self):
        self._check()
        return self.path

    def info(self):
        self._check()
        return {'version': '10.0.7', 'full_version': '10.0.7-fake', 'socket': 'fake',
                'line': 'KiCad 10.0.7 (fake) at fake'}

    def get_string(self):
        self._check()
        self.log.append('get_string')
        return self.text

    def selection_ids(self):
        from waymark.live import busy_retry
        return busy_retry(lambda: (self._maybe_busy('get_selection'), list(self.selection))[1], sleep=lambda s: None)

    def select(self, uuids):
        from waymark.live import busy_retry

        def f():
            self._maybe_busy('add_to_selection')
            self.selection += [u for u in uuids if u not in self.selection]
            return len(self.selection)
        return busy_retry(f, sleep=lambda s: None)

    def deselect(self, uuids):
        from waymark.live import busy_retry

        def f():
            self._maybe_busy('remove_from_selection')
            self.selection = [u for u in self.selection if u not in uuids]
            return len(self.selection)
        return busy_retry(f, sleep=lambda s: None)

    def create_copper(self, tracks, vias, message):
        """One commit: the copper goes into the board text (KiCad would assign the uuids)."""
        from waymark.copper import insert_copper
        from waymark.live import busy_retry
        from waymark.boardtext import BoardText

        def f():
            self._maybe_busy('begin_commit')
            copper = BoardText(self.text).copper
            routes = [{'net': t['net'], 'name': 'x', 'tracks': [t], 'vias': []} for t in tracks] + \
                     [{'net': v['net'], 'name': 'x', 'tracks': [], 'vias': [v]} for v in vias]
            self.text, made = insert_copper(self.text, routes, copper)
            self.commits.append(message)
            return [{'kind': m['kind'], 'uuid': m['uuid']} for m in made]
        return busy_retry(f, sleep=lambda s: None)

    def remove(self, uuids, message):
        from waymark.copper import remove_uuids
        from waymark.live import busy_retry

        def f():
            self._maybe_busy('begin_commit')
            self.text, _ = remove_uuids(self.text, uuids)
            self.commits.append(message)
        return busy_retry(f, sleep=lambda s: None)

    def refill_zones(self):
        """KiCad's Fill All Zones: one commit; the fills change the board text (here: whitespace)."""
        from waymark.live import busy_retry

        def f():
            self._maybe_busy('refill_zones')
            self.text = self.text.replace('(kicad_pcb', '(kicad_pcb ', 1)
            self.commits.append('Fill Zone(s)')
        return busy_retry(f, sleep=lambda s: None)

    def clear_selection(self):
        from waymark.live import busy_retry

        def f():
            self._maybe_busy('clear_selection')
            self.selection = []
        return busy_retry(f, sleep=lambda s: None)


class FakeDrc:
    """The refill DRC: always `result`, or (`then`) these results in turn, the last one repeated."""

    def __init__(self, result, then=None):
        self.result, self.calls, self.then, self.pcbs = result, 0, list(then or []), []

    def __call__(self, pcb, out_json):
        assert Path(pcb).exists()
        self.calls += 1
        self.pcbs.append(Path(pcb))
        res = self.then[min(self.calls, len(self.then)) - 1] if self.then else self.result
        Path(out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(out_json).write_text(json.dumps(res))
        return copy.deepcopy(res), 1.5


@pytest.fixture
def project(tmp_path):
    """A project folder holding the fixture board, as KiCad would have it open."""
    proj = tmp_path / 'proj'
    proj.mkdir()
    for ext in ('.kicad_pcb', '.kicad_pro'):
        shutil.copyfile(DATA / f'{STEM}{ext}', proj / f'{STEM}{ext}')
    return proj / f'{STEM}.kicad_pcb'


@pytest.fixture
def drc_result():
    return json.loads((DATA / 'drc_refill.json').read_text())


@pytest.fixture
def server(project, tmp_path, drc_result):
    live = FakeLive(project, project.read_text())
    w = Waymark(live=live, run_root=tmp_path / 'runs', drc_runner=FakeDrc(drc_result), frozen=[], sleep=lambda s: None)
    w.board = str(project.resolve())
    return w
