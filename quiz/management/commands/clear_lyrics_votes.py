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
from django.core.management.base import BaseCommand

from quiz.lyrics import clear_votes, get_votes


class Command(BaseCommand):
    help = "Show or delete users' votes on the lyrics of a song."

    def add_arguments(self, parser):
        parser.add_argument("song_id", type=int, help="AnimeThemes song id")
        parser.add_argument(
            "--list", action="store_true", dest="list_only", help="Only show the votes."
        )

    def handle(self, *args, song_id, list_only, **options):
        votes = get_votes(song_id)
        for lrclib_id, count in sorted(votes.items(), key=lambda v: -v[1]):
            self.stdout.write(f"{lrclib_id}: {count}")
        if not list_only:
            clear_votes(song_id)
            self.stdout.write(f"Deleted {len(votes)} candidates' votes.")
