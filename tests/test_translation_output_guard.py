"""翻訳出力の上限・文字体系・繰り返しを、モックした Gemini 応答で確かめる。"""

import json
import logging
from datetime import datetime, timezone

import pytest
import requests

from src.domain.models import TranslationRequest
from src.domain.services.japanese_common_kanji import is_common_japanese_kanji
from src.domain.services.translation_output_guard import (
    ESCAPED_COMPACT_MIN_ESCAPES,
    count_non_ascii_letter_escapes,
    escaped_compact_needs_retry,
    inspect_translation,
    token_count_is_inflated,
)
from src.infra.gemini_generation_config import (
    OUTPUT_TOKEN_CEILING,
    OUTPUT_TOKEN_FLOOR,
    OUTPUT_TOKENS_PER_HEAVY_SCRIPT_CHAR,
    OUTPUT_TOKENS_PER_SOURCE_CHAR,
    OUTPUT_TOKENS_PER_TARGET,
    output_token_budget,
)
from src.infra.gemini_translation import GeminiTranslationAdapter, RETRY_INSTRUCTION


def _request(text, languages):
    return TranslationRequest(
        sender_name="Sita",
        message_text=text,
        timestamp=datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc),
        candidate_languages=list(languages),
        context_messages=[],
    )


class _Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class _QueueSession:
    def __init__(self, bodies):
        self._bodies = list(bodies)
        self.calls = []

    def post(self, url, params=None, json=None, timeout=None):
        self.calls.append({"url": url, "params": params, "json": json, "timeout": timeout})
        return _Response(self._bodies.pop(0))


def _body(
    translations,
    finish="STOP",
    raw_text=None,
    candidates_tokens=None,
    thoughts_tokens=None,
    ensure_ascii=False,
):
    if raw_text is None:
        raw_text = json.dumps(
            {"translations": translations},
            ensure_ascii=ensure_ascii,
            separators=(",", ":") if ensure_ascii else None,
        )
    body = {
        "candidates": [
            {
                "finishReason": finish,
                "content": {"parts": [{"text": raw_text}]},
            }
        ]
    }
    if candidates_tokens is not None:
        usage = {"candidatesTokenCount": candidates_tokens}
        if thoughts_tokens is not None:
            usage["thoughtsTokenCount"] = thoughts_tokens
        body["usageMetadata"] = usage
    return body


def _script_fill(alphabet: str, size: int) -> str:
    """同じ並びが続かないように、文字表を素数で進める。"""

    width = len(alphabet)
    chars = []
    state = 1
    while len(chars) < size:
        state = (state * 13 + 7) % (width * 11)
        chars.append(alphabet[state % width])
    return "".join(chars)


def _client(session, model="gemini-3.5-flash-lite"):
    client = GeminiTranslationAdapter(api_key="api-key", model=model, timeout_seconds=5)
    client._session = session
    return client


def _payload(call):
    return call["json"]


def _system(call):
    return _payload(call)["systemInstruction"]["parts"][0]["text"]


def _targets(call):
    return json.loads(_payload(call)["contents"][0]["parts"][0]["text"])["target_languages"]


def test_output_token_budget_scales_with_source_and_targets_then_caps():
    short = output_token_budget(18, 2)
    longer = output_token_budget(800, 2)
    many = output_token_budget(800, 5)
    huge = output_token_budget(800, 5, multiplier=2)

    assert short == OUTPUT_TOKEN_FLOOR
    assert OUTPUT_TOKEN_FLOOR < longer < many
    assert many <= OUTPUT_TOKEN_CEILING
    assert huge == OUTPUT_TOKEN_CEILING
    assert output_token_budget(18, 2, multiplier=2) == OUTPUT_TOKEN_FLOOR * 2


def test_heavy_script_targets_fit_in_the_first_attempt():
    # 174字の日本語を en+th へ訳す再試行は 2600 で通った。最初の予算はそれより大きくする。
    seen = output_token_budget(174, 2, target_languages=["en", "th"])
    assert seen == (174 * OUTPUT_TOKENS_PER_HEAVY_SCRIPT_CHAR + OUTPUT_TOKENS_PER_TARGET) * 2
    assert seen > 2600
    two = output_token_budget(200, 2, target_languages=["en", "th-TH"])
    three = output_token_budget(200, 3, target_languages=["en", "my", "ne"])
    assert 2600 < two < three <= OUTPUT_TOKEN_CEILING
    plain = output_token_budget(200, 2, target_languages=["en", "ja"])
    assert plain == (200 * OUTPUT_TOKENS_PER_SOURCE_CHAR + OUTPUT_TOKENS_PER_TARGET) * 2
    assert plain < two
    assert output_token_budget(18, 2, target_languages=["ja", "ne"]) == OUTPUT_TOKEN_FLOOR


