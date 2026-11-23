# Waymark wishlist

Features considered while building `diagnose` (TOOLS.md §2.11) from the helmut_mainboard routing journal, and left
for later. Each would extend a check that exists now rather than add a tool.

## Congestion and channel capacity

`escape` looks at one pad and its neighbour; `impact` at one plan. Neither says how many tracks a region still
has room for. A capacity map would: split the board into channels (between parts, between pin rows, under bodies),
count the tracks each can still take at the classes that need it, and compare with the open connections whose
straight paths (or coarse paths) use it. Overbooked channels are where `order` refusals and mutual walls come
from. Report them before routing, ranked by how far over they are, with the connections that compete.

## Richer swap analysis

`bus_order` and `escape` name pins that look interchangeable from their pin functions alone, marked "needs
confirmation". Next:
- **Declared swap groups.** Let the human declare groups (symbol pin swap groups, a list in the request) and use
  them as confirmed: no "needs confirmation", and swaps across a whole part (an MCU's GPIO bank, an ESD array's
  channels, a connector's spare pins).
- **Without declared groups.** Also look at pin types (bidirectional vs power), unit swaps of multi-unit symbols
  (op-amp halves, gate packages) and differential pairs (swap both together, keep polarity unless the part allows
  inversion).
- **Score a proposed swap.** Re-run `bus_order` and `escape` on the swapped netlist and report the crossings and
  walls it removes, and the coarse length it saves, so the human sees the gain before the schematic edit.

## Placement hints

The journal's biggest wins were part moves and rotations. Cheap hints:
- **Part orientation.** For each part with open connections, the rotation (0/90/180/270) that minimises its
  connections' crossings and total straight length, with the gain.
- **2-pad rotation.** A 2-pad part rotated 180° swaps its pads for free; report each one whose rotation removes a
  crossing or opens an escape (R57 on helmut).
- **Passives packed against a pin row.** Flag parts within a route's clearance of a fine-pitch row whose pins still
  have open connections that must leave through them (U5's SPI pins on helmut).

## Topology suggestions per net

For a multi-pin net, suggest a topology before routing: a chain where the pads line up, a star around a hub
(a regulator's output, a connector pin), a trunk with tees where the pads lie along a corridor, and a Steiner
tree otherwise, with each option's estimated length and the corridors it uses. `route_batch` with `topology`
then builds the pick.

## Whole nets: what the first version leaves out

Found while building and trying net entries (TOOLS.md §4.17) on helmut's GNDA:
- **Drops into a plane.** *Partly done (contract 1.2): a connection can end `to: "pour"` (one stitch); a
  whole-net entry's legs still can't.* A leg can't end on a zone fill, so a net with a pour (helmut's In1 GNDA island) can't
  join a cluster to it by a via; the leg wanders over F.Cu/B.Cu to the nearest track instead (111 mm and 8 vias
  for the interlock cluster with all GNDA copper stripped). A leg type "a via into this net's pour, as near as
  legal" would replace those.
- **Narrow at the pad.** A Power-class leg to a 0.5 mm-pitch pin is `target_illegal` until the agent gives the
  whole entry a narrower `width`. A neck-down (class width on the open board, a narrower stub within a few mm of
  a fine-pitch pad) would let one entry cover such a net.
- **Order beyond nearest-first.** Prim's order joins the nearest piece next. In a dense cluster at a width that
  doesn't fit, every leg there spends its full budget before the easy far pieces get a turn. Cheap pre-checks (the
  `escape` and `netclass_fit` findings) could put pieces that can't be reached at this width last, or skip them
  with the finding as the reason.
- **A tree held across CHOICE.** A CHOICE leg is reserved but no leg starts on its copper. Legs that would hang off
  it end on its pad instead, and the CHOICE's via-free side may make them longer than they need to be.

## Buses and scripted copper

From the second Konnect + Waymark board (24 bar-to-bar lanes, 16 blocked with landmarks, then built by script):
- **A bus entry.** N nets, two pad rows, one corridor, order kept: the engine plans them as nested parallel tracks
  rather than one connection at a time, each walling the next.
- **Copper from a file.** `check_copper`, `commit_copper` and `route_batch` taking a `routes_file` (JSON in the
  scratch directory) so scripted copper isn't pasted inline. Worth doing with the bus entry, not before.

