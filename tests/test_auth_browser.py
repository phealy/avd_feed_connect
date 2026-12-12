import os
import subprocess

import pytest
from avd_feed_connect.auth import browser


def test_edge_detection_and_choices_use_requested_order(monkeypatch):
    installed = {
        "microsoft-edge-stable": "/bin/stable",
        "microsoft-edge-beta": "/bin/beta",
        "microsoft-edge-canary": "/bin/canary",
        "microsoft-edge-dev": "/bin/dev",
    }
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    found = browser.discover_edge_variants(which=installed.get)
    assert list(found) == [
        "edge-stable", "edge-beta", "edge-canary", "edge-dev"]
    assert [choice.key for choice in browser.browser_choices(found)] == [
        "edge-stable", "edge-beta", "edge-canary", "edge-dev",
        "webkit", "system"]


def test_generic_edge_alias_is_stable_unless_it_resolves_to_preview(
        monkeypatch):
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    installed = {
        "microsoft-edge-beta": "/usr/bin/microsoft-edge-beta",
        "microsoft-edge": "/usr/bin/microsoft-edge",
    }
    targets = {
        "/usr/bin/microsoft-edge-beta": "/opt/microsoft/msedge-beta",
        "/usr/bin/microsoft-edge": "/opt/microsoft/msedge-beta",
    }
    found = browser.discover_edge_variants(
        which=installed.get, realpath=targets.get)
    assert list(found) == ["edge-beta"]

    found = browser.discover_edge_variants(
        which={"microsoft-edge": "/usr/bin/microsoft-edge"}.get,
        realpath=lambda path: "/opt/microsoft/msedge")
    assert found == {"edge-stable": "/usr/bin/microsoft-edge"}


def test_browser_preference_migration_defaults_and_unavailable_fallback():
    discovered = {"edge-stable": "/bin/edge"}
    for legacy, expected in ((True, "system"), (False, "webkit")):
        settings = {"_browser_signin": legacy}
        selected, unavailable, changed = browser.migrate_browser_preference(
            settings, discovered)
        assert (selected, unavailable, changed) == (expected, None, True)
        assert settings == {"_signin_browser": expected}

    settings = {}
    assert browser.migrate_browser_preference(settings, discovered) == (
        "edge-stable", None, True)
    assert settings["_signin_browser"] == "edge-stable"

    settings = {"_signin_browser": "edge-dev"}
    assert browser.migrate_browser_preference(settings, discovered) == (
        "edge-stable", "edge-dev", False)
    assert settings["_signin_browser"] == "edge-dev"

    settings = {}
    assert browser.migrate_browser_preference(settings, {}) == (
        "webkit", None, True)


class _Process:
    def __init__(self, pid):
        self.pid = pid
        self.running = True

    def poll(self):
        return None if self.running else 0

    def wait(self, timeout=None):
        if self.running:
            raise subprocess.TimeoutExpired("edge", timeout)
        return 0


def test_edge_app_mode_reuses_profile_and_owns_only_its_processes(
        tmp_path, monkeypatch):
    commands = []
    processes = []

    def popen(command, **kwargs):
        commands.append((command, kwargs))
        process = _Process(200 + len(processes))
        processes.append(process)
        return process

    killed = []
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    monkeypatch.setattr(
        browser.os, "killpg",
        lambda pid, sig: (killed.append((pid, sig)),
                          setattr(processes[pid - 200], "running", False)))
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": "/bin/edge"}, popen=popen)

    first = manager.launch("edge-stable", "https://example.test/one")
    second = manager.launch("edge-stable", "https://example.test/two")
    profile_args = [
        next(arg for arg in command if arg.startswith("--user-data-dir="))
        for command, _ in commands]
    assert profile_args[0] == profile_args[1]
    assert profile_args[0].endswith(
        os.path.join("signin-browser", "edge-stable"))
    assert "--app=https://example.test/one" in commands[0][0]
    assert commands[0][1]["start_new_session"] is True
    assert "AVD_TEST_SECRET" not in commands[0][1]["env"]
    assert not any("example.test" in value
                   for value in commands[0][1]["env"].values())

    first.close()
    assert killed == []
    second.close()
    assert [pid for pid, _ in killed] == [200, 201]
    assert 999 not in [pid for pid, _ in killed]


def test_unavailable_edge_is_never_spawned(tmp_path):
    manager = browser.EdgeBrowserManager(str(tmp_path), {}, popen=lambda *_a, **_k: None)
    try:
        manager.launch("edge-dev", "https://example.test")
    except browser.BrowserUnavailable as error:
        assert str(error) == "edge-dev"
    else:
        raise AssertionError("unavailable browser was launched")


def test_unowned_dedicated_profile_is_not_forwarded_into(
        tmp_path, monkeypatch):
    profile = tmp_path / "signin-browser" / "edge-stable"
    profile.mkdir(parents=True)
    (profile / "SingletonLock").symlink_to(f"host-{os.getpid()}")
    monkeypatch.setattr(browser, "_profile_lock_active", lambda _profile: True)
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": "/bin/edge"},
        popen=lambda *_a, **_k: pytest.fail("must not spawn into an unowned profile"))
    with pytest.raises(browser.BrowserProfileInUse):
        manager.launch("edge-stable", "https://example.test")


def test_stale_dedicated_profile_lock_allows_repeated_auth(
        tmp_path, monkeypatch):
    profile = tmp_path / "signin-browser" / "edge-stable"
    profile.mkdir(parents=True)
    (profile / "SingletonLock").symlink_to("host-2147483647")
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": "/bin/edge"},
        popen=lambda *_a, **_k: _Process(350))
    lease = manager.launch("edge-stable", "https://example.test")
    lease.close()


def test_flatpak_launch_clears_host_environment(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setenv("AVD_TEST_SECRET", "not-for-browser")
    monkeypatch.setattr(
        browser, "_flatpak_host_prefix",
        lambda: ["flatpak-spawn", "--host"])
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": "/bin/edge"},
        popen=lambda command, **kwargs: (
            commands.append((command, kwargs)) or _Process(400)))
    lease = manager.launch("edge-stable", "https://example.test")
    command, kwargs = commands[0]
    assert "--watch-bus" in command
    assert "--clear-env" in command
    assert not any("AVD_TEST_SECRET" in arg for arg in command)
    assert "AVD_TEST_SECRET" not in kwargs["env"]
    lease.close()


def test_edge_start_failure_releases_ownership(tmp_path, monkeypatch):
    class FailedProcess:
        pid = 500
        def wait(self, timeout=None):
            return 127
        def poll(self):
            return 127

    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": "/missing/edge"},
        popen=lambda *_a, **_k: FailedProcess())
    with pytest.raises(browser.BrowserLaunchError):
        manager.launch("edge-stable", "https://example.test")
    assert manager._instances == {}