def test_romanized_nepali_retries_the_bad_target_once():
    source = "malai thaha chaina"
    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "ja", "text": "あも" * 20},
                    {"lang": "ne", "text": "मलाई थाहा छैन"},
                ]
            ),
            _body([{"lang": "ja", "text": "私にはわかりません"}]),
        ]
    )

    results = _client(session).translate(_request(source, ["ja", "ne"]))

    assert [(item.lang, item.text) for item in results] == [
        ("ja", "私にはわかりません"),
        ("ne", "मलाई थाहा छैन"),
    ]
    assert len(session.calls) == 2
    assert _targets(session.calls[1]) == ["ja"]
    assert "romanized Nepali" in _system(session.calls[0])
    assert RETRY_INSTRUCTION in _system(session.calls[1])
    assert "temperature" not in _payload(session.calls[1])["generationConfig"]
    assert _payload(session.calls[0])["generationConfig"]["maxOutputTokens"] == OUTPUT_TOKEN_FLOOR


def test_still_bad_target_is_dropped_and_the_other_language_is_kept():
    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "ja", "text": "あも" * 20},
                    {"lang": "ne", "text": "मलाई थाहा छैन"},
                ]
            ),
            _body([{"lang": "ja", "text": "あも" * 20}]),
        ]
    )

    results = _client(session).translate(_request("k cha khabar", ["ja", "ne"]))

    assert [(item.lang, item.text) for item in results] == [("ne", "मलाई थाहा छैन")]
    assert len(session.calls) == 2


def test_max_tokens_discards_the_attempt_and_retries_with_a_higher_cap(caplog):
    caplog.set_level(logging.INFO)
    leaked = "SECRET_LOOP_あもあも"
    session = _QueueSession(
        [
            _body(
                [{"lang": "ja", "text": "私にはわかりません"}],
                finish="MAX_TOKENS",
                raw_text=leaked,
            ),
            _body(
                [
                    {"lang": "ja", "text": "私にはわかりません"},
                    {"lang": "ne", "text": "मलाई थाहा छैन"},
                ]
            ),
        ]
    )

    results = _client(session).translate(_request("malai thaha chaina", ["ja", "ne"]))

    assert [item.text for item in results] == ["私にはわかりません", "मलाई थाहा छैन"]
    assert _payload(session.calls[0])["generationConfig"]["maxOutputTokens"] == OUTPUT_TOKEN_FLOOR
    assert _payload(session.calls[1])["generationConfig"]["maxOutputTokens"] == OUTPUT_TOKEN_FLOOR * 2
    assert _targets(session.calls[1]) == ["ja", "ne"]
    assert "check=max_tokens" in caplog.text
    assert leaked not in caplog.text
    assert "malai thaha chaina" not in caplog.text


def test_max_tokens_twice_returns_nothing():
    session = _QueueSession(
        [
            _body([], finish="MAX_TOKENS", raw_text="{"),
            _body([], finish="MAX_TOKENS", raw_text="{"),
        ]
    )

    assert _client(session).translate(_request("ma bholi aaunchu hai", ["ja"])) == []
    assert len(session.calls) == 2


def test_rejection_log_is_content_free(caplog):
    caplog.set_level(logging.INFO)
    source = "malai thaha chaina"
    loop = "あも" * 20
    session = _QueueSession(
        [
            _body([{"lang": "ja", "text": loop}, {"lang": "ne", "text": "मलाई थाहा छैन"}]),
            _body([{"lang": "ja", "text": "私にはわかりません"}]),
        ]
    )

    _client(session).translate(_request(source, ["ja", "ne"]))

    assert "check=repetition" in caplog.text
    assert "lang=ja" in caplog.text
    assert f"source_len={len(source)}" in caplog.text
    assert f"output_len={len(loop)}" in caplog.text
    assert "finish_reason=STOP" in caplog.text
    assert source not in caplog.text
    assert loop not in caplog.text
    assert "मलाई" not in caplog.text


def test_legacy_model_retry_uses_temperature_zero():
    session = _QueueSession(
        [
            _body([{"lang": "ja", "text": "あも" * 20}]),
            _body([{"lang": "ja", "text": "私にはわかりません"}]),
        ]
    )

    results = _client(session, model="gemini-2.5-flash").translate(_request("hello there", ["ja"]))

    assert results[0].text == "私にはわかりません"
    assert _payload(session.calls[0])["generationConfig"]["temperature"] == 0.2
    assert _payload(session.calls[1])["generationConfig"]["temperature"] == 0


def test_long_multi_target_announcement_is_accepted_on_the_first_call():
    source = _varied("ja", 800)
    english = _varied("en", 900).strip()
    thai = _varied("th", 700).strip()
    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "en", "text": english},
                    {"lang": "th", "text": thai},
                ]
            )
        ]
    )

    results = _client(session).translate(_request(source, ["en", "th"]))

    assert [item.text for item in results] == [english, thai]
    assert len(session.calls) == 1
    budget = _payload(session.calls[0])["generationConfig"]["maxOutputTokens"]
    assert OUTPUT_TOKEN_FLOOR < budget <= OUTPUT_TOKEN_CEILING


