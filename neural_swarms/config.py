"""What a swarm is, written down.

The neural-swarm-god agent writes swarm files in this shape; the harness will read
it. Three parts:

  agents    who is in the swarm: how to start each one, its model, its budget,
            what it is told, and which policies it has
  swarm     how they connect: folders they share, who starts at t=0, and the
            whole swarm's token budget
  policies  named permissions, attached to agents: who an agent may start a
            conversation with (send), which shared folders it may write, and
            which templates it may create new agents from (spawn)
  templates agents that don't exist at launch: an agent with a spawn grant
            creates them while the swarm runs (spawn_agent)

With no policies anywhere, every agent may message every other one and write
every shared folder. Once there are policies, every agent lists its own, and
gets only what they grant (plus its own folder, and replies to whoever
messaged it).
"""

from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]  # also a folder name
PROJECT = "project"  # the user's own folder, when launched with --project: a policy may grant `write: [project]`


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo is an error, never silently ignored


class AgentConfig(Strict):
    id: Name
    command: list[str] = Field(min_length=1)  # starts an ACP agent: [neuralcode, --acp]
    model: str
    budget_tokens: int = Field(gt=0)
    prompt: str | None = None  # what it is told first...
    prompt_file: str | None = None  # ...or a file holding it (relative to the yaml)
    policies: list[Name] | None = None  # names from the top-level policies
    effort: str | None = None  # how hard it thinks (low, medium, high, ...); for neural-code, OpenRouter's reasoning effort
    temperature: float | None = Field(None, ge=0, le=2)  # neural-code only: sampling temperature
    max_turns: int = Field(20, gt=0, le=200)  # its first turn plus every wake-up; a coordinator may need more
    turn_minutes: int = Field(15, gt=0, le=180)  # how long one turn may run before it's stopped

    @model_validator(mode="after")
    def one_prompt(self):
        if (self.prompt is None) == (self.prompt_file is None):
            raise ValueError("give exactly one of prompt or prompt_file")
        return self


class SwarmSettings(Strict):
    shared: list[Name] = []  # folders every agent can read (and write, unless policies say otherwise)
    channels: list[Name] = []  # shared message-board channels (e.g. [general, findings, bugs])
    worktrees: bool = False  # true: every agent with write: [project] gets its own isolated git worktree
    start: list[Name] | None = Field(None, min_length=1)  # who gets a prompt at t=0; default: everyone
    # Tokens the whole swarm may use. Default: the agents' budgets added up. Set it lower and
    # the agents share a pool: each still has its own limit, and all of them stop at this one.
    budget_tokens: int | None = Field(None, gt=0)
    # Agents can't read each other's folders, only their own and the shared folders their
    # policies name in read or write. For markets, games, anything with secrets.
    private: bool = False


class Spawn(Strict):
    templates: list[Name] = Field(min_length=1)  # which templates it may create agents from
    max: int = Field(4, gt=0)  # how many agents it may create, in the whole run
    depth: int = Field(1, gt=0)  # 1: its children can't spawn; 2: they can, but their children can't; ...


class Policy(Strict):
    send: list[str] = []  # agent ids it may start a conversation with, or "*" for everyone
    write: list[Name] = []  # shared folders it may write
    read: list[Name] = []  # shared folders it may read, when swarm.private is on (otherwise all)
    channels: list[str] = []  # message-board channels it may read and post to, or "*" for all
    subscribe: list[str] = []  # channels where every new post wakes this agent (implies access)
    worktree: bool = False  # isolated git worktree of --project (implies write: [project])
    spawn: Spawn | None = None  # may create agents from templates (spawn_agent)
    network: bool | None = None  # internet: on unless one of its policies says false


class Environment(Strict):
    """A world the agents act in: an MCP server the harness runs once for the whole run, outside
    every sandbox. Each agent gets its tools next to send_message; a call arrives tagged with who
    made it, so an agent can only act as itself. It keeps its state where no agent can read it,
    and it can message agents (that wakes them), as `name`."""
    name: Name  # its tools show up under this server name, and its messages come from it
    command: list[str] = Field(min_length=1)  # e.g. [python3, market.py]; a relative file is next to the yaml

    @field_validator("command", mode="before")
    @classmethod
    def words(cls, value):  # `--minutes, 30` in yaml is a number: it's a word on the command line
        return [str(v) if isinstance(v, int | float) and not isinstance(v, bool) else v for v in value] \
            if isinstance(value, list) else value


