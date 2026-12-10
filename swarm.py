"""The swarm harness: launch a swarm, get an ID, follow it.

  uv run swarm.py up                       the supervisor + web view at http://localhost:8642 (run it once, in a terminal)
  uv run swarm.py launch control/swarm.yaml   validate, ask the supervisor to start it, print its ID
  uv run swarm.py watch <id>               stream what every agent is doing
  uv run swarm.py ls                       every run and how it's doing
  uv run swarm.py stop <id>                stop a run

If you are an agent: run `launch` and hand the user the ID. Never start the
supervisor (`up`) yourself; the user runs it in their own terminal. `launch`
starts no processes - it only writes a request file and returns.

Why a supervisor? The neural-swarm-god agent runs `launch` from inside its own sandbox (no
network, writes only in the repo), and child processes inherit a sandbox. So
`launch` only drops a request in control/requests/, and the supervisor - which
you started, outside any sandbox - starts the harness for it.

Everything a run does lands in runs/<id>/events.db. The harness is the only
writer; every view (watch now, tmux and the web later) just reads it.

Also usable from Python:  from swarm import launch;  run_id = launch("control/swarm.yaml")
"""

import argparse
import asyncio
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from config import Caps, load
from validate import validate

ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "runs"
REQUESTS = ROOT / "control" / "requests"
HEARTBEAT = ROOT / "control" / "supervisor.alive"


# ---------------------------------------------------------------- the log

def open_db(run_id):
    db = sqlite3.connect(RUNS / run_id / "events.db", isolation_level=None)  # autocommit
    db.execute("pragma journal_mode=wal")  # readers never block the writer
    db.execute("""create table if not exists events (
        id integer primary key, ts real, agent text, type text, data text)""")
    return db


def log(db, agent, type_, **data):
    db.execute("insert into events (ts, agent, type, data) values (?, ?, ?, ?)",
               (time.time(), agent, type_, json.dumps(data)))


# ---------------------------------------------------------------- launch

def launch(path, caps=None):
    """Validate a swarm file, ask the supervisor to start it, return its ID."""
    path = Path(path)
    caps = caps or Caps()
    config = load(path)
    problems = validate(config, caps, base=path.parent)
    if problems:
        raise ValueError("\n".join(problems))

    run_id = f"{config.name}-{secrets.token_hex(2)}"
    run = RUNS / run_id
    run.mkdir(parents=True)

    shared = [run / "shared" / name for name in config.swarm.shared]
    for folder in shared:
        folder.mkdir(parents=True)

    # Freeze what was launched: prompt files are read now, so later edits to
    # control/ can't change a run that already started. Every prompt also gets
    # told where things are - paths only exist once the run does.
    frozen = config.model_dump()
    for agent, spec in zip(config.agents, frozen["agents"]):
        if agent.prompt_file:
            spec["prompt"] = (path.parent / agent.prompt_file).read_text()
            spec["prompt_file"] = None
        spec["prompt"] = spec["prompt"].rstrip() + "\n\n" + where_things_are(config, run, agent.id)
        (run / "agents" / agent.id).mkdir(parents=True)
        if Path(agent.command[0]).name == "neuralcode":
            # neural-code may write only inside its own folder; this lets it write the
            # shared ones too (its permission check and its OS sandbox both read it).
            # The file lives outside the agent's folder, so the agent can't edit it.
            folders = [str(f) for f in shared]
            settings = run / "settings" / f"{agent.id}.json"
            settings.parent.mkdir(exist_ok=True)
            settings.write_text(json.dumps(
                {"permissions": {"write_paths": folders}, "sandbox": {"write_paths": folders}}, indent=2))
            spec["command"] = [*agent.command, "--settings", str(settings)]
    (run / "swarm.json").write_text(json.dumps(frozen, indent=2))

    REQUESTS.mkdir(parents=True, exist_ok=True)
    (REQUESTS / f"{run_id}.json").write_text(json.dumps({"id": run_id}))
    return run_id


def where_things_are(config, run, me):
    """The part of every prompt the harness writes: whose folder is where."""
    lines = ["## Where things are (added by the harness)", "",
             f"You are `{me}`. Your folder is {run / 'agents' / me}/ - your working directory. Keep your own work there.",
             "", "Your teammates, all working at the same time as you. You can read their folders, not write in them:"]
    lines += [f"- `{a.id}`: {run / 'agents' / a.id}/" for a in config.agents if a.id != me]
    if config.swarm.shared:
        lines += ["", "Shared folders - every agent can read and write them:"]
        lines += [f"- {run / 'shared' / name}/" for name in config.swarm.shared]
    lines += ["", "Everyone started when you did, so a teammate's file may not exist yet."]
    return "\n".join(lines)


