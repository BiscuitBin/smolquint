# Copyright 2026 Steven Cutting
"""Dual-backend tests for Review 07 parity fixes, local TLS, offloaded deletes, and race tests."""

import contextlib
import gc
import gzip
import hashlib
import io
import os
import select
import signal
import ssl
import sys
import tarfile
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import anyio
import anyio.abc
import anyio.streams.tls
import httpx2
import pytest
import respx
from typer.testing import CliRunner

import smolquint.cli as cli_module
from smolquint.async_process import AsyncProcessRunner
from smolquint.cache import CacheInspection, CacheState, ToolCache
from smolquint.command import CommandCancelledError
from smolquint.download import (
    HttpxDownloader,
    _format_download_error,
    _resolve_proxy_for_url,
)
from smolquint.errors import DownloadError
from smolquint.fakes import FakeAsyncProcessRunner, FakeDownloader, FakeProcessRunner
from smolquint.pins import ArtifactKind, ArtifactPin, PinSet, Platform
from smolquint.process import ProcessRequest
from smolquint.verify import VERIFY_EXIT_TOOL_ERROR
from smolquint.workflows import Runtime, run_check

TLS_CLIENT_HELLO_RECORD_TYPE = b"\x16"
MAX_REDIRECTS_ALLOWED = 10
EXPECTED_TWO_INSTALLERS = 2


@dataclass(frozen=True)
class _TlsMaterial:
    """Ephemeral CA and server certs generated once per session for offline local TLS tests."""

    ca1_cert: Path
    ca2_dir: Path
    srv1_cert: Path
    srv1_key: Path
    srv2_cert: Path
    srv2_key: Path
    wrong_host_cert: Path
    wrong_host_key: Path


@dataclass(frozen=True)
class _CertSpec:
    prefix: str
    ca_cn: str
    leaf_cn: str
    san: str


@dataclass(frozen=True)
class _LeafSpec:
    prefix: str
    cn: str
    san: str
    ca_cert: Path
    ca_key: Path


_CACHED_TLS: _TlsMaterial | None = None


def _listener_port(listener: anyio.TypedAttributeProvider) -> int:
    """Return the bound loopback port of an AnyIO TCP listener."""
    return int(listener.extra(anyio.abc.SocketAttribute.local_port))  # noqa: S610  AnyIO SocketListener.extra(), not Django ORM.


def _dir_entries(path: Path) -> list[str]:
    return sorted(entry.name for entry in path.iterdir()) if path.exists() else []


def _read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def _open_fd_count() -> int:
    for fd_dir in (Path("/proc/self/fd"), Path("/dev/fd")):
        if fd_dir.is_dir():
            return len(list(fd_dir.iterdir()))
    msg = "Neither /proc/self/fd nor /dev/fd exists on this platform"
    raise RuntimeError(msg)


def _wait_fd_byte(fd: int, timeout_seconds: float = 5.0) -> None:
    ready, _, _ = select.select([fd], [], [], timeout_seconds)
    if not ready:
        msg = f"Timed out waiting for readiness byte on fd {fd}"
        raise TimeoutError(msg)
    os.read(fd, 1)


def _write_byte_quietly(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.write(fd, b"1")


def _close_fds(fds: tuple[int, ...]) -> None:
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


async def _run_openssl(runner: AsyncProcessRunner, *args: str) -> str:
    # macOS ships LibreSSL as /usr/bin/openssl, which signs with SHA-1 unless `-sha256` is
    # passed; Python 3.13+ strict verification rejects SHA-1 signatures.
    res = await runner.run(ProcessRequest(argv=("openssl", *args), timeout_seconds=15.0))
    assert res.returncode == 0, f"openssl {' '.join(args)} failed: {res.stderr}"
    return res.stdout.strip()


async def _generate_named_curve_ec_key(runner: AsyncProcessRunner, key_path: Path) -> None:
    """Generate a P-256 EC private key encoded with the named-curve OID (no explicit params)."""
    await _run_openssl(
        runner,
        "ecparam",
        "-name",
        "prime256v1",
        "-param_enc",
        "named_curve",
        "-genkey",
        "-noout",
        "-out",
        str(key_path),
    )


async def _assert_named_curve_cert(runner: AsyncProcessRunner, cert_path: Path) -> None:
    """Confirm `cert_path` uses named curve `prime256v1` with no explicit ECC parameters."""
    cert_text = await _run_openssl(runner, "x509", "-noout", "-text", "-in", str(cert_path))
    assert "ASN1 OID: prime256v1" in cert_text, cert_text
    assert "Field Type:" not in cert_text, cert_text


async def _sign_leaf(
    runner: AsyncProcessRunner,
    work_dir: Path,
    spec: _LeafSpec,
) -> tuple[Path, Path]:
    leaf_key = work_dir / f"{spec.prefix}.key"
    leaf_csr = work_dir / f"{spec.prefix}.csr"
    leaf_cert = work_dir / f"{spec.prefix}.pem"
    ext_file = work_dir / f"{spec.prefix}.ext"
    ext_file.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        f"subjectAltName={spec.san}\n",
        encoding="utf-8",
    )
    await _generate_named_curve_ec_key(runner, leaf_key)
    await _run_openssl(
        runner,
        "req",
        "-new",
        "-key",
        str(leaf_key),
        "-out",
        str(leaf_csr),
        "-subj",
        f"/CN={spec.cn}",
    )
    await _run_openssl(
        runner,
        "x509",
        "-req",
        "-in",
        str(leaf_csr),
        "-CA",
        str(spec.ca_cert),
        "-CAkey",
        str(spec.ca_key),
        "-CAcreateserial",
        "-sha256",
        "-out",
        str(leaf_cert),
        "-days",
        "1",
        "-extfile",
        str(ext_file),
    )
    await _assert_named_curve_cert(runner, leaf_cert)
    return leaf_cert, leaf_key


