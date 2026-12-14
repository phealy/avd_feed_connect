"""Tray menu layout: active connections, then account/workspace resources.

Pure data (no GTK/D-Bus), so it can be unit-tested. Each item is a dict:
  {"label": str, "enabled": bool, "action": tuple | None, "children": [items]}
or the separator {"type": "separator"}. ``action`` is handed back to the app
when the item is clicked, e.g. ("connect", "<resource id>").
"""

from ..i18n import _

SEPARATOR = {"type": "separator"}

# Label prefix per session state (idle has none).
MARKERS = {"connected": "● ", "connecting": "○ "}


def item(label, action=None, enabled=True, children=None):
    return {"label": label, "enabled": enabled, "action": action,
            "children": children or []}


def workspace_name(res):
    return (res.get("workspace") or res.get("tenant") or res.get("publisher")
            or _("Workspaces"))


def group_resources(resources):
    """Preserve feed order while grouping resources under their AVD workspace."""
    groups = {}
    for res in resources:
        groups.setdefault(workspace_name(res), []).append(res)
    return groups


def resource_actions(res, session, *, account_id=None, removed=False, include_settings=False):
    state = session.get("state") or "idle"
    running = session.get("running", False)
    rid = res["id"]
    if running:
        children = [item(_("Connecting…"), enabled=False)] if state == "connecting" else []
        children += [item(_("Activate"), ("focus", rid)),
                     item(_("Disconnect"), ("disconnect", rid))]
    elif state == "connecting":
        children = [item(_("Connecting…"), enabled=False)]
    else:
        children = [item(_("Connect"), ("connect", rid)),
                    item(_("Connect (windowed)"), ("connect-windowed", rid))]
    if res.get("type") in ("RemoteApp", "Desktop") and not removed:
        children.append(item(_("Add app launcher…"), ("add-launcher", rid),
                             enabled=res["type"] == "Desktop" or bool(
                                 running and state == "connected")))
    if include_settings and not removed:
        children += [SEPARATOR, item(_("Settings"), ("settings", rid))]
    if account_id is not None:
        for child in children:
            if child.get("action"):
                kind, resource_id = child["action"]
                child["action"] = (kind, account_id, resource_id)
    return children


def _resource_item(res, session):
    state = session.get("state") or "idle"
    children = resource_actions(res, session)
    return item(MARKERS.get(state, "") + res["title"], children=children)


def build_menu(resources, sessions, *, include_footer=True):
    """Menu for ``resources`` (feed dicts, in grid order). ``sessions`` maps a
    resource id to {"state": "idle"|"connecting"|"connected", "running": bool}.
    Set ``include_footer=False`` when embedding workspace groups in a submenu."""
    groups = group_resources(resources)
    items = []
    if not resources:
        items.append(item(_("No workspaces yet"), enabled=False))
    for name, members in groups.items():
        items.append(item(name.upper(), enabled=False))
        items += [_resource_item(r, sessions.get(r["id"], {})) for r in members]
    if include_footer:
        items += [SEPARATOR,
                  item(_("Refresh"), ("refresh",)),
                  item(_("Show window"), ("show",)),
                  item(_("Quit"), ("quit",))]
    return items


def build_accounts_menu(accounts, sessions):
    """Include active connections and preserve account ownership in all actions."""
    items, active = [], []
    for account in accounts:
        aid = account['id']
        resources = account['resources']
        if account.get('removed'):
            resources = [r for r in resources if sessions.get((aid, r['id']), {}).get('running')]
        if not resources and account.get('removed'):
            continue
        states = {r['id']: sessions.get((aid, r['id']), {}) for r in resources}
        for resource in resources:
            state = states[resource['id']]
            if not state.get('running') or state.get('state') != 'connected':
                continue
            rid = resource['id']
            actions = resource_actions(resource, state, account_id=aid,
                                       removed=account.get('removed', False))
            label = _('{resource} — {workspace} ({account})').format(
                resource=resource['title'], workspace=workspace_name(resource),
                account=account['upn'] or _('Saved account'))
            active.append(item(label, children=actions))
        children = build_menu(resources, states, include_footer=False)
        for group in children:
            if account.get('removed'):
                group['children'] = [entry for entry in group.get('children', [])
                                     if not entry.get('action') or entry['action'][0] != 'add-launcher']
            for action in group.get('children', []):
                if action.get('action'):
                    kind, rid = action['action']
                    action['action'] = (kind, aid, rid)
        items.append(item(account['upn'] or _('Saved account'), children=children))
    if not items:
        items.append(item(_('No workspaces yet'), enabled=False))
    return [item(_('Active connections'), children=active or [
        item(_('No active connections'), enabled=False)]), SEPARATOR] + items + [
                    SEPARATOR, item(_('Refresh'), ('refresh',)),
                    item(_('Show window'), ('show',)), item(_('Quit'), ('quit',))]
