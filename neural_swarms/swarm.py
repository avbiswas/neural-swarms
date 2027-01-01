"""The swarm harness: launch a swarm, get an ID, follow it.

  neural-swarm init                       install the neural-swarm-god skill for Claude Code and neural-code
  neural-swarm providers                  set up the agents you have: logins and API keys (see providers.py)
  neural-swarm validate swarm.yaml        check a swarm file (or - for stdin)
  neural-swarm launch swarm.yaml          validate, start it, print its ID (- reads the file from stdin)
      --project .                         agents with `write: [project]` edit this folder directly
  neural-swarm wait <id> [--timeout 240]  wait for it to finish, then print what happened (--json for agents)
  neural-swarm watch <id>                 stream what every agent is doing
  neural-swarm send <id> <agent> <text>   send a steering message to a running agent (--interrupt, --wait)
  neural-swarm resume <id> <agent> <text> resume a finished swarm by messaging one or more agents (--wait)
  neural-swarm ls                         every run and how it's doing
  neural-swarm stop <id>                  stop a run
  neural-swarm up | down                 the supervisor + web view at http://localhost:8642 (launch starts it for you)

Everything lives in ~/.neural-swarms (see home.py), never in your project.

Why a supervisor? Whoever launches a swarm - you, or an agent like the neural-swarm-god -
may be sandboxed, and child processes inherit a sandbox. So `launch` only drops a request
in ~/.neural-swarms/requests/, and the supervisor - a background process outside any
sandbox - starts the harness for it. If none is running, `launch` starts one.

Agents talk with one tool, send_message (mailbox.py). To wait, an agent ends
its turn; the PostOffice below wakes it with a new prompt when mail arrives.
The run ends when nobody is working and no mail is left.

Everything a run does lands in runs/<id>/events.db. The harness is the only
writer; every view (watch, wait, the web page) just reads it.

Also usable from Python:  from neural_swarms.swarm import launch;  run_id = launch("swarm.yaml")
"""

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

from pydantic import ValidationError

from . import providers
from .config import PROJECT, Caps, grants, load, rights, starters, total_budget
from .home import HEARTBEAT, HOME, LOCK, LOG, REQUESTS, RUNS
from .permissions import respond
from .sandbox import ACP, SANDBOXED, adapter_env, auth_method, home as adapter_home, prepare_hermes_home, session_settings, stop_hermes_gateway, write_roots
from .sandbox import backend as sandbox_backend
from .sandbox import codex_sandbox_args
from .sandbox import usage as adapter_usage
from .sandbox import adapter as adapter_of
from .sandbox import wrap as sandbox_wrap
from .validate import validate
from .worktrees import apply_worktree, check_git_repo, create_worktree, remove_worktree, worktree_changes, worktree_diff

HERE = Path(__file__).resolve().parent  # where this package is installed
WINDOWS = sys.platform == "win32"
# A process that outlives whoever started it, and that a ctrl-c there doesn't reach: its own
# session on Unix; on Windows its own process group, with no console.
DETACHED = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
             | subprocess.CREATE_NO_WINDOW} if WINDOWS else {"start_new_session": True})


def lock_or_leave(file):
    """Take an exclusive lock on an open file without waiting. False if someone else holds it."""
    try:
        if WINDOWS:
            import msvcrt

            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # BlockingIOError on Unix, PermissionError on Windows
        return False
    return True


# ---------------------------------------------------------------- the log

def open_db(run_id):
    db = sqlite3.connect(RUNS / run_id / "events.db", isolation_level=None)  # autocommit
    db.execute("pragma journal_mode=wal")  # readers never block the writer
    db.execute("""create table if not exists events (
        id integer primary key, ts real, agent text, type text, data text)""")
    # Every message, once: (sender, client_id) is unique, so a file read twice isn't sent twice.
    db.execute("""create table if not exists messages (
        id integer primary key, ts real, sender text, recipient text, client_id text,
        text text, expect_reply integer, in_reply_to integer, unique (sender, client_id))""")
    db.execute("""create table if not exists board_posts (
        id integer primary key, ts real, channel text, author text, thread_id integer,
        text text, mentions text, client_id text, unique (author, client_id))""")
    return db


def log(db, agent, type_, **data):
    db.execute("insert into events (ts, agent, type, data) values (?, ?, ?, ?)",
               (time.time(), agent, type_, json.dumps(data)))


def run_finished(db):
    """True when the most recent run lifecycle event in events.db is run_done."""
    row = db.execute(
        "select type from events where type in ('run_start', 'run_resumed', 'run_done') order by id desc limit 1"
    ).fetchone()
    return bool(row and row[0] == "run_done")


# ---------------------------------------------------------------- launch

def launch(path, caps=None, text=None, project=None):
    """Validate a swarm file, ask the supervisor to start it, return its ID.

    text: the file's contents (e.g. from stdin); then path is only a label, and
    prompts must be inline. project: the user's folder that agents with
    `write: [project]` edit directly (their working directory). Starts a
    supervisor if none is running."""
    path = Path(path)
    caps = caps or Caps()
    text = path.read_text() if text is None else text
    config = load(path, text)
    problems = validate(config, caps, base=path.parent if path.is_file() else None) + providers.problems(config)
    project = Path(project).resolve() if project else None
    writers = [i for i, g in grants(config).items() if PROJECT in g["write"]]
    writers += [t.id for t in config.templates if PROJECT in rights(config, t.policies)["write"]]
    need_wt = (any(g.get("worktree") for g in grants(config).values()) or config.swarm.worktrees
               or any(rights(config, t.policies)["worktree"] for t in config.templates))
    if project and not project.is_dir():
        problems.append(f"--project {project}: no such folder")
    elif project and project.is_relative_to(HOME):
        problems.append(f"--project {project}: that's inside {HOME}")
    if writers and not project:
        problems.append(f"{', '.join(writers)} may write the project, but no --project was given")
    if need_wt and project and project.is_dir():
        wt_err = check_git_repo(project)
        if wt_err:
            problems.append(wt_err)
    if problems:
        raise ValueError("\n".join(problems))

    run_id = f"{config.name}-{secrets.token_hex(2)}"
    run = RUNS / run_id
    run.mkdir(parents=True)

    shared = [run / "shared" / name for name in config.swarm.shared]
    for folder in shared:
        folder.mkdir(parents=True)
    for ch in config.swarm.channels:
        ch_dir = run / "board" / ch
        ch_dir.mkdir(parents=True, exist_ok=True)
        (ch_dir / "posts.json").write_text("[]")

    # Freeze what was launched: prompt files are read now, so later edits to
    # control/ can't change a run that already started. Every prompt also gets
    # told where things are - paths only exist once the run does.
    frozen = config.model_dump()
    can = frozen["grants"] = grants(config)  # what each agent may actually do, expanded once
    frozen["start"] = starters(config)
    frozen["budget_tokens"] = total_budget(config)  # the whole swarm's
    frozen["max_agents"] = caps.max_agents  # spawned agents count too
    frozen["project"] = str(project) if project else None
    if project:  # what it looked like before, to tell what the swarm changed
        (run / "project.json").write_text(json.dumps({"path": str(project), "before": manifest(project)}))
    for template, spec in zip(config.templates, frozen["templates"]):
        if template.prompt_file:  # created later, from what the file said now
            spec["prompt"], spec["prompt_file"] = (path.parent / template.prompt_file).read_text(), None
    if config.environment:  # a file named relative to the swarm file runs from where it is now
        frozen["environment"]["command"] = [
            str((path.parent / part).resolve()) if i and (path.parent / part).is_file() else part
            for i, part in enumerate(config.environment.command)]
        (run / "environment").mkdir()
    page = frozen.pop("renderer")  # its own file, so the dashboard can serve it (and you can touch it up)
    if frozen.pop("renderer_file"):
        page = (path.parent / config.renderer_file).read_text()
    frozen["renderer"] = bool(page)
    if page:
        (run / "renderer.html").write_text(page)
    menu = {t["id"]: t for t in frozen["templates"]}
    ids = [a.id for a in config.agents]
    wt_map = {}
    if need_wt:
        (run / "worktrees").mkdir(exist_ok=True)
    for agent in config.agents:
        if can[agent.id].get("worktree") and project:
            wt_map[agent.id] = create_worktree(project, run / "worktrees" / agent.id)
    if wt_map:
        (run / "worktrees.json").write_text(json.dumps({"project": str(project), "worktrees": wt_map}, indent=2))
    for agent, spec in zip(config.agents, frozen["agents"]):
        if agent.prompt_file:
            spec["prompt"] = (path.parent / agent.prompt_file).read_text()
            spec["prompt_file"] = None
        wt_path = wt_map[agent.id]["path"] if agent.id in wt_map else None
        spec["worktree"] = wt_path
        spec["prompt"] = spec["prompt"].rstrip() + "\n\n" + where_things_are(
            run, agent.id, ids, config.swarm.shared, can[agent.id], frozen["start"], menu, project=project,
            private=config.swarm.private, worktree=wt_path, worktrees=wt_map) + in_the_world(config.environment and config.environment.name)
        spec["cwd"] = wt_path or (str(project) if PROJECT in can[agent.id]["write"] else None)
        (run / "agents" / agent.id).mkdir(parents=True)
        spec["adapter"] = adapter_of(agent.command)  # what it is, before setup wraps the command
        spec["sandbox"] = sandbox_backend() if spec["adapter"] in SANDBOXED else None  # what fences it, if anything
        spec["command"] = setup(run, agent.id, agent.command, can[agent.id], config.swarm.private,
                                project=spec["cwd"])
    (run / "swarm.json").write_text(json.dumps(frozen, indent=2))
    (run / "swarm.yaml").write_text(text)  # exactly what was launched

    REQUESTS.mkdir(parents=True, exist_ok=True)
    request = REQUESTS / f".{run_id}.tmp"
    request.write_text(json.dumps({"id": run_id}))
    request.rename(REQUESTS / f"{run_id}.json")  # the supervisor never sees half a request
    ensure_supervisor()
    return run_id


def hiding(run, me, can, private):
    """What an agent may not read, and what it may read in there anyway. All of ~/.neural-swarms
    is hidden - other runs, launch requests, and in its own run the event log, the other agents'
    homes (their transcripts) and settings, the launched file with everyone's prompts - except
    the agents' folders (only its own when the swarm is private), the shared folders its grant
    reads, and the message-board channels its grant may read. Hiding whole folders, not a list of
    files, also covers agents spawned later."""
    run = Path(run).resolve()
    readable = [] if private else [run / "agents"] + ([run / "worktrees"] if (run / "worktrees").is_dir() else [])
    readable += [run / "shared" / name for name in can.get("read", [])]
    readable += [run / "board" / ch for ch in can.get("channels", [])]
    # Its own error log: the harness hands it over as stderr, and Node won't even start if it
    # can't look at the file its stderr goes to.
    readable.append(run / "logs" / f"{me}.stderr")
    return [HOME.resolve() if HOME.resolve() in run.parents else run], readable


def setup(run, me, command, can, private=False, project=None):
    """The command that starts an agent, after giving neural-code its settings and home.

    neural-code may write only inside its own folder; the settings let it write the
    shared folders its policies allow (its permission check and its OS sandbox both
    read them). They live outside the agent's folder, so it can't edit them. Its home
    is inside the run too: no skills, settings or sessions of yours leak in. (Keys come
    in through the environment - see agent_env - and are never written here.)

    Claude Code and Codex have no sandbox of their own: they run under the OS sandbox there is
    (sandbox-exec on macOS, bubblewrap on Linux; none on Windows, see sandbox.py), with a home
    inside the run (see sandbox.py). Their `network` grant is a tool policy, not a kernel one."""
    command = [shutil.which(command[0]) or command[0], *command[1:]]  # the installed program, found now
    write, network = can["write"], can.get("network", True)
    hide, readable = hiding(run, me, can, private)
    if adapter_of(command) in SANDBOXED:
        return sandbox_wrap(command, adapter_of(command), run, me, write, project, hide=hide, readable=readable)
    if Path(command[0]).name != "neuralcode":
        return command
    # Its own folder in the run (its outbox is there, even when it works in the project), and the
    # shared folders it may write. The project needs no entry: it is the working directory then.
    folders = [str(run / "agents" / me)] + [str(run / "shared" / name) for name in write if name != PROJECT]
    settings = run / "settings" / f"{me}.json"
    settings.parent.mkdir(exist_ok=True)
    # Nobody is there to answer neural-code's "may I run this?" (the harness says no to every
    # question), so it may run any command: its OS sandbox decides what a command can touch, and
    # its own never-list (rm, git push/reset/clean, curl, ...) still holds.
    settings.write_text(json.dumps(
        {"permissions": {"write_paths": folders, "bash": {"*": "allow"}},
         "sandbox": {"write_paths": folders, "network": bool(network),
                     "deny_read": [str(p) for p in hide], "allow_read": [str(p) for p in readable]}},
        indent=2))
    home = run / "homes" / me
    home.mkdir(parents=True, exist_ok=True)
    return [*command, "--settings", str(settings), "--home", str(home)]


def in_the_world(name):
    """The prompt's note on the environment, if the swarm has one."""
    if not name:
        return ""
    return "\n".join(["", "", f"## The `{name}` environment", "",
                      f"You act in a shared world through the tools of the `{name}` MCP server, next to send_message.",
                      f"Messages from `{name}` come from that world, not from a teammate: don't reply to them with",
                      "send_message, use its tools. Everything you need to know about it, its tools tell you."])


def where_things_are(run, me, team, shared, can, start, templates, parent=None, project=None, private=False,
                     worktree=None, worktrees=None):
    """The part of every prompt the harness writes: where things are, and who you may talk to.

    team: every agent that exists now. can: this agent's grants. templates: what may be
    spawned, by id. parent: who created this agent, if it was spawned. project: the user's folder."""
    others = [a for a in team if a != me]
    worktrees = worktrees or {}
    lines = ["## Where things are (added by the harness)", ""]
    if worktree:
        lines += [f"You are `{me}`. Your working directory is your own isolated git worktree of {project}/ at {worktree}/.",
                  "Edit files and run tests freely here: your changes won't collide with teammates, and the user's",
                  "working tree stays untouched until your diff is applied. Don't commit, push, or touch .git.",
                  f"Your scratch folder (notes, drafts) is {run / 'agents' / me}/."]
    elif project and PROJECT in can["write"]:
        lines += [f"You are `{me}`. Your working directory is the user's project, {project}/ - you edit it",
                  "directly: these are the user's real files, and your changes are the result. Work like a careful",
                  "engineer in someone's repo: change what the task needs, keep the style, run the tests. Don't",
                  "commit, push or create branches; the user reviews and commits.",
                  f"Your scratch folder (notes, drafts, nothing the user needs) is {run / 'agents' / me}/."]
    else:
        lines += [f"You are `{me}`. Your folder is {run / 'agents' / me}/ - your working directory. Keep your own work there."]
        if project:
            lines += ["", f"The user's project is {project}/. You can read it, not change it."]
    if can.get("network", True):
        lines += ["", "You have internet access (to download packages, read docs, call services)."]
    else:
        lines += ["", "You have no internet access."]
    readable = can.get("read", shared)
    if private:
        lines += ["", "Your teammates. Their folders are private: you can't read them, and they can't read yours:"]
        lines += [f"- `{o}`" for o in others]
    else:
        lines += ["", "Your teammates. You can read their folders, not write in them:"]
        for o in others:
            wt_note = f" · worktree: {worktrees[o]['path']}/" if o in worktrees else ""
            lines.append(f"- `{o}`: {run / 'agents' / o}/{wt_note}")
    if [s for s in shared if s in readable]:
        lines += ["", "Shared folders you can read:" if private else "Shared folders - everyone can read them:"]
        lines += [f"- {run / 'shared' / name}/" + (" (you can write here)" if name in can["write"] else " (read only for you)")
                  for name in shared if name in readable]
    if parent:
        lines += ["", f"`{parent}` created you for a task: it's the message below. Reply to `{parent}` when you're done."]
    elif len(start) == len(team):
        lines += ["", "Everyone started when you did, so a teammate's file may not exist yet."]
    else:
        asleep = [o for o in others if o not in start]
        lines += ["", f"At the start only {', '.join(f'`{s}`' for s in start)} began working. The others "
                  f"({', '.join(f'`{o}`' for o in asleep)}) start the first time someone messages them."]
    may = can["send"]
    lines += ["", "## Talking to teammates", "",
              "Use the `swarm` MCP server's `send_message` tool (with `to` and `text`). To wait for a teammate, END YOUR TURN: you'll be woken when a",
              "message arrives, in this same conversation. Don't poll, sleep or keep checking folders.",
              "When you need an answer, send with expect_reply=true. When you answer a message, set",
              "in_reply_to to its number. Say what you decided, why, and which file to read."]
    if len(may) < len(others) or templates:
        lines += ["", ("You may start a conversation with: " + ", ".join(f"`{m}`" for m in may) + ".") if may
                  else "You don't start conversations.",
                  "You can always reply to a teammate who messages you (once per message: in the turn you read it, or later for a request you haven't answered yet)."]
    channels = can.get("channels") or []
    if channels:
        subs = can.get("subscribe") or []
        lines += ["", "## Shared message board", "",
                  "Channels you can read and post to: " + ", ".join(f"`#{c}`" for c in channels) + ".",
                  "Use `board_post(channel, text, thread_id?, mention?)` to share findings, failed attempts, or bugs,",
                  "and `board_read(channel?, unread_only?, thread_id?)` to catch up without re-reading old posts.",
                  "Regular posts are passive (they don't wake sleeping teammates). Mention `@name` (or pass `mention`)",
                  "to wake specific teammates, or reply with `thread_id` to continue a thread."]
        if subs:
            lines.append("You are subscribed to " + ", ".join(f"`#{c}`" for c in subs) + " (new posts there wake you).")
    spawn = can.get("spawn")
    if spawn:
        lines += ["", "## Creating teammates", "",
                  f"You can create new agents with the spawn_agent tool, at most {spawn['max']} in this run. Templates:"]
        for t in spawn["templates"]:
            role = next((line.strip() for line in templates[t]["prompt"].splitlines() if line.strip()), "")
            lines.append(f"- `{t}` ({templates[t]['budget_tokens']:,} tokens, taken from your budget): {role[:160]}")
        lines += ["Give each a short name and a task. It starts right away, with its template's role and your",
                  "task as a request from you; its reply wakes you. You and the agents you create can always",
                  "message each other. Create one only when the work really splits: each costs budget."]
    return "\n".join(lines)


