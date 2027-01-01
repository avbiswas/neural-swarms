"""Where everything lives: one folder per user, never inside your projects.

~/.neural-swarms/ (or $NEURAL_SWARMS_HOME):
  runs/<id>/            one folder per run: agents' folders, shared folders, events.db
  requests/             launch requests waiting for the supervisor
  providers.json        the agents you set up and their API keys (see providers.py)
  supervisor.alive      the supervisor's heartbeat: {"pid", "url"}
  supervisor.log        what it printed
"""

import os
from pathlib import Path

HOME = Path(os.environ.get("NEURAL_SWARMS_HOME", "~/.neural-swarms")).expanduser()
RUNS = HOME / "runs"
REQUESTS = HOME / "requests"
HEARTBEAT = HOME / "supervisor.alive"
LOCK = HOME / "supervisor.lock"
LOG = HOME / "supervisor.log"

# The agent programs a swarm file may start (by name). Yours to widen; the swarm file can't.
COMMANDS = [c.strip() for c in os.environ.get("NEURAL_SWARMS_COMMANDS", "neuralcode,claude-agent-acp,codex-acp,claude,codex,agy,hermes,hermes-acp").split(",") if c.strip()]
