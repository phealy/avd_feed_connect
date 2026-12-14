"""The multi-monitor guard. FreeRDP anchors the layout at the top-left monitor, so
multi-monitor works for any primary — except a staggered layout where no monitor
sits at the top-left corner, which still wedges; there the app falls back to single."""

from avd_feed_connect import display
from avd_feed_connect.display import Monitor


# (name, is_primary, x, y, w, h)
def test_single_monitor_is_fine():
    assert display.multimon_will_wedge([("eDP-1", True, 0, 0, 2560, 1600)]) is False


def test_empty_or_none_is_fine():
    assert display.multimon_will_wedge([]) is False
    assert display.multimon_will_wedge(None) is False


def test_row_of_monitors_is_fine_for_any_primary():
    # a row, middle monitor primary — the left-most sits at the corner, so FreeRDP
    # anchors there and it works (this is the case #2 fixed).
    mons = [("eDP-1", False, 0, 0, 2560, 1600),
            ("DP-2", True, 2560, 0, 1920, 1080),
            ("DP-1", False, 4480, 0, 1920, 1080)]
    assert display.multimon_will_wedge(mons) is False


def test_l_shape_with_corner_monitor_is_fine():
    # a monitor sits exactly at (min_x, min_y), so the layout can be anchored
    mons = [("A", True, 0, 0, 1920, 1080),
            ("B", False, 1920, 0, 1920, 1080),
            ("C", False, 1920, 1080, 1920, 1080)]
    assert display.multimon_will_wedge(mons) is False


def test_staggered_without_corner_monitor_wedges():
    # left-most monitor is at y=0 but the other is higher (y=-200): nothing sits at
    # (min_x, min_y) = (0, -200), so FreeRDP can't anchor without a negative origin
    mons = [("left", True, 0, 0, 1920, 1080),
            ("right", False, 1920, -200, 1920, 1080)]
    assert display.multimon_will_wedge(mons) is True