async def _generate_ca_and_leaf(
    runner: AsyncProcessRunner,
    work_dir: Path,
    spec: _CertSpec,
) -> tuple[Path, Path, Path, Path]:
    ca_key = work_dir / f"{spec.prefix}-ca.key"
    ca_csr = work_dir / f"{spec.prefix}-ca.csr"
    ca_cert = work_dir / f"{spec.prefix}-ca.pem"
    ca_ext = work_dir / f"{spec.prefix}-ca.ext"
    ca_ext.write_text(
        "basicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid:always,issuer\n",
        encoding="utf-8",
    )
    await _generate_named_curve_ec_key(runner, ca_key)
    await _run_openssl(
        runner,
        "req",
        "-new",
        "-key",
        str(ca_key),
        "-out",
        str(ca_csr),
        "-subj",
        f"/CN={spec.ca_cn}",
    )
    await _run_openssl(
        runner,
        "x509",
        "-req",
        "-in",
        str(ca_csr),
        "-signkey",
        str(ca_key),
        "-sha256",
        "-out",
        str(ca_cert),
        "-days",
        "1",
        "-extfile",
        str(ca_ext),
    )
    await _assert_named_curve_cert(runner, ca_cert)
    leaf_cert, leaf_key = await _sign_leaf(
        runner,
        work_dir,
        _LeafSpec(f"{spec.prefix}-leaf", spec.leaf_cn, spec.san, ca_cert, ca_key),
    )
    return ca_cert, ca_key, leaf_cert, leaf_key


async def _ensure_tls_material(tmp_path_factory: pytest.TempPathFactory) -> _TlsMaterial:
    """Lazily generate ephemeral CA1, CA2 (hashed dir), and leaf certs once per test session."""
    global _CACHED_TLS  # noqa: PLW0603  Session-cached ephemeral TLS certs avoid repeated keygen.
    if _CACHED_TLS is not None:
        return _CACHED_TLS

    work_dir = tmp_path_factory.mktemp("local-tls-certs")
    runner = AsyncProcessRunner()
    ca1_cert, ca1_key, srv1_cert, srv1_key = await _generate_ca_and_leaf(
        runner,
        work_dir,
        _CertSpec("ca1", "Smolquint Test CA 1", "127.0.0.1", "IP:127.0.0.1,DNS:localhost"),
    )
    ca2_cert, _ca2_key, srv2_cert, srv2_key = await _generate_ca_and_leaf(
        runner,
        work_dir,
        _CertSpec("ca2", "Smolquint Test CA 2", "127.0.0.1", "IP:127.0.0.1,DNS:localhost"),
    )
    ca2_dir = work_dir / "ca2-dir"
    ca2_dir.mkdir()
    ca2_hash = await _run_openssl(runner, "x509", "-hash", "-noout", "-in", str(ca2_cert))
    ca2_target = ca2_dir / "ca2.pem"
    ca2_target.write_bytes(ca2_cert.read_bytes())
    (ca2_dir / f"{ca2_hash}.0").symlink_to(ca2_target.name)

    wrong_cert, wrong_key = await _sign_leaf(
        runner,
        work_dir,
        _LeafSpec("wrong", "wrong.example.test", "DNS:wrong.example.test", ca1_cert, ca1_key),
    )

    _CACHED_TLS = _TlsMaterial(
        ca1_cert=ca1_cert,
        ca2_dir=ca2_dir,
        srv1_cert=srv1_cert,
        srv1_key=srv1_key,
        srv2_cert=srv2_cert,
        srv2_key=srv2_key,
        wrong_host_cert=wrong_cert,
        wrong_host_key=wrong_key,
    )
    return _CACHED_TLS


