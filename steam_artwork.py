"""Download SteamGridDB artwork for non-Steam shortcuts."""

import argparse
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import dotenv_values

from steam_files import (
    SteamError,
    atomic_write,
    find_shortcuts,
    find_steam,
    parse_shortcuts,
    profile_write_lock,
    require_steam_closed,
    restore_shortcuts,
    save_shortcuts,
    user_folder_id,
)
from steamgriddb import (
    ARTWORK_TYPES,
    APIError,
    AuthenticationError,
    SteamGridDB,
    artwork_filename,
    artwork_stem,
    match_candidates,
)


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".ico", ".gif", ".bmp", ".tga"}


@dataclass
class Summary:
    applied: int = 0
    planned: int = 0
    skipped: int = 0
    failed: int = 0

    def show(self, dry_run):
        counts = [f"{self.applied} applied"]
        if dry_run:
            counts.append(f"{self.planned} would apply")
        counts.extend((f"{self.skipped} skipped", f"{self.failed} failed"))
        print(f"\nArtwork summary — {', '.join(counts)}.")


@dataclass
class IconUpdate:
    game_name: str
    path: Path
    superseded: list[Path]


def load_key():
    dotenv = Path.cwd() / ".env"
    settings = dotenv_values(dotenv, interpolate=False)
    key = (settings.get("SteamGridDB") or "").strip()
    if not key:
        raise SteamError("Set SteamGridDB in the .env file in the current folder.")
    return key


def warning(message):
    print(f"Warning: {message}", file=sys.stderr)


def existing_artwork(grid, game, kind):
    stem = artwork_stem(game.appid, kind)
    paths = sorted(
        path for path in grid.glob(f"{stem}.*")
        if path.stem == stem and path.suffix.lower() in IMAGE_EXTENSIONS and path.is_file()
    )
    if kind == "icon":
        paths.sort(key=lambda path: (Path(game.icon or "") != path, path.suffix.lower() != ".png"))
    return paths


def select_game(games, selection):
    if selection is None:
        return games
    matched = [game for game in games if game.name.casefold() == selection.casefold() or str(game.appid) == selection]
    if not matched:
        raise SteamError(f"No shortcut matches {selection!r}. Run list to see available names and app IDs.")
    if len(matched) > 1:
        ids = ", ".join(str(game.appid) for game in matched)
        raise SteamError(f"Multiple shortcuts match {selection!r} (IDs {ids}). Pass a unique app ID to --game.")
    return matched


def interactive_pick(title, candidates):
    print(f"Select a SteamGridDB match for {title!r}")
    for index, game in enumerate(candidates, 1):
        release_date = game.get("release_date")
        try:
            year = f", {datetime.fromtimestamp(release_date, timezone.utc).year}" if release_date else ""
        except (TypeError, ValueError, OSError, OverflowError):
            year = ""
        print(f"  {index}. {game['name']} (SteamGridDB #{game['id']}{year})")
    while True:
        try:
            choice = input("Enter a number or press Enter to skip: ").strip()
        except EOFError:
            return None
        if not choice or choice == "0":
            return None
        if choice.isascii() and choice.isdecimal() and len(choice) <= len(str(len(candidates))):
            if 1 <= int(choice) <= len(candidates):
                return candidates[int(choice) - 1]
        print("Choose a number from the list.")


def choose_match(client, game, interactive):
    match, candidates = match_candidates(game.name, client.search(game.name))
    if match:
        return match
    if not candidates:
        warning(f"{game.name}: no SteamGridDB match.")
        return None
    if interactive:
        return interactive_pick(game.name, candidates)
    names = ", ".join(item["name"] for item in candidates[:3])
    warning(f"{game.name}: ambiguous SteamGridDB match ({names}). Use --interactive to choose.")
    return None


def update_icon(game, path, superseded, icon_updates, summary, dry_run, downloaded=False):
    if not downloaded and Path(game.icon or "") == path:
        print(f"  icon — already present ({path.name})")
        summary.skipped += 1
    elif dry_run:
        print(f"  icon — would link {path.name} in shortcuts.vdf")
        summary.planned += 1
    else:
        game.set_icon(path)
        icon_updates.append(IconUpdate(game.name, path, superseded))


