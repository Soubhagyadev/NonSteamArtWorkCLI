import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
import vdf

import steam_artwork
import steam_files
from steam_files import app_id, find_shortcuts, find_steam, latest_backup, parse_shortcuts
from steamgriddb import SteamGridDB, artwork_filename, match_candidates


APP_ID = 4294967295
KEY = "fake-key-for-testing"
PNG = b"\x89PNG\r\n\x1a\nmock PNG image"
JPEG = b"\xff\xd8\xffmock JPEG image"
API = SteamGridDB.BASE_URL
CDN = "https://cdn.example.test"


def api_response(*rows, **metadata):
    return mock_response(body={"success": True, "data": list(rows), **metadata})


def mock_response(status=200, body=None, payload=b"", headers=None):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = payload
    response._content_consumed = True
    if body is not None:
        response._content = json.dumps(body).encode()
    return response


class SteamArtworkTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp / "Steam"
        self.config = self.root / "userdata/123/config"
        self.config.mkdir(parents=True)
        self.shortcuts = self.config / "shortcuts.vdf"
        self.grid = self.config / "grid"
        self.document = {
            "shortcuts": {
                "0": {"appid": -1, "AppName": "My Game", "exe": '"/opt/My Game/play"', "icon": "", "tags": {"0": "Favorites"}},
                "1": {"appname": "Another Game", "Exe": "/bin/game", "Icon": "/old/icon.png", "LaunchOptions": "--windowed"},
            },
        }
        self.original = vdf.binary_dumps(self.document)
        self.shortcuts.write_bytes(self.original)
        (self.temp / ".env").write_text(f"SteamGridDB={KEY}\n", encoding="utf-8")
        stack.enter_context(patch.object(Path, "cwd", return_value=self.temp))
        self.processes = stack.enter_context(patch("steam_files.psutil.process_iter", return_value=[]))
        self.session = stack.enter_context(patch("steam_artwork.requests.Session")).return_value.__enter__.return_value

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = steam_artwork.main(["--steam-dir", str(self.root), *args])
        output = out.getvalue() + err.getvalue()
        self.assertNotIn(KEY, output)
        return code, output

    def image_api(self, url, *, params, headers, **kwargs):
        if url.startswith(CDN):
            self.assertIsNone(headers)
            return mock_response(payload=PNG)
        self.assertEqual(headers, {"Authorization": f"Bearer {KEY}"})
        self.assertFalse(kwargs["allow_redirects"])
        if url == f"{API}/search/autocomplete/My%20Game":
            return api_response({"id": 10, "name": "My Game"})
        if url == f"{API}/search/autocomplete/Another%20Game":
            return api_response({"id": 11, "name": "Another Game"})
        self.assertEqual(params["nsfw"], "false")
        endpoint = url.removeprefix(f"{API}/").split("/")[0]
        if endpoint == "grids":
            self.assertIn(params["dimensions"], {"600x900", "920x430"})
        return api_response(
            {"id": 2, "url": f"{CDN}/low.png", "score": 1},
            {"id": 3, "url": f"{CDN}/high.png", "score": 2},
            {"id": 4, "url": f"{CDN}/adult.png", "score": 100, "nsfw": True},
        )

    def test_app_ids_and_filenames(self):
        self.assertEqual(app_id('"/opt/My Game/play"', "My Game"), 3411970342)
        self.assertEqual(app_id("unused", "unused", -1), APP_ID)
        self.assertEqual(app_id("unused", "unused", 123), 123)
        expected = {"portrait": "4294967295p", "wide": "4294967295", "hero": "4294967295_hero", "logo": "4294967295_logo", "icon": "4294967295_icon"}
        for kind, stem in expected.items():
            with self.subTest(kind=kind):
                self.assertEqual(artwork_filename(APP_ID, kind, ".png"), f"{stem}.png")

    def test_binary_round_trip(self):
        document, games = parse_shortcuts(self.original, self.shortcuts)
        self.assertEqual(vdf.binary_dumps(document), self.original)
        self.assertEqual(games[1].appid, app_id("/bin/game", "Another Game"))
        new_icon = self.grid / "new.png"
        games[1].set_icon(new_icon)
        self.document["shortcuts"]["1"]["Icon"] = str(new_icon)
        self.assertEqual(vdf.binary_loads(vdf.binary_dumps(document)), self.document)

    def test_doctor_and_list(self):
        self.grid.mkdir()
        (self.grid / f"{APP_ID}p.jpg").write_bytes(JPEG)
        (self.grid / f"{APP_ID}_hero.txt").touch()
        self.assertEqual(self.cli("doctor")[0], 0)
        code, output = self.cli("list", "--user", "76561197960265851")
        self.assertEqual(code, 0)
        self.assertIn(f"My Game [{APP_ID}] — portrait", output)
        self.assertNotIn("hero", output)
        self.assertIn("Another Game", output)
        self.session.get.assert_not_called()

    def test_dry_run_queries_artwork_without_writing_or_downloading(self):
        self.session.get.side_effect = self.image_api
        self.processes.return_value = [SimpleNamespace(info={"name": "steam", "status": "running"})]
        code, output = self.cli("apply", "--game", "My Game", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("5 would apply", output)
        self.assertEqual(self.session.get.call_count, 6)
        self.assertNotIn("Another Game", output)
        self.assertFalse(self.grid.exists())
        self.assertEqual(list(self.config.iterdir()), [self.shortcuts])
        self.assertEqual(self.shortcuts.read_bytes(), self.original)

    def test_apply_skip_existing_and_restore(self):
        self.session.get.side_effect = self.image_api
        code, output = self.cli("apply", "--game", "My Game")
        self.assertEqual(code, 0, output)
        self.assertIn("5 applied", output)
        self.assertEqual(set(path.name for path in self.grid.iterdir()), {
            "4294967295p.png", "4294967295.png", "4294967295_hero.png", "4294967295_logo.png", "4294967295_icon.png",
        })
        for call in self.session.get.call_args_list:
            if call.args[0].startswith(CDN):
                self.assertEqual(call.args[0], f"{CDN}/high.png")
        icon = self.grid / "4294967295_icon.png"
        self.document["shortcuts"]["0"]["icon"] = str(icon)
        self.assertEqual(vdf.binary_loads(self.shortcuts.read_bytes()), self.document)
        backup = latest_backup(self.config)
        self.assertEqual(backup.read_bytes(), self.original)
        self.session.get.reset_mock()
        code, output = self.cli("apply", "--game", str(APP_ID))
        self.assertEqual(code, 0)
        self.assertIn("5 skipped", output)
        self.session.get.assert_not_called()
        self.assertEqual(self.cli("restore")[0], 0)
        self.assertEqual(self.shortcuts.read_bytes(), self.original)
        self.assertEqual(latest_backup(self.config), backup)
        self.assertTrue(icon.is_file())

    def test_apply_all_fills_missing_artwork_for_every_shortcut(self):
        self.session.get.side_effect = self.image_api
        self.grid.mkdir()
        existing = self.grid / artwork_filename(APP_ID, "hero", ".jpg")
        existing.write_bytes(JPEG)

        code, output = self.cli("apply", "--all")

        self.assertEqual(code, 0, output)
        self.assertIn("9 applied, 1 skipped, 0 failed", output)
        self.assertEqual(existing.read_bytes(), JPEG)
        self.assertEqual(len(list(self.grid.iterdir())), 10)
        _, applied = parse_shortcuts(self.shortcuts.read_bytes(), self.shortcuts)
        for game in applied:
            self.assertEqual(Path(game.icon), self.grid / artwork_filename(game.appid, "icon", ".png"))
            self.assertTrue(Path(game.icon).is_file())
        self.assertEqual(len(list(self.config.glob("shortcuts.vdf.*.bak"))), 1)

        self.session.get.reset_mock()
        code, output = self.cli("apply", "--all")
        self.assertEqual(code, 0, output)
        self.assertIn("0 applied, 10 skipped, 0 failed", output)
        self.session.get.assert_not_called()

    def test_restore_works_if_shortcuts_file_is_missing(self):
        backup = steam_files.backup_shortcuts(self.shortcuts, self.original)
        self.shortcuts.unlink()
        self.assertEqual(self.cli("restore")[0], 0)
        self.assertEqual(self.shortcuts.read_bytes(), backup.read_bytes())

    def test_overwrite_only_replaces_existing_after_success(self):
        self.grid.mkdir()
        old_hero = self.grid / f"{APP_ID}_hero.jpg"
        old_hero.write_bytes(JPEG)
        results = [api_response({"id": 10, "name": "My Game"}), api_response({"url": f"{CDN}/new.png"})]
        arguments = ("apply", "--game", "My Game", "--types", "hero", "--overwrite")
        self.session.get.side_effect = [*results, requests.Timeout()]
        code, output = self.cli(*arguments)
        self.assertEqual(code, 1)
        self.assertIn("timed out", output)
        self.assertIn("1 failed", output)
        self.assertEqual(old_hero.read_bytes(), JPEG)
        self.session.get.side_effect = [*results, mock_response(payload=PNG)]
        code, output = self.cli(*arguments)
        self.assertEqual(code, 0, output)
        self.assertFalse(old_hero.exists())
        self.assertEqual((self.grid / f"{APP_ID}_hero.png").read_bytes(), PNG)
        self.assertEqual(self.shortcuts.read_bytes(), self.original)

    def test_skips_ambiguous_and_no_match_unless_interactive(self):
        candidates = [{"id": 1, "name": "My Game"}, {"id": 2, "name": "My Game"}]
        self.assertIsNone(match_candidates("My Game", candidates)[0])
        self.assertIsNone(match_candidates("Mystery Adventure 2", [{"id": 1, "name": "Mystery Adventure 3"}])[0])
        args = ("apply", "--game", "My Game", "--types", "logo", "--dry-run")
        self.session.get.side_effect = [api_response(*candidates), api_response()]
        self.assertIn("ambiguous", self.cli(*args)[1])
        self.assertIn("no SteamGridDB match", self.cli(*args)[1])
        self.session.get.side_effect = [api_response(*candidates), api_response()]
        with patch("builtins.input", return_value="2"):
            self.assertIn("SteamGridDB match — My Game (#2)", self.cli(*args, "--interactive")[1])
        self.assertEqual(self.session.get.call_args.args[0], f"{API}/logos/game/2")

    def test_refuses_writes_when_steam_is_running(self):
        self.processes.return_value = [SimpleNamespace(info={"name": "steam.exe", "status": "running"})]
        steam_files.backup_shortcuts(self.shortcuts, self.original)
        for command in ("apply", "restore"):
            code, output = self.cli(command)
            self.assertEqual(code, 1)
            self.assertIn("Steam is running", output)
        self.session.get.assert_not_called()
        self.assertFalse(self.grid.exists())
        self.assertEqual(self.shortcuts.read_bytes(), self.original)

    def test_refuses_concurrent_profile_writes(self):
        with steam_files.profile_write_lock(self.config):
            code, output = self.cli("apply")
        self.assertEqual(code, 1)
        self.assertIn("lock" if os.name == "nt" else "already writing", output)
        self.assertEqual(self.shortcuts.read_bytes(), self.original)
        self.session.get.assert_not_called()

    def test_http_401_and_429(self):
        args = ("apply", "--game", "My Game", "--types", "hero", "--dry-run")
        self.session.get.side_effect = [mock_response(401, body={"secret": KEY})]
        code, output = self.cli(*args)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 401", output)
        self.assertIn("1 failed", output)

        self.session.get.side_effect = [mock_response(429, headers={"Retry-After": "3"}), api_response()]
        with patch("steamgriddb.time.sleep") as sleep:
            code, output = self.cli(*args)
        self.assertEqual(code, 0)
        self.assertIn("1 skipped", output)
        sleep.assert_called_once_with(3)

    def test_top_artwork_checks_pages_and_nsfw_opt_in(self):
        self.session.get.side_effect = [
            api_response({"url": f"{CDN}/low.png", "score": 1}, total=3),
            api_response(
                {"url": f"{CDN}/adult.png", "score": 9, "nsfw": True, "width": 600, "height": 900},
                {"url": f"{CDN}/wrong.png", "score": 10, "width": 460, "height": 215},
                total=3,
            ),
        ]
        asset = SteamGridDB(KEY, self.session).top_artwork(1, "portrait", nsfw=True)
        self.assertEqual(asset["url"], f"{CDN}/adult.png")
        self.assertEqual(self.session.get.call_args.kwargs["params"]["page"], 1)
        self.assertEqual(self.session.get.call_args.kwargs["params"]["nsfw"], "any")

    def test_recent_profile_and_explicit_override(self):
        recent = self.root / "userdata/456/config/shortcuts.vdf"
        recent.parent.mkdir(parents=True)
        recent.write_bytes(self.original)
        (self.root / "config").mkdir()
        (self.root / "config/loginusers.vdf").write_text(
            vdf.dumps({"users": {str(steam_files.STEAM_ID_BASE + 456): {"MostRecent": "1"}}}), encoding="utf-8",
        )
        self.assertEqual(find_shortcuts(self.root), recent)
        self.assertEqual(find_shortcuts(self.root, "123"), self.shortcuts)
        steam_files.backup_shortcuts(self.shortcuts, self.original)
        code, output = self.cli("restore")
        self.assertEqual(code, 1)
        self.assertIn("No shortcuts.vdf backup found", output)
        self.assertIn("Steam user 456", output)

    def test_platform_discovery(self):
        cases = (
            ("darwin", "Library/Application Support/Steam"),
            ("linux", ".local/share/Steam"),
            ("linux", ".var/app/com.valvesoftware.Steam/.local/share/Steam"),
            ("linux", ".var/app/com.valvesoftware.Steam/data/steam"),
        )
        for platform, location in cases:
            with self.subTest(location=location), tempfile.TemporaryDirectory() as folder:
                home = Path(folder).resolve()
                install = home / location
                (install / "userdata").mkdir(parents=True)
                with patch.object(sys, "platform", platform), patch.object(Path, "home", return_value=home):
                    with patch.dict(os.environ, {"XDG_DATA_HOME": str(home / ".local/share")}):
                        self.assertEqual(find_steam(), install)

    def test_windows_registry_discovery(self):
        registry = MagicMock()
        registry.QueryValueEx.return_value = (str(self.root), 1)
        with patch.object(sys, "platform", "win32"), patch.dict(sys.modules, {"winreg": registry}):
            self.assertEqual(find_steam(), self.root)
        registry.OpenKey.assert_any_call(registry.HKEY_CURRENT_USER, r"Software\Valve\Steam")


if __name__ == "__main__":
    unittest.main()
