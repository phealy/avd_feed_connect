"""Exercise account flows with real GTK widgets, without network or credentials."""
import base64
import json
import os

import pytest

pytest.importorskip('gi')
import gi
try:
    gi.require_version('Gtk', '4.0')
    gi.require_version('WebKit', '6.0')
except ValueError:
    pytest.skip('GTK/WebKit typelibs are unavailable', allow_module_level=True)
from gi.repository import Gtk, GLib
if not Gtk.init_check():
    pytest.skip('GTK display is unavailable', allow_module_level=True)

import avd_feed_gui as gui
from avd_feed_connect.accounts import profile_dir
from avd_feed_connect.gui.session import AccountSession


def drain():
    context = GLib.MainContext.default()
    for _ in range(200):
        if not context.pending():
            break
        context.iteration(False)


@pytest.fixture
def app(tmp_path, monkeypatch, request):
    monkeypatch.setenv('AVD_DEMO', '1')
    monkeypatch.setattr(gui.config, 'CACHE', str(tmp_path / 'token-cache.json'))
    monkeypatch.setattr(gui.storage, 'SETTINGS_FILE', str(tmp_path / 'settings.json'))
    # Keep general UI assertions independent of the host's language.
    settings = {'_language': 'en', '_signin_browser': 'webkit'}
    if hasattr(request, "param"):
        settings.update(_teams_redir_vaapi=request.param, _teams_redir_hw_decode=False)
    gui.storage.save_settings(settings)
    real_browser_manager = gui.EdgeBrowserManager
    monkeypatch.setattr(
        gui, 'EdgeBrowserManager',
        lambda settings_dir: real_browser_manager(settings_dir, discovered={}))
    monkeypatch.setattr(gui.TokenStore, '_keyring_store', lambda *a: False)
    monkeypatch.setattr(gui.TokenStore, '_keyring_load', lambda *a: None)
    monkeypatch.setattr(gui.TokenStore, '_keyring_clear', lambda *a: None)
    import uuid
    monkeypatch.setattr(gui, "APP_ID", "io.github.avdfeed.test" + uuid.uuid4().hex)
    value = gui.AvdApp()
    value.register(None)
    value._build_ui()
    monkeypatch.setattr(value, '_background_refresh', lambda *a: None)
    monkeypatch.setattr(value, '_load_icons', lambda *a: None)
    monkeypatch.setattr(value, '_error', lambda message: pytest.fail(message))
    yield value
    if value._signin_dlg:
        value._signin_dlg.destroy()
    for account in value.accounts.values():
        if account.refresh_source:
            GLib.source_remove(account.refresh_source)
    value.win.destroy()
    drain()


def add_saved(app, tenant, email):
    profile = app.registry.upsert({'tid': tenant, 'oid': 'user', 'upn': email})
    owner = AccountSession(profile, app.registry.client(profile['id']), profile_dir(app.registry.root, profile['id']))
    owner.resources = [{'id': 'same', 'title': email, 'tenant': tenant, 'type': 'Desktop'}]
    app.accounts[owner.id] = owner
    return owner


@pytest.mark.skipif(os.environ.get('GDK_BACKEND') != 'broadway',
                    reason='requires an isolated Broadway display')
@pytest.mark.parametrize('hidden', ['overlay', 'window'])
def test_connection_spinner_animates_after_remapping(app, hidden):
    owner = add_saved(app, 'spinner', 'test@example.test')
    app._select_account(owner.id)
    app.win.present()
    app._set_connecting('same', 'Test desktop', True, owner)

    def wait(milliseconds):
        loop = GLib.MainLoop()
        GLib.timeout_add(milliseconds, lambda: (loop.quit(), False)[1])
        loop.run()

    def animation_frames():
        wait(200)
        assert app._connect_spinner.get_mapped()
        paintable = Gtk.WidgetPaintable.new(app._connect_spinner)
        frames = []
        handler = paintable.connect('invalidate-contents', lambda *_: frames.append(True))
        try:
            wait(600)
        finally:
            paintable.disconnect(handler)
        return len(frames)

    assert animation_frames() > 3
    for _ in range(2):
        if hidden == 'overlay':
            app._set_connecting('same', 'Test desktop', False, owner)
            drain()
            app._set_connecting('same', 'Test desktop', True, owner)
        else:
            app.win.set_visible(False)
            drain()
            app.win.present()
        drain()
        assert animation_frames() > 3


@pytest.mark.parametrize('mapped', [False, True])
def test_detect_displays_retains_fractional_scale(app, monkeypatch, mapped):
    from types import SimpleNamespace

    monitor = SimpleNamespace(
        get_geometry=lambda: SimpleNamespace(x=0, y=0, width=1920, height=1200),
        get_connector=lambda: 'eDP-1', get_scale_factor=lambda: 2,
        get_scale=lambda: 1.5)
    monitors = SimpleNamespace(
        get_n_items=lambda: 1, get_item=lambda index: monitor, connect=lambda *args: None)
    native_display = SimpleNamespace(
        get_monitors=lambda: monitors, get_monitor_at_surface=lambda surface: monitor)
    monkeypatch.setattr(gui.Gdk.Display, 'get_default', lambda: native_display)
    monkeypatch.setattr(app.win, 'get_mapped', lambda: mapped)
    monkeypatch.setattr(app.win, 'get_surface', lambda: object())
    monkeypatch.setattr(app.win, 'get_scale_factor', lambda: 2)
    app._detect_displays()
    assert app._scale == 1.5


@pytest.mark.parametrize('setting,override,expected', [
    ('auto', None, '150'), ('125', None, '125'), ('125', '175', '175'),
])
def test_gui_launch_preserves_fractional_auto_scale_and_overrides(
        app, tmp_path, monkeypatch, setting, override, expected):
    from pathlib import Path

    owner = add_saved(app, 'fractional-scale', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = app._child_for(res['id'], owner)
    Path(owner.client.output_dir).mkdir(parents=True, exist_ok=True)
    path = tmp_path / 'desktop.rdp'
    path.write_text('enablerdsaadauth:i:0\nuse multimon:i:0\n')
    fake = tmp_path / 'client'
    fake.write_text('#!/usr/bin/python3\nimport os, sys\n'
                    'assert "AVD_REMOTEAPP_ICON_BADGE" not in os.environ\n'
                    'print(" ".join(sys.argv[1:]), flush=True)\n')
    fake.chmod(0o755)
    app._scale = 1.5
    app._settings['_default'] = {'scale': setting, 'multimon': 'off'}
    monkeypatch.delenv('AVD_SCALE', raising=False)
    monkeypatch.delenv('AVD_REMOTEAPP_ICON_BADGE', raising=False)
    if override is not None:
        monkeypatch.setenv('AVD_SCALE', override)
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp', lambda *args: str(path))
    monkeypatch.setattr(app, '_teams_plugin_available', lambda: False)
    app._launch(child, res, False, owner)
    log = next(Path(owner.client.output_dir).glob('session_*.log')).read_text()
    assert f'/scale-desktop:{expected}' in log.split()


@pytest.mark.parametrize('outcome', [
    'success', 'concurrent', 'reject', 'cancel', 'ended', 'pty_retry', 'popen_retry',
])
def test_remoteapps_share_one_native_process_and_cleanup(
        app, tmp_path, monkeypatch, outcome):
    from pathlib import Path
    import threading
    import time
    from avd_feed_connect.rdp.remoteapps import RemoteAppConnection

    owner = add_saved(app, 'shared-remoteapp', 'test@example.test')
    owner.resources = [
        {'id': name, 'title': name, 'type': 'RemoteApp', 'tenant': 'test'}
        for name in ('first', 'second')]
    app._select_account(owner.id)
    first, second = [app._child_for(res['id'], owner) for res in owner.resources]
    Path(owner.client.output_dir).mkdir(parents=True, exist_ok=True)
    for res in owner.resources:
        (tmp_path / (res['id'] + '.rdp')).write_text(
            'full address:s:host.example.test\nloadbalanceinfo:s:pool\n'
            'enablerdsaadauth:i:0\nremoteapplicationmode:i:1\n'
            f'remoteapplicationprogram:s:||{res["id"]}\n')
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setenv('TEST_LAUNCH_OUTCOME', outcome)
    fake = tmp_path / 'client'
    fake.write_text(
        '#!/usr/bin/python3\n'
        'import json, os, select, time\n'
        'badge = os.environ.get("AVD_REMOTEAPP_ICON_BADGE", "")\n'
        'assert os.path.isfile(badge)\n'
        'with open(badge, "rb") as image:\n'
        '    assert image.read(2) == b"BM"\n'
        'root = os.environ["XDG_RUNTIME_DIR"]\n'
        'path = root + "/freerdp-rail-v1-" + "a" * 64 + ".fifo"\n'
        'os.mkfifo(path, 0o600)\n'
        'reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)\n'
        'held = os.open(path, os.O_WRONLY | os.O_NONBLOCK)\n'
        'print("[rail_ipc_start]: RAIL launch FIFO available at " + path, flush=True)\n'
        'if os.environ["TEST_LAUNCH_OUTCOME"] == "concurrent":\n'
        '    while not os.path.exists(root + "/start"):\n'
        '        time.sleep(.005)\n'
        'print("[server_execute_result]: RDIAG execute sequence=1 result=0", flush=True)\n'
        'print("Logon Info", flush=True)\n'
        'while True:\n'
        '    select.select([reader], [], [], 5)\n'
        '    try:\n'
        '        data = os.read(reader, 1024)\n'
        '    except BlockingIOError:\n'
        '        continue\n'
        '    with open(root + "/command.tmp", "w") as output:\n'
        '        json.dump(json.loads(data), output)\n'
        '    os.rename(root + "/command.tmp", root + "/received.json")\n'
        '    result = 5 if os.environ["TEST_LAUNCH_OUTCOME"] == "reject" else 0\n'
        '    if os.environ["TEST_LAUNCH_OUTCOME"] != "cancel":\n'
        '        print("[server_execute_result]: RDIAG execute sequence=2 result="'
        ' + str(result), flush=True)\n')
    fake.chmod(0o755)
    app._settings['_default'] = {'multimon': 'off'}
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp',
                        lambda token, res: str(tmp_path / (res['id'] + '.rdp')))
    monkeypatch.setattr(app, '_teams_plugin_available', lambda: False)
    errors = []
    monkeypatch.setattr(app, '_error', errors.append)
    spawned = []
    acknowledged, resume = threading.Event(), threading.Event()
    real_launch = RemoteAppConnection.launch

    def launch(connection, *args, **kwargs):
        result = real_launch(connection, *args, **kwargs)
        if outcome == 'ended':
            acknowledged.set()
            assert resume.wait(5)
        return result
    monkeypatch.setattr(RemoteAppConnection, 'launch', launch)
    real_popen = gui.subprocess.Popen
    real_openpty = gui.pty.openpty
    failed = []

    def openpty():
        if outcome == 'pty_retry' and not failed:
            failed.append(True)
            raise OSError('Synthetic PTY failure')
        return real_openpty()
    monkeypatch.setattr(gui.pty, 'openpty', openpty)

    def popen(*args, **kwargs):
        if outcome == 'popen_retry' and not failed:
            failed.append(True)
            raise OSError('Synthetic process startup failure')
        process = real_popen(*args, **kwargs)
        spawned.append(process)
        return process
    monkeypatch.setattr(gui.subprocess, 'Popen', popen)
    workers = []

    def start(child):
        worker = threading.Thread(
            target=app._launch, args=(child, child._res, False, owner), daemon=True)
        workers.append(worker)
        worker.start()
        return worker

    def wait(predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.005)
        assert predicate()

    try:
        if outcome in ('pty_retry', 'popen_retry'):
            startup = start(first)
            startup.join(5)
            assert not startup.is_alive()
            assert not owner.remoteapps._connections
        start(first)
        wait(lambda: getattr(first, '_remoteapp_connection', None) is not None
             and first._proc is not None
             and (outcome == 'concurrent' or first._remoteapp_connection._ready))
        process = first._proc
        second_worker = start(second)
        if outcome == 'concurrent':
            wait(lambda: getattr(second, '_remoteapp_connection', None)
                 is first._remoteapp_connection)
            (tmp_path / 'start').touch()
        wait(lambda: (tmp_path / 'received.json').exists())
        if outcome == 'cancel':
            app._cancel_connection(second, second._res, owner, second._attempt)
        if outcome == 'ended':
            assert acknowledged.wait(5)
            process.terminate()
            process.wait(timeout=5)
            workers[0].join(5)
            assert not workers[0].is_alive()
            resume.set()
        second_worker.join(5)
        assert not second_worker.is_alive()
        drain()
        assert len(spawned) == 1
        if outcome == 'ended':
            assert first._proc is None and second._proc is None
            assert not errors
            assert not second.has_css_class('state-connected')
            return
        assert process.poll() is None
        assert first._proc is process
        assert first._attempt.active()
        assert second._proc is (
            process if outcome in ('success', 'concurrent', 'pty_retry', 'popen_retry') else None)
        assert len(errors) == (1 if outcome in ('reject', 'pty_retry', 'popen_retry') else 0)
        assert json.loads((tmp_path / 'received.json').read_text())['program'] == '||second'
        assert getattr(second, '_ptym', None) is None
    finally:
        resume.set()
        owner.remoteapps.close()
        for process in spawned:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
    drain()
    assert first._proc is None and second._proc is None


