"""What a swarm is, written down.

The neural-swarm-god agent writes control/swarm.yaml in this shape; the harness will read
it. Two parts:

  agents  who is in the swarm: how to start each one, its model, its budget
          and what it is told
  swarm   how they connect: folders they all share. Every agent can also
          message every other one (send_message); who may talk to whom
          comes later
"""

from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]  # also a folder name


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo is an error, never silently ignored


class AgentConfig(Strict):
    id: Name
    command: list[str] = Field(min_length=1)  # starts an ACP agent: [neuralcode, --acp]
    model: str
    budget_tokens: int = Field(gt=0)
    prompt: str | None = None  # what it is told first...
    prompt_file: str | None = None  # ...or a file holding it (relative to the yaml)

    @model_validator(mode="after")
    def one_prompt(self):
        if (self.prompt is None) == (self.prompt_file is None):
            raise ValueError("give exactly one of prompt or prompt_file")
        return self


class SwarmSettings(Strict):
    shared: list[Name] = []  # folders every agent can read and write: runs/<id>/shared/<name>/


class SwarmConfig(Strict):
    name: str
    goal: str  # the problem, in the user's words
    agents: list[AgentConfig] = Field(min_length=2)  # a swarm is more than one agent
    swarm: SwarmSettings = SwarmSettings()


class Caps(BaseModel):
    """Set by you when the harness starts. The neural-swarm-god agent can't raise them."""

    max_agents: int = 8
    max_total_tokens: int = 2_000_000


def load(path):
    """Read a swarm file. Raises pydantic.ValidationError if the shape is wrong."""
    return SwarmConfig.model_validate(yaml.safe_load(Path(path).read_text()) or {})