def _varied(kind, size):
    if kind == "ja":
        seeds = "あいうえおかきくけこさしすせそたちつてと"
        piece = "番の連絡です"
    elif kind == "th":
        seeds = "กขคงจฉชซญดตถทนบปผฝพฟ"
        piece = "รายการถัดไป"
    else:
        seeds = "abcdefghijklmnopqrstuvwxyz"
        piece = " notice item "
    parts = []
    index = 0
    while sum(len(part) for part in parts) < size:
        parts.append(f"{seeds[index % len(seeds)]}{piece}{index}")
        index += 1
    return "".join(parts)[:size]


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("ja", "明日の会議は10時からです。新しい資料を確認してください。"),
        ("ja", "明日はJohnとBangkokで会いましょう。"),
        ("ja", "詳細は https://example.com/docs/plan を見てください。"),
        ("ja", "😊🎉"),
        ("ja", "2026-11-27 10:00"),
        ("ja", "哈哈"),
        ("zh", "谢谢"),
        ("th", "พรุ่งนี้ประชุมเวลา 10 โมง ช่วยตรวจสอบเอกสารใหม่ด้วยนะ"),
        ("th", "พรุ่งนี้ John มาประชุมที่ Bangkok"),
        ("ko", "내일 회의는 10시입니다. 새 자료를 확인해 주세요."),
        ("zh", "明天上午10点开会，请确认新的资料。"),
        ("vi", "Cuộc họp ngày mai bắt đầu lúc 10 giờ. Hãy xem tài liệu mới."),
        ("en", "The meeting starts at 10 tomorrow. Please review the new documents."),
        ("yue", "聽日上晝十點開會，麻煩你睇下新嘅資料。"),
        ("my", "မနက်ဖြန် ဆယ်နာရီမှာ အစည်းအဝေးရှိပါတယ်။ စာရွက်အသစ်ကို ကြည့်ပေးပါ။"),
        ("id", "Rapat mulai jam 10 besok. Tolong periksa dokumennya."),
        ("xyz", "Καλημέρα。これは未登録の言語コードです"),
    ],
)
def test_ordinary_outputs_pass(language, text):
    assert inspect_translation("hello from the group", text, language).ok


def test_mixed_language_input_passes_when_each_target_is_in_its_own_script():
    source = "明日の会議は10時です。Please bring the slides."
    assert inspect_translation(
        source,
        "明日の会議は10時です。スライドを持ってきてください。",
        "ja",
    ).ok
    assert inspect_translation(
        source,
        "The meeting is at 10 tomorrow. Please bring the slides. 明日 is the date word.",
        "en",
    ).ok


def test_foreign_scripts_and_lookalike_kanji_are_rejected():
    nepali = "मलाई थाहा छैन"
    cases = [
        ("ne", nepali + "Κ", "foreign_script"),
        ("ne", nepali + "م", "foreign_script"),
        ("ne", nepali + "マ", "foreign_script"),
        ("ne", nepali + "ー", "foreign_script"),
        ("th", "พรุ่งนี้ມา", "foreign_script"),
        ("ko", "안녕하세요Κ", "foreign_script"),
        ("ko", "가나다라" * 8, "repetition"),
        ("ja", "明日は冈です", "rare_kanji"),
        ("ja", "明日は昈です", "rare_kanji"),
        ("ne", "malai thaha chaina", "verbatim_copy"),
        ("ne", "k cha khabar", "missing_script"),
    ]
    for language, text, check in cases:
        verdict = inspect_translation("malai thaha chaina", text, language)
        assert verdict.check == check, (language, text, verdict)


def test_well_formed_hangul_without_a_loop_is_not_treated_as_nonsense():
    # 内容なしでは、正しいハングルの無意味な音の列と普通の文を分けられない。
    # 落とすのは他文字体系の混入と、同じ音節のループだけ。
    assert inspect_translation("hello", "갃걌걥겍곑꾸뮨", "ko").ok
    assert inspect_translation("hello", "내일 회의는 10시입니다.", "ko").ok


def test_names_emoji_numbers_and_urls_pass():
    assert inspect_translation("Sita", "Sita", "ne").ok
    assert inspect_translation("John", "John", "th").ok
    assert inspect_translation("Christopher Johnson", "Christopher Johnson", "ja").ok
    assert inspect_translation("Leonardo da Vinci", "Leonardo da Vinci", "ne").ok
    assert inspect_translation("malai thaha chaina", "malai thaha chaina", "ne").check == "verbatim_copy"
    assert inspect_translation("😊", "😊🎉", "ja").ok
    assert inspect_translation("2026", "2026-11-27", "th").ok
    assert inspect_translation(
        "https://example.com/a",
        "https://example.com/a/b?q=1",
        "ne",
    ).ok


def test_repetition_loop_and_extreme_length_are_separate_checks():
    loop = inspect_translation("hello there", "मलाई" * 7, "ne")
    assert loop.check == "repetition"
    assert loop.detail == "unit=4"

    long_text = _varied("ja", 900)
    length = inspect_translation("あ" * 46, long_text, "ja")
    assert length.check == "length"


