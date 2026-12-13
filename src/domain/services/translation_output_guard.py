"""翻訳文が投稿できる形かを、本文の意味を見ずに確かめる。

言語ごとの期待する文字体系は表で持つ。表に無い言語コードは通す。
繰り返しと異常な長さだけは、言語に関係なく落とす。
全文一致は、表記を共有する言語の組だけ残し、それ以外は写しとして落とす。
期待する文字が無く、原文の文字だけが並ぶ短い写しも落とす。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .japanese_common_kanji import is_common_japanese_kanji

# 同じ文字または n-gram がこれ回以上、かつこれ文字以上続くときだけ繰り返しとみなす。
# 4文字×7 の音節ループは越え、笑い声（ha が十回程度）は越えない。
REPEAT_MIN_COUNT = 6
REPEAT_MIN_SPAN = 24
REPEAT_MAX_UNIT = 8

# 短い原文の丁寧な増幅は床で通す。46文字が870文字になるような倍率は落とす。
# 800文字の案内が数倍になる分は倍率の内側に残す。
LENGTH_RATIO_LIMIT = 10
LENGTH_ABSOLUTE_FLOOR = 480

# 対象言語の文の中に残してよいラテン文字（人名や固有名詞）。
# 期待する文字が一つも無い全文ラテンは、単語1つの名前・笑い声だけ通す。
LATIN_PROPER_LETTERS = 32
LATIN_PROPER_RATIO = 0.40
LATIN_NAME_MAX_LETTERS = 20

# 原文と訳の文字がこの長さ以上で一致したら、訳さずに写したとみなす。
# 大文字の名前（Christopher Johnson など）は訳さずに残すので、ここから外す。
# 表記を共有する言語の組は、一致しても写しにしない（下の表）。
VERBATIM_MIN_LETTERS = 12
# 原文言語が渡されないとき、言語判定の先頭がこれ未満なら写しのまま落とす。
SOURCE_LANGUAGE_MIN_PROBABILITY = 0.9
NAME_MAX_WORDS = 4
# 原文にある別文字体系は、引用や名前の短い分だけ許す。文ごとの写しは許さない。
SOURCE_QUOTE_MAX = 16
# 期待する文字が無く、非ラテン文字のこの割合以上が原文からの引用なら未翻訳。
UNTRANSLATED_QUOTE_RATIO = 0.8

# 候補トークン（思考は含めない）が、見えている訳の文字数に対して多すぎるときの床と倍率。
# 床は JSON の枠を含む。対象言語ごとに足す。
# 612/100 と 223/35（1言語でも2言語でも）は超え、5言語の短い語が約80トークンのときは超えない。
TOKEN_INFLATION_FLOOR = 64
TOKEN_INFLATION_PER_TARGET = 16
TOKEN_INFLATION_PER_CHAR = 4
# 1行 JSON が非 ASCII を \\uXXXX で書くとき、短い名前の1、2字ではやり直さない。
# 語として並ぶ数（STG の短い応答は見えている文字が16以上）からやり直す。
ESCAPED_COMPACT_MIN_ESCAPES = 8

# 非ラテン文字の訳に、原文に無い小文字のラテン単語が混ざったときの検査名。
# 呼び出し側は1回だけやり直し、2回目も同じならその訳を残す。
STRAY_LATIN_CHECK = "stray_latin"
# 数字のそばに無くても残す単位。英語の機能語（and など）は入れない。
_UNIT_WORDS = frozenset(
    {
        "kg",
        "g",
        "mg",
        "km",
        "cm",
        "mm",
        "ml",
        "l",
        "gb",
        "mb",
        "kb",
        "tb",
        "hz",
        "khz",
        "mhz",
        "ghz",
        "px",
        "dpi",
        "cal",
        "kcal",
        "oz",
        "lb",
        "ft",
        "cc",
        "kw",
        "kwh",
        "mph",
        "kmh",
        "db",
    }
)

_UNICODE_ESCAPE_RE = re.compile(r"(?<!\\)\\u([0-9a-fA-F]{4})")

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.\w+\b")
_MENTION_RE = re.compile(r"[@＠][^\s@＠]+")
_LATIN_WORD_RE = re.compile(
    r"[A-Za-z\u00C0-\u024F\u1E00-\u1EFF]+",
)
# 名前の中にだけ出る小文字（Leonardo da Vinci の da など）。
_NAME_PARTICLES = frozenset(
    {
        "al",
        "bin",
        "da",
        "de",
        "del",
        "della",
        "di",
        "ibn",
        "la",
        "le",
        "mac",
        "mc",
        "of",
        "st",
        "the",
        "van",
        "von",
        "y",
    }
)


@dataclass(frozen=True)
class LanguageScript:
    """1言語が使ってよい文字体系。"""

    expected: frozenset[str]
    # 少しだけ混ざってよい体系（韓国語の漢字、中国語の片仮名の固有名詞など）。
    extra: frozenset[str] = frozenset()
    extra_limit: int = 0
    rare_kanji: bool = False


@dataclass(frozen=True)
class OutputVerdict:
    """通すときは check が空。落とすときは内容を含まない理由だけを持つ。"""

    check: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return not self.check


_PASS = OutputVerdict()

_LATIN = frozenset({"latin"})
_HAN = frozenset({"han"})
_KANA = frozenset({"hiragana", "katakana"})


def _script(
    expected: frozenset[str],
    *,
    extra: frozenset[str] = frozenset(),
    extra_limit: int = 0,
    rare_kanji: bool = False,
) -> LanguageScript:
    return LanguageScript(expected, extra, extra_limit, rare_kanji)


# 新しい言語はここに1行足す。無いコードは文字体系を見ない。
_LANGUAGE_SCRIPTS: dict[str, LanguageScript] = {
    "ja": _script(frozenset({"hiragana", "katakana", "han"}), rare_kanji=True),
    "zh": _script(_HAN, extra=_KANA, extra_limit=6),
    "zh-cn": _script(_HAN, extra=_KANA, extra_limit=6),
    "zh-tw": _script(_HAN, extra=_KANA, extra_limit=6),
    "yue": _script(_HAN, extra=_KANA, extra_limit=6),
    "ko": _script(frozenset({"hangul"}), extra=_HAN, extra_limit=8),
    "th": _script(frozenset({"thai"})),
    "lo": _script(frozenset({"lao"})),
    "km": _script(frozenset({"khmer"})),
    "my": _script(frozenset({"myanmar"})),
    "ne": _script(frozenset({"devanagari"})),
    "hi": _script(frozenset({"devanagari"})),
    "mr": _script(frozenset({"devanagari"})),
    "bn": _script(frozenset({"bengali"})),
    "ta": _script(frozenset({"tamil"})),
    "si": _script(frozenset({"sinhala"})),
    "ar": _script(frozenset({"arabic"})),
    "fa": _script(frozenset({"arabic"})),
    "ur": _script(frozenset({"arabic"})),
    "he": _script(frozenset({"hebrew"})),
    "el": _script(frozenset({"greek"})),
    "ru": _script(frozenset({"cyrillic"})),
    "uk": _script(frozenset({"cyrillic"})),
    "en": _script(_LATIN),
    "id": _script(_LATIN),
    "ms": _script(_LATIN),
    "vi": _script(_LATIN),
    "tl": _script(_LATIN),
    "fr": _script(_LATIN),
    "de": _script(_LATIN),
    "es": _script(_LATIN),
    "pt": _script(_LATIN),
    "it": _script(_LATIN),
    "tr": _script(_LATIN),
    "pl": _script(_LATIN),
    "nl": _script(_LATIN),
    "sv": _script(_LATIN),
    "da": _script(_LATIN),
    "fi": _script(_LATIN),
    "no": _script(_LATIN),
    "cs": _script(_LATIN),
    "ro": _script(_LATIN),
    "hu": _script(_LATIN),
    "sw": _script(_LATIN),
}

_LANGUAGE_ALIASES = {
    "zh-hans": "zh",
    "zh-sg": "zh",
    "zh-hant": "zh-tw",
    "zh-hk": "zh-tw",
    "zh-mo": "zh-tw",
    "fil": "tl",
    "nb": "no",
    "nn": "no",
}

# 同じ綴りが両方の言語で普通にあり得る組。一致した訳は写しにしない。
# 別の文字体系への写しは文字体系の検査が落とす。この表は同じ文字の言語向け。
# 英語の文を fr / de / ja へそのまま返したものは、この表に入らないので落とす。
_SHARED_ORTHOGRAPHY_GROUPS = (
    frozenset({"id", "ms"}),
    frozenset({"nb", "nn", "no", "da"}),
    frozenset({"sr", "hr", "bs"}),
    frozenset({"hi", "mr", "ne"}),
    frozenset({"zh", "zh-cn", "zh-tw", "yue"}),
)


def language_script(language: str) -> LanguageScript | None:
    """言語コードの文字体系。未登録なら None（文字体系では落とさない）。"""

    code = (language or "").strip().lower().replace("_", "-")
    if not code:
        return None
    code = _LANGUAGE_ALIASES.get(code, code)
    policy = _LANGUAGE_SCRIPTS.get(code)
    if policy is not None:
        return policy
    primary = code.split("-", 1)[0]
    if primary == "zh":
        return _LANGUAGE_SCRIPTS["zh"]
    return _LANGUAGE_SCRIPTS.get(primary)


def inspect_translation(
    source: str,
    translated: str,
    language: str,
    *,
    source_language: str = "",
) -> OutputVerdict:
    """訳を投稿してよければ空の判定、ダメなら理由を返す。本文は返さない。

    source_language は原文の言語。呼び出し側が知っているときは渡す。
    空のときは、対象が共有表記の組に入る場合だけ言語判定で補う。
    """

    text = translated or ""
    original = source or ""
    compact = _compact_letters(text)
    repetition = _repetition(compact, _compact_letters(original))
    if repetition is not None:
        return repetition
    if _too_long(original, text):
        return OutputVerdict("length", "")
    policy = language_script(language)
    # 文字体系の表に無い言語は、共有表記の組に入るときだけ写しを見る。
    # セルビア語・クロアチア語・ボスニア語は文字体系の行が無くても、この組で扱う。
    if policy is None and not _in_shared_orthography(language):
        return _PASS
    if _is_verbatim_copy(original, text, language, source_language):
        return OutputVerdict("verbatim_copy", "")
    if policy is None:
        return _PASS
    script_verdict = _script_verdict(original, text, policy)
    if script_verdict is not None:
        return script_verdict
    if policy.rare_kanji:
        rare = _rare_kanji(original, text)
        if rare is not None:
            return rare
    stray = _stray_latin(original, text, policy)
    if stray is not None:
        return stray
    return _PASS


def _too_long(source: str, translated: str) -> bool:
    limit = max(LENGTH_ABSOLUTE_FLOOR, len(source) * LENGTH_RATIO_LIMIT)
    return len(translated) > limit


def _compact_letters(text: str) -> str:
    """繰り返し検出用に、文字・数字・改行を残す。

    数字と改行を消すと、「部屋 101」から「部屋 106」の訳が Room の6連続になる。
    番号が違う項目はループではない。同じ語だけの連続は数字が無いので、これまでどおり落とす。
    """

    kept = []
    for char in text.replace("\r\n", "\n").replace("\r", "\n"):
        if char == "\n" or unicodedata.category(char).startswith(("L", "M", "N")):
            kept.append(char)
    return "".join(kept)


def _repetition(compact: str, source_compact: str) -> OutputVerdict | None:
    if len(compact) < REPEAT_MIN_SPAN:
        return None
    max_unit = min(REPEAT_MAX_UNIT, len(compact) // REPEAT_MIN_COUNT)
    for unit in range(1, max_unit + 1):
        for offset in range(unit):
            count = 1
            previous = compact[offset : offset + unit]
            index = offset + unit
            while index + unit <= len(compact):
                chunk = compact[index : index + unit]
                if chunk == previous and chunk:
                    count += 1
                    span = count * unit
                    if count >= REPEAT_MIN_COUNT and span >= REPEAT_MIN_SPAN:
                        # 原文自身が同じ繰り返しなら、訳がそれを写していても落とさない。
                        if chunk * count not in source_compact:
                            return OutputVerdict("repetition", f"unit={unit}")
                else:
                    count = 1
                    previous = chunk
                index += unit
    return None


def _is_verbatim_copy(
    source: str,
    translated: str,
    target_language: str,
    source_language: str,
) -> bool:
    if _is_proper_noun_only(translated):
        return False
    # URL・メール・メンションだけの一致は、訳さずに写した文ではない。
    original = _fold_letters(_strip_unscored(source))
    copy = _fold_letters(_strip_unscored(translated))
    if not original or len(original) < VERBATIM_MIN_LETTERS or original != copy:
        return False
    resolved = source_language.strip()
    if not resolved and _in_shared_orthography(target_language):
        resolved = _detect_source_language(source)
    if resolved and _shares_orthography(resolved, target_language):
        return False
    return True


def _orthography_labels(language: str) -> frozenset[str]:
    code = (language or "").strip().lower().replace("_", "-")
    if not code:
        return frozenset()
    labels = {code, _LANGUAGE_ALIASES.get(code, code)}
    primary = code.split("-", 1)[0]
    labels.add(primary)
    labels.add(_LANGUAGE_ALIASES.get(primary, primary))
    return frozenset(labels)


def _in_shared_orthography(language: str) -> bool:
    labels = _orthography_labels(language)
    return any(labels & group for group in _SHARED_ORTHOGRAPHY_GROUPS)


def _shares_orthography(source_language: str, target_language: str) -> bool:
    """原文と対象が、同じ綴りを許し合う組に入っていれば True。"""

    source = _orthography_labels(source_language)
    target = _orthography_labels(target_language)
    if not source or not target:
        return False
    return any(source & group and target & group for group in _SHARED_ORTHOGRAPHY_GROUPS)


def _detect_source_language(text: str) -> str:
    """原文言語が不明なときだけ使う。確信度が低い推測は空のままにする。"""

    try:
        from langdetect import DetectorFactory, LangDetectException, detect_langs
    except ImportError:
        return ""
    DetectorFactory.seed = 0
    try:
        ranked = detect_langs(text)
    except LangDetectException:
        return ""
    if not ranked or ranked[0].prob < SOURCE_LANGUAGE_MIN_PROBABILITY:
        return ""
    return ranked[0].lang or ""


def _is_proper_noun_only(text: str) -> bool:
    """訳全体が、大文字で始まる短い名前なら True。小文字の文は名前にしない。"""

    scored = _strip_unscored(text)
    for char in scored:
        script = _script_of(char)
        if script is not None and script != "latin":
            return False
    words = _LATIN_WORD_RE.findall(scored)
    if not words or len(words) > NAME_MAX_WORDS:
        return False
    titled = 0
    for word in words:
        if word.casefold() in _NAME_PARTICLES and word[:1].islower():
            continue
        if word[:1].isupper():
            titled += 1
            continue
        return False
    return titled >= 1


def _fold_letters(text: str) -> str:
    return "".join(
        char.casefold()
        for char in text
        if unicodedata.category(char).startswith("L")
    )


def _strip_unscored(text: str) -> str:
    blanked = _URL_RE.sub(" ", text)
    blanked = _EMAIL_RE.sub(" ", blanked)
    return _MENTION_RE.sub(" ", blanked)


def _script_of(char: str) -> str | None:
    if not unicodedata.category(char).startswith("L"):
        return None
    code = ord(char)
    # 々〆〻 は漢字の踊り字・締めの記号。かな・漢字のブロックの外にある。
    if code in (0x3005, 0x3006, 0x303B):
        return "han"
    if 0x3040 <= code <= 0x309F:
        return "hiragana"
    if 0x30A0 <= code <= 0x30FF or 0x31F0 <= code <= 0x31FF or 0xFF66 <= code <= 0xFF9D:
        return "katakana"
    if (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x3FFFF
    ):
        return "han"
    if (
        0xAC00 <= code <= 0xD7AF
        or 0x1100 <= code <= 0x11FF
        or 0x3130 <= code <= 0x318F
        or 0xA960 <= code <= 0xA97F
        or 0xD7B0 <= code <= 0xD7FF
    ):
        return "hangul"
    if 0x0E00 <= code <= 0x0E7F:
        return "thai"
    if 0x0E80 <= code <= 0x0EFF:
        return "lao"
    if 0x1780 <= code <= 0x17FF or 0x19E0 <= code <= 0x19FF:
        return "khmer"
    if 0x1000 <= code <= 0x109F or 0xAA60 <= code <= 0xAA7F or 0xA9E0 <= code <= 0xA9FF:
        return "myanmar"
    if 0x0900 <= code <= 0x097F or 0xA8E0 <= code <= 0xA8FF:
        return "devanagari"
    if 0x0980 <= code <= 0x09FF:
        return "bengali"
    if 0x0B80 <= code <= 0x0BFF:
        return "tamil"
    if 0x0D80 <= code <= 0x0DFF:
        return "sinhala"
    if (
        0x0600 <= code <= 0x06FF
        or 0x0750 <= code <= 0x077F
        or 0x08A0 <= code <= 0x08FF
        or 0xFB50 <= code <= 0xFDFF
        or 0xFE70 <= code <= 0xFEFF
    ):
        return "arabic"
    if 0x0590 <= code <= 0x05FF or 0xFB1D <= code <= 0xFB4F:
        return "hebrew"
    if 0x0370 <= code <= 0x03FF or 0x1F00 <= code <= 0x1FFF:
        return "greek"
    if 0x0400 <= code <= 0x04FF or 0x0500 <= code <= 0x052F or 0xA640 <= code <= 0xA69F:
        return "cyrillic"
    if _is_latin(code):
        return "latin"
    return "other"


def _is_latin(code: int) -> bool:
    if 0x41 <= code <= 0x5A or 0x61 <= code <= 0x7A:
        return True
    # º ª µ は Latin-1 Supplement の U+00C0 より前にある。拡張 A/B は U+024F まで。
    if 0xAA <= code <= 0x24F:
        return True
    if 0x1E00 <= code <= 0x1EFF:
        return True
    if 0xFF21 <= code <= 0xFF3A or 0xFF41 <= code <= 0xFF5A:
        return True
    return False


def _script_verdict(source: str, translated: str, policy: LanguageScript) -> OutputVerdict | None:
    scored = _strip_unscored(translated)
    source_chars = set(source)
    expected_count = 0
    latin_count = 0
    quoted = 0
    quoted_other = 0
    quoted_extra = 0
    quoted_scripts: dict[str, int] = {}
    extra_counts: dict[str, int] = {}
    foreign_counts: dict[str, int] = {}
    for char in scored:
        script = _script_of(char)
        if script is None:
            continue
        if script in policy.expected:
            expected_count += 1
            continue
        if script == "latin" and "latin" not in policy.expected:
            latin_count += 1
            continue
        # 原文にある字（引用や名前）は、短い分だけ別文字体系でも数えない。
        if char in source_chars and quoted < SOURCE_QUOTE_MAX:
            quoted += 1
            if script in policy.extra:
                quoted_extra += 1
            else:
                quoted_other += 1
                quoted_scripts[script] = quoted_scripts.get(script, 0) + 1
            continue
        if script in policy.extra:
            extra_counts[script] = extra_counts.get(script, 0) + 1
            continue
        foreign_counts[script] = foreign_counts.get(script, 0) + 1

    if foreign_counts:
        script = max(foreign_counts, key=foreign_counts.get)
        return OutputVerdict("foreign_script", script)
    for script, count in extra_counts.items():
        if count > policy.extra_limit:
            return OutputVerdict("foreign_script", script)
    # 引用枠に収まる短い写しは、期待する文字が一つも無いと素通りしていた。
    if expected_count == 0 and _quoted_output_is_untranslated(
        quoted_other,
        quoted_extra + sum(extra_counts.values()),
    ):
        script = max(quoted_scripts, key=quoted_scripts.get) if quoted_scripts else ""
        return OutputVerdict("untranslated", script)
    if expected_count == 0:
        extra_total = sum(extra_counts.values())
        if latin_count == 0 and extra_total == 0 and quoted_other == 0:
            return None
        if extra_total == 0 and (
            _is_single_latin_token(scored, latin_count) or _is_proper_noun_only(scored)
        ):
            return None
        return OutputVerdict("missing_script", "latin" if latin_count else "other")
    if "latin" not in policy.expected and latin_count:
        allowance = max(LATIN_PROPER_LETTERS, int((expected_count + latin_count) * LATIN_PROPER_RATIO))
        if latin_count > allowance:
            return OutputVerdict("foreign_script", "latin")
    return None


def _stray_latin(source: str, translated: str, policy: LanguageScript) -> OutputVerdict | None:
    """非ラテン文字の訳に、原文に無い小文字のラテン単語があれば落とす。

    原文にある語、大文字の名前や略語、数字にくっつく単位は残す。
    URL・メール・メンションの中は見ない。
    """

    if "latin" in policy.expected:
        return None
    scanned = unicodedata.normalize("NFKC", _strip_unscored(translated))
    source_words = {
        word.casefold()
        for word in _LATIN_WORD_RE.findall(unicodedata.normalize("NFKC", source or ""))
    }
    stray = 0
    for match in _LATIN_WORD_RE.finditer(scanned):
        word = match.group(0)
        if _kept_latin_word(word, source_words, _glued_to_digit(scanned, match.start(), match.end())):
            continue
        stray += 1
    if stray <= 0:
        return None
    return OutputVerdict(STRAY_LATIN_CHECK, str(stray))


def _kept_latin_word(word: str, source_words: set[str], glued_to_digit: bool) -> bool:
    folded = word.casefold()
    if folded in source_words or _repeats_source_word(folded, source_words):
        return True
    if any(char.isupper() for char in word):
        return True
    if folded in _UNIT_WORDS:
        return True
    return glued_to_digit


def _repeats_source_word(word: str, source_words: set[str]) -> bool:
    """haha を hahaha と伸ばしただけの笑い声なら True。"""

    for source_word in source_words:
        if len(source_word) < 2 or not word.startswith(source_word):
            continue
        rest = word
        while rest.startswith(source_word):
            rest = rest[len(source_word) :]
        if rest == "" or source_word.startswith(rest):
            return True
    return False


def _glued_to_digit(text: str, start: int, end: int) -> bool:
    """3pm や 5 kg のように、単語が数字にくっついていれば True。"""

    if start > 0 and text[start - 1].isdigit():
        return True
    if end < len(text) and text[end].isdigit():
        return True
    if start >= 2 and text[start - 1].isspace() and text[start - 2].isdigit():
        return True
    if end + 1 < len(text) and text[end].isspace() and text[end + 1].isdigit():
        return True
    return False


def _quoted_output_is_untranslated(quoted_other: int, other_non_latin: int) -> bool:
    """期待する文字が無く、非ラテン文字のほとんどが原文の引用なら True。"""

    non_latin = quoted_other + other_non_latin
    if quoted_other <= 0 or non_latin <= 0:
        return False
    return quoted_other / non_latin >= UNTRANSLATED_QUOTE_RATIO


def token_count_is_inflated(
    candidates_tokens: int,
    visible_chars: int,
    target_count: int = 1,
) -> bool:
    """候補トークンが見えている訳に対して多すぎれば True。思考トークンは数に入れない。

    候補トークンには JSON のキーや言語コードも入る。床は対象言語の数だけ広げる。
    """

    if candidates_tokens <= 0:
        return False
    targets = max(1, target_count)
    floor = TOKEN_INFLATION_FLOOR + TOKEN_INFLATION_PER_TARGET * targets
    limit = max(floor, TOKEN_INFLATION_PER_CHAR * max(visible_chars, 0))
    return candidates_tokens > limit


def escaped_compact_needs_retry(escaped_compact: bool, escapes: int) -> bool:
    """エスケープ付きの1行 JSON を、それだけで1回やり直すなら True。

    \\uXXXX は見えている文字数に入らないトークンを食うので、倍率の検査が甘くなる。
    STG ではこの形の応答がどれも崩れていた。数が少ないときは名前のエスケープとして残す。
    """

    return escaped_compact and escapes >= ESCAPED_COMPACT_MIN_ESCAPES


def is_escaped_compact_json(raw_json: str) -> bool:
    """1行の JSON が、非 ASCII の文字を \\uXXXX で書いているなら True。"""

    text = raw_json or ""
    if not text or "\n" in text:
        return False
    return count_non_ascii_letter_escapes(text) > 0


def count_non_ascii_letter_escapes(raw_json: str) -> int:
    """ensure_ascii 形式の \\uXXXX のうち、非 ASCII の文字だけを数える。"""

    count = 0
    for match in _UNICODE_ESCAPE_RE.finditer(raw_json or ""):
        code = int(match.group(1), 16)
        # ASCII の \u0041 のような逃げは数えない。文字以外（句読点・絵文字）も数えない。
        if code >= 0x80 and unicodedata.category(chr(code)).startswith("L"):
            count += 1
    return count


def _is_single_latin_token(text: str, latin_count: int) -> bool:
    words = _LATIN_WORD_RE.findall(text)
    return len(words) == 1 and latin_count <= LATIN_NAME_MAX_LETTERS


def _rare_kanji(source: str, translated: str) -> OutputVerdict | None:
    """原文に無い、常用範囲の外の漢字があれば落とす。"""

    allowed = set(unicodedata.normalize("NFKC", source))
    for char in unicodedata.normalize("NFKC", translated):
        code = ord(char)
        if not (0x3400 <= code <= 0x9FFF or 0x20000 <= code <= 0x3FFFF):
            continue
        if char in allowed:
            continue
        # 常用との照合は基本多言語面だけにしない。𠮟（U+20B9F）は補助漢字面にある。
        # 集合に無い補助漢字面の字は、これまでどおり表外として落とす。
        if _may_be_common_kanji(code) and is_common_japanese_kanji(char):
            continue
        return OutputVerdict("rare_kanji", "han")


def _may_be_common_kanji(code: int) -> bool:
    return 0x4E00 <= code <= 0x9FFF or 0x20000 <= code <= 0x3FFFF
    return None
