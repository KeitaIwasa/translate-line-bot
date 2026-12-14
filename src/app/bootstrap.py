from __future__ import annotations

import logging
from pathlib import Path

from ..config import get_settings
from ..domain.services.translation_service import TranslationService
from ..domain.services.interface_translation_service import InterfaceTranslationService
from ..domain.services.language_detection_service import LanguageDetectionService
from ..infra.gemini_translation import GeminiTranslationAdapter
from ..infra.lazy import Lazy
from ..infra.line_api import LineApiAdapter
from ..infra.neon_client import get_client
from ..infra.neon_repositories import NeonMessageRepository
from ..domain.services.quota_service import QuotaService
from ..domain.services.private_chat_support_service import (
    PrivateChatSupportConfig,
    PrivateChatSupportService,
)
from ..domain.services.language_settings_service import LanguageSettingsService
from ..domain.services.translation_flow_service import TranslationFlowService
from .dispatcher import Dispatcher
from .handlers.follow_handler import FollowHandler
from .handlers.join_handler import JoinHandler
from .handlers.leave_handler import LeaveHandler
from .handlers.member_joined_handler import MemberJoinedHandler
from .handlers.member_left_handler import MemberLeftHandler
from .handlers.message_handler import MessageHandler
from .handlers.postback_handler import PostbackHandler


def build_dispatcher() -> Dispatcher:
    settings = get_settings()

    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, force=True)

    line_client = LineApiAdapter(settings.line_channel_access_token)
    translation_adapter = GeminiTranslationAdapter(
        api_key=settings.gemini_api_key,
        model=settings.gemini_model,
        timeout_seconds=settings.gemini_timeout_seconds,
    )
    translation_service = TranslationService(translation_adapter)
    interface_translation = InterfaceTranslationService(translation_adapter)
    language_detector = LanguageDetectionService()
    # Jev と OpenAI はコマンド・メンション・個人チャットまで読まない
    typesafe_api_key_provider = Lazy(lambda: _typesafe_api_key_provider(settings))
    language_pref_service = Lazy(lambda: _language_pref_service(settings, typesafe_api_key_provider))
    command_router = Lazy(lambda: _command_router(settings, typesafe_api_key_provider))
    support_prompt_path = str(Path(__file__).resolve().parent / "prompts" / "kotori_support_prompt.txt")
    db_client = get_client(settings.neon_database_url)
    repo = NeonMessageRepository(
        db_client,
        max_group_languages=settings.max_group_languages,
        message_encryption_key=settings.message_encryption_key,
    )
    quota_service = QuotaService(repo)
    lang_settings_service = LanguageSettingsService(
        repo,
        language_pref_service,
        interface_translation,
        settings.max_group_languages,
        bot_mention_name=settings.bot_mention_name,
    )
    translation_flow_service = TranslationFlowService(
        repo,
        translation_service,
        interface_translation,
        quota_service,
        max_context_messages=settings.max_context_messages,
        translation_retry=settings.translation_retry,
    )
    private_chat_support_service = Lazy(
        lambda: _private_chat_support(settings, repo, support_prompt_path)
    )
    # サブスク関連の共通サービス
    from ..domain.services.subscription_service import SubscriptionService

    subscription_service = SubscriptionService(
        repo,
        stripe_secret_key=settings.stripe_secret_key,
        stripe_price_monthly_id=settings.stripe_price_monthly_id,
        subscription_frontend_base_url=settings.subscription_frontend_base_url,
        checkout_api_base_url=settings.checkout_api_base_url,
        subscription_token_secret=settings.subscription_token_secret,
    )

    message_handler = MessageHandler(
        line_client=line_client,
        translation_service=translation_service,
        language_pref_service=language_pref_service,
        command_router=command_router,
        repo=repo,
        max_context_messages=settings.max_context_messages,
        max_group_languages=settings.max_group_languages,
        translation_retry=settings.translation_retry,
        bot_mention_name=settings.bot_mention_name,
        interface_translation=interface_translation,
        language_detector=language_detector,
        stripe_secret_key=settings.stripe_secret_key,
        stripe_price_monthly_id=settings.stripe_price_monthly_id,
        free_quota_per_month=settings.free_quota_per_month,
        standard_quota_per_month=settings.standard_quota_per_month,
        pro_quota_per_month=settings.pro_quota_per_month,
        subscription_frontend_base_url=settings.subscription_frontend_base_url,
        checkout_api_base_url=settings.checkout_api_base_url,
        subscription_service=subscription_service,
        quota_service=quota_service,
        translation_flow_service=translation_flow_service,
        language_settings_service=lang_settings_service,
        private_chat_support_service=private_chat_support_service,
    )
    postback_handler = PostbackHandler(
        line_client,
        repo,
        max_group_languages=settings.max_group_languages,
        interface_translation=interface_translation,
        subscription_service=subscription_service,
        language_settings_service=lang_settings_service,
        bot_mention_name=settings.bot_mention_name,
    )
    join_handler = JoinHandler(
        line_client,
        repo,
        language_page_url=subscription_service.create_language_settings_url,
    )
    leave_handler = LeaveHandler(subscription_service, repo)
    member_joined_handler = MemberJoinedHandler(line_client, repo)
    member_left_handler = MemberLeftHandler(
        line_client,
        repo,
        subscription_service,
        interface_translation=interface_translation,
    )
    follow_handler = FollowHandler(line_client)

    handlers = {
        "message": message_handler,
        "postback": postback_handler,
        "join": join_handler,
        "leave": leave_handler,
        "memberJoined": member_joined_handler,
        "memberLeft": member_left_handler,
        "follow": follow_handler,
    }
    return Dispatcher(handlers)


