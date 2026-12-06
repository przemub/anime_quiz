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
import collections
import difflib
import functools
import re
import unicodedata
from typing import Dict, Iterable, List, TypedDict

import pykakasi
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


# Japanese scripts: kana, kanji and CJK punctuation.
JAPANESE = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uff66-\uff9f]")


# A word made only of Japanese syllables in Hepburn-like romanization,
# e.g. "tsuyoku", "shitta", "kon'ya". English or Spanish words rarely are.
ROMAJI_WORD = re.compile(
    # A doubled consonant (shitta, matcha), consonant(s) and a vowel, or n.
    r"(?:(?:([kstpgdbfmrzjh])(?=\1)|t(?=ch))?"
    r"(?:ch|sh|ts|[kgsztdnhbpmyrwfjv]y?)?[aiueo]|n'?)+"
)


def _romaji_ratio(lyrics: str) -> float:
    """Share of the words of the lyrics which look like romaji."""
    words = [
        "".join(
            c
            for c in unicodedata.normalize("NFKD", word.casefold())
            if c.isalpha() or c == "'"
        )
        for word in lyrics.split()
    ]
    words = [w for w in words if w]
    if not words:
        return 0.0
    return sum(bool(ROMAJI_WORD.fullmatch(w)) for w in words) / len(words)


def _japanese_ratio(lyrics: str) -> float:
    """Share of the letters of the lyrics in kana or kanji."""
    letters = [c for c in lyrics if c.isalpha()]
    if not letters:
        return 0.0
    return sum(bool(JAPANESE.match(c)) for c in letters) / len(letters)


def _lyrics_rank(lyrics: str) -> tuple:
    """Romaji first, then kanji/kana, then anything else (e.g. translations)."""
    romaji = _romaji_ratio(lyrics)
    if romaji >= 0.6:
        category = 2
    elif _japanese_ratio(lyrics) >= 0.3:
        category = 1
    else:
        category = 0
    return category, romaji


# How similar a result's track name must be to the song title to be accepted.
# Romanized kanji titles can differ a bit, e.g. 刻司ル十二ノ盟約 reads as
# "koku tsukasaru" instead of "toki tsukasadoru" (0.89), while other songs
# from the same single score around 0.3.
TITLE_SIMILARITY_THRESHOLD = 0.7
# Above this, a track name is as good as the song title when picking lyrics.
CLOSE_TITLE_SIMILARITY = 0.9

# Versions of a song without vocals. LRCLIB often has lyrics attached to them.
NO_VOCALS = re.compile(
    r"off\s*vocal|instrumental|karaoke|backing\s*track|\binst\b", re.IGNORECASE
)

# Bracketed suffix such as "(TV Size)", "[Remix]" or "-Remix-".
SUFFIX = re.compile(r"\s*([(\[（【〔「『~～-]).*$")

# Long vowels are spelled differently across romanizations: ou, ō, o.
LONG_VOWELS = (("ou", "o"), ("oo", "o"), ("uu", "u"), ("aa", "a"), ("ii", "i"))


@functools.cache
def _kakasi() -> pykakasi.kakasi:
    return pykakasi.kakasi()


def _romanize(text: str) -> str:
    """
    Reduce a title or a name to lowercase ASCII letters and digits,
    so that different spellings of it compare equal, e.g.
    "Sky Clad no Kansokusha" and "Skyclad no kansokusha",
    "Kanako Itou", "Kanako Itō" and "いとうかなこ".
    """
    text = unicodedata.normalize("NFKC", text)
    # Drop diacritics from Latin letters (ō -> o) first, pykakasi mangles them.
    # Kana are kept whole, decomposing them would split off the dakuten.
    text = "".join(
        c
        if JAPANESE.match(c)
        else "".join(
            d for d in unicodedata.normalize("NFKD", c) if not unicodedata.combining(d)
        )
        for c in text
    )
    if JAPANESE.search(text):
        text = "".join(
            item["hepburn"] if JAPANESE.search(item["orig"]) else item["orig"]
            for item in _kakasi().convert(text)
        )
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if c.isascii() and c.isalnum())
    for long, short in LONG_VOWELS:
        text = text.replace(long, short)
    return text


