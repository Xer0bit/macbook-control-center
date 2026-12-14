"""Self-update from GitHub Releases for MacBook Control Center.

Pure standard library (no GTK), so it can be unit-tested.

Flow: ask the GitHub API for the latest release -> download the release tarball and
SHA256SUMS over HTTPS -> verify the checksum -> unpack safely -> sanity-check the new
code compiles -> swap it into the install folder (keeping the old one for rollback).
Only user-owned files are touched. The root helper is never updated automatically.
"""
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
import urllib.request

REPO = "Xer0bit/macbook-control-center"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
USER_AGENT = "macbook-control-center-updater"
CHECK_INTERVAL = 12 * 3600  # seconds between automatic checks
REQUIRED_FILES = ("app.py", "features.py", "updater.py", "VERSION")
MAX_DOWNLOAD = 20 * 1024 * 1024  # a release is a few hundred KB; refuse anything huge


class UpdateError(Exception):
    pass


# --------------------------------------------------------------------------- versions
def parse_version(text):
    """'v1.2.3' or '1.2.3' -> (1, 2, 3). Raises ValueError on anything else."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not m:
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(x) for x in m.groups())


def current_version(app_dir):
    try:
        with open(os.path.join(app_dir, "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return "0.0.0"


def is_dev_checkout(app_dir):
    """A git checkout is a developer's copy: never overwrite it."""
    return os.path.exists(os.path.join(app_dir, ".git"))


# --------------------------------------------------------------------------- settings
def settings_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "macbook-control-center", "settings.json")


def load_settings():
    try:
        with open(settings_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    path = settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def auto_check_due(settings, now=None):
    if not settings.get("auto_check", True):
        return False
    return (now or time.time()) - float(settings.get("last_check", 0)) >= CHECK_INTERVAL


# --------------------------------------------------------------------------- network
def _get(url, limit=MAX_DOWNLOAD, accept=None):
    if not url.startswith("https://"):
        raise UpdateError("refusing a non-HTTPS URL")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept or "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read(limit + 1)
    except OSError as e:
        raise UpdateError(f"network error: {e}") from e
    if len(data) > limit:
        raise UpdateError("download is unexpectedly large")
    return data


def pick_assets(release, version):
    """Return (tarball_url, sums_url) from a GitHub release JSON, or raise."""
    tar_name = f"macbook-control-center-{version}.tar.gz"
    urls = {a.get("name"): a.get("browser_download_url", "") for a in release.get("assets", [])}
    tar_url, sums_url = urls.get(tar_name), urls.get("SHA256SUMS")
    if not tar_url or not sums_url:
        raise UpdateError("release is missing its tarball or SHA256SUMS")
    for u in (tar_url, sums_url):
        if not u.startswith(DOWNLOAD_PREFIX):
            raise UpdateError("release asset is not hosted on this repository")
    return tar_name, tar_url, sums_url


def check_latest(app_dir):
    """Return {'version', 'notes', 'tag'} if a newer release exists, else None."""
    release = json.loads(_get(API_LATEST, limit=2 * 1024 * 1024,
                              accept="application/vnd.github+json"))
    try:
        latest = parse_version(release.get("tag_name", ""))
    except ValueError as e:
        raise UpdateError(str(e)) from e
    if latest <= parse_version(current_version(app_dir)):
        return None
    version = ".".join(map(str, latest))
    pick_assets(release, version)  # fail early if the release is incomplete
    return {"version": version, "tag": release["tag_name"], "notes": release.get("body") or "",
            "release": release}


# --------------------------------------------------------------------------- verify + install
def expected_hash(sums_text, filename):
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == filename and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    raise UpdateError(f"no checksum listed for {filename}")


def verify_checksum(data, sums_text, filename):
    if hashlib.sha256(data).hexdigest() != expected_hash(sums_text, filename):
        raise UpdateError("checksum mismatch: the download is corrupted or has been tampered with")


def safe_extract(tar_path, dest, expected_top):
    """Unpack into dest, refusing links, devices and paths that escape it."""
    with tarfile.open(tar_path, "r:gz") as tar:
        for m in tar.getmembers():
            name = os.path.normpath(m.name)
            if name.startswith(("..", "/")) or not (name == expected_top or name.startswith(expected_top + os.sep)):
                raise UpdateError(f"unexpected path in archive: {m.name}")
            if not (m.isfile() or m.isdir()):
                raise UpdateError(f"unexpected entry type in archive: {m.name}")
        tar.extractall(dest, filter="data")
    return os.path.join(dest, expected_top)


def validate_tree(root, version):
    for f in REQUIRED_FILES:
        if not os.path.isfile(os.path.join(root, f)):
            raise UpdateError(f"update is missing {f}")
    if current_version(root) != version:
        raise UpdateError("update's VERSION does not match its release tag")
    for f in ("app.py", "features.py", "updater.py"):
        with open(os.path.join(root, f), "rb") as fh:
            try:
                compile(fh.read(), f, "exec")
            except SyntaxError as e:
                raise UpdateError(f"update has a syntax error in {f}: {e}") from e


def swap_in(new_root, app_dir):
    """Replace app_dir with new_root; keep the previous copy as app_dir.old for rollback."""
    old = app_dir + ".old"
    staged = app_dir + ".new"
    shutil.rmtree(staged, ignore_errors=True)
    shutil.copytree(new_root, staged)
    shutil.rmtree(old, ignore_errors=True)
    os.rename(app_dir, old)
    try:
        os.rename(staged, app_dir)
    except OSError:
        os.rename(old, app_dir)  # roll back
        raise


def refresh_desktop_files(app_dir):
    """Copy the icon and menu entry from the new release, if present (user-level files only)."""
    share = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    pk = os.path.join(app_dir, "packaging")
    icon = os.path.join(pk, "org.macbookcc.ControlCenter.svg")
    entry = os.path.join(pk, "org.macbookcc.ControlCenter.desktop")
    if os.path.isfile(icon):
        d = os.path.join(share, "icons", "hicolor", "scalable", "apps")
        os.makedirs(d, exist_ok=True)
        shutil.copy2(icon, d)
    if os.path.isfile(entry):
        d = os.path.join(share, "applications")
        os.makedirs(d, exist_ok=True)
        launcher = os.path.join(os.path.expanduser("~"), ".local", "bin", "macbook-control-center")
        with open(entry) as f:
            text = re.sub(r"(?m)^Exec=.*$", f"Exec={launcher}", f.read())
        with open(os.path.join(d, os.path.basename(entry)), "w") as f:
            f.write(text)


def install_update(info, app_dir, progress=lambda text: None):
    """Download, verify and install the release described by check_latest()."""
    if is_dev_checkout(app_dir):
        raise UpdateError("this is a development checkout; update it with git pull")
    version = info["version"]
    tar_name, tar_url, sums_url = pick_assets(info["release"], version)
    progress("Downloading")
    tarball = _get(tar_url)
    sums = _get(sums_url, limit=64 * 1024).decode("utf-8", "replace")
    progress("Verifying")
    verify_checksum(tarball, sums, tar_name)
    with tempfile.TemporaryDirectory(prefix="mbcc-update-") as tmp:
        tar_path = os.path.join(tmp, tar_name)
        with open(tar_path, "wb") as f:
            f.write(tarball)
        progress("Unpacking")
        root = safe_extract(tar_path, os.path.join(tmp, "x"), f"macbook-control-center-{version}")
        validate_tree(root, version)
        progress("Installing")
        swap_in(root, app_dir)
    refresh_desktop_files(app_dir)
    return version
