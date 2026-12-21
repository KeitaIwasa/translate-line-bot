"""貼り付けた手順で言語が消えないことと、短いリセットは残ること。"""

from src.app.handlers.message_handler import MessageHandler
from src.domain import models
from src.domain.services.compound_language_command import read_compound_command
from src.domain.services.language_mention import explicit_replace_examples, read_mention
from src.domain.services.explicit_language_reset import allows_language_reset, message_is_only_reset
from src.domain.services.language_detection_service import LanguageDetectionService
from tests.test_language_enrollment import (
    DummyCommandRouter,
    DummyInterfaceTranslation,
    DummyLangPrefService,
    DummyTranslationService,
    RecordingLineClient,
    _ClearingRepo,
    _settings_event,
)

_PASTED_JA = (
    "グループ内で、KOTORIをメンションして次を送ってください。\n"
    "1. @KOTORI リセット\n"
    "2. @KOTORI 日本語とミャンマー語とベトナム語にして"
)
_SETTINGS_URL = "https://kotori.example/languages"


class _Pages:
    def create_language_settings_url(self, _group_id, *, family=""):
        del family
        return _SETTINGS_URL


def _handler(repo, line):
    return MessageHandler(
        line_client=line,
        translation_service=DummyTranslationService(),
        interface_translation=DummyInterfaceTranslation(),
        language_detector=LanguageDetectionService(),
        language_pref_service=DummyLangPrefService(models.LanguagePreference(supported=[])),
        command_router=DummyCommandRouter(),
        repo=repo,
        max_context_messages=1,
        max_group_languages=5,
        translation_retry=1,
        bot_mention_name="bot",
        subscription_service=_Pages(),
    )


def _reset_decision(lang="ja"):
    return models.CommandDecision(
        action="language_settings",
        operation="reset_all",
        instruction_language=lang,
        explicit_reset=True,
        ack_text="リセットしました",
    )


def _settings_link_actions(line):
    """テキスト本文には URL を残さず、Flex の URI アクションに載せる。"""

    found = []

    def _walk(node):
        if isinstance(node, dict):
            if node.get("type") == "text" and _SETTINGS_URL in (node.get("text") or ""):
                found.append("raw-text")
            if node.get("type") == "uri" and node.get("uri"):
                found.append(node["uri"])
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    messages = getattr(line, "last_messages", None)
    if not messages:
        messages = (getattr(line, "sent", None) or {}).get("messages") or []
    for message in messages:
        if message.get("type") == "text" and _SETTINGS_URL in (message.get("text") or ""):
            found.append("raw-text")
        _walk(message)
    return found


def _apply(text, *, initial=("ja", "en"), lang="ja", confirm=False):
    line = RecordingLineClient()
    repo = _ClearingRepo(initial=list(initial))
    handler = _handler(repo, line)
    handled = handler._handle_language_settings(_settings_event(text), _reset_decision(lang), text)
    assert handled is True
    if confirm:
        from tests.destructive_confirm_support import accept_destructive

        accept_destructive(line, repo, group_id="G")
    return repo, line.last_text or "", line


def test_one_line_commands_are_not_compound():
    for text in (
        "英語と日本語にして",
        "タイ語を追加して",
        "韓国語を外して",
        "リセット",
        "reset",
        "全部の言語を削除",
        "すべての言語を削除",
        "remove all languages",
        "English and Japanese",
        "Add Thai",
        "Remove Korean",
        "英语和日语",
        "添加泰语",
        "去掉韩语",
        "영어랑 일본어로 해 줘",
        "태국어 추가해 줘",
        "อังกฤษกับญี่ปุ่น",
        "เพิ่มไทย",
        "เอากาหลีออก",
    ):
        assert read_compound_command(text) is None, text


def test_short_reset_phrases_are_only_the_reset():
    for text in (
        "リセット",
        "reset",
        "言語設定をリセットして",
        "全部の言語を削除",
        "remove all languages",
        "リセットしてほしい",
        "Please reset everything",
    ):
        assert message_is_only_reset(text), text
        assert allows_language_reset(explicit_reset=False, text=text) is True
    sentence = "今日のミーティングが終わったら、言語設定をリセットしてから資料を共有します。"
    assert message_is_only_reset(sentence) is False
    assert allows_language_reset(explicit_reset=True, text=sentence) is False