@pytest.mark.parametrize('running,launching,tray_setting,tray_available,hidden', [
    (True, False, False, False, True),
    (False, True, False, False, True),
    (True, False, False, True, True),
    (False, False, False, True, False),
    (False, False, True, False, False),
    (False, False, True, True, True),
])
def test_close_preserves_active_sessions_without_changing_idle_policy(
        app, running, launching, tray_setting, tray_available, hidden):
    from types import SimpleNamespace
    current = add_saved(app, 'a', 'a@example.com')
    background = add_saved(app, 'b', 'b@example.com')
    app._select_account(current.id)
    background.tiles['same'] = SimpleNamespace(
        _launching=launching, _proc=SimpleNamespace(poll=lambda: None if running else 0))
    app._settings['_close_to_tray'] = tray_setting
    app._tray = SimpleNamespace(available=tray_available)
    assert app._on_close_request(app.win) is hidden
    if hidden:
        assert not app.win.get_visible()
        app._show_window()
        assert app.win.get_visible()


def test_explicit_tray_quit_still_exits_with_active_sessions(app, monkeypatch):
    from types import SimpleNamespace
    owner = add_saved(app, 'a', 'a@example.com')
    owner.tiles['same'] = SimpleNamespace(
        _launching=False, _proc=SimpleNamespace(poll=lambda: None))
    quits = []
    monkeypatch.setattr(app, 'quit', lambda: quits.append(True))
    app._on_tray_action(('quit',))
    assert quits == [True]


def response(tenant, email):
    claims = {'tid': tenant, 'oid': 'user', 'preferred_username': email}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return {'id_token': 'x.' + encoded + '.x', 'access_token': 'access', 'refresh_token': 'secret'}


def labels(widget):
    result = []
    child = widget.get_first_child()
    while child:
        if isinstance(child, Gtk.Button):
            result.append(child.get_label())
        result.extend(labels(child))
        child = child.get_next_sibling()
    return result


@pytest.mark.parametrize("app, legacy", [(False, False), (True, True)], indirect=["app"])
def test_teams_hardware_settings_are_independent_persisted_and_gated(app, legacy):
    assert "_teams_redir_vaapi" not in gui.storage.load_settings()
    def checks(widget):
        found = {}
        child = widget.get_first_child()
        while child:
            if isinstance(child, Gtk.CheckButton):
                found[child.get_label()] = child
            found.update(checks(child))
            child = child.get_next_sibling()
        return found

    controls = checks(app._settings_pop.get_child())
    optimize = controls["Optimize Teams calls"]
    camera = controls["Experimental camera and video"]
    encode = controls["Hardware video encoding"]
    decode = controls["Hardware video decoding"]
    assert encode.get_active() == legacy
    assert not decode.get_active()
    assert not encode.get_sensitive()
    assert not decode.get_sensitive()
    optimize.set_active(True)
    camera.set_active(True)
    assert encode.get_sensitive() == app._teams_plugin_available()
    assert decode.get_sensitive() == app._teams_plugin_available()
    encode.set_active(not legacy)
    decode.set_active(True)
    saved = gui.storage.load_settings()
    assert bool(saved.get("_teams_redir_hw_encode")) is not legacy
    assert saved["_teams_redir_hw_decode"] is True
    camera.set_active(False)
    assert not encode.get_sensitive()
    assert not decode.get_sensitive()
    encode.set_active(False)
    assert not gui.storage.load_settings().get("_teams_redir_hw_encode")
    assert gui.storage.load_settings()["_teams_redir_hw_decode"] is True


@pytest.mark.parametrize('wayland', [True, False])
def test_display_backend_setting_is_wayland_only_and_persisted(app, monkeypatch, wayland):
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: wayland)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    dropdowns = [w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                 and w.get_model().get_string(0) == 'Wayland']
    assert bool(dropdowns) == wayland
    if wayland:
        dropdowns[0].set_selected(1)
    next(w for w in descendants(dialog)
         if isinstance(w, Gtk.Button) and w.get_label() == 'Save').emit('clicked')
    if wayland:
        assert gui.storage.load_settings()['_default']['display_backend'] == 'x11'
        app._open_settings(None)
        dialog = next(w for w in Gtk.Window.list_toplevels()
                      if w.get_title() == 'Default connection settings')
        dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                        and w.get_model().get_string(0) == 'Wayland')
        assert dropdown.get_selected() == 1
        dialog.destroy()
    else:
        assert gui.storage.load_settings().get('_default', {}).get(
            'display_backend', 'wayland') == 'wayland'


def test_display_backend_defaults_to_wayland_and_survives_saving_on_x11(app, monkeypatch):
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: True)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                    and w.get_model().get_string(0) == 'Wayland')
    assert dropdown.get_selected() == 0
    dialog.destroy()
    app._settings['_default'] = {'display_backend': 'x11'}
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: False)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    next(w for w in descendants(dialog)
         if isinstance(w, Gtk.Button) and w.get_label() == 'Save').emit('clicked')
    assert gui.storage.load_settings()['_default']['display_backend'] == 'x11'


def test_selected_monitors_diagram_persists_layouts_and_maps_reordered_ids(app, monkeypatch):
    from avd_feed_connect.display import Monitor, monitor_layout_key

    docked = [
        Monitor(3, 'Laptop eDP-1', True, 0, 0, 1920, 1200, connector='eDP-1'),
        Monitor(8, 'Dell DP-1', False, -2560, -200, 2560, 1440, connector='DP-1'),
        Monitor(9, 'Dell DP-2', False, 1920, 0, 2560, 1440, connector='DP-2'),
    ]
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: docked)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                    and any(w.get_model().get_string(i) == 'Selected monitors'
                            for i in range(w.get_model().get_n_items())))
    dropdown.set_selected(gui.storage.MULTIMON_VALUES.index('selected'))
    buttons = [w for w in descendants(dialog) if isinstance(w, Gtk.ToggleButton)
               and w.get_tooltip_text() and w.get_tooltip_text().startswith('Monitor ')]
    assert len(buttons) == 3
    assert all(button.get_active() for button in buttons)
    # Keep an edge-connected pair: laptop plus its right-hand dock display.
    buttons[1].set_active(False)
    next(w for w in descendants(dialog)
         if isinstance(w, Gtk.Button) and w.get_label() == 'Save').emit('clicked')

    saved = gui.storage.load_settings()['_default']
    assert saved['multimon'] == 'selected'
    assert len(saved['monitor_layouts'][monitor_layout_key(docked)]) == 2

    reordered = [
        Monitor(41, 'Dell DP-2', False, 1920, 0, 2560, 1440, connector='DP-2'),
        Monitor(22, 'Laptop eDP-1', True, 0, 0, 1920, 1200, connector='eDP-1'),
        Monitor(40, 'Dell DP-1', False, -2560, -200, 2560, 1440, connector='DP-1'),
    ]
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: reordered)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    buttons = [w for w in descendants(dialog) if isinstance(w, Gtk.ToggleButton)
               and w.get_tooltip_text() and w.get_tooltip_text().startswith('Monitor ')]
    active = {button.get_tooltip_text().split(': ', 1)[1].split(',', 1)[0]
              for button in buttons if button.get_active()}
    assert active == {'eDP-1', 'DP-2'}
    dialog.destroy()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_selected_monitors_have_visible_selection_in_both_themes(app, monkeypatch, theme):
    import cairo
    from avd_feed_connect.display import Monitor

    def background_rgb(button):
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 32, 32)
        Gtk.render_background(button.get_style_context(), cairo.Context(surface),
                              0, 0, 32, 32)
        surface.flush()
        pixel = surface.get_data().cast('I')[16 * (surface.get_stride() // 4) + 16]
        return (pixel >> 16 & 255, pixel >> 8 & 255, pixel & 255)

    monitors = [
        Monitor(3, 'Left', True, 0, 0, 1920, 1080),
        Monitor(4, 'Right', False, 1920, 0, 1920, 1080),
    ]
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: monitors)
    app._set_theme(theme)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    try:
        dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                        and any(w.get_model().get_string(i) == 'Selected monitors'
                                for i in range(w.get_model().get_n_items())))
        dropdown.set_selected(gui.storage.MULTIMON_VALUES.index('selected'))
        button = next(w for w in descendants(dialog) if isinstance(w, Gtk.ToggleButton)
                      and w.get_tooltip_text() and w.get_tooltip_text().startswith('Monitor '))
        button.set_state_flags(Gtk.StateFlags.PRELIGHT, False)
        drain()
        selected_color = button.get_style_context().get_color().to_string()
        found, accent = button.get_style_context().lookup_color('avd_accent')
        assert found
        selected_background = background_rgb(button)
        assert selected_background == pytest.approx(
            (accent.red * 255, accent.green * 255, accent.blue * 255), abs=1)
        number, identity = button.get_label().split('\n', 1)
        assert number.endswith(' ✓')
        number = number.removesuffix(' ✓')
        assert number.isdecimal()
        border = button.get_style_context().get_border()
        assert min(border.top, border.bottom, border.left, border.right) >= 3

        button.set_active(False)
        drain()
        assert button.get_label() == f'{number}\n{identity}'
        assert button.get_style_context().get_color().to_string() != selected_color
        assert background_rgb(button) != selected_background

        button.set_active(True)
        drain()
        assert button.get_label() == f'{number} ✓\n{identity}'
        assert button.get_style_context().get_color().to_string() == selected_color
        assert background_rgb(button) == selected_background
    finally:
        dialog.destroy()


def test_selected_monitors_requires_detected_nonempty_selection(app, monkeypatch):
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: [])
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                    and any(w.get_model().get_string(i) == 'Selected monitors'
                            for i in range(w.get_model().get_n_items())))
    dropdown.set_selected(gui.storage.MULTIMON_VALUES.index('selected'))
    save = next(w for w in descendants(dialog)
                if isinstance(w, Gtk.Button) and w.get_label() == 'Save')
    assert not save.get_sensitive()
    dropdown.set_selected(gui.storage.MULTIMON_VALUES.index('off'))
    assert save.get_sensitive()
    dialog.destroy()


def test_selected_monitors_rejects_noncontiguous_subset(app, monkeypatch):
    from avd_feed_connect.display import Monitor
    monitors = [
        Monitor(3, 'Left DP-1', False, 0, 0, 1920, 1080, connector='DP-1'),
        Monitor(4, 'Middle DP-2', True, 1920, 0, 1920, 1080, connector='DP-2'),
        Monitor(5, 'Right DP-3', False, 3840, 0, 1920, 1080, connector='DP-3'),
    ]
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: monitors)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                    and any(w.get_model().get_string(i) == 'Selected monitors'
                            for i in range(w.get_model().get_n_items())))
    dropdown.set_selected(gui.storage.MULTIMON_VALUES.index('selected'))
    buttons = [w for w in descendants(dialog) if isinstance(w, Gtk.ToggleButton)
               and w.get_tooltip_text() and w.get_tooltip_text().startswith('Monitor ')]
    buttons[1].set_active(False)
    save = next(w for w in descendants(dialog)
                if isinstance(w, Gtk.Button) and w.get_label() == 'Save')
    assert not save.get_sensitive()
    assert any(isinstance(w, Gtk.Label)
               and w.get_label() == 'Selected monitors must touch along an edge.'
               and w.get_visible() for w in descendants(dialog))
    dialog.destroy()


@pytest.mark.parametrize('backend,count', [('wayland', 2), ('x11', 2), ('x11', 0)])
def test_remoteapp_monitor_controls_follow_backend(app, monkeypatch, backend, count):
    from avd_feed_connect.display import Monitor, monitor_key, monitor_layout_key

    owner = add_saved(app, 'remoteapp-monitors', 'test@example.test')
    res = owner.resources[0]
    res['type'] = 'RemoteApp'
    monitors = [
        Monitor(3, 'Left', True, 0, 0, 1920, 1080),
        Monitor(8, 'Right', False, 1920, 0, 1920, 1080),
    ][:count]
    owner.resource_settings[res['id']] = {
        'multimon': 'selected',
        'monitor_layouts': {
            monitor_layout_key(monitors): [monitor_key(monitor) for monitor in monitors]},
    }
    app._settings['_default'] = {'display_backend': backend, 'multimon': 'off'}
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: True)
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: monitors)
    app._open_settings(res, owner)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Settings — ' + res['title'])
    try:
        dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                        and any(w.get_model().get_string(i) == 'Selected monitors'
                                for i in range(w.get_model().get_n_items())))
        assert not dropdown.get_parent().get_visible()
        buttons = [w for w in descendants(dialog) if isinstance(w, Gtk.ToggleButton)
                   and w.get_tooltip_text() and w.get_tooltip_text().startswith('Monitor ')]
        save = next(w for w in descendants(dialog)
                    if isinstance(w, Gtk.Button) and w.get_label() == 'Save')
        diagram = next(w for w in descendants(dialog) if isinstance(w, Gtk.Fixed))
        assert diagram.get_parent().get_visible() == (backend == 'x11')
        if backend == 'wayland':
            assert save.get_sensitive()
            save.emit('clicked')
            assert owner.resource_settings.get(res['id'], {}).get('multimon', 'auto') == 'auto'
            assert 'monitor_layouts' not in owner.resource_settings.get(res['id'], {})
        else:
            assert not save.get_sensitive()
            if not monitors:
                return
            assert not any(button.get_active() for button in buttons)
            buttons[0].set_active(True)
            assert save.get_sensitive()
            buttons[1].set_active(True)
            assert not buttons[0].get_active()
            assert buttons[1].get_active()
            buttons[1].set_active(False)
            assert not save.get_sensitive()
            buttons[1].set_active(True)
            save.emit('clicked')
            saved = owner.resource_settings[res['id']]
            assert saved['multimon'] == 'selected'
            assert saved['monitor_layouts'][monitor_layout_key(monitors)] == [monitor_key(monitors[1])]
        assert app._settings['_default']['multimon'] == 'off'
    finally:
        dialog.destroy()


