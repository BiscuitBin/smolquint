# Copyright 2026 Steven Cutting
"""Tests for the HTTPS-only downloader and its in-memory fake."""

import os
import signal
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import anyio.abc
import anyio.lowlevel
import httpx2
import pytest
import respx
from anyio.streams.tls import TLSListener

import smolquint
from process_helpers import cli_request, wait_for_file
from smolquint.download import MAX_REDIRECTS, HttpxDownloader
from smolquint.errors import DownloadError
from smolquint.fakes import DownloadCall, FakeDownloader
from smolquint.process import AnyioProcessRunner, ProcessRequest

pytestmark = pytest.mark.anyio

URL = "https://downloads.example/tool"
PAYLOAD = b"tool-bytes"


@pytest.fixture(autouse=True)
def _no_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's proxy variables out of these tests."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.mark.parametrize(
    "url", ["http://downloads.example/tool", "file:///etc/passwd", "ftp://x.example/a", "/tool"]
)
async def test_non_https_urls_are_refused(
    tmp_path: Path, httpx2_mock: respx.Router, url: str
) -> None:
    """Nothing is sent for a URL that is not HTTPS."""
    with pytest.raises(DownloadError, match="Refusing non-HTTPS"):
        await HttpxDownloader().download(url, tmp_path / "out")
    assert len(httpx2_mock.calls) == 0


@pytest.mark.parametrize(
    "location", ["http://plain.example/tool", "ftp://plain.example/tool", "file:///etc/passwd"]
)
async def test_redirects_away_from_https_are_refused(
    tmp_path: Path, httpx2_mock: respx.Router, location: str
) -> None:
    """A downgrade is refused on any hop, before the insecure target is contacted."""
    hop = "https://hop.example/tool"
    httpx2_mock.get(URL).respond(302, headers={"Location": hop})
    httpx2_mock.get(hop).respond(302, headers={"Location": location})
    with pytest.raises(DownloadError, match="Refusing non-HTTPS"):
        await HttpxDownloader().download(URL, tmp_path / "out")
    assert [str(call.request.url) for call in httpx2_mock.calls] == [URL, hop]
    assert not (tmp_path / "out").exists()


async def test_published_bytes_are_saved_unchanged_after_a_redirect(
    tmp_path: Path, httpx2_mock: respx.Router
) -> None:
    """HTTPS redirects are followed, and a `Content-Encoding` never alters the saved bytes."""

    async def _body() -> AsyncIterator[bytes]:
        await anyio.lowlevel.checkpoint()
        yield PAYLOAD

    httpx2_mock.get(URL).respond(302, headers={"Location": "/moved"})
    moved = httpx2_mock.get("https://downloads.example/moved").respond(
        200, headers={"Content-Encoding": "gzip"}, content=_body()
    )
    await HttpxDownloader().download(URL, tmp_path / "out")
    assert (tmp_path / "out").read_bytes() == PAYLOAD
    headers = moved.calls[0].request.headers
    assert headers["User-Agent"] == f"smolquint/{smolquint.__version__}"
    assert headers["Accept-Encoding"] == "identity"


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        ((404, ""), "HTTP 404 Not Found"),
        (httpx2.ConnectError("network unreachable"), "network unreachable"),
        (httpx2.ReadTimeout(""), "ReadTimeout"),
        ((302, URL), "redirects"),
        ((302, "https://[::1"), "location"),
    ],
)
async def test_failures_become_download_errors(
    tmp_path: Path,
    httpx2_mock: respx.Router,
    failure: tuple[int, str] | httpx2.HTTPError,
    detail: str,
) -> None:
    """HTTP, network, timeout, and redirect failures name the URL and the cause on one line."""
    route = httpx2_mock.get(URL)
    if isinstance(failure, tuple):
        status, location = failure
        route.respond(status, headers={"Location": location})
    else:
        route.mock(side_effect=failure)
    with pytest.raises(DownloadError, match=detail) as caught:
        await HttpxDownloader().download(URL, tmp_path / "out")
    assert str(caught.value).startswith(f"Failed to download {URL}: ")
    assert "\n" not in str(caught.value)
    assert len(httpx2_mock.calls) <= MAX_REDIRECTS + 1


async def test_unwritable_destination_is_a_download_error(
    tmp_path: Path, httpx2_mock: respx.Router
) -> None:
    """A filesystem failure is reported like any other failed download."""
    httpx2_mock.get(URL).respond(200, content=PAYLOAD)
    with pytest.raises(DownloadError, match="No such file"):
        await HttpxDownloader().download(URL, tmp_path / "missing" / "out")


def _port(listener: anyio.TypedAttributeProvider) -> int:
    """Return the port a loopback listener is bound to."""
    port: int = listener.extra(anyio.abc.SocketAttribute.local_port)  # noqa: S610  Not Django.
    return port