def test_numbered_list_is_not_a_repetition_and_a_bare_loop_still_is():
    source = "\n".join(f"部屋 {number}" for number in range(101, 107))
    translated = "\n".join(f"Room {number}" for number in range(101, 107))
    assert inspect_translation(source, translated, "en").ok
    assert inspect_translation(
        "、".join(f"部屋 {number}" for number in range(101, 107)),
        ", ".join(f"Room {number}" for number in range(101, 107)),
        "en",
    ).ok
    assert inspect_translation("hello", "Room" * 8, "en").check == "repetition"
    assert inspect_translation("hello", "\n".join(["Room"] * 8), "en").check == "repetition"


def test_ordinal_indicators_are_latin():
    assert inspect_translation("I live on the second floor.", "Vivo en el 2º piso.", "es").ok
    assert inspect_translation("I live on the first floor.", "Vivo en la 1ª planta.", "es").ok
    assert inspect_translation("The width is 10µm.", "La anchura es de 10µm.", "es").ok
    assert inspect_translation("This is Sao Paulo.", "Esto es São Paulo.", "es").ok
    assert inspect_translation("hello", "Vivo en el 2º pisoΚ", "es").check == "foreign_script"


def test_source_that_already_repeats_does_not_make_the_translation_fail():
    source = "あも" * 20
    # 原文と同じループに、訳としての語が付いても繰り返しでは落とさない。
    assert inspect_translation(source, source + "です", "ja").ok


def test_japanese_iteration_mark_is_allowed():
    assert inspect_translation("Sometimes I go there", "時々そこへ行きます。", "ja").ok
    assert inspect_translation("various people", "人々が来ます。", "ja").ok
    assert inspect_translation("deadline", "〆切は明日です。", "ja").ok
    assert inspect_translation("malai thaha chaina", "मलाई々", "ne").check == "foreign_script"


def test_common_kanji_pass_and_lookalikes_do_not():
    for char in "明再語丼頬頰掴繋":
        assert is_common_japanese_kanji(char), char
    for char in "冈昈发对龙门":
        assert not is_common_japanese_kanji(char), char
    assert inspect_translation("hello", "明日は再開です", "ja").ok


def test_shared_orthography_copies_stay_and_untranslated_copies_do_not():
    # インドネシア語とマレー語は綴りが同じことがある。原文言語が無くても残す。
    malay = "Saya suka membaca buku."
    assert inspect_translation(malay, malay, "ms").ok
    assert inspect_translation(malay, malay, "ms", source_language="id").ok
    assert inspect_translation(malay, malay, "id", source_language="ms").ok
    assert inspect_translation(malay, malay, "ms-MY", source_language="id-ID").ok
    # 呼び出し側が英語だと分かっている写しは、対象がマレー語でも落とす。
    assert inspect_translation(malay, malay, "ms", source_language="en").check == "verbatim_copy"
    assert inspect_translation(malay, malay, "fr").check == "verbatim_copy"

    english = "Please do not scold him."
    assert inspect_translation(english, english, "fr").check == "verbatim_copy"
    assert inspect_translation(english, english, "de").check == "verbatim_copy"
    assert inspect_translation(english, english, "ja").check == "verbatim_copy"
    assert inspect_translation(english, english, "ms").check == "verbatim_copy"

    norwegian = "Jeg liker å lese bøker hver dag."
    assert inspect_translation(norwegian, norwegian, "da").ok
    assert inspect_translation(norwegian, norwegian, "nb", source_language="nn").ok
    assert inspect_translation(norwegian, norwegian, "sv", source_language="no").check == "verbatim_copy"

    hindi = "मैं किताबें पढ़ना पसंद करता हूँ।"
    assert inspect_translation(hindi, hindi, "ne").ok
    assert inspect_translation(hindi, hindi, "mr", source_language="hi").ok
    assert inspect_translation(hindi, hindi, "ja", source_language="hi").check == "verbatim_copy"

    chinese = "你好，我今天很高兴见到你和爸爸。"
    assert inspect_translation(chinese, chinese, "zh-tw").ok
    assert inspect_translation(chinese, chinese, "yue", source_language="zh-cn").ok
    assert inspect_translation(chinese, chinese, "zh-HK", source_language="zh-Hans").ok
    assert inspect_translation(chinese, chinese, "ja", source_language="zh").check == "verbatim_copy"

    croatian = "Dobro jutro, kako si danas?"
    assert inspect_translation(croatian, croatian, "sr").ok
    assert inspect_translation(croatian, croatian, "bs", source_language="hr").ok
    assert inspect_translation(english, english, "hr").check == "verbatim_copy"
    assert inspect_translation(english, english, "sr", source_language="en").check == "verbatim_copy"

    # 原文言語が曖昧な混在文は、共有組へ写しただけのものとして落とす。
    mixed = "Hello everyone. Saya suka membaca buku."
    assert inspect_translation(mixed, mixed, "ms").check == "verbatim_copy"


