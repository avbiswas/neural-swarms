# Install neural-swarms

Instructions for a coding agent (Claude Code, Codex, Antigravity, Cursor, neural-code) asked to install `neural-swarms`.

## Steps

1. **Install the `neural-swarm` CLI** if `command -v neural-swarm` is missing:
   - Prefer `uv`:
     ```sh
     uv tool install --upgrade neural-swarms || uv tool install --upgrade git+https://github.com/avbiswas/neural-swarms
     ```
   - If `uv` is not installed, check for `pipx`:
     ```sh
     pipx install neural-swarms || pipx install git+https://github.com/avbiswas/neural-swarms
     ```
   - If neither `uv` nor `pipx` is installed, install `uv` first (`curl -fsSL https://astral.sh/uv/install.sh | sh`, then add `$HOME/.local/bin` to `PATH`) and run the `uv tool install` command above.
   - Verify `neural-swarm --help` succeeds.

2. **Initialize skills and providers:**
   ```sh
   neural-swarm init
   ```
   This installs the `neural-swarm-god` skill for Claude Code (`~/.claude/skills`) and agent CLIs (`~/.agents/skills`), and automatically configures any already-logged-in local CLIs (`claude`, `codex`, `agy`, `hermes`, `hermes-acp`).

3. **Linux sandbox check (Linux only):**
   If running on Linux and `command -v bwrap` is missing, let the user know they should install bubblewrap (`sudo apt install bubblewrap` or `sudo dnf install bubblewrap`) so Claude Code and Codex agents run inside an OS sandbox.

4. **Report what is ready:**
   - Check the provider list printed by `neural-swarm init` (or run `neural-swarm providers`).
   - **Never ask the user for API keys or handle API keys yourself.**
   - If at least one provider shows `✓`, tell the user which agents are ready and share an example prompt they can use right away:
     > "Use a neural-swarm with two Claude Code agents to review and improve this repo."
   - If no provider shows `✓`, ask the user to run `neural-swarm providers add <name>` (e.g. `claude`, `codex`, `agy`, `hermes`, `hermes-acp`, `neural-code`) in their own terminal.
