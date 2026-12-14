"""Read the X11 RandR primary monitor + layout, to guard a multi-monitor connect.

FreeRDP anchors the primary monitor at the virtual-desktop origin (0,0) and shifts
every other monitor by the primary's offset (libfreerdp ``common/settings.c``,
``freerdp_settings_set_monitor_def_array_sorted``). A monitor to the left of / above
the primary then gets a negative origin that falls off the 0-based session surface,
so it never paints and the session wedges at logon. That happens exactly when the
primary is **not** the top-left monitor. Until the FreeRDP side handles that, the
GUI downgrades such a connect to single-monitor and says why, instead of hanging.

GTK4 dropped ``gdk_monitor_is_primary``, so the primary is read from XRandR via
ctypes. Everything here fails open: any error yields "no problem detected", so a
connect is never blocked by a display-probe failure. X11 only (returns ``None``
under a pure Wayland session, where this breakage does not occur the same way).
"""

import ctypes
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Monitor:
    """One SDL display as addressed by FreeRDP's ``/monitors:`` option."""

    id: int
    name: str
    primary: bool
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    connector: str = ""

    @property
    def orientation(self):
        if self.width == self.height:
            return "square"
        return "portrait" if self.height > self.width else "landscape"


_SDL_MONITOR_RE = re.compile(
    r"^\s*(?P<primary>\*)?\s*\[(?P<id>\d+)\]\s*"
    r"\[(?P<name>.*)\]\s+(?P<width>\d+)x(?P<height>\d+)\s+"
    r"\+(?P<x>-?\d+)\+(?P<y>-?\d+)\s*$"
)
_CONNECTOR_RE = re.compile(
    r"(?:^|\s)((?:eDP|DP|HDMI|DVI|VGA|Virtual|Unknown)-[A-Za-z0-9.-]+)$",
    re.IGNORECASE)


def parse_freerdp_monitors(output):
    """Parse SDL3 FreeRDP ``/list:monitor`` output.

    SDL display IDs are deliberately retained: GDK's monitor-list order is not
    the ID namespace consumed by ``/monitors:``.
    """
    monitors = []
    for line in (output or "").splitlines():
        match = _SDL_MONITOR_RE.match(line)
        if not match:
            continue
        values = match.groupdict()
        name = values["name"].strip() or "?"
        connector = _CONNECTOR_RE.search(name)
        monitors.append(Monitor(
            id=int(values["id"]), name=name,
            primary=bool(values["primary"]), x=int(values["x"]), y=int(values["y"]),
            width=int(values["width"]), height=int(values["height"]),
            connector=connector.group(1) if connector else ""))
    return monitors