def test_url_email_and_mention_copies_are_not_verbatim(caplog):
    caplog.set_level(logging.INFO)
    url = "https://example.com/test"
    for language in ("en", "th", "ja"):
        assert inspect_translation(url, url, language).ok
    assert inspect_translation("user@example.com", "user@example.com", "th").ok
    assert inspect_translation("@Christopher", "@Christopher", "ja").ok
    prose = "Please read the notes at https://example.com/test today please"
    assert inspect_translation(prose, prose, "ja").check == "verbatim_copy"

    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "en", "text": url},
                    {"lang": "th", "text": url},
                    {"lang": "ja", "text": url},
                ]
            )
        ]
    )
    results = _client(session).translate(_request(url, ["en", "th", "ja"]))
    assert [item.lang for item in results] == ["en", "th", "ja"]
    assert len(session.calls) == 1
    assert "verbatim_copy" not in caplog.text
    assert url not in caplog.text


def test_gemini_call_logs_usage_counts_only(caplog):
    caplog.set_level(logging.INFO)
    text = "สวัสดี"
    escaped = _QueueSession(
        [
            _body(
                [{"lang": "th", "text": text}],
                candidates_tokens=40,
                thoughts_tokens=7,
                ensure_ascii=True,
            )
        ]
    )
    assert [item.text for item in _client(escaped).translate(_request("hello", ["th"]))] == [text]
    assert "candidates_tokens=40" in caplog.text
    assert "thoughts_tokens=7" in caplog.text
    assert f"visible_chars={len(text)}" in caplog.text
    assert "escaped_compact=1" in caplog.text
    assert text not in caplog.text
    assert r"\u0e2a" not in caplog.text

    caplog.clear()
    plain = _QueueSession(
        [
            _body(
                [{"lang": "th", "text": text}],
                candidates_tokens=40,
                thoughts_tokens=7,
            )
        ]
    )
    _client(plain).translate(_request("hello", ["th"]))
    assert "escaped_compact=0" in caplog.text
    assert "candidates_tokens=40" in caplog.text
    assert text not in caplog.text


def test_short_cross_script_copy_is_untranslated_and_latin_names_stay():
    assert inspect_translation("それは大変でしたね", "それは大変でしたね", "th").check == "untranslated"
    assert inspect_translation("ありがとう", "ありがとう", "th").check == "untranslated"
    # 原文の短い引用に、対象の文字が続いていれば写しではない。
    assert inspect_translation("それは大変でしたね", "それは大変でしたねมันยากมาก", "th").ok
    assert inspect_translation("John", "John", "th").ok
    assert inspect_translation("haha", "hahaha", "th").ok
    assert inspect_translation("Sita", "Sita", "ne").ok


def test_token_inflation_ratio_matches_prod_shapes():
    assert token_count_is_inflated(612, 100, 1)
    assert token_count_is_inflated(612, 100, 2)
    assert token_count_is_inflated(223, 35, 1)
    assert token_count_is_inflated(223, 35, 2)
    assert not token_count_is_inflated(213, 179, 2)
    assert not token_count_is_inflated(321, 92, 3)
    assert not token_count_is_inflated(18, 5, 1)
    assert not token_count_is_inflated(0, 100, 5)
    # JSON の枠だけで約80トークンになる、5言語の短い語は落とさない。
    short = ["はい", "是", "हो", "ใช่", "Yes"]
    assert sum(len(word) for word in short) == 11
    assert not token_count_is_inflated(80, 11, 5)


def test_five_short_translations_are_not_token_inflation():
    words = [
        {"lang": "ja", "text": "はい"},
        {"lang": "zh", "text": "是"},
        {"lang": "ne", "text": "हो"},
        {"lang": "th", "text": "ใช่"},
        {"lang": "en", "text": "Yes"},
    ]
    assert sum(len(item["text"]) for item in words) == 11
    session = _QueueSession([_body(words, candidates_tokens=80)])
    results = _client(session).translate(
        _request("ok", ["ja", "zh", "ne", "th", "en"])
    )
    assert [item.lang for item in results] == ["ja", "zh", "ne", "th", "en"]
    assert len(session.calls) == 1


def test_quality_retry_transport_error_keeps_accepted_translations(caplog):
    caplog.set_level(logging.INFO)
    source = "malai thaha chaina"
    kept = "私にはわかりません"
    loop = "あも" * 20
    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "ja", "text": kept},
                    {"lang": "ne", "text": loop},
                ]
            )
        ]
    )
    session.post = _fail_after(session, requests.Timeout("timed out"))

    results = _client(session).translate(_request(source, ["ja", "ne"]))

    assert [(item.lang, item.text) for item in results] == [("ja", kept)]
    assert len(session.calls) == 2
    assert "accepted=1" in caplog.text
    assert "retry_targets=1" in caplog.text
    assert "error=Timeout" in caplog.text
    assert source not in caplog.text
    assert kept not in caplog.text
    assert loop not in caplog.text


def test_quality_retry_transport_error_raises_when_nothing_was_accepted():
    session = _QueueSession([_body([], finish="MAX_TOKENS", raw_text="{")])
    session.post = _fail_after(session, requests.ConnectionError("reset"))

    with pytest.raises(requests.ConnectionError):
        _client(session).translate(_request("ma bholi aaunchu hai", ["ja"]))
    assert len(session.calls) == 2


