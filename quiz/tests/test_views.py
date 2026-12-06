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
from collections import Counter
from html.parser import HTMLParser
from unittest import mock

from django.test import Client, SimpleTestCase, override_settings

from quiz.mal import MyanimelistException
from quiz.views import (
    MAX_LAST_CHOSEN,
    MAX_USERS,
    TaskStatus,
    UserThemesView,
    parse_users,
)
from quiz.lyrics import cache_candidates
from quiz.tests.helpers import (
    fake_votes_db,
    make_candidate,
    make_theme,
    needs_fakeredis,
)


class ChooseThemeTestCase(SimpleTestCase):
    """Tests for the repeat-avoidance algorithm in _choose_theme."""

    def test_picks_from_available(self):
        """Chosen theme is one of the available themes."""
        themes = [make_theme(1), make_theme(2), make_theme(3)]
        last_chosen = []
        theme = UserThemesView._choose_theme(themes, last_chosen)
        self.assertIn(theme["id"], {1, 2, 3})
        self.assertEqual(last_chosen, [theme["id"]])

    def test_avoids_recently_played(self):
        """Recently played themes (within window) are skipped."""
        themes = [make_theme(1), make_theme(2), make_theme(3), make_theme(4)]
        # Window = 4 // 2 = 2, so IDs 3 and 4 are excluded
        last_chosen = [3, 4]
        theme = UserThemesView._choose_theme(themes, last_chosen)
        self.assertIn(theme["id"], {1, 2})

    def test_exhausted_falls_back_to_full_list(self):
        """When all themes are in last_chosen, still picks one."""
        themes = [make_theme(1), make_theme(2)]
        # Window = 2 // 2 = 1, only last entry (2) excluded → picks 1
        last_chosen = [1, 2]
        theme = UserThemesView._choose_theme(themes, last_chosen)
        self.assertEqual(theme["id"], 1)

    def test_single_theme_zero_window(self):
        """With 1 theme, window is 0 so it's always pickable."""
        themes = [make_theme(1)]
        last_chosen = [1]
        theme = UserThemesView._choose_theme(themes, last_chosen)
        self.assertEqual(theme["id"], 1)

    def test_window_is_half_of_themes(self):
        """Exclusion window is len(themes) // 2."""
        themes = [make_theme(i) for i in range(1, 11)]  # 10 themes
        # Window = 5, so IDs 6-10 are excluded
        last_chosen = [6, 7, 8, 9, 10]
        theme = UserThemesView._choose_theme(themes, last_chosen)
        self.assertIn(theme["id"], {1, 2, 3, 4, 5})

    def test_foreign_ids_ignored(self):
        """IDs from other users' themes don't affect filtering."""
        themes = [make_theme(1), make_theme(2)]
        last_chosen = [99, 100]
        theme = UserThemesView._choose_theme(themes, last_chosen)
        self.assertIn(theme["id"], {1, 2})

    def test_appends_choice_to_last_chosen(self):
        """Chosen theme ID is appended to last_chosen in place."""
        themes = [make_theme(1)]
        last_chosen = [5, 6, 7]
        UserThemesView._choose_theme(themes, last_chosen)
        self.assertEqual(last_chosen, [5, 6, 7, 1])

    def test_never_falls_back_with_more_than_3_themes(self):
        """With >3 themes, new_themes is never empty regardless of last_chosen."""
        for size in [4, 5, 10, 50]:
            themes = [make_theme(i) for i in range(1, size + 1)]
            # Worst case: last_chosen contains all theme IDs
            last_chosen = list(range(1, size + 1))
            with self.assertNoLogs(level="WARNING"):
                UserThemesView._choose_theme(themes, last_chosen)

    def test_small_list_may_fall_back(self):
        """With <=3 themes, falling back is acceptable (no warning)."""
        for size in [1, 2, 3]:
            themes = [make_theme(i) for i in range(1, size + 1)]
            last_chosen = list(range(1, size + 1))
            # Should not log a warning even if fallback triggers
            theme = UserThemesView._choose_theme(themes, last_chosen)
            self.assertIn(theme["id"], set(range(1, size + 1)))


