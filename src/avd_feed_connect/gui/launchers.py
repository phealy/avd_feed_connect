"""Source-scoped identities and user-confirmed application/desktop launchers."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlencode, urlsplit

APP_ID = "io.github.shakeelosmani.avd_feed_connect"
IDENTITY = re.compile(re.escape(APP_ID) + r"\.remoteapp\.[0-9a-f]{32}\.[0-9a-f]{64}")
DESKTOP_IDENTITY = re.compile(re.escape(APP_ID) + r"\.desktop\.[0-9a-f]{64}")


def desktop_identity(account, resource):
    source = json.dumps([account, resource], separators=(",", ":")).encode()
    return APP_ID + ".desktop." + hashlib.sha256(source).hexdigest()


class WindowIdentities:
    def __init__(self, account, source):
        self.namespace = hashlib.sha256(json.dumps([account, source]).encode()).hexdigest()[:32]
        self.directory = tempfile.TemporaryDirectory(
            prefix="avd-window-identities-", dir=os.environ.get("XDG_RUNTIME_DIR"))
        self.path = Path(self.directory.name) / "windows.json"

    def windows(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "r") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 1024 * 1024):
                raise ValueError("Invalid RemoteApp window identities")
            values = json.load(stream)
        if not isinstance(values, list) or len(values) > 1024:
            raise ValueError("Invalid RemoteApp window identities")
        result = {}
        prefix = APP_ID + ".remoteapp." + self.namespace + "."
        for value in values:
            if (isinstance(value, dict) and isinstance(value.get("id"), str)
                    and IDENTITY.fullmatch(value["id"]) and value["id"].startswith(prefix)
                    and isinstance(value.get("title"), str) and len(value["title"]) <= 4096
                    and isinstance(value.get("window"), int) and value["window"] > 0):
                result.setdefault(value["id"], value)
        return list(result.values())

    def close(self):
        self.directory.cleanup()


def launch_uri(account, resource):
    return "avd-feed-connect://launch?" + urlencode({"account": account, "resource": resource})


def parse_launch_uri(uri):
    parsed = urlsplit(uri)
    if parsed.scheme != "avd-feed-connect":
        return None
    fields = parse_qs(parsed.query, strict_parsing=True)
    if (parsed.netloc != "launch" or parsed.path or parsed.fragment
            or set(fields) != {"account", "resource"}
            or any(len(values) != 1 or not values[0] or len(values[0]) > 4096
                   or "\0" in values[0] for values in fields.values())):
        raise ValueError("Invalid RemoteApp launcher")
    return fields["account"][0], fields["resource"][0]


def desktop_entry(identity, name, account, resource):
    if not (IDENTITY.fullmatch(identity) or DESKTOP_IDENTITY.fullmatch(identity)):
        raise ValueError("Invalid launcher identity")
    uri = launch_uri(account, resource)
    name = name.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return (
        "[Desktop Entry]\nType=Application\nVersion=1.0\n"
        f"Name={name}\nIcon={identity}\nStartupWMClass={identity}\n"
        f'Exec=flatpak run --branch=phealy {APP_ID} "{uri.replace("%", "%%")}"\n'
        "Terminal=false\nStartupNotify=true\nCategories=Network;RemoteAccess;\n"
        f"X-AVD-Target={hashlib.sha256(uri.encode()).hexdigest()}\n"
    )


_INSTALL = r'''
import base64, json, os, pathlib, re, sys, tempfile
try:
    data = json.load(sys.stdin)
    identity = data["id"]
    if not re.fullmatch(r"io\.github\.shakeelosmani\.avd_feed_connect\.(?:remoteapp\.[0-9a-f]{32}\.|desktop\.)[0-9a-f]{64}", identity):
        raise ValueError()
    root = pathlib.Path(os.environ.get("XDG_DATA_HOME") or pathlib.Path.home() / ".local/share")
    desktop = root / "applications" / (identity + ".desktop")
    text = data["desktop"]
    target = next(line for line in text.splitlines() if line.startswith("X-AVD-Target="))
    try:
        fd = os.open(desktop, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd) as existing:
            if target not in existing.read(65536).splitlines():
                raise FileExistsError()
    icon = root / "icons/hicolor/64x64/apps" / (identity + ".png")
    # An absolute host path bypasses stale icon-theme lookup caches.
    icon_value = str(icon).replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    text = re.sub(r"^Icon=.*$", lambda _: "Icon=" + icon_value, text, flags=re.MULTILINE)
    for path, content in ((icon, base64.b64decode(data["icon"], validate=True)),
                          (desktop, text.encode())):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".avd-launcher-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                os.fchmod(stream.fileno(), 0o644)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
except Exception as error:
    print(type(error).__name__, file=sys.stderr)
    sys.exit(1)
'''


def install_launcher(identity, name, account, resource, icon):
    text = desktop_entry(identity, name, account, resource)
    command = (["flatpak-spawn", "--host", "/usr/bin/python3"]
               if os.environ.get("FLATPAK_ID") else [sys.executable])
    subprocess.run(command + ["-c", _INSTALL], input=json.dumps({
        "id": identity, "desktop": text, "icon": base64.b64encode(icon).decode(),
    }).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15, check=True)


def launcher_icon(path):
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf, GLib
    badge = GdkPixbuf.Pixbuf.new_from_file(str(
        Path(__file__).parents[1] / "assets/remoteapp-badge.bmp"))
    try:
        image = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 64, 64, True)
    except (GLib.Error, OSError):
        image = badge.copy()
    else:
        if not image.get_has_alpha():
            image = image.add_alpha(False, 0, 0, 0)
        edge = max(1, min(image.get_width(), image.get_height()) * 45 // 100)
        x, y = image.get_width() - edge, image.get_height() - edge
        badge.composite(image, x, y, edge, edge, x, y, edge / badge.get_width(),
                        edge / badge.get_height(), GdkPixbuf.InterpType.BILINEAR, 255)
    success, data = image.save_to_bufferv("png", [], [])
    if not success:
        raise ValueError("Could not encode launcher icon")
    return bytes(data)
