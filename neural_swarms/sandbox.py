"""Where an agent may write, and the OS sandbox that enforces it for Claude Code and Codex.

neural-code has its own sandbox and settings (swarm.setup); this is for the agents that have
none: the two ACP adapters, and the plain `claude` and `codex` CLIs. Which sandbox depends on
the machine (backend()):

  macOS     seatbelt (sandbox-exec). The profile is adapted from neural-code's, which is
            adapted from openai/codex (Apache-2.0). https://github.com/openai/codex
  Linux     bubblewrap (bwrap), if it is installed and works here (in some containers it can't)
  else      none: Windows, or Linux without a working bwrap. The agents still run, but only the
            harness's permission check (permissions.py) and, for Codex, Codex's own sandbox
            stand between them and your files.

NEURAL_SWARMS_SANDBOX picks: `auto` (the default: the OS sandbox if there is one, else none, with
a warning), `required` (refuse Claude Code and Codex agents without one) or `off` (never wrap).
"""

import functools
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .config import PROJECT

ADAPTERS = ("neuralcode", "claude-agent-acp", "codex-acp", "claude", "codex", "agy", "hermes", "hermes-acp")
SANDBOXED = ("claude-agent-acp", "codex-acp", "claude", "codex", "agy", "hermes", "hermes-acp")  # the ones this module wraps
ACP = ("claude-agent-acp", "codex-acp")  # the ACP adapters: a home of their own in the run
HERMES = ("hermes", "hermes-acp")  # isolated HERMES_HOME overlay per agent, reusing the user's install & logins

