from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, List, Sequence

import requests

from src.domain.models import TranslationRequest, TranslationResult
from src.domain.ports import TranslationPort
from src.domain.services.translation_output_guard import (
    OutputVerdict,
    STRAY_LATIN_CHECK,
    count_non_ascii_letter_escapes,
    escaped_compact_needs_retry,
    inspect_translation,
    is_escaped_compact_json,
    token_count_is_inflated,
)
from src.infra.gemini_errors import GeminiRateLimitError
from src.infra.gemini_generation_config import build_generation_config, output_token_budget
from src.infra.provider_failure import post_gemini
from src.infra.translation_schema import TRANSLATION_SCHEMA
from src.presentation.reply_formatter import strip_spurious_boundary_cjk

logger = logging.getLogger(__name__)

# この検査だけは、厳しい再指示の2回目も同じなら訳を残す。
_SOFT_CHECKS = frozenset({STRAY_LATIN_CHECK})

UI_BATCH_SYSTEM = """
You translate short UI strings for a LINE bot subscription menu.
The user message is JSON with target_language and items[{id, text}].
Return JSON {"items":[{"id","text"}]} using the same ids, one translation each, in target_language.
Keep the meaning. Preserve numbers, dates, the plan names Free, Standard and Pro, and URLs.
Preserve line breaks inside each text. Keep one numbered or bulleted item per line.
Do not join list items into a single paragraph.
Do not add explanations or extra items.
""".strip()

UI_BATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["id", "text"],
            },
        }
    },
    "required": ["items"],
}

SYSTEM_INSTRUCTION = """
You are an interpreting engine for a multilingual LINE group.

You receive a JSON object containing:
* "source_message": the message to be translated
* "context_messages": recent messages in the same group
* "target_languages": an array of language codes to translate into

Requirements:
* Use "source_message.text" as the text to translate.
* Use "context_messages" to understand the context and who is speaking to whom.
* Preserve user names (sender_name) exactly as they are; Do NOT translate them.
* Preserve mention strings (e.g., "@John") in their original form.
* Produce natural interpretations that match each user's tone and the conversational context.
* If the source message mixes languages, write each target as one complete, natural sentence entirely in that target language. Translate every part, including words already written in the target language.
* Do not copy, quote, or directly reproduce the source_message.text in the translation output; return only the translated text for each target language.
* The source may be written in Latin letters even when that is not the language's usual script (romanized Nepali or Hindi, Thai karaoke spelling, Japanese romaji, and similar). Translate the meaning into each target language. Do not transliterate, and do not copy the source wording.
* If the source is only a name, laughter, or an emoji, keep the translation short.
* Preserve every line break in source_message.text. When the source is a numbered or bulleted list, keep one item per line in every translation. Do not merge list items into a single paragraph, and do not drop blank lines between paragraphs.
* Output only a JSON object that conforms to the specified JSON Schema.
* Do NOT include context_messages or target_languages in the output JSON.
""".strip()

# 1回目が文字体系・繰り返し・長さ・MAX_TOKENS で落ちたときの再指示。
RETRY_INSTRUCTION = """
The previous translation was unusable. Translate again and follow these extra rules:
* Use only the usual script of each target language. Do not mix in characters from other scripts.
* Do not repeat the same character, syllable, or word.
* Keep each translation close to the length of the source.
* Translate the meaning. Do not transliterate and do not copy the source.
""".strip()


def _visible_response_text(body: dict) -> str:
    """思考パートを飛ばし、翻訳本文のパートを返す。"""

    parts = body["candidates"][0]["content"]["parts"]
    visible: list[str] = []
    for part in parts:
        if not isinstance(part, dict) or part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            visible.append(text)
    if not visible:
        raise IndexError("no visible gemini text")
    for text in visible:
        stripped = text.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            return text
    return visible[-1]


def _finish_reason(body: dict) -> str:
    try:
        candidates = body["candidates"]
        reason = candidates[0].get("finishReason") if isinstance(candidates[0], dict) else ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    if not isinstance(reason, str):
        return ""
    return reason.strip().upper()


@dataclass(frozen=True)
class _ParsedGeneration:
    """1回の生成。本文は持たず、判定と訳だけを残す。"""

    finish_reason: str
    results: list[TranslationResult]
    failure: str
    output_len: int
    candidates_tokens: int = 0
    thoughts_tokens: int = 0
    visible_chars: int = 0
    ascii_escapes: int = 0
    escaped_compact: bool = False


