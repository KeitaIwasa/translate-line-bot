from src.domain.services.han_source_language import (
    canonical_language_code,
    chinese_script_variant,
    han_only_letters,
    resolve_han_chinese_source,
    same_language,
)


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


def test_group_without_chinese_does_not_force_han_source():
    assert resolve_han_chinese_source("這個多少錢", ["ja", "en"]) is None
    assert resolve_han_chinese_source("こんにちは", ["ja", "zh"]) is None
