---
name: waymark
description: Routing copper on a KiCad 10 board with the waymark MCP server (route_batch, check_copper, commit_copper, rip_up, refill_zones). Use when asked to route, finish routing, fix or redo tracks and vias, close open connections, or clean up DRC errors from routing on the board open in KiCad's PCB editor.
---

# Routing with Waymark

Waymark routes, checks and rips up copper on the board open in KiCad's PCB editor while the human watches. It
never saves: the human saves. The full contract is `docs/TOOLS.md` in the kicad-waymark repo.

## The loop: plan, check, commit

1. **Look first.** `board_status` (what is open, by net and connection) and `render` (the picture). Note the
   tight spots: connector escapes, reversed buses, via fields, necks between parts. Route the most constrained
   group first; the easy ones fit around it.
2. **Plan without writing.** `route_batch(dry_run=true)` on a group. Read every BLOCKED refusal's `cause`:
   - `order`: an earlier connection of the call is in the way: reorder, or rip up the route it names;
   - `landmark`: move that landmark out of the other item's clearance;
   - `endpoint` / `layers`: check the pad and the allowed layers;
   - `budget`: raise `time_budget_s` or add landmarks;
   - `mask_aperture` / `drc`: read the problem and move the copper;
   - `space`: add a landmark, allow another layer, or tell the human what blocks it.
3. **Steer, don't fight.** `landmarks` pin the path (with `layer`, the via goes exactly there), `layers_after`
   limits a leg to some layers, `lanes` are soft corridors for buses.
4. **Commit.** Run the batch for real (each REACHED route is one undo step, `r<n>`), or commit a dry-run plan by
   its `check_id` with `commit_copper(check_id=...)`: the id alone commits exactly that copper.
5. **Copper the engine won't build** (nested buses, via fields): design it yourself, `check_copper`, then
   `commit_copper(check_id=...)`. `ok_copper` is the verdict; the envelope's `ok` only says the call worked.
6. **Verify with evidence.** After commits, `board_status` and `render`. Counts come from the replies, never memory.
7. **Finish.** When the routing is done, `refill_zones` once, then `board_status` for the final count. Tell the
   human what is done, what is open, and to save the board in KiCad.

## Rules

- **Never waive DRC.** Never call a violation acceptable, never ask the engine to relax a rule. If a connection
  can't be finished clean, report it to the human with the measurement (gap needed vs. available, the parts in
  the way) and a proposed change (move a part, allow another layer, a rule change), and let the human decide.
- **Rip up your own mistakes; don't draw around them.** If your earlier copper is in the way, badly placed, or
  left a stub, `rip_up` it (`route_id`, or `net` + `between` two pads) and route again. A connection comes off
  whole; locked items are never removed (`LOCKED` tells you which).
- **CHOICE goes to the human.** A connection held as CHOICE has a via-free detour and a shorter route with vias.
  Give the human both numbers (length, vias, `pours_cut`) and commit the pick with `commit_copper(check_id=...)`.
- **POUR ISLANDS** in a reply means your copper cut a pour apart: tie the cut-off copper back (`to: "copper"`
  reaches the nearest piece of the net) or move the route.
- **EDITOR_BUSY** means the human has a tool or dialog open in KiCad. Say so once ("press Esc in KiCad"), keep
  planning (dry runs and checks still work), and commit later. Don't retry in a loop.
- **The human edits too.** On `board_changed`, call `board_status` before planning on.
- **One board.** On WRONG_BOARD, stop and ask which board is meant.
- **Point, don't describe.** `highlight` shows the human pads, tracks or vias until your next call;
  "route between what I selected" is `get_selection`.
- **Scripts** read the board from `snapshot_to_disk` (outside the project folder), never the saved file, which
  may be stale.

## Konnect beside Waymark

Use Konnect (if installed) for the non-routing work: parts and footprints, nets and netclasses, design rules,
the schematic, exports. Never use Konnect to draw, move or delete tracks and vias, to refill zones, to save, or
to run DRC (its `run_drc` saves the user's file first): `board_status` and `check_copper` are the DRC here. The
project's `.claude/settings.json` should deny those Konnect tools (see the repo's `examples/`).