def _server_ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


def _http_200_bytes(payload: bytes) -> bytes:
    header = (
        f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii")
    return header + payload


def _make_tls_response_handler(
    srv_ctx: ssl.SSLContext,
    payload: bytes,
) -> Callable[[anyio.abc.SocketStream], Awaitable[None]]:
    async def _handle(sock: anyio.abc.SocketStream) -> None:
        async with sock:
            with contextlib.suppress(Exception):
                tls_sock = await anyio.streams.tls.TLSStream.wrap(
                    sock, ssl_context=srv_ctx, server_side=True
                )
                async with tls_sock:
                    await tls_sock.receive(4096)
                    await tls_sock.send(_http_200_bytes(payload))

    return _handle


def _build_deterministic_tgz(files: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for rel, (content, mode) in files.items():
            info = tarfile.TarInfo(name=rel)
            info.type = tarfile.REGTYPE
            info.size = len(content)
            info.mode = mode
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_tls_check_project(tmp_path: Path, port: int) -> tuple[Path, Runtime]:
    project = tmp_path / "tls-cancel-proj"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "a.qnt").write_text("module a {}\n", encoding="utf-8")
    (project / "smolquint.toml").write_text(
        'schema_version = 1\nspecs = ["specs/a.qnt"]\n', encoding="utf-8"
    )
    q_pin = ArtifactPin(
        name="quint",
        version="0.35.0",
        platform=Platform.LINUX_X86_64,
        url=f"https://127.0.0.1:{port}/quint",
        sha256="0" * 64,
        filename="quint",
    )
    e_pin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url=f"https://127.0.0.1:{port}/eval.tgz",
        sha256="0" * 64,
        filename="eval.tgz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    pins = PinSet.create(
        quint_version="0.35.0",
        quint={Platform.LINUX_X86_64: q_pin},
        evaluator_version="v0.8.0",
        evaluator={Platform.LINUX_X86_64: e_pin},
    )
    runtime = Runtime(
        platform=Platform.LINUX_X86_64,
        cache_dir=tmp_path / "tls-cancel-cache",
        downloader=HttpxDownloader(timeout_seconds=30.0),
        process_runner=FakeProcessRunner(),
        async_process_runner=FakeAsyncProcessRunner(),
        pins=pins,
    )
    return project, runtime


# ---------------------------------------------------------------------------
# (1) Content-Encoding: gzip raw preservation & Accept-Encoding: identity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_httpx_downloader_sends_identity_encoding_and_preserves_gzip_content_encoding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.Router,
) -> None:
    """`Accept-Encoding: identity` + `aiter_raw()` keeps `.tgz` bytes intact under gzip header."""
    _clear_proxy_env(monkeypatch)
    tgz_bytes = _build_deterministic_tgz({"quint_evaluator": (b"#!/bin/sh\necho ok\n", 0o755)})
    pin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://downloads.example.invalid/v0.8.0/quint_evaluator.tgz",
        sha256=hashlib.sha256(tgz_bytes).hexdigest(),
        filename="quint_evaluator.tgz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    route = httpx2_mock.get(pin.url).respond(
        200,
        content=tgz_bytes,
        headers={"Content-Encoding": "gzip", "Content-Type": "application/gzip"},
    )

    cache = ToolCache(cache_dir=tmp_path / "cache", downloader=HttpxDownloader())
    extracted = await cache.ensure_archive(pin, required_executables=pin.required_executables)

    assert route.called
    assert route.calls[0].request.headers["accept-encoding"] == "identity"
    assert (extracted / "quint_evaluator").read_bytes() == b"#!/bin/sh\necho ok\n"
    assert await cache.inspect(pin) == CacheInspection(state=CacheState.VALID)


# ---------------------------------------------------------------------------
# (2) Proxy & trust parity with base urllib.request / ssl.create_default_context
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_unused_http_socks_proxy_does_not_fail_https_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.Router,
) -> None:
    """An unused `HTTP_PROXY=socks5://...` must never trigger a socksio ImportError on HTTPS."""
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "socks5://127.0.0.1:1080")
    httpx2_mock.get("https://downloads.example.invalid/tool").respond(200, content=b"ok-bytes")

    dest = tmp_path / "tool.bin"
    await HttpxDownloader().download("https://downloads.example.invalid/tool", dest)
    assert dest.read_bytes() == b"ok-bytes"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_proxy",
    [
        "socks5://127.0.0.1:1080",
        "ftp://proxy.example.invalid:21",
    ],
)
async def test_active_socks_or_invalid_https_proxy_wraps_into_download_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_proxy: str,
) -> None:
    """Active `HTTPS_PROXY` errors (`ImportError`/`ValueError`) wrap cleanly in `DownloadError`."""
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", bad_proxy)

    dest = tmp_path / "out.bin"
    with pytest.raises(DownloadError, match="Failed to download"):
        await HttpxDownloader().download("https://downloads.example.invalid/tool", dest)
    assert not dest.exists()


