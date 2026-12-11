# 0011: Acquiring and running Quint, Java, and Apalache

## Status

Accepted

## Context

`smolquint` must install and run Quint (`typecheck`, `test`, `run`, `verify`, and passthrough `smolquint quint …`) on both **macOS arm64** (contributor machines) and **Linux x86_64** (Linux contributors and CI) without requiring users to pre-install Node, npm, Deno, or Java.

Prior art on the `quint-spec` branch of `BiscuitBin/pachinko` (evaluated read-only) installed `@informalsystems/quint` 0.34.0 via npm inside a pixi environment, pulled conda-forge OpenJDK (roughly doubling the macOS environment and adding 43 extra packages including X11, fonts, ALSA, and CUPS on Linux), verified its Rust evaluator and Apalache pins by grepping exact lines of Quint's installed JavaScript (`dist/src/rust/binaryManager.js`, `dist/src/config.js`, `dist/src/apalache.js`), and decided pass/fail for `verify` by regex-matching Quint's console prose.

This spike ran throwaway experiments (`E1`–`E6`, using shared setup `E0`) against Quint `v0.35.0`, Rust evaluator `evaluator/v0.8.0`, Apalache `v0.62.4`, and Eclipse Temurin `jdk-21.0.13.1+2` JRE to replace those workarounds with a simpler, Node-free, checksum-pinned design.

## Decision

1. **Use Quint 0.35's standalone `deno compile` binary with no Node runtime (`E1`).**
   Quint `v0.35.0` ships single-file standalone binaries (`quint-linux-amd64`, `quint-macos-arm64`) built with `deno compile` from `npm:@informalsystems/quint@0.35.0`. In `E1`, `quint-linux-amd64` ran `--version` and `typecheck` with an empty `PATH` (no `node`, `npm`, or `deno`) and wrote nothing into `HOME`, `QUINT_HOME`, or `TMPDIR`. `smolquint` downloads and checksum-verifies this binary directly instead of managing Node, npm, or `node_modules/`.
2. **Pre-install the Rust evaluator and Apalache into a managed `QUINT_HOME` so Quint never downloads at run time (`E3`, `E4`).**
   The standalone binary honours `QUINT_HOME` and resolves:
   - the Rust evaluator at `$QUINT_HOME/rust-evaluator-<evaluator_version>/quint_evaluator` (`v0.8.0` for Quint `0.35.0`), and
   - Apalache at `$QUINT_HOME/apalache-dist-<apalache_version>/apalache/bin/apalache-mc` (`0.62.4` for Quint `0.35.0`).

   In `E3`, with both tools unpacked into a read-only `QUINT_HOME` (`chmod -R a-w`), an empty `HOME`, and outbound HTTP/HTTPS blocked via proxy poisoning, `quint run`, `quint test`, and `quint verify` all succeeded offline with zero downloads and nothing created in `HOME`. `E4` confirmed the negative control: removing either directory (or installing a different evaluator version) causes Quint to attempt a download into `QUINT_HOME` and fail offline.

   This is shown for the tested invocations (`run`, `test`, `verify` with the pinned versions); the Apalache negative control covers a missing directory, not a mismatched one. `smolquint` therefore preflights the cache (both directories present and matching the pin set) before every managed run instead of relying on Quint to stay offline, and passthrough callers who pass their own `--apalache-version` are outside the guarantee.

   Operational requirements proved by `E3` and `E6` when invoking Quint:
   - **Explicit child environment:** every probe started Quint with a cleared environment (`env -i`) plus only `PATH`, `HOME`, `TMPDIR` and `QUINT_HOME`; `smolquint` does the same, with `HOME` and `TMPDIR` pointing at smolquint-owned temporary directories, so no user-level Quint or Java state leaks in. Diagnostics for a failed launch (missing utility, unexecutable binary) are reported as tool errors.
   - **Normalized `TMPDIR`:** the standalone binary fails to load its own bundled modules (`Cannot find module .../deno-compile-quint/node_modules/...`) when `TMPDIR` contains an interior `//`, as naive joining of macOS's trailing-slash `$TMPDIR` produces (`E7`). `smolquint` passes only normalized absolute paths.
   - **Clean `PATH` with pinned Java first:** Apalache's `apalache-mc` launcher runs `exec java ...` via `PATH` and ignores `JAVA_HOME` (`E3` proved this using `JAVA_HOME=/nonexistent-java-home` and a failing decoy `java` later on `PATH`). Because `apalache-mc` is a `#!/usr/bin/env bash` script calling `dirname`, `readlink`, `mkdir`, and `mktemp`, `smolquint` must prepend the pinned JRE's `bin/` directory to a minimal POSIX `PATH` (e.g. `<jre_bin>:/usr/bin:/bin`).
   - **Dedicated temporary `TMPDIR` and `cwd` for `verify`:** When `TMPDIR` is unset, `apalache-mc` creates `$(pwd)/tmp`; Apalache also writes `_apalache-out/server/...` into the current working directory (`E3`). `smolquint verify` must pass a dedicated temporary `TMPDIR` and run in a temporary working directory (passing absolute spec paths) so user repositories stay clean.
   - **Fresh loopback endpoint and process-group teardown (`E3`, `E6`):** Pass `--server-endpoint=127.0.0.1:<free_port>` (avoiding `localhost` IPv4/IPv6/`/etc/hosts` ambiguity) and `--apalache-version=<pinned>`. Start `quint verify` in its own session (`start_new_session=True`) and terminate its process group with `SIGTERM` (escalating to `SIGKILL` after a grace period) on failure, timeout, or interruption: `E6` proved that direct `SIGTERM` or process-group `SIGTERM` cleanly stops both Quint and Apalache (`rc=143`, zero leftover processes), whereas after a direct `SIGINT` Quint was still running at the 5-second timeout (the probe then sent `SIGKILL` to the group, so it does not show what `SIGINT` alone does to Apalache). `smolquint` therefore never relies on `SIGINT`, applies a wall-clock deadline to every run, reports timeout and cancellation as tool errors, and kills the process group during cleanup even when Quint has already exited.
   - **Port race:** choosing a free port and then closing the probe socket leaves a window in which another process can take the port. `smolquint` treats a bind failure on the chosen endpoint as retryable (a bounded number of fresh ports) rather than as a spec result, and ticket 07 adds an occupied-port test.
