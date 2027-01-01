# Environments

An environment is a world a swarm acts in: a market, a game, a competition. It's an MCP server.
The harness runs one copy for the whole run, outside every sandbox, and every agent gets its tools
next to `send_message`. So the world's rules live in code, not in a referee agent's prompt: nobody
has to copy orders around, parse text, or be trusted to score fairly.

```yaml
environment:
  name: market                                       # its tools show up as the `market` MCP server
  command: [python3, server.py, --game, bloodbath]   # a relative file is next to the swarm file
```

What the harness adds to plain MCP:

- **Who's calling.** Every tool call arrives with `params._meta["swarm/caller"]` set to the agent
  that made it. The harness sets it from where the call came from, so an agent can only act as itself.
- **Hidden state.** The server runs outside the agents' sandboxes, in its own folder in the run
  (`--dir`), which no agent can read. Tips, sealed bids, the answer key: keep them there.
- **It can wake agents.** Printing `{"jsonrpc": "2.0", "method": "swarm/send", "params": {"to": ..., "text": ...}}`
  delivers a message from the world, which wakes the agent like a teammate's message would. That's
  how a round opens.
- **It hears when an agent stops for good** (`swarm/stopped`), so it never waits on someone who's gone.

- **It can be watched (optional).** `show(state)` is this world's `env.render()`: call it after every change, with
  any JSON. The state goes in the run's log (no agent sees it), and the swarm's **renderer** draws it in
  the dashboard's Feed, live and in replays. A renderer is one HTML page, named in the swarm file as
  `renderer_file: view.html` (or inline, as `renderer: |`). [How to write one](../neural_swarms/skill/neural-swarm-god/RENDERER.md).

[`mcp.py`](mcp.py) does all of that. An environment is the world plus a handful of lines:

```python
from mcp import args, send, serve, show

TOOLS = [{"name": "look", "description": "...", "inputSchema": {"type": "object", "properties": {}}}]

def call(caller, tool, arguments):
    show({"last": caller})              # for the people watching
    return f"hello {caller}", False     # (what the agent sees, is it an error)

a = args()                               # a.dir: its private folder; a.agents: who's in the run
serve("hello", TOOLS, call)
```

## The ones here

| | what | tools |
|---|---|---|
| [`market/`](market/) | one stock in rounds. `bubble.yaml`: the classic bubble experiment, 8 models. `bloodbath.yaml`: inside tips, short selling, private deals, an elimination every round, one survivor | `look`, `order` |
| [`gpt2-adder/`](gpt2-adder/) | two teams train the smallest GPT-2 that adds numbers up to 9999. The arena scores every entry itself and runs the clock | `submit`, `leaderboard` |
| [`tiny-adder/`](tiny-adder/) | the same challenge with the architecture open: teams bring their own tokenizer and transformer. The arena checks the code, scores it in a sandbox and runs the clock; a reviewer agent reads the best entries | `submit`, `leaderboard`, `read_entry`, `rule` |
| [`mural/`](mural/) | Astra, Opus and Neon paint the same topic, a panel and a colour each, and see their own work after every few strokes. No judge: you pick | `look`, `paint`, `undo`, `finish` |
| [`comic/`](comic/) | Astra, Opus and Neon write and draw one four-panel comic: pitches, a vote, a script, then every panel drawn by all three | `look`, `pitch`, `react`, `script`, `design`, `draw`, `erase`, `place`, `line`, `note`, `done` |
| [`ui-bakeoff/`](ui-bakeoff/) | Opus, Astra and Neon redesign the exact same 3-file offline music player in parallel using isolated git worktrees (`worktrees: true`), with live Playwright previews and a localhost Capture Studio | `preview` |

Each swarm file says at the top how to launch it.