@pytest.mark.parametrize('backend,selection', [
    ('wayland', []), ('x11', [1]), ('x11', []), ('x11', [0, 1]),
])
def test_remoteapp_launch_enforces_backend_monitor_policy(
        app, tmp_path, monkeypatch, backend, selection):
    from pathlib import Path
    from avd_feed_connect.display import Monitor, monitor_key, monitor_layout_key

    owner = add_saved(app, 'remoteapp-monitor-launch', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    res['type'] = 'RemoteApp'
    child = app._child_for(res['id'], owner)
    Path(owner.client.output_dir).mkdir(parents=True, exist_ok=True)
    path = tmp_path / 'remoteapp.rdp'
    path.write_text('enablerdsaadauth:i:0\nremoteapplicationmode:i:1\n'
                    'use multimon:i:1\nselectedmonitors:s:0,1\n')
    fake = tmp_path / 'client'
    fake.write_text('#!/usr/bin/python3\nimport sys\nprint(" ".join(sys.argv[1:]), flush=True)\n')
    fake.chmod(0o755)
    monitors = [
        Monitor(31, 'Left', True, 0, 0, 1920, 1080),
        Monitor(77, 'Right', False, 1920, 0, 1920, 1080),
    ]
    app._settings['_default'] = {
        'display_backend': backend, 'multimon': 'off',
        'extra_args': '/monitors:0,1 /multimon /dynamic-resolution',
    }
    owner.resource_settings[res['id']] = {
        'multimon': 'selected',
        'monitor_layouts': {monitor_layout_key(monitors): [
            monitor_key(monitors[index]) for index in selection]},
    }
    monkeypatch.setenv('AVD_MULTIMON', '0' if backend == 'wayland' else '1')
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: monitors)
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp', lambda *args: str(path))
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: True)
    monkeypatch.setattr(gui.display, 'monitor_layout', lambda: None)
    monkeypatch.setattr(gui.display, 'multimon_will_wedge_now', lambda: True)
    monkeypatch.setattr(gui, 'remoteapp_request', lambda *args: None)
    monkeypatch.setattr(app, '_teams_plugin_available', lambda: False)
    errors = []
    monkeypatch.setattr(app, '_error', errors.append)
    app._launch(child, res, False, owner)
    logs = list(Path(owner.client.output_dir).glob('session_*.log'))
    if backend == 'x11' and len(selection) != 1:
        assert not logs
        assert len(errors) == 1 and 'Select exactly one monitor' in str(errors[0])
        assert child._launching is False
    else:
        assert not errors
        log = logs[0].read_text().split()
        assert ('/multimon' in log) == (backend == 'wayland')
        assert ('-multimon' in log) == (backend == 'x11')
        assert ('/monitors:77' in log) == (backend == 'x11')
        assert '/monitors:0,1' not in log and '/dynamic-resolution' not in log
        lines = path.read_text().splitlines()
        assert f"use multimon:i:{int(backend == 'wayland')}" in lines
        assert 'selectedmonitors:s:0,1' not in lines


def test_gui_launch_uses_selected_sdl_monitor_ids(app, tmp_path, monkeypatch):
    from pathlib import Path
    from avd_feed_connect.display import (
        Monitor, monitor_key, monitor_layout_key)

    owner = add_saved(app, 'monitor-launch', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = app._child_for(res['id'], owner)
    Path(owner.client.output_dir).mkdir(parents=True, exist_ok=True)
    path = tmp_path / 'desktop.rdp'
    path.write_text('enablerdsaadauth:i:0\nuse multimon:i:0\n')
    fake = tmp_path / 'client'
    fake.write_text('#!/usr/bin/python3\nimport sys\nprint(" ".join(sys.argv[1:]), flush=True)\n')
    fake.chmod(0o755)
    monitors = [
        Monitor(31, 'Laptop eDP-1', True, 0, 0, 1920, 1200, connector='eDP-1'),
        Monitor(77, 'Dell DP-1', False, -2560, 0, 2560, 1440, connector='DP-1'),
        Monitor(44, 'Dell DP-2', False, 1920, 0, 2560, 1440, connector='DP-2'),
    ]
    app._settings['_default'] = {
        'multimon': 'selected',
        'monitor_layouts': {
            monitor_layout_key(monitors): [
                monitor_key(monitors[0]), monitor_key(monitors[2])],
        },
    }
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_freerdp_monitors', lambda backend=None: monitors)
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp', lambda *args: str(path))
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: False)
    monkeypatch.setattr(gui.display, 'monitor_layout', lambda: None)
    monkeypatch.setattr(app, '_teams_plugin_available', lambda: False)
    app._launch(child, res, False, owner)
    log = next(Path(owner.client.output_dir).glob('session_*.log')).read_text()
    assert '/multimon' in log
    assert '/monitors:31,44' in log
    assert '/monitors:77' not in log


@pytest.mark.parametrize('wayland,backend,setting,count,unsafe,multimon', [
    (True, 'wayland', 'auto', 2, False, True),
    (True, 'x11', 'auto', 2, False, False),
    (False, 'x11', 'auto', 2, False, True),
    (True, 'x11', 'on', 2, False, True),
    (True, 'wayland', 'off', 2, False, False),
    (True, 'wayland', 'auto', 1, False, False),
    (True, 'wayland', 'auto', 2, True, False),
])
def test_gui_automatic_multimon_guard_is_xwayland_only(
        app, tmp_path, monkeypatch, wayland, backend, setting, count, unsafe, multimon):
    from pathlib import Path

    owner = add_saved(app, 'monitor-backend', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = app._child_for(res['id'], owner)
    Path(owner.client.output_dir).mkdir(parents=True, exist_ok=True)
    path = tmp_path / 'desktop.rdp'
    path.write_text('enablerdsaadauth:i:0\nuse multimon:i:0\n')
    fake = tmp_path / 'client'
    fake.write_text('#!/usr/bin/python3\nimport os, sys\n'
                    'print(" ".join(sys.argv[1:]), flush=True)\n'
                    'print("backend=" + os.environ["SDL_VIDEODRIVER"], flush=True)\n')
    fake.chmod(0o755)
    layout = [('Left', True, 0, 0, 1920, 1080),
              ('Right', False, 1920, 0, 1920, 1080)][:count]
    app._settings['_default'] = {'display_backend': backend, 'multimon': setting}
    monkeypatch.delenv('AVD_MULTIMON', raising=False)
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp', lambda *args: str(path))
    monkeypatch.setattr(gui.display, 'session_is_wayland', lambda: wayland)
    monkeypatch.setattr(gui.display, 'monitor_layout', lambda: layout)
    monkeypatch.setattr(gui.display, 'multimon_will_wedge', lambda monitors: unsafe)
    monkeypatch.setattr(app, '_teams_plugin_available', lambda: False)
    app._launch(child, res, False, owner)
    log = next(Path(owner.client.output_dir).glob('session_*.log')).read_text()
    assert f'backend={backend}' in log
    assert ('/multimon' in log.split()) == multimon
    assert ('-multimon' in log.split()) != multimon
    assert f'use multimon:i:{int(multimon)}' in path.read_text()


def test_signin_browser_selector_controls_webview_user_agent_visibility(app):
    app._edge_browser.discovered = {}
    app._settings['_signin_browser'] = 'webkit'
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    dropdowns = [w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)]
    browser = next(w for w in dropdowns
                   if 'WebKitGTK 6.0 (embedded window)' in
                   [w.get_model().get_string(i)
                    for i in range(w.get_model().get_n_items())])
    user_agent_label = next(
        w for w in descendants(dialog)
        if isinstance(w, Gtk.Label) and w.get_text() == 'Sign in user-agent')
    user_agent_row = user_agent_label.get_parent()
    assert user_agent_row.get_visible()
    browser.set_selected(1)
    assert not user_agent_row.get_visible()
    assert gui.storage.load_settings()['_signin_browser'] == 'system'
    browser.set_selected(0)
    assert user_agent_row.get_visible()
    dialog.destroy()


def test_unavailable_saved_signin_browser_shows_fallback_message(app):
    app._edge_browser.discovered = {}
    app._settings['_signin_browser'] = 'edge-dev'
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Default connection settings')
    note = next(
        w for w in descendants(dialog) if isinstance(w, Gtk.Label)
        and w.get_text().startswith('Your saved sign-in browser is unavailable.'))
    assert note.get_visible()
    browser = next(
        w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
        and w.get_model().get_string(0) == 'WebKitGTK 6.0 (embedded window)')
    assert browser.get_selected() == 0
    assert app._settings['_signin_browser'] == 'edge-dev'
    dialog.destroy()


@pytest.mark.parametrize('outcome', ['cancel', 'success', 'replace', 'signout'])
def test_edge_auth_browser_is_closed_on_cancel_and_success(
        app, monkeypatch, outcome):
    owner = add_saved(app, 'edge-auth', 'test@example.test')
    app._select_account(owner.id)
    monkeypatch.setattr(gui.config, 'CLOUD', 'usgov')

    class Lease:
        closed = 0
        def close(self):
            self.closed += 1
        def open(self, _url):
            pass

    lease = Lease()
    def launch(_browser, _url, box):
        box[0] = lease
    monkeypatch.setattr(app, '_launch_auth_browser', launch)
    monkeypatch.setattr(app, '_browser_exchange', lambda *_: None)
    app._browser_signin(owner, 'edge-stable')
    dialog = app._signin_dlg
    assert dialog is not None
    if outcome == 'success':
        state = app._pending_scheme[0]
        assert app._deliver_scheme_code(
            'ms-appx-web://test?code=synthetic&state=' + state)
        drain()
    elif outcome == 'replace':
        app._close_signin_surface()
    elif outcome == 'signout':
        app._sign_out()
    else:
        dialog.emit('close-request')
        drain()
    assert lease.closed == 1
    assert (app.current is owner) == (outcome != 'signout')


@pytest.mark.parametrize('flow', ['feed', 'connection'])
@pytest.mark.parametrize('browser', ['system', 'edge-stable', 'edge-beta'])
def test_signin_tab_hint_only_for_actual_system_browser(app, monkeypatch, flow, browser):
    from types import SimpleNamespace
    owner = add_saved(app, 'browser-notice', 'test@example.test')
    app._select_account(owner.id)
    monkeypatch.setattr(gui.config, 'CLOUD', 'usgov')
    notices, closed = [], []
    monkeypatch.setattr(app, '_toast', notices.append)
    monkeypatch.setattr(app, '_browser_exchange', lambda *_: None)
    monkeypatch.setattr(app, '_selected_signin_browser', lambda **_: browser)
    monkeypatch.setattr(app, '_warn_unavailable_browser', lambda: None)

    def launch(actual, url, box):
        if actual != 'system':
            box[0] = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(app, '_launch_auth_browser', launch)
    if flow == 'feed':
        app._browser_signin(owner, browser)
        state = app._pending_scheme[0]
        # A settings change must not change the browser used by this attempt.
        app._settings['_signin_browser'] = 'system' if browser != 'system' else 'edge-stable'
        assert app._deliver_scheme_code(
            'ms-appx-web://test?code=synthetic&state=' + state)
    else:
        monkeypatch.setattr(app, '_scheme_connect', lambda *_: True)
        app._resolve_aad_browser(-1, 'https://example.test/synthetic', owner.resources[0], owner)
        app._settings['_signin_browser'] = 'system' if browser != 'system' else 'edge-stable'
        assert app._deliver_scheme_conn('ms-appx-web://test?code=synthetic')
    drain()
    assert notices == [
        "Signed in. You can close the browser tab that's still loading."
        if browser == 'system' else "Signed in"]
    assert closed == ([] if browser == 'system' else [True])


def test_unowned_edge_profile_shows_close_or_choose_message(
        app, monkeypatch):
    owner = add_saved(app, 'edge-in-use', 'test@example.test')
    app._select_account(owner.id)
    monkeypatch.setattr(gui.config, 'CLOUD', 'usgov')
    def profile_in_use(*_):
        raise gui.BrowserProfileInUse('edge-stable')
    monkeypatch.setattr(app, '_launch_auth_browser', profile_in_use)
    app._browser_signin(owner, 'edge-stable')
    assert any(
        isinstance(widget, Gtk.Label)
        and widget.get_text().startswith(
            'That dedicated Edge sign-in profile is already open.')
        for widget in descendants(app._signin_dlg))
    app._signin_dlg.emit('close-request')
    drain()


def test_account_popover_contains_only_accounts_and_auth_actions(app):
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    drain()
    assert labels(app._account_pop.get_child())[-2:] == ['Add account', 'Sign out']
    text = app._account_rows.get_first_child().get_first_child().get_child()
    assert text.get_first_child().get_text() == '✓ example.com'
    assert text.get_last_child().get_text() == 'a@example.com'