def apply_game(client, args, game, grid, icon_updates, summary):
    print(f"\n{game.name} [{game.appid}]")
    needed = {}
    for kind in args.types:
        paths = existing_artwork(grid, game, kind)
        if not paths or args.overwrite:
            needed[kind] = paths
        elif kind == "icon":
            update_icon(game, paths[0], [], icon_updates, summary, args.dry_run)
        else:
            print(f"  {kind} — already present ({paths[0].name})")
            summary.skipped += 1
    if not needed:
        return

    try:
        match = choose_match(client, game, args.interactive)
    except AuthenticationError:
        raise
    except APIError as exc:
        warning(f"{game.name}: {exc}")
        summary.failed += len(needed)
        return
    if match is None:
        summary.skipped += len(needed)
        return
    print(f"  SteamGridDB match — {match['name']} (#{match['id']})")

    for kind, previous in needed.items():
        try:
            asset = client.top_artwork(match["id"], kind, args.nsfw)
            if asset is None:
                print(f"  {kind} — no matching artwork")
                summary.skipped += 1
                continue
            if args.dry_run:
                action = "replace" if previous else "download"
                suffix = " and link it in shortcuts.vdf" if kind == "icon" else ""
                print(f"  {kind} — would {action} artwork #{asset.get('id', '?')} as {artwork_stem(game.appid, kind)}{suffix}")
                summary.planned += 1
                continue

            data, extension = client.download(asset, kind)
            path = grid / artwork_filename(game.appid, kind, extension)
            grid.mkdir(exist_ok=True)
            atomic_write(path, data)
            superseded = [old for old in previous if old != path]
            if kind == "icon":
                update_icon(game, path, superseded, icon_updates, summary, dry_run=False, downloaded=True)
            else:
                for old in superseded:
                    old.unlink(missing_ok=True)
                print(f"  {kind} — saved {path.name}")
                summary.applied += 1
        except AuthenticationError:
            raise
        except (APIError, OSError) as exc:
            warning(f"{game.name} ({kind}): {exc}")
            summary.failed += 1


def commit_icons(shortcuts, original, document, icon_updates, summary):
    if not icon_updates:
        return
    try:
        if any(not update.path.is_file() for update in icon_updates):
            raise SteamError("An icon file disappeared during this run. Run apply again to update the icon paths.")
        backup = save_shortcuts(shortcuts, original, document)
        if backup is not None:
            print(f"Backed up shortcuts.vdf to {backup.name}.")
    except (SteamError, OSError) as exc:
        warning(f"Could not update shortcut icon paths: {exc}")
        summary.failed += len(icon_updates)
        return
    for update in icon_updates:
        try:
            for old in update.superseded:
                old.unlink(missing_ok=True)
            print(f"  {update.game_name} icon — linked {update.path.name}")
            summary.applied += 1
        except OSError as exc:
            warning(f"{update.game_name} (icon): could not remove an older icon: {exc}")
            summary.failed += 1


def run_apply(args, shortcuts, original, document, games, summary):
    games = select_game(games, args.game)
    key = load_key()
    icon_updates = []
    with requests.Session() as session:
        client = SteamGridDB(key, session)
        try:
            for game in games:
                apply_game(client, args, game, shortcuts.parent / "grid", icon_updates, summary)
        except AuthenticationError as exc:
            warning(str(exc))
            summary.failed += 1
            processed = summary.applied + summary.planned + summary.skipped + summary.failed + len(icon_updates)
            remaining = len(games) * len(args.types) - processed
            if remaining:
                print(f"Skipped {remaining} unprocessed artwork slots after the authentication error.")
                summary.skipped += remaining
    commit_icons(shortcuts, original, document, icon_updates, summary)
    return int(summary.failed > 0)


def steam_target(args):
    user = user_folder_id(args.user) if args.user is not None else None
    root = find_steam(args.steam_dir, user, restore=args.command == "restore")
    return root, user


