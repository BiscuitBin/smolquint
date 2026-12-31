# 0031: Quint Studio in smolvm, and how specs get in and out

## Status

Proposed. The spike is not finished: see "Still open". Do not build ticket 13 on this record yet.

## Context

`smolquint studio` (ticket 12) will run Quint Studio in a smolvm VM on macOS arm64, with the project mounted. This spike asks how to pin and launch Studio, how to drive smolvm, and how specs move between the repo and Studio.

Two throwaway environments produced the evidence below, on 2026-12-31. Neither had `/dev/kvm` or a Mac, so **no VM was booted**, and nobody signed in to Studio.

| Experiment | What ran | Where |
| --- | --- | --- |
| `S1` | Read Studio's `install.sh` without running it; downloaded 0.3.2 twice and 0.3.1 once | Replit, Linux x86_64 |
| `S2` | Unpacked the 0.3.2 AppImage, listed missing libraries, ran `--help` for each subcommand | Replit |
| `S3` | `serve --trust-folder <empty folder>` with an empty `HOME`, no display and no sign-in | Replit |
| `S4` | `machine create --help` from the smolvm 1.40.14 release, and its source at commit `30e942d` | Linux x86_64 container |
| `S5` | Listed the config fields of the `smolmachines` 1.46.4 Python SDK | Linux x86_64 container |
| `S6` | In a git repo: `connect`, `status`, and `mcp` with `initialize`, `tools/list` and tool calls, not signed in | Replit |
| `S7` | `serve --trust-folder <repo>/src`, then `connect` and `status` from `<repo>/src` | Replit |

## Decision

1. **Pin Studio by its versioned delivery URL and our own SHA-256 (`S1`).** `https://studio.quint.sh/dl/stable/latest/<platform>` redirects to `https://quint-studio-delivery.quint-studio.workers.dev/dl/stable/0.3.2/linux-x86_64-appimage/Quint%20Studio_0.3.2_amd64.AppImage`. That versioned URL works directly, 0.3.1 is still served, and two downloads of 0.3.2 were identical (203487736 bytes, SHA-256 `8589e20c76803375390fccbf7ff9c59ab81e2d307dd2004cf8a7906208a24a4e`). The tidier `studio.quint.sh/dl/stable/0.3.2/appimage-x86_64` returns 404. Do not use `install.sh`: it always fetches `latest` and verifies nothing. We found no published checksum at the locations we tried.
2. **Drive smolvm through its CLI, not the Python SDK (`S4`, `S5`).** Studio's only Linux build is x86_64 (`S1`), so on Apple silicon it needs `--rosetta`. The CLI has `--rosetta` and `--block-private`; the SDK's `MachineConfig`, `ResourceSpec`, `MountSpec` and `PortSpec` have neither. The CLI also fits the `ProcessRunner` seam ([decision 0015](0015-process-and-download-seams.md)), offers `--error-format json` and a separate `--state-dir`, and adds no runtime dependency of about 52 MB.
3. **Launch with `quint-studio serve --bind 0.0.0.0 --port <N> --trust-folder <workspace>`.** `serve` runs without a display and prints a URL with a token (`S3`). Its default bind address is `127.0.0.1`, while smolvm's docs say a server behind a published port must listen on `0.0.0.0`. smolvm publishes the port on the host's loopback only. Never use `--no-auth`.
4. **Supply the libraries the AppImage leaves out (`S2`).** On a bare image it needs `libwayland-client`, `libX11`, `libX11-xcb`, `libxcb`, `libfribidi`, `libharfbuzz`, `libGL`, `libEGL`, `libdrm` and `libgbm`, even for `--help`. Extract it with `--appimage-extract`, because running it directly needs FUSE.

## Consequences

- **Run `usr/bin/quint-studio` from the unpacked AppImage, not `AppRun`.** Through `AppRun`, `status` reported on `squashfs-root/usr` rather than the caller's folder (`S3`). The binary itself, with `LD_LIBRARY_PATH` set to the bundled and added libraries, reported on the right repo (`S6`).
- **Always open the git root, and pass it explicitly.** `serve <repo>/src` recorded `<repo>/src` as the project, but `connect` and `status` run from `<repo>/src` resolved to `<repo>`, and `status` then said no Studio had it open (`S7`). So an explicit path is taken literally, while those commands use the git root of the working directory. `serve` without a path was not run.
- **Mount the project at a fixed path in the VM.** Studio names its data folder `<folder>-<hash>`. The hash was the same for the same path under two different `HOME`s (`S6`, `S7`), so it probably comes from the path, and moving the mount would probably start a new project.
- **The MCP bridge (ticket 15) should run `quint-studio mcp` inside the VM.** Studio's MCP server listens on its own random loopback port (`S3`), so publishing the web port does not expose it. Run from the repo, `mcp` found the running Studio and completed `initialize` and `tools/list` over stdio (`S6`).
- **Sign-in comes first.** Without it, `read_project_summary`, `export_project` and `setup_project` all answered `sign in required — run: quint-studio login` and changed no files (`S6`). `status` printed each missing step and exited 1.
- **Persist `$XDG_DATA_HOME/co.quint.studio`** (default `~/.local/share/co.quint.studio`). Before any scan, `serve` had already written settings, usage and telemetry files there, plus `projects/<folder>-<hash>/worktrees/<hash>/quint/`, a git repository of its own (`S3`).
- Studio's delivery host is a `workers.dev` address that upstream could change. The shipped checksum protects integrity, not availability.

## Still open

| Question | What we know | What would settle it |
| --- | --- | --- |
| Does Studio show a hand-written spec in `quint-specs/`, and does `quint.lock` matter? | No tool description mentions existing specs, `quint-specs/` or `quint.lock` | A valid spec in a git repo opened in Studio, signed in |
| What do `import_project` and `setup_project` do? | From their descriptions only: `import_project` replaces the project's Studio state from a snapshot directory made by `export_project`; `setup_project` scans chosen folders of code to find components, and does not model them. `import_project` was not called | Calling both, signed in |
| What does a scan write? | Only what `serve` writes before a scan | A signed-in scan |
| Does smolvm 1.40.x run Studio under Rosetta? | The flag exists in 1.40.14 | Booting it on an Apple silicon Mac |
| Can a macOS GitHub runner boot smolvm? | smolvm's own `release.yml` says "GitHub's cannot start a machine" and uses its own Mac | Our own workflow run, or accepting upstream's word |
| Are a read-only mount and local-network blocking needed? | smolvm supports both (`:ro`, `--block-private`), and its docs say a networked VM can otherwise reach services on the host's loopback | The spec mechanism: a fully read-only repo would stop Studio writing `quint-specs/` |
| How do specs flow both ways? | See below | The first three answers |

The tool descriptions suggest a lead for ticket 13, which is untested. Outward, `export_project` writes "Studio records and committed Quint artifacts" to a directory, and `read_component_entry` returns a component's whole spec file. Inward, nothing obviously accepts a hand-written spec: `import_project` takes only a snapshot and overwrites Studio's state, so it must not be used to add one. The nearest tool is `edit_component`, which adds a single property to an existing component.
