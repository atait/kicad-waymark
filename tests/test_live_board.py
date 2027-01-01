"""LiveBoard (waymark/live.py) over a stand-in for kipy: how often it asks which board is open, and what it does when
the human switches boards, or the connection drops, in the middle of a tool call."""
from types import SimpleNamespace as NS

import pytest
from kipy.board_types import Net
from kipy.errors import ConnectionError as Gone

from waymark.envelope import WaymarkError
from waymark.live import LiveBoard


class Kicad:
    """What KiCad does with a request: refuses it when the file name isn't the open board's, whatever the folder."""

    def __init__(self):
        self.log, self.open, self.text, self.gone = [], ('/a', 'x.kicad_pcb'), {'/a': 'board a', '/b': 'board b'}, 0

    def ask(self, what, doc=None):
        self.log.append(what)
        if self.gone:
            self.gone -= 1
            raise Gone('the tunnel is down')
        assert doc is None or doc[1] == self.open[1]

    def get_board(self):
        self.ask('which board')
        return Board(self, self.open)


class Board:
    def __init__(self, kicad, doc):
        self.k, self.doc = kicad, doc
        self.document = NS(project=NS(path=doc[0]), board_filename=doc[1])

    def get_as_string(self):
        self.k.ask('text', self.doc)
        return self.k.text[self.k.open[0]]

    def get_nets(self):
        self.k.ask('nets', self.doc)
        net = Net()
        net.name = 'GND'
        return [net]

    def get_netclass_for_nets(self, nets):
        self.k.ask('classes', self.doc)
        return {}

    def begin_commit(self):
        self.k.ask('begin')

    def push_commit(self, c, message):
        self.k.ask('push')

    def drop_commit(self, c):
        self.k.ask('drop')

    def create_items(self, items):
        self.k.ask(f'create in {self.k.open[0]}', self.doc)
        return items

    def remove_items_by_id(self, ids):
        self.k.ask(f'remove in {self.k.open[0]}', self.doc)

    def refill_zones(self, **kw):
        self.k.ask(f'refill in {self.k.open[0]}', self.doc)


VIA = {'x': 1, 'y': 1, 'size': .6, 'drill': .3, 'net': 'GND'}
WRITES = [lambda b: b.create_copper([], [VIA], 'm'), lambda b: b.remove(['u'], 'm'), lambda b: b.refill_zones()]


@pytest.fixture
def live(monkeypatch):
    b = LiveBoard()
    k = Kicad()
    b._kicad = k
    monkeypatch.setattr('kipy.KiCad', lambda **kw: k)      # what a reconnect gets
    b.start_call()
    return b, k


def test_a_call_asks_once_for_its_reads_and_again_before_each_write(live):
    b, k = live
    b.doc_path(), b.get_string(), b.netclasses(), b.get_string()
    assert k.log == ['which board', 'text', 'nets', 'classes', 'text']
    k.log.clear()
    b.create_copper([], [VIA], 'one'), b.create_copper([], [VIA], 'two')
    assert k.log == ['which board', 'begin', 'create in /a', 'push'] * 2   # the nets are known
    k.log.clear()
    b.start_call()
    b.get_string()
    assert k.log == ['which board', 'text']


def test_nets_are_asked_again_after_an_edit(live):
    b, k = live
    b.get_string(), b.netclasses()
    k.text['/a'] = 'edited'
    b.get_string()
    k.log.clear()
    b.create_copper([], [VIA], 'm')
    assert 'nets' in k.log


@pytest.mark.parametrize('write', WRITES)
@pytest.mark.parametrize('other', [('/b', 'x.kicad_pcb'), ('/a', 'y.kicad_pcb')])
def test_a_switched_board_is_never_written(live, write, other):
    """Also one with the same file name in another folder, which KiCad would accept."""
    b, k = live
    b.get_string()
    k.open = other
    with pytest.raises(WaymarkError) as e:
        write(b)
    assert e.value.code == 'WRONG_BOARD' and not [x for x in k.log if x.startswith(('create', 'remove', 'refill', 'begin'))]
    b.start_call()                                        # the next call starts over, on the board now open
    assert b.doc_path().name == other[1]


def test_a_read_reconnects_once_and_a_write_does_not_repeat(live):
    b, k = live
    b.get_string()
    k.gone = 1
    assert b.get_string() == 'board a'
    k.open, k.gone = ('/b', 'x.kicad_pcb'), 1             # came back with another board
    with pytest.raises(WaymarkError, match='switched'):
        b.get_string()
    b.start_call()
    b.get_string()
    k.log.clear()
    real = k.ask

    def drops(what, doc=None):                            # the line drops while the copper is being created
        if what.startswith('create'):
            k.gone = 1
        real(what, doc)
    k.ask = drops
    with pytest.raises(Gone):
        b.create_copper([], [VIA], 'm')
    assert len([x for x in k.log if x.startswith('create')]) == 1