def _fail_after(session, error):
    def post(url, params=None, json=None, timeout=None):
        session.calls.append({"url": url, "params": params, "json": json, "timeout": timeout})
        if len(session.calls) > 1:
            raise error
        return _Response(session._bodies.pop(0))

    return post


def test_unicode_escapes_count_non_ascii_letters_only():
    assert count_non_ascii_letter_escapes(r'{"text":"\u0e01\u0041"}') == 1
    assert count_non_ascii_letter_escapes(r'{"text":"\\u0e01"}') == 0
    raw = json.dumps({"text": "ขอบคุณ"}, ensure_ascii=True)
    assert count_non_ascii_letter_escapes(raw) > 0
    assert count_non_ascii_letter_escapes(json.dumps({"text": "ขอบคุณ"}, ensure_ascii=False)) == 0


def test_inflated_tokens_retry_once_and_a_second_inflated_response_is_dropped(caplog):
    caplog.set_level(logging.INFO)
    thai = _script_fill("กขคงจฉชซญดตถทธนบปผฝพฟภมยรลวสหอ", 100)
    session = _QueueSession(
        [
            _body(
                [{"lang": "th", "text": thai}],
                candidates_tokens=612,
                ensure_ascii=True,
            ),
            _body(
                [{"lang": "th", "text": "พรุ่งนี้ประชุม"}],
                candidates_tokens=20,
            ),
        ]
    )

    results = _client(session).translate(_request("それは大変でしたね", ["th"]))

    assert [item.text for item in results] == ["พรุ่งนี้ประชุม"]
    assert len(session.calls) == 2
    assert RETRY_INSTRUCTION in _system(session.calls[1])
    assert "temperature" not in _payload(session.calls[1])["generationConfig"]
    assert "check=token_inflation" in caplog.text
    assert "candidates_tokens=612" in caplog.text
    assert "visible_chars=100" in caplog.text
    assert "confirmed=1" in caplog.text
    assert thai not in caplog.text
    assert "それは大変でしたね" not in caplog.text

    again = _QueueSession(
        [
            _body([{"lang": "th", "text": thai}], candidates_tokens=612),
            _body([{"lang": "th", "text": thai}], candidates_tokens=612),
        ]
    )
    assert _client(again).translate(_request("hello", ["th"])) == []
    assert len(again.calls) == 2


def test_normal_token_ratios_do_not_retry():
    thai = _script_fill("กขคงจฉชซญดตถทธนบปผฝพฟภมยรลวสหอ", 179)
    one = _QueueSession(
        [
            _body(
                [{"lang": "th", "text": thai}],
                candidates_tokens=213,
                thoughts_tokens=900,
            )
        ]
    )
    assert [item.text for item in _client(one).translate(_request("明日の会議です", ["th"]))] == [thai]
    assert len(one.calls) == 1

    myanmar = "မနက်ဖြန် ဆယ်နာရီမှာ အစည်းအဝေးရှိပါတယ်။ စာရွက်အသစ်ကို ကြည့်ပေးပါ။"[:30]
    nepali = _script_fill("कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसह", 31)
    vietnamese = "Cuoc hop ngay mai luc muoi gio."
    assert len(myanmar) + len(nepali) + len(vietnamese) == 92
    three = _QueueSession(
        [
            _body(
                [
                    {"lang": "my", "text": myanmar},
                    {"lang": "ne", "text": nepali},
                    {"lang": "vi", "text": vietnamese},
                ],
                candidates_tokens=321,
            )
        ]
    )
    results = _client(three).translate(_request("hello from the group", ["my", "ne", "vi"]))
    assert [item.lang for item in results] == ["my", "ne", "vi"]
    assert len(three.calls) == 1

    short = _QueueSession(
        [
            _body(
                [{"lang": "ja", "text": "こんにちは"}],
                candidates_tokens=18,
                thoughts_tokens=500,
                ensure_ascii=True,
            )
        ]
    )
    hello = _client(short).translate(_request("Hello", ["ja"]))
    assert [item.text for item in hello] == ["こんにちは"]
    assert len(short.calls) == 1


def test_escaped_json_alone_is_logged_and_a_lao_mark_still_fails(caplog):
    caplog.set_level(logging.INFO)
    # 文字数が少ない \\uXXXX は名前のエスケープとして残し、やり直さない。
    nonsense = "ねこがやね"
    kept = _QueueSession(
        [
            _body(
                [{"lang": "ja", "text": nonsense}],
                candidates_tokens=18,
                ensure_ascii=True,
            )
        ]
    )
    assert [item.text for item in _client(kept).translate(_request("Hello", ["ja"]))] == [nonsense]
    assert len(kept.calls) == 1
    assert "confirmed=0" in caplog.text
    assert "check=token_inflation" not in caplog.text
    assert nonsense not in caplog.text

    caplog.clear()
    thai = _script_fill("กขคงจฉชซญดตถทธนบปผฝพฟภมยรลวสหอ", 34) + "ກ"
    assert len(thai) == 35
    assert inspect_translation("hello", thai, "th").check == "foreign_script"
    session = _QueueSession(
        [
            _body([{"lang": "th", "text": thai}], candidates_tokens=223, ensure_ascii=True),
            _body([{"lang": "th", "text": "สวัสดี"}], candidates_tokens=12),
        ]
    )
    results = _client(session).translate(_request("Hello", ["th"]))
    assert [item.text for item in results] == ["สวัสดี"]
    assert "check=token_inflation" in caplog.text
    assert "visible_chars=35" in caplog.text
    assert "candidates_tokens=223" in caplog.text
    assert "confirmed=1" in caplog.text
    assert thai not in caplog.text


