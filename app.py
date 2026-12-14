#!/usr/bin/env python3
"""MacBook Control Center: GTK4/libadwaita front end for T2 MacBook hardware.

Live sensors and unprivileged controls (brightness, keyboard backlight, Touch Bar,
power profile) work out of the box. Fan curves, battery charge limit and Turbo
Boost go through a tiny root helper (see helper/install.sh).
"""
import configparser
import glob
import os
import re
import subprocess
import sys
import threading
from collections import deque

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

APP_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, APP_DIR)
import features  # noqa: E402
import updater  # noqa: E402

VERSION = updater.current_version(APP_DIR)
HELPER = "/usr/local/libexec/macbook-cc-helper"
HELPER_VERSION = "2"
INSTALL = os.path.join(APP_DIR, "helper", "install.sh")
T2CONF = "/etc/t2fand.conf"
HISTORY = 90  # samples (~2 minutes)

CSS = b"""
.metric { padding: 14px 16px 10px 16px; }
.metric-value { font-size: 30px; font-weight: 800; }
.metric-sub { font-size: 12px; opacity: .65; }
.metric-title { font-weight: 700; opacity: .7; }
"""


# --------------------------------------------------------------------------- hardware
def rd(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def num(path):
    try:
        return float(rd(path))
    except (TypeError, ValueError):
        return None


class Hardware:
    """Reads the T2 SMC (macsmc_hwmon), battery and CPU from sysfs."""

    def __init__(self):
        self.smc = next((p for p in glob.glob("/sys/class/hwmon/hwmon*")
                         if rd(p + "/name") == "macsmc_hwmon"), None)
        self.bat = "/sys/class/power_supply/macsmc-battery"
        self.temps, self.powers, self.fans = {}, {}, []
        if self.smc:
            for kind, store in (("temp", self.temps), ("power", self.powers)):
                for lf in sorted(glob.glob(f"{self.smc}/{kind}*_label")):
                    m = re.match(r"(.*)\((\w+)\)\s*$", rd(lf, ""))
                    if m:
                        store[m.group(2)] = (m.group(1).strip(), lf[:-6] + "_input")
            n = 1
            while os.path.exists(f"{self.smc}/fan{n}_input"):
                self.fans.append(n)
                n += 1
        self._cpu_prev = None

    def temp(self, key):
        if key not in self.temps:
            return None
        v = num(self.temps[key][1])
        return v / 1000 if v is not None and v > -50000 and v != 0 else None

    def power(self, key):
        if key not in self.powers:
            return None
        v = num(self.powers[key][1])
        return v / 1e6 if v is not None else None

    def fan(self, n):
        p = f"{self.smc}/fan{n}_"
        return {"label": rd(p + "label", f"Fan {n}").strip(), "rpm": num(p + "input") or 0,
                "min": num(p + "min") or 0, "max": num(p + "max") or 1}

    def cpu_load(self):
        parts = [int(x) for x in rd("/proc/stat", "cpu 0 0 0 0").split("\n")[0].split()[1:]]
        idle, total = parts[3] + parts[4], sum(parts)
        prev, self._cpu_prev = self._cpu_prev, (idle, total)
        if not prev or total == prev[1]:
            return 0.0
        return 100.0 * (1 - (idle - prev[0]) / (total - prev[1]))

    def cpu_ghz(self):
        f = [num(p) for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
        f = [x for x in f if x]
        return sum(f) / len(f) / 1e6 if f else 0.0

    def battery(self):
        b = self.bat
        g = lambda k: num(f"{b}/{k}")  # noqa: E731
        return {
            "pct": g("capacity") or 0, "status": rd(f"{b}/status", "Unknown"),
            "watts": (g("power_now") or 0) / 1e6, "secs": g("time_to_empty_now") or 0,
            "secs_full": g("time_to_full_now") or 0, "cycles": g("cycle_count"),
            "full_wh": (g("energy_full") or 0) / 1e6, "design_wh": (g("energy_full_design") or 0) / 1e6,
            "health": rd(f"{b}/health", ""), "temp": (g("temp") or 0) / 10,
            "limit": int(g("charge_control_end_threshold") or 0),
        }

    def memory(self):
        info = {}
        for line in rd("/proc/meminfo", "").splitlines():
            k, _, v = line.partition(":")
            info[k] = int(v.split()[0]) if v.split() else 0
        total = info.get("MemTotal", 1) / 1048576
        used = total - info.get("MemAvailable", 0) / 1048576
        return used, total, 100 * used / total

    def gpu(self):
        """Discrete AMD GPU load and video memory, if present."""
        for d in glob.glob("/sys/class/drm/card[0-9]*/device"):
            if rd(d + "/vendor") == "0x1002" and os.path.exists(d + "/gpu_busy_percent"):
                used, tot = num(d + "/mem_info_vram_used"), num(d + "/mem_info_vram_total")
                return {"busy": num(d + "/gpu_busy_percent") or 0,
                        "vram_used": (used or 0) / 1073741824, "vram_total": (tot or 0) / 1073741824,
                        "state": rd(d + "/power/runtime_status", "")}
        return None

    def ac_online(self):
        return rd("/sys/class/power_supply/macsmc-ac/online") == "1"


def helper_state():
    if not os.path.exists(HELPER):
        return "missing"
    try:
        r = subprocess.run([HELPER, "version"], capture_output=True, text=True, timeout=3)
        return "ok" if r.stdout.strip() == HELPER_VERSION else "old"
    except (OSError, subprocess.SubprocessError):
        return "old"


def fmt_dur(secs):
    m = int(secs // 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


# --------------------------------------------------------------------------- system controls (no root)
class Controls:
    def __init__(self):
        self.session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    def _call(self, conn, name, path, iface, method, params=None, reply=None):
        try:
            r = conn.call_sync(name, path, iface, method, params,
                               GLib.VariantType(reply) if reply else None,
                               Gio.DBusCallFlags.NONE, 800, None)
            return r.unpack() if r else None
        except GLib.Error:
            return None

    # screen: read from sysfs, written through logind (allowed for the active session)
    def _screen_dev(self):
        best = None
        for d in glob.glob("/sys/class/backlight/*"):
            name = os.path.basename(d)
            if name.startswith("appletb"):
                continue
            m = num(d + "/max_brightness") or 0
            if best is None or m > best[1]:
                best = (name, m, d)
        return best

    def screen(self):
        dev = self._screen_dev()
        if not dev:
            return None
        v = num(dev[2] + "/brightness")
        return round(100 * v / dev[1]) if v is not None else None

    def set_screen(self, pct):
        dev = self._screen_dev()
        if dev:
            value = max(1, round(max(1, pct) / 100 * dev[1]))  # never fully black
            self._call(self.system, "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
                       "org.freedesktop.login1.Session", "SetBrightness",
                       GLib.Variant("(ssu)", ("backlight", dev[0], int(value))))

    # keyboard backlight (UPower)
    KBD = ("org.freedesktop.UPower", "/org/freedesktop/UPower/KbdBacklight",
           "org.freedesktop.UPower.KbdBacklight")

    def kbd(self):
        m = self._call(self.system, *self.KBD, "GetMaxBrightness", None, "(i)")
        v = self._call(self.system, *self.KBD, "GetBrightness", None, "(i)")
        return (v[0], m[0]) if m and v else None

    def set_kbd(self, v):
        self._call(self.system, *self.KBD, "SetBrightness", GLib.Variant("(i)", (int(v),)))

    # Touch Bar backlight (logind allows the active session to set it)
    def touchbar(self):
        p = "/sys/class/backlight/appletb_backlight/"
        v, m = num(p + "brightness"), num(p + "max_brightness")
        return (int(v), int(m)) if v is not None and m else None

    def set_touchbar(self, v):
        self._call(self.system, "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
                   "org.freedesktop.login1.Session", "SetBrightness",
                   GLib.Variant("(ssu)", ("backlight", "appletb_backlight", int(v))))

    # power profiles (power-profiles-daemon API, served by tuned-ppd)
    PPD = ("net.hadess.PowerProfiles", "/net/hadess/PowerProfiles")

    def profiles(self):
        r = self._call(self.system, *self.PPD, "org.freedesktop.DBus.Properties", "Get",
                       GLib.Variant("(ss)", ("net.hadess.PowerProfiles", "Profiles")), "(v)")
        return [p["Profile"] for p in r[0]] if r else []

    def profile(self):
        r = self._call(self.system, *self.PPD, "org.freedesktop.DBus.Properties", "Get",
                       GLib.Variant("(ss)", ("net.hadess.PowerProfiles", "ActiveProfile")), "(v)")
        return r[0] if r else None

    def set_profile(self, name):
        self._call(self.system, *self.PPD, "org.freedesktop.DBus.Properties", "Set",
                   GLib.Variant("(ssv)", ("net.hadess.PowerProfiles", "ActiveProfile",
                                          GLib.Variant("s", name))))


# --------------------------------------------------------------------------- widgets
class Spark(Gtk.DrawingArea):
    def __init__(self, data, rgb, lo=None, hi=None):
        super().__init__()
        self.data, self.rgb, self.lo, self.hi = data, rgb, lo, hi
        self.set_content_height(46)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def _draw(self, _area, cr, w, h):
        pts = list(self.data)
        if len(pts) < 2:
            return
        lo = min(pts) if self.lo is None else min(self.lo, min(pts))
        hi = max(pts) if self.hi is None else max(self.hi, max(pts))
        if hi - lo < 1e-6:
            hi = lo + 1
        dx = w / (self.data.maxlen - 1)
        x0 = w - dx * (len(pts) - 1)

        def pt(i, v):
            return x0 + i * dx, h - 3 - (v - lo) / (hi - lo) * (h - 8)

        cr.move_to(*pt(0, pts[0]))
        for i, v in enumerate(pts[1:], 1):
            cr.line_to(*pt(i, v))
        r, g, b = self.rgb
        cr.set_line_width(2)
        cr.set_source_rgba(r, g, b, 1)
        cr.stroke_preserve()
        cr.line_to(w, h)
        cr.line_to(x0, h)
        cr.close_path()
        cr.set_source_rgba(r, g, b, 0.18)
        cr.fill()


class Metric(Gtk.Box):
    def __init__(self, title, icon, rgb, data, lo=None, hi=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.add_css_class("card")
        self.add_css_class("metric")
        head = Gtk.Box(spacing=6)
        head.append(Gtk.Image.new_from_icon_name(icon))
        t = Gtk.Label(label=title, xalign=0)
        t.add_css_class("metric-title")
        head.append(t)
        self.value = Gtk.Label(label="-", xalign=0)
        self.value.add_css_class("metric-value")
        self.sub = Gtk.Label(label=" ", xalign=0)
        self.sub.add_css_class("metric-sub")
        self.spark = Spark(data, rgb, lo, hi)
        for w in (head, self.value, self.sub, self.spark):
            self.append(w)

    def set(self, value, sub=" "):
        self.value.set_label(value)
        self.sub.set_label(sub)
        self.spark.queue_draw()


def info_row(title, subtitle=None):
    row = Adw.ActionRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    val = Gtk.Label(xalign=1)
    val.add_css_class("numeric")
    row.add_suffix(val)
    return row, val


def scale_row(title, icon, lo, hi, step, on_change):
    row = Adw.ActionRow(title=title)
    row.add_prefix(Gtk.Image.new_from_icon_name(icon))
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
    scale.set_size_request(260, -1)
    scale.set_valign(Gtk.Align.CENTER)
    scale.set_draw_value(True)
    scale.set_value_pos(Gtk.PositionType.RIGHT)
    scale.connect("value-changed", on_change)
    row.add_suffix(scale)
    return row, scale


def scroller(child):
    clamp = Adw.Clamp(maximum_size=980, tightening_threshold=700, child=child)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    sw.set_child(clamp)
    return sw


# --------------------------------------------------------------------------- window
FAN_PROFILES = {  # name: (low C, high C, curve, always full)
    "Quiet": (60, 90, "exponential", "false"),
    "Balanced": (55, 75, "linear", "false"),
    "Performance": (45, 70, "logarithmic", "false"),
    "Max": (55, 75, "linear", "true"),
}
CURVES = ["linear", "exponential", "logarithmic"]
MODES = [  # name, icon, fan profile, power profile, Turbo Boost
    ("Silent", "audio-volume-muted-symbolic", "Quiet", "power-saver", False),
    ("Balanced", "power-profile-balanced-symbolic", "Balanced", "balanced", True),
    ("Performance", "power-profile-performance-symbolic", "Performance", "performance", True),
    ("Max cooling", "weather-windy-symbolic", "Max", "performance", True),
]
PAGES = [("overview", "Overview", "view-grid-symbolic"),
         ("cooling", "Cooling", "weather-windy-symbolic"),
         ("display", "Display & Lighting", "display-brightness-symbolic"),
         ("power", "Power", "battery-full-symbolic"),
         ("activity", "Activity", "view-list-symbolic"),
         ("system", "System", "preferences-system-symbolic"),
         ("sensors", "All Sensors", "applications-engineering-symbolic")]


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="MacBook Control Center",
                         default_width=1120, default_height=800)
        self.hw, self.ctl = Hardware(), Controls()
        self.hist = {k: deque(maxlen=HISTORY) for k in ("cpu", "gpu", "mem", "fan", "pwr", "bat")}
        self._lock = 0.0  # ignore hardware->UI sync right after the user moved a control
        self._busy = False

        self.toasts = Adw.ToastOverlay()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        hs = helper_state()
        self.banner = Adw.Banner(
            title=("Fan, battery-limit and Turbo controls need a one-time setup" if hs == "missing"
                   else "Helper update available: restores Turbo and charge limit after a reboot"),
            button_label="Copy setup command", revealed=hs != "ok")
        self.banner.connect("button-clicked", self._copy_setup)
        self.update_banner = Adw.Banner(title="", button_label="Update", revealed=False)
        self.update_banner.connect("button-clicked", self._update_clicked)
        self._update_info, self._restart_ready = None, False

        self.activity = features.Activity(self.toast)
        for name, build in (("overview", self._overview), ("cooling", self._cooling),
                            ("display", self._display), ("power", self._power),
                            ("activity", lambda: self.activity.page),
                            ("system", self._system_page),
                            ("sensors", self._sensors)):
            self.stack.add_named(build(), name)

        # layout: sidebar + content
        self.win_title = Adw.WindowTitle(title="Overview", subtitle="MacBook Pro")
        side = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        side.add_css_class("navigation-sidebar")
        for name, label, icon in PAGES:
            row = Gtk.ListBoxRow()
            row.name = name
            box = Gtk.Box(spacing=10, margin_top=8, margin_bottom=8, margin_start=6, margin_end=6)
            box.append(Gtk.Image.new_from_icon_name(icon))
            box.append(Gtk.Label(label=label, xalign=0))
            row.set_child(box)
            side.append(row)
        side.connect("row-selected", self._nav)
        side.select_row(side.get_row_at_index(0))

        side_view = Adw.ToolbarView()
        side_view.add_top_bar(Adw.HeaderBar(title_widget=Gtk.Label(label="Control Center")))
        side_view.set_content(side)

        self.split = Adw.OverlaySplitView(sidebar_width_fraction=0.24, min_sidebar_width=200)
        toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic")
        self.split.bind_property("show-sidebar", toggle, "active",
                                 GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        self.split.bind_property("collapsed", toggle, "visible", GObject.BindingFlags.SYNC_CREATE)
        header = Adw.HeaderBar(title_widget=self.win_title)
        header.pack_start(toggle)
        content = Adw.ToolbarView()
        content.add_top_bar(header)
        content.add_top_bar(self.banner)
        content.add_top_bar(self.update_banner)
        self.toasts.set_child(self.stack)
        content.set_content(self.toasts)
        self.split.set_sidebar(side_view)
        self.split.set_content(content)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760sp"))
        bp.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(bp)
        self.set_content(self.split)

        self._sync_controls()
        self._tick()
        GLib.timeout_add(1000, self._tick)
        GLib.timeout_add_seconds(3, self._sync_controls)
        if not updater.is_dev_checkout(APP_DIR) and updater.auto_check_due(updater.load_settings()):
            GLib.timeout_add_seconds(6, lambda: (self.check_updates(False), False)[1])

    # ---- navigation / helpers
    def _nav(self, _box, row):
        if row is None:
            return
        self.stack.set_visible_child_name(row.name)
        if row.name == "activity":  # fill immediately, then again once CPU deltas exist
            self.activity.refresh()
            GLib.timeout_add(1000, lambda: (self.activity.refresh(), False)[1])
        self.win_title.set_title(next(l for n, l, _ in PAGES if n == row.name))
        split = getattr(self, "split", None)
        if split is not None and split.get_collapsed():
            split.set_show_sidebar(False)

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast.new(text))

    def _copy_setup(self, *_):
        Gdk.Display.get_default().get_clipboard().set(f"sudo bash {INSTALL}")
        self.toast("Copied. Paste it into a terminal and enter your password.")

    def run_helper(self, args, ok_text):
        self.run_helpers([args], ok_text)

    def run_helpers(self, arglists, ok_text):
        if helper_state() == "missing":
            self.banner.set_revealed(True)
            self.toast("Run the one-time setup first (see the banner)")
            self._refresh_mode()
            return
        if self._busy:
            return
        self._busy = True

        def finish(msg):
            self._busy = False
            self.toast(msg)
            self._reload_fan_cfg()
            self._refresh_mode()
            self._tick()

        def step(i):
            if i == len(arglists):
                finish(ok_text)
                return
            proc = Gio.Subprocess.new(["pkexec", HELPER, *arglists[i]],
                                      Gio.SubprocessFlags.STDERR_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)

            def done(p, res):
                try:
                    _ok, _out, err = p.communicate_utf8_finish(res)
                except GLib.Error as e:
                    finish(f"Failed: {e.message}")
                    return
                code = p.get_exit_status()
                if code == 0:
                    step(i + 1)
                elif code in (126, 127):
                    finish("Authentication cancelled")
                else:
                    finish((err or "Failed").strip().splitlines()[-1][:120])
            proc.communicate_utf8_async(None, None, done)
        step(0)

    def _reload_fan_cfg(self):
        cfg = configparser.ConfigParser()
        cfg.read(T2CONF)
        self._fan_guard = True
        for i, (r_low, r_high, r_curve, r_full) in enumerate(self.fan_cfg, 1):
            sec = f"Fan{i}"
            r_low.set_value(cfg.getint(sec, "low_temp", fallback=55))
            r_high.set_value(cfg.getint(sec, "high_temp", fallback=75))
            c = cfg.get(sec, "speed_curve", fallback="linear")
            r_curve.set_selected(CURVES.index(c) if c in CURVES else 0)
            r_full.set_active(cfg.getboolean(sec, "always_full_speed", fallback=False))
        self._fan_guard = False
        self._select_matching_profile()
        self._refresh_chart()

    # ---- system page + updates
    def _system_page(self):
        page = features.build_system_page()
        g = Adw.PreferencesGroup(
            title="About and updates",
            description=f"MacBook Control Center for Fedora, version {VERSION}. "
                        "Made for T2 MacBooks running Fedora.")
        dev = updater.is_dev_checkout(APP_DIR)
        row = Adw.ActionRow(title="Check for updates",
                            subtitle="Development copy: update it with git pull" if dev
                            else "Looks for a newer release on GitHub")
        self.check_btn = Gtk.Button(label="Check now", valign=Gtk.Align.CENTER, sensitive=not dev)
        self.check_btn.connect("clicked", lambda *_: self.check_updates(True))
        row.add_suffix(self.check_btn)
        g.add(row)
        auto = Adw.SwitchRow(title="Check automatically",
                             subtitle="At most twice a day, when the app opens", sensitive=not dev)
        auto.set_active(updater.load_settings().get("auto_check", True))
        auto.connect("notify::active", self._auto_toggled)
        g.add(auto)
        link = Adw.ActionRow(title="Project on GitHub", subtitle=f"github.com/{updater.REPO}")
        link.add_suffix(Gtk.LinkButton(uri=f"https://github.com/{updater.REPO}", label="Open",
                                       valign=Gtk.Align.CENTER))
        g.add(link)
        page.add(g)
        return page

    def _auto_toggled(self, row, _p):
        st = updater.load_settings()
        st["auto_check"] = row.get_active()
        updater.save_settings(st)

    def check_updates(self, manual):
        def work():
            try:
                info, err = updater.check_latest(APP_DIR), None
            except (updater.UpdateError, ValueError) as e:
                info, err = None, str(e)
            GLib.idle_add(self._on_checked, info, err, manual)
        threading.Thread(target=work, daemon=True).start()

    def _on_checked(self, info, err, manual):
        if not err:
            st = updater.load_settings()
            st["last_check"] = __import__("time").time()
            updater.save_settings(st)
        if info:
            self._update_info = info
            self.update_banner.set_title(f"Version {info['version']} is available (you have {VERSION})")
            self.update_banner.set_button_label("Update")
            self.update_banner.set_revealed(True)
        elif manual:
            self.toast(f"Couldn't check: {err}" if err else f"You're up to date (version {VERSION})")

    def _update_clicked(self, *_):
        if self._restart_ready:
            os.execv(sys.executable, [sys.executable, "-I", os.path.join(APP_DIR, "app.py")])
        if not self._update_info or self._busy_update():
            return
        info = self._update_info
        self.update_banner.set_button_label("Updating...")
        self.update_banner.set_sensitive(False)

        def work():
            try:
                updater.install_update(info, APP_DIR)
                GLib.idle_add(self._on_updated, info["version"], None)
            except (updater.UpdateError, OSError) as e:
                GLib.idle_add(self._on_updated, None, str(e))
        threading.Thread(target=work, daemon=True).start()

    def _busy_update(self):
        return not self.update_banner.get_sensitive()

    def _on_updated(self, version, err):
        self.update_banner.set_sensitive(True)
        if err:
            self.update_banner.set_button_label("Retry")
            self.toast(f"Update failed: {err}"[:140])
            return
        self._restart_ready = True
        self.update_banner.set_title(f"Updated to {version}. Restart to use the new version.")
        self.update_banner.set_button_label("Restart now")

    # ---- quick modes
    def _build_modes(self):
        box = Gtk.Box(spacing=10, homogeneous=True)
        self.mode_btns, first = {}, None
        for name, icon, *_rest in MODES:
            btn = Gtk.ToggleButton()
            if first is None:
                first = btn
            else:
                btn.set_group(first)
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=10, margin_bottom=10)
            img = Gtk.Image.new_from_icon_name(icon)
            img.set_pixel_size(24)
            content.append(img)
            content.append(Gtk.Label(label=name))
            btn.set_child(content)
            btn.connect("clicked", self._mode_clicked, name)
            box.append(btn)
            self.mode_btns[name] = btn
        return box

    def _mode_clicked(self, _btn, name):
        _n, _i, fan_profile, power, turbo = next(m for m in MODES if m[0] == name)
        if helper_state() == "missing":
            self.banner.set_revealed(True)
            self.toast("Run the one-time setup first (see the banner)")
            self._refresh_mode()
            return
        if power in self.profile_names:
            self._lock = GLib.get_monotonic_time() / 1e6 + 3
            self.ctl.set_profile(power)
        low, high, curve, full = FAN_PROFILES[fan_profile]
        fans = ["fans"]
        for _ in self.hw.fans:
            fans += [str(low), str(high), curve, full]
        self.run_helpers([fans, ["turbo", "on" if turbo else "off"]], f"{name} mode on")

    def _current_mode(self):
        cfg = configparser.ConfigParser()
        cfg.read(T2CONF)
        vals = []
        for i in range(1, len(self.hw.fans) + 1):
            sec = f"Fan{i}"
            vals.append((cfg.getint(sec, "low_temp", fallback=55), cfg.getint(sec, "high_temp", fallback=75),
                         cfg.get(sec, "speed_curve", fallback="linear"),
                         "true" if cfg.getboolean(sec, "always_full_speed", fallback=False) else "false"))
        power, turbo = self.ctl.profile(), rd("/sys/devices/system/cpu/intel_pstate/no_turbo") == "0"
        for name, _i, fp, pp, tb in MODES:
            if vals and all(v == FAN_PROFILES[fp] for v in vals) and power == pp and turbo == tb:
                return name
        return None

    def _refresh_mode(self):
        cur = self._current_mode()
        for name, btn in self.mode_btns.items():
            btn.set_active(name == cur)

    def _refresh_chart(self):
        vals = self._fan_values()
        if vals and hasattr(self, "chart"):
            low, high, curve, full = vals[0]
            self.chart.set_curve(low, high, curve, full == "true")

    # ---- pages
    def _overview(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=18, margin_bottom=24, margin_start=18, margin_end=18)
        g = Adw.PreferencesGroup(title="Quick modes",
                                 description="One click sets fan cooling, power mode and Turbo Boost together.")
        g.add(self._build_modes())
        box.append(g)
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                           min_children_per_line=1, max_children_per_line=3,
                           column_spacing=12, row_spacing=12)
        self.m_cpu = Metric("CPU", "applications-engineering-symbolic", (1.0, 0.55, 0.2), self.hist["cpu"], 30, 100)
        self.m_gpu = Metric("GPU", "video-display-symbolic", (0.72, 0.5, 1.0), self.hist["gpu"], 30, 100)
        self.m_mem = Metric("Memory", "computer-symbolic", (0.95, 0.78, 0.25), self.hist["mem"], 0, 100)
        self.m_fan = Metric("Fans", "weather-windy-symbolic", (0.25, 0.8, 0.8), self.hist["fan"], 0, None)
        self.m_pwr = Metric("System power", "battery-full-symbolic", (0.35, 0.85, 0.5), self.hist["pwr"], 0, 30)
        self.m_bat = Metric("Battery", "battery-full-symbolic", (0.95, 0.45, 0.6), self.hist["bat"], 0, 100)
        for m in (self.m_cpu, self.m_gpu, self.m_mem, self.m_fan, self.m_pwr, self.m_bat):
            flow.append(m)
        box.append(flow)

        self.fan_rows = []
        g = Adw.PreferencesGroup(title="Fans")
        for n in self.hw.fans:
            row = Adw.ActionRow(title=self.hw.fan(n)["label"])
            bar = Gtk.LevelBar(valign=Gtk.Align.CENTER)
            bar.set_size_request(220, -1)
            lab = Gtk.Label(xalign=1, width_chars=9)
            lab.add_css_class("numeric")
            row.add_suffix(bar)
            row.add_suffix(lab)
            g.add(row)
            self.fan_rows.append((n, row, bar, lab))
        box.append(g)

        g = Adw.PreferencesGroup(title="Battery")
        self.b_rows = {}
        bar_row = Adw.ActionRow(title="Charge")
        self.b_bar = Gtk.LevelBar(valign=Gtk.Align.CENTER, min_value=0, max_value=100)
        self.b_bar.set_size_request(220, -1)
        self.b_pct = Gtk.Label(xalign=1, width_chars=5)
        self.b_pct.add_css_class("numeric")
        bar_row.add_suffix(self.b_bar)
        bar_row.add_suffix(self.b_pct)
        g.add(bar_row)
        for key, title in (("status", "Status"), ("power", "Power"), ("health", "Health"),
                           ("cycles", "Charge cycles"), ("temp", "Temperature")):
            row, val = info_row(title)
            g.add(row)
            self.b_rows[key] = (row, val)
        box.append(g)

        g = Adw.PreferencesGroup(title="Temperatures")
        self.t_rows = []
        for key, title in (("TCMX", "CPU (hottest core)"), ("TGDD", "GPU"), ("TH0X", "SSD"),
                           ("Ts1S", "Top skin"), ("Ts0S", "Bottom skin"), ("Ts0P", "Palm rest"),
                           ("TB0T", "Battery"), ("TA0V", "Ambient")):
            if key in self.hw.temps:
                row, val = info_row(title)
                g.add(row)
                self.t_rows.append((key, val))
        box.append(g)
        return scroller(box)

    def _cooling(self):
        page = Adw.PreferencesPage()
        info = Adw.PreferencesGroup(
            title="Fan cooling",
            description="Fans ramp up between two temperatures. The curve sets how quickly: "
                        "exponential stays quiet longer, logarithmic spins up earlier.")
        self.profile_row = Adw.ComboRow(title="Profile", model=Gtk.StringList.new(
            [*FAN_PROFILES, "Custom"]))
        info.add(self.profile_row)
        page.add(info)
        cg = Adw.PreferencesGroup(title="Fan curve",
                                  description="Shape of the curve for Fan 0. The orange line is your CPU right now.")
        self.chart = features.CurveChart()
        cg.add(self.chart)
        page.add(cg)

        cfg = configparser.ConfigParser()
        cfg.read(T2CONF)
        self.fan_cfg = []
        for i, n in enumerate(self.hw.fans, 1):
            sec = f"Fan{i}"
            low = cfg.getint(sec, "low_temp", fallback=55)
            high = cfg.getint(sec, "high_temp", fallback=75)
            curve = cfg.get(sec, "speed_curve", fallback="linear")
            full = cfg.getboolean(sec, "always_full_speed", fallback=False)
            g = Adw.PreferencesGroup(title=self.hw.fan(n)["label"])
            r_low = Adw.SpinRow.new_with_range(30, 90, 1)
            r_low.set_title("Start speeding up at (°C)")
            r_low.set_value(low)
            r_high = Adw.SpinRow.new_with_range(40, 100, 1)
            r_high.set_title("Full speed at (°C)")
            r_high.set_value(high)
            r_curve = Adw.ComboRow(title="Curve", model=Gtk.StringList.new(CURVES))
            r_curve.set_selected(CURVES.index(curve) if curve in CURVES else 0)
            r_full = Adw.SwitchRow(title="Always run at full speed", active=full)
            for r in (r_low, r_high, r_curve, r_full):
                g.add(r)
            page.add(g)
            self.fan_cfg.append((r_low, r_high, r_curve, r_full))

        self._fan_guard = False
        self._select_matching_profile()
        self._refresh_chart()
        self.profile_row.connect("notify::selected", self._profile_picked)
        for rows in self.fan_cfg:
            for r in rows:
                r.connect("notify::value" if isinstance(r, Adw.SpinRow) else
                          "notify::active" if isinstance(r, Adw.SwitchRow) else "notify::selected",
                          self._fan_edited)

        apply_g = Adw.PreferencesGroup()
        btn = Gtk.Button(label="Apply Cooling Settings", halign=Gtk.Align.CENTER)
        btn.add_css_class("suggested-action")
        btn.add_css_class("pill")
        btn.connect("clicked", self._apply_fans)
        apply_g.add(btn)
        page.add(apply_g)
        return page

    def _fan_values(self):
        out = []
        for low, high, curve, full in self.fan_cfg:
            out.append((int(low.get_value()), int(high.get_value()),
                        CURVES[curve.get_selected()], "true" if full.get_active() else "false"))
        return out

    def _select_matching_profile(self):
        vals = self._fan_values()
        names = list(FAN_PROFILES)
        idx = len(names)  # Custom
        for i, (name, p) in enumerate(FAN_PROFILES.items()):
            if vals and all(v == p for v in vals):
                idx = i
        self._fan_guard = True
        self.profile_row.set_selected(idx)
        self._fan_guard = False

    def _profile_picked(self, *_):
        if self._fan_guard:
            return
        names = list(FAN_PROFILES)
        i = self.profile_row.get_selected()
        if i >= len(names):
            return
        low, high, curve, full = FAN_PROFILES[names[i]]
        self._fan_guard = True
        for r_low, r_high, r_curve, r_full in self.fan_cfg:
            r_low.set_value(low)
            r_high.set_value(high)
            r_curve.set_selected(CURVES.index(curve))
            r_full.set_active(full == "true")
        self._fan_guard = False
        self._refresh_chart()

    def _fan_edited(self, *_):
        if not self._fan_guard:
            self._select_matching_profile()
            self._refresh_chart()

    def _apply_fans(self, *_):
        args = ["fans"]
        for low, high, curve, full in self._fan_values():
            if high < low + 5:
                self.toast("'Full speed' must be at least 5 °C above 'Start'")
                return
            args += [str(low), str(high), curve, full]
        self.run_helper(args, "Cooling settings applied")

    def _display(self):
        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Brightness", description="The Touch Bar dims automatically with the screen.")
        self.s_screen = self.s_kbd = None
        row, self.s_screen = scale_row("Screen", "display-brightness-symbolic", 1, 100, 1,
                                       lambda s: self._moved(self.ctl.set_screen, s))
        g.add(row)
        kb = self.ctl.kbd()
        row, self.s_kbd = scale_row("Keyboard backlight", "keyboard-brightness-symbolic", 0,
                                    kb[1] if kb else 1, 1,
                                    lambda s: self._moved(self.ctl.set_kbd, s))
        row.set_sensitive(kb is not None)
        g.add(row)
        page.add(g)
        return page

    def _moved(self, setter, scale):
        if getattr(self, "_syncing", False):
            return
        self._lock = GLib.get_monotonic_time() / 1e6 + 3
        setter(round(scale.get_value()))

    def _power(self):
        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Performance",
                                 description="Turbo Boost and the charge limit are restored automatically at startup.")
        self.profile_names = self.ctl.profiles()
        labels = {"power-saver": "Power Saver", "balanced": "Balanced", "performance": "Performance"}
        self.ppd_row = Adw.ComboRow(title="Power mode", subtitle="Trades speed for battery life and heat",
                                    model=Gtk.StringList.new([labels.get(p, p) for p in self.profile_names]))
        self.ppd_row.set_sensitive(bool(self.profile_names))
        self.ppd_row.connect("notify::selected", self._ppd_picked)
        g.add(self.ppd_row)
        self.turbo_row = Adw.SwitchRow(title="Turbo Boost",
                                       subtitle="Lets the CPU exceed its base speed. Turn off for a cooler, quieter Mac.")
        self.turbo_row.connect("notify::active", self._turbo_toggled)
        g.add(self.turbo_row)
        page.add(g)

        g = Adw.PreferencesGroup(title="Battery longevity",
                                 description="Stopping the charge below 100% slows battery wear. "
                                             "Choose 100% for no limit.")
        self.limit_row = Adw.SpinRow.new_with_range(50, 100, 5)
        self.limit_row.set_title("Stop charging at (%)")
        self.limit_row.set_value(100)
        g.add(self.limit_row)
        btn = Gtk.Button(label="Apply Charge Limit", halign=Gtk.Align.CENTER, margin_top=6)
        btn.add_css_class("suggested-action")
        btn.add_css_class("pill")
        btn.connect("clicked", lambda *_: self.run_helper(
            ["charge-limit", "0" if int(self.limit_row.get_value()) == 100 else str(int(self.limit_row.get_value()))],
            "Charge limit saved"))
        g.add(btn)
        page.add(g)
        self._turbo_guard = True
        self._turbo_load()
        self._turbo_guard = False
        return page

    def _ppd_picked(self, *_):
        if getattr(self, "_syncing", False):
            return
        i = self.ppd_row.get_selected()
        if 0 <= i < len(self.profile_names):
            self._lock = GLib.get_monotonic_time() / 1e6 + 3
            self.ctl.set_profile(self.profile_names[i])

    def _turbo_load(self):
        v = rd("/sys/devices/system/cpu/intel_pstate/no_turbo")
        self.turbo_row.set_sensitive(v is not None)
        if v is not None:
            self.turbo_row.set_active(v == "0")

    def _turbo_toggled(self, *_):
        if self._turbo_guard:
            return
        want = "on" if self.turbo_row.get_active() else "off"
        self.run_helper(["turbo", want], f"Turbo Boost {want}")

    def _sensors(self):
        page = Adw.PreferencesPage()
        self.sensor_rows = []
        g = Adw.PreferencesGroup(title="Temperatures")
        for key, (desc, _p) in sorted(self.hw.temps.items(), key=lambda kv: kv[1][0]):
            if self.hw.temp(key) is None:
                continue
            row, val = info_row(desc, key)
            g.add(row)
            self.sensor_rows.append(("t", key, val))
        page.add(g)
        g = Adw.PreferencesGroup(title="Power")
        for key, (desc, _p) in sorted(self.hw.powers.items(), key=lambda kv: kv[1][0]):
            if not self.hw.power(key):
                continue
            row, val = info_row(desc, key)
            g.add(row)
            self.sensor_rows.append(("p", key, val))
        page.add(g)
        return page

    # ---- periodic updates
    def _sync_controls(self):
        if GLib.get_monotonic_time() / 1e6 < self._lock:
            return True
        self._syncing = True
        try:
            v = self.ctl.screen()
            if v is not None:
                self.s_screen.set_value(max(1, v))
            kb = self.ctl.kbd()
            if kb:
                self.s_kbd.set_value(kb[0])
            p = self.ctl.profile()
            if p in self.profile_names:
                self.ppd_row.set_selected(self.profile_names.index(p))
            lim = self.hw.battery()["limit"]
            self.limit_row.set_value(lim if lim else 100)
            self._turbo_guard = True
            self._turbo_load()
            self._turbo_guard = False
            self._refresh_mode()
        finally:
            self._syncing = False
        return True

    def _tick(self):
        hw = self.hw
        cpu, gpu = hw.temp("TCMX"), hw.temp("TGDD")
        load, ghz = hw.cpu_load(), hw.cpu_ghz()
        fans = [hw.fan(n) for n in hw.fans]
        avg_rpm = sum(f["rpm"] for f in fans) / len(fans) if fans else 0
        sys_w, gpu_w = hw.power("PSTR"), hw.power("PG0R")
        b = hw.battery()
        for k, v in (("cpu", cpu), ("gpu", gpu), ("fan", avg_rpm), ("pwr", sys_w)):
            if v is not None:
                self.hist[k].append(v)

        self.m_cpu.set(f"{cpu:.0f}°C" if cpu else "-", f"{load:.0f}% load · {ghz:.1f} GHz")
        self.m_gpu.set(f"{gpu:.0f}°C" if gpu else "-", f"AMD Radeon · {gpu_w:.1f} W" if gpu_w is not None else "AMD Radeon")
        self.m_fan.set(f"{avg_rpm:.0f} rpm", " · ".join(f"{f['rpm']:.0f}" for f in fans) or " ")
        ac = hw.ac_online()
        self.m_pwr.set(f"{sys_w:.1f} W" if sys_w is not None else "-",
                       "Plugged in" if ac else "On battery")

        for n, row, bar, lab in self.fan_rows:
            f = hw.fan(n)
            bar.set_min_value(0)
            bar.set_max_value(f["max"])
            bar.set_value(f["rpm"])
            lab.set_label(f"{f['rpm']:.0f} rpm")
            row.set_subtitle(f"Range {f['min']:.0f} to {f['max']:.0f} rpm")

        self.b_bar.set_value(b["pct"])
        self.b_pct.set_label(f"{b['pct']:.0f}%")
        status = b["status"]
        if status == "Discharging" and b["secs"]:
            status += f" · {fmt_dur(b['secs'])} left"
        elif status == "Charging" and b["secs_full"]:
            status += f" · {fmt_dur(b['secs_full'])} to full"
        self.b_rows["status"][1].set_label(status)
        w = abs(b["watts"])
        self.b_rows["power"][1].set_label(f"{'Using' if b['watts'] < 0 else 'Charging at'} {w:.1f} W")
        if b["design_wh"]:
            self.b_rows["health"][1].set_label(f"{100 * b['full_wh'] / b['design_wh']:.0f}% of original")
            self.b_rows["health"][0].set_subtitle(
                f"{b['full_wh']:.1f} of {b['design_wh']:.1f} Wh" + (f" · {b['health']}" if b["health"] else ""))
        self.b_rows["cycles"][1].set_label(f"{b['cycles']:.0f}" if b["cycles"] is not None else "-")
        self.b_rows["temp"][1].set_label(f"{b['temp']:.1f} °C")
        for key, val in self.t_rows:
            t = hw.temp(key)
            val.set_label(f"{t:.0f} °C" if t is not None else "-")

        if self.stack.get_visible_child_name() == "sensors":
            for kind, key, val in self.sensor_rows:
                if kind == "t":
                    t = hw.temp(key)
                    val.set_label(f"{t:.1f} °C" if t is not None else "-")
                else:
                    p = hw.power(key)
                    val.set_label(f"{p:.2f} W" if p is not None else "-")

        mem, g = hw.memory(), hw.gpu()
        self.hist["mem"].append(mem[2])
        self.hist["bat"].append(b["pct"])
        self.m_mem.set(f"{mem[2]:.0f}%", f"{mem[0]:.1f} of {mem[1]:.0f} GB used")
        self.m_bat.set(f"{b['pct']:.0f}%", status)
        if g:
            parts = [f"{g['busy']:.0f}% load"]
            if g["vram_total"]:
                parts.append(f"{g['vram_used']:.1f}/{g['vram_total']:.0f} GB")
            self.m_gpu.set(f"{gpu:.0f}°C" if gpu else "-", " · ".join(parts))
        if cpu:
            self.win_title.set_subtitle(f"CPU {cpu:.0f}°C · fans {avg_rpm:.0f} rpm · battery {b['pct']:.0f}%")
        if fans and cpu:
            f0 = fans[0]
            span = max(f0["max"] - f0["min"], 1)
            self.chart.set_live(cpu, min(max((f0["rpm"] - f0["min"]) / span, 0), 1))
        self._n = getattr(self, "_n", 0) + 1
        if self.stack.get_visible_child_name() == "activity" and self._n % 2 == 0:
            self.activity.refresh()
        now = GLib.get_monotonic_time() / 1e6
        if cpu and cpu >= 95 and now - getattr(self, "_hot_at", -999) > 120:
            self._hot_at = now
            self.toast(f"CPU is very hot ({cpu:.0f} °C). Try Max cooling mode.")
        return True


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id="org.macbookcc.ControlCenter",
                         flags=Gio.ApplicationFlags.NON_UNIQUE if os.environ.get("MBCC_SHOT")
                         else Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<primary>q"])
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = self.props.active_window or Window(self)
        win.present()
        shot = os.environ.get("MBCC_SHOT")  # developer aid: save a PNG per page, then quit
        if shot:
            GLib.timeout_add(2500, self._shots, win, shot, [p[0] for p in PAGES])

    def _shots(self, win, outdir, pages):
        if not pages:
            self.quit()
            return False
        name = pages.pop(0)
        win.stack.set_visible_child_name(name)
        if name == "activity":
            win.activity.refresh()
            GLib.timeout_add(400, lambda: (win.activity.refresh(), False)[1])
        state = {"tries": 0}
        GLib.timeout_add(600, self._save, win, os.path.join(outdir, f"{name}.png"), state, outdir, pages)
        return False

    def _save(self, win, path, state, outdir, pages):
        paintable = Gtk.WidgetPaintable.new(win)
        snap = Gtk.Snapshot()
        paintable.snapshot(snap, win.get_width(), win.get_height())
        node = snap.to_node()
        if node is None and state["tries"] < 15:  # window not drawn yet: retry shortly
            state["tries"] += 1
            return True
        if node is not None:
            win.get_native().get_renderer().render_texture(node, None).save_to_png(path)
        GLib.idle_add(self._shots, win, outdir, pages)
        return False


if __name__ == "__main__":
    if "--version" in sys.argv:
        print(f"macbook-control-center {VERSION}")
        sys.exit(0)
    sys.exit(App().run(sys.argv))