# The `claude` CLI runs on your own login, so it writes where your Claude Code does: its folder,
# its settings file (saved through temp files next to it) and its log cache.
CLAUDE_CACHE = (Path.home() / "Library" / "Caches" if sys.platform == "darwin"
                else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")) / "claude-cli-nodejs"
CLAUDE_PATHS = [Path.home() / ".claude", CLAUDE_CACHE]
# The `codex` CLI, the same way: on your own ChatGPT login, so it writes where your Codex does.
CODEX_PATHS = [Path.home() / ".codex"]
# `agy acp` runs on your own Google login, so it reads and writes ~/.gemini.
AGY_PATHS = [Path.home() / ".gemini"]
CLAUDE_FILES = "^" + str(Path.home() / ".claude.json").replace(".", r"\.") + r"(\..*)?$"  # seatbelt: a regex
CLAUDE_FILE = Path.home() / ".claude.json"  # bubblewrap binds files, not patterns: the file itself

# The adapter must reach its model API, so network is open for them whatever the agent's
# `network` grant says (that one is an ACP tool policy, see permissions.py). HTTPS also
# needs Apple's system services (name lookup, certificate checks).
NETWORK_SERVICES = r"""(allow network*)
(allow system-socket)
(allow mach-lookup (global-name-regex #"^com\.apple\."))"""


def adapter(command):
    """Which adapter a configured command is: the program's name, if it is one we know.
    On Windows the installed program is claude.cmd or codex.exe: the extension doesn't count.
    `[hermes, acp]` is routed to `hermes-acp`, while plain `[hermes]` uses the CLI driver."""
    name = Path(command[0]).name if command else ""
    if name.lower().endswith((".exe", ".cmd", ".bat", ".ps1")):
        name = name.rsplit(".", 1)[0]
    if name == "hermes" and len(command) > 1 and command[1] == "acp":
        return "hermes-acp"
    return name if name in ADAPTERS else None


def hermes_user_home():
    """Where the user's Hermes install, plugins and credentials live (matches Hermes's own default)."""
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"]).expanduser()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "hermes"
    return Path.home() / ".hermes"


def _rt_marker(home_dir):
    """Supervisor-owned marker recording the atomic mkdtemp runtime dir for *home_dir* (lives in
    `<run>/settings/`, hidden from and unwritable by the agent)."""
    home_dir = Path(home_dir).resolve()
    if home_dir.parent.name == "homes":
        return home_dir.parent.parent / "settings" / f"{home_dir.name}.hermes-rt"
    return home_dir.with_name(f".{home_dir.name}.hermes-rt")


def _needs_short_socket_dir(home_dir):
    return sys.platform != "win32" and len(str(Path(home_dir) / ".hermes" / "gateway.sock").encode("utf-8")) > 95


def hermes_runtime_dir(home_dir, *, create=False):
    """Return the supervisor-allocated 0o700 runtime dir for Hermes' Unix control socket when
    `<home_dir>/.hermes/gateway.sock` would exceed POSIX's ~100-byte sun_path limit. Allocated
    atomically with `mkdtemp` and recorded in a supervisor-owned marker file (never a predictable
    path under shared `/tmp`)."""
    if not _needs_short_socket_dir(home_dir):
        return None
    marker = _rt_marker(home_dir)
    if marker.is_file() and not marker.is_symlink():
        recorded = Path(marker.read_text().strip())
        if recorded.is_dir() and not recorded.is_symlink():
            try:
                if recorded.stat().st_uid == os.getuid():
                    return recorded
            except OSError:
                pass
    if not create:
        return None
    base = Path("/tmp").resolve() if Path("/tmp").exists() else Path(tempfile.gettempdir()).resolve()
    rt = Path(tempfile.mkdtemp(prefix="ns-h-", dir=str(base)))
    marker.parent.mkdir(parents=True, exist_ok=True)
    tmp = marker.with_name(f".{marker.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(str(rt))
    tmp.replace(marker)
    return rt


def hermes_also(home_dir):
    """Extra writable paths a sandboxed Hermes agent needs: ONLY `installs/<key>/locks` and
    `installs/<key>/leases` (keeping installed environments, plugins, and `~/.hermes` itself
    read-only), plus the atomic short socket dir when sun_path needs one."""
    src = hermes_user_home()
    paths = []
    installs = src / "installs"
    if installs.is_dir():
        for entry in sorted(installs.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                for sub in ("locks", "leases"):
                    target = entry / sub
                    if target.is_dir() and not target.is_symlink():
                        paths.append(target)
    rt = hermes_runtime_dir(home_dir)
    if rt is not None:
        paths.append(rt)
    return paths


def _link_or_copy(target: Path, link: Path):
    """Symlink *target* at *link*; on Windows without symlink privileges, fall back to a directory
    junction (verified, no shell metacharacters) or copy for small cache files."""
    if link.exists() or link.is_symlink():
        return
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
        return
    except OSError as exc:
        if sys.platform == "win32" and target.is_dir():
            if any(ch in str(target) + str(link) for ch in '&|<>^%"\r\n'):
                raise RuntimeError(f"cannot create Windows junction for path with shell metacharacters: {target}") from exc
            done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                  capture_output=True, text=True, check=False)
            if done.returncode != 0 or not link.exists():
                raise RuntimeError(f"failed to link Hermes dir {target}: {done.stderr.strip() or done.stdout.strip()}") from exc
            return
        if target.is_file():
            shutil.copy2(target, link)
            return
        raise


def _is_link_or_junction(path: Path) -> bool:
    """True if *path* is a symlink or (on Windows) a directory junction / reparse point."""
    if path.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _atomic_write_text(path: Path, text: str, mode: int = 0o600):
    """Write *path* atomically without following symlinks or Windows junctions at *path* or its parent."""
    if _is_link_or_junction(path.parent) or _is_link_or_junction(path):
        raise RuntimeError(f"refusing to write through link: {path}")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if _is_link_or_junction(tmp):
        raise RuntimeError(f"refusing to replace linked temp file: {tmp}")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as out:
        out.write(text)
    os.replace(tmp, path)


def prepare_hermes_home(home_dir, mcp_servers=None):
    """Prepare a per-agent isolated HERMES_HOME under `<home_dir>/.hermes` so each agent runs its
    own sandboxed gateway and private state.db, while reusing the user's installed runtime, plugins
    and credentials. Always strips personal `mcp_servers` from the copied config.yaml (replacing
    with `mcp_servers or {}`), refuses links/junctions on supervisor-written paths, and never
    symlinks `hermes-agent` (so Hermes never rewrites host launchers)."""
    import yaml

    home_dir = Path(home_dir)
    for part in (home_dir, home_dir.parent):
        if _is_link_or_junction(part):
            raise RuntimeError(f"refusing to use linked agent home: {part}")
    hhome = home_dir / ".hermes"
    if _is_link_or_junction(hhome):
        raise RuntimeError(f"refusing to use linked HERMES_HOME: {hhome}")
    hhome.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(hhome, 0o700)
    src = hermes_user_home()
    if src.is_dir():
        for dname in ("tools", "installs", "plugins", "cache", "bin", "skills",
                      "models_dev_cache.json", "provider_models_cache.json"):
            target = src / dname
            if target.exists():
                _link_or_copy(target, hhome / dname)
        for fname in (".env", "auth.json", "config.yaml"):
            source, dest = src / fname, hhome / fname
            if source.is_file() and not dest.exists() and not _is_link_or_junction(dest):
                shutil.copy2(source, dest)
        creds = src / "credentials"
        if creds.is_dir() and not (hhome / "credentials").exists() and not _is_link_or_junction(hhome / "credentials"):
            shutil.copytree(creds, hhome / "credentials")
    # Always rewrite mcp_servers: CLI gets the swarm/world servers; ACP gets {} so personal MCP
    # servers never leak alongside session/new's mcpServers.
    cfg_path = hhome / "config.yaml"
    if _is_link_or_junction(cfg_path):
        raise RuntimeError(f"refusing to write linked Hermes config: {cfg_path}")
    cfg = (yaml.safe_load(cfg_path.read_text()) if cfg_path.is_file() else None) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    cfg["mcp_servers"] = mcp_servers or {}
    _atomic_write_text(cfg_path, yaml.safe_dump(cfg, sort_keys=False))
    hermes_runtime_dir(home_dir, create=True)
    return hhome


def _hermes_gateway_socket(hhome: Path, rt: Path | None) -> Path | None:
    """Locate this agent's gateway control socket, refusing any path outside *hhome* or *rt*."""
    direct = hhome / "gateway.sock"
    if direct.exists() and not direct.is_symlink():
        return direct
    pointer = hhome / "gateway.sock.path"
    if pointer.is_file() and not pointer.is_symlink():
        try:
            candidate = Path(pointer.read_text().strip())
        except OSError:
            return None
        allowed = [hhome.resolve()] + ([rt.resolve()] if rt is not None else [])
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if candidate.exists() and not candidate.is_symlink() and any(resolved.is_relative_to(root) for root in allowed):
            return candidate
    return None


def _socket_peer_pid(conn) -> int | None:
    """Kernel-authenticated peer PID on a connected AF_UNIX socket (macOS LOCAL_PEERPID / Linux SO_PEERCRED)."""
    import socket
    import struct

    try:
        if sys.platform == "darwin":
            return struct.unpack("i", conn.getsockopt(0, 2, 4))[0]  # SOL_LOCAL=0, LOCAL_PEERPID=2
        if sys.platform.startswith("linux"):
            return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERCRED", 17), 12))[0]
    except OSError:
        return None
    return None


def _verified_hermes_gateway_pid(hhome: Path, rt: Path | None) -> int | None:
    """Query the gateway control socket's `identify` verb, require the kernel-authenticated socket
    peer PID to match the reported PID, and cross-check the live process command so cleanup can
    never be tricked into signaling an unrelated Hermes gateway or arbitrary PID."""
    import json
    import socket

    sock_path = _hermes_gateway_socket(hhome, rt)
    if sock_path is None or sys.platform == "win32":
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2.0)
            conn.connect(str(sock_path))
            peer_pid = _socket_peer_pid(conn)
            conn.sendall(b'{"protocol": 1, "verb": "identify"}\n')
            chunks = []
            while True:
                data = conn.recv(4096)
                if not data or b"\n" in data:
                    chunks.append(data)
                    break
                chunks.append(data)
        resp = json.loads(b"".join(chunks).splitlines()[0].decode("utf-8"))
    except (OSError, ValueError, IndexError):
        return None
    if not isinstance(resp, dict) or resp.get("ok") is not True:
        return None
    info = resp.get("result") or {}
    pid = info.get("pid")
    reported_home = info.get("hermes_home")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or not isinstance(reported_home, str):
        return None
    if peer_pid is not None and peer_pid != pid:
        return None
    try:
        if Path(reported_home).resolve() != hhome.resolve():
            return None
    except OSError:
        return None
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=5).stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return None
    return pid if ("hermes" in cmd and "gateway" in cmd) else None


