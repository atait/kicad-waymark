"""The `kicad-waymark` command: `init` sets Waymark up in a project; with no arguments it is the MCP server.

`init` writes two things into the project folder and nothing outside it:

- `.mcp.json`: a `waymark` server, started by uvx at this exact version (or by pixi, which fetches uv, or from
  the Python environment init runs in);
- the skill: `.agents/skills/waymark/SKILL.md`, linked from `.claude/skills/waymark` for Claude Code.

Everything else in those files and folders is left alone. Run it again to update.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__

PACKAGE = 'kicad-waymark'
SKILL = Path(__file__).parent / 'skill' / 'SKILL.md'
STAMP = '.waymark-installed'           # beside the skill: the hash of what init wrote, so an edited copy is never replaced
# Tools that change neither the board nor any file the user chose (snapshot_to_disk writes where it is told, so not here)
READ_TOOLS = ('board_status', 'render', 'query', 'diagnose', 'get_selection', 'highlight', 'check_copper')
CHECK_S = 180                          # the first start downloads about 57 MB


class InitError(Exception):
    """Something in the project init won't touch; the message says what to do."""


def server_command(runner, source=None):
    """The command that starts this version of the server: {'command', 'args'} for .mcp.json."""
    if runner == 'env':                                   # the environment init runs in, e.g. a conda one
        if source:
            raise InitError('--runner env starts the Waymark installed in this environment; leave --from out')
        return {'command': sys.executable, 'args': ['-m', 'waymark.cli']}
    if not source:
        uvx = [f'{PACKAGE}=={__version__}']
    elif Path(source).is_dir():                           # a checkout: editable, or uvx would keep running its first build
        uvx = ['--with-editable', source, PACKAGE]
    else:
        uvx = ['--from', source, PACKAGE]
    if runner == 'pixi':
        return {'command': 'pixi', 'args': ['exec', '-s', 'uv', 'uvx', *uvx]}
    return {'command': 'uvx', 'args': uvx}


def pick_runner(which=shutil.which):
    """uvx when it is on PATH, else pixi."""
    for name in ('uvx', 'pixi'):
        if which(name):
            return name
    raise InitError('neither uv nor pixi is on PATH; install one (https://docs.astral.sh/uv or https://pixi.sh)')


def read_json(path):
    """The JSON object in `path`, {} when there is no file. Anything else is refused, never overwritten."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8') or '{}')
    except ValueError as e:
        raise InitError(f'{path} is not valid JSON ({e}); fix it and run init again')
    if not isinstance(data, dict):
        raise InitError(f'{path} does not hold a JSON object; fix it and run init again')
    return data


def section(data, key, kind, path):
    """data[key], created empty when missing; refused when it isn't a `kind`."""
    value = data.setdefault(key, kind())
    if not isinstance(value, kind):
        raise InitError(f'{path}: "{key}" is not what init expects; fix it and run init again')
    return value


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def register(project, command):
    """Put the server in .mcp.json, keeping the other servers and this one's own settings (env). Returns a line."""
    path = project / '.mcp.json'
    data = read_json(path)
    servers = section(data, 'mcpServers', dict, path)
    old = servers.get('waymark')
    new = {**(old if isinstance(old, dict) else {}), **command}
    if old == new:
        return '.mcp.json: already up to date'
    servers['waymark'] = new
    write_json(path, data)
    return f".mcp.json: waymark {'updated' if old else 'added'}"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def install_skill(project, force=False):
    """Write the skill into .agents/skills and make Claude Code see it. Returns lines."""
    folder = project / '.agents' / 'skills' / 'waymark'
    target, stamp = folder / 'SKILL.md', folder / STAMP
    where = target.relative_to(project).as_posix()
    if target.exists() and digest(target) == digest(SKILL):
        lines = [f'{where}: already up to date']
    elif target.exists() and not force and not (stamp.exists() and stamp.read_text().strip() == digest(target)):
        lines = [f'{where}: LEFT ALONE, it has edits init did not make (--force replaces it)']
    else:
        folder.mkdir(parents=True, exist_ok=True)
        lines = [f"{where}: {'updated' if target.exists() else 'added'}"]
        shutil.copyfile(SKILL, target)
    if digest(target) == digest(SKILL):
        stamp.write_text(digest(target) + '\n')
    return lines + link_skill(project, folder)


def link_skill(project, folder):
    """Claude Code reads .claude/skills only: link the skill there, unless that folder already leads to it."""
    link = project / '.claude' / 'skills' / 'waymark'
    where = link.relative_to(project).as_posix()
    if link.exists() and link.resolve() == folder.resolve():
        return [f'{where}: already leads to it']
    if link.is_symlink() or link.exists():
        return [f'{where}: LEFT ALONE, it is another copy of the skill; delete it and run init again to link the new one']
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(os.path.relpath(folder.resolve(), link.parent.resolve()), target_is_directory=True)
        return [f'{where}: linked']
    except OSError:                                       # Windows without developer mode
        shutil.copytree(folder, link)
        return [f'{where}: copied (this system refused a link); after an update, delete it and run init again']


