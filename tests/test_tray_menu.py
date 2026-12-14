"""build_menu: the tray's right-click menu layout."""

from avd_feed_connect.gui.tray_menu import SEPARATOR, build_menu


def _res(rid, title, tenant="Contoso"):
    return {"id": rid, "title": title, "tenant": tenant}


def _labels(items):
    return [i.get("label") for i in items]


def test_workspaces_are_disabled_headers_in_feed_order():
    items = build_menu([_res("a", "Dev"), _res("b", "Ops", "Fabrikam"),
                        _res("c", "Win11")], {})
    assert _labels(items[:5]) == ["CONTOSO", "Dev", "Win11", "FABRIKAM", "Ops"]
    assert not items[0]["enabled"] and not items[3]["enabled"]
    assert items[0]["action"] is None


def test_idle_resource_offers_connect_and_windowed():
    vm = build_menu([_res("a", "Dev")], {})[1]
    assert vm["label"] == "Dev"
    assert [(c["label"], c["action"]) for c in vm["children"]] == [
        ("Connect", ("connect", "a")), ("Connect (windowed)", ("connect-windowed", "a"))]


def test_connected_resource_offers_focus_and_disconnect():
    vm = build_menu([_res("a", "Dev")], {"a": {"state": "connected", "running": True}})[1]
    assert vm["label"] == "● Dev"
    assert [c["action"] for c in vm["children"]] == [("focus", "a"), ("disconnect", "a")]


def test_connecting_without_process_is_not_actionable():
    vm = build_menu([_res("a", "Dev")], {"a": {"state": "connecting", "running": False}})[1]
    assert vm["label"] == "○ Dev"
    assert [(c["label"], c["enabled"]) for c in vm["children"]] == [("Connecting…", False)]


def test_connecting_with_process_can_be_focused_or_cancelled():
    vm = build_menu([_res("a", "Dev")], {"a": {"state": "connecting", "running": True}})[1]
    assert [c["label"] for c in vm["children"]] == ["Connecting…", "Activate", "Disconnect"]


def test_footer_and_empty_feed():
    items = build_menu([], {})
    assert items[0]["label"] == "No workspaces yet" and not items[0]["enabled"]
    assert items[1] == SEPARATOR
    assert [i["action"] for i in items[2:]] == [("refresh",), ("show",), ("quit",)]


def test_workspace_falls_back_to_publisher():
    items = build_menu([{"id": "a", "title": "Dev", "tenant": "", "publisher": "Pub"}], {})
    assert items[0]["label"] == "PUB"


def test_workspace_prefers_workspace_name_over_tenant():
    items = build_menu([{"id": "a", "title": "Dev", "workspace": "AVD-RemoteApps",
                         "tenant": "Contoso", "publisher": "Pub"}], {})
    assert items[0]["label"] == "AVD-REMOTEAPPS"


def test_account_actions_keep_owner_with_identical_resource_ids():
    from avd_feed_connect.gui.tray_menu import build_accounts_menu
    accounts = [{'id': 'a', 'upn': 'a@example.com', 'resources': [_res('same', 'Desktop')]},
                {'id': 'b', 'upn': 'b@example.com', 'resources': [_res('same', 'Desktop')]}]
    menu = build_accounts_menu(accounts, {('a', 'same'): {'running': True, 'state': 'connected'}})
    assert menu[0]['label'] == 'Active connections'
    assert menu[2]['label'] == 'a@example.com'
    assert menu[2]['children'][1]['children'][0]['action'] == ('focus', 'a', 'same')
    assert menu[3]['children'][1]['children'][0]['action'] == ('connect', 'b', 'same')


def test_removed_account_only_offers_running_session_actions():
    from avd_feed_connect.gui.tray_menu import build_accounts_menu
    accounts = [{'id': 'a', 'upn': 'old@example.com', 'removed': True,
                 'resources': [_res('running', 'Running'), _res('idle', 'Idle')]}]
    menu = build_accounts_menu(accounts, {('a', 'running'): {'running': True, 'state': 'connected'}})
    assert [r['label'] for r in menu[2]['children']] == ['CONTOSO', '● Running']
    assert menu[2]['children'][1]['children'][1]['action'] == ('disconnect', 'a', 'running')


