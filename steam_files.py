"""Steam install discovery and shortcuts.vdf handling."""

import os
import re
import struct
import sys
import tempfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import psutil
import vdf


class SteamError(Exception):
    pass


STEAM_ID_BASE = 76561197960265728
STEAM_PROCESSES = {"steam", "steam.exe", "steam_osx", "steam.sh", "bin_steam.sh"}
BACKUP_NAME = re.compile(r"shortcuts\.vdf\.\d{8}T\d{12}Z\.bak")


def steam_directories():
    home = Path.home()
    if sys.platform == "win32":
        import winreg

        for hive, subkey, value in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    yield Path(winreg.QueryValueEx(key, value)[0])
            except OSError:
                continue
        for variable in ("ProgramFiles(x86)", "ProgramFiles"):
            if location := os.environ.get(variable):
                yield Path(location) / "Steam"
    elif sys.platform == "darwin":
        yield home / "Library/Application Support/Steam"
    else:
        data_home = Path(os.getenv("XDG_DATA_HOME") or home / ".local/share")
        yield home / ".steam/root"
        yield home / ".steam/steam"
        yield home / ".steam/debian-installation"
        yield home / ".steam"
        flatpak = home / ".var/app/com.valvesoftware.Steam"
        for directory in (data_home, home / ".local/share", flatpak / ".local/share", flatpak / "data"):
            yield directory / "Steam"
            yield directory / "steam"
        yield flatpak / ".steam/root"
        yield flatpak / ".steam/steam"
        yield home / "snap/steam/common/.local/share/Steam"


def user_folder_id(user):
    if not user.isascii() or not user.isdecimal() or len(user) > 17:
        raise SteamError("--user must be a numeric Steam userdata ID or SteamID64.")
    number = int(user)
    if number >= STEAM_ID_BASE:
        number -= STEAM_ID_BASE
    if number > 0xFFFFFFFF:
        raise SteamError("--user must be a numeric Steam userdata ID or SteamID64.")
    return str(number)


def find_steam(override=None, user=None, restore=False):
    candidates = [Path(override).expanduser()] if override else steam_directories()
    roots = list(dict.fromkeys(path.resolve() for path in candidates if (path / "userdata").is_dir()))
    if not roots:
        raise SteamError("Steam userdata was not found. Pass --steam-dir with the folder containing userdata.")

    for root in roots:
        profiles = shortcut_profiles(root)
        if restore:
            profiles = backup_profiles(root) | profiles
        if user in profiles or (user is None and profiles):
            return root
    return roots[0]


def shortcut_profiles(root):
    return {
        path.parent.parent.name: path
        for path in (root / "userdata").glob("*/config/shortcuts.vdf")
        if path.parent.parent.name.isascii() and path.parent.parent.name.isdecimal() and path.is_file()
    }


def latest_backup(config):
    return max(
        (path for path in config.glob("shortcuts.vdf.*.bak") if BACKUP_NAME.fullmatch(path.name) and path.is_file()),
        default=None,
    )


def backup_profiles(root):
    return {
        config.parent.name: backup
        for config in (root / "userdata").glob("*/config")
        if config.parent.name.isascii() and config.parent.name.isdecimal() and (backup := latest_backup(config))
    }


def find_shortcuts(root, user=None, restore=False):
    profiles = shortcut_profiles(root)
    if restore:
        profiles = backup_profiles(root) | profiles
    if user is None and profiles:
        # loginusers.vdf uses SteamID64. Fall back to the most recently written file.
        try:
            with (root / "config/loginusers.vdf").open(encoding="utf-8-sig") as stream:
                accounts = vdf.load(stream).get("users", {})
            for steam_id, account in accounts.items():
                candidate = user_folder_id(steam_id)
                if candidate in profiles and account.get("MostRecent") == "1":
                    user = candidate
                    break
        except (OSError, SyntaxError, ValueError, AttributeError, SteamError):
            pass
        if user is None:
            user = max(profiles, key=lambda item: (profiles[item].stat().st_mtime_ns, item))
    if user not in profiles:
        target = f" for Steam user {user}" if user is not None else ""
        if restore:
            raise SteamError(f"No shortcuts.vdf backup found{target} in {root / 'userdata'}.")
        raise SteamError(f"No shortcuts.vdf found{target} in {root / 'userdata'}.")
    return profiles[user].with_name("shortcuts.vdf")


