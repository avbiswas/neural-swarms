"""Per-agent isolated Git worktrees (detached HEAD, carrying uncommitted edits).

Each worktree-enabled agent gets its own working tree under `runs/<id>/worktrees/<agent>/`:
- Detached HEAD: zero temporary branches pollute the user's repo.
- Uncommitted edits (tracked modifications, staged changes, non-ignored untracked files,
  and deletions) are mirrored from `--project` into the worktree and snapshotted onto the
  detached HEAD so `diff` and `apply` capture *only* the agent's own changes.
- `.git` stays read-only inside the OS sandbox; only the harness runs git commands here.
"""

import os
import shutil
import subprocess
from pathlib import Path

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "neural-swarms",
    "GIT_AUTHOR_EMAIL": "swarm@local",
    "GIT_COMMITTER_NAME": "neural-swarms",
    "GIT_COMMITTER_EMAIL": "swarm@local",
}


def _git(cwd, *args, input_bytes=None, check=True, extra_env=None):
    env = {**os.environ, **(extra_env or {})}
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        capture_output=True,
        check=check,
        env=env,
    )


def check_git_repo(project):
    """Return None if `project` is a usable git repo with a valid HEAD, else an error message."""
    project = Path(project)
    if not shutil.which("git"):
        return "worktrees require `git`, which is not installed"
    r = _git(project, "rev-parse", "--is-inside-work-tree", check=False)
    if r.returncode != 0 or r.stdout.decode(errors="replace").strip() != "true":
        return f"--project {project}: worktrees require a git repository"
    h = _git(project, "rev-parse", "--verify", "HEAD", check=False)
    if h.returncode != 0:
        return f"--project {project}: git repository has no commits yet (HEAD does not exist)"
    return None


def _parse_porcelain_z(raw):
    """Parse `git status --porcelain=v1 -z` bytes into [(xy, rel_path, old_path_or_None)]."""
    tokens = raw.split(b"\x00")
    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        xy = tok[:2].decode("utf-8", "replace")
        path = tok[3:].decode("utf-8", "surrogateescape")
        old = None
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1
            if i < len(tokens):
                old = tokens[i].decode("utf-8", "surrogateescape")
        out.append((xy, path, old))
        i += 1
    return out


def _sync_dirty(project, wt_path):
    """Mirror uncommitted tracked/untracked edits and deletions from `project` into `wt_path`."""
    res = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", check=False)
    if res.returncode != 0 or not res.stdout:
        return False
    records = _parse_porcelain_z(res.stdout)
    if not records:
        return False
    changed = False
    for xy, rel, old in records:
        if old:
            old_dst = wt_path / old
            if old_dst.exists() or old_dst.is_symlink():
                old_dst.unlink()
                changed = True
        src = project / rel
        dst = wt_path / rel
        if not src.exists() and not src.is_symlink():
            if dst.exists() or dst.is_symlink():
                if dst.is_dir() and not dst.is_symlink():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
                changed = True
            continue
        if src.is_dir() and not src.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or dst.exists():
            dst.unlink()
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)
        changed = True
    return changed


def create_worktree(project, wt_path):
    """Create a detached worktree at `wt_path`, carrying any uncommitted edits from `project`."""
    project, wt_path = Path(project).resolve(), Path(wt_path).resolve()
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    r = _git(project, "worktree", "add", "--detach", str(wt_path), "HEAD", check=False)
    if r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip() or r.stdout.decode(errors="replace").strip()
        raise RuntimeError(f"git worktree add failed: {err}")
    carried = _sync_dirty(project, wt_path)
    if carried:
        _git(wt_path, "add", "-A", check=True)
        status = _git(wt_path, "status", "--porcelain", check=True).stdout.strip()
        if status:
            _git(wt_path, "commit", "--no-verify", "--no-gpg-sign", "-m",
                 "neural-swarms: base snapshot", extra_env=_GIT_ENV, check=True)
    sha = _git(wt_path, "rev-parse", "HEAD", check=True).stdout.decode().strip()
    return {"path": str(wt_path), "base_sha": sha, "carried_dirty": carried}