def test_menu_can_omit_footer_without_truncating_resources():
    items = build_menu([_res('a', 'Dev'), _res('b', 'Ops')], {}, include_footer=False)
    assert _labels(items) == ['CONTOSO', 'Dev', 'Ops']
    assert items[-1]['children'][0]['action'] == ('connect', 'b')


def test_empty_menu_without_footer_keeps_placeholder():
    items = build_menu([], {}, include_footer=False)
    assert len(items) == 1
    assert items[0]['label'] == 'No workspaces yet'
    assert not items[0]['enabled']


def test_active_connections_include_only_live_connected_resources_with_owner():
    from avd_feed_connect.gui.tray_menu import build_accounts_menu
    accounts = [
        {'id': 'a', 'upn': 'one.test', 'resources': [
            {**_res('same', 'App'), 'type': 'RemoteApp'},
            _res('pending', 'Pending'), _res('dead', 'Ended'), _res('idle', 'Idle')]},
        {'id': 'b', 'upn': 'two.test', 'resources': [
            {**_res('same', 'Desktop', 'Other workspace'), 'type': 'Desktop'}]},
    ]
    sessions = {
        ('a', 'same'): {'state': 'connected', 'running': True},
        ('a', 'pending'): {'state': 'connecting', 'running': True},
        ('a', 'dead'): {'state': 'connected', 'running': False},
        ('b', 'same'): {'state': 'connected', 'running': True},
    }
    active = build_accounts_menu(accounts, sessions)[0]['children']
    assert [entry['label'] for entry in active] == [
        'App — Contoso (one.test)', 'Desktop — Other workspace (two.test)']
    assert [(entry['label'], entry['action']) for entry in active[0]['children']] == [
        ('Activate', ('focus', 'a', 'same')),
        ('Disconnect', ('disconnect', 'a', 'same')),
        ('Add app launcher…', ('add-launcher', 'a', 'same'))]
    assert [entry['action'] for entry in active[1]['children']] == [
        ('focus', 'b', 'same'), ('disconnect', 'b', 'same'), ('add-launcher', 'b', 'same')]


def test_active_connections_empty_and_removed_account_launcher_policy():
    from avd_feed_connect.gui.tray_menu import build_accounts_menu
    empty = build_accounts_menu([], {})[0]['children']
    assert len(empty) == 1 and empty[0]['label'] == 'No active connections'
    assert not empty[0]['enabled'] and empty[0]['action'] is None
    accounts = [{'id': 'a', 'upn': 'old.test', 'removed': True,
                 'resources': [{**_res('same', 'App'), 'type': 'RemoteApp'}]}]
    active = build_accounts_menu(
        accounts, {('a', 'same'): {'state': 'connected', 'running': True}})[0]['children']
    assert [entry['action'] for entry in active[0]['children']] == [
        ('focus', 'a', 'same'), ('disconnect', 'a', 'same')]


def test_resource_actions_match_account_tray_and_add_settings():
    from avd_feed_connect.gui.tray_menu import build_accounts_menu, resource_actions
    app = {**_res('app', 'App'), 'type': 'RemoteApp'}
    owner = {'id': 'owner', 'upn': 'one.test', 'resources': [app]}
    state = {'running': True, 'state': 'connected'}
    menu = build_accounts_menu([owner], {('owner', 'app'): state})
    tray = menu[2]['children'][1]['children']
    context = resource_actions(app, state, account_id='owner', include_settings=True)
    assert context[:-2] == tray == menu[0]['children'][0]['children']
    assert context[-2:] == [SEPARATOR, {
        'label': 'Settings', 'enabled': True,
        'action': ('settings', 'owner', 'app'), 'children': []}]
    idle = resource_actions(app, {}, account_id='owner', include_settings=True)
    assert [node['label'] for node in idle if node.get('action')] == [
        'Connect', 'Connect (windowed)', 'Add app launcher…', 'Settings']
    assert not idle[2]['enabled']


