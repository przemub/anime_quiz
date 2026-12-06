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
import itertools
from unittest import TestCase, mock

from quiz.lrclib import MAX_CANDIDATES, LrclibTryLater, search_candidates

_ids = itertools.count(1)


def make_response(status_code=200, json=None, headers=None):
    response = mock.Mock(status_code=status_code, headers=headers or {})
    response.json.return_value = json if json is not None else []
    return response


def make_result(lyrics, track="Gurenge", artist="LiSA", instrumental=False):
    return {
        "id": next(_ids),
        "trackName": track,
        "artistName": artist,
        "plainLyrics": lyrics,
        "instrumental": instrumental,
    }


def search_lyrics(song_title, artists):
    """Lyrics of the best candidate, or None."""
    candidates = search_candidates(song_title, artists)
    return candidates[0]["lyrics"] if candidates else None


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
            make_result(
                "Couldn't beat her smile; it stirred up all the media",
                "Idol", "YOASOBI",
            ),
            make_result("無敵の笑顔で荒らすメディア", "Idol", "YOASOBI"),
        ])
        self.assertEqual(
            search_lyrics("Idol", ["YOASOBI"]), "無敵の笑顔で荒らすメディア"
        )

    def test_prefers_romaji_over_english(self, get):
        """Romaji lyrics are chosen over English versions."""
        get.return_value = make_response(json=[
            make_result(
                "Couldn't beat her smile; it stirred up all the media",
                "Idol", "YOASOBI",
            ),
            make_result("Muteki no egao de arasu media", "Idol", "YOASOBI"),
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

    def test_prefers_romaji_over_other_languages(self, get):
        """Latin-script translations do not count as romaji."""
        get.return_value = make_response(json=[
            make_result("Esta página de depuración muestra"),
            make_result("強くなれる理由を知った"),
        ])
        self.assertEqual(
            search_lyrics("Gurenge", ["LiSA"]), "強くなれる理由を知った"
        )

    def test_rejects_other_track_from_album_named_after_song(self, get):
        """Free-text search matches albums, e.g. a B-side of the single."""
        get.return_value = make_response(json=[
            make_result(
                "夢を繋いだ 時の誘惑", "Another Heaven", "Kanako Itou"
            ),
        ])
        self.assertIsNone(
            search_lyrics("Sky Clad no Kansokusha", ["Kanako Itou"])
        )

    def test_matches_japanese_track_name(self, get):
        """A track name in kanji matches its romanized title."""
        get.return_value = make_response(json=[
            make_result(
                "定めに従えない 禁断の実", "麗しきセデュース",
                "PHANTASM (Sakakibara Yui)",
            ),
            make_result(
                "規制された視界 無慈悲なる", "刻司ル十二ノ盟約",
                "PHANTASM (Sakakibara Yui)",
            ),
        ])
        self.assertEqual(
            search_lyrics("Toki Tsukasadoru Juuni no Meiyaku", ["Yui Sakakibara"]),
            "規制された視界 無慈悲なる",
        )

    def test_skips_off_vocal_versions(self, get):
        """Off vocal versions are skipped even if they have lyrics."""
        get.return_value = make_response(json=[
            make_result("Lyrics", "Gurenge (Off Vocal)"),
        ])
        self.assertIsNone(search_lyrics("Gurenge", ["LiSA"]))

    def test_ignores_title_suffix(self, get):
        """Suffixes like "(TV Size)" do not prevent a match."""
        get.return_value = make_response(json=[
            make_result("Lyrics", "Gurenge (TV Size)"),
        ])
        self.assertEqual(search_lyrics("Gurenge", ["LiSA"]), "Lyrics")

    def test_free_text_query_checks_artist(self, get):
        """Covers by other artists found by free text are skipped."""
        get.side_effect = [
            make_response(json=[]),
            make_response(json=[
                make_result("Su e giù", "Hacking to the Gate", "Shoujy"),
                make_result(
                    "数十億もの 鼓動の数さえ", "Hacking to the Gate",
                    "Kanako Itō (いとう かなこ)",
                ),
            ]),
        ]
        self.assertEqual(
            search_lyrics("Hacking to the Gate", ["Kanako Itou"]),
            "数十億もの 鼓動の数さえ",
        )

    def test_falls_back_to_artist_query(self, get):
        """Searching by the artist finds titles spelled differently."""
        get.side_effect = [
            make_response(json=[]),
            make_response(json=[]),
            make_response(json=[]),
            make_response(json=[
                make_result(
                    "夢を繋いだ 時の誘惑", "Another Heaven", "Kanako Itou"
                ),
                make_result(
                    "過去は離れて行き", "Skyclad no kansokusha", "Kanako Ito"
                ),
            ]),
        ]
        self.assertEqual(
            search_lyrics("Sky Clad no Kansokusha", ["Kanako Itou"]),
            "過去は離れて行き",
        )
        self.assertEqual(
            get.call_args_list[3].kwargs["params"], {"q": "Kanako Itou"}
        )

    def test_prefers_lyrics_most_entries_agree_on(self, get):
        """Mislabelled entries lose to the version most entries share."""
        get.return_value = make_response(json=[
            make_result("流れる時間の中瞬く", "Alumina", "Nightmare"),
            make_result("誰にも見れないユメを見て", "Alumina", "Nightmare"),
            make_result("誰にも見れないユメを見て", "Alumina", "NIGHTMARE"),
        ])
        self.assertEqual(
            search_lyrics("Alumina", ["Nightmare"]), "誰にも見れないユメを見て"
        )

    def test_title_query_matches_character_credit(self, get):
        """Character songs credited in kanji are found by the title alone."""
        get.side_effect = [
            make_response(json=[]),
            make_response(json=[]),
            make_response(json=[
                make_result("Lyrics", "chocolate insomnia", "Monogatari Series"),
                make_result("Lyrics", "chocolate insomnia", "羽川翼(堀江由衣)"),
            ]),
        ]
        self.assertEqual(
            search_lyrics("chocolate insomnia", ["Yui Horie"]), "Lyrics"
        )
        self.assertEqual(
            get.call_args_list[2].kwargs["params"], {"q": "chocolate insomnia"}
        )

    def test_title_query_checks_artist(self, get):
        """Songs of the same title by other artists are skipped."""
        get.side_effect = [make_response(json=[])] + [
            make_response(json=[make_result("Lyrics", "Rain", "Someone Else")])
        ] * 3
        self.assertIsNone(search_lyrics("Rain", ["SID"]))

    def test_no_artists(self, get):
        """Without artists, nothing is queried to avoid wrong matches."""
        self.assertIsNone(search_lyrics("Gurenge", []))
        get.assert_not_called()

    def test_lists_other_candidates_best_first(self, get):
        """Every distinct matching entry is offered, ranked."""
        english = make_result(
            "Couldn't beat her smile; it stirred up all the media", "Idol", "YOASOBI"
        )
        kanji = make_result("無敵の笑顔で荒らすメディア", "Idol", "YOASOBI")
        get.return_value = make_response(json=[english, kanji])

        self.assertEqual(
            search_candidates("Idol", ["YOASOBI"]),
            [
                {
                    "id": kanji["id"],
                    "track": "Idol",
                    "artist": "YOASOBI",
                    "lyrics": "無敵の笑顔で荒らすメディア",
                },
                {
                    "id": english["id"],
                    "track": "Idol",
                    "artist": "YOASOBI",
                    "lyrics": "Couldn't beat her smile; it stirred up all the media",
                },
            ],
        )

    def test_lists_same_lyrics_once(self, get):
        """Entries with the same lyrics are offered once, the best ranked one."""
        first = make_result("Lyrics", "Gurenge")
        get.return_value = make_response(json=[
            first,
            make_result("Lyrics", "Gurenge (TV Size)"),
        ])

        self.assertEqual(
            [c["id"] for c in search_candidates("Gurenge", ["LiSA"])],
            [first["id"]],
        )

    def test_caps_candidates(self, get):
        """At most MAX_CANDIDATES entries are offered."""
        get.return_value = make_response(json=[
            make_result(f"Lyrics number {i}") for i in range(MAX_CANDIDATES + 3)
        ])

        self.assertEqual(
            len(search_candidates("Gurenge", ["LiSA"])), MAX_CANDIDATES
        )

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