def allow_reads(project):
    """Let the read-only tools run without a prompt (.claude/settings.json). Returns a line."""
    path = project / '.claude' / 'settings.json'
    data = read_json(path)
    allow = section(section(data, 'permissions', dict, path), 'allow', list, path)
    new = [t for t in (f'mcp__waymark__{n}' for n in READ_TOOLS) if t not in allow]
    if not new:
        return '.claude/settings.json: already up to date'
    allow += new
    write_json(path, data)
    return f'.claude/settings.json: {len(new)} read-only tools run without a prompt'


def check_server(command, project, timeout=CHECK_S):
    """Start the registered command as an MCP client would and wait for its answer. This also downloads the
    packages now, so the client's first start doesn't time out on them. Returns (ok, text)."""
    hello = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'waymark-init', 'version': __version__}}}
    try:
        p = subprocess.Popen([command['command'], *command['args']], cwd=project, text=True, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        return False, f"{command['command']}: {e.strerror or e}"
    got, err = [], []
    threads = [threading.Thread(target=lambda: got.append(p.stdout.readline()), daemon=True),
               threading.Thread(target=lambda: err.extend(p.stderr), daemon=True)]
    for t in threads:
        t.start()
    try:
        p.stdin.write(json.dumps(hello) + '\n')
        p.stdin.flush()
    except OSError:                                       # it died at once: its stderr says why
        pass
    threads[0].join(timeout)
    try:
        info = json.loads(got[0])['result']['serverInfo']
        return True, f"{info['name']} {info['version']} answers"
    except (IndexError, ValueError, KeyError, TypeError):
        threads[1].join(1)
        return False, (''.join(err).strip()[-500:] or f'no answer in {timeout} s')
    finally:
        try:
            p.stdin.close()                               # end of input: the server stops, and uvx with it
        except OSError:
            pass
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


def kicad_cli_line():
    """Which kicad-cli the server will find; the DRC behind every commit needs it."""
    from .drc import KICAD_CLI
    try:
        v = subprocess.run([KICAD_CLI, 'version'], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 'kicad-cli: NOT FOUND; install KiCad 10 here, or set WAYMARK_KICAD_CLI in the env of .mcp.json'
    return f'kicad-cli: {v}' + ('' if v.startswith('10.') else '; Waymark needs KiCad 10.0.x')


def init(args):
    project = Path(args.project).expanduser().resolve()
    if not project.is_dir():
        raise InitError(f'{project} is not a folder')
    if project == Path.home().resolve():
        raise InitError('this is your home folder; run init in the project folder, or name it: init path/to/project')
    source = args.source
    if source and Path(source).expanduser().exists():     # a wheel or a folder: the client may start elsewhere
        source = str(Path(source).expanduser().resolve())
    command = server_command(args.runner or pick_runner(), source)
    print(f'Waymark {__version__} in {project}')
    print('  ' + register(project, command))
    for line in install_skill(project, args.force):
        print('  ' + line)
    if args.allow_reads:
        print('  ' + allow_reads(project))
    print('  ' + kicad_cli_line())
    if not args.no_check:
        print('  starting the server once (the first time downloads its packages) ...', flush=True)
        ok, text = check_server(command, project)
        print(f"  server: {text if ok else 'FAILED: ' + text}")
        if not ok:
            print('\nThe files are in place, but the server does not start yet. Fix that, then run init again.')
            return 1
    print('\nLeft for you:\n'
          '  1. In KiCad 10: Preferences > Plugins > Enable KiCad API, then open the board in the PCB editor.\n'
          '  2. Restart your agent in this folder and approve the waymark server when it asks.\n'
          '  3. Ask it: "What is still unrouted on this board?"')
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(prog=PACKAGE, description='Waymark: an MCP server that routes copper on the board open '
                                 'in KiCad 10. With no arguments, runs the server (stdio).')
    ap.add_argument('--version', action='version', version=f'{PACKAGE} {__version__}')
    sub = ap.add_subparsers(dest='cmd')
    sub.add_parser('serve', help='run the MCP server on stdio (the default)')
    i = sub.add_parser('init', help='set Waymark up in a project: .mcp.json and the skill')
    i.add_argument('project', nargs='?', default='.', help='the project folder (default: this one)')
    i.add_argument('--runner', choices=('uvx', 'pixi', 'env'), help='what starts the server: uvx (the default '
                   'if installed), pixi, or the Python environment this command is installed in')
    i.add_argument('--from', dest='source', metavar='SPEC', help='run Waymark from here instead of PyPI: a git+https URL, '
                                                                  'a wheel or a folder')
    i.add_argument('--allow-reads', action='store_true', help='let the read-only tools run without a prompt in Claude Code')
    i.add_argument('--force', action='store_true', help='replace the skill even if it was edited')
    i.add_argument('--no-check', action='store_true', help="don't start the server to test it")
    args = ap.parse_args(argv)
    if args.cmd == 'init':
        try:
            return init(args)
        except InitError as e:
            print(f'{PACKAGE} init: {e}', file=sys.stderr)
            return 2
    if sys.stdin.isatty():
        print(f'Waymark {__version__}: an MCP server, waiting for a client on stdin (Ctrl+C stops it). '
              f'To set it up in a project: {PACKAGE} init', file=sys.stderr)
    from .server import main as serve
    return serve()


if __name__ == '__main__':
    sys.exit(main())
