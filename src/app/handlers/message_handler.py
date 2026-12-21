from __future__ import annotations

from contextlib import nullcontext
import logging
import json
import re
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from datetime import datetime, timezone
from calendar import monthrange
from typing import Dict, List, Optional, Sequence, Tuple
from concurrent.futures import ThreadPoolExecutor, Future

import requests

from ...domain import models
from ...domain.ports import (
    CommandRouterPort,
    LanguagePreferencePort,
    LinePort,
    MessageRepositoryPort,
)
from ...domain.services.translation_service import TranslationService
from ...domain.services.interface_translation_service import InterfaceTranslationService
from ...domain.services.language_detection_service import LanguageDetectionService
from ...domain.services.current_languages_question import (
    current_languages_base_text,
    current_languages_localized_text,
    is_current_languages_question,
)
from ...infra.gemini_errors import GeminiRateLimitError
from ...infra.provider_failure import (
    classify_provider_failure,
    is_database_connection_failure,
    record_provider_failure,
)
from ...presentation.free_limit_notice import (
    FREE_LIMIT_BUTTON_LABEL,
    FREE_LIMIT_HEADLINE,
    accept_notice_translation,
    build_free_limit_flex_message,
    free_limit_body_text,
    static_notice_body,
    static_notice_button,
    static_notice_headline,
)
from ...presentation.guidance_cards import (
    attach_settings_button,
    catalog_card,
    howto_card,
    language_reset_card,
    settings_help_card,
    settings_link_copy,
    settings_page_card,
    unknown_command_card,
)
from ...presentation.list_layout import normalize_inline_lists
from ...presentation.rich_message import RichButton, flex_action_count, flex_body_text, render_guidance, split_urls
from ...presentation.reply_formatter import (
    MAX_REPLY_LENGTH,
    _wrap_bidi_isolate,
    strip_source_echo,
)
from ..subscription_texts import (
    SUBS_NOT_PRO_TEXT,
    SUBS_OWNER_ONLY_TEXT,
    SUBS_STATUS_UNAVAILABLE_TEXT,
)
from ..ui_strings import resolve_ui_language, ui_text
from ..subscription_templates import (
    build_subscription_cancel_confirm,
    build_subscription_menu_message,
)
from ...domain.services.subscription_service import SubscriptionService
from ...domain.services.quota_service import QuotaService
from ...domain.services.translation_flow_service import TranslationFlowService
from ...domain.services.compound_language_command import read_compound_command
from ...domain.services.destructive_language_confirm import (
    CONFIRM_TTL_SECONDS,
    build_postback,
    confirmation_card,
    confirmation_family,
    confirmation_unavailable_text,
    consume_confirmation,
    current_unix_time,
    is_destructive_language_update,
    issue_confirmation_id,
    localize_notice,
    spec_from_update,
)
from ...domain.services.explicit_language_reset import allows_language_reset, is_explicit_language_reset
from ...domain.services.language_mention import (
    MentionRead,
    catalog_prompt,
    exceeds_language_limit,
    enrollment_prompt,
    family_for,
    group_language_copy,
    single_language_copy,
    speaker_ui_family,
    howto_prompt,
    is_howto_loop,
    is_nonlinguistic,
    language_label,
    language_quick_replies,
    menu_family,
    need_both_languages_prompt,
    needs_catalog_fallback,
    one_line_command_prompt,
    read_mention,
    reply_family,
    settings_help_prompt,
    settings_page_line,
    setup_confirmation,
    unrecognized_prompt,
    unsupported_prompt,
)
from ...domain.services.language_settings_service import LanguageSettingsService
from ...domain.services.language_update import (
    LanguageUpdate,
    decide_language_update,
    language_group_state,
    preview_compound_steps,
)
from ...domain.services.private_chat_support_service import PrivateChatSupportService
from ...domain.services.plan_policy import (
    FREE_PLAN,
    PRO_PLAN,
    STANDARD_PLAN,
    language_limit_for,
    normalize_plan_key,
    stop_translation_on_quota,
)
from ...domain.services.quota_pause import (
    BILLING_PAUSE,
    QUOTA_PAUSE,
    PauseState,
    effective_plan_key,
    monthly_limit_for_plan,
    reevaluate_quota_pause,
)
from ...domain.services.quota_notice import (
    SEE_PLANS_BUTTON_TEXT,
    SEE_PLANS_LABEL,
    approaching_usage_threshold,
    build_approaching_notice,
    build_free_limit_notice,
    build_plan_link_message,
    build_pro_limit_notice,
    build_resume_blocked_short,
    build_standard_limit_notice,
    missing_plan_link_sentence,
    price_page_sentence,
)
from .postback_handler import _build_cancel_message, _build_completion_message

logger = logging.getLogger(__name__)

# 案内本文に付ける双方向制御。ボタンの文字数には含めない。
_BIDI_CONTROLS = dict.fromkeys(map(ord, "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"))


def _strip_bidi_controls(text: str) -> str:
    return (text or "").translate(_BIDI_CONTROLS)


class QuotaResetStatus(Enum):
    """無料枠の停止を解除しようとした結果。案内は出さない。"""

    # 上限停止ではない。または、まだ上限内に戻っていない。
    NOT_PAUSED = "not_paused"
    # 今周期は上限未満。送信が成功した commit で翻訳を戻す。
    LIFTED = "lifted"


@dataclass(frozen=True)
class _QuotaResetLift:
    """無料枠の停止解除。status で全呼び出し側が分岐する。"""

    status: QuotaResetStatus
    period_key: str = ""


def _not_paused() -> _QuotaResetLift:
    return _QuotaResetLift(status=QuotaResetStatus.NOT_PAUSED)


class _QuotaResetDelivery:
    """quota 停止を外す区間。commit するまで理由は残す。

    翻訳や LINE 送信が落ちたら解除しない。月次の「枠が戻った」案内は出さない。
    """

    def __init__(self, handler: MessageHandler, event: models.MessageEvent, runtime=None) -> None:
        self._handler = handler
        self._group_id = event.group_id or ""
        self.lift = handler._resume_quota_pause_after_reset(event, runtime=runtime)
        self._committed = False

    def commit(self) -> None:
        self._handler._commit_quota_reset(self._group_id, self.lift)
        self._committed = True

    def __enter__(self) -> _QuotaResetDelivery:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _rich_quick_replies(items: Sequence[dict]) -> tuple:
    """言語ページの Quick Reply を、Flex に付けられるボタンへ写す。"""

    buttons = []
    for item in items:
        action = (item or {}).get("action") or {}
        label = str(action.get("label") or "")
        kind = action.get("type")
        if kind == "uri":
            buttons.append(RichButton(label=label, uri=str(action.get("uri") or "")))
        elif kind == "postback":
            buttons.append(RichButton(label=label, data=str(action.get("data") or "")))
        elif kind == "message":
            buttons.append(RichButton(label=label, text=str(action.get("text") or "")))
    return tuple(buttons)


RATE_LIMIT_MESSAGE = "You have reached the rate limit. Please try again later."
# DB に届かないときは言語一覧を引けない。英語の原文をそのまま返す。
DATABASE_RETRY_NOTICE = "I couldn't process that message. Please send it again in a moment."
_last_rate_limit_message: Dict[str, str] = {}
LINE_REPLY_TEXT_LIMIT = 5000

# 利用方法案内文言
USAGE_MESSAGE = (
    "After setting your language preferences, feel free to chat in any language. "
    "This bot will deliver translations to each selected language every time you post."
)

# メンション機能一覧の案内文言
UNKNOWN_INSTRUCTION_BASE = (
    "To interact with this bot, please mention it again and provide one of the following commands:\n"
    "- Change language settings\n- How to use\n- Stop translation\n- Subscription management"
)
COMMAND_ROUTER_ERROR_BASE = "Sorry, I couldn't process that request right now. Please try again shortly."

LANGUAGE_LIMIT_MESSAGE_EN = "You can set up to {limit} translation languages. Please specify {limit} or fewer."
PRIVATE_ASSISTANT_USER_ID = "__assistant__"
PRIVATE_ASSISTANT_SENDER = "KOTORI Support"
# 返信言語を登録言語に固定する操作。ヘルプや使い方は含めない。Dio作成
_REGISTERED_LANGUAGE_ACTIONS = frozenset(
    {
        "subscription_menu",
        "subscription_cancel",
        "subscription_upgrade",
    }
)


@dataclass
class _CommandTrace:
    """コマンド処理の観測用状態。本文やトークンは保持しない。"""

    group_id: str
    started: float = field(default_factory=time.perf_counter)
    action: str = "unknown"
    instruction_language: str = ""
    operation: str = ""
    add_count: int = 0
    remove_count: int = 0
    ack_present: bool = False
    ack_length: int = 0
    reply_type: str = "none"
    message_count: int = 0
    text_length: int = 0
    template_types: List[str] = field(default_factory=list)
    template_action_count: int = 0
    reply_status: str = "not_sent"
    reply_api_ms: float = 0.0
    status: str = "in_progress"

    def set_decision(self, decision: models.CommandDecision, instruction_language: str) -> None:
        self.action = decision.action or "unknown"
        self.instruction_language = instruction_language or ""
        self.operation = decision.operation or ""
        self.ack_present = bool((decision.ack_text or "").strip())
        self.ack_length = len(decision.ack_text or "")

    def log_stage(self, stage: str, stage_started: float) -> None:
        now = time.perf_counter()
        logger.info(
            "Command stage | stage=%s elapsed_ms=%.2f stage_elapsed_ms=%.2f group=%s",
            stage,
            (now - self.started) * 1000,
            (now - stage_started) * 1000,
            self.group_id,
        )

    def log_decision(self, router_elapsed_ms: float) -> None:
        logger.info(
            "Command decision | action=%s instruction_lang=%s operation=%s "
            "add_count=%s remove_count=%s ack_present=%s ack_length=%s router_elapsed_ms=%.2f group=%s",
            self.action,
            self.instruction_language or "none",
            self.operation or "none",
            self.add_count,
            self.remove_count,
            self.ack_present,
            self.ack_length,
            router_elapsed_ms,
            self.group_id,
        )

    def set_language_counts(self, decision: models.CommandDecision) -> None:
        self.add_count = len(decision.languages_to_add)
        self.remove_count = len(decision.languages_to_remove)

    def record_reply(self, messages: Sequence[dict], elapsed_ms: float, success: bool) -> None:
        self.reply_api_ms += elapsed_ms
        self.reply_status = "sent" if success else "failed"
        self.message_count += len(messages)

        reply_types = {message.get("type") for message in messages if isinstance(message, dict)}
        reply_types.discard(None)
        if len(reply_types) == 1:
            self.reply_type = next(iter(reply_types))
        elif reply_types:
            self.reply_type = "mixed"

        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("type") == "text":
                self.text_length += len(message.get("text") or "")
                continue
            if message.get("type") == "flex":
                self.text_length += len(flex_body_text(message))
                self.template_action_count += flex_action_count(message)
                continue
            if message.get("type") != "template":
                continue
            template = message.get("template")
            if not isinstance(template, dict):
                continue
            template_type = template.get("type")
            if template_type:
                self.template_types.append(str(template_type))
            actions = template.get("actions")
            if isinstance(actions, list):
                self.template_action_count += len(actions)

        logger.info(
            "Command reply | status=%s reply_type=%s message_count=%s text_length=%s "
            "template_types=%s action_count=%s reply_api_ms=%.2f group=%s",
            self.reply_status,
            self.reply_type,
            self.message_count,
            self.text_length,
            sorted(set(self.template_types)) or [],
            self.template_action_count,
            elapsed_ms,
            self.group_id,
        )

    def log_operation(self, label: str, attempt: int, elapsed_ms: float, status: str) -> None:
        logger.info(
            "Command operation | label=%s attempt=%s status=%s elapsed_ms=%.2f group=%s",
            label,
            attempt,
            status,
            elapsed_ms,
            self.group_id,
        )

    def log_completed(self) -> None:
        if self.status == "in_progress":
            self.status = "success" if self.reply_status == "sent" else "completed_without_reply"
        logger.info(
            "Command completed | status=%s action=%s instruction_lang=%s reply_status=%s "
            "reply_type=%s message_count=%s text_length=%s template_types=%s "
            "action_count=%s total_elapsed_ms=%.2f group=%s",
            self.status,
            self.action,
            self.instruction_language or "none",
            self.reply_status,
            self.reply_type,
            self.message_count,
            self.text_length,
            sorted(set(self.template_types)) or [],
            self.template_action_count,
            (time.perf_counter() - self.started) * 1000,
            self.group_id,
        )


@dataclass
class _GroupMessageStart:
    """グループメッセージ1件の、返信前に揃えた状態。"""

    legacy: bool
    sender_name: str
    deferred_display_name: Optional[str] = None
    runtime: Optional[models.TranslationRuntimeState] = None
    messages_future: Optional[Future] = None
    name_future: Optional[Future] = None
    membership_written: bool = False


