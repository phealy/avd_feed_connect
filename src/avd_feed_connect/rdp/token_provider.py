"""FreeRDP AAD helper protocol, backed by the launcher's live account session."""

import json
import os
import select
import socket
import tempfile


MAX_MESSAGE = 65536


def _requests(sock, active):
    pending = bytearray()
    while active():
        try:
            data = sock.recv(4096)
        except socket.timeout:
            continue
        if not data:
            return
        pending.extend(data)
        while b"\n" in pending:
            line, _, pending = pending.partition(b"\n")
            if len(line) > MAX_MESSAGE:
                return
            yield json.loads(line)
        if len(pending) > MAX_MESSAGE:
            return


class SessionTokenHelper:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="avd-aad-")
        self.path = os.path.join(self.directory.name, "helper.sock")
        self.listener = socket.socket(socket.AF_UNIX)
        try:
            self.listener.bind(self.path)
            os.chmod(self.path, 0o600)
            self.listener.listen(1)
            self.listener.settimeout(0.25)
        except Exception:
            self.close()
            raise

    def close(self):
        self.listener.close()
        self.directory.cleanup()

    def serve(self, session, active):
        try:
            while active():
                try:
                    conn, _ = self.listener.accept()
                    break
                except socket.timeout:
                    continue
            else:
                return
            self.listener.close()
            with conn:
                conn.settimeout(0.25)
                for request in _requests(conn, active):
                    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                        return
                    method = request.get("method")
                    if method == "exit":
                        return
                    request_id = request.get("id")
                    if type(request_id) is not int or not 0 < request_id <= 0xffffffff:
                        return
                    response = {"jsonrpc": "2.0", "id": request_id}
                    if method == "hello":
                        response["result"] = {"protocol_version": 1,
                                              "capabilities": {"acquire_token": True}}
                    elif method == "acquire_token":
                        params = request.get("params")
                        if not isinstance(params, dict) or not all(
                                isinstance(params.get(k), str) for k in ("scope", "req_cnf")):
                            return
                        token = session.acquire_session_token(
                            params["scope"], params["req_cnf"], active)
                        if not active():
                            response["error"] = {"code": 1, "message": "user_cancelled"}
                        elif token:
                            response["result"] = {k: params[k] for k in ("scope", "req_cnf")}
                            response["result"]["access_token"] = token
                        else:
                            response["error"] = {"code": 1, "message": "unavailable"}
                    elif method == "shutdown":
                        response["result"] = None
                    else:
                        # The launcher retains its existing PTY/browser fallback.
                        response["error"] = {"code": -32601, "message": "method_not_found"}
                    data = json.dumps(response).encode() + b"\n"
                    if len(data) > MAX_MESSAGE:
                        return
                    conn.sendall(data)
        except (OSError, ValueError, TypeError):
            return
        finally:
            self.close()


def run_helper(args):
    """Relay the existing JSON-RPC bytes; never load credentials in the child."""
    try:
        options = dict(arg.split("=", 1) for arg in args)
        values = [options[key] for key in ("--cmdInFd", "--cmdOutFd")]
        if any(not value.startswith("P") for value in values):
            return 1
        incoming, outgoing = (int(value[1:], 16) for value in values)
        if min(incoming, outgoing) < 3 or incoming == outgoing:
            return 1
        for fd in (incoming, outgoing):
            os.set_inheritable(fd, False)
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(120)
            conn.connect(os.environ["AVD_AAD_AUTH_SOCKET"])
            while True:
                ready, _, _ = select.select([incoming, conn], [], [])
                for source in ready:
                    data = os.read(incoming, 4096) if source == incoming else conn.recv(4096)
                    if not data:
                        return 0
                    if source == incoming:
                        conn.sendall(data)
                    else:
                        while data:
                            written = os.write(outgoing, data)
                            if written <= 0:
                                return 1
                            data = data[written:]
    except (OSError, ValueError, KeyError):
        return 1