# Detect the login session independently of the RDP child's display backend.
def test_wayland_detected_from_wayland_display(monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    assert display.session_is_wayland() is True


def test_wayland_detected_from_session_type(monkeypatch):
    # XWayland may lack WAYLAND_DISPLAY even though the login session is Wayland.
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert display.session_is_wayland() is True


def test_x11_session_is_not_wayland(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert display.session_is_wayland() is False


def test_no_display_env_is_not_wayland(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_SESSION_TYPE", raising=False)
    assert display.session_is_wayland() is False


def test_freerdp_monitor_parser_preserves_real_ids_negative_coordinates_and_connector():
    output = """listing 2 monitors:
     * [14] [Dell Inc. DP-2] 2560x1440\t+-2560+0
       [3] [Samsung Display Corp. eDP-1] 1920x1200\t+0+-200
"""
    monitors = display.parse_freerdp_monitors(output)
    assert [(m.id, m.connector, m.primary, m.x, m.y) for m in monitors] == [
        (14, "DP-2", True, -2560, 0),
        (3, "eDP-1", False, 0, -200),
    ]


def test_layout_and_selection_survive_sdl_id_reordering():
    old = [
        Monitor(3, "Internal eDP-1", True, 0, 0, 1920, 1200, connector="eDP-1"),
        Monitor(9, "Dell DP-2", False, 1920, -120, 2560, 1440, connector="DP-2"),
    ]
    cache = {display.monitor_layout_key(old): [display.monitor_key(old[1])]}
    reordered = [
        Monitor(41, "Dell DP-2", False, 1920, -120, 2560, 1440, connector="DP-2"),
        Monitor(22, "Internal eDP-1", True, 0, 0, 1920, 1200, connector="eDP-1"),
    ]
    assert display.monitor_layout_key(old) == display.monitor_layout_key(reordered)
    assert display.selected_monitor_ids(reordered, cache) == [41]


def test_gdk_metadata_matches_by_geometry_not_enumeration_order():
    monitors = [
        Monitor(3, "SDL left", True, 0, 0, 1920, 1080),
        Monitor(9, "SDL right", False, 1920, 0, 2560, 1440),
    ]
    metadata = [
        {"connector": "DP-2", "x": 1920, "y": 0, "width": 2560,
         "height": 1440, "scale": 2},
        {"connector": "eDP-1", "x": 0, "y": 0, "width": 1920,
         "height": 1080, "scale": 1},
    ]
    enriched = display.enrich_monitors(monitors, metadata)
    assert [(monitor.id, monitor.connector, monitor.scale)
            for monitor in enriched] == [(3, "eDP-1", 1), (9, "DP-2", 2)]


def test_docked_and_undocked_layouts_keep_independent_selections():
    laptop = [Monitor(7, "eDP-1", True, 0, 0, 1920, 1200, connector="eDP-1")]
    docked = laptop + [
        Monitor(8, "DP-1", False, -2560, 0, 2560, 1440, connector="DP-1"),
        Monitor(9, "DP-2", False, 1920, 0, 2560, 1440, connector="DP-2"),
    ]
    cache = {
        display.monitor_layout_key(laptop): [display.monitor_key(laptop[0])],
        display.monitor_layout_key(docked): [
            display.monitor_key(docked[1]), display.monitor_key(docked[2])],
    }
    assert display.selected_monitor_ids(laptop, cache) == [7]
    assert display.selected_monitor_ids(docked, cache) == [8, 9]


def test_unseen_layout_defaults_all_but_empty_or_stale_saved_selection_uses_primary():
    monitors = [
        Monitor(5, "left", False, -1920, 0, 1920, 1080),
        Monitor(6, "primary", True, 0, 0, 1920, 1080),
    ]
    assert display.selected_monitor_ids(monitors, {}) == [6, 5]
    layout = display.monitor_layout_key(monitors)
    assert display.selected_monitor_ids(monitors, {layout: []}) == [6]
    assert display.selected_monitor_ids(monitors, {layout: ["stale"]}) == [6]
    assert display.selected_monitor_ids([], {}) == []


def test_monitor_diagram_preserves_relative_geometry_and_scaled_dimensions():
    monitors = [
        Monitor(1, "portrait", False, -1080, -400, 1080, 1920, scale=1.5),
        Monitor(2, "wide", True, 0, 0, 2560, 1440, scale=1.0),
    ]
    boxes = display.monitor_diagram_boxes(monitors)
    left, wide = boxes[1], boxes[2]
    assert left[0] < wide[0]
    assert left[1] < wide[1]
    assert left[3] > left[2]
    assert wide[2] > wide[3]
    assert display.monitor_layout_key(monitors) != display.monitor_layout_key([
        Monitor(1, "portrait", False, -1080, -400, 1080, 1920, scale=2.0),
        monitors[1],
    ])


def test_required_single_monitor_never_defaults_or_substitutes_a_stale_selection():
    monitors = [
        Monitor(5, "left", False, -1920, 0, 1920, 1080),
        Monitor(6, "primary", True, 0, 0, 1920, 1080),
    ]
    layout = display.monitor_layout_key(monitors)
    keys = [display.monitor_key(monitor) for monitor in monitors]
    for saved in ({}, {layout: []}, {layout: None}, {layout: ["stale"]}, {layout: keys}):
        assert display.selected_monitor_ids(monitors, saved, require_single=True) == []
    assert display.selected_monitor_ids(
        monitors, {layout: [keys[0]]}, require_single=True) == [5]
    assert display.selected_monitor_ids([], {}, require_single=True) == []


def test_selected_monitors_must_form_an_edge_connected_group():
    left = Monitor(1, "left", False, 0, 0, 1920, 1080)
    middle = Monitor(2, "middle", True, 1920, 0, 1920, 1080)
    right = Monitor(3, "right", False, 3840, 0, 1920, 1080)
    below = Monitor(4, "below", False, 1920, 1080, 1920, 1080)
    assert display.monitors_are_contiguous([left])
    assert display.monitors_are_contiguous([left, middle, right])
    assert display.monitors_are_contiguous([left, middle, below])
    assert not display.monitors_are_contiguous([left, right])
    assert not display.monitors_are_contiguous([])


# sdl_vsync_default(): vsync stalls the XWayland child on a hidden GNOME workspace.
def test_vsync_off_on_wayland(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert display.sdl_vsync_default() == "0"


def test_vsync_on_on_x11(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert display.sdl_vsync_default() == "1"
