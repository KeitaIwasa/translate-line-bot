from __future__ import annotations

import logging
from typing import Dict, List, Tuple

from ...domain import models
from ...domain.ports import LinePort, MessageRepositoryPort
from ...domain.services.interface_translation_service import InterfaceTranslationService
from ...domain.services.subscription_service import SubscriptionService
from ...domain.services.current_languages_question import (
    current_languages_base_text,
    current_languages_localized_text,
)
from ...domain.services.language_mention import (
    single_language_copy,
    speaker_ui_family,
    howto_prompt,
    language_quick_replies,
)
from ...domain.services.destructive_language_confirm import (
    cancel_text,
    commit_confirmed_change,
    consume_confirmation,
    localize_notice,
    parse_postback,
    result_text,
)
from ...domain.services.language_settings_service import LanguageSettingsService
from ...presentation.guidance_cards import settings_link_copy, settings_page_card
from ...presentation.reply_formatter import strip_source_echo
from ...presentation.rich_message import render_guidance, split_urls
from ..subscription_texts import (
    SUBS_CANCEL_ABORTED_TEXT,
    SUBS_CANCEL_DONE_TEXT,
    SUBS_CANCEL_FAIL_TEXT,
    SUBS_NOT_PRO_TEXT,
    SUBS_OWNER_ONLY_TEXT,
)
from ..ui_strings import has_ui_text, resolve_ui_language, ui_text, ui_text_multilingual
from ..subscription_postback import decode_postback_payload
from ..subscription_templates import build_subscription_cancel_confirm

logger = logging.getLogger(__name__)



