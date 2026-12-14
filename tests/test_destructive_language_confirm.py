"""言語を消す操作は、グループの確認ボタンまで保存しない。"""

import pytest

from src.domain import models
from src.domain.services.destructive_language_confirm import (
    DestructiveSpec,
    button_labels,
    confirmation_family,
    current_unix_time,
    localize_confirmation_copy,
    result_text,
)
from src.app.handlers.postback_handler import PostbackHandler
from tests.destructive_confirm_support import accept_destructive, destructive_postbacks
from tests.test_compound_language_command import _apply, _handler, _reset_decision
from tests.test_language_enrollment import RecordingLineClient, _ClearingRepo, _settings_event


def _labels(line):
    return [label for label, _data, _payload in destructive_postbacks(line)]


def test_confirm_applies_and_cancel_leaves_settings():
    line = RecordingLineClient()
    repo = _ClearingRepo(initial=["ja", "en", "th"])
    handler = _handler(repo, line)
    text = "英語と日本語にして"

    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    assert repo.languages == ["ja", "en", "th"]
    assert repo.replace_called is False
    assert _labels(line) == ["確定", "キャンセル"]
    body = line.last_text or ""
    assert "英語" in body
    assert "日本語" in body
    assert "タイ語" in body

    accept_destructive(line, repo, group_id="G", action="cancel")
    assert repo.languages == ["ja", "en", "th"]
    assert repo.replace_called is False
    assert "キャンセルしたよ" in (line.last_text or "")

    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    accept_destructive(line, repo, group_id="G", action="ok")
    assert repo.languages == ["en", "ja"]
    assert repo.replace_called is True


def test_expired_and_duplicate_postbacks_do_not_apply(monkeypatch):
    line = RecordingLineClient()
    repo = _ClearingRepo(initial=["ja", "en"])
    handler = _handler(repo, line)
    text = "リセット"

    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    assert repo.reset_called is False
    _label, data, payload = destructive_postbacks(line)[0]
    monkeypatch.setattr(
        "src.domain.services.destructive_language_confirm.current_unix_time",
        lambda: int(payload["exp"]) + 5,
    )
    PostbackHandler(line, repo).handle(
        models.PostbackEvent(
            event_type="postback",
            reply_token="token",
            group_id="G",
            user_id="U",
            sender_type="group",
            timestamp=0,
            data=data,
        )
    )
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en"]

    monkeypatch.setattr(
        "src.domain.services.destructive_language_confirm.current_unix_time",
        current_unix_time,
    )

    def _tap(payload_data):
        PostbackHandler(line, repo).handle(
            models.PostbackEvent(
                event_type="postback",
                reply_token="token",
                group_id="G",
                user_id="U",
                sender_type="group",
                timestamp=0,
                data=payload_data,
            )
        )

    _tap(data)
    assert repo.reset_called is True
    assert repo.languages == []

    repo.languages = ["ja"]
    repo.reset_called = False
    _tap(data)
    assert repo.reset_called is False
    assert repo.languages == ["ja"]


def test_postback_from_another_group_is_ignored():
    line = RecordingLineClient()
    repo = _ClearingRepo(initial=["ja", "en"])
    handler = _handler(repo, line)
    text = "リセット"
    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    _label, data, _payload = next(
        item for item in destructive_postbacks(line) if item[2].get("action") == "ok"
    )
    PostbackHandler(line, repo).handle(
        models.PostbackEvent(
            event_type="postback",
            reply_token="token",
            group_id="OTHER",
            user_id="U",
            sender_type="group",
            timestamp=0,
            data=data,
        )
    )
    assert repo.reset_called is False
    assert repo.languages == ["ja", "en"]


def test_confirmation_language_follows_the_instruction():
    cases = (
        ("リセット", "ja", ["確定", "キャンセル"], "翻訳言語をすべて消して"),
        ("reset", "en", ["Confirm", "Cancel"], "clear every translation language"),
        ("รีเซ็ตภาษาทั้งหมด", "th", ["ยืนยัน", "ยกเลิก"], "จะลบภาษาแปลทั้งหมด"),
        ("امسح كل اللغات", "ar", ["Confirm", "Cancel"], "clear every translation language"),
    )
    for text, lang, labels, snippet in cases:
        line = RecordingLineClient()
        repo = _ClearingRepo(initial=["ja", "en"])
        handler = _handler(repo, line)
        decision = _reset_decision(lang)
        handled = handler._handle_language_settings(_settings_event(text), decision, text)
        assert handled is True, text
        assert repo.reset_called is False, text
        assert _labels(line) == labels, text
        assert snippet in (line.last_text or ""), text


