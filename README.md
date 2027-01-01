# Waymark

Waymark lets an AI agent route copper on the board you have open in KiCad, while you watch. It is an MCP server for
stock KiCad 10.

The agent says what to connect and how to steer it. Waymark's engine finds the path, checks that it is legal, and
writes it to the live board as one undo step. Placement, pin assignment, rules and saving stay yours.

![Waymark routing a dense two-layer board in KiCad: the unrouted connections turn into tracks and vias, step by step](https://raw.githubusercontent.com/atait/kicad-waymark/main/docs/waymark-routing.gif)

- **Nothing lands unchecked.** Each route passes exact clearance checks and KiCad's own DRC before it is written.
- **Every change is one undo.** Waymark never saves your file.
- **A refusal says why**, and names what is in the way, so the agent changes its plan instead of retrying.
- **Trade-offs come to you.** When a long detour and a shorter route with vias are both legal, you choose.

## Install

You need KiCad 10 and [uv](https://docs.astral.sh/uv/). In your KiCad project folder:

```sh
uvx kicad-waymark init
```

Or paste this to your agent:

> Install Waymark in this project: run `uvx kicad-waymark init` in the project folder, then tell me what is left for
> me to do.

That registers the server in the project's `.mcp.json` and adds the skill in `.agents/skills`, linked for Claude Code.
Nothing is installed in your project's Python environment. Two steps are yours:

1. In KiCad, turn on **Preferences > Plugins > Enable KiCad API**, and open the board in the PCB editor.
2. Restart your agent in the project folder, and approve the `waymark` server when it asks.

**Only have pixi?** Run `pixi exec -s uv uvx kicad-waymark init`.

**Prefer conda?** If your environment already has numpy, this downloads about 30% less. Activate it, run
`pip install kicad-waymark`, then `kicad-waymark init --runner env` in your project folder.

Updates, permissions, other agents and working beside Konnect are in [docs/INSTALL.md](https://github.com/atait/kicad-waymark/blob/main/docs/INSTALL.md).

## Use

Ask in plain words. Select something in KiCad and you can say "this".

- "What is still unrouted? Run the checks first and tell me what will be hard."
- "Route the J1 connector escape. Show me the plan before you commit."
- "Why won't /VBUS reach C4? Highlight what blocks it and tell me what you'd move."
- "Rip up /USB_D+ and /USB_D- and route them side by side along y = 12 mm."
- "Routing's done: refill the zones and tell me what is still open. Don't save; I'll save."

## Limits

Waymark isn't an autorouter: the agent decides the order, layers and corridors, one connection or net at a time.
It uses through vias only, and has no push-and-shove, arcs, differential pairs or length tuning. It doesn't move
parts, create zones or edit the schematic.

## More

- [docs/INSTALL.md](https://github.com/atait/kicad-waymark/blob/main/docs/INSTALL.md): options, updates, permissions, Konnect
- [docs/REMOTE.md](https://github.com/atait/kicad-waymark/blob/main/docs/REMOTE.md): the agent on one computer, KiCad on another
- [docs/TOOLS.md](https://github.com/atait/kicad-waymark/blob/main/docs/TOOLS.md): what each tool takes, returns and refuses
- [docs/COMPARISON.md](https://github.com/atait/kicad-waymark/blob/main/docs/COMPARISON.md): next to autorouters and other KiCad agents
- [docs/DEVELOPMENT.md](https://github.com/atait/kicad-waymark/blob/main/docs/DEVELOPMENT.md): running from source, tests

Apache License 2.0; see [LICENSE](https://github.com/atait/kicad-waymark/blob/main/LICENSE). Copyright 2026 Alex Tait.