def stop_hermes_gateway(home_dir):
    """Stop the private sessions-only Hermes gateway started inside this agent's HERMES_HOME.
    Authenticates the gateway via its kernel-verified AF_UNIX control socket (`identify` + peer PID)
    before signaling SIGTERM and waiting for exit — never trusts agent-writable PID files and never
    spawns an unsandboxed `hermes` subprocess that could touch host launchers."""
    import signal
    import time

    hhome = Path(home_dir) / ".hermes"
    rt = hermes_runtime_dir(home_dir)
    exited = True
    if hhome.is_dir() and not _is_link_or_junction(hhome):
        pid = _verified_hermes_gateway_pid(hhome, rt)
        if pid is not None:
            exited = False
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                exited = True
            if not exited:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        exited = True
                        break
                    time.sleep(0.1)
    if exited and rt is not None and rt.is_dir() and not _is_link_or_junction(rt):
        for child in rt.iterdir():
            if child.name.startswith("hermes-gw-") and not _is_link_or_junction(child):
                shutil.rmtree(child, ignore_errors=True)


def write_roots(run, agent_id, write, project=None):
    """The folders an agent may write, resolved: its own (with its outbox), the shared folders
    its grant names, and the user's project only if the grant has `project`. The permission
    check and the OS sandbox both start from this, so they can't disagree."""
    run = Path(run)
    roots = [run / "agents" / agent_id]
    roots += [run / "shared" / name for name in write if name != PROJECT]
    if PROJECT in write and project:
        roots.append(Path(project))
    return [root.resolve() for root in roots]