def _typesafe_api_key_provider(settings):
    from ..infra.jev_command_router import TypesafeApiKeyProvider

    return TypesafeApiKeyProvider(
        api_key=settings.typesafe_api_key,
        ssm_parameter_name=settings.typesafe_api_key_ssm_parameter,
    )


def _language_pref_service(settings, api_key_provider: Lazy):
    from ..infra.language_pref_client import LanguagePreferenceAdapter

    return LanguagePreferenceAdapter(
        api_key=settings.gemini_api_key,
        model=settings.gemini_model,
        timeout_seconds=settings.gemini_timeout_seconds,
        jev_api_key_provider=api_key_provider.load(),
        jev_model=settings.jev_model,
        jev_timeout_seconds=settings.jev_timeout_seconds,
        jev_min_confidence=settings.jev_min_confidence,
    )


def _command_router(settings, api_key_provider: Lazy):
    from ..infra.gemini_mention_followup import GeminiMentionFollowUp
    from ..infra.jev_command_router import JevFirstPassCommandRouter
    from ..infra.jev_language_followup import JevLanguageMentionFollowUp

    prompt_path = str(Path(__file__).resolve().parent / "prompts" / "kotori_support_prompt.txt")
    gemini = GeminiMentionFollowUp(
        api_key=settings.gemini_api_key,
        model=settings.command_model or settings.gemini_model,
        timeout_seconds=settings.gemini_timeout_seconds,
        support_prompt_path=prompt_path,
    )
    # 言語の読み取りは Jev。失敗時だけ Gemini。使い方の回答は Gemini のまま
    follow_up = JevLanguageMentionFollowUp(
        gemini=gemini,
        api_key_provider=api_key_provider.load(),
        model=settings.jev_model,
        timeout_seconds=settings.jev_timeout_seconds,
        min_confidence=settings.jev_min_confidence,
    )
    return JevFirstPassCommandRouter(
        follow_up=follow_up,
        api_key_provider=api_key_provider.load(),
        model=settings.jev_model,
        timeout_seconds=settings.jev_timeout_seconds,
        min_confidence=settings.jev_min_confidence,
    )


def _private_chat_support(settings, repo, prompt_path: str):
    from ..infra.openai_support_agent import OpenAISupportAgent

    responder = OpenAISupportAgent(
        api_key=settings.openai_api_key,
        support_model=settings.openai_support_model,
        guardrail_model=settings.openai_guardrail_model,
        prompt_path=prompt_path,
    )
    return PrivateChatSupportService(
        repo=repo,
        responder=responder,
        config=PrivateChatSupportConfig(history_limit=settings.private_chat_history_limit),
    )
