#!/bin/sh
# One-line installer for neural-swarms:
#   curl -fsSL https://raw.githubusercontent.com/avbiswas/neural-swarms/main/install.sh | sh
set -eu

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -fsSL https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

echo "Installing neural-swarms..."
if ! uv tool install --upgrade neural-swarms 2>/dev/null; then
  uv tool install --upgrade git+https://github.com/avbiswas/neural-swarms
fi

echo "Initializing neural-swarms..."
neural-swarm init

cat <<'EOF'

Ready! Open Claude Code, Codex, Antigravity, or neural-code in any project and ask:
  "Use a neural-swarm with two Claude Code agents to add tests and review them."
EOF
