# 0031: Quint Studio in smolvm, and how specs get in and out

## Status

Accepted

## Context

Tickets 12 to 15 put Quint Studio in a smolvm VM and move specs between the repo and Studio. Pachinko had run Studio in a VM, but on older versions, and never checked whether Studio shows hand-written specs. This spike ran on 2026-12-31 on one Apple silicon Mac (macOS 26.4) with Studio 0.3.2, smolvm 1.40.14 and 1.47.0, and throwaway one-file projects. The maintainer signed in, and Studio's AI steps cost under $1.

Studio 0.3 keeps its specs in a store of its own, outside the repository. The `quint-specs/` folder with a tracked `quint.lock` is the layout of older versions.

## Decision

### Specs

- **Git is the source of truth.** Studio's state is a working copy. Every transfer is a command the user runs, never a side effect of `studio up`.
- **Never create `quint-specs/quint.lock` in a repo.** Studio 0.3.2's browser UI blocks a project that tracks an old-format one behind "Migrate this project to continue", though its MCP tools still work. `studio up` should refuse a project only when Git tracks an old-format `quint-specs/quint.lock` (`version = 1`), and say why. A tracked export in the new format (`formatVersion = 2`) does not block the UI, so do not refuse it, but Studio does not read it or the specs beside it either.
- **Studio to repo:** call the MCP tool `export_project` with a staging folder outside the repo, then copy only the `.qnt` files into the project's spec folder for the user to review and commit. Do not commit the exported `quint.lock`: it is a dump of Studio's internal database.
- **Repo to Studio:** export, swap in the repo's `.qnt` file, correct the lock, then `import_project`. The lock needs four corrections for that spec: its git blob hash (`specSnapshot`), its SHA-256 (`artifacts`), and its `observations` and `invariants` lists. This is the only route that kept a spec byte for byte: a file with its own module name and plain `val` properties went in untouched.
  - Only import, display and Studio's checker were tested. The lock's `records` still cite definitions of the replaced spec, and a `cache` entry still holds its text. Ticket 13 must test coverage, triage and remodelling before relying on them.
  - Keep the fresh export as a backup, because import replaces all of the project's Studio state.
  - Refuse any export whose `formatVersion` is not 2 or whose `databaseSchema` is not the one shipped with the pinned Studio.
  - The component must already be in Studio, so a new spec needs a scan first, but not a modelling run. If no component matches, say so.
  - A component Studio never modelled has no `specs` or `artifacts` entry. Both can be written by hand if every `specs` field is present: `component`, `specSnapshot`, `codeBasis`, `paths`, `main`, `observations`, `invariants`, `modelBasis`, `outstanding`, `kept`, `contractsCode`, `contractsBasis` and `contractsResignedFrom`. An `artifacts` entry has `path` and `hash`. Studio then checks the spec but marks the model `outdated`, so a later run may try to regenerate it.
  - Run the checker straight after the import (`run_stage` with stage `checker`, no AI calls). For a component Studio never modelled, the browser shows "This setup did not finish" and hides the spec until the checker has run once. We did not press "Continue setup" or "Update model", which may replace the spec.
- **Do not use `quint-loops … modeling <key> --adopt <file>`.** An AI agent edits the spec on the way in, and the command is skipped with exit 0 when Studio already has a current model. `--force` is refused there; the model has to be deleted first.

### Running Studio