def test_desktop_launchers_are_available_before_connecting_but_not_after_signout():
    from avd_feed_connect.gui.tray_menu import resource_actions
    desktop = {**_res('desktop', 'Desktop'), 'type': 'Desktop'}
    idle = resource_actions(desktop, {}, account_id='owner')
    assert idle[-1]['action'] == ('add-launcher', 'owner', 'desktop')
    assert idle[-1]['enabled']
    removed = resource_actions(desktop, {'running': True, 'state': 'connected'},
                               account_id='owner', removed=True)
    assert [entry['action'] for entry in removed] == [
        ('focus', 'owner', 'desktop'), ('disconnect', 'owner', 'desktop')]


def test_tray_submenu_labels_reserve_arrow_space_without_changing_actions():
    import pytest
    pytest.importorskip('gi')
    from avd_feed_connect.gui.tray import _props
    from avd_feed_connect.gui.tray_menu import item

    action = item('App_name', ('connect', 'app'))
    submenu = item('Source_name', children=[action])
    assert _props(submenu)['label'].unpack() == 'Source__name  '
    assert _props(submenu)['children-display'].unpack() == 'submenu'
    assert _props(action)['label'].unpack() == 'App__name'
    assert submenu['label'] == 'Source_name'
    assert action['action'] == ('connect', 'app')
    assert 'label' not in _props(SEPARATOR)


def test_tray_retires_old_ids_and_refreshes_cached_layout_before_showing():
    from types import SimpleNamespace
    import pytest
    pytest.importorskip('gi')
    from gi.repository import GLib
    from avd_feed_connect.gui.tray import TrayIcon
    from avd_feed_connect.gui.tray_menu import build_accounts_menu

    calls = []
    tray = TrayIcon(SimpleNamespace(emit_signal=lambda *args: None),
                    'test', 'test', '', '', lambda: None, calls.append, lambda _: None)
    account = {'id': 'owner', 'upn': 'one.test', 'resources': [
        {**_res('app', 'App'), 'type': 'RemoteApp'}, _res('desk', 'Desktop')]}
    tray.set_menu(build_accounts_menu([account], {}))
    old_quit = next(nid for nid, node in tray._nodes.items() if node.get('action') == ('quit',))
    old_placeholder = next(nid for nid, node in tray._nodes.items()
                           if node.get('label') == 'No active connections')
    states = {('owner', rid): {'state': 'connected', 'running': True} for rid in ('app', 'desk')}
    tray.set_menu(build_accounts_menu([account], states))
    assert old_quit not in tray._nodes and old_placeholder not in tray._nodes
    tray._event(old_quit, 'clicked')
    while GLib.MainContext.default().pending():
        GLib.MainContext.default().iteration(False)
    assert calls == []
    replies, errors = [], []
    invocation = SimpleNamespace(return_value=lambda value: replies.append(value.unpack()),
                                 return_dbus_error=lambda *args: errors.append(args))
    tray._menu_call(None, None, None, None, 'AboutToShow',
                    GLib.Variant('(i)', (0,)), invocation)
    assert replies.pop() == (True,)
    tray._menu_call(None, None, None, None, 'GetLayout',
                    GLib.Variant('(iias)', (0, -1, [])), invocation)
    _revision, root = replies.pop()
    assert sum(node[1].get('label') == 'Quit' for node in root[2]) == 1
    assert root[2][-1][1]['label'] == 'Quit'
    assert len(root[2][0][2]) == 2
    tray._menu_call(None, None, None, None, 'GetLayout',
                    GLib.Variant('(iias)', (old_placeholder, -1, [])), invocation)
    assert len(errors) == 1
    assert not replies
    tray._menu_call(None, None, None, None, 'AboutToShowGroup',
                    GLib.Variant('(ai)', ([0, old_placeholder],)), invocation)
    assert replies.pop() == ([0], [old_placeholder])
