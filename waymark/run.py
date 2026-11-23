"""What the server remembers about the open board between calls.

A record starts at the first call on a board and lasts until the server stops or KiCad opens another board.
It holds the scratch directory, the DRC baseline and the open-problem count (docs/TOOLS.md §4.3), and what the
writing tools need: the copper the server created (uuids), committed routes (r<n>, for rip_up route_id), check
results (c<n>, for commit_copper check_id) and the last checked copper (render overlay "last").
"""
import time
from datetime import datetime, timezone
from pathlib import Path


class Run:
    def __init__(self, board, root):
        self.board = str(board)
        now = datetime.now(timezone.utc)
        base = f'{Path(board).stem}-{now.strftime("%Y%m%dT%H%M%S")}'
        self.run_id, n = base, 1
        while (Path(root) / self.run_id).exists():      # a new record within the same second
            n += 1
            self.run_id = f'{base}-{n}'
        self.dir = Path(root) / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self.calls = 0
        self.drc_runs, self.drc_seconds = 0, 0.0
        self.baseline = None               # the first refill DRC (§4.3)
        self.start = self.best = self.now = None
        self.renders = 0
        self.fill_stale = False            # copper changed since the last refill_zones: the drawn fills are old
        self.created = set()               # uuids of copper the server committed (solder_mask_bridge rule, §4.3)
        self.routes = {}                   # r<n> -> {nets, name, items [{uuid, kind, net, sig}], undo_message}
        self.checks = {}                   # c<n> -> {fp, key, drc, ok_copper, open_if, routes, call, source}
        self.last_copper = None            # {routes, problems_at, check_id, ok_copper}: render overlay "last"

    def begin_call(self):
        self.calls += 1
        return self.calls

    def next_id(self, prefix, table):
        return f'{prefix}{len(table) + 1}'

    def measure(self, value, source='measured'):
        """Record an open-problems count: measured (a DRC of the board) or projected (a check's DRC)."""
        if source == 'measured':
            self.now = value
        if self.start is None:
            self.start = value
        if self.best is None or value < self.best:
            self.best = value

    def progress(self):
        """The envelope's progress block: open problems now, at the first measurement, and the lowest seen."""
        return {'open_problems': self.now, 'start': self.start, 'best': self.best}


def empty_progress():
    return {'open_problems': None, 'start': None, 'best': None}