def manifest(folder, limit=20_000):
    """{relative path: content hash} of the files in a folder: git's view (tracked + untracked, not
    ignored) if it is a git repo, else every file outside hidden and cache folders."""
    import hashlib

    try:
        listed = subprocess.run(["git", "-C", str(folder), "ls-files", "-co", "--exclude-standard", "-z"],
                                capture_output=True, check=True, timeout=30).stdout.decode().split("\0")
    except (subprocess.SubprocessError, OSError):
        skip = {"node_modules", "__pycache__", ".venv", "venv"}
        listed = [str(p.relative_to(folder)) for p in folder.rglob("*")
                  if p.is_file() and not any(part.startswith(".") or part in skip for part in p.relative_to(folder).parts)]
    out = {}
    for rel in [r for r in listed if r][:limit]:
        path = folder / rel
        if path.is_file() and not path.is_symlink():
            out[rel] = hashlib.sha1(path.read_bytes()).hexdigest() if path.stat().st_size < 5_000_000 \
                else f"{path.stat().st_size}:{path.stat().st_mtime}"
    return out


def supervisor():
    """The running supervisor's heartbeat ({"pid", "url"}), or None if there isn't one."""
    try:
        if time.time() - HEARTBEAT.stat().st_mtime < 5:
            return json.loads(HEARTBEAT.read_text())
    except (OSError, ValueError):
        pass
    return None


def supervisor_url():
    """The web view's address if a supervisor is up, else None."""
    return (supervisor() or {}).get("url")


def ensure_supervisor(wait=10):
    """Start a supervisor in the background unless one is running. True if one is up.

    If we are inside a sandbox the supervisor would be too (and so would every agent),
    so it is better started by a launch from your own terminal or an unsandboxed agent."""
    if supervisor():
        return True
    try:  # no network means a sandbox, and the supervisor and every agent would inherit it
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
    except OSError:
        return False
    HOME.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a") as out:
        subprocess.Popen([sys.executable, "-m", "neural_swarms.swarm", "up"], stdout=out, stderr=out,
                         stdin=subprocess.DEVNULL, **DETACHED)  # outlives us; ctrl-c here won't stop it
    deadline = time.time() + wait
    while time.time() < deadline:
        if supervisor():
            return True
        time.sleep(0.2)
    return False


# ---------------------------------------------------------------- the supervisor

def up(port=8642):
    """Start the web view, then a harness for every launch request. Ctrl-C to quit (runs keep going).

    One per user: a second one sees the lock and leaves."""
    from . import web

    REQUESTS.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")  # noqa: SIM115 - held for as long as we run
    if not lock_or_leave(lock):
        print("a supervisor is already running", flush=True)
        return
    try:
        url = web.serve(port)
    except OSError as busy:  # the port is taken: runs still work, just no web view
        url = None
        print(f"no web view ({busy}); runs still start", flush=True)
    print(f"supervisor up · {url or 'no web view'} · watching {REQUESTS}/ · ctrl-c to quit", flush=True)
    if not sandbox_backend():
        from .sandbox import warning

        if warning():
            print(f"note: {warning()}", flush=True)
    for request in REQUESTS.glob("*.claimed"):  # claimed by a supervisor that died before starting it
        if not (RUNS / request.stem / "harness.pid").exists():
            request.rename(request.with_suffix(".json"))
    running = {}
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # `neural-swarm down`
    try:
        supervise(url, running)
    finally:
        HEARTBEAT.unlink(missing_ok=True)


def supervise(url, running):
    while True:
        HEARTBEAT.write_text(json.dumps({"pid": os.getpid(), "url": url}))  # "I'm alive", and where to look
        for request in sorted(REQUESTS.glob("*.json")):
            claimed = request.with_suffix(".claimed")
            try:
                request.rename(claimed)  # atomic: one supervisor, one start
                run_id = json.loads(claimed.read_text())["id"]
            except (FileNotFoundError, ValueError, KeyError):
                continue
            out = open(RUNS / run_id / "harness.log", "a")  # noqa: SIM115 - the harness keeps it
            running[run_id] = subprocess.Popen(
                [sys.executable, "-m", "neural_swarms.swarm", "run", run_id],
                stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                **DETACHED,  # its own process group: ctrl-c here doesn't kill it
            )
            claimed.unlink()
            print(f"▶ started {run_id}" + (f"    {url}/#/run/{run_id}" if url else ""), flush=True)
        for run_id, process in list(running.items()):
            if process.poll() is not None:
                print(f"■ finished {run_id}", flush=True)
                del running[run_id]
        time.sleep(0.5)


# ---------------------------------------------------------------- the harness

MAX_TURNS = 20  # turns per agent: the first one, then every wake-up
TURN_TIMEOUT = 15 * 60  # seconds
MAX_SENDS = 10  # messages per turn
STARTUP_TIMEOUT = 120  # seconds to start a process and open its session
GRACE = 10  # seconds an agent over budget gets to stop before it is killed


def prices(models):
    """$ per token for each model, from OpenRouter's public list. {} if it can't be had.

    Asked by the harness when a run starts (launch may run in a sandbox with no network).
    Only an estimate: real bills can differ (caching, provider routing)."""
    import urllib.request

    if not models:
        return {}
    try:
        with urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=5) as answer:
            listing = json.load(answer)["data"]
    except Exception:  # noqa: BLE001 - no prices is fine, we just show tokens
        return {}
    found = {}
    for model in listing:
        if model["id"] in models:
            p = model.get("pricing", {})
            found[model["id"]] = {"prompt": float(p.get("prompt") or 0), "completion": float(p.get("completion") or 0),
                                  "cached": float(p.get("input_cache_read") or p.get("prompt") or 0)}
    return found


def cost(usage, price):
    """Dollars for neural-code's cumulative session usage, at one model's prices."""
    if not usage or not price:
        return 0.0
    cached = usage.get("cached_tokens") or 0
    return ((usage.get("prompt_tokens", 0) - cached) * price["prompt"] + cached * price["cached"]
            + usage.get("completion_tokens", 0) * price["completion"])


def agent_env(keys=False):
    """Our environment minus our own virtualenv (an agent's `python` is the user's, not the
    harness's). For neural-code, also its keys from your own home, since each agent gets an empty one."""
    env_file = Path(os.environ.get("NEURALCODE_HOME", Path.home() / ".agents")).expanduser() / "env"
    from_file = {}
    if keys and env_file.is_file():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                from_file[key.strip()] = value.strip()
    env = {**from_file, **{k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")}}
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # no __pycache__ litter in the user's project
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if not ours(p))
    return env


def ours(folder):
    """Is this PATH entry the harness's own virtualenv's scripts? Only a virtualenv's: a system
    Python's prefix is /usr or /usr/local (Docker images), and their bin is everyone's."""
    if sys.prefix == sys.base_prefix or not folder:
        return False
    scripts = Path(sys.prefix) / ("Scripts" if WINDOWS else "bin")
    try:
        return Path(folder).resolve() == scripts.resolve()
    except OSError:
        return False


class Agent:
    """One ACP agent over stdio: JSON-RPC, one message per line, both directions.

    A session stays open for the whole run. Each prompt is one turn; between
    turns the agent is idle, and a message wakes it with a new prompt in the
    same session, so it remembers everything.
    """

    def __init__(self, spec, run, db, team):
        self.spec, self.id, self.db, self.team = spec, spec["id"], db, team
        self.status = run / "status.json"  # who is busy: the PostOffice writes it, mailbox.py reads it
        self.run = run
        self.grants = {}  # what it may do, expanded: the post office sets it (enrol); permissions are answered from it
        self.folder = run / "agents" / self.id  # its own, in the run
        self.folder.mkdir(parents=True, exist_ok=True)
        self.cwd = Path(spec["cwd"]) if spec.get("cwd") else self.folder  # the user's project, if it edits it
        self.outbox = self.folder / ".outbox"  # send_message writes here; only the harness reads it
        self.world = None  # the environment's name, if the swarm has one (set by the PostOffice)
        self.relay = self.folder / ".environment"  # its relay (envlink.py) passes requests through here
        (run / "logs").mkdir(exist_ok=True)
        self.stderr = open(run / "logs" / f"{self.id}.stderr", "a")  # noqa: SIM115 - the agent's own complaints
        self.pending = {}  # request id -> future
        self.next_id = 0
        self.line = ""  # text that hasn't reached a newline yet
        self.tokens = 0
        self._replaying = False  # True while ACP session/load replays prior history
        # the post office's view of it
        self.state = "starting"  # or dormant (not started yet) -> idle <-> busy, and finally done or failed
        self.inbox = []  # delivered, not yet shown to the agent
        self.turns = 0
        self.run_turns = 0  # turns in this activation (checked against max_turns on resume)
        self.saved_session = None  # session id from an earlier activation, for resume
        self.handling = []  # requests (expect_reply) shown to it and not yet settled: it owes replies
        self.may_reply = {}  # message id -> sender: what it may answer this turn, each once
        self.sends = 0  # messages sent in this turn
        self.interrupted = False  # cancelled by an operator steer (--interrupt), not a failure
        # budget: tokens are neural-code's session totals (prompt + completion), across every turn
        self.budget = spec.get("budget_tokens") or 0
        self.price = None  # $ per token, if known
        self.usage = {}
        self._prior_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
        self._turn_usage = None
        self.cost = 0.0
        self.warned = self.exhausted = False
        self.cut = ""  # why it was stopped for budget: its own, or the swarm's
        # spawning
        self.parent = spec.get("parent")  # who created it, if it was spawned
        self.children = []  # whom it created
        self.spawned = 0
        self.depth = 0  # how many more generations below it may exist
        self.templates = []  # what it may create agents from (spawn_agent is offered only if any)
        self.on_tokens = lambda: None  # the post office checks the budget on every update

    async def open(self, resume_session=None):
        command = [arg.replace("{model}", self.spec["model"]) for arg in self.spec["command"]]
        kind = self.spec.get("adapter") or adapter_of(self.spec["command"])  # recorded at setup (command[0] may be
        # the sandbox by now); a run frozen before that was recorded has only neural-code's plain command
        self.kind, self.counted = kind, 0.0
        if kind == "hermes-acp":
            prepare_hermes_home(adapter_home(self.run, self.id))
        if kind in (*ACP, "agy", "hermes-acp"):  # its own home (or TMPDIR) in the run; the model is chosen after session/new
            env = adapter_env(agent_env(), adapter_home(self.run, self.id), kind)
        else:
            env = {**agent_env(keys=kind == "neuralcode"), "MODEL": self.spec["model"]}
            if self.spec.get("temperature") is not None:
                env["TEMPERATURE"] = str(self.spec["temperature"])
            if self.spec.get("effort"):
                env["REASONING_EFFORT"] = self.spec["effort"]
        saved = providers.keys(kind)  # what you saved for it wins over what's in the environment...
        if saved:  # ...including the variables its program would prefer to the saved one
            env = {k: v for k, v in env.items() if k not in ("CODEX_API_KEY", "ANTHROPIC_AUTH_TOKEN")} | saved
        self.proc = await asyncio.create_subprocess_exec(
            *command, cwd=self.cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
            limit=16 * 1024 * 1024,  # one JSON message per line, and tool output can be big
        )
        self.reader = asyncio.create_task(self.read())
        started = await self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        if kind == "codex-acp":  # it must be told which login to use; ours is the key in the environment
            login = auth_method(started.get("authMethods"), env)
            if not login:
                raise RuntimeError("codex-acp needs OPENAI_API_KEY: run `neural-swarm providers add codex-acp`")
            await self.request("authenticate", {"methodId": login})
        channels = self.grants.get("channels") or []
        mailbox = {"name": "swarm", "command": sys.executable, "env": [], "args": [
            str(HERE / "mailbox.py"), "--me", self.id, "--outbox", str(self.outbox), "--team", ",".join(self.team),
            "--status", str(self.status)]
            + (["--board", str(self.run / "board"), "--channels", ",".join(channels)] if channels else [])
            + (["--templates", ",".join(self.templates)] if self.templates else [])}
        servers = [mailbox] + ([{"name": self.world, "command": sys.executable, "env": [], "args": self.world_args()}]
                               if self.world else [])
        resumed = False
        caps = (started or {}).get("agentCapabilities") or {}
        if resume_session and (caps.get("loadSession") or caps.get("load_session")):
            self._replaying = True
            try:
                loaded = await self.request("session/load", {
                    "sessionId": resume_session, "cwd": str(self.cwd), "mcpServers": servers})
                self.session = (loaded or {}).get("sessionId") or resume_session
                resumed = True
                if kind in (*ACP, "agy", "hermes-acp") and isinstance(loaded, dict) and loaded.get("configOptions"):
                    for method, params in session_settings(
                            kind, {"sessionId": self.session, **loaded},
                            self.spec["model"], self.spec.get("effort"), fenced=self.fenced()):
                        await self.request(method, params)
            except Exception:  # noqa: BLE001 - session gone or load unsupported: fall back to a new session
                resumed = False
            finally:
                self._replaying = False
                self.line = ""  # discard any partial chunk from history replay
        if not resumed:
            session = await self.request("session/new", {"cwd": str(self.cwd), "mcpServers": servers})
            self.session = session["sessionId"]
            if kind in (*ACP, "agy", "hermes-acp"):  # never run some other model than the one asked for
                for method, params in session_settings(kind, session, self.spec["model"], self.spec.get("effort"),
                                                       fenced=self.fenced()):
                    await self.request(method, params)
        if kind == "hermes-acp" and resumed:
            # Hermes reports session-cumulative counters on PromptResponse.usage; a resumed session
            # already includes its prior turns, so don't add self._prior_usage on top.
            self._prior_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
        return resumed

    def fenced(self):
        """Is an OS sandbox of ours around it? A run frozen before this was recorded was sandboxed."""
        return "sandbox" not in self.spec or bool(self.spec["sandbox"])

    async def prompt(self, text):
        self._turn_usage = None
        result = await self.request("session/prompt", {
            "sessionId": self.session, "prompt": [{"type": "text", "text": text}]})
        self.flush()
        if isinstance(result, dict) and result.get("usage") and self._turn_usage is None:
            if self.kind == "hermes-acp":
                self._record_hermes_usage(result["usage"])
            else:
                self._record_turn_usage(result["usage"], used=None)
        if self._turn_usage:
            for key in self._prior_usage:
                self._prior_usage[key] += self._turn_usage[key]
            self._turn_usage = None
        self.count_tokens(every=0)  # the turn's last call is in the logs now
        return result

    def _record_hermes_usage(self, usage):
        """Record Hermes ACP's session-cumulative PromptResponse.usage without double-counting."""
        inp = usage.get("inputTokens") or 0
        cached = usage.get("cachedReadTokens") or 0
        write_c = usage.get("cachedWriteTokens") or 0
        out = usage.get("outputTokens") or 0
        total = usage.get("totalTokens") or 0
        # Hermes v1.1+ sends inputTokens excluding cachedReadTokens (totalTokens == inp + cached + out);
        # if a provider sends inputTokens already including cached (totalTokens == inp + out), don't double-count.
        prompt = inp if (total and cached and total == inp + out) else inp + cached + write_c
        session = {
            "prompt_tokens": self._prior_usage["prompt_tokens"] + prompt,
            "completion_tokens": self._prior_usage["completion_tokens"] + out,
            "cached_tokens": self._prior_usage["cached_tokens"] + cached,
        }
        self.tokens = session["prompt_tokens"] + session["completion_tokens"]
        self.usage = session
        self.cost = cost(session, self.price) if self.price else self.cost
        log(self.db, self.id, "usage", used=None, session=session, cost=round(self.cost, 6))
        self.on_tokens()

    def _record_turn_usage(self, turn_usage, used):
        """Record per-turn usage (such as agy's turnUsage), summing over completed turns."""
        cached = turn_usage.get("cachedReadTokens") or 0
        turn = {
            "prompt_tokens": (turn_usage.get("inputTokens") or 0) + cached + (turn_usage.get("cachedWriteTokens") or 0),
            "completion_tokens": turn_usage.get("outputTokens") or 0,
            "cached_tokens": cached,
        }
        self._turn_usage = turn
        session = {key: self._prior_usage[key] + turn[key] for key in self._prior_usage}
        self.tokens = session["prompt_tokens"] + session["completion_tokens"]
        self.usage = session
        self.cost = cost(session, self.price) if self.price else self.cost
        log(self.db, self.id, "usage", used=used, session=session, cost=round(self.cost, 6))
        self.on_tokens()

    def count_tokens(self, every=2.0):
        """Claude Code and Codex don't report usage over ACP: read it from the logs in their home,
        at most every few seconds while they work, so the budget still holds mid-turn."""
        if getattr(self, "kind", None) not in ACP or time.monotonic() - self.counted < every:
            return
        self.counted = time.monotonic()
        session = adapter_usage(self.kind, adapter_home(self.run, self.id))
        tokens = session["prompt_tokens"] + session["completion_tokens"]
        if tokens == self.tokens:
            return
        self.tokens, self.usage = tokens, session
        self.cost = cost(session, self.price) if self.price else self.cost
        log(self.db, self.id, "usage", used=None, session=session, cost=round(self.cost, 6))
        self.on_tokens()

    async def close(self):
        if getattr(self, "proc", None) and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.proc.kill()
        if getattr(self, "stderr", None):
            self.stderr.close()
        if getattr(self, "kind", None) == "hermes-acp":
            stop_hermes_gateway(adapter_home(self.run, self.id))

    def send(self, message):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())

    async def request(self, method, params):
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        self.send({"id": self.next_id, "method": method, "params": params})
        return await future

    async def read(self):
        try:
            await self.read_lines()
        finally:  # however reading ends, nobody waits forever for an answer
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("agent exited"))
            self.pending.clear()

    async def read_lines(self):
        async for raw in self.proc.stdout:
            message = json.loads(raw)
            if "method" not in message:  # an answer to one of our requests
                future = self.pending.pop(message["id"], None)
                if future is None or future.done():
                    continue  # nobody is waiting any more (the turn was cancelled)
                if "error" in message:
                    future.set_exception(RuntimeError(message["error"].get("message")))
                else:
                    future.set_result(message["result"])
            elif message["method"] == "session/update":
                self.on_update(message["params"]["update"])
            elif message["method"] == "session/request_permission":
                # Answered from its grants: see permissions.py. Anything unclear is a no.
                self.flush()
                # roots: the same folders its OS sandbox lets it write
                roots = write_roots(self.run, self.id, self.grants.get("write", []), self.spec.get("cwd"))
                result, what = respond(message["params"], self.cwd, roots, self.grants.get("network", False), self.world)
                log(self.db, self.id, "permission", **what)
                self.send({"id": message["id"], "result": result})

    def on_update(self, update):
        if getattr(self, "_replaying", False):
            return
        kind = update["sessionUpdate"]
        if kind == "agent_message_chunk":
            # Agents may send a word at a time. Log whole lines, so agents
            # writing at the same time don't get mixed up mid-line.
            self.line += update["content"].get("text", "")
            *done, self.line = self.line.split("\n")
            for text in done:
                log(self.db, self.id, "text", text=text)
            return
        self.flush()
        if kind == "tool_call":
            log(self.db, self.id, "tool_call", call=update.get("toolCallId"), title=update.get("title"),
                kind=update.get("kind"), input=update.get("rawInput"))
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            log(self.db, self.id, "tool_result", call=update.get("toolCallId"), status=update["status"],
                output=str(update.get("rawOutput") or "")[:2000])
        if kind in ("tool_call", "tool_call_update"):
            self.count_tokens()
        if kind == "usage_update":
            meta = update.get("_meta") or {}
            agy_turn = (meta.get("antigravity") or {}).get("turnUsage")
            if agy_turn:
                self._record_turn_usage(agy_turn, used=update.get("used"))
                return
            session = (meta.get("neuralcode") or {}).get("session_usage") or {}
            self.tokens = (session.get("prompt_tokens") or 0) + (session.get("completion_tokens") or 0) or self.tokens
            self.usage, self.cost = session or self.usage, cost(session, self.price) if session else self.cost
            log(self.db, self.id, "usage", used=update.get("used"), session=session or None,
                cost=round(self.cost, 6))
            self.on_tokens()

    def world_args(self):
        return [str(HERE / "envlink.py"), "--name", self.world, "--dir", str(self.relay)]

    def flush(self):
        if self.line.strip():
            log(self.db, self.id, "text", text=self.line)
        self.line = ""

    def cancel(self):
        """Stop the turn it is in (the post office kills it after a grace period if it doesn't)."""
        self.send({"method": "session/cancel", "params": {"sessionId": self.session}})

    def steer(self, text):
        """Inject a message mid-turn while busy, if the adapter supports it. False: queue in inbox."""
        return False


