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
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import requests
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from quiz import animethemes
from quiz.animethemes import (
    AnimeThemesThrottled,
    AnimeThemesUnreachable,
    request_animes,
)
from quiz.lrclib import LrclibTryLater
from quiz.lyrics import cache_candidates, find_cached_candidates
from quiz.tasks import (
    ATTEMPTS_KEY,
    FAILURE_DELAY,
    MAX_ATTEMPTS,
    GetLyricsTask,
    GetUserThemesTask,
    RetryTask,
    TaskBase,
)


def make_graphql_anime(mal_id: int, theme_id: int) -> dict:
    """Build an anime as returned by findAnimeByExternalSite."""
    return {
        "resources": {"nodes": [{"externalId": mal_id}]},
        "animethemes": [
            {
                "id": theme_id,
                "type": "OP",
                "slug": "OP1",
                "song": {
                    "id": theme_id,
                    "title": {"romaji": f"Song {theme_id}", "native": None},
                    "performances": [
                        {"artist": {"name": {"main": f"Artist {theme_id}"}}}
                    ],
                },
                "animethemeentries": [
                    {
                        "nsfw": False,
                        "spoiler": False,
                        "videos": {
                            "nodes": [
                                {"lyrics": False, "link": "https://example.com"}
                            ]
                        },
                    }
                ],
            }
        ],
    }


def _response(status_code: int, headers=None) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    response._content = b'{"data": {}}'
    return response


@mock.patch("quiz.animethemes.SESSION.post")
class QueryApiTestCase(SimpleTestCase):
    """Network failures and throttling must be retryable, not fatal."""

    def test_sends_timeout(self, post):
        post.return_value = _response(200)
        animethemes._query_api("query", {})
        self.assertEqual(post.call_args.kwargs["timeout"], animethemes.TIMEOUT)

    def test_network_errors_are_retryable(self, post):
        for error in (requests.ConnectionError(), requests.ReadTimeout()):
            post.side_effect = error
            with self.assertRaises(AnimeThemesUnreachable):
                animethemes._query_api("query", {})

    def test_retry_after_seconds(self, post):
        post.return_value = _response(429, {"Retry-After": "12"})
        with self.assertRaises(AnimeThemesThrottled) as cm:
            animethemes._query_api("query", {})
        self.assertEqual(cm.exception.retry_after, 12)

    def test_retry_after_http_date(self, post):
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=120)
        post.return_value = _response(
            429, {"Retry-After": format_datetime(retry_at, usegmt=True)}
        )
        with self.assertRaises(AnimeThemesThrottled) as cm:
            animethemes._query_api("query", {})
        self.assertAlmostEqual(cm.exception.retry_after, 120, delta=2)

    def test_retry_after_malformed(self, post):
        post.return_value = _response(429, {"Retry-After": "soon"})
        with self.assertRaises(AnimeThemesThrottled) as cm:
            animethemes._query_api("query", {})
        self.assertEqual(cm.exception.retry_after, animethemes.DEFAULT_RETRY_AFTER)


