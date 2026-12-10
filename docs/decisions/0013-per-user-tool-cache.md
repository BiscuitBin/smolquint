# 0013: Per-user tool cache keyed by version and checksum

## Status

Accepted

## Context

`smolquint` downloads large standalone tool artifacts (starting with the ~98–135 MiB Quint binary from [decision 0011](0011-quint-java-apalache-toolchain.md), and later the Rust evaluator, Temurin 21 JRE, and Apalache). Downloading tools into the project directory or git worktree risks dirtying git status, bloats per-worktree checkouts, and redownloads identical artifacts for every repository and secondary worktree. Partial or tampered downloads must never become executable or usable.

## Decision

- Store downloaded tool artifacts in a per-user cache directory outside any project or worktree:
  1. `SMOLQUINT_CACHE_DIR` when set and non-empty (primarily for CI, live smoke tests, and isolated runs),
  2. `~/Library/Caches/smolquint` on macOS (`Darwin`),
  3. `$XDG_CACHE_HOME/smolquint` (when `XDG_CACHE_HOME` is an absolute path) or `~/.cache/smolquint` on Linux and other POSIX systems.
- Refuse any cache directory that resolves inside the project root (for example `SMOLQUINT_CACHE_DIR=.cache`) with `CacheLocationError`, preventing tools from ever being downloaded into a project or worktree.
- Normalize the resolved cache path so no interior `//` segments exist (avoiding the standalone Quint `TMPDIR`/path quirk in [decision 0011](0011-quint-java-apalache-toolchain.md)).
- Key every installed binary by tool name, version, platform (or `any` for platform-independent artifacts), and expected SHA-256 hex digest: `<cache_root>/tools/<tool>/<version>/<platform>/<sha256>/<tool>`.
- Download into a private `<cache_root>/staging/` temporary file on the same filesystem, hash it with `hashlib.file_digest(..., "sha256")`, delete the staging file on any download error or checksum mismatch without touching the target path, and only after a matching digest set executable permissions (`0755`) and atomically publish via `Path.replace`. If a download fails after a concurrent process has published a valid binary at the target path, reuse that valid binary instead of failing.
- Inspect existing cache entries without following symlinks (`os.lstat`, `O_RDONLY | O_NOFOLLOW`, `os.fchmod`). Treat symlinks, non-regular files, and digest mismatches as corrupt: remove the corrupt entry without `chmod`-ing through a symlink and recover by re-downloading and checksum-verifying before atomic publish.

## Consequences

- Multiple repositories and git worktrees share one verified copy of each pinned tool with zero project-tree pollution, even if a user accidentally sets `SMOLQUINT_CACHE_DIR=.cache`.
- Different `smolquint` releases using different tool versions or checksums coexist side by side in the cache without clobbering one another.
- A failed or tampered download leaves no usable or partial binary behind, a corrupted cache entry heals automatically on the next run, concurrent downloads do not falsely fail, and a second run reuses the cache completely offline.
- Re-hashing a cached 135 MiB binary adds roughly 0.1–0.2s per invocation in exchange for guaranteeing a corrupted cache entry is never executed and giving `smolquint doctor` the same integrity check.