class MessageHandler:
    """message イベントのユースケースを担当。"""

    def __init__(
        self,
        line_client: LinePort,
        translation_service: TranslationService,
        interface_translation: InterfaceTranslationService,
        language_detector: LanguageDetectionService,
        language_pref_service: LanguagePreferencePort,
        command_router: CommandRouterPort,
        repo: MessageRepositoryPort,
        max_context_messages: int,
        max_group_languages: int,
        translation_retry: int,
        bot_mention_name: str,
        stripe_secret_key: str = "",
        stripe_price_monthly_id: str = "",
        free_quota_per_month: int = 50,
        standard_quota_per_month: int = 4000,
        pro_quota_per_month: int = 40000,
        subscription_frontend_base_url: str = "",
        checkout_api_base_url: str = "",
        subscription_service: SubscriptionService | None = None,
        executor: ThreadPoolExecutor | None = None,
        quota_service: QuotaService | None = None,
        translation_flow_service: TranslationFlowService | None = None,
        language_settings_service: LanguageSettingsService | None = None,
        private_chat_support_service: PrivateChatSupportService | None = None,
    ) -> None:
        self._line = line_client
        self._translation = translation_service
        self._interface_translation = interface_translation
        self._lang_detector = language_detector
        self._command_router = command_router
        self._repo = repo
        self._max_group_languages = max_group_languages
        self._translation_retry = translation_retry
        self._bot_mention_name = bot_mention_name
        self._max_context_messages = max_context_messages
        self._free_quota = free_quota_per_month
        self._standard_quota = standard_quota_per_month
        self._pro_quota = pro_quota_per_month
        self._subscription_service = subscription_service or SubscriptionService(
            repo,
            stripe_secret_key,
            stripe_price_monthly_id,
            subscription_frontend_base_url,
            checkout_api_base_url,
        )
        self._quota = quota_service or QuotaService(repo)
        self._translation_flow = translation_flow_service or TranslationFlowService(
            repo,
            translation_service,
            interface_translation,
            self._quota,
            max_context_messages=max_context_messages,
            translation_retry=translation_retry,
        )
        self._language_settings = language_settings_service or LanguageSettingsService(
            repo,
            language_pref_service,
            interface_translation,
            max_group_languages,
            bot_mention_name=self._bot_mention_name,
        )
        self._private_chat_support = private_chat_support_service
        self._executor = executor or ThreadPoolExecutor(max_workers=4)
        self._replied_token = None

    def handle(self, event: models.MessageEvent) -> None:
        if not event.reply_token:
            return

        if not event.group_id or not event.user_id:
            return

        self._replied_token = None
        timestamp = datetime.fromtimestamp(event.timestamp / 1000, tz=timezone.utc)
        start = None
        group_path = False

        try:
            # 個人チャットはサポート応答を返す。
            if event.sender_type == "user" and event.group_id == event.user_id:
                sender_name, _deferred_name = self._resolve_sender_name(event)
                self._handle_private_chat(event, sender_name, timestamp)
                return

            group_path = True
            start = self._begin_group_message(event)

            logger.info(
                "Handling message event | group=%s user=%s sender=%s text=%.40s",
                event.group_id,
                event.user_id,
                event.sender_type,
                (event.text or ""),
            )
            self._process_group_message(event, start)
        except GeminiRateLimitError as exc:
            # アダプタが記録済みならメトリクスは増えない。429 の利用者案内は従来どおり。
            record_provider_failure(exc, dependency="gemini")
            logger.warning("Gemini rate limited; notifying user")
            self._send_rate_limit_notice(event)
        except Exception as exc:
            failure = record_provider_failure(exc)
            # 再試行しても戻らない障害では案内を訳さない。翻訳も同じ依存先に当たる。
            # 接続が切れて再試行も失敗したときだけ、英語の原文で再送を頼む。
            logger.exception(
                "Message handling failed | error_class=%s dependency=%s status=%s",
                failure.error_class,
                failure.dependency,
                failure.status,
            )
            self._send_database_retry_notice(event, exc)
        finally:
            if group_path and start is not None:
                if not start.legacy:
                    try:
                        start.sender_name = self._finish_deferred_group_bookkeeping(event, start)
                    except Exception:
                        logger.exception("Deferred member bookkeeping failed")
                self._drain_optional_future(start.messages_future, "recent_messages")
                try:
                    self._record_message(event, sender_name=start.sender_name, timestamp=timestamp)
                except Exception:
                    logger.exception("Failed to persist message")

    def _send_database_retry_notice(self, event: models.MessageEvent, exc: BaseException) -> None:
        if not is_database_connection_failure(exc):
            return
        if self._replied_token == event.reply_token:
            return
        logger.warning("Asking the user to resend after a database connection failure")
        try:
            self._reply_text(event, DATABASE_RETRY_NOTICE)
        except Exception:
            logger.exception("Failed to send database retry notice")

    def _begin_group_message(self, event: models.MessageEvent) -> _GroupMessageStart:
        loader = getattr(self._repo, "fetch_group_message_prefetch", None)
        if not callable(loader):
            # テスト用の古いリポジトリ。会員登録と表示名は返信前のまま。
            self._repo.ensure_group_member(event.group_id, event.user_id)
            sender_name, deferred_name = self._resolve_sender_name(event)
            return _GroupMessageStart(
                legacy=True,
                sender_name=sender_name,
                deferred_display_name=deferred_name,
            )

        messages_future = None
        if self._extract_command_text(event) is None:
            # 履歴取得は設定読み取りと重ねる。翻訳しない経路でもハンドラ返却前に待つ。
            messages_future = self._executor.submit(
                self._repo.fetch_recent_messages,
                event.group_id,
                self._max_context_messages,
            )
        prefetch = loader(event.group_id, event.user_id)
        if prefetch.display_name:
            return _GroupMessageStart(
                legacy=False,
                sender_name=prefetch.display_name,
                runtime=prefetch.runtime,
                messages_future=messages_future,
            )

        logger.info("Display name lookup deferred | group=%s", event.group_id)
        name_future = self._executor.submit(
            self._line.get_display_name,
            event.sender_type,
            event.group_id,
            event.user_id,
        )
        return _GroupMessageStart(
            legacy=False,
            sender_name=event.user_id or "Unknown",
            runtime=prefetch.runtime,
            messages_future=messages_future,
            name_future=name_future,
        )

    def _finish_deferred_group_bookkeeping(self, event: models.MessageEvent, start: _GroupMessageStart) -> str:
        """返信後に会員登録と表示名保存を終える。ハンドラが返る前に完了させる。"""

        started = time.perf_counter()
        display_name = None
        if start.name_future is not None:
            try:
                display_name = start.name_future.result()
            except Exception:
                logger.warning("Deferred display name lookup failed", exc_info=True)
                display_name = None
        saved_name = False
        ensured = False
        normalized_name = (display_name or "").strip()
        try:
            if normalized_name and event.group_id and event.user_id:
                self._repo.upsert_group_member_display_name(event.group_id, event.user_id, normalized_name)
                saved_name = True
                start.sender_name = normalized_name
            elif not start.membership_written:
                self._repo.ensure_group_member(event.group_id, event.user_id)
                ensured = True
        except Exception:
            logger.exception("Deferred member write failed")
        logger.info(
            "Deferred group bookkeeping | elapsed_ms=%.2f group=%s ensured=%s display_name_saved=%s",
            (time.perf_counter() - started) * 1000,
            event.group_id,
            ensured,
            saved_name,
        )
        return start.sender_name

    @staticmethod
    def _drain_optional_future(future: Future | None, label: str) -> None:
        if future is None:
            return
        try:
            future.result()
        except Exception:
            logger.warning("Background %s failed", label, exc_info=True)

    def _sender_name_if_ready(self, start: _GroupMessageStart) -> str:
        if start.name_future is None or not start.name_future.done():
            return start.sender_name
        try:
            display_name = start.name_future.result()
        except Exception:
            logger.warning("Display name lookup failed before translation", exc_info=True)
            return start.sender_name
        normalized_name = (display_name or "").strip()
        if normalized_name:
            start.sender_name = normalized_name
        return start.sender_name

    def _process_group_message(self, event: models.MessageEvent, start: _GroupMessageStart) -> bool:
        """グループ向けメッセージのディスパッチを担当。"""
        command_text = self._extract_command_text(event)
        # メンションさえ含まれていればコマンド扱い（空文字でも許可）
        if command_text is not None:
            # 課金コマンドは所属確認を返信前に見る。翻訳ホットパスでは会員登録を後ろへ回す。
            if not start.legacy and event.group_id and event.user_id:
                self._repo.ensure_group_member(event.group_id, event.user_id)
                start.membership_written = True
            return self._handle_command(event, command_text)

        return self._handle_translation_flow(
            event,
            self._sender_name_if_ready(start),
            deferred_display_name=start.deferred_display_name,
            runtime=start.runtime,
            messages_future=start.messages_future,
        )

    def _handle_private_chat(
        self,
        event: models.MessageEvent,
        sender_name: str,
        timestamp: datetime,
    ) -> None:
        if not self._private_chat_support:
            logger.warning("Private chat support is not configured")
            return

        response = self._private_chat_support.respond(event.user_id or "", event.text or "")

        try:
            self._repo.insert_message(
                models.StoredMessage(
                    group_id=event.group_id or "",
                    user_id=event.user_id or "",
                    sender_name=sender_name,
                    text=response.safe_input_text or event.text,
                    timestamp=timestamp,
                    message_role="user",
                )
            )
        except Exception:
            logger.exception("Failed to persist direct user message")

        if response.output_text:
            try:
                self._reply_text(event, response.output_text)
            except Exception:
                logger.exception("Failed to reply direct message")

        try:
            self._repo.insert_message(
                models.StoredMessage(
                    group_id=event.group_id or "",
                    user_id=PRIVATE_ASSISTANT_USER_ID,
                    sender_name=PRIVATE_ASSISTANT_SENDER,
                    text=response.safe_output_text or response.output_text,
                    timestamp=datetime.now(timezone.utc),
                    message_role="assistant",
                )
            )
        except Exception:
            logger.exception("Failed to persist direct assistant message")

    # --- internal helpers ---
    def _reply_guidance(
        self,
        event: models.MessageEvent,
        guidance,
        *,
        command_trace: _CommandTrace | None = None,
        quick_replies: Sequence[dict] | None = None,
        extra_texts: Sequence[str] = (),
    ) -> bool:
        """案内を Flex で返す。送信に失敗したときだけ、URL を分けた平文に戻す。"""

        if not event.reply_token:
            return False
        if quick_replies:
            owned = {button.uri for button in guidance.buttons if button.uri}
            if owned:
                quick_replies = [
                    item
                    for item in quick_replies
                    if ((item.get("action") or {}).get("uri") or "") not in owned
                ]
            guidance = replace(
                guidance,
                quick_replies=guidance.quick_replies + _rich_quick_replies(quick_replies),
            )
        rendered = render_guidance(guidance)
        trailing = [{"type": "text", "text": text[:LINE_REPLY_TEXT_LIMIT]} for text in extra_texts if text]
        if rendered.flex is not None:
            try:
                return self._reply_messages(
                    event,
                    [rendered.flex, *trailing],
                    command_trace=command_trace,
                )
            except Exception:
                logger.warning("Flex reply failed; falling back to plain text", exc_info=True)
        elif rendered.omit_reason:
            logger.info("Flex guidance omitted | reason=%s", rendered.omit_reason)
        return self._reply_messages(
            event,
            [*rendered.plain_messages, *trailing],
            command_trace=command_trace,
        )

    def _reply_text(
        self,
        event: models.MessageEvent,
        text: Optional[str],
        *,
        command_trace: _CommandTrace | None = None,
        normalize_lists: bool = True,
        quick_reply: Sequence[dict] | None = None,
    ) -> bool:
        if not event.reply_token or not text:
            return False
        # 使い方・コマンド・テンプレートだけ送る直前に箇条書きを戻す。
        # ユーザー翻訳は build_translation_reply 側で、原文に改行があるときだけ整える。
        reply_text = normalize_inline_lists(text) if normalize_lists else text
        reply_text = reply_text[:LINE_REPLY_TEXT_LIMIT]
        if quick_reply:
            return self._reply_messages(
                event,
                [
                    {
                        "type": "text",
                        "text": reply_text,
                        "quickReply": {"items": list(quick_reply)},
                    }
                ],
                command_trace=command_trace,
            )
        started = time.perf_counter()
        try:
            self._line.reply_text(event.reply_token, reply_text)
            self._replied_token = event.reply_token
        except Exception:
            if command_trace:
                command_trace.record_reply(
                    [{"type": "text", "text": reply_text}],
                    (time.perf_counter() - started) * 1000,
                    False,
                )
            raise
        if command_trace:
            command_trace.record_reply(
                [{"type": "text", "text": reply_text}],
                (time.perf_counter() - started) * 1000,
                True,
            )
        return True

    def _reply_messages(
        self,
        event: models.MessageEvent,
        messages: Sequence[dict],
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        if not event.reply_token or not messages:
            return False
        normalized: List[dict] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            item = dict(message)
            if item.get("type") == "text":
                item["text"] = (item.get("text") or "")[:LINE_REPLY_TEXT_LIMIT]
            normalized.append(item)
        if not normalized:
            return False
        started = time.perf_counter()
        try:
            self._line.reply_messages(event.reply_token, normalized)
            self._replied_token = event.reply_token
        except Exception:
            if command_trace:
                command_trace.record_reply(
                    normalized,
                    (time.perf_counter() - started) * 1000,
                    False,
                )
            raise
        if command_trace:
            command_trace.record_reply(
                normalized,
                (time.perf_counter() - started) * 1000,
                True,
            )
        return True

    def _attempt_language_enrollment(self, event: models.MessageEvent) -> bool:
        text = event.text or ""
        family = self._reply_family_for(event.group_id, text)
        if text and is_nonlinguistic(text):
            self._reply_settings_page(
                event,
                self._with_settings_link(event.group_id, unrecognized_prompt(family), family),
                family,
            )
            return True
        parsed = read_mention(text)
        if parsed.kind in {"settings_help", "howto", "catalog"}:
            instruction = self._resolve_command_instruction_language(
                text,
                preferred="",
                group_languages=[],
            )
            return self._handle_local_mention(event, text, parsed, instruction)
        if parsed.kind in {"languages", "unsupported", "translate_all", "swap_unclear"}:
            # カタログ外は未対応や一部保存にせず、下の propose へ渡す
            if not needs_catalog_fallback(parsed) and self._enroll_from_local_parse(event, text, parsed, family):
                return True
        return self._propose_language_enrollment(event)

    def _propose_language_enrollment(self, event: models.MessageEvent, text: str | None = None) -> bool:
        """既存の propose。カタログ外はここで Gemini へ戻る。"""

        target = event
        if text is not None and text != (event.text or ""):
            target = replace(event, text=text)
        plan_key = self._resolve_effective_plan_for_group(target.group_id)
        bundle = self._language_settings.propose(
            target,
            max_languages=language_limit_for(plan_key),
        )
        if not bundle:
            return False
        source = target.text or ""
        family = self._reply_family_for(event.group_id, source)
        if bundle.notice_kind == "read_empty":
            body = bundle.texts[0] if bundle.texts else enrollment_prompt(family)
            self._reply_with_language_menu(event, body, family)
            return True
        if bundle.messages:
            self._reply_messages(event, list(bundle.messages))
        elif bundle.texts:
            self._reply_text(event, bundle.texts[0])
        logger.info(
            "Language enrollment prompt sent",
            extra={"group_id": event.group_id, "user_id": event.user_id},
        )
        return True

    def _enroll_from_local_parse(
        self,
        event: models.MessageEvent,
        text: str,
        parsed: MentionRead,
        family: str,
    ) -> bool:
        """はっきり読めた言語は、確認ボタンを挟まず保存して一度だけ伝える。"""

        limit = language_limit_for(self._resolve_effective_plan_for_group(event.group_id))
        if parsed.kind not in {"translate_all", "unsupported", "languages", "swap_unclear"}:
            return False
        update = decide_language_update(
            mode=parsed.mode,
            current=self._current_language_pairs(event.group_id),
            requested=parsed.languages,
            limit=limit,
            family=family,
            kind=parsed.kind,
            unsupported=parsed.unsupported,
            swap_from=parsed.swap_from,
            swap_to=parsed.swap_to,
            bot_name=self._bot_mention_name,
        )
        # 削除や不明を置換として保存しない。propose へ落とすと、また言語として読まれる
        return self._dispatch_language_update(
            event,
            update,
            family,
            parsed.unsupported,
            source="enroll",
            command_text=text,
            limit=limit,
        )

    def _current_language_pairs(self, group_id: str) -> List[Tuple[str, str]]:
        return [(code, name) for code, name in self._group_language_records(group_id) if code]

    def _dispatch_language_update(
        self,
        event: models.MessageEvent,
        update: LanguageUpdate,
        family: str,
        unsupported: Sequence[str] = (),
        *,
        source: str,
        instruction_lang: str = "",
        command_trace: _CommandTrace | None = None,
        command_text: str = "",
        limit: int | None = None,
    ) -> bool:
        """決定どおりに返す。未知の action は保存せず失敗させる。"""

        # 初期登録の直接保存は従来どおり。今の言語を消す操作だけ確認を挟む
        if source != "enroll" and is_destructive_language_update(update):
            confirm_family = confirmation_family(command_text, instruction_lang or family)
            return self._ask_destructive_confirmation(
                event,
                update,
                confirm_family,
                command_trace=command_trace,
                limit=limit,
                instruction_lang=instruction_lang,
            )
        if update.action == "reset":
            self._repo.reset_group_language_settings(event.group_id)
            # 上限停止と課金停止の理由は消さない。手動停止のときだけ理由を空にする。
            if not self._must_keep_pause_reason(event.group_id or ""):
                self._repo.set_translation_enabled(event.group_id, False)
            ack = self._translate_template(
                "Your language settings have been reset. Please tell us all the languages ​​you would like to translate.",
                instruction_lang,
                command_trace=command_trace,
            )
            self._reply_guidance(
                event,
                language_reset_card(
                    self._with_settings_link(event.group_id, ack, family),
                    lang=instruction_lang or family,
                ),
                command_trace=command_trace,
            )
            return True
        if update.action == "show":
            return self._handle_show_languages(
                event,
                instruction_lang,
                command_trace=command_trace,
            )
        if update.action == "noop":
            raise ValueError("language update produced no reply")
        if update.action == "reply":
            if update.enable_translation is False and not self._must_keep_pause_reason(event.group_id or ""):
                self._repo.set_translation_enabled(event.group_id, False)
            self._reply_language_update(
                event,
                update,
                family,
                unsupported,
                source=source,
                instruction_lang=instruction_lang,
                command_trace=command_trace,
            )
            return True
        if update.action != "save":
            raise ValueError(f"unknown language update action: {update.action}")

        if source == "enroll" and update.write == "replace":
            # 保存できないリポジトリは、確認ボタンの propose に戻す
            if not self._persist_enrollment_languages(event.group_id, update.languages):
                return False
        else:
            try:
                self._write_language_update(event.group_id, update)
            except AttributeError:
                if source == "enroll":
                    return False
                raise
        # 言語の追加・削除・置換は通す。上限停止の解除は送信成功のあとだけ。案内は出さない。
        with _QuotaResetDelivery(self, event) as delivery:
            lift = delivery.lift
            if update.enable_translation is True:
                if self._should_enable_after_reset_attempt(event.group_id or "", lift):
                    self._repo.set_translation_enabled(event.group_id, True)
            elif update.enable_translation is False and not self._must_keep_pause_reason(event.group_id or ""):
                self._repo.set_translation_enabled(event.group_id, False)
            if update.page_error == "too_many" and (update.reply or "").strip():
                # ダウングレード後の削除など、まだ上限を超える。保存結果ではなく残す言語を聞く。
                ack = update.reply
                if source == "settings":
                    ack = self._localize_fixed_reply(
                        ack,
                        family=family,
                        instruction_lang=instruction_lang,
                        command_trace=command_trace,
                    )
            else:
                pairs = self._confirmation_pairs(event.group_id, update.languages)
                ack = setup_confirmation(
                    pairs,
                    url=self._language_settings_url(event.group_id, ""),
                    translate=self._group_copy_translate(),
                    lang=instruction_lang or family,
                    text=command_text,
                )
            notice = unsupported_prompt(unsupported, family)
            if notice:
                if source == "settings":
                    notice = self._localize_fixed_reply(
                        notice,
                        family=family,
                        instruction_lang=instruction_lang,
                        command_trace=command_trace,
                    )
                ack = f"{ack}\n{notice}"
            self._reply_settings_page(
                event,
                ack,
                family,
                instruction_lang=instruction_lang,
                command_trace=command_trace,
            )
            delivery.commit()
        return True

    def _reply_language_update(
        self,
        event: models.MessageEvent,
        update: LanguageUpdate,
        family: str,
        unsupported: Sequence[str],
        *,
        source: str,
        instruction_lang: str,
        command_trace: _CommandTrace | None,
    ) -> None:
        text = update.reply or ""
        extra = unsupported_prompt(unsupported, family)
        if extra and extra not in text:
            text = f"{extra}\n{text}" if text else extra
        if source == "settings" and text:
            text = self._localize_fixed_reply(
                text,
                family=family,
                instruction_lang=instruction_lang,
                command_trace=command_trace,
            )
        if not text:
            raise ValueError("language update produced no reply")
        # 未設定の削除、片側だけ、役割が合わない置換は、ページへのリンク付きで返す
        if source == "enroll" or update.page_error in {"need_pair", "none_set", "not_set", "clarify"}:
            self._reply_with_language_menu(event, text, family, command_trace=command_trace)
            return
        if update.page_error in {"too_many", "select"}:
            self._reply_settings_page(
                event,
                self._with_settings_link(event.group_id, text, family),
                family,
                instruction_lang=instruction_lang,
                command_trace=command_trace,
            )
            return
        self._reply_settings_page(
            event,
            text,
            family,
            instruction_lang=instruction_lang,
            command_trace=command_trace,
        )

    def _write_language_update(self, group_id: str, update: LanguageUpdate) -> None:
        """決定の write だけを実行する。未知の write は置換にしない。"""

        if update.languages and exceeds_language_limit(
            [code for code, _name in update.languages],
            limit=self._max_group_languages,
        ):
            raise ValueError("language update exceeds the absolute cap")
        if update.write == "none":
            return
        if update.write == "replace":
            self._repo.replace_group_languages(group_id, update.languages)
            return
        if update.write == "add":
            if update.added:
                self._repo.add_group_languages(group_id, update.added)
            return
        if update.write == "remove":
            if update.removed:
                self._repo.remove_group_languages(group_id, update.removed)
            return
        if update.write == "apply":
            self._repo.apply_language_changes(group_id, update.added, update.removed)
            return
        raise ValueError(f"unknown language write: {update.write}")

    def _persist_enrollment_languages(self, group_id: str, pairs: Sequence[Tuple[str, str]]) -> bool:
        completer = getattr(self._repo, "try_complete_group_languages", None)
        if completer:
            try:
                if completer(group_id, pairs):
                    return True
            except Exception:
                logger.debug("Failed to complete group languages", exc_info=True)
        replacer = getattr(self._repo, "replace_group_languages", None)
        if not replacer:
            return False
        replacer(group_id, pairs)
        return True

    def _group_copy_translate(self):
        """インターフェース翻訳。translate が無いスタブでは固定文のままにする。"""

        translate = getattr(self._interface_translation, "translate", None)
        return translate if callable(translate) else None

    def _reply_setup_confirmation(
        self,
        event: models.MessageEvent,
        pairs: Sequence[Tuple[str, str]],
        family: str,
        unsupported: Sequence[str] = (),
    ) -> None:
        url = self._language_settings_url(event.group_id, "")
        ack = setup_confirmation(
            pairs,
            url=url,
            translate=self._group_copy_translate(),
            lang=family,
        )
        notice = unsupported_prompt(unsupported, family)
        if notice:
            ack = f"{ack}\n{notice}"
        self._reply_settings_page(event, ack, family, instruction_lang=family)

    def _reply_need_both(
        self,
        event: models.MessageEvent,
        parsed: MentionRead,
        family: str,
        text: str,
    ) -> None:
        labels = [language_label(code, family, surface=surface) for code, surface in parsed.languages if code]
        message = need_both_languages_prompt(labels, family=family)
        notice = unsupported_prompt(parsed.unsupported, family)
        if notice:
            message = f"{notice}\n{message}"
        message = self._localize_fixed_reply(
            message,
            family=family,
            instruction_lang=family_for("", text),
        )
        self._reply_with_language_menu(event, message, family)

    def _reply_with_language_menu(
        self,
        event: models.MessageEvent,
        text: str,
        family: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> None:
        self._reply_settings_page(
            event,
            self._with_settings_link(event.group_id, text, family),
            family,
            instruction_lang=family,
            command_trace=command_trace,
            quick_replies=self._language_quick_replies(event.group_id, family),
        )

    def _language_quick_replies(self, group_id: str, family: str) -> list:
        return language_quick_replies(family, self._language_settings_url(group_id, family))

    @staticmethod
    def _mention_language_name(code: str, surface: str) -> str:
        if re.search(r"[ぁ-んァ-ン一-龯]", surface or ""):
            return surface
        return language_label(code, "en")

    # --- command mode helpers ---
    def _extract_command_text(self, event: models.MessageEvent) -> Optional[str]:
        text = event.text or ""
        if not text:
            return None
        metadata_text = self._extract_command_text_from_metadata(event)
        if metadata_text is not None:
            return metadata_text
        return self._extract_command_text_from_text(text)

    def _extract_command_text_from_metadata(self, event: models.MessageEvent) -> Optional[str]:
        if not event.mentionees:
            return None
        spans = [
            (mentionee.index, mentionee.index + mentionee.length)
            for mentionee in event.mentionees
            if self._is_bot_mentionee(mentionee, event.destination)
        ]
        if not spans:
            return None
        stripped = event.text or ""
        for start, end in sorted(spans, reverse=True):
            if start < 0 or end < start or end > len(stripped):
                logger.debug(
                    "Skipping invalid mention span",
                    extra={"start": start, "end": end, "text_length": len(stripped)},
                )
                continue
            stripped = f"{stripped[:start]} {stripped[end:]}"
        return self._normalize_command_text(stripped)

    def _extract_command_text_from_text(self, text: str) -> Optional[str]:
        name = self._bot_mention_name
        if not name:
            return None
        # メンションとしての @<bot name> が含まれているときだけコマンド扱いする
        pattern = rf"@\s*{re.escape(name)}"
        if not re.search(pattern, text, flags=re.IGNORECASE):
            return None
        stripped = re.sub(pattern, " ", text, count=1, flags=re.IGNORECASE)
        return self._normalize_command_text(stripped)

    @staticmethod
    def _is_bot_mentionee(mentionee: models.Mentionee, destination: Optional[str]) -> bool:
        if mentionee.is_self:
            return True
        if mentionee.mention_type != "user":
            return False
        return bool(destination and mentionee.user_id == destination)

    @staticmethod
    def _normalize_command_text(text: str) -> str:
        stripped = re.sub(r"\s{2,}", " ", text).strip()
        stripped = stripped.lstrip("-—–:：、，,。.!！?？ ")
        return stripped or ""

    def _handle_command(self, event: models.MessageEvent, command_text: str) -> bool:
        trace = _CommandTrace(group_id=event.group_id or "")
        try:
            runtime_started = time.perf_counter()
            try:
                runtime = self._fetch_command_runtime_state(event.group_id)
            finally:
                trace.log_stage("runtime_fetch", runtime_started)

            quota_paused = self._is_over_free_quota_pause(runtime, event.group_id or "")
            if quota_paused and not (command_text or "").strip():
                # 停止中の空メンションはコマンド判定に回さず、上限の再案内だけ返す
                self._reply_quota_pause_reminder(event, runtime, repeat="silent")
                return True

            local = read_mention(command_text)
            if local.kind != "none":
                language_started = time.perf_counter()
                instruction_lang = self._resolve_command_instruction_language(
                    command_text,
                    preferred="",
                    group_languages=runtime.group_languages,
                )
                trace.log_stage("instruction_language_resolution", language_started)
                # 未設定グループのカタログ外は、ローカル確定せず propose へ渡す
                if needs_catalog_fallback(local) and not runtime.group_languages:
                    if self._propose_language_enrollment(event, command_text):
                        return True
                else:
                    handled = self._handle_local_mention(
                        event,
                        command_text,
                        local,
                        instruction_lang,
                        command_trace=trace,
                    )
                    if handled:
                        return True

            router_input = self._build_command_router_input(command_text, runtime)
            router_started = time.perf_counter()
            try:
                decision = self._command_router.decide(router_input)
            finally:
                router_elapsed_ms = (time.perf_counter() - router_started) * 1000
                trace.log_stage("router_decision", router_started)

            language_started = time.perf_counter()
            # 低確信度で unknown になっても、現在の言語を聞く質問には一覧を返す
            if (decision.action or "unknown") == "unknown" and is_current_languages_question(command_text):
                logger.info("Current languages question | routed=show_languages")
                decision = replace(decision, action="show_languages")
            action = decision.action or "unknown"
            # プランメニューだけ登録言語に固定する。ヘルプなどは検出した言語のまま。Dio作成
            instruction_lang = self._resolve_command_instruction_language(
                command_text,
                preferred=decision.instruction_language,
                group_languages=runtime.group_languages,
                restrict_to_registered=action in _REGISTERED_LANGUAGE_ACTIONS,
            )
            if instruction_lang != (decision.instruction_language or ""):
                decision = replace(decision, instruction_language=instruction_lang)
            trace.log_stage("instruction_language_resolution", language_started)

            trace.set_decision(decision, instruction_lang)
            trace.set_language_counts(decision)
            trace.log_decision(router_elapsed_ms)

            action_started = time.perf_counter()
            try:
                if action == "error":
                    message = self._build_command_router_error_message(instruction_lang, command_trace=trace)
                    handled = self._reply_text(event, message, command_trace=trace)
                elif action == "language_settings":
                    handled = self._handle_language_settings(event, decision, command_text, command_trace=trace)
                elif action == "show_languages":
                    handled = self._handle_show_languages(
                        event,
                        instruction_lang,
                        command_trace=trace,
                    )
                elif action == "howto":
                    message = (decision.ack_text or "").strip()
                    howto_family = speaker_ui_family(command_text, instruction_lang)
                    # 「使い方を教えてと送って」でループさせず、その場で答える
                    if not message or is_howto_loop(message):
                        message = howto_prompt(family=howto_family)
                    message = self._with_settings_link(event.group_id, message, howto_family)
                    handled = self._reply_guidance(
                        event,
                        howto_card(message, lang=howto_family),
                        command_trace=trace,
                        quick_replies=self._language_quick_replies(event.group_id, howto_family),
                    )
                elif action == "pause":
                    if quota_paused:
                        # 上限停止を手動停止に上書きしない。理由が消えると翌月の自動再開が外れる
                        self._reply_quota_pause_reminder(event, runtime, repeat="silent")
                        handled = True
                    elif (runtime.translation_paused_reason or "") == BILLING_PAUSE:
                        # 課金停止は手動停止にしない。解除は支払いの復旧だけ。
                        ack = self._safe_translate_for_instruction(
                            "Translation stays paused until billing is updated.",
                            instruction_lang,
                            command_trace=trace,
                        )
                        handled = self._reply_text(event, ack, command_trace=trace)
                    else:
                        self._repo.set_translation_enabled(event.group_id, False)
                        base_ack = "I will pause translation. Please mention me again when you want to resume."
                        ack = decision.ack_text or self._safe_translate_for_instruction(
                            base_ack,
                            instruction_lang,
                            command_trace=trace,
                        )
                        handled = self._reply_text(event, ack, command_trace=trace)
                elif action == "resume":
                    with _QuotaResetDelivery(self, event, runtime) as delivery:
                        lift = delivery.lift
                        if lift.status == QuotaResetStatus.NOT_PAUSED and (
                            runtime.translation_paused_reason or ""
                        ) == BILLING_PAUSE:
                            ack = self._safe_translate_for_instruction(
                                "Translation stays paused until billing is updated.",
                                instruction_lang,
                                command_trace=trace,
                            )
                            handled = self._reply_text(event, ack, command_trace=trace)
                            delivery.commit()
                        elif lift.status == QuotaResetStatus.NOT_PAUSED and quota_paused:
                            # 「再開しました」とは返さない。無料枠が戻るまで翻訳は止まったまま
                            self._reply_quota_pause_reminder(event, runtime, repeat="short")
                            delivery.commit()
                            handled = True
                        else:
                            if lift.status == QuotaResetStatus.NOT_PAUSED:
                                self._repo.set_translation_enabled(event.group_id, True)
                            base_ack = "I will resume the translation."
                            ack = decision.ack_text or self._safe_translate_for_instruction(
                                base_ack,
                                instruction_lang,
                                command_trace=trace,
                            )
                            handled = self._reply_text(event, ack, command_trace=trace)
                            delivery.commit()
                elif action == "subscription_menu":
                    handled = self._handle_subscription_menu(
                        event,
                        instruction_lang or decision.instruction_language,
                        command_trace=trace,
                    )
                elif action == "subscription_cancel":
                    handled = self._handle_subscription_cancel(
                        event,
                        instruction_lang or decision.instruction_language,
                        command_trace=trace,
                    )
                elif action == "subscription_upgrade":
                    handled = self._handle_subscription_upgrade(
                        event,
                        instruction_lang or decision.instruction_language,
                        command_trace=trace,
                    )
                else:
                    if quota_paused:
                        # unknown は翻訳をオンに戻す。上限停止中は戻さず案内する
                        self._reply_quota_pause_reminder(event, runtime, repeat="silent")
                        handled = True
                    else:
                        handled = self._respond_unknown_instruction(
                            event,
                            instruction_lang or decision.instruction_language,
                            command_text,
                            command_trace=trace,
                        )
            finally:
                trace.log_stage("action_handler", action_started)
            return handled
        except Exception:
            trace.status = "error"
            raise
        finally:
            trace.log_completed()

    def _fetch_command_runtime_state(self, group_id: str) -> models.TranslationRuntimeState:
        fetcher = getattr(self._repo, "fetch_translation_runtime_state", None)
        if fetcher:
            try:
                return fetcher(group_id)
            except Exception:
                logger.debug("Failed to fetch runtime state for command", exc_info=True)

        status: Optional[str] = None
        period_start: Optional[datetime] = None
        period_end: Optional[datetime] = None
        try:
            status, period_start, period_end = getattr(
                self._repo,
                "get_subscription_period",
                lambda *_: (None, None, None),
            )(group_id)
        except Exception:
            logger.debug("Failed to fetch subscription period for command runtime", exc_info=True)

        plan_key = self._resolve_effective_plan_key(status, FREE_PLAN)
        period_key = self._current_period_key(
            plan_key=plan_key,
            period_start=period_start,
            period_end=period_end,
            quota_anchor_day=None,
        )
        usage = 0
        try:
            usage = int(getattr(self._repo, "get_usage", lambda *_: 0)(group_id, period_key) or 0)
        except Exception:
            logger.debug("Failed to fetch usage for command runtime", exc_info=True)

        translation_enabled = True
        try:
            translation_enabled = bool(getattr(self._repo, "is_translation_enabled", lambda *_: True)(group_id))
        except Exception:
            logger.debug("Failed to fetch translation_enabled for command runtime", exc_info=True)

        try:
            languages = list(getattr(self._repo, "fetch_group_languages", lambda *_: [])(group_id))
        except Exception:
            logger.debug("Failed to fetch languages for command runtime", exc_info=True)
            languages = []

        return models.TranslationRuntimeState(
            translation_enabled=translation_enabled,
            group_languages=languages,
            subscription_status=status,
            period_start=period_start,
            period_end=period_end,
            period_key=period_key,
            usage=usage,
            limit_notice_plan=None,
            entitlement_plan=plan_key,
            billing_interval="month",
            is_grandfathered=False,
            quota_anchor_day=None,
            scheduled_target_price_id=None,
            scheduled_effective_at=None,
        )

    def _build_command_router_input(self, command_text: str, runtime: models.TranslationRuntimeState) -> str:
        effective_plan = self._resolve_effective_plan_key(runtime.subscription_status, runtime.entitlement_plan)
        payload = {
            "user_message": command_text,
            "subscription_status": runtime.subscription_status or "",
            "effective_plan": effective_plan,
            "usage_this_cycle": int(runtime.usage or 0),
            "next_reset_at_utc": self._resolve_next_reset_at_utc(runtime),
            "current_languages": self._dedup_language_codes(runtime.group_languages),
            "translation_enabled": bool(runtime.translation_enabled),
        }
        return json.dumps(payload, ensure_ascii=False)

    def _resolve_next_reset_at_utc(self, runtime: models.TranslationRuntimeState) -> str:
        plan_key = self._resolve_effective_plan_key(runtime.subscription_status, runtime.entitlement_plan)
        # 解約後も旧 current_period_end が残る。Free は暦月の period_key から出す。
        if runtime.period_end and normalize_plan_key(plan_key) != FREE_PLAN:
            return runtime.period_end.astimezone(timezone.utc).isoformat()
        reset_date = self._resolve_quota_reset_date(
            period_key=runtime.period_key,
            period_end=runtime.period_end,
            plan_key=plan_key,
        )
        if not reset_date:
            return ""
        return f"{reset_date}T00:00:00+00:00"

    def _build_command_router_error_message(
        self,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        return self._safe_translate_for_instruction(
            COMMAND_ROUTER_ERROR_BASE,
            instruction_lang,
            command_trace=command_trace,
        )

    def _safe_translate_for_instruction(
        self,
        base_text: str,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        if not instruction_lang or instruction_lang.lower().startswith("en"):
            return base_text
        try:
            translated = self._translate_template(
                base_text,
                instruction_lang,
                force=True,
                command_trace=command_trace,
            )
            if isinstance(translated, str) and translated.strip():
                return translated
        except Exception:
            logger.debug("Failed to translate command reply", exc_info=True)
        return base_text

    def _handle_local_mention(
        self,
        event: models.MessageEvent,
        command_text: str,
        parsed: MentionRead,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        """モデルが取りこぼす言語設定・使い方を、固定文で返す。"""

        family = speaker_ui_family(command_text, instruction_lang)
        limit = language_limit_for(self._resolve_effective_plan_for_group(event.group_id))
        if command_trace:
            command_trace.set_decision(
                models.CommandDecision(action=parsed.kind, instruction_language=instruction_lang),
                instruction_lang,
            )
        if parsed.kind == "catalog":
            self._reply_guidance(
                event,
                catalog_card(catalog_prompt(family=family, limit=limit), lang=family),
                command_trace=command_trace,
            )
            return True
        if parsed.kind == "settings_help":
            records = [
                (code, stored)
                for code, stored in self._group_language_records(event.group_id)
                if code
            ]

            def labels(target: str) -> list[str]:
                return [language_label(code, target, stored=stored) for code, stored in records]

            text = single_language_copy(
                lang=family,
                text=command_text,
                english=settings_help_prompt(
                    labels("en"),
                    family="en",
                    limit=limit,
                    bot_name=self._bot_mention_name,
                ),
                static={
                    name: settings_help_prompt(
                        labels(name),
                        family=name,
                        limit=limit,
                        bot_name=self._bot_mention_name,
                    )
                    for name in ("ja", "zh", "ko", "th")
                },
                url=self._language_settings_url(event.group_id, family),
            )
            page_url = self._language_settings_url(event.group_id, family)
            label, alt = settings_link_copy(family, self._group_copy_translate())
            self._reply_guidance(
                event,
                attach_settings_button(
                    settings_help_card(text, lang=family),
                    url=page_url,
                    label=label,
                    alt_text=alt,
                ),
                command_trace=command_trace,
                quick_replies=self._language_quick_replies(event.group_id, family),
            )
            return True
        if parsed.kind == "howto":
            text = single_language_copy(
                lang=family,
                text=command_text,
                english=howto_prompt(family="en", bot_name=self._bot_mention_name),
                static={
                    name: howto_prompt(family=name, bot_name=self._bot_mention_name)
                    for name in ("ja", "zh", "ko", "th")
                },
                url=self._language_settings_url(event.group_id, family),
            )
            page_url = self._language_settings_url(event.group_id, family)
            label, alt = settings_link_copy(family, self._group_copy_translate())
            self._reply_guidance(
                event,
                attach_settings_button(
                    howto_card(text, lang=family),
                    url=page_url,
                    label=label,
                    alt_text=alt,
                ),
                command_trace=command_trace,
                quick_replies=self._language_quick_replies(event.group_id, family),
            )
            return True
        if parsed.kind == "unsupported":
            self._reply_text(
                event,
                self._localize_fixed_reply(
                    unsupported_prompt(parsed.unsupported, family),
                    family=family,
                    instruction_lang=instruction_lang,
                    command_trace=command_trace,
                ),
                command_trace=command_trace,
            )
            return True
        if parsed.kind in {"translate_all", "languages"}:
            return self._handle_language_settings(
                event,
                self._decision_from_mention(parsed, instruction_lang),
                command_text,
                command_trace=command_trace,
            )
        return False

    @staticmethod
    def _decision_from_mention(parsed: MentionRead, instruction_lang: str) -> models.CommandDecision:
        choices = []
        for code, surface in parsed.languages:
            if re.search(r"[ぁ-んァ-ン一-龯]", surface or ""):
                name = surface
            else:
                name = language_label(code, "en")
            choices.append(models.LanguageChoice(code=code, name=name))
        if parsed.kind == "translate_all" or parsed.mode == "set":
            # 列挙は置き換え。全言語の依頼は言語リストを持たず、後段で選択に落とす
            return models.CommandDecision(
                action="language_settings",
                operation="reset_all",
                languages_to_add=[] if parsed.kind == "translate_all" else choices,
                instruction_language=instruction_lang,
                explicit_reset=False,
            )
        if parsed.mode == "remove":
            return models.CommandDecision(
                action="language_settings",
                operation="remove",
                languages_to_remove=choices,
                instruction_language=instruction_lang,
            )
        if parsed.mode == "add":
            return models.CommandDecision(
                action="language_settings",
                operation="add",
                languages_to_add=choices,
                instruction_language=instruction_lang,
            )
        return models.CommandDecision(action="unknown", instruction_language=instruction_lang)

    def _handle_language_settings(
        self,
        event: models.MessageEvent,
        decision: models.CommandDecision,
        command_text: Optional[str] = None,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        text = command_text or ""
        family = speaker_ui_family(text, decision.instruction_language)
        # 絵文字だけ・数字だけでは、モデルが reset_all と返しても設定を消さない
        if text and is_nonlinguistic(text):
            self._reply_text(event, unrecognized_prompt(family), command_trace=command_trace)
            return True
        # 手順の貼り付けは、リセット語だけで全消去しない。最終の言語集合へ畳む
        compound = read_compound_command(text, bot_name=self._bot_mention_name)
        if compound is not None:
            if compound.action == "ask":
                return self._reply_unchanged_language_prompt(
                    event,
                    family,
                    compound.unsupported,
                    command_trace=command_trace,
                    instruction_lang=decision.instruction_language,
                )
            limit = language_limit_for(self._resolve_effective_plan_for_group(event.group_id))
            problem = preview_compound_steps(
                compound.steps,
                current=self._current_language_pairs(event.group_id),
                limit=limit,
                family=family,
                bot_name=self._bot_mention_name,
            )
            if problem is not None:
                return self._dispatch_language_update(
                    event,
                    problem,
                    family,
                    compound.unsupported,
                    source="settings",
                    instruction_lang=decision.instruction_language,
                    command_trace=command_trace,
                    command_text=text,
                    limit=limit,
                )
            update = decide_language_update(
                mode=compound.mode,
                current=self._current_language_pairs(event.group_id),
                requested=compound.languages,
                remove=compound.remove,
                limit=limit,
                family=family,
                kind="languages",
                unsupported=compound.unsupported,
                bot_name=self._bot_mention_name,
            )
            return self._dispatch_language_update(
                event,
                update,
                family,
                compound.unsupported,
                source="settings",
                instruction_lang=decision.instruction_language,
                command_trace=command_trace,
                command_text=text,
                limit=limit,
            )
        parsed = read_mention(text)
        # 未設定のカタログ外は、ここでも一部保存せず propose へ戻す
        if needs_catalog_fallback(parsed) and not self._current_language_pairs(event.group_id):
            if self._propose_language_enrollment(event, text):
                return True
            self._reply_settings_page(
                event,
                self._with_settings_link(
                    event.group_id,
                    enrollment_prompt(family, self._bot_mention_name),
                    family,
                ),
                family,
                instruction_lang=decision.instruction_language,
                command_trace=command_trace,
            )
            return True
        limit = language_limit_for(self._resolve_effective_plan_for_group(event.group_id))
        # 文面から読めた操作は、モデルの operation より先に同じ決定表へ乗せる
        if parsed.kind in {"languages", "translate_all", "unsupported", "swap_unclear"}:
            update = decide_language_update(
                mode=parsed.mode,
                current=self._current_language_pairs(event.group_id),
                requested=parsed.languages,
                limit=limit,
                family=family,
                kind=parsed.kind,
                unsupported=parsed.unsupported,
                swap_from=parsed.swap_from,
                swap_to=parsed.swap_to,
                bot_name=self._bot_mention_name,
            )
            return self._dispatch_language_update(
                event,
                update,
                family,
                parsed.unsupported,
                source="settings",
                instruction_lang=decision.instruction_language,
                command_trace=command_trace,
                command_text=text,
                limit=limit,
            )
        update = self._language_update_from_decision(
            event,
            decision,
            text,
            family,
            limit,
            command_trace=command_trace,
        )
        if update is None:
            logger.info("Unsupported language operation", extra={"op": decision.operation})
            return self._respond_unknown_instruction(
                event,
                decision.instruction_language,
                command_text,
                command_trace=command_trace,
            )
        return self._dispatch_language_update(
            event,
            update,
            family,
            parsed.unsupported,
            source="settings",
            instruction_lang=decision.instruction_language,
            command_trace=command_trace,
            command_text=text,
            limit=limit,
        )

    def _ask_destructive_confirmation(
        self,
        event: models.MessageEvent,
        update: LanguageUpdate,
        family: str,
        *,
        command_trace: _CommandTrace | None,
        limit: int | None = None,
        instruction_lang: str = "",
    ) -> bool:
        """保存せず、確定とキャンセルの Flex を返す。ボタンが作れなければ何も変えない。"""

        spec = spec_from_update(update, family=family, limit=limit)
        group_id = event.group_id or ""
        if spec is None or not group_id or not event.reply_token:
            return self._reply_unchanged_language_prompt(
                event,
                family,
                (),
                command_trace=command_trace,
                instruction_lang=instruction_lang,
            )
        issued = issue_confirmation_id(self._repo, group_id)
        if not issued:
            notice = localize_notice(
                confirmation_unavailable_text(family),
                confirmation_family("", family),
                self._group_copy_translate(),
            )
            self._reply_text(event, notice, command_trace=command_trace)
            return True
        exp = current_unix_time() + CONFIRM_TTL_SECONDS
        confirm_data = build_postback(spec, group_id=group_id, issued_id=issued, action="ok", exp=exp)
        cancel_data = build_postback(spec, group_id=group_id, issued_id=issued, action="cancel", exp=exp)
        if not confirm_data or not cancel_data:
            consume_confirmation(self._repo, group_id, issued)
            return self._reply_unchanged_language_prompt(
                event,
                family,
                (),
                command_trace=command_trace,
                instruction_lang=instruction_lang,
            )
        self._reply_guidance(
            event,
            confirmation_card(
                update,
                family=family,
                confirm_data=confirm_data,
                cancel_data=cancel_data,
                translate=self._group_copy_translate(),
            ),
            command_trace=command_trace,
        )
        return True

    def _language_update_from_decision(
        self,
        event: models.MessageEvent,
        decision: models.CommandDecision,
        text: str,
        family: str,
        limit: int,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> LanguageUpdate | None:
        """モデルの operation を決定表のモードへ写す。空は全消去にしない。"""

        op = (decision.operation or "").strip()
        add_langs = [(lang.code, lang.name) for lang in decision.languages_to_add]
        remove_codes = [lang.code for lang in decision.languages_to_remove if lang.code]
        state = language_group_state(
            self._dedup_language_codes(self._repo.fetch_group_languages(event.group_id)),
            limit=limit,
        )
        if op == "show":
            return LanguageUpdate(action="show", mode="show", state=state)
        named = any((code or "").strip() for code, _name in add_langs)
        if op == "reset_all" and not named:
            if allows_language_reset(explicit_reset=decision.explicit_reset, text=text):
                return LanguageUpdate(action="reset", mode="reset", state=state, enable_translation=False)
            # 長い文の中のリセット語では消さない。1行で送り直す案内だけ返す
            if is_explicit_language_reset(text):
                prompt = self._localize_fixed_reply(
                    one_line_command_prompt(family, self._bot_mention_name),
                    family=family,
                    instruction_lang=decision.instruction_language,
                    command_trace=command_trace,
                )
                return LanguageUpdate(
                    action="reply",
                    mode="unknown",
                    state=state,
                    reply=self._with_settings_link(event.group_id, prompt, family),
                )
            return LanguageUpdate(action="show", mode="show", state=state)
        if op == "reset_all":
            mode, requested, remove = "replace", add_langs, ()
        elif op == "add":
            mode, requested, remove = "add", add_langs, ()
        elif op == "remove":
            mode, requested, remove = "remove", [(code, "") for code in remove_codes], ()
        elif op == "add_and_remove":
            mode, requested, remove = "add_remove", add_langs, remove_codes
        else:
            return None
        return decide_language_update(
            mode=mode,
            current=self._current_language_pairs(event.group_id),
            requested=requested,
            remove=remove,
            limit=limit,
            family=family,
            kind="languages",
            bot_name=self._bot_mention_name,
        )

    def _reply_unchanged_language_prompt(
        self,
        event: models.MessageEvent,
        family: str,
        unsupported: Sequence[str],
        *,
        command_trace: _CommandTrace | None,
        instruction_lang: str = "",
    ) -> bool:
        """設定も翻訳のオンオフも変えず、1行コマンドと設定ページを案内する。"""

        notice = unsupported_prompt(unsupported, family)
        prompt = one_line_command_prompt(family, self._bot_mention_name)
        body = f"{notice}\n{prompt}" if notice else prompt
        # ja/zh/ko/th は固定文。それ以外の指示言語には、英語原文を既存の翻訳へ渡す
        body = self._localize_fixed_reply(
            body,
            family=family,
            instruction_lang=instruction_lang,
            command_trace=command_trace,
        )
        self._reply_settings_page(
            event,
            self._with_settings_link(event.group_id, body, family),
            family,
            instruction_lang=instruction_lang,
            command_trace=command_trace,
        )
        return True

    def _language_settings_url(self, group_id: str, family: str) -> str:
        builder = getattr(self._subscription_service, "create_language_settings_url", None)
        if not builder or not group_id:
            return ""
        try:
            return builder(group_id, family=family) or ""
        except Exception:
            logger.debug("Failed to build language settings url", exc_info=True)
            return ""

    def _with_settings_link(self, group_id: str, text: str, family: str) -> str:
        line = settings_page_line(family, self._language_settings_url(group_id, family))
        if not line:
            return text
        return f"{text}\n\n{line}"

    def _reply_settings_page(
        self,
        event: models.MessageEvent,
        text: str,
        family: str,
        *,
        instruction_lang: str = "",
        command_trace: _CommandTrace | None = None,
        quick_replies: Sequence[dict] | None = None,
    ) -> bool:
        """説明文は Flex の本文、設定ページの URL はボタン。URL が無ければ平文。"""

        body, found = split_urls(text or "")
        url = next((item for item in found if "group-languages" in item), "")
        if not url and found:
            url = found[0]
        if not url:
            return self._reply_text(event, text, command_trace=command_trace, quick_reply=quick_replies)
        label, alt = settings_link_copy(instruction_lang or family, self._group_copy_translate())
        return self._reply_guidance(
            event,
            settings_page_card(body or text, lang=instruction_lang or family, url=url, label=label, alt_text=alt),
            command_trace=command_trace,
            quick_replies=quick_replies,
        )

    def _copy_for_group_languages(
        self,
        group_id: str,
        family: str,
        *,
        english: str,
        static: dict[str, str],
    ) -> tuple[str, str]:
        """設定言語があれば英語原文を各言語へ出す。未設定なら送ってきた文の固定文。

        戻り値は本文と、クイック返信の表示言語。
        """

        codes = [code for code, _name in self._group_language_records(group_id) if code]
        if not codes:
            body = static.get(family) or english
            return self._with_settings_link(group_id, body, family), family
        page_family = menu_family(codes)
        text = group_language_copy(
            codes,
            english=english,
            static=static,
            url=self._language_settings_url(group_id, page_family),
            translate=self._group_copy_translate(),
        )
        return text, page_family

    def _localize_fixed_reply(
        self,
        text: str,
        *,
        family: str,
        instruction_lang: str,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        """ja/zh/ko/th は固定文のまま返す。英語原文で指示言語が英語でないときだけ翻訳する。"""

        if family != "en":
            return text
        lowered = (instruction_lang or "").strip().lower()
        if not lowered or lowered.startswith("en"):
            return text
        # 本文が英語なら、ja/zh/ko/th の指示には固定文を切り替えず英語のまま返す
        if family_for(lowered) != "en":
            return text
        return self._safe_translate_for_instruction(
            text,
            instruction_lang,
            command_trace=command_trace,
        )

    def _confirmation_pairs(
        self,
        group_id: str,
        written: Sequence[Tuple[str, str]],
    ) -> List[Tuple[str, str]]:
        """保存後のコードに、依頼文の表示名を残す。"""

        stored = self._resulting_language_pairs(group_id)
        names = {code: name for code, name in written if code and name}
        if not stored:
            return [(code, name) for code, name in written if code]
        return [(code, names.get(code) or name) for code, name in stored if code]

    def _resulting_language_pairs(self, group_id: str) -> List[Tuple[str, str]]:
        records = self._group_language_records(group_id)
        if records:
            return [(code, name) for code, name in records if code]
        return [(code, "") for code in self._dedup_language_codes(self._repo.fetch_group_languages(group_id))]

    def _handle_show_languages(
        self,
        event: models.MessageEvent,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        """現在の翻訳言語を、設定を変えずに返す。"""

        records = self._group_language_records(event.group_id)
        # ja / en は言語名を確定して返す。それ以外は英語名を翻訳する
        localized = current_languages_localized_text(records, instruction_lang)
        if localized is not None:
            message = localized
        else:
            message = self._safe_translate_for_instruction(
                current_languages_base_text(records),
                instruction_lang,
                command_trace=command_trace,
            )
        if len([code for code, _name in records if code]) < 2:
            self._reply_settings_page(
                event,
                self._with_settings_link(event.group_id, message, family_for(instruction_lang)),
                family_for(instruction_lang),
                instruction_lang=instruction_lang,
                command_trace=command_trace,
            )
            return True
        self._reply_text(event, message, command_trace=command_trace)
        return True

    def _resolve_command_instruction_language(
        self,
        command_text: str,
        *,
        preferred: str,
        group_languages: Sequence[str],
        restrict_to_registered: bool = False,
    ) -> str:
        """本文の文字種に合う言語を選ぶ。

        restrict_to_registered のときだけ、登録外の検出を登録言語へ戻す。
        ヘルプや使い方は登録外の言語をそのまま使う。Dio作成
        """

        detector = self._lang_detector
        resolver = getattr(detector, "resolve_instruction_language", None)
        if resolver:
            try:
                resolved = resolver(
                    command_text or "",
                    preferred=preferred or "",
                    group_languages=list(group_languages or []),
                    restrict_to_registered=restrict_to_registered,
                )
                return resolved or ""
            except Exception:
                logger.debug("Instruction language resolve failed", exc_info=True)
        if preferred:
            return preferred
        if not command_text or detector is None or not hasattr(detector, "detect"):
            return ""
        try:
            return detector.detect(command_text) or ""
        except Exception:
            logger.debug("Instruction language detect failed", exc_info=True)
            return ""

    def _group_language_records(self, group_id: str) -> List[Tuple[str, str]]:
        """保存済みの (言語コード, 表示名)。名前が取れないときはコードだけ。"""

        fetcher = getattr(self._repo, "fetch_group_language_records", None)
        if fetcher:
            try:
                rows = fetcher(group_id) or []
                records: List[Tuple[str, str]] = []
                for row in rows:
                    if isinstance(row, str):
                        records.append((row, ""))
                        continue
                    code = row[0] if row else ""
                    name = row[1] if row and len(row) > 1 and isinstance(row[1], str) else ""
                    records.append((code or "", name or ""))
                return records
            except Exception:
                logger.debug("Failed to fetch group language names", exc_info=True)
        return [(code, "") for code in self._group_languages_for_reply(group_id)]

    def _reply_family_for(self, group_id: str, text: str, instruction_lang: str = "") -> str:
        """本文で決まらなければグループ言語、それも無ければ指示言語。漢字だけの日本語は中国語にしない。"""

        group_languages = self._group_languages_for_reply(group_id)
        hinted = instruction_lang
        if not hinted:
            hinted = self._resolve_command_instruction_language(
                text,
                preferred="",
                group_languages=group_languages,
            )
        return reply_family(text, group_languages, hinted)

    def _group_languages_for_reply(self, group_id: str) -> List[str]:
        try:
            languages = getattr(self._repo, "fetch_group_languages", lambda *_: [])(group_id)
            return list(languages or [])
        except Exception:
            logger.debug("Failed to fetch group languages for reply language", exc_info=True)
            return []

    def _respond_unknown_instruction(
        self,
        event: models.MessageEvent,
        instruction_lang: str,
        original_text: Optional[str] = None,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        detected = instruction_lang or self._resolve_command_instruction_language(
            original_text or "",
            preferred="",
            group_languages=self._group_languages_for_reply(event.group_id),
        )
        fallback = self._build_unknown_response(detected, command_trace=command_trace)
        # unknown は通常、翻訳をオンに戻す。上限停止の解除は送信成功のあとだけ。
        with _QuotaResetDelivery(self, event) as delivery:
            lift = delivery.lift
            if self._should_enable_after_reset_attempt(event.group_id or "", lift):
                self._repo.set_translation_enabled(event.group_id, True)
            self._reply_guidance(
                event,
                unknown_command_card(fallback, lang=detected, bot_name=self._bot_mention_name),
                command_trace=command_trace,
            )
            delivery.commit()
        return True

    def _handle_translation_flow(
        self,
        event: models.MessageEvent,
        sender_name: str,
        translation_enabled: bool | None = None,
        deferred_display_name: str | None = None,
        runtime: models.TranslationRuntimeState | None = None,
        messages_future: Future | None = None,
    ) -> bool:
        started = time.perf_counter()
        if runtime is None:
            runtime = self._repo.fetch_translation_runtime_state(event.group_id)
        self._log_translation_stage("runtime_fetched", started, event.group_id)

        plan_key, language_limit, candidate_languages, removed_languages = self._prepare_translation_context(event, runtime)
        logger.info(
            "Translation flow start | group=%s enabled=%s candidates=%s",
            event.group_id,
            runtime.translation_enabled,
            candidate_languages,
        )

        if not candidate_languages:
            logger.info(
                "group has no language preferences yet; attempting enrollment",
                extra={"group_id": event.group_id, "user_id": event.user_id},
            )
            if self._attempt_language_enrollment(event):
                return True

        # 停止理由が quota で今周期が上限未満なら、送信成功のあとで翻訳を戻す。
        owes_reset = candidate_languages and (
            not runtime.translation_enabled or runtime.translation_paused_reason == "quota"
        )
        opener = _QuotaResetDelivery(self, event, runtime) if owes_reset else nullcontext()
        with opener as delivery:
            quota_reset = delivery.lift if delivery is not None else _not_paused()
            if quota_reset.status == QuotaResetStatus.NOT_PAUSED and not runtime.translation_enabled:
                logger.info(
                    "Translation disabled; sending pause notice",
                    extra={"group_id": event.group_id, "user_id": event.user_id},
                )
                # 停止理由に応じた案内を返して終了
                self._send_pause_notice(event)
                if delivery is not None:
                    delivery.commit()
                return True
            runtime = self._runtime_after_quota_reset(runtime, quota_reset)

            limit = self._quota_limit_for_plan(plan_key)
            stop_translation_on_limit = stop_translation_on_quota(plan_key)

            self._log_translation_stage("before_translation_run", started, event.group_id)

            flow = self._translation_flow.run(
                event=event,
                sender_name=sender_name,
                candidate_languages=candidate_languages,
                stop_translation_on_limit=stop_translation_on_limit,
                limit=limit,
                plan_key=plan_key,
                period_start=runtime.period_start,
                period_end=runtime.period_end,
                quota_anchor_day=runtime.quota_anchor_day,
                prefetched_messages=messages_future,
            )
            self._log_translation_stage("after_translation_run", started, event.group_id)

            if self._handle_blocked_translation_flow(event, flow, period_end=runtime.period_end):
                # 上限で止めた。quota 停止の解除はしない。
                return True

            if flow.reply_text:
                self._reply_translation_result(
                    event=event,
                    flow=flow,
                    language_limit=language_limit,
                    removed_languages=removed_languages,
                    limit=limit,
                    plan_key=plan_key,
                    period_end=runtime.period_end,
                )
                if delivery is not None:
                    delivery.commit()
                self._maybe_upsert_deferred_display_name(event, deferred_display_name)
                self._log_translation_stage("after_line_reply", started, event.group_id)
            else:
                logger.warning(
                    "Translation finished without reply text | group=%s candidates=%s plan=%s period=%s",
                    event.group_id,
                    candidate_languages,
                    plan_key,
                    flow.decision.period_key,
                )

        return True

    def _resume_quota_pause_after_reset(
        self,
        event: models.MessageEvent,
        runtime: models.TranslationRuntimeState | None = None,
    ) -> _QuotaResetLift:
        """quota 停止を、今周期が上限未満なら解除する準備をする。案内は出さない。

        通常投稿・言語設定・再開・unknown はここだけを通す。
        理由を消すのは、送信が成功したあとの commit だけ。
        """

        group_id = event.group_id or ""
        if not group_id:
            return _not_paused()
        if runtime is None:
            runtime = self._fetch_command_runtime_state(group_id)
        if runtime.translation_paused_reason != "quota":
            return _not_paused()
        _plan_key, period_key, limit, usage = self._quota_period_for_runtime(runtime, group_id)
        if not reevaluate_quota_pause(
            paused_reason=runtime.translation_paused_reason,
            usage=usage,
            limit=limit,
        ):
            return _not_paused()
        logger.info(
            "Quota pause can lift | group=%s period=%s usage=%s limit=%s",
            group_id,
            period_key,
            usage,
            limit,
        )
        return _QuotaResetLift(status=QuotaResetStatus.LIFTED, period_key=period_key)

    def _should_enable_after_reset_attempt(self, group_id: str, lift: _QuotaResetLift) -> bool:
        """手動停止だけ翻訳をオンに戻す。上限停止と課金停止では理由を消さない。"""

        if lift.status != QuotaResetStatus.NOT_PAUSED:
            return False
        return not self._must_keep_pause_reason(group_id)

    def _must_keep_pause_reason(self, group_id: str) -> bool:
        """言語操作と未知コマンドでは、上限以上の quota と billing を残す。"""

        if not group_id:
            return False
        if self._translation_stays_paused_for_quota(group_id):
            return True
        runtime = self._fetch_command_runtime_state(group_id)
        return (runtime.translation_paused_reason or "") == BILLING_PAUSE

    def _runtime_after_quota_reset(
        self,
        runtime: models.TranslationRuntimeState,
        lift: _QuotaResetLift,
    ) -> models.TranslationRuntimeState:
        if lift.status == QuotaResetStatus.LIFTED:
            return replace(runtime, translation_enabled=True, translation_paused_reason=None)
        return runtime

    def _apply_pause_state(self, group_id: str, state: PauseState) -> None:
        """停止状態を一回で書く。無いリポジトリは既存のメソッドに分ける。"""

        writer = getattr(self._repo, "set_translation_pause_state", None)
        if callable(writer):
            writer(group_id, enabled=state.enabled, reason=state.reason)
            return
        if not state.enabled and state.reason == QUOTA_PAUSE:
            self._pause_translation_for_quota(group_id)
            return
        self._repo.set_translation_enabled(group_id, state.enabled)

    def _commit_quota_reset(self, group_id: str, lift: _QuotaResetLift) -> None:
        """送信できたときだけ quota 理由を外す。案内は出さない。

        同じ投稿で無料枠の上限に再度達していたら、停止は外さない。
        """

        if lift.status != QuotaResetStatus.LIFTED or not group_id:
            return
        if self._free_quota_is_exhausted(group_id):
            self._pause_translation_for_quota(group_id)
            logger.info(
                "Kept quota pause after the period became eligible | group=%s period=%s",
                group_id,
                lift.period_key,
            )
            return
        self._apply_pause_state(group_id, PauseState(enabled=True, reason=None))
        logger.info(
            "Lifted quota pause | group=%s period=%s",
            group_id,
            lift.period_key,
        )

    def _free_quota_is_exhausted(self, group_id: str) -> bool:
        runtime = self._fetch_command_runtime_state(group_id)
        plan_key, _period_key, limit, usage = self._quota_period_for_runtime(runtime, group_id)
        return normalize_plan_key(plan_key) == FREE_PLAN and usage >= limit

    def _prepare_translation_context(
        self,
        event: models.MessageEvent,
        runtime,
    ) -> tuple[str, int, List[str], List[str]]:
        plan_key = self._resolve_effective_plan_key(runtime.subscription_status, runtime.entitlement_plan)
        language_limit = language_limit_for(plan_key)
        raw_languages = self._dedup_language_codes(runtime.group_languages)
        removed_languages: List[str] = []
        if len(raw_languages) > language_limit:
            removed_languages = self._repo.shrink_group_languages(event.group_id, language_limit)
            raw_languages = self._dedup_language_codes(self._repo.fetch_group_languages(event.group_id))
        candidate_languages = self._limit_language_codes(raw_languages, max_languages=language_limit)
        return plan_key, language_limit, candidate_languages, removed_languages

    def _handle_blocked_translation_flow(self, event: models.MessageEvent, flow, *, period_end: Optional[datetime]) -> bool:
        if flow.decision.allowed:
            return False
        logger.info(
            "Translation blocked by quota | group=%s plan=%s period=%s usage=%s limit=%s stop_translation=%s notify=%s",
            event.group_id,
            flow.decision.plan_key,
            flow.decision.period_key,
            flow.decision.usage,
            flow.decision.limit,
            flow.decision.stop_translation,
            flow.decision.should_notify,
        )
        if flow.decision.stop_translation:
            self._pause_translation_for_quota(event.group_id)
        if flow.decision.should_notify:
            self._maybe_send_limit_notice(
                event,
                flow.decision.limit,
                flow.decision.plan_key,
                flow.decision.period_key,
                period_end,
            )
        return True

    def _pause_translation_for_quota(self, group_id: str) -> None:
        pause_by_quota = getattr(self._repo, "set_translation_paused_by_quota", None)
        if callable(pause_by_quota):
            pause_by_quota(group_id)
            return
        self._repo.set_translation_enabled(group_id, False)

    def _reply_translation_result(
        self,
        *,
        event: models.MessageEvent,
        flow,
        language_limit: int,
        removed_languages: Sequence[str],
        limit: int,
        plan_key: str,
        period_end: Optional[datetime],
    ) -> None:
        # 50件目の案内生成は失敗しうる。停止理由はそれより先に残す。
        if flow.decision.should_notify and stop_translation_on_quota(plan_key):
            self._pause_translation_for_quota(event.group_id)

        messages: List[dict] = []
        if removed_languages:
            base = (
                f"Your current plan allows up to {language_limit} languages. "
                "Older language settings were removed automatically: "
                f"{', '.join(removed_languages)}"
            )
            shrink_notice = self._build_multilingual_interface_message(base, event.group_id)
            messages.append({"type": "text", "text": shrink_notice})

        messages.append({"type": "text", "text": flow.reply_text})

        approaching_claimed = False
        approaching_period_key = flow.decision.period_key
        # 有料プランは上限ちょうどを翻訳した返信に通知を足す。
        # 無料は should_notify が翻訳停止時だけ真なので、50件目の成功翻訳には付けない。
        claimed = False
        if flow.decision.should_notify and self._claim_limit_notice(
            event.group_id or "",
            flow.decision.period_key,
            plan_key,
        ):
            claimed = True
            try:
                notice_text, notice_url = self._build_limit_reached_notice_text(
                    event.group_id,
                    flow.decision.plan_key,
                    limit,
                    period_key=flow.decision.period_key,
                    period_end=period_end,
                )
                messages.append({"type": "text", "text": notice_text})
                self._append_plan_link(messages, notice_url, event.group_id)
            except Exception:
                self._release_limit_notice(event.group_id or "", flow.decision.period_key, plan_key)
                raise
        elif self._should_send_approaching_notice(plan_key, limit, flow.decision.usage):
            group_id = event.group_id or ""
            if self._claim_approaching_notice(group_id, approaching_period_key):
                try:
                    notice_text, notice_url = self._build_approaching_notice_text(
                        group_id,
                        usage=flow.decision.usage,
                        limit=limit,
                        period_key=approaching_period_key,
                        period_end=period_end,
                    )
                except Exception:
                    # 翻訳文は届ける。案内の claim は戻し、41〜49件目でやり直す。
                    logger.warning(
                        "Failed to build approaching quota notice",
                        extra={"group_id": group_id},
                    )
                    self._release_approaching_notice(group_id, approaching_period_key)
                else:
                    messages.append({"type": "text", "text": notice_text})
                    self._append_plan_link(messages, notice_url, group_id)
                    approaching_claimed = True

        try:
            if len(messages) == 1 and messages[0].get("type") == "text":
                self._reply_text(event, messages[0].get("text"), normalize_lists=False)
            else:
                self._reply_messages(event, messages)
        except Exception:
            if approaching_claimed:
                self._release_approaching_notice(event.group_id or "", approaching_period_key)
            if claimed:
                self._release_limit_notice(event.group_id or "", flow.decision.period_key, plan_key)
            raise
        if claimed:
            self._log_quota_notice_sent(event.group_id or "", plan_key, flow.decision.period_key, limit)

    def _maybe_upsert_deferred_display_name(
        self,
        event: models.MessageEvent,
        deferred_display_name: Optional[str],
    ) -> None:
        if not deferred_display_name or not event.group_id or not event.user_id:
            return
        try:
            self._repo.upsert_group_member_display_name(
                event.group_id,
                event.user_id,
                deferred_display_name,
            )
        except Exception:
            logger.exception(
                "Failed to upsert group member display name after reply",
                extra={"group_id": event.group_id, "user_id": event.user_id},
            )

    # --- subscription helpers ---
    def _handle_subscription_menu(
        self,
        event: models.MessageEvent,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        status, _period_start, period_end = getattr(self._repo, "get_subscription_period", lambda *_: (None, None, None))(
            event.group_id
        )
        (
            _status,
            entitlement_plan,
            _billing_interval,
            _is_grandfathered,
            _stripe_price_id,
            _period_start2,
            _period_end2,
            _quota_anchor_day,
            _scheduled_target_price_id,
            _scheduled_effective_at,
        ) = getattr(self._repo, "get_subscription_plan", lambda *_: (None, FREE_PLAN, "month", False, None, None, None, None, None, None))(
            event.group_id
        )
        effective_plan = self._resolve_effective_plan_key(status, entitlement_plan)
        paid = effective_plan in {STANDARD_PLAN, PRO_PLAN}

        portal_url = self._subscription_service.create_checkout_url(event.group_id)
        upgrade_url = self._subscription_service.create_checkout_url(event.group_id)

        message = build_subscription_menu_message(
            group_id=event.group_id,
            instruction_lang=instruction_lang,
            status=status,
            effective_plan=effective_plan,
            period_end=period_end,
            portal_url=portal_url,
            upgrade_url=upgrade_url,
            include_upgrade=effective_plan != PRO_PLAN,
            include_cancel=paid,
            translate=lambda text: text,
            translate_batch=lambda texts: self._translate_plan_menu_strings(
                list(texts),
                instruction_lang,
                command_trace=command_trace,
            ),
            truncate=self._truncate,
            normalize_text=self._normalize_template_text,
        )

        if not message:
            fallback = self._subscription_ui(SUBS_STATUS_UNAVAILABLE_TEXT, instruction_lang, event.group_id)
            self._reply_text(event, fallback, command_trace=command_trace)
            return True

        self._reply_messages(event, [message], command_trace=command_trace)
        return True

    def _translate_plan_menu_strings(
        self,
        texts: Sequence[str],
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> List[str]:
        """プラン状態など動的な文言だけを1回のGemini呼び出しで翻訳する。失敗時は原文。"""

        originals = [str(text) for text in texts]
        if not originals or not instruction_lang or instruction_lang.lower().startswith("en"):
            return originals
        method = getattr(self._interface_translation, "translate_many", None)
        if method is None:
            return originals
        try:
            translated = self._run_with_retry(
                label="Gemini plan menu translation",
                func=partial(method, originals, instruction_lang),
                timeout_seconds=getattr(getattr(self._interface_translation, "_translator", None), "_timeout", None),
                command_trace=command_trace,
            )
        except Exception:
            logger.warning("Plan menu batch translation failed", exc_info=False)
            return originals
        if not isinstance(translated, (list, tuple)) or len(translated) != len(originals):
            return originals
        return [
            item if isinstance(item, str) and item.strip() else original
            for item, original in zip(translated, originals)
        ]

    def _handle_subscription_cancel(
        self,
        event: models.MessageEvent,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        if not self._can_manage_subscription(event.group_id, event.user_id):
            message = self._subscription_ui(SUBS_OWNER_ONLY_TEXT, instruction_lang, event.group_id)
            self._reply_text(event, message, command_trace=command_trace)
            return True
        customer_id, subscription_id, status = getattr(self._repo, "get_subscription_detail", lambda *_: (None, None, None))(
            event.group_id
        )
        active = self._is_active_subscription(status)
        if not subscription_id or not customer_id or not active:
            message = self._subscription_ui(SUBS_NOT_PRO_TEXT, instruction_lang, event.group_id)
            self._reply_text(event, message, command_trace=command_trace)
            return True

        confirm = build_subscription_cancel_confirm(
            group_id=event.group_id,
            language=self._subscription_language(instruction_lang, event.group_id),
            truncate=self._truncate,
            normalize_text=self._normalize_template_text,
        )
        if confirm:
            self._reply_messages(event, [confirm], command_trace=command_trace)
        return True

    def _subscription_language(self, instruction_lang: str, group_id: str) -> str:
        languages: Sequence[str] = []
        if not (instruction_lang or "").strip():
            languages = getattr(self._repo, "fetch_group_languages", lambda *_: [])(group_id) or []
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

    def _handle_subscription_upgrade(
        self,
        event: models.MessageEvent,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> bool:
        return self._handle_subscription_menu(
            event,
            instruction_lang,
            command_trace=command_trace,
        )

    def _maybe_send_limit_notice(
        self,
        event: models.MessageEvent,
        limit: int,
        plan_key: str,
        period_key: str,
        period_end: Optional[datetime] = None,
    ) -> None:
        """プラン別に月1回だけ上限通知を送る。未記録なら停止中でも送る。"""
        if not self._claim_limit_notice(event.group_id or "", period_key, plan_key):
            return

        try:
            self._send_limit_reached_notice(
                event,
                plan_key,
                limit,
                period_key=period_key,
                period_end=period_end,
                reminder=False,
            )
        except Exception:
            self._release_limit_notice(event.group_id or "", period_key, plan_key)
            raise
        self._log_quota_notice_sent(event.group_id or "", plan_key, period_key, limit)

    def _claim_limit_notice(self, group_id: str, period_key: str, plan_key: str) -> bool:
        """通知の送信権を原子的に取る。同時メッセージでも True は1回だけ。"""

        claim = getattr(self._repo, "claim_limit_notice_plan", None)
        if callable(claim):
            return bool(claim(group_id, period_key, plan_key))

        previous_plan = getattr(self._repo, "get_limit_notice_plan", lambda *_: None)(group_id, period_key)
        if previous_plan == plan_key:
            return False
        setter = getattr(self._repo, "set_limit_notice_plan", None)
        if not callable(setter):
            return False
        setter(group_id, period_key, plan_key)
        return True

    def _release_limit_notice(self, group_id: str, period_key: str, plan_key: str) -> None:
        """送信失敗時に claim を戻す。次のブロックメッセージが再送できる。"""

        release = getattr(self._repo, "release_limit_notice_plan", None)
        if not callable(release):
            return
        try:
            release(group_id, period_key, plan_key)
        except Exception:
            logger.warning(
                "Failed to release quota limit notice claim",
                extra={"group_id": group_id, "period_key": period_key, "plan": plan_key},
                exc_info=True,
            )

    def _log_quota_notice_sent(self, group_id: str, plan_key: str, period_key: str, limit: int) -> None:
        logger.info(
            "Quota limit notice sent | group=%s plan=%s period=%s limit=%s",
            group_id,
            plan_key,
            period_key,
            limit,
        )

    def _send_limit_reached_notice(
        self,
        event: models.MessageEvent,
        plan_key: str,
        limit: int,
        *,
        period_key: Optional[str] = None,
        period_end: Optional[datetime] = None,
        reminder: bool = False,
    ) -> None:
        """上限到達/超過時の統一通知。言語は登録言語だけ。Dio作成

        無料枠の初回停止は Flex で送る。組み立てや送信に失敗したときは、同じ固定訳のテキストに戻す。
        テキストも失敗した例外は呼び出し側へ返し、通知済みフラグを戻せるようにする。
        停止中の再案内と Standard / Pro は、理由とプランと課金ボタンを付けたテキストのまま。
        """

        if normalize_plan_key(plan_key) == FREE_PLAN and not reminder:
            if self._reply_free_limit_flex(
                event,
                limit,
                period_key=period_key,
                period_end=period_end,
            ):
                return
            self._reply_free_limit_text(
                event,
                limit,
                period_key=period_key,
                period_end=period_end,
            )
            return

        notice_text, url = self._build_limit_reached_notice_text(
            event.group_id or "",
            plan_key,
            limit,
            period_key=period_key,
            period_end=period_end,
            reminder=reminder,
        )
        # 無料枠の Flex とは別に、有料プランの上限案内は平文のままにする。
        messages = [{"type": "text", "text": notice_text[:5000]}]
        # URL は左右書字方向混在時に誤判定されやすいため本文から分離する
        self._append_plan_link(messages, url, event.group_id)
        self._reply_messages(event, messages)

    def _reply_free_limit_flex(
        self,
        event: models.MessageEvent,
        limit: int,
        *,
        period_key: Optional[str],
        period_end: Optional[datetime],
    ) -> bool:
        """無料枠の Flex を送れたら True。送れないときは False でテキストへ戻す。"""

        try:
            flex = self._build_free_limit_flex_message(
                event.group_id or "",
                limit,
                period_key=period_key,
                period_end=period_end,
            )
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "Failed to build free limit flex notice",
                extra={"group_id": event.group_id},
                exc_info=True,
            )
            return False
        if flex is None:
            return False
        try:
            sent = self._reply_messages(event, [flex])
        except Exception:  # pylint: disable=broad-except
            logger.warning(
                "Free limit flex notice failed; falling back to text",
                extra={"group_id": event.group_id},
                exc_info=True,
            )
            return False
        return bool(sent)

    def _reply_free_limit_text(
        self,
        event: models.MessageEvent,
        limit: int,
        *,
        period_key: Optional[str],
        period_end: Optional[datetime],
    ) -> None:
        """Flex を送れないときの無料枠通知。文言は Flex と同じ固定訳。"""

        languages = self._notice_languages(event.group_id or "")
        reset_date = self._resolve_quota_reset_date(period_key=period_key, period_end=period_end)
        headline, bodies, button = self._free_limit_copy(languages, limit, reset_date)
        lines = [headline, *bodies]
        url = self._subscription_service.create_checkout_url(event.group_id or "")
        if not url:
            lines.append("(Unable to generate purchase link at this time, please contact administrator.)")
        messages = [{"type": "text", "text": "\n\n".join(lines)[:5000]}]
        if url:
            messages.append(build_plan_link_message(url, button_text=button, label=button))
        self._reply_messages(event, messages)

    def _build_free_limit_flex_message(
        self,
        group_id: str,
        limit: int,
        *,
        period_key: Optional[str],
        period_end: Optional[datetime],
    ) -> dict | None:
        """無料枠通知の Flex。購入 URL が無いときは None。"""

        url = self._subscription_service.create_checkout_url(group_id)
        if not url:
            return None
        languages = self._notice_languages(group_id)
        reset_date = self._resolve_quota_reset_date(period_key=period_key, period_end=period_end)
        headline, bodies, button = self._free_limit_copy(languages, limit, reset_date)
        return build_free_limit_flex_message(
            headline=headline,
            bodies=bodies,
            button_label=button,
            url=url,
        )

    def _free_limit_copy(
        self,
        languages: Sequence[str],
        limit: int,
        reset_date: Optional[str],
    ) -> tuple[str, List[str], str]:
        """見出しとボタンは先頭言語。本文は言語ごと。固定訳を優先する。"""

        english_body = free_limit_body_text(limit, reset_date)
        body_targets = [lang for lang in languages if static_notice_body(lang, limit, reset_date) is None]
        translated_bodies = self._translate_notice_map(english_body, body_targets)
        bodies = [
            self._notice_line(
                lang,
                english_body,
                static_notice_body(lang, limit, reset_date),
                translated_bodies,
            )
            for lang in languages
        ]
        first = languages[0]
        headline = self._notice_line(
            first,
            FREE_LIMIT_HEADLINE,
            static_notice_headline(first),
            self._translate_notice_map(
                FREE_LIMIT_HEADLINE,
                [] if static_notice_headline(first) else [first],
            ),
        )
        button = self._notice_line(
            first,
            FREE_LIMIT_BUTTON_LABEL,
            static_notice_button(first),
            self._translate_notice_map(
                FREE_LIMIT_BUTTON_LABEL,
                [] if static_notice_button(first) else [first],
            ),
        )
        return headline, bodies, button

    def _notice_line(
        self,
        language: str,
        english: str,
        static_text: Optional[str],
        translated: Dict[str, str],
    ) -> str:
        if static_text:
            return static_text
        return accept_notice_translation(english, translated.get((language or "").lower(), ""), language)

    def _translate_notice_map(self, base_text: str, languages: Sequence[str]) -> Dict[str, str]:
        """固定訳が無い言語だけ翻訳する。失敗した言語は空のまま英語へ戻す。"""

        targets = [lang for lang in languages if (lang or "").lower() not in {"", "en"} and not (lang or "").lower().startswith("en-")]
        if not targets:
            return {}
        try:
            translations = self._invoke_interface_translation_with_retry(base_text, targets) or []
        except Exception:  # pylint: disable=broad-except
            logger.warning("Limit notice translation failed", exc_info=True)
            return {}
        text_by_lang: Dict[str, str] = {}
        for item in translations:
            lowered = (getattr(item, "lang", "") or "").lower()
            cleaned = strip_source_echo(base_text, getattr(item, "text", "") or "").strip()
            if lowered and cleaned and lowered not in text_by_lang:
                text_by_lang[lowered] = cleaned
        return text_by_lang

    def _notice_languages(self, group_id: str) -> List[str]:
        languages = self._limit_language_codes(self._repo.fetch_group_languages(group_id))
        if not languages:
            return ["en"]
        return languages

    def _build_limit_reached_notice_text(
        self,
        group_id: str,
        plan_key: Optional[str] = None,
        limit: int = 0,
        *,
        period_key: Optional[str] = None,
        period_end: Optional[datetime] = None,
        paid: Optional[bool] = None,
        reminder: bool = False,
    ) -> tuple[str, Optional[str]]:
        normalized = normalize_plan_key(plan_key)
        if paid is True:
            normalized = PRO_PLAN
        elif paid is False:
            normalized = FREE_PLAN

        reset_date = self._resolve_quota_reset_date(
            period_key=period_key,
            period_end=period_end,
            plan_key=normalized,
        )
        if normalized == FREE_PLAN:
            base = build_free_limit_notice(
                limit=limit,
                reset_date=reset_date,
                free_quota=self._free_quota,
                standard_quota=self._standard_quota,
                pro_quota=self._pro_quota,
                reminder=reminder,
            )
            url = self._subscription_service.create_checkout_url(group_id)
        elif normalized == STANDARD_PLAN:
            base = build_standard_limit_notice(
                limit=limit,
                reset_date=reset_date,
                pro_quota=self._pro_quota,
                reminder=reminder,
            )
            url = self._subscription_service.create_checkout_url(group_id)
        else:
            base = build_pro_limit_notice(limit=limit, reset_date=reset_date, reminder=reminder)
            url = None

        # 無料枠・利用上限の通知は登録言語だけで出す。本文の検出言語が登録外でも足さない。Dio作成
        base = self._append_plan_link_sentence(base, url, include_link=normalized != PRO_PLAN)
        return self._build_multilingual_notice(
            base,
            group_id,
            url,
            add_missing_link_notice=False,
        )

    def _append_plan_link(self, messages: List[dict], url: Optional[str], group_id: str | None = None) -> None:
        if not url:
            return
        button_text = self._translate_plan_button_field(SEE_PLANS_BUTTON_TEXT, group_id or "")
        label = self._translate_plan_button_field(SEE_PLANS_LABEL, group_id or "")
        messages.append(build_plan_link_message(url, button_text=button_text, label=label))

    def _translate_plan_button_field(self, source: str, group_id: str) -> str:
        """ボタン文言。案内本文と同じインターフェース翻訳。失敗時は英語原文。"""

        try:
            translated = self._build_multilingual_interface_message(source, group_id)
        except Exception:
            logger.warning("Failed to translate plan link copy", extra={"group_id": group_id})
            return source
        # 案内本文向けの方向制御はボタンの文字数に数えない。
        cleaned = _strip_bidi_controls(translated).strip()
        return cleaned or source

    def _should_send_approaching_notice(self, plan_key: str, limit: int, usage: int) -> bool:
        if normalize_plan_key(plan_key) != FREE_PLAN:
            return False
        threshold = approaching_usage_threshold(limit)
        if threshold is None:
            return False
        return threshold <= int(usage) < int(limit)

    def _claim_approaching_notice(self, group_id: str, period_key: str) -> bool:
        claim = getattr(self._repo, "claim_approaching_notice", None)
        if not callable(claim):
            return False
        try:
            return bool(claim(group_id, period_key))
        except Exception:
            logger.warning("Failed to claim approaching quota notice", extra={"group_id": group_id})
            return False

    def _claim_quota_mention_reminder(self, group_id: str, period_key: str, on_date: str) -> bool:
        claim = getattr(self._repo, "claim_quota_mention_reminder", None)
        if not callable(claim):
            return True
        try:
            return bool(claim(group_id, period_key, on_date))
        except Exception:
            logger.warning("Failed to claim quota mention reminder", extra={"group_id": group_id})
            return False

    def _release_approaching_notice(self, group_id: str, period_key: str) -> None:
        release = getattr(self._repo, "release_approaching_notice", None)
        if not callable(release):
            return
        try:
            release(group_id, period_key)
        except Exception:
            logger.warning("Failed to release approaching quota notice", extra={"group_id": group_id})

    def _release_quota_mention_reminder(self, group_id: str, period_key: str, on_date: str) -> None:
        release = getattr(self._repo, "release_quota_mention_reminder", None)
        if not callable(release):
            return
        try:
            release(group_id, period_key, on_date)
        except Exception:
            logger.warning("Failed to release quota mention reminder", extra={"group_id": group_id})

    def _build_approaching_notice_text(
        self,
        group_id: str,
        *,
        usage: int,
        limit: int,
        period_key: Optional[str],
        period_end: Optional[datetime],
    ) -> tuple[str, Optional[str]]:
        reset_date = self._resolve_quota_reset_date(
            period_key=period_key,
            period_end=period_end,
            plan_key=FREE_PLAN,
        )
        base = build_approaching_notice(
            usage=usage,
            limit=limit,
            reset_date=reset_date,
            free_quota=self._free_quota,
            standard_quota=self._standard_quota,
            pro_quota=self._pro_quota,
        )
        url = self._subscription_service.create_checkout_url(group_id)
        base = self._append_plan_link_sentence(base, url, include_link=True)
        return self._build_multilingual_notice(base, group_id, url, add_missing_link_notice=False)

    @staticmethod
    def _append_plan_link_sentence(base: str, url: Optional[str], *, include_link: bool) -> str:
        if not include_link:
            return base
        if url:
            return f"{base}\n{price_page_sentence()}"
        return f"{base}\n{missing_plan_link_sentence()}"

    def _quota_period_for_runtime(
        self,
        runtime: models.TranslationRuntimeState,
        group_id: str,
    ) -> tuple[str, str, int, int]:
        """有効プラン、周期キー、上限、その周期の使用量。"""

        plan_key = self._resolve_effective_plan_key(runtime.subscription_status, runtime.entitlement_plan)
        period_key = self._current_period_key(
            plan_key=plan_key,
            period_start=runtime.period_start,
            period_end=runtime.period_end,
            quota_anchor_day=runtime.quota_anchor_day,
        )
        limit = self._quota_limit_for_plan(plan_key)
        usage = int(runtime.usage or 0)
        if runtime.period_key and runtime.period_key != period_key:
            try:
                usage = int(self._repo.get_usage(group_id, period_key) or 0)
            except Exception:
                logger.debug("Failed to read usage for quota pause reminder", exc_info=True)
                usage = 0
        return plan_key, period_key, limit, usage

    def _translation_stays_paused_for_quota(self, group_id: str) -> bool:
        """言語変更や unknown のあとでも、無料枠の停止理由を残すべきか。"""

        if not group_id:
            return False
        return self._is_over_free_quota_pause(self._fetch_command_runtime_state(group_id), group_id)

    def _is_over_free_quota_pause(self, runtime: models.TranslationRuntimeState, group_id: str) -> bool:
        if runtime.translation_paused_reason != "quota" or runtime.translation_enabled:
            return False
        plan_key, _period_key, limit, usage = self._quota_period_for_runtime(runtime, group_id)
        return normalize_plan_key(plan_key) == FREE_PLAN and usage >= limit

    def _reply_quota_pause_reminder(
        self,
        event: models.MessageEvent,
        runtime: models.TranslationRuntimeState,
        *,
        repeat: str,
    ) -> None:
        """停止中のメンションへ、UTC日に1回だけ上限案内を返す。"""

        group_id = event.group_id or ""
        plan_key, period_key, limit, _usage = self._quota_period_for_runtime(runtime, group_id)
        on_date = datetime.now(timezone.utc).date().isoformat()
        if self._claim_quota_mention_reminder(group_id, period_key, on_date):
            try:
                self._send_limit_reached_notice(
                    event,
                    plan_key,
                    limit,
                    period_key=period_key,
                    period_end=runtime.period_end,
                    reminder=True,
                )
            except Exception:
                # 組み立てか送信に失敗した日は、同じUTC日の次のメンションでやり直す。
                logger.warning("Failed to send quota pause reminder", extra={"group_id": group_id})
                self._release_quota_mention_reminder(group_id, period_key, on_date)
                raise
            setter = getattr(self._repo, "set_limit_notice_plan", None)
            if setter:
                setter(group_id, period_key, plan_key)
            return
        if repeat != "short":
            return
        reset_date = self._resolve_quota_reset_date(
            period_key=period_key,
            period_end=runtime.period_end,
            plan_key=plan_key,
        )
        base = build_resume_blocked_short(limit=limit, reset_date=reset_date)
        text, _url = self._build_multilingual_notice(base, group_id, None, add_missing_link_notice=False)
        self._reply_text(event, text)

    def _resolve_quota_reset_date(
        self,
        *,
        period_key: Optional[str],
        period_end: Optional[datetime],
        plan_key: Optional[str] = None,
    ) -> Optional[str]:
        # 解約済み・未払いでも購読行に旧 current_period_end が残る。
        # Free は暦月なので、その終了日ではなく period_key の翌月1日（UTC）を使う。
        if plan_key is not None and normalize_plan_key(plan_key) == FREE_PLAN:
            period_end = None
        if period_end:
            return period_end.astimezone(timezone.utc).date().isoformat()

        if not period_key:
            return None

        try:
            start = datetime.strptime(period_key, "%Y-%m-%d")
            year = start.year + (1 if start.month == 12 else 0)
            month = 1 if start.month == 12 else start.month + 1
            day = min(start.day, monthrange(year, month)[1])
            return datetime(year, month, day).date().isoformat()
        except (TypeError, ValueError):
            return None

    def _send_pause_notice(self, event: models.MessageEvent) -> None:
        """translation_enabled=False のときに理由別の案内を返す。"""
        runtime_fetcher = getattr(self._repo, "fetch_translation_runtime_state", None)
        if runtime_fetcher:
            runtime = runtime_fetcher(event.group_id)
            plan_key = self._resolve_effective_plan_key(runtime.subscription_status, runtime.entitlement_plan)
            period_start = runtime.period_start
            period_end = runtime.period_end
            quota_anchor_day = runtime.quota_anchor_day
        else:
            status, period_start, period_end = getattr(
                self._repo,
                "get_subscription_period",
                lambda *_: (None, None, None),
            )(event.group_id)
            plan_key = self._resolve_effective_plan_key(status, FREE_PLAN)
            quota_anchor_day = None

        limit = self._quota_limit_for_plan(plan_key)
        period_key = self._current_period_key(
            plan_key=plan_key,
            period_start=period_start,
            period_end=period_end,
            quota_anchor_day=quota_anchor_day,
        )
        usage = self._repo.get_usage(event.group_id, period_key)

        # 上限超過が原因で停止している場合
        if usage >= limit:
            # 翻訳停止中パスでも月1回通知フラグ(limit_notice_plan)を更新する
            self._maybe_send_limit_notice(event, limit, plan_key, period_key, period_end)
            return

        if plan_key in {STANDARD_PLAN, PRO_PLAN}:
            base = "Translation is currently paused. Please try again later or contact the administrator."
            url = None
        else:
            # メンションによる停止中
            logger.info("翻訳停止中", extra={"group_id": event.group_id})
            return

        notice_text, url = self._build_multilingual_notice(
            base,
            event.group_id,
            url,
            add_missing_link_notice=False,
        )
        messages = [{"type": "text", "text": notice_text[:5000]}]
        if url:
            messages.append(build_plan_link_message(url))
        self._reply_messages(event, messages)

    def _build_multilingual_notice(
        self,
        base_text: str,
        group_id: str,
        url: Optional[str],
        *,
        add_missing_link_notice: bool = True,
    ) -> tuple[str, Optional[str]]:
        """案内文と言語混在時に崩れないための URL を分離して返す。"""
        translated_block = self._build_multilingual_interface_message(base_text, group_id)
        lines = [translated_block]
        if not url and add_missing_link_notice:
            lines.append("(Unable to generate purchase link at this time, please contact administrator.)")
        notice_text = "\n\n".join(filter(None, lines))
        return notice_text, url

    # 後方互換：テストや既存コードが呼ぶ旧インターフェースをサービスに委譲
    def _build_checkout_url(self, group_id: str) -> Optional[str]:
        return self._subscription_service.create_checkout_url(group_id)

    # 現在の課金周期を識別するキーを取得
    def _current_period_key(
        self,
        *,
        plan_key: str,
        period_start: Optional[datetime],
        period_end: Optional[datetime],
        quota_anchor_day: Optional[int],
    ) -> str:
        return self._quota.compute_period_key(
            plan_key=plan_key,
            period_start=period_start,
            period_end=period_end,
            quota_anchor_day=quota_anchor_day,
        )

    def _build_usage_response(
        self,
        instruction_lang: str,
        group_id: str,
        precomputed_languages: Optional[List[str]] = None,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        base_targets = list(precomputed_languages or self._repo.fetch_group_languages(group_id))
        if instruction_lang:
            base_targets.append(instruction_lang)
        targets_list = self._limit_language_codes(base_targets)

        # 英語はベース文をそのまま使用し、翻訳リクエストには含めない
        translation_targets = [
            lang for lang in targets_list if not lang.lower().startswith("en")
        ]

        translations = self._invoke_translation_with_retry(
            sender_name="System",
            message_text=USAGE_MESSAGE,
            timestamp=datetime.now(timezone.utc),
            context=[],
            candidate_languages=translation_targets,
            command_trace=command_trace,
        )

        targets_lower = {lang.lower() for lang in targets_list}

        lines: List[str] = []
        if any(lang.startswith("en") for lang in targets_lower):
            lines.append(_wrap_bidi_isolate(normalize_inline_lists(USAGE_MESSAGE), "en"))

        seen_langs = set()
        for item in translations:
            lang_code = item.lang.lower()
            if lang_code in seen_langs:
                continue
            seen_langs.add(lang_code)
            cleaned = strip_source_echo(USAGE_MESSAGE, item.text)
            lines.append(_wrap_bidi_isolate(normalize_inline_lists(cleaned), lang_code))

        return "\n\n".join(lines)[:MAX_REPLY_LENGTH]

    def _build_unknown_response(
        self,
        instruction_lang: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        translations = self._invoke_translation_with_retry(
            sender_name="System",
            message_text=UNKNOWN_INSTRUCTION_BASE,
            timestamp=datetime.now(timezone.utc),
            context=[],
            candidate_languages=[instruction_lang] if instruction_lang else [],
            allow_same_language=True,
            command_trace=command_trace,
        )
        if not translations:
            return self._normalize_bullet_newlines(UNKNOWN_INSTRUCTION_BASE)
        text = strip_source_echo(UNKNOWN_INSTRUCTION_BASE, translations[0].text)
        normalized = self._normalize_bullet_newlines(text or UNKNOWN_INSTRUCTION_BASE)
        return normalized

    def _translate_interface_single(
        self,
        base_text: str,
        instruction_lang: str,
        group_id: str,
        *,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        """インターフェース文言を 1 言語で返す。instruction_lang が無い場合はグループの主要言語を使用。"""

        # instruction_lang 優先
        if instruction_lang and self._interface_translation:
            started = time.perf_counter()
            try:
                translations = self._interface_translation.translate(base_text, [instruction_lang])
                if command_trace:
                    command_trace.log_operation(
                        "Gemini interface translation",
                        1,
                        (time.perf_counter() - started) * 1000,
                        "success",
                    )
                if translations:
                    cleaned = strip_source_echo(base_text, translations[0].text)
                    if cleaned or translations[0].text:
                        return cleaned or translations[0].text or base_text
            except Exception:  # pylint: disable=broad-except
                if command_trace:
                    command_trace.log_operation(
                        "Gemini interface translation",
                        1,
                        (time.perf_counter() - started) * 1000,
                        "failed",
                    )
                logger.warning("translate_interface_single failed", exc_info=True)

        # グループ主要言語へフォールバック
        languages = getattr(self._repo, "fetch_group_languages", lambda *_: [])(group_id)
        primary = None
        for lang in languages:
            if lang and not lang.lower().startswith("en"):
                primary = lang
                break

        if primary and self._interface_translation:
            started = time.perf_counter()
            try:
                translations = self._interface_translation.translate(base_text, [primary])
                if command_trace:
                    command_trace.log_operation(
                        "Gemini interface translation fallback",
                        1,
                        (time.perf_counter() - started) * 1000,
                        "success",
                    )
                if translations:
                    cleaned = strip_source_echo(base_text, translations[0].text)
                    return cleaned or translations[0].text or base_text
            except Exception:  # pylint: disable=broad-except
                if command_trace:
                    command_trace.log_operation(
                        "Gemini interface translation fallback",
                        1,
                        (time.perf_counter() - started) * 1000,
                        "failed",
                    )
                logger.warning("translate_interface_single fallback failed", exc_info=True)

        return base_text

    def _normalize_bullet_newlines(self, text: str) -> str:
        """番号・箇条書きが1行に潰れていたら、1項目1行に戻す。"""
        return normalize_inline_lists(text)

    def _build_language_limit_message(
        self,
        instruction_lang: str,
        *,
        max_languages: Optional[int] = None,
        command_trace: _CommandTrace | None = None,
    ) -> str:
        limit = max_languages if max_languages is not None else self._max_group_languages
        base = LANGUAGE_LIMIT_MESSAGE_EN.format(limit=limit)
        if not instruction_lang or instruction_lang.lower().startswith("en"):
            return base

        manual = None
        lowered = instruction_lang.lower()
        translated = self._translate_template(
            base,
            instruction_lang,
            force=True,
            command_trace=command_trace,
        )
        if translated and translated != base:
            return translated
        return manual or translated or base

    def _translate_template(
        self,
        base_text: str | Sequence[str],
        instruction_lang: str,
        *,
        force: bool = False,
        command_trace: _CommandTrace | None = None,
    ) -> str | List[str]:
        if isinstance(base_text, str):
            originals = [base_text]
            is_sequence = False
        else:
            originals = list(base_text)
            is_sequence = True

        if not instruction_lang:
            return base_text

        lowered = instruction_lang.lower()
        if lowered.startswith("en") and not force:
            return base_text

        if not originals:
            return base_text

        delimiter = "\n---\n"
        joined = delimiter.join(originals)

        translations = self._invoke_translation_with_retry(
            sender_name="System",
            message_text=joined,
            timestamp=datetime.now(timezone.utc),
            context=[],
            candidate_languages=[instruction_lang],
            command_trace=command_trace,
        )
        if not translations:
            return base_text

        translated = strip_source_echo(joined, translations[0].text) or translations[0].text or joined
        parts = translated.split(delimiter)
        if len(parts) != len(originals):
            return base_text

        normalized = [self._normalize_template_text(part or orig) for part, orig in zip(parts, originals)]
        if is_sequence:
            return normalized
        return normalized[0]

    def _record_message(self, event: models.MessageEvent, sender_name: str, timestamp: Optional[datetime] = None) -> None:
        if not event.group_id or not event.user_id:
            return
        ts = timestamp or datetime.fromtimestamp(event.timestamp / 1000, tz=timezone.utc)
        record = models.StoredMessage(
            group_id=event.group_id,
            user_id=event.user_id,
            sender_name=sender_name,
            text=event.text,
            timestamp=ts,
        )
        self._repo.insert_message(record)

    def _invoke_translation_with_retry(
        self,
        sender_name: str,
        message_text: str,
        timestamp: datetime,
        context: List[models.ContextMessage],
        candidate_languages: Sequence[str],
        *,
        allow_same_language: bool = False,
        command_trace: _CommandTrace | None = None,
    ):
        if not candidate_languages:
            return []

        return self._run_with_retry(
            label="Gemini translation",
            func=partial(
                self._translation.translate,
                sender_name=sender_name,
                message_text=message_text,
                timestamp=timestamp,
                context_messages=context,
                candidate_languages=candidate_languages,
                allow_same_language=allow_same_language,
            ),
            timeout_seconds=getattr(getattr(self._translation, "_translator", None), "_timeout", None),
            command_trace=command_trace,
        )

    def _invoke_interface_translation_with_retry(
        self,
        base_text: str,
        target_languages: Sequence[str],
        *,
        command_trace: _CommandTrace | None = None,
    ):
        if not target_languages:
            return []

        return self._run_with_retry(
            label="Gemini interface translation",
            func=partial(self._interface_translation.translate, base_text, target_languages),
            timeout_seconds=getattr(getattr(self._interface_translation, "_translator", None), "_timeout", None),
            command_trace=command_trace,
        )

    def _run_with_retry(
        self,
        label: str,
        func,
        timeout_seconds: int | None = None,
        *,
        command_trace: _CommandTrace | None = None,
    ):
        """翻訳系リトライ共通処理。認証・請求エラーは繰り返さない。"""
        last_error: Exception | None = None
        last_failure = None
        for attempt in range(self._translation_retry):
            attempt_started = time.perf_counter()
            try:
                result = func()
                if command_trace:
                    command_trace.log_operation(
                        label,
                        attempt + 1,
                        (time.perf_counter() - attempt_started) * 1000,
                        "success",
                    )
                return result
            except Exception as exc:  # pylint: disable=broad-except
                elapsed_ms = (time.perf_counter() - attempt_started) * 1000
                failure = classify_provider_failure(exc, dependency="gemini")
                last_failure = failure
                outcome = "timeout" if isinstance(exc, requests.exceptions.Timeout) else "failed"
                if command_trace:
                    command_trace.log_operation(label, attempt + 1, elapsed_ms, outcome)
                if isinstance(exc, requests.exceptions.Timeout):
                    logger.warning(
                        "%s timeout",
                        label,
                        extra={
                            "attempt": attempt + 1,
                            "timeout_seconds": timeout_seconds,
                            "error_class": failure.error_class,
                        },
                    )
                elif failure.retryable:
                    logger.warning(
                        "%s failed (attempt %s/%s) | error_class=%s status=%s",
                        label,
                        attempt + 1,
                        self._translation_retry,
                        failure.error_class,
                        failure.status,
                    )
                else:
                    logger.warning(
                        "%s failed without retry | error_class=%s status=%s",
                        label,
                        failure.error_class,
                        failure.status,
                    )
                last_error = exc
                if not failure.retryable or attempt >= self._translation_retry - 1:
                    break
            time.sleep(0.5 * (attempt + 1))

        logger.error(
            "%s failed after retries | error_class=%s status=%s",
            label,
            last_failure.error_class if last_failure else None,
            last_failure.status if last_failure else None,
        )
        if last_error:
            raise last_error
        return []

    def _build_multilingual_interface_message(self, base_text: str, group_id: str) -> str:
        languages = self._limit_language_codes(self._repo.fetch_group_languages(group_id))

        # ベース文は英語前提でそのまま使用する
        base_text_en = base_text or ""

        translate_targets = [lang for lang in languages if lang.lower() != "en"]
        translations = self._invoke_interface_translation_with_retry(base_text_en, translate_targets)

        if not translations:
            return base_text_en

        text_by_lang = {}
        for item in translations:
            lowered = item.lang.lower()
            if lowered in text_by_lang:
                continue
            cleaned = strip_source_echo(base_text_en, item.text)
            text_by_lang[lowered] = cleaned or item.text or base_text_en

        lines: List[str] = []
        for lang in languages:
            lowered = lang.lower()
            if lowered == "en":
                text = base_text_en  # ベース英語文をそのまま使う
            else:
                text = text_by_lang.get(lowered, base_text_en)
            text = normalize_inline_lists((text or base_text_en).strip())
            lines.append(_wrap_bidi_isolate(text, lowered))

        return "\n\n".join(lines)[:MAX_REPLY_LENGTH]

    def _send_rate_limit_notice(self, event: models.MessageEvent) -> None:
        key = event.group_id or event.user_id or "unknown"
        if _last_rate_limit_message.get(key) == RATE_LIMIT_MESSAGE:
            return
        if self._reply_text(event, RATE_LIMIT_MESSAGE):
            _last_rate_limit_message[key] = RATE_LIMIT_MESSAGE

    def _prepare_language_prompt_texts(self, supported, preference: models.LanguagePreference) -> Dict[str, str]:
        primary_lang = (preference.primary_language or "").lower()

        base_confirm = self._build_simple_confirm_text(supported)
        base_cancel = _build_cancel_message()
        base_confirm_label = preference.confirm_label or "OK"
        base_cancel_label = preference.cancel_label or "Cancel"

        # 1リクエストで confirm/cancel 文言とボタンラベルをまとめて翻訳
        translated = self._translate_template(
            [base_confirm, base_cancel, base_confirm_label, base_cancel_label],
            primary_lang,
            force=True,
        )
        (
            translated_confirm,
            translated_cancel,
            translated_confirm_label,
            translated_cancel_label,
        ) = translated if isinstance(translated, list) else [base_confirm, base_cancel, base_confirm_label, base_cancel_label]

        confirm_text = self._normalize_template_text(translated_confirm or base_confirm)
        confirm_text = self._truncate(confirm_text or base_confirm, 240)

        base_completion = _build_completion_message([(lang.code, lang.name) for lang in supported])
        completion_text = self._normalize_template_text(base_completion)
        completion_text = self._truncate(completion_text or base_completion, 240)

        cancel_text = self._normalize_template_text(translated_cancel or base_cancel)
        cancel_text = self._truncate(cancel_text or base_cancel, 240)

        confirm_label = self._truncate(translated_confirm_label or base_confirm_label, 16)
        cancel_label = self._truncate(translated_cancel_label or base_cancel_label, 16)

        return {
            "primary_language": primary_lang,
            "confirm_text": confirm_text,
            "completion_text": completion_text,
            "cancel_text": cancel_text,
            "confirm_label": confirm_label,
            "cancel_label": cancel_label,
        }

    @staticmethod
    def _normalize_template_text(text: str) -> str:
        """軽微な生成ゆらぎで先頭に挿入される余白を除去し、空行を詰める。"""
        if not text:
            return ""
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        normalized = re.sub(r"\n{3,}", "\n\n", normalized)
        return normalize_inline_lists(normalized)

    @staticmethod
    def _truncate(text: str, limit: int) -> str:
        if not text:
            return ""
        if len(text) <= limit:
            return text
        return text[: limit - 1] + "…"


    def _resolve_sender_name(self, event: models.MessageEvent) -> tuple[str, str | None]:
        if not event.user_id or not event.group_id:
            return event.user_id or "Unknown", None

        cached = self._repo.get_group_member_display_name(event.group_id, event.user_id)
        if cached:
            return cached, None

        name = self._line.get_display_name(event.sender_type, event.group_id, event.user_id)
        if name:
            return name, name
        return event.user_id, None

    def _log_translation_stage(self, stage: str, started: float, group_id: str) -> None:
        logger.info(
            "Translation stage | stage=%s elapsed_ms=%.2f group=%s",
            stage,
            (time.perf_counter() - started) * 1000,
            group_id,
        )

    @staticmethod
    def _build_simple_confirm_text(languages) -> str:
        names = [lang.name or lang.code for lang in languages]
        filtered = [name for name in names if name]
        if not filtered:
            return "Do you want to enable translation?"
        if len(filtered) == 1:
            joined = filtered[0]
        elif len(filtered) == 2:
            joined = " and ".join(filtered)
        else:
            joined = ", ".join(filtered[:-1]) + ", and " + filtered[-1]
        return f"Do you want to enable translation for {joined}?"

    def _fetch_and_limit_languages(self, group_id: str) -> List[str]:
        return self._limit_language_codes(self._repo.fetch_group_languages(group_id))

    def _resolve_effective_plan_for_group(self, group_id: str) -> str:
        runtime_fetcher = getattr(self._repo, "fetch_translation_runtime_state", None)
        if runtime_fetcher:
            try:
                runtime = runtime_fetcher(group_id)
                return self._resolve_effective_plan_key(runtime.subscription_status, runtime.entitlement_plan)
            except Exception:  # pylint: disable=broad-except
                logger.debug("Failed to resolve plan from runtime state", exc_info=True)

        plan_fetcher = getattr(self._repo, "get_subscription_plan", None)
        if plan_fetcher:
            try:
                status, entitlement_plan, *_rest = plan_fetcher(group_id)
                return self._resolve_effective_plan_key(status, entitlement_plan)
            except Exception:  # pylint: disable=broad-except
                logger.debug("Failed to resolve plan from subscription plan", exc_info=True)

        status_fetcher = getattr(self._repo, "get_subscription_status", None)
        if status_fetcher:
            try:
                status = status_fetcher(group_id)
                if self._is_active_subscription(status):
                    return PRO_PLAN
            except Exception:  # pylint: disable=broad-except
                logger.debug("Failed to resolve plan from subscription status", exc_info=True)

        status, _period_start, _period_end = getattr(
            self._repo,
            "get_subscription_period",
            lambda *_: (None, None, None),
        )(group_id)
        if self._is_active_subscription(status):
            return PRO_PLAN
        return FREE_PLAN

    @staticmethod
    def _is_active_subscription(status: Optional[str]) -> bool:
        return status in {"active", "trialing"}

    def _resolve_effective_plan_key(self, status: Optional[str], entitlement_plan: Optional[str]) -> str:
        return effective_plan_key(status, entitlement_plan)

    def _quota_limit_for_plan(self, plan_key: str) -> int:
        return monthly_limit_for_plan(
            plan_key,
            free_quota=self._free_quota,
            standard_quota=self._standard_quota,
            pro_quota=self._pro_quota,
        )

    def _limit_language_choices(self, languages: Sequence[models.LanguageChoice]) -> Tuple[List[models.LanguageChoice], List[models.LanguageChoice]]:
        limited: List[models.LanguageChoice] = []
        dropped: List[models.LanguageChoice] = []
        seen = set()
        for lang in languages:
            code = (lang.code or "").lower()
            if not code or code in seen:
                continue
            seen.add(code)
            if len(limited) < self._max_group_languages:
                limited.append(models.LanguageChoice(code=code, name=lang.name))
            else:
                dropped.append(models.LanguageChoice(code=code, name=lang.name))
        return limited, dropped

    def _dedup_language_codes(self, languages: Sequence[str]) -> List[str]:
        deduped: List[str] = []
        seen = set()
        for code in languages:
            lowered = (code or "").lower()
            if not lowered or lowered in seen:
                continue
            seen.add(lowered)
            deduped.append(lowered)
        return deduped

    def _limit_language_codes(self, languages: Sequence[str], max_languages: Optional[int] = None) -> List[str]:
        limit = max_languages if max_languages is not None else self._max_group_languages
        deduped = self._dedup_language_codes(languages)
        return deduped[:limit]

    def _normalize_new_languages(self, languages: Sequence[Tuple[str, str]], existing_set: set[str]) -> List[Tuple[str, str]]:
        normalized: List[Tuple[str, str]] = []
        seen = set(existing_set)
        for code, name in languages:
            lowered = (code or "").lower()
            if not lowered or lowered in seen:
                continue
            seen.add(lowered)
            normalized.append((lowered, name))
        return normalized

    @staticmethod
    def _encode_postback_payload(payload: Dict, max_bytes: int = 280) -> str:
        """LINE postback 用。言語設定と同じ符号器を使い、切れ端は返さない。"""

        return LanguageSettingsService._encode_postback_payload(payload, max_bytes)