def test_switch_and_late_results_preserve_owner_and_process(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    child = app._child_for('same', a)
    marker = object()
    child._proc = marker
    app._select_account(b.id)
    app._populate(a.resources, a)
    app._set_status('late account a status', a)
    drain()
    assert app.current is b
    assert app._tiles[0]._res['title'] == 'b@example.com'
    assert app._child_for('same', a)._proc is marker
    app._select_account(a.id)
    assert app._tiles[0] is child


def test_cancel_add_keeps_previous_selection(app, monkeypatch):
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    monkeypatch.setattr(app, '_interactive_signin', lambda owner: None)
    app._add_account()
    pending = app._adding
    assert pending is not a
    app._discard_add(pending)
    assert app.current is a
    assert len(app.registry.profiles) == 1
    assert not os.path.exists(pending.directory)


def test_duplicate_add_reuses_profile(app, monkeypatch):
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    monkeypatch.setattr(app, '_interactive_signin', lambda owner: None)
    app._add_account()
    app._finish_signin(app._adding, response('a', 'a@example.com'))
    assert app.current is a
    assert len(app.registry.profiles) == 1
    assert app._adding is None
    assert a.client.load_token_record()['refresh_token'] == 'secret'


def test_sign_out_removes_only_selected_account(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    a.client.save_refresh_token('a')
    b.client.save_refresh_token('b')
    app._select_account(a.id)
    app._sign_out()
    drain()
    assert a.removed
    assert a.client.load_token_record() is None
    assert b.client.load_token_record()['refresh_token'] == 'b'
    assert app.current is b
    assert app._tiles[0]._account is b


def test_resource_preferences_are_account_local(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._settings['_default'] = {'scale': '125'}
    a.resource_settings['same'] = {'scale': '150'}
    assert app._eff('scale', a.resources[0], a) == '150'
    assert app._eff('scale', b.resources[0], b) == '125'


def test_tray_connects_unselected_saved_account_without_switching(app, monkeypatch):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    activated = []
    monkeypatch.setattr(app, '_on_tile_activated', lambda grid, child, windowed=False: activated.append(child._account.id))
    app._on_tray_action(('connect', b.id, 'same'))
    assert activated == [b.id]
    assert app.current is a


def test_desktop_launcher_action_works_for_idle_unselected_account(app, monkeypatch):
    first = add_saved(app, 'launcher-first', 'one@example.test')
    second = add_saved(app, 'launcher-second', 'two@example.test')
    app._select_account(second.id)
    app._select_account(first.id)
    created = []
    monkeypatch.setattr(app, '_add_app_launcher',
                        lambda resource, owner: created.append((owner.id, resource['id'])))
    app._on_tray_action(('add-launcher', second.id, 'same'))
    assert created == [(second.id, 'same')]
    assert app.current is first


@pytest.mark.parametrize('action', ['focus', 'disconnect', 'add-launcher', 'settings'])
def test_active_tray_actions_keep_owner_and_ignore_stale_accounts(app, monkeypatch, action):
    from types import SimpleNamespace
    a, b = add_saved(app, 'active-a', 'one@example.test'), add_saved(app, 'active-b', 'two@example.test')
    app._select_account(b.id)
    child = app._child_for('same', b)
    child._res['type'] = 'RemoteApp'
    child._proc = SimpleNamespace(pid=123456, poll=lambda: None)
    app._select_account(a.id)
    other = app._child_for('same', a)
    other._proc = SimpleNamespace(pid=654321, poll=lambda: None)
    calls = []
    monkeypatch.setattr(gui.x11focus, 'focus_pid', lambda pid: calls.append(('focus', pid)) or True)
    monkeypatch.setattr(gui.os, 'killpg', lambda pid, sig: calls.append(('disconnect', pid)))
    monkeypatch.setattr(app, '_add_app_launcher',
                        lambda resource, owner: calls.append(('add-launcher', owner.id, resource['id'])))
    monkeypatch.setattr(app, '_open_settings',
                        lambda resource, owner: calls.append(('settings', owner.id, resource['id'])))
    app._on_tray_action((action, b.id, 'same'))
    assert calls == ([(action, b.id, 'same')] if action in ('add-launcher', 'settings')
                     else [(action, 123456)])
    app._on_tray_action((action, 'missing-account', 'same'))
    child._proc.poll = lambda: 0
    app._on_tray_action((action, b.id, 'same'))
    assert len(calls) == (2 if action == 'settings' else 1)
    assert app.current is a


@pytest.mark.parametrize('running', [False, True])
def test_tile_context_menu_matches_tray_and_keeps_settings_separate(app, monkeypatch, running):
    from types import SimpleNamespace
    owner = add_saved(app, 'context', 'one@example.test')
    owner.resources[0]['type'] = 'RemoteApp'
    app._select_account(owner.id)
    child = app._child_for('same', owner)
    if running:
        child._proc = SimpleNamespace(pid=123456, poll=lambda: None)
        app._set_tile_state('same', 'state-connected', owner)
    app.win.present()
    drain()
    calls = []
    monkeypatch.setattr(app, '_on_tray_action', calls.append)
    controllers = child.observe_controllers()
    gesture = next(controllers.get_item(index) for index in range(controllers.get_n_items())
                   if isinstance(controllers.get_item(index), Gtk.GestureClick)
                   and controllers.get_item(index).get_button() == 3)
    gesture.emit('pressed', 1, 10.0, 10.0)
    drain()
    pop = child._context_menu
    buttons = [widget for widget in descendants(pop) if isinstance(widget, Gtk.Button)]
    assert [button.get_label() for button in buttons] == (
        ['Activate', 'Disconnect', 'Add app launcher…', 'Settings'] if running else
        ['Connect', 'Connect (windowed)', 'Add app launcher…', 'Settings'])
    assert buttons[-2].get_sensitive() == running
    buttons[-1].emit('clicked')
    drain()
    assert calls == [('settings', owner.id, 'same')]
    assert child._context_menu is None
    app._open_settings(child._res, owner)
    dialog = next(window for window in Gtk.Window.list_toplevels()
                  if window.get_transient_for() is app.win and window.get_modal())
    try:
        assert 'Add app launcher…' not in labels(dialog.get_child())
    finally:
        dialog.destroy()


def test_tray_refresh_exports_live_sessions_even_when_account_is_not_selected(app):
    from types import SimpleNamespace
    owner = add_saved(app, 'active-owner', 'one@example.test')
    owner.resources.append({'id': 'app', 'title': 'App', 'type': 'RemoteApp'})
    other = add_saved(app, 'other-owner', 'two@example.test')
    app._select_account(owner.id)
    for rid in ('same', 'app'):
        child = app._child_for(rid, owner)
        child._proc = SimpleNamespace(pid=123456, poll=lambda: None)
        app._set_tile_state(rid, 'state-connected', owner)
    app._select_account(other.id)
    menus = []
    app._tray = SimpleNamespace(set_menu=menus.append, set_tooltip=lambda text: None)
    try:
        drain()
        app._tray_refresh()
        menu = menus[-1]
        assert len(menu[0]['children']) == 2
        assert [node['children'][0]['action'] for node in menu[0]['children']] == [
            ('focus', owner.id, 'same'), ('focus', owner.id, 'app')]
        assert sum(node.get('action') == ('quit',) for node in menu) == 1
        owner.tiles['same']._proc.poll = lambda: 0
        app._tray_refresh()
        assert len(menus[-1][0]['children']) == 1
        assert app.current is other
    finally:
        app._tray = None


def test_settings_popover_keeps_general_options_separate(app):
    options = labels(app._settings_pop.get_child())
    assert 'Default settings…' in options
    assert 'Sign out' not in options
    assert 'Add account' not in options


def test_sign_out_does_not_break_reader_when_log_directory_disappears(app):
    from types import SimpleNamespace
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    child = app._child_for('same', a)
    child._launching = True
    app._sign_out()
    master, slave = os.pipe()
    os.close(slave)
    app._watch_session(child, a.resources[0], SimpleNamespace(poll=lambda: 0), master,
                       os.path.join(a.directory, 'feed', 'removed.log'), a)
    drain()
    assert child._launching is False
    with pytest.raises(OSError):
        os.read(master, 1)


def test_account_list_separator_is_hidden_until_accounts_exist(app):
    separator = app._account_rows.get_next_sibling()
    assert isinstance(separator, Gtk.Separator)
    assert not separator.get_visible()
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    assert separator.get_visible()
    app._sign_out()
    assert not separator.get_visible()


def test_popover_actions_follow_selected_theme(app):
    button = app._account_rows.get_next_sibling().get_next_sibling()
    app._set_theme('dark')
    drain()
    dark = button.get_style_context().get_color()
    assert dark.red > 0.8 and dark.green > 0.8
    app._set_theme('light')
    drain()
    light = button.get_style_context().get_color()
    assert light.red < 0.3 and light.green < 0.3


def test_settings_menu_has_no_trailing_separator(app):
    assert isinstance(app._settings_pop.get_child().get_last_child(), Gtk.Button)


@pytest.mark.parametrize('per_resource', [False, True])
def test_connection_settings_follow_theme(app, per_resource):
    owner = add_saved(app, 'a', 'a@example.com')
    app._select_account(owner.id)
    app._set_theme('dark')
    app._open_settings(owner.resources[0] if per_resource else None, owner)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_transient_for() is app.win and w.get_modal())
    try:
        label = dialog.get_child().get_first_child().get_first_child()
        drain()
        dark = label.get_style_context().get_color()
        assert dark.red > 0.8 and dark.green > 0.8
        app._set_theme('light')
        drain()
        light = label.get_style_context().get_color()
        assert light.red < 0.3 and light.green < 0.3
    finally:
        dialog.destroy()


def test_account_name_editor_saves_and_restores_detected_name(app):
    owner = add_saved(app, 'a', 'a@example.com')
    app._select_account(owner.id)
    for value in ('Custom company', ''):
        app._edit_account_name(owner)
        dialog = next(w for w in Gtk.Window.list_toplevels()
                      if w.get_title() == 'Edit account name' and w.get_transient_for() is app.win)
        entry = dialog.get_child().get_first_child().get_next_sibling()
        entry.set_text(value)
        dialog.get_child().get_last_child().get_last_child().emit('clicked')
        assert owner.display_name == (value or 'example.com')
        text = app._account_rows.get_first_child().get_first_child().get_child()
        assert text.get_first_child().get_text() == '✓ ' + (value or 'example.com')
        assert text.get_last_child().get_text() == 'a@example.com'


def test_background_workspace_name_does_not_replace_account_domain(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    b.resources = [dict(b.resources[0], tenant='Updated company')]
    app._populate(b.resources, b)
    text = app._account_rows.get_last_child().get_first_child().get_child()
    assert text.get_first_child().get_text() == 'example.com'
    assert app.current is a


def test_header_displays_alias_and_keeps_email_in_selector(app):
    owner = add_saved(app, 'a', 'a@example.com')
    owner.profile['alias'] = 'Tessitura Network'
    app._select_account(owner.id)
    assert app._acct_who.get_text() == 'Tessitura Network'
    text = app._account_rows.get_first_child().get_first_child().get_child()
    assert text.get_last_child().get_text() == 'a@example.com'


@pytest.mark.parametrize('menu_name', ['_account_pop', '_settings_pop'])
def test_menu_closes_when_parent_window_loses_activation(app, menu_name, monkeypatch):
    app.win.present()
    drain()
    popover = getattr(app, menu_name)
    # Disable GTK's outside-click dismissal to exercise the independent
    # activation cleanup needed when a touch interaction misses dismissal.
    popover.set_autohide(False)
    popover.popup()
    drain()
    assert popover.get_visible()
    monkeypatch.setattr(app.win, 'is_active', lambda: False)
    app.win.notify('is-active')
    drain()
    assert not popover.get_visible()


@pytest.mark.parametrize('menu_name', ['_account_pop', '_settings_pop'])
def test_menu_stays_open_while_parent_window_is_active(app, menu_name, monkeypatch):
    app.win.present()
    drain()
    popover = getattr(app, menu_name)
    popover.set_autohide(False)
    popover.popup()
    drain()
    monkeypatch.setattr(app.win, 'is_active', lambda: True)
    app.win.notify('is-active')
    drain()
    assert popover.get_visible()


@pytest.mark.parametrize('menu_name', ['_account_pop', '_settings_pop'])
def test_menu_does_not_take_an_autohide_input_grab(app, menu_name):
    assert not getattr(app, menu_name).get_autohide()


@pytest.mark.parametrize('menu_name', ['_account_pop', '_settings_pop'])
def test_touch_on_main_content_dismisses_open_menu(app, menu_name):
    app.win.present()
    drain()
    popover = getattr(app, menu_name)
    popover.set_autohide(False)
    popover.popup()
    drain()
    assert popover.get_visible()
    app._on_menu_outside_pressed(None, 1, 20, app.win.get_height() - 20)
    drain()
    assert not popover.get_visible()


def test_repeated_gui_connections_preserve_each_log(app, tmp_path, monkeypatch):
    from pathlib import Path
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    resource = a.resources[0]
    child = app._child_for(resource['id'], a)
    output = Path(a.client.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    legacy = output / 'session_previous.log'
    legacy.write_bytes(b'previous session\n')
    rdp = tmp_path / 'desktop.rdp'
    client = tmp_path / 'fake-freerdp'
    client.write_text('#!/usr/bin/python3\n'
                      'import pathlib, sys\n'
                      'print(pathlib.Path(sys.argv[1]).read_text(), end="", flush=True)\n')
    client.chmod(0o755)
    monkeypatch.setattr(gui.config, 'SDL', str(client))
    monkeypatch.setattr(gui, 'apply_client_hotkeys', lambda mode: None)
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(a.client, 'download_rdp', lambda token, res: str(rdp))

    rdp.write_text('first connection\n')
    app._launch(child, resource, False, a)
    first = {p: p.read_bytes() for p in output.glob('session_*.log')}
    rdp.write_text('second connection\n')
    app._launch(child, resource, False, a)
    assert len(list(output.glob('session_*.log'))) == 3
    assert all(p.read_bytes() == content for p, content in first.items())
    assert legacy.read_bytes() == b'previous session\n'
    logs = [p.read_bytes() for p in output.glob('session_*.log') if p != legacy]
    assert any(b'first connection' in content for content in logs)
    assert any(b'second connection' in content for content in logs)
    drain()


def test_workspace_defaults_and_resource_off_persist(app, monkeypatch):
    monkeypatch.setenv('XDG_CURRENT_DESKTOP', 'GNOME')
    owner = add_saved(app, 'demo', 'alex@example.test')
    app.selected_id = owner.id
    resource = owner.resources[0]
    app._settings['_default'] = {'new_workspace': 'on'}
    assert app._eff('new_workspace', resource, owner) == 'on'
    app._open_settings(resource, owner)
    drain()
    dialog = next(w for w in Gtk.Window.get_toplevels() if w.get_title().startswith('Settings —'))
    widgets = []
    def visit(widget):
        widgets.append(widget)
        child = widget.get_first_child()
        while child:
            visit(child)
            child = child.get_next_sibling()
    visit(dialog)
    dropdown = next(w for w in widgets if isinstance(w, Gtk.DropDown)
                    and w.get_model().get_string(0) == 'Use Default settings')
    assert dropdown.get_selected() == 0
    dropdown.set_selected(2)
    next(w for w in widgets if isinstance(w, Gtk.Button) and w.get_label() == 'Save').emit('clicked')
    assert owner.resource_settings[resource['id']]['new_workspace'] == 'off'
    assert app._eff('new_workspace', resource, owner) == 'off'


def test_workspace_placement_only_on_first_logon(app):
    from types import SimpleNamespace
    from unittest.mock import Mock
    placement = Mock()
    placement.start.return_value = False
    child = SimpleNamespace(_workspace_placement=placement)
    owner = add_saved(app, 'demo', 'alex@example.test')
    resource = owner.resources[0]
    state = {'connected': False}
    app._on_freerdp_line(child, resource, -1, 'Connection failed', state, owner)
    drain()
    placement.start.assert_not_called()
    for _ in range(2):
        app._on_freerdp_line(child, resource, -1, 'Logon Info', state, owner)
    drain()
    placement.start.assert_called_once()


@pytest.mark.parametrize('resource_settings', [False, True])
def test_workspace_setting_hidden_outside_gnome(app, monkeypatch, resource_settings):
    monkeypatch.setenv('XDG_CURRENT_DESKTOP', 'KDE')
    monkeypatch.setenv('XDG_SESSION_DESKTOP', 'gnome')
    owner = add_saved(app, 'demo', 'alex@example.test')
    app.selected_id = owner.id
    resource = owner.resources[0]
    app._settings['_default'] = {'new_workspace': 'on'}
    assert app._eff('new_workspace', resource, owner) == 'on'
    assert gui.workspace_backend() is None
    app._open_settings(resource if resource_settings else None, owner)
    drain()
    dialog = next(w for w in Gtk.Window.get_toplevels() if w != app.win)
    labels = []
    def visit(w):
        if isinstance(w, Gtk.Label):
            labels.append(w)
        child = w.get_first_child()
        while child:
            visit(child)
            child = child.get_next_sibling()
    visit(dialog)
    label = next(w for w in labels if w.get_text() == 'Start connection in a new virtual desktop')
    assert not label.get_parent().get_visible()
    note = next(w for w in labels if 'Requires the optional GNOME extension' in w.get_text())
    assert not note.get_visible()
    dialog.destroy()


def test_unified_mode_preserves_selection_and_duplicate_resource_sessions(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    child = app._child_for('same', a)
    marker = object()
    child._proc = marker
    app._set_view_mode('all')
    drain()
    assert app.current is a
    assert {tile._account.id for tile in app._tiles} == {a.id, b.id}
    assert app._child_for('same', a)._proc is marker
    assert app._child_for('same', b) is not child
    app._set_view_mode('account')
    assert app._tiles == [child]
    assert gui.storage.load_settings()['_account_view'] == 'account'


def test_view_toggle_requires_two_live_accounts(app):
    a = add_saved(app, 'a', 'a@example.com')
    app._select_account(a.id)
    assert not app._view_modes.get_visible()
    b = add_saved(app, 'b', 'b@example.com')
    app._rebuild_account_menu()
    assert app._view_modes.get_visible()
    b.removed = True
    app._rebuild_account_menu()
    assert not app._view_modes.get_visible()


def test_unified_empty_and_failed_account_keep_other_resources(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    b.resources = []
    app._select_account(a.id)
    app._set_view_mode('all')
    app._show('signin', b)
    drain()
    assert app.stack.get_visible_child_name() == 'workspaces'
    assert app._tiles[0]._account is a
    assert b.client.upn in widget_text(app._resource_box)
    assert 'Sign in' in labels(app._resource_box)


def widget_text(widget):
    text = widget.get_text() if isinstance(widget, Gtk.Label) else ''
    child = widget.get_first_child()
    while child:
        text += widget_text(child)
        child = child.get_next_sibling()
    return text


def test_sign_out_clamps_unified_mode_and_keeps_remaining_account(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    app._set_view_mode('all')
    app._sign_out()
    drain()
    assert app.view_mode == 'account'
    assert app.current is b
    assert not app._view_modes.get_visible()
    assert gui.storage.load_settings()['_account_view'] == 'account'


def test_unified_alias_workspace_groups_and_refresh_are_independent(app, monkeypatch):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    a.profile['alias'] = 'Fictional North'
    a.resources += [dict(a.resources[0], id='second', tenant='Second workspace')]
    app._select_account(a.id)
    app._set_view_mode('all')
    app._set_status('Sign in again to refresh', b)
    drain()
    text = widget_text(app._resource_box)
    assert 'Fictional North' in text
    assert 'Second workspace' in text
    assert 'b@example.com' in text
    assert 'Sign in again to refresh' in text
    assert len(app._tiles) == 3
    calls = []
    monkeypatch.setattr(app, '_interactive_signin', lambda owner: calls.append(owner.id))
    row = app._account_sections[b.id].get_first_child().get_next_sibling()
    # Activate the actual affected-account button, not the selected account.
    row.get_last_child().emit('clicked')
    assert calls == [b.id]


def find_widgets(widget, cls):
    found = [widget] if isinstance(widget, cls) else []
    child = widget.get_first_child()
    while child:
        found.extend(find_widgets(child, cls))
        child = child.get_next_sibling()
    return found


def test_account_view_groups_resources_into_collapsible_workspaces(app):
    owner = add_saved(app, 'a', 'a@example.com')
    owner.resources = [
        {'id': 'one', 'title': 'Access', 'tenant': 'Admin Workspace T1', 'type': 'RemoteApp'},
        {'id': 'two', 'title': 'Chrome', 'tenant': 'AVD-RemoteApps', 'type': 'RemoteApp'},
        {'id': 'three', 'title': 'Edge', 'workspace': 'AVD-RemoteApps',
         'tenant': 'Contoso', 'type': 'RemoteApp'},
    ]
    app._select_account(owner.id)
    drain()
    expanders = find_widgets(app._resource_box, Gtk.Expander)
    assert [expander.get_label() for expander in expanders] == [
        'Admin Workspace T1', 'AVD-RemoteApps']
    assert all(expander.get_expanded() for expander in expanders)
    assert all(isinstance(expander.get_child(), Gtk.FlowBox) for expander in expanders)
    assert [child._res['title'] for child in app._tiles] == ['Access', 'Chrome', 'Edge']
    expanders[1].set_expanded(False)
    app._render_resources()
    expanders = find_widgets(app._resource_box, Gtk.Expander)
    assert [expander.get_expanded() for expander in expanders] == [True, False]


def test_unified_view_nests_workspace_expanders_under_account(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    a.resources += [dict(a.resources[0], id='second', workspace='AVD-RemoteApps')]
    app._select_account(a.id)
    app._set_view_mode('all')
    drain()
    section = app._account_sections[a.id]
    expanders = find_widgets(section, Gtk.Expander)
    assert [expander.get_label() for expander in expanders] == ['a', 'AVD-RemoteApps']
    assert section.get_first_child().get_text().startswith(a.display_name)
    assert find_widgets(app._account_sections[b.id], Gtk.Expander)[0].get_label() == 'b'


@pytest.mark.parametrize('count', [0, 1, 2])
def test_restart_restores_mode_and_selection_or_clamps_to_single_account(app, count):
    owners = [add_saved(app, str(i), f'person{i}@example.com') for i in range(count)]
    if owners:
        app.registry.select(owners[-1].id)
    gui.storage.save_settings({'_account_view': 'all'})
    restarted = gui.AvdApp()
    restarted.set_application_id(gui.APP_ID + "restart")
    restarted.register(None)
    try:
        restarted._build_ui()
        assert restarted.view_mode == ('all' if count > 1 else 'account')
        assert restarted.selected_id == (owners[-1].id if owners else None)
        assert restarted._view_modes.get_visible() == (count > 1)
    finally:
        restarted.win.destroy()


def test_unified_connection_status_does_not_offer_reauth_or_reload_icons(app, monkeypatch):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    app._set_view_mode('all')
    drain()
    icons = []
    monkeypatch.setattr(app, '_load_icons', lambda *args: icons.append(args))
    app._set_status('Connected to Fictional desktop', a)
    drain()
    label, button = app._account_status_widgets[a.id]
    assert label.get_text() == 'Connected to Fictional desktop'
    assert not button.get_visible()
    assert not icons
    app._set_status('Sign in again to refresh', b, reauth=True)
    drain()
    assert app._account_status_widgets[b.id][1].get_visible()
    assert not icons


def test_unified_launch_and_pending_callback_use_resource_owner(app, monkeypatch):
    from types import SimpleNamespace
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    app._set_view_mode('all')
    launched = []
    monkeypatch.setattr(gui.threading, 'Thread', lambda target, args, daemon:
                        SimpleNamespace(start=lambda: target(*args)))
    monkeypatch.setattr(app, '_launch', lambda child, resource, windowed, owner, attempt=None:
                        launched.append((child._account.id, owner.id, resource['id'], windowed)))
    app._on_tile_activated(app.grid, app._child_for('same', b), windowed=True)
    assert launched == [(b.id, b.id, 'same', True)]
    assert app.current is a
    resumed = []
    monkeypatch.setattr(app, '_on_tile_activated', lambda grid, child, windowed:
                        resumed.append((child._account.id, windowed)))
    b.pending_launch = ('same', True)
    app._populate(b.resources, b)
    assert resumed == [(b.id, True)]
    assert b.pending_launch is None


def test_unified_headings_and_mode_buttons_follow_theme(app):
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    app._set_view_mode('all')
    app.win.present()
    drain()
    heading = app._account_sections[a.id].get_first_child()
    for theme, dark in [('dark', True), ('light', False)]:
        app._set_theme(theme)
        drain()
        color = heading.get_style_context().get_color()
        assert (color.red > .8) if dark else (color.red < .3)
        assert app._view_buttons['all'].get_active()
        assert not app._view_buttons['account'].get_active()


def test_renaming_other_unified_account_keeps_selected_header_identity(app, monkeypatch):
    a = add_saved(app, 'a', 'alice.north@example.com')
    b = add_saved(app, 'b', 'ben.south@example.com')
    app._select_account(a.id)
    app._set_view_mode('all')
    assert app._avatar_lbl.get_text() == 'AN'
    updates = []
    update = app._update_account
    monkeypatch.setattr(app, '_update_account', lambda who: (updates.append(who), update(who)))
    app._edit_account_name(b)
    dialog = next(w for w in Gtk.Window.list_toplevels()
                  if w.get_title() == 'Edit account name' and w.get_transient_for() is app.win)
    entry = dialog.get_child().get_first_child().get_next_sibling()
    entry.set_text('Fictional South')
    dialog.get_child().get_last_child().get_last_child().emit('clicked')
    assert b.display_name == 'Fictional South'
    assert updates and all(who == a.client.upn for who in updates)
    assert app._avatar_lbl.get_text() == 'AN'
    assert app._acct_who.get_text() == a.display_name


def test_unified_refresh_only_rebuilds_changed_owner_and_fetches_its_icons(app, monkeypatch):
    from types import SimpleNamespace
    owners = [add_saved(app, str(i), f'person{i}@example.com') for i in range(3)]
    monkeypatch.setattr(gui.threading, 'Thread', lambda target, args, daemon:
                        SimpleNamespace(start=lambda: target(*args)))
    app._select_account(owners[0].id)
    app._set_view_mode('all')
    icons = []
    monkeypatch.setattr(app, '_load_icons', lambda resources, owner, tiles: icons.append(owner.id))
    untouched_parent = app._child_for('same', owners[1]).get_parent()
    changed = [dict(owners[0].resources[0], title='Updated resource')]
    app._populate(changed, owners[0])
    assert app._child_for('same', owners[1]).get_parent() is untouched_parent
    assert icons == [owners[0].id]
    icons.clear()
    section = app._account_sections[owners[0].id]
    app._set_status('Sign in again to refresh', owners[0], reauth=True)
    drain()
    app._populate(changed, owners[0])
    assert not app._account_status_widgets[owners[0].id][1].get_visible()
    assert app._account_sections[owners[0].id] is section
    assert app._resource_box.get_first_child() is section
    assert section.get_next_sibling() is app._account_sections[owners[1].id]
    assert not icons
    app._set_view_mode('account')
    app._set_view_mode('all')
    assert not icons


def test_icon_download_reaches_owner_tile_created_while_download_is_pending(app, monkeypatch):
    import threading
    from gi.repository import Gdk
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    b.resources[0]['icon32'] = 'https://icons.example/fictional.png'
    b.token = 'fictional-token'
    started, finish = threading.Event(), threading.Event()
    png = Gdk.MemoryTexture.new(1, 1, Gdk.MemoryFormat.R8G8B8A8,
                               GLib.Bytes.new(bytes([255, 0, 0, 255])), 4).save_to_png_bytes().get_data()

    def download(url, token):
        assert token == b.token
        started.set()
        assert finish.wait(3)
        return png

    monkeypatch.setattr(gui.storage, 'bearer_bytes', download)
    worker = threading.Thread(target=gui.AvdApp._load_icons, args=(app, b.resources, b, []))
    worker.start()
    try:
        assert started.wait(3)
        assert not b.tiles
        app._set_view_mode('all')
        child = app._child_for('same', b)
        assert child._img.get_storage_type() == Gtk.ImageType.ICON_NAME
    finally:
        finish.set()
        worker.join(3)
    assert not worker.is_alive()
    drain()
    assert child._img.get_storage_type() == Gtk.ImageType.PAINTABLE
    assert app._child_for('same', a)._img.get_storage_type() == Gtk.ImageType.ICON_NAME


def test_unchanged_feed_retries_missing_icon_after_transient_failure(app, monkeypatch):
    from types import SimpleNamespace
    from gi.repository import Gdk
    a, b = add_saved(app, 'a', 'a@example.com'), add_saved(app, 'b', 'b@example.com')
    app._select_account(a.id)
    b.resources[0]['icon32'] = 'https://icons.example/fictional.png'
    b.resources.append(dict(b.resources[0], id='cached', icon32='https://icons.example/cached.png'))
    b.token = 'fictional-b-token'
    png = Gdk.MemoryTexture.new(1, 1, Gdk.MemoryFormat.R8G8B8A8,
                               GLib.Bytes.new(bytes([255, 0, 0, 255])), 4).save_to_png_bytes().get_data()
    calls = []

    def download(url, token):
        calls.append((url, token))
        if len(calls) == 1:
            raise OSError('Temporary fictional network failure')
        return png

    monkeypatch.setattr(gui.storage, 'bearer_bytes', download)
    monkeypatch.setattr(app, '_load_icons', gui.AvdApp._load_icons.__get__(app))
    monkeypatch.setattr(gui.threading, 'Thread', lambda target, args, daemon:
                        SimpleNamespace(start=lambda: target(*args)))
    app._populate(b.resources, b)
    initial = [(b.resources[0]['icon32'], b.token), (b.resources[1]['icon32'], b.token)]
    assert calls == initial
    assert not os.path.exists(gui.storage.icon_path('same', b.directory))
    app._populate(b.resources, b)
    assert calls == initial + [(b.resources[0]['icon32'], b.token)]
    assert os.path.exists(gui.storage.icon_path('same', b.directory))
    app._populate(b.resources, b)
    app._populate(a.resources, a)
    assert calls == initial + [(b.resources[0]['icon32'], b.token)]


@pytest.mark.parametrize('empty', [False, True])
def test_unchanged_account_refresh_restores_page_and_clears_stale_status(app, monkeypatch, empty):
    owner = add_saved(app, 'a', 'alice@example.com')
    if empty:
        owner.resources = []
    app._select_account(owner.id)
    app._populate(owner.resources, owner)
    section = app._account_sections[owner.id]
    icons = []
    monkeypatch.setattr(app, '_load_icons', lambda *args: icons.append(args))
    app._set_status('Could not refresh — showing saved resources', owner, reauth=True)
    app._show('busy', owner)
    drain()
    assert app.stack.get_visible_child_name() == 'busy'
    app._populate(owner.resources, owner)
    assert app.stack.get_visible_child_name() == 'workspaces'
    assert app.status.get_text() == 'Signed in as alice@example.com'
    assert not owner.needs_signin
    assert app._account_sections[owner.id] is section
    assert not icons


def test_language_selection_applies_live_and_preserves_sessions(app):
    from avd_feed_connect import i18n
    def descendants(widget):
        yield widget
        child = widget.get_first_child()
        while child:
            yield from descendants(child)
            child = child.get_next_sibling()
    widgets = list(descendants(app.win))
    dropdown = next(w for w in widgets if isinstance(w, Gtk.DropDown)
                    and w.get_model().get_string(0) == 'System default')
    owner = add_saved(app, 'fictional', 'alex@example.test')
    app._select_account(owner.id)
    owner.resources = [{'id': 'desk', 'title': 'Save', 'tenant': 'Northstar', 'type': 'Desktop'}]
    app._populate(owner.resources, owner)
    tile = owner.tiles['desk']
    from types import SimpleNamespace
    process = SimpleNamespace(poll=lambda: None)
    tile._proc = process
    tray = SimpleNamespace()
    tray.set_menu = lambda menu: setattr(tray, "menu", menu)
    tray.set_tooltip = lambda tooltip: setattr(tray, "tooltip", tooltip)
    app._tray = tray
    app._sessions[(owner.id, "desk")] = "connected"
    app._set_status(i18n._('Connected to {resource}').format(resource='Save'), owner)
    app._open_settings(None)
    dialog = next(w for w in Gtk.Window.get_toplevels()
                  if w.get_title() == 'Default connection settings')
    connection_dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown))
    connection_dropdown.set_selected(3)
    unsaved_flags = next(w for w in descendants(dialog) if isinstance(w, Gtk.Entry)
                         and w.get_placeholder_text().startswith("advanced:"))
    unsaved_flags.set_text("/gfx /network:auto")
    app._edit_account_name(owner)
    alias_dialog = next(w for w in Gtk.Window.get_toplevels() if w.get_title() == "Edit account name")
    alias_entry = next(w for w in descendants(alias_dialog) if isinstance(w, Gtk.Entry))
    alias_entry.set_text("Unsaved company name")
    for selection, language, expected in [(2, 'es-419', 'Conectado a Save'),
                                           (3, 'es-ES', 'Conectado a Save'),
                                           (4, 'es-AR', 'Conectado a Save'),
                                           (1, 'en', 'Connected to Save')]:
        dropdown.set_selected(selection)
        drain()
        assert gui.storage.load_settings()['_language'] == language
        assert app.status.get_text() == expected
        assert owner.tiles['desk'] is tile and tile._proc is process
        assert app.current is owner
        assert tray.menu[-1]['label'] == ('Quit' if language == 'en' else 'Salir')
        assert str(tray.tooltip) == ('1 session connected' if language == 'en' else '1 sesión conectada')
        assert app._sessions[(owner.id, 'desk')] == 'connected'
        assert connection_dropdown.get_selected() == 3
        assert unsaved_flags.get_text() == '/gfx /network:auto'
        assert alias_entry.get_text() == 'Unsaved company name'
        assert alias_dialog.get_title() == ('Edit account name' if language == 'en' else 'Editar nombre de la cuenta')
        assert any(isinstance(w, Gtk.Label) and w.get_text() == 'Save'
                   for w in descendants(tile))  # resource title must never be translated
        assert dialog.get_title() == ('Default connection settings' if language == 'en'
                                      else 'Configuración de conexión predeterminada')
        assert any(isinstance(w, Gtk.Button) and w.get_label() ==
                   ('Save' if language == 'en' else 'Guardar') for w in descendants(dialog))
    alias_dialog.destroy()
    dialog.destroy()
    tile._proc = None
    app._tray = None


def test_tile_state_labels_are_derived_from_state_and_translate_live(app):
    owner = add_saved(app, 'demo', 'alex@example.test')
    app._select_account(owner.id)
    tile = owner.tiles['same']
    app._set_tile_state('same', 'state-connecting', owner)
    drain()
    assert tile._pill.get_visible() and tile._pill.get_text() == 'CONNECTING'
    app._set_language('es-AR')
    assert tile._pill.get_text() == 'CONECTANDO'
    app._set_tile_state('same', 'state-connected', owner)
    drain()
    assert tile._pill.get_text() == 'CONECTADO'
    assert tile._tile.has_css_class('tile-connected')
    assert app._sessions[(owner.id, 'same')] == 'connected'
    app._set_tile_state('same', 'state-ended', owner)
    drain()
    assert not tile._pill.get_visible()
    assert not tile._tile.has_css_class('tile-connected')
    assert (owner.id, 'same') not in app._sessions
    app._set_language('en')


def test_localization_registrations_follow_native_lifetime_without_language_refresh():
    import gc
    from avd_feed_connect.gui import localization
    from avd_feed_connect.i18n import _
    gc.collect()
    registries = (localization._widgets, localization._models, localization._dropdowns)
    baseline = tuple(map(len, registries))
    parent = Gtk.Box()
    label = localization.create(Gtk.Label, label=_('Save'))
    dropdown = localization.create(Gtk.DropDown,
                                  model=localization.strings([_('Cancel'), _('Save')]))
    parent.append(label)
    parent.append(dropdown)
    del label, dropdown
    gc.collect()
    assert tuple(map(len, registries)) == tuple(count + 1 for count in baseline)
    # Native ownership, rather than the Python wrapper, retains each binding.
    assert parent.get_first_child()._translation_bindings['label'].source == 'Save'
    while child := parent.get_first_child():
        parent.remove(child)
    del child, parent
    gc.collect()
    # No configure/refresh call is needed to remove dead registrations.
    assert tuple(map(len, registries)) == baseline


def descendants(widget):
    yield widget
    child = widget.get_first_child()
    while child:
        yield from descendants(child)
        child = child.get_next_sibling()


def test_custom_shortcuts_roundtrip_in_default_settings(app):
    app._open_settings(None)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Default connection settings')
    mode = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                and w.get_model().get_string(0) == 'Automatic (FreeRDP default)')
    mode.set_selected(3)
    drain()
    modifiers = {w.get_label(): w for w in descendants(dialog) if isinstance(w, Gtk.CheckButton)}
    modifiers['Right Ctrl'].set_active(True)
    modifiers['Right Shift'].set_active(True)
    disconnect = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                      and w.get_name() == 'SDL_Disconnect')
    disconnect.set_selected(37)  # F12, after A-Z and F1-F11
    next(w for w in descendants(dialog) if isinstance(w, Gtk.Button) and w.get_label() == 'Save').emit('clicked')
    saved = gui.storage.load_settings()['_default']['hotkeys']
    assert set(saved['modifiers']) == {'KMOD_RSHIFT', 'KMOD_RCTRL'}
    assert saved['bindings']['SDL_Disconnect'] == 'SDL_SCANCODE_F12'
    app._open_settings(None)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Default connection settings')
    mode = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                and w.get_model().get_string(0) == 'Automatic (FreeRDP default)')
    assert mode.get_selected() == 3
    dialog.destroy()



def test_custom_shortcuts_validate_and_translate_live(app):
    app._open_settings(None)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Default connection settings')
    mode = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                and w.get_model().get_string(0) == 'Automatic (FreeRDP default)')
    mode.set_selected(3)
    save = next(w for w in descendants(dialog) if isinstance(w, Gtk.Button) and w.get_label() == 'Save')
    checks = [w for w in descendants(dialog) if isinstance(w, Gtk.CheckButton)]
    for check in checks:
        check.set_active(False)
    assert not save.get_sensitive()
    checks[1].set_active(True)
    assert save.get_sensitive()
    actions = {w.get_name(): w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
               and w.get_name().startswith('SDL_')}
    actions['SDL_Disconnect'].set_selected(actions['SDL_Minimize'].get_selected())
    assert not save.get_sensitive()
    next(w for w in descendants(dialog) if isinstance(w, Gtk.Button)
         and w.get_label() == 'Restore FreeRDP shortcuts').emit('clicked')
    assert save.get_sensitive()
    assert [check.get_label() for check in checks if check.get_active()] == ['Right Shift']
    assert actions['SDL_Disconnect'].get_selected() == 3  # D
    for language in ('es-AR', 'es-419', 'es-ES'):
        app._set_language(language)
        assert checks[1].get_label() == 'Ctrl derecho'
        assert save.get_label() == 'Guardar'
        assert any(isinstance(w, Gtk.Label) and w.get_text() == 'Restablecer atajos de FreeRDP'
                   for w in descendants(dialog))
        assert mode.get_selected() == 4
    app._set_language('en')
    dialog.destroy()


def test_custom_shortcuts_inherit_and_override_per_resource(app):
    owner = add_saved(app, 'a', 'a@example.com')
    resource = owner.resources[0]
    custom = {'modifiers': ['KMOD_RCTRL', 'KMOD_RSHIFT'], 'bindings': {
        'SDL_Disconnect': 'SDL_SCANCODE_D', 'SDL_Minimize': 'SDL_SCANCODE_M',
        'SDL_Fullscreen': 'SDL_SCANCODE_RETURN', 'SDL_Resizeable': 'SDL_SCANCODE_R',
        'SDL_Grab': 'SDL_SCANCODE_G'}}
    app._settings['_default'] = {'hotkeys': custom}
    assert app._eff('hotkeys', resource, owner) == custom
    owner.resource_settings[resource['id']] = {'hotkeys': 'off'}
    assert app._eff('hotkeys', resource, owner) == 'off'
    owner.resource_settings[resource['id']] = {'hotkeys': 'auto'}
    assert app._eff('hotkeys', resource, owner) == custom


def test_restore_shortcuts_persists_defaults_mode(app):
    app._open_settings(None)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Default connection settings')
    mode = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                and w.get_model().get_string(0) == 'Automatic (FreeRDP default)')
    mode.set_selected(3)
    next(w for w in descendants(dialog) if isinstance(w, Gtk.Button)
         and w.get_label() == 'Restore FreeRDP shortcuts').emit('clicked')
    next(w for w in descendants(dialog) if isinstance(w, Gtk.Button)
         and w.get_label() == 'Save').emit('clicked')
    assert gui.storage.load_settings()['_default']['hotkeys'] == 'defaults'


def test_unknown_saved_shortcut_blocks_save(app):
    from avd_feed_connect.rdp.launcher import HOTKEY_DEFAULTS
    app._settings['_default'] = {'hotkeys': {
        'modifiers': ['KMOD_RSHIFT'],
        'bindings': dict(HOTKEY_DEFAULTS, SDL_Disconnect='SDL_SCANCODE_UNKNOWN')}}
    app._open_settings(None)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Default connection settings')
    save = next(w for w in descendants(dialog) if isinstance(w, Gtk.Button) and w.get_label() == 'Save')
    assert not save.get_sensitive()
    dialog.destroy()


def test_custom_shortcut_validation_follows_mode_values_when_reordered(app, monkeypatch):
    pairs = list(zip(gui.storage.HOTKEY_VALUES, gui.storage.HOTKEY_LABELS))
    pairs[2], pairs[3] = pairs[3], pairs[2]
    monkeypatch.setattr(gui.storage, 'HOTKEY_VALUES', [value for value, _ in pairs])
    monkeypatch.setattr(gui.storage, 'HOTKEY_LABELS', [label for _, label in pairs])
    app._open_settings(None)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Default connection settings')
    mode = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                and w.get_model().get_string(0) == 'Automatic (FreeRDP default)')
    mode.set_selected(gui.storage.HOTKEY_VALUES.index('custom'))
    save = next(w for w in descendants(dialog) if isinstance(w, Gtk.Button) and w.get_label() == 'Save')
    checks = [w for w in descendants(dialog) if isinstance(w, Gtk.CheckButton)]
    assert all(w.is_visible() for w in checks)
    for check in checks:
        check.set_active(False)
    assert not save.get_sensitive()
    mode.set_selected(gui.storage.HOTKEY_VALUES.index('off'))
    assert save.get_sensitive()
    dialog.destroy()


