#      Copyright (c) 2021-26 Przemysław Buczkowski
#
#      This file is part of Anime Quiz.
#
#      Anime Quiz is free software: you can redistribute it and/or modify
#      it under the terms of the GNU Affero General Public License as
#      published by the Free Software Foundation, either version 3 of
#      the License, or (at your option) any later version.
#
#      Anime Quiz is distributed in the hope that it will be useful,
#      but WITHOUT ANY WARRANTY; without even the implied warranty of
#      MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#      GNU Affero General Public License for more details.
#
#      You should have received a copy of the GNU Affero General Public License
#      along with Anime Quiz.  If not, see <https://www.gnu.org/licenses/>.
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, TypedDict, List, Dict, Optional

import requests

BASE = "https://graphql.animethemes.moe"
# (connect, read) timeouts in seconds
TIMEOUT = (5, 60)
DEFAULT_RETRY_AFTER = 30
SESSION = requests.session()
SESSION.headers = {
    "User-Agent": "quiz.moe (contact: prem@prem.moe)",
}

MISSING_IN_ANIMETHEMES = 1


class AnimeThemesTryLater(Exception):
    """Request the caller to try after retry_after seconds."""

    retry_after: int

    def __init__(self):
        raise NotImplementedError()

    def message(self) -> str:
        raise NotImplementedError()


class AnimeThemesThrottled(AnimeThemesTryLater):
    """The exception raised when there is a 429 returned from the API."""

    def __init__(self, retry_after: int):
        """
        :param retry_after: Seconds to wait requested by the server.
        """
        self.retry_after = retry_after

    def message(self):
        return f"Throttled. Trying again in {self.retry_after} seconds."


class AnimeThemesDown(AnimeThemesTryLater):
    """animethemes.moe is down. Try later."""

    def __init__(self, status_code: int, retry_after: int = DEFAULT_RETRY_AFTER):
        self.status_code = status_code
        self.retry_after = retry_after

    def message(self):
        return (
            f"animethemes.moe is down with code {self.status_code}. "
            f"Trying again in {self.retry_after} seconds."
        )


class AnimeThemesUnreachable(AnimeThemesTryLater):
    """animethemes.moe could not be reached or timed out. Try later."""

    def __init__(
        self, error: requests.RequestException, retry_after: int = DEFAULT_RETRY_AFTER
    ):
        self.error = error
        self.retry_after = retry_after

    def message(self):
        return (
            f"animethemes.moe is unreachable: {self.error}. "
            f"Trying again in {self.retry_after} seconds."
        )


def _parse_retry_after(value: Optional[str]) -> int:
    """Parse a Retry-After header, given in seconds or as an HTTP date."""
    if value is None:
        return DEFAULT_RETRY_AFTER
    try:
        return max(int(value), 0)
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(int((retry_at - datetime.now(timezone.utc)).total_seconds()), 0)


class Artist(TypedDict):
    name: str


class Song(TypedDict):
    id: int
    title: str
    artists: List[Artist]


class Video(TypedDict):
    lyrics: bool
    link: str


class Entry(TypedDict):
    nsfw: bool
    spoiler: bool
    videos: List[Video]


class Theme(TypedDict):
    id: int
    type: str
    slug: str
    anime_title: str
    song: Song
    animethemeentries: List[Entry]


# The API refuses more ids in one findAnimeByExternalSite call.
MAX_BATCH_SIZE = 100

ANIMES_BY_MAL_IDS_QUERY = """
query AnimesByMalIds($malIds: [Int!]!) {
  findAnimeByExternalSite(site: MAL, id: $malIds) {
    resources(site: MAL) { nodes { externalId } }
    animethemes {
      id
      type
      slug
      song {
        id
        title { romaji native }
        performances { artist { name { main } } }
      }
      animethemeentries {
        nsfw
        spoiler
        videos { nodes { lyrics link } }
      }
    }
  }
}
"""


def _query_api(query: str, variables: Dict[str, Any]) -> dict:
    try:
        r = SESSION.post(
            BASE, json={"query": query, "variables": variables}, timeout=TIMEOUT
        )
    except (requests.ConnectionError, requests.Timeout) as e:
        raise AnimeThemesUnreachable(e) from e

    if r.status_code == 429:
        raise AnimeThemesThrottled(_parse_retry_after(r.headers.get("Retry-After")))
    elif r.status_code in (502, 503, 504):
        raise AnimeThemesDown(r.status_code)
    elif r.status_code != 200:
        raise Exception(r.status_code)

    body = r.json()
    if body.get("errors"):
        raise Exception(f"animethemes.moe GraphQL errors: {body['errors']}")

    return body["data"]


def _convert_theme(theme: dict, anime_title: str) -> Optional[Theme]:
    """Flatten a GraphQL theme into the shape used by the rest of the app."""
    song = theme["song"]
    if song is None:
        return None

    return {
        "id": theme["id"],
        "type": theme["type"],
        "slug": theme["slug"],
        "anime_title": anime_title,
        "song": {
            "id": song["id"],
            "title": song["title"]["romaji"] or song["title"]["native"] or "",
            "artists": [
                {"name": performance["artist"]["name"]["main"]}
                for performance in song["performances"]
            ],
        },
        "animethemeentries": [
            {
                "nsfw": entry["nsfw"],
                "spoiler": entry["spoiler"],
                "videos": entry["videos"]["nodes"],
            }
            for entry in theme["animethemeentries"]
        ],
    }


def request_animes(animes: Dict[int, str]) -> Dict[int, List[Theme]]:
    """
    Returns the themes of anime with the given MAL ids, in one request.

    :param animes: Mapping of MAL ids to anime titles, at most MAX_BATCH_SIZE.
    :return: Mapping of every given MAL id to its themes.
        Anime missing from animethemes.moe map to an empty list.
    """
    if len(animes) > MAX_BATCH_SIZE:
        raise ValueError(
            f"At most {MAX_BATCH_SIZE} anime can be requested at once."
        )

    found = _query_api(ANIMES_BY_MAL_IDS_QUERY, {"malIds": list(animes)})[
        "findAnimeByExternalSite"
    ]

    result: Dict[int, List[Theme]] = {mal_id: [] for mal_id in animes}
    matched = set()
    for anime in found:
        for resource in anime["resources"]["nodes"]:
            mal_id = resource["externalId"]
            if mal_id not in animes or mal_id in matched:
                continue
            matched.add(mal_id)
            result[mal_id] = [
                converted
                for theme in anime["animethemes"]
                if (converted := _convert_theme(theme, animes[mal_id]))
                is not None
            ]

    return result


def request_anime(mal_id: int, title: str) -> List[Theme]:
    """Returns the themes of the anime with the given MAL id."""
    return request_animes({mal_id: title})[mal_id]
