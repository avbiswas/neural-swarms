"""What every environment needs to be one: a small MCP server over stdio. Standard library only.

An environment is a world agents act in: a market, a game, a competition. The swarm harness runs
it once for the whole run, outside every sandbox, and every agent gets its tools next to
send_message. You write the world; this file does the talking:

    from mcp import serve, send

    def call(caller, tool, args):          # caller: the agent's id, set by the harness, not the agent
        return "the text the agent sees", False   # (text, is_error)
                                                  # text may be a list of MCP content parts (e.g. an image)

    serve("market", TOOLS, call)           # TOOLS: MCP tool definitions (name, description, inputSchema)

On top of plain MCP the harness understands:
  send(to, text)       a message to an agent, from the world (it wakes them)
  show(state)          what the world looks like now, for people watching (agents never see it)
  stopped(agent)       a function you pass to serve: called when an agent stops for good

The harness starts it with --dir <its own folder in the run> --agents a,b,c (see args()).
"""
import argparse
import json
import sys
import threading
from pathlib import Path

LOCK = threading.Lock()  # a timer thread may send while the main loop answers


def out(message):
    with LOCK:
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def send(to, text):
    """Message an agent from the world. It wakes them, like a teammate's message."""
    out({"method": "swarm/send", "params": {"to": to, "text": text}})


def show(state):
    """Show the world to whoever is watching, like env.render(): any JSON. Call it whenever something
    changes. It goes in the run's log, where the swarm's renderer (its page in the dashboard's Feed)
    gets it live and in replays. Agents can't see it, so hidden things may be in it."""
    out({"method": "swarm/state", "params": {"state": state}})


def args(extra=None):
    """--dir (its folder, where no agent can read) and --agents, plus whatever extra adds."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--agents", required=True, type=lambda s: [a for a in s.split(",") if a])
    if extra:
        extra(parser)
    return parser.parse_args()


def serve(name, tools, call, stopped=None):
    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        method, params = message.get("method"), message.get("params") or {}
        if "id" not in message:  # a notification
            if method == "swarm/stopped" and stopped:
                stopped(params.get("agent"))
            continue
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": name, "version": "0.1"}}
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "tools/call":
            caller = (params.get("_meta") or {}).get("swarm/caller")
            tool = params.get("name")
            if not caller:
                text, failed = "No caller: this environment only runs inside a swarm.", True
            elif tool not in {t["name"] for t in tools}:
                text, failed = f"No tool called {tool}.", True
            else:
                try:
                    text, failed = call(caller, tool, params.get("arguments") or {})
                except Exception as error:  # noqa: BLE001 - a bug in the world must not kill the run
                    text, failed = f"The environment hit an error: {type(error).__name__}: {error}", True
            result = {"content": text if isinstance(text, list) else [{"type": "text", "text": text}], "isError": failed}
        elif method == "ping":
            result = {}
        else:
            out({"id": message["id"], "error": {"code": -32601, "message": f"unknown method {method}"}})
            continue
        out({"id": message["id"], "result": result})