def test_pasted_japanese_guidance_replaces_with_the_later_languages():
    command = read_compound_command(_PASTED_JA)
    assert command is not None
    assert command.action == "apply"
    assert command.mode == "replace"
    assert [code for code, _name in command.languages] == ["ja", "my", "vi"]

    repo, reply, _line = _apply(_PASTED_JA, confirm=True)
    assert repo.reset_called is False
    assert repo.languages == ["ja", "my", "vi"]
    assert repo.translation_enabled is True
    assert "have been reset" not in reply.lower()


def test_pasted_guidance_in_en_zh_ko_th_replaces_instead_of_clearing():
    samples = {
        "en": (
            "In the group, mention KOTORI and send the following:\n"
            "1. @KOTORI reset\n"
            "2. @KOTORI English and Japanese",
            ["en", "ja"],
        ),
        "zh": (
            "在群里提及KOTORI，然后发送下面的内容。\n"
            "1. @KOTORI 重置\n"
            "2. @KOTORI 日语、英语",
            ["ja", "en"],
        ),
        "ko": (
            "그룹에서 KOTORI를 멘션하고 다음을 보내 주세요.\n"
            "1. @KOTORI 초기화\n"
            "2. @KOTORI 영어랑 일본어",
            ["en", "ja"],
        ),
        "th": (
            "ในกลุ่มให้กล่าวถึง KOTORI แล้วส่งข้อความต่อไปนี้\n"
            "1. @KOTORI รีเซ็ต\n"
            "2. @KOTORI อังกฤษกับญี่ปุ่น",
            ["en", "ja"],
        ),
    }
    for lang, (text, codes) in samples.items():
        repo, _reply, _line = _apply(text, lang=lang)
        assert repo.reset_called is False, lang
        assert repo.languages == codes, lang
        assert repo.translation_enabled is True, lang


def test_numbered_list_without_a_bot_mention_replaces_languages():
    text = "1. リセット\n2. 日本語と英語にして"
    repo, _reply, _line = _apply(text)
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en"]
    assert repo.translation_enabled is True


def test_plain_reset_and_english_reset_still_clear_languages():
    for text, lang in (("リセット", "ja"), ("reset", "en"), ("全部の言語を削除", "ja")):
        repo, reply, _line = _apply(text, lang=lang, confirm=True)
        assert repo.reset_called is True, text
        assert repo.languages == [], text
        assert repo.translation_enabled is False, text
        if lang == "en":
            assert "have been reset" in reply.lower(), text
        else:
            assert "リセットしたよ" in reply, text


def test_reset_word_inside_a_long_sentence_does_not_change_settings():
    text = "今日のミーティングが終わったら、言語設定をリセットしてから資料を共有します。それまでに参加者へ連絡します。"
    repo, reply, _line = _apply(text, initial=("ja", "en", "th"))
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en", "th"]
    assert repo.translation_enabled is True
    assert "英語と日本語にして" in reply
    assert _SETTINGS_URL not in reply
    assert _settings_link_actions(_line) == [_SETTINGS_URL]


def test_unsupported_languages_in_the_second_step_do_not_clear_settings():
    samples = (
        "1. リセット\n2. クリンゴン語とエスペラント語",
        "1. reset\n2. Klingon and Esperanto",
    )
    for text in samples:
        repo, reply, _line = _apply(text, initial=("ja", "en"))
        assert repo.reset_called is False, text
        assert repo.languages == ["ja", "en"], text
        assert repo.translation_enabled is True, text
        assert "英語と日本語にして" in reply or "English and Japanese" in reply
        assert _SETTINGS_URL not in reply
        assert _settings_link_actions(_line) == [_SETTINGS_URL]
        assert "クリンゴン" in reply or "Klingon" in reply