def test_short_japanese_copy_into_thai_is_retried():
    session = _QueueSession(
        [
            _body([{"lang": "th", "text": "それは大変でしたね"}]),
            _body([{"lang": "th", "text": "มันยากมากเลยนะ"}]),
        ]
    )
    results = _client(session).translate(_request("それは大変でしたね", ["th"]))
    assert [item.text for item in results] == ["มันยากมากเลยนะ"]
    assert len(session.calls) == 2
    assert _targets(session.calls[1]) == ["th"]


def test_escaped_compact_retries_the_whole_request_once(caplog):
    caplog.set_level(logging.INFO)
    # 174字の日本語から en+th。1711トークン / 682字は4倍未満で、倍率では拾えない。
    thai = _script_fill("กขคงจฉชซญดตถทธนบปผฝพฟภมยรลวสหอ", 400)
    sentence = "Please review the notes before the meeting tomorrow morning. "
    english = (sentence * 6)[:282]
    assert len(thai) + len(english) == 682
    assert count_non_ascii_letter_escapes(json.dumps(thai, ensure_ascii=True)) >= ESCAPED_COMPACT_MIN_ESCAPES
    assert not token_count_is_inflated(1711, 682, 2)
    assert inspect_translation("あ" * 174, thai, "th").ok
    assert inspect_translation("あ" * 174, english, "en").ok
    plain_en = "The meeting is tomorrow at ten."
    plain_th = "พรุ่งนี้ประชุมเวลาสิบโมง"
    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "en", "text": english},
                    {"lang": "th", "text": thai},
                ],
                candidates_tokens=1711,
                ensure_ascii=True,
            ),
            _body(
                [
                    {"lang": "en", "text": plain_en},
                    {"lang": "th", "text": plain_th},
                ],
                candidates_tokens=40,
            ),
        ]
    )

    results = _client(session).translate(_request("あ" * 174, ["en", "th"]))

    assert [(item.lang, item.text) for item in results] == [
        ("en", plain_en),
        ("th", plain_th),
    ]
    assert len(session.calls) == 2
    assert _targets(session.calls[1]) == ["en", "th"]
    assert RETRY_INSTRUCTION in _system(session.calls[1])
    assert "candidates_tokens=1711" in caplog.text
    assert "visible_chars=682" in caplog.text
    assert "confirmed=1" in caplog.text
    assert thai not in caplog.text
    assert english not in caplog.text
    assert r"\u0e1b" not in caplog.text

    # 81トークン / 18字 / 3言語は、言語ごとの床を足すと倍率では落ちない。エスケープだけで1回。
    caplog.clear()
    short = [
        {"lang": "ja", "text": "こんにちは"},
        {"lang": "th", "text": "สวัสดี"},
        {"lang": "en", "text": "Hello!!"},
    ]
    assert sum(len(item["text"]) for item in short) == 18
    assert not token_count_is_inflated(81, 18, 3)
    escaped_short = json.dumps([item["text"] for item in short], ensure_ascii=True)
    assert count_non_ascii_letter_escapes(escaped_short) >= ESCAPED_COMPACT_MIN_ESCAPES
    recovered = [
        {"lang": "ja", "text": "こんにちは"},
        {"lang": "th", "text": "สวัสดีครับ"},
        {"lang": "en", "text": "Hello"},
    ]
    short_session = _QueueSession(
        [
            _body(short, candidates_tokens=81, ensure_ascii=True),
            _body(recovered, candidates_tokens=20),
        ]
    )
    results = _client(short_session).translate(_request("やあ", ["ja", "th", "en"]))
    assert [item.text for item in results] == ["こんにちは", "สวัสดีครับ", "Hello"]
    assert len(short_session.calls) == 2
    assert _targets(short_session.calls[1]) == ["ja", "th", "en"]


def test_a_second_escaped_response_is_kept_when_other_checks_pass(caplog):
    caplog.set_level(logging.INFO)
    first = "พรุ่งนี้ประชุมเวลาสิบโมงครับ"
    second = "เอกสารใหม่อยู่บนโต๊ะครับ"
    raw_first = json.dumps(first, ensure_ascii=True)
    raw_second = json.dumps(second, ensure_ascii=True)
    assert escaped_compact_needs_retry(True, count_non_ascii_letter_escapes(raw_first))
    assert escaped_compact_needs_retry(True, count_non_ascii_letter_escapes(raw_second))
    assert not escaped_compact_needs_retry(True, ESCAPED_COMPACT_MIN_ESCAPES - 1)
    session = _QueueSession(
        [
            _body([{"lang": "th", "text": first}], candidates_tokens=30, ensure_ascii=True),
            _body([{"lang": "th", "text": second}], candidates_tokens=30, ensure_ascii=True),
            _body([{"lang": "th", "text": "ไม่ควรเรียกครั้งที่สาม"}], candidates_tokens=12),
        ]
    )

    results = _client(session).translate(_request("資料は机の上です", ["th"]))

    assert [item.text for item in results] == [second]
    assert len(session.calls) == 2
    assert first not in caplog.text
    assert second not in caplog.text