def doctor(args):
    failed = False
    try:
        load_key()
        print("OK — SteamGridDB key loaded from .env.")
    except (SteamError, OSError) as exc:
        warning(str(exc))
        failed = True
    try:
        root, user = steam_target(args)
        print(f"OK — Steam found at {root}.")
        shortcuts = find_shortcuts(root, user)
        _, games = parse_shortcuts(shortcuts.read_bytes(), shortcuts)
        print(f"OK — shortcuts.vdf is readable for Steam user {shortcuts.parent.parent.name} ({len(games)} shortcuts).")
    except (SteamError, OSError) as exc:
        warning(str(exc))
        failed = True
    return int(failed)


def add_steam_options(parser):
    parser.add_argument("--steam-dir", metavar="PATH", default=argparse.SUPPRESS, help="Steam folder containing userdata")
    parser.add_argument("--user", metavar="ID", default=argparse.SUPPRESS, help="Steam userdata folder ID or SteamID64")


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    add_steam_options(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("doctor", "Check the .env key, Steam folder, and shortcuts file"),
        ("list", "List non-Steam shortcuts and existing artwork"),
        ("apply", "Download and apply artwork"),
        ("restore", "Restore the latest shortcuts.vdf backup"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text)
        add_steam_options(command)
        if name == "apply":
            scope = command.add_mutually_exclusive_group()
            scope.add_argument("--all", dest="game", action="store_const", const=None, help="Process every non-Steam shortcut in the selected profile (default)")
            scope.add_argument("--game", help="Process one non-Steam shortcut by name or unsigned app ID")
            command.add_argument("--types", metavar="TYPE", nargs="+", action="extend", help="Artwork types, space- or comma-separated (portrait, wide, hero, logo, icon)")
            command.add_argument("--dry-run", action="store_true", help="Preview selections without downloading images or writing files")
            command.add_argument("--overwrite", action="store_true", help="Replace existing artwork")
            command.add_argument("--interactive", action="store_true", help="Prompt for ambiguous matches")
            command.add_argument("--nsfw", action="store_true", help="Allow NSFW artwork in the results")

    args = parser.parse_args(argv)
    for attr in ("steam_dir", "user"):
        if not hasattr(args, attr):
            setattr(args, attr, None)
    if args.command == "apply":
        requested = ARTWORK_TYPES if args.types is None else (
            part.strip().lower() for arg in args.types for part in arg.split(",") if part.strip()
        )
        args.types = tuple(dict.fromkeys(requested))
        if not args.types or any(kind not in ARTWORK_TYPES for kind in args.types):
            parser.error(f"--types expects one or more of {', '.join(ARTWORK_TYPES)}")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.command == "doctor":
        return doctor(args)
    summary = Summary()
    try:
        root, user = steam_target(args)
        shortcuts = find_shortcuts(root, user, restore=args.command == "restore")
        print(f"Steam user {shortcuts.parent.parent.name} ({root})")
        if args.command == "restore":
            require_steam_closed()
            with profile_write_lock(shortcuts.parent):
                backup = restore_shortcuts(shortcuts)
            print(f"Restored shortcuts.vdf from {backup.name}. Restart Steam to see the restored shortcuts.")
            return 0

        if args.command == "list":
            _, games = parse_shortcuts(shortcuts.read_bytes(), shortcuts)
            if not games:
                print("No non-Steam shortcuts found.")
            grid = shortcuts.parent / "grid"
            for game in games:
                present = [kind for kind in ARTWORK_TYPES if existing_artwork(grid, game, kind)]
                print(f"{game.name} [{game.appid}] — {', '.join(present) or 'no artwork'}")
            return 0

        lock = nullcontext()
        if not args.dry_run:
            require_steam_closed()
            lock = profile_write_lock(shortcuts.parent)
        with lock:
            original = shortcuts.read_bytes()
            document, games = parse_shortcuts(original, shortcuts)
            result = run_apply(args, shortcuts, original, document, games, summary)
        if summary.applied:
            print("Restart Steam to see the artwork.")
        return result
    except (SteamError, OSError) as exc:
        warning(str(exc))
        return 1
    except KeyboardInterrupt:
        warning("Interrupted.")
        return 130
    finally:
        if args.command == "apply":
            summary.show(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