def test_mixed_language_steps_keep_the_final_set():
    text = "1. reset\n2. 日本語と English\n3. 태국어 추가해 줘"
    repo, _reply, _line = _apply(text, initial=("ko", "vi"), lang="en", confirm=True)
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en", "th"]
    assert repo.translation_enabled is True


def test_line_separated_add_and_remove_do_not_reset():
    text = "タイ語を追加して\n韓国語を外して"
    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"), confirm=True)
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en", "th"]
    assert repo.translation_enabled is True


def test_emoji_and_numbers_do_not_change_settings():
    for text in ("😀😀😂", "12345", "1 2 3"):
        repo, reply, _line = _apply(text, initial=("ja", "en"))
        assert repo.reset_called is False, text
        assert repo.languages == ["ja", "en"], text
        assert repo.translation_enabled is True, text
        assert "have been reset" not in reply.lower()


def test_very_long_pasted_text_does_not_change_settings():
    text = (
        "グループ内で、KOTORIをメンションして次を送ってください。言語をリセットする話も含まれます。\n"
        + ("この文章は操作手順ではなく、設定を変えないための長い説明です。リセットという語もここにある。\n" * 40)
    )
    assert len(text) > 1000
    repo, reply, _line = _apply(text, initial=("ja", "my", "vi"))
    assert repo.reset_called is False
    assert repo.languages == ["ja", "my", "vi"]
    assert repo.translation_enabled is True
    assert "英語と日本語にして" in reply
    assert _SETTINGS_URL not in reply
    assert _settings_link_actions(_line) == [_SETTINGS_URL]


def test_unregistered_instruction_language_translates_the_one_line_prompt():
    class _Translator:
        def __init__(self):
            self.languages = []

        def translate(self, **kwargs):
            self.languages.append(list(kwargs["candidate_languages"]))
            return [models.TranslationResult(lang="vi", text="[vi]send one line")]

    line = RecordingLineClient()
    repo = _ClearingRepo(initial=["ja", "en"])
    handler = _handler(repo, line)
    handler._translation = _Translator()
    text = "1. reset\n2. Klingon and Esperanto"
    decision = models.CommandDecision(
        action="language_settings",
        operation="reset_all",
        instruction_language="vi",
        explicit_reset=True,
        ack_text="",
    )
    assert handler._handle_language_settings(_settings_event(text), decision, text) is True
    assert repo.languages == ["ja", "en"]
    assert handler._translation.languages == [["vi"]]
    assert "[vi]send one line" in (line.last_text or "")


def test_a_temporary_one_language_gap_still_applies_the_later_add():
    """途中で1言語になっても、続く追加で2言語に戻るなら保存する。"""

    text = "1. 英語を外して\n2. タイ語を追加して"
    repo, _reply, _line = _apply(text, initial=("ja", "en"), confirm=True)
    assert repo.languages == ["ja", "th"]


def test_a_final_single_language_after_steps_still_asks():
    text = "1. 英語を外して\n2. 日本語を外して"
    repo, reply, _line = _apply(text, initial=("ja", "en"))
    assert repo.languages == ["ja", "en"]
    assert repo.replace_called is False
    assert repo.apply_called is False
    assert "双方向" in reply


def test_swap_of_an_unset_language_asks_and_saves_nothing():
    """入れ替え元がまだ無い手順は、あとの追加も保存しない。"""

    text = "1. 韓国語をタイ語に変えて\n2. 英語を追加して"
    repo, reply, _line = _apply(text, initial=("ja", "en"))
    assert repo.languages == ["ja", "en"]
    assert repo.replace_called is False
    assert repo.apply_called is False
    assert "th" not in repo.languages
    assert "どちらを外して" in reply
    assert "日本語" in reply
    assert "英語" in reply

    english = "1. change Korean to Thai\n2. Add English"
    repo, reply, _line = _apply(english, initial=("ja", "en"))
    assert repo.languages == ["ja", "en"]
    assert "Which language should I replace" in reply


def test_swap_source_can_come_from_an_earlier_step():
    """前の手順で足した言語は、次の入れ替えの元になれる。元の日本語と英語は残る。"""

    text = "1. 韓国語を追加して\n2. 韓国語をタイ語に変えて"
    repo, _reply, _line = _apply(text, initial=("ja", "en"))
    assert repo.languages == ["ja", "en", "th"]