# The `claude` CLI's built-in tools a swarm agent needs. Its scheduling and notification tools
# (CronCreate, ScheduleWakeup, ...) would live only inside one turn and silently never fire.
CLAUDE_TOOLS = "Bash,Read,Edit,Write,Grep,Glob,WebFetch,WebSearch,TodoWrite,Task"


class ClaudeAgent(Agent):
    """The `claude` CLI itself, on your own login: one `claude -p` per turn, stream-json in and out.

    The first turn starts the session with --session-id, later ones --resume it, so it remembers
    everything. Each turn is one user message on stdin; it ends at the `result` event, and closing
    stdin lets claude exit. Its permission questions go to the mailbox's `approve` tool
    (--permission-prompt-tool), which answers from the agent's grants. Usage comes with every
    model call, so the budget holds mid-turn, and the result says what the turn cost."""

    async def open(self, resume_session=None):
        self.kind = "claude"
        self.session = resume_session or str(uuid.uuid4())
        self.started = bool(resume_session)
        self.seen = set()
        if not self.usage:
            self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
        self.decisions = self.folder / ".permissions.jsonl"  # the mailbox's approve answers, to log
        self.decided = len(self.decisions.read_text().splitlines()) if self.decisions.exists() else 0
        roots = write_roots(self.run, self.id, self.grants.get("write", []), self.spec.get("cwd"))
        channels = self.grants.get("channels") or []
        mailbox = {"command": sys.executable, "args": [
            str(HERE / "mailbox.py"), "--me", self.id, "--outbox", str(self.outbox), "--team", ",".join(self.team),
            "--status", str(self.status), "--roots", os.pathsep.join(map(str, roots)), "--cwd", str(self.cwd)]
            + (["--network"] if self.grants.get("network") else [])
            + (["--board", str(self.run / "board"), "--channels", ",".join(channels)] if channels else [])
            + (["--templates", ",".join(self.templates)] if self.templates else [])}
        servers = {"swarm": mailbox}
        if self.world:
            servers[self.world] = {"command": sys.executable, "args": self.world_args()}
        self.mcp = json.dumps({"mcpServers": servers})
        return bool(resume_session)

    async def prompt(self, text):
        args = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--model", self.spec["model"], "--tools", CLAUDE_TOOLS,
                "--setting-sources", "project,local",  # the project's settings, not your own
                "--mcp-config", self.mcp, "--strict-mcp-config",
                "--allowedTools", "mcp__swarm__send_message,mcp__swarm__spawn_agent"
                + (",mcp__swarm__board_post,mcp__swarm__board_read" if self.grants.get("channels") else "")
                + (f",mcp__{self.world}" if self.world else ""),  # every tool of the environment
                "--permission-mode", "default", "--permission-prompt-tool", "mcp__swarm__approve",
                "--resume" if self.started else "--session-id", self.session]
        if self.spec.get("effort"):
            args += ["--effort", self.spec["effort"]]
        # Your subscription, not an API key: claude -p would always prefer a key it finds. And
        # nothing of a Claude Code session the supervisor was started from, except a subscription
        # token from `claude setup-token`: that is how a headless machine (a container) logs in.
        env = {k: v for k, v in agent_env().items()
               if k not in ("CLAUDECODE", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
               and (not k.startswith("CLAUDE_CODE_") or k == "CLAUDE_CODE_OAUTH_TOKEN")}
        env |= adapter_env({}, adapter_home(self.run, self.id), "claude")
        self.proc = await asyncio.create_subprocess_exec(
            *self.spec["command"], *args, cwd=self.cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr, limit=16 * 1024 * 1024)
        self.started = True
        self.proc.stdin.write((json.dumps({"type": "user", "message": {"role": "user", "content": text},
                                           "parent_tool_use_id": None}) + "\n").encode())
        await self.proc.stdin.drain()
        self._accepting_steer = True
        result = None
        try:
            async for raw in self.proc.stdout:
                event = json.loads(raw)
                self.on_event(event)
                if event.get("type") == "result":
                    result = event
                    self._accepting_steer = False
                    if not self.proc.stdin.is_closing():
                        self.proc.stdin.close()  # the turn is over: claude exits
        finally:
            self._accepting_steer = False
        await self.proc.wait()
        self.flush()
        self.log_decisions()
        if result is None:
            raise RuntimeError(f"claude exited ({self.proc.returncode}) without finishing the turn")
        if result.get("is_error"):
            raise RuntimeError(result.get("result") or "; ".join(result.get("errors") or []) or result.get("subtype"))
        return {"stopReason": result.get("stop_reason") or "end_turn"}

    def on_event(self, event):
        self.log_decisions()
        kind = event.get("type")
        if kind == "assistant":
            message = event.get("message") or {}
            for block in message.get("content") or []:
                if block.get("type") == "text":
                    for line in block.get("text", "").splitlines():
                        log(self.db, self.id, "text", text=line)
                elif block.get("type") == "tool_use":
                    log(self.db, self.id, "tool_call", call=block.get("id"), title=block.get("name"), kind=None,
                        input=block.get("input"))
            self.count(message)
        elif kind == "user":
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result":
                    output = block.get("content")
                    if isinstance(output, list):
                        output = "\n".join(part.get("text", "") for part in output if isinstance(part, dict))
                    log(self.db, self.id, "tool_result", call=block.get("tool_use_id"),
                        status="failed" if block.get("is_error") else "completed", output=str(output or "")[:2000])
        elif kind == "result":
            self.cost += event.get("total_cost_usd") or 0
            log(self.db, self.id, "usage", used=None, session=self.usage, cost=round(self.cost, 6))

    def count(self, message):
        """One model call's usage. A call's content blocks come as separate events that repeat its
        usage, so each message id counts once."""
        use = message.get("usage")
        if not use or message.get("id") in self.seen:
            return
        self.seen.add(message.get("id"))
        cached = use.get("cache_read_input_tokens") or 0
        self.usage["prompt_tokens"] += (use.get("input_tokens") or 0) + (use.get("cache_creation_input_tokens") or 0) + cached
        self.usage["cached_tokens"] += cached
        self.usage["completion_tokens"] += use.get("output_tokens") or 0
        self.tokens = self.usage["prompt_tokens"] + self.usage["completion_tokens"]
        log(self.db, self.id, "usage", used=None, session=dict(self.usage), cost=round(self.cost, 6))
        self.on_tokens()

    def log_decisions(self):
        """The mailbox's answers to its permission questions, as permission events."""
        try:
            lines = self.decisions.read_text().splitlines()
        except OSError:
            return
        for line in lines[self.decided:]:
            try:
                what = json.loads(line)
            except ValueError:
                break  # still being written
            self.decided += 1
            what.pop("input", None)
            log(self.db, self.id, "permission", **what)

    def cancel(self):
        if getattr(self, "proc", None) and self.proc.returncode is None:
            self.proc.terminate()

    def steer(self, text):
        """Inject a user message into the running stream-json turn (picked up after the next tool call)."""
        proc = getattr(self, "proc", None)
        if not getattr(self, "_accepting_steer", False) or not proc or proc.returncode is not None:
            return False
        if not proc.stdin or proc.stdin.is_closing():
            return False
        try:
            proc.stdin.write((json.dumps({"type": "user", "message": {"role": "user", "content": text},
                                          "parent_tool_use_id": None}) + "\n").encode())
        except OSError:
            return False
        return True

    async def close(self):
        if getattr(self, "proc", None) and self.proc.returncode is None:
            self.proc.kill()
        if getattr(self, "stderr", None):
            self.stderr.close()
        if getattr(self, "kind", None) == "hermes-acp":
            stop_hermes_gateway(adapter_home(self.run, self.id))


class CodexAgent(ClaudeAgent):
    """The `codex` CLI itself, on your own ChatGPT login: one `codex exec --json` per turn.

    The first turn starts a thread, later ones `exec resume` it. Codex's own sandbox can't nest
    inside ours, so it runs with none and never asks (our OS sandbox is the fence: it writes
    only its grants and ~/.codex). Your Codex config is ignored, so none of your MCP servers or
    hooks come along: only the swarm's mailbox. Usage arrives at the end of each turn; on a
    subscription it costs no money."""

    async def open(self, resume_session=None):
        await super().open(resume_session=resume_session)
        self.kind, self.session = "codex", resume_session
        self.mailbox = []  # the mailbox, and the environment's relay if there is one
        for name, server in json.loads(self.mcp)["mcpServers"].items():
            self.mailbox += ["-c", f"mcp_servers.{name}.command={json.dumps(server['command'])}",
                             "-c", f"mcp_servers.{name}.args={json.dumps(server['args'])}",
                             "-c", f"mcp_servers.{name}.default_tools_approval_mode=\"approve\""]
        return bool(resume_session)

    async def prompt(self, text):
        # Inside our sandbox Codex runs with none of its own (they can't nest); with no sandbox of
        # ours, its own is the fence, widened to the folders the agent may write.
        fence = (["-s", "danger-full-access"] if self.fenced() else
                 codex_sandbox_args(write_roots(self.run, self.id, self.grants.get("write", []), self.spec.get("cwd"))))
        args = ["exec", "--json", "--skip-git-repo-check", "--ignore-user-config", "-m", self.spec["model"],
                *fence, "-c", "approval_policy=\"never\"", *self.mailbox]
        if self.spec.get("effort"):
            args += ["-c", f"model_reasoning_effort=\"{self.spec['effort']}\""]
        args += ["resume", self.session, text] if self.session else [text]
        env = {k: v for k, v in agent_env().items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME")}
        env |= adapter_env({}, adapter_home(self.run, self.id), "codex")
        self.proc = await asyncio.create_subprocess_exec(
            *self.spec["command"], *args, cwd=self.cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self.stderr, limit=16 * 1024 * 1024)
        done, failed = False, None
        async for raw in self.proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "thread.started":
                self.session = event.get("thread_id")
            elif kind == "item.started" or kind == "item.completed":
                self.on_item(kind, event.get("item") or {})
            elif kind == "turn.completed":
                done = True
                self.count_turn(event.get("usage") or {})
            elif kind in ("turn.failed", "error"):
                failed = (event.get("error") or {}).get("message") or event.get("message") or kind
        await self.proc.wait()
        self.flush()
        if failed and not done:
            raise RuntimeError(failed)
        if not done:
            raise RuntimeError(f"codex exited ({self.proc.returncode}) without finishing the turn")
        return {"stopReason": "end_turn"}

    def steer(self, text):
        return False  # codex exec runs one turn per subprocess with stdin=DEVNULL

    def on_item(self, kind, item):
        what = item.get("type")
        if what == "agent_message" and kind == "item.completed":
            for line in (item.get("text") or "").splitlines():
                log(self.db, self.id, "text", text=line)
        elif what in ("reasoning", "error") or what == "agent_message":
            return
        elif kind == "item.started" or item.get("id") not in self.seen:
            self.seen.add(item.get("id"))
            title = item.get("command") or (f"{item.get('server')}.{item.get('tool')}" if item.get("tool") else what)
            log(self.db, self.id, "tool_call", call=item.get("id"), title=title, kind=what,
                input=item.get("arguments") or item.get("changes") or item.get("query"))
        if kind == "item.completed" and what not in ("agent_message", "reasoning", "error"):
            output = item.get("aggregated_output") or item.get("result") or item.get("error") or ""
            log(self.db, self.id, "tool_result", call=item.get("id"),
                status="failed" if item.get("status") == "failed" or (item.get("exit_code") or 0) != 0 else "completed",
                output=str(output)[:2000])

    def count_turn(self, use):
        cached = use.get("cached_input_tokens") or 0
        self.usage["prompt_tokens"] += use.get("input_tokens") or 0
        self.usage["cached_tokens"] += cached
        self.usage["completion_tokens"] += (use.get("output_tokens") or 0) + (use.get("reasoning_output_tokens") or 0)
        self.tokens = self.usage["prompt_tokens"] + self.usage["completion_tokens"]
        log(self.db, self.id, "usage", used=None, session=dict(self.usage), cost=0.0)
        self.on_tokens()


class HermesAgent(ClaudeAgent):
    """The `hermes` CLI itself, on your own Hermes config and logins: one `hermes chat --format stream-json`
    per turn.

    Each agent gets its own isolated HERMES_HOME inside the run (reusing the user's installed
    runtime, plugins and credentials) with only the swarm's MCP servers written to its config.yaml,
    and runs inside our OS sandbox (fenced to its write grants). The first turn starts a session;
    later turns `--resume` it. Stream-json `result.tokens` is session-cumulative."""

    async def open(self, resume_session=None):
        await super().open(resume_session=resume_session)
        self.kind, self.session = "hermes", resume_session
        if resume_session:
            self._prior_usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
        prepare_hermes_home(adapter_home(self.run, self.id), mcp_servers=json.loads(self.mcp)["mcpServers"])
        return bool(resume_session)

    async def prompt(self, text):
        model = self.spec["model"]
        model_args = (["--provider", *model.split(":", 1)[:1], "-m", model.split(":", 1)[1]]
                      if ":" in model else ["-m", model])
        args = ["chat", "--query-file", "-", "--format", "stream-json", "--yolo", "--source", "tool", *model_args]
        if self.spec.get("effort"):
            args += ["--reasoning", self.spec["effort"]]
        if self.session:
            args += ["--resume", self.session]
        env = adapter_env(agent_env(), adapter_home(self.run, self.id), "hermes")
        self.proc = await asyncio.create_subprocess_exec(
            *self.spec["command"], *args, cwd=self.cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr, limit=16 * 1024 * 1024)
        self.proc.stdin.write(text.encode())
        await self.proc.stdin.drain()
        self.proc.stdin.close()
        result, saw_text = None, False
        async for raw in self.proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "text":
                saw_text = True
                self.line += event.get("text") or ""
                *done, self.line = self.line.split("\n")
                for line in done:
                    log(self.db, self.id, "text", text=line)
            elif kind == "tool_use":
                self.flush()
                log(self.db, self.id, "tool_call", call=event.get("tool_call_id"), title=event.get("name"),
                    kind=None, input=event.get("input"))
            elif kind == "tool_result":
                self.flush()
                log(self.db, self.id, "tool_result", call=event.get("tool_call_id"),
                    status="failed" if event.get("is_error") else "completed",
                    output=str(event.get("output") or "")[:2000])
            elif kind == "result":
                result = event
                if not saw_text and event.get("text"):
                    for line in str(event["text"]).splitlines():
                        log(self.db, self.id, "text", text=line)
                if event.get("session_id"):
                    self.session = event["session_id"]
                self.count_turn(event.get("tokens") or {})
        await self.proc.wait()
        self.flush()
        if result is None:
            raise RuntimeError(f"hermes exited ({self.proc.returncode}) without finishing the turn")
        if result.get("exit_code") or result.get("error"):
            raise RuntimeError(result.get("error") or f"hermes failed (exit {result.get('exit_code')})")
        return {"stopReason": "end_turn"}

    def steer(self, text):
        return False  # one subprocess per turn with stdin closed after the query

    def count_turn(self, tokens):
        """Record stream-json's session-cumulative `tokens` ({input, output, total, cache_read})."""
        if not isinstance(tokens, dict) or not any(tokens.get(k) for k in ("input", "output", "total")):
            return
        inp = int(tokens.get("input") or 0)
        out = int(tokens.get("output") or 0)
        cached = int(tokens.get("cache_read") or 0)
        session = {
            "prompt_tokens": self._prior_usage["prompt_tokens"] + inp,
            "completion_tokens": self._prior_usage["completion_tokens"] + out,
            "cached_tokens": self._prior_usage["cached_tokens"] + cached,
        }
        self.usage = session
        self.tokens = session["prompt_tokens"] + session["completion_tokens"]
        log(self.db, self.id, "usage", used=None, session=dict(session), cost=0.0)
        self.on_tokens()

    async def close(self):
        await super().close()
        stop_hermes_gateway(adapter_home(self.run, self.id))


def agent_for(spec):
    """The class that drives an agent: the `claude`, `codex` or `hermes` CLI, or an ACP agent."""
    return {"claude": ClaudeAgent, "codex": CodexAgent, "hermes": HermesAgent}.get(spec.get("adapter"), Agent)


MAX_STATE = 256 * 1024  # characters of JSON an environment may show at a time


class World:
    """The swarm's environment: one MCP server over stdio for the whole run, started by the
    harness outside every sandbox, so its state is out of the agents' reach.

    Agents reach it through their relay (envlink.py): a request lands in the agent's folder, we
    pass it on with `_meta["swarm/caller"]` set to that agent - the folder it came from, never
    what it says - and write the answer back. Plain MCP, plus two extras:
      - it may send `swarm/send {to, text}`: a message to an agent, from the world (it wakes them)
      - it may send `swarm/state {state}`: what the world looks like now, for whoever is watching. It
        goes in the event log, never to an agent, and the dashboard's Feed draws it (and replays it)
      - we send it `swarm/stopped {agent}` when an agent stops for good, so it doesn't wait on it
    It is started with `--dir <run>/environment` (its own folder) and `--agents a,b,c`."""

    def __init__(self, spec, run, db, on_message):
        self.name, self.command, self.run, self.db = spec["name"], spec["command"], run, db
        self.folder, self.on_message = run / "environment", on_message
        self.pending, self.counter, self.proc, self.calls = {}, 0, None, set()
        self.last = time.time()  # when it last said or heard anything
        self.state = None  # the last state it showed, as text

    async def open(self, agents, everyone):
        """everyone: a function giving the agents now in the run (spawned ones too), for the relay loop."""
        self.folder.mkdir(exist_ok=True)
        with open(self.run / "logs" / f"{self.name}.stderr", "ab") as errors:
            self.proc = await asyncio.create_subprocess_exec(
                *self.command, "--dir", str(self.folder), "--agents", ",".join(agents), cwd=self.folder,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, limit=16 * 1024 * 1024)
        self.reader = asyncio.create_task(self.read())
        result, error = await self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "neural-swarms", "version": "0.1"}})
        if error:
            raise RuntimeError(f"the environment didn't start: {error}")
        self.notify("notifications/initialized", {})
        log(self.db, self.name, "environment_start", command=self.command, server=result.get("serverInfo"))
        self.pump = asyncio.create_task(self.relay_all(everyone))

    async def relay_all(self, everyone):
        """Its own loop, not the PostOffice's: agents list its tools while they are still starting."""
        while self.proc.returncode is None:
            for agent in everyone():
                self.relay(agent)
            await asyncio.sleep(0.05)

    def notify(self, method, params):
        if self.proc and self.proc.returncode is None:
            self.last = time.time()
            self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n").encode())

    async def request(self, method, params):
        self.counter += 1
        answer = asyncio.get_running_loop().create_future()
        self.pending[self.counter] = answer
        self.last = time.time()
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.counter, "method": method,
                                           "params": params}) + "\n").encode())
        await self.proc.stdin.drain()
        return await answer

    async def read(self):
        try:
            async for raw in self.proc.stdout:
                self.last = time.time()
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if message.get("id") in self.pending:
                    self.pending.pop(message["id"]).set_result((message.get("result"), message.get("error")))
                elif message.get("method") == "swarm/send":
                    params = message.get("params") or {}
                    self.on_message(params.get("to"), str(params.get("text") or ""))
                elif message.get("method") == "swarm/state":
                    self.show((message.get("params") or {}).get("state"))
        finally:  # it stopped: nobody waits forever
            for answer in self.pending.values():
                if not answer.done():
                    answer.set_result((None, {"code": -32000, "message": "the environment stopped"}))
            self.pending.clear()
            log(self.db, self.name, "environment_stopped", code=self.proc.returncode)

    def show(self, state):
        """Log what the world looks like now, if it changed."""
        text = json.dumps(state)
        if text == self.state:
            return
        self.state = text
        if len(text) > MAX_STATE:  # every one is kept, so a huge one would swamp the log
            log(self.db, self.name, "environment_state_refused", size=len(text), limit=MAX_STATE)
        else:
            log(self.db, self.name, "environment_state", state=state)

    def relay(self, agent):
        """Pass on what the agent's relay left in its folder."""
        for path in sorted((agent.relay / "out").glob("*.json")):
            taken = path.with_suffix(".taken")
            try:
                path.rename(taken)  # once only
            except OSError:
                continue
            task = asyncio.create_task(self.call(agent, taken))
            self.calls.add(task)
            task.add_done_callback(self.calls.discard)

    async def call(self, agent, path):
        try:
            asked = json.loads(path.read_text())
            params = dict(asked.get("params") or {})
            params["_meta"] = {**(params.get("_meta") or {}), "swarm/caller": agent.id}
            result, error = await self.request(str(asked.get("method")), params)
        except (OSError, ValueError, TypeError) as failure:
            result, error = None, {"code": -32602, "message": f"unreadable request: {failure}"}
        path.unlink(missing_ok=True)
        answer = agent.relay / "in" / path.with_suffix(".json").name
        answer.parent.mkdir(parents=True, exist_ok=True)
        temp = answer.with_suffix(".tmp")
        temp.write_text(json.dumps({"error": error} if error else {"result": result}))
        temp.rename(answer)  # the relay sees all of it or nothing

    async def close(self):
        if getattr(self, "pump", None):
            self.pump.cancel()
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.proc.kill()


