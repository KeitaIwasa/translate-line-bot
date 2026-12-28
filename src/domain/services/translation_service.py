from __future__ import annotations

import logging
from datetime import datetime
from typing import Iterable, List, Sequence

try:
    from langdetect import LangDetectException, detect
except Exception:  # pragma: no cover - optional dependency fallback
    class LangDetectException(Exception):
        pass

    def detect(_text: str) -> str:
        return ""

from ...infra.runtime_warmup import ensure_language_profiles
from ..models import ContextMessage, TranslationRequest, TranslationResult
from ..ports import TranslationPort
from .han_source_language import (
    canonical_language_code,
    group_has_chinese,
    group_has_japanese,
    han_only_letters,
    is_chinese_language,
    resolve_han_chinese_source,
    same_language,
)
from .language_detection_service import LanguageDetectionService

logger = logging.getLogger(__name__)


def detect_language(text: str) -> str:
    try:
        # langdetect.detect は読み込み途中の factory を使う。先に完了を待つ。
        ensure_language_profiles()
        return detect(text)
    except LangDetectException:
        return ""
    except ModuleNotFoundError:
        return ""


class TranslationService:
    """ドメイン層の翻訳ユースケース（言語判定とターゲット除外をここで担当）。"""

    def __init__(self, translator: TranslationPort, language_detector: LanguageDetectionService | None = None) -> None:
        self._translator = translator
        self._language_detector = language_detector or LanguageDetectionService()

    def translate(
        self,
        sender_name: str,
        message_text: str,
        timestamp: datetime,
        context_messages: Iterable[ContextMessage],
        candidate_languages: Sequence[str],
        *,
        allow_same_language: bool = False,
    ) -> List[TranslationResult]:
        # 絵文字や数字だけは言語判定が暴れるので、翻訳自体をしない
        if not allow_same_language and not self._language_detector.has_translatable_text(message_text):
            logger.info("Skip translation; message has no linguistic content")
            return []

        # 混在文はどの言語でも「全文がその言語」ではないので、グループの全言語へ訳す
        mixed = not allow_same_language and self._language_detector.is_mixed_language(
            message_text,
            candidate_languages,
        )
        if allow_same_language or mixed:
            detected_lang = ""
            filtered_targets = [lang for lang in candidate_languages if lang]
            if mixed:
                logger.info(
                    "Mixed-language message; keep every group language",
                    extra={"targets": list(filtered_targets)},
                )
        else:
            detected_lang = _source_language_for_targets(message_text, candidate_languages)
            filtered_targets = [
                lang
                for lang in candidate_languages
                if lang and not same_language(lang, detected_lang)
            ]

        if not filtered_targets:
            logger.info("No target languages after filtering", extra={"detected": detected_lang})
            return []

        request = TranslationRequest(
            sender_name=sender_name,
            message_text=message_text,
            timestamp=timestamp,
            candidate_languages=list(dict.fromkeys(filtered_targets)),
            context_messages=list(context_messages),
            source_language=detected_lang,
        )
        return self._translator.translate(request)


def _source_language_for_targets(text: str, candidate_languages: Sequence[str]) -> str:
    """翻訳先から外す原文言語。漢字だけの中国語は langdetect より字体を優先する。"""

    han_source = resolve_han_chinese_source(text, candidate_languages)
    if han_source is not None:
        return han_source
    # 日本語もあるグループの漢字だけで、字体が中国語と決まらないときは翻訳先を落とさない。
    # langdetect が zh-cn / zh-tw を返しても、写真や現在のような日本語を中国語原文にしない。
    if (
        group_has_japanese(candidate_languages)
        and group_has_chinese(candidate_languages)
        and han_only_letters(text)
    ):
        return ""
    detected = detect_language(text)
    if is_chinese_language(detected):
        return canonical_language_code(detected)
    return detected