def test_verify_cli_exits_3_on_active_socks_https_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `HTTPS_PROXY=socks5://...`, `smolquint verify` exits 3 (tool error), not exit 1."""
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1080")

    project = tmp_path / "verify-proj"
    specs = project / "specs"
    specs.mkdir(parents=True)
    (specs / "counter.qnt").write_text("module counter {}\n", encoding="utf-8")
    (project / "smolquint.toml").write_text(
        "schema_version = 1\n"
        'specs = ["specs/counter.qnt"]\n'
        "[[verify.instances]]\n"
        'name = "inst"\nspec = "specs/counter.qnt"\nmain = "counter"\n'
        'init = "init"\nstep = "step"\nmax_steps = 1\ninvariants = ["ok"]\ncanary = "bad"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("SMOLQUINT_CACHE_DIR", str(tmp_path / "empty-cache"))

    result = CliRunner(env={"COLUMNS": "200", "TERMINAL_WIDTH": "200"}).invoke(
        cli_module.app,
        ["verify"],
        prog_name="smolquint",
    )
    assert result.exit_code == VERIFY_EXIT_TOOL_ERROR, result.output
    assert "Failed to download" in result.stderr


@pytest.mark.anyio
async def test_proxy_bypass_leading_dot_apex_and_all_proxy_parity(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`NO_PROXY=.example` bypasses apex + subdomains; `ALL_PROXY` does not proxy HTTPS."""
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", ".example,example.port:8443")
    assert _resolve_proxy_for_url(httpx2.URL("https://example/file")) is None
    assert _resolve_proxy_for_url(httpx2.URL("https://sub.example/file")) is None
    assert _resolve_proxy_for_url(httpx2.URL("https://example.port:8443/file")) is None
    assert _resolve_proxy_for_url(httpx2.URL("https://[::1]:8443/file")) == "http://127.0.0.1:1"
    assert _resolve_proxy_for_url(httpx2.URL("https://other.invalid/file")) == "http://127.0.0.1:1"

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "unrelated.test")
    assert _resolve_proxy_for_url(httpx2.URL("https://target.example/file")) is None

    # End-to-end against a local TLS server: poison HTTPS_PROXY bypassed by NO_PROXY=.127.0.0.1
    # AND poison ALL_PROXY with unrelated NO_PROXY both go direct and succeed.
    tls = await _ensure_tls_material(tmp_path_factory)
    srv_ctx = _server_ssl_context(tls.srv1_cert, tls.srv1_key)
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = _listener_port(listener)
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca1_cert))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    async with listener, anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, _make_tls_response_handler(srv_ctx, b"direct-ok"))
        try:
            _clear_proxy_env(monkeypatch)
            monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
            monkeypatch.setenv("NO_PROXY", ".127.0.0.1")
            dest1 = tmp_path / "direct1.bin"
            await HttpxDownloader(timeout_seconds=5.0).download(
                f"https://127.0.0.1:{port}/a", dest1
            )
            assert dest1.read_bytes() == b"direct-ok"

            _clear_proxy_env(monkeypatch)
            monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
            monkeypatch.setenv("NO_PROXY", "unrelated.test")
            dest2 = tmp_path / "direct2.bin"
            await HttpxDownloader(timeout_seconds=5.0).download(
                f"https://127.0.0.1:{port}/b", dest2
            )
            assert dest2.read_bytes() == b"direct-ok"

            _clear_proxy_env(monkeypatch)
            monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
            with pytest.raises(DownloadError, match="Failed to download"):
                await HttpxDownloader(timeout_seconds=5.0).download(
                    f"https://127.0.0.1:{port}/c", tmp_path / "blocked.bin"
                )
        finally:
            tg.cancel_scope.cancel()


