"""Private, bounded token transport; never send credentials through argv or the PTY."""

import json
import socket
import struct


MAX_MESSAGE = 65536


def _read(sock, size, active):
    data = bytearray()
    while len(data) < size:
        if not active():
            return None
        try:
            part = sock.recv(size - len(data))
        except socket.timeout:
            continue
        if not part:
            return None
        data.extend(part)
    return data


def serve_session_tokens(sock, session, active):
    with sock:
        sock.settimeout(0.25)
        try:
            while active():
                header = _read(sock, 4, active)
                if header is None:
                    return
                size, = struct.unpack("!I", header)
                if not 0 < size <= MAX_MESSAGE:
                    return
                data = _read(sock, size, active)
                if data is None:
                    return
                request = json.loads(data)
                if (not isinstance(request, dict)
                        or not all(isinstance(request.get(k), str)
                                   for k in ("scope", "req_cnf"))):
                    return
                response = {k: request[k] for k in ("scope", "req_cnf")}
                token = session.acquire_session_token(
                    request["scope"], request["req_cnf"], active)
                if not active():
                    return
                if token:
                    response["access_token"] = token
                data = json.dumps(response).encode()
                if len(data) > MAX_MESSAGE:
                    return
                sock.sendall(struct.pack("!I", len(data)) + data)
        except (OSError, ValueError, TypeError):
            return
