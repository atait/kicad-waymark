# Development

With [uv](https://docs.astral.sh/uv/), from a checkout:

```sh
uv venv && uv pip install -e '.[test]'
uv run --no-sync pytest                                  # about 3 minutes; no KiCad needed
```

To use your checkout in a KiCad project, run this there:

```sh
uvx --with-editable /path/to/waymark kicad-waymark init --from /path/to/waymark
```

The server then runs your checkout: restart the agent after changing the code.

## Tests

The engine and the tools are deterministic, so they are tested like any other code: given this board and this request,
is the copper legal, and is the refusal the right one? The agent is not part of these tests. The one thing that varies
with the machine is the engine's time budget; `WAYMARK_NODE_BUDGET` counts search steps instead.

- **Unit tests** run on saved and made-up boards with a fake KiCad. Those marked `drc` call the real `kicad-cli`.
  `tests/test_graph.py` compares our grid and path functions with scipy's; only the tests need scipy.
- **The live smoke test** calls every tool through a real MCP client, against KiCad 10 with a board *copy* open. It
  undoes its own copper and never saves:

  ```sh
  mkdir -p /tmp/wm && cp tests/data/konnect-multivibraror-v1.kicad_p{cb,ro} /tmp/wm/
  open -a "/Applications/KiCad/PCB Editor.app" /tmp/wm/konnect-multivibraror-v1.kicad_pcb    # macOS
  uv run --no-sync python tests/smoke_live.py            # --busy also tests a busy editor: it tells you what to do
  ```

`bench/reply_sizes.py BOARD [--later BOARD2]` replays typical calls on a board copy and prints the size of each reply,
which is what the agent's context pays for.

## Releasing

1. Set the version in `pyproject.toml` and `waymark/__init__.py`, and wherever the docs and examples name it.
   `tests/test_cli.py` fails until they all agree.
2. Push, and wait for the tests.
3. Create a GitHub release with the tag `v` + version: `gh release create v0.1.0 --generate-notes`.

`.github/workflows/publish.yml` then runs the tests again, checks the tag against the version, and publishes to PyPI.
A version number can't be used twice there, even after deleting the release. To try everything but the upload, run
`gh workflow run publish.yml`.

## Layout

- `octiroute.py`: the routing engine, also a command of its own (`octiroute --help`)
- `waymark/server.py`: the MCP server, and the frame each tool runs in; `waymark/tools/`: the tools
- `waymark/live.py`: everything that talks to KiCad
- `waymark/cli.py`: `init`; `waymark/skill/`: the skill it installs
- [TOOLS.md](TOOLS.md): the contract the tools keep; [WISHLIST.md](WISHLIST.md): ideas for later
