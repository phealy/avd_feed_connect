import json
import os
from pathlib import Path
import subprocess

import pytest

from avd_feed_connect.gui.launchers import (
    APP_ID, WindowIdentities, desktop_entry, install_launcher, launcher_icon,
    launch_uri, parse_launch_uri,
)


def identity(namespace="a" * 32):
    return APP_ID + ".remoteapp." + namespace + "." + "b" * 64


def test_window_choices_are_private_source_scoped_and_cleaned(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    store = WindowIdentities("account", "source")
    other = WindowIdentities("account", "other-source")
    different_account = WindowIdentities("other-account", "source")
    assert len({store.namespace, other.namespace, different_account.namespace}) == 3
    try:
        assert store.windows() == []
        valid = {"id": identity(store.namespace), "title": "Chosen window", "window": 42}
        store.path.write_text(json.dumps([
            valid, dict(valid), {**valid, "id": identity(other.namespace)},
            {**valid, "window": 0}, {"id": "../invalid"},
        ]))
        store.path.chmod(0o600)
        assert store.windows() == [valid]
        store.path.chmod(0o644)
        with pytest.raises(ValueError):
            store.windows()
        store.path.unlink()
        store.path.symlink_to(tmp_path / "outside")
        with pytest.raises(OSError):
            store.windows()
    finally:
        store.close()
        other.close()
        different_account.close()
    assert not Path(store.directory.name).exists()


@pytest.mark.parametrize("account,resource", [
    ("source-one", "same app"), ("source-two", "same app"),
    ("account", 'app?&=%"\\\n¡'),
])
def test_launcher_target_roundtrips_exact_account_and_resource(account, resource):
    assert parse_launch_uri(launch_uri(account, resource)) == (account, resource)
    assert parse_launch_uri("ms-appx-web://callback") is None


@pytest.mark.parametrize("uri", [
    "avd-feed-connect://other?account=a&resource=b",
    "avd-feed-connect://launch?account=a&resource=b&resource=c",
    "avd-feed-connect://launch?account=a&resource=",
    "avd-feed-connect://launch?account=a&resource=b#fragment",
    "avd-feed-connect://launch?account=a&resource=%00",
    "avd-feed-connect://launch/path?account=a&resource=b",
])
def test_invalid_launcher_targets_are_rejected(uri):
    with pytest.raises(ValueError):
        parse_launch_uri(uri)


def test_desktop_launchers_install_with_account_and_resource_scoped_window_classes(
        tmp_path, monkeypatch):
    from gi.repository import GLib
    from avd_feed_connect.gui.launchers import desktop_identity
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    icon = launcher_icon(tmp_path / "missing.png")
    sources = [('first', 'same'), ('second', 'same'), ('first', 'other')]
    identities = [desktop_identity(*source) for source in sources]
    assert len(set(identities)) == 3
    assert desktop_identity(*sources[0]) == identities[0]
    for (account, resource), app_id in zip(sources, identities):
        install_launcher(app_id, "Desktop", account, resource, icon)
        path = tmp_path / "applications" / (app_id + ".desktop")
        entry = GLib.KeyFile()
        entry.load_from_file(str(path), GLib.KeyFileFlags.NONE)
        assert entry.get_string("Desktop Entry", "StartupWMClass") == path.stem
        assert launch_uri(account, resource).replace('%', '%%') in entry.get_string(
            "Desktop Entry", "Exec")
        assert Path(entry.get_string("Desktop Entry", "Icon")).read_bytes() == icon
    with pytest.raises(ValueError):
        desktop_entry(APP_ID + ".desktop../outside", "Desktop", "first", "same")


@pytest.mark.parametrize("data_directory", ["data", "host data with spaces\\and-backslash"])
def test_desktop_install_matches_identity_and_refuses_mapping_conflicts(
        tmp_path, monkeypatch, data_directory):
    from gi.repository import GLib
    tmp_path = tmp_path / data_directory
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    name = "Synthetic\nExec=untrusted"
    icon = launcher_icon(tmp_path / "missing-icon.png")
    assert icon.startswith(b"\x89PNG")
    install_launcher(identity(), name, "account", "resource", icon)
    path = tmp_path / "applications" / (identity() + ".desktop")
    expected = desktop_entry(identity(), name, "account", "resource")
    assert ([line for line in path.read_text().splitlines() if not line.startswith("Icon=")]
            == [line for line in expected.splitlines() if not line.startswith("Icon=")])
    assert "\nExec=untrusted" not in path.read_text()
    assert f"StartupWMClass={identity()}\n" in path.read_text()
    icon_path = tmp_path / "icons/hicolor/64x64/apps" / (identity() + ".png")
    assert icon_path.read_bytes() == icon
    entry = GLib.KeyFile()
    entry.load_from_file(str(path), GLib.KeyFileFlags.NONE)
    assert entry.get_string("Desktop Entry", "Icon") == str(icon_path)
    install_launcher(identity(), "Updated name", "account", "resource", icon)
    before = path.read_bytes()
    with pytest.raises(subprocess.CalledProcessError):
        install_launcher(identity(), name, "other-account", "resource", icon)
    assert path.read_bytes() == before
    path.unlink()
    target = tmp_path / "existing"
    target.write_text("unchanged")
    path.symlink_to(target)
    with pytest.raises(subprocess.CalledProcessError):
        install_launcher(identity(), name, "account", "resource", icon)
    assert target.read_text() == "unchanged"
    assert not list(tmp_path.rglob(".avd-launcher-*"))
    assert os.stat(target).st_uid == os.getuid()
