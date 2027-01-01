---
name: waymark
description: Routing copper on a KiCad 10 board with the waymark MCP server (route_batch, check_copper, commit_copper, rip_up, refill_zones). Use when asked to route, finish routing, fan out to planes, fix or redo tracks and vias, close open connections, untangle a congested area, or clean up DRC errors from routing on the board open in KiCad's PCB editor.
---

# Routing with Waymark

Waymark routes, checks and rips up copper on the board open in KiCad's PCB editor while the human watches. It
never saves: the human saves. The full contract is `docs/TOOLS.md` in the kicad-waymark repo.

The engine routes one connection at a time, shortest first. It never moves parts, swaps pins or changes rules.
**The big wins come from you noticing when one of those would help**, not from more search.

## Before routing

- **Preconditions:** a closed Edge.Cuts outline (the engine refuses without one) and the zones in place.
- **Net classes first.** `board_status(sections: ["rules"])` shows the classes KiCad is using now. If they are
  not what the board needs (still the defaults, or no Power class), get them set (Konnect, or the human) before
  routing. Passing `width` and `via` on every connection all session means this step was skipped.
- **Placement first.** The first `board_status` shows what is wrong before any copper: its "unchanged since the
  session start" line counts `courtyards_overlap` and `starved_thermal`. Fix overlaps with Konnect and take
  starved thermals to the human (below) before routing round them.
- **Unattended?** Ask at the start how to handle CHOICEs: ask each time (the default), or take the engine's
  default route (`on_choice: "use_default"`). Report every CHOICE taken that way at the end.
- **On a large board** (more than about 60 open connections), or when this session already carries long schematic
  or placement history: start routing in a fresh session from a short hand-off (board, rules, open groups,
  decisions so far), and keep a routing journal next to the board (groups done, decisions, CHOICEs taken, open
  problems). Every turn re-reads the context. A small board needs neither.
- **Run `diagnose` on the open connections first** (seconds, read-only). It predicts what used to take failed
  dry runs to find:
  - `bus_order`: reversed or crossing buses, and pins that look interchangeable (needs confirmation);
  - `escape`: pads with one way out or none, and neighbours sharing their only one (mutual walls);
  - `netclass_fit`: a class too wide for the gaps it must pass (a Power width between header pins), naming the
    pattern that set it.
  Take its `human` findings to the human (pin swaps, net-class edits), give `Konnect` ones to placement, and
  order the routing by the `Waymark` ones (pads with one escape first).

## Order of work

Route in groups, most constrained first. Within that:
1. High-current straps and Kelvin pairs, before anything that could take their corridors.
2. Planes: zones (Konnect `add_zone`, decided with the human), then `refill_zones`, then plane fanout
   (see "Ground and pours").
3. Long inter-block lines of a fine-pitch IC **before** its local passives. Local parts packed against a pin row
   wall in the far pins.
4. Local links, decoupling, and the rest.

**Multi-pin nets** (grounds, rails, a shared sense net) go as one net entry, not pad-to-pad pairs:
`{net: "GNDA", layers: ["F.Cu", "B.Cu"]}` grows a Steiner-like tree from the net's copper, each leg teeing into
the nearest point of the tree, mid-track included. Leave plane layers out of `layers`, or legs will run on them and
cut the plane. `pads` limits it to part of the net (one cluster first). `topology`: `chain` (pads in your order),
`star` (`hub`), `trunk` (route a steered `trunk` connection first, or name committed `route_ids`; every other pad
tees into it). A dry run's legs depend on each other: commit them together.

Leave escape room on purpose: landmarks that keep a pair under an IC body, or a bus to one side, carry intent the
engine doesn't have.

## The loop: plan, check, commit

