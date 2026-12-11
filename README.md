# neural-swarms


Any coding agent can read the `neural-swarm-god` skill and launch a swarm!

A minimal harness that gives birth to swarms of coding agents. Describe a problem, and the `neural-swarm-god` agent designs a team of agents for it; the harness runs them and records everything they do.

https://github.com/user-attachments/assets/490cd51a-0541-4cf4-a768-75bd01db72d4

> **Work in progress.** Being built step by step for a video on [Neural Breakdown with AVB](https://www.youtube.com/@avb_fj).

## What works so far

- **The `neural-swarm-god` skill** (`neural-swarm init` installs it for Claude Code and neural-code): describe a problem, get a validated swarm file with an agent per role, launch it, and get the result back. Works with any coding agent that reads skills.
- **Any ACP agent can join a swarm.** The first one is [neural-code](https://github.com/avbiswas/neural-code), a minimal coding agent built in an earlier video.
- **Agents message each other** with one tool, `send_message`. To wait, an agent ends its turn; a message wakes it up again, in the same conversation. A run ends when nobody is working and no mail is left.
- **Who starts, and who may talk to whom, is set in the yaml.** `swarm.start` names the agents that begin; the rest sleep until their first message. Named `policies` say whom each agent may message and which shared folders it may write; anyone may answer a message sent to it.
- **Swarms can work on your project.** Launched with `--project .`, agents whose policy says `write: [project]` edit your folder directly, like a coding agent you run there; everyone else can only read it. Nothing is committed for you, and `neural-swarm wait` lists every file that changed.
- **Agents only see what they should.** Each agent writes only its own folder and the shared folders its policy names. Nothing can read the harness's own files (the event log, other agents' transcripts, other runs). With `swarm.private: true`, agents can't read each other's folders either, only the shared folders their policy names in `read` or `write`: for markets, games, anything with secrets. Agents have internet access unless a policy says `network: false`.
- **Agents can act in a world.** A swarm's `environment` is an MCP server (a market, a game, a simulation) that the harness runs once for the whole run, outside every sandbox. Every agent gets its tools next to `send_message`, each call is tagged with who made it, and the world can message agents to wake them. Its state stays where no agent can read it, and no agent has to referee. See [`environments/`](environments/): a stock market (a calm bubble experiment, and BLOODBATH with inside tips and eliminations) and a GPT-2 training competition.
- **Token budgets are enforced**, per agent and for the whole swarm, with estimated cost from public model prices.
- **Launch returns an ID**, from any folder. The harness runs every agent and logs every event to SQLite (`~/.neural-swarms/runs/<id>/events.db`); `neural-swarm wait <id>` returns when it's done.
- **Live web view**: every run's agents, token budgets, transcripts and files as they're written, plus a timeline of tool calls, messages and who was asleep, with replay.

## Try it

```bash
uv tool install git+https://github.com/avbiswas/neural-swarms
neural-swarm init   # installs the neural-swarm-god skill for Claude Code and neural-code
```

Then open Claude Code (or neural-code) in any folder and ask it to use a swarm for something. Or by hand:

```bash
neural-swarm validate swarm.yaml   # check a swarm file (- reads it from stdin)
neural-swarm launch swarm.yaml     # prints the run's ID and a link to follow it
neural-swarm wait <id>             # returns when it's done, with what happened
neural-swarm watch <id>            # or follow it live in the terminal
neural-swarm ls                    # every run
neural-swarm stop <id>
```

The first launch starts a supervisor and the web view at http://localhost:8642 in the background (`neural-swarm down` stops it): every run, `#/run/<id>` goes straight to one (keys `1`–`9` jump to an agent, `Esc` back to the overview). Everything lives in `~/.neural-swarms`; nothing is written into your project.

Agents may only run programs you allow: `neuralcode`, `claude-agent-acp`, `codex-acp`, `claude` and `codex` by default (set `NEURAL_SWARMS_COMMANDS` to change it).

## Claude Code and Codex agents (macOS)

Claude Code and Codex can join a swarm through their ACP adapters. They have no sandbox of their own, so the harness runs each one under `sandbox-exec` and answers their "may I?" questions from the agent's policies. macOS only.

```bash
npm install -g @agentclientprotocol/claude-agent-acp @agentclientprotocol/codex-acp
export ANTHROPIC_API_KEY=...   # for claude-agent-acp
export OPENAI_API_KEY=...      # for codex-acp
```

```yaml
agents:
  - {id: builder, command: [claude-agent-acp], model: sonnet, effort: low, budget_tokens: 300000, prompt: ...}
  - {id: checker, command: [codex-acp], model: <a Codex model>, budget_tokens: 300000, prompt: ...}
```

- `neuralcode`, `claude-agent-acp`, `codex-acp`, `claude` and `codex` are allowed by default; `NEURAL_SWARMS_COMMANDS` (comma-separated) replaces that list.
- `model:` is one of the adapter's own models (Claude: `sonnet`, `opus`, `haiku`, ...), not an OpenRouter id, and `effort:` (`low` ... `max`) how hard it thinks. It is not checked at validate time: at startup the harness asks the adapter to use it, and the agent fails if the adapter has no such model.
- Keys come from the environment of the supervisor, which keeps the environment it started with: after changing a key, `neural-swarm down` and launch again. Your own `~/.claude` and `~/.codex` logins are deliberately not used, and keys are never written into a run.
- Budgets hold for them too: neither adapter reports tokens over ACP, so the harness reads them from the logs each one keeps in its home, every few seconds while it works. No $ estimate for them (their prices aren't OpenRouter's).
- Each agent gets its own home in `runs/<id>/homes/<agent>/` (config, caches, temp): nothing of yours leaks in, and nothing lands in your real home.
- The sandbox lets them read everything but write only their own folder and home, the shared folders their policy grants, and your project only with `write: [project]` (never `.git`).
- Edits, commands and fetches are approved by the harness from the policies: a write outside those folders is refused, and so is anything it doesn't recognise. "Always allow" is never chosen.
- **`network` is a tool policy here, not a kernel one.** The adapters must reach their model's API, so the sandbox leaves the network open whatever the policy says. With `network: false`, the harness refuses fetches and shell commands that look like network use (curl, git clone, pip install, URLs, ...). That is best-effort text matching: code an agent writes and runs can still open a connection. File writes are fenced by the kernel either way. (neural-code's `network: false` is kernel-enforced.)