@asynccontextmanager
async def _https_server(directory: Path) -> AsyncIterator[tuple[str, Path]]:
    """Serve PAYLOAD on loopback with a fresh self-signed certificate; yield its URL and CA."""
    cert, key, config = (directory / name for name in ("cert.pem", "key.pem", "openssl.cnf"))
    config.write_text(
        "[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = extensions\n"
        "[name]\nCN = localhost\n"
        "[extensions]\nsubjectAltName = IP:127.0.0.1\nbasicConstraints = critical,CA:TRUE\n"
        "keyUsage = critical,digitalSignature,keyCertSign\n"
    )
    command = "openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 1"
    created = await AnyioProcessRunner().run(
        ProcessRequest(
            argv=(
                *command.split(),
                *("-config", str(config), "-keyout", str(key), "-out", str(cert)),
            )
        )
    )
    assert created.returncode == 0, created.stderr
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    async def _respond(stream: anyio.abc.ByteStream) -> None:
        async with stream:
            await stream.receive()
            await stream.send(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
                % (len(PAYLOAD), PAYLOAD)
            )

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = _port(listener)
    # `standard_compatible=False`: the client may close without a TLS shutdown.
    tls_listener = TLSListener(listener, context, standard_compatible=False)
    async with tls_listener, anyio.create_task_group() as tg:
        tg.start_soon(tls_listener.serve, _respond)
        yield f"https://127.0.0.1:{port}/tool", cert
        tg.cancel_scope.cancel()


async def test_server_certificates_are_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A certificate is accepted only if `SSL_CERT_FILE` or the system trusts it."""
    async with _https_server(tmp_path) as (url, ca_file):
        with pytest.raises(DownloadError, match="CERTIFICATE_VERIFY_FAILED"):
            await HttpxDownloader().download(url, tmp_path / "out")
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
        await HttpxDownloader().download(url, tmp_path / "out")
    assert (tmp_path / "out").read_bytes() == PAYLOAD


async def test_proxy_variables_are_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`HTTPS_PROXY` routes downloads, `NO_PROXY` exempts hosts, and SOCKS is refused clearly."""
    requests: list[bytes] = []

    async def _refuse(stream: anyio.abc.SocketStream) -> None:
        async with stream:
            requests.append(await stream.receive())
            await stream.send(b"HTTP/1.1 403 Proxy Says No\r\n\r\n")

    async with (
        await anyio.create_tcp_listener(local_host="127.0.0.1") as proxy,
        anyio.create_task_group() as tg,
    ):
        tg.start_soon(proxy.serve, _refuse)
        port = _port(proxy)
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
        with pytest.raises(DownloadError, match="Proxy Says No"):
            await HttpxDownloader().download(URL, tmp_path / "out")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        with pytest.raises(DownloadError):
            await HttpxDownloader().download("https://127.0.0.1:1/tool", tmp_path / "out")
        tg.cancel_scope.cancel()
    assert [request.split(b"\r\n")[0] for request in requests] == [
        b"CONNECT downloads.example:443 HTTP/1.1"
    ]

    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1")
    with pytest.raises(DownloadError, match="SOCKS"):
        await HttpxDownloader().download(URL, tmp_path / "out")


async def test_one_ctrl_c_stops_a_stalled_download(tmp_path: Path) -> None:
    """`smolquint check` stuck on a silent server exits on the first SIGINT, leaving no files."""
    project = tmp_path / "project"
    (project / "specs").mkdir(parents=True)
    (project / "specs" / "a.qnt").write_text("module a {}\n")
    (project / "smolquint.toml").write_text('specs = ["specs/a.qnt"]\n')
    connected = tmp_path / "connected"

    async def _stall(stream: anyio.abc.SocketStream) -> None:
        async with stream:
            await stream.receive()
            connected.touch()
            await anyio.sleep_forever()

    async with (
        await anyio.create_tcp_listener(local_host="127.0.0.1") as proxy,
        anyio.create_task_group() as tg,
    ):
        tg.start_soon(proxy.serve, _stall)
        port = _port(proxy)
        request = cli_request(
            "check",
            project=project,
            quint=b"#!/bin/sh\n",
            setup=f"""
import dataclasses, os
from smolquint.download import HttpxDownloader
os.environ["HTTPS_PROXY"] = "http://127.0.0.1:{port}"
runtime = dataclasses.replace(runtime, downloader=HttpxDownloader())
""",
        )
        async with AnyioProcessRunner().start(request) as cli:
            await wait_for_file(connected)
            os.kill(cli.pid, signal.SIGINT)
            with anyio.fail_after(5):
                assert await cli.wait() == 128 + signal.SIGINT
            result = await cli.terminate()
        tg.cancel_scope.cancel()
    assert result.stderr == "Error: Check interrupted by SIGINT.\n"
    assert not any((tmp_path / "tools" / "cache" / "staging").iterdir())


async def test_fake_downloader_serves_payloads_errors_and_handlers(tmp_path: Path) -> None:
    """`FakeDownloader` records calls and either writes a payload, raises, or runs a handler."""
    out = tmp_path / "out"
    fake = FakeDownloader({URL: PAYLOAD}, errors={"https://bad.example/": DownloadError("bad")})
    await fake.download(URL, out)
    assert out.read_bytes() == PAYLOAD
    assert fake.calls == [DownloadCall(url=URL, destination=out)]
    with pytest.raises(DownloadError, match="bad"):
        await fake.download("https://bad.example/", out)
    with pytest.raises(DownloadError, match="Unexpected download URL"):
        await fake.download("https://unknown.example/", out)

    seen: list[str] = []
    await FakeDownloader(handler=lambda url, _out: seen.append(url)).download(URL, out)
    assert seen == [URL]