def home(run, agent_id):
    """The agent's own home inside the run: HOME, the adapter's config folder, temp and caches."""
    return (Path(run) / "homes" / agent_id).resolve()


def quote(path):
    """A path as a seatbelt string literal."""
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def layers(roots, home_dir, hide=(), readable=(), also=()):
    """Seatbelt rules for what's hidden, readable and writable, shallowest path first: the later
    rule wins in a profile, so a deeper path overrides the one it sits in (as in neural-code)."""
    marked = [(Path(p), "hide") for p in hide] + [(Path(p), "read") for p in readable]
    marked += [(Path(p), "write") for p in [*roots, home_dir, *also]]
    rules = {"hide": "(deny file-read* file-write* file-link (subpath {0}))",
             "read": "(allow file-read* (subpath {0}))\n(deny file-write* file-link (subpath {0}))",
             "write": "(allow file-read* file-write* file-link (subpath {0}))"}
    lines = [rules[kind].format(quote(p)) for p, kind in sorted(marked, key=lambda m: len(m[0].parts))]
    # The folders between a hidden one and what it may see inside it: each one itself (its
    # name list), not what's in it. Node needs them to know its working directory, and Claude
    # Code checks every folder above its settings before it will start.
    steps = set()
    for hidden in [Path(p) for p in hide]:
        for path, kind in marked:
            if kind != "hide" and hidden in path.parents:
                steps |= {a for a in path.parents if a == hidden or hidden in a.parents}
    lines += [f"(allow file-read* (literal {quote(a)}))" for a in sorted(steps)]
    return "\n".join(lines)


