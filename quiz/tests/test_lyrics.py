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
from django.test import SimpleTestCase

from quiz.lyrics import choose, clear_votes, get_votes, vote
from quiz.tests.helpers import fake_votes_db, make_candidate, needs_fakeredis

CANDIDATES = [make_candidate(10, "ours"), make_candidate(20), make_candidate(30)]


class ChooseTestCase(SimpleTestCase):
    def test_first_candidate_without_votes(self):
        self.assertEqual(choose(CANDIDATES, {}), CANDIDATES[0])

    def test_most_votes_win(self):
        self.assertEqual(choose(CANDIDATES, {10: 1, 20: 1, 30: 2}), CANDIDATES[2])

    def test_tie_goes_to_the_earlier_candidate(self):
        """A wrong vote is undone by the next vote for the automatic pick."""
        self.assertEqual(choose(CANDIDATES, {10: 1, 20: 1}), CANDIDATES[0])
        self.assertEqual(choose(CANDIDATES, {20: 1, 30: 1}), CANDIDATES[1])

    def test_ignores_votes_for_former_candidates(self):
        self.assertEqual(choose(CANDIDATES, {99: 5}), CANDIDATES[0])

    def test_no_candidates(self):
        self.assertIsNone(choose([], {}))


@needs_fakeredis
class VoteTestCase(SimpleTestCase):
    def setUp(self):
        patcher = fake_votes_db()
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_first_vote(self):
        vote(1, 20, None)
        self.assertEqual(get_votes(1), {20: 1})

    def test_moving_a_vote(self):
        vote(1, 20, None)
        vote(1, 30, 20)
        self.assertEqual(get_votes(1), {20: 0, 30: 1})

    def test_same_vote_twice_counts_once(self):
        vote(1, 20, None)
        vote(1, 20, 20)
        self.assertEqual(get_votes(1), {20: 1})

    def test_moving_a_cleared_vote_does_not_go_negative(self):
        vote(1, 20, None)
        clear_votes(1)
        vote(1, 30, 20)
        self.assertEqual(get_votes(1), {20: 0, 30: 1})

    def test_songs_are_separate(self):
        vote(1, 20, None)
        self.assertEqual(get_votes(2), {})