def test_remove_of_an_unset_language_in_steps_asks_and_saves_nothing():
    text = "1. フランス語を外して\n2. タイ語を追加して"
    repo, reply, _line = _apply(text, initial=("ja", "en"))
    assert repo.languages == ["ja", "en"]
    assert repo.replace_called is False
    assert repo.apply_called is False
    assert "フランス語" in reply
    assert "設定されていない" in reply


def test_swap_steps_keep_direction_and_do_not_drop_other_languages():
    text = "1. 韓国語をタイ語に変えて\n2. 英語を追加して"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "apply"
    assert command.mode == "add_remove"
    assert [code for code, _name in command.languages] == ["th", "en"]
    assert command.remove == ("ko",)

    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"), confirm=True)
    assert repo.languages == ["ja", "en", "th"]


def test_unclear_swap_in_steps_does_not_change_settings():
    text = "1. 英語と日本語を中国語に変えて\n2. タイ語を追加して"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "ask"
    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"))
    assert repo.languages == ["ja", "en", "ko"]
    assert repo.replace_called is False


def test_add_and_remove_in_one_step_do_not_replace_the_group():
    text = "1. タイ語を外して韓国語を追加して\n2. フランス語を追加して"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "apply"
    assert command.mode == "add_remove"
    assert [code for code, _name in command.languages] == ["ko", "fr"]
    assert command.remove == ("th",)

    repo, _reply, _line = _apply(text, initial=("ja", "en", "th"), confirm=True)
    assert repo.languages == ["ja", "en", "ko", "fr"]


def test_unmentioned_language_is_kept_unless_a_step_replaces():
    """手順に出てこない言語は、明示のリセットか置換が無い限り残る。"""

    sentinel = "vi"
    initial = ("ja", "en", "th", "ko", sentinel)
    patches = (
        "1. タイ語を外して韓国語を追加して\n2. フランス語を追加して",
        "1. 韓国語を追加してタイ語を外して\n2. フランス語を追加して",
        "1. Add Thai and remove Korean\n2. Add French",
        "1. 去掉泰语\n2. 添加韩语",
        "タイ語を追加して\n韓国語を外して",
    )
    for text in patches:
        repo, _reply, _line = _apply(text, initial=initial, confirm=True)
        assert sentinel in repo.languages, text
        assert "ja" in repo.languages, text

    # 入れ替え先が既にあるときは、1行と同じく保存しない。無関係な言語も残る
    for text in (
        "1. 韓国語をタイ語に変えて\n2. フランス語を追加して",
        "1. change Korean to Thai and add English\n2. Add French",
    ):
        repo, reply, _line = _apply(text, initial=initial)
        assert repo.languages == list(initial), text
        assert repo.replace_called is False
        assert "French" not in reply and "フランス語を足して" not in reply

    replacements = (
        "1. リセット\n2. 英語と日本語にして",
        "1. 英語と日本語にして\n2. フランス語を追加して",
        "1. French only\n2. Add Thai",
    )
    for text in replacements:
        command = read_compound_command(text)
        assert command is not None
        assert command.mode == "replace", text
        repo, _reply, _line = _apply(text, initial=initial, confirm=True)
        assert sentinel not in repo.languages, text


def test_a_step_with_a_stray_language_does_not_change_settings():
    text = "1. タイ語を外して韓国語\n2. フランス語を追加して"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "ask"
    repo, _reply, _line = _apply(text, initial=("ja", "en", "th"))
    assert repo.languages == ["ja", "en", "th"]
    assert repo.replace_called is False


def test_a_later_set_replaces_earlier_languages():
    text = "1. reset\n2. English and Japanese\n3. French only"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "apply"
    assert command.mode == "replace"
    assert [code for code, _name in command.languages] == ["fr"]