def profile(roots, home_dir, hide=(), readable=(), also=(), files=None):
    """Deny by default; read anything but the hidden places (the run, minus what the agent may
    read there); write only the roots, the agent's home and the null devices.
    Terminals can be opened and set up (ioctl): `agy` runs every shell command in one.
    `.git` under a root stays read-only, as in neural-code. also, files: more folders, and a regex
    of files, it may write (the `claude` CLI's own: CLAUDE_PATHS, CLAUDE_FILES)."""
    git = " ".join(f"(subpath {quote(p / '.git')})" for p in roots)
    return f"""(version 1)
(deny default)
(allow process-exec process-fork signal)
(allow file-read*)
(allow sysctl-read)
(allow user-preference-read)
(allow pseudo-tty)
(allow ipc-posix-sem)
(allow ipc-posix-shm*)
(allow iokit-open)
(allow process-info* (target same-sandbox))
{NETWORK_SERVICES}
(allow file-write* (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper") (literal "/dev/ptmx") (regex #"^/dev/ttys[0-9]+$"))
(allow file-ioctl (literal "/dev/ptmx") (regex #"^/dev/ttys[0-9]+$"))
{layers(roots, home_dir, hide, readable, also)}
{f'(allow file-write* (regex #"{files}"))' if files else ""}
(deny file-write* {git})
"""


DOC = "https://github.com/avbiswas/neural-swarms/blob/main/docs/sandbox.md"  # how to install a sandbox, on every OS

# The bwrap command line, minus the layers: all of / read-only, then the layers on top. /dev and
# /proc are the host's, bound, not fresh mounts: a new /proc needs its own PID namespace, which
# Docker refuses even unconfined. The network stays: the agents must reach their model.
BWRAP = ["bwrap", "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--ro-bind", "/proc", "/proc",
         "--die-with-parent"]


def mode():
    """NEURAL_SWARMS_SANDBOX: auto, required or off."""
    value = os.environ.get("NEURAL_SWARMS_SANDBOX", "auto").strip().lower()
    return {"": "auto", "none": "off", "0": "off", "false": "off", "no": "off", "1": "required", "on": "required",
            "true": "required", "yes": "required"}.get(value, value)