@dataclass(frozen=True)
class _SourceMessage:
    sender_name: str
    text: str
    timestamp: datetime


@dataclass(frozen=True)
class _ContextMessage:
    sender_name: str
    text: str
    timestamp: datetime


class GeminiTranslationAdapter(TranslationPort):
    """Gemini への I/O を担当するインフラ層のアダプタ。"""

    def __init__(self, api_key: str, model: str, timeout_seconds: int = 10) -> None:
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        self._session = requests.Session()

    def translate(self, request: TranslationRequest) -> List[TranslationResult]:
        if not request.candidate_languages:
            return []

        source = _SourceMessage(
            sender_name=request.sender_name,
            text=request.message_text,
            timestamp=request.timestamp,
        )
        context = [
            _ContextMessage(sender_name=msg.sender_name, text=msg.text, timestamp=msg.timestamp)
            for msg in request.context_messages
        ]

        targets = list(request.candidate_languages)
        source_text = _truncate_with_ellipsis(source.text, 800)
        first = self._generate(
            source,
            context,
            targets,
            source_text=source_text,
            strict=False,
            token_multiplier=1,
        )
        accepted, rejected, deferred = self._split_results(
            source_text,
            first,
            source_language=request.source_language,
        )
        # \\uXXXX の1行 JSON は倍率だけでは拾えない。応答全体を1回だけやり直す。
        escape_retry = escaped_compact_needs_retry(first.escaped_compact, first.ascii_escapes)
        self._log_ascii_escapes(
            first,
            confirmed=bool(first.failure or rejected or escape_retry),
        )
        if first.failure or rejected or escape_retry:
            # 品質の落ちはここだけで1回やり直す。例外にすると外側の再試行と重なる。
            # エスケープは言語を分けず、要求した対象をすべてやり直す。
            retry_targets = targets if first.failure or escape_retry else rejected
            multiplier = 2 if first.failure == "max_tokens" else 1
            try:
                second = self._generate(
                    source,
                    context,
                    retry_targets,
                    source_text=source_text,
                    strict=True,
                    token_multiplier=multiplier,
                )
            except requests.RequestException as exc:
                # 通った言語があるのに再試行の通信失敗で全部捨てると、外側が最初からやり直す。
                # 小文字のラテン単語だけが理由の訳は、通信失敗でも残す。
                if not accepted and not deferred:
                    raise
                accepted = _with_deferred(accepted, deferred)
                _log_quality_retry_kept(
                    accepted=len(accepted),
                    retry_targets=len(retry_targets),
                    exc=exc,
                )
            else:
                accepted_retry, rejected_retry, _deferred_retry = self._split_results(
                    source_text,
                    second,
                    source_language=request.source_language,
                    keep_soft=True,
                )
                # 再試行がまたエスケープでも、ここではやり直さない。他の検査を通れば残す。
                self._log_ascii_escapes(
                    second,
                    confirmed=bool(second.failure or rejected_retry),
                )
                if escape_retry and not first.failure:
                    replaced = {item.lang.lower() for item in accepted_retry}
                    accepted = [
                        item for item in accepted if item.lang.lower() not in replaced
                    ] + accepted_retry
                else:
                    retry_codes = {lang.lower() for lang in retry_targets}
                    accepted = [
                        item for item in accepted if item.lang.lower() not in retry_codes
                    ] + accepted_retry
                # 2回目が他の検査で落ちた言語は、1回目の訳がこの検査だけなら残す。
                accepted = _with_deferred(accepted, deferred)
        ordered = self._in_target_order(targets, accepted)
        logger.info(
            "Gemini translations parsed | model=%s count=%s langs=%s",
            self._model,
            len(ordered),
            [item.lang for item in ordered],
        )
        return ordered

    def translate_ui_strings(self, texts: Sequence[str], target_language: str) -> List[str]:
        """複数のUI文言を1回のGemini呼び出しで翻訳する。

        失敗は例外のまま呼び出し元へ返す。呼び出し元がリトライし、使い切ったあとで原文に戻す。
        """

        originals = [str(text) for text in texts]
        if not originals:
            return []
        normalized = (target_language or "").strip()
        if not normalized or normalized.lower().startswith("en"):
            return originals
        return self._translate_ui_strings_once(originals, normalized)

    def _translate_ui_strings_once(self, originals: List[str], target_language: str) -> List[str]:
        items = [{"id": str(index), "text": text} for index, text in enumerate(originals)]
        payload = {
            "systemInstruction": {"parts": [{"text": UI_BATCH_SYSTEM}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": json.dumps(
                                {"target_language": target_language, "items": items},
                                ensure_ascii=False,
                            )
                        }
                    ],
                }
            ],
            "generationConfig": build_generation_config(
                self._model,
                UI_BATCH_SCHEMA,
                max_output_tokens=output_token_budget(
                    sum(len(text) for text in originals),
                    1,
                    target_languages=[target_language],
                ),
            ),
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self._model}:generateContent"
        started = time.perf_counter()
        response = post_gemini(
            self._session,
            model=self._model,
            url=url,
            params={"key": self._api_key},
            payload=payload,
            timeout=self._timeout,
        )
        logger.info(
            "Gemini UI batch | model=%s elapsed_ms=%.2f count=%s",
            self._model,
            (time.perf_counter() - started) * 1000,
            len(originals),
        )
        body = response.json()
        part_text = _visible_response_text(body)
        data = json.loads(part_text)
        translated_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(translated_items, list):
            raise ValueError("UI batch response missing items")
        by_id: dict[str, str] = {}
        for item in translated_items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            text = item.get("text")
            if item_id and isinstance(text, str) and text.strip():
                source = originals[int(item_id)] if item_id.isdigit() and int(item_id) < len(originals) else ""
                by_id[item_id] = strip_spurious_boundary_cjk(source, text.strip())
        if not by_id:
            raise ValueError("UI batch response had no translations")
        return [by_id.get(str(index), originals[index]) for index in range(len(originals))]

    def _generate(
        self,
        source_message: _SourceMessage,
        context_messages: Iterable[_ContextMessage],
        target_languages: List[str],
        *,
        source_text: str,
        strict: bool,
        token_multiplier: int,
    ) -> _ParsedGeneration:
        budget = output_token_budget(
            len(source_text),
            len(target_languages),
            multiplier=token_multiplier,
            target_languages=target_languages,
        )
        payload = self._build_payload(
            source_message,
            context_messages,
            target_languages,
            strict=strict,
            max_output_tokens=budget,
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self._model}:generateContent"
        logger.debug(
            "Gemini request prepared | model=%s targets=%s strict=%s max_output_tokens=%s",
            self._model,
            target_languages,
            strict,
            budget,
        )
        started = time.perf_counter()
        body: dict = {}
        try:
            response = post_gemini(
                self._session,
                model=self._model,
                url=url,
                params={"key": self._api_key},
                payload=payload,
                timeout=self._timeout,
            )
            parsed_body = response.json()
            if isinstance(parsed_body, dict):
                body = parsed_body
        except Exception:
            _log_gemini_call(
                model=self._model,
                elapsed_ms=(time.perf_counter() - started) * 1000,
                targets=len(target_languages),
                budget=budget,
                strict=strict,
            )
            raise
        generation = self._parse_generation(body, target_languages, source_text)
        _log_gemini_call(
            model=self._model,
            elapsed_ms=(time.perf_counter() - started) * 1000,
            targets=len(target_languages),
            budget=budget,
            strict=strict,
            generation=generation,
        )
        return generation

    def _parse_generation(
        self,
        body: dict,
        target_languages: Sequence[str],
        source_text: str,
    ) -> _ParsedGeneration:
        finish = _finish_reason(body) if isinstance(body, dict) else ""
        try:
            part_text = _visible_response_text(body)
        except (KeyError, IndexError, TypeError):
            failure = "max_tokens" if finish == "MAX_TOKENS" else "unparseable"
            self._log_rejection(
                lang="",
                verdict=OutputVerdict(failure, ""),
                source_len=len(source_text),
                output_len=0,
                finish_reason=finish,
            )
            return _ParsedGeneration(finish, [], failure, 0, **_usage_fields(body, ""))
        if finish == "MAX_TOKENS":
            # 途中で切れた JSON は、一部が正しく見えても使わない。
            self._log_rejection(
                lang="",
                verdict=OutputVerdict("max_tokens", ""),
                source_len=len(source_text),
                output_len=len(part_text),
                finish_reason=finish,
            )
            return _ParsedGeneration(
                finish,
                [],
                "max_tokens",
                len(part_text),
                **_usage_fields(body, part_text, len(part_text)),
            )
        try:
            data = json.loads(part_text)
        except json.JSONDecodeError:
            self._log_rejection(
                lang="",
                verdict=OutputVerdict("unparseable", ""),
                source_len=len(source_text),
                output_len=len(part_text),
                finish_reason=finish,
            )
            return _ParsedGeneration(
                finish,
                [],
                "unparseable",
                len(part_text),
                **_usage_fields(body, part_text, len(part_text)),
            )
        translations = data.get("translations", []) if isinstance(data, dict) else []
        if not isinstance(translations, list):
            translations = []
        allowed = {lang.lower() for lang in target_languages}
        results = [
            TranslationResult(
                lang=str(item["lang"]),
                text=strip_spurious_boundary_cjk(source_text, str(item["text"])),
            )
            for item in translations
            if isinstance(item, dict)
            and item.get("lang")
            and isinstance(item.get("text"), str)
            and item["text"].strip()
            and str(item["lang"]).lower() in allowed
        ]
        visible_chars = sum(len(item.text) for item in results)
        candidates_tokens = _candidates_token_count(body)
        thoughts_tokens = _thoughts_token_count(body)
        escapes = count_non_ascii_letter_escapes(part_text)
        escaped_compact = is_escaped_compact_json(part_text)
        failure = ""
        if token_count_is_inflated(candidates_tokens, visible_chars, max(len(results), 1)):
            # 見えている訳に対して候補トークンが多すぎる応答は、言語を分けずやり直す。
            failure = "token_inflation"
            self._log_rejection(
                lang="",
                verdict=OutputVerdict(failure, ""),
                source_len=len(source_text),
                output_len=visible_chars,
                finish_reason=finish,
                candidates_tokens=candidates_tokens,
                visible_chars=visible_chars,
            )
        return _ParsedGeneration(
            finish,
            results,
            failure,
            len(part_text),
            candidates_tokens,
            thoughts_tokens,
            visible_chars,
            escapes,
            escaped_compact,
        )

    def _split_results(
        self,
        source_text: str,
        generation: _ParsedGeneration,
        source_language: str = "",
        *,
        keep_soft: bool = False,
    ) -> tuple[list[TranslationResult], list[str], list[TranslationResult]]:
        """通った訳と、落とす言語コードと、ソフトな検査だけで残した訳を分ける。

        生成全体の失敗は全言語を落とす。
        keep_soft のときは、ソフトな検査だけが理由の訳を通ったものに入れる。
        """

        if generation.failure:
            return [], [], []
        accepted: list[TranslationResult] = []
        rejected: list[str] = []
        deferred: list[TranslationResult] = []
        for item in generation.results:
            verdict = inspect_translation(
                source_text,
                item.text,
                item.lang,
                source_language=source_language,
            )
            if verdict.ok and item.text.strip():
                accepted.append(item)
                continue
            if verdict.ok:
                verdict = OutputVerdict("empty", "")
            self._log_rejection(
                lang=item.lang,
                verdict=verdict,
                source_len=len(source_text),
                output_len=len(item.text),
                finish_reason=generation.finish_reason,
            )
            if verdict.check in _SOFT_CHECKS:
                if keep_soft and item.text.strip():
                    accepted.append(item)
                    continue
                deferred.append(item)
            rejected.append(item.lang)
        return accepted, rejected, deferred

    def _log_rejection(
        self,
        *,
        lang: str,
        verdict: OutputVerdict,
        source_len: int,
        output_len: int,
        finish_reason: str,
        candidates_tokens: int = 0,
        visible_chars: int = 0,
    ) -> None:
        # 原文も訳も出さない。言語、落ちた検査、長さ、終了理由だけ。
        logger.info(
            "Translation output rejected | lang=%s check=%s detail=%s source_len=%s output_len=%s finish_reason=%s candidates_tokens=%s visible_chars=%s",
            lang,
            verdict.check,
            verdict.detail,
            source_len,
            output_len,
            finish_reason,
            candidates_tokens,
            visible_chars,
        )

    @staticmethod
    def _log_ascii_escapes(generation: _ParsedGeneration, *, confirmed: bool) -> None:
        """\\uXXXX の件数だけを出す。confirmed は、この応答をきっかけにやり直したとき。"""

        if generation.ascii_escapes <= 0:
            return
        logger.info(
            "Translation ascii escapes | escapes=%s confirmed=%s candidates_tokens=%s visible_chars=%s",
            generation.ascii_escapes,
            int(confirmed),
            generation.candidates_tokens,
            generation.visible_chars,
        )

    @staticmethod
    def _in_target_order(
        target_languages: Sequence[str],
        results: list[TranslationResult],
    ) -> list[TranslationResult]:
        by_lang: dict[str, TranslationResult] = {}
        for item in results:
            by_lang[item.lang.lower()] = item
        return [by_lang[lang.lower()] for lang in target_languages if lang.lower() in by_lang]

    def _build_payload(
        self,
        source_message: _SourceMessage,
        context_messages: Iterable[_ContextMessage],
        target_languages: List[str],
        *,
        strict: bool = False,
        max_output_tokens: int | None = None,
    ) -> dict:
        instruction = SYSTEM_INSTRUCTION if not strict else f"{SYSTEM_INSTRUCTION}\n\n{RETRY_INSTRUCTION}"
        truncated_source_text = _truncate_with_ellipsis(source_message.text, 800)

        payload = {
            "systemInstruction": {"parts": [{"text": instruction}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "source_message": {
                                        "sender_name": source_message.sender_name,
                                        "text": truncated_source_text,
                                        "timestamp": _format_timestamp(source_message.timestamp),
                                    },
                                    "context_messages": [
                                        {
                                            "sender_name": msg.sender_name,
                                            "text": _truncate_with_ellipsis(msg.text, 250),
                                            "timestamp": _format_timestamp(msg.timestamp),
                                        }
                                        for msg in context_messages
                                    ],
                                    "target_languages": target_languages,
                                },
                                ensure_ascii=False,
                            )
                        }
                    ],
                }
            ],
            "generationConfig": build_generation_config(
                self._model,
                TRANSLATION_SCHEMA,
                max_output_tokens=max_output_tokens,
                temperature=0 if strict else None,
            ),
        }
        return payload