def require_steam_closed():
    for process in psutil.process_iter(["name", "status"], ad_value=None):
        name = process.info["name"] or ""
        if name.casefold() in STEAM_PROCESSES and process.info["status"] != psutil.STATUS_ZOMBIE:
            raise SteamError("Steam is running. Fully exit Steam (including the tray or menu bar) and retry.")


@contextmanager
def profile_write_lock(config):
    # Keep the lock file in place so concurrent writers always lock the same file.
    # Closing the file also releases the OS lock if a run exits unexpectedly.
    with (config / ".steam-artwork.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise SteamError(f"Could not lock the profile for writing: {exc}") from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SteamError("Another artwork operation is already writing to this Steam profile.") from None
            yield


def app_id(exe, appname, stored=None):
    if stored is None:
        return zlib.crc32((exe + appname).encode("utf-8")) | 0x80000000
    return int(stored) & 0xFFFFFFFF


@dataclass
class Shortcut:
    name: str
    appid: int
    entry: dict
    icon_key: str

    @property
    def icon(self):
        return self.entry.get(self.icon_key, "")

    def set_icon(self, path):
        self.entry[self.icon_key] = str(path)


def parse_shortcuts(data, path):
    try:
        document = vdf.binary_loads(data)
        if not isinstance(document.get("shortcuts"), dict):
            raise ValueError("Missing shortcuts section")
        games = []
        for index, entry in document["shortcuts"].items():
            if not index.isdecimal():
                continue
            fields = {key.casefold(): key for key in entry}
            name = entry[fields["appname"]]
            exe = entry.get(fields.get("exe"), "")
            stored = entry.get(fields.get("appid"))
            if not isinstance(name, str) or not name.strip() or not isinstance(exe, str):
                raise ValueError("Invalid shortcut name or executable")
            games.append(Shortcut(name, app_id(exe, name, stored), entry, fields.get("icon", "icon")))
    except (SyntaxError, struct.error, KeyError, TypeError, ValueError) as exc:
        raise SteamError(f"Invalid binary Steam shortcuts file: {path}") from exc
    return document, games


def atomic_write(path, data):
    """Flush a temporary file next to its destination before replacing it."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_file():
            temp_path.chmod(path.stat().st_mode & 0o777)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def backup_shortcuts(path, data, suffix="bak"):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(f"{path.name}.{stamp}.{suffix}")
    atomic_write(backup, data)
    return backup


def save_shortcuts(path, original, document):
    updated = vdf.binary_dumps(document)
    require_steam_closed()
    if path.read_bytes() != original:
        raise SteamError("shortcuts.vdf changed during this run. Run apply again to update the icon paths.")
    if updated == original:
        return None
    backup = backup_shortcuts(path, original)
    require_steam_closed()
    if path.read_bytes() != original:
        raise SteamError("shortcuts.vdf changed during this run. Run apply again to update the icon paths.")
    atomic_write(path, updated)
    return backup


def restore_shortcuts(path):
    require_steam_closed()
    backup = latest_backup(path.parent)
    if backup is None:
        raise SteamError(f"No shortcuts.vdf backup found in {path.parent}.")
    data = backup.read_bytes()
    parse_shortcuts(data, backup)
    if path.is_file():
        original = path.read_bytes()
        if original == data:
            return backup
        backup_shortcuts(path, original, suffix="pre-restore.bak")
        require_steam_closed()
        if path.read_bytes() != original:
            raise SteamError("shortcuts.vdf changed during this run. Run restore again.")
    atomic_write(path, data)
    return backup
