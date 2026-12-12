"""Discovery and lifecycle management for external sign-in browsers."""

from dataclasses import dataclass
import os
import shutil
import signal
import subprocess
import threading
import uuid


WEBKIT_BROWSER = "webkit"
SYSTEM_BROWSER = "system"
SIGNIN_BROWSER_KEY = "_signin_browser"
LEGACY_BROWSER_KEY = "_browser_signin"


@dataclass(frozen=True)
class EdgeVariant:
    key: str
    label: str
    executable: str


EDGE_VARIANTS = (
    EdgeVariant("edge-stable", "Edge app window", "microsoft-edge-stable"),
    EdgeVariant("edge-canary", "Edge (canary) app mode", "microsoft-edge-canary"),
    EdgeVariant("edge-dev", "Edge (dev) app mode", "microsoft-edge-dev"),
)


@dataclass(frozen=True)
class BrowserChoice:
    key: str
    label: str


def _flatpak_host_prefix():
    if os.path.exists("/.flatpak-info") and shutil.which("flatpak-spawn"):
        return ["flatpak-spawn", "--host"]
    return []


def discover_edge_variants(run=subprocess.run, which=shutil.which):
    """Return installed Edge variants in the product-requested display order."""
    found = {}
    host = _flatpak_host_prefix()
    for variant in EDGE_VARIANTS:
        path = None
        if host:
            try:
                result = run(
                    host + ["which", variant.executable],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, timeout=2, check=False)
                if result.returncode == 0:
                    path = result.stdout.strip().splitlines()[0]
            except (OSError, subprocess.SubprocessError, IndexError):
                pass
        else:
            path = which(variant.executable)
        if path:
            found[variant.key] = path
    return found


def browser_choices(discovered):
    choices = [
        BrowserChoice(variant.key, variant.label)
        for variant in EDGE_VARIANTS if variant.key in discovered
    ]
    choices.extend((
        BrowserChoice(WEBKIT_BROWSER, "WebKitGTK 6.0 (embedded window)"),
        BrowserChoice(SYSTEM_BROWSER, "System browser (external window)"),
    ))
    return choices


def migrate_browser_preference(settings, discovered):
    """Migrate the checkbox and return ``(selected, unavailable, changed)``."""
    changed = False
    if SIGNIN_BROWSER_KEY not in settings:
        if LEGACY_BROWSER_KEY in settings:
            settings[SIGNIN_BROWSER_KEY] = (
                SYSTEM_BROWSER if bool(settings[LEGACY_BROWSER_KEY])
                else WEBKIT_BROWSER)
        else:
            settings[SIGNIN_BROWSER_KEY] = browser_choices(discovered)[0].key
        changed = True
    if LEGACY_BROWSER_KEY in settings:
        settings.pop(LEGACY_BROWSER_KEY, None)
        changed = True

    saved = settings.get(SIGNIN_BROWSER_KEY)
    available = [choice.key for choice in browser_choices(discovered)]
    if saved in available:
        return saved, None, changed
    return available[0], saved, changed


class BrowserUnavailable(RuntimeError):
    pass


class EdgeBrowserLease:
    def __init__(self, owner, key, token):
        self._owner = owner
        self.key = key
        self._token = token
        self._closed = False

    def open(self, url):
        if self._closed:
            raise RuntimeError("browser lease is closed")
        self._owner._open(self.key, self._token, url)

    def close(self):
        if not self._closed:
            self._closed = True
            self._owner._release(self.key, self._token)


class EdgeBrowserManager:
    """Own only Edge processes launched for current authentication leases."""

    def __init__(self, settings_dir, discovered=None, popen=subprocess.Popen):
        self.discovered = (
            discover_edge_variants() if discovered is None else dict(discovered))
        self.settings_dir = settings_dir
        self._popen = popen
        self._instances = {}
        self._lock = threading.Lock()

    def choices(self):
        return browser_choices(self.discovered)

    def launch(self, key, url):
        if key not in self.discovered:
            raise BrowserUnavailable(key)
        token = uuid.uuid4().hex
        with self._lock:
            instance = self._instances.setdefault(
                key, {"leases": set(), "processes": []})
            instance["leases"].add(token)
        lease = EdgeBrowserLease(self, key, token)
        try:
            lease.open(url)
        except Exception:
            lease.close()
            raise
        return lease

    def _command(self, key, url):
        profile = os.path.join(self.settings_dir, "signin-browser", key)
        os.makedirs(profile, mode=0o700, exist_ok=True)
        try:
            os.chmod(profile, 0o700)
        except OSError:
            pass
        prefix = _flatpak_host_prefix()
        if prefix:
            prefix.append("--watch-bus")
        return prefix + [
            self.discovered[key],
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            f"--user-data-dir={profile}",
            f"--app={url}",
        ]

    def _open(self, key, token, url):
        with self._lock:
            instance = self._instances.get(key)
            if instance is None or token not in instance["leases"]:
                raise RuntimeError("browser lease is not active")
        process = self._popen(
            self._command(key, url),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True)
        with self._lock:
            instance = self._instances.get(key)
            if instance is None or token not in instance["leases"]:
                self._terminate(process)
            else:
                instance["processes"].append(process)

    @staticmethod
    def _terminate(process):
        try:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass

    def _release(self, key, token):
        processes = []
        with self._lock:
            instance = self._instances.get(key)
            if instance is None:
                return
            instance["leases"].discard(token)
            if not instance["leases"]:
                processes = instance["processes"]
                self._instances.pop(key, None)
        for process in processes:
            self._terminate(process)

    def close(self):
        with self._lock:
            instances, self._instances = self._instances, {}
        for instance in instances.values():
            for process in instance["processes"]:
                self._terminate(process)
