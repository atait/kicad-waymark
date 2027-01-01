# Waymark

Waymark lets an AI agent route copper on the board you have open in KiCad's PCB editor, while you
watch. It is an MCP server for stock KiCad 10.0.x: no fork and nothing to build.

The agent says what to connect and how to steer it. Waymark's engine, octiroute, finds the path, checks that it is
legal, and writes it to the live board as one undo step. Placement, pin assignment, rules and saving stay yours.

![Waymark routing a dense two-layer board in KiCad: the unrouted connections turn into tracks and vias, step by step](docs/waymark-routing.gif)

## Why route this way

- **Nothing lands unchecked.** Every route is planned first, then checked twice: exact clearances in the engine,
  and kicad-cli's DRC after a zone refill. Copper that adds a new DRC error is not committed.
- **Every change is one Ctrl+Z.** A commit, a rip-up or a refill is a single undo step in KiCad, so a wrong
  route is cheap. Waymark never saves your file.
- **A refusal says why.** A route that can't be built comes back with a cause and what is in the way: an earlier
  route, a landmark, a pad, a thermal that would starve. The agent changes that instead of retrying.
- **DRC as a difference.** `board_status` compares the board with how the session found it: problems the routing
  added, other new problems, problems that were already there, and problems resolved. You can tell the agent's
  damage from your own waivers.