def supervisor_url():
    """The web view's address if a supervisor is up, else None."""
    if HEARTBEAT.exists() and time.time() - HEARTBEAT.stat().st_mtime < 5:
        return HEARTBEAT.read_text().strip() or None
    return None


# ---------------------------------------------------------------- the supervisor

def up(port=8642):
    """Start the web view, then a harness for every launch request. Ctrl-C to quit (runs keep going)."""
    import web

    REQUESTS.mkdir(parents=True, exist_ok=True)
    url = web.serve(port)
    print(f"supervisor up · {url} · watching {REQUESTS.relative_to(ROOT)}/ · ctrl-c to quit", flush=True)
    running = {}
    while True:
        HEARTBEAT.write_text(url)  # "I'm alive", and where to look
        for request in sorted(REQUESTS.glob("*.json")):
            try:
                run_id = json.loads(request.read_text())["id"]
                request.unlink()
            except FileNotFoundError:
                continue  # another supervisor took it
            out = open(RUNS / run_id / "harness.log", "w")  # noqa: SIM115 - the harness keeps it
            running[run_id] = subprocess.Popen(
                [sys.executable, __file__, "run", run_id],
                stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                start_new_session=True,  # its own process group: ctrl-c here doesn't kill it
            )
            print(f"▶ started {run_id}    {url}/#/run/{run_id}", flush=True)
        for run_id, process in list(running.items()):
            if process.poll() is not None:
                print(f"■ finished {run_id}", flush=True)
                del running[run_id]
        time.sleep(0.5)


# ---------------------------------------------------------------- the harness

class Agent:
    """One ACP agent over stdio: JSON-RPC, one message per line, both directions."""

    def __init__(self, spec, run, db):
        self.spec, self.id, self.db = spec, spec["id"], db
        self.cwd = run / "agents" / self.id
        self.cwd.mkdir(parents=True, exist_ok=True)
        (run / "logs").mkdir(exist_ok=True)
        self.stderr = open(run / "logs" / f"{self.id}.stderr", "w")  # noqa: SIM115 - the agent's own complaints
        self.pending = {}  # request id -> future
        self.next_id = 0
        self.line = ""  # text that hasn't reached a newline yet

    async def start(self):
        command = [arg.replace("{model}", self.spec["model"]) for arg in self.spec["command"]]
        self.proc = await asyncio.create_subprocess_exec(
            *command, cwd=self.cwd,
            env={**os.environ, "MODEL": self.spec["model"]},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
            limit=16 * 1024 * 1024,  # one JSON message per line, and tool output can be big
        )
        self.reader = asyncio.create_task(self.read())

    def send(self, message):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())

    async def request(self, method, params):
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        self.send({"id": self.next_id, "method": method, "params": params})
        return await future

    async def read(self):
        async for raw in self.proc.stdout:
            message = json.loads(raw)
            if "method" not in message:  # an answer to one of our requests
                future = self.pending.pop(message["id"])
                if "error" in message:
                    future.set_exception(RuntimeError(message["error"].get("message")))
                else:
                    future.set_result(message["result"])
            elif message["method"] == "session/update":
                self.on_update(message["params"]["update"])
            elif message["method"] == "session/request_permission":
                # Permissions get their own stage. Until then: no, and write it down.
                self.flush()
                log(self.db, self.id, "permission", title=message["params"]["toolCall"].get("title"),
                    decision="deny")
                self.send({"id": message["id"], "result": {
                    "outcome": {"outcome": "selected", "optionId": "reject_once"}}})
        for future in self.pending.values():  # the agent died mid-request
            future.set_exception(RuntimeError("agent exited"))

    def on_update(self, update):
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
        elif kind == "usage_update":
            meta = update.get("_meta", {}).get("neuralcode", {})
            log(self.db, self.id, "usage", used=update.get("used"), session=meta.get("session_usage"))

    def flush(self):
        if self.line.strip():
            log(self.db, self.id, "text", text=self.line)
        self.line = ""

    async def run(self):
        log(self.db, self.id, "agent_start", model=self.spec["model"], command=self.spec["command"])
        try:
            await self.start()
            await self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            session = await self.request("session/new", {"cwd": str(self.cwd), "mcpServers": []})
            result = await self.request("session/prompt", {
                "sessionId": session["sessionId"],
                "prompt": [{"type": "text", "text": self.spec["prompt"]}],
            })
            self.flush()
            usage = result.get("usage") or {}
            log(self.db, self.id, "agent_done", stop=result.get("stopReason"),
                tokens=usage.get("totalTokens"))
        except Exception as failure:  # noqa: BLE001 - one broken agent doesn't end the swarm
            self.flush()
            log(self.db, self.id, "agent_error", error=f"{type(failure).__name__}: {failure}")
        finally:
            if getattr(self, "proc", None) and self.proc.returncode is None:
                self.proc.stdin.close()
                try:
                    await asyncio.wait_for(self.proc.wait(), 5)
                except TimeoutError:
                    self.proc.kill()


