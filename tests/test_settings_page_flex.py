"""言語設定ページの長い URL は、本文ではなく Flex のボタンで送る。"""

from src.domain import models
from src.presentation.guidance_cards import settings_link_copy
from src.presentation.rich_message import utf16_len
from tests.test_language_setup_flow import _Line, _Repo, _Subs, _event, _handler


class _Translated:
    def __init__(self, text):
        self.text = text


class _Translator:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def translate(self, base_text, target_languages):
        self.calls.append((base_text, list(target_languages)))
        return [_Translated(self.text)]


def _uris(message):
    found = []

    def _walk(node):
        if isinstance(node, dict):
            if node.get("type") == "uri" and node.get("uri"):
                found.append(node["uri"])
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(message)
    return found


def _footer_action(message):
    footer = ((message.get("contents") or {}).get("footer") or {}).get("contents") or []
    return (footer[0] or {}).get("action") or {}


def test_over_limit_reply_is_a_flex_button_without_a_raw_url():
    repo = _Repo(["en", "ja", "th"])
    line = _Line()
    subs = _Subs()
    handler = _handler(repo, line, subs)
    decision = models.CommandDecision(
        action="language_settings",
        operation="add",
        languages_to_add=[models.LanguageChoice(code="fr", name="フランス語")],
        instruction_language="ja",
    )

    assert handler._handle_language_settings(_event("フランス語も追加して"), decision, "フランス語も追加して") is True

    assert repo.languages == ["en", "ja", "th"]
    messages = line.last_messages or []
    assert messages and messages[0]["type"] == "flex"
    flex = messages[0]
    assert "今は" in (line.last_text or "")
    assert "どれを外す" in (line.last_text or "")
    assert "フランス語" in (line.last_text or "")
    assert "いつでも言語設定を変えられるよ" in (line.last_text or "")
    body = flex["contents"]["body"]
    assert "http" not in str(body)
    for message in messages:
        if message.get("type") == "text":
            assert "http" not in message.get("text", "")
    action = _footer_action(flex)
    assert action["type"] == "uri"
    assert "group-languages" in action["uri"]
    assert action["uri"].startswith("https://kotori-ai.com/api/group-languages?")
    assert subs.calls[-1][0] == "G"
    assert action["label"] == "言語設定"
    assert utf16_len(action["label"]) <= 20
    assert flex["altText"] == "言語設定"
    assert "http" not in flex["altText"]
    assert all(item["action"]["type"] == "postback" for item in (flex.get("quickReply") or {}).get("items") or []) or "quickReply" not in flex


def test_unregistered_language_uses_a_short_translation_or_english():
    short_label, short_alt = settings_link_copy("fr", _Translator("Réglages").translate)
    assert short_label == "Réglages"
    assert short_alt == "Réglages"
    assert utf16_len(short_label) <= 20

    long_label, long_alt = settings_link_copy("fr", _Translator("Paramètres de langue du groupe").translate)
    assert long_label == "Language settings"
    assert long_alt == "Paramètres de langue du groupe"
    assert utf16_len(long_label) <= 20

    repo = _Repo(["en", "ja", "th"])
    line = _Line()
    handler = _handler(repo, line, _Subs())
    handler._interface_translation = _Translator("Réglages")
    decision = models.CommandDecision(
        action="language_settings",
        operation="add",
        languages_to_add=[models.LanguageChoice(code="fr", name="français")],
        instruction_language="fr",
    )
    assert handler._handle_language_settings(_event("ajoute le français"), decision, "ajoute le français") is True
    flex = (line.last_messages or [None])[0]
    assert flex["type"] == "flex"
    action = _footer_action(flex)
    assert action["label"] == "Réglages"
    assert flex["altText"] == "Réglages"
    assert "http" not in str(flex["contents"]["body"])
    assert _uris(flex) == [action["uri"]]


def test_settings_reply_button_uses_the_same_url():
    repo = _Repo(["ja", "en"])
    line = _Line()
    subs = _Subs()
    handler = _handler(repo, line, subs)
    handler._handle_command(_event("設定"), "設定")
    flex = line.last_messages[0]
    assert flex["type"] == "flex"
    action = _footer_action(flex)
    assert action["type"] == "uri"
    assert action["label"] == "言語設定"
    assert action["uri"] in _uris(flex)
    assert "http" not in str(flex["contents"]["body"])
    assert flex["altText"] == "言語設定"


def test_replace_still_asks_for_confirmation_instead_of_opening_the_page():
    repo = _Repo(["th", "ko"])
    line = _Line()
    handler = _handler(repo, line, _Subs())
    decision = models.CommandDecision(
        action="language_settings",
        operation="reset_all",
        languages_to_add=[
            models.LanguageChoice(code="en", name="英語"),
            models.LanguageChoice(code="ja", name="日本語"),
        ],
        instruction_language="ja",
        explicit_reset=False,
    )
    assert handler._handle_language_settings(_event("英語と日本語にして"), decision, "英語と日本語にして") is True
    assert repo.languages == ["th", "ko"]
    flex = line.last_messages[0]
    actions = [
        component.get("action") or {}
        for component in ((flex.get("contents") or {}).get("footer") or {}).get("contents") or []
    ]
    assert actions
    assert all(action.get("type") == "postback" for action in actions)
    assert _uris(flex) == []
