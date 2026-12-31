---
name: release-neural-swarms
description: >-
  Release checklist and runbook for publishing new versions of neural-swarms to
  GitHub Releases and PyPI. Use whenever shipping user-facing features, CLI or
  dashboard changes, or neural-swarm-god skill updates to main, before
  announcing a launch, or whenever asked to cut a release or check if PyPI is
  behind main.
---

# Release `neural-swarms` to PyPI & GitHub

## Why this cannot be skipped

`install.sh` and `INSTALL.md` run:

```sh
uv tool install --upgrade neural-swarms
```

They install from **PyPI first** and only fall back to `git+https://github.com/avbiswas/neural-swarms` if PyPI fails. Pushing to `main` deploys the GitHub Pages site (`docs/`), **not** PyPI. If you ship features or skill updates to `main` without cutting a GitHub Release, every user running the installer gets the old PyPI package.

**Rule:** Any time user-facing code in `neural_swarms/` (CLI, harness, web dashboard, or `neural_swarms/skill/neural-swarm-god/`) ships to `main`, check whether a new release is needed and cut it right away (or flag it explicitly before finishing).

## Release Checklist

### 1. Audit what is unreleased
```sh
jj status
gh release list --limit 5
git log "$(git describe --tags --abbrev=0 2>/dev/null || gh release list --limit 1 --json tagName -q '.[0].tagName')..main" --oneline
curl -fsSL https://pypi.org/pypi/neural-swarms/json | python3 -c "import sys,json; print('PyPI:', json.load(sys.stdin)['info']['version'])"
```

### 2. Run the full test suite
```sh
uv run --with pytest python -m pytest tests/ -q
```
All tests must pass before bumping or tagging.

### 3. Bump version & lockfile
1. Update `version = "X.Y.Z"` in `pyproject.toml`:
   - **Minor** (`0.X.0`) for new features (e.g. Message Board, Worktrees).
   - **Patch** (`0.X.Y`) for bug fixes, dashboard polish, or `neural-swarm-god` skill updates.
2. Sync `uv.lock`:
   ```sh
   uv lock
   ```
3. Optional local build check (clean up `dist/` afterwards so it isn't committed):
   ```sh
   uv build && rm -rf dist
   ```

### 4. Commit and push `main` (colocated `jj` + `git`)
Commit any pending feature work first, then commit the version bump (or include it cleanly), advance `main`, and push:
```sh
jj bookmark set main -r @-   # or -r @ if committing directly
jj git push --bookmark main
```
Verify `origin/main` matches `main`.

### 5. Create & publish the GitHub Release
Publishing a GitHub Release triggers `.github/workflows/publish.yml`, which runs `pytest` on Ubuntu and publishes to PyPI via trusted publishing (`id-token: write`).

```sh
gh release create "vX.Y.Z" \
  --target main \
  --title "vX.Y.Z" \
  --notes "<concise summary of user-facing changes>"
```

### 6. Verify PyPI is actually live
Do not assume the workflow succeeded—watch it until completion and verify PyPI serves the new version:

```sh
gh run list --workflow=publish.yml --limit 3
gh run watch <run-id> --exit-status
curl -fsSL https://pypi.org/pypi/neural-swarms/json | python3 -c "import sys,json; d=json.load(sys.stdin); print('PyPI:', d['info']['version'], 'releases:', list(d['releases'].keys()))"
```

### 7. Remind upgrading users
Existing users upgrade both the CLI and the bundled `neural-swarm-god` skill with:
```sh
uv tool install --upgrade neural-swarms && neural-swarm init
```