## Claude Code on your subscription (macOS)

`command: [claude]` runs the `claude` CLI itself, unmodified, on the login you already use (Pro or Max): no API key, and usage counts against your plan's limits like any other Claude Code session you run.

```yaml
agents:
  - {id: builder, command: [claude], model: sonnet, effort: low, budget_tokens: 300000, prompt: ...}
```

- Each turn is one `claude -p` with stream-json in and out; the first starts the session, later turns resume it, so the agent remembers everything.
- Its permission questions go to the swarm's own MCP server (`--permission-prompt-tool`), which answers from the agent's policies, as for the ACP agents. Messaging teammates never needs asking.
- It runs under the same `sandbox-exec` fence, plus write access to your `~/.claude`, `~/.claude.json` and Claude's log cache, where your login and its sessions live. Your user-level settings, hooks and skills are left out (`--setting-sources project,local`).
- `ANTHROPIC_API_KEY` is removed from its environment: `claude -p` would otherwise bill the key instead of your plan.
- Budgets count every model call as it happens; the $ shown is what the API would have charged, not what your plan costs.

## Codex on your subscription (macOS)

`command: [codex]` runs the `codex` CLI on your ChatGPT login, the same way: each turn is one `codex exec --json`, later turns `exec resume` the thread. Its own sandbox can't nest inside ours, so it runs with none and the harness's `sandbox-exec` fence is the only one (writes: its grants and `~/.codex`). Your Codex config is ignored, and usage counts against your plan. Plans have usage limits, and a long competition can hit them: an agent that hits one stops.

## Environments

A swarm can act in a world: a market, a game, a competition. The world is an MCP server named in the swarm file, and the harness runs one copy for the whole run, outside every sandbox. Every agent gets its tools next to `send_message`. So the rules live in code instead of a referee agent's prompt: each call says which agent made it, the hidden state stays hidden, and the world can message agents when something happens (a round opens, time is up).

```yaml
environment:
  name: market
  command: [python3, server.py, --game, bloodbath]
```

[`environments/`](environments/) has the plumbing (`mcp.py`) and three to try: a calm stock market experiment, BLOODBATH (the same market with inside tips, short selling, private deals and an elimination every round), and a GPT-2 training contest between Team Claude and Team Codex.