class RequestAnimesTestCase(SimpleTestCase):
    """Tests for mapping a batched GraphQL response back to MAL ids."""

    @mock.patch("quiz.animethemes._query_api")
    def test_maps_results_to_mal_ids(self, query_api):
        """Each MAL id gets its own anime's themes, in the app's shape."""
        query_api.return_value = {
            "findAnimeByExternalSite": [
                make_graphql_anime(2, 20),
                make_graphql_anime(1, 10),
            ]
        }

        result = request_animes({1: "One", 2: "Two"})

        self.assertEqual(query_api.call_args.args[1], {"malIds": [1, 2]})
        self.assertEqual([theme["id"] for theme in result[1]], [10])
        self.assertEqual([theme["id"] for theme in result[2]], [20])
        self.assertEqual(result[1][0]["anime_title"], "One")
        self.assertEqual(result[1][0]["song"]["title"], "Song 10")
        self.assertEqual(
            result[1][0]["song"]["artists"], [{"name": "Artist 10"}]
        )
        self.assertEqual(
            result[1][0]["animethemeentries"][0]["videos"],
            [{"lyrics": False, "link": "https://example.com"}],
        )

    @mock.patch("quiz.animethemes._query_api")
    def test_missing_anime_maps_to_empty_list(self, query_api):
        """MAL ids unknown to animethemes.moe map to no themes."""
        query_api.return_value = {
            "findAnimeByExternalSite": [make_graphql_anime(1, 10)]
        }

        result = request_animes({1: "One", 2: "Two"})

        self.assertEqual(result[2], [])

    def test_rejects_too_big_batch(self):
        """Batches over the API limit are refused before any request."""
        animes = {i: str(i) for i in range(animethemes.MAX_BATCH_SIZE + 1)}
        with self.assertRaises(ValueError):
            request_animes(animes)


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
        }
    }
)
class GetUserThemesTaskTestCase(SimpleTestCase):
    """Tests for fetching a batch of anime in the worker."""

    def setUp(self):
        cache.clear()
        self.task = GetUserThemesTask()

    @mock.patch("quiz.tasks.GetLyricsTask.add_tasks")
    @mock.patch("quiz.tasks.request_animes")
    def test_fetches_uncached_in_one_request(self, request_animes_, add_lyrics):
        """Cached anime are skipped, the rest are fetched together."""
        cache.set("themes-1", [])
        theme = {
            "id": 20,
            "anime_title": "Two",
            "song": {
                "id": 200,
                "title": "Song",
                "artists": [{"name": "Artist"}],
            },
        }
        request_animes_.return_value = {2: [theme], 3: []}

        self.task.run_batch([
            ({"mal_id": 1, "anime_title": "One"}, 0),
            ({"mal_id": 2, "anime_title": "Two"}, 5),
            ({"mal_id": 3, "anime_title": "Three"}, 7),
        ])

        request_animes_.assert_called_once_with({2: "Two", 3: "Three"})
        self.assertEqual(cache.get("themes-2"), [theme])
        self.assertEqual(cache.get("themes-3"), [])
        add_lyrics.assert_called_once_with([
            ({
                "song_id": 200,
                "anime_title": "Two",
                "song_title": "Song",
                "artists": ["Artist"],
            }, 5)
        ])

    @mock.patch("quiz.tasks.request_animes")
    def test_all_cached_makes_no_request(self, request_animes_):
        """A batch of only cached anime does not call the API."""
        cache.set("themes-1", [])

        self.task.run_batch([({"mal_id": 1, "anime_title": "One"}, 0)])

        request_animes_.assert_not_called()

    @mock.patch("quiz.tasks.exit_event")
    @mock.patch("quiz.tasks.request_animes")
    def test_throttled_while_exiting_retries(self, request_animes_, exit_event):
        """Throttling during shutdown hands the batch back for a retry."""
        request_animes_.side_effect = AnimeThemesThrottled(1)
        exit_event.wait.return_value = True

        with self.assertRaises(RetryTask):
            self.task.run_batch([({"mal_id": 1, "anime_title": "One"}, 0)])


    @mock.patch("quiz.tasks.exit_event")
    @mock.patch("quiz.tasks.request_animes")
    def test_unreachable_waits_and_retries(self, request_animes_, exit_event):
        """A network error makes the worker wait and try the batch again."""
        request_animes_.side_effect = [
            AnimeThemesUnreachable(requests.ConnectionError(), retry_after=5),
            {1: []},
        ]
        exit_event.wait.return_value = False

        self.task.run_batch([({"mal_id": 1, "anime_title": "One"}, 0)])

        exit_event.wait.assert_called_once_with(5)
        self.assertEqual(request_animes_.call_count, 2)
        self.assertEqual(cache.get("themes-1"), [])