def freerdp_monitors(sdl, backend=None, timeout=5):
    """Return the displays and real SDL IDs reported by the bundled client."""
    env = dict(os.environ)
    if backend in ("wayland", "x11"):
        env["SDL_VIDEODRIVER"] = backend
        env["GDK_BACKEND"] = backend
    try:
        result = subprocess.run(
            [sdl, "/list:monitor"], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_freerdp_monitors(result.stdout)


def enrich_monitors(monitors, metadata):
    """Attach GDK identity/scale by geometry, never by enumeration position."""
    metadata = list(metadata or ())
    enriched = []
    for monitor in monitors:
        matches = [
            item for item in metadata
            if tuple(item.get(key) for key in ("x", "y", "width", "height"))
            == (monitor.x, monitor.y, monitor.width, monitor.height)
        ]
        if len(matches) != 1:
            enriched.append(monitor)
            continue
        item = matches[0]
        enriched.append(replace(
            monitor,
            connector=str(item.get("connector") or monitor.connector),
            scale=float(item.get("scale") or monitor.scale)))
    return enriched


def monitor_key(monitor):
    """Stable identity within a layout, independent of SDL enumeration IDs."""
    identity = monitor.connector or monitor.name
    return json.dumps([
        identity, monitor.x, monitor.y, monitor.width, monitor.height,
        round(monitor.scale, 3), monitor.orientation,
    ], separators=(",", ":"), ensure_ascii=False)


def monitor_layout_key(monitors):
    """Stable cache key for one physical arrangement (docked/undocked, etc.)."""
    if not monitors:
        return ""
    min_x = min(monitor.x for monitor in monitors)
    min_y = min(monitor.y for monitor in monitors)
    values = sorted([
        monitor.connector or monitor.name,
        monitor.x - min_x, monitor.y - min_y,
        monitor.width, monitor.height, round(monitor.scale, 3),
        monitor.orientation,
    ] for monitor in monitors)
    encoded = json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def selected_monitor_ids(monitors, saved_layouts, *, require_single=False):
    """Resolve saved stable identities to current SDL IDs.

    A previously unseen layout defaults to every display. A corrupt/empty saved
    selection, or one whose identities no longer match, safely falls back to the
    primary display (then the first display) instead of applying stale IDs.
    require_single disables both fallbacks and requires one explicit saved match.
    """
    monitors = list(monitors or ())
    if not monitors:
        return []
    layout = monitor_layout_key(monitors)
    if require_single:
        keys = (saved_layouts or {}).get(layout)
        if not isinstance(keys, list) or len(keys) != 1:
            return []
        selected = [monitor for monitor in monitors if monitor_key(monitor) in keys]
        if len(selected) != 1:
            return []
    elif layout not in (saved_layouts or {}):
        selected = list(monitors)
    else:
        keys = set((saved_layouts or {}).get(layout) or ())
        selected = [monitor for monitor in monitors if monitor_key(monitor) in keys]
        if not selected:
            selected = [next((monitor for monitor in monitors if monitor.primary),
                             monitors[0])]
    selected.sort(key=lambda monitor: (not monitor.primary, monitor.y, monitor.x,
                                       monitor.name, monitor.id))
    return [monitor.id for monitor in selected]


def monitors_are_contiguous(monitors):
    """Whether selected rectangles form FreeRDP's required edge-connected graph."""
    monitors = list(monitors or ())
    if len(monitors) < 2:
        return bool(monitors)

    def touches(first, second):
        horizontal = (
            first.x + first.width == second.x or
            second.x + second.width == first.x)
        vertical_overlap = (
            max(first.y, second.y) < min(first.y + first.height,
                                         second.y + second.height))
        vertical = (
            first.y + first.height == second.y or
            second.y + second.height == first.y)
        horizontal_overlap = (
            max(first.x, second.x) < min(first.x + first.width,
                                         second.x + second.width))
        return ((horizontal and vertical_overlap) or
                (vertical and horizontal_overlap))

    visited = {0}
    pending = [0]
    while pending:
        index = pending.pop()
        for candidate in range(len(monitors)):
            if candidate not in visited and touches(monitors[index], monitors[candidate]):
                visited.add(candidate)
                pending.append(candidate)
    return len(visited) == len(monitors)


def monitor_diagram_boxes(monitors, width=380, height=180, padding=8):
    """Scale a monitor arrangement into diagram coordinates, preserving offsets."""
    monitors = list(monitors or ())
    if not monitors:
        return {}
    min_x = min(monitor.x for monitor in monitors)
    min_y = min(monitor.y for monitor in monitors)
    max_x = max(monitor.x + monitor.width for monitor in monitors)
    max_y = max(monitor.y + monitor.height for monitor in monitors)
    span_x, span_y = max(1, max_x - min_x), max(1, max_y - min_y)
    factor = min((width - 2 * padding) / span_x, (height - 2 * padding) / span_y)
    offset_x = (width - span_x * factor) / 2
    offset_y = (height - span_y * factor) / 2
    return {
        monitor.id: (
            round(offset_x + (monitor.x - min_x) * factor),
            round(offset_y + (monitor.y - min_y) * factor),
            max(44, round(monitor.width * factor)),
            max(32, round(monitor.height * factor)),
        )
        for monitor in monitors
    }


class _XRRMonitorInfo(ctypes.Structure):
    # Matches XRRMonitorInfo in X11/extensions/Xrandr.h (64-bit layout).
    _fields_ = [
        ("name", ctypes.c_ulong),      # Atom
        ("primary", ctypes.c_int),     # Bool
        ("automatic", ctypes.c_int),   # Bool
        ("noutput", ctypes.c_int),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("mwidth", ctypes.c_int),
        ("mheight", ctypes.c_int),
        ("outputs", ctypes.c_void_p),  # RROutput *
    ]


def monitor_layout():
    """Return ``[(name, is_primary, x, y, w, h), ...]`` from XRandR, or ``None``
    when it cannot be read (no X11, libs missing, probe failed)."""
    if not os.environ.get("DISPLAY"):
        return None
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        xrr = ctypes.CDLL("libXrandr.so.2")
    except OSError:
        return None
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XGetAtomName.restype = ctypes.c_void_p
    x11.XGetAtomName.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XFree.argtypes = [ctypes.c_void_p]
    xrr.XRRGetMonitors.restype = ctypes.POINTER(_XRRMonitorInfo)
    xrr.XRRGetMonitors.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                   ctypes.POINTER(ctypes.c_int)]
    xrr.XRRFreeMonitors.argtypes = [ctypes.POINTER(_XRRMonitorInfo)]

    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return None
    try:
        root = x11.XDefaultRootWindow(dpy)
        count = ctypes.c_int(0)
        arr = xrr.XRRGetMonitors(dpy, root, 1, ctypes.byref(count))
        if not arr or count.value <= 0:
            return None
        out = []
        for i in range(count.value):
            mon = arr[i]
            name_ptr = x11.XGetAtomName(dpy, mon.name)
            name = "?"
            if name_ptr:
                name = ctypes.cast(name_ptr, ctypes.c_char_p).value.decode(
                    errors="replace")
                x11.XFree(name_ptr)
            out.append((name, bool(mon.primary), mon.x, mon.y,
                        mon.width, mon.height))
        xrr.XRRFreeMonitors(arr)
        return out
    except Exception:
        return None
    finally:
        x11.XCloseDisplay(dpy)


