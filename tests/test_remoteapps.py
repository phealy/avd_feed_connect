import concurrent.futures
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from avd_feed_connect.rdp.remoteapps import (
    RemoteAppConnection, RemoteAppConnections, RemoteAppError, remoteapp_request,
)


def rdp(tmp_path, program='||First', pool='pool-a', **properties):
    values = {
        'full address': 'host.example.test', 'loadbalanceinfo': pool,
        'remoteapplicationmode': '1', 'remoteapplicationprogram': program,
        **properties,
    }
    path = tmp_path / 'app.rdp'
    path.write_text(''.join(f'{key}:s:{value}\n' if key != 'remoteapplicationmode'
                            else f'{key}:i:{value}\n' for key, value in values.items()))
    return path


def test_grouping_preserves_app_parameters_and_target_isolation(tmp_path):
    first = remoteapp_request(rdp(tmp_path), 'aad')
    second = remoteapp_request(rdp(
        tmp_path, '||Second', **{'remoteapplicationcmdline': '"hello world"',
                                'remoteapplicationfile': 'file.txt',
                                'shell working directory': r'C:\Work'}), 'aad')
    assert first.key == second.key
    assert json.loads(second.payload) == {
        'flags': 0, 'program': '||Second', 'arguments': '"hello world" file.txt',
        'workingdir': r'C:\Work',
    }
    assert remoteapp_request(rdp(tmp_path, pool='pool-b'), 'aad').key != first.key
    assert remoteapp_request(rdp(tmp_path), 'nla').key != first.key
    assert remoteapp_request(rdp(tmp_path), 'aad', ['/u:other']).key != first.key
    assert remoteapp_request(rdp(tmp_path), 'aad', ['/scale-desktop:150']).key == first.key
    assert remoteapp_request(rdp(tmp_path, remoteapplicationmode='0'), 'aad') is None


def test_shared_connections_keep_monitor_configurations_separate(tmp_path):
    first = remoteapp_request(rdp(
        tmp_path, **{'use multimon': '0', 'selectedmonitors': '31'}), 'aad')
    same = remoteapp_request(rdp(
        tmp_path, '||Second', **{'use multimon': '0', 'selectedmonitors': '31'}), 'aad')
    other_monitor = remoteapp_request(rdp(
        tmp_path, **{'use multimon': '0', 'selectedmonitors': '77'}), 'aad')
    all_monitors = remoteapp_request(rdp(
        tmp_path, **{'use multimon': '1'}), 'aad')
    assert same.key == first.key
    assert other_monitor.key != first.key
    assert all_monitors.key not in (first.key, other_monitor.key)


def test_request_handles_bom_and_last_property_value(tmp_path):
    path = rdp(tmp_path)
    path.write_text('\ufeff' + path.read_text() + 'remoteapplicationprogram:s:||Last\n')
    assert json.loads(remoteapp_request(path, 'aad').payload)['program'] == '||Last'


@pytest.mark.parametrize('properties,options', [
    ({'remoteapplicationprogram': ''}, []),
    ({'remoteapplicationcmdline': 'x\0y'}, []),
    ({'remoteapplicationcmdline': '\u00e9' * 1024}, []),
    ({}, ['/app:program:override']),
])
def test_rejects_unsafe_or_unsupported_requests(tmp_path, properties, options):
    with pytest.raises(RemoteAppError):
        remoteapp_request(rdp(tmp_path, **properties), 'aad', options)


def test_registry_reserves_once_and_is_account_owned():
    registry = RemoteAppConnections()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
        claims = list(workers.map(lambda _: registry.claim('pool'), range(32)))
    assert sum(owner for _, owner in claims) == 1
    connection = claims[0][0]
    assert all(value is connection for value, _ in claims)
    assert RemoteAppConnections().claim('pool')[0] is not connection
    registry.release('pool', connection)
    assert registry.claim('pool')[0] is not connection
    registry.close()
    with pytest.raises(RemoteAppError):
        registry.claim('pool')