def test_a_later_remove_cancels_an_earlier_add():
    command = read_compound_command("タイ語を追加して\nタイ語を外して")
    assert command is not None
    assert command.action == "apply"
    assert command.mode == "remove"
    assert [code for code, _name in command.languages] == ["th"]

    untouched, _reply, _line = _apply("タイ語を追加して\nタイ語を外して", initial=("ja", "en"))
    assert untouched.languages == ["ja", "en"]

    removed, _reply, _line = _apply(
        "タイ語を追加して\nタイ語を外して",
        initial=("ja", "en", "th"),
        confirm=True,
    )
    assert removed.languages == ["ja", "en"]

    restored = read_compound_command("韓国語を外して\n韓国語を追加して")
    assert restored is not None
    assert restored.mode == "add"
    assert [code for code, _name in restored.languages] == ["ko"]


def test_newline_language_list_is_one_enumeration():
    """改行だけの言語名は、行ごとの置換にせず1つの集合にする。"""

    for text in (
        "日本語\n英語",
        "@KOTORI - AI翻訳 日本語\n英語",
        "日本語\n英語とタイ語",
    ):
        command = read_compound_command(text)
        assert command is not None, text
        assert command.action == "apply", text
        assert command.mode == "replace", text

    pair = read_compound_command("日本語\n英語")
    assert [code for code, _name in pair.languages] == ["ja", "en"]
    mentioned = read_compound_command("@KOTORI - AI翻訳 日本語\n英語")
    assert [code for code, _name in mentioned.languages] == ["ja", "en"]
    three = read_compound_command("日本語\n英語とタイ語")
    assert [code for code, _name in three.languages] == ["ja", "en", "th"]

    repo, _reply, _line = _apply("日本語\n英語", initial=("th", "ko"), confirm=True)
    assert repo.languages == ["ja", "en"]
    repo, _reply, _line = _apply("日本語\n英語とタイ語", initial=("ko",), confirm=True)
    assert repo.languages == ["ja", "en", "th"]
    repo, _reply, _line = _apply("@KOTORI - AI翻訳 日本語\n英語", initial=("th",), confirm=True)
    assert repo.languages == ["ja", "en"]


def test_bare_lines_join_an_explicit_operation_instead_of_replacing_per_line():
    """言語名だけの行は、明示的な追加・削除・置換と混ぜても最後の行だけにしない。"""

    added = read_compound_command("日本語\n英語を追加して")
    assert added is not None
    assert added.mode == "add"
    assert [code for code, _name in added.languages] == ["ja", "en"]
    repo, _reply, _line = _apply("日本語\n英語を追加して", initial=("th",))
    assert repo.languages == ["th", "ja", "en"]

    added_after = read_compound_command("英語を追加して\n日本語")
    assert added_after is not None
    assert added_after.mode == "add"
    assert [code for code, _name in added_after.languages] == ["en", "ja"]

    removed = read_compound_command("日本語\nタイ語を外して")
    assert removed is not None
    assert removed.mode == "add_remove"
    assert [code for code, _name in removed.languages] == ["ja"]
    assert removed.remove == ("th",)
    repo, _reply, _line = _apply("日本語\nタイ語を外して", initial=("ja", "en", "th"), confirm=True)
    assert repo.languages == ["ja", "en"]

    # 置換のあとの言語名は、その集合に足す。前の列挙は、あとの明示的な置換が捨てる
    kept = read_compound_command("英語と日本語にして\nフランス語")
    assert kept is not None
    assert kept.mode == "replace"
    assert [code for code, _name in kept.languages] == ["en", "ja", "fr"]
    replaced = read_compound_command("フランス語\n英語と日本語にして")
    assert replaced is not None
    assert replaced.mode == "replace"
    assert [code for code, _name in replaced.languages] == ["en", "ja"]


def test_explicit_replace_phrases_are_set_steps_not_lists():
    """読み取りが受け付ける置換の印は、次の行があっても list ではなく set。"""

    for phrase in explicit_replace_examples():
        parsed = read_mention(phrase)
        assert parsed.kind == "languages", phrase
        assert parsed.mode == "set", phrase
        command = read_compound_command(f"{phrase}\nAdd Thai")
        assert command is not None, phrase
        assert command.action == "apply", phrase
        assert command.mode == "replace", phrase
        codes = [code for code, _name in command.languages]
        assert "th" in codes, phrase
        for code, _name in parsed.languages:
            assert code in codes, phrase