1. **Look.** `board_status(nets=…)` (`detail: "full"` only with `nets`: it is huge on a whole board) and `render(region=…, nets=…, image=true)` cropped to the area you care
   about. `board_status` gives rules and capabilities only with `sections`; render returns the picture only with
   `image: true` (the human's viewer pane always gets it).
2. **Plan without writing.** `route_batch(dry_run=true)` on 3–6 long connections, or more short ones. Set
   `time_budget_s` on each connection (10–15 s for a short one; raise it only after a `budget` refusal) and keep
   the sum in one call under about 100 s, or the client's own limit sends the call to the background. The batch
   stops starting connections before its budget runs out: the NOT_TRIED rest come with an estimate, so send them in
   the next call. Read
   every BLOCKED `cause`:
   - `order`: the refusal names the route in the way: reorder, or rip it up;
   - `landmark`: move that landmark out of the other item's clearance;
   - `endpoint` / `layers`: check the pad, the allowed layers, and the width (fine-pitch pads need a narrower
     per-connection `width`);
   - `budget`: raise that connection's `time_budget_s`, or add landmarks;
   - `mask_aperture` / `drc`: read the problem and move the copper;
   - `space`: add a landmark, allow another layer, or look upstream (below).
3. **Review the plan, not just the status.** REACHED means legal, not good. Render it
   (`render(region={plan: "last"}, image=true)`: the plan over the dimmed board): walls round a chip's other pins,
   detours, stubs and via forests are common. `diagnose(checks=["impact"], plan=[check ids])` lists the open
   connections the plan would cut off or lengthen, and the pads it would fence off from their pour (`pour_cut`).
   Drop the bad ones.
4. **Commit what you approved:** `commit_copper(check_id=[…])` commits exactly those planned routes, one undo
   step per call. Commit nothing you haven't looked at.
5. **Copper the engine won't build** (nested buses, via fields, plane fanout): design it yourself, `check_copper`,
   then `commit_copper(check_id=…)`. Keep every segment at a multiple of 45°, and vias clear of other SMD pads.
6. **Verify with evidence:** `board_status` after each group. Counts come from replies, never from memory.
7. **Finish:** `refill_zones` once, then `board_status` for the final count. Tell the human what is done, what is
   open, and to save in KiCad.

## Ground and pours

A pad joins its pour by fill, not by a track, so the tools above see it differently:
- **Where the pieces are.** When `board_status` shows an open connection ending on "a piece of the pour", read its
  `islands` lines: each cut-off piece with a point inside it, its layers, the pads it holds, and either a spot
  where one via would join it or how far the main piece is.
- **One stitch, not a route.** `route_batch` with `{from: "U1.14", to: "pour"}` adds a short track and, if the pour
  is on another layer, one via. Use it for every pad or island that should be on the pour. A ground tie that
  comes back longer than a few millimetres or with more than one via is wrong: rip it up and stitch.
- **A stitch you designed that closes nothing:** `check_copper`'s summary says which layers' fill the via touched
  and which piece it landed in. Move it to the island's `stitch` spot, or to where both fills are whole.
- **Pictures lag.** `render` draws the live board's fills, and DRC judges a refilled copy. When the reply says
  `fill_stale`, call `refill_zones` before trusting what the picture shows of a pour.
- **Don't fence pads in.** Two legal tracks either side of a ground pin can cut it off on that layer. Run `impact`
  on plans that pass close to pour-connected pads, and stitch such pads before routing round them.

## When a route is bad, look upstream

A long detour, several vias, or two connections that wall each other in whichever goes first usually means the
problem is not the route. `diagnose` (scoped to the `parts` or `nets` involved) gives the numbers. Check, in order:
- **Placement:** a part facing against the flow, a pad on the wrong side, passives packed against a pin row. A
  small move or rotation (Konnect `set_component_placements` / `rotate_component`, then `score_placement`) often
  replaces many vias. A 2-pad part rotated 180° is a free pin swap.
- **Swappable pins:** a reversed bus (pin order on one side opposite to the other), interchangeable ESD channels,
  MCU GPIOs with free pin maps. Propose the swap to the human with the expected gain; it may be a firmware change.
  Schematic label swaps go through Konnect; when the nets already carry copper, the human applies them with F8.
- **Net classes:** a width or via size too big for the gap it must pass.
- **Zone pad connections:** a `starved_thermal` refusal means the refill left a pad of a pour with too few thermal
  spokes (KiCad wants 2 unless the board says otherwise). Your copper took one, or the pad never had them
  (fine-pitch pins). Keep the route out of the pad's relief gap. For a pad of the route's own net, a short track
  from the pad into the fill counts as a spoke. If neither works, the fix is the zone's pad connection (solid, or
  reliefs for through-hole pads only) or the minimum spoke count. Both are the human's, in KiCad: report the pad
  and the zone, and don't stack zones over it.

