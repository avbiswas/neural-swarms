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
from pathlib import Path

from .config import PROJECT

ADAPTERS = ("neuralcode", "claude-agent-acp", "codex-acp", "claude", "codex", "agy", "hermes-acp")
SANDBOXED = ("claude-agent-acp", "codex-acp", "claude", "codex", "agy", "hermes-acp")  # the ones this module wraps
ACP = ("claude-agent-acp", "codex-acp")  # the ACP adapters: a home of their own in the run

# The `claude` CLI runs on your own login, so it writes where your Claude Code does: its folder,
# its settings file (saved through temp files next to it) and its log cache.
CLAUDE_CACHE = (Path.home() / "Library" / "Caches" if sys.platform == "darwin"
                else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")) / "claude-cli-nodejs"
CLAUDE_PATHS = [Path.home() / ".claude", CLAUDE_CACHE]
# The `codex` CLI, the same way: on your own ChatGPT login, so it writes where your Codex does.
CODEX_PATHS = [Path.home() / ".codex"]
# `agy acp` runs on your own Google login, so it reads and writes ~/.gemini.
AGY_PATHS = [Path.home() / ".gemini"]
# `hermes-acp` runs on your own Hermes config (`~/.hermes`): its sessions, skills and logins.
HERMES_PATHS = [Path.home() / ".hermes"]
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
    On Windows the installed program is claude.cmd or codex.exe: the extension doesn't count."""
    name = Path(command[0]).name if command else ""
    if name.lower().endswith((".exe", ".cmd", ".bat", ".ps1")):
        name = name.rsplit(".", 1)[0]
    return name if name in ADAPTERS else None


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
    if name == "claude":
        return {"TMPDIR": str(home_dir / "tmp"), "CLAUDE_CODE_TMPDIR": str(home_dir / "tmp"),
                "DISABLE_AUTOUPDATER": "1"}
    if name == "hermes-acp":
        # Keeps your home (the Hermes config, skills and logins live there); only its scratch moves.
        return {"TMPDIR": str(home_dir / "tmp")}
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
    also = {"claude": CLAUDE_PATHS, "codex": CODEX_PATHS, "agy": AGY_PATHS, "hermes-acp": HERMES_PATHS}.get(name, ())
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
    if name == "hermes-acp":  # its ids are "provider:model"; a bare model name is taken when it names one
        model = resolve_hermes_model(options.get("model"), model)
    wanted = [("model", model, "model")] + ([("thought_level", effort, "effort")] if effort else [])
    if name in ("claude-agent-acp", "agy"):
        wanted.append(("mode", "default", "permission mode"))
    if name == "codex-acp":
        wanted.append(("mode", "agent-full-access" if fenced else "agent", "mode"))
    if name == "hermes-acp":  # `ask`: edits go through the harness's permission check, answered from the grants
        wanted.append(("mode", "ask", "permission mode"))
    calls = []
    for category, value, what in wanted:
        option = options.get(category)
        if not option:
            raise RuntimeError(f"{name} offers no {what} setting, so '{value}' can't be used")
        offered = [o.get("value") for o in option.get("options", [])]
        if value not in offered:
            shown = ", ".join(map(str, offered)) if len(offered) <= 20 else (
                ", ".join(map(str, offered[:10])) + f", ... ({len(offered)} offered)")
            raise RuntimeError(f"{name} has no {what} '{value}' (it offers: {shown})")
        calls.append(("session/set_config_option",
                      {"sessionId": session["sessionId"], "configId": option["id"], "value": value}))
    return calls


def resolve_hermes_model(option, model):
    """Hermes' model values are "provider:model" (165 of them on this machine). Accept the value
    itself, or the bare model name when it names exactly one of them."""
    if not option:
        return model
    offered = [o.get("value") for o in option.get("options", [])]
    if model in offered:
        return model
    bare = [v for v in offered if isinstance(v, str) and v.split(":", 1)[-1] == model]
    if len(bare) == 1:
        return bare[0]
    return model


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