3. **Install a pinned Eclipse Temurin 21 LTS JRE verified against a shipped SHA-256 checksum (`E2`).**
   Java 21 comes from official Eclipse Temurin 21 LTS HotSpot JRE tarballs published on `adoptium/temurin21-binaries`, pinned initially to **`jdk-21.0.13.1+2`** (~50 MiB on Linux x86_64, ~46 MiB on macOS arm64; no JDK tools and no X11/ALSA/CUPS packages).
   - **Runtime verification:** `smolquint` ships the exact SHA-256 hex digest per platform in its pin manifest and never trusts a `.sha256.txt` downloaded at runtime from the same host. Downloads stream over HTTPS (TLS 1.2+) to a staging file in the per-user cache, are hashed locally (`hashlib.file_digest(..., "sha256")`, Python 3.11+ per [decision 0002](0002-python-floor.md)), and are deleted on mismatch without leaving a usable file (`E2` tamper check). Only after the digest matches does `smolquint` extract the archive into private staging, using one policy for all three archives (JRE, evaluator and Apalache): reject absolute paths, `..` components, links whose target resolves outside the tree, hard links and device or FIFO members; keep executable bits; then atomically move the validated tree into place.
   - **Pin-update verification:** When maintainers bump the Temurin pin, the hash is cross-checked across Adoptium API v3 (`https://api.adoptium.net/v3/assets/latest/21/hotspot?image_type=jre&vendor=eclipse`), Adoptium's `.sha256.txt` asset, GitHub's release asset digest, and a local SHA-256 of the downloaded archive (`E2`).
   - **Platform layout difference:** The Linux JRE tarball unpacks `java` at `jdk-21.0.13.1+2-jre/bin/java`, whereas the macOS arm64 tarball uses the macOS bundle layout `jdk-21.0.13.1+2-jre/Contents/Home/bin/java` (`E2`).
4. **Map Quint versions to evaluator and Apalache versions via a shipped pin table verified by black-box CLI probes—never by reading Quint's JavaScript (`E3`, `E4`).**
   The standalone `deno compile` binary has no `.js` files on disk to read. Instead:
   - **At runtime:** Each `smolquint` release ships one curated, tested pin table (`quint_version`, `evaluator_version`, `apalache_version`, `temurin_tag`, plus per-platform URLs and SHA-256 digests). `smolquint` never inspects Quint internals at runtime and passes `--apalache-version=<pinned>` explicitly on `verify` and `compile --target tlaplus`.
   - **At pin-bump and live-CI verification time:** Both companion versions are discovered and verified directly from the compiled `quint` binary:
     1. **Apalache version:** `quint verify --help` and `quint compile --help` print `--apalache-version ... [default: "0.62.4"]` (`E4a`).
     2. **Rust evaluator version:** Running `quint test` against a tiny fixture with an empty, read-only `QUINT_HOME` and blocked outbound network (`HTTP_PROXY`/`HTTPS_PROXY` pointing at `http://127.0.0.1:1`) prints `Fetching Rust evaluator v0.8.0...` (`E4b`), directly revealing the exact evaluator tag the binary requires.
     3. **End-to-end pin proof:** Running `quint test` and `quint verify` against a read-only `QUINT_HOME` holding *only* `rust-evaluator-<pinned>` and `apalache-dist-<pinned>` with outbound network blocked succeeds (`E3`) and fails if either directory is missing or mismatched (`E4c`, `E4d`). A green offline live-CI run therefore proves the shipped pin table matches the binary with zero JS inspection.
5. **Decide pass/fail using exit codes paired with Quint's `--out <file.json>` structured report—never console prose regexes (`E5`).**
   `E5` exercised 21 cases across `typecheck`, `test`, `run`, and `verify` (plain and with `--out`). Quint 0.35.0 uses only exit code `0` (success) and `1` (every non-success), so exit code `1` conflates spec/test/invariant failures with deadlocks, missed observations, argument/type errors, Apalache backend failures, and JVM launch crashes. Quint 0.35.0's `--out <file.json>` writes structured JSON including `stage`, `status`, `message` (added on failures in v0.35.0), `passed`, `failed`, `ignored`, `invariants`, `reached`, `trace`, and `errors`.
   - **`typecheck`:** **Exit code alone** (`0` = pass, `1` = fail). Every non-zero exit is a load, parse, or type error; omitting `--out` preserves Quint's formatted stderr diagnostics.
   - **`test` (inside `smolquint check`):** **Exit code + `--out <file.json>`**.
     - Exit `0` → all matched tests passed (`stage == "testing"`, `failed == []`). Note that zero matching tests (`--match` matches nothing) exits `1`.
     - Exit `1` with `--out` JSON having `stage == "testing"` and non-empty `failed` → **spec test failure**, naming the failed test(s) from `failed` with no console scraping.
     - Exit `1` otherwise (`stage != "testing"`, `failed == []` such as `no tests matched`, or missing/unparseable `--out`) → **spec/config/tool error**.
   - **`run` / passthrough `smolquint quint …`:** Pass arguments, stdout, stderr, and exit code through unchanged. (When inspected programmatically, `--out` distinguishes `status == "ok"`, `status == "violation"`, and argument/parse/type errors with `status` absent.)
   - **`verify` (Apalache backend):** **Exit code + `--out <file.json>`**.
     - **Held:** exit `0`, `stage == "verifying"`, `status == "ok"`.
     - **Observed (witness reached):** exit `0`, `stage == "verifying"`, `status == "observed"`, witness in `reached`.
     - **Invariant violated:** exit `1`, `stage == "verifying"`, `status == "violation"`, `message == "found a counterexample"` (and `trace` present).
     - **Deadlock:** exit `1`, `stage == "verifying"`, `status == "violation"`, `message == "reached a deadlock"`. Distinct from an invariant violation; must not satisfy a canary or mutant check.
     - **Not observed (witness missed):** exit `1`, `stage == "verifying"`, `status == "not observed"`.
     - **Tool / spec / backend error:** any other non-zero exit—including `stage` in `{"loading", "parsing", "typechecking"}`, `stage == "verifying"` with `status == "failure"` (e.g. Apalache `Expansion of InfSet[...] is not supported yet`), or a missing/invalid `--out` file (e.g. Apalache failed before gRPC because `java` was missing or the port failed).
     - **Anything else is a tool error too**, including exit `0` with a missing, stale or malformed `--out` file, or a `status` that does not match what was asked (for example `observed` for an invariant check). Each run writes its report to a fresh path, and a witness counts as observed only when its own name is in `reached`.

   Two Quint 0.35.0 `--out` caveats proved by `E5`:
   - Passing `--out` forces Quint's internal verbosity to `0`, suppressing stdout/stderr and spawning Apalache with `stdio: 'ignore'`—so a pre-gRPC Apalache crash writes no `--out` file and empty stderr. `smolquint` therefore treats a missing `--out` file on non-zero exit as a tool error, pre-checks the JRE/Apalache/free port before spawning, and can rerun without `--out` when verbose diagnostics are requested.
   - Under the Apalache backend, `--out` omits `violated` (`null`/absent even when `--invariants` lists multiple invariants; only the Veil backend populates `violated`, while plain Apalache stdout prints `❌ <inv>` via the Rust evaluator). For single-property mutant and canary checks, `smolquint` passes exactly one `--invariant=<single_prop>`, so `status == "violation"` + `message == "found a counterexample"` names that property by construction, with zero prose parsing. `E5` did not capture the `invariants` field itself, so tickets 08 and 09 must not rely on it without a probe of their own.

## Consequences

