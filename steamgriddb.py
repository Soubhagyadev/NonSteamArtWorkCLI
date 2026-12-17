"""SteamGridDB API v2 and artwork downloads."""

import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

import requests


class APIError(Exception):
    pass


class AuthenticationError(APIError):
    pass


@dataclass(frozen=True)
class ArtworkType:
    endpoint: str
    suffix: str
    extensions: tuple[str, ...]
    dimensions: tuple[int, int] | None = None


ARTWORK_TYPES = {
    "portrait": ArtworkType("grids", "p", (".png", ".jpg"), (600, 900)),
    "wide": ArtworkType("grids", "", (".png", ".jpg"), (920, 430)),
    "hero": ArtworkType("heroes", "_hero", (".png", ".jpg")),
    "logo": ArtworkType("logos", "_logo", (".png",)),
    "icon": ArtworkType("icons", "_icon", (".png", ".ico")),
}
MIME_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".ico": "image/vnd.microsoft.icon"}


def artwork_stem(appid, kind):
    return f"{appid}{ARTWORK_TYPES[kind].suffix}"


def artwork_filename(appid, kind, extension):
    return artwork_stem(appid, kind) + extension


def normalize_title(title):
    title = re.sub(r"[™®©]", "", title)
    decomposed = unicodedata.normalize("NFKD", title.casefold())
    letters = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", letters))


def match_candidates(title, games):
    """Return a confident match and a ranked list for ambiguous searches."""
    title = normalize_title(title)
    by_id = {
        game["id"]: game for game in games
        if type(game.get("id")) is int and isinstance(game.get("name"), str) and game["name"].strip()
    }
    ranked = []
    for game in by_id.values():
        name = normalize_title(game["name"])
        score = SequenceMatcher(None, title, name, autojunk=False).ratio() if title else 0
        ranked.append((score, name, game))
    ranked.sort(key=lambda item: item[0], reverse=True)
    candidates = [game for _, _, game in ranked]
    if not ranked:
        return None, candidates

    score, best_name, best_game = ranked[0]
    runner_up_score = ranked[1][0] if len(ranked) > 1 else 0
    same_numbers = re.findall(r"\d+", title) == re.findall(r"\d+", best_name)
    if (score == 1 and runner_up_score < 1) or (score >= 0.90 and score - runner_up_score >= 0.10 and same_numbers):
        return best_game, candidates
    return None, candidates


def retry_delay(header, attempt):
    delay = 2 ** attempt
    if header:
        try:
            delay = max(delay, int(header))
        except ValueError:
            try:
                deadline = parsedate_to_datetime(header)
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                delay = max(delay, (deadline - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return min(delay, 60)


def image_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x00\x00\x01\x00"):
        return ".ico"
    raise APIError("Artwork download did not return a supported image.")


def asset_url(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


class SteamGridDB:
    BASE_URL = "https://www.steamgriddb.com/api/v2"

    def __init__(self, key, session):
        self._key = key
        self._session = session

    def _get(self, url, *, api, params=None):
        service = "SteamGridDB API" if api else "Artwork download"
        headers = {"Authorization": f"Bearer {self._key}"} if api else None
        for attempt in range(4):
            try:
                # Redirects are unnecessary for API endpoints and could expose the header.
                with self._session.get(url, params=params, headers=headers, timeout=(5, 30), allow_redirects=not api) as response:
                    status = response.status_code
                    if status == 429:
                        if attempt == 3:
                            raise APIError(f"{service} is still rate-limited (HTTP 429) after three retries.")
                        delay = retry_delay(response.headers.get("Retry-After"), attempt)
                    elif api and status == 401:
                        raise AuthenticationError("SteamGridDB rejected the API key (HTTP 401). Check SteamGridDB in .env.")
                    elif api and status == 404:
                        return {"data": []}
                    elif status != 200:
                        raise APIError(f"{service} returned HTTP {status}.")
                    elif not api:
                        return response.content
                    else:
                        body = response.json()
                        if not isinstance(body, dict) or body.get("success") is not True or not isinstance(body.get("data"), list):
                            raise APIError("SteamGridDB API returned an unexpected response.")
                        return body
            except requests.exceptions.Timeout:
                raise APIError(f"{service} timed out.") from None
            except requests.exceptions.JSONDecodeError:
                raise APIError("SteamGridDB API returned invalid JSON.") from None
            except requests.exceptions.RequestException:
                raise APIError(f"Could not connect to {service}.") from None
            time.sleep(delay)

    def _api(self, path, params=None):
        return self._get(f"{self.BASE_URL}/{path}", api=True, params=params)

    def search(self, title):
        return [game for game in self._api(f"search/autocomplete/{quote(title, safe='')}")["data"] if isinstance(game, dict)]

    def top_artwork(self, game_id, kind, nsfw):
        spec = ARTWORK_TYPES[kind]
        params = {
            "nsfw": "any" if nsfw else "false",
            "mimes": ",".join(MIME_TYPES[ext] for ext in spec.extensions),
            "types": "static",
            "limit": 50,
            "page": 0,
        }
        if spec.dimensions:
            params["dimensions"] = "x".join(map(str, spec.dimensions))

        best = None
        seen = 0
        while True:
            body = self._api(f"{spec.endpoint}/game/{game_id}", params)
            rows = body["data"]
            for asset in rows:
                if not isinstance(asset, dict) or not asset_url(asset.get("url")):
                    continue
                tags = asset.get("tags") or []
                if not nsfw and (asset.get("nsfw") or "nsfw" in tags):
                    continue
                dimensions = (asset.get("width"), asset.get("height"))
                if spec.dimensions and all(value is not None for value in dimensions) and dimensions != spec.dimensions:
                    continue
                if best is None or artwork_score(asset) > artwork_score(best):
                    best = asset
            seen += len(rows)
            total = body.get("total")
            if not rows or type(total) is not int or seen >= total:
                return best
            params = {**params, "page": params["page"] + 1}

    def download(self, asset, kind):
        data = self._get(asset["url"], api=False)
        extension = image_extension(data)
        if extension not in ARTWORK_TYPES[kind].extensions:
            raise APIError(f"Artwork download returned an unsupported format for {kind}.")
        return data, extension


def artwork_score(asset):
    score, upvotes = asset.get("score"), asset.get("upvotes")
    return (score if type(score) is int else 0, upvotes if type(upvotes) is int else 0)
