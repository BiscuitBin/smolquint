# Releasing smolquint

`smolquint` is published to PyPI from GitHub Actions ([.github/workflows/release.yml](../.github/workflows/release.yml)) using PyPI Trusted Publishing (OIDC) with no stored credentials. Only a version tag push on `main` can publish, and publishing waits for maintainer approval in the `release` environment.

## Versioning

- `smolquint` uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html) formatted as canonical public [PEP 440](https://peps.python.org/pep-0440/) versions (for example `0.0.1`, `0.1.0`, `0.2.0rc1`, `0.2.0.post1`). Local versions (`+...`) are rejected.
- `[project].version` in [pyproject.toml](../pyproject.toml) is the single source of truth for the package version (`smolquint.__version__` reads installed metadata). `uv.lock` also records the local package's version and must be refreshed with `uv lock --offline` whenever `[project].version` changes.
- Release tags use the form `v<version>` (for example `v0.0.1`). The release workflow rejects any tag that does not match `[project].version` or whose commit is not on `main`.

## One-time setup (before the first release)

Complete both configurations once before tagging `v0.0.1`. Do not trigger the `publish` job before the `release` environment exists, or GitHub will auto-create an unprotected environment.

### 1. PyPI Trusted Publisher

On PyPI, open **Account settings -> Publishing -> Add a new pending publisher** (`https://pypi.org/manage/account/publishing/`) and choose **GitHub** (after the first release publishes, PyPI converts the pending publisher into a project publisher automatically):

| Field | Value |
| --- | --- |
| PyPI Project Name | `smolquint` |
| Owner | `BiscuitBin` |
| Repository name | `smolquint` |
| Workflow name | `release.yml` |
| Environment name | `release` |

Enter `release.yml` as the bare filename (without `.github/workflows/`).

### 2. GitHub `release` environment

In `BiscuitBin/smolquint`, open **Settings -> Environments -> New environment** and configure:

| Setting | Value |
| --- | --- |
| Environment name | `release` |
| Deployment protection rules | Enable **Required reviewers** and add the maintainer(s) who approve releases |
| Deployment branches and tags | Choose **Selected branches and tags** and add a **Tag** rule matching `v[0-9]*.[0-9]*.[0-9]*` (leave branches empty so no branch can deploy) |

## Dry-run rehearsal (optional, recommended after workflow changes)

Run the `Release` workflow manually from `main`:

```sh
gh workflow run release.yml --ref main
```

A manual (`workflow_dispatch`) run executes `verify`, the full multi-platform `ci` matrix, and the cache-free `build` job (including `just wheel-smoke --dist-dir` and artifact upload), and skips `publish`. It never enters the `release` environment and never touches PyPI.

## Cutting a release

Replace `0.0.1` with the target version throughout.

### 1. Bump the version and update the changelog

From an up-to-date `main`, create a release branch:

```sh
git checkout main
git pull --ff-only
git checkout -b release/v0.0.1
```

1. Edit `[project].version` in [pyproject.toml](../pyproject.toml) to `"0.0.1"`.
2. Refresh `uv.lock` and `.venv` without changing third-party dependencies:

   ```sh
   uv lock --offline
   just sync
   ```

3. Update [CHANGELOG.md](../CHANGELOG.md):
   - Move the entries under `## [Unreleased]` into a new heading `## [0.0.1] - YYYY-MM-DD` (UTC date).
   - Keep an empty `## [Unreleased]` heading above it.
   - Add or update the link definitions at the bottom of `CHANGELOG.md`, for example:

     ```markdown
     [Unreleased]: https://github.com/BiscuitBin/smolquint/compare/v0.0.1...HEAD
     [0.0.1]: https://github.com/BiscuitBin/smolquint/releases/tag/v0.0.1
     ```

4. Run the full offline check suite and verify it passes cleanly:

   ```sh
   just check
   ```

### 2. Open and merge the pull request

1. Commit the release branch (`pyproject.toml`, `uv.lock`, `CHANGELOG.md`), push the branch, and open a pull request into `main`.
2. Wait for the required `check` job to turn green.
3. Merge the pull request into `main`.

### 3. Tag the merge commit on `main`

Update local `main`, create an annotated tag on the merge commit, and push only that single tag (avoid `git push --tags`, because GitHub drops tag events when more than three tags are pushed at once):

```sh
git checkout main
git pull --ff-only
git tag -a v0.0.1 -m "smolquint 0.0.1"
git push origin v0.0.1
```

### 4. Review and approve the publish deployment

Pushing `v0.0.1` starts the `Release` workflow:

1. `verify` confirms `v0.0.1` matches `[project].version` and points to a commit on `origin/main`.
2. `ci` runs the reusable CI workflow (`just check` on Linux Python 3.11 and 3.14, and macOS Python 3.14).
3. `build` builds the wheel and sdist once without restoring or saving Actions caches, verifies the exact filenames, runs `just wheel-smoke --dist-dir` on those files, logs their SHA-256 digests, and uploads them as the `dist` artifact.
4. `publish` pauses at the `release` environment waiting for a required reviewer.

Inspect the `verify`, `ci`, and `build` logs (including the SHA-256 digests), then approve the deployment in GitHub Actions. `publish` downloads the exact smoke-tested `dist` artifact and uploads it to PyPI with PEP 740 attestations.

### 5. Verify the published package

Test installing from PyPI in a fresh cache directory:

```sh
tmp_cache=$(mktemp -d)
UV_CACHE_DIR="$tmp_cache" uvx --from smolquint==0.0.1 smolquint --version
rm -rf "$tmp_cache"
```

Confirm the command prints `smolquint 0.0.1`, and check `https://pypi.org/project/smolquint/` to verify the README, links, and `Apache-2.0` license display cleanly.

## What to do when a release fails

Determine whether any distribution file reached PyPI before acting. You can check with:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' https://pypi.org/pypi/smolquint/0.0.1/json
```

`404` means version `0.0.1` is not on PyPI; `200` means at least one file for `0.0.1` is already published.

### Failure before approval (`verify`, `ci`, or `build` failed, or deployment rejected)

Nothing has reached PyPI.

- **Transient runner or network failure (no code fix needed):** Re-run the failed jobs in GitHub Actions without moving the tag.
- **Code, version, or tag mistake:** Delete the tag on GitHub and locally, land the fix through a normal pull request to `main`, and tag the fixed merge commit:

  ```sh
  git push origin --delete v0.0.1
  git tag -d v0.0.1
  ```

### Failure during `publish` before any file reached PyPI (`404` on PyPI)

Common causes are a mismatch in the PyPI Trusted Publisher fields, missing `release` environment rules, or a transient PyPI outage.

1. Confirm PyPI still returns `404` for the version.
2. Fix the Trusted Publisher or `release` environment settings (or wait for PyPI to recover).
3. Re-run the failed `publish` job in GitHub Actions and approve the deployment again. The workflow retains the smoke-tested `dist` artifact for 7 days, so no rebuild or re-tag is needed.

### Failure after a file reached PyPI (`200` on PyPI, partial upload, or broken release)

PyPI filenames are permanently immutable: even deleting a file or release on PyPI does not allow re-uploading the same version.

1. **Never delete, move, or reuse the git tag** once any file for that version has been published to PyPI.
2. If the published release is broken or incomplete and users should not install it by default, **yank** that version on PyPI (Manage -> Releases -> Options -> Yank).
3. Fix the problem in a pull request to `main`, bump `[project].version` to the next version (for example `0.0.2`, or `0.0.1.post1` for a packaging-only fix), refresh `uv.lock` with `uv lock --offline`, update [CHANGELOG.md](../CHANGELOG.md), merge to `main`, and tag and publish the new version.
