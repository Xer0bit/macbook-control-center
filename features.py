"""Extra pages and widgets for MacBook Control Center."""
import os
import signal
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402


# --------------------------------------------------------------------------- fan curve chart
class CurveChart(Gtk.DrawingArea):
    """Fan speed (% of range) against temperature, with a live marker."""

    SHAPES = {"linear": lambda x: x,
              "exponential": lambda x: x * x,
              "logarithmic": lambda x: 1 - (1 - x) ** 2}
    TMIN, TMAX = 30, 100

    def __init__(self):
        super().__init__()
        self.set_content_height(200)
        self.set_hexpand(True)
        self.low, self.high, self.curve, self.full = 55, 75, "linear", False
        self.temp = self.pct = None
        self.set_draw_func(self._draw)

    def set_curve(self, low, high, curve, full):
        self.low, self.high, self.curve, self.full = low, high, curve, full
        self.queue_draw()

    def set_live(self, temp, pct):
        self.temp, self.pct = temp, pct
        self.queue_draw()

    def level(self, t):
        if self.full or t >= self.high:
            return 1.0
        if t <= self.low:
            return 0.0
        x = (t - self.low) / max(1, self.high - self.low)
        return self.SHAPES.get(self.curve, self.SHAPES["linear"])(x)

    def _draw(self, _area, cr, w, h):
        c = self.get_color()
        left, right, top, bottom = 46, 16, 12, 30
        pw, ph = w - left - right, h - top - bottom

        def X(t):
            return left + (t - self.TMIN) / (self.TMAX - self.TMIN) * pw

        def Y(p):
            return top + (1 - p) * ph

        cr.set_font_size(11)
        cr.set_line_width(1)
        for p in (0, .25, .5, .75, 1):  # horizontal grid + % labels
            cr.set_source_rgba(c.red, c.green, c.blue, 0.12)
            cr.move_to(left, Y(p))
            cr.line_to(w - right, Y(p))
            cr.stroke()
            cr.set_source_rgba(c.red, c.green, c.blue, 0.6)
            cr.move_to(8, Y(p) + 4)
            cr.show_text(f"{int(p * 100)}%")
        for t in range(self.TMIN, self.TMAX + 1, 10):  # temperature labels
            cr.set_source_rgba(c.red, c.green, c.blue, 0.6)
            cr.move_to(X(t) - 10, h - 10)
            cr.show_text(f"{t}°")

        pts = [(X(t), Y(self.level(t))) for t in range(self.TMIN, self.TMAX + 1)]
        cr.move_to(*pts[0])
        for p in pts[1:]:
            cr.line_to(*p)
        cr.set_line_width(2.5)
        cr.set_source_rgba(0.42, 0.66, 1.0, 1)
        cr.stroke_preserve()
        cr.line_to(X(self.TMAX), Y(0))
        cr.line_to(X(self.TMIN), Y(0))
        cr.close_path()
        cr.set_source_rgba(0.42, 0.66, 1.0, 0.16)
        cr.fill()

        if self.temp is not None:  # live temperature marker
            x = X(min(max(self.temp, self.TMIN), self.TMAX))
            cr.set_source_rgba(1.0, 0.55, 0.2, 0.9)
            cr.set_line_width(1.5)
            cr.set_dash([4, 4])
            cr.move_to(x, top)
            cr.line_to(x, h - bottom)
            cr.stroke()
            cr.set_dash([])
            cr.arc(x, Y(self.level(self.temp)), 5, 0, 6.2832)
            cr.fill()
            cr.set_source_rgba(1.0, 0.55, 0.2, 1)
            cr.move_to(min(x + 8, w - 90), top + 12)
            cr.show_text(f"CPU {self.temp:.0f}°C")


# --------------------------------------------------------------------------- activity (busiest apps)
# Processes whose termination would end or break the desktop session.
PROTECTED = ("gnome-shell", "gnome-session", "gsd-", "gdm", "mutter", "systemd", "(sd-pam)",
             "dbus", "pipewire", "wireplumber", "Xwayland", "xdg-", "ibus", "at-spi", "gvfs",
             "polkit", "gnome-keyring", "kwin", "Xorg", "login")


