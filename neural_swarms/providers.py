"""Which agents you have set up, and the keys they run on.

  neural-swarm providers                     what's configured; in a terminal, pick some to set up
  neural-swarm providers add claude codex    set these up
  neural-swarm providers remove codex        forget one, and its key

Claude Code and Codex, as CLIs, run on the login they already have: adding one checks that
login (or starts it) and stores no secret. The others need an API key, typed at a hidden
prompt. Keys live in ~/.neural-swarms/providers.json, readable only by you: it isn't
encrypted, but every agent the harness sandboxes is denied that folder. An agent gets only its
own provider's keys, through its environment.

`launch` and `validate` refuse a swarm whose agents use a provider that isn't configured.
"""

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys

from .home import HOME
from .sandbox import HERMES, SANDBOXED, adapter, check_platform, hermes_user_home

FILE = HOME / "providers.json"

# program: what a swarm file's `command` starts. keys: what it needs, {variable: default or None}.
# login: for the CLIs, how to ask if you're logged in, and how to log in.
PROVIDERS = {
    "neural-code": {"program": "neuralcode", "command": "[neuralcode, --acp]",
                    "keys": {"BASE_URL": "https://openrouter.ai/api/v1", "API_KEY": None},
                    "install": "uv tool install git+https://github.com/avbiswas/neural-code"},
    "claude": {"program": "claude", "command": "[claude]",
               "status": ["claude", "auth", "status"], "login": ["claude", "auth", "login"],
               "install": "https://claude.com/claude-code"},
    "codex": {"program": "codex", "command": "[codex]",
              "status": ["codex", "login", "status"], "login": ["codex", "login"],
              "install": "npm install -g @openai/codex"},
    "claude-acp": {"program": "claude-agent-acp", "command": "[claude-agent-acp]", "keys": {"ANTHROPIC_API_KEY": None},
                   "install": "npm install -g @agentclientprotocol/claude-agent-acp"},
    "codex-acp": {"program": "codex-acp", "command": "[codex-acp]", "keys": {"OPENAI_API_KEY": None},
                  "install": "npm install -g @agentclientprotocol/codex-acp"},
    "agy": {"program": "agy", "command": "[agy, acp]",
            "status": ["agy", "login", "--status"], "login": ["agy", "login"],
            "install": "https://antigravity.google"},
    "hermes": {"program": "hermes", "command": "[hermes]",
               "status": ["hermes", "acp", "--check"], "login": ["hermes", "setup"],
               "install": "https://hermes-agent.nousresearch.com/docs"},
    "hermes-acp": {"program": "hermes-acp", "command": "[hermes-acp]",
                   "status": ["hermes-acp", "--check"], "login": ["hermes-acp", "--setup"],
                   "install": "https://hermes-agent.nousresearch.com/docs"},
}
BY_PROGRAM = {p["program"]: name for name, p in PROVIDERS.items()}


# ---------------------------------------------------------------- the file