- **Call the smolvm CLI, not the `smolmachines` SDK.** SDK 1.40.5 and 1.46.4 have no option for Rosetta or for blocking private networks, and would start processes outside `ProcessRunner` ([decision 0024](0024-structured-concurrency-on-anyio.md)). The CLI has both, plus `--json` listings and `--error-format json`.
- **Pin smolvm 1.47.0, not 1.40.x.** Both run Studio. 1.47.0 has a Developer ID signature and passes file modes through; on 1.40.14 a guest's `0644` file reaches the Mac as `0600`.
- **Pin Studio by its versioned URL and a SHA-256 we compute.** Upstream publishes no checksum. Only the long form works: `https://quint-studio-delivery.quint-studio.workers.dev/dl/stable/0.3.2/linux-x86_64-appimage/Quint%20Studio_0.3.2_amd64.AppImage`. The 0.3.2 x86_64 AppImage is `8589e20c76803375390fccbf7ff9c59ab81e2d307dd2004cf8a7906208a24a4e`.
- **Run it with `--rosetta` and a `linux/amd64` Debian image.** Extract the AppImage with `/mnt/rosetta/rosetta <AppImage> --appimage-extract`, because running it directly fails with `Exec format error`. Check for `/Library/Apple/usr/libexec/oah/RosettaLinux/rosetta` first: per its source, smolvm ignores `--rosetta` when host Rosetta is missing.
- **Install what the AppImage leaves out.** On the bare image 15 libraries are missing, and even `--help` fails. The packages are `libfontconfig1`, `libwayland-client0`, `libx11-6`, `libx11-xcb1`, `libxcb1`, `libfribidi0`, `libfreetype6`, `libexpat1`, `libharfbuzz0b`, `libgbm1`, `libdrm2`, `libgpg-error0`, `libgl1`, `libegl1` and `libcom-err2`. Add `git`, which Studio needs to open a project, and `ca-certificates`.
- **Launch with `AppRun serve --bind 0.0.0.0 --port <port> --trust-folder <git root>`.** A published port reaches only a server on `0.0.0.0`; smolvm still listens on the Mac's loopback alone. `serve` prints the URL with its token. Never use `--no-auth`.
- **Set `OWD` to the git root for every `AppRun` command.** Without it, Studio looks for the project in its own unpacked folder.
- **Always open the git root, as an absolute path, even when `smolquint.toml` is in a subfolder.** `serve` accepts a subfolder, but `status` then looks for the git root and says no Studio has it open, and `mcp` connects only from inside the subfolder.
- **Keep the project's guest path stable.** Studio's data folder for a project is `$XDG_DATA_HOME/co.quint.studio/projects/<name>/worktrees/<id>` (default `~/.local/share`). The name comes from the git remote, or is `<folder>-<id>` without one, and the id changes with the path.
- **Expect a signed-out Studio.** `status` lists what is missing and exits 1. MCP lists its tools, but calls answer `sign in required`.
- **Reach MCP through `machine exec -i … AppRun mcp`** from the git root. It needs no published port. `QUINT_STUDIO_OPERATOR_ADDR` fixes the MCP port, which is otherwise random.

### Isolation (for ticket 14)

- **Mount the project's files read-only, and never write to the repo.** Mount the staging folder for exports separately and writable, outside the repo; smolquint then copies the specs in from the Mac. Scanning, importing, checking and exporting need no write access to the repo. We did not test Studio's own test-writing or fixes, which would need it; smolvm does honour a writable mount inside a read-only one if a project wants that.
- **Do not mount the real `.git`.** Even read-only, it lets Studio and its AI calls read everything ever committed: other branches, stashes, secrets that were removed later, and a password in a remote URL. Ticket 14's secret-file check looks at files, so it cannot catch these.
- **Give Studio a small stand-in git folder instead.** On the Mac, smolquint makes a bare repo outside the project that holds only the current commit (`git fetch --depth 1`), the branch name, and the remote URL without credentials. It is mounted writable, because Studio's snapshot adds objects to it. It works the same for an ordinary checkout and a linked worktree.
  - Hide the real `.git` folder by mounting an empty folder over it, read-only. A linked worktree has only a `.git` file there, which points at a path the guest cannot see.
  - Replace the guest's `/usr/bin/git` with a wrapper, moving the real one beside it with `dpkg-divert`. For any call inside the project it sets `GIT_DIR` to the stand-in and `GIT_WORK_TREE` to the project. It has to be a wrapper: Studio dropped the git variable we set for `serve`.
  - Build the stand-in from an empty folder every time, never by fetching into the last one. A reused one keeps old objects, including a secret that has since been removed, and what Studio's snapshots added.
  - Build it while the VM is stopped, at each `studio up`, and check before mounting that it holds one commit and one branch. If the folder is replaced while the VM runs, the guest silently keeps the old one until the VM restarts. So after a commit or branch switch on the Mac, Studio needs `down` and `up` to see it.
  - Studio cannot compare with older revisions (`run_state_at`), because they are not there.
  - Files in the project folder are still visible, tracked or not, so ticket 14's hiding and refusal are still needed for those.
  - **Not yet proven with a signed-in scan.** Studio opened projects this way and the git commands of a scan worked. Ticket 12 must run a real scan before relying on it, and a second one after a rebuild, because the rebuild removes objects from Studio's earlier snapshots.
