import json
import os
import subprocess

import pytest
from avd_feed_connect.auth import browser


def test_edge_detection_and_choices_use_requested_order(monkeypatch):
    installed = {
        "microsoft-edge-stable": "/bin/stable",
        "microsoft-edge-beta": "/bin/beta",
        "microsoft-edge-dev": "/bin/dev",
    }
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    found = browser.discover_edge_variants(which=installed.get)
    assert list(found) == [
        "edge-stable", "edge-beta", "edge-dev"]
    assert [choice.key for choice in browser.browser_choices(found)] == [
        "edge-stable", "edge-beta", "edge-dev",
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


@pytest.mark.parametrize("host", [[], ["flatpak-spawn", "--host"]])
def test_flatpak_edge_discovery_uses_real_branches_and_prefers_native(
        monkeypatch, host):
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: host)
    paths = {
        "flatpak": "/usr/bin/flatpak",
        "microsoft-edge-dev": "/usr/bin/microsoft-edge-dev",
    }

    def run(command, **kwargs):
        args = command[len(host):]
        if args[0] == "which":
            path = paths.get(args[1])
            return subprocess.CompletedProcess(command, 0 if path else 1, path or "")
        if args[0] == "readlink":
            return subprocess.CompletedProcess(command, 0, args[-1])
        assert args == [
            "/usr/bin/flatpak", "list", "--app",
            "--columns=application,branch,arch,installation"]
        return subprocess.CompletedProcess(command, 0, "\n".join((
            "com.microsoft.Edge\tstable\tx86_64\tsystem",
            "com.microsoft.Edge\tstable\tx86_64\tuser",
            "com.microsoft.Edge\tbeta\tx86_64\tsystem",
            "com.microsoft.Edge\tdev\tx86_64\tuser",
            "com.microsoft.Edge\tunknown\tx86_64\tuser",
            "org.example.Browser\tstable\tx86_64\tuser",
            "malformed",
        )))

    found = browser.discover_edge_variants(
        run=run, which=paths.get, realpath=lambda path: path)
    assert list(found) == ["edge-stable", "edge-beta", "edge-dev"]
    assert found["edge-stable"] == browser.FlatpakEdge(
        "/usr/bin/flatpak", "app/com.microsoft.Edge/x86_64/stable", "user")
    assert found["edge-beta"].command() == [
        "/usr/bin/flatpak", "run", "--system",
        "app/com.microsoft.Edge/x86_64/beta"]
    assert found["edge-dev"] == "/usr/bin/microsoft-edge-dev"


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
    assert "--window-size=520,640" in commands[0][0]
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
    monkeypatch.setenv("XDG_DATA_DIRS", "/app/share:/run/host/share")
    monkeypatch.setenv("XDG_DATA_HOME", "/sandbox/data")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/sandbox/config")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/flatpak/bus")
    monkeypatch.setenv("XAUTHORITY", "/run/flatpak/Xauthority")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("KDE_FULL_SESSION", "true")
    monkeypatch.setenv("KDE_SESSION_VERSION", "6")
    monkeypatch.setattr(browser, "_host_session_env", lambda: {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "XAUTHORITY": "/run/user/1000/host-Xauthority",
    })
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
    assert kwargs["env"]["KDE_SESSION_VERSION"] == "6"
    assert "--env=KDE_SESSION_VERSION=6" in command
    assert kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert kwargs["env"]["XAUTHORITY"] == "/run/user/1000/host-Xauthority"
    assert not any("/run/flatpak/" in arg for arg in command)
    data_dirs = kwargs["env"]["XDG_DATA_DIRS"].split(os.pathsep)
    assert os.path.expanduser("~/.local/share/flatpak/exports/share") in data_dirs
    assert "/var/lib/flatpak/exports/share" in data_dirs
    assert "/app/share" not in data_dirs
    assert "XDG_DATA_HOME" not in kwargs["env"]
    assert "XDG_CONFIG_HOME" not in kwargs["env"]
    assert ("--env=XDG_DATA_DIRS=" + kwargs["env"]["XDG_DATA_DIRS"]) in command
    lease.close()


def test_host_session_query_reads_only_required_paths(monkeypatch):
    monkeypatch.setattr(
        browser, "_flatpak_host_prefix", lambda: ["flatpak-spawn", "--host"])
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(
            command, 0, "unix:path=/run/user/1000/bus\0/host/Xauthority\0")

    assert browser._host_session_env(run=run) == {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "XAUTHORITY": "/host/Xauthority",
    }
    assert commands == [[
        "flatpak-spawn", "--host", "sh", "-c",
        'printf "%s\\0%s\\0" "$DBUS_SESSION_BUS_ADDRESS" "$XAUTHORITY"']]


