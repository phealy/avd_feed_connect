import json
import socket
import struct
import threading
from types import SimpleNamespace

import pytest

from avd_feed_connect.rdp.token_provider import MAX_MESSAGE, serve_session_tokens


def receive(sock):
    def read(size):
        data = bytearray()
        while len(data) < size:
            part = sock.recv(size - len(data))
            assert part
            data.extend(part)
        return data
    size, = struct.unpack("!I", read(4))
    return json.loads(read(size))


@pytest.mark.parametrize("token", ["private-host-token", None])
def test_private_channel_returns_token_or_interactive_fallback(token, capsys):
    server, client = socket.socketpair()
    calls = []
    def acquire(scope, key, active):
        calls.append((scope, key))
        return token
    owner = SimpleNamespace(acquire_session_token=acquire)
    worker = threading.Thread(target=serve_session_tokens,
                              args=(server, owner, lambda: True))
    worker.start()
    with client:
        client.settimeout(3)
        for key in ("first-key", "second-key"):
            request = {"scope": "host-scope", "req_cnf": key}
            data = json.dumps(request).encode()
            # Exercise partial frames, not just one write/read per message.
            frame = struct.pack("!I", len(data)) + data
            client.sendall(frame[:2])
            client.sendall(frame[2:])
            response = receive(client)
            assert response == dict(request, **({"access_token": token} if token else {}))
    worker.join(3)
    assert not worker.is_alive()
    assert calls == [("host-scope", "first-key"), ("host-scope", "second-key")]
    assert "private-host-token" not in repr(capsys.readouterr())


@pytest.mark.parametrize("frame", [
    struct.pack("!I", MAX_MESSAGE + 1),
    struct.pack("!I", 0),
    struct.pack("!I", 2) + b"{}",
    struct.pack("!I", 4) + b"null",
])
def test_invalid_requests_close_channel_without_acquiring_tokens(frame):
    server, client = socket.socketpair()
    owner = SimpleNamespace(acquire_session_token=lambda *args: pytest.fail("Unexpected request"))
    worker = threading.Thread(target=serve_session_tokens,
                              args=(server, owner, lambda: True))
    worker.start()
    with client:
        client.settimeout(3)
        client.sendall(frame)
        assert client.recv(1) == b""
    worker.join(3)
    assert not worker.is_alive()


def test_cancelled_auth_closes_an_idle_channel():
    server, client = socket.socketpair()
    cancelled = threading.Event()
    worker = threading.Thread(
        target=serve_session_tokens,
        args=(server, SimpleNamespace(), lambda: not cancelled.is_set()))
    worker.start()
    cancelled.set()
    worker.join(3)
    assert not worker.is_alive()
    with client:
        client.settimeout(3)
        assert client.recv(1) == b""
