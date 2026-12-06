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
import logging
import random as random_module
import re

from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.html import format_html
from django.views.generic.base import View

from .mal import get_raw_mal, filter_mal, MyanimelistException
from .tasks import GetUserThemesTask, find_cached_lyrics

random = random_module.SystemRandom()
logger = logging.getLogger(__name__)


class TaskStatus(Exception):
    pass


MAL_USERNAME = re.compile(r"[a-z0-9_-]{2,16}")
MAX_USERS = 10
# Enough to avoid repeats in lists of up to twice as many themes.
MAX_LAST_CHOSEN = 1000


def parse_users(raw_users: list[str]) -> tuple[list[str], list[str]]:
    """Normalise and validate requested MAL usernames.

    Returns the unique, valid, lowercased usernames, at most MAX_USERS
    of them, and alerts about the ones that were dropped.
    """
    users = []
    alerts = []
    for raw_user in raw_users:
        user = raw_user.strip().lower()
        if not user or user in users:
            continue
        if not MAL_USERNAME.fullmatch(user):
            alerts.append(f"{raw_user.strip()} is not a valid MAL username.")
            continue
        users.append(user)

    if len(users) > MAX_USERS:
        alerts.append(f"Only the first {MAX_USERS} MAL lists are used.")
        users = users[:MAX_USERS]

    return users, alerts


