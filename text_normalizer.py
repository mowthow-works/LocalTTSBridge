#!/usr/bin/env python3
"""
Japanese text normalizer for TTS pre-processing (standard library only).

Converts numbers, dates, times, Japanese counters, units, Markdown symbols,
and English words/acronyms into natural Japanese kana readings so that
Japanese-specialized TTS models (such as Irodori-TTS) pronounce them cleanly.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ：／％．＋－",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz:/%.+-",
)

_DIGIT_KANA = ["ぜろ", "いち", "に", "さん", "よん", "ご", "ろく", "なな", "はち", "きゅう"]

_LETTER_KANA = {
    "A": "エー", "B": "ビー", "C": "シー", "D": "ディー", "E": "イー",
    "F": "エフ", "G": "ジー", "H": "エイチ", "I": "アイ", "J": "ジェイ",
    "K": "ケー", "L": "エル", "M": "エム", "N": "エヌ", "O": "オー",
    "P": "ピー", "Q": "キュー", "R": "アール", "S": "エス", "T": "ティー",
    "U": "ユー", "V": "ブイ", "W": "ダブリュー", "X": "エックス", "Y": "ワイ",
    "Z": "ゼット",
}

_DAY_SPECIAL = {
    1: "ついたち", 2: "ふつか", 3: "みっか", 4: "よっか", 5: "いつか",
    6: "むいか", 7: "なのか", 8: "ようか", 9: "ここのか", 10: "とおか",
    14: "じゅうよっか", 19: "じゅうくにち", 20: "はつか",
    24: "にじゅうよっか", 29: "にじゅうくにち",
}

_MONTH_SPECIAL = {
    4: "しがつ", 7: "しちがつ", 9: "くがつ",
}

_HOUR_SPECIAL = {
    4: "よじ", 7: "しちじ", 9: "くじ", 14: "じゅうよじ", 17: "じゅうしちじ",
    19: "じゅうくじ", 24: "にじゅうよじ",
}

_UNIT_MAP = [
    ("kHz", "きろへるつ"),
    ("MHz", "めがへるつ"),
    ("GHz", "ぎがへるつ"),
    ("Hz", "へるつ"),
    ("kbps", "きろびーぴーえす"),
    ("Mbps", "めがびーぴーえす"),
    ("Gbps", "ぎがびーぴーえす"),
    ("TB", "てらばいと"),
    ("GB", "ぎがばいと"),
    ("MB", "めがばいと"),
    ("KB", "きろばいと"),
    ("MiB", "めがばいと"),
    ("GiB", "ぎがばいと"),
    ("km", "きろめーとる"),
    ("cm", "せんちめーとる"),
    ("mm", "みりめーとる"),
    ("kg", "きろぐらむ"),
    ("mg", "みりぐらむ"),
    ("ms", "みりびょう"),
    ("mL", "みりりっとる"),
    ("ml", "みりりっとる"),
    ("℃", "ど"),
    ("°C", "ど"),
    ("%", "ぱーせんと"),
]


def int_to_kana(n: int) -> str:
    """Convert a non-negative integer into natural Japanese kana reading."""
    if n == 0:
        return "ぜろ"
    if n < 0:
        return "まいなす" + int_to_kana(-n)

    def under_10000(val: int) -> str:
        parts: list[str] = []
        th, rem = divmod(val, 1000)
        if th:
            if th == 1:
                parts.append("せん")
            elif th == 3:
                parts.append("さんぜん")
            elif th == 8:
                parts.append("はっせん")
            else:
                parts.append(_DIGIT_KANA[th] + "せん")
        hu, rem = divmod(rem, 100)
        if hu:
            if hu == 1:
                parts.append("ひゃく")
            elif hu == 3:
                parts.append("さんびゃく")
            elif hu == 6:
                parts.append("ろっぴゃく")
            elif hu == 8:
                parts.append("はっぴゃく")
            else:
                parts.append(_DIGIT_KANA[hu] + "ひゃく")
        te, on = divmod(rem, 10)
        if te:
            parts.append("じゅう" if te == 1 else _DIGIT_KANA[te] + "じゅう")
        if on:
            parts.append(_DIGIT_KANA[on])
        return "".join(parts)

    units = [
        (10**12, "ちょう"),
        (10**8, "おく"),
        (10**4, "まん"),
    ]
    out: list[str] = []
    rem = n
    for base, label in units:
        q, rem = divmod(rem, base)
        if q:
            out.append(under_10000(q) + label)
    if rem:
        out.append(under_10000(rem))
    return "".join(out)


def decimal_to_kana(num_str: str) -> str:
    """Convert integer or decimal string (with optional commas/sign) to Japanese kana."""
    s = num_str.replace(",", "").strip()
    prefix = ""
    if s.startswith("-"):
        prefix = "まいなす"
        s = s[1:]
    elif s.startswith("+"):
        prefix = "ぷらす"
        s = s[1:]
    if "." in s:
        int_part, frac_part = s.split(".", 1)
        int_kana = int_to_kana(int(int_part)) if int_part else "ぜろ"
        frac_kana = "".join(_DIGIT_KANA[int(ch)] for ch in frac_part if ch.isdigit())
        return f"{prefix}{int_kana}てん{frac_kana}"
    return prefix + int_to_kana(int(s))


def _minute_kana(n: int) -> str:
    if n == 0:
        return "ぜろふん"
    last = n % 10
    tens = n - last
    head = int_to_kana(tens) if tens else ""
    if last == 0:
        return head[:-3] + "じゅっぷん" if head.endswith("じゅう") else head + "ふん"
    if last == 1:
        return head + "いっぷん"
    if last == 3:
        return head + "さんぷん"
    if last == 4:
        return head + "よんぷん"
    if last == 6:
        return head + "ろっぷん"
    if last == 8:
        return head + "はっぷん"
    return head + _DIGIT_KANA[last] + "ふん"


def _counter_kana(n: int, counter: str) -> str:
    if counter == "月" and n in _MONTH_SPECIAL:
        return _MONTH_SPECIAL[n]
    if counter == "日" and n in _DAY_SPECIAL:
        return _DAY_SPECIAL[n]
    if counter == "時":
        if n in _HOUR_SPECIAL:
            return _HOUR_SPECIAL[n]
        return int_to_kana(n) + "じ"
    if counter == "分":
        return _minute_kana(n)
    if counter == "人":
        if n == 1:
            return "ひとり"
        if n == 2:
            return "ふたり"
        if n == 4:
            return "よにん"
        return int_to_kana(n) + "にん"
    if counter in ("歳", "才"):
        if n == 20:
            return "はたち"
        last = n % 10
        base = int_to_kana(n)
        if last == 1:
            return base[:-2] + "いっさい"
        if last == 8:
            return base[:-2] + "はっさい"
        if last == 0 and n > 0 and base.endswith("じゅう"):
            return base[:-3] + "じゅっさい"
        return base + "さい"

    suffix_map = {
        "年": "ねん",
        "月": "がつ",
        "日": "にち",
        "秒": "びょう",
        "円": "えん",
        "度": "ど",
        "代": "だい",
        "台": "だい",
        "枚": "まい",
        "件": "けん",
        "名": "めい",
        "番": "ばん",
        "章": "しょう",
        "話": "わ",
        "ページ": "ぺーじ",
    }
    if counter in suffix_map:
        return int_to_kana(n) + suffix_map[counter]

    # Sound-changing counters (個 / 回 / 階 / 本)
    last = n % 10
    base = int_to_kana(n)
    if counter in ("個", "回", "階"):
        sfx = {"個": "こ", "回": "かい", "階": "かい"}[counter]
        if counter == "階" and last == 3:
            return base + "がい"
        if last == 1:
            return base[:-2] + "いっ" + sfx
        if last == 6:
            return base[:-2] + "ろっ" + sfx
        if last == 8:
            return base[:-2] + "はっ" + sfx
        if last == 0 and n > 0 and base.endswith("じゅう"):
            return base[:-3] + "じゅっ" + sfx
        return base + sfx
    if counter == "本":
        if last == 1:
            return base[:-2] + "いっぽん"
        if last == 3:
            return base + "ぼん"
        if last == 6:
            return base[:-2] + "ろっぽん"
        if last == 8:
            return base[:-2] + "はっぽん"
        if last == 0 and n > 0 and base.endswith("じゅう"):
            return base[:-3] + "じゅっぽん"
        return base + "ほん"
    return base + counter


class TextNormalizer:
    """Normalize Japanese + English + numeric text for TTS with hot-reloading user dictionary."""

    def __init__(self, dict_path: Path | None = None) -> None:
        self.dict_path = dict_path
        self._dict_mtime: float = -1.0
        self._dict_entries: list[tuple[re.Pattern[str], str]] = []
        self._reload_dict_if_needed()

    def _reload_dict_if_needed(self) -> None:
        if not self.dict_path or not self.dict_path.exists():
            return
        try:
            mtime = self.dict_path.stat().st_mtime
        except OSError:
            return
        if mtime == self._dict_mtime:
            return
        try:
            with self.dict_path.open("r", encoding="utf-8") as f:
                raw: dict[str, Any] = json.load(f)
        except Exception:
            return

        pairs: list[tuple[str, str]] = []
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, str) or k.startswith("_"):
                continue
            k_norm = k.translate(_FULLWIDTH_TRANS).strip()
            if k_norm:
                pairs.append((k_norm, v))
        # Longer keys first so "Home Assistant" matches before "Home"
        pairs.sort(key=lambda kv: len(kv[0]), reverse=True)

        compiled: list[tuple[re.Pattern[str], str]] = []
        for key, reading in pairs:
            escaped = re.escape(key)
            # Use ASCII word boundary when key starts/ends with ASCII alnum
            prefix = r"(?<![A-Za-z0-9])" if re.match(r"^[A-Za-z0-9]", key) else ""
            suffix = r"(?![A-Za-z0-9])" if re.search(r"[A-Za-z0-9]$", key) else ""
            compiled.append((re.compile(f"{prefix}{escaped}{suffix}", re.IGNORECASE), reading))

        self._dict_entries = compiled
        self._dict_mtime = mtime

    def normalize(self, text: str) -> str:
        self._reload_dict_if_needed()
        s = text.strip()
        if not s:
            return s

        # 1. Clean Markdown links / URLs / emphasis / code ticks
        s = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", s)
        s = re.sub(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", "ユーアールエル", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
        s = re.sub(r"__([^_]+)__", r"\1", s)
        s = re.sub(r"(?m)^\s*#{1,6}\s+", "", s)

        # 1.5. Strip lowercase ASCII emotion/stage tags (e.g. [happy], [soft_laugh], <whisper>, </whisper>)
        # Restricted to [a-z_]{2,24} to avoid stripping legitimate markers such as [TODO], [0], or Japanese brackets.
        s = re.sub(r"\[[a-z_]{2,24}\]", "", s)
        s = re.sub(r"</?[a-z_]{2,24}>", "", s)
        s = re.sub(r"[ \t]{2,}", " ", s).strip()
        if not s:
            return ""

        # 2. Fullwidth alphanumerics & basic numeric symbols -> ASCII
        s = s.translate(_FULLWIDTH_TRANS)

        # 3. User pronunciation dictionary (English words, acronyms, product names)
        for pat, reading in self._dict_entries:
            s = pat.sub(reading, s)

        # 4. Version numbers like v4.1 or v2
        s = re.sub(
            r"(?<![A-Za-z0-9])[vV](\d+(?:\.\d+)*)(?![A-Za-z0-9])",
            lambda m: "ばーじょん" + "てん".join(int_to_kana(int(p)) for p in m.group(1).split(".")),
            s,
        )

        # 5. Date YYYY/MM/DD or YYYY-MM-DD
        def _repl_date(m: re.Match[str]) -> str:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return f"{int_to_kana(y)}ねん{_counter_kana(mo, '月')}{_counter_kana(d, '日')}"

        s = re.sub(r"(?<!\d)(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)", _repl_date, s)

        # 6. Time HH:MM(:SS)
        def _repl_time(m: re.Match[str]) -> str:
            h, mi = int(m.group(1)), int(m.group(2))
            sec = m.group(3)
            out = f"{_counter_kana(h, '時')}{_counter_kana(mi, '分')}"
            if sec is not None:
                out += f"{int_to_kana(int(sec))}びょう"
            return out

        s = re.sub(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)", _repl_time, s)

        # 7. Numbers with technical/metric units (e.g. 50%, 25℃, 4GB, 16kHz)
        for unit, u_kana in _UNIT_MAP:
            u_esc = re.escape(unit)
            suffix = r"(?![A-Za-z])" if re.search(r"[A-Za-z]$", unit) else ""
            def _repl_unit(m: re.Match[str], uk: str = u_kana) -> str:
                k = decimal_to_kana(m.group(1))
                if uk == "ぱーせんと" and k.endswith("じゅう"):
                    return k[:-1] + "っぱーせんと"
                return k + uk

            s = re.sub(
                rf"([+-]?\d{{1,3}}(?:,\d{{3}})*(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)\s*{u_esc}{suffix}",
                _repl_unit,
                s,
            )

        # 8. Numbers with Japanese counters (e.g. 14時, 30分, 30代, 3個, 2人, 1,200円)
        counters_pat = r"(ページ|年|月|日|時|分|秒|円|個|人|回|階|本|度|歳|才|代|台|枚|件|名|番|章|話)"

        def _repl_counter(m: re.Match[str]) -> str:
            raw_num = m.group(1).replace(",", "")
            ctr = m.group(2)
            if "." in raw_num:
                return decimal_to_kana(raw_num) + _counter_kana(0, ctr).lstrip("ぜろ")
            return _counter_kana(int(raw_num), ctr)

        s = re.sub(
            rf"(\d{{1,3}}(?:,\d{{3}})*(?:\.\d+)?|\d+(?:\.\d+)?){counters_pat}",
            _repl_counter,
            s,
        )

        # 9. Standalone numbers (integers, comma-separated, decimals, negative)
        s = re.sub(
            r"(?<![A-Za-z0-9.])([+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+\.\d+|\d+)(?![A-Za-z0-9.])",
            lambda m: decimal_to_kana(m.group(1)),
            s,
        )

        # 10. Remaining short uppercase acronyms (1-5 letters, e.g. GPIO, PWM, RTC) -> letter-by-letter kana
        s = re.sub(
            r"(?<![A-Za-z])([A-Z]{2,5})(?![A-Za-z])",
            lambda m: "".join(_LETTER_KANA[ch] for ch in m.group(1)),
            s,
        )

        return s