def test_registry_never_replaces_a_connection_still_exiting():
    registry = RemoteAppConnections()
    connection, _ = registry.claim('pool')
    status = [None]
    connection.attach(SimpleNamespace(poll=lambda: status[0]))
    registry.release('pool', connection)
    with pytest.raises(RemoteAppError, match='still closing'):
        registry.claim('pool')
    status[0] = 0
    replacement, owner = registry.claim('pool')
    assert owner and replacement is not connection


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    path = tmp_path / ('freerdp-rail-v1-' + 'a' * 64 + '.fifo')
    os.mkfifo(path, 0o600)
    reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    connection = RemoteAppConnection()
    connection.attach(SimpleNamespace(pid=os.getpid(), poll=lambda: None))
    connection.set_fifo(str(path))
    connection.executed(1, 0)
    threads = []

    def submit(active=lambda: True, timeout=1):
        future = concurrent.futures.Future()

        def run():
            try:
                future.set_result(connection.launch(b'{"program":"||Second"}', active, timeout))
            except BaseException as error:
                future.set_exception(error)
        thread = threading.Thread(target=run, daemon=True)
        threads.append(thread)
        thread.start()
        return future

    def read():
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                data = os.read(reader, 1024)
            except BlockingIOError:
                data = b''
            if data:
                return json.loads(data)
            time.sleep(.005)
        pytest.fail('No command received')

    yield connection, path, submit, read
    connection.close()
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    os.close(reader)


def test_fifo_launch_waits_for_matching_ack_and_reports_rejection(pipe):
    connection, _, submit, read = pipe
    launch = submit()
    assert read() == {'program': '||Second'}
    assert not launch.done()
    connection.executed(2, 0)
    assert launch.result(2) is None
    launch = submit()
    read()
    connection.executed(3, 5)
    with pytest.raises(RemoteAppError, match='RAIL result 5'):
        launch.result(2)


@pytest.mark.parametrize('cancel', [False, True])
def test_late_ack_cannot_complete_next_launch(pipe, cancel):
    connection, _, submit, read = pipe
    active = threading.Event()
    active.set()
    first = submit(active.is_set, timeout=.2)
    read()
    if cancel:
        active.clear()
    with pytest.raises(RemoteAppError, match='cancelled|timed out'):
        first.result(2)
    second = submit()
    time.sleep(.03)
    assert not second.done()
    connection.executed(2, 0)
    read()
    assert not second.done()
    connection.executed(3, 0)
    assert second.result(2) is None
    assert connection.process.poll() is None


def test_reconnect_does_not_acknowledge_old_launch(pipe):
    connection, path, submit, read = pipe
    launch = submit()
    read()
    connection.set_fifo(str(path))
    connection.executed(1, 0)
    with pytest.raises(RemoteAppError, match='reconnecting|acknowledgement'):
        launch.result(2)
    launch = submit()
    read()
    connection.executed(2, 0)
    assert launch.result(2) is None


@pytest.mark.parametrize('reason', ['mode', 'owner', 'symlink', 'outside', 'oversize'])
def test_fifo_validation_does_not_send_to_untrusted_endpoint(pipe, reason, tmp_path):
    connection, path, _, _ = pipe
    if reason == 'mode':
        path.chmod(0o666)
    elif reason == 'owner':
        connection.process = SimpleNamespace(pid=999999999, poll=lambda: None)
    elif reason == 'symlink':
        alias = tmp_path / ('freerdp-rail-v1-' + 'b' * 64 + '.fifo')
        alias.symlink_to(path)
        connection.set_fifo(str(alias))
        connection.executed(1, 0)
    elif reason == 'outside':
        connection = RemoteAppConnection()
        connection.set_fifo('/tmp/' + path.name)
        assert connection._fifo is None
        return
    with pytest.raises((OSError, RemoteAppError)):
        connection.launch(b'x' * 1025 if reason == 'oversize' else b'{}', lambda: True)


def test_closed_connection_wakes_pending_launch(pipe):
    connection, _, submit, read = pipe
    launch = submit()
    read()
    connection.close()
    with pytest.raises(RemoteAppError, match='ended'):
        launch.result(2)
