"""The root helper must reject anything outside its narrow, validated actions."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import tempfile
import unittest

HELPER = os.path.join(os.path.dirname(__file__), "..", "helper", "macbook-cc-helper")


def load():
    loader = importlib.machinery.SourceFileLoader("helper_under_test", HELPER)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def read_file(path):
    with open(path) as f:
        return f.read()


def write_file(path, text):
    with open(path, "w") as f:
        f.write(text)


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.h = load()
        self.tmp = tempfile.mkdtemp()
        self.h.T2CONF = os.path.join(self.tmp, "t2fand.conf")
        self.h.SAVED = os.path.join(self.tmp, "saved.conf")
        self.h.BATTERY = os.path.join(self.tmp, "threshold")
        self.h.TURBO = os.path.join(self.tmp, "no_turbo")
        self.h.fan_count = lambda: 2
        self.restarts = []
        self.h.subprocess.run = lambda cmd, **kw: (
            self.restarts.append(cmd), type("R", (), {"returncode": 0})())[1]

    def rejects(self, fn, args):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                fn(args)

    def good_fans(self):
        return ["60", "90", "exponential", "false"] * 2

    def test_fans_writes_config_and_restarts_daemon(self):
        self.h.cmd_fans(self.good_fans())
        text = read_file(self.h.T2CONF)
        self.assertIn("[Fan1]", text)
        self.assertIn("[Fan2]", text)
        self.assertIn("speed_curve=exponential", text)
        self.assertEqual(self.restarts, [["/usr/bin/systemctl", "restart", "t2fanrd"]])

    def test_fans_backs_up_original_once(self):
        write_file(self.h.T2CONF, "[Fan1]\nlow_temp=1\n")
        self.h.cmd_fans(self.good_fans())
        self.h.cmd_fans(self.good_fans())
        self.assertEqual(read_file(self.h.T2CONF + ".bak"), "[Fan1]\nlow_temp=1\n")

    def test_fans_rejects_bad_input(self):
        cases = [
            ["60", "90", "linear", "false"],                       # wrong fan count
            ["60", "90", "evil", "false"] * 2,                     # unknown curve
            ["10", "90", "linear", "false"] * 2,                   # low too small
            ["60", "62", "linear", "false"] * 2,                   # gap under 5
            ["60", "90", "linear", "yes"] * 2,                     # not true/false
            ["6a", "90", "linear", "false"] * 2,                   # not a number
            ["60;rm -rf /", "90", "linear", "false"] * 2,          # injection attempt
            ["60", "101", "linear", "false"] * 2,                  # high too large
        ]
        for args in cases:
            with self.subTest(args=args):
                self.rejects(self.h.cmd_fans, args)
        self.assertFalse(os.path.exists(self.h.T2CONF))

    def test_charge_limit(self):
        self.h.cmd_charge(["80"])
        self.assertEqual(read_file(self.h.BATTERY).strip(), "80")
        self.h.cmd_charge(["0"])
        self.assertEqual(read_file(self.h.BATTERY).strip(), "0")
        for bad in (["49"], ["101"], ["x"], ["-5"], []):
            with self.subTest(bad=bad):
                self.rejects(self.h.cmd_charge, bad)

    def test_turbo(self):
        self.h.cmd_turbo(["off"])
        self.assertEqual(read_file(self.h.TURBO).strip(), "1")
        self.h.cmd_turbo(["on"])
        self.assertEqual(read_file(self.h.TURBO).strip(), "0")
        self.rejects(self.h.cmd_turbo, ["maybe"])

    def test_settings_are_saved_and_restored(self):
        self.h.cmd_turbo(["off"])
        self.h.cmd_charge(["80"])
        os.remove(self.h.TURBO)
        os.remove(self.h.BATTERY)
        self.h.cmd_restore([])
        self.assertEqual(read_file(self.h.TURBO).strip(), "1")
        self.assertEqual(read_file(self.h.BATTERY).strip(), "80")

    def test_restore_ignores_garbage_in_saved_file(self):
        write_file(self.h.SAVED, "turbo=banana\ncharge_limit=9999\nevil=1\n")
        self.h.cmd_restore([])  # must not raise
        self.assertFalse(os.path.exists(self.h.TURBO))

    def test_version_command_needs_no_root(self):
        self.assertTrue(self.h.VERSION.isdigit())


if __name__ == "__main__":
    unittest.main()
