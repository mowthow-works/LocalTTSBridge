#!/usr/bin/env python3
"""Unit tests for LocalTTSBridge text_normalizer.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from text_normalizer import TextNormalizer, int_to_kana


DICT_PATH = Path(__file__).resolve().parent / "pronunciation.json"


class TestTextNormalizer(unittest.TestCase):
    def setUp(self) -> None:
        self.norm = TextNormalizer(DICT_PATH)

    def test_integers_and_sound_changes(self) -> None:
        self.assertEqual(int_to_kana(0), "ぜろ")
        self.assertEqual(int_to_kana(300), "さんびゃく")
        self.assertEqual(int_to_kana(600), "ろっぴゃく")
        self.assertEqual(int_to_kana(800), "はっぴゃく")
        self.assertEqual(int_to_kana(1000), "せん")
        self.assertEqual(int_to_kana(3000), "さんぜん")
        self.assertEqual(int_to_kana(8000), "はっせん")
        self.assertEqual(int_to_kana(2026), "にせんにじゅうろく")

    def test_dates_and_times(self) -> None:
        self.assertEqual(
            self.norm.normalize("2026/11/29 14:30に会議です。"),
            "にせんにじゅうろくねんじゅういちがつにじゅうくにち じゅうよじさんじゅっぷんに会議です。",
        )
        self.assertEqual(
            self.norm.normalize("4月1日の9:05です。"),
            "しがつついたちのくじごふんです。",
        )
        self.assertEqual(
            self.norm.normalize("7月20日の19:01です。"),
            "しちがつはつかのじゅうくじいっぷんです。",
        )

    def test_counters_and_units(self) -> None:
        self.assertEqual(
            self.norm.normalize("リンゴを3個、1,200円で買いました。"),
            "リンゴをさんこ、せんにひゃくえんで買いました。",
        )
        self.assertEqual(
            self.norm.normalize("参加者は2人、1回目は60%です。"),
            "参加者はふたり、いっかい目はろくじゅっぱーせんとです。",
        )
        self.assertEqual(
            self.norm.normalize("気温は25.5℃、VRAMは4GBです。"),
            "気温はにじゅうごてんごど、ブイラムはよんぎがばいとです。",
        )

    def test_english_and_acronyms(self) -> None:
        self.assertEqual(
            self.norm.normalize("M5Stack CoreS3でWi-FiとAIとTTSを動かします。"),
            "エムファイブスタック コアエススリーでワイファイとエーアイとティーティーエスを動かします。",
        )
        self.assertEqual(
            self.norm.normalize("GPIOとPWMはOKです。"),
            "ジーピーアイオーとピーダブリューエムはオーケーです。",
        )
        self.assertEqual(
            self.norm.normalize("Irodori-TTS v4.1を使います。"),
            "イロドリティーティーエス ばーじょんよんてんいちを使います。",
        )

    def test_markdown_and_fullwidth(self) -> None:
        self.assertEqual(
            self.norm.normalize("**重要**: `API`のURLはhttps://example.comです。"),
            "重要: エーピーアイのユーアールエルはユーアールエルです。",
        )
        self.assertEqual(
            self.norm.normalize("１４時３０分、ＡＩテスト"),
            "じゅうよじさんじゅっぷん、エーアイテスト",
        )

    def test_hot_reload_dictionary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dict.json"
            p.write_text(json.dumps({"FOOBAR": "フーバー"}), encoding="utf-8")
            n = TextNormalizer(p)
            self.assertEqual(n.normalize("FOOBARテスト"), "フーバーテスト")
            p.write_text(json.dumps({"FOOBAR": "フーバーカイ"}), encoding="utf-8")
            # Force mtime bump in case filesystem resolution is coarse
            import os
            st = p.stat()
            os.utime(p, (st.st_atime + 2, st.st_mtime + 2))
            self.assertEqual(n.normalize("FOOBARテスト"), "フーバーカイテスト")

    def test_emotion_tag_stripping_and_safe_exclusions(self) -> None:
        # Lowercase ASCII + underscore tags are stripped
        self.assertEqual(
            self.norm.normalize("[happy] こんにちは [soft_laugh]"),
            "こんにちは",
        )
        self.assertEqual(
            self.norm.normalize("<whisper>ないしょの話</whisper>"),
            "ないしょの話",
        )
        # Tag-only text normalizes to empty string
        self.assertEqual(self.norm.normalize("[happy] <sigh>"), "")

        # Uppercase markers, digits, and Japanese parenthetical expressions must NOT be stripped
        res = self.norm.normalize("[TODO] 確認 [0] です(笑)")
        self.assertIn("[", res)
        self.assertIn("ぜろ", res)
        self.assertIn("(笑)", res)

        # Markdown links with lowercase label must still preserve link text
        self.assertEqual(
            self.norm.normalize("[docs](https://example.com)を見てね"),
            "docsを見てね",
        )


if __name__ == "__main__":
    unittest.main()