def test_authentication_setting_roundtrip_and_inheritance(app):
    owner = add_saved(app, 'a', 'test@example.test')
    res = owner.resources[0]
    app._settings['_default'] = {'sec': 'aad'}
    assert app._eff('sec', res, owner) == 'aad'
    app._open_settings(res, owner)
    drain()
    dialog = next(w for w in Gtk.Window.list_toplevels() if w.get_title().startswith('Settings —'))
    dropdown = next(w for w in descendants(dialog) if isinstance(w, Gtk.DropDown)
                    and w.get_model().get_string(0) == 'Automatic (use feed or remembered mode)')
    dropdown.set_selected(2)
    next(w for w in descendants(dialog) if isinstance(w, Gtk.Button) and w.get_label() == 'Save').emit('clicked')
    assert owner.resource_settings[res['id']]['sec'] == 'nla'


def test_authentication_remembered_only_after_logon_and_account_scoped(app):
    from types import SimpleNamespace
    from avd_feed_connect.rdp.security import SecurityDecision
    a,b = add_saved(app, 'a', 'a@example.test'), add_saved(app, 'b', 'b@example.test')
    res = a.resources[0]
    child = SimpleNamespace(_security_decision=SecurityDecision('aad','connection setting',[],'fingerprint'))
    state = {'connected':False}
    app._on_freerdp_line(child,res,-1,'ERRCONNECT_LOGON_FAILURE',state,a)
    drain()
    assert res['id'] not in a.auth_modes
    app._on_freerdp_line(child,res,-1,'Logon Info',state,a)
    drain()
    assert a.auth_modes[res['id']] == {'mode':'aad','fingerprint':'fingerprint'}
    assert res['id'] not in b.auth_modes


