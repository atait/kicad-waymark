# Waymark tool contract

**Version 1.4** (`contract` in every reply). The agent-facing contract of the MCP server `waymark`: twelve tools that
read, query, diagnose, route, check, commit and rip up copper on the board open in KiCad's PCB editor, on stock KiCad 10.0.x.

**Units.** mm, in KiCad board coordinates (y points down); angles in degrees. Coordinates to 1 nm (6 decimals).
Layers use KiCad's names (`F.Cu`, `In1.Cu`, `B.Cu`).

**Contents:** 1 At a glance · 2 Tools · 3 Shared schemas · 4 Behaviour rules · 5 Settings · 6 Changes

---

## 1. At a glance

| Tool | Group | Purpose | Writes to the board |
|---|---|---|---|
| `board_status` | read | Open connections, open problems, the DRC difference since the session start; rules, capabilities and routes on request | No (DRC on a temp copy) |
| `render` | read | PNG of a board region (or a plan's extent) with the last checked copper overlaid, to a file and the viewer pane; the image only on request | No |
| `get_selection` | read | The items the human has selected in KiCad, as references | No |
| `highlight` | read | Selects existing items in the editor for the human, until the next call | No: a selection, not undo-tracked |
| `snapshot_to_disk` | read | Writes the live board to a scratch file for the agent's own scripts | No |
| `query` | read | Pads, tracks, vias, zones and parts near a point, in a rectangle, or of one part | No |
| `diagnose` | read | Checks before any search: crossing buses, walled-in pads, net classes too wide for their gaps, what a plan would block | No |
| `check_copper` | check | octiroute's exact checker plus a refill DRC on copper the agent designed | No (temp copy) |
| `route_batch` | routing | Plans connections (or whole nets) in order; commits each REACHED route as its own undo step | Yes: one undo step per route |
| `commit_copper` | edit | Commits agent-designed copper that passes `check_copper` | Yes: one undo step |
| `rip_up` | edit | Removes a route, the copper between two pads, listed items, or a region; vias included | Yes: one undo step |
| `refill_zones` | edit | KiCad's own Fill All Zones | Yes: one undo step |

octiroute is the engine (planning) and the exact checker; kicad-cli's refill DRC is the authority. Nothing is
ever saved (§4.6).

---

## 2. Tools

### 2.0 Rules every tool follows

**Parameters**
- `board` (string, required on every tool) is the absolute path of the `.kicad_pcb` the agent means. The server
  compares it with the document open in KiCad's PCB editor and refuses with `WRONG_BOARD` if they differ.
- Unknown parameters are refused with `BAD_INPUT`, never ignored. Calls are validated against the full schema;
  `tools/list` shows nested objects by their shape (`{layer, x1, y1, x2, y2, width}`, `?` = optional) to keep
  the tool text small.

**Replies**
- Every reply is one JSON object, the envelope (§3.1), sent as MCP structured content and as the same JSON in a
  text block. `render`'s PNG is MCP image content beside it.
- A reply is compact: a one-line `summary`, then structured fields. Long lists are capped and set `truncated`.
- A route the engine refuses is not an error: it is a route result with status `BLOCKED` and a refusal (§3.4).
  Errors (§3.9) are for calls that couldn't do their work.

**Board state**
- Every call reads the live board with kipy `get_as_string` (unsaved edits included; works in every editor state).
- The server fingerprints the string. If it changed since the previous call and the server didn't change it,
  the reply has `board_changed: true` and a short diff by net (§4.7).

**Selection.** At the start of every call the server clears any highlight it set, and gives the human's own
selection back (§4.2).

**What no tool ever does:**
- save the user's file (§4.6);
- write inside the project folder (scratch files go to `WAYMARK_RUN_ROOT`, §5);
- move or delete a locked item, or any item of a frozen net (§4.5);
- leave a commit open: every commit is wrapped in `try/finally: drop_commit`.

**Ids.** Committed routes get `r<n>` (for `rip_up route_id`), checks and uncommitted plans get `c<n>` (for
`commit_copper check_id`). Both last while the server runs on this board; a restart, or KiCad opening another
board, starts a new record.

### 2.1 `board_status`

**Purpose.** What is still open, and what changed in DRC since the session started. A refill DRC on a temp copy
(reused while the board is unchanged); never saves.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `board` | string | required | |
| `nets` | [string] | all | Limits the reply to these nets, and lists every one of their connections |
| `sections` | [`open` \| `drc` \| `rules` \| `capabilities` \| `routes`] | [`open`, `drc`] | What to include |
| `detail` | `brief` \| `full` | `brief` | `brief`: lines; `full`: JSON objects, nothing summarised |

**Returns**, always: `open_problems` {`now`, `unconnected`, `new_drc_errors`, `start`, `best`} (§4.3), `kicad`
(which KiCad, version and socket), `drc_seconds`, `drc_reused_from_call`, `detail`, `sections`. Then per section:

| Section | `brief` | `full` |
|---|---|---|
| `open` | Up to 40 open connections (or any number with `nets`): `open`, a line each (`"/DIS: U1.7 (120.475, 109.365 F.Cu) -> R2.1 (…), 5.03 mm"`). More, without `nets`: `nets`, a line per net with the most open (`"GND [Power]: 85 open, 2 done; shortest U1.3 -> C4.2 1.2 mm"`), the rest by name and count in one line; `open_summarised` says which | `unconnected` [{`net`, `from` {`pad`, `x`, `y`, `layers`}, `to` {…}, `distance_mm`, `net_class`}] (a zone island gives `pad: null`), `by_net` [{`net`, `open`, `done`, `net_class`, `width`, `clearance`, `via` [d, drill], `frozen`}] |
| `drc` | `drc`: the difference against the session's first DRC (§4.3), as lines: each new routing-relevant problem in full; then one line of counts each for new other problems, problems unchanged since the start, and problems resolved since | `new_drc` [problem], `drc_problems` (every counted problem, new or not), `drc_resolved` [problem] |
| `rules` | `rules`: a line per netclass and one for the board minimums, locked items and frozen nets | `rules` {`netclasses` [{`name`, `width`, `clearance`, `via`, `nets`}], `board` {`min_clearance`, `edge`, `hole`, `hole_to_hole`}}, `frozen` {`nets`, `locked_items`} |
| `capabilities` | `capabilities` (§3.8) | the same |
| `routes` | `routes`: a line per committed route (`"r3 U1.3 -> C4.2 (GND; 4 items)"`) | `routes` [{`route_id`, `name`, `nets`, `items`}] |

With `open`, when an open connection ends on a pour: `islands`, where the net's cut-off pieces are (§4.11). An open
line calls such an end "a piece of the pour": KiCad reports the zone's anchor there, not the piece. `routes` lists
routes that still have copper on the board, of `nets` when given. With `detail: "full"` each list holds at most 100
entries and the DRC lists only problems naming one of `nets`.

**Errors:** `WRONG_BOARD`, `NO_BOARD`, `BAD_INPUT` (unknown net), `TIMEOUT` (the DRC took over 60 s).

### 2.2 `render`

**Purpose.** A picture of copper that may not exist on the board yet: written to a PNG and to the human's viewer
pane; returned to the agent only when asked.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `region` | {`x1`, `y1`, `x2`, `y2`} \| {`around`: pad ref or uuid, `margin`} \| {`plan`: `"last"` or a check id, `margin`} | whole board | `around`: margin default 3 mm. `plan`: the extent of that plan's copper (the last check or batch, or a `c<n>`), margin default 2 mm, drawn over the dimmed board |
| `layers` | [string] | all copper | Drawn overlaid, one colour per layer |
| `nets` | [string] | none | Emphasised; others dimmed |
| `overlay` | `last` \| `none` | `last` | The copper of the last `check_copper` or `route_batch`, outlined, problems marked x |
| `image` | bool | false | true: the PNG comes back as image content, fitted to 1000 px |
| `px_per_mm` | number | fits 1000 px (image) or 2000 px (pane only) | |

**Returns:** `fill_stale` (the zone fills drawn are older than the copper: they are the live board's, and DRC
judges a refilled copy; the title says so too, and `refill_zones` brings them up to date), `png_path`, `pane_updated`, `region`, `layers`, `overlay` (`last`, `plan` or `none`), `size_px`,
`ratsnest` (open connections drawn dashed, from the last DRC of this board), `seconds`; with `image: true`, the
PNG as image content.
**Errors:** `WRONG_BOARD`, `NO_BOARD`, `BAD_INPUT` (empty region, unknown layer, net or plan).

### 2.3 `check_copper`

**Purpose.** Checks copper the agent designed, before it is committed: octiroute's exact checker, then a refill
DRC on a temp copy with the copper added, compared with the board alone. Writes nothing.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `net` | string | required with `tracks`/`vias` | |
| `tracks` | [{`layer`, `x1`, `y1`, `x2`, `y2`, `width`}] | [] | |
| `vias` | [{`x`, `y`, `size`, `drill`}] | [] | Through vias |
| `routes` | [{`net`, `name`?, `tracks`, `vias`}] | — | Instead of `net`/`tracks`/`vias`: several routes, each an obstacle to the others |
| `drc` | bool | true | false: the exact checker only |

**Returns:** `check_id`; `ok_copper` (no error-severity problem from the checker and no new DRC error: the verdict
on the copper; the envelope's `ok` only says the call worked); `problems` [problem] (clearance, edge, keepout,
mask aperture, not 45°, acute corner, via); `warnings` [problem] (same-net overlap, hygiene, via in pad);
`drc` {`ran`, `seconds`, `reused`, `new` [problem], `resolved` [problem], `closes` {net: n} (how many fewer
open connections each net would have: a projection, so counts only, never names), `landed` (§4.11), `unconnected_after`,
`pour_islands`}; `open_problems_if_committed`; `open_problems_now`; `pour_islands`;
`notes`; `fingerprint`; `pane_updated`, `png_path`.

`pour_islands` lists pours the copper cuts apart (a net's pads no longer joined by its refilled pour), each with
a message naming where; the summary says `POUR ISLANDS`.

**Errors:** `WRONG_BOARD`, `NO_BOARD`, `BAD_INPUT` (malformed track, unknown layer or net), `TIMEOUT`.

### 2.4 `highlight` and `get_selection`

**`highlight`** points the human at existing items with the editor's selection highlight.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `items` | [REF.PAD \| REF.PAD@x,y \| uuid] | — | Exactly one of `items` / `region` |
| `region` | {`x1`, `y1`, `x2`, `y2`, `layers`?, `nets`?} | — | Every track, via and pad touching it |
| `hold` | `next_call` \| `call` | `next_call` | `next_call`: until the next Waymark call starts; `call`: for `seconds`, cleared before the reply |
| `seconds` | number | 3 | With `hold: "call"` only; at most 10 |

**Returns:** `selected`, `items` [{`kind`, `ref`, `uuid`}], `hold`, `replaced_human_selection`,
`human_selection_saved`. **Errors:** `EDITOR_BUSY` (selection changes need an idle editor, §4.1), `WRONG_BOARD`,
`BAD_INPUT` (no such item), `UNKNOWN_ROUTE` (a route id: use `rip_up dry_run` to show a route).

**`get_selection`** ("route between the pads I've selected") returns `count`, `items` [{`kind` (`pad` \| `track`
\| `arc` \| `via` \| `footprint` \| `zone`), `ref`, `uuid` (null for pads), `net`, `layer`, `layers`, and the
geometry (`x`, `y`; `x1`…`y2`, `width`; `size`, `drill`)}], `pads` [REF.PAD], `nets`, `counts` {kind: n}, `other`
[uuid] (selected items it doesn't map, such as graphics). Read-only; works in every editor state. The frame
clears Waymark's own highlight first, so the reply is the human's selection.

### 2.5 `route_batch`

**Purpose.** Routes many connections in one call. It plans them in the order given, each later one treating the
earlier ones as obstacles, and commits each REACHED route as its own undo step.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `connections` | [connection or net entry] | required, 1–100 | In order |
| `defaults` | connection fields | {} | Applied to every connection that doesn't set its own (every field but `from`, `to`) |
| `dry_run` | bool | false | Plan, check and DRC; commit nothing |
| `stop_at_first` | `never` \| `blocked` | `never` | `blocked`: after the first connection that isn't REACHED or CHOICE, the rest are NOT_TRIED |
| `on_choice` | `hold` \| `use_default` | `hold` | §4.4 |
| `max_holds` | int | 3 | At most this many CHOICE holds per call (§4.4) |
| `time_budget_s` | number | 110 | The whole call, planning, DRC and commits together (§2.5 step 0); at most 300. The default keeps the call under the client's ~120 s tool-call limit |
| `detail` | `brief` \| `ids` \| `full` | `brief` | `brief`: one line per connection (`lines`); `ids`: also `created` {route_id: {`tracks`, `vias`} [uuid]}; `full`: every route result (`connections`), with its created uuids |

Connection fields:

| Field | Type | Default | Notes |
|---|---|---|---|
| `from` | endpoint (§3.2) | required | |
| `to` | endpoint \| `"copper"` | required | `"copper"`: the nearest copper of the net not yet joined to `from` (a via, or a point on a track; this call's earlier plans count) |
| `net` | string | from the pads | Only when neither end is a pad |
| `name` | string | `"FROM -> TO"` | How later refusals refer to this connection |
| `landmarks` | [landmark] (§3.2) | [] | Pinned, in order |
| `layers` | [string] | all copper | Allowed layers |
| `lanes` | [lane] (§3.2) | [] | Soft corridors |
| `width` | mm | the netclass | |
| `via` | [size, drill] | the netclass | |
| `vias` | bool | true | false = no vias |
| `via_in_pad` | bool | false | |
| `time_budget_s` | number | 10 | Per connection; at most 60 |

Net entry (a whole net, §4.17): `{net, topology?, pads?, hub?, trunk?}` and no `from`/`to`; it becomes one
connection (a *leg*) per piece of the net to join, each planned, checked and committed like any other.

| Field | Type | Default | Notes |
|---|---|---|---|
| `net` | string | required | |
| `topology` | `steiner` \| `chain` \| `star` \| `trunk` | `steiner` | §4.17 |
| `pads` | [REF.PAD] | every pad of the net | Join these only; for `chain`, the order (at least two) |
| `hub` | REF.PAD \| {x, y, layer} | | `star`: where every pad goes |
| `trunk` | {`route_ids`} \| connection | | `trunk`: committed routes of this session, or a connection (with its own `landmarks`, `lanes`) planned first |
| `layers`, `lanes`, `width`, `via`, `vias`, `via_in_pad`, `time_budget_s` | | | For every leg (`time_budget_s` per leg) |

`landmarks` belong to one connection: on a net entry they are an error (give them to the trunk).

**Behaviour**
0. Time. The call keeps time for its DRC (up to two, estimated from this board's earlier ones), commits and pane
   out of `time_budget_s`, and plans in the rest. A connection is started only if its own `time_budget_s` (plus
   the 2 s via-free try) fits what is left; the first always starts. From the first that doesn't fit, the rest
   are `NOT_TRIED`, the reason is in `notes`, and `not_tried_estimate` says what they need.
1. Plan each connection in order with octiroute. Copper planned earlier in the call is an obstacle, and a
   refusal names it as `planned` with its `route`. A net entry's legs are planned one after another, each on the
   copper the earlier ones left (§4.17).
2. Run the exact checker on each plan. A plan the engine flags itself is BLOCKED `check_failed` and isn't
   reserved for later connections. A checker problem that names no item (an acute corner, a segment off 45°)
   becomes a blocker of kind `unknown`; one at a landmark sets `illegal_target`.
3. Run one refill DRC on a temp copy holding every REACHED route. A connection whose copper is in a new DRC error
   becomes BLOCKED (reason `drc`), its copper dropped, and the DRC re-run once on the rest: at most two refill
   DRCs per call. A violation that names none of the planned items goes to the route whose copper is nearest it,
   and its message says so. A net's leg that tees into a route dropped in steps 2, 3 or 5 is dropped with it
   (`NOT_TRIED`, `error` "not committed: it tees into <route>…"), and so on down the tree.
4. Hold any connection with a material alternative as CHOICE (§4.4).
5. If the live board changed while planning (the human edited), re-check every route still to commit against the
   fresh board; one that fails is BLOCKED `check_failed` (note "the board changed while planning").
6. Commit each remaining REACHED route as its own kipy commit, message `Waymark: route <net> <from> -> <to>`, so
   each is one undo step with its own `route_id`. Every created item is read back from the live board (`verified`).
7. Measure open problems once, at the end (§4.3).

**Returns:** `connections` [route result (§3.3)] (with `detail: full`) or `lines` [string] (brief), one per
connection or leg, in order (a leg's line starts `<entry>.<leg>`); counts `committed`, `undo_steps`, `choices`, `choices_past_cap`, `blocked`, `errors`,
`not_tried`; `drc` {`runs`, `seconds`}; `open_problems` {`before`, `after`, `after_source` (`measured`, or
`projected` when both DRCs were used and the committed copper differs from the last DRC's)}; `seconds`;
`dry_run`; `verified` {`ok`, `mismatches`} (null when nothing was committed); `notes`; `pour_islands`;
`pane_updated`, `png_path`; what the commits closed (§4.15): `closed`, `closes_verified`, and with `detail: "full"` `closes` (brief: named in the summary); `route_ids`
(the committed routes, in order); `not_tried_estimate` (null, or {`connections`, `typical_s` (at this call's
median pace), `at_most_s` (their budgets), `calls` (how many more calls of this budget)}); `detail`.

Every REACHED or CHOICE route that wasn't committed (a dry run, a hold, a busy editor) carries a `check_id`, and
a CHOICE's via-free side has its own (`via_free.check_id`): `commit_copper(check_id)` commits exactly that copper
without pasting it back, while the board is unchanged.

**Errors:**
- `EDITOR_BUSY`, with `partial: true`. Routes committed before the editor became busy stay committed; every later
  route comes back with its planned copper and `committed: false`. `error.details` has `committed` [route_id] and
  `not_committed` [name]; the envelope carries the full result.
- `WRONG_BOARD`, `NO_BOARD`, `TIMEOUT`, `BAD_INPUT` (a malformed call). A bad endpoint in one connection makes
  only that connection `ERROR`; the rest still run.

### 2.6 `commit_copper`

**Purpose.** Commits copper the agent designed itself (or a plan held by `route_batch`), as one undo step, once it
passes the check. The path for geometry the engine can't find: buses, nesting, via fields.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `net`, `tracks`, `vias` | as `check_copper` | | Or `routes` (several nets, still one undo step) |
| `check_id` | string \| [string] | none | Alone (no copper): commits exactly the copper of those checks, refused if the board changed since. With copper: if identical and the board unchanged, its DRC is reused |
| `message` | string | `Waymark: copper <net>` | Undo text |
| `detail` | `brief` \| `ids` \| `full` | `brief` | `brief`: `created` as counts; `ids`: as uuids; `full`: uuids and the whole `check` block always |

**Behaviour.** Always re-runs the exact checker; re-runs the refill DRC unless `check_id` covers this exact
copper on this exact board; commits only with no error-severity problem. New DRC warnings (e.g.
`isolated_copper`) don't block the commit; they are reported. If the human edits during the check, it checks
again on the new board before writing.

**Returns:** `status` (`COMMITTED` \| `REFUSED`), `route_ids` (one per route), `created` {`tracks`, `vias`}
(counts; uuids with `detail` `ids` or `full`), `undo_message`, `check` (as `check_copper`; when the commit's
`check_id`s cover this exact copper and the new check found what they found, only {`check_id`, `ok_copper`,
`same_as` [the ids], `drc_reused`}), `refusal` (null, or reason `check_failed` / `drc`, §3.4),
`verified`, `pour_islands`, `open_problems` {`before`, `after`}, and what the commit closed (§4.15): `closed`
{net: n}, `closes` [{`net`, `from`, `to`}], `closes_verified`.

**Errors:** `EDITOR_BUSY` (nothing written; the check result is still in the reply), `WRONG_BOARD`, `FROZEN`,
`BAD_INPUT` (unknown or failed `check_id`, a stale one alone), `TIMEOUT`.

### 2.7 `rip_up`

**Purpose.** Removes copper in one call and one undo step, vias included. Give exactly one selector:

| Selector | Removes |
|---|---|
| `route_id` (string or [string]) | The tracks and vias that route committed. Items edited or deleted since are skipped and listed |
| `net` + `between` [padA, padB] | The tracks and vias on the shortest copper path between two pads of the net, with dangling stubs on it. A path that also serves a third pad or a zone is `BAD_INPUT` naming it. `net` alone is `BAD_INPUT` |
| `items` [uuid] | Exactly those tracks and vias |
| `region` {`x1`, `y1`, `x2`, `y2`, `layers`?, `nets` \| `all`} | Every track touching the rectangle and every via centred in it, of the nets given; `all: true` takes every net. One of `nets` / `all` is required (`BAD_INPUT` otherwise) |

Also `dry_run` (bool): highlight what would go (until the next call) and count it by net, removing nothing; and
`detail: "ids"`: also list the removed uuids (`removed.uuids`).

**What it disconnects.** The dry run and the removal both say what the removal does to each net's pads:
`disconnects` [{`net`, `pieces` [before, after], `cut_off` [pad] (12 at most, `more` counts the rest), `text`}],
one entry per net whose pads end up in more pieces ("+5V: 1 piece becomes 2, cuts off C7.1"), and the summary
repeats it. Of a piece that splits, the part with the most pads is taken as staying. Empty when the copper
served nothing (a stub) or another path still joins the pads. Fills count as the board holds them.

**Behaviour**
- A via this removal leaves with no track of its net is removed too, unless it joins a zone of its net
  (stitching) or a kept locked track.
- Pads, zones, footprints and graphics are never removed, nor are locked items or items of frozen nets:
  - **one connection** (`route_id`, `net` + `between`): if any of its items is locked, the call is refused with
    `LOCKED` and nothing is removed; a connection comes off whole or not at all;
  - **a region or item list:** the unlocked items go, locked ones are kept and listed in `kept_locked`;
  - items of frozen nets are kept and listed in `kept_frozen`, whatever the target.

**Returns:** `removed` {`tracks`, `vias`, `by_net` {net: {tracks, vias}}, `uuids` (with `detail: "ids"`)}, `disconnects`, `kept_locked`, `kept_frozen`,
`skipped`, `undo_message`, `dry_run`, `notes`, `open_problems` {`before`, `after`}.

**Errors:** `EDITOR_BUSY` (removal needs a commit, `dry_run` the selection), `LOCKED` (`details.locked`
[{`uuid`, `kind`, `net`, `ref`, `layer`}]), `UNKNOWN_ROUTE`, `BAD_INPUT`, `WRONG_BOARD`.

### 2.8 `refill_zones`

**Purpose.** Refills every zone of the live board (KiCad's own Fill All Zones), so the pours the human sees match
the copper. One undo step, which KiCad names "Fill Zone(s)". Run it once at the end of the routing. The refill is
the server's change, so the next call doesn't report `board_changed`.

**Returns:** `refilled` (false when the board has no zones), `zones`, `seconds`, `undo_message`,
`board_changed_by_fill`. **Errors:** `EDITOR_BUSY` (nothing refilled), `WRONG_BOARD`, `NO_BOARD`.

### 2.9 `snapshot_to_disk`

**Purpose.** Writes the live board string, with the `.kicad_pro` and any `.kicad_dru` beside it, to `path`
(an absolute directory, or a `.kicad_pcb` path), which must be outside the project folder, for the agent's own
scripts. Read-only on the board. **Returns:** `files` {`pcb`, `pro`, `dru`}, `fingerprint`. **Errors:**
`WRONG_BOARD`, `NO_BOARD`, `BAD_INPUT` (a path inside the project folder, relative, or not writable).

### 2.10 `query`

**Purpose.** What is where, for geometry questions (instead of parsing a snapshot): read-only, from the live
board, exact shapes. Give exactly one of `near`, `region`, `part`; or `nets` alone, for the whole board.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `near` | {`x`, `y`, `radius`} | radius 1 mm | Items whose copper comes within `radius` of the point, nearest first, each with `distance` (0 = on it) |
| `region` | {`x1`, `y1`, `x2`, `y2`} | | Items touching the rectangle (parts: their origin inside it), by position |
| `part` | string \| [string] | | `REF`, or several: each part (`footprint`), its pads in pad-number order, and the tracks and vias touching them (copper joining two of the parts is listed once) |
| `layers`, `nets` | [string] | all | Filters. `"<no net>"` in `nets`: copper with no net |
| `kinds` | [`pad` \| `track` \| `via` \| `zone` \| `footprint`] | all | |
| `limit` | int | 100 | At most 1000; `truncated` when more |

**Returns:** `items`, `counts` {kind: n}. Items:
- pad: `ref` (`REF.PAD`, or `REF.PAD@x,y` when the number repeats), `number`, `net`, `function` (pin function),
  `pintype`, `layers`, `x`, `y`, `size` [w, h], `angle`, `shape`, `uuid`;
- track (and arc): `net`, `layer`, `x1`, `y1`, `x2`, `y2`, `width`, `uuid`, `route` (the `r<n>` Waymark committed it
  as, or null), `locked`;
- via: `net`, `x`, `y`, `size`, `drill`, `uuid`, `route`, `locked`;
- zone: `net`, `layers`, `name`, `contains` (the `near` point is inside its outline);
- footprint: `ref`, `x`, `y`, `angle`, `side` (`F` \| `B`), `locked`, `uuid` (and `pads`, for `part`).

**Errors:** `WRONG_BOARD`, `NO_BOARD`, `BAD_INPUT` (not exactly one of near/region/part, unknown part, layer or net).

### 2.11 `diagnose`

**Purpose.** Cheap, read-only checks that predict the failures a search finds the slow way: a reversed bus, a pad
with no way out, a net class too wide for the gaps it must use, a plan that walls in connections still open;
and, for rework, the copper that no longer leads anywhere.
Seconds on a large board; it never changes anything.

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `checks` | [`bus_order` \| `escape` \| `netclass_fit` \| `dead_copper` \| `impact`] | all but `impact`; with `plan`, all | |
| `plan` | string \| [string] | none | For `impact`: check ids (`c<n>`, from `check_copper` or a dry run) or `"last"` |
| `nets` \| `parts` \| `region` {`x1`, `y1`, `x2`, `y2`} | | all open connections | The scope: connections of these nets, with an end on these parts, or with an end in the rectangle. At most one. `dead_copper` looks at copper, not open connections: of these nets, within 1 mm of these parts' pads, or touching the rectangle |
| `limit` | int | 30 | Findings listed, most severe first; `truncated` when more |

**Returns:** `findings` [finding], `counts` {"check/kind": n}, `seconds` {per check, `setup`, `impact_grid`,
`total`}, `checks`, `scope` {`connections`, `pads`, `nets`, `layers` (the signal layers used: copper layers less
than half covered by zones), `impact_connections_tried`}.

**Finding:** `check`, `kind`, `severity` (`high` \| `medium` \| `low`), `parts`, `pads`, `region` {x1…y2},
`evidence` (numbers, below), `suggestion` {`who` (`human` \| `Konnect` \| `Waymark`), `text`}.

| Check | Kinds | How | Evidence |
|---|---|---|---|
| `bus_order` | `crossing_bus` | Open connections grouped by the part on one side and the part, or tight group of parts, on the other (far parts closer to each other than half their distance from this one; parts with a single net dropped when others have two or more); 3+ nets. Each side's pads are ordered across the bus (perpendicular to the line between the two sides' centres); pairs ordered differently are crossings. When every pad on one side has a pin function of one interchangeable family (GPIO*n*/GP*n*/IO*n*/P*Xn*; ESD channels D*n*±/CH*n*; ADC*n*/AIN*n*; a trailing `_<pad number>` ignored), the nets could be reassigned to remove every crossing: said, marked `needs_confirmation` | `nets`, `crossings`, `max_crossings`, `order_a`, `order_b`, `side_a`, `side_b`, `distance_mm`, `swappable_a`/`_b` {`family`, `functions`, `crossings_after_swap`, `needs_confirmation`} |
| `escape` | `no_escape`, `one_escape`, `shared_escape` | For each open pad, a stub at the net's width from the pad's centre out past its copper (by 2 × (width + clearance), at least 0.6 mm) in each of the 8 octilinear directions, on its signal layers, checked exactly (pairwise clearances, edge, holes); then whether a via of the net's class fits at the stub's end. `shared_escape`: two open pads of different nets within 2.5 mm whose only way out is the same direction, where the corridor past their stubs is narrower than two tracks need | `free_directions`, `width`, `clearance`, `layers`, `blocked_by` [refs], `via_at_end` (`fits`, or {ref, gap, need}); `shared_escape`: `direction`, `corridor_mm`, `two_tracks_need_mm`; `swappable` / `swappable_with` when the pins look interchangeable |
| `netclass_fit` | `pad_exit`, `gap`, `via` | Only nets wider than the narrowest class (width + 2 × clearance, then via). `pad_exit`: the net leaves one of its open pads one way or none at its class, more at the narrowest class. `gap`: on the straight line between an open connection's ends, the gaps between pairs of other pins it passes between (centres within 3 mm, on a signal layer): those its class can't pass but the narrowest class can (2 or more, or all of them). `via`: no class via fits at any exit, a narrowest-class via does | `net`, `class`, `class_from` (the pattern or assignment that gave the class), `width`, `clearance`, `exits`/`narrow_exits`; `gates_on_path`, `gates_too_narrow`, `example`, `gap_mm`, `needs_mm`, `narrow_needs_mm`; `via`, `narrow_via` |
| `impact` | `cut`, `lengthened`, `pour_cut` | A coarse grid (0.5 mm) of the board's signal layers: a cell is taken by the copper of any net it lies within half the narrowest width plus its clearance of. For each open connection not of a plan net whose window (its ends' box grown by max(5 mm, 0.3 × its length)) meets the plan: the shortest path (8 directions, vias 1.5 mm) from its ends' exact escape stubs, before and with the plan's copper; a stub the plan comes too close to is closed. `cut`: a path before, none after (within the window); `lengthened`: more than 20 % and 2 mm longer. `pour_cut`: each fill that the plan's copper of another net crosses is cut by that copper grown by its clearance and 0.13 mm; pads of the pour's net left on a piece other than the largest are named (`high` when a pad has no other layer). An estimate, not a refill | `net`, `before_mm`, `after_mm`, `ratio`, `window_mm`, `plan`; `pour_cut`: `net`, `layer`, `piece_mm2`, `pads`, `plan` |
| `dead_copper` | `dead_end`, `floating` | Each net's pads, tracks, vias and fills (the DRC's refilled copy when there is one; a zone not yet filled by its outline) joined where they overlap on a shared layer. A track or via is dead when it is on no path between two of the net's pads or fills: what a footprint change, a moved part or a partial rip-up leaves. A loop, a second tie between two pads and a via joining fills on two layers are on such a path and are not listed. Touching dead items are one finding, always `low`; `floating` touches nothing live. Frozen nets are left out | `net`, `tracks`, `vias`, `length_mm`, `hangs_off` [pad \| `track` \| `via` \| fill], `items` [uuid] (20 at most, for `rip_up items`), `more_items` |

**Errors:** `WRONG_BOARD`, `NO_BOARD`, `BAD_INPUT` (impact without plan, an unknown check id, net or part, more
than one scope).

---

## 3. Shared schemas

Every key listed is always present: null, [], false or 0 when it has no value.

### 3.1 Envelope

| Key | Type | Meaning |
|---|---|---|
| `contract` | `"1.0"` | This document's version |
| `server` | {`name`: `"waymark"`, `version`} | |
| `tool` | string | |
| `ok` | bool | False exactly when `error` is set |
| `error` | null \| error (§3.9) | |
| `partial` | bool | The call did part of its work before the error; that part is in the reply |
| `summary` | string | One line |
| `board` | string | The open board's path |
| `board_changed` | bool | §4.7 |
| `changes` | null \| {`by_net` {net: {`tracks` [+added, −removed], `vias` [+, −]}}, `footprints_moved` [ref], `detached` [{`pad`, `net`, `at` [x, y], `items` [uuid]}] (§4.7; at most 20 pads), `rules` (null \| {`nets` [nets whose live class differs from the saved file], `live`}), `more_nets` (only when more than 20 nets changed: `by_net` then holds the 20 that changed most)} | When `board_changed`; `rules` when the net classes or design rules changed (§4.14) |
| `progress` | {`open_problems`, `start`, `best`} | §3.7 |
| `truncated` | bool | A list in this reply was capped |
| *tool fields* | | §2 |

### 3.2 References: endpoints, landmarks, lanes, items, regions

**Endpoint**
- `"REF.PAD"`: all pads sharing that name form one target; the result's `from_pad`/`to_pad` say which was used,
  as `REF.PAD@x,y`.
- `"REF.PAD@x,y"`: one copy of a shared pad name.
- `{x, y, layer?}`: a point on copper of the net. It takes the layers of the net's copper under it; a point with
  no copper of the net and no `layer` is an error.
- `to: "copper"`: the nearest copper of the net not yet joined to `from`.
- `to: "pour"`: one stitch into the net's main pour (§4.11).

**Landmark** `{x, y, layer?, layers_after?}`
- The route passes exactly through it.
- With `layer`, the route leaves the landmark on that layer; if it arrives on another, the via is exactly at the landmark.
- `layers_after` limits the layers from this landmark to the next (or the end): "B.Cu only after this landmark".
- A landmark inside another item's clearance is refused before any search (`target_illegal`, `illegal_target` set).

**Lane** (soft) `{path: [[x, y], …], layer?, half_width?, strength?}`
- Inside the corridor (path ± `half_width`, default track width + clearance), on its layer (or any), a mm of track
  costs `(1 − strength) ×` normal; `strength` 0–1, default 0.5 (1 counts as 0.95).
- Leaving a lane is not a refusal. The result reports per lane `inside_mm`, `lane_mm`, `followed_mm` and `left`.

**Items:** pads by `REF.PAD`; tracks and vias by full uuid; committed routes by `route_id` (`r<n>`).
**Region:** `{x1, y1, x2, y2, layers?, nets?}`.

### 3.3 Route result

One per connection of `route_batch` (`detail: full`).

| Key | Type | Meaning |
|---|---|---|
| `connection` | int | Index in the batch (a net entry's, for its legs) |
| `leg` | int \| null | A net entry's leg, in planning order; null for a plain connection |
| `choice` | null \| `held` \| `default_authorised` \| `default_committed_at_cap` | How a material alternative was handled (§4.4) |
| `name`, `net`, `from`, `to` | string | As given (`to` may be `"copper"`); a leg's `from` is `tree` or `trunk` |
| `from_pad`, `to_pad` | string \| null | Pads actually used |
| `to_copper` | null \| {`kind`, `x`, `y`, `layer`, `uuid`, `route`} | The copper a `"copper"` target reached |
| `tee` | null \| {`kind`, `x`, `y`, `layer`, `uuid`, `route`} | Where a net's leg joins the tree or trunk (`route`: a route of this call; `kind` `pad`: `from_pad` names it) |
| `status` | `REACHED` \| `BLOCKED` \| `CHOICE` \| `ERROR` \| `NOT_TRIED` | Below |
| `error` | string \| null | With `ERROR` / `NOT_TRIED` |
| `width`, `via`, `layers`, `landmarks` | | As used |
| `lanes` | [{lane…, `inside_mm`, `lane_mm`, `followed_mm`, `left`}] | Adherence |
| `tracks`, `vias` | | The route's copper, in `check_copper`'s format |
| `segments`, `via_count`, `length_mm`, `cost` | numbers | `cost` = length × layer cost + turns + 1.5 per via |
| `problems`, `warnings` | [problem] | From the exact checker |
| `refusal` | null \| refusal | With `BLOCKED` |
| `via_free` | null \| {`layer`, `found`, `used`, `status`, `seconds`, `budget_s`, `result`, `stopped_by`, `cost`, `length_mm`, `allowance`, `with_vias`, `pours_cut`, `route`, `check_id`} | The via-free attempt (§4.4) |
| `drc` | null \| {`ran`, `new` [problem]} | This route's share of the refill DRC |
| `pour_islands` | [object] | Pours this route cuts apart |
| `committed`, `route_id`, `undo_message`, `created` {`tracks`, `vias`} | | |
| `check_id` | string \| null | For an uncommitted REACHED or CHOICE route |
| `joined` | bool \| null | After a commit: does KiCad's connectivity join the route's two ends (a leg: its pad and its `tee`)? null when not committed or KiCad can't say |
| `search` | [object] | Per leg: strict and relaxed outcome |
| `seconds` | number | |

Statuses:
- **REACHED**: legal and complete to `to`, through every landmark exactly; exact checker clean, no new DRC error.
- **BLOCKED**: refused; `refusal` says why. octiroute never stops short: its refusal gives `closest` instead.
- **CHOICE** (`on_choice: "hold"` only): legal, but a materially different legal route exists (§4.4). Not
  committed; both routes are in the result.
- **ERROR**: bad input for this connection (unknown pad, pads on different nets, a frozen net).
- **NOT_TRIED**: `stop_at_first` or the call budget stopped before it; or, for a net's leg, the trunk wasn't
  REACHED, or the route it tees into was dropped (`error` says which). Route the net again.

### 3.4 Refusal

| Key | Type | Meaning |
|---|---|---|
| `reason` | `start_illegal` \| `target_illegal` \| `walled_off` \| `search_exhausted` \| `check_failed` \| `drc` | What failed. `check_failed`: the exact checker found a problem; `drc`: the refill DRC found a new error |
| `cause` | `order` \| `landmark` \| `endpoint` \| `layers` \| `budget` \| `mask_aperture` \| `drc` \| `space` | First match, in this order: a `planned` blocker → `order`; an illegal landmark → `landmark`; a `layer` blocker → `layers`; illegal start or target → `endpoint`; timed out or expansion cap → `budget`; a mask aperture → `mask_aperture`; reason `drc` → `drc`; else `space` |
| `cause_text` | string | One sentence naming the direction of the fix (for `order`: the route to rip up) |
| `net` | string | |
| `leg` | null \| {`index`, `from` [x, y], `to` [x, y]} | The leg that failed |
| `illegal_target` | null \| {`what`: `to` \| `from` \| `landmark`, `index`, `x`, `y`, `layer`} | |
| `closest` | null \| {x, y, layer} | Closest point reached |
| `enclosed` | null \| `start` \| `target` | Which side is walled off |
| `blockers` | [blocker] | Copper planned earlier in the call first |
| `vias_tried` | [{x, y, `hit`: blocker}] | Failed via spots near the target |
| `vias_legal_nearby` | int \| null | |
| `allowed` | {`layers`, `vias`, `via`, `via_in_pad`, `width`, `clearance`} | What the search was allowed |
| `timed_out`, `expansion_cap_hit` | bool | |
| `budget_s`, `expanded` | number \| null | |
| `problems` | [problem] | For `check_failed` and `drc` |
| `note` | string \| null | e.g. "a corridor exists with clearances 0.070 mm smaller, but it could not be made legal" |

### 3.5 Blocker

| Key | Type | Meaning |
|---|---|---|
| `kind` | `pad` \| `track` \| `arc` \| `via` \| `zone` \| `graphic` \| `keepout` \| `hole` \| `board_edge` \| `mask_aperture` \| `layer` \| `unknown` | |
| `ref` | string | `REF.PAD`, `track 157294ee`, `planned via of <route>`, `GND zone`, … |
| `net` | string \| null | |
| `layer` | string | `all` for a via or hole |
| `uuid` | string \| null | |
| `at` | null \| {x, y} | |
| `distance`, `clearance` | mm | The gap (negative = overlap) and the required clearance |
| `rule` | string | Which rule set the clearance |
| `planned`, `route` | bool, string \| null | Copper planned earlier in this call, and which connection |
| `locked` | bool | Locked in KiCad, so `rip_up` won't remove it |
| `found` | `wall` \| `near_target` \| `near_closest` \| `relaxed_corridor` \| `landmark` \| null | Where the search met it |

### 3.6 Problem

| Key | Type | Meaning |
|---|---|---|
| `kind` | string | DRC: KiCad's type unchanged (`starved_thermal`, `isolated_copper`, `solder_mask_bridge`, `clearance`, …). Checker: `clearance`, `edge`, `keepout`, `mask_aperture`, `not_45`, `acute_corner`, `via`, `via_in_pad`, `same_net_overlap`, `hygiene_short`, `hygiene_collinear`, `hygiene_pad_entry` |
| `severity` | `error` \| `warning` \| `note` | Checker: `error`, except `same_net_overlap` and `hygiene_*` (`warning`) and `via_in_pad` (`note`) |
| `source` | `checker` \| `drc` | |
| `new` | bool | Not in the DRC baseline (§4.3); checker problems are always new |
| `message`, `layer`, `at`, `rule`, `distance`, `clearance`, `route` | | `at` of a `starved_thermal` is its pad |
| `hint` | string \| null | `starved_thermal` only: the pad, the zone, its spokes against the minimum, and where the fix is (§4.11). A `drc` refusal's `cause_text` carries it |
| `items` | [{`kind`, `ref`, `net`, `layer`, `uuid`}] | What is involved |

### 3.7 Progress block

`progress` in every reply: `open_problems` (the last measurement, §4.3), `start` (the first) and `best` (the
lowest, measured or projected by a check). null before the first measurement.

### 3.8 Capabilities

`board_status(detail="summary").capabilities` states what the engine models, every key even when the answer is no:
`engine` (`octiroute <version>`), `kicad`, `modes` (`["walkaround"]`; there is no shove), `partial` (false),
`vias` (`through only`), `preview_is_exact` (true: committed copper is exactly the plan), `legality_is_exact`
(false: the refill DRC is the authority), `clearance` (pairwise: the larger of the two items' clearances, never
below the board minimum), `tolerance_mm` (0.0001), `custom_rules` (`not modelled` when the project has a
`.kicad_dru`), `shapes`, `zone_fills` (ignored while planning), `thermals` (refill DRC only), `mask_apertures`,
`lanes`, `layer_limits`, `hygiene` (true), `arcs` (not produced), `diff_pairs`, `length_tuning`, `shove` (false),
`time_budget_s` {`default`: 10, `max`: 60, `via_free`: 2}, `via_minimums`, `search_grid` (board-wide grids shared
by every connection of a call, §4.16), `net_topologies` (`steiner`, `chain`, `star`, `trunk`, §4.17).

### 3.9 Error

`{code, message, retry_after_s, details}`.

| Code | When |
|---|---|
| `BAD_INPUT` | Malformed or unknown parameter, unknown pad, layer or net, wrong selector count |
| `WRONG_BOARD` | `board` isn't the document open in the PCB editor, or the human switched boards during the call (checked before every write) |
| `NO_BOARD` | KiCad not reachable, the API off, no board open, or the open board's files not visible on this machine (§4.18) |
| `EDITOR_BUSY` | A write or selection change met AS_BUSY after the bounded retry (§4.1). `retry_after_s: 5` |
| `UNKNOWN_ROUTE` | No such `route_id` |
| `FROZEN` | Routing or committing on a frozen net |
| `LOCKED` | `rip_up` of one connection that has a locked item; `details.locked` names them |
| `TIMEOUT` | The refill DRC took over 60 s |
| `INTERNAL` | A server bug; `details.trace_id`, and the trace in `errors.log` in the scratch directory |

---

## 4. Behaviour rules

### 4.1 EDITOR_BUSY
- While any tool other than the idle selection tool is active in the PCB editor (the router armed or mid-route,
  a move, the draw tools, a modal dialog), KiCad answers commits and selection changes with AS_BUSY at once.
- `get_as_string` still works in every state, so `board_status`, `render`, `check_copper`, `get_selection` and
  every `route_batch` plan always work. The live string doesn't contain a route the human hasn't finished.
- Commits, removals, refills and selection changes retry 3 times over about 1.5 s, then return `EDITOR_BUSY`:
  "The human has a tool or dialog active in the PCB editor. Planning still works; commit when the editor is
  idle." There is never a silent wait that could land in the middle of the human's edit.
- Work done before the error stays done; work not committed comes back in the reply (`partial`).

### 4.2 Previews and the highlight
- **Proposed copper** is never put into the board as a preview. It is shown in the `render` PNG and in a viewer
  pane: `<WAYMARK_RUN_ROOT>/pane.html`, which reloads `pane.png` whenever `render`, `check_copper` or
  `route_batch` rewrites it (open it in a browser beside KiCad).
- **Existing items** are shown with the selection highlight (`highlight`, `rip_up dry_run`). The highlight is a
  real selection, so the human's next M or Delete would act on it: it never outlives the next Waymark call. The
  human's own selection is saved when the highlight is set and given back when it clears, unless they have
  changed it since (then their newer state wins and only Waymark's items are deselected). If the editor is busy
  when the next call starts, the reply says the highlight is still there.

### 4.3 Open problems and the DRC baseline
- `open problems` = unconnected items + new DRC errors, from kicad-cli's refill DRC of the live board on a temp copy.
- The first DRC on a board is the **baseline** (the session's start). A DRC problem is new if it isn't in the
  baseline. A `solder_mask_bridge` counts as new only when one of its items is copper this server created.
- `board_status` reports DRC as a difference against the baseline: new problems of the **routing-relevant
  categories** in full, everything else as counts. Routing-relevant (KiCad's DRC type names):
  `shorting_items`, `clearance`, `creepage`, `tracks_crossing`, `items_not_allowed`, `copper_edge_clearance`,
  `zones_intersect`, `isolated_copper`, `starved_thermal`, `via_dangling`, `track_dangling`, `hole_clearance`,
  `hole_to_hole`, `holes_co_located`, `connection_width`, `track_width`, `track_angle`, `track_segment_length`,
  `annular_width`, `drill_out_of_range`, `via_diameter`, `padstack`, `microvia_drill_out_of_range`,
  `net_conflict`, `copper_sliver`, `solder_mask_bridge`, `item_on_disabled_layer`, `length_out_of_range`,
  `skew_out_of_range`, `too_many_vias`, `diff_pair_gap_out_of_range`, `diff_pair_uncoupled_length_too_long`,
  `track_on_post_machined_layer`, `track_not_centered_on_via`, `tuning_profile_track_geometries`. Every other
  category (silkscreen, text, courtyards, footprints and libraries, schematic parity, the outline) is counted
  in one line. Open problems still count every new error, whatever its category.
- A board-only DRC is reused while the board's fingerprint is unchanged (`drc_reused_from_call`); a check's DRC
  (board plus candidate copper) never is.
- `route_batch`, `commit_copper` and `rip_up` report `open_problems` {before, after}; `check_copper` reports
  `open_problems_if_committed`.

### 4.4 The engine never makes a design trade-off silently
- **Via vs via-free.** When a route uses vias, octiroute also tries a via-free route on the start layer (2 s). If
  its cost is within the via route's cost plus the allowance (two vias, 3.0), the via-free route is used. Beyond
  the allowance both come back: `via_free` has the alternative's `cost`, `length_mm` and `pours_cut`, and
  `with_vias` the default's. `pours_cut` estimates the zones each would split, from the zone outline, not a
  refill: compare routes rather than read absolute island counts. "No via-free path found" means only that this
  search found none.
- **Who chooses.** With `on_choice: "hold"` (the default) such a connection comes back as CHOICE, uncommitted;
  its default copper stays reserved for the rest of the call, and both sides carry a `check_id`. The agent (or
  the human it asks) commits the pick with `commit_copper(check_id)`, which checks it again.
  `on_choice: "use_default"` authorises the default in advance; the result still shows the alternative.
- **Cap.** At most `max_holds` (default 3) holds per call. Past it, the default commits and the alternative is
  reported (`choice: "default_committed_at_cap"`, named in the summary). Later connections are planned once,
  around the held default; the server doesn't branch.
- **Generally**, the server never relaxes a rule, changes a width or via size the agent gave or the netclass set,
  allows via-in-pad unless asked, or commits copper with a new DRC error.

### 4.5 Locked and frozen items
- **Locked** items (KiCad's lock flag, read from the live string) are never moved or deleted. octiroute only walks
  around things, so routing never moves anything. `rip_up` refuses a one-connection target that has a locked
  item (`LOCKED`) and keeps and lists locked items for a region or an item list.
- **Frozen nets** (`WAYMARK_FROZEN_NETS`, §5): routing or committing on one returns `FROZEN` (an `ERROR`
  connection in a batch); `rip_up` keeps their items.

### 4.6 It never saves
- No tool saves the user's file or writes into the project folder. DRC and checks run on temp copies in the
  scratch directory.
- kicad-cli gets `--save-board` only for a copy that carries Waymark's marker file (`.waymark-scratch`, written
  beside every temp copy): the refilled fills are kept in that copy, which is how pour pieces are located (§4.11).
  Any other file is checked without it.
- Saving is the human's job. Don't use another server's DRC that saves first (Konnect's `run_drc` with
  `sync_live_board` refills, saves the user's file and then checks).

### 4.7 The live board, and the human's edits
- Every call reads the live string, which includes the human's unsaved edits.
- A changed fingerprint the server didn't cause sets `board_changed` and `changes`.
- Plans are checked again before they are committed (`route_batch` step 5, `commit_copper`).
- A part moved or removed with copper on its pads: `changes.detached` lists, per pad where it was, the tracks and
  vias of its net that ended there and now end on no pad of the net, and the summary says so. A report, not a
  refusal: rip them up (`rip_up(items)`) or route them again.
- The agent calls `board_status` before planning further after a change.

### 4.8 Endpoints, landmarks, lanes and layer limits
§3.2 defines them. A route is REACHED only if it passes exactly through every landmark; a landmark that can't be
kept gives BLOCKED with `illegal_target`, never REACHED through some other point. Lanes are soft.

### 4.9 Clearance, and what isn't modelled
- An item's own clearance is its local override (pad, then footprint, then zone) or its netclass; between two
  items the larger applies; net-less copper uses Default; the board's `min_clearance` is a floor; round shapes
  are measured exactly; a gap may be 100 nm short of its rule (KiCad allows 500 nm).
- An NPTH hole keeps copper off by the board's hole clearance, or by its own local clearance (pad or footprint)
  when larger, as KiCad does; vias keep that clearance to NPTH holes too, besides hole-to-hole.
- A via smaller than the board's minimums (Board Setup > Constraints: minimum through-hole, via diameter, via
  annular ring) is never placed: the route goes without vias, and its result (a `note:` problem, or the
  refusal's `note`) says which minimum the via size breaks; `check_copper` reports such a via as a `via` error.
- Not modelled while planning: custom `.kicad_dru` rules, thermal spokes, zone fills, arcs. On a board with a
  `.kicad_dru`, checks carry the note "custom rules not modelled; the refill DRC judges".
- **The refill DRC is the authority.** The engine's own verdicts are conservative: it can refuse what DRC allows.

### 4.10 Mask apertures
Board-level F.Mask and B.Mask shapes (graphics on the mask layers, not pad openings) are obstacles for tracks on
F.Cu and B.Cu. They appear with kind `mask_aperture` and rule `mask aperture`; the required gap is the project's
`solder_mask_to_copper_clearance` (default 0); an unfilled shape exposes only its stroke.

### 4.11 Thermals and pours
Every check and commit includes a refill DRC, which catches `starved_thermal` and `isolated_copper`. Copper that
adds a new DRC **error** is not committed (BLOCKED `drc` in a batch, REFUSED from `commit_copper`). New
**warnings** are reported and not counted in open problems. Copper that cuts a pour apart is reported in
`pour_islands`.

A `starved_thermal` problem carries a `hint`. KiCad counts the spokes of a pad whose zone connection is thermal
relief, and a track from the pad into the fill counts as one; a pad the zone doesn't reach on that layer, or one
connected solidly, is never starved. So when no route keeps the pad's spokes, the fix is the zone's pad connection
or the board's minimum spoke count, which are the human's: the hint says that, and the agent reports it.

**The pieces of a pour.** The live board's fills are as old as the last fill in the editor; the DRC judges a refilled
copy. Pieces are read from that copy: pads, tracks, vias and fills of the net joined where they overlap on a layer.
The main piece has the most pads. `board_status` `islands` gives, for each net with an open pour connection:
`{net, pieces, main, islands [{at [x, y] (a point inside the piece), layers, area_mm2, pads, vias, tracks,
nearest_main {mm, at, layer}, stitch {x, y, layers} | null, text}], more}` (brief: the texts as lines). `stitch` is
a spot where one via would sit wholly inside the island's fill on one layer and the main piece's on another: a
candidate, still to be checked.

**A stitch.** `to: "pour"` on a `route_batch` connection joins `from` (a pad, or a point on the net's copper) to the
main piece by a short track and, when the main fill is on another layer, one via: the nearest spot within 8 mm
where the fill is whole and the via fits. It ends as `to_copper` `{kind: "pour", x, y, layer}` and is checked and
committed like any route. `ERROR` when the pad is already on the main piece, the net has no fill, or no spot is in
reach (the message says how far the main piece is). Whole-net entries don't use it yet.

**A fix that closes nothing.** When checked copper has vias of a net with an open pour connection and closes none
of it, `check_copper`'s `drc.landed` says for each via which layers' fill it touches in the refilled check copy, how
far the fill is on the others, and whether its piece is the main one or still an island; the summary carries the
first two.

### 4.12 Geometry hygiene
Copper the engine makes has no collinear consecutive segments, no segment shorter than the track width (unless
needed to reach a pad), and ends at its first corner inside the pad. An end that tees onto a track runs straight
on to the trunk's centreline: a short last jog onto a trunk touches it at both ends, and KiCad then reports about
half of such jogs as `track_dangling` although they connect. Copper the agent designs gets the same
checks in `check_copper` as `hygiene_*` warnings; the server never changes it silently.

### 4.13 Konnect beside Waymark
Waymark does the copper; Konnect (if installed) does everything else: parts, footprints, nets, netclasses and
rules, the schematic, exports. Deny Konnect's tools that draw or delete copper or refill (`route_trace`,
`route_pad_to_pad`, `route_differential_pair`, `add_via`, `delete_trace`, `modify_trace`,
`copy_routing_pattern`, `apply_specctra_ses`, `refill_zones`): they bypass Waymark's checks and undo naming.
Deny its DRC tools that save the board (`run_drc`, `get_drc_violations`): `board_status` and `check_copper`
replace them. `examples/.claude/settings.json` does both.

### 4.14 Net classes and rules follow the project, saved or not
- Every call reads the `.kicad_pro` and `.kicad_dru` and asks KiCad for each net's effective netclass (works in
  every editor state). Both are part of the key that caches, DRC reuse and check ids depend on: a netclass edit
  reaches the next plan, check and DRC, and a `check_id` taken before it is stale.
- A Board Setup edit not yet saved is in KiCad only: when KiCad's classes differ from the file's, the temp copies
  (the engine's model and the refill DRC) get a `.kicad_pro` that assigns every net its live class. The user's
  file is never touched.
- The reply after a change says so: `board_changed`, `changes.rules`, and a note in the summary.
- Board minimums (`min_clearance` and the like) and custom rules come from the files only (KiCad's API doesn't
  expose them): they take effect once saved.

### 4.15 What a commit closed
- `closed` {net: n}: how many fewer open connections each committed net has, from the refill DRC after the
  commit (the count `board_status` gives).
- `closes` [{`net`, `from`, `to`}]: connections of the earlier open list that KiCad's own connectivity
  (GetConnectedItems, KiCad 10.0.1+) joins after the commit. A pair the DRC still lists open is never named, nor
  more pairs on a net than its count went down by; never from the plan.
- `closes_verified` false: KiCad couldn't be asked (busy, or too old); counts only.
- `route_batch` also sets each committed route's `joined`. `check_copper` projects counts only (`drc.closes`).

### 4.16 The search grid
- octiroute searches a 0.1 mm grid per layer. The grids are board-wide and built once per call for each
  profile (track width and the net's clearance; via size; the relaxed search's reduced clearance), then shared
  by every connection of the call, its via-free try and its relaxed search, and updated as each route is planned.
  Each grid counts, per node, the other items whose clearance zone (the pairwise clearance, half the width) covers
  it; a connection subtracts its own net's items, so its own copper is free to it and the clearances stay exact.
- The grid's origin is the board's corner, not the connection's start: endpoints join the grid by exact hops
  (within 1.5 mm), and a zero-slack escape the grid's nodes miss is found by the relaxed search and made legal.
- Building a grid the whole call shares isn't charged to one connection's `time_budget_s` (it is to the call's).

### 4.17 Whole nets
A net entry routes a multi-pin net in one call. The net's **pieces** are what is joined now: pads, tracks and
vias that overlap on a layer, and pads a zone fill touches (as KiCad sees it). A zone with no fill on the board
counts by its outline, and the reply's `notes` say so: `refill_zones` first for the true pieces. A net the refill
DRC finds complete has nothing to route (a note). Each leg is an ordinary connection: its own budget, via-free try,
CHOICE, check, DRC share and undo step.
- **steiner** (default): grows from the piece with copper and the most pads (else the pad nearest the middle of
  the net). Each leg starts from the whole tree, its pads, vias and points every 0.5 mm along its tracks (the 60
  nearest the target), so it may tee in mid-track; it ends on the nearest piece not yet joined (a pad, or up to 12
  points on a piece with copper). A leg held as CHOICE is reserved, but no later leg starts on its copper. A
  piece that can't be reached is BLOCKED and the tree grows on without it.
- **chain**: `pads[i]` → `pads[i+1]`, pad to pad, no branches; a pair already joined is skipped.
- **star**: every pad (`pads`, else all, nearest the hub first) → `hub`, pad to hub.
- **trunk**: the trunk first (a connection, named `<net> trunk`; if it isn't REACHED, the rest are `NOT_TRIED`:
  for a CHOICE, commit the pick and route again with `trunk: {route_ids: [it]}`), then every other piece tees into
  the trunk's tracks and vias only (branches don't join each other).
Legs are never started on or ended at a fill (a refill may move it). Commit a dry run's legs together: one leg
may tee into another's copper.

### 4.18 KiCad on another computer
Waymark needs two things from KiCad's machine: its API socket (`KICAD_API_SOCKET`, forwarded over SSH) and the
project folder, at whatever path it has here. KiCad names the board by its own path, so `WAYMARK_PATH_MAP` says which
folder here is which folder there, for example `/Volumes/devbox=/home/me`. Whole folder names are matched and the
longest match wins. `board` may be given either way; replies use the path on this machine. Setup: [REMOTE.md](REMOTE.md).

When neither the open board's `.kicad_pcb` nor its `.kicad_pro` can be seen here, every tool refuses with `NO_BOARD`
(`details.open_board` is the path KiCad gave, after the map). Going on would plan and check with default net classes
and no board minimums.

---

## 5. Settings

Environment variables of the server process (set them in `.mcp.json` `env`):

| Variable | Default | Meaning |
|---|---|---|
| `WAYMARK_RUN_ROOT` | `~/.cache/waymark/runs` | Scratch directory: temp copies, DRC JSON, renders, the viewer pane. Refused if inside the project folder |
| `WAYMARK_FROZEN_NETS` | none | Comma-separated nets no tool may route, commit or rip up |
| `WAYMARK_KICAD_CLI` | `kicad-cli` on PATH, else the KiCad app's | kicad-cli for the refill DRC |
| `WAYMARK_NODE_BUDGET` | unset (wall time) | Engine budget in grid nodes per 10 s of `time_budget_s`: repeatable plans on any machine |
| `WAYMARK_PATH_MAP` | none | KiCad on another computer: `/folder/there=/folder/here`, comma-separated (§4.18) |
| `KICAD_API_SOCKET` | KiCad's default | e.g. `ipc:///tmp/kicad/api-<pid>.sock` when several KiCads run |

KiCad's API must be on (Preferences > Plugins > Enable KiCad API).

---

## 6. Changes

**1.1** (from routing a 428-connection board)
- `closes` comes from KiCad after the commit, never from the plan (§4.15); `check_copper`'s `drc.closes` is a
  projected count per net; route results carry `joined`.
- Net classes and rules are re-read on every call, including KiCad's unsaved Board Setup (§4.14).
- `rip_up` by `region` needs `nets` or `all: true`.
- `board_status`: `sections` (default open and DRC); a long open list summarised by net; DRC as a difference
  against the session start, routing categories in full and the rest counted (§4.3); `detail` `summary` removed
  (`full` has the objects); the KiCad line left out of the summary (it is in `kicad`).
- `render`: the image only with `image: true` (1000 px); `region.plan` crops to a plan over the dimmed board.
- `commit_copper` and `route_batch`: created uuids only with `detail: "ids"` (or `full`); an unchanged check
  block is not repeated; `route_batch` returns `route_ids`.
- New tool `query` (§2.10).
- New tool `diagnose` (§2.11): bus_order, escape, netclass_fit, impact.
- Engine (octiroute 2.1): board-wide search grids shared across a call (§4.16), about 6x (L1) to 19x (L2) faster (median)
  per connection on the engine's benchmark boards; via minimums and NPTH local clearances enforced (§4.9).
- `route_batch` keeps the whole call (planning, DRC, commits) under `time_budget_s`, now 110 s by default, starts
  a connection only if its budget fits, and estimates what the `NOT_TRIED` rest need.
- `route_batch` takes whole nets: `{net, topology}` with `steiner`, `chain`, `star` or `trunk` (§4.17); route
  results gain `leg` and `tee`. octiroute's several-targets endpoint (`A;B;…`) may mix pads and points.

**1.1, later** (from routing a test coupon; additions only)
- A `starved_thermal` problem has a `hint` (the pad, the zone, spokes against the minimum, where the fix is) and
  points `at` its pad; a `drc` refusal's `cause_text` carries it (§3.6, §4.11).
- `changes.detached`: the copper a moved or removed part left behind (§4.7).

**1.2** (from the second Konnect + Waymark board: ground, reply size, tees)
- Pours: `board_status` `islands` locates cut-off pieces from the DRC's refilled copy; `to: "pour"` stitches a pad
  to the main piece; `check_copper` `drc.landed` explains a stitch that closes nothing; `diagnose` `impact` gains
  `pour_cut` (§4.11, §2.11). The refill DRC keeps its refilled board, in Waymark's own copies only (§4.6).
- Smaller replies: `rip_up` lists uuids only with `detail: "ids"`; `route_batch` brief drops `closes`;
  `board_status` full caps each list at 100 and filters DRC by `nets`.
- `board_status` `routes` leaves out ripped-up routes and honours `nets`; `render` says when the fills it draws are
  stale (`fill_stale`); `query` takes `nets` alone, and `"<no net>"`.
- Engine: a route end that tees onto a track no longer leaves a short jog KiCad reports as `track_dangling` (§4.12).

**1.3** (from reworking a routed board; additions only)
- `rip_up` says what it disconnects, in the dry run and the removal: `disconnects` (§2.7).
- `diagnose` check `dead_copper`: tracks and vias that lead to no pad or pour (§2.11). On by default.
- `query` `part` takes a list.

**1.4** (KiCad on another computer)
- Switching boards in KiCad during a call stops it with `WRONG_BOARD` before the next write, also when the other
  board has the same file name. The message names what the call had already committed.
- `WAYMARK_PATH_MAP` translates KiCad's folders to this machine's (§4.18).
- A board whose files aren't visible here is refused with `NO_BOARD`, no longer read without its rules.