- Contributors and CI need no Node, npm, Deno, or system Java to run Quint, Rust simulation/tests, or Apalache verification.
- The shipped Linux x86_64 binaries link only standard system libraries (`quint-linux-amd64` requires up to `GLIBC_2.27`; `quint_evaluator` requires up to `GLIBC_2.30`), so they run cleanly on GitHub-hosted `ubuntu-latest` (Ubuntu 24.04) and Ubuntu 22.04+.
- Upstream publishes `.sha256.txt` / `sha256sum.txt` for Temurin 21 JRE and Apalache, whereas Quint `v0.35.0` and `evaluator/v0.8.0` rely on HTTPS download + GitHub's release asset `digest` field; pinning the hashes in `smolquint` protects every user install against post-release tampering or network corruption.
- Moving to a new Quint version requires updating the single shipped pin table and running the live `E1`–`E6` verification on both Linux x86_64 and macOS arm64 (no JS parsing scripts to maintain).
- Revisit `--out` multi-invariant reporting if a future Quint release populates `violated` in `--out` JSON for the Apalache backend, or if Quint adds a dedicated CLI subcommand/flag reporting the Rust evaluator version directly.

## Artifacts and checksums

All URLs and SHA-256 checksums below were downloaded and verified on Linux x86_64 and macOS arm64 on 2026-12-09, and sizes and digests were cross-checked against GitHub release asset digests, Adoptium API v3 + `.sha256.txt`, and Apalache `sha256sum.txt`.

| Component | Version | Platform | Size (bytes) | SHA-256 | URL |
| --- | --- | --- | ---: | --- | --- |
| Quint CLI | `v0.35.0` | `linux-x86_64` | 135,268,632 | `97168714b661bda7383383f1104e1482d2fc5bda245ac8f49d292c17464c0b39` | `https://github.com/quint-co/quint/releases/download/v0.35.0/quint-linux-amd64` |
| Quint CLI | `v0.35.0` | `darwin-arm64` | 98,674,274 | `1d4a83e1a13d6b13a35a8b51a952ab16419e372ee7c3507b69e869abd1b0d7aa` | `https://github.com/quint-co/quint/releases/download/v0.35.0/quint-macos-arm64` |
| Rust evaluator | `evaluator/v0.8.0` | `linux-x86_64` | 981,428 | `774020b648a887f511d040fd564a8223c62a996b80f8dc50ea24d8630235be51` | `https://github.com/quint-co/quint/releases/download/evaluator/v0.8.0/quint_evaluator-x86_64-unknown-linux-gnu.tar.gz` |
| Rust evaluator | `evaluator/v0.8.0` | `darwin-arm64` | 983,123 | `cc016a73031f8717f7c7b9f2a54eb21b15d58b2a1f1ee7f1750a225e00a76672` | `https://github.com/quint-co/quint/releases/download/evaluator/v0.8.0/quint_evaluator-aarch64-apple-darwin.tar.gz` |
| Eclipse Temurin JRE | `jdk-21.0.13.1+2` | `linux-x86_64` | 52,190,567 | `18f44fab9065217f3ba61d0eef8a7b5f3c3713aa7293001b0d4ac10ede3850f0` | `https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz` |
| Eclipse Temurin JRE | `jdk-21.0.13.1+2` | `darwin-arm64` | 47,946,379 | `848feb1906c7de79de4f8391636042193fbd46eff86e26299506c4656f62c260` | `https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz` |
| Apalache | `v0.62.4` | platform-independent | 192,038,403 | `8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2` | `https://github.com/apalache-mc/apalache/releases/download/v0.62.4/apalache.tgz` |

Archive layouts verified on both platforms (via `tar -tzf` and `file`):

- `quint-macos-arm64`: `Mach-O 64-bit arm64 executable`
- `quint_evaluator-*.tar.gz` (both platforms): single regular file `quint_evaluator`
- `OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz`: `jdk-21.0.13.1+2-jre/bin/java`
- `OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz`: `jdk-21.0.13.1+2-jre/Contents/Home/bin/java`
- `apalache.tgz`: top-level `apalache/` containing `apalache/bin/apalache-mc` and `apalache/lib/apalache.jar`

## Experiments

Each snippet below runs under `bash` (compatible with macOS bash 3.2 and Linux bash) and uses a fresh `$SPIKE_DIR` created by `mktemp -d` (under `$SPIKE_PARENT` if set) so nothing is written into the repository and no existing directory is touched. Run `E0` first in your shell, then run `E1` through `E5`, `E7` and `E6` in that order. Override `PLATFORM=linux-x86_64` or `PLATFORM=darwin-arm64` explicitly if needed; `E0` auto-detects the host.

### E0: Shared setup, platform parameters, helpers, and fixture specs