@pytest.mark.parametrize('override', ['aad', 'nla'])
@pytest.mark.parametrize('teams', [False, True])
@pytest.mark.parametrize('backend', ['wayland', 'x11'])
@pytest.mark.parametrize('timeout_override', [None, '/timeout:120000'])
def test_gui_launch_passes_only_one_selected_security_mode(app, tmp_path, monkeypatch, override, teams, backend, timeout_override):
    from pathlib import Path
    owner = add_saved(app, 'auth-test', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]; child = app._child_for(res['id'], owner)
    Path(owner.client.output_dir).mkdir(parents=True, exist_ok=True)
    path = tmp_path / 'desktop.rdp'; path.write_text('enablerdsaadauth:i:0\n')
    fake = tmp_path / 'client'
    fake.write_text('#!/usr/bin/python3\nimport os, sys\n'
                    'print(" ".join(sys.argv[1:]), flush=True)\n'
                    'print("backend=" + os.environ.get("SDL_VIDEODRIVER", ""), flush=True)\n'
                    'assert "FREERDP_AAD_TOKEN_FD" not in os.environ\n'
                    'print("token-channel=" + str("AVD_AAD_AUTH_SOCKET" in os.environ), flush=True)\n'
                    'print("wayland=" + os.environ.get("WAYLAND_DISPLAY", ""), flush=True)\n')
    fake.chmod(0o755)
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp', lambda *args: str(path))
    monkeypatch.setenv('AVD_SEC', override)
    monkeypatch.setenv('WAYLAND_DISPLAY', 'wayland-test')
    monkeypatch.delenv('SDL_VIDEODRIVER', raising=False)
    monkeypatch.setattr(app, '_teams_plugin_available', lambda: True)
    app._settings['_teams_redir'] = teams
    app._settings['_default'] = {'display_backend': backend}
    owner.resource_settings[res['id']] = {
        'extra_args': '/sec:nla /gfx' + (f' {timeout_override}' if timeout_override else '')}
    app._launch(child,res,False,owner)
    logs=list(Path(owner.client.output_dir).glob('session_*.log'))
    assert len(logs)==1
    text=logs[0].read_text()
    assert f'[AVD auth] mode={override}; reason=AVD_SEC override' in text
    assert text.count('/sec:')==1
    assert f'/sec:{override}' in text
    assert f'backend={backend}' in text
    assert f'token-channel={override == "aad"}' in text
    assert 'wayland=wayland-test' in text
    assert ('/dvc:teams-redir' in text) == teams
    assert ('+geometry' in text) == teams
    assert '-sdl-connection-dialog' in text
    assert '/wm-class:' + gui.desktop_identity(owner.id, res['id']) in text.split()
    assert [arg for arg in text.split() if arg.startswith('/timeout:')] == (
        ['/timeout:300000'] + ([timeout_override] if timeout_override else []))