def _title_similarity(track_name: str, song_title: str) -> float:
    """
    How similar the track name of a result is to the song title, 0 to 1.
    Bracketed suffixes like "(TV Size)" are ignored if it helps.
    """
    titles = {song_title, SUFFIX.sub("", song_title) or song_title}
    track_names = {track_name, SUFFIX.sub("", track_name) or track_name}
    return max(
        difflib.SequenceMatcher(None, _romanize(a), _romanize(b)).ratio()
        for a in track_names
        for b in titles
    )


def _artist_matches(artist_name: str, artist: str) -> bool:
    """Whether the result's artist credit includes the artist, in any order."""
    credit = _romanize(artist_name)
    parts = [_romanize(part) for part in artist.split()]
    return all(part in credit for part in parts if part)


def _is_match(
    result: dict, song_title: str, artists: List[str], check_artist: bool
) -> bool:
    """Whether the result is the song, not another one or its instrumental."""
    track_name = result.get("trackName") or ""
    if NO_VOCALS.search(track_name) and not NO_VOCALS.search(song_title):
        return False
    if _title_similarity(track_name, song_title) < TITLE_SIMILARITY_THRESHOLD:
        return False
    if check_artist:
        artist_name = result.get("artistName") or ""
        return any(_artist_matches(artist_name, artist) for artist in artists)
    return True


def _lyrics_key(lyrics: str) -> str:
    """The opening of the lyrics, to tell whether entries agree."""
    return "".join(lyrics.split())[:40].casefold()


# How many of the matching entries to offer users to choose from.
MAX_CANDIDATES = 5


class Candidate(TypedDict):
    id: int
    track: str
    artist: str
    lyrics: str


def search_candidates(song_title: str, artists: Iterable[str]) -> List[Candidate]:
    """
    Find entries with plain lyrics of the song, best first.
    Romaji is preferred over kanji/kana, which are preferred over English.
    Entries with the same lyrics are listed once.

    A result is only accepted when its track name matches the song title,
    as free-text search also matches album names - e.g. a B-side
    of a single named after the song.
    Unless the query is the artist's field search, the artist of a result
    is checked too - searching by the title alone matches unrelated songs.
    """
    artists = list(artists)
    if not song_title or not artists:
        return []

    # (params, whether the artist of the results needs checking)
    queries = [
        # The field search only returns results by a similar artist.
        ({"track_name": song_title, "artist_name": a}, False) for a in artists
    ]
    queries += [({"q": f"{song_title} {a}"}, True) for a in artists]
    # Finds artists credited differently, e.g. "羽川翼(堀江由衣)" for
    # "Yui Horie" in character songs, or "Lil'B" for "Lil`B".
    queries.append(({"q": song_title}, True))
    # Finds titles spelled differently, e.g. "Skyclad" for "Sky Clad".
    queries += [({"q": a}, True) for a in artists]

    for params, check_artist in queries:
        results = [
            result
            for result in _search(params)
            if not result.get("instrumental")
            and result.get("plainLyrics")
            and _is_match(result, song_title, artists, check_artist)
        ]
        if results:
            # Entries are submitted by users and some carry lyrics of another
            # song - prefer the version most entries agree on.
            agreement = collections.Counter(
                _lyrics_key(r["plainLyrics"]) for r in results
            )
            results.sort(
                key=lambda r: (
                    # Close enough titles are equally good,
                    # e.g. "Again" and "again (TV Size)".
                    _title_similarity(r["trackName"], song_title)
                    >= CLOSE_TITLE_SIMILARITY,
                    _lyrics_rank(r["plainLyrics"])[0],
                    agreement[_lyrics_key(r["plainLyrics"])],
                    _lyrics_rank(r["plainLyrics"]),
                    _title_similarity(r["trackName"], song_title),
                ),
                reverse=True,
            )
            candidates: List[Candidate] = []
            seen = set()
            for r in results:
                key = _lyrics_key(r["plainLyrics"])
                if key in seen:
                    continue
                seen.add(key)
                candidates.append({
                    "id": r["id"],
                    "track": r["trackName"],
                    "artist": r.get("artistName") or "",
                    "lyrics": r["plainLyrics"],
                })
            return candidates[:MAX_CANDIDATES]

    return []