def multimon_will_wedge(mons):
    """Given a layout from :func:`monitor_layout`, return ``True`` when a
    multi-monitor session would still wedge even after FreeRDP anchors the layout
    at the top-left monitor — i.e. when **no** monitor sits exactly at the layout's
    top-left corner (a staggered arrangement), so FreeRDP cannot avoid giving some
    monitor a negative origin, which the AVD session host stalls on. ``False`` for
    fewer than two monitors or no layout (callers then just proceed).

    The common cases — a row of monitors, or any layout with a monitor at the
    corner — are handled by the FreeRDP top-left-anchor fix and do **not** wedge,
    so this returns ``False`` for them."""
    if not mons or len(mons) < 2:
        return False
    min_x = min(m[2] for m in mons)
    min_y = min(m[3] for m in mons)
    return not any((m[2] == min_x and m[3] == min_y) for m in mons)


def multimon_will_wedge_now():
    """``True`` if a multi-monitor connect would wedge on the current layout (the
    staggered no-corner-monitor case FreeRDP can't anchor), else ``False`` (also on
    any failure, so a probe error never blocks a connect)."""
    try:
        return multimon_will_wedge(monitor_layout())
    except Exception:
        return False


def sdl_vsync_default():
    """Default ``SDL_RENDER_VSYNC`` for the FreeRDP child: ``"1"`` on X11, ``"0"``
    on a Wayland session.

    Vsync reduces tearing, but the child runs under XWayland on Wayland (#2), and
    GNOME/Mutter withholds frame callbacks from a window on a workspace you are
    not looking at. XWayland then paces presents on a slow fallback timer, every
    vsynced present blocks, and SDL's main thread (which also answers the window
    manager's ping) falls behind until GNOME shows "Not Responding" after a
    workspace swipe. X11 desktops (e.g. Cinnamon) don't throttle hidden windows.
    A user-set ``SDL_RENDER_VSYNC`` still wins (the caller uses setdefault)."""
    return "0" if session_is_wayland() else "1"


def session_is_wayland():
    """``True`` when the app is running under a Wayland compositor, where a
    multi-monitor FreeRDP session renders squished (issue #66).

    FreeRDP's SDL client opens one window per monitor and relies on each window's
    surface clipping the shared framebuffer to that monitor's slice. The clip is
    exact on X11, but on Wayland it *scales* the whole desktop into every window
    instead — both on the native Wayland backend and under XWayland (confirmed by
    testers). So multimon is X11-only for now, and the caller falls back to the
    primary display on Wayland.

    Detected from the environment (read before the child's env forces XWayland, so
    it reflects the real login session). ``False`` on any failure, so a probe error
    never blocks a connect."""
    try:
        if os.environ.get("WAYLAND_DISPLAY"):
            return True
        return os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
    except Exception:
        return False
