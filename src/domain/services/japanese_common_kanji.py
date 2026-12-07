"""日本語の出力に混ぜてよい漢字。

JIS X 0208（Python の euc_jp が持つ第1・第2水準）を土台にし、
そこに無い常用漢字・人名用漢字の字形だけを足す。
補助漢字面の常用は「𠮟」（U+20B9F）だけ足す。それ以外の補助漢字面は含めない。
冈や昈のような、日本語の字体に似た表外の漢字は含めない。
"""

from __future__ import annotations

# euc_jp に無く、常用漢字表・人名用漢字の異体字として出る字。
# cjkvi-tables の joyo2010 / jinmei2010 から、euc_jp に無い字だけを残した。
_JOYO_JINMEI_SUPPLEMENT = (
    "俠俱倂剝卽吞塡增寬巢徵德戾揭摑擊晚曆槪橫步歷每涉淚渴溫瀨焰狀甁瘦硏禱"
    "簞綠緖緣繡繫萊蔣薰虛蟬蠟賴郞鄕醬錄鍊頰顚鬭鷗麵黃黑"
)
# 2010年常用漢字表の「𠮟」。符号位置は U+20B9F で、JIS X 0208 にも euc_jp にも無い。
# これ以外の補助漢字面の漢字は足さない。
_JOYO_ASTRAL = "\U00020b9f"

_COMMON_KANJI: frozenset[str] | None = None


def _load_common_kanji() -> frozenset[str]:
    found: set[str] = set(_JOYO_JINMEI_SUPPLEMENT)
    found.update(_JOYO_ASTRAL)
    for hi in range(0xA1, 0xFF):
        for lo in range(0xA1, 0xFF):
            try:
                text = bytes((hi, lo)).decode("euc_jp")
            except UnicodeDecodeError:
                continue
            if len(text) == 1 and 0x4E00 <= ord(text) <= 0x9FFF:
                found.add(text)
    return frozenset(found)


def common_japanese_kanji() -> frozenset[str]:
    """常用範囲の漢字集合。初回だけ euc_jp から組み立てる。"""

    global _COMMON_KANJI
    if _COMMON_KANJI is None:
        _COMMON_KANJI = _load_common_kanji()
    return _COMMON_KANJI


def is_common_japanese_kanji(char: str) -> bool:
    """1文字が日本語の常用範囲なら True。"""

    if len(char) != 1:
        return False
    return char in common_japanese_kanji()