class ApplyThemesFiltersTestCase(SimpleTestCase):
    """Tests for _apply_themes_filters."""

    def test_openings_only(self):
        """Only OPs are returned when endings=False."""
        themes = [make_theme(1, type="OP"), make_theme(2, type="ED")]
        result = UserThemesView._apply_themes_filters(
            themes, openings=True, endings=False, spoilers=True, nsfw=True, karaoke=False
        )
        self.assertEqual([t["id"] for t in result], [1])

    def test_endings_only(self):
        """Only EDs are returned when openings=False."""
        themes = [make_theme(1, type="OP"), make_theme(2, type="ED")]
        result = UserThemesView._apply_themes_filters(
            themes, openings=False, endings=True, spoilers=True, nsfw=True, karaoke=False
        )
        self.assertEqual([t["id"] for t in result], [2])

    def test_both_types(self):
        """Both OPs and EDs are returned."""
        themes = [make_theme(1, type="OP"), make_theme(2, type="ED")]
        result = UserThemesView._apply_themes_filters(
            themes, openings=True, endings=True, spoilers=True, nsfw=True, karaoke=False
        )
        self.assertEqual([t["id"] for t in result], [1, 2])

    def test_exclude_spoilers(self):
        """Spoiler entries are removed when spoilers=False."""
        themes = [make_theme(1, spoiler=False), make_theme(2, spoiler=True)]
        result = UserThemesView._apply_themes_filters(
            themes, openings=True, endings=True, spoilers=False, nsfw=True, karaoke=False
        )
        self.assertEqual([t["id"] for t in result], [1])

    def test_exclude_nsfw(self):
        """NSFW entries are removed when nsfw=False."""
        themes = [make_theme(1, nsfw=False), make_theme(2, nsfw=True)]
        result = UserThemesView._apply_themes_filters(
            themes, openings=True, endings=True, spoilers=True, nsfw=False, karaoke=False
        )
        self.assertEqual([t["id"] for t in result], [1])

    def test_karaoke_only(self):
        """Only themes with lyrics videos are kept when karaoke=True."""
        themes = [make_theme(1, lyrics=True), make_theme(2, lyrics=False)]
        result = UserThemesView._apply_themes_filters(
            themes, openings=True, endings=True, spoilers=True, nsfw=True, karaoke=True
        )
        self.assertEqual([t["id"] for t in result], [1])

    def test_exclude_entries_without_videos(self):
        """Entries with no videos are removed, and so are themes left empty."""
        with_video = make_theme(1)
        partial = make_theme(2)
        partial["animethemeentries"].append(
            {"spoiler": False, "nsfw": False, "videos": []}
        )
        no_videos = make_theme(3)
        no_videos["animethemeentries"][0]["videos"] = []

        result = UserThemesView._apply_themes_filters(
            [with_video, partial, no_videos],
            openings=True, endings=True, spoilers=True, nsfw=True, karaoke=False,
        )

        self.assertEqual([t["id"] for t in result], [1, 2])
        self.assertEqual(len(result[1]["animethemeentries"]), 1)

    def test_all_filtered_out(self):
        """Returns empty list when no themes match filters."""
        themes = [make_theme(1, type="ED")]
        result = UserThemesView._apply_themes_filters(
            themes, openings=True, endings=False, spoilers=True, nsfw=True, karaoke=False
        )
        self.assertEqual(result, [])


def _playable_theme(id, type="OP"):
    theme = make_theme(id, type=type)
    theme.update(anime_title="Anime", slug=f"{type}1")
    return theme


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    # The manifest only exists after collectstatic.
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    },
)
class ViewTestCase(SimpleTestCase):
    """Requests the quiz view with _get_user_themes mocked out."""

    def get(self, get_user_themes, params, lyrics=None, candidates=None):
        if lyrics is not None:
            candidates = [make_candidate(1, lyrics)]
        with mock.patch.object(
            UserThemesView,
            "_get_user_themes",
            staticmethod(get_user_themes),
        ), mock.patch("quiz.views.find_cached_candidates", return_value=candidates):
            return self.client.get("/", params)


class AlertEscapingTestCase(ViewTestCase):
    """Usernames shown in alerts must be HTML-escaped."""

    PAYLOAD = "<img src=x onerror=alert(1)>"

    def test_username_is_escaped(self):
        requested = []

        def get_user_themes(user, _statuses):
            requested.append(user)
            return [_playable_theme(1)]

        response = self.get(get_user_themes, {"user": self.PAYLOAD})

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.PAYLOAD.encode(), response.content)
        self.assertContains(
            response, "&lt;img src=x onerror=alert(1)&gt; is not a valid MAL username."
        )
        self.assertEqual(requested, ["przemub"])