def test_confirmation_family_falls_back_for_mixed_and_unknown_text():
    assert confirmation_family("リセット", "en") == "ja"
    assert confirmation_family("reset", "ja") == "en"
    assert confirmation_family("รีเซ็ต", "en") == "th"
    assert confirmation_family("Hello リセット", "en") == "ja"
    assert confirmation_family("امسح كل اللغات", "ar") == "ar"
    assert confirmation_family("Efface toutes les langues", "fr") == "fr"
    assert confirmation_family("reset", "fr") == "fr"
    assert button_labels("ja") == ("確定", "キャンセル")
    assert button_labels("en") == ("Confirm", "Cancel")
    assert button_labels("th") == ("ยืนยัน", "ยกเลิก")
    assert button_labels("fr") == ("Confirm", "Cancel")


class _MarkingTranslator:
    """区切りで渡した確認文を、言語コード付きの短い文へ置き換える。"""

    def __init__(self):
        self.languages = []

    def translate(self, text, targets):
        language = targets[0]
        self.languages.append(language)
        if "\n---\n" not in text:
            return [models.TranslationResult(lang=language, text=f"<{language}>{text}")]
        parts = text.split("\n---\n")
        labels = ("title", "body", "yes", "no")
        translated = [f"<{language}>{labels[index]}" for index in range(len(parts))]
        return [models.TranslationResult(lang=language, text="\n---\n".join(translated))]


def test_unfixed_languages_translate_the_confirmation_card_and_cancel():
    for language, text in (("fr", "Efface toutes les langues"), ("ar", "امسح كل اللغات")):
        line = RecordingLineClient()
        repo = _ClearingRepo(initial=["ja", "en"])
        handler = _handler(repo, line)
        translator = _MarkingTranslator()
        handler._interface_translation = translator
        decision = _reset_decision(language)
        assert handler._handle_language_settings(_settings_event(text), decision, text) is True
        assert repo.reset_called is False
        assert _labels(line) == [f"<{language}>yes", f"<{language}>no"]
        assert f"<{language}>body" in (line.last_text or "")
        assert language in translator.languages

        _label, data, _payload = next(
            item for item in destructive_postbacks(line) if item[2].get("action") == "cancel"
        )
        _tap(line, repo, data, interface_translation=translator)
        assert repo.reset_called is False
        assert f"<{language}>" in (line.last_text or "")

    line = RecordingLineClient()
    repo = _ClearingRepo(initial=["ja", "en"])
    handler = _handler(repo, line)
    translator = _MarkingTranslator()
    handler._interface_translation = translator
    text = "Efface toutes les langues"
    assert handler._handle_language_settings(_settings_event(text), _reset_decision("fr"), text) is True
    _label, data, _payload = next(item for item in destructive_postbacks(line) if item[2].get("action") == "ok")
    _tap(line, repo, data, interface_translation=translator)
    assert repo.reset_called is True
    assert "<fr>" in (line.last_text or "")


def test_fixed_confirmation_languages_are_not_translated():
    translator = _MarkingTranslator()
    for text, language, labels in (
        ("リセット", "ja", ["確定", "キャンセル"]),
        ("reset", "en", ["Confirm", "Cancel"]),
        ("รีเซ็ตภาษาทั้งหมด", "th", ["ยืนยัน", "ยกเลิก"]),
    ):
        line = RecordingLineClient()
        repo = _ClearingRepo(initial=["ja", "en"])
        handler = _handler(repo, line)
        handler._interface_translation = translator
        assert handler._handle_language_settings(
            _settings_event(text),
            _reset_decision(language),
            text,
        ) is True
        assert _labels(line) == labels
    assert translator.languages == []


def test_overlong_translated_buttons_fall_back_to_english():
    def translate(text, targets):
        parts = text.split("\n---\n")
        parts[2] = "O" * 50
        parts[3] = "N" * 50
        return [models.TranslationResult(lang=targets[0], text="\n---\n".join(parts))]

    title, body, confirm, cancel = localize_confirmation_copy(
        "Confirm language change",
        "This will clear every translation language and turn translation off.",
        "Confirm",
        "Cancel",
        language="fr",
        translate=translate,
    )
    assert title.startswith("Confirm language")
    assert "clear every translation language" in body
    assert confirm == "Confirm"
    assert cancel == "Cancel"


class _DbConfirmRepo(_ClearingRepo):
    """確定は DB トランザクション。記録に失敗したらカードを出さない。"""

    def __init__(self):
        super().__init__(initial=["ja", "en", "th"])
        self.record_error: BaseException | None = RuntimeError("db down")
        self.stamp = "2026-12-14T02:33:00.000000+00:00"
        self.cancelled: list[str] = []

    def record_language_prompt(self, _group_id):
        if self.record_error:
            raise self.record_error
        return self.stamp

    def try_apply_destructive_change(self, *_args, **_kwargs):
        raise AssertionError("unrecorded confirmation must not be applied")

    def try_cancel_language_prompt(self, _group_id, issued_at=None):
        self.cancelled.append(issued_at)
        if issued_at == self.stamp:
            return models.LanguagePromptResult(status="applied")
        return models.LanguagePromptResult(status="stale")


