# Sandboxes

neural-swarms runs Claude Code and Codex agents inside an OS sandbox, so they can only write the folders their policies allow (plus their own home or login folder). neural-code agents bring their own sandbox and don't need anything from this page.

| OS | sandbox | what to install |
|---|---|---|
| macOS | `sandbox-exec` | nothing: it's built in |
| Linux | bubblewrap (`bwrap`) | the `bubblewrap` package, see below |
| Windows (WSL2) | bubblewrap | WSL2 is Linux: install it as on Linux |
| Windows (native) | none | there is no sandbox for native Windows; use WSL2 if you want one |

Without a sandbox the agents still run, and `validate`, `launch` and the supervisor print a note starting with `no OS sandbox`. Then only the harness's permission check limits what Claude Code agents write, and Codex's own sandbox limits Codex agents. A shell command could still get past them.

## Check

```bash
bwrap --ro-bind / / --dev-bind /dev /dev --ro-bind /proc /proc --die-with-parent true && echo works
```

This is the same check the harness runs. If it prints `works`, Claude Code and Codex agents are sandboxed. `neural-swarm validate` prints no `no OS sandbox` note then.

## Install on Linux

With root or sudo:

```bash
sudo apt install bubblewrap      # Debian, Ubuntu
sudo dnf install bubblewrap      # Fedora, RHEL
sudo pacman -S bubblewrap        # Arch
apk add bubblewrap               # Alpine
```

### In a Docker image

Add it in the Dockerfile, so every container you start from the image has it:

```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap && rm -rf /var/lib/apt/lists/*
```

Then run the harness as a **non-root user** (`USER` in the Dockerfile). Under Docker's default settings bubblewrap works for a normal user but not for root. As root the check above fails, and agents run without a sandbox.

### Without root (Debian, Ubuntu)

When you can't use sudo, for example an agent running as a normal user in a container, download the package and unpack only the `bwrap` program:

```bash
A="-o Dir::State::Lists=/tmp/apt/lists -o Dir::Cache=/tmp/apt/cache -o Debug::NoLocking=1 -o APT::Sandbox::User=$(id -un)"
mkdir -p /tmp/apt/lists/partial /tmp/apt/cache/archives/partial && cd /tmp
apt-get $A update && apt-get $A download bubblewrap
dpkg -x bubblewrap_*.deb /tmp/bw && mkdir -p ~/.local/bin && cp /tmp/bw/usr/bin/bwrap ~/.local/bin/
```

`~/.local/bin` must be on your `PATH`. Then run the check above.

In a container, `~/.local/bin` is usually lost when the container is recreated. Either copy `bwrap` to a folder on a mounted volume that is on `PATH`, or run these commands again whenever the check fails. The Dockerfile line above is the durable fix.

## Choosing what happens without one

`NEURAL_SWARMS_SANDBOX`, in the environment where the harness runs:

| value | |
|---|---|
| `auto` (default) | use the OS sandbox if there is one; otherwise run the agents without one, with a note |
| `required` | refuse Claude Code and Codex agents when there is no sandbox: `validate` and `launch` fail and say what's missing |
| `off` | never sandbox them |

Set `required` on a machine where things should never run unsandboxed. A missing `bwrap` then stops the launch instead of running the swarm without a sandbox.
