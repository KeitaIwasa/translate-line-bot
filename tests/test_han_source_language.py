from src.domain.services.han_source_language import (
    _CHINESE_SPECIFIC_SIMPLIFIED,
    _CHINESE_SPECIFIC_TRADITIONAL,
    canonical_language_code,
    chinese_script_variant,
    han_only_letters,
    resolve_han_chinese_source,
    same_language,
)
from src.domain.services.japanese_common_kanji import standard_japanese_kanji


def test_canonical_chinese_codes_match_group_registry():
    assert canonical_language_code("zh-cn") == "zh"
    assert canonical_language_code("zh-Hans") == "zh"
    assert canonical_language_code("zh-SG") == "zh"
    assert canonical_language_code("zh") == "zh"
    assert canonical_language_code("zh-tw") == "zh-tw"
    assert canonical_language_code("zh-Hant") == "zh-tw"
    assert canonical_language_code("zh-HK") == "zh-tw"
    assert same_language("zh", "zh-cn")
    assert same_language("zh-tw", "zh-Hant")
    assert not same_language("zh", "zh-tw")
    assert not same_language("ja", "zh")


def test_han_only_letters_ignores_names_urls_digits_and_emoji():
    assert han_only_letters("Lily等一下水電會過去") == "等一下水電會過去"
    assert han_only_letters("浴室的水龍頭要$2000") == "浴室的水龍頭要"
    assert han_only_letters("這個多少錢 https://example.com/a") == "這個多少錢"
    assert han_only_letters("謝謝😊") == "謝謝"
    assert han_only_letters("@Ken 我们明天几点见面") == "我们明天几点见面"
    assert han_only_letters("こんにちは") == ""
    assert han_only_letters("안녕하세요") == ""
    assert han_only_letters("Hello") == ""
    assert han_only_letters("😊") == ""
    assert han_only_letters("123") == ""
    assert han_only_letters("") == ""
    assert han_only_letters("   ") == ""


def test_latin_prose_with_han_is_not_han_only_chinese():
    for text in (
        "The Chinese character 水 means water",
        "Where is 東京 station?",
        "Hello 水",
        "means 水",
        "Xin chào 水",
        "iPhone 多少錢",
    ):
        assert han_only_letters(text) == ""
        assert resolve_han_chinese_source(text, ["en", "zh"]) is None
        assert resolve_han_chinese_source(text, ["en", "zh-tw"]) is None


def test_script_heuristic_separates_simplified_and_traditional():
    assert chinese_script_variant("这个多少钱", ignore_japanese_kanji=False) == "zh"
    assert chinese_script_variant("這個多少錢", ignore_japanese_kanji=False) == "zh-tw"
    assert chinese_script_variant("了解", ignore_japanese_kanji=False) == ""
    assert chinese_script_variant("祝日", ignore_japanese_kanji=True) == ""


def test_japanese_group_keeps_ambiguous_kanji_unresolved():
    assert resolve_han_chinese_source("了解", ["ja", "zh"]) is None
    assert resolve_han_chinese_source("祝日", ["ja", "zh-tw"]) is None
    assert resolve_han_chinese_source("這個多少錢", ["ja", "zh-tw"]) == "zh-tw"
    assert resolve_han_chinese_source("我们明天几点见面", ["ja", "zh"]) == "zh"


def test_chinese_specific_sets_exclude_standard_japanese_kanji():
    japanese = standard_japanese_kanji()
    assert _CHINESE_SPECIFIC_SIMPLIFIED.isdisjoint(japanese)
    assert _CHINESE_SPECIFIC_TRADITIONAL.isdisjoint(japanese)
    for char in "写医区現東西車飯飲売買没机請謝買":
        assert char in japanese
        assert char not in _CHINESE_SPECIFIC_SIMPLIFIED
        assert char not in _CHINESE_SPECIFIC_TRADITIONAL
    for char in "们这吗么说请谢经过时间问钱买卖车飞饭":
        assert char not in japanese
        assert char in _CHINESE_SPECIFIC_SIMPLIFIED
    for char in "們嗎沒說錢":
        assert char not in japanese
        assert char in _CHINESE_SPECIFIC_TRADITIONAL


def test_japanese_kanji_words_are_not_forced_to_chinese():
    for text in ("写真", "医院", "区役所", "現金", "現在", "東西", "売買", "車両", "飲食", "会社"):
        assert resolve_han_chinese_source(text, ["ja", "zh"]) is None
        assert resolve_han_chinese_source(text, ["ja", "zh-tw"]) is None


def test_group_without_chinese_does_not_force_han_source():
    assert resolve_han_chinese_source("這個多少錢", ["ja", "en"]) is None
    assert resolve_han_chinese_source("こんにちは", ["ja", "zh"]) is None