```bash
set -euo pipefail

if [ -z "${PLATFORM:-}" ]; then
  case "$(uname -s):$(uname -m)" in
    Linux:x86_64)  PLATFORM="linux-x86_64" ;;
    Darwin:arm64)  PLATFORM="darwin-arm64" ;;
    *) echo "Unsupported host: $(uname -s):$(uname -m)" >&2; exit 2 ;;
  esac
fi

QUINT_VERSION="0.35.0"
EVALUATOR_VERSION="v0.8.0"
APALACHE_VERSION="0.62.4"
TEMURIN_TAG="jdk-21.0.13.1+2"
TEMURIN_TAG_URL="jdk-21.0.13.1%2B2"
TEMURIN_DIR="jdk-21.0.13.1+2-jre"

case "$PLATFORM" in
  linux-x86_64)
    QUINT_ASSET="quint-linux-amd64"
    QUINT_SHA256="97168714b661bda7383383f1104e1482d2fc5bda245ac8f49d292c17464c0b39"
    EVAL_ASSET="quint_evaluator-x86_64-unknown-linux-gnu.tar.gz"
    EVAL_SHA256="774020b648a887f511d040fd564a8223c62a996b80f8dc50ea24d8630235be51"
    JRE_ASSET="OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz"
    JRE_SHA256="18f44fab9065217f3ba61d0eef8a7b5f3c3713aa7293001b0d4ac10ede3850f0"
    JRE_BIN_REL="$TEMURIN_DIR/bin"
    ;;
  darwin-arm64)
    QUINT_ASSET="quint-macos-arm64"
    QUINT_SHA256="1d4a83e1a13d6b13a35a8b51a952ab16419e372ee7c3507b69e869abd1b0d7aa"
    EVAL_ASSET="quint_evaluator-aarch64-apple-darwin.tar.gz"
    EVAL_SHA256="cc016a73031f8717f7c7b9f2a54eb21b15d58b2a1f1ee7f1750a225e00a76672"
    JRE_ASSET="OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz"
    JRE_SHA256="848feb1906c7de79de4f8391636042193fbd46eff86e26299506c4656f62c260"
    JRE_BIN_REL="$TEMURIN_DIR/Contents/Home/bin"
    ;;
  *) echo "Unsupported PLATFORM=$PLATFORM" >&2; exit 2 ;;
esac

APALACHE_ASSET="apalache.tgz"
APALACHE_SHA256="8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2"

QUINT_URL="https://github.com/quint-co/quint/releases/download/v${QUINT_VERSION}/${QUINT_ASSET}"
EVAL_URL="https://github.com/quint-co/quint/releases/download/evaluator/${EVALUATOR_VERSION}/${EVAL_ASSET}"
JRE_URL="https://github.com/adoptium/temurin21-binaries/releases/download/${TEMURIN_TAG_URL}/${JRE_ASSET}"
JRE_SHA_URL="${JRE_URL}.sha256.txt"
APALACHE_URL="https://github.com/apalache-mc/apalache/releases/download/v${APALACHE_VERSION}/${APALACHE_ASSET}"
APALACHE_SHA_URL="https://github.com/apalache-mc/apalache/releases/download/v${APALACHE_VERSION}/sha256sum.txt"

# A fresh private directory every run; set SPIKE_PARENT to choose where it goes.
SPIKE_PARENT="${SPIKE_PARENT:-${TMPDIR:-/tmp}}"
SPIKE_PARENT="${SPIKE_PARENT%/}"  # macOS TMPDIR ends in "/"; an interior "//" breaks Quint (E7)
SPIKE_DIR="$(mktemp -d "$SPIKE_PARENT/smolquint-spike-0011.XXXXXX")"
echo "SPIKE_DIR=$SPIKE_DIR"
mkdir -p "$SPIKE_DIR/dl" "$SPIKE_DIR/bin" "$SPIKE_DIR/jre" "$SPIKE_DIR/quint_home" "$SPIKE_DIR/specs"

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

verify_sha256() {
  local file="$1" expected="$2" actual
  actual="$(sha256_file "$file")"
  if [ "$actual" != "$expected" ]; then
    echo "SHA-256 MISMATCH for $file: expected $expected, got $actual" >&2
    return 1
  fi
  echo "SHA-256 OK: $(basename "$file") = $actual"
}

free_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()'
}

cat > "$SPIKE_DIR/specs/counter.qnt" <<'EOF'
module counter {
  var x: int
  action init = x' = 0
  action step = { if (x < 3) x' = x + 1 else x' = 3 }
  val inv_ok = x >= 0 and x <= 3
  val inv_bad = x < 2
  val inv_bad_2 = x < 3
  val obs_hit = x == 2
  val obs_miss = x == 99
  run passTest = init.then(step).expect(x == 1)
  run failTest = init.then(step).expect(x == 99)
}
EOF

cat > "$SPIKE_DIR/specs/deadlock.qnt" <<'EOF'
module deadlock {
  var x: int
  action init = x' = 0
  action step = all { x < 1, x' = x + 1 }
  val inv_ok = x >= 0
}
EOF

cat > "$SPIKE_DIR/specs/type_err.qnt" <<'EOF'
module type_err {
  val bad: int = "not an int"
}
EOF

cat > "$SPIKE_DIR/specs/parse_err.qnt" <<'EOF'
module parse_err {
  val broken = (
}
EOF

cat > "$SPIKE_DIR/specs/apalache_err.qnt" <<'EOF'
module apalache_err {
  var x: int
  action init = x' = 0
  action step = x' = x
  val inv_bad_backend = Int.exists(n => n == x)
}
EOF
```

### E1: Standalone Quint 0.35.0 binary without Node

```bash
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$SPIKE_DIR/dl/$QUINT_ASSET" "$QUINT_URL"
verify_sha256 "$SPIKE_DIR/dl/$QUINT_ASSET" "$QUINT_SHA256"
cp "$SPIKE_DIR/dl/$QUINT_ASSET" "$SPIKE_DIR/bin/quint"
chmod 0755 "$SPIKE_DIR/bin/quint"
file "$SPIKE_DIR/bin/quint"

mkdir -p "$SPIKE_DIR/e1_empty_path" "$SPIKE_DIR/e1_home" "$SPIKE_DIR/e1_qh" "$SPIKE_DIR/e1_tmp"
env -i PATH="$SPIKE_DIR/e1_empty_path" HOME="$SPIKE_DIR/e1_home" TMPDIR="$SPIKE_DIR/e1_tmp" QUINT_HOME="$SPIKE_DIR/e1_qh" \
  "$SPIKE_DIR/bin/quint" --version
env -i PATH="$SPIKE_DIR/e1_empty_path" HOME="$SPIKE_DIR/e1_home" TMPDIR="$SPIKE_DIR/e1_tmp" QUINT_HOME="$SPIKE_DIR/e1_qh" \
  "$SPIKE_DIR/bin/quint" typecheck "$SPIKE_DIR/specs/counter.qnt"
echo "E1 typecheck counter.qnt exit=0"
set +e
env -i PATH="$SPIKE_DIR/e1_empty_path" HOME="$SPIKE_DIR/e1_home" TMPDIR="$SPIKE_DIR/e1_tmp" QUINT_HOME="$SPIKE_DIR/e1_qh" \
  "$SPIKE_DIR/bin/quint" typecheck "$SPIKE_DIR/specs/type_err.qnt" >/dev/null 2>&1
echo "E1 typecheck type_err.qnt exit=$?"
set -e
echo "E1 files created in HOME/QUINT_HOME/TMPDIR: $(find "$SPIKE_DIR/e1_home" "$SPIKE_DIR/e1_qh" "$SPIKE_DIR/e1_tmp" -mindepth 1 | wc -l | tr -d ' ')"
```

- **Observed (`linux-x86_64`):**
  - `SHA-256 OK: quint-linux-amd64 = 97168714b661bda7383383f1104e1482d2fc5bda245ac8f49d292c17464c0b39`
  - `ELF 64-bit LSB pie executable, x86-64, dynamically linked` (`ldd`/`objdump`: standard glibc up to `GLIBC_2.27`, `libm`, `libdl`, `libpthread`, `librt`, `libgcc_s`)
  - `--version` printed `0.35.0` (exit `0`) with empty `PATH` (no `node`, `npm`, or `deno`)
  - `typecheck counter.qnt` exited `0`; `typecheck type_err.qnt` exited `1`
  - `E1 files created in HOME/QUINT_HOME/TMPDIR: 0`
- **Observed (`darwin-arm64`, macOS 26.4 on Apple Silicon):**
  - `SHA-256 OK: quint-macos-arm64 = 1d4a83e1a13d6b13a35a8b51a952ab16419e372ee7c3507b69e869abd1b0d7aa`
  - `file`: `Mach-O 64-bit executable arm64`; downloaded with `curl`, so no quarantine attribute and no Gatekeeper prompt
  - `--version` printed `0.35.0` with an empty `PATH`; `typecheck counter.qnt` exited `0`; `typecheck type_err.qnt` exited `1`
  - `E1 files created in HOME/QUINT_HOME/TMPDIR: 0`

### E2: Pinned Eclipse Temurin 21 JRE and checksum verification