def worktree_changes(wt_path):
    """List added, modified, and deleted paths in `wt_path` relative to its base snapshot."""
    wt_path = Path(wt_path)
    if not wt_path.is_dir():
        return {"added": [], "modified": [], "deleted": []}
    res = _git(wt_path, "status", "--porcelain=v1", "-z", "--untracked-files=all", check=False)
    if res.returncode != 0:
        return {"added": [], "modified": [], "deleted": []}
    added, modified, deleted = [], [], []
    for xy, rel, old in _parse_porcelain_z(res.stdout):
        if old:
            deleted.append(old)
            added.append(rel)
        elif xy == "??" or "A" in xy:
            added.append(rel)
        elif "D" in xy:
            deleted.append(rel)
        else:
            modified.append(rel)
    return {"added": sorted(set(added)), "modified": sorted(set(modified)), "deleted": sorted(set(deleted))}


def worktree_diff(wt_path):
    """Unified git patch of all changes in `wt_path` (tracked + untracked new files)."""
    wt_path = Path(wt_path)
    if not wt_path.is_dir():
        return ""
    chunks = []
    tracked = _git(wt_path, "diff", "--binary", "HEAD", check=False)
    if tracked.returncode == 0 and tracked.stdout:
        chunks.append(tracked.stdout.decode("utf-8", "replace"))
    # Include untracked non-ignored files as standard /dev/null -> b/<rel> diffs
    untracked = _git(wt_path, "ls-files", "--others", "--exclude-standard", "-z", check=False)
    if untracked.returncode == 0 and untracked.stdout:
        for raw in untracked.stdout.split(b"\x00"):
            if not raw:
                continue
            rel = raw.decode("utf-8", "surrogateescape")
            d = _git(wt_path, "diff", "--binary", "--no-index", "--", "/dev/null", rel, check=False)
            if d.stdout:
                text = d.stdout.decode("utf-8", "replace")
                text = text.replace(f"diff --git a//dev/null b/{rel}", f"diff --git a/{rel} b/{rel}", 1)
                chunks.append(text)
    return "".join(chunks)


def apply_worktree(wt_path, project):
    """Apply `wt_path`'s changes cleanly onto `project` (atomic via `git apply --check`)."""
    wt_path, project = Path(wt_path), Path(project)
    if not wt_path.is_dir():
        raise ValueError(f"worktree directory does not exist: {wt_path}")
    changes = worktree_changes(wt_path)
    if not (changes["added"] or changes["modified"] or changes["deleted"]):
        return {"applied": False, "changes": changes}
    patch = worktree_diff(wt_path).encode("utf-8")
    chk = _git(project, "apply", "--check", "--whitespace=nowarn", input_bytes=patch, check=False)
    if chk.returncode != 0:
        err = chk.stderr.decode(errors="replace").strip() or "patch does not apply cleanly"
        raise ValueError(f"cannot apply cleanly to {project}:\n{err}")
    res = _git(project, "apply", "--whitespace=nowarn", input_bytes=patch, check=False)
    if res.returncode != 0:
        err = res.stderr.decode(errors="replace").strip() or "git apply failed"
        raise ValueError(f"git apply failed:\n{err}")
    return {"applied": True, "changes": changes}


def remove_worktree(project, wt_path):
    """Remove a detached worktree cleanly without leaving stale git metadata."""
    project, wt_path = Path(project), Path(wt_path)
    removed = False
    if wt_path.exists():
        r = _git(project, "worktree", "remove", "--force", str(wt_path), check=False)
        if r.returncode == 0:
            removed = True
        else:
            shutil.rmtree(wt_path, ignore_errors=True)
            removed = True
    _git(project, "worktree", "prune", check=False)
    return removed