- **There is no approved fallback to the real `.git`.** A warning or an opt-in does not keep the history out of the guest, which ticket 14 requires. If the signed-in scan fails with the stand-in, ticket 12 stops and brings the result to the maintainer. The `read-only`, `host-gc` and `worktree` experiments below used the real `.git`. They are evidence, not a supported layout.
- **Give each worktree its own Studio data folder.** Two worktrees mounted at the same guest path have the same remote and the same id, so in a shared folder they would be one project.
- **Block local-network traffic** with `--block-private`, `--deny-cidr 127.0.0.0/8` and `--deny-cidr ::/0`. With plain `--net` the guest reached the LAN, and with a published port it also reached the Mac's own loopback. With the first two flags it reached neither, and the internet, sign-in and AI calls still worked. `--block-private` alone closed the same addresses; the second flag is a safeguard.
- **Allow no IPv6 from the guest.** On smolvm 1.47.0 the guest had only a link-local IPv6 address and no IPv6 route, with or without blocking, and reached neither the Mac nor the internet over IPv6. That comes from the missing route, so it does not show that the filters stop IPv6. smolvm accepts `--deny-cidr ::/0`, but with no route its effect could not be seen. Ticket 14 should pass it, and refuse to start Studio if the guest has an IPv6 default route or a global or unique-local IPv6 address.

## Experiments