```bash
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$SPIKE_DIR/dl/$JRE_ASSET" "$JRE_URL"
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$SPIKE_DIR/dl/${JRE_ASSET}.sha256.txt" "$JRE_SHA_URL"
verify_sha256 "$SPIKE_DIR/dl/$JRE_ASSET" "$JRE_SHA256"
UPSTREAM_JRE_SHA="$(awk '{print $1}' "$SPIKE_DIR/dl/${JRE_ASSET}.sha256.txt")"
[ "$UPSTREAM_JRE_SHA" = "$JRE_SHA256" ] || { echo "Upstream .sha256.txt $UPSTREAM_JRE_SHA does not match pin" >&2; exit 1; }
echo "Upstream .sha256.txt matches pin: $UPSTREAM_JRE_SHA"

cp "$SPIKE_DIR/dl/$JRE_ASSET" "$SPIKE_DIR/dl/tampered.tar.gz"
printf 'X' >> "$SPIKE_DIR/dl/tampered.tar.gz"
if verify_sha256 "$SPIKE_DIR/dl/tampered.tar.gz" "$JRE_SHA256" 2>/dev/null; then
  echo "ERROR: tampered archive unexpectedly passed!" >&2; exit 1
else
  echo "Tamper check: mismatch rejected as expected"
fi
rm -f "$SPIKE_DIR/dl/tampered.tar.gz"

tar -xzf "$SPIKE_DIR/dl/$JRE_ASSET" -C "$SPIKE_DIR/jre"
JAVA_BIN="$SPIKE_DIR/jre/$JRE_BIN_REL"
env -i PATH="$JAVA_BIN" "$JAVA_BIN/java" -version 2>&1
```

- **Observed (`linux-x86_64`):**
  - `SHA-256 OK: OpenJDK21U-jre_x64_linux_hotspot_21.0.13.1_2.tar.gz = 18f44fab9065217f3ba61d0eef8a7b5f3c3713aa7293001b0d4ac10ede3850f0`
  - Upstream `.sha256.txt`, Adoptium API v3, and GitHub release asset digest all match the pin
  - Tamper check rejected the 1-byte mutation as expected
  - `env -i PATH="$JAVA_BIN" "$JAVA_BIN/java" -version` printed `openjdk version "21.0.13.1" 2026-11-17 LTS` / `OpenJDK Runtime Environment Temurin-21.0.13.1+2 (build 21.0.13.1+2-LTS)` (`ldd` links only `libjli.so`, `libpthread`, `libdl`, `libc`)
- **Observed (`darwin-arm64`):**
  - `SHA-256 OK: OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz = 848feb1906c7de79de4f8391636042193fbd46eff86e26299506c4656f62c260`, and the upstream `.sha256.txt` matches the pin
  - Tamper check rejected the 1-byte mutation as expected
  - `java -version` from `jdk-21.0.13.1+2-jre/Contents/Home/bin` printed `openjdk version "21.0.13.1" 2026-11-17 LTS` / `OpenJDK Runtime Environment Temurin-21.0.13.1+2 (build 21.0.13.1+2-LTS)`

### E3: Pre-installed evaluator and Apalache in read-only `QUINT_HOME` with zero runtime downloads

```bash
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$SPIKE_DIR/dl/$EVAL_ASSET" "$EVAL_URL"
verify_sha256 "$SPIKE_DIR/dl/$EVAL_ASSET" "$EVAL_SHA256"
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$SPIKE_DIR/dl/$APALACHE_ASSET" "$APALACHE_URL"
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o "$SPIKE_DIR/dl/apalache-sha256sum.txt" "$APALACHE_SHA_URL"
verify_sha256 "$SPIKE_DIR/dl/$APALACHE_ASSET" "$APALACHE_SHA256"
UPSTREAM_AP_SHA="$(awk '$2 == "apalache.tgz" {print $1}' "$SPIKE_DIR/dl/apalache-sha256sum.txt")"
[ "$UPSTREAM_AP_SHA" = "$APALACHE_SHA256" ] || { echo "Upstream sha256sum.txt $UPSTREAM_AP_SHA does not match pin" >&2; exit 1; }
echo "Upstream Apalache sha256sum.txt matches pin: $UPSTREAM_AP_SHA"

echo "Evaluator tar members: $(tar -tzf "$SPIKE_DIR/dl/$EVAL_ASSET" | tr '\n' ' ')"
mkdir -p "$SPIKE_DIR/quint_home/rust-evaluator-${EVALUATOR_VERSION}" "$SPIKE_DIR/quint_home/apalache-dist-${APALACHE_VERSION}"
tar -xzf "$SPIKE_DIR/dl/$EVAL_ASSET" -C "$SPIKE_DIR/quint_home/rust-evaluator-${EVALUATOR_VERSION}"
tar -xzf "$SPIKE_DIR/dl/$APALACHE_ASSET" -C "$SPIKE_DIR/quint_home/apalache-dist-${APALACHE_VERSION}"
chmod -R a-w "$SPIKE_DIR/quint_home"

mkdir -p "$SPIKE_DIR/e3_decoy" "$SPIKE_DIR/e3_home" "$SPIKE_DIR/e3_tmp" "$SPIKE_DIR/e3_cwd"
printf '#!/bin/sh\necho "DECOY JAVA CALLED" >&2\nexit 99\n' > "$SPIKE_DIR/e3_decoy/java"
chmod 0755 "$SPIKE_DIR/e3_decoy/java"
RUN_PATH="$JAVA_BIN:$SPIKE_DIR/e3_decoy:/usr/bin:/bin"

env -i PATH="$RUN_PATH" HOME="$SPIKE_DIR/e3_home" TMPDIR="$SPIKE_DIR/e3_tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
  HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
  "$SPIKE_DIR/bin/quint" run --main=counter --invariant=inv_ok --max-steps=5 --max-samples=10 "$SPIKE_DIR/specs/counter.qnt" >/dev/null
echo "E3 quint run exit=0"

env -i PATH="$RUN_PATH" HOME="$SPIKE_DIR/e3_home" TMPDIR="$SPIKE_DIR/e3_tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
  HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
  "$SPIKE_DIR/bin/quint" test --main=counter --match=passTest "$SPIKE_DIR/specs/counter.qnt" >/dev/null
echo "E3 quint test exit=0"

PORT="$(free_port)"
(
  cd "$SPIKE_DIR/e3_cwd"
  env -i PATH="$RUN_PATH" HOME="$SPIKE_DIR/e3_home" TMPDIR="$SPIKE_DIR/e3_tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
    JAVA_HOME="/nonexistent-java-home" \
    HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
    "$SPIKE_DIR/bin/quint" verify --main=counter --invariant=inv_ok --max-steps=5 \
    --server-endpoint="127.0.0.1:$PORT" "$SPIKE_DIR/specs/counter.qnt" >/dev/null
)
echo "E3 quint verify exit=0 (port=$PORT)"
echo "E3 files in HOME: $(find "$SPIKE_DIR/e3_home" -mindepth 1 | wc -l | tr -d ' ')"
echo "E3 _apalache-out created in e3_cwd: $([ -d "$SPIKE_DIR/e3_cwd/_apalache-out" ] && echo yes || echo no)"
```