@pytest.mark.parametrize('token', ['private-session-token', None])
def test_gui_launch_acquires_session_token_or_falls_back_without_logging_token(app, tmp_path, monkeypatch, token):
    from pathlib import Path
    owner = add_saved(app, 'silent-auth', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = app._child_for(res['id'], owner)
    path = tmp_path / 'desktop.rdp'
    path.write_text('enablerdsaadauth:i:1\n')
    fake = tmp_path / 'client'
    fake.write_text(
        '#!/usr/bin/python3\n'
        'import json, os, socket, sys\n'
        'print("azure-options=" + json.dumps([arg for arg in sys.argv[1:] '
        'if arg.startswith("/azure:")]), flush=True)\n'
        'with socket.socket(socket.AF_UNIX) as s:\n'
        ' s.settimeout(3)\n'
        ' s.connect(os.environ["AVD_AAD_AUTH_SOCKET"])\n'
        ' data=json.dumps({"jsonrpc":"2.0","id":1,"method":"acquire_token",'
        '"params":{"scope":"host-scope","req_cnf":"connection-key"}}).encode()\n'
        ' s.sendall(data+b"\\n")\n'
        ' response=json.loads(s.makefile("rb").readline()).get("result",{})\n'
        f' assert response.get("access_token")=={token!r}\n'
        'if response.get("access_token"):\n'
        ' print("silent-auth-ok",flush=True)\n'
        'else:\n'
        ' print("Browse to: https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize",flush=True)\n')
    fake.chmod(0o755)
    monkeypatch.setattr(gui.config, 'SDL', str(fake))
    monkeypatch.setattr(app, '_ensure_token', lambda session: True)
    monkeypatch.setattr(owner.client, 'download_rdp', lambda *args: str(path))
    calls = []
    def acquire(scope, key, active):
        assert active()
        calls.append((scope, key))
        return token
    monkeypatch.setattr(owner, 'acquire_session_token', acquire)
    browser = []
    monkeypatch.setattr(app, '_resolve_aad_browser', lambda *args: browser.append(True))
    monkeypatch.setenv('AVD_SEC', 'aad')
    monkeypatch.setenv('AVD_SCHEME_SIGNIN', '1')
    app._launch(child, res, False, owner)
    drain()
    text = next(Path(owner.client.output_dir).glob('session_*.log')).read_text()
    azure = json.loads(next(line.partition("azure-options=")[2]
                            for line in text.splitlines() if line.startswith("azure-options=")))
    assert len(azure) == 1
    assert "avd-access:" in azure[0]
    assert "auth-helper:" in azure[0]
    if os.environ.get("AVD_TEST_FREERDP"):
        import ctypes
        library = ctypes.CDLL("libfreerdp-client3.so.3")
        library.freerdp_settings_new.argtypes = [ctypes.c_uint32]
        library.freerdp_settings_new.restype = ctypes.c_void_p
        library.freerdp_settings_free.argtypes = [ctypes.c_void_p]
        library.freerdp_settings_get_string.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        library.freerdp_settings_get_string.restype = ctypes.c_char_p
        parse = library.freerdp_client_settings_parse_command_line
        parse.argtypes = [ctypes.c_void_p, ctypes.c_int,
                          ctypes.POINTER(ctypes.c_char_p), ctypes.c_int]
        parse.restype = ctypes.c_int
        args = ["sdl-freerdp", "/v:example.invalid"] + azure
        argv = (ctypes.c_char_p * len(args))(*(arg.encode() for arg in args))
        settings = library.freerdp_settings_new(0)
        assert settings
        try:
            assert parse(settings, len(args), argv, False) == 0
            redirect = gui.config.azure_arg(scheme=True).split("avd-access:", 1)[1]
            assert library.freerdp_settings_get_string(settings, 2023).decode() == redirect
            assert library.freerdp_settings_get_string(settings, 2028).decode() == gui.__file__
        finally:
            library.freerdp_settings_free(settings)
    assert calls == [("host-scope", "connection-key")]
    assert ("silent-auth-ok" in text) == bool(token)
    assert bool(browser) == (token is None)
    assert "private-session-token" not in text


@pytest.mark.parametrize('remoteapp', [False, True])
def test_native_connection_stages_use_only_fixed_safe_messages(app, remoteapp):
    from types import SimpleNamespace
    owner = add_saved(app, 'stages', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = SimpleNamespace()
    state = {'connected': False, 'remoteapp_connection': object() if remoteapp else None}
    app._set_connecting(res['id'], res['title'], True, owner)
    drain()
    prefix = ('[INFO][com.freerdp.client.sdl.remoteapp.diag] - '
              '[sdl_OnStateChangedEventHandler]: RDIAG progress stage=')
    expected = [
        'Connecting to the remote host…', 'Authenticating with the remote host…',
        'Waiting for Windows to prepare your session…', 'Configuring remote displays…',
        'Finalizing the remote session…',
        'Waiting for the remote application…' if remoteapp else 'Waiting for the remote desktop…',
    ]
    for stage, message in enumerate(expected, 1):
        app._on_freerdp_line(child, res, -1, prefix + str(stage), state, owner)
        drain()
        assert app._connect_detail.get_text() == message
    for line in (prefix + '7', prefix + '2 private=never-in-ui',
                 '[other.logger] [sdl_OnStateChangedEventHandler]: RDIAG progress stage=2'):
        app._on_freerdp_line(child, res, -1, line, state, owner)
        drain()
        assert app._connect_detail.get_text() == expected[-1]
    app._on_freerdp_line(child, res, -1, 'Logon Info', state, owner)
    drain()
    app._on_freerdp_line(child, res, -1, prefix + '1', state, owner)
    drain()
    assert not app._connect_overlay.get_visible()
    assert app._connect_detail.get_text() == expected[-1]


@pytest.mark.parametrize('transport_owner', [True, False])
def test_connected_remoteapp_can_reopen_without_replacing_transport_attempt(
        app, monkeypatch, transport_owner):
    import threading
    import time
    from types import SimpleNamespace
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner = add_saved(app, 'reopen', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    res['type'] = 'RemoteApp'
    child = app._child_for(res['id'], owner)
    process = SimpleNamespace(poll=lambda: None)
    child._proc = process
    child._launching = transport_owner
    original = ConnectionAttempt()
    original.is_current = lambda: child._attempt is original
    child._attempt = original
    if transport_owner:
        original.attach(process)
    entered, release = threading.Event(), threading.Event()
    requests, active = [], []

    def launch(payload, still_active):
        requests.append(payload)
        active.append(still_active())
        entered.set()
        release.wait(5)

    connection = SimpleNamespace(process=process, closed=False, launch=launch)
    child._remoteapp_connection = connection
    child._remoteapp_request = SimpleNamespace(payload=b'original app request')
    app._set_tile_state(res['id'], 'state-connected', owner)
    drain()
    assert child._pill.get_text() == 'SESSION ACTIVE'
    monkeypatch.setattr(app, '_launch', lambda *args: pytest.fail('must reuse the connection'))
    try:
        app._on_tile_activated(None, child)
        assert entered.wait(2)
        app._on_tile_activated(None, child)
        assert requests == [b'original app request'] and active == [True]
        assert child._attempt is original and original.active()
        assert child._proc is process
        assert not app._connect_overlay.get_visible()
    finally:
        release.set()
        deadline = time.monotonic() + 2
        while child._relaunching and time.monotonic() < deadline:
            time.sleep(.005)
    assert not child._relaunching
    drain()
    assert app._sessions[(owner.id, res['id'])] == 'connected'
    assert child._attempt is original and original.active()


def test_native_connection_progress_updates_existing_overlay(app):
    from types import SimpleNamespace
    owner = add_saved(app, 'progress', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = SimpleNamespace()
    state = {'connected': False}
    app._set_connecting(res['id'], res['title'], True, owner)
    drain()
    windows = set(Gtk.Window.list_toplevels())
    prefix = '[INFO][com.freerdp.client.SDL] - '
    for line, expected in (
            ('[arm-transport] Starting your VM. It may take up to 5 minutes',
             'Starting your virtual machine…'),
            ('[arm-transport] retry 2/10, delaying 15000 ms before next attempt',
             'Retrying connection (2/10)…'),
            ('unrelated output with private=not-for-ui', 'Retrying connection (2/10)…')):
        app._on_freerdp_line(child, res, -1, prefix + line, state, owner)
        drain()
        assert app._connect_detail.get_text() == expected
        assert app._connect_overlay.get_visible()
        assert set(Gtk.Window.list_toplevels()) == windows
    app._on_freerdp_line(child, res, -1, 'Logon Info', state, owner)
    drain()
    assert not app._connect_overlay.get_visible()
    app._on_freerdp_line(child, res, -1, prefix + '[connection] retry 1/10, '
                         'delaying 15000 ms before next attempt', state, owner)
    drain()
    assert app._connect_detail.get_text() == 'Retrying connection (2/10)…'
    assert not app._connect_overlay.get_visible()


def test_remoteapp_reopen_completion_cannot_replace_disconnect_status(app):
    from types import SimpleNamespace
    owner = add_saved(app, "ended-reopen", "test@example.test")
    app._select_account(owner.id)
    res = owner.resources[0]
    child = app._child_for(res["id"], owner)
    connection = SimpleNamespace(closed=False, process=SimpleNamespace(poll=lambda: None))
    child._remoteapp_connection = connection

    def launch(*args):
        connection.closed = True
        app._set_status("Session ended", owner)
    connection.launch = launch
    app._reopen_remoteapp(child, res, owner, connection, SimpleNamespace(payload=b"request"))
    drain()
    assert app.status.get_text() == "Session ended"


@pytest.mark.parametrize("outcome", ["cancel", "confirm", "ended"])
def test_app_launcher_requires_confirmation_and_explicit_running_window(app, monkeypatch, outcome):
    import time
    from types import SimpleNamespace
    owner = add_saved(app, "launcher", "test@example.test")
    app._select_account(owner.id)
    res = owner.resources[0]
    res["type"] = "RemoteApp"
    child = app._child_for(res["id"], owner)
    windows = [
        {"id": "first-identity", "title": "Another app"},
        {"id": "chosen-identity", "title": "The intended app"},
    ]
    child._remoteapp_connection = SimpleNamespace(
        closed=False, process=SimpleNamespace(poll=lambda: None),
        window_identities=SimpleNamespace(windows=lambda: windows))
    created, notices, errors = [], [], []
    monkeypatch.setattr(gui, "launcher_icon", lambda path: b"synthetic-icon")
    monkeypatch.setattr(gui, "install_launcher", lambda *args: created.append(args))
    monkeypatch.setattr(app, "_toast", notices.append)
    monkeypatch.setattr(app, "_error", errors.append)
    app._add_app_launcher(res, owner)
    drain()
    dialog = next(window for window in Gtk.Window.list_toplevels()
                  if window.get_title() == "Add app launcher")
    assert dialog.get_transient_for() is None
    widgets = list(descendants(dialog.get_child()))
    assert any(owner.display_name in widget.get_text()
               for widget in widgets if isinstance(widget, Gtk.Label))
    picker = next(widget for widget in widgets if isinstance(widget, Gtk.DropDown))
    picker.set_selected(1)
    assert created == []
    if outcome == "ended":
        child._remoteapp_connection.process.poll = lambda: 0
    button = next(widget for widget in widgets if isinstance(widget, Gtk.Button)
                  and widget.get_label() == ("Cancel" if outcome == "cancel" else "OK"))
    button.emit("clicked")
    deadline = time.monotonic() + 2
    while outcome == "confirm" and not notices and time.monotonic() < deadline:
        drain()
        time.sleep(.005)
    drain()
    if outcome == "confirm":
        assert len(created) == 1
        assert created[0][0] == "chosen-identity"
        assert created[0][2:] == (owner.id, res["id"], b"synthetic-icon")
    else:
        assert created == []
    assert bool(errors) == (outcome == "ended")
    dialog.destroy()


@pytest.mark.parametrize('outcome', ['confirm', 'cancel', 'removed'])
def test_desktop_launcher_confirmation_needs_no_running_window(app, monkeypatch, outcome):
    import time
    owner = add_saved(app, 'desktop-launcher', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    created, notices, errors = [], [], []
    monkeypatch.setattr(gui, 'launcher_icon', lambda path: b'synthetic-icon')
    monkeypatch.setattr(gui, 'install_launcher', lambda *args: created.append(args))
    monkeypatch.setattr(app, '_toast', notices.append)
    monkeypatch.setattr(app, '_error', errors.append)
    app._add_app_launcher(res, owner)
    dialog = next(window for window in Gtk.Window.list_toplevels()
                  if window.get_title() == 'Add app launcher')
    widgets = list(descendants(dialog.get_child()))
    assert not any(isinstance(widget, Gtk.DropDown) for widget in widgets)
    assert created == []
    if outcome == 'removed':
        owner.removed = True
    next(widget for widget in widgets if isinstance(widget, Gtk.Button)
         and widget.get_label() == ('Cancel' if outcome == 'cancel' else 'OK')).emit('clicked')
    deadline = time.monotonic() + 2
    while outcome == 'confirm' and not notices and time.monotonic() < deadline:
        drain()
        time.sleep(.005)
    drain()
    assert created == ([(gui.desktop_identity(owner.id, res['id']),
                         f'{res["title"]} — {gui.tray_menu.workspace_name(res)} ({owner.display_name})',
                         owner.id, res['id'], b'synthetic-icon')] if outcome == 'confirm' else [])
    assert bool(errors) == (outcome == 'removed')
    dialog.destroy()


def test_app_launcher_routes_to_exact_account_and_resource(app, monkeypatch):
    from gi.repository import Gio
    from avd_feed_connect.gui.launchers import launch_uri
    first = add_saved(app, "source-one", "one@example.test")
    second = add_saved(app, "source-two", "two@example.test")
    app._select_account(first.id)
    opened, errors = [], []
    monkeypatch.setattr(app, "do_activate", lambda: None)
    monkeypatch.setattr(app, "_on_tile_activated", lambda _, child: opened.append(child._account))
    monkeypatch.setattr(app, "_error", errors.append)
    uri = launch_uri(second.id, "same")
    app.do_open([Gio.File.new_for_uri(uri)], 1, "")
    assert opened == [second] and app.selected_id == second.id
    second.removed = True
    app.do_open([Gio.File.new_for_uri(uri)], 1, "")
    assert opened == [second] and len(errors) == 1


def test_connection_progress_ignores_hidden_and_cancelled_attempts(app):
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner = add_saved(app, 'progress', 'test@example.test')
    hidden = add_saved(app, 'hidden', 'other@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    app._set_connecting(res['id'], res['title'], True, owner)
    app._set_connecting(res['id'], res['title'], True, hidden)
    drain()
    app._set_connecting_detail(res['id'], 'Hidden account status', hidden)
    attempt = ConnectionAttempt()
    app._set_connecting_detail(res['id'], 'Cancelled status', owner, attempt)
    attempt.cancel()
    drain()
    assert app._connect_detail.get_text() == 'Securing your session'
    app._set_connecting(res['id'], res['title'], False, owner)
    app._set_connecting_detail(res['id'], 'Late status', owner)
    drain()
    assert app._connect_detail.get_text() == 'Securing your session'
    assert not app._connect_overlay.get_visible()


def test_failed_connection_preserves_safe_error_without_native_popup(app, tmp_path):
    import pty
    from types import SimpleNamespace
    owner = add_saved(app, 'failure', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]
    child = app._child_for(res['id'], owner)
    app._set_connecting(res['id'], res['title'], True, owner)
    drain()
    master, slave = pty.openpty()
    os.write(slave, b'[ERROR] ERRCONNECT_TLS_CONNECT_FAILED private=not-for-ui\n')
    os.close(slave)
    app._watch_session(child, res, SimpleNamespace(poll=lambda: 1), master,
                       str(tmp_path / 'failed.log'), owner)
    drain()
    assert app.status.get_text() == ('Could not connect to test@example.test: '
                                    'ERRCONNECT_TLS_CONNECT_FAILED')
    assert not app._connect_overlay.get_visible()


def test_cancel_pending_connection_allows_retry_without_touching_connected_session(app):
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner = add_saved(app, 'cancel', 'test@example.test')
    app._select_account(owner.id)
    res = owner.resources[0]; child = app._child_for(res['id'], owner)
    attempt = ConnectionAttempt();child._attempt=attempt;child._launching=True
    attempt.is_current = lambda: child._attempt is attempt
    app._set_connecting(res['id'],res['title'],True,owner)
    other = add_saved(app, 'connected', 'other@example.test')
    app._set_tile_state(other.resources[0]['id'],'state-connected',other)
    drain()
    app._cancel_connection(child,res,owner,attempt)
    drain()
    assert attempt.cancelled.is_set()
    assert not child._launching
    assert not app._connect_overlay.get_visible()
    assert app._sessions[(other.id,other.resources[0]['id'])]=='connected'
    assert child._proc is None


def test_cancelled_attempt_cannot_restore_overlay_or_connected_state(app):
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner=add_saved(app,'cancel','test@example.test');app._select_account(owner.id)
    res=owner.resources[0];child=app._child_for(res['id'],owner)
    old=ConnectionAttempt();child._attempt=old;old.is_current=lambda: child._attempt is old
    app._set_connecting(res['id'],res['title'],True,owner,attempt=old)
    old.cancel()
    new=ConnectionAttempt();child._attempt=new;new.is_current=lambda: child._attempt is new
    app._set_tile_state(res['id'],'state-connecting',owner,attempt=new)
    app._set_tile_state(res['id'],'state-connected',owner,attempt=old)
    drain()
    assert app._sessions[(owner.id,res['id'])]=='connecting'
    assert (owner.id,res['id']) not in app._connecting


def test_cancelled_launch_never_downloads_or_starts_client(app, monkeypatch):
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner=add_saved(app,'cancel','test@example.test');app._select_account(owner.id)
    res=owner.resources[0];child=app._child_for(res['id'],owner)
    attempt=ConnectionAttempt();attempt.cancel()
    monkeypatch.setattr(app,'_ensure_token',lambda *_: pytest.fail('cancelled launch must not authenticate'))
    app._launch(child,res,False,owner,attempt)


def test_closing_connection_login_cancels_immediately(app, monkeypatch):
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner=add_saved(app,'close-auth','test@example.test');app._select_account(owner.id)
    res=owner.resources[0];child=app._child_for(res['id'],owner)
    attempt=ConnectionAttempt();child._attempt=attempt;child._launching=True
    attempt.is_current=lambda: child._attempt is attempt
    # Exercise real GTK close-request without any navigation or remote service.
    monkeypatch.setattr(gui.WebKit.WebView, 'load_uri', lambda *_: None)
    app._set_connecting(res['id'],res['title'],True,owner,attempt=attempt)
    app._resolve_aad(-1,'https://login.microsoftonline.com/common',res,owner,attempt)
    window=next(w for w in Gtk.Window.list_toplevels() if w.get_title() == 'Sign in — '+res['title'])
    window.emit('close-request')
    drain()
    assert attempt.cancelled.is_set()
    assert attempt.close_auth is None
    assert not child._launching
    assert not app._connect_overlay.get_visible()


def test_overlay_close_button_cancels_pending_attempt(app):
    from avd_feed_connect.rdp.attempt import ConnectionAttempt
    owner=add_saved(app,'button','test@example.test');app._select_account(owner.id)
    res=owner.resources[0];child=app._child_for(res['id'],owner)
    attempt=ConnectionAttempt();child._attempt=attempt;child._launching=True
    attempt.is_current=lambda: child._attempt is attempt
    app._set_connecting(res['id'],res['title'],True,owner,attempt=attempt)
    drain()
    assert app._connect_overlay.get_can_target()
    button=next(w for w in descendants(app._connect_overlay) if isinstance(w,Gtk.Button))
    button.emit('clicked');drain()
    assert attempt.cancelled.is_set()
    assert not app._connect_overlay.get_visible()
