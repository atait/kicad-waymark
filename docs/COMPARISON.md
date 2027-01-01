# How Waymark compares

| | Batch autorouter (Freerouting, KRT) | Agent drawing tracks itself (Konnect 0.13's copper tools) | Waymark |
|---|---|---|---|
| Unit of work | The whole board, or a list of nets | One segment or via | One connection or one net |
| Who decides order, layers and corridors | The router's cost function | The agent, by guessing coordinates | The agent, by intent; the engine finds the path |
| Legality | Checked by the router | Found afterwards from DRC | Checked before the write, engine and KiCad DRC |
| When it fails | Unrouted nets at the end | A DRC error to fix | A refusal with its cause, nothing written |
| Where the result lands | Imported or written back as a batch | The live board, a piece at a time | The live board, one undo step per commit |

**Intent, not coordinates.** The agent names endpoints, layers, landmarks ("via here") and lanes ("run along y = 12").
The engine owns the geometry. A ground or power net is one request: a tree that tees into the nearest copper of the net.

**DRC as a difference.** `board_status` compares the board with how the session found it: problems the routing added,
other new problems, problems that were already there, and problems resolved. You can tell the agent's damage from your
own waivers.

**Upstream first.** `diagnose` finds crossing buses, pads with no way out and net classes too wide for their gaps, in
seconds and before any routing. When the real fix is a rotated part or two swapped pins, the agent proposes that to you.

**Beside an autorouter.** KRT (KiCadRoutingTools) does octilinear A*, rip-up and reroute, differential pairs and fanout
over a whole board. Waymark doesn't finish a board by itself: you can inspect or undo each connection as it lands.