- **Observed (`linux-x86_64`):**
  - `SHA-256 OK: quint_evaluator-x86_64-unknown-linux-gnu.tar.gz = 774020b648a887f511d040fd564a8223c62a996b80f8dc50ea24d8630235be51` (single tar member `quint_evaluator`; `objdump` max `GLIBC_2.30`)
  - `SHA-256 OK: apalache.tgz = 8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2` (matches upstream `sha256sum.txt`)
  - `E3 quint run exit=0`, `E3 quint test exit=0`, `E3 quint verify exit=0 (port=55639)`—all completely offline against read-only `QUINT_HOME`, using pinned Temurin Java (decoy `java` never called, `JAVA_HOME=/nonexistent-java-home` ignored)
  - `E3 files in HOME: 0`; `E3 _apalache-out created in e3_cwd: yes` (confirming Apalache writes `_apalache-out/` into `cwd`)
- **Observed (`darwin-arm64`):**
  - `SHA-256 OK: quint_evaluator-aarch64-apple-darwin.tar.gz = cc016a73031f8717f7c7b9f2a54eb21b15d58b2a1f1ee7f1750a225e00a76672` (single member `quint_evaluator`)
  - `SHA-256 OK: apalache.tgz = 8ac8488422c30d552735bae11b92a2d014d8e02e8608702acc08f9a2d8a9abb2` (matches upstream `sha256sum.txt`)
  - `E3 quint run exit=0`, `E3 quint test exit=0`, `E3 quint verify exit=0`, all offline against the read-only `QUINT_HOME` with the decoy `java` never called
  - `E3 files in HOME: 0`; `E3 _apalache-out created in e3_cwd: yes`
  - Apalache's JVM printed a `com.google.protobuf.GeneratedMessage warnPre22Gencode` warning on stderr during a passing `verify`, which is one more reason stderr text is not a pass/fail signal

### E4: Version mapping (Quint to evaluator and Apalache) without reading Quint's JavaScript

```bash
"$SPIKE_DIR/bin/quint" verify --help | grep -A 2 -- '--apalache-version'
"$SPIKE_DIR/bin/quint" compile --help | grep -A 2 -- '--apalache-version'

mkdir -p "$SPIKE_DIR/e4_empty_qh" "$SPIKE_DIR/e4_home" "$SPIKE_DIR/e4_tmp" "$SPIKE_DIR/e4_cwd"
chmod 0555 "$SPIKE_DIR/e4_empty_qh"
set +e
env -i PATH="/usr/bin:/bin" HOME="$SPIKE_DIR/e4_home" TMPDIR="$SPIKE_DIR/e4_tmp" QUINT_HOME="$SPIKE_DIR/e4_empty_qh" \
  HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" \
  "$SPIKE_DIR/bin/quint" test --main=counter --match=passTest "$SPIKE_DIR/specs/counter.qnt" \
  >"$SPIKE_DIR/e4_eval.out" 2>"$SPIKE_DIR/e4_eval.err"
echo "E4b empty QUINT_HOME test exit=$?; line: $(grep -m1 'Fetching Rust evaluator' "$SPIKE_DIR/e4_eval.out" || true)"

mkdir -p "$SPIKE_DIR/e4_wrong_qh/rust-evaluator-v0.7.1"
cp "$SPIKE_DIR/quint_home/rust-evaluator-${EVALUATOR_VERSION}/quint_evaluator" "$SPIKE_DIR/e4_wrong_qh/rust-evaluator-v0.7.1/"
chmod -R a-w "$SPIKE_DIR/e4_wrong_qh"
env -i PATH="/usr/bin:/bin" HOME="$SPIKE_DIR/e4_home" TMPDIR="$SPIKE_DIR/e4_tmp" QUINT_HOME="$SPIKE_DIR/e4_wrong_qh" \
  HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" \
  "$SPIKE_DIR/bin/quint" test --main=counter --match=passTest "$SPIKE_DIR/specs/counter.qnt" \
  >"$SPIKE_DIR/e4_wrong.out" 2>"$SPIKE_DIR/e4_wrong.err"
echo "E4c wrong evaluator dir test exit=$?; line: $(grep -m1 'Fetching Rust evaluator' "$SPIKE_DIR/e4_wrong.out" || true)"

PORT="$(free_port)"
(
  cd "$SPIKE_DIR/e4_cwd"
  env -i PATH="$JAVA_BIN:/usr/bin:/bin" HOME="$SPIKE_DIR/e4_home" TMPDIR="$SPIKE_DIR/e4_tmp" QUINT_HOME="$SPIKE_DIR/e4_empty_qh" \
    HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
    "$SPIKE_DIR/bin/quint" verify --main=counter --invariant=inv_ok --max-steps=5 \
    --server-endpoint="127.0.0.1:$PORT" "$SPIKE_DIR/specs/counter.qnt" \
    >"$SPIKE_DIR/e4_ap.out" 2>"$SPIKE_DIR/e4_ap.err"
)
echo "E4d empty QUINT_HOME verify exit=$?; line: $(grep -m1 'apalache-dist-' "$SPIKE_DIR/e4_ap.err" || true)"
set -e
```

- **Observed (`linux-x86_64`):**
  - `E4a`: both `quint verify --help` and `quint compile --help` printed `--apalache-version ... [string] [default: "0.62.4"]`
  - `E4b`: `exit=1`; stdout printed `Fetching Rust evaluator v0.8.0...` (and `[QNT516] Release v0.8.0 not found: TypeError: fetch failed`)
  - `E4c`: `exit=1`; wrong directory `rust-evaluator-v0.7.1` was ignored and stdout still printed `Fetching Rust evaluator v0.8.0...`
  - `E4d`: `exit=1`; stderr printed `EACCES: permission denied, mkdir '/tmp/smolquint-spike-0011/e4_empty_qh/apalache-dist-0.62.4'`
- **Observed (`darwin-arm64`):** identical to Linux. `E4a` printed `[default: "0.62.4"]` for both `verify --help` and `compile --help`; `E4b` and `E4c` exited `1` printing `Fetching Rust evaluator v0.8.0...`; `E4d` exited `1` with `EACCES: permission denied, mkdir '.../e4_empty_qh/apalache-dist-0.62.4'`.

### E5: Pass/fail signal matrix (`typecheck`, `test`, `run`, `verify`)

