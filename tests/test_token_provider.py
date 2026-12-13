import json
import os
from pathlib import Path
import socket
import subprocess
import threading
from types import SimpleNamespace

import pytest

from avd_feed_connect.rdp.token_provider import MAX_MESSAGE, SessionTokenHelper


HELPER = Path(os.environ.get(
    "AVD_TEST_INSTALLED_HELPER",
    Path(__file__).resolve().parents[1] / "src" / "avd_feed_gui.py"))


@pytest.fixture
def server():
    running = []
    def start(acquire):
        helper = SessionTokenHelper()
        cancelled = threading.Event()
        worker = threading.Thread(target=helper.serve,
                                  args=(SimpleNamespace(acquire_session_token=acquire),
                                        lambda: not cancelled.is_set()))
        running.append((helper, cancelled, worker))
        worker.start()
        return helper, cancelled, worker
    yield start
    for helper, cancelled, worker in running:
        cancelled.set()
        worker.join(3)
        helper.close()
        assert not worker.is_alive()


def request(stream, method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    stream.write(json.dumps(message).encode() + b"\n")
    stream.flush()
    return json.loads(stream.readline())


@pytest.mark.parametrize("token", ["private-host-token", None])
def test_helper_returns_account_owned_token_or_interactive_fallback(server, token, capsys):
    calls = []
    def acquire(scope, key, active):
        assert active()
        calls.append((scope, key))
        return token
    helper, cancelled, worker = server(acquire)
    assert os.stat(helper.directory.name).st_mode & 0o777 == 0o700
    assert os.stat(helper.path).st_mode & 0o777 == 0o600
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(helper.path)
        with client.makefile("rwb") as stream:
            assert request(stream, "hello")["result"]["capabilities"]["acquire_token"] is True
            for key in ("first-key", "second-key"):
                params = {"scope": "host-scope", "req_cnf": key}
                reply = request(stream, "acquire_token", params)
                if token:
                    assert reply["result"] == dict(params, access_token=token)
                else:
                    assert reply["error"]["message"] == "unavailable"
            assert request(stream, "navigate", {"url": "private-authorize-url"})["error"]["code"] == -32601
            assert request(stream, "shutdown")["result"] is None
    worker.join(3)
    assert not worker.is_alive()
    assert not Path(helper.path).exists()
    assert calls == [("host-scope", "first-key"), ("host-scope", "second-key")]
    assert "private-host-token" not in repr(capsys.readouterr())


@pytest.mark.parametrize("data", [
    b"null\n",
    b"not-json\n",
    b'{"jsonrpc":"2.0","id":1,"method":"acquire_token","params":{}}\n',
    b'{"jsonrpc":"2.0","id":true,"method":"hello"}\n',
    b"x" * (MAX_MESSAGE + 1),
])
def test_invalid_requests_close_channel_without_acquiring_tokens(server, data):
    helper, cancelled, worker = server(lambda *args: pytest.fail("Unexpected token request"))
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(helper.path)
        client.sendall(data)
        assert client.recv(1) == b""
    worker.join(3)
    assert not worker.is_alive()
    assert not Path(helper.directory.name).exists()


@pytest.mark.parametrize("connected", [False, True])
def test_cancellation_cleans_up_listener_and_connected_session(server, connected):
    helper, cancelled, worker = server(lambda *args: None)
    with socket.socket(socket.AF_UNIX) as client:
        if connected:
            client.connect(helper.path)
        cancelled.set()
        worker.join(3)
        assert not worker.is_alive()
        assert not Path(helper.directory.name).exists()


def test_cancelled_acquisition_does_not_deliver_token(server):
    state = {}
    def acquire(*args):
        state["cancelled"].set()
        return "must-not-be-delivered"
    helper, cancelled, worker = server(acquire)
    state["cancelled"] = cancelled
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(helper.path)
        with client.makefile("rwb") as stream:
            reply = request(stream, "acquire_token", {"scope": "scope", "req_cnf": "key"})
            assert reply["error"]["message"] == "user_cancelled"
            assert "must-not-be-delivered" not in repr(reply)
    worker.join(3)
    assert not worker.is_alive()


def test_actual_helper_process_relays_protocol_without_gui_or_stdio_tokens(server):
    helper, cancelled, worker = server(lambda *args: "private-host-token")
    cmd_read, cmd_write = os.pipe()
    reply_read, reply_write = os.pipe()
    env = dict(os.environ, AVD_AAD_AUTH_SOCKET=helper.path)
    proc = subprocess.Popen(
        [str(HELPER), f"--cmdInFd=P{cmd_read:x}", f"--cmdOutFd=P{reply_write:x}"],
        env=env, pass_fds=(cmd_read, reply_write), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    os.close(cmd_read)
    os.close(reply_write)
    with os.fdopen(cmd_write, "wb", buffering=0) as writer, os.fdopen(reply_read, "rb") as reader:
        for request_id, method in enumerate(("hello", "acquire_token", "shutdown"), 1):
            message = {"jsonrpc": "2.0", "id": request_id, "method": method,
                       "params": {"scope": "host-scope", "req_cnf": "current-key"}}
            writer.write(json.dumps(message).encode() + b"\n")
            reply = json.loads(reader.readline())
            if method == "acquire_token":
                assert reply["result"]["access_token"] == "private-host-token"
        writer.write(b'{"jsonrpc":"2.0","method":"exit"}\n')
    stdout, stderr = proc.communicate(timeout=5)
    worker.join(3)
    assert proc.returncode == 0, stderr
    assert not worker.is_alive()
    assert stdout == stderr == b""


@pytest.mark.skipif(not os.environ.get("AVD_TEST_AAD_HELPER_CLIENT"), reason="Native prototype not configured")
def test_native_freerdp_calls_launcher_owned_account_through_actual_helper(server):
    calls = []
    def acquire(scope, key, active):
        assert active()
        calls.append((scope, key))
        return "prototype-host-token"
    helper, cancelled, worker = server(acquire)
    try:
        result = subprocess.run(
            [os.environ["AVD_TEST_AAD_HELPER_CLIENT"], "TestClientAadAuthHelper", str(HELPER)],
            env=dict(os.environ, AVD_AAD_AUTH_SOCKET=helper.path),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr.decode()
        assert "prototype-host-token" not in repr((result.stdout, result.stderr))
        assert calls == [("encoded-host-scope", "first-key"), ("encoded-host-scope", "second-key")]
    finally:
        cancelled.set()
        worker.join(3)
    assert not worker.is_alive()
