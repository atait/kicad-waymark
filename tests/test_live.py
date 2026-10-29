"""The live smoke test (smoke_live.py) under pytest. It needs KiCad 10.0.x running with a board copy open, so it
runs only when asked:

    WAYMARK_LIVE=1 python -m pytest tests/test_live.py -s
"""
import os

import pytest

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(os.environ.get('WAYMARK_LIVE') != '1', reason='set WAYMARK_LIVE=1 with KiCad running')]


def test_smoke_live(tmp_path):
    import smoke_live
    assert smoke_live.main(['--run-root', str(tmp_path)]) == 0, [r for r in smoke_live.RESULTS if not r[1]]