class UserThemesView(View):
    ALL_STATUSES = [
        "Watching",
        "Completed",
        "On-Hold",
        "Dropped",
        None,
        "Plan to Watch",
    ]

    @staticmethod
    def _get_user_themes(user: str, statuses: list[int]):
        result_key = f"result_{user}_{'-'.join(str(s) for s in statuses)}"
        if result := cache.get(result_key, None):
            return result

        mal_key = f"user_mal_{user}"
        mal_data = cache.get(mal_key, None)
        if mal_data is None:
            mal_data = get_raw_mal(user)
            cache.set(mal_key, mal_data, 60 * 60 * 24 * 7)  # Expire in a week

        mal_data = filter_mal(mal_data, statuses)

        if not mal_data:
            return []

        cache_misses = []
        cache_hits = []

        cache_data = cache.get_many(
            f"themes-{mal_id}"
            for mal_id, _title
            in mal_data
        )

        for mal_id, title in mal_data:
            anime_data = cache_data.get(f"themes-{mal_id}", None)
            if anime_data is None:
                cache_misses.append({"mal_id": mal_id, "anime_title": title})
            else:
                cache_hits.extend(anime_data)

        started_key = f"started_user_{user}"
        if not cache_misses:
            # Fully retrieved, cache and return
            cache.set(result_key, cache_hits, 60 * 60 * 24 * 7)
            return cache_hits
        elif cache_hits and cache.get(started_key, False):
            # Already started, return partially retrieved results
            return cache_hits
        elif cache.get(started_key, False):
            # Already started but nothing retrieved, fail
            raise TaskStatus(f"User {user} has already been enqueued, please wait.")
        else:
            # Start tasks to retrieve themes for the user
            random.shuffle(cache_misses)
            GetUserThemesTask().add_tasks([
                (anime, i+len(cache_hits))
                for i, anime in enumerate(cache_misses)
            ])
            cache.set(started_key, True, 60 * 60 * 24)

            # Return songs already in the cache
            if cache_hits:
                return cache_hits
            raise TaskStatus(f"User {user} has been enqueued just now.")

    @staticmethod
    def _choose_theme(themes: list, last_chosen: list) -> dict:
        """Choose a theme avoiding recently played ones.

        Excludes the last len(themes) // 2 played songs from the
        candidates. If all themes have been played recently, picks
        randomly from the full list. It should happen only when
        len(themes) < 3.

        Appends the chosen theme's ID to last_chosen in place.
        """
        exclude_count = len(themes) // 2
        recently_played = set(last_chosen[-exclude_count:]) if exclude_count > 0 else set()
        new_themes = [
            theme for theme in themes if theme["id"] not in recently_played
        ]

        logger.debug(
            "Theme selection: %d themes, %d candidates, %d last_chosen",
            len(themes), len(new_themes), len(last_chosen),
        )

        if new_themes:
            theme = random.choice(new_themes)
        else:
            if len(themes) > 3:
                logger.warning(
                    "Repeat avoidance failed with %d themes, "
                    "last_chosen has %d entries",
                    len(themes), len(last_chosen),
                )
            theme = random.choice(themes)
        last_chosen.append(theme["id"])
        return theme

    @staticmethod
    def _apply_themes_filters(
        themes, openings, endings, spoilers, nsfw, karaoke
    ):
        """
        Apply filters to themes.
        Filters: openings, endings, spoilers, NSFW.
        """

        if not spoilers:
            # If asked, exclude videos with spoilers.
            for theme in themes:
                theme["animethemeentries"] = list(
                    entry
                    for entry in theme["animethemeentries"]
                    if entry["spoiler"] is False
                )

        if not nsfw:
            # If asked, exclude lewds.
            for theme in themes:
                theme["animethemeentries"] = list(
                    entry
                    for entry in theme["animethemeentries"]
                    if entry["nsfw"] is False
                )

        def check_if_right_type(local_theme):
            if openings and local_theme["type"] == "OP":
                return True
            if endings and local_theme["type"] == "ED":
                return True
            return False

        themes = list(filter(check_if_right_type, themes))

        if karaoke:
            for theme in themes:
                for entry in theme["animethemeentries"]:
                    entry["videos"] = list(
                        video
                        for video in entry["videos"]
                        if video["lyrics"] is True
                    )

        # Exclude entries without videos (not uploaded yet or filtered out)
        for theme in themes:
            theme["animethemeentries"] = [
                entry
                for entry in theme["animethemeentries"]
                if entry["videos"]
            ]

        # Exclude themes with only hentai, spoiler or no videos
        themes = [theme for theme in themes if theme["animethemeentries"]]

        return themes

    def get(self, request):
        """Choose a random theme song for the user to guess.

        Song selection works as follows:
        1. Fetch theme lists for each requested user from the cache.
        2. For each user (in random order), apply filters (OP/ED, spoilers,
           NSFW, karaoke). Pick the first user whose list is non-empty
           after filtering. Fall back to przemub's list if none match.
        3. Exclude the last len(user themes) // 2 played songs (tracked in
           the session) to avoid immediate repeats. If all songs have been
           played recently, pick randomly from the full list.
           This should happen only when one of the users has a very small
           list (<3 themes).
        """
        users, alerts = parse_users(request.GET.getlist("user", ["przemub"]))

        # Get theme filters
        default = request.GET.get("default", "yes") == "yes"
        openings = default or request.GET.get("t-op", "off") == "on"
        endings = request.GET.get("t-ed", "off") == "on"
        spoilers = request.GET.get("sp", "off") == "on"
        nsfw = default or request.GET.get("nsfw", "on") == "on"
        karaoke = request.GET.get("karaoke", "off") == "on"

        # When refreshing, we need just the player part of the website
        send_just_player = request.GET.get("player_only", "no") == "yes"

        # Something must be enabled
        if not (openings or endings):
            openings, endings = True, False

        # Get anime filters (Watching, completed, on-hold, dropped, PTW)
        if default:
            statuses = [1, 2]  # Watching, completed
        else:
            statuses = []
            for i in range(1, len(self.ALL_STATUSES) + 1):
                if request.GET.get(f"l-{i}", "off") == "on":
                    statuses.append(i)

            if not statuses:
                statuses = [1, 2]

        # Debugging context
        request._quiz_context = {
            "users": users,
        }

        users_shuffled = random.sample(users, len(users))
        themes = None
        enqueued_users = []

        # Queue all users and collect available theme lists
        available_users = []
        for user in users_shuffled:
            try:
                user_themes = self._get_user_themes(user, statuses)
            except TaskStatus:
                enqueued_users.append(user)
            except MyanimelistException as e:
                alerts.append(str(e))
            else:
                if user_themes:
                    available_users.append((user, user_themes))
                else:
                    alerts.append(f"User {user} has an empty list.")

        request._quiz_context["available_users"] = [u for u, _ in available_users]
        request._quiz_context["enqueued_users"] = enqueued_users

        if enqueued_users:
            plural = len(enqueued_users) > 1
            alerts.append(
                f"User{'s' if plural else ''} "
                f"{', '.join(enqueued_users)} "
                f"{'have' if plural else 'has'} been enqueued."
            )

        # Try each user's themes with filters applied
        for user, user_themes in available_users:
            filtered = self._apply_themes_filters(
                user_themes, openings, endings, spoilers, nsfw, karaoke
            )
            if filtered:
                themes = filtered
                break
            else:
                alerts.append(f"After filtering, user {user} has an empty list.")

        # Fallback to przemub's list
        if not themes:
            alerts.append("Playing przemub's list.")
            try:
                przemub_themes = self._get_user_themes("przemub", statuses)
            except (TaskStatus, MyanimelistException) as status:
                return HttpResponse(
                    format_html(
                        "quiz.moe is temporarily unavailable. "
                        "Come back in a minute!<br>Message:<br> {}",
                        status.args[0],
                    ),
                    status=503,
                )
            themes = self._apply_themes_filters(
                przemub_themes, openings, endings, spoilers, nsfw, karaoke
            )

        if not themes:
            return HttpResponse(
                "No songs match the selected filters. "
                "Try enabling more types or lists.",
                status=404,
            )

        last_chosen = request.session.get("last_chosen", [])
        request._quiz_context["themes_count"] = len(themes)
        request._quiz_context["last_chosen_count"] = len(last_chosen)
        theme = self._choose_theme(themes, last_chosen)
        request.session["last_chosen"] = last_chosen[-MAX_LAST_CHOSEN:]

        # Get a random version of the theme
        url = random.choice(
            random.choice(theme["animethemeentries"])["videos"]
        )["link"].replace("staging.", "")

        lyrics = find_cached_lyrics(song_id=theme["song"]["id"]) or "Not found yet"

        context = {
            "url": url,
            "theme": theme,
            "artists": ", ".join(
                artist["name"] for artist in theme["song"]["artists"]
            ),
            "users": users,
            "openings": openings,
            "endings": endings,
            "spoilers": spoilers,
            "nsfw": nsfw,
            "karaoke": karaoke,
            "statuses": statuses,
            "lyrics": lyrics,
            "all_statuses": self.ALL_STATUSES,
            "alerts": alerts,
            "send_just_player": send_just_player,
            "max_users": MAX_USERS,
        }

        return render(request, "quiz/quiz.html", context)


class HealthView(View):
    """Health check that also keeps the fallback list in the cache.

    Fetching przemub's list on every check means it is refreshed soon
    after it expires, so users rarely hit a 503 waiting for it. Failing
    to get it does not make the app unhealthy, but Redis being down does.
    """

    def get(self, request):
        try:
            UserThemesView._get_user_themes("przemub", [1, 2])
        except (TaskStatus, MyanimelistException) as e:
            logger.info("Fallback list not ready: %s", e)

        return HttpResponse("OK", content_type="text/plain")