def _log_gemini_call(
    *,
    model: str,
    elapsed_ms: float,
    targets: int,
    budget: int,
    strict: bool,
    generation: _ParsedGeneration | None = None,
) -> None:
    # 件数だけ。本文も生の JSON も出さない。閾値の調整に使う。
    candidates = generation.candidates_tokens if generation is not None else 0
    thoughts = generation.thoughts_tokens if generation is not None else 0
    visible = generation.visible_chars if generation is not None else 0
    escaped = int(generation.escaped_compact) if generation is not None else 0
    logger.info(
        "Gemini call | model=%s elapsed_ms=%.2f targets=%s max_output_tokens=%s strict=%s candidates_tokens=%s thoughts_tokens=%s visible_chars=%s escaped_compact=%s",
        model,
        elapsed_ms,
        targets,
        budget,
        strict,
        candidates,
        thoughts,
        visible,
        escaped,
    )


def _with_deferred(
    accepted: list[TranslationResult],
    deferred: list[TranslationResult],
) -> list[TranslationResult]:
    """2回目で埋まらなかった言語は、ソフトな検査だけの1回目の訳で埋める。"""

    present = {item.lang.lower() for item in accepted}
    return accepted + [item for item in deferred if item.lang.lower() not in present]


def _log_quality_retry_kept(*, accepted: int, retry_targets: int, exc: BaseException) -> None:
    """通った訳を残して品質の再試行だけ諦める。本文も例外メッセージも出さない。"""

    status = getattr(exc, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int):
        status = 0
    logger.info(
        "Translation quality retry failed | accepted=%s retry_targets=%s error=%s status=%s",
        accepted,
        retry_targets,
        type(exc).__name__,
        status,
    )


def _usage_fields(body: dict, part_text: str, visible_chars: int = 0) -> dict:
    return {
        "candidates_tokens": _candidates_token_count(body),
        "thoughts_tokens": _thoughts_token_count(body),
        "visible_chars": visible_chars,
        "ascii_escapes": count_non_ascii_letter_escapes(part_text),
        "escaped_compact": is_escaped_compact_json(part_text),
    }


def _candidates_token_count(body: dict) -> int:
    """usageMetadata.candidatesTokenCount。思考トークンは足さない。"""

    return _usage_count(body, "candidatesTokenCount")


def _thoughts_token_count(body: dict) -> int:
    return _usage_count(body, "thoughtsTokenCount")


def _usage_count(body: dict, key: str) -> int:
    if not isinstance(body, dict):
        return 0
    usage = body.get("usageMetadata")
    if not isinstance(usage, dict):
        return 0
    raw = usage.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _truncate_with_ellipsis(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    # オーバー分を省き、末尾に省略記号を付与して上限を守る
    return text[: max(limit - 3, 0)] + "..."


def _format_timestamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")
