"""A fake ACP agent for tests: no model, no network, no credentials.

  python fake_acp_agent.py requests.json answers.json

On its first prompt it sends each params object in requests.json as a
session/request_permission, waits for the answer, and writes every answer to
answers.json (a list of the JSON-RPC results, in order). Then the turn ends.
"""

import json
import sys

requests, answers = json.load(open(sys.argv[1])), sys.argv[2]


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        send({"id": message["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"id": message["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        got = []
        for n, params in enumerate(requests):
            send({"id": 1000 + n, "method": "session/request_permission", "params": {"sessionId": "s1", **params}})
            got.append(json.loads(sys.stdin.readline())["result"])
        json.dump(got, open(answers, "w"))
        send({"id": message["id"], "result": {"stopReason": "end_turn"}})