def test_db_record_failure_does_not_issue_a_memory_confirmation():
    line = RecordingLineClient()
    repo = _DbConfirmRepo()
    handler = _handler(repo, line)
    text = "リセット"
    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    assert destructive_postbacks(line) == []
    assert repo.languages == ["ja", "en", "th"]
    assert "確認を保存できなかったよ" in (line.last_text or "")
    assert getattr(repo, "_destructive_issued", None) is None

    repo.record_error = None
    setattr(repo, "_destructive_issued", "stale-memory")
    setattr(repo, "_destructive_used", False)
    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    assert getattr(repo, "_destructive_issued", None) is None
    assert _labels(line) == ["確定", "キャンセル"]
    accept_destructive(line, repo, group_id="G", action="cancel")
    assert repo.cancelled == [repo.stamp]
    assert "キャンセルしたよ" in (line.last_text or "")


def test_unfixed_language_translates_the_retry_message():
    line = RecordingLineClient()
    repo = _DbConfirmRepo()
    handler = _handler(repo, line)
    translator = _MarkingTranslator()
    handler._interface_translation = translator
    text = "Efface toutes les langues"
    assert handler._handle_language_settings(_settings_event(text), _reset_decision("fr"), text) is True
    assert destructive_postbacks(line) == []
    assert "<fr>" in (line.last_text or "")
    assert "I couldn't save that confirmation" in (line.last_text or "")


def test_over_limit_reselection_is_translated():
    class _Languages:
        def fetch_group_languages(self, _group_id):
            return ["ja", "en", "th", "fr"]

    calls = []

    def translate(text, targets):
        calls.append(targets[0])
        return [models.TranslationResult(lang=targets[0], text=f"<{targets[0]}>{text}")]

    french = result_text(
        _Languages(),
        "G",
        DestructiveSpec(op="rm", remove=("vi",), family="fr", limit=2),
        translate=translate,
    )
    assert calls == ["fr"]
    assert french.startswith("<fr>")
    assert "You can set up to 2" in french

    japanese = result_text(
        _Languages(),
        "G",
        DestructiveSpec(op="rm", remove=("vi",), family="ja", limit=2),
        translate=translate,
    )
    assert "最大2つまで" in japanese
    assert calls == ["fr"]


def test_add_only_still_saves_without_confirmation():
    repo, reply, _line = _apply("タイ語を追加して", initial=("ja", "en"))
    assert repo.languages == ["ja", "en", "th"]
    assert "確定" not in reply
    assert "Confirm" not in reply


def _tap(line, repo, data, *, interface_translation=None):
    PostbackHandler(line, repo, interface_translation=interface_translation).handle(
        models.PostbackEvent(
            event_type="postback",
            reply_token="token",
            group_id="G",
            user_id="U",
            sender_type="group",
            timestamp=0,
            data=data,
        )
    )


def test_failed_save_leaves_the_confirmation_reusable():
    class _FlakyRepo(_ClearingRepo):
        def __init__(self, initial):
            super().__init__(initial=initial)
            self.failures_left = 1

        def replace_group_languages(self, group_id, languages):
            if self.failures_left:
                self.failures_left -= 1
                raise RuntimeError("db down")
            super().replace_group_languages(group_id, languages)

    line = RecordingLineClient()
    repo = _FlakyRepo(["ja", "en", "th"])
    handler = _handler(repo, line)
    text = "英語と日本語にして"
    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    _label, data, payload = next(item for item in destructive_postbacks(line) if item[2].get("action") == "ok")
    del _label, payload

    with pytest.raises(RuntimeError, match="db down"):
        _tap(line, repo, data)
    assert repo.languages == ["ja", "en", "th"]
    assert repo._destructive_used is False

    _tap(line, repo, data)
    assert repo.languages == ["en", "ja"]
    assert repo.replace_called is True


def test_completion_translates_languages_without_fixed_copy():
    class _Iface:
        def __init__(self):
            self.targets = []

        def translate(self, _text, targets):
            self.targets.append(list(targets))
            return [models.TranslationResult(lang=code, text=f"[{code}] done") for code in targets]

    line = RecordingLineClient()
    repo = _ClearingRepo(initial=["ja", "en"])
    handler = _handler(repo, line)
    text = "ベトナム語とフランス語にして"
    assert handler._handle_language_settings(_settings_event(text), _reset_decision(), text) is True
    _label, data, _payload = next(item for item in destructive_postbacks(line) if item[2].get("action") == "ok")
    iface = _Iface()
    _tap(line, repo, data, interface_translation=iface)

    assert repo.languages == ["vi", "fr"]
    assert iface.targets == [["vi", "fr"]]
    reply = line.last_text or ""
    assert "[vi] done" in reply
    assert "[fr] done" in reply
    assert "have been set" not in reply
