# Installing Waymark

```sh
uvx kicad-waymark init            # in the project folder, or: init path/to/project
```

`uvx` comes with [uv](https://docs.astral.sh/uv/). It runs a Python tool in an environment of its own, kept in uv's
cache: nothing goes into your project's environment, and two projects can use two versions. The first run downloads
about 57 MB, most of it numpy and matplotlib.

## What `init` does

| Where | What |
|---|---|
| `.mcp.json` | Adds the `waymark` server, pinned to the version you ran. Other servers and this one's `env` are kept |
| `.agents/skills/waymark/` | The skill: how to work with the tools. It loads only when the agent routes |
| `.claude/skills/waymark` | A link to that folder, because Claude Code reads only `.claude/skills` |

It then starts the server once, to download its packages and check that it answers. Commit these files if your team
should have Waymark too.

| Option | Effect |
|---|---|
| `--allow-reads` | The tools that don't change the board run without a prompt in Claude Code (`.claude/settings.json`) |
| `--runner pixi` | Start the server with `pixi exec -s uv uvx …`, for a machine with pixi and no uv. Chosen by itself when only pixi is found |
| `--runner env` | Start the server from the Python environment `init` runs in ([conda](#in-a-conda-environment)) |
| `--from SPEC` | Run Waymark from a `git+https` URL, a wheel or a folder instead of PyPI |
| `--force` | Replace the skill even if you edited it. Without this, an edited skill is left alone |
| `--no-check` | Don't start the server |

**In KiCad**, turn on **Preferences > Plugins > Enable KiCad API**. `init` can't do that for you. Waymark finds
`kicad-cli` on `PATH` or in `/Applications/KiCad/KiCad.app`; otherwise set `WAYMARK_KICAD_CLI` (see
[settings](TOOLS.md#5-settings)).

## In a conda environment

```sh
conda activate my-env
pip install kicad-waymark
kicad-waymark init --runner env   # in the project folder
```

It comes from PyPI because one of its dependencies, `kicad-python`, isn't on conda-forge. pip keeps the packages the
environment already has. With numpy there, it downloads about 41 MB instead of 57, and adds about 165 MB instead of 240.

In return, Waymark shares its package versions with everything else in that environment. `.mcp.json` also holds the
full path of that environment's Python, so it works only on this computer. To update, run
`pip install -U kicad-waymark` and `init` again.

## Update or remove

To update, run `uvx kicad-waymark@latest init` in the project, and restart the agent.

To remove it, delete the `waymark` entry from `.mcp.json`, and the folders `.agents/skills/waymark` and
`.claude/skills/waymark`.

## Other agents

Any MCP client that can start a stdio server works. Give it the command `uvx` with the argument
`kicad-waymark==0.1.0`. Agents that read `.agents/skills` find the skill there.

## The viewer

Open `~/.cache/waymark/runs/pane.html` in a browser beside KiCad. It shows the latest render, check or plan, and
reloads by itself.

## Beside Konnect

Waymark works alone and only routes. Konnect, a general KiCad MCP server, can do the rest: schematic, parts, placement,
zones and rules.

Use [Konnect 0.13.0](https://github.com/mixelpixx/Konnect/releases), the last open-source release, which works with
KiCad 10. Its successor, [Konnect-EDA](https://github.com/Orchis-ai-LLC/Konnect-EDA), needs KiCad 11, which Waymark
doesn't support yet.

With both, keep Konnect away from the copper, or two tools will edit it with different checks. Merge the `deny` list
from [examples/.claude/settings.json](../examples/.claude/settings.json) into your project's `.claude/settings.json`:
it blocks Konnect's track and via tools, its zone refill, and its DRC tools that save your board first. The names are
those of Konnect 0.13.0. [examples/.mcp.json](../examples/.mcp.json) registers both servers.
