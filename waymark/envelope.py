"""The reply envelope and errors (docs/TOOLS.md §3.1, §3.9)."""
from . import CONTRACT, __version__

CODES = {'BAD_INPUT', 'WRONG_BOARD', 'NO_BOARD', 'EDITOR_BUSY', 'UNKNOWN_ROUTE', 'FROZEN', 'LOCKED', 'UNSUPPORTED',
         'TIMEOUT', 'INTERNAL'}

BUSY_MESSAGE = ('The human has a tool or dialog active in the PCB editor. Planning still works; '
                'commit when the editor is idle.')


class WaymarkError(Exception):
    """A call that couldn't do its work. `fields` carries any partial result (envelope `partial`)."""

    def __init__(self, code, message, retry_after_s=None, details=None, fields=None):
        assert code in CODES, code
        super().__init__(message)
        self.code, self.message = code, message
        self.retry_after_s = retry_after_s
        self.details = details or {}
        self.fields = fields or {}

    def as_dict(self):
        return {'code': self.code, 'message': self.message, 'retry_after_s': self.retry_after_s,
                'details': self.details}


def busy(details=None):
    return WaymarkError('EDITOR_BUSY', BUSY_MESSAGE, retry_after_s=5, details=details)


def envelope(tool, *, summary, board=None, board_changed=False, changes=None, progress=None, truncated=False,
             error=None, partial=False, fields=None):
    """Every key is always present; tool fields follow the envelope keys."""
    env = {'contract': CONTRACT, 'server': {'name': 'waymark', 'version': __version__}, 'tool': tool,
           'ok': error is None, 'error': error.as_dict() if error is not None else None,
           'partial': bool(partial), 'summary': summary, 'board': board,
           'board_changed': bool(board_changed), 'changes': changes, 'progress': progress,
           'truncated': bool(truncated)}
    for k, v in (fields or {}).items():
        if k not in env:
            env[k] = v
    return env


class Capped:
    """Collects `truncated` across the lists of one reply."""

    def __init__(self):
        self.truncated = False

    def __call__(self, items, n):
        items = list(items)
        if len(items) > n:
            self.truncated = True
            return items[:n]
        return items
