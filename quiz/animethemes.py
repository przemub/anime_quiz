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
from typing import Any, TypedDict, List, Dict, Optional

import requests

BASE = "https://graphql.animethemes.moe"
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

    def __init__(self, status_code: int, retry_after: int = 30):
        self.status_code = status_code
        self.retry_after = retry_after

    def message(self):
        return (
            f"animethemes.moe is down with code {self.status_code}. "
            f"Trying again in {self.retry_after} seconds."
        )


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


ANIME_BY_MAL_ID_QUERY = """
query AnimeByMalId($malId: Int!) {
  findAnimeByExternalSite(site: MAL, id: [$malId]) {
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
    r = SESSION.post(BASE, json={"query": query, "variables": variables})

    if r.status_code == 429:
        raise AnimeThemesThrottled(int(r.headers.get("Retry-After", 30)))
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


def request_anime(mal_id: int, title: str) -> list[Theme]:
    """Returns the themes of the anime with the given MAL id."""

    animes = _query_api(ANIME_BY_MAL_ID_QUERY, {"malId": mal_id})[
        "findAnimeByExternalSite"
    ]
    if not animes:
        return []

    return [
        converted
        for theme in animes[0]["animethemes"]
        if (converted := _convert_theme(theme, title)) is not None
    ]