def read():
    """{provider: {variable: key}} for every configured one."""
    try:
        saved = json.loads(FILE.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        raise ValueError(f"{FILE} is broken: delete it and run `neural-swarm providers` again") from None
    return saved


def write(saved):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = FILE.with_name(f".{FILE.name}.{os.getpid()}.tmp")
    temp.unlink(missing_ok=True)
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:  # never readable by others
        json.dump(saved, out, indent=2)
    temp.replace(FILE)


def configured(name, saved):
    return name in saved and all(saved[name].get(k) for k in PROVIDERS[name].get("keys", {}))


def keys(program):
    """The saved variables for the agent this program is ({} if none). Read at every agent's
    start, so a new key needs no supervisor restart."""
    return read().get(BY_PROGRAM.get(program), {})


def problems(config):
    """One line per provider the swarm uses that isn't configured. Programs you allowed
    yourself (NEURAL_SWARMS_COMMANDS) have no provider: nothing to check."""
    saved, users = read(), {}
    for agent in [*config.agents, *config.templates]:
        name = BY_PROGRAM.get(adapter(agent.command))
        if name and not configured(name, saved):
            users.setdefault(name, []).append(agent.id)
    return [f"{', '.join(ids)}: provider '{name}' isn't configured - run `neural-swarm providers add {name}` in a terminal"
            for name, ids in users.items()]


# ---------------------------------------------------------------- setting one up

def unavailable(name):
    """Why this provider can't run on this machine, or None."""
    provider = PROVIDERS[name]
    if provider["program"] in SANDBOXED and check_platform():
        return check_platform()
    if not shutil.which(provider["program"]):
        return f"{provider['program']} isn't installed: {provider['install']}"
    return None


def logged_in(name):
    """Does the CLI have a login of its own? Asked without any API keys, as its agents run."""
    if name in HERMES:
        # `--check` only verifies ACP imports; also require an existing Hermes config/auth file so
        # a fresh unconfigured install isn't marked ready before `hermes setup` / `hermes-acp --setup`.
        hhome = hermes_user_home()
        if not any((hhome / f).exists() for f in (".env", "auth.json", "config.yaml", "credentials")):
            return False
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDECODE", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME")
           and (not k.startswith("CLAUDE_CODE_") or k == "CLAUDE_CODE_OAUTH_TOKEN")}  # the token is a login
    try:
        return subprocess.run(PROVIDERS[name]["status"], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def add(name, found, from_env=False):
    """Set one up. found: variables already on this machine, to offer. Returns what went wrong, or None."""
    provider, interactive = PROVIDERS[name], sys.stdin.isatty()
    why = unavailable(name)
    if why:
        return why
    values = {}
    if "login" in provider:
        if not logged_in(name):
            if not interactive:
                return f"not logged in: run `{' '.join(provider['login'])}` in a terminal"
            print(f"{name}: not logged in yet, starting `{' '.join(provider['login'])}`")
            subprocess.run(provider["login"])
            if not logged_in(name):
                return "still not logged in"
    else:
        have = {k: found[k] for k in provider["keys"] if found.get(k)}
        complete = len(have) == len(provider["keys"])
        if from_env:
            if not complete:
                return f"not set: {', '.join(k for k in provider['keys'] if k not in have)}"
            values = have
        elif not interactive:
            return "needs a key: run this in a terminal, or pass --from-env to use the one in your environment"
        elif complete and input(f"{name}: found {' and '.join(have)} on this machine. Use it? [Y/n] ").strip().lower() in ("", "y", "yes"):
            values = have
        else:
            for variable, default in provider["keys"].items():
                if default:
                    values[variable] = input(f"{name}: {variable} [{default}]: ").strip() or default
                else:
                    values[variable] = getpass.getpass(f"{name}: {variable} (hidden): ").strip()
                if not values[variable]:
                    return f"no {variable} given"
    write({**read(), name: values})
    return None


def auto_configure():
    """Configure any login-based CLI provider (claude, codex, agy) that is already installed and
    logged in on this machine. Never prompts and never touches API keys. Returns names added."""
    saved, added = read(), []
    for name, provider in PROVIDERS.items():
        if "login" not in provider or configured(name, saved):
            continue
        if not unavailable(name) and logged_in(name):
            saved[name] = {}
            added.append(name)
    if added:
        write(saved)
    return added


def show():
    saved = read()
    for number, (name, provider) in enumerate(PROVIDERS.items(), 1):
        why = unavailable(name)
        if not configured(name, saved):
            mark, state = "·", "not configured" + (f" ({why})" if why else "")
        elif why:
            mark, state = "✗", why
        elif "login" in provider and not logged_in(name):
            mark, state = "✗", f"logged out: run `{' '.join(provider['login'])}`"
        else:
            mark, state = "✓", "your login" if "login" in provider else "API key saved"
        print(f"{mark} {number}  {name:<12} {provider['command']:<20} {state}")


def main(args=None, found=None):
    """found: a function giving the variables already on this machine (swarm.agent_env)."""
    parser = argparse.ArgumentParser(prog="neural-swarm providers", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action")
    p = actions.add_parser("add")
    p.add_argument("names", nargs="+", choices=PROVIDERS, metavar="provider", help=", ".join(PROVIDERS))
    p.add_argument("--from-env", action="store_true", help="take the keys from your environment, without asking")
    p = actions.add_parser("remove")
    p.add_argument("names", nargs="+", choices=PROVIDERS, metavar="provider", help=", ".join(PROVIDERS))
    args = parser.parse_args(args)

    if args.action == "remove":
        saved = read()
        for name in args.names:
            print(f"✓ {name}: removed" if saved.pop(name, None) is not None else f"· {name}: wasn't configured")
        write(saved)
        return
    names, from_env = getattr(args, "names", None), getattr(args, "from_env", False)
    if not names:
        show()
        if not sys.stdin.isatty():
            return
        picked = input("\nSet up which? (numbers or names, e.g. 2 3; enter for none) ").replace(",", " ").split()
        menu = dict(zip(map(str, range(1, len(PROVIDERS) + 1)), PROVIDERS))
        names = [menu.get(p, p) for p in picked]
        unknown = [n for n in names if n not in PROVIDERS]
        if unknown:
            sys.exit(f"no provider called {', '.join(unknown)}")
    failed = False
    for name in dict.fromkeys(names):
        why = add(name, found() if found else os.environ, from_env)
        failed = failed or bool(why)
        print(f"✗ {name}: {why}" if why else f"✓ {name}: configured")
    if failed:
        sys.exit(1)
