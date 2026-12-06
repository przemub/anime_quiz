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
import contextlib
import json
import logging
import os
import signal
import threading
from urllib.error import HTTPError

import animelyrics
import bugsnag
import redis
from django.conf import settings
from django.core.cache import cache
from first import first

from quiz.animethemes import request_animes, AnimeThemesTryLater


try:
    from opentelemetry import trace
    tracer = trace.get_tracer(__name__)
    start_span = tracer.start_as_current_span
except ImportError:
    class DummySpan:
        def set_attribute(self, _attribute, _value):
            pass
    start_span = lambda _: contextlib.nullcontext(DummySpan())


logger = logging.getLogger(__name__)
exit_event = threading.Event()


MISSING_IN_ANIMETHEMES = 1


def redis_client() -> redis.Redis:
    return redis.from_url(
        settings.QUEUE_DB,
        decode_responses=True,
        protocol=3
    )


class RetryTask(Exception):
    """If raised, the task will be added back to the queue."""


class TaskBase:
    name: str
    # How many queued tasks to take at once and pass to run_batch.
    batch_size: int = 1
    _current_priority: int

    def __init__(self):
        self._client = redis_client()
        super().__init__()

    def run(self, **kwargs) -> None:
        raise NotImplementedError()

    def run_batch(self, batch: list[tuple[dict, float]]) -> None:
        """Run a batch of tasks given as (kwargs, priority) pairs."""
        for kwargs, self._current_priority in batch:
            self.run(**kwargs)

    def after_return(self, **kwargs) -> None:
        pass

    def add_tasks(self, tasks: list[tuple[dict[str, object], int]]) -> None:
        logger.info(
            f"Received tasks %s: %s",
            self.name,
            tasks
        )

        serialized_mapping = {
            json.dumps(kwargs): priority
            for kwargs, priority in tasks
        }
        self._client.zadd(self.name, serialized_mapping, lt=True)

    def _pop_batch(self) -> list[tuple[str, float]] | None:
        """
        Wait for a task, then take up to batch_size - 1 more if queued.
        Returns None if asked to exit while waiting.
        """
        response = None
        while response is None and not exit_event.is_set():
            response = self._client.bzpopmin(self.name, timeout=1)

        if response is None:
            return None
        _name, serialized_kwargs, priority = response
        batch = [(serialized_kwargs, priority)]

        if self.batch_size > 1:
            batch.extend(
                (member, score)
                for member, score
                in self._client.zpopmin(self.name, self.batch_size - 1)
            )
        return batch

    def listen_for_tasks(self) -> None:
        logger.info(f"Listening for tasks %s", self.name)

        while not exit_event.is_set():
            with start_span(f"task_{self.name}") as span:
                span.set_attribute("db.system", "redis")
                span.set_attribute("db.connection_string", settings.QUEUE_DB)
                span.set_attribute("task.name", self.name)

                serialized_batch = self._pop_batch()
                if serialized_batch is None:
                    break
                span.set_attribute(
                    "task.kwargs",
                    [serialized for serialized, _ in serialized_batch]
                )
                span.set_attribute(
                    "task.priority",
                    min(priority for _, priority in serialized_batch)
                )

                batch = [
                    (json.loads(serialized), priority)
                    for serialized, priority in serialized_batch
                ]
                kwargs_list = [kwargs for kwargs, _ in batch]

                log_extra = {"task_name": self.name, "task_kwargs": kwargs_list}

                logger.info(
                    "Executing task %s, batch %s",
                    self.name,
                    batch,
                    extra={
                        **log_extra,
                        "task_priorities": [p for _, p in batch],
                    },
                )

                try:
                    self.run_batch(batch)
                except RetryTask:
                    logger.info(
                        "Task %s, kwargs %s is being added back to the queue.",
                        self.name,
                        kwargs_list,
                        extra=log_extra,
                    )
                    self.add_tasks(batch)
                except Exception:  # noqa
                    logger.exception(
                        "Failed to execute task %s, kwargs %s!",
                        self.name,
                        kwargs_list,
                        extra=log_extra,
                    )
                else:
                    logger.info(
                        "Executed task %s, kwargs %s successfully!",
                        self.name,
                        kwargs_list,
                        extra=log_extra,
                    )
                finally:
                    for kwargs in kwargs_list:
                        self.after_return(**kwargs)

        logger.info("Finished task %s cleanly.", self.name)