class Activity:
    ROWS = 12

    def __init__(self, toast):
        self.toast = toast
        self.clk = os.sysconf("SC_CLK_TCK")
        self.page_size = os.sysconf("SC_PAGE_SIZE")
        self.uid = os.getuid()
        self.prev, self.prev_t = {}, time.monotonic()
        self.current = []
        self.page = Adw.PreferencesPage()
        self.group = Adw.PreferencesGroup(
            title="Busiest apps",
            description="Apps using the most CPU right now. Quit the ones heating your Mac.")
        self.page.add(self.group)
        self.rows = []
        for i in range(self.ROWS):
            row = Adw.ActionRow(visible=False)
            use = Gtk.Label(xalign=1)
            use.add_css_class("numeric")
            btn = Gtk.Button(label="Quit", valign=Gtk.Align.CENTER)
            btn.add_css_class("destructive-action")
            btn.connect("clicked", self._quit, i)
            row.add_suffix(use)
            row.add_suffix(btn)
            self.group.add(row)
            self.rows.append((row, use, btn))

    def _read(self):
        now, procs = time.monotonic(), {}
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat") as f:
                    data = f.read()
                uid = os.stat(f"/proc/{name}").st_uid
            except OSError:
                continue
            i, j = data.find("("), data.rfind(")")
            comm, rest = data[i + 1:j], data[j + 2:].split()
            ticks = int(rest[11]) + int(rest[12])
            procs[int(name)] = (comm, uid, ticks, int(rest[21]) * self.page_size)
        dt = max(now - self.prev_t, 0.001)
        agg = {}
        for pid, (comm, uid, ticks, rss) in procs.items():
            before = self.prev.get(pid)
            cpu = 100 * (ticks - before) / self.clk / dt if before is not None else 0.0
            a = agg.setdefault((comm, uid), {"name": comm, "uid": uid, "cpu": 0.0, "rss": 0, "pids": []})
            a["cpu"] += max(cpu, 0.0)
            a["rss"] += rss
            a["pids"].append(pid)
        self.prev = {pid: v[2] for pid, v in procs.items()}
        self.prev_t = now
        return sorted(agg.values(), key=lambda a: (a["cpu"], a["rss"]), reverse=True)

    def refresh(self):
        self.current = self._read()[:self.ROWS]
        for (row, use, btn), a in zip(self.rows, self.current + [None] * self.ROWS):
            if a is None:
                row.set_visible(False)
                continue
            row.set_visible(True)
            n = len(a["pids"])
            row.set_title(a["name"] + (f"  ×{n}" if n > 1 else ""))
            row.set_subtitle(f"{a['rss'] / 1048576:.0f} MB memory")
            use.set_label(f"{a['cpu']:.1f}% CPU")
            protected = a["name"].startswith(PROTECTED) or os.getpid() in a["pids"]
            btn.set_sensitive(a["uid"] == self.uid and not protected)
            btn.set_tooltip_text("Needed by the system" if protected else "")

    def _quit(self, btn, i):
        if i >= len(self.current):
            return
        a = self.current[i]
        n = len(a["pids"])
        dlg = Adw.AlertDialog(
            heading=f"Quit {a['name']}?",
            body="Any unsaved work in it may be lost." + (f" This closes all {n} of its processes." if n > 1 else ""))
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("quit", "Quit")
        dlg.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")
        dlg.connect("response", lambda _d, r: self._terminate(a) if r == "quit" else None)
        dlg.present(btn.get_root())

    def _terminate(self, a):
        sent = 0
        for pid in a["pids"]:
            try:
                os.kill(pid, signal.SIGTERM)
                sent += 1
            except OSError:
                pass
        self.toast(f"Asked {a['name']} to quit" if sent else f"Could not quit {a['name']}")


# --------------------------------------------------------------------------- system / input settings
def _settings(schema):
    src = Gio.SettingsSchemaSource.get_default()
    return Gio.Settings.new(schema) if src and src.lookup(schema, True) else None


def _switch(group, title, settings, key, subtitle=None):
    row = Adw.SwitchRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    settings.bind(key, row, "active", Gio.SettingsBindFlags.DEFAULT)
    group.add(row)
    return row


def _slider(group, title, settings, key, lo, hi, step, digits=0, subtitle=None):
    row = Adw.ActionRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
    scale.set_size_request(260, -1)
    scale.set_valign(Gtk.Align.CENTER)
    scale.set_draw_value(True)
    scale.set_digits(digits)
    scale.set_value_pos(Gtk.PositionType.RIGHT)
    settings.bind(key, scale.get_adjustment(), "value", Gio.SettingsBindFlags.DEFAULT)
    row.add_suffix(scale)
    group.add(row)
    return row


def build_system_page():
    page = Adw.PreferencesPage()

    iface = _settings("org.gnome.desktop.interface")
    g = Adw.PreferencesGroup(title="Appearance")
    if iface:
        dark = Adw.SwitchRow(title="Dark style")
        dark.set_active(iface.get_string("color-scheme") == "prefer-dark")
        dark.connect("notify::active", lambda r, _p: iface.set_string(
            "color-scheme", "prefer-dark" if r.get_active() else "default"))
        g.add(dark)
        _switch(g, "Show battery percentage", iface, "show-battery-percentage")
    night = _settings("org.gnome.settings-daemon.plugins.color")
    if night:
        _switch(g, "Night Light", night, "night-light-enabled",
                "Warms the screen colours in the evening to be easier on the eyes")
        _slider(g, "Warmth (Kelvin)", night, "night-light-temperature", 1700, 4700, 100,
                subtitle="Lower is warmer")
    page.add(g)

    tp = _settings("org.gnome.desktop.peripherals.touchpad")
    if tp:
        g = Adw.PreferencesGroup(title="Trackpad")
        _switch(g, "Tap to click", tp, "tap-to-click")
        _switch(g, "Natural scrolling", tp, "natural-scroll", "Content moves with your fingers, like macOS")
        _slider(g, "Pointer speed", tp, "speed", -1, 1, 0.05, digits=2)
        page.add(g)

    pw = _settings("org.gnome.settings-daemon.plugins.power")
    if pw:
        g = Adw.PreferencesGroup(title="Power saving")
        _switch(g, "Dim screen when idle", pw, "idle-dim")
        page.add(g)
    return page
