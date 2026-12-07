"""翻訳出力の上限・文字体系・繰り返しを、モックした Gemini 応答で確かめる。"""

import json
import logging
from datetime import datetime, timezone

import pytest

from src.domain.models import TranslationRequest
from src.domain.services.japanese_common_kanji import is_common_japanese_kanji
from src.domain.services.translation_output_guard import inspect_translation
from src.infra.gemini_generation_config import (
    OUTPUT_TOKEN_CEILING,
    OUTPUT_TOKEN_FLOOR,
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


def _body(translations, finish="STOP", raw_text=None):
    if raw_text is None:
        raw_text = json.dumps({"translations": translations}, ensure_ascii=False)
    return {
        "candidates": [
            {
                "finishReason": finish,
                "content": {"parts": [{"text": raw_text}]},
            }
        ]
    }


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