class ParseUsersTestCase(SimpleTestCase):
    def test_normalises_and_deduplicates(self):
        users, alerts = parse_users([" Przemub ", "przemub", "PRZEMUB", "", "other_user-1"])

        self.assertEqual(users, ["przemub", "other_user-1"])
        self.assertEqual(alerts, [])

    def test_rejects_invalid(self):
        users, alerts = parse_users(["ok", "a", "x" * 17, "a/../b", "with space"])

        self.assertEqual(users, ["ok"])
        self.assertEqual(
            alerts,
            [
                "a is not a valid MAL username.",
                f"{'x' * 17} is not a valid MAL username.",
                "a/../b is not a valid MAL username.",
                "with space is not a valid MAL username.",
            ],
        )

    def test_caps_number_of_users(self):
        users, alerts = parse_users([f"user{i}" for i in range(MAX_USERS + 5)])

        self.assertEqual(users, [f"user{i}" for i in range(MAX_USERS)])
        self.assertEqual(alerts, [f"Only the first {MAX_USERS} MAL lists are used."])


class LastChosenTestCase(ViewTestCase):
    def test_keeps_only_most_recent(self):
        session = self.client.session
        session["last_chosen"] = list(range(1000, 1000 + MAX_LAST_CHOSEN + 50))
        session.save()

        self.get(lambda _user, _statuses: [_playable_theme(1)], {"user": "someone"})

        last_chosen = self.client.session["last_chosen"]
        self.assertEqual(len(last_chosen), MAX_LAST_CHOSEN)
        self.assertEqual(last_chosen[-1], 1)
        self.assertEqual(last_chosen[0], 1000 + 51)


class LyricsEscapingTestCase(ViewTestCase):
    """Lyrics are plain text: escaped, with newlines shown as line breaks."""

    def test_lyrics_are_escaped(self):
        response = self.get(
            lambda _user, _statuses: [_playable_theme(1)],
            {"user": "someone"},
            lyrics="<b>love</b> <3\nsecond line",
        )

        self.assertContains(
            response, "&lt;b&gt;love&lt;/b&gt; &lt;3<br>second line"
        )


@needs_fakeredis
class LyricsVoteTestCase(ViewTestCase):
    """Users vote for the right lyrics among the candidates of a song."""

    CANDIDATES = [
        make_candidate(10, "ours"),
        make_candidate(20, "theirs", track="<i>Song</i>"),
    ]

    def setUp(self):
        patcher = fake_votes_db()
        patcher.start()
        self.addCleanup(patcher.stop)
        cache_candidates(1, self.CANDIDATES)

    def vote(self, candidate):
        return self.client.post("/lyrics/1/vote", {"candidate": candidate})

    def quiz_page(self):
        return self.get(
            lambda _user, _statuses: [_playable_theme(1)],
            {"user": "someone"},
            candidates=self.CANDIDATES,
        )

    def test_page_offers_other_candidates(self):
        response = self.quiz_page()

        self.assertContains(response, "Other candidates?")
        self.assertContains(response, 'action="/lyrics/1/vote"')
        self.assertContains(response, "&lt;i&gt;Song&lt;/i&gt;")

    def test_links_to_shown_lyrics(self):
        self.vote(20)

        response = self.quiz_page()

        self.assertContains(response, 'href="https://lrclib.net/tracks/20"')

    def test_links_to_lrclib_without_lyrics(self):
        response = self.get(
            lambda _user, _statuses: [_playable_theme(1)],
            {"user": "someone"},
            candidates=[],
        )

        self.assertContains(response, 'href="https://lrclib.net/"')

    def test_single_candidate_is_not_votable(self):
        response = self.get(
            lambda _user, _statuses: [_playable_theme(1)],
            {"user": "someone"},
            lyrics="ours",
        )

        self.assertNotContains(response, "Other candidates?")

    def test_vote_changes_lyrics(self):
        response = self.vote(20)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your vote")
        self.assertIn("theirs", response.context["lyrics"])

    def test_vote_moves_within_session(self):
        """The next vote of the same user replaces theirs."""
        self.vote(20)
        response = self.vote(10)

        self.assertEqual(response.context["lyrics"], "ours")
        self.assertEqual(
            [c["votes"] for c in response.context["candidates"]], [1, 0]
        )

    def test_tie_restores_automatic_pick(self):
        self.vote(20)
        self.client.cookies.clear()

        response = self.vote(10)

        self.assertEqual(response.context["lyrics"], "ours")

    def test_page_shows_voted_lyrics(self):
        self.vote(20)

        response = self.quiz_page()

        self.assertContains(response, "theirs")
        self.assertEqual(response.context["lyrics"], "theirs")

    def test_unknown_candidate(self):
        self.assertEqual(self.vote(99).status_code, 400)
        self.assertEqual(self.vote("x").status_code, 400)

    def test_song_not_searched_yet(self):
        response = self.client.post("/lyrics/2/vote", {"candidate": 10})

        self.assertEqual(response.status_code, 400)

    def test_requires_csrf_token(self):
        self.client = Client(enforce_csrf_checks=True)

        self.assertEqual(self.vote(20).status_code, 403)


