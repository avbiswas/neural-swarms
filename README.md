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

Agents may only run programs you allow: `neuralcode` by default (set `NEURAL_SWARMS_COMMANDS` to widen it).
