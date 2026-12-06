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
"""
Lyrics candidates found on LRCLIB and users' votes for the right one.

The shown lyrics are the candidate with the most votes. The automatic pick,
the first candidate, wins ties - so a wrong vote is undone by the next user
voting for it.
"""
import functools

import redis
from django.conf import settings
from django.core.cache import cache

from quiz.lrclib import Candidate

LYRICS_NOT_FOUND = "Not found"


def _cache_key(song_id: int) -> str:
    return f"lyrics-v2-{song_id}"


def _votes_key(song_id: int) -> str:
    return f"lyrics-votes:{song_id}"


def find_cached_candidates(song_id: int) -> list[Candidate] | None:
    """Candidates found for the song, best first, or None if not searched yet."""
    return cache.get(_cache_key(song_id))


def cache_candidates(song_id: int, candidates: list[Candidate]) -> None:
    if candidates:
        cache.set(_cache_key(song_id), candidates, 60 * 60 * 24 * 30)
    else:
        # Expire sooner in case LRCLIB gets them in the meantime
        cache.set(_cache_key(song_id), candidates, 60 * 60 * 24 * 7)


@functools.cache
def votes_client() -> redis.Redis:
    """Votes are kept in their own database, as they must not expire."""
    return redis.from_url(settings.VOTES_DB, decode_responses=True)


def get_votes(song_id: int) -> dict[int, int]:
    return {
        int(lrclib_id): max(int(count), 0)
        for lrclib_id, count in votes_client().hgetall(_votes_key(song_id)).items()
    }


def vote(song_id: int, lrclib_id: int, previous_id: int | None) -> None:
    """Count a vote for the candidate, moving the previous one if given."""
    if lrclib_id == previous_id:
        return
    with votes_client().pipeline() as pipe:
        if previous_id is not None:
            pipe.hincrby(_votes_key(song_id), previous_id, -1)
        pipe.hincrby(_votes_key(song_id), lrclib_id, 1)
        pipe.execute()


def clear_votes(song_id: int) -> None:
    votes_client().delete(_votes_key(song_id))


def choose(candidates: list[Candidate], votes: dict[int, int]) -> Candidate | None:
    """The candidate with the most votes, the first one on a tie."""
    if not candidates:
        return None
    return max(
        enumerate(candidates),
        key=lambda item: (votes.get(item[1]["id"], 0), -item[0]),
    )[1]