def test_escaped_retry_that_fails_the_guard_keeps_the_first_translation():
    first = "พรุ่งนี้ประชุมเวลาสิบโมงครับ"
    garbled = "สวัสดีກ"
    assert inspect_translation("明日の会議です", garbled, "th").check == "foreign_script"
    session = _QueueSession(
        [
            _body([{"lang": "th", "text": first}], candidates_tokens=30, ensure_ascii=True),
            _body([{"lang": "th", "text": garbled}], candidates_tokens=30, ensure_ascii=True),
        ]
    )

    results = _client(session).translate(_request("明日の会議です", ["th"]))

    assert [item.text for item in results] == [first]
    assert len(session.calls) == 2


def test_lowercase_latin_words_in_a_non_latin_script_are_retried_once(caplog):
    caplog.set_level(logging.INFO)
    source = "お疲れさまです、また明日"
    bad = "ทำงาน and วันนี้ พรเจอกันใหม่ครับ"
    assert inspect_translation(source, bad, "th").check == "stray_latin"
    clean = "วันนี้เหนื่อยมาก พรุ่งนี้เจอกันครับ"
    english = "Good work today, see you tomorrow."
    japanese = "今日はお疲れさまです。また明日。"
    assert inspect_translation(source, clean, "th").ok
    assert inspect_translation(source, english, "en").ok
    assert inspect_translation(source, japanese, "ja").ok
    assert inspect_translation(source, "พรุ่งนี้ Zoom ครับ", "th").ok
    assert inspect_translation(source, "ส่ง PDF กับ LINE มาครับ", "th").ok
    assert inspect_translation("会議は3pmです", "ประชุม 3pm ครับ", "th").ok
    assert inspect_translation("体重は50kgです", "น้ำหนัก 50 kg", "th").ok
    assert inspect_translation(source, "明日はZoomで会いましょう。", "ja").ok
    assert inspect_translation(source, "내일 PDF를 보내 주세요.", "ko").ok
    assert inspect_translation("See you and thanks", "and พรุ่งนี้ครับ", "th").ok
    assert inspect_translation(source, "วันนี้ and พรุ่งนี้", "th").check == "stray_latin"
    assert inspect_translation(source, "今日は and また明日", "ja").check == "stray_latin"

    session = _QueueSession(
        [
            _body(
                [
                    {"lang": "en", "text": english},
                    {"lang": "th", "text": bad},
                    {"lang": "ja", "text": japanese},
                ],
                candidates_tokens=72,
            ),
            _body([{"lang": "th", "text": clean}], candidates_tokens=20),
        ]
    )
    results = _client(session).translate(_request(source, ["en", "th", "ja"]))
    assert [(item.lang, item.text) for item in results] == [
        ("en", english),
        ("th", clean),
        ("ja", japanese),
    ]
    assert len(session.calls) == 2
    assert _targets(session.calls[1]) == ["th"]
    assert RETRY_INSTRUCTION in _system(session.calls[1])
    assert "check=stray_latin" in caplog.text
    assert bad not in caplog.text
    assert clean not in caplog.text


def test_a_second_stray_latin_translation_is_kept(caplog):
    caplog.set_level(logging.INFO)
    source = "お疲れさまです、また明日"
    first = "ทำงาน and วันนี้ พรเจอกันใหม่ครับ"
    second = "and เจอกันพรุ่งนี้ครับ"
    assert inspect_translation(source, first, "th").check == "stray_latin"
    assert inspect_translation(source, second, "th").check == "stray_latin"
    session = _QueueSession(
        [
            _body([{"lang": "th", "text": first}], candidates_tokens=72),
            _body([{"lang": "th", "text": second}], candidates_tokens=40),
            _body([{"lang": "th", "text": "ไม่ควรเรียกครั้งที่สาม"}], candidates_tokens=12),
        ]
    )
    results = _client(session).translate(_request(source, ["th"]))
    assert [item.text for item in results] == [second]
    assert len(session.calls) == 2
    assert "check=stray_latin" in caplog.text
    assert first not in caplog.text
    assert second not in caplog.text


def test_jouyou_kanji_outside_the_bmp_is_allowed():
    scold = "\U00020b9f"
    assert ord(scold) == 0x20B9F
    assert is_common_japanese_kanji(scold)
    assert inspect_translation(
        "Please do not scold him.",
        f"彼を{scold}らないでください。",
        "ja",
    ).ok
    rare = "\U00020000"
    assert not is_common_japanese_kanji(rare)
    verdict = inspect_translation("hello", f"これは{rare}です。", "ja")
    assert verdict.check == "rare_kanji"