@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
        }
    }
)
class GetLyricsTaskTestCase(SimpleTestCase):
    """Tests for fetching lyrics in the worker."""

    def setUp(self):
        cache.clear()

    @mock.patch("quiz.tasks.search_candidates")
    def test_caches_candidates(self, search_candidates):
        candidates = [
            {"id": 7, "track": "Song", "artist": "Artist", "lyrics": "first\nsecond"}
        ]
        search_candidates.return_value = candidates

        GetLyricsTask().run(
            song_id=1, anime_title="One", song_title="Song", artists=["Artist"]
        )

        search_candidates.assert_called_once_with("Song", ["Artist"])
        self.assertEqual(find_cached_candidates(1), candidates)

    @mock.patch("quiz.tasks.search_candidates")
    def test_caches_not_found(self, search_candidates):
        search_candidates.return_value = []

        GetLyricsTask().run(
            song_id=1, anime_title="One", song_title="Song", artists=["Artist"]
        )

        self.assertEqual(find_cached_candidates(1), [])

    @mock.patch("quiz.tasks.search_candidates")
    def test_skips_songs_already_searched(self, search_candidates):
        cache_candidates(1, [])

        GetLyricsTask().run(
            song_id=1, anime_title="One", song_title="Song", artists=["Artist"]
        )

        search_candidates.assert_not_called()

    def test_ignores_lyrics_cached_from_animelyrics(self):
        """Lyrics from animelyrics, cached with <br> for newlines, are not read."""
        cache.set("lyrics-1", "first line<br>second line")

        self.assertIsNone(find_cached_candidates(1))

    @mock.patch("quiz.tasks.search_candidates")
    @mock.patch("quiz.tasks.exit_event")
    def test_exiting_retries_instead_of_caching(self, exit_event, search_candidates):
        """Shutting down while throttled hands the task back, caching nothing."""
        search_candidates.side_effect = LrclibTryLater(429)
        exit_event.wait.return_value = True

        with self.assertRaises(RetryTask):
            GetLyricsTask().run(
                song_id=1, anime_title="One", song_title="Song", artists=["Artist"]
            )

        self.assertIsNone(find_cached_candidates(1))


class PopBatchTestCase(SimpleTestCase):
    """Tests for taking several queued tasks at once."""

    @mock.patch("quiz.tasks.exit_event")
    def test_returns_none_on_exit(self, exit_event):
        """Stops waiting when the worker is asked to exit."""
        exit_event.is_set.return_value = True
        task = GetUserThemesTask()
        task._client = mock.Mock()

        self.assertIsNone(task._pop_batch())


class FailingTask(TaskBase):
    name = "failing_task"

    def __init__(self):
        super().__init__()
        self._client = mock.MagicMock()
        self.received = []

    def run(self, **kwargs):
        self.received.append(kwargs)
        raise ValueError("boom")


@mock.patch("quiz.tasks.exit_event")
class FailedTaskTestCase(SimpleTestCase):
    """Tasks failing unexpectedly are tried again a few times."""

    def run_once(self, task, serialized_batch):
        with mock.patch.object(
            task, "_pop_batch", side_effect=[serialized_batch, None]
        ), mock.patch.object(task, "add_tasks") as add_tasks:
            task.listen_for_tasks()
        return add_tasks

    def setUp(self):
        self.task = FailingTask()

    def test_requeued_with_attempt_counter(self, exit_event):
        exit_event.is_set.return_value = False
        exit_event.wait.return_value = False

        add_tasks = self.run_once(self.task, [('{"a": 1}', 3.0)])

        self.assertEqual(self.task.received, [{"a": 1}])
        add_tasks.assert_called_once_with([({"a": 1, ATTEMPTS_KEY: 2}, 3.0)])
        exit_event.wait.assert_called_once_with(FAILURE_DELAY)
        self.task._client.zrem.assert_called_once_with(
            f"{self.task.name}:processing", '{"a": 1}'
        )

    def test_counter_is_not_passed_to_run(self, exit_event):
        exit_event.is_set.return_value = False
        exit_event.wait.return_value = False

        add_tasks = self.run_once(
            self.task, [(f'{{"a": 1, "{ATTEMPTS_KEY}": 2}}', 3.0)]
        )

        self.assertEqual(self.task.received, [{"a": 1}])
        add_tasks.assert_called_once_with([({"a": 1, ATTEMPTS_KEY: 3}, 3.0)])

    def test_gives_up_after_max_attempts(self, exit_event):
        exit_event.is_set.return_value = False

        add_tasks = self.run_once(
            self.task,
            [(f'{{"a": 1, "{ATTEMPTS_KEY}": {MAX_ATTEMPTS}}}', 3.0)],
        )

        self.assertEqual(self.task.received, [{"a": 1}])
        add_tasks.assert_not_called()

    def test_retry_task_is_requeued_unchanged(self, exit_event):
        exit_event.is_set.return_value = False
        self.task.run = mock.Mock(side_effect=RetryTask())

        add_tasks = self.run_once(self.task, [('{"a": 1}', 3.0)])

        add_tasks.assert_called_once_with([({"a": 1}, 3.0)])