@pytest.mark.anyio
async def test_ssl_cert_file_and_ssl_cert_dir_are_both_trusted_simultaneously(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both `SSL_CERT_FILE` and `SSL_CERT_DIR` are set, issuers in both are trusted."""
    _clear_proxy_env(monkeypatch)
    tls = await _ensure_tls_material(tmp_path_factory)
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca1_cert))
    monkeypatch.setenv("SSL_CERT_DIR", str(tls.ca2_dir))

    ctx1 = _server_ssl_context(tls.srv1_cert, tls.srv1_key)
    ctx2 = _server_ssl_context(tls.srv2_cert, tls.srv2_key)
    l1 = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    l2 = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    p1 = _listener_port(l1)
    p2 = _listener_port(l2)

    async with l1, l2, anyio.create_task_group() as tg:
        tg.start_soon(l1.serve, _make_tls_response_handler(ctx1, b"from-ca1"))
        tg.start_soon(l2.serve, _make_tls_response_handler(ctx2, b"from-ca2"))
        try:
            d1 = tmp_path / "ca1.bin"
            d2 = tmp_path / "ca2.bin"
            downloader = HttpxDownloader(timeout_seconds=5.0)
            await downloader.download(f"https://127.0.0.1:{p1}/one", d1)
            await downloader.download(f"https://127.0.0.1:{p2}/two", d2)
            assert d1.read_bytes() == b"from-ca1"
            assert d2.read_bytes() == b"from-ca2"
        finally:
            tg.cancel_scope.cancel()


# ---------------------------------------------------------------------------
# (3) Redirect limit parity: 10 HTTPS redirects allowed, 11 rejected
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_httpx_downloader_allows_10_https_redirects_and_rejects_11(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.Router,
) -> None:
    """Ten HTTPS redirects succeed (base urllib limit); eleven fail with DownloadError."""
    _clear_proxy_env(monkeypatch)
    base = "https://redirects.example.invalid"

    for idx in range(MAX_REDIRECTS_ALLOWED):
        httpx2_mock.get(f"{base}/ok/{idx}").respond(
            302, headers={"Location": f"{base}/ok/{idx + 1}"}
        )
    httpx2_mock.get(f"{base}/ok/{MAX_REDIRECTS_ALLOWED}").respond(200, content=b"ten-ok")

    dest_ok = tmp_path / "ten.bin"
    await HttpxDownloader().download(f"{base}/ok/0", dest_ok)
    assert dest_ok.read_bytes() == b"ten-ok"

    for idx in range(MAX_REDIRECTS_ALLOWED + 1):
        httpx2_mock.get(f"{base}/too-many/{idx}").respond(
            302, headers={"Location": f"{base}/too-many/{idx + 1}"}
        )

    dest_fail = tmp_path / "eleven.bin"
    with pytest.raises(DownloadError, match="redirect"):
        await HttpxDownloader().download(f"{base}/too-many/0", dest_fail)
    assert not dest_fail.exists()

    with pytest.raises(ValueError, match="max_redirects"):
        HttpxDownloader(max_redirects=-1)
    with pytest.raises(ValueError, match="max_redirects"):
        HttpxDownloader(max_redirects=True)


# ---------------------------------------------------------------------------
# (4) Non-blocking offloaded disk deletes in ToolCache
# ---------------------------------------------------------------------------


def _install_blocking_remove_corrupt(
    monkeypatch: pytest.MonkeyPatch,
    *,
    limiter: anyio.CapacityLimiter,
    started_w: int,
    release_r: int,
) -> dict[str, object]:
    """Patch `smolquint.cache._remove_corrupt_entry` to block on a pipe and record state."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Patch internal delete helper.

    real_remove = cache_module._remove_corrupt_entry  # noqa: SLF001
    state: dict[str, object] = {"started": False, "finished": False, "borrowed": 0}

    def blocking_remove(target: Path) -> None:
        state["started"] = True
        state["borrowed"] = limiter.borrowed_tokens
        _write_byte_quietly(started_w)
        _wait_fd_byte(release_r, timeout_seconds=5.0)
        real_remove(target)
        state["finished"] = True

    monkeypatch.setattr(cache_module, "_remove_corrupt_entry", blocking_remove)
    return state


@pytest.mark.anyio
async def test_remove_corrupt_entry_runs_in_limited_worker_never_abandoned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_remove_corrupt_entry` offloads onto `cache.thread_limiter()` without blocking the loop."""
    archive_bytes = _build_deterministic_tgz({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    pin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://downloads.example.invalid/eval.tgz",
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        filename="eval.tgz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    limiter = anyio.CapacityLimiter(1)
    cache = ToolCache(
        cache_dir=tmp_path / "cache",
        downloader=FakeDownloader({pin.url: archive_bytes}),
        thread_limiter=limiter,
    )
    corrupt_dir = cache.archive_dir(pin)
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "corrupt.txt").write_text("bad\n", encoding="utf-8")

    r_s, w_s = os.pipe()
    r_g, w_g = os.pipe()
    state = _install_blocking_remove_corrupt(
        monkeypatch, limiter=limiter, started_w=w_s, release_r=r_g
    )
    wait_limiter = anyio.CapacityLimiter(1)
    ticks = 0
    stop_hb = anyio.Event()
    cancelled = False
    exited_before_finish = False

    async def _hb() -> None:
        nonlocal ticks
        while not stop_hb.is_set():
            ticks += 1
            await anyio.sleep(0.005)

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_hb)
            try:
                with anyio.CancelScope() as scope:

                    async def _cancel() -> None:
                        await anyio.to_thread.run_sync(_wait_fd_byte, r_s, limiter=wait_limiter)
                        ticks_before = ticks
                        await anyio.sleep(0.025)
                        assert ticks > ticks_before
                        scope.cancel()
                        await anyio.sleep(0.025)
                        assert state["finished"] is False
                        _write_byte_quietly(w_g)

                    tg.start_soon(_cancel)
                    try:
                        await cache.ensure_archive(
                            pin, required_executables=pin.required_executables
                        )
                    except anyio.get_cancelled_exc_class():
                        cancelled = True
                        exited_before_finish = not state["finished"]
                        raise
            finally:
                stop_hb.set()
    finally:
        _write_byte_quietly(w_g)
        _close_fds((r_s, w_s, r_g, w_g))

    assert (
        state,
        cancelled,
        exited_before_finish,
        limiter.borrowed_tokens,
        corrupt_dir.exists(),
    ) == (
        {"started": True, "finished": True, "borrowed": 1},
        True,
        False,
        0,
        False,
    )


@pytest.mark.anyio
async def test_ensure_archive_staging_rmtree_runs_in_shielded_limited_worker_on_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staging `rmtree` in `ensure_archive`'s `finally` runs on limiter inside a shielded scope."""
    import smolquint.cache as cache_module  # noqa: PLC0415  Patch internal staging cleanup.

    archive_bytes = _build_deterministic_tgz({"quint_evaluator": (b"#!/bin/sh\nexit 0\n", 0o755)})
    pin = ArtifactPin(
        name="rust-evaluator",
        version="v0.8.0",
        platform=Platform.LINUX_X86_64,
        url="https://downloads.example.invalid/eval.tgz",
        sha256=hashlib.sha256(archive_bytes).hexdigest(),
        filename="eval.tgz",
        kind=ArtifactKind.ARCHIVE,
        required_executables=(Path("quint_evaluator"),),
    )
    limiter = anyio.CapacityLimiter(1)
    cache_dir = tmp_path / "cache"
    r_s, w_s = os.pipe()
    r_g, w_g = os.pipe()
    real_remove_staging = cache_module._remove_staging_tree  # noqa: SLF001
    state = {"started": False, "finished": False, "borrowed": 0}

    def blocking_remove_staging(path: Path) -> None:
        state["started"] = True
        state["borrowed"] = limiter.borrowed_tokens
        _write_byte_quietly(w_s)
        _wait_fd_byte(r_g, timeout_seconds=5.0)
        real_remove_staging(path)
        state["finished"] = True

    monkeypatch.setattr(cache_module, "_remove_staging_tree", blocking_remove_staging)
    dl_entered = anyio.Event()

    async def _slow_dl(_url: str, _dest: Path) -> None:
        dl_entered.set()
        await anyio.sleep(60)

    cache = ToolCache(
        cache_dir=cache_dir,
        downloader=FakeDownloader(handler=_slow_dl),
        thread_limiter=limiter,
    )
    wait_limiter = anyio.CapacityLimiter(1)
    cancelled = False

    try:
        async with anyio.create_task_group() as tg:
            with anyio.CancelScope() as scope:

                async def _cancel_then_release() -> None:
                    await dl_entered.wait()
                    scope.cancel()
                    await anyio.to_thread.run_sync(_wait_fd_byte, r_s, limiter=wait_limiter)
                    await anyio.sleep(0.02)
                    assert state["finished"] is False
                    _write_byte_quietly(w_g)

                tg.start_soon(_cancel_then_release)
                try:
                    await cache.ensure_archive(pin, required_executables=pin.required_executables)
                except anyio.get_cancelled_exc_class():
                    cancelled = True
                    raise
    finally:
        _write_byte_quietly(w_g)
        _close_fds((r_s, w_s, r_g, w_g))

    assert (state, cancelled, limiter.borrowed_tokens) == (
        {"started": True, "finished": True, "borrowed": 1},
        True,
        0,
    )
    assert _dir_entries(cache_dir / "staging") == []


# ---------------------------------------------------------------------------
# (5) Zero descriptor leak & zero ResourceWarning on cancel after ClientHello
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tls_handshake_cancel_after_client_hello_closes_socket_with_no_resource_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM during TLS handshake (after ClientHello) closes socket immediately with no leak."""
    _clear_proxy_env(monkeypatch)
    client_hello_seen = anyio.Event()
    peer_saw_eof = anyio.Event()
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = _listener_port(listener)
    project, runtime = _make_tls_check_project(tmp_path, port)

    async def _stall_after_client_hello(sock: anyio.abc.SocketStream) -> None:
        async with sock:
            first = await sock.receive(4096)
            assert first[:1] == TLS_CLIENT_HELLO_RECORD_TYPE
            client_hello_seen.set()
            try:
                if not await sock.receive(4096):
                    peer_saw_eof.set()
            except (anyio.EndOfStream, anyio.BrokenResourceError):
                peer_saw_eof.set()

    caught: CommandCancelledError | None = None
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        async with listener:
            gc.collect()
            fds_before = _open_fd_count()
            async with anyio.create_task_group() as srv_tg:
                srv_tg.start_soon(listener.serve, _stall_after_client_hello)
                async with anyio.create_task_group() as sig_tg:

                    async def _send_sigterm() -> None:
                        await client_hello_seen.wait()
                        os.kill(os.getpid(), signal.SIGTERM)

                    sig_tg.start_soon(_send_sigterm)
                    with anyio.fail_after(3.0):
                        try:
                            await cli_module.run_command_async(
                                lambda _ctx: run_check(project, runtime),
                                command_label="Check",
                            )
                        except CommandCancelledError as exc:
                            caught = exc

                with anyio.fail_after(2.0):
                    await peer_saw_eof.wait()
                srv_tg.cancel_scope.cancel()

            gc.collect()
            fds_after = _open_fd_count()

    assert caught is not None
    assert (caught.sig, str(caught), peer_saw_eof.is_set(), fds_after) == (
        signal.SIGTERM,
        "Check interrupted by SIGTERM.",
        True,
        fds_before,
    )


# ---------------------------------------------------------------------------
# (6) Error message parity: HTTP status, downgrade text, stalled read, hostname
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_error_message_parity_http_status_and_downgrade_and_formatter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    httpx2_mock: respx.Router,
) -> None:
    """Single-line 'HTTP Error {code}: {reason}', 'non-HTTPS download URL', and cause fallbacks."""
    _clear_proxy_env(monkeypatch)

    httpx2_mock.get("https://downloads.example.invalid/missing").respond(404, text="nope")
    with pytest.raises(DownloadError) as status_err:
        await HttpxDownloader().download(
            "https://downloads.example.invalid/missing", tmp_path / "m.bin"
        )
    status_msg = str(status_err.value)
    assert "HTTP Error 404: Not Found" in status_msg
    assert "\n" not in status_msg
    assert "developer.mozilla.org" not in status_msg

    httpx2_mock.get("https://downloads.example.invalid/down").respond(
        302, headers={"Location": "http://insecure.example.invalid/payload"}
    )
    with pytest.raises(DownloadError) as down_err:
        await HttpxDownloader().download(
            "https://downloads.example.invalid/down", tmp_path / "d.bin"
        )
    assert "non-HTTPS download URL" in str(down_err.value)
    assert "non-HTTPS redirect URL" not in str(down_err.value)

    # Formatter parity for empty timeout and wrapped cause exceptions.
    assert _format_download_error(httpx2.ConnectTimeout("")) == "connect timed out"
    assert _format_download_error(httpx2.WriteTimeout("")) == "write timed out"
    assert _format_download_error(httpx2.PoolTimeout("")) == "connection pool timed out"
    assert _format_download_error(TimeoutError()) == "timed out"
    empty_net = httpx2.ConnectError("")
    empty_net.__cause__ = OSError("connection reset by peer")
    assert _format_download_error(empty_net) == "connection reset by peer"
    assert _format_download_error(httpx2.ConnectError("")) == "ConnectError"


@pytest.mark.anyio
async def test_error_message_parity_stalled_read_and_hostname_mismatch_on_both_backends(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stalled reads keep 'timed out' and TLS mismatches keep OpenSSL causes on both backends."""
    _clear_proxy_env(monkeypatch)
    tls = await _ensure_tls_material(tmp_path_factory)
    monkeypatch.setenv("SSL_CERT_FILE", str(tls.ca1_cert))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    good_ctx = _server_ssl_context(tls.srv1_cert, tls.srv1_key)
    wrong_ctx = _server_ssl_context(tls.wrong_host_cert, tls.wrong_host_key)
    stall_listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    wrong_listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    stall_port = _listener_port(stall_listener)
    wrong_port = _listener_port(wrong_listener)

    async def _handle_stall(sock: anyio.abc.SocketStream) -> None:
        async with sock:
            with contextlib.suppress(Exception):
                tls_sock = await anyio.streams.tls.TLSStream.wrap(
                    sock, ssl_context=good_ctx, server_side=True
                )
                async with tls_sock:
                    await tls_sock.receive(4096)
                    await tls_sock.send(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nConnection: close\r\n\r\npart"
                    )
                    await anyio.sleep(10)

    async def _handle_wrong(sock: anyio.abc.SocketStream) -> None:
        async with sock:
            with contextlib.suppress(Exception):
                tls_sock = await anyio.streams.tls.TLSStream.wrap(
                    sock, ssl_context=wrong_ctx, server_side=True
                )
                async with tls_sock:
                    await tls_sock.receive(4096)

    async with stall_listener, wrong_listener, anyio.create_task_group() as tg:
        tg.start_soon(stall_listener.serve, _handle_stall)
        tg.start_soon(wrong_listener.serve, _handle_wrong)
        try:
            with pytest.raises(DownloadError) as read_err:
                await HttpxDownloader(timeout_seconds=0.15).download(
                    f"https://127.0.0.1:{stall_port}/stall",
                    tmp_path / "stall.bin",
                )
            assert "timed out" in str(read_err.value).lower(), str(read_err.value)

            with pytest.raises(DownloadError) as host_err:
                await HttpxDownloader(timeout_seconds=5.0).download(
                    f"https://127.0.0.1:{wrong_port}/wrong",
                    tmp_path / "wrong.bin",
                )
            host_msg = str(host_err.value).lower()
            assert "certificate verify failed" in host_msg, str(host_err.value)
            assert "mismatch" in host_msg, str(host_err.value)
        finally:
            tg.cancel_scope.cancel()


# ---------------------------------------------------------------------------
# FOLLOW-UP: Two real installer processes racing on the same cache artifact
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_two_real_installer_processes_serialize_and_download_once(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Two concurrent installer processes racing on one cold pin perform exactly one download."""
    tls = await _ensure_tls_material(tmp_path_factory)
    srv_ctx = _server_ssl_context(tls.srv1_cert, tls.srv1_key)
    payload = b"#!/bin/sh\necho two-installers-ok\n"
    digest = hashlib.sha256(payload).hexdigest()
    cache_dir = tmp_path / "shared-cache"
    request_count = 0

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = _listener_port(listener)

    async def _serve_binary(sock: anyio.abc.SocketStream) -> None:
        nonlocal request_count
        async with sock:
            with contextlib.suppress(Exception):
                tls_sock = await anyio.streams.tls.TLSStream.wrap(
                    sock, ssl_context=srv_ctx, server_side=True
                )
                async with tls_sock:
                    await tls_sock.receive(4096)
                    request_count += 1
                    await anyio.sleep(0.08)
                    await tls_sock.send(_http_200_bytes(payload))

    pin_url = f"https://127.0.0.1:{port}/quint-linux-amd64"
    installer_script = "\n".join(
        [
            "import anyio, pathlib",
            "from smolquint.cache import ToolCache",
            "from smolquint.download import HttpxDownloader",
            "from smolquint.pins import ArtifactPin, Platform",
            "pin = ArtifactPin(",
            f"    'quint', '0.35.0', Platform.LINUX_X86_64, {pin_url!r}, {digest!r}, 'quint'",
            ")",
            "async def main():",
            f"    cache = ToolCache(cache_dir=pathlib.Path({str(cache_dir)!r}),",
            "                      downloader=HttpxDownloader())",
            "    print(await cache.ensure_binary(pin))",
            "anyio.run(main, backend='asyncio')",
        ]
    )

    excluded = {
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "SSL_CERT_DIR",
    }
    child_env = {k: v for k, v in os.environ.items() if k not in excluded}
    child_env["SSL_CERT_FILE"] = str(tls.ca1_cert)

    runner = AsyncProcessRunner(terminate_grace_seconds=0.3, drain_timeout_seconds=0.3)
    results: list[tuple[int, str, str]] = []

    async def _run_installer() -> None:
        res = await runner.run(
            ProcessRequest(
                argv=(sys.executable, "-c", installer_script),
                env=child_env,
                timeout_seconds=15.0,
            )
        )
        results.append((res.returncode, res.stdout.strip(), res.stderr))

    async with listener, anyio.create_task_group() as srv_tg:
        srv_tg.start_soon(listener.serve, _serve_binary)
        try:
            async with anyio.create_task_group() as racers_tg:
                racers_tg.start_soon(_run_installer)
                racers_tg.start_soon(_run_installer)
        finally:
            srv_tg.cancel_scope.cancel()

    assert len(results) == EXPECTED_TWO_INSTALLERS
    for rc, stdout, stderr in results:
        assert rc == 0, f"installer failed: stderr={stderr!r}"
        assert stdout
    assert results[0][1] == results[1][1]
    assert request_count == 1
    assert _read_bytes(Path(results[0][1])) == payload
    assert _dir_entries(cache_dir / "staging") == []
