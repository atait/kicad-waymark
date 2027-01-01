# KiCad on one computer, the agent on another

Use this when your agent runs on a remote machine or in a VM, and KiCad runs on the computer in front of you. Only
two things connect them: KiCad's API socket, forwarded over SSH, and the project folder, mounted with sshfs.

```
 your computer                                  the agent's machine
 KiCad ── /tmp/kicad/api.sock ◄──── ssh -R ──── ~/kicad.sock ◄── Waymark
   └───── /Volumes/devbox/board ─── sshfs ────► ~/board ◄─────── Waymark, kicad-cli, the agent
```

The examples assume an SSH host called `devbox`, the home folder `/home/me` there, and that folder mounted at
`/Volumes/devbox` on your computer. Replace all three with yours.

## Set up once

**On your computer**

1. Turn on the API in KiCad 10: **Preferences > Plugins > Enable KiCad API**.
2. Mount the agent's machine with sshfs, so that the project lives there and KiCad opens it through the mount.

**On the agent's machine**

1. Install KiCad 10. Waymark uses only its `kicad-cli`, for DRC.
2. In the project folder, the one you start Claude Code in, run `uvx kicad-waymark init` (see [INSTALL.md](INSTALL.md)).
3. Tell Waymark where KiCad is. This registers it again, for you and this project only:

   ```sh
   claude mcp add waymark --scope local \
     --env KICAD_API_SOCKET=ipc:///home/me/kicad.sock \
     --env WAYMARK_PATH_MAP=/Volumes/devbox=/home/me \
     -- uvx kicad-waymark==0.1.0
   ```

   `--scope local` keeps these paths in your own settings on this machine, and it wins over the `waymark` entry in the
   project's `.mcp.json`. That matters if the project is shared, or if you also open it on your computer. After an
   update, change the version here too.

   If the project is only ever used here, add an `env` to the entry `init` wrote in `.mcp.json` instead (`init` keeps
   it when you update):

   ```json
   {
     "mcpServers": {
       "waymark": {
         "command": "uvx",
         "args": ["kicad-waymark==0.1.0"],
         "env": {
           "KICAD_API_SOCKET": "ipc:///home/me/kicad.sock",
           "WAYMARK_PATH_MAP": "/Volumes/devbox=/home/me"
         }
       }
     }
   }
   ```

`WAYMARK_PATH_MAP` reads "folder on KiCad's computer = the same folder here". KiCad calls the board
`/Volumes/devbox/…`, a path that doesn't exist on the agent's machine, and Waymark needs the `.kicad_pro` beside it
for the net classes and rules. Separate several pairs with commas.

## Each session

1. On your computer, open the board in KiCad's PCB editor from the mount.
2. Start the tunnel on your computer, and leave it running:

   ```sh
   ssh devbox rm -f kicad.sock && ssh -N -o ExitOnForwardFailure=yes -R /home/me/kicad.sock:/tmp/kicad/api.sock devbox
   ```

   The `rm` clears the socket file a previous tunnel left behind. Without it, SSH refuses to forward.
3. Start the agent on its machine and ask for the board's status.

Save in KiCad as usual: Waymark never does. Stop the tunnel with Ctrl+C when you finish routing.

## When it doesn't work

| What you see | Cause |
|---|---|
| `remote port forwarding failed for listen path` | An old `kicad.sock` is in the way: run the `rm` above |
| `KiCad is not reachable` | The tunnel is down, KiCad is closed, or its API is off |
| `that file isn't on this machine` | `WAYMARK_PATH_MAP` is missing, or its left side isn't the path KiCad shows |
| `WRONG_BOARD` | Another board is open in KiCad |
| Every call fails with two KiCads open | The second one uses `/tmp/kicad/api-<pid>.sock`: forward that one |

## What the tunnel allows

Anything on the agent's machine running as your user there can use the forwarded socket. It gives access to KiCad,
not to a shell, but KiCad's API can change the open board and save a copy of it, and its project file, to any folder
you can write to on your computer. Keep the tunnel open only while you route.

The agent's machine needs no SSH key to your computer, and no port is opened on either side.

## Speed

Every request to KiCad crosses the network, and a call makes several. With a 120 ms round trip and a small board:

| Call | KiCad on the same machine | Through the tunnel |
|---|---|---|
| `board_status` | 0.8 s | 1.5 s |
| `route_batch`, one connection | 2.0 s | 3.4 s |
| `route_batch`, six connections in one call | 1.7 s | 6.5 s |

So ask for several connections at once. Each still gets an undo step of its own.