def test_set_then_add_drops_languages_that_were_not_named():
    text = "Set English and Japanese\nAdd Thai"
    command = read_compound_command(text)
    assert command is not None
    assert command.mode == "replace"
    assert [code for code, _name in command.languages] == ["en", "ja", "th"]
    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"), confirm=True)
    assert repo.languages == ["en", "ja", "th"]

    text = "日本語と英語に設定して\nタイ語を追加して"
    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"), confirm=True)
    assert repo.languages == ["ja", "en", "th"]


def test_thai_remove_verb_is_not_a_full_replace():
    """タイ語の削除は置換にしない。日英韓から韓国語を外し、タイ語を足す。"""

    text = "1. ลบภาษาเกาหลี\n2. เพิ่มภาษาไทย"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "apply"
    assert command.mode == "add_remove"
    assert [code for code, _name in command.languages] == ["th"]
    assert command.remove == ("ko",)
    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"), confirm=True)
    assert repo.languages == ["ja", "en", "th"]

    for phrase in (
        "1. เอาภาษาเกาหลีออก\n2. เพิ่มภาษาไทย",
        "1. นำภาษาเกาหลีออก\n2. เพิ่มภาษาไทย",
        "1. ยกเลิกภาษาเกาหลี\n2. เพิ่มภาษาไทย",
        "1. ลบภาษาเกาหลีออก\n2. เพิ่มภาษาไทย",
    ):
        parsed = read_compound_command(phrase)
        assert parsed is not None, phrase
        assert parsed.action == "apply", phrase
        assert parsed.mode == "add_remove", phrase
        assert [code for code, _name in parsed.languages] == ["th"], phrase
        assert parsed.remove == ("ko",), phrase


def test_remove_then_add_stays_add_remove_in_each_language():
    """ja/en/zh/ko の削除動詞は、番号付きでも全体の置換にしない。"""

    samples = (
        "1. 韓国語を外して\n2. タイ語を追加して",
        "1. Remove Korean\n2. Add Thai",
        "1. 去掉韩语\n2. 添加泰语",
        "1. 한국어 빼 줘\n2. 태국어 추가해 줘",
    )
    for text in samples:
        command = read_compound_command(text)
        assert command is not None, text
        assert command.action == "apply", text
        assert command.mode == "add_remove", text
        assert command.remove == ("ko",), text
        assert [code for code, _name in command.languages] == ["th"], text


def test_glue_verb_without_a_role_asks_instead_of_replacing():
    """操作語を外したあとに役割が無い行は、番号付きでも置換しない。"""

    text = "1. รีเซ็ตภาษาอังกฤษ\n2. เพิ่มภาษาไทย"
    command = read_compound_command(text)
    assert command is not None
    assert command.action == "ask"
    repo, _reply, _line = _apply(text, initial=("ja", "en", "ko"))
    assert repo.languages == ["ja", "en", "ko"]
    assert repo.replace_called is False

    # 设置 は置換の動詞なので、番号付きの設定のまま
    named = read_compound_command("1. 设置英语\n2. 添加泰语")
    assert named is not None
    assert named.action == "apply"
    assert named.mode == "replace"
    assert [code for code, _name in named.languages] == ["en", "th"]


def test_numbered_language_lines_stay_sequential_steps():
    command = read_compound_command("1. 日本語\n2. 英語")
    assert command is not None
    assert command.mode == "replace"
    assert [code for code, _name in command.languages] == ["en"]


def test_one_line_language_commands_still_update_without_a_reset():
    repo, _reply, _line = _apply("英語と日本語にして", initial=("th", "ko"), confirm=True)
    assert repo.reset_called is False
    assert repo.languages == ["en", "ja"]
    assert repo.translation_enabled is True

    repo, _reply, _line = _apply("タイ語を追加して", initial=("ja", "en"))
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en", "th"]

    repo, _reply, _line = _apply("韓国語を外して", initial=("ja", "en", "ko"), confirm=True)
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en"]
    assert repo.translation_enabled is True
