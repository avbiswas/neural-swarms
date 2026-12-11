"""An agent's line to the swarm's environment: a tiny MCP server over stdio that relays.

The environment (a market, a game, any world) is one MCP server the harness runs for the
whole run, outside every sandbox, so its state stays out of the agents' reach. An agent's own
MCP servers run inside its sandbox, so it can't start that server itself: it gets this relay,
which passes each request on through files in the agent's own folder, the way mailbox.py
passes messages:

  python envlink.py --name market --dir runs/<id>/agents/<me>/.environment

A request goes into <dir>/out/<n>.json (written, then renamed); the harness hands it to the
environment, tagged with which agent's folder it came from, and writes the answer to
<dir>/in/<n>.json. Who is calling is the folder, never something the agent says.

Standard library only: MCP over stdio is JSON-RPC, one message per line.
"""

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

WAIT = 600  # seconds an answer may take before the call fails


def relay(folder, method, params):
    """One request to the environment -> (result, error)."""
    key = uuid.uuid4().hex
    (folder / "out").mkdir(parents=True, exist_ok=True)
    temp = folder / "out" / f".{key}.tmp"
    temp.write_text(json.dumps({"method": method, "params": params}))
    temp.rename(folder / "out" / f"{key}.json")
    answer, deadline = folder / "in" / f"{key}.json", time.time() + WAIT
    while time.time() < deadline:
        if answer.exists():
            reply = json.loads(answer.read_text())
            answer.unlink(missing_ok=True)
            return reply.get("result"), reply.get("error")
        time.sleep(0.05)
    return None, {"code": -32000, "message": "the environment didn't answer in time"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--dir", required=True, type=Path)
    args = parser.parse_args()
    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        if "id" not in message:
            continue  # a notification: nothing to answer
        method, params = message.get("method"), message.get("params") or {}
        result, error = None, None
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": args.name, "version": "0.1"}}
        elif method == "ping":
            result = {}
        elif method in ("tools/list", "tools/call"):
            result, error = relay(args.dir, method, params)
        else:
            error = {"code": -32601, "message": f"unknown method {method}"}
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        reply |= {"error": error} if error else {"result": result}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
