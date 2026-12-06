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
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from quiz import animethemes
from quiz.animethemes import AnimeThemesThrottled, request_animes
from quiz.tasks import GetUserThemesTask, RetryTask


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


class RequestAnimesTestCase(TestCase):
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
class GetUserThemesTaskTestCase(TestCase):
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
            "song": {"id": 200, "title": "Song", "artists": []},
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
            ({"song_id": 200, "anime_title": "Two", "song_title": "Song"}, 5)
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


class PopBatchTestCase(TestCase):
    """Tests for taking several queued tasks at once."""

    def test_takes_up_to_batch_size(self):
        """After the first task, takes batch_size - 1 more."""
        task = GetUserThemesTask()
        task._client = mock.Mock()
        task._client.bzpopmin.return_value = ["queue", '{"a": 1}', 1.0]
        task._client.zpopmin.return_value = [('{"b": 2}', 2.0)]

        batch = task._pop_batch()

        task._client.zpopmin.assert_called_once_with(
            task.name, task.batch_size - 1
        )
        self.assertEqual(batch, [('{"a": 1}', 1.0), ('{"b": 2}', 2.0)])

    @mock.patch("quiz.tasks.exit_event")
    def test_returns_none_on_exit(self, exit_event):
        """Stops waiting when the worker is asked to exit."""
        exit_event.is_set.return_value = True
        task = GetUserThemesTask()
        task._client = mock.Mock()

        self.assertIsNone(task._pop_batch())