class SwarmConfig(Strict):
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]  # becomes part of the run's folder name
    goal: str  # the problem, in the user's words
    agents: list[AgentConfig] = Field(min_length=1)
    swarm: SwarmSettings = SwarmSettings()
    policies: dict[Name, Policy] | None = None
    templates: list[AgentConfig] = []  # created while the swarm runs, by agents with a spawn grant
    environment: Environment | None = None  # a world to act in, through MCP tools
    # How the run looks in the dashboard's Feed: one HTML page, drawn from the run's events and
    # the environment's state. Left out, the Feed uses its own (web/renderer.html).
    renderer: str | None = None  # the page itself...
    renderer_file: str | None = None  # ...or a file holding it (relative to the yaml)

    @model_validator(mode="after")
    def a_team(self):
        if len(self.agents) < 2 and not self.templates:  # a swarm is more than one agent
            raise ValueError("a swarm needs at least 2 agents, or 1 that creates others from templates")
        if self.environment and self.environment.name in {a.id for a in [*self.agents, *self.templates]}:
            raise ValueError(f"the environment and an agent are both called {self.environment.name}")
        if self.renderer is not None and self.renderer_file is not None:
            raise ValueError("give renderer or renderer_file, not both")
        return self


class Caps(BaseModel):
    """Set by you when the harness starts. The neural-swarm-god agent can't raise them."""

    max_agents: int = 8  # in the whole run, spawned agents included
    max_total_tokens: int = 2_000_000


def rights(config, policy_names):
    """What a list of policies grants, before expanding names:
    {"send": set of ids or "*", "write": set of folders, "spawn": {"templates", "max", "depth"} or None,
     "read": set of folders, "channels": set of channel names or "*", "subscribe": set or "*",
     "worktree": bool, "network": bool}."""
    send, write, read, channels, subscribe, spawn, worktree, network = set(), set(), set(), set(), set(), None, False, True
    for name in policy_names or []:
        policy = (config.policies or {}).get(name)
        if not policy:
            continue  # validate() reports it
        send |= set(policy.send)
        write |= set(policy.write)
        if policy.worktree:
            worktree = True
            write.add(PROJECT)
        read |= set(policy.read) | set(policy.write)
        subscribe |= set(policy.subscribe)
        channels |= set(policy.channels) | set(policy.subscribe)
        network = network and policy.network is not False
        if policy.spawn:
            spawn = spawn or {"templates": set(), "max": 0, "depth": 0}
            spawn["templates"] |= set(policy.spawn.templates)
            spawn["max"] = max(spawn["max"], policy.spawn.max)
            spawn["depth"] = max(spawn["depth"], policy.spawn.depth)
    return {"send": send, "write": write, "read": read, "channels": channels, "subscribe": subscribe,
            "worktree": worktree, "spawn": spawn, "network": network}


def expand(config, policy_names, me, ids):
    """rights() with names resolved against the agents that exist now (`*` = all of them)."""
    r = rights(config, policy_names)
    spawn = r["spawn"] and {**r["spawn"], "templates": sorted(r["spawn"]["templates"])}
    chs = [c for c in config.swarm.channels if "*" in r["channels"] or c in r["channels"]]
    subs = [c for c in config.swarm.channels if "*" in r["subscribe"] or c in r["subscribe"]]
    write = [f for f in [*config.swarm.shared, PROJECT] if f in r["write"]]
    wt = bool((r["worktree"] or config.swarm.worktrees) and PROJECT in write)
    return {"send": [i for i in ids if i != me and ("*" in r["send"] or i in r["send"])],
            "write": write, "spawn": spawn,
            "read": [f for f in config.swarm.shared if f in r["read"] or not config.swarm.private],
            "channels": chs, "subscribe": subs, "worktree": wt, "network": r["network"]}


def grants(config):
    """What each agent may actually do: {id: {"send": [ids], "write": [folders], "channels": [...], ...}}.

    The one place policies are expanded - the validator, the prompts, the
    sandbox settings and the post office all use this. Unknown names are
    skipped here; validate() reports them."""
    ids = [a.id for a in config.agents]
    if config.policies is None:  # no policies: everyone, everywhere, and nobody spawns
        return {i: {"send": [o for o in ids if o != i], "write": list(config.swarm.shared), "spawn": None,
                    "read": list(config.swarm.shared), "channels": list(config.swarm.channels), "subscribe": [],
                    "worktree": False, "network": True} for i in ids}
    return {a.id: expand(config, a.policies, a.id, ids) for a in config.agents}


def total_budget(config):
    """Tokens the whole swarm may use: swarm.budget_tokens, or every agent's budget added up."""
    return config.swarm.budget_tokens or sum(a.budget_tokens for a in config.agents)


def starters(config):
    return config.swarm.start or [a.id for a in config.agents]


def load(path, text=None):
    """Read a swarm file (or its text, e.g. from stdin). Raises pydantic.ValidationError if the shape is wrong."""
    return SwarmConfig.model_validate(yaml.safe_load(Path(path).read_text() if text is None else text) or {})