async def run_swarm(run_id):
    run = RUNS / run_id
    swarm = json.loads((run / "swarm.json").read_text())
    db = open_db(run_id)
    (run / "harness.pid").write_text(str(os.getpid()))
    log(db, None, "run_start", name=swarm["name"], goal=swarm["goal"],
        agents=[a["id"] for a in swarm["agents"]])

    agents = [Agent(spec, run, db) for spec in swarm["agents"]]
    tasks = [asyncio.create_task(agent.run()) for agent in agents]
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, lambda: [t.cancel() for t in tasks])
    results = await asyncio.gather(*tasks, return_exceptions=True)

    stopped = any(isinstance(r, asyncio.CancelledError) for r in results)
    for agent in agents:  # anything still alive after a stop
        if getattr(agent, "proc", None) and agent.proc.returncode is None:
            agent.proc.kill()
    log(db, None, "run_done", stopped=stopped)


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
        print("waiting for the supervisor to start it (is `uv run swarm.py up` running?)")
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
            if type_ == "run_done":
                return
        time.sleep(0.3)


def describe(type_, data):
    """One event as text for a terminal. None: not worth a line."""
    if type_ == "run_start":
        return f"{data['name']}: {len(data['agents'])} agents · {data['goal']}"
    if type_ == "agent_start":
        return f"\033[2mstarted · {data['model']}\033[0m"
    if type_ == "text":
        return data["text"]
    if type_ == "tool_call":
        return f"\033[2m→ {data['title']}\033[0m"
    if type_ == "tool_result" and data["status"] == "failed":
        return f"\033[31m✗ {data['output'].splitlines()[0] if data['output'] else 'failed'}\033[0m"
    if type_ == "permission":
        return f"\033[33m? {data['title']} → {data['decision']}\033[0m"
    if type_ == "agent_done":
        return f"\033[1mdone ({data['stop']}) · {data['tokens'] or 0:,} tokens\033[0m"
    if type_ == "agent_error":
        return f"\033[31merror: {data['error']}\033[0m"
    if type_ == "run_done":
        return "stopped" if data["stopped"] else "all agents finished"
    return None


def status(run_id):
    path = RUNS / run_id / "events.db"
    if not path.exists():
        return "waiting"
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    types = [t for (t,) in db.execute("select type from events")]
    if "run_done" in types:
        return "finished"
    done = types.count("agent_done") + types.count("agent_error")
    return f"running ({done}/{types.count('agent_start')} agents done)"


def ls():
    for run in sorted(RUNS.glob("*/"), key=lambda p: p.stat().st_mtime):
        print(f"{run.name:40} {status(run.name)}")


def stop(run_id):
    pid = RUNS / run_id / "harness.pid"
    if not pid.exists():
        sys.exit(f"{run_id} isn't running")
    os.kill(int(pid.read_text()), signal.SIGTERM)
    print(f"stopping {run_id}")


# ---------------------------------------------------------------- the CLI

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("up").add_argument("--port", type=int, default=8642)
    p = commands.add_parser("launch")
    p.add_argument("file")
    p.add_argument("--max-agents", type=int, default=Caps().max_agents)
    p.add_argument("--max-tokens", type=int, default=Caps().max_total_tokens)
    p = commands.add_parser("watch")
    p.add_argument("id")
    p.add_argument("--agent", help="only this agent")
    commands.add_parser("ls")
    commands.add_parser("stop").add_argument("id")
    commands.add_parser("run").add_argument("id")  # what the supervisor starts
    args = parser.parse_args()

    if args.command == "up":
        try:
            up(args.port)
        except KeyboardInterrupt:
            print("\nsupervisor down (running swarms keep going)")
    elif args.command == "launch":
        try:
            run_id = launch(args.file, Caps(max_agents=args.max_agents, max_total_tokens=args.max_tokens))
        except (ValidationError, ValueError) as broken:
            sys.exit(f"not launched:\n{broken}")
        print(run_id)
        url = supervisor_url()
        if url:
            print(f"follow it: {url}/#/run/{run_id}", file=sys.stderr)
        else:
            print("note: no supervisor is running. Start one with `uv run swarm.py up`.", file=sys.stderr)
        print(f"or in the terminal: uv run swarm.py watch {run_id}", file=sys.stderr)
    elif args.command == "watch":
        try:
            watch(args.id, args.agent)
        except KeyboardInterrupt:
            pass
    elif args.command == "ls":
        ls()
    elif args.command == "stop":
        stop(args.id)
    elif args.command == "run":
        asyncio.run(run_swarm(args.id))


if __name__ == "__main__":
    main()