class _IdCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = Counter()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name == "id":
                self.ids[value] += 1


class PageMarkupTestCase(ViewTestCase):
    def test_ids_are_unique(self):
        """Duplicate ids break labels and getElementById."""
        response = self.get(
            lambda _user, _statuses: [_playable_theme(1)], {"user": "someone"}
        )
        collector = _IdCollector()
        collector.feed(response.content.decode())

        duplicates = {i: n for i, n in collector.ids.items() if n > 1}
        self.assertEqual(duplicates, {})

    def test_user_limit_passed_to_page(self):
        response = self.get(
            lambda _user, _statuses: [_playable_theme(1)], {"user": "someone"}
        )

        self.assertContains(response, f'data-max-users="{MAX_USERS}"')


class UserChoiceTestCase(ViewTestCase):
    def test_stops_at_first_user_with_songs(self):
        with mock.patch.object(
            UserThemesView,
            "_apply_themes_filters",
            wraps=UserThemesView._apply_themes_filters,
        ) as apply_filters:
            response = self.get(
                lambda _user, _statuses: [_playable_theme(1)],
                {"user": ["first", "second", "third"]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(apply_filters.call_count, 1)


class FallbackTestCase(ViewTestCase):
    """Falling back to przemub's list must not crash the view."""

    def test_fallback_empty_after_filtering(self):
        """Only endings requested, but every list has only openings."""
        response = self.get(
            lambda _user, _statuses: [_playable_theme(1, type="OP")],
            {"user": "someone", "default": "no", "t-ed": "on"},
        )

        self.assertContains(
            response, "No songs match the selected filters.", status_code=404
        )

    def test_fallback_mal_error(self):
        """MAL fails for both the user and the przemub fallback."""
        def get_user_themes(user, _statuses):
            raise MyanimelistException(f"Failed to download user {user} from MAL.")

        response = self.get(get_user_themes, {"user": "someone"})

        self.assertContains(
            response, "Failed to download user przemub from MAL.", status_code=503
        )


class RobotsTxtTestCase(SimpleTestCase):
    def test_served_as_plain_text(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain")


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class HealthViewTestCase(SimpleTestCase):
    def head(self, side_effect=None):
        with mock.patch.object(
            UserThemesView, "_get_user_themes", side_effect=side_effect
        ) as get_user_themes:
            response = self.client.head("/healthz")
        return response, get_user_themes

    def test_warms_fallback_list(self):
        response, get_user_themes = self.head()

        self.assertEqual(response.status_code, 200)
        get_user_themes.assert_called_once_with("przemub", [1, 2])
        self.assertNotIn("sessionid", response.cookies)

    def test_healthy_while_fallback_list_is_not_ready(self):
        for error in (
            TaskStatus("User przemub has been enqueued just now."),
            MyanimelistException("Failed to download user przemub from MAL."),
        ):
            response, _ = self.head(side_effect=error)
            self.assertEqual(response.status_code, 200)

    def test_unhealthy_without_cache(self):
        self.client.raise_request_exception = False
        response, _ = self.head(side_effect=ConnectionError("Redis is down"))
        self.assertEqual(response.status_code, 500)