- **Intent, not coordinates.** The agent names endpoints, layers, landmarks ("via here") and lanes ("run along
  y = 12"). The engine owns the geometry. A ground or power net is one request: a tree that tees into the
  nearest copper of the net.
- **It looks upstream before it searches harder.** `diagnose` finds crossing buses, pads with no way out and net
  classes too wide for their gaps, in seconds and before any routing. When the real fix is a rotated part or two
  swapped pins, the agent proposes that to you.
- **Design trade-offs come to you.** When a via-free detour and a shorter route with vias are both legal and
  materially different, you get both with their numbers (a CHOICE), unless you authorised the default.
- **You can watch and point.** Routes appear in KiCad as they commit. A viewer pane shows each plan before it
  is written, `highlight` shows you what the agent means, and "route between what I selected" works.

## How it compares

| | Batch autorouter (Freerouting, KRT) | Agent drawing tracks itself (Konnect's copper tools) | Waymark |
|---|---|---|---|
| Unit of work | The whole board, or a list of nets | One segment or via | One connection or one net |
| Who decides order, layers and corridors | The router's cost function | The agent, by guessing coordinates | The agent, by intent; the engine finds the path |
| Legality | Checked by the router | Found afterwards from DRC | Checked before the write, engine and KiCad DRC |
| When it fails | Unrouted nets at the end | A DRC error to fix | A refusal with its cause, nothing written |
| Where the result lands | Imported or written back as a batch | The live board, a piece at a time | The live board, one undo step per commit |

**Beside Konnect.** Konnect is a general-purpose KiCad MCP server (schematic, parts, rules, board edits,
exports). Its copper tools draw a segment or a via at a time, with no planner or refill DRC behind each write.
Waymark does only copper. Run them side by side: Waymark for routing, Konnect for everything else, with Konnect's
drawing and file-saving DRC tools denied.

**Not an autorouter.** KRT (KiCadRoutingTools) is one: octilinear A*, rip-up and reroute, differential pairs and
fanout, run over a board from its CLI or plugin. Waymark doesn't finish a board by itself. The agent decides the
order, landmarks, layers and lanes of each connection, and you can inspect or undo each one.

## What it doesn't do

Through vias only. Walkaround, no shove. No arcs, differential pairs or length tuning. Custom `.kicad_dru` rules
are not modelled while planning (KiCad's DRC still applies them at the check). It doesn't move parts, create zones
or edit the schematic: that is Konnect's side, or yours.

## Tools

`board_status`, `render`, `query`, `diagnose`, `get_selection`, `highlight`, `snapshot_to_disk`, `check_copper`,
`route_batch`, `commit_copper`, `rip_up`, `refill_zones`. The contract is [docs/TOOLS.md](docs/TOOLS.md).

## Install

Needs KiCad 10.0.x (with kicad-cli) and a conda-style environment manager (micromamba, mamba or conda).

```sh
micromamba create -n waymark -c conda-forge python=3.12 pip
~/micromamba/envs/waymark/bin/python -m pip install /path/to/waymark        # this repo
```

That installs two commands into the env: `waymark-mcp` (the MCP server, stdio) and `octiroute` (the engine's own
CLI: `octiroute route|batch|check|elbow`, see `octiroute --help`).

In KiCad: **Preferences > Plugins > Enable KiCad API**, then open the board in the PCB editor. kicad-cli is found
on `PATH` or in `/Applications/KiCad/KiCad.app` (or set `WAYMARK_KICAD_CLI`).

## Register it in a project

In the project folder where you run Claude Code (usually the KiCad project folder):

1. **`.mcp.json`**: copy [examples/.mcp.json](examples/.mcp.json) and fix the two absolute paths: the `waymark`
   env's Python (`~/micromamba/envs/waymark/bin/python`, written out in full) and, if you use Konnect, its binary.
   Registering the interpreter by absolute path means the server runs in its own env whatever shell Claude Code
   starts from.
2. **`.claude/settings.json`**: merge in [examples/.claude/settings.json](examples/.claude/settings.json). It
   enables both servers, lets the read-only Waymark tools run without a prompt, and denies Konnect's copper
   drawing tools, its `refill_zones`, and its DRC tools that save the board first (`run_drc`,
   `get_drc_violations`). Add `mcp__waymark__route_batch`, `commit_copper`, `rip_up` and `refill_zones` to
   `allow` once you trust it; every one of them is a single undo step in KiCad.
3. **The skill**: copy `.claude/skills/waymark/` from this repo into the project's `.claude/skills/` (or into
   `~/.claude/skills/` for every project). It tells the agent how to work: plan, check, commit; never waive DRC;
   Konnect for non-routing work; rip up rather than draw around its own mistakes; refill zones at the end.
4. Start Claude Code in that folder, approve the project's MCP servers, and check `/mcp` lists `waymark` as
   connected with 12 tools.

Optional settings (`env` in `.mcp.json`): `WAYMARK_RUN_ROOT` (scratch directory, default
`~/.cache/waymark/runs`), `WAYMARK_FROZEN_NETS` (nets no tool may touch), `KICAD_API_SOCKET` (when several KiCads
run). See docs/TOOLS.md §5.

**KiCad on another computer**, with the agent on a remote machine or in a VM: see [docs/REMOTE.md](docs/REMOTE.md).

**The viewer pane.** Open `~/.cache/waymark/runs/pane.html` in a browser beside KiCad: it shows the latest
render, check or batch (planned copper outlined, problems marked) and reloads by itself.

## Five example prompts

1. "Route every open connection on `/abs/path/board.kicad_pcb`. Do the J1 connector escape first, dry-run each
   group before committing, and bring me any CHOICE with its numbers."
2. "Route between the two pads I have selected in KiCad, on B.Cu only, with a via at 41.2, 18.0 if it needs one."
3. "The /USB_D+ and /USB_D- routes are a mess: rip them up and route them again side by side along the lane
   y = 12 mm from x = 20 to x = 45."
4. "Why won't /VBUS reach C4? Highlight what blocks it and tell me what you'd move."
5. "Routing's done: refill the zones, then tell me what is still open or new in DRC. Don't save; I'll save."

## Tests

```sh
~/micromamba/envs/waymark/bin/python -m pip install '/path/to/waymark[test]'
~/micromamba/envs/waymark/bin/python -m pytest tests                  # unit tests: no KiCad needed
```

The unit tests run on saved board strings with a fake KiCad. The tests marked `drc` call the real kicad-cli
when it is installed. The **live smoke test** needs KiCad 10.0.x running with a board *copy* open (it adds
undo steps, leaves the copper as it found it, never saves), for example the unit tests' fixture board:

```sh
mkdir -p /tmp/wm && cp tests/data/konnect-multivibraror-v1.kicad_p{cb,ro} /tmp/wm/
open -a "/Applications/KiCad/PCB Editor.app" /tmp/wm/konnect-multivibraror-v1.kicad_pcb
python tests/smoke_live.py            # or: WAYMARK_LIVE=1 python -m pytest tests/test_live.py -s
python tests/smoke_live.py --busy     # + EDITOR_BUSY: arm the router in KiCad when it asks, then Esc
```

## Benchmark

- `bench/reply_sizes.py BOARD [--later BOARD2]` replays typical calls on a board copy (fake KiCad, real DRC) and
  prints each reply's size.

## License

Apache License 2.0; see [LICENSE](LICENSE). Copyright 2026 Alex Tait.