```bash
mkdir -p "$SPIKE_DIR/e5/home" "$SPIKE_DIR/e5/tmp" "$SPIKE_DIR/e5/cwd" "$SPIKE_DIR/e5/nojava_bin"
for cmd in env sh bash dirname readlink mkdir mktemp rm; do
  ln -sf "$(command -v "$cmd")" "$SPIKE_DIR/e5/nojava_bin/$cmd"
done

run_e5() {
  local name="$1" kind="$2" path_env="$3"
  shift 3
  local rc_plain rc_out p1 p2
  set +e
  if [ "$kind" = "verify" ]; then
    p1="$(free_port)"
    p2="$(free_port)"
    (
      cd "$SPIKE_DIR/e5/cwd"
      env -i PATH="$path_env" HOME="$SPIKE_DIR/e5/home" TMPDIR="$SPIKE_DIR/e5/tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
        HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
        "$SPIKE_DIR/bin/quint" verify --server-endpoint="127.0.0.1:$p1" --apalache-version="$APALACHE_VERSION" "$@" \
        >"$SPIKE_DIR/e5/${name}.plain.out" 2>"$SPIKE_DIR/e5/${name}.plain.err"
    )
    rc_plain=$?
    (
      cd "$SPIKE_DIR/e5/cwd"
      env -i PATH="$path_env" HOME="$SPIKE_DIR/e5/home" TMPDIR="$SPIKE_DIR/e5/tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
        HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
        "$SPIKE_DIR/bin/quint" verify --server-endpoint="127.0.0.1:$p2" --apalache-version="$APALACHE_VERSION" "$@" \
        --out="$SPIKE_DIR/e5/${name}.json" \
        >"$SPIKE_DIR/e5/${name}.out.out" 2>"$SPIKE_DIR/e5/${name}.out.err"
    )
    rc_out=$?
  else
    (
      cd "$SPIKE_DIR/e5/cwd"
      env -i PATH="$path_env" HOME="$SPIKE_DIR/e5/home" TMPDIR="$SPIKE_DIR/e5/tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
        HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
        "$SPIKE_DIR/bin/quint" "$kind" "$@" \
        >"$SPIKE_DIR/e5/${name}.plain.out" 2>"$SPIKE_DIR/e5/${name}.plain.err"
    )
    rc_plain=$?
    (
      cd "$SPIKE_DIR/e5/cwd"
      env -i PATH="$path_env" HOME="$SPIKE_DIR/e5/home" TMPDIR="$SPIKE_DIR/e5/tmp" QUINT_HOME="$SPIKE_DIR/quint_home" \
        HTTP_PROXY="http://127.0.0.1:1" HTTPS_PROXY="http://127.0.0.1:1" NO_PROXY="localhost,127.0.0.1" \
        "$SPIKE_DIR/bin/quint" "$kind" "$@" --out="$SPIKE_DIR/e5/${name}.json" \
        >"$SPIKE_DIR/e5/${name}.out.out" 2>"$SPIKE_DIR/e5/${name}.out.err"
    )
    rc_out=$?
  fi
  set -e
  python3 - "$name" "$rc_plain" "$rc_out" "$SPIKE_DIR/e5/${name}.json" <<'PY'
import json, os, sys
name, rc_plain, rc_out, jpath = sys.argv[1:5]
if os.path.exists(jpath):
    d = json.load(open(jpath))
    row = (
        name, rc_plain, rc_out,
        d.get("stage"), d.get("status"), d.get("message"),
        d.get("failed"), d.get("violated"), d.get("reached"),
        "trace" in d and d["trace"] is not None,
    )
else:
    row = (name, rc_plain, rc_out, "(no --out)", None, None, None, None, None, False)
print(" | ".join(str(x) for x in row))
PY
}

GOOD_PATH="$JAVA_BIN:/usr/bin:/bin"
NOJAVA_PATH="$SPIKE_DIR/e5/nojava_bin"
echo "case | rc_plain | rc_out | stage | status | message | failed | violated | reached | has_trace"
run_e5 tc_ok               typecheck "$GOOD_PATH"   "$SPIKE_DIR/specs/counter.qnt"
run_e5 tc_type_err         typecheck "$GOOD_PATH"   "$SPIKE_DIR/specs/type_err.qnt"
run_e5 tc_parse_err        typecheck "$GOOD_PATH"   "$SPIKE_DIR/specs/parse_err.qnt"
run_e5 tc_missing          typecheck "$GOOD_PATH"   "$SPIKE_DIR/specs/no_such.qnt"
run_e5 test_pass           test      "$GOOD_PATH"   --main=counter --match=passTest "$SPIKE_DIR/specs/counter.qnt"
run_e5 test_fail           test      "$GOOD_PATH"   --main=counter --match=failTest "$SPIKE_DIR/specs/counter.qnt"
run_e5 test_no_match       test      "$GOOD_PATH"   --main=counter --match=noSuchTest "$SPIKE_DIR/specs/counter.qnt"
run_e5 test_type_err       test      "$GOOD_PATH"   "$SPIKE_DIR/specs/type_err.qnt"
run_e5 run_ok              run       "$GOOD_PATH"   --main=counter --invariant=inv_ok --max-steps=5 --max-samples=10 "$SPIKE_DIR/specs/counter.qnt"
run_e5 run_viol            run       "$GOOD_PATH"   --main=counter --invariant=inv_bad --max-steps=5 --max-samples=10 "$SPIKE_DIR/specs/counter.qnt"
run_e5 run_bad_inv         run       "$GOOD_PATH"   --main=counter --invariant=no_such_inv --max-steps=5 --max-samples=10 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_ok           verify    "$GOOD_PATH"   --main=counter --invariant=inv_ok --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_viol_one     verify    "$GOOD_PATH"   --main=counter --invariant=inv_bad --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_viol_multi   verify    "$GOOD_PATH"   --main=counter --invariants inv_ok inv_bad inv_bad_2 --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_deadlock     verify    "$GOOD_PATH"   --main=deadlock --invariant=inv_ok --max-steps=5 "$SPIKE_DIR/specs/deadlock.qnt"
run_e5 verify_obs_hit      verify    "$GOOD_PATH"   --main=counter --no-invariant --observation=obs_hit --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_obs_miss     verify    "$GOOD_PATH"   --main=counter --no-invariant --observation=obs_miss --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_bad_inv      verify    "$GOOD_PATH"   --main=counter --invariant=no_such_inv --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
run_e5 verify_type_err     verify    "$GOOD_PATH"   --max-steps=5 "$SPIKE_DIR/specs/type_err.qnt"
run_e5 verify_apalache_err verify    "$GOOD_PATH"   --main=apalache_err --invariant=inv_bad_backend --max-steps=2 "$SPIKE_DIR/specs/apalache_err.qnt"
run_e5 verify_no_java      verify    "$NOJAVA_PATH" --main=counter --invariant=inv_ok --max-steps=5 "$SPIKE_DIR/specs/counter.qnt"
```

