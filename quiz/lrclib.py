#      Copyright (c) 2026 Przemysław Buczkowski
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
from typing import Dict, Iterable, List, Optional

import requests

BASE = "https://lrclib.net/api"
SESSION = requests.session()
SESSION.headers = {
    "User-Agent": "quiz.moe (https://github.com/przemub/anime_quiz)",
}


class LrclibTryLater(Exception):
    """LRCLIB is throttling us or is down. Try after retry_after seconds."""

    def __init__(self, status_code: int, retry_after: int = 30):
        self.status_code = status_code
        self.retry_after = retry_after

    def message(self) -> str:
        return (
            f"LRCLIB returned code {self.status_code}. "
            f"Trying again in {self.retry_after} seconds."
        )


def _search(params: Dict[str, str]) -> List[dict]:
    r = SESSION.get(BASE + "/search", params=params, timeout=30)

    if r.status_code == 429 or r.status_code >= 500:
        # Don't hammer it when it asks for retrying after a second during an outage
        retry_after = max(int(r.headers.get("Retry-After", 30)), 10)
        raise LrclibTryLater(r.status_code, retry_after)
    r.raise_for_status()

    return r.json()


def _latin_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(c.isascii() for c in letters) / len(letters)


# Common English words which do not occur on their own in romaji
ENGLISH_WORDS = {
    "the", "you", "and", "i", "my", "me", "is", "it", "of", "your",
    "that", "we", "i'm", "don't", "this", "can", "will", "be",
}


def _looks_english(text: str) -> bool:
    words = text.lower().split()
    if not words:
        return False
    return sum(w.strip(",.!?;:()\"") in ENGLISH_WORDS for w in words) / len(words) > 0.1


def _lyrics_rank(lyrics: str) -> tuple:
    """Romaji first, then kanji/kana, then English versions."""
    return not _looks_english(lyrics), _latin_ratio(lyrics)


def search_lyrics(song_title: str, artists: Iterable[str]) -> Optional[str]:
    """
    Find plain lyrics of the song.
    Romaji is preferred over kanji/kana, which are preferred over English.

    The artist is always part of the query - searching by the title alone
    matches unrelated songs too often.
    """
    if not song_title:
        return None

    artists = list(artists)
    queries = [{"track_name": song_title, "artist_name": a} for a in artists]
    queries += [{"q": f"{song_title} {a}"} for a in artists]

    for params in queries:
        results = [
            result
            for result in _search(params)
            if not result.get("instrumental") and result.get("plainLyrics")
        ]
        if results:
            best = max(results, key=lambda r: _lyrics_rank(r["plainLyrics"]))
            return best["plainLyrics"]

    return None