class PostbackHandler:
    def __init__(
        self,
        line_client: LinePort,
        repo: MessageRepositoryPort,
        max_group_languages: int = 5,
        interface_translation: InterfaceTranslationService | None = None,
        subscription_service: SubscriptionService | None = None,
        language_settings_service: LanguageSettingsService | None = None,
        bot_mention_name: str = "",
    ) -> None:
        self._line = line_client
        self._repo = repo
        self._bot_mention_name = bot_mention_name
        self._max_group_languages = max_group_languages
        self._interface_translation = interface_translation
        self._subscription_service = subscription_service or SubscriptionService(repo, "", "")
        self._lang_settings = language_settings_service or LanguageSettingsService(
            repo,
            preference_analyzer=None,  # type: ignore[arg-type]
            interface_translation=interface_translation or InterfaceTranslationService(None),  # type: ignore[arg-type]
            max_group_languages=max_group_languages,
            bot_mention_name=bot_mention_name,
        )

    def handle(self, event: models.PostbackEvent) -> None:
        if not event.data or not event.reply_token or not event.group_id:
            return

        if event.data.startswith("langmenu="):
            self._handle_language_menu(event)
            return

        payload = decode_postback_payload(event.data)
        if not payload:
            logger.debug("Ignoring unknown postback", extra={"data": event.data})
            return

        kind = payload.get("kind")
        if kind == "language_destructive":
            self._handle_destructive_language(event, payload)
            return
        if kind == "language_confirm":
            self._handle_language_confirm(event, payload)
            return

        if kind and kind.startswith("cancel"):
            self._handle_subscription_cancel(event, payload)
            return

        logger.debug("Unhandled postback kind", extra={"kind": kind})

    def _handle_destructive_language(self, event: models.PostbackEvent, payload: Dict) -> None:
        """確定のときだけ言語を変える。期限切れ・再タップ・別グループは無視する。"""

        group_id = event.group_id or ""
        action, spec = parse_postback(payload, group_id=group_id)
        if action not in {"ok", "cancel"} or spec is None:
            logger.info(
                "Destructive language confirmation ignored",
                extra={"group_id": group_id, "reason": action},
            )
            return
        issued = str(payload.get("id") or "")
        if action == "cancel":
            status = consume_confirmation(self._repo, group_id, issued)
            if status != "applied":
                logger.info(
                    "Destructive language confirmation ignored",
                    extra={"group_id": group_id, "reason": status},
                )
                return
            if event.reply_token:
                notice = localize_notice(
                    cancel_text(spec.family),
                    spec.family,
                    self._interface_translate(),
                )
                self._line.reply_text(event.reply_token, notice)
            return
        try:
            status = commit_confirmed_change(self._repo, group_id, issued, spec)
        except Exception:  # pylint: disable=broad-except
            logger.exception(
                "Destructive language save failed; confirmation was not consumed",
                extra={"group_id": group_id},
            )
            raise
        if status != "applied":
            logger.info(
                "Destructive language confirmation ignored",
                extra={"group_id": group_id, "reason": status},
            )
            return
        if event.reply_token:
            url = self._language_settings_url(group_id, spec.family)
            self._reply_link_card(
                event.reply_token,
                result_text(
                    self._repo,
                    group_id,
                    spec,
                    url=url,
                    translate=self._interface_translate(),
                ),
                lang=spec.family,
                url=url,
            )

    def _handle_language_confirm(self, event: models.PostbackEvent, payload: Dict) -> None:
        action = payload.get("action")
        primary_language = (payload.get("primary_language") or "").lower()
        if action == "confirm":
            langs = payload.get("languages") or []
            tuples: List[Tuple[str, str]] = [
                (item.get("code", ""), item.get("name", "")) for item in langs if item.get("code")
            ]
            issued_at = payload.get("issued_at")
            confirm_kwargs = {}
            if isinstance(issued_at, str) and issued_at:
                confirm_kwargs["issued_at"] = issued_at
            bundle = self._lang_settings.confirm(
                group_id=event.group_id,
                languages=tuples,
                primary_language=primary_language,
                completion_text=payload.get("completion_text"),
                limit_text=payload.get("limit_text"),
                settings_url=self._language_settings_url(event.group_id, ""),
                **confirm_kwargs,
            )
            if not bundle:
                logger.info(
                    "Duplicate language confirmation ignored",
                    extra={"group_id": event.group_id, "languages": [code for code, _ in tuples]},
                )
                return
            if event.reply_token and bundle.texts:
                self._reply_link_card(
                    event.reply_token,
                    bundle.texts[0],
                    lang=primary_language,
                    url=self._language_settings_url(event.group_id, primary_language),
                )
            if bundle.notice_kind == "stale":
                logger.info(
                    "Stale language confirmation ignored",
                    extra={"group_id": event.group_id, "languages": [code for code, _ in tuples]},
                )
                return
            logger.info(
                "Language preferences saved",
                extra={"group_id": event.group_id, "languages": [code for code, _ in tuples]},
            )
        elif action == "cancel":
            # 確認のキャンセルは、このポストバックをユーザーが押したときだけ。時間切れでは送らない
            issued_at = payload.get("issued_at")
            cancel_kwargs = {}
            if isinstance(issued_at, str) and issued_at:
                cancel_kwargs["issued_at"] = issued_at
            bundle = self._lang_settings.cancel(
                group_id=event.group_id,
                primary_language=primary_language,
                cancel_text=payload.get("cancel_text"),
                **cancel_kwargs,
            )
            if not bundle:
                logger.info(
                    "Duplicate language cancellation ignored",
                    extra={"group_id": event.group_id, "user_id": event.user_id},
                )
                return
            if event.reply_token and bundle.texts:
                self._line.reply_text(event.reply_token, bundle.texts[0])
            logger.info("Language enrollment cancelled", extra={"group_id": event.group_id, "user_id": event.user_id})

    def _handle_language_menu(self, event: models.PostbackEvent) -> None:
        """Quick Reply の「今の言語」「使い方」。グループの誰が押しても同じグループに返す。"""

        if not event.reply_token or not event.group_id:
            return
        action, _, query = event.data.split("=", 1)[1].partition("&")
        ui = ""
        if query.startswith("ui="):
            ui = query.split("=", 1)[1]
        records = self._language_records(event.group_id)
        codes = [code for code, _name in records if code]
        family = speaker_ui_family("", ui) if ui else "en"
        url = self._language_settings_url(event.group_id, family)
        if action == "help":
            english = howto_prompt(family="en", bot_name=self._bot_mention_name)
            static = {
                name: howto_prompt(family=name, bot_name=self._bot_mention_name)
                for name in ("ja", "zh", "ko", "th")
            }
        else:
            english = current_languages_base_text(records)
            static = {
                name: current_languages_localized_text(records, name) or ""
                for name in ("ja", "zh", "ko", "th")
            }
        text = single_language_copy(
            lang=family,
            english=english,
            static=static,
            url=url,
        )
        quick_reply = language_quick_replies(family, url)
        label, alt = settings_link_copy(family, self._interface_translate())
        rendered = render_guidance(
            settings_page_card(text, lang=family, url=url, label=label, alt_text=alt)
        )
        message = rendered.flex
        if message is None:
            message = rendered.plain_messages[0] if rendered.plain_messages else {"type": "text", "text": text[:5000]}
        else:
            message = dict(message)
        if quick_reply:
            message["quickReply"] = {"items": quick_reply}
        reply_messages = getattr(self._line, "reply_messages", None)
        if reply_messages:
            reply_messages(event.reply_token, [message])
            return
        body, _found = split_urls(text)
        self._line.reply_text(event.reply_token, (body or text)[:5000])

    def _reply_link_card(self, reply_token: str, text: str, *, lang: str, url: str = "") -> None:
        """説明文は Flex の本文、設定ページの URL はボタン。URL が無ければ平文。"""

        body, found = split_urls(text or "")
        link = (url or "").strip() or next((item for item in found if "group-languages" in item), "")
        if not link and found:
            link = found[0]
        shown = (body or text or "").strip()
        if not link:
            self._line.reply_text(reply_token, shown[:5000])
            return
        label, alt = settings_link_copy(lang or "en", self._interface_translate())
        rendered = render_guidance(
            settings_page_card(shown, lang=lang or "en", url=link, label=label, alt_text=alt)
        )
        reply_messages = getattr(self._line, "reply_messages", None)
        if rendered.flex is not None and callable(reply_messages):
            reply_messages(reply_token, [rendered.flex])
            return
        self._line.reply_text(reply_token, shown[:5000])

    def _interface_translate(self):
        translate = getattr(self._interface_translation, "translate", None)
        return translate if callable(translate) else None

    def _language_settings_url(self, group_id: str, family: str) -> str:
        builder = getattr(self._subscription_service, "create_language_settings_url", None)
        if not builder or not group_id:
            return ""
        try:
            return builder(group_id, family=family) or ""
        except Exception:
            logger.debug("Failed to build language settings url", exc_info=True)
            return ""

    def _language_records(self, group_id: str) -> list:
        fetcher = getattr(self._repo, "fetch_group_language_records", None)
        if fetcher:
            try:
                rows = fetcher(group_id) or []
            except Exception:
                rows = []
        else:
            try:
                rows = self._repo.fetch_group_languages(group_id) or []
            except Exception:
                rows = []
        records = []
        for row in rows:
            if isinstance(row, str):
                records.append((row, ""))
            else:
                code = row[0] if row else ""
                name = row[1] if row and len(row) > 1 and isinstance(row[1], str) else ""
                records.append((code or "", name or ""))
        return records

    def _build_multilingual_message(self, base_text: str, group_id: str) -> str:
        languages = self._repo.fetch_group_languages(group_id)
        if has_ui_text(base_text):
            return ui_text_multilingual(base_text, languages)
        targets = [lang for lang in languages if lang and not lang.lower().startswith("en")]
        if not self._interface_translation or not targets:
            return base_text

        translations = []
        try:
            translations = self._interface_translation.translate(base_text, targets)
        except Exception:  # pylint: disable=broad-except
            logger.warning("Interface translation failed", exc_info=True)
            return base_text

        lines: List[str] = [base_text]
        seen = set()
        for item in translations:
            lowered = (item.lang or "").lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            cleaned = strip_source_echo(base_text, item.text)
            text = (cleaned or item.text or base_text).strip()
            if text and text not in lines:
                lines.append(text)

        return "\n\n".join(lines)[:5000]

    @staticmethod
    def _truncate(text: str, limit: int) -> str:
        if not text:
            return ""
        if len(text) <= limit:
            return text
        return text[: limit - 1] + "…"

    def _handle_subscription_cancel(self, event: models.PostbackEvent, payload: Dict) -> None:
        kind = payload.get("kind")
        group_id = event.group_id
        if not group_id:
            return

        instruction_lang = payload.get("instruction_lang", "")
        if not self._can_manage_subscription(group_id, event.user_id):
            message = self._subscription_ui(SUBS_OWNER_ONLY_TEXT, instruction_lang, group_id)
            if event.reply_token:
                self._line.reply_text(event.reply_token, message)
            return
        customer_id, subscription_id, status = getattr(self._repo, "get_subscription_detail", lambda *_: (None, None, None))(group_id)
        active = status in {"active", "trialing"}

        if kind == "cancel":
            if not subscription_id or not customer_id or not active:
                message = self._subscription_ui(SUBS_NOT_PRO_TEXT, instruction_lang, group_id)
                if event.reply_token:
                    self._line.reply_text(event.reply_token, message)
                return

            confirm = build_subscription_cancel_confirm(
                group_id=group_id,
                language=self._subscription_language(instruction_lang, group_id),
                truncate=self._truncate,
                normalize_text=lambda x: x,
            )
            if event.reply_token and confirm:
                self._line.reply_messages(event.reply_token, [confirm])
            return

        if kind == "cancel_reject":
            message = self._build_multilingual_message(SUBS_CANCEL_ABORTED_TEXT, group_id)
            if event.reply_token:
                self._line.reply_text(event.reply_token, message)
            return

        if kind == "cancel_confirm":
            if not subscription_id or not customer_id or not active:
                message = self._subscription_ui(SUBS_NOT_PRO_TEXT, instruction_lang, group_id)
                if event.reply_token:
                    self._line.reply_text(event.reply_token, message)
                return

            result = self._subscription_service.cancel_subscription(group_id)
            if result:
                if event.reply_token:
                    self._line.reply_text(event.reply_token, self._build_multilingual_message(SUBS_CANCEL_DONE_TEXT, group_id))
            else:
                if event.reply_token:
                    self._line.reply_text(event.reply_token, self._build_multilingual_message(SUBS_CANCEL_FAIL_TEXT, group_id))

    def _subscription_language(self, instruction_lang: str, group_id: str) -> str:
        languages: Sequence[str] = []
        if not (instruction_lang or "").strip():
            languages = self._repo.fetch_group_languages(group_id) or []
        return resolve_ui_language(instruction_lang, languages)

    def _subscription_ui(self, english: str, instruction_lang: str, group_id: str) -> str:
        return ui_text(english, self._subscription_language(instruction_lang, group_id))

    def _can_manage_subscription(self, group_id: str, user_id: str | None) -> bool:
        if not user_id:
            return False
        if getattr(self._repo, "is_billing_owner_lost", lambda *_: False)(group_id):
            return False
        owner_id = getattr(self._repo, "get_billing_owner_user_id", lambda *_: None)(group_id)
        if owner_id:
            return owner_id == user_id
        is_member = getattr(self._repo, "is_group_member", lambda *_: True)(group_id, user_id)
        return bool(is_member)

def _build_completion_message(languages) -> str:
    names = [name or code for code, name in languages if code]
    filtered = [name for name in names if name]
    if not filtered:
        return "Translation languages have been updated."
    if len(filtered) == 1:
        joined = filtered[0]
        return f"{joined} has been set as the translation language."
    if len(filtered) == 2:
        joined = " and ".join(filtered)
    else:
        joined = ", ".join(filtered[:-1]) + ", and " + filtered[-1]
    return f"{joined} have been set as the translation languages."


def _build_cancel_message() -> str:
    return "Language update has been cancelled. Please tell me all languages again."


def _dedup_languages(languages: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    seen = set()
    results: List[Tuple[str, str]] = []
    for code, name in languages:
        lowered = (code or "").lower()
        if not lowered or lowered in seen:
            continue
        seen.add(lowered)
        results.append((lowered, name))
    return results
