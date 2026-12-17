# Steam Artwork Downloader

Apply SteamGridDB artwork to non-Steam games from the command line. Requires Python 3.10 or later and supports Windows, macOS, and Linux, including Flatpak Steam.

## Setup

Run the commands from the project folder. On macOS and Linux, set up and activate a virtual environment.

```console
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

On Windows, use these setup commands, then substitute `.\.venv\Scripts\python.exe` for `python` in the examples below.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

If you already have a `.env` here, keep it. Otherwise, copy `.env.example` to `.env` and set `SteamGridDB` to your API key. You can generate one in your [SteamGridDB account settings](https://www.steamgriddb.com/profile/preferences/api).

## First run

```console
python steam_artwork.py doctor
python steam_artwork.py list
python steam_artwork.py apply --all --dry-run
```

`doctor` checks the local key and Steam files. The dry run uses the API to show the selected game and artwork, and leaves the Steam files untouched. Fully exit Steam before running `apply` without `--dry-run` or running `restore`. Start Steam again to see the artwork.

```console
python steam_artwork.py apply --all
python steam_artwork.py apply --game 3411970342 --types portrait,hero --overwrite
python steam_artwork.py restore
```

- `apply --all` downloads and applies missing artwork for every non-Steam shortcut in the selected profile in one run. Plain `apply` does the same. To target one shortcut, give `--game` an exact name or the unsigned app ID shown by `list`.
- The five slots are `portrait` (600×900), `wide` (920×430), `hero`, `logo`, and `icon`. The tool selects the highest-scoring compatible static artwork and keeps existing grid files by default. `--nsfw` includes adult artwork in the selection. Use `--interactive` to choose a result when the game title is ambiguous.
- Pass `--steam-dir PATH` for a custom install or to choose between native and Flatpak Steam. Use the folder containing `userdata`. Pass `--user ID` to select a userdata folder or SteamID64. By default, the tool prefers the most recent Steam login with a shortcuts file, then the newest shortcuts file by modification time.
- `restore` restores the latest timestamped `shortcuts.vdf` backup for the profile, including its icon paths. Downloaded images stay in `config/grid`.

## Tests

```console
python -m unittest discover -s tests -v
```

The tests use temporary folders and mocked SteamGridDB responses. [SteamGridDB API v2](https://www.steamgriddb.com/api/v2) · [Steam userdata locations](https://help.steampowered.com/en/faqs/view/68D2-35AB-09A9-7678)
