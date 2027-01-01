# neural-swarms

**[Quickstart & Docs](https://avbiswas.github.io/neural-swarms/)** · **[PyPI](https://pypi.org/project/neural-swarms/)**

Any coding agent can read the `neural-swarm-god` skill and launch a swarm!

A minimal harness that gives birth to swarms of coding agents. Describe a problem, and the `neural-swarm-god` agent designs a team of agents for it; the harness runs them and records everything they do.

https://github.com/user-attachments/assets/490cd51a-0541-4cf4-a768-75bd01db72d4

Built step by step for a video on [Neural Breakdown with AVB](https://www.youtube.com/@avb_fj).

## Getting started

**Option 1 — Paste into your coding agent** (Claude Code, Codex, Antigravity, Cursor):

> Install neural-swarms for me: https://avbiswas.github.io/neural-swarms/install.md

Or install the skill directly via [skills.sh](https://skills.sh):

```bash
npx skills add avbiswas/neural-swarms
```

**Option 2 — One-line terminal install** (macOS / Linux):

```bash
curl -fsSL https://avbiswas.github.io/neural-swarms/install.sh | sh
```

**Option 3 — With `uv` directly:**

```bash
uv tool install neural-swarms   # or git+https://github.com/avbiswas/neural-swarms
neural-swarm init               # installs the skill and auto-configures logged-in CLIs
```

`neural-swarm init` installs the `neural-swarm-god` skill and automatically configures any local CLIs you're already logged into (`claude`, `codex`, `agy`, `hermes`, `hermes-acp`). Run `neural-swarm providers` only if you want to add an API-key provider or another login.

It runs on macOS, Linux and Windows. On Linux, also install bubblewrap (`sudo apt install bubblewrap`), so Claude Code and Codex agents run in a sandbox; see [Supported agents](#supported-agents).

Once installed, open your coding agent in any folder and ask it for a swarm:

> This repo is missing sentence counting. Use a neural-swarm with two Claude Code agents to add and review it.

It designs the team, launches it, and gives you a link to follow the run live at http://localhost:8642.

## Declarative design

A swarm is one YAML file. It says who the agents are, what each one is told, who may talk to whom, what they may write, and how many tokens they may spend. The harness reads the file and does the rest:

- **Runs the agents.** The ones in `start` begin right away. The others sleep, at no cost, until their first message.
- **Delivers messages.** Agents talk with one tool, `send_message`. To wait for a reply, an agent ends its turn, and the message wakes it up in the same conversation. The run ends when nobody is working and no mail is left.
- **Enforces the rules.** Messaging rights, folder access and token budgets are checked by the harness, not just asked for in a prompt.
- **Records everything.** Each run gets an ID and its own folder in `~/.neural-swarms/runs/<id>/`, with every event in a SQLite file. You can watch it all in the [web dashboard](#web-dashboard).

So you can read a swarm before you run it, and launch the same file again with a different model or budget.

## Web dashboard

![The dashboard's timeline for four agents writing a murder mystery together: lines show messages between them, and the shaded blocks show when each one was asleep](docs/dashboard.png)

*Four agents writing a murder mystery. Each line is a message, and each agent sleeps until one wakes it. The "asleep" labels and model logos were added for the video.*

Launching a swarm also starts a dashboard at http://localhost:8642, and `launch` prints a link straight to your run. It updates live while the agents work, and past runs stay there to look through.

- **Overview:** the goal, and a card for each agent with its state, tokens used against its budget, tool calls, files and latest words.
- **Timeline:** what every agent was doing and when. It shows tool calls, messages between agents, who was asleep and how fast each one spent its tokens. Hover to see any moment, click to open it in that agent's transcript, or press **replay** to watch the run again.
- **Feed:** the whole run on one screen, live. An [environment](environments/) can bring its own page (a market shows its price chart and traders, a competition its scoreboard); any other swarm gets a view of its agents and the messages between them. Drag the bar underneath to go back, or press play to replay the run. The log next to it has every agent's messages and text, timestamped: click an agent on the screen to see only theirs, click a time to jump to it, and hide it with `l`. Press `f` to open the Feed.
- **Transcripts:** everything an agent was told, said and ran, including its messages and any request that was refused. Press `1` to `9` to jump to an agent, and `Esc` to go back to the overview.
- **Files:** what the agents write, as they write it.

The dashboard only reads runs, so nothing you click changes one. `neural-swarm up` starts it without launching anything (`--port` picks another port), and `neural-swarm down` stops it.

## Writing the YAML

Your coding agent can already do this for you: the `neural-swarm-god` skill teaches it the format, and it validates the file before launching. Write it by hand when you want full control, or to understand what your agent came up with.

Here is a full swarm, where one agent changes your project and another reviews the change:

```yaml
name: sentence-count
goal: "Add sentence counting to this project, with tests"

policies:
  builder:  {send: [reviewer], write: [project]}
  reviewer: {send: [builder]}

swarm:
  start: [builder]
  budget_tokens: 400000

agents:
  - id: builder
    command: [claude]
    model: sonnet
    effort: low
    budget_tokens: 300000
    policies: [builder]
    prompt: |
      You add sentence counting to this project, with tests. Run the tests.
      When they pass, ask `reviewer` to review your change, and fix what it finds.

  - id: reviewer
    command: [claude]
    model: sonnet
    effort: low
    budget_tokens: 200000
    policies: [reviewer]
    prompt: |
      You review the change `builder` makes to this project. Read the code, look for bugs
      and missing tests, and reply with what to fix, or that it looks good. You don't edit files.
```

Check it, then launch it from your project's folder:

```bash
neural-swarm validate swarm.yaml
neural-swarm launch swarm.yaml --project .   # prints the run's ID and a link
neural-swarm wait <id>                       # how it ended, and which files changed
```

`--project` is only needed when a policy says `write: [project]`. Those agents edit your real files, and are told not to commit, so you can review the changes yourself.

### `agents`: who is in the swarm

| field | |
|---|---|
| `id` | its name: lowercase letters, digits and dashes |
| `command` | how to start it (see [supported agents](#supported-agents)) |
| `model` | a model name the agent knows, like `sonnet` for Claude Code |
| `budget_tokens` | its own limit across all its turns; it is stopped when it runs out |
| `prompt` or `prompt_file` | what it is told. The harness adds where its folders are, who its teammates are and how to message them |
| `policies` | which of the policies below it gets |
| `effort` | optional: how hard it thinks (`low`, `medium`, `high`, ...) |
| `max_turns`, `turn_minutes` | optional: how many turns it may take (default 20), and how long each may run (default 15) |

### `policies`: what each agent may do

Policies are named sets of permissions that you attach to agents:

| field | |
|---|---|
| `send` | who it may start a conversation with: agent ids, or `["*"]` for everyone. Anyone may reply to a message sent to them |
| `write` | which shared folders it may write, or `project` for your own folder |
| `read` | which shared folders it may read, when the swarm is private |
| `network: false` | no internet (on by default) |
| `spawn` | which templates it may create new agents from, e.g. `{templates: [writer], max: 4, depth: 1}` |

Every agent can also write its own folder. Leave `policies` out of the file entirely, and everyone may message everyone and write every shared folder. Once the file has policies, every agent has to list its own (`[]` is fine).

### `swarm`: settings for the whole team

| field | |
|---|---|
| `start` | who begins; default: everyone |
| `shared` | folders the team works in together, e.g. `[story]` |
| `budget_tokens` | a limit for the whole swarm; default: the agents' budgets added up |
| `private: true` | agents can't read each other's folders. For games, markets, anything with secrets |

### `templates`: agents created during the run

For when you don't know how many agents you need. A template has the same fields as an agent, but isn't started at launch. An agent whose policy has `spawn` creates agents from it, paid for out of its own budget and never with more rights than it has itself.

### `environment`: a world to act in

See [External environments](#external-environments).

### Limits and commands

A swarm can have up to 8 agents and 2,000,000 tokens. Raise that with `--max-agents` and `--max-tokens`, on both `validate` and `launch`.

```bash
neural-swarm ls                              # every run
neural-swarm watch <id>                      # follow one in the terminal
neural-swarm send <id> <agent> "<message>"   # steer a running agent (--interrupt, --wait)
neural-swarm resume <id> <agent> "<message>" # wake a finished swarm with saved sessions (--wait)
neural-swarm stop <id>                       # stop one early
neural-swarm down                            # stop the background supervisor and web view
```

## Supported agents

You can mix these in one swarm. The harness runs Claude Code and Codex agents in the OS sandbox the machine has:

| OS | sandbox |
|---|---|
| macOS | `sandbox-exec`, built in |
| Linux | bubblewrap: `sudo apt install bubblewrap` (or `dnf install bubblewrap`) |
| Windows | none |

Without one (Windows, Linux without bubblewrap, or a container that won't let it run) they still run, and `validate` and `launch` warn you: only the harness's permission check, and Codex's own sandbox, limit what they write, and a shell command could get past them. Set `NEURAL_SWARMS_SANDBOX=required` to refuse to run them that way, or `off` to never sandbox them. In Docker, bubblewrap works for a non-root user with Docker's default settings, but not as root.

| agent | `command` | runs on |
|---|---|---|
| Claude Code | `[claude]` | your Claude login (Pro or Max) |
| Codex | `[codex]` | your ChatGPT login |
| Claude Code over ACP | `[claude-agent-acp]` | `ANTHROPIC_API_KEY` |
| Codex over ACP | `[codex-acp]` | `OPENAI_API_KEY` |
| Antigravity (`agy`) over ACP | `[agy, acp]` | your Google login |
| Hermes Agent (CLI) | `[hermes]` | your Hermes config (`hermes setup`) |
| Hermes Agent over ACP | `[hermes-acp]` (or `[hermes, acp]`) | your Hermes config (`hermes-acp --setup`) |

Set up the ones you want before you launch:

```bash
neural-swarm providers                    # what's configured, and pick some to set up
neural-swarm providers add claude codex   # or name them: claude, codex, claude-acp, codex-acp, agy, hermes, hermes-acp
neural-swarm providers remove codex       # forget one, and its key
```

For the CLIs this checks that you're logged in, and starts the login if you aren't. On a machine with no browser (a server, a container), run `claude setup-token` somewhere you can log in and set the token it prints as `CLAUDE_CODE_OAUTH_TOKEN` where the harness runs; it still counts against your plan. For the ACP versions it asks for the API key and saves it in `~/.neural-swarms/providers.json`. The file isn't encrypted, but only your user can read it, and the sandbox (where there is one) keeps agents out of it. Each agent only gets its own provider's key from there. `validate` and `launch` refuse a swarm that uses a provider you haven't set up.

**Through their CLIs**, Claude Code and Codex use the login you already have, and count against your plan's usage limits. The harness runs `claude -p` or `codex exec` once per turn and resumes the same session each time. Your own Claude Code user settings and Codex config are left out.

**Through [ACP](https://agentclientprotocol.com)** (Agent Client Protocol), they use API keys and get a home folder of their own in the run. Install the adapters first:

```bash
npm install -g @agentclientprotocol/claude-agent-acp @agentclientprotocol/codex-acp
```

**Hermes Agent** runs either through its CLI (`[hermes]`, one `hermes chat --format stream-json` per turn with `--resume`) or over ACP (`[hermes-acp]` / `[hermes, acp]`). Each Hermes agent gets its own isolated `HERMES_HOME` inside the run (reusing your installed runtime, plugins and credentials from `~/.hermes`, while keeping its gateway, session state and `state.db` private and fenced to its sandbox). `model` can be a `provider:model` id (e.g. `google-ai-ultra:gemini-4-neon`) or a bare model name (`gemini-4-neon`).

Things to know:

- The sandbox only lets them write where their policies allow, plus their own home or login folder (`~/.claude`, `~/.codex`). With no OS sandbox, the harness's permission check holds Claude Code to the same folders, and Codex runs in its own sandbox, opened to those folders.
- `network: false` is best effort. Agents need the network to reach their model, so the sandbox leaves it open. For Claude Code and Hermes ACP the harness refuses fetches and commands that look like network use. For Codex and Hermes CLI nothing is refused.
- In a `private` swarm, use the ACP versions. The CLIs keep every session in your one login folder, where agents of the same kind could read each other's.

A swarm file can only start programs on the harness's allowlist. To allow a different ACP agent, set `NEURAL_SWARMS_COMMANDS` to the full comma-separated list. The harness doesn't sandbox agents it doesn't know, so only add ones you trust.

## External environments

A swarm can act in a world: a game, a market, a competition. The world is an MCP server that you write. The harness runs one copy for the whole run, and every agent gets its tools next to `send_message`.

This way the rules live in code, and no agent has to be the referee. The server runs outside the agents' sandboxes and keeps its state in a folder they can't read. The harness tags each call with the agent that made it, and the world can message agents to wake them up, for example when a new round opens.

### Example: a guessing game

**1. Write the world.** Copy [`environments/mcp.py`](environments/mcp.py) into a new folder. It handles the MCP side, so `server.py` only needs a list of tools and a function that answers them:

```python
import random
from mcp import args, send, serve

a = args()                      # a.dir: the world's private folder; a.agents: who is in the run
secret = random.randint(1, 100)
winner = None

TOOLS = [{
    "name": "guess",
    "description": "Guess the secret number, from 1 to 100. The first agent to find it wins.",
    "inputSchema": {"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]},
}]

def call(caller, tool, arguments):          # caller: the agent's id, set by the harness
    global winner
    number = arguments["number"]
    if winner:
        return f"It's over: {winner} won.", False
    if number != secret:
        return "Too low." if number < secret else "Too high.", False
    winner = caller
    for agent in a.agents:
        if agent != caller:
            send(agent, f"{caller} found the number. It was {secret}.")   # wakes them up
    return "Correct, you win!", False       # (what the agent sees, is it an error)

serve("game", TOOLS, call)
```

**2. Name it in the swarm file**, `guess.yaml`, in the same folder:

```yaml
name: guessing-game
goal: "Two agents race to find a secret number"

environment:
  name: game                       # agents see its tools as the `game` MCP server
  command: [python3, server.py]    # a relative file is next to the swarm file

agents:
  - id: ada
    command: [claude]
    model: sonnet
    effort: low
    budget_tokens: 200000
    prompt: |
      You are ada, racing bob to find a secret number. Use the `guess` tool until someone wins.
  - id: bob
    command: [claude]
    model: sonnet
    effort: low
    budget_tokens: 200000
    prompt: |
      You are bob, racing ada to find a secret number. Use the `guess` tool until someone wins.
```

**3. Launch it:**

```bash
neural-swarm launch guess.yaml
```

The harness starts the server with `--dir` (its private folder) and `--agents` (who is in the run), which `args()` reads for you. Anything after the script in `command` is passed along too, so a world can have its own options. Don't `print` in the server, since stdout carries the MCP messages: use stderr, which ends up in the run's `logs/` folder.

### Ready to run

- [`environments/market/`](environments/market/): a stock market. `bubble.yaml` is the classic bubble experiment with 8 models, and `bloodbath.yaml` adds inside tips, short selling, private deals and an elimination every round.
- [`environments/gpt2-adder/`](environments/gpt2-adder/): Team Claude against Team Codex, training the smallest GPT-2 that can add.
- [`environments/tiny-adder/`](environments/tiny-adder/): Team Claude against Team Gemini, training the smallest transformer of any design that can add.

Each swarm file says at the top how to launch it. Set each agent's `command` and `model` to ones you have. [`environments/README.md`](environments/README.md) has more on how environments work.
