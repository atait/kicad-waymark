"""Tool groups. Each module exports TOOLS = [Tool(...)]; server.py collects them.

read.py (board_status, render, snapshot_to_disk), select.py (highlight, get_selection), edit.py
(check_copper, commit_copper, rip_up, refill_zones) and routing.py (route_batch).
"""
from dataclasses import dataclass, field
from typing import Callable, Optional

BOARD = {'type': 'string'}


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    handler: Callable


@dataclass
class Result:
    summary: str
    fields: dict
    image: Optional[str] = None        # PNG path, sent as MCP image content
    nets: tuple = field(default_factory=tuple)   # nets this call worked on


def schema(properties, required=('board',)):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


def published(s, root=True):
    """The schema as tools/list publishes it: a nested object whose fields carry no descriptions is shown as its
    shape in one line ("{layer, x1, y1, x2, y2, width}", optional fields with ?), which keeps the tool text small.
    Calls are still validated against the full schema, so a malformed one gets the same BAD_INPUT."""
    if isinstance(s, list):
        return [published(x, False) for x in s]
    if not isinstance(s, dict):
        return s
    props = s.get('properties')
    if not root and props and not any('description' in v for v in props.values()):
        need = set(s.get('required', ()))
        shape = '{' + ', '.join(k if k in need else f'{k}?' for k in props) + '}'
        desc = s.get('description')
        return {'type': 'object', 'description': desc if desc and '{' in desc else f'{desc} {shape}' if desc else shape}
    out = {}
    for k, v in s.items():
        if k == 'properties':
            out[k] = {name: published(sub, False) for name, sub in v.items()}
        elif k in ('items', 'oneOf', 'anyOf'):
            out[k] = published(v, False)
        else:
            out[k] = v
    return out
