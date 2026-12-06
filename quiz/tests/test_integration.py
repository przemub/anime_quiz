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
import threading
import time
from unittest import mock

import redis
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings, tag

from quiz import animethemes, tasks
from quiz.animethemes import request_anime
from quiz.views import UserThemesView, TaskStatus
from quiz.tests.helpers import make_mal_theme


@tag("integration")
@override_settings(
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}
    }
)
class MyAnimeListTestCase(SimpleTestCase):
    """
    Call the function which pulls the anime to query from MAL and check
    if it queued the job to get themes from animethemes.moe.
    """

    @mock.patch("quiz.views.GetUserThemesTask.add_tasks")
    def test_get_watching_themes(self, mock_task):
        """
        Calls _get_user_themes and checks whether a task to pull
        anime being watched by our test user is created.
        """
        with self.assertRaises(TaskStatus):
            UserThemesView._get_user_themes("quiz_moe_testing", [1])
        mock_task.assert_called_once()
        self.assertEqual(
            [make_mal_theme(5114, "Fullmetal Alchemist: Brotherhood")],
            [theme for theme, _priority in mock_task.call_args.args[0]]
        )

    @mock.patch("quiz.views.GetUserThemesTask.add_tasks")
    def test_get_completed_themes(self, mock_task):
        """
        Calls _get_user_themes and checks whether a task to pull
        anime completed by our test user is created.
        """
        with self.assertRaises(TaskStatus):
            UserThemesView._get_user_themes("quiz_moe_testing", [2])
        mock_task.assert_called_once()
        self.assertEqual(
            [
                make_mal_theme(17074, "Monogatari Series: Second Season"),
                make_mal_theme(9253, "Steins;Gate"),
                make_mal_theme(7785, "Yojouhan Shinwa Taikei"),
            ],
            sorted((theme for theme, _priority in mock_task.call_args.args[0]), key=lambda theme: theme["anime_title"])
        )

    @mock.patch("quiz.views.GetUserThemesTask.add_tasks")
    def test_get_watching_and_completed_themes(self, mock_task):
        """
        Calls _get_user_themes and checks whether a task to pull
        anime being watched and completed by our test user is created.
        """
        with self.assertRaises(TaskStatus):
            UserThemesView._get_user_themes("quiz_moe_testing", [1, 2])
        mock_task.assert_called_once()
        self.assertEqual(
            [
                make_mal_theme(5114, "Fullmetal Alchemist: Brotherhood"),
                make_mal_theme(17074, "Monogatari Series: Second Season"),
                make_mal_theme(9253, "Steins;Gate"),
                make_mal_theme(7785, "Yojouhan Shinwa Taikei"),
            ],
            sorted((theme for theme, _priority in mock_task.call_args.args[0]), key=lambda theme: theme["anime_title"])
        )


@tag("integration")
class AnimeThemesMoeTestCase(SimpleTestCase):
    """
    Test if pulling the themes from animethemes.moe works.
    """

    def test_request_anime(self):
        anime = request_anime(9253, "Steins;Gate")

        self.assertEqual(len(anime), 5)  # 5 themes for this anime
        for theme in anime:
            self.assertEqual(theme["anime_title"], "Steins;Gate")

        self.assertEqual(
            [theme["song"]["title"] for theme in anime],
            [
                "Hacking to the Gate",
                "Toki Tsukasadoru Juuni no Meiyaku",
                "Fake Verthandi",
                "Sky Clad no Kansokusha",
                "Another Heaven",
            ],
        )


class IntegrationTestGetUserThemesTask(tasks.GetUserThemesTask):
    """Uses its own queue, so a real one is never touched."""

    name = "test_get_user_themes_task"