def steer_prompt(msg_id, sender, text):
    """How a mid-turn (inline) operator steering message is shown to an agent."""
    lines = [f"[{msg_id}] from {sender} (operator steering message):"]
    lines += [f"│ {line}" for line in text.splitlines()]
    lines += ["", "Address this message directly in your response and continue your work."]
    return "\n".join(lines)


class PostOffice:
    """Delivers messages and wakes agents. The only thing that decides who runs next.

    An agent sends by writing a file into its own outbox (mailbox.py). We pick
    it up, record it, and put it in the recipient's inbox. An idle agent with
    mail gets one prompt holding all of it. A busy one gets it when its turn
    ends. When nobody is busy and no mail is left, the swarm is done.

    A message sent with expect_reply is a request: the sender is owed exactly
    one answer - the reply, a receipt ("ended its turn without replying"),
    or a failure. Those answers never ask for anything back, so they can't loop.

    Who may message whom comes from the swarm's policies (expanded at launch
    into swarm.json "grants"). On top of that, every message shown to an agent
    may be answered once - like a stateful firewall letting the reply back in.
    A note, in the turn it's read; a request, until it's answered. An agent that
    ends its turn without answering is reported to the asker (a receipt) - unless
    it is waiting on someone itself, so A asks B, B asks C, C answers, B answers A. Agents not in swarm.start stay dormant: no process, no
    session, until their first message.
    """

    def __init__(self, run, swarm, db, price_list=None, resuming=False, add_budget=0):
        self.db, self.folder, self.price_list = db, run, price_list or {}
        self.resuming = resuming
        self.policies = swarm.get("policies") or {}
        self.templates = {t["id"]: t for t in swarm.get("templates") or []}
        self.shared = (swarm.get("swarm") or {}).get("shared") or []
        self.channels = (swarm.get("swarm") or {}).get("channels") or []
        self.worktrees_enabled = bool((swarm.get("swarm") or {}).get("worktrees"))
        self.private = bool((swarm.get("swarm") or {}).get("private"))
        self.project = swarm.get("project")
        wt_file = run / "worktrees.json"
        self.worktrees = (json.loads(wt_file.read_text()).get("worktrees") or {}) if wt_file.exists() else {}
        self.max_agents = swarm.get("max_agents") or 8
        world = swarm.get("environment")
        self.env_name = world["name"] if world else None
        self.world = World(world, run, db, self.from_world) if world else None
        team = [spec["id"] for spec in swarm["agents"]]
        self._base_agents = list(team)
        self.agents = {spec["id"]: agent_for(spec)(spec, run, db, team) for spec in swarm["agents"]}
        everyone = {i: {"send": [t for t in team if t != i], "write": [],
                        "channels": list(self.channels), "subscribe": []} for i in team}
        self.grants = swarm["grants"] if "grants" in swarm else everyone  # runs from before policies: everyone
        self.start = swarm.get("start") or team
        for agent in list(self.agents.values()):
            self.enrol(agent)
            if agent.id not in self.start:
                agent.state = "dormant"
        self.requests = {}  # message id -> (from, to): answers still owed
        self.budget = swarm.get("budget_tokens") or sum(a.budget for a in self.agents.values())
        self.operator = run / ".operator"  # steering messages dropped by the user or god agent
        self.board_dir = run / "board"
        self.warned = self.halted = False  # the whole swarm: 80% used / out of budget
        self.changed = asyncio.Event()
        self.turns = set()  # running turn tasks
        if resuming:
            self.restore_state(add_budget=add_budget)
        if self.channels:
            for ch in self.channels:
                self.publish_board(ch)

    def restore_state(self, add_budget=0):
        """Restore saved sessions, usage, budgets, and spawned agents from state.json for a resumed run."""
        path = self.folder / "state.json"
        saved = json.loads(path.read_text()) if path.exists() else {}
        if saved.get("grants"):
            self.grants = saved["grants"]
        saved_agents = saved.get("agents") or {}
        for aid, st in saved_agents.items():
            if aid not in self.agents and st.get("spec"):
                spec = st["spec"]
                child = agent_for(spec)(spec, self.folder, self.db, list(self.agents) + [aid])
                child.depth = st.get("depth", 0)
                self.agents[aid] = child
        team = list(self.agents)
        for aid, agent in self.agents.items():
            agent.team = list(team)
            self.enrol(agent)
            agent.state = "dormant"  # lazy wake: only agents that get a message start
            st = saved_agents.get(aid) or {}
            agent.saved_session = st.get("session")
            agent.turns = int(st.get("turns") or 0)
            agent.usage = dict(st.get("usage") or {})
            agent._prior_usage = {k: int(agent.usage.get(k) or 0) for k in agent._prior_usage}
            agent.tokens = (agent.usage.get("prompt_tokens", 0) + agent.usage.get("completion_tokens", 0)
                            if agent.usage else int(st.get("tokens") or 0))
            agent.cost = float(st.get("cost") or 0.0)
            if st.get("budget") is not None:
                agent.budget = int(st["budget"])
            agent.spawned = int(st.get("spawned") or 0)
            agent.children = list(st.get("children") or [])
            agent.warned = bool(st.get("warned"))
            agent.exhausted = bool(st.get("exhausted"))
        if saved.get("budget") is not None:
            self.budget = int(saved["budget"])
        self.warned = bool(saved.get("warned"))
        self.halted = bool(saved.get("halted"))
        if add_budget > 0:
            self.budget += add_budget
            self.halted = False
            self.warned = bool(self.budget and self.spent() >= 0.8 * self.budget)
            for agent in self.agents.values():
                if agent.exhausted or (agent.budget and agent.tokens >= agent.budget):
                    agent.budget += add_budget
                    agent.exhausted = False
                    agent.warned = bool(agent.budget and agent.tokens >= 0.8 * agent.budget)

    def save_state(self):
        """Persist session ids, usage, budgets, and spawned agents so the swarm can be resumed later."""
        base = set(self._base_agents)
        agents = {}
        for aid, a in self.agents.items():
            entry = {
                "session": getattr(a, "session", None) or a.saved_session,
                "turns": a.turns, "tokens": a.tokens, "usage": a.usage, "cost": round(a.cost, 6),
                "budget": a.budget, "spawned": a.spawned, "children": a.children,
                "warned": a.warned, "exhausted": a.exhausted, "state": a.state,
            }
            if aid not in base:
                entry["spec"] = a.spec
                entry["depth"] = a.depth
            agents[aid] = entry
        data = {"agents": agents, "grants": self.grants, "budget": self.budget,
                "warned": self.warned, "halted": self.halted}
        path = self.folder / "state.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2))
        temp.replace(path)

    def resume_recap(self, agent):
        """Compact recap of an agent's earlier run from events.db, if native session resume isn't available."""
        rows = self.db.execute(
            "select type, data from events where agent = ? and type in ('text', 'message', 'steer', 'board_post') order by id desc limit 40",
            (agent.id,)).fetchall()
        if not rows:
            return ""
        lines = ["## Prior run recap (session could not be loaded natively; recent context from earlier turns)", ""]
        for kind, raw in reversed(rows):
            d = json.loads(raw)
            if kind == "text" and d.get("text", "").strip():
                lines.append(d["text"])
            elif kind == "message":
                lines.append(f"[sent to {d.get('to')}]: {d.get('text', '')[:300]}")
            elif kind == "steer":
                lines.append(f"[from {d.get('sender', 'user')}]: {d.get('text', '')[:300]}")
            elif kind == "board_post":
                lines.append(f"[posted #{d.get('post')} in #{d.get('channel')}]: {d.get('text', '')[:300]}")
        text = "\n".join(lines)
        return text[-4000:] if len(text) > 4000 else text

    def enrol(self, agent):
        agent.price = self.price_list.get(agent.spec["model"])
        agent.world = self.env_name
        agent.grants = self.grants[agent.id]
        agent.on_tokens = lambda: self.check_budget(agent)
        spawn = self.grants[agent.id].get("spawn")
        agent.templates = spawn["templates"] if spawn else []
        agent.depth = spawn["depth"] if spawn and not agent.parent else agent.depth

    def raw(self, policy_names):
        """config.rights() on the frozen policies: send, write, spawn, network, read, channels, subscribe, worktree."""
        send, write, read, channels, subscribe, spawn, worktree, network = set(), set(), set(), set(), set(), None, False, True
        for name in policy_names or []:
            policy = self.policies.get(name) or {}
            send |= set(policy.get("send") or [])
            write |= set(policy.get("write") or [])
            if policy.get("worktree"):
                worktree = True
                write.add(PROJECT)
            read |= set(policy.get("read") or []) | set(policy.get("write") or [])
            subscribe |= set(policy.get("subscribe") or [])
            channels |= set(policy.get("channels") or []) | set(policy.get("subscribe") or [])
            network = network and policy.get("network") is not False
            if policy.get("spawn"):
                s = policy["spawn"]
                spawn = spawn or {"templates": set(), "max": 0, "depth": 0}
                spawn["templates"] |= set(s["templates"])
                spawn["max"], spawn["depth"] = max(spawn["max"], s["max"]), max(spawn["depth"], s["depth"])
        return send, write, spawn, network, read, channels, subscribe, worktree

    # ---- spawning

    def spawn(self, parent, envelope):
        """spawn_agent: create an agent from a template. It never gets more than its creator:
        rights, generations below it, and budget (taken out of the creator's)."""
        template = self.templates.get(envelope.get("spawn"))
        name, task = envelope.get("name") or "", str(envelope.get("task") or "").strip()
        grant = self.grants[parent.id].get("spawn")
        cost = template["budget_tokens"] if template else 0
        left = parent.budget - parent.tokens
        why = (
            "the swarm is out of budget" if self.halted else
            f"{parent.id} was stopped" if parent.exhausted or parent.state == "failed" else
            f"{parent.id} may not create agents" if not grant else
            f"{parent.id} may not use a template called {envelope.get('spawn')!r}"
            if not template or template["id"] not in grant["templates"] else
            f"{parent.id} has already created {grant['max']}, its limit" if parent.spawned >= grant["max"] else
            "agents it was created with can't create more (depth limit)" if parent.depth < 1 else
            "a name is lowercase letters, digits and dashes" if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) else
            f"there is already an agent called {name}" if name in self.agents else
            f"the run already has {self.max_agents} agents, its limit" if len(self.agents) >= self.max_agents else
            "no task given" if not task else
            f"its budget ({cost:,} tokens) is more than {parent.id} has left ({left:,})" if cost >= left else None)
        if why:
            log(self.db, parent.id, "spawn_refused", name=name, template=envelope.get("spawn"), reason=why)
            parent.inbox.append({"id": None, "from": name or "?", "to": parent.id, "kind": "refused", "request": None,
                                 "text": f"spawn_agent({envelope.get('spawn')}, {name}) was refused: {why}", "wake": True})
            return
        # Its rights: what its template's policies say, cut down to what its creator has.
        send, write, sub, network, read, channels, subscribe, wt = self.raw(template.get("policies"))
        mine = self.grants[parent.id]
        my_ch = mine.get("channels", [])
        my_sub = mine.get("subscribe", [])
        child_write = [f for f in [*self.shared, PROJECT] if f in write and f in mine["write"]]
        child_wt = bool((wt or self.worktrees_enabled) and PROJECT in child_write and self.project)
        can = {"send": [i for i in self.agents if ("*" in send or i in send) and (i in mine["send"] or i == parent.id)],
               "write": child_write, "spawn": None,
               "network": network and mine.get("network", True),
               "read": [f for f in self.shared if f in mine.get("read", self.shared) and (f in read or not self.private)],
               "channels": [c for c in self.channels if c in my_ch and ("*" in channels or c in channels)],
               "subscribe": [c for c in self.channels if c in my_sub and ("*" in subscribe or c in subscribe)],
               "worktree": child_wt}
        if parent.id not in can["send"]:
            can["send"].append(parent.id)  # it can always talk to whoever created it
        depth = min(sub["depth"], parent.depth - 1) if sub else 0
        if sub and depth >= 1:
            can["spawn"] = {"templates": sorted(sub["templates"] & set(grant["templates"])),
                            "max": min(sub["max"], grant["max"]), "depth": depth}
        wt_path = None
        if child_wt:
            self.worktrees[name] = create_worktree(self.project, self.folder / "worktrees" / name)
            wt_path = self.worktrees[name]["path"]
            (self.folder / "worktrees.json").write_text(
                json.dumps({"project": self.project, "worktrees": self.worktrees}, indent=2))
        cwd = wt_path or (self.project if PROJECT in can["write"] else None)
        team = [*self.agents, name]
        spec = {**template, "id": name, "parent": parent.id, "template": template["id"],
                "adapter": adapter_of(template["command"]),
                "sandbox": sandbox_backend() if adapter_of(template["command"]) in SANDBOXED else None,
                "worktree": wt_path,
                "command": setup(self.folder, name, template["command"], can, self.private, project=cwd),
                "prompt": template["prompt"].rstrip() + "\n\n" + where_things_are(
                    self.folder, name, team, self.shared, can, self.start, self.templates, parent=parent.id,
                    project=self.project, private=self.private, worktree=wt_path, worktrees=self.worktrees)
                + in_the_world(self.env_name),
                "cwd": cwd}
        parent.budget -= cost  # its budget comes out of its creator's
        parent.spawned += 1
        parent.children.append(name)
        self.grants[name] = can
        self.grants[parent.id]["send"].append(name)
        for other in list(self.agents.values()):  # "*" means everyone - including agents created later
            if other.id != parent.id and "*" in self.raw(other.spec.get("policies"))[0]:
                self.grants[other.id]["send"].append(name)
        child = agent_for(spec)(spec, self.folder, self.db, team)
        child.depth, child.state = depth, "dormant"
        self.agents[name] = child
        self.enrol(child)
        log(self.db, parent.id, "agent_spawned", child=name, template=template["id"], model=template["model"],
            budget=cost, parent_budget=parent.budget, task=task)
        self.save_state()
        self.publish()
        # The task is an ordinary request from the creator: it starts the child, and the
        # creator is guaranteed an answer (a reply, a receipt, or a failure).
        self.accept(parent, {"id": f"{envelope.get('id')}-task", "to": name, "text": task, "expect_reply": True})

    # ---- mail in

    def collect(self, agent):
        """Read everything in one agent's outbox, oldest first."""
        for path in sorted(agent.outbox.glob("*.json"), key=lambda p: p.stat().st_mtime):
            try:
                envelope = json.loads(path.read_text())
            except (OSError, ValueError):
                log(self.db, agent.id, "message_rejected", reason="unreadable", file=path.name)
            else:
                if "spawn" in envelope:
                    self.spawn(agent, envelope)
                elif envelope.get("board_post"):
                    self.accept_board_post(agent.id, envelope, sender_agent=agent)
                else:
                    self.accept(agent, envelope)
            path.unlink(missing_ok=True)  # recorded first, then removed

    def accept(self, sender, envelope):
        to = envelope.get("to")
        reason = (
            "sent after it was stopped" if sender.state == "failed" else
            "sent after the budget ran out" if sender.exhausted else
            "no such teammate" if to not in self.agents else
            "can't message yourself" if to == sender.id else
            "empty" if not str(envelope.get("text") or "").strip() else
            f"more than {MAX_SENDS} messages in one turn" if sender.sends >= MAX_SENDS else None)
        if not reason and self.db.execute("select 1 from messages where sender = ? and client_id = ?",
                                          (sender.id, envelope.get("id"))).fetchone():
            return  # seen it already
        may_start = not reason and to in self.grants[sender.id]["send"]
        answering = None
        if not reason:
            answering, reason = self.reply_to(sender, to, envelope.get("in_reply_to"), may_start)
        if not reason and answering is None and not may_start:
            reason = f"{sender.id}'s policies don't let it start a conversation with {to}"
        if reason:
            log(self.db, sender.id, "message_rejected", to=to, reason=reason)
            return
        if answering is not None:
            del sender.may_reply[answering]  # one reply per message
        # A reply-only agent can answer, but not ask back: that would be starting a conversation.
        ask = bool(envelope.get("expect_reply")) and (may_start or answering is None)
        cur = self.db.execute(
            "insert into messages (ts, sender, recipient, client_id, text, expect_reply, in_reply_to)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), sender.id, to, envelope.get("id"), envelope["text"], ask, answering))
        sender.sends += 1
        message = {"id": cur.lastrowid, "from": sender.id, "to": to, "text": envelope["text"],
                   "expect_reply": ask, "kind": "message", "in_reply_to": answering}
        # Don't wake them: only for a note nobody has to act on. A request, or a
        # reply, always wakes.
        message["wake"] = envelope.get("wake", True) is not False or ask or answering is not None
        log(self.db, sender.id, "message", msg=message["id"], to=to, text=message["text"],
            expect_reply=ask, in_reply_to=answering, wake=message["wake"])
        settles = [answering] if answering is not None else []
        if answering is not None and envelope.get("in_reply_to") is None:
            settles += [r for r in sender.handling if r != answering and self.requests.get(r) == (to, sender.id)]
        for request in settles:
            if self.requests.get(request) == (to, sender.id):
                self.requests.pop(request)
                sender.may_reply.pop(request, None)
                log(self.db, to, "completion", request=request, by=sender.id, how="reply", message=message["id"])
        if ask:
            self.requests[message["id"]] = (sender.id, to)
        self.deliver(message)
        if ask or settles:
            self.publish()  # who is waiting on whom changed

    def reply_to(self, sender, to, said, may_start):
        """Which message this one answers: one shown to `sender` this turn, or a request it still owes.

        Returns (message id or None, reason to refuse or None). The same answer
        decides both whether a reply-only agent may send it and which request it
        settles. Without in_reply_to, it is inferred only when there's no doubt."""
        rights = sender.may_reply  # message id -> who sent it
        if said is not None:
            if rights.get(said) == to:
                return said, None
            if may_start:
                return None, None  # an old or wrong number: still a message, just not a reply
            return None, f"[{said}] isn't a message from {to} that {sender.id} can still answer"
        mine = [m for m, frm in rights.items() if frm == to]
        asked = [m for m in mine if self.requests.get(m) == (to, sender.id)]
        if len(mine) == 1:
            return mine[0], None
        if asked:
            return min(asked), None  # several requests from them: a reply with no number answers them all
        if mine and not may_start:
            return None, f"several messages from {to} this turn: say which one with in_reply_to"
        return None, None

    def from_world(self, to, text):
        """A message from the environment: like a teammate's, but nobody can answer it with send_message."""
        if to not in self.agents or not text.strip():
            log(self.db, self.env_name, "message_rejected", to=to, reason="no such agent" if to not in self.agents else "empty")
            return
        cur = self.db.execute(
            "insert into messages (ts, sender, recipient, client_id, text, expect_reply, in_reply_to)"
            " values (?, ?, ?, ?, ?, ?, ?)", (time.time(), self.env_name, to, uuid.uuid4().hex, text, False, None))
        message = {"id": cur.lastrowid, "from": self.env_name, "to": to, "text": text, "expect_reply": False,
                   "kind": "message", "in_reply_to": None, "wake": True}
        log(self.db, self.env_name, "message", msg=message["id"], to=to, text=text, expect_reply=False,
            in_reply_to=None, wake=True)
        self.deliver(message)

    def collect_operator(self):
        """Read steering messages and operator board posts dropped in runs/<id>/.operator/."""
        if not self.operator.is_dir():
            return
        for path in sorted(self.operator.glob("*.json"), key=lambda p: p.stat().st_mtime):
            try:
                envelope = json.loads(path.read_text())
            except (OSError, ValueError):
                log(self.db, None, "steer_rejected", reason="unreadable", file=path.name)
            else:
                if envelope.get("board_post"):
                    author = str(envelope.get("from") or "user").strip() or "user"
                    self.accept_board_post(author, envelope, operator=True)
                else:
                    self.accept_steer(envelope)
            path.unlink(missing_ok=True)

    # ---- shared message board

    def publish_board(self, channel):
        """Write one channel's post log atomically so sandboxed mailbox.py processes can read it."""
        ch_dir = self.board_dir / channel
        ch_dir.mkdir(parents=True, exist_ok=True)
        rows = self.db.execute(
            "select id, ts, channel, author, thread_id, text, mentions, client_id"
            " from board_posts where channel = ? order by id",
            (channel,)).fetchall()
        posts = [{"id": r[0], "ts": r[1], "channel": r[2], "author": r[3], "thread_id": r[4],
                  "text": r[5], "mentions": json.loads(r[6]) if r[6] else [], "client_id": r[7]} for r in rows]
        path = ch_dir / "posts.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(posts))
        temp.replace(path)

    def accept_board_post(self, author, envelope, sender_agent=None, operator=False):
        channel = str(envelope.get("channel") or "").strip().lstrip("#")
        text = str(envelope.get("text") or "")
        thread_id = envelope.get("thread_id")
        client_id = str(envelope.get("id") or uuid.uuid4().hex)
        wake_thread = envelope.get("wake", True) is not False

        reason = (
            "the swarm is out of budget" if self.halted else
            "posted after it was stopped" if sender_agent and sender_agent.state == "failed" else
            "posted after the budget ran out" if sender_agent and sender_agent.exhausted else
            f"no channel called #{channel}" if channel not in self.channels else
            f"{author}'s policies don't grant access to #{channel}"
            if (not operator and channel not in self.grants.get(author, {}).get("channels", [])) else
            "empty post" if not text.strip() else
            f"more than {MAX_SENDS} posts/messages in one turn" if sender_agent and sender_agent.sends >= MAX_SENDS else None)

        if not reason and thread_id is not None:
            parent = self.db.execute(
                "select id, channel, thread_id from board_posts where id = ?", (thread_id,)).fetchone()
            if not parent or parent[1] != channel:
                reason = f"no post [#{thread_id}] in #{channel}"
            elif parent[2] is not None:
                thread_id = parent[2]  # flatten replies onto the root thread post

        if not reason and self.db.execute(
                "select 1 from board_posts where author = ? and client_id = ?", (author, client_id)).fetchone():
            return  # already recorded

        if reason:
            log(self.db, author if sender_agent else None, "board_rejected",
                channel=channel, author=author, client_id=client_id, reason=reason)
            return

        # Collect @mentions from both explicit list and text
        valid = set(self.agents) | {"all"}
        mentions = []
        for m in envelope.get("mentions") or []:
            m = str(m or "").strip().lstrip("@")
            if m in valid and m != author and m not in mentions:
                mentions.append(m)
        for m in re.findall(r"(?<![A-Za-z0-9_-])@([a-z0-9][a-z0-9-]*)", text):
            if m in valid and m != author and m not in mentions:
                mentions.append(m)

        ts = time.time()
        cur = self.db.execute(
            "insert into board_posts (ts, channel, author, thread_id, text, mentions, client_id)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (ts, channel, author, thread_id, text, json.dumps(mentions), client_id))
        post_id = cur.lastrowid
        if sender_agent:
            sender_agent.sends += 1
        self.publish_board(channel)

        # Decide who to wake: @mentions, thread participants (when wake_thread), and channel subscribers.
        targets = []
        def add_target(aid, why):
            if aid == author or aid not in self.agents:
                return
            if channel not in self.grants.get(aid, {}).get("channels", []):
                return
            if self.agents[aid].state in ("done", "failed") or self.agents[aid].exhausted:
                return
            if aid not in {t[0] for t in targets}:
                targets.append((aid, why))

        for m in mentions:
            if m == "all":
                for aid in self.agents:
                    add_target(aid, "@all")
            else:
                add_target(m, f"@{m}")
        if thread_id is not None and wake_thread:
            rows = self.db.execute(
                "select distinct author from board_posts where id = ? or thread_id = ?",
                (thread_id, thread_id)).fetchall()
            for (participant,) in rows:
                add_target(participant, f"thread [#{thread_id}]")
        for aid in self.agents:
            if channel in self.grants.get(aid, {}).get("subscribe", []):
                add_target(aid, f"subscribed to #{channel}")

        woke_ids = [aid for aid, _ in targets]
        log(self.db, author if sender_agent else None, "board_post",
            post=post_id, channel=channel, author=author, thread_id=thread_id,
            text=text, mentions=mentions, woke=woke_ids, client_id=client_id)

        for aid, why in targets:
            item = {"id": None, "post": post_id, "from": author, "to": aid, "channel": channel,
                    "thread_id": thread_id, "text": text, "kind": "board", "why": why,
                    "expect_reply": False, "in_reply_to": None, "wake": True}
            self.agents[aid].inbox.append(item)
            self.changed.set()

    def unread_board_summary(self, agent, shown_posts):
        """1-line passive digest of unread board posts for an agent waking up."""
        channels = self.grants.get(agent.id, {}).get("channels") or []
        if not channels:
            return None
        cursor_path = agent.folder / ".board_cursor.json"
        try:
            cursor = json.loads(cursor_path.read_text()) if cursor_path.exists() else {}
        except (OSError, ValueError):
            cursor = {}
        parts = []
        for ch in channels:
            seen = int(cursor.get(ch) or 0)
            rows = self.db.execute(
                "select id from board_posts where channel = ? and id > ? and author != ?",
                (ch, seen, agent.id)).fetchall()
            unread = [r[0] for r in rows if r[0] not in shown_posts]
            if unread:
                parts.append(f"#{ch} ({len(unread)})")
        if not parts:
            return None
        return "Unread on message board: " + ", ".join(parts) + " — call `board_read(unread_only=true)` to catch up."

    def accept_steer(self, envelope):
        to = envelope.get("to")
        sender = str(envelope.get("from") or "user").strip() or "user"
        text = str(envelope.get("text") or "")
        client_id = str(envelope.get("id") or uuid.uuid4().hex)
        interrupt = bool(envelope.get("interrupt"))
        recipient = self.agents.get(to)
        reason = (
            "the swarm is out of budget" if self.halted else
            f"no agent called {to!r}" if recipient is None else
            "empty message" if not text.strip() else
            f"{to} has already {recipient.state}" if recipient.state in ("done", "failed") else
            f"{to} is out of budget" if recipient.exhausted else None)
        if not reason and self.db.execute("select 1 from messages where sender = ? and client_id = ?",
                                          (sender, client_id)).fetchone():
            return  # already handled
        if reason:
            log(self.db, to if recipient else None, "steer_rejected", client_id=client_id, sender=sender, to=to,
                reason=reason)
            return
        cur = self.db.execute(
            "insert into messages (ts, sender, recipient, client_id, text, expect_reply, in_reply_to)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), sender, to, client_id, text, False, None))
        msg_id = cur.lastrowid
        message = {"id": msg_id, "from": sender, "to": to, "text": text, "expect_reply": False,
                   "kind": "steer", "in_reply_to": None, "wake": True}
        if recipient.state == "busy" and interrupt:
            log(self.db, to, "steer", msg=msg_id, client_id=client_id, sender=sender, text=text, mode="interrupt")
            recipient.inbox.append(message)
            recipient.interrupted = True
            recipient.cancel()
            self.changed.set()
        elif recipient.state == "busy" and recipient.steer(steer_prompt(msg_id, sender, text)):
            log(self.db, to, "steer", msg=msg_id, client_id=client_id, sender=sender, text=text, mode="inline")
        else:
            log(self.db, to, "steer", msg=msg_id, client_id=client_id, sender=sender, text=text, mode="inbox")
            self.deliver(message)

    def deliver(self, message):
        recipient = self.agents[message["to"]]
        if recipient.state in ("done", "failed"):
            log(self.db, message["from"], "undeliverable", message=message["id"], to=recipient.id,
                reason=recipient.state)
            if message["kind"] == "message" and message["expect_reply"]:
                self.complete(message["id"], "failure", f"{recipient.id} has {recipient.state}")
            return
        recipient.inbox.append(message)
        self.changed.set()

    def complete(self, request, how, why):
        """Settle a request that won't get a reply: tell whoever asked."""
        asker, asked = self.requests.pop(request)
        log(self.db, asker, "completion", request=request, by=asked, how=how, why=why)
        notice = {"id": None, "from": asked, "to": asker, "kind": how, "request": request, "text": why, "wake": True}
        self.publish()
        if self.agents[asker].state not in ("done", "failed"):
            self.agents[asker].inbox.append(notice)
            self.changed.set()

    def publish(self):
        """Write who is busy, for mailbox.py to tell senders. Renamed into place: never half-written."""
        status = {a.id: {"state": a.state, "queued": len(a.inbox), "may_send": self.grants[a.id]["send"],
                         "may_reply": sorted(set(a.may_reply.values())),
                         "waiting_on": sorted({to for asker, to in self.requests.values() if asker == a.id}),
                         "spawn": a.templates and {"templates": a.templates, "depth": a.depth,
                                                   "left": self.grants[a.id]["spawn"]["max"] - a.spawned}}
                  for a in self.agents.values()}
        path = next(iter(self.agents.values())).status
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(status))
        temp.replace(path)

    # ---- budgets

    def spent(self):
        return sum(a.tokens for a in self.agents.values())

    def check_budget(self, agent):
        """Called on every usage update. At 80%: a warning in the next prompt. At 100%: stop.

        Two limits: the agent's own, and the whole swarm's. Out of its own budget, one agent
        stops; out of the swarm's, everyone does and no new turn starts."""
        if agent.budget and not agent.exhausted:
            if agent.tokens >= agent.budget:
                log(self.db, agent.id, "budget_exhausted", tokens=agent.tokens, budget=agent.budget)
                self.cut_off(agent, f"out of budget ({agent.tokens:,} of {agent.budget:,} tokens)")
            elif not agent.warned and agent.tokens >= 0.8 * agent.budget:
                agent.warned = True
                log(self.db, agent.id, "budget_warning", tokens=agent.tokens, budget=agent.budget)
        spent = self.spent()
        if self.budget and not self.halted:
            if spent >= self.budget:
                self.halted = True
                log(self.db, None, "swarm_budget_exhausted", tokens=spent, budget=self.budget)
                for other in list(self.agents.values()):
                    if not other.exhausted:
                        self.cut_off(other, f"the swarm ran out of budget ({spent:,} of {self.budget:,} tokens)")
                self.changed.set()
            elif not self.warned and spent >= 0.8 * self.budget:
                self.warned = True
                log(self.db, None, "swarm_budget_warning", tokens=spent, budget=self.budget)

    def cut_off(self, agent, why):
        """Stop an agent for budget. What it sent before still goes; anything after is refused."""
        self.collect(agent)
        agent.exhausted, agent.cut = True, why
        if agent.state == "busy" and (getattr(agent, "session", None) or getattr(agent, "proc", None)):
            agent.cancel()
            proc = getattr(agent, "proc", None)
            if proc:
                asyncio.get_running_loop().call_later(GRACE, lambda: proc.returncode is None and proc.kill())

    def budget_line(self, agent):
        lines = []
        if agent.budget:
            line = f"Budget: {agent.tokens:,} of your {agent.budget:,} tokens used ({100 * agent.tokens // agent.budget}%)."
            if agent.warned:
                line += " You're close to your limit: finish your part now, or hand it off, before you are stopped."
            lines.append(line)
        if self.budget:
            spent = self.spent()
            line = f"The whole swarm: {spent:,} of {self.budget:,} tokens used ({100 * spent // self.budget}%)."
            if self.warned:
                line += " The team is close to its limit: wrap up now; everyone stops when it runs out."
            lines.append(line)
        return lines

    # ---- turns

    def wake_text(self, agent, batch):
        lines = ["New messages (from the harness; lines starting with │ are your teammates' words)", ""]
        for m in batch:
            if m["kind"] == "message":
                note = (f" - answering your [{m['in_reply_to']}]" if m["in_reply_to"] else "") + (
                    f" - expects a reply (in_reply_to={m['id']})" if m["expect_reply"] else "") + (
                    "" if m["wake"] else " - a note, no action needed")
                lines.append(f"[{m['id']}] from {m['from']}{note}:")
                lines += [f"│ {line}" for line in m["text"].splitlines()]
            elif m["kind"] == "steer":
                lines.append(f"[{m['id']}] from {m['from']} (operator steering message):")
                lines += [f"│ {line}" for line in m["text"].splitlines()]
            elif m["kind"] == "board":
                th = f" in thread [#{m['thread_id']}]" if m.get("thread_id") else ""
                lines.append(f"[#{m['post']}] #{m['channel']}{th} from {m['from']} ({m['why']}):")
                lines += [f"│ {line}" for line in m["text"].splitlines()]
            elif m["kind"] == "refused":
                lines.append(f"· {m['text']}.")
            elif m["kind"] == "receipt":
                lines.append(f"· {m['from']} ended its turn without replying to your [{m['request']}].")
            else:
                lines.append(f"· your [{m['request']}] to {m['from']} failed: {m['text']}.")
            lines.append("")
        shown_posts = {m["post"] for m in batch if m["kind"] == "board" and m.get("post")}
        digest = self.unread_board_summary(agent, shown_posts)
        if digest:
            lines += [digest, ""]
        waiting = [f"[{r}] {to}" for r, (asker, to) in self.requests.items() if asker == agent.id]
        if waiting:
            lines += ["Still waiting on replies to: " + ", ".join(waiting), ""]
        new = {m["id"] for m in batch}
        owed = [f"[{r}] {self.requests[r][0]}" for r in agent.handling if r in self.requests and r not in new]
        if owed:
            lines += ["You still owe a reply to: " + ", ".join(owed) + " (use in_reply_to)", ""]
        lines += self.budget_line(agent)
        lines.append("Continue your work. If you need more input from a teammate, end your turn.")
        return "\n".join(lines)

    def start_turn(self, agent, text, batch):
        agent.state, agent.sends = "busy", 0
        agent.turns += 1
        agent.run_turns += 1
        # Requests it still owes from earlier turns stay answerable: it may have asked
        # someone else first (A asks B, B asks C, C answers, B answers A).
        agent.handling = [r for r in agent.handling if r in self.requests] + [
            m["id"] for m in batch if m["kind"] == "message" and m["expect_reply"]]
        agent.may_reply = {r: self.requests[r][0] for r in agent.handling if r in self.requests}
        agent.may_reply |= {m["id"]: m["from"] for m in batch if m["kind"] == "message"}
        self.save_state()
        self.publish()
        log(self.db, agent.id, "turn_start", turn=agent.turns,
            messages=[m["id"] for m in batch if m["id"]],
            posts=[m["post"] for m in batch if m.get("post")],
            notices=[m["request"] for m in batch if not m["id"] and not m.get("post")])
        task = asyncio.create_task(self.turn(agent, text))
        self.turns.add(task)
        task.add_done_callback(self.turns.discard)

    async def turn(self, agent, text):
        why = None
        try:
            result = await asyncio.wait_for(agent.prompt(text), 60 * (agent.spec.get("turn_minutes") or TURN_TIMEOUT // 60))
        except Exception as failure:  # noqa: BLE001 - one broken agent doesn't end the swarm
            agent.flush()
            why = "timed out" if isinstance(failure, TimeoutError) else f"{type(failure).__name__}: {failure}"
        self.collect(agent)  # what it sent before the turn ended counts - before anything else
        interrupted = agent.interrupted and not agent.exhausted and agent.state != "failed"
        agent.interrupted = False
        if interrupted:
            why = None
        if agent.exhausted:
            why = agent.cut
        if agent.state == "failed":
            why = why or "stopped"  # stopped from outside while it worked; fail() won't log it twice
        if why:
            self.fail(agent, why)  # fails every request still owed by it
        else:
            log(self.db, agent.id, "turn_end", turn=agent.turns,
                stop="interrupted" if interrupted else result.get("stopReason"), tokens=agent.tokens,
                cost=round(agent.cost, 6))
            # A request it hasn't answered: if it is waiting on someone itself, it's
            # probably finding out - the request stays open. If not, the asker is told.
            # Unread mail counts too: an answer may have come in during this turn.
            waiting = bool(agent.inbox) or any(asker == agent.id for asker, _ in self.requests.values())
            for request in agent.handling:
                if request in self.requests and not waiting:
                    self.complete(request, "receipt", f"{agent.id} ended its turn without replying")
            agent.handling = [r for r in agent.handling if r in self.requests]
            agent.state = "idle"
        agent.may_reply = {}  # notes are answerable in the turn they're seen; owed requests carry over
        if agent.state == "failed":
            agent.handling = []
        self.save_state()
        self.changed.set()

    def fail(self, agent, why):
        if agent.state == "failed":
            return
        busy = agent.state == "busy"
        agent.state = "failed"
        if busy and getattr(agent, "session", None):
            agent.cancel()
        if getattr(agent, "proc", None) and agent.proc.returncode is None:
            asyncio.get_running_loop().call_later(GRACE, lambda p=agent.proc: p.returncode is None and p.kill())
        log(self.db, agent.id, "agent_error", error=why)
        if self.world:
            self.world.notify("swarm/stopped", {"agent": agent.id})
        for request, (_, asked) in list(self.requests.items()):
            if asked == agent.id:
                self.complete(request, "failure", f"{agent.id} failed ({why})")
        agent.inbox.clear()
        for name in agent.children:  # what it created goes with it
            self.fail(self.agents[name], f"{agent.id}, which created it, stopped")

    # ---- the whole run

    async def run(self):
        async def open_one(agent):
            log(self.db, agent.id, "agent_start", model=agent.spec["model"], command=agent.spec["command"])
            try:
                await asyncio.wait_for(agent.open(), STARTUP_TIMEOUT)
            except Exception as failure:  # noqa: BLE001
                self.fail(agent, f"didn't start: {type(failure).__name__}: {failure}")
            else:
                self.start_turn(agent, agent.spec["prompt"] + "\n\n" + "\n".join(self.budget_line(agent)), [])

        if self.world:
            try:
                await asyncio.wait_for(self.world.open(list(self.agents), lambda: list(self.agents.values())),
                                       STARTUP_TIMEOUT)
            except Exception as failure:  # noqa: BLE001 - no world, nothing to do
                log(self.db, self.env_name, "environment_error", error=f"{type(failure).__name__}: {failure}")
                errors = self.folder / "logs" / f"{self.env_name}.stderr"
                said = errors.read_text(errors="replace").strip().splitlines() if errors.exists() else []
                why = f"the `{self.env_name}` environment didn't start: {said[-1] if said else failure}"
                for agent in list(self.agents.values()):
                    if agent.state != "failed":
                        self.fail(agent, why)
                return
        if not self.resuming:
            await asyncio.gather(*(open_one(a) for a in self.agents.values() if a.id in self.start))
        while True:
            self.collect_operator()
            for agent in list(self.agents.values()):
                self.collect(agent)
            for agent in list(self.agents.values()):
                if self.halted:
                    break  # out of budget: no new turns, only waiting for the running ones to stop
                if agent.state == "dormant" and any(m["wake"] for m in agent.inbox):
                    batch, agent.inbox = agent.inbox, []
                    agent.state = "starting"
                    task = asyncio.create_task(self.first_wake(agent, batch))
                    self.turns.add(task)
                    task.add_done_callback(self.turns.discard)
                if agent.state == "idle" and any(m["wake"] for m in agent.inbox):
                    limit = agent.spec.get("max_turns") or MAX_TURNS
                    if agent.run_turns >= limit:
                        self.fail(agent, f"reached {limit} turns")
                        continue
                    batch, agent.inbox = agent.inbox, []
                    self.start_turn(agent, self.wake_text(agent, batch), batch)
            busy = any(a.state in ("starting", "busy") for a in self.agents.values())
            mail = any(m["wake"] for a in self.agents.values() if a.state in ("idle", "dormant") for m in a.inbox)
            if self.halted and not busy:
                return  # out of budget, and everyone has stopped
            world_busy = self.world and (self.world.calls or time.time() - self.world.last < 2)
            pending_operator = self.operator.is_dir() and any(self.operator.glob("*.json"))
            if not busy and not mail and not world_busy and not pending_operator and not any(
                    any(a.outbox.glob("*.json")) for a in self.agents.values()):
                return  # quiescent: nobody working, nothing to deliver, the world has gone quiet
            self.publish()
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 0.15)  # a turn ended, or check outboxes again
            except TimeoutError:
                pass

    async def first_wake(self, agent, batch):
        """A dormant agent's first mail: start (or resume) it, and give it the mail."""
        resuming_agent = bool(agent.saved_session) or (self.resuming and agent.turns > 0)
        log(self.db, agent.id, "agent_start", model=agent.spec["model"], command=agent.spec["command"],
            resumed=resuming_agent)
        try:
            resumed = await asyncio.wait_for(agent.open(resume_session=agent.saved_session), STARTUP_TIMEOUT)
            if resumed:
                prompt = self.wake_text(agent, batch)
            elif resuming_agent:
                recap = self.resume_recap(agent)
                prompt = agent.spec["prompt"] + (f"\n\n{recap}" if recap else "") + "\n\n" + self.wake_text(agent, batch)
            else:
                prompt = agent.spec["prompt"] + "\n\n" + self.wake_text(agent, batch)
            self.start_turn(agent, prompt, batch)
        except Exception as failure:  # noqa: BLE001 - whatever breaks, it must not stay "starting"
            agent.inbox = batch + agent.inbox
            self.fail(agent, f"didn't start: {type(failure).__name__}: {failure}")
            self.changed.set()

    async def close(self):
        for agent in list(self.agents.values()):
            if agent.inbox:
                log(self.db, agent.id, "unread", messages=[m["id"] for m in agent.inbox if m["id"]])
        for task in self.turns:
            task.cancel()
        for agent in list(self.agents.values()):
            if agent.state == "dormant" and agent.turns == 0:
                log(self.db, agent.id, "agent_done", stop="never started", turns=0, tokens=0)
                agent.state = "done"
            elif agent.state != "failed":
                agent.state = "done"
                log(self.db, agent.id, "agent_done", stop="out of budget" if agent.exhausted else "quiescent",
                    turns=agent.turns, tokens=agent.tokens, cost=round(agent.cost, 6))
            await agent.close()
        if self.world:
            await self.world.close()
        self.save_state()
        self.publish()


async def run_swarm(run_id):
    run = RUNS / run_id
    swarm = json.loads((run / "swarm.json").read_text())
    db = open_db(run_id)
    marker = run / ".resuming"
    resuming = marker.exists() or run_finished(db)
    add_budget = 0
    if marker.exists():
        try:
            add_budget = int(json.loads(marker.read_text()).get("add_budget") or 0)
        except (OSError, ValueError):
            add_budget = 0
    pid_file = run / "harness.pid"
    pid_file.write_text(str(os.getpid()))
    try:
        if resuming:
            row = db.execute("select data from events where type = 'prices' order by id desc limit 1").fetchone()
            price_list = (json.loads(row[0]).get("models") if row else None) or prices(
                {a["model"] for a in swarm["agents"] if a.get("adapter") not in SANDBOXED})
            log(db, None, "run_resumed", add_budget=add_budget)
            marker.unlink(missing_ok=True)  # run_resumed is logged: views no longer see the old run_done
        else:
            log(db, None, "run_start", name=swarm["name"], goal=swarm["goal"],
                agents=[a["id"] for a in swarm["agents"]])
            bare = [a["id"] for a in swarm["agents"] if a.get("adapter") in SANDBOXED and "sandbox" in a and not a["sandbox"]]
            if bare:  # Claude Code or Codex agents with no OS sandbox around them (Windows, or Linux without bwrap)
                from .sandbox import warning

                log(db, None, "no_sandbox", agents=bare, reason=warning())
            price_list = prices({a["model"] for a in swarm["agents"] if a.get("adapter") not in SANDBOXED})
            log(db, None, "prices", models=price_list)
        office = PostOffice(run, swarm, db, price_list, resuming=resuming, add_budget=add_budget)
        main = asyncio.create_task(office.run())
        try:  # `neural-swarm stop`. Windows has no signal handlers in asyncio: there, stop ends the process outright
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)
        except (NotImplementedError, AttributeError):
            pass
        stopped = False
        try:
            await main
        except asyncio.CancelledError:
            stopped = True
        await office.close()
        for agent in office.agents.values():  # anything still alive after a stop
            if getattr(agent, "proc", None) and agent.proc.returncode is None:
                agent.proc.kill()
        spent = sum(a.cost for a in office.agents.values())
        if (run / "project.json").exists():  # what the swarm changed in the user's folder
            before = json.loads((run / "project.json").read_text())
            after = manifest(Path(before["path"]))
            old = before["before"]
            log(db, None, "project_changes", path=before["path"],
                added=sorted(set(after) - set(old)), deleted=sorted(set(old) - set(after)),
                modified=sorted(f for f in set(old) & set(after) if old[f] != after[f]))
        if (run / "worktrees.json").exists():
            wt_data = json.loads((run / "worktrees.json").read_text())
            wt_summary = {}
            for aid, info in (wt_data.get("worktrees") or {}).items():
                wt_summary[aid] = {**info, **worktree_changes(info["path"])}
            log(db, None, "worktree_changes", project=wt_data.get("project"), worktrees=wt_summary)
        outcome = "stopped" if stopped else "out of budget" if office.halted else "quiescent"
        log(db, None, "run_done", stopped=stopped, outcome=outcome,
            tokens=sum(a.tokens for a in office.agents.values()), cost=round(spent, 6))
    finally:
        pid_file.unlink(missing_ok=True)
        db.close()


# ---------------------------------------------------------------- views

COLORS = [36, 33, 35, 32, 34, 91, 96, 93]


def events_after(db, last, agent=None):
    query = "select id, agent, type, data from events where id > ?"
    args = [last]
    if agent:
        query += " and (agent = ? or agent is null)"
        args.append(agent)
    return db.execute(query + " order by id", args).fetchall()


def watch(run_id, agent=None):
    """Print the run's events as they arrive. Ends when the run does."""
    path = RUNS / run_id / "events.db"
    if not (RUNS / run_id).exists():
        sys.exit(f"no run named {run_id}")
    if not path.exists():
        print("waiting for the supervisor to start it (is one running? `neural-swarm up`)")
    while not path.exists():
        time.sleep(0.5)

    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    color, last, blank = {}, 0, {}
    while True:
        for event_id, who, type_, data in events_after(db, last, agent):
            last = event_id
            data = json.loads(data)
            if type_ == "run_start":
                for i, name in enumerate(data["agents"]):
                    color[name] = COLORS[i % len(COLORS)]
            line = describe(type_, data)
            if line is None:
                continue
            if type_ == "text" and not line.strip() and blank.get(who, True):
                continue  # no runs of empty lines, and none right after a tool call
            blank[who] = type_ != "text" or not line.strip()
            tag = f"\033[1;{color.get(who, 37)}m[{who or 'harness'}]\033[0m"
            for part in line.split("\n"):
                print(f"{tag} {part}", flush=True)
            if type_ == "run_done" and not events_after(db, last) and not (RUNS / run_id / ".resuming").exists():
                return
        time.sleep(0.3)


def describe(type_, data):
    """One event as text for a terminal. None: not worth a line."""
    if type_ == "run_start":
        return f"{data['name']}: {len(data['agents'])} agents · {data['goal']}"
    if type_ == "run_resumed":
        extra = f" · +{data['add_budget']:,} tokens" if data.get("add_budget") else ""
        return f"\033[1;35m▶ resumed{extra}\033[0m"
    if type_ == "agent_start":
        tag = "resumed" if data.get("resumed") else "started"
        return f"\033[2m{tag} · {data['model']}\033[0m"
    if type_ == "text":
        return data["text"]
    if type_ == "tool_call":
        return f"\033[2m→ {data['title']}\033[0m"
    if type_ == "tool_result" and data["status"] == "failed":
        return f"\033[31m✗ {data['output'].splitlines()[0] if data['output'] else 'failed'}\033[0m"
    if type_ == "permission":
        return f"\033[33m? {data['title']} → {data['decision']}\033[0m"
    if type_ == "message":
        to = f"→ {data['to']}" + (f" (re [{data['in_reply_to']}])" if data.get("in_reply_to") else "")
        ask = " · expects a reply" if data.get("expect_reply") else "" if data.get("wake", True) else " · note (no wake)"
        return f"\033[1;36m✉ [{data['msg']}] {to}{ask}\033[0m\n" + "\n".join("  │ " + t for t in data["text"].splitlines())
    if type_ == "message_rejected":
        return f"\033[31m✉ rejected (to {data.get('to')}): {data['reason']}\033[0m"
    if type_ == "steer":
        return f"\033[1;35m↳ [{data['msg']}] from {data.get('sender', 'user')} ({data['mode']})\033[0m\n" + "\n".join(
            "  │ " + t for t in data["text"].splitlines())
    if type_ == "steer_rejected":
        return f"\033[31m↳ steer rejected: {data['reason']}\033[0m"
    if type_ == "board_post":
        th = f" (re [#{data['thread_id']}])" if data.get("thread_id") else ""
        woke = f" · wakes {', '.join(data['woke'])}" if data.get("woke") else ""
        return f"\033[1;34m# [{data['post']}] #{data['channel']}{th} by {data.get('author')}{woke}\033[0m\n" + "\n".join(
            "  │ " + t for t in data["text"].splitlines())
    if type_ == "board_rejected":
        return f"\033[31m# board post rejected (#{data.get('channel')}): {data['reason']}\033[0m"
    if type_ == "completion" and data["how"] != "reply":
        return f"\033[33m· [{data['request']}] {data['how']}: {data['why']}\033[0m"
    if type_ == "turn_start" and data["turn"] > 1:
        parts = [f"[{m}]" for m in data.get("messages") or []] + [f"[#{p}]" for p in data.get("posts") or []]
        woke = ", ".join(parts) or "a notice"
        return f"\033[1m⏰ woken by {woke} (turn {data['turn']})\033[0m"
    if type_ == "agent_spawned":
        return (f"\033[1m✚ created {data['child']}\033[0m from template {data['template']} · {data['budget']:,} tokens "
                f"(taken from its own: {data['parent_budget']:,} left)")
    if type_ == "spawn_refused":
        return f"\033[31m✚ spawn refused ({data['name'] or '?'}): {data['reason']}\033[0m"
    if type_ == "swarm_budget_warning":
        return f"\033[33m⚠ the swarm has used 80% of its budget ({data['tokens']:,} of {data['budget']:,} tokens)\033[0m"
    if type_ == "swarm_budget_exhausted":
        return f"\033[31m■ the swarm is out of budget ({data['tokens']:,} of {data['budget']:,} tokens) - stopping everyone\033[0m"
    if type_ == "budget_warning":
        return f"\033[33m⚠ 80% of budget ({data['tokens']:,} of {data['budget']:,} tokens)\033[0m"
    if type_ == "budget_exhausted":
        return f"\033[31m■ out of budget ({data['tokens']:,} of {data['budget']:,} tokens) - stopped\033[0m"
    if type_ == "turn_end":
        return f"\033[2m… ended turn {data['turn']} · {data['tokens'] or 0:,} tokens · sleeping\033[0m"
    if type_ == "agent_done":
        return f"\033[1mdone ({data['stop']}) · {data.get('turns', 1)} turns · {data['tokens'] or 0:,} tokens\033[0m"
    if type_ == "agent_error":
        return f"\033[31merror: {data['error']}\033[0m"
    if type_ == "environment_state_refused":
        return f"\033[31m✗ its state is too big to show ({data['size']:,} characters, the limit is {data['limit']:,})\033[0m"
    if type_ == "project_changes":
        n = len(data["added"]) + len(data["modified"]) + len(data["deleted"])
        return f"\033[1m{n} files changed in {data['path']}\033[0m" + "".join(
            f"\n  {m} {f}" for m, key in (("+", "added"), ("~", "modified"), ("-", "deleted")) for f in data[key])
    if type_ == "worktree_changes":
        lines = ["\033[1mworktrees:\033[0m"]
        for aid, info in (data.get("worktrees") or {}).items():
            a, m, d = len(info.get("added") or []), len(info.get("modified") or []), len(info.get("deleted") or [])
            lines.append(f"  {aid}: +{a} ~{m} -{d} ({info.get('path')})")
        return "\n".join(lines)
    if type_ == "run_done":
        spent = f" · {data.get('tokens', 0):,} tokens · ${data['cost']:.3f}" if data.get("cost") else ""
        outcome = data.get("outcome") or ("stopped" if data["stopped"] else "quiescent")
        return {"stopped": "stopped", "out of budget": "out of budget: everyone stopped"}.get(
            outcome, "quiescent: nobody working, no mail left") + spent
    return None


def status(run_id):
    run = RUNS / run_id
    if (run / ".resuming").exists():
        return "resuming"
    path = run / "events.db"
    if not path.exists():
        return "waiting"
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if run_finished(db):
            return "finished"
        since = db.execute(
            "select coalesce(max(id), 0) from events where type in ('run_start', 'run_resumed')").fetchone()[0]
        types = [t for (t,) in db.execute("select type from events where id >= ?", (since,))]
    finally:
        db.close()
    done = types.count("agent_done") + types.count("agent_error")
    return f"running ({done}/{types.count('agent_start')} agents done)"


def ls():
    for run in sorted(RUNS.glob("*/"), key=lambda p: p.stat().st_mtime):
        print(f"{run.name:40} {status(run.name)}")


def summary(run_id):
    """What happened in a run, for a person or an agent: state, outcome, each agent, cost, last words."""
    run = RUNS / run_id
    out = {"id": run_id, "state": "waiting", "url": f"{supervisor_url()}/#/run/{run_id}" if supervisor_url() else None}
    path = run / "events.db"
    if not path.exists():
        return out
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    agents, last_words, errors = {}, {}, []
    out["state"] = "running"
    try:
        for who, type_, data in db.execute("select agent, type, data from events order by id"):
            data = json.loads(data)
            if type_ == "run_resumed":
                out["state"] = "running"
                out.pop("outcome", None)
                errors = []
            elif type_ == "agent_start":
                agents.setdefault(who, {"id": who}).update(state="working")
            elif type_ == "turn_start":
                last_words[who] = []
            elif type_ == "text" and who:
                last_words.setdefault(who, []).append(data["text"])
            elif type_ == "agent_done":
                agents.setdefault(who, {"id": who}).update(state="done", stop=data["stop"], tokens=data.get("tokens"),
                                                           cost=data.get("cost"))
            elif type_ == "agent_error":
                agents.setdefault(who, {"id": who}).update(state="failed", error=data["error"])
                errors.append(who)
            elif type_ == "project_changes":
                out["project"] = data
            elif type_ == "worktree_changes":
                out["worktrees"] = data
            elif type_ == "run_done":
                out.update(state="finished", outcome=data.get("outcome") or ("stopped" if data["stopped"] else "quiescent"),
                           tokens=data.get("tokens"), cost=data.get("cost"))
    finally:
        db.close()
    if (run / ".resuming").exists():
        out["state"] = "waiting"
        out.pop("outcome", None)
    if out["state"] == "finished" and errors and out["outcome"] == "quiescent":
        out["outcome"] = "finished with errors"
    for agent in agents.values():
        words = "\n".join(last_words.get(agent["id"], [])).strip()
        agent["last_words"] = words[-1500:]
    out["agents"] = list(agents.values())
    return out


def wait(run_id, timeout=240):
    """Block until the run finishes or timeout seconds pass (0: just look). Returns (exit code, summary).

    0 finished cleanly · 1 finished badly (stopped, out of budget, an agent failed) · 2 no such run ·
    124 still running: call again."""
    if not (RUNS / run_id).is_dir() or "/" in run_id:
        return 2, {"id": run_id, "state": "unknown", "error": f"no run named {run_id}"}
    deadline = time.time() + timeout
    while True:
        info = summary(run_id)
        if info["state"] == "finished":
            return (0 if info["outcome"] == "quiescent" else 1), info
        if time.time() >= deadline:
            return 124, info
        time.sleep(1)


def show(info):
    """A summary, for people."""
    lines = [f"{info['id']}: {info['state']}" + (f" ({info['outcome']})" if info.get("outcome") else "")]
    if info.get("cost") is not None:
        lines[0] += f" · {info.get('tokens') or 0:,} tokens · ${info['cost']:.3f}"
    for agent in info.get("agents", []):
        how = agent.get("stop") or agent.get("error") or agent["state"]
        lines.append(f"  {agent['id']}: {how}")
        if info["state"] == "finished" and agent.get("last_words"):
            lines += ["    │ " + line for line in agent["last_words"].splitlines()[-12:]]
    changes = info.get("project")
    if changes:
        changed = [("+", f) for f in changes["added"]] + [("~", f) for f in changes["modified"]] + \
                  [("-", f) for f in changes["deleted"]]
        lines.append(f"  changed in {changes['path']}:" if changed else f"  nothing changed in {changes['path']}")
        lines += [f"    {mark} {f}" for mark, f in changed]
    wt = info.get("worktrees")
    if wt and wt.get("worktrees"):
        lines.append("  worktrees:")
        for aid, w in wt["worktrees"].items():
            changed = [("+", f) for f in w.get("added") or []] + [("~", f) for f in w.get("modified") or []] + \
                      [("-", f) for f in w.get("deleted") or []]
            counts = f"+{len(w.get('added') or [])} ~{len(w.get('modified') or [])} -{len(w.get('deleted') or [])}"
            lines.append(f"    {aid} ({counts}) · `neural-swarm diff {info['id']} {aid}`")
            lines += [f"      {mark} {f}" for mark, f in changed[:12]]
    if info.get("url"):
        lines.append(f"  {info['url']}")
    return "\n".join(lines)


def init():
    """Install the neural-swarm-god skill for Claude Code and neural-code, and show which providers are set up."""
    skill = HERE / "skill" / "neural-swarm-god"
    for skills in (Path.home() / ".claude" / "skills", Path.home() / ".agents" / "skills"):
        target = skills / "neural-swarm-god"
        if target.is_symlink() and target.resolve() == skill.resolve():
            print(f"✓ skill: {target}")
            continue
        if target.exists() and not target.is_symlink():
            if "name: neural-swarm-god" not in (target / "SKILL.md").read_text(errors="replace"):
                print(f"✗ {target} exists and isn't ours: left alone")
                continue
            shutil.rmtree(target)  # an older copy of ours
        elif target.is_symlink():
            target.unlink()  # a link to another copy of ours
        skills.mkdir(parents=True, exist_ok=True)
        try:
            target.symlink_to(skill, target_is_directory=True)  # a link, not a copy: it stays the installed version's skill
            print(f"✓ skill installed: {target} -> {skill}")
        except OSError:  # Windows without developer mode can't make links: a copy, renewed by every init
            shutil.copytree(skill, target)
            print(f"✓ skill installed (a copy; run `neural-swarm init` again after upgrading): {target}")
    added = providers.auto_configure()
    if added:
        print(f"✓ auto-configured logged-in CLIs: {', '.join(added)}")
    print("\nproviders (add more with `neural-swarm providers`):")
    providers.show()
    print()
    print(f"✓ runs will live in {HOME}")
    print("Now open Claude Code (or neural-code) in a project and ask it to use a swarm.")


def unfenced(run_id):
    """Say so on stderr when the run's Claude Code or Codex agents have no OS sandbox around them."""
    from .sandbox import warning

    agents = json.loads((RUNS / run_id / "swarm.json").read_text())["agents"]
    if any(a.get("adapter") in SANDBOXED and not a.get("sandbox") for a in agents) and warning():
        print(f"note: {warning()}", file=sys.stderr)


def down():
    beat = supervisor()
    if not beat:
        print("no supervisor is running")
        return
    try:
        os.kill(beat["pid"], signal.SIGTERM)
    except ProcessLookupError:
        HEARTBEAT.unlink(missing_ok=True)
    print("supervisor stopped (running swarms keep going)")


def stop(run_id):
    pid = RUNS / run_id / "harness.pid"
    if not pid.exists():
        sys.exit(f"{run_id} isn't running")
    os.kill(int(pid.read_text()), signal.SIGTERM)
    print(f"stopping {run_id}")


def known_agents(run):
    """Every agent id that exists in a run: from swarm.json, state.json, and status.json."""
    known = set()
    if (run / "swarm.json").exists():
        known |= {a["id"] for a in json.loads((run / "swarm.json").read_text()).get("agents", [])}
    if (run / "state.json").exists():
        try:
            known |= set((json.loads((run / "state.json").read_text()).get("agents") or {}))
        except ValueError:
            pass
    if (run / "status.json").exists():
        try:
            known |= set(json.loads((run / "status.json").read_text()))
        except ValueError:
            pass
    return known


def drop_operator(run, agent, text, sender="user", interrupt=False):
    """Write one atomic steering envelope into runs/<id>/.operator/. Returns client_id."""
    client_id = uuid.uuid4().hex
    envelope = {"id": client_id, "from": str(sender or "user").strip() or "user",
                "to": agent, "text": str(text), "interrupt": bool(interrupt)}
    folder = run / ".operator"
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f".{client_id}.tmp"
    temp.write_text(json.dumps(envelope))
    temp.rename(folder / f"{client_id}.json")
    return client_id


def worktrees_info(run_id):
    """Return {project, worktrees: {agent_id: {path, exists, carried_dirty, added, modified, deleted}}}."""
    if not run_id or "/" in run_id or run_id.startswith(".") or not (RUNS / run_id).is_dir():
        raise ValueError(f"no run named {run_id}")
    wt_file = RUNS / run_id / "worktrees.json"
    if not wt_file.exists():
        return {"project": None, "worktrees": {}}
    data = json.loads(wt_file.read_text())
    out = {}
    for aid, info in (data.get("worktrees") or {}).items():
        exists = Path(info["path"]).is_dir()
        out[aid] = {**info, "exists": exists, **(worktree_changes(info["path"]) if exists else {"added": [], "modified": [], "deleted": []})}
    return {"project": data.get("project"), "worktrees": out}


def diff_run(run_id, agent=None):
    """Unified git diff of one agent's worktree (or all agents if agent is None)."""
    info = worktrees_info(run_id)
    wts = info["worktrees"]
    if not wts:
        raise ValueError(f"{run_id} has no worktrees")
    if agent is not None:
        if agent not in wts:
            raise ValueError(f"no worktree for agent {agent!r} in {run_id} (have: {', '.join(sorted(wts))})")
        if not wts[agent]["exists"]:
            raise ValueError(f"worktree for {agent} was already cleaned")
        return worktree_diff(wts[agent]["path"])
    parts = []
    for aid, w in wts.items():
        if not w["exists"]:
            continue
        patch = worktree_diff(w["path"])
        if patch:
            parts.append(f"=== {aid} ===\n{patch}")
    return "\n".join(parts)


def apply_run(run_id, agent):
    """Apply one agent's worktree changes onto the run's --project directory (unstaged for review)."""
    info = worktrees_info(run_id)
    wts = info["worktrees"]
    if not wts or not info["project"]:
        raise ValueError(f"{run_id} has no worktrees")
    if agent not in wts:
        raise ValueError(f"no worktree for agent {agent!r} in {run_id} (have: {', '.join(sorted(wts))})")
    if not wts[agent]["exists"]:
        raise ValueError(f"worktree for {agent} was already cleaned")
    return apply_worktree(wts[agent]["path"], info["project"])


def clean_run(run_id):
    """Remove all detached git worktrees created for `run_id`."""
    info = worktrees_info(run_id)
    wts = info["worktrees"]
    if not wts or not info["project"]:
        return []
    removed = []
    for aid, w in wts.items():
        if remove_worktree(info["project"], w["path"]):
            removed.append(aid)
    wt_root = RUNS / run_id / "worktrees"
    if wt_root.is_dir() and not any(wt_root.iterdir()):
        wt_root.rmdir()
    return removed


def drop_board_post(run, channel, text, thread_id=None, sender="user", mentions=None):
    """Write one atomic operator board_post envelope into runs/<id>/.operator/. Returns client_id."""
    client_id = uuid.uuid4().hex
    envelope = {"id": client_id, "board_post": True, "from": str(sender or "user").strip() or "user",
                "channel": str(channel).strip().lstrip("#"), "text": str(text),
                "thread_id": thread_id, "mentions": list(mentions or []), "wake": True}
    folder = run / ".operator"
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f".{client_id}.tmp"
    temp.write_text(json.dumps(envelope))
    temp.rename(folder / f"{client_id}.json")
    return client_id


def post_board(run_id, channel, text, thread_id=None, sender="user", mentions=None):
    """Post a message to a running swarm's message-board channel. Returns client_id."""
    if not run_id or "/" in run_id or run_id.startswith(".") or not (RUNS / run_id).is_dir():
        raise ValueError(f"no run named {run_id}")
    if not str(text or "").strip():
        raise ValueError("post is empty")
    run = RUNS / run_id
    channel = str(channel or "").strip().lstrip("#")
    swarm_meta = json.loads((run / "swarm.json").read_text()) if (run / "swarm.json").exists() else {}
    channels = (swarm_meta.get("swarm") or {}).get("channels") or []
    if not channels:
        raise ValueError(f"{run_id} has no message-board channels")
    if channel not in channels:
        raise ValueError(f"no channel #{channel} in {run_id} (channels: {', '.join('#' + c for c in channels)})")
    resuming = (run / ".resuming").exists()
    db_path = run / "events.db"
    if db_path.exists() and not resuming:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            if run_finished(db):
                raise ValueError(f"{run_id} has already finished")
        finally:
            db.close()
    return drop_board_post(run, channel, text, thread_id=thread_id, sender=sender, mentions=mentions)


def read_board_posts(run_id, channel=None, thread_id=None):
    """Read message-board posts and channel list for a run (running or finished)."""
    if not run_id or "/" in run_id or run_id.startswith(".") or not (RUNS / run_id).is_dir():
        raise ValueError(f"no run named {run_id}")
    run = RUNS / run_id
    swarm_meta = json.loads((run / "swarm.json").read_text()) if (run / "swarm.json").exists() else {}
    channels = (swarm_meta.get("swarm") or {}).get("channels") or []
    db_path = run / "events.db"
    posts = []
    if db_path.exists():
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            exists = db.execute("select 1 from sqlite_master where type='table' and name='board_posts'").fetchone()
            if exists:
                q = "select id, ts, channel, author, thread_id, text, mentions from board_posts where 1=1"
                params = []
                if channel:
                    q += " and channel = ?"
                    params.append(channel.strip().lstrip("#"))
                if thread_id is not None:
                    q += " and (id = ? or thread_id = ?)"
                    params += [thread_id, thread_id]
                q += " order by id"
                for r in db.execute(q, params).fetchall():
                    posts.append({"id": r[0], "ts": r[1], "channel": r[2], "author": r[3],
                                  "thread_id": r[4], "text": r[5], "mentions": json.loads(r[6]) if r[6] else []})
        finally:
            db.close()
    return {"channels": channels, "posts": posts}


def send(run_id, agent, text, sender="user", interrupt=False):
    """Queue a steering message for a running agent. Returns its client_id.

    Drops an atomic JSON file in runs/<id>/.operator/; the harness picks it up on its next tick
    and delivers it inline (if the agent supports mid-turn steering), by interrupting the current
    turn (--interrupt), or into the agent's inbox for its next turn."""
    if not run_id or "/" in run_id or run_id.startswith(".") or not (RUNS / run_id).is_dir():
        raise ValueError(f"no run named {run_id}")
    if not str(text or "").strip():
        raise ValueError("message is empty")
    run = RUNS / run_id
    resuming = (run / ".resuming").exists()
    db_path = run / "events.db"
    if db_path.exists() and not resuming:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            if run_finished(db):
                raise ValueError(f"{run_id} has already finished (use `neural-swarm resume {run_id} {agent} ...` to wake it)")
        finally:
            db.close()
    known = known_agents(run)
    live = {}
    if not resuming and (run / "status.json").exists():
        try:
            live = json.loads((run / "status.json").read_text())
        except ValueError:
            pass
    if known and agent not in known:
        raise ValueError(f"no agent called {agent!r} in {run_id} (known: {', '.join(sorted(known))})")
    if agent in live and live[agent].get("state") in ("done", "failed"):
        raise ValueError(f"{agent} has already {live[agent]['state']}")
    return drop_operator(run, agent, text, sender=sender, interrupt=interrupt)


def resume(run_id, messages, sender="user", add_budget=0, start_supervisor=True):
    """Resume a finished swarm by queuing messages for one or more agents and restarting the harness.

    messages: list of (agent_id, text) pairs (or {agent_id: text}).
    Agents wake lazily with their saved sessions; teammates they message also wake on demand.
    Returns (client_ids, after_id)."""
    if not run_id or "/" in run_id or run_id.startswith(".") or not (RUNS / run_id).is_dir():
        raise ValueError(f"no run named {run_id}")
    run = RUNS / run_id
    if not (run / "swarm.json").exists():
        raise ValueError(f"{run_id} has no swarm.json")
    if (run / ".resuming").exists():
        raise ValueError(f"{run_id} is already resuming")
    db_path = run / "events.db"
    if not db_path.exists():
        raise ValueError(f"{run_id} hasn't started yet")
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        if not run_finished(db):
            raise ValueError(f"{run_id} is still running (use `neural-swarm send` to message it)")
        after_id = db.execute("select coalesce(max(id), 0) from events").fetchone()[0]
    finally:
        db.close()
    pairs = list(messages.items()) if isinstance(messages, dict) else list(messages)
    if not pairs:
        raise ValueError("give at least one message to wake an agent")
    if add_budget < 0:
        raise ValueError("--add-budget must be non-negative")
    known = known_agents(run)
    for agent, text in pairs:
        if known and agent not in known:
            raise ValueError(f"no agent called {agent!r} in {run_id} (known: {', '.join(sorted(known))})")
        if not str(text or "").strip():
            raise ValueError(f"message for {agent} is empty")
    marker = run / ".resuming"
    temp_marker = run / f".resuming.{os.getpid()}.tmp"
    temp_marker.write_text(json.dumps({"add_budget": int(add_budget or 0)}))
    temp_marker.rename(marker)
    client_ids = [drop_operator(run, agent, text, sender=sender) for agent, text in pairs]
    REQUESTS.mkdir(parents=True, exist_ok=True)
    req = REQUESTS / f".{run_id}.tmp"
    req.write_text(json.dumps({"id": run_id}))
    req.rename(REQUESTS / f"{run_id}.json")
    if start_supervisor:
        ensure_supervisor()
    return client_ids, after_id


def wait_steer(run_id, client_id, wait_reply=False, timeout=120, after_id=0):
    """Wait for a steering message to be delivered (and optionally answered). Returns (exit_code, info)."""
    run = RUNS / run_id
    db_path = run / "events.db"
    deadline = time.time() + (timeout if wait_reply else min(timeout, 3))
    steer_id = target = mode = msg_id = started_id = None
    last, lines = after_id, []
    db = None
    try:
        while True:
            if db is None and db_path.exists():
                db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            rows = db.execute("select id, agent, type, data from events where id > ? order by id",
                              (last,)).fetchall() if db else []
            for ev_id, who, kind, raw in rows:
                last = ev_id
                data = json.loads(raw)
                if steer_id is None:
                    if kind == "steer" and data.get("client_id") == client_id:
                        steer_id, target, mode, msg_id = ev_id, who, data.get("mode"), data.get("msg")
                        if not wait_reply:
                            return 0, {"id": run_id, "client_id": client_id, "agent": target,
                                       "msg": msg_id, "mode": mode, "state": "delivered"}
                        if mode == "inline":
                            started_id = ev_id
                    elif kind == "steer_rejected" and data.get("client_id") == client_id:
                        return 1, {"id": run_id, "client_id": client_id, "agent": data.get("to"),
                                   "state": "rejected", "reason": data.get("reason")}
                    elif kind == "run_done" and not events_after(db, ev_id) and not (run / ".resuming").exists():
                        return 1, {"id": run_id, "client_id": client_id, "state": "finished",
                                   "reason": "run finished before message was delivered"}
                    continue
                if started_id is None:
                    if kind == "turn_start" and who == target and msg_id in (data.get("messages") or []):
                        started_id = ev_id
                    elif (kind in ("agent_done", "agent_error") and who == target) or (
                            kind == "run_done" and not events_after(db, ev_id) and not (run / ".resuming").exists()):
                        return 1, {"id": run_id, "client_id": client_id, "agent": target, "msg": msg_id,
                                   "mode": mode, "state": kind, "reply": ""}
                else:
                    if kind == "text" and who == target:
                        lines.append(data.get("text", ""))
                    elif (kind == "turn_end" and who == target) or (kind in ("agent_done", "agent_error") and who == target) or kind == "run_done":
                        ok = kind in ("turn_end", "agent_done")
                        return (0 if ok else 1), {"id": run_id, "client_id": client_id, "agent": target,
                                                  "msg": msg_id, "mode": mode,
                                                  "state": "replied" if ok else kind,
                                                  "reply": "\n".join(lines).strip()}
            if time.time() >= deadline:
                if steer_id is None:
                    return (124 if wait_reply else 0), {"id": run_id, "client_id": client_id, "state": "queued"}
                return 124, {"id": run_id, "client_id": client_id, "agent": target, "msg": msg_id,
                             "mode": mode, "state": "waiting", "reply": "\n".join(lines).strip()}
            time.sleep(0.15)
    finally:
        if db is not None:
            db.close()


# ---------------------------------------------------------------- the CLI

def main():
    parser = argparse.ArgumentParser(prog="neural-swarm", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("providers", add_help=False)  # its own parser: see providers.py
    commands.add_parser("validate", add_help=False)  # its own parser: see validate.py
    p = commands.add_parser("launch")
    p.add_argument("file", help="a swarm file, or - to read it from stdin")
    p.add_argument("--project", help="your folder: agents with `write: [project]` edit it directly")
    p.add_argument("--max-agents", type=int, default=Caps().max_agents)
    p.add_argument("--max-tokens", type=int, default=Caps().max_total_tokens)
    p = commands.add_parser("wait")
    p.add_argument("id")
    p.add_argument("--timeout", type=int, default=240, help="seconds; 0 just looks (exit 124: still running)")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("watch")
    p.add_argument("id")
    p.add_argument("--agent", help="only this agent")
    p = commands.add_parser("send")
    p.add_argument("id")
    p.add_argument("agent", help="agent id to steer")
    p.add_argument("text", help="message text, or - to read from stdin")
    p.add_argument("--from", dest="sender", default="user", help="sender label (default: user)")
    p.add_argument("--interrupt", action="store_true", help="cancel current turn if busy and deliver immediately")
    p.add_argument("--wait", action="store_true", help="wait for the agent's response turn to finish")
    p.add_argument("--timeout", type=int, default=120, help="seconds to wait with --wait")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("resume")
    p.add_argument("id", help="finished run id to wake")
    p.add_argument("agent", nargs="?", help="agent id to message (or use -m agent=text)")
    p.add_argument("text", nargs="?", help="message text, or - to read from stdin")
    p.add_argument("-m", "--message", action="append", default=[], metavar="AGENT=TEXT",
                   help="message an agent (repeatable to wake multiple agents)")
    p.add_argument("--from", dest="sender", default="user", help="sender label (default: user)")
    p.add_argument("--add-budget", type=int, default=0, help="extra tokens to add to the swarm (and exhausted agents)")
    p.add_argument("--wait", action="store_true", help="wait for reply (single agent) or quiescence (multiple)")
    p.add_argument("--timeout", type=int, default=240, help="seconds to wait with --wait")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("post")
    p.add_argument("id", help="running swarm id")
    p.add_argument("channel", help="channel name (with or without #)")
    p.add_argument("text", help="post text, or - to read from stdin")
    p.add_argument("--thread", type=int, default=None, help="post #id to reply to in a thread")
    p.add_argument("--from", dest="sender", default="user", help="author label (default: user)")
    p = commands.add_parser("board")
    p.add_argument("id", help="run id")
    p.add_argument("channel", nargs="?", help="optional channel filter")
    p.add_argument("--thread", type=int, default=None, help="optional thread #id filter")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("diff")
    p.add_argument("id", help="run id")
    p.add_argument("agent", nargs="?", help="optional agent id (omit for all worktrees)")
    p = commands.add_parser("apply")
    p.add_argument("id", help="run id")
    p.add_argument("agent", help="agent id whose worktree changes to apply to --project")
    p = commands.add_parser("clean")
    p.add_argument("id", help="run id whose worktrees to remove")
    commands.add_parser("ls")
    commands.add_parser("stop").add_argument("id")
    commands.add_parser("up").add_argument("--port", type=int, default=8642)
    commands.add_parser("down")
    commands.add_parser("run").add_argument("id")  # what the supervisor starts
    if sys.argv[1:2] == ["validate"]:
        from .validate import main as check
        return check(sys.argv[2:])
    if sys.argv[1:2] == ["providers"]:
        try:
            return providers.main(sys.argv[2:], lambda: agent_env(keys=True))
        except (KeyboardInterrupt, EOFError):
            sys.exit("\nstopped")
        except (ValueError, PermissionError) as broken:
            sys.exit(str(broken))
    args = parser.parse_args()

    if args.command == "init":
        init()
    elif args.command == "up":
        try:
            up(args.port)
        except KeyboardInterrupt:
            print("\nsupervisor down (running swarms keep going)")
    elif args.command == "down":
        down()
    elif args.command == "launch":
        text = sys.stdin.read() if args.file == "-" else None
        try:
            run_id = launch(args.file, Caps(max_agents=args.max_agents, max_total_tokens=args.max_tokens), text,
                            args.project)
        except (ValidationError, ValueError) as broken:
            sys.exit(f"not launched:\n{broken}")
        except PermissionError as walled:
            sys.exit(f"not launched: can't write {walled.filename} (sandboxed?). Run the same command in a terminal.")
        print(run_id)
        unfenced(run_id)
        url = supervisor_url()
        if url:
            print(f"follow it: {url}/#/run/{run_id}", file=sys.stderr)
        elif not supervisor():
            print("note: no supervisor came up (sandboxed?). Run `neural-swarm up` in a terminal.", file=sys.stderr)
        print(f"wait for it: neural-swarm wait {run_id}", file=sys.stderr)
    elif args.command == "wait":
        code, info = wait(args.id, args.timeout)
        print(json.dumps(info, indent=2) if args.json else show(info))
        sys.exit(code)
    elif args.command == "watch":
        try:
            watch(args.id, args.agent)
        except KeyboardInterrupt:
            pass
    elif args.command == "send":
        text = sys.stdin.read() if args.text == "-" else args.text
        try:
            client_id = send(args.id, args.agent, text, sender=args.sender, interrupt=args.interrupt)
        except ValueError as bad:
            sys.exit(f"not sent: {bad}")
        code, info = wait_steer(args.id, client_id, wait_reply=args.wait, timeout=args.timeout)
        if args.json:
            print(json.dumps(info, indent=2))
        elif info["state"] == "delivered":
            print(f"sent [{info['msg']}] to {info['agent']} ({info['mode']})")
        elif info["state"] == "replied":
            print(f"[{info['msg']}] {info['agent']} ({info['mode']}):")
            if info["reply"]:
                print(info["reply"])
        elif info["state"] == "rejected":
            print(f"rejected: {info.get('reason')}", file=sys.stderr)
        elif info["state"] == "queued":
            print(f"queued for {args.agent} (waiting for harness)")
        else:
            print(f"{info['state']}: {info.get('reason') or info.get('reply') or ''}", file=sys.stderr)
        sys.exit(code)
    elif args.command == "resume":
        pairs = []
        if args.agent is not None:
            if args.text is None:
                sys.exit("not resumed: give a message text after the agent id (or use -m agent=text)")
            pairs.append((args.agent, sys.stdin.read() if args.text == "-" else args.text))
        for item in args.message:
            if "=" not in item:
                sys.exit(f"not resumed: --message must be AGENT=TEXT (got {item!r})")
            who, body = item.split("=", 1)
            pairs.append((who.strip(), body))
        if not pairs:
            sys.exit("not resumed: give `<agent> <text>` or `-m agent=text`")
        try:
            client_ids, after_id = resume(args.id, pairs, sender=args.sender, add_budget=args.add_budget)
        except ValueError as bad:
            sys.exit(f"not resumed: {bad}")
        except PermissionError as walled:
            sys.exit(f"not resumed: can't write {walled.filename} (sandboxed?). Run the same command in a terminal.")
        if args.wait:
            if len(client_ids) == 1:
                code, info = wait_steer(args.id, client_ids[0], wait_reply=True, timeout=args.timeout, after_id=after_id)
                if args.json:
                    print(json.dumps(info, indent=2))
                elif info["state"] == "replied":
                    print(f"[{info['msg']}] {info['agent']} (resumed):")
                    if info["reply"]:
                        print(info["reply"])
                else:
                    print(f"{info['state']}: {info.get('reason') or info.get('reply') or ''}", file=sys.stderr)
                sys.exit(code)
            code, info = wait(args.id, args.timeout)
            print(json.dumps(info, indent=2) if args.json else show(info))
            sys.exit(code)
        print(args.id)
        url = supervisor_url()
        if url:
            print(f"follow it: {url}/#/run/{args.id}", file=sys.stderr)
        elif not supervisor():
            print("note: no supervisor came up (sandboxed?). Run `neural-swarm up` in a terminal.", file=sys.stderr)
        print(f"wait for it: neural-swarm wait {args.id}", file=sys.stderr)
    elif args.command == "post":
        text = sys.stdin.read() if args.text == "-" else args.text
        try:
            post_board(args.id, args.channel, text, thread_id=args.thread, sender=args.sender)
        except ValueError as bad:
            sys.exit(f"not posted: {bad}")
        print(f"posted to #{args.channel.lstrip('#')}")
    elif args.command == "board":
        try:
            data = read_board_posts(args.id, channel=args.channel, thread_id=args.thread)
        except ValueError as bad:
            sys.exit(str(bad))
        if args.json:
            print(json.dumps(data, indent=2))
        elif not data["channels"]:
            print("no message-board channels in this run")
        elif not data["posts"]:
            print("channels: " + ", ".join(f"#{c}" for c in data["channels"]) + " (no posts yet)")
        else:
            for p in data["posts"]:
                th = f" (re [#{p['thread_id']}])" if p["thread_id"] else ""
                print(f"[#{p['id']}] #{p['channel']}{th} {p['author']}: {p['text']}")
    elif args.command == "diff":
        try:
            out_diff = diff_run(args.id, agent=args.agent)
        except ValueError as bad:
            sys.exit(str(bad))
        if out_diff:
            print(out_diff, end="" if out_diff.endswith("\n") else "\n")
        else:
            print("no changes")
    elif args.command == "apply":
        try:
            res = apply_run(args.id, args.agent)
        except ValueError as bad:
            sys.exit(f"not applied: {bad}")
        if not res["applied"]:
            print(f"{args.agent}: nothing to apply")
        else:
            ch = res["changes"]
            print(f"applied {args.agent}: +{len(ch['added'])} ~{len(ch['modified'])} -{len(ch['deleted'])}")
            for mark, key in (("+", "added"), ("~", "modified"), ("-", "deleted")):
                for f in ch[key]:
                    print(f"  {mark} {f}")
    elif args.command == "clean":
        try:
            removed = clean_run(args.id)
        except ValueError as bad:
            sys.exit(str(bad))
        print(f"cleaned worktrees: {', '.join(removed)}" if removed else "no worktrees to clean")
    elif args.command == "ls":
        ls()
    elif args.command == "stop":
        stop(args.id)
    elif args.command == "run":
        asyncio.run(run_swarm(args.id))


if __name__ == "__main__":
    main()