@pytest.mark.parametrize("returncode,stdout", [
    (1, ""), (0, "malformed"), (0, "one\0two\0unexpected"),
])
def test_failed_host_session_query_does_not_launch_with_sandbox_paths(
        monkeypatch, returncode, stdout):
    monkeypatch.setattr(
        browser, "_flatpak_host_prefix", lambda: ["flatpak-spawn", "--host"])
    with pytest.raises(browser.BrowserLaunchError):
        browser._host_session_env(run=lambda command, **_kwargs:
                                  subprocess.CompletedProcess(
                                      command, returncode, stdout))


def test_native_browser_keeps_custom_desktop_lookup_paths(monkeypatch):
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    for key in ("XDG_DATA_DIRS", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, f"/custom/{key}")
        assert browser._browser_env()[key] == f"/custom/{key}"


@pytest.mark.parametrize("authority", [
    "login.microsoftonline.com", "login.microsoftonline.us",
    "login.partner.microsoftonline.cn",
])
def test_dedicated_profile_allows_only_signin_callback(
        tmp_path, monkeypatch, authority):
    monkeypatch.setattr(browser.config, "AAD_LOGIN_HOST", authority)
    preferences = tmp_path / "Default" / "Preferences"
    preferences.parent.mkdir()
    existing = {
        "unrelated": {"setting": "retained"},
        "protocol_handler": {"allowed_origin_protocol_pairs": {
            "https://example.test": {"other-app": False},
        }},
    }
    preferences.write_text(json.dumps(existing))
    browser._prepare_profile(str(tmp_path))
    updated = json.loads(preferences.read_text())
    assert updated["unrelated"] == existing["unrelated"]
    assert updated["protocol_handler"]["allowed_origin_protocol_pairs"] == {
        "https://example.test": {"other-app": False},
        f"https://{authority}": {"ms-appx-web": True},
    }
    assert preferences.stat().st_mode & 0o777 == 0o600


def test_live_dedicated_profile_is_not_rewritten(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": "/bin/edge"},
        popen=lambda *_a, **_k: _Process(450))
    first = manager.launch("edge-stable", "https://example.test/one")
    preferences = tmp_path / "signin-browser" / "edge-stable" / "Default" / "Preferences"
    preferences.write_text('{"browser_owned": true}')
    second = manager.launch("edge-stable", "https://example.test/two")
    assert json.loads(preferences.read_text()) == {"browser_owned": True}
    first.close()
    second.close()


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


def test_flatpak_edge_launch_scopes_profile_access_and_child_lifetime(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        browser, "_flatpak_host_prefix", lambda: ["flatpak-spawn", "--host"])
    monkeypatch.setattr(browser, "_host_session_env", lambda: {})
    commands = []
    executable = browser.FlatpakEdge(
        "/usr/bin/flatpak", "app/com.microsoft.Edge/x86_64/stable", "user")
    manager = browser.EdgeBrowserManager(
        str(tmp_path), {"edge-stable": executable},
        popen=lambda command, **kwargs: (
            commands.append(command) or _Process(600)))
    lease = manager.launch("edge-stable", "https://example.test")
    command = commands[0]
    profile = tmp_path / "signin-browser" / "edge-stable"
    assert command[:2] == ["flatpak-spawn", "--host"]
    assert command[command.index("/usr/bin/flatpak"):] == [
        "/usr/bin/flatpak", "run", "--user", "--die-with-parent",
        f"--filesystem={profile}", executable.ref,
        "--no-first-run", "--no-default-browser-check",
        "--disable-background-mode", "--window-size=520,640",
        f"--user-data-dir={profile}", "--app=https://example.test",
    ]
    assert "--filesystem=home" not in command
    lease.close()


@pytest.mark.parametrize("same_socket,live_pid,expected", [
    (True, True, True), (False, True, False), (True, False, False),
])
def test_flatpak_profile_lock_uses_browser_namespace_not_host_pid(
        tmp_path, monkeypatch, same_socket, live_pid, expected):
    (tmp_path / "SingletonLock").symlink_to("host-11")
    (tmp_path / "SingletonSocket").symlink_to("/tmp/private-edge/SingletonSocket")
    monkeypatch.setattr(browser, "_flatpak_host_prefix", lambda: [])
    commands = []
    executable = browser.FlatpakEdge(
        "/usr/bin/flatpak", "app/com.microsoft.Edge/x86_64/stable", "user")

    def run(command, **kwargs):
        commands.append(command)
        if command[1] == "ps":
            return subprocess.CompletedProcess(
                command, 0, "1234\tcom.microsoft.Edge\n5678\torg.example.App\n")
        assert command[:3] == ["/usr/bin/flatpak", "enter", "1234"]
        active = same_socket if command[3] == "test" else live_pid
        return subprocess.CompletedProcess(command, 0 if active else 1)

    assert browser._profile_lock_active(
        str(tmp_path), run=run, flatpak=executable) is expected
    assert not any(command[:2] == ["kill", "-0"] for command in commands)
