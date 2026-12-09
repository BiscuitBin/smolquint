# 01: Spike: how smolquint gets Quint, Java and Apalache

**What to build:** A decision record, backed by throwaway experiments, that settles how smolquint installs and runs the Quint toolchain. Pachinko's `quint-spec` branch is the prior art to improve on: its pin checks read lines of Quint's internal JavaScript, and it decides pass or fail by matching Quint's output text.

**Constraints:** Do not depend on or copy from biscuit-games-tooling. Pushing, opening pull requests and changing GitHub settings each need the maintainer's authorization. Experiments are throwaway and stay out of the package and its tests; only the decision record lands. No smolquint behaviour.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

- [x] Says whether Quint 0.35's standalone binary, built with `deno compile`, runs without Node
- [x] Says whether that binary honours `QUINT_HOME` and uses an evaluator and Apalache installed there ahead of time, with no download at run time
- [x] Names where the Java 21 runtime comes from (a pinned Temurin build with its checksum) and how it is checksum-verified
- [x] Gives a way to map a Quint version to its evaluator and Apalache versions without reading Quint's JavaScript
- [x] Says which signal decides pass or fail for typecheck, test and verify: exit codes or output text, with the evidence
- [x] Covers macOS arm64 and Linux x86_64, since the Quint CLI must also run in Linux CI
- [x] Each answer names the experiment that produced it, so it can be rerun
