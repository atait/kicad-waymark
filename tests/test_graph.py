"""The grid and graph functions Waymark has in place of scipy's, compared with scipy on random inputs. scipy is a
test dependency only."""
import math
from pathlib import Path

import numpy as np
import pytest
from scipy import ndimage
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components, dijkstra
from scipy.spatial import cKDTree

import octiroute
from waymark import diagnose, nets

EIGHT = np.ones((3, 3), bool)
FILLS = (0, .05, .2, .35, .41, .5, .7, .95, 1)            # .41 is near where areas join up: the most tangled shapes


def grids(seed, count, side=50):
    rng = np.random.default_rng(seed)
    for k in range(count):
        a = rng.random(rng.integers(1, side, 2)) < FILLS[k % len(FILLS)]
        yield np.kron(a, np.ones((2, 3), bool)) if k % 3 == 0 else a


def test_waymark_does_not_import_scipy():
    root = Path(octiroute.__file__).parent
    for f in [root / 'octiroute.py', *(root / 'waymark').rglob('*.py')]:
        assert 'import scipy' not in f.read_text() and 'from scipy' not in f.read_text(), f


def test_label_numbers_areas_as_scipy_does():
    for a in grids(1, 600):
        want, n = ndimage.label(a, structure=EIGHT)
        got, m = octiroute.label(a)
        assert m == n and (got == want).all()


def test_label_on_a_spiral_and_a_comb():
    """Long thin areas: one that winds inwards, and one whose teeth join only in the last row."""
    spiral = np.zeros((61, 61), bool)
    j, i, dj, di = 0, 0, 0, 1
    spiral[0, 0] = True
    for n in [60, *(k for m in range(60, 0, -2) for k in (m, m))]:
        for _ in range(n):
            j, i = j + dj, i + di
            spiral[j, i] = True
        dj, di = di, -dj
    comb = np.zeros((40, 81), bool)
    comb[:, ::2] = comb[-1] = True
    for a in (spiral, spiral[::-1], comb, comb[::-1]):
        assert octiroute.label(a)[1] == ndimage.label(a, structure=EIGHT)[1] == 1


def test_erode():
    for a in grids(2, 300):
        assert (octiroute.erode(a) == ndimage.binary_erosion(a, structure=EIGHT, border_value=0)).all()


def test_join():
    rng = np.random.default_rng(3)
    for _ in range(600):
        n, k = rng.integers(1, 200), rng.integers(0, 300)
        a, b = rng.integers(0, n, k), rng.integers(0, n, k)
        want = connected_components(coo_matrix((np.ones(k), (a, b)), shape=(n, n)), directed=False)[1]
        assert (octiroute.join(n, a, b) == want).all()


def test_distances():
    rng = np.random.default_rng(4)
    for k in range(300):
        a, b = (np.round(rng.random((rng.integers(1, 200), 2)) * 50, k % 5) for _ in range(2))
        assert np.allclose(nets.distances(a, b), cKDTree(b).query(a)[0], rtol=0, atol=1e-12)


def graph(free, g, via=1.5):
    """The graph diagnose.shortest walks, as scipy takes it."""
    L, H, W = free.shape
    idx = np.arange(free.size).reshape(free.shape)
    r, c, w = [], [], []

    def add(a, b, ok, cost):
        r.append(a[ok]), c.append(b[ok]), w.append(np.full(int(ok.sum()), cost))
    add(idx[:, :, :-1], idx[:, :, 1:], free[:, :, :-1] & free[:, :, 1:], g)
    add(idx[:, :-1], idx[:, 1:], free[:, :-1] & free[:, 1:], g)
    add(idx[:, :-1, :-1], idx[:, 1:, 1:], free[:, :-1, :-1] & free[:, 1:, 1:], 1.4142 * g)
    add(idx[:, :-1, 1:], idx[:, 1:, :-1], free[:, :-1, 1:] & free[:, 1:, :-1], 1.4142 * g)
    for k in range(L - 1):
        add(idx[k], idx[k + 1], free.all(axis=0), via)
    return coo_matrix((np.concatenate(w), (np.concatenate(r), np.concatenate(c))), shape=(free.size,) * 2).tocsr()


@pytest.mark.parametrize('layers', [1, 2, 4])
def test_shortest_and_grid_components(layers):
    """Path lengths, and "can't get there" exactly where the components say so."""
    rng, reached = np.random.default_rng(5 + layers), 0
    for k in range(150):
        H, W = rng.integers(2, 30, 2)
        free = rng.random((layers, H, W)) < (.35, .5, .65, .8, 1)[k % 5]
        ends = [[(rng.integers(layers), rng.integers(H), rng.integers(W)) for _ in range(rng.integers(1, 5))]
                for _ in range(2)]
        for end in ends:
            for cell in end:
                free[cell] = True
        src, dst = ([int(np.ravel_multi_index(c, free.shape)) for c in end] for end in ends)
        want = dijkstra(graph(free, .5), directed=False, indices=src, min_only=True)[dst].min()
        got = diagnose.shortest(free, .5, *ends)
        assert got == want or abs(got - want) < 1e-9
        comp = np.concatenate(octiroute.grid_components(free, free.all(axis=0).ravel()))
        assert bool(set(comp[src]) & set(comp[dst])) == math.isfinite(want)
        reached += math.isfinite(want)
    assert 30 < reached < 150