@functools.cache
def bwrap_works():
    """Can bubblewrap start a program here? Installed isn't enough: containers often forbid the
    user namespaces it needs."""
    if not shutil.which("bwrap"):
        return False
    try:
        return subprocess.run([*BWRAP, "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def backend():
    """The OS sandbox that fences Claude Code and Codex agents here: "seatbelt", "bubblewrap" or None."""
    if mode() == "off":
        return None
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return "seatbelt"
    if sys.platform.startswith("linux") and bwrap_works():
        return "bubblewrap"
    return None


def missing():
    """Why there is no OS sandbox here (None if there is one), with what would give one."""
    if backend():
        return None
    if mode() == "off":
        return "NEURAL_SWARMS_SANDBOX=off"
    if sys.platform == "darwin":
        return "sandbox-exec was not found"
    if sys.platform.startswith("linux"):
        return ("bubblewrap (bwrap) doesn't work here (a container that forbids user namespaces?)"
                if shutil.which("bwrap") else "bubblewrap isn't installed (apt install bubblewrap)")
    return f"there is no OS sandbox for {sys.platform}"


def bwrap_args(roots, home_dir, hide=(), readable=(), also=(), files=()):
    """bubblewrap's version of profile(): the same layers as mounts, shallowest first, so a deeper
    path covers the one it sits in. Hidden folders become an empty tmpfs (what is readable or
    writable inside them is bound back on top); `.git` under a root is bound back read-only.
    Paths that don't exist can't be mounted: writable ones are created, the rest skipped."""
    marked = [(Path(p), "hide") for p in hide] + [(Path(p), "read") for p in readable]
    marked += [(Path(p), "write") for p in [*roots, home_dir, *also]]
    marked += [(Path(p), "write") for p in files if Path(p).exists()]
    args = []
    for path, kind in sorted(marked, key=lambda m: len(m[0].parts)):
        if kind == "write" and not path.exists():
            path.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            continue
        if kind == "hide":
            args += ["--tmpfs", str(path)] if path.is_dir() else ["--ro-bind", "/dev/null", str(path)]
        else:
            args += ["--bind" if kind == "write" else "--ro-bind", str(path), str(path)]
    for root in roots:
        if (Path(root) / ".git").exists():
            args += ["--ro-bind", str(Path(root) / ".git"), str(Path(root) / ".git")]
    return args


def check_platform():
    """None if Claude Code and Codex agents may run here, else why not. Without an OS sandbox they
    still may, unless NEURAL_SWARMS_SANDBOX=required: then see warning()."""
    if mode() == "required" and not backend():
        return (f"Claude Code and Codex agents need an OS sandbox (NEURAL_SWARMS_SANDBOX=required), and {missing()}. "
                f"To install one: {DOC}")
    return None


def warning():
    """What to tell the user before running Claude Code or Codex agents unsandboxed, or None."""
    why = missing()
    if not why or mode() == "off":
        return None if not why else ("no OS sandbox for Claude Code and Codex agents (NEURAL_SWARMS_SANDBOX=off): "
                                     "only the harness's permission check limits what they write")
    return (f"no OS sandbox for Claude Code and Codex agents: {why}. They still run; the harness's permission "
            "check (and Codex's own sandbox) limit what they write, but a shell command could reach past them. "
            f"To install one (also without root): {DOC}")


def environment(home_dir, name):
    """What the adapter sees instead of your home: everything it writes lands in the run.
    Keys are not here; they come from the environment the supervisor already has.
    The `claude` CLI keeps your home (your login is there) and only gets its scratch moved."""
    if name in ("codex", "agy"):
        return {"TMPDIR": str(home_dir / "tmp")}
    if name in HERMES:
        env = {"TMPDIR": str(home_dir / "tmp"), "HERMES_HOME": str(home_dir / ".hermes")}
        rt = hermes_runtime_dir(home_dir)
        if rt is not None:
            env["XDG_RUNTIME_DIR"] = str(rt)
        return env
    if name == "claude":
        return {"TMPDIR": str(home_dir / "tmp"), "CLAUDE_CODE_TMPDIR": str(home_dir / "tmp"),
                "DISABLE_AUTOUPDATER": "1"}
    env = {"HOME": str(home_dir), "TMPDIR": str(home_dir / "tmp"),
           "XDG_CONFIG_HOME": str(home_dir / ".config"), "XDG_CACHE_HOME": str(home_dir / ".cache"),
           "XDG_DATA_HOME": str(home_dir / ".local" / "share"), "XDG_STATE_HOME": str(home_dir / ".local" / "state"),
           "npm_config_cache": str(home_dir / ".npm")}
    env["CLAUDE_CONFIG_DIR" if name == "claude-agent-acp" else "CODEX_HOME"] = str(
        home_dir / (".claude" if name == "claude-agent-acp" else ".codex"))
    if name == "claude-agent-acp":  # its Bash tool's scratch; else /tmp/claude-<uid>, outside the sandbox
        env["CLAUDE_CODE_TMPDIR"] = env["TMPDIR"]
    return env


def adapter_env(base, home_dir, name):
    """The harness's environment, moved into the agent's home. CLAUDECODE goes: Claude Code
    refuses to start under another Claude Code, and the supervisor may have been started from one."""
    return {**{k: v for k, v in base.items() if k != "CLAUDECODE"}, **environment(home_dir, name)}


def toml_list(paths):
    """Paths as a TOML array of strings (JSON's quoting is valid TOML basic-string quoting)."""
    import json

    return "[" + ", ".join(json.dumps(str(p)) for p in paths) + "]"


def codex_config(roots, fenced):
    """Codex's config.toml. Fenced by our sandbox: no sandbox of its own (it can't nest in ours).
    Unfenced: its workspace-write sandbox, widened to every folder the agent may write, with
    network (the agent's network grant is a tool policy). Never asks; logs in from memory."""
    top = ['sandbox_mode = "danger-full-access"' if fenced else 'sandbox_mode = "workspace-write"',
           'approval_policy = "never"', 'cli_auth_credentials_store = "ephemeral"']
    if fenced:
        return "\n".join(top) + "\n"
    return "\n".join([*top, "", "[sandbox_workspace_write]", f"writable_roots = {toml_list(roots)}",
                      "network_access = true"]) + "\n"


def codex_sandbox_args(roots):
    """`codex exec` flags for Codex's own sandbox, for when nothing of ours fences it."""
    return ["-s", "workspace-write", "-c", f"sandbox_workspace_write.writable_roots={toml_list(roots)}",
            "-c", "sandbox_workspace_write.network_access=true"]


def wrap(command, name, run, agent_id, write, project=None, hide=(), readable=()):
    """The argv that starts an adapter inside the OS sandbox (backend()), or the command as it is
    when there is none. No shell string: the program and its arguments go through as they are.
    Creates the agent's home (and, for Codex, its settings)."""
    why = check_platform()
    if why:
        raise RuntimeError(why)
    kind = backend()
    home_dir = home(run, agent_id)
    env = environment(home_dir, name)
    for key in ("TMPDIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        if key in env:
            Path(env[key]).mkdir(parents=True, exist_ok=True)
    roots = write_roots(run, agent_id, write, project)
    if name == "codex-acp":
        # Inside our sandbox, Codex would sandbox its own commands too, which cannot nest: ours is
        # the fence, and Codex doesn't ask before acting (see session_settings, which picks the mode
        # its turns really use). With no sandbox of ours, Codex's own is the fence: workspace-write,
        # widened to the agent's write roots. The key it logs in with stays in memory, not in an
        # auth.json in the run.
        (Path(env["CODEX_HOME"]) / "config.toml").write_text(codex_config(roots, fenced=bool(kind)))
    if name in HERMES:
        prepare_hermes_home(home_dir)
    also = hermes_also(home_dir) if name in HERMES else {"claude": CLAUDE_PATHS, "codex": CODEX_PATHS, "agy": AGY_PATHS}.get(name, ())
    if kind == "seatbelt":
        files = CLAUDE_FILES if name == "claude" else None
        return ["sandbox-exec", "-p", profile(roots, home_dir, hide, readable, also, files), *command]
    if kind == "bubblewrap":
        files = [CLAUDE_FILE] if name == "claude" else []
        return [*BWRAP, *bwrap_args(roots, home_dir, hide, readable, also, files), "--", *command]
    return list(command)


def auth_method(methods, env):
    """The adapter's login that works with the keys in `env` (Codex needs it told; Claude
    just reads ANTHROPIC_API_KEY), or None."""
    for method in methods or []:
        names = [v["name"] for v in method.get("vars", [])]
        if method.get("type") == "env_var" and names and all(env.get(n) for n in names):
            return method["id"]
        # codex-acp 2.x: one `api-key` login that doesn't say which variables it reads.
        if method.get("id") == "api-key" and (env.get("CODEX_API_KEY") or env.get("OPENAI_API_KEY")):
            return method["id"]
    return None


def session_settings(name, session, model, effort=None, fenced=True):
    """The session/set_config_option calls that set a new session up: its model, its effort if
    given, and its mode. Claude: `default`, so it asks and the harness answers (its own default,
    `auto`, has Claude decide). Codex: `agent-full-access`, as every other mode sandboxes its
    commands, which can't nest inside our sandbox; ours is the fence. Unfenced (no OS sandbox of
    ours: fenced=False), Codex's `agent` mode instead: its own sandbox, and it asks before going
    past it, which the harness answers from the grants. The adapter's options are the truth: a value it
    doesn't offer is an error here, not a silent default."""
    options = {o.get("category"): o for o in session.get("configOptions") or []}
    if name == "hermes-acp":  # ids are "provider:model"; a bare model name works when unique
        model = resolve_hermes_model(options.get("model"), model)
    wanted = [("model", model, "model")] + ([("thought_level", effort, "effort")] if effort else [])
    if name in ("claude-agent-acp", "agy"):
        wanted.append(("mode", "default", "permission mode"))
    if name == "codex-acp":
        wanted.append(("mode", "agent-full-access" if fenced else "agent", "mode"))
    if name == "hermes-acp":  # `ask`: edits go through the harness's permission check, answered from grants
        wanted.append(("mode", "ask", "permission mode"))
    calls = []
    for category, value, what in wanted:
        option = options.get(category)
        if not option:
            raise RuntimeError(f"{name} offers no {what} setting, so '{value}' can't be used")
        offered = [o.get("value") for o in option.get("options", [])]
        if value not in offered:
            matches = ([v for v in offered if isinstance(v, str) and v.split(":", 1)[-1] == value]
                       if name == "hermes-acp" and category == "model" else [])
            if matches:
                shown = ", ".join(matches[:10]) + (f", ... ({len(matches)} matches)" if len(matches) > 10 else "")
                raise RuntimeError(f"{name} model '{value}' is ambiguous (matches: {shown})")
            shown = ", ".join(map(str, offered)) if len(offered) <= 20 else (
                ", ".join(map(str, offered[:10])) + f", ... ({len(offered)} offered)")
            raise RuntimeError(f"{name} has no {what} '{value}' (it offers: {shown})")
        calls.append(("session/set_config_option",
                      {"sessionId": session["sessionId"], "configId": option["id"], "value": value}))
    return calls


def resolve_hermes_model(option, model):
    """Hermes' model ids are `provider:model`. Accept the exact id, or a bare model name when it
    names exactly one offered value."""
    if not option:
        return model
    offered = [o.get("value") for o in option.get("options", [])]
    if model in offered:
        return model
    bare = [v for v in offered if isinstance(v, str) and v.split(":", 1)[-1] == model]
    return bare[0] if len(bare) == 1 else model


def usage(name, home_dir):
    """The adapter's tokens so far, read from the logs it keeps in its home - neither adapter
    reports usage over ACP. Same keys as neural-code's session usage; prompt includes cached.

    Claude Code: one line per content block, each repeating its API message's usage, so count
    each message id once. Codex: running totals in token_count events, one log per session."""
    import json

    total = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
    if name == "claude-agent-acp":
        seen = set()
        for log in (Path(home_dir) / ".claude" / "projects").glob("**/*.jsonl"):
            for line in log.read_text(errors="replace").splitlines():
                if '"usage"' not in line:
                    continue
                try:
                    message = json.loads(line).get("message") or {}
                except ValueError:
                    continue  # a line still being written
                use = message.get("usage")
                if not isinstance(use, dict) or message.get("id") in seen:
                    continue
                seen.add(message.get("id"))
                cached = use.get("cache_read_input_tokens") or 0
                total["prompt_tokens"] += (use.get("input_tokens") or 0) + (use.get("cache_creation_input_tokens") or 0) + cached
                total["cached_tokens"] += cached
                total["completion_tokens"] += use.get("output_tokens") or 0
    elif name == "codex-acp":
        for log in (Path(home_dir) / ".codex" / "sessions").glob("**/*.jsonl"):
            last = None
            for line in log.read_text(errors="replace").splitlines():
                if '"token_count"' in line:
                    try:
                        last = ((json.loads(line).get("payload") or {}).get("info") or {}).get("total_token_usage") or last
                    except ValueError:
                        continue
            if last:
                total["prompt_tokens"] += last.get("input_tokens") or 0
                total["cached_tokens"] += last.get("cached_input_tokens") or 0
                total["completion_tokens"] += last.get("output_tokens") or 0
    return total
