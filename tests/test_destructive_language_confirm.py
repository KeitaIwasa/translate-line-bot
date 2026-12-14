"""言語を消す操作は、グループの確認ボタンまで保存しない。"""

from src.domain import models
from src.domain.services.destructive_language_confirm import (
    button_labels,
    confirmation_family,
    current_unix_time,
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
    assert confirmation_family("امسح كل اللغات", "ar") == "en"
    assert confirmation_family("Efface toutes les langues", "fr") == "en"
    assert button_labels("ja") == ("確定", "キャンセル")
    assert button_labels("en") == ("Confirm", "Cancel")
    assert button_labels("th") == ("ยืนยัน", "ยกเลิก")
    assert button_labels("fr") == ("Confirm", "Cancel")


def test_add_only_still_saves_without_confirmation():
    repo, reply = _apply("タイ語を追加して", initial=("ja", "en"))
    assert repo.languages == ["ja", "en", "th"]
    assert "確定" not in reply
    assert "Confirm" not in reply