| Name | Question | Result |
| --- | --- | --- |
| `locked` | Hand-written spec with a tracked `quint-specs/quint.lock` in the old format | Not shown. Studio blocks the project and offers to migrate it or start fresh; both take `quint-specs/` out of the repo |
| `bare` | Hand-written spec with no lock | Not shown, and no warning. The component map is empty |
| `setup` | `setup_project` | Scans the folders given and lists components. It writes no spec. 13 model calls, $0.007 |
| `scan-writes` | What a scan writes | Nothing in the repo. In the data folder: `loops.db`, `cache.db`, `sessions/*.jsonl` agent transcripts, `codebase-memory/`, and usage and telemetry files. The folder also holds sign-in credentials |
| `model` | Where Studio's own specs go | `<data>/projects/<project>/worktrees/<id>/quint/<component>/<module>.qnt`, in a private git repo. The spec typechecks and runs on our pinned Quint 0.35.0 |
| `export` | `export_project` | Needs an absolute path. Writes `quint.lock` (format 2) and one folder per component, and leaves other files alone |
| `import` | `import_project` | Replaces the project's state, also from another project's export. With wrong hashes it refuses and keeps the old state |
| `import-edited` | Import a hand-written spec | Both hashes right: imported, but Studio's checker fails on names missing from the spec. Property lists right too: the checker reports `holds`, both for an untouched file and for one rewritten in Studio's style |
| `import-new` | Import a spec for a scanned component Studio never modelled | Works with complete hand-written lock entries: the checker reports `holds` and the model is `outdated`. A missing field fails with a database error |
| `browser` | What the user sees in Studio after `import-new` | Before the checker runs: no spec. After: the hand-written text word for word, and 1 of 1 properties holding. A copy with a planted bug showed `bounded` violated, with a step-by-step replay ending at 3 → 4 |
| `new-lock` | Tracked `quint-specs/quint.lock` in the new format | The project opens normally, with no migration screen and an empty map |
| `adopt` | `--adopt` | Renamed the property `bounded` to `counter_is_bounded` and added two declarations. A spec already in Studio's style still gained one |
| `identity` | Working directory or git root | Neither, when a folder is passed: that exact folder is the project, even a subfolder. With none, `serve` picks the git root. `status` always uses the git root, so it does not find a Studio opened on a subfolder |
| `urls` | Versioned downloads | 0.3.0, 0.3.1 and 0.3.2 are served. 0.2.11 was served on 2026-11-25 and is now a 404 |
| `rosetta` | Today's smolvm | Studio serves on 1.40.14 and 1.47.0. Boot with image pull took about 13 s |
| `read-only` | The whole layout with Studio on it: smolvm's `:ro` repo mount, one writable spec folder, uncommitted work | Scan, import and checker worked, and so did export, both to a folder outside the repo and to the writable one. Export anywhere else in the repo was refused. The host's git objects were not touched |
| `host-gc` | A commit and `git gc --prune=now` on the host while Studio runs | With an overlay on `.git/objects`, the next scan failed with `Stale file handle`. With a `git` wrapper that wrote new objects to the VM's disk and kept the repo's own `.git/objects` as an alternate, it completed: 249 git calls in the repo, all redirected, none failed |
| `worktree` | A linked worktree, mounted read-only | Alone: git does not work. With the main `.git` mounted too: right branch and files, Studio opens it, and the git commands of a scan work through the wrapper, also after a commit and `git gc` on the Mac. A signed-in scan was not run on a worktree |
| `git-view` | The stand-in git folder, with fake secrets planted in an old commit, another branch, a stash and the remote URL | None of the four was readable; with the real `.git`, all four were. Branch, files and snapshot were right for an ordinary checkout and a worktree, and Studio opened the project with no failed git call. No signed-in scan |
| `git-view-refresh` | Refreshing the stand-in after a secret is removed in a new commit | Fetching into the old stand-in left the secret readable; a new one did not have it. A folder replaced on the Mac while mounted stayed at its old content in the guest until the VM restarted |
| `ipv6` | Whether the guest can reach the Mac over IPv6 | No: it has no IPv6 route, even without blocking. IPv4 loopback written as an IPv6 address was open without `--block-private` and closed with it |
| `libraries` | What the 0.3.2 AppImage needs on bare `debian:trixie-slim` | 15 missing libraries. `--help` fails until they are installed |
| `restart` | Stop and start the VM | Sign-in, provider and project state survive on the VM's disk |

**Not run:** booting smolvm on a macOS GitHub runner, which would need a pushed workflow. GitHub documents that nested virtualization is not supported on its arm64 macOS runners, and smolvm's CI says those runners lack Hypervisor.framework access. Treat it as not possible: tests that boot a VM run on a developer's Mac.

## Consequences

- The import route depends on Studio's private lock format. A new Studio version needs the round trip tested again before we move the pin, so ticket 13 needs a live test for it.
- Studio's generated specs follow the code, bugs included, so a passing check on one is weak evidence until someone reviews it.
- Upstream removes old versions, so a pinned Studio can become impossible to download. Users who already have it cached are unaffected.
- This amends [decision 0018](0018-doctor-and-capability-checks.md), which told ticket 12's launcher to validate a Virtualization.framework backend. smolvm uses Hypervisor.framework, so there is no such backend to validate. `kern.hv_support` stays a necessary check but not a sufficient one: the launcher must still check that host Rosetta is present and that smolvm is ready (installed at the pinned version, with its hypervisor entitlement, and able to start the VM), and refuse clearly if not. `doctor` does not check Rosetta yet.
- Studio's default "complex" model was refused for a ChatGPT sign-in, and modelling failed until another was chosen.
- Not covered: large or multi-component projects, specs that import other files, Intel Macs, and Studio's data folder on a host mount.

Revisit this if Studio gains a documented way to import a spec, or publishes its lock format.
