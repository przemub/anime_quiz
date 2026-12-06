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
from unittest import TestCase, mock

from quiz.lrclib import search_lyrics, LrclibTryLater


def make_response(status_code=200, json=None, headers=None):
    response = mock.Mock(status_code=status_code, headers=headers or {})
    response.json.return_value = json if json is not None else []
    return response


def make_result(lyrics, instrumental=False):
    return {"plainLyrics": lyrics, "instrumental": instrumental}


@mock.patch("quiz.lrclib.SESSION.get")
class SearchLyricsTestCase(TestCase):
    def test_prefers_romaji(self, get):
        """Romaji lyrics are chosen over kanji/kana ones."""
        get.return_value = make_response(json=[
            make_result("強くなれる理由を知った"),
            make_result("Tsuyoku nareru riyuu wo shitta"),
        ])
        self.assertEqual(
            search_lyrics("Gurenge", ["LiSA"]),
            "Tsuyoku nareru riyuu wo shitta",
        )

    def test_prefers_japanese_over_english(self, get):
        """Kanji/kana lyrics are chosen over English versions."""
        get.return_value = make_response(json=[
            make_result("Couldn't beat her smile; it stirred up all the media"),
            make_result("無敵の笑顔で荒らすメディア"),
        ])
        self.assertEqual(
            search_lyrics("Idol", ["YOASOBI"]), "無敵の笑顔で荒らすメディア"
        )

    def test_prefers_romaji_over_english(self, get):
        """Romaji lyrics are chosen over English versions."""
        get.return_value = make_response(json=[
            make_result("Couldn't beat her smile; it stirred up all the media"),
            make_result("Muteki no egao de arasu media"),
        ])
        self.assertEqual(
            search_lyrics("Idol", ["YOASOBI"]), "Muteki no egao de arasu media"
        )

    def test_skips_instrumental_and_empty(self, get):
        """Instrumental and lyric-less results are ignored."""
        get.return_value = make_response(json=[
            make_result("La la la", instrumental=True),
            make_result(None),
        ])
        self.assertIsNone(search_lyrics("Gurenge", ["LiSA"]))

    def test_falls_back_to_free_text_query(self, get):
        """Free-text query is tried when the field search finds nothing."""
        get.side_effect = [
            make_response(json=[]),
            make_response(json=[make_result("Lyrics")]),
        ]
        self.assertEqual(search_lyrics("Gurenge", ["LiSA"]), "Lyrics")
        self.assertEqual(
            get.call_args_list[1].kwargs["params"], {"q": "Gurenge LiSA"}
        )

    def test_no_artists(self, get):
        """Without artists, nothing is queried to avoid wrong matches."""
        self.assertIsNone(search_lyrics("Gurenge", []))
        get.assert_not_called()

    def test_throttled(self, get):
        """429 is reported with the server's Retry-After."""
        get.return_value = make_response(429, headers={"Retry-After": "15"})
        with self.assertRaises(LrclibTryLater) as cm:
            search_lyrics("Gurenge", ["LiSA"])
        self.assertEqual(cm.exception.retry_after, 15)

    def test_down_waits_at_least_10_secs(self, get):
        """Very short Retry-After values are raised to 10 seconds."""
        get.return_value = make_response(503, headers={"Retry-After": "1"})
        with self.assertRaises(LrclibTryLater) as cm:
            search_lyrics("Gurenge", ["LiSA"])
        self.assertEqual(cm.exception.retry_after, 10)
