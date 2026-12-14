"""Account-owned RemoteApp connections using FreeRDP's existing launch FIFO."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
import time


class RemoteAppError(RuntimeError):
    pass


@dataclass(frozen=True)
class RemoteAppRequest:
    key: str
    payload: bytes


def remoteapp_request(path, mode, options=()):
    properties = {}
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        parts = line.split(':', 2)
        if len(parts) == 3:
            properties[parts[0].strip().lower()] = parts[2].strip()
    if properties.get('remoteapplicationmode') != '1':
        return None
    host = properties.get('full address')
    if not host:
        raise RemoteAppError('RemoteApp connection has no server address')
    routing = [
        properties.get(name, '') for name in (
            'loadbalanceinfo', 'gatewayhostname', 'username', 'domain',
            'server port', 'pcb', 'preconnectionblob', 'preconnectionid',
            'gatewayusername', 'gatewaydomain', 'aadtenantid',
            'use multimon', 'selectedmonitors')]
    overrides = []
    for option in options:
        name = option.partition(':')[0].lower()
        if name.startswith('/app'):
            raise RemoteAppError('Shared RemoteApps do not support Advanced /app overrides')
        if name in ('/v', '/port', '/u', '/d', '/g', '/gateway', '/pcb', '/pcid',
                    '/server-name', '/load-balance-info', '/azure', '/gu', '/gd',
                    '/p', '/gp', '/pth'):
            overrides.append(option)
    key = hashlib.sha256(json.dumps(
        [host.casefold(), mode, routing, overrides], separators=(',', ':')).encode()).hexdigest()
    program = properties.get('remoteapplicationprogram', '')
    arguments = ' '.join(value for value in (
        properties.get('remoteapplicationcmdline'),
        properties.get('remoteapplicationfile')) if value)
    workingdir = properties.get('shell working directory', '')
    if not program or any('\0' in value for value in (program, arguments, workingdir)):
        raise RemoteAppError('Invalid RemoteApp launch parameters')
    payload = json.dumps({
        'flags': 0, 'program': program, 'workingdir': workingdir, 'arguments': arguments,
    }, ensure_ascii=False, separators=(',', ':')).encode()
    # FreeRDP's FIFO decoder reads blocks of 1024 bytes. Keep each serialized write atomic.
    if len(payload) > 1024:
        raise RemoteAppError('RemoteApp launch parameters exceed the command-pipe limit')
    return RemoteAppRequest(key, payload)


class RemoteAppConnection:
    def __init__(self):
        self.process = None
        self.closed = False
        self.window_identities = None
        self._condition = threading.Condition()
        self._runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
        self._fifo = None
        self._sequence = 0
        self._result = None
        self._ready = False
        self._generation = 0
        self._sending = False
        self._pending = None

    def attach(self, process):
        with self._condition:
            self.process = process
            self._condition.notify_all()

    def set_fifo(self, value):
        path = Path(value)
        if path.parent != self._runtime or not re.fullmatch(
                r'freerdp-rail-v1-[0-9a-fA-F]{64}\.fifo', path.name):
            return
        with self._condition:
            if self.closed:
                return
            self._fifo = path
            self._sequence = 0
            self._ready = False
            self._generation += 1
            self._pending = None
            self._condition.notify_all()

    def executed(self, sequence, result):
        with self._condition:
            if self.closed:
                return
            if sequence <= self._sequence:
                return
            self._sequence = sequence
            self._result = result
            if sequence == 1:
                self._ready = result == 0
            if self._pending is not None and sequence >= self._pending:
                self._pending = None
            self._condition.notify_all()

    def close(self):
        with self._condition:
            self.closed = True
            self._condition.notify_all()
        if self.window_identities is not None:
            self.window_identities.close()

    def _check(self, active, deadline):
        if not active():
            raise RemoteAppError('RemoteApp launch cancelled')
        if self.closed or (self.process is not None and self.process.poll() is not None):
            raise RemoteAppError('The shared RemoteApp connection has ended')
        if time.monotonic() >= deadline:
            raise RemoteAppError('RemoteApp launch timed out')

    def _write(self, payload):
        fd = os.open(self._fifo, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISFIFO(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600):
                raise RemoteAppError('Unsafe RemoteApp command pipe')
            identity = (metadata.st_dev, metadata.st_ino)
            owned = False
            for entry in Path(f'/proc/{self.process.pid}/fd').iterdir():
                try:
                    opened = entry.stat()
                except OSError:
                    continue
                if (opened.st_dev, opened.st_ino) == identity:
                    owned = True
                    break
            if not owned:
                raise RemoteAppError('RemoteApp command pipe does not belong to this connection')
            if len(payload) > min(1024, os.fpathconf(fd, 'PC_PIPE_BUF')):
                raise RemoteAppError('RemoteApp command is too large')
            if os.write(fd, payload) != len(payload):
                raise RemoteAppError('Incomplete RemoteApp command write')
        finally:
            os.close(fd)

    def launch(self, payload, active, timeout=300):
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._sending or self._pending is not None or not self._ready or not self._fifo:
                self._check(active, deadline)
                self._condition.wait(.1)
            self._check(active, deadline)
            self._sending = True
            expected = self._sequence + 1
            generation = self._generation
            self._pending = expected
        sent = False
        try:
            with self._condition:
                self._check(active, deadline)
                if generation != self._generation:
                    raise RemoteAppError('The shared RemoteApp connection is reconnecting')
                self._write(payload)
                sent = True
            with self._condition:
                while self._sequence < expected:
                    self._check(active, deadline)
                    if generation != self._generation:
                        raise RemoteAppError('The shared RemoteApp connection is reconnecting')
                    self._condition.wait(.1)
                if generation != self._generation or self._sequence != expected:
                    raise RemoteAppError('Unexpected RemoteApp launch acknowledgement')
                if self._result != 0:
                    raise RemoteAppError(f'RemoteApp launch failed (RAIL result {self._result})')
        finally:
            with self._condition:
                self._sending = False
                if not sent and self._pending == expected:
                    self._pending = None
                self._condition.notify_all()


class RemoteAppConnections:
    def __init__(self):
        self._lock = threading.Lock()
        self._connections = {}
        self._closed = False

    def claim(self, key):
        with self._lock:
            if self._closed:
                raise RemoteAppError('The account has been closed')
            connection = self._connections.get(key)
            if connection is not None and (
                    connection.process is None or connection.process.poll() is None):
                if connection.closed:
                    raise RemoteAppError('The previous RemoteApp connection is still closing')
                return connection, False
            connection = RemoteAppConnection()
            self._connections[key] = connection
            return connection, True

    def release(self, key, connection):
        connection.close()
        with self._lock:
            if self._connections.get(key) is connection and (
                    connection.process is None or connection.process.poll() is not None):
                del self._connections[key]

    def close(self):
        with self._lock:
            self._closed = True
            connections = list(self._connections.values())
            self._connections.clear()
        for connection in connections:
            connection.close()