class GetUserThemesTask(TaskBase):
    name = "get_user_themes_task"
    # Bigger batches mean fewer requests, but a longer wait
    # before a new user gets their first songs.
    batch_size = 25

    def __init__(self):
        super().__init__()

    def run_batch(self, batch: list[tuple[dict, float]]) -> None:
        cached = cache.get_many(
            f"themes-{kwargs['mal_id']}" for kwargs, _ in batch
        )

        # Skip anime fetched in the meantime
        titles: dict[int, str] = {}
        priorities: dict[int, float] = {}
        for kwargs, priority in batch:
            mal_id = kwargs["mal_id"]
            if f"themes-{mal_id}" in cached:
                logger.debug(
                    "%s already fetched",
                    kwargs["anime_title"],
                    extra={"mal_id": mal_id},
                )
                continue
            titles[mal_id] = kwargs["anime_title"]
            priorities[mal_id] = min(priority, priorities.get(mal_id, priority))

        if not titles:
            return

        while True:
            try:
                results = request_animes(titles)
                break
            except AnimeThemesTryLater as atl:
                logger.info(atl.message())
                if exit_event.wait(atl.retry_after):
                    raise RetryTask()

        # Expire in a month
        cache.set_many(
            {
                f"themes-{mal_id}": themes
                for mal_id, themes in results.items()
            },
            60 * 60 * 24 * 30,
        )

        lyrics_tasks = [
            ({
                 "song_id": theme["song"]["id"],
                 "anime_title": theme["anime_title"],
                 "song_title": theme["song"]["title"]
             }, priorities[mal_id])
            for mal_id, themes in results.items()
            for theme in themes
        ]
        if lyrics_tasks:
            GetLyricsTask().add_tasks(lyrics_tasks)


def find_cached_lyrics(song_id) -> str | None:
    cache_key = f"lyrics-{song_id}"

    return cache.get(cache_key, None)


class GetLyricsTask(TaskBase):
    name = "get_lyrics_task"

    def __init__(self):
        self.waiting_time = 15
        super().__init__()

    def run(self, *, song_id, anime_title, song_title):
        cache_key = f"lyrics-{song_id}"

        cached_lyrics = find_cached_lyrics(song_id)
        if cached_lyrics is not None:
            return cached_lyrics

        # Less-and-less strict Google queries
        queries = [
            f'"{anime_title}" "{song_title}"',
            f"{anime_title} {song_title}",
            f'"{song_title}"',
            song_title
        ]

        def run_query(query: str):

            while not exit_event.is_set():
                try:
                    lyrics = animelyrics.search_lyrics(query, lang="jp")
                except animelyrics.NoLyricsFound:
                    return None
                except HTTPError as he:
                    if he.code == 429:
                        logger.info("Google hates us now. Waiting for %d secs.", self.waiting_time)

                        if exit_event.wait(self.waiting_time):
                            raise RetryTask()

                        self.waiting_time *= 2
                        continue
                    raise Exception("Failed to query /lyrics") from he

                self.waiting_time /= 2
                if self.waiting_time < 1:
                    self.waiting_time = 1
                return lyrics

            raise RetryTask()

        lyrics = first(run_query(q) for q in queries) or "Not found"
        lyrics = lyrics.replace("\n", "<br>")

        cache.set(cache_key, lyrics, 60 * 60 * 24 * 30)

        return lyrics


def listen_for_tasks() -> None:
    """
    When started from command line, listen for tasks.
    """
    tasks = [GetUserThemesTask(), GetLyricsTask()]
    threads = [threading.Thread(target=task.listen_for_tasks) for task in tasks]

    # Quit on SIGTERM (i.e. Docker container stop) and SIGINT (Ctrl-C)
    def quit_signal_handler(signum, _frame):
        signal_name = signal.Signals(signum).name
        logger.info("Received a %s signal. Quitting...", signal_name)
        exit_event.set()

    signal.signal(signal.SIGTERM, quit_signal_handler)
    signal.signal(signal.SIGINT, quit_signal_handler)

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


if __name__ == "__main__":
    import django

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "anime_quiz.settings")
    django.setup()
    if settings.BUGSNAG is not None:
        bugsnag.configure(**settings.BUGSNAG)

    listen_for_tasks()

    logger.info("Shutting up...")
    exit_event.set()
    logger.info("Finished cleanly! Goodbye.")
