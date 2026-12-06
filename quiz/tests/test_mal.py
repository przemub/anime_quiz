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

import requests
from django.test import SimpleTestCase

from quiz.mal import (
    MAL_ATTEMPTS,
    MAL_TIMEOUT,
    MyanimelistException,
    filter_mal,
    get_mal_part,
)


def _response(status_code: int, content: bytes) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    return response


OK = _response(200, b'[{"anime_id": 1}]')


@mock.patch("quiz.mal.time.sleep")
@mock.patch("quiz.mal.requests.get")
class GetMalPartTestCase(SimpleTestCase):
    """MAL failures are retried if transient and surface as MyanimelistException."""

    def assertFailsAfter(self, get, attempts):
        with self.assertRaisesMessage(
            MyanimelistException, "Failed to download user user from MAL."
        ):
            get_mal_part("user")
        self.assertEqual(get.call_count, attempts)

    def test_success(self, get, sleep):
        get.return_value = OK
        self.assertEqual(get_mal_part("user"), [{"anime_id": 1}])
        self.assertEqual(get.call_args.kwargs["timeout"], MAL_TIMEOUT)
        sleep.assert_not_called()

    def test_user_does_not_exist(self, get, sleep):
        get.return_value = _response(400, b'{"errors": []}')
        with self.assertRaisesMessage(
            MyanimelistException, "User user does not exist on MAL."
        ):
            get_mal_part("user")
        self.assertEqual(get.call_count, 1)

    def test_forbidden_is_not_retried(self, get, sleep):
        """E.g. a private list."""
        get.return_value = _response(403, b"<html>Forbidden</html>")
        self.assertFailsAfter(get, 1)

    def test_empty_200_is_retried(self, get, sleep):
        """Issue #9: MAL sometimes returns an empty body with a 200 status."""
        get.side_effect = [_response(200, b""), OK]
        self.assertEqual(get_mal_part("user"), [{"anime_id": 1}])
        sleep.assert_called_once()

    def test_server_error_is_retried(self, get, sleep):
        get.side_effect = [_response(503, b"<html>Down</html>"), OK]
        self.assertEqual(get_mal_part("user"), [{"anime_id": 1}])

    def test_network_error_is_retried(self, get, sleep):
        get.side_effect = [requests.ConnectionError("connection refused"), OK]
        self.assertEqual(get_mal_part("user"), [{"anime_id": 1}])

    def test_gives_up_with_backoff(self, get, sleep):
        get.return_value = _response(200, b"")
        self.assertFailsAfter(get, MAL_ATTEMPTS)
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(len(delays), MAL_ATTEMPTS - 1)
        self.assertEqual(delays, sorted(delays))


def _mal_entry(anime_id: int, status: int, start_date="01-01-20") -> dict:
    return {
        "anime_id": anime_id,
        "anime_title": f"Anime {anime_id}",
        "status": status,
        "score": 0,
        "priority_string": "Low",
        "anime_start_date_string": start_date,
    }


class FilterMalTestCase(SimpleTestCase):
    def test_keeps_only_given_statuses(self):
        data = [_mal_entry(1, status=1), _mal_entry(2, status=2), _mal_entry(3, status=4)]

        self.assertEqual(filter_mal(data, [1, 4]), [(1, "Anime 1"), (3, "Anime 3")])
        self.assertEqual(filter_mal(data, [2]), [(2, "Anime 2")])

    def test_skips_unreleased(self):
        data = [_mal_entry(1, status=6, start_date=None)]

        self.assertEqual(filter_mal(data, [6]), [])