- **Observed (`linux-x86_64`):**

  | Case | Exit (plain / `--out`) | `--out` `stage` | `--out` `status` | `--out` `message` | `--out` `failed` / `reached` | `--out` `trace` | Key plain stdout/stderr |
  | --- | --- | --- | --- | --- | --- | --- | --- |
  | `tc_ok` | `0` / `0` | `typechecking` | — | — | — | no | (empty) |
  | `tc_type_err` | `1` / `1` | `typechecking` | — | `typechecking failed` | — | no | `Error [QNT000]` + `error: typechecking failed` |
  | `tc_parse_err` | `1` / `1` | `parsing` | — | `parsing failed` | — | no | `Error [QNT000]` + `error: parsing failed` |
  | `tc_missing` | `1` / `1` | `loading` | — | `file ... does not exist` | — | no | `error: file ... does not exist` |
  | `test_pass` | `0` / `0` | `testing` | — | — | `failed: []` (`passed: ["passTest"]`) | no | `ok passTest passed 1 test(s)` |
  | `test_fail` | `1` / `1` | `testing` | — | `Tests failed` | `failed: ["failTest"]` | no | `1) failTest failed` + `error: Tests failed` |
  | `test_no_match` | `1` / `1` | `testing` | — | `no tests matched --match 'noSuchTest'...` | `failed: []` | no | `error: no tests matched ...` |
  | `test_type_err` | `1` / `1` | `typechecking` | — | `typechecking failed` | — | no | `error: typechecking failed` |
  | `run_ok` | `0` / `0` | `running` | `ok` | — | — | yes | `[ok] No violation found` |
  | `run_viol` | `1` / `1` | `running` | `violation` | `Invariant violated` | — | yes | `[violation] Found an issue` + `❌ inv_bad` |
  | `run_bad_inv` | `1` / `1` | `running` | — | `Argument error` | — | no | `[QNT404]` + `error: Argument error` |
  | `verify_ok` | `0` / `0` | `verifying` | `ok` | — | — | no | `[ok] No violation found` |
  | `verify_viol_one` | `1` / `1` | `verifying` | `violation` | `found a counterexample` | — | yes | `[violation] Found an issue` + `error: found a counterexample` |
  | `verify_viol_multi` | `1` / `1` | `verifying` | `violation` | `found a counterexample` | `violated: null` | yes | `[violation] Found an issue` + `❌ inv_bad` |
  | `verify_deadlock` | `1` / `1` | `verifying` | `violation` | `reached a deadlock` | — | yes | `[violation] Found an issue` + `error: reached a deadlock` |
  | `verify_obs_hit` | `0` / `0` | `verifying` | `observed` | — | `reached: ["obs_hit"]` | yes | `[observed] Observed obs_hit...` |
  | `verify_obs_miss` | `1` / `1` | `verifying` | `not observed` | `Observation not reached` | — | no | `[not observed] ...` + `error: Observation not reached` |
  | `verify_bad_inv` | `1` / `1` | `typechecking` | — | `Argument error` | — | no | `[QNT404]` + `error: Argument error` |
  | `verify_type_err` | `1` / `1` | `typechecking` | — | `typechecking failed` | — | no | `error: typechecking failed` |
  | `verify_apalache_err` | `1` / `1` | `verifying` | `failure` | `Expansion of InfSet[CellTFrom(Int)] is not supported yet` | — | no | `error: Expansion of InfSet[...] is not supported yet` |
  | `verify_no_java` | `1` / `1` | `(no --out)` | — | — | — | no | plain stderr: `exec: java: not found`; `--out` stderr: (empty) |

- **Observed (`darwin-arm64`):** identical to the Linux table in all 21 cases: the same exit codes, and the same `stage`, `status`, `message`, `failed` and `reached` values in `--out`.

### E7: `TMPDIR` path shape (found by the coordinator while rerunning on macOS arm64)

Run after `E3` and before `E6` (which removes `$SPIKE_DIR`).

```bash
mkdir -p "$SPIKE_DIR/e7_tmp" "$SPIKE_DIR/e7_home"
for t in "$SPIKE_DIR/e7_tmp" "$SPIKE_DIR/e7_tmp/" "$SPIKE_DIR//e7_tmp"; do
  set +e
  env -i PATH="/usr/bin:/bin" HOME="$SPIKE_DIR/e7_home" TMPDIR="$t" QUINT_HOME="$SPIKE_DIR/quint_home" \
    "$SPIKE_DIR/bin/quint" typecheck "$SPIKE_DIR/specs/counter.qnt" >/dev/null 2>"$SPIKE_DIR/e7.err"
  rc=$?
  set -e
  echo "E7 TMPDIR=$t exit=$rc $(grep -o -m1 'Cannot find module' "$SPIKE_DIR/e7.err" || true)"
done
```

- **Observed (`darwin-arm64`):** the normalized path and the trailing-slash path exited `0`; the path with an interior `//` exited `1` with `error: Uncaught (in promise) Error: Cannot find module '.../deno-compile-quint/node_modules/.deno/@informalsystems+quint...'`. The same failure occurred with `TMPDIR=/tmp//sq`, and the binary's own path containing `//` did not matter.
- **Observed (`linux-x86_64`):** not run; the live CI job for ticket 03 covers it.

### E6: Apalache server teardown under `SIGTERM`, `SIGINT`, and process-group `SIGTERM`

```bash
python3 - "$SPIKE_DIR" "$JAVA_BIN" "$APALACHE_VERSION" <<'PY'
import os, signal, socket, subprocess, sys, time

spike_dir, java_bin, ap_ver = sys.argv[1:4]
quint = os.path.join(spike_dir, "bin", "quint")
qh = os.path.join(spike_dir, "quint_home")
out = os.path.join(spike_dir, "e6")
for sub in ("home", "tmp", "cwd"):
    os.makedirs(os.path.join(out, sub), exist_ok=True)

def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p

def find_apalache_pids(port):
    res = subprocess.run(
        ["pgrep", "-u", str(os.getuid()), "-f", f"apalache.jar server --port={port}"],
        capture_output=True, text=True,
    )
    return [int(line) for line in res.stdout.splitlines() if line.strip() and int(line) != os.getpid()]

def test_signal(label, sig, kill_pg):
    port = free_port()
    env = {
        "PATH": f"{java_bin}:/usr/bin:/bin",
        "HOME": os.path.join(out, "home"),
        "TMPDIR": os.path.join(out, "tmp"),
        "QUINT_HOME": qh,
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "localhost,127.0.0.1",
    }
    proc = subprocess.Popen(
        [quint, "verify", f"--server-endpoint=127.0.0.1:{port}", f"--apalache-version={ap_ver}",
         "--main=counter", "--invariant=inv_ok", "--max-steps=50",
         os.path.join(spike_dir, "specs", "counter.qnt")],
        cwd=os.path.join(out, "cwd"),
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    started = False
    for _ in range(100):
        if find_apalache_pids(port):
            started = True
            time.sleep(1.5)
            break
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    if kill_pg:
        os.killpg(proc.pid, sig)
    else:
        proc.send_signal(sig)
    try:
        rc = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        rc = "TIMEOUT"
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    time.sleep(0.5)
    leftover = find_apalache_pids(port)
    print(f"{label}: started={started} quint_rc={rc} leftover_apalache_pids={leftover}")

test_signal("direct SIGTERM to quint", signal.SIGTERM, kill_pg=False)
test_signal("direct SIGINT to quint", signal.SIGINT, kill_pg=False)
test_signal("SIGTERM to process group", signal.SIGTERM, kill_pg=True)
PY

chmod -R u+w "$SPIKE_DIR"
rm -rf "$SPIKE_DIR"
```

- **Observed (`linux-x86_64`):**
  - `direct SIGTERM to quint: started=True quint_rc=143 leftover_apalache_pids=[]`
  - `direct SIGINT to quint: started=True quint_rc=TIMEOUT leftover_apalache_pids=[]`
  - `SIGTERM to process group: started=True quint_rc=143 leftover_apalache_pids=[]`
- **Observed (`darwin-arm64`):** identical to Linux.
  - `direct SIGTERM to quint: started=True quint_rc=143 leftover_apalache_pids=[]`
  - `direct SIGINT to quint: started=True quint_rc=TIMEOUT leftover_apalache_pids=[]`
  - `SIGTERM to process group: started=True quint_rc=143 leftover_apalache_pids=[]`
