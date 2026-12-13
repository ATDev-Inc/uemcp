"""The overall time limit on asset requests, against real TLS sockets.

A fake response cannot show this: the waits that matter happen inside http.client,
between the socket and the code that reads the body. The test certificate is made
on the spot with the openssl command line tool, and the tests that need it are
skipped where that is not installed.
"""

import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.request

import pytest

from uemcp import assets
from uemcp.assets import AssetProviderError

_HEAD = b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
_CHUNKED_BODY = b'Transfer-Encoding: chunked\r\n\r\n8\r\n{"a": 1}\r\n0\r\n'


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("the openssl command line tool is not installed")
    folder = tmp_path_factory.mktemp("tls")
    key, cert = folder / "key.pem", folder / "cert.pem"
    command = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
    command += ["-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost"]
    command += ["-addext", "subjectAltName=IP:127.0.0.1"]
    try:
        made = subprocess.run(command, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f"openssl could not be run: {exc}")
    if made.returncode != 0 or not cert.exists():
        pytest.skip(f"openssl could not make a test certificate: {made.stderr[-300:]}")
    return str(cert), str(key)


@pytest.fixture
def serve(certificate):
    """Start a one-connection TLS server that behaves in the named way; return its URL."""
    cert, key = certificate
    stop = threading.Event()
    listeners = []

    def start(mode):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listeners.append(listener)

        def run():
            try:
                conn, _ = listener.accept()
                if mode == "handshake":  # accept the connection, then never speak TLS
                    stop.wait(10)
                    conn.close()
                    return
                conn = context.wrap_socket(conn, server_side=True)
                conn.recv(65536)
                if mode == "complete":
                    conn.sendall(_HEAD + _CHUNKED_BODY + b"X-Trailer: 1\r\n\r\n")
                    conn.close()
                    return
                drip = b"X-Pad: 1\r\n"
                if mode == "trailers":
                    conn.sendall(_HEAD + _CHUNKED_BODY)
                elif mode == "headers":
                    conn.sendall(_HEAD)
                elif mode == "body":
                    conn.sendall(_HEAD + b"Content-Length: 100000\r\n\r\n")
                    drip = b"x"
                while not stop.is_set():  # a little now and then, for as long as allowed
                    conn.sendall(drip)
                    stop.wait(0.05)
                conn.close()
            except OSError:
                pass  # the client gave up, which is the point

        threading.Thread(target=run, daemon=True).start()
        return f"https://127.0.0.1:{listener.getsockname()[1]}/x?sig=SECRET"

    threading.Timer(10, stop.set).start()  # no server outlives a failing test by much
    yield start
    stop.set()
    for listener in listeners:
        listener.close()


@pytest.fixture
def trusting(certificate, monkeypatch):
    """Send requests through the real opener, with the test certificate trusted."""
    context = assets._tls_context()
    context.load_verify_locations(certificate[0])
    opener = urllib.request.build_opener(
        assets._SafeRedirectHandler, urllib.request.HTTPSHandler(context=context)
    )
    monkeypatch.setattr(assets, "_open", lambda req: opener.open(req, timeout=5))


def test_tls_settings_are_the_defaults_plus_the_timed_socket():
    context = assets._tls_context()
    assert context.sslsocket_class is assets._TimedSocket
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_a_complete_reply_with_a_trailer_is_read(serve, trusting):
    assert assets._get_json(serve("complete")) == {"a": 1}


@pytest.mark.parametrize("mode", ["handshake", "headers", "body", "trailers"])
def test_time_limit_holds_wherever_the_server_stalls(serve, trusting, monkeypatch, mode):
    # Each of these keeps a single read inside http.client waiting, where a check
    # between chunks of the body never runs. "trailers" is the one a 0.1 s limit
    # once let through after 0.4 s.
    monkeypatch.setattr(assets, "_MAX_JSON_SECONDS", 0.4)
    url = serve(mode)
    started = time.monotonic()
    with pytest.raises(AssetProviderError, match="took longer") as caught:
        assets._get_json(url)
    assert time.monotonic() - started < 3.0
    assert "SECRET" not in str(caught.value)


def test_time_limit_holds_for_a_download(serve, trusting, monkeypatch, tmp_path):
    monkeypatch.setattr(assets, "_MAX_DOWNLOAD_SECONDS", 0.4)
    target = tmp_path / "model.glb"
    started = time.monotonic()
    with pytest.raises(AssetProviderError, match="took longer"):
        assets._download(serve("trailers"), str(target))
    assert time.monotonic() - started < 3.0
    assert not target.exists()