Rip up the affected copper first, make the change, re-route, longest lines first. That goes for a part too:
moving, swapping or re-syncing one with copper on its pads leaves the copper detached, and KiCad may refuse the
update. Rip up what touches its pads first (`query` the part for the uuids, then `rip_up(items=…)`); never delete
the footprint to get past a refusal. After any Konnect move, the next reply's `changes.detached` lists the copper
left behind, pad by pad: rip it up or route it again, then `board_status`.

**Rework** (a footprint changed, parts moved, F8 after copper exists):
- Run `diagnose(checks=["dead_copper"])` once the parts are in place. It lists tracks and vias that lead to no
  pad or pour, with the uuids for `rip_up(items=…)`. Remove them before routing, or they become obstacles.
- Dry-run every rip-up of copper you did not route. `disconnects` names the pads it would cut off; an empty list
  means it was a stub.
- Old copper is not fixed. When the last nets come out long or full of vias, rip up the whole affected area
  (`region` + `nets`) and route the important nets first, instead of fitting new routes round what is left.

## Useful parameters

- Endpoints: `REF.PAD@x,y` picks one copy of a duplicated pad number; `to: "copper"` ends on the nearest copper
  of the net (a single tee, and a way out of pad-pitch knots: route from the far end); `to: "pour"` is one stitch
  into the net's main pour; `to: {x, y, layer}` ends on a point.
- Per connection: `width`, `via: [diameter, drill]` (an array), `vias: false`, `layers`, `layers_after`,
  `landmarks` (with `layer`, the via goes exactly there), `lanes` (soft corridors), `time_budget_s`.
- `rip_up`: by `route_id`, by `items` (UUIDs, the precise tool), by `net` + `between` two pads (refused at branch
  points; the error names the junction), or by `region` with `nets` (or `all: true`). Replies count by net;
  `detail: "ids"` lists the uuids; `disconnects` says which pads a removal cuts off. Dry-run a region rip right
  before it: a preview from before a commit no longer applies.

## Rules

- **Never waive DRC.** Never call a violation acceptable, never ask the engine to relax a rule. If a connection
  can't be finished clean, report the measurement (gap needed vs. available, the parts in the way) and a proposed
  change, and let the human decide.
- **Rip up your own mistakes; don't draw around them.** Locked items are never removed (`LOCKED` names them).
- **CHOICE goes to the human**, unless they set a policy at the start. Give both options (length, vias,
  `pours_cut`); commit the pick with `commit_copper(check_id=…)`. Collect a group's CHOICEs and ask once, unless
  the human wants each one. Never take one silently.
- **POUR ISLANDS** means your copper cut a pour: tie it back (`to: "copper"`) or move the route.
- **EDITOR_BUSY**: say once "press Esc in KiCad", keep planning, commit later. No retry loops.
- **The human edits too.** On `board_changed` or `footprints_moved`, call `board_status` before planning on.
- **One board.** On WRONG_BOARD, stop and ask.
- **Point, don't describe.** `highlight` shows the human what you mean; "route between what I selected" is
  `get_selection`.
- **Geometry questions** (what is near this pad, which uuids are on this track, a part's pins and their
  functions, all copper of a net or with `"<no net>"`): `query`. Scripts that need more read the board from `snapshot_to_disk` (outside the project
  folder), never the saved file.

## Known limits

Through vias only, walkaround (no shove), no arcs, no diff pairs or length tuning, trees grown greedily (nearest
piece first: review the render; a whole-net entry never ends a leg in the pour, so stitch pads with `to: "pour"`),
no bus entry (N nets down one corridor: design it by script and `check_copper` it), custom DRC rules not modelled, net-tie footprints treated as obstacles, zones not created
(use Konnect). `hygiene_short` and `pad_entry` warnings are usually cosmetic; act on them only when the render
shows a real stub.

## Konnect beside Waymark

Use Konnect for the non-routing work: parts and placement, zones, nets and net classes, design rules, the
schematic, exports. Never use Konnect to draw, move or delete tracks and vias, to refill zones, to save, or to run
DRC (its `run_drc` saves the user's file first): `board_status` and `check_copper` are the DRC here. The project's
`.claude/settings.json` should deny those Konnect tools (see `docs/INSTALL.md` in the kicad-waymark repo).

## Long jobs

For a large board, work group by group. Where the client supports it, give each group to a subagent with a tight
brief (connections, rules, return format: committed route ids, open list, CHOICEs and BLOCKED with causes),
**one at a time** since they share one live board. The coordinator keeps the decisions for the human: CHOICEs,
pin swaps, placement and net-class changes.