@tag("integration")
@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache"
        }
    }
)
class ThemesWorkerTestCase(SimpleTestCase):
    """
    Run a real theme worker against Redis from settings.QUEUE_DB
    and animethemes.moe. Skipped if that Redis is unreachable.
    """

    def setUp(self):
        try:
            redis.from_url(
                settings.QUEUE_DB, socket_connect_timeout=1
            ).ping()
        except redis.exceptions.ConnectionError:
            self.skipTest(f"Redis at {settings.QUEUE_DB} is unreachable")

        cache.clear()
        self.task = IntegrationTestGetUserThemesTask()
        self.task._client.delete(self.task.name, self.task._processing)

    def tearDown(self):
        tasks.exit_event.clear()
        self.task._client.delete(self.task.name, self.task._processing)

    @mock.patch("quiz.tasks.GetLyricsTask.add_tasks")
    @mock.patch(
        "quiz.tasks.request_animes", wraps=animethemes.request_animes
    )
    def test_worker_fetches_queued_anime_in_one_batch(
        self, request_animes, add_lyrics_tasks
    ):
        animes = {
            9253: "Steins;Gate",
            1535: "Death Note",
            999999999: "Not in animethemes.moe",
        }
        self.task.add_tasks([
            ({"mal_id": mal_id, "anime_title": title}, priority)
            for priority, (mal_id, title) in enumerate(animes.items())
        ])

        worker = threading.Thread(target=self.task.listen_for_tasks)
        worker.start()
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and len(
                cache.get_many(f"themes-{mal_id}" for mal_id in animes)
            ) < len(animes):
                time.sleep(0.1)
        finally:
            tasks.exit_event.set()
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        request_animes.assert_called_once()
        self.assertEqual(self.task._client.zcard(self.task.name), 0)
        self.assertEqual(self.task._client.zcard(self.task._processing), 0)

        steins_gate = cache.get("themes-9253")
        self.assertEqual(
            [theme["song"]["title"] for theme in steins_gate][0],
            "Hacking to the Gate",
        )
        self.assertEqual(
            {theme["anime_title"] for theme in steins_gate}, {"Steins;Gate"}
        )
        self.assertTrue(cache.get("themes-1535"))
        self.assertEqual(cache.get("themes-999999999"), [])

        lyrics_tasks = add_lyrics_tasks.call_args.args[0]
        self.assertEqual(
            len(lyrics_tasks),
            len(steins_gate) + len(cache.get("themes-1535")),
        )
        self.assertIn(
            ({
                "song_id": steins_gate[0]["song"]["id"],
                "anime_title": "Steins;Gate",
                "song_title": "Hacking to the Gate",
                "artists": ["Kanako Itou"],
            }, 0.0),
            lyrics_tasks,
        )


class IntegrationTestQueueTask(tasks.TaskBase):
    name = "test_queue_task"
    batch_size = 3


@tag("integration")
class QueueTestCase(SimpleTestCase):
    """Run the task queue against Redis from settings.QUEUE_DB."""

    def setUp(self):
        try:
            redis.from_url(
                settings.QUEUE_DB, socket_connect_timeout=1
            ).ping()
        except redis.exceptions.ConnectionError:
            self.skipTest(f"Redis at {settings.QUEUE_DB} is unreachable")

        self.task = IntegrationTestQueueTask()
        self.client = self.task._client
        self.client.delete(self.task.name, self.task._processing)

    def tearDown(self):
        self.client.delete(self.task.name, self.task._processing)

    def test_pop_batch_moves_tasks_to_processing(self):
        self.task.add_tasks([({"i": i}, i) for i in range(5)])

        batch = self.task._pop_batch()

        self.assertEqual(
            batch, [('{"i": 0}', 0.0), ('{"i": 1}', 1.0), ('{"i": 2}', 2.0)]
        )
        self.assertEqual(
            self.client.zrange(self.task._processing, 0, -1, withscores=True),
            [["{\"i\": 0}", 0.0], ["{\"i\": 1}", 1.0], ["{\"i\": 2}", 2.0]],
        )
        self.assertEqual(self.client.zcard(self.task.name), 2)

    def test_pop_batch_of_one(self):
        self.task.batch_size = 1
        self.task.add_tasks([({"i": i}, i) for i in range(2)])

        self.assertEqual(self.task._pop_batch(), [('{"i": 0}', 0.0)])
        self.assertEqual(self.client.zcard(self.task._processing), 1)
        self.assertEqual(self.client.zcard(self.task.name), 1)

    def test_restores_unfinished_tasks(self):
        """Tasks taken by a stopped worker go back with their priority."""
        self.task.add_tasks([({"i": i}, i) for i in range(4)])
        self.task._pop_batch()
        self.task.add_tasks([({"i": 1}, 0.5)])

        self.task._restore_unfinished()

        self.assertEqual(self.client.zcard(self.task._processing), 0)
        self.assertEqual(
            self.client.zrange(self.task.name, 0, -1, withscores=True),
            [
                ["{\"i\": 0}", 0.0],
                ["{\"i\": 1}", 0.5],
                ["{\"i\": 2}", 2.0],
                ["{\"i\": 3}", 3.0],
            ],
        )

    def test_finished_tasks_leave_processing(self):
        self.task.add_tasks([({"i": i}, i) for i in range(2)])
        self.task.run = mock.Mock()

        def stop_when_empty():
            batch = tasks.TaskBase._pop_batch(self.task)
            if self.client.zcard(self.task.name) == 0:
                tasks.exit_event.set()
            return batch

        try:
            with mock.patch.object(
                self.task, "_pop_batch", side_effect=stop_when_empty
            ):
                self.task.listen_for_tasks()
        finally:
            tasks.exit_event.clear()

        self.assertEqual(self.task.run.call_count, 2)
        self.assertEqual(self.client.zcard(self.task._processing), 0)
