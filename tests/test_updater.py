"""The updater replaces code that runs as the user, so its checks must hold."""
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import updater  # noqa: E402

GOOD_FILES = {
    "app.py": b"print('app')\n", "features.py": b"x = 1\n", "updater.py": b"y = 2\n",
    "VERSION": b"1.2.3\n",
}


def read_file(path):
    with open(path) as f:
        return f.read()


def write_file(path, text):
    with open(path, "w") as f:
        f.write(text)


def make_tarball(path, top="macbook-control-center-1.2.3", files=None, extra=None):
    files = GOOD_FILES if files is None else files
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info, data in (extra or []):
            tar.addfile(info, io.BytesIO(data) if data is not None else None)


class VersionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(updater.parse_version("v1.2.3"), (1, 2, 3))
        self.assertEqual(updater.parse_version("10.0.1"), (10, 0, 1))
        for bad in ("1.2", "v1.2.3-beta", "latest", "", "1.2.3.4", "../1.2.3"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                updater.parse_version(bad)

    def test_numeric_not_string_comparison(self):
        self.assertGreater(updater.parse_version("1.10.0"), updater.parse_version("1.9.0"))

    def test_auto_check_schedule(self):
        self.assertTrue(updater.auto_check_due({}, now=1_000_000))
        self.assertFalse(updater.auto_check_due({"last_check": 999_000}, now=1_000_000))
        self.assertTrue(updater.auto_check_due({"last_check": 0}, now=1_000_000))
        self.assertFalse(updater.auto_check_due({"auto_check": False}, now=1_000_000))


class AssetTests(unittest.TestCase):
    PREFIX = updater.DOWNLOAD_PREFIX

    def release(self, tar_url=None, sums_url=None):
        return {"assets": [
            {"name": "macbook-control-center-1.2.3.tar.gz",
             "browser_download_url": tar_url or self.PREFIX + "v1.2.3/macbook-control-center-1.2.3.tar.gz"},
            {"name": "SHA256SUMS", "browser_download_url": sums_url or self.PREFIX + "v1.2.3/SHA256SUMS"},
        ]}

    def test_accepts_assets_from_this_repo(self):
        name, tar_url, sums_url = updater.pick_assets(self.release(), "1.2.3")
        self.assertEqual(name, "macbook-control-center-1.2.3.tar.gz")

    def test_rejects_assets_hosted_elsewhere(self):
        with self.assertRaises(updater.UpdateError):
            updater.pick_assets(self.release(tar_url="https://evil.example/x.tar.gz"), "1.2.3")

    def test_rejects_incomplete_release(self):
        with self.assertRaises(updater.UpdateError):
            updater.pick_assets({"assets": []}, "1.2.3")

    def test_refuses_plain_http(self):
        with self.assertRaises(updater.UpdateError):
            updater._get("http://example.com/x")


class ChecksumTests(unittest.TestCase):
    def test_good_and_bad(self):
        data = b"hello"
        digest = hashlib.sha256(data).hexdigest()
        sums = f"{digest}  pkg.tar.gz\n"
        updater.verify_checksum(data, sums, "pkg.tar.gz")
        with self.assertRaises(updater.UpdateError):
            updater.verify_checksum(b"tampered", sums, "pkg.tar.gz")

    def test_missing_or_malformed_entry(self):
        with self.assertRaises(updater.UpdateError):
            updater.verify_checksum(b"x", "deadbeef  other.tar.gz\n", "pkg.tar.gz")
        with self.assertRaises(updater.UpdateError):
            updater.verify_checksum(b"x", "nothex  pkg.tar.gz\n", "pkg.tar.gz")


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.tar = os.path.join(self.tmp, "a.tar.gz")

    def test_good_archive(self):
        make_tarball(self.tar)
        root = updater.safe_extract(self.tar, os.path.join(self.tmp, "x"), "macbook-control-center-1.2.3")
        updater.validate_tree(root, "1.2.3")

    def test_rejects_path_traversal(self):
        make_tarball(self.tar, files={"../../escape.txt": b"x", **GOOD_FILES})
        with self.assertRaises(updater.UpdateError):
            updater.safe_extract(self.tar, os.path.join(self.tmp, "x"), "macbook-control-center-1.2.3")

    def test_rejects_wrong_top_directory(self):
        make_tarball(self.tar, top="something-else")
        with self.assertRaises(updater.UpdateError):
            updater.safe_extract(self.tar, os.path.join(self.tmp, "x"), "macbook-control-center-1.2.3")

    def test_rejects_symlinks(self):
        link = tarfile.TarInfo("macbook-control-center-1.2.3/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        make_tarball(self.tar, extra=[(link, None)])
        with self.assertRaises(updater.UpdateError):
            updater.safe_extract(self.tar, os.path.join(self.tmp, "x"), "macbook-control-center-1.2.3")

    def test_rejects_missing_files_version_mismatch_and_syntax_errors(self):
        for label, files in (
            ("missing file", {k: v for k, v in GOOD_FILES.items() if k != "features.py"}),
            ("wrong version", {**GOOD_FILES, "VERSION": b"9.9.9\n"}),
            ("syntax error", {**GOOD_FILES, "app.py": b"def broken(:\n"}),
        ):
            with self.subTest(label):
                make_tarball(self.tar, files=files)
                root = updater.safe_extract(self.tar, os.path.join(self.tmp, label.replace(" ", "")),
                                            "macbook-control-center-1.2.3")
                with self.assertRaises(updater.UpdateError):
                    updater.validate_tree(root, "1.2.3")


class SwapTests(unittest.TestCase):
    def test_swap_keeps_previous_copy_for_rollback(self):
        tmp = tempfile.mkdtemp()
        app, new = os.path.join(tmp, "app"), os.path.join(tmp, "new")
        os.makedirs(app)
        os.makedirs(new)
        write_file(os.path.join(app, "VERSION"), "1.0.0\n")
        write_file(os.path.join(new, "VERSION"), "1.2.3\n")
        updater.swap_in(new, app)
        self.assertEqual(updater.current_version(app), "1.2.3")
        self.assertEqual(updater.current_version(app + ".old"), "1.0.0")

    def test_development_checkout_is_never_overwritten(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, ".git"))
        self.assertTrue(updater.is_dev_checkout(tmp))
        with self.assertRaises(updater.UpdateError):
            updater.install_update({"version": "9.9.9", "release": {}}, tmp)


if __name__ == "__main__":
    unittest.main()
