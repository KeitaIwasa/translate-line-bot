"""言語の全消去・置換・削除は、グループの確認ボタンが押されるまで保存しない。

postback には確認 ID と期限を載せる。期限切れと、同じ ID の再タップは何も変えない。
案内文の原文は英語。ja / zh / ko / th は固定訳。それ以外の指示言語は英語原文を翻訳する。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from dataclasses import dataclass

from ...presentation.guidance_cards import destructive_confirm_card
from ...presentation.rich_message import (
    FLEX_BUTTON_LABEL_LIMIT,
    PLAIN_TEXT_LIMIT,
    TEXT_COMPONENT_LIMIT,
    GuidanceMessage,
    utf16_len,
)
from .language_mention import (
    _detect_reply_family,
    language_label,
    selection_prompt,
    settings_anytime_sentence,
    setup_confirmation,
)
from .language_settings_service import LanguageSettingsService
from .language_update import LanguageUpdate

logger = logging.getLogger(__name__)

# 放置した確認ボタンは、この秒数を過ぎたら無効
CONFIRM_TTL_SECONDS = 30 * 60
_KIND = "language_destructive"
_FIXED_FAMILIES = frozenset({"en", "ja", "zh", "ko", "th"})
_TRANSLATION_DELIMITER = "\n---\n"


@dataclass(frozen=True)
class DestructiveSpec:
    """確認ボタンに載せる操作。codes だけを残し、表示名は実行時に組み立てる。"""

    op: str  # reset | set | rm | ap
    languages: tuple[str, ...] = ()
    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()
    enable: bool | None = None
    family: str = "en"
    limit: int | None = None


def current_unix_time() -> int:
    return int(time.time())


def confirmation_family(text: str, instruction_lang: str = "") -> str:
    """確認文の言語。かな・漢字・ハングル・タイ文字は固定訳。それ以外は指示言語を残す。"""

    detected = _detect_reply_family(text or "")
    if detected in {"ja", "zh", "ko", "th"}:
        return detected
    code = _language_code(instruction_lang)
    if code in {"ja", "zh", "ko", "th"}:
        # ラテン文字の依頼は英語のまま。指示言語が日本語でも「reset」は英語
        return "en" if detected == "en" else code
    if code and code != "en":
        return code
    if detected == "en":
        return "en"
    return "en"


def is_destructive_language_update(update: LanguageUpdate) -> bool:
    """今の言語を消す操作か。追加だけは破壊的にしない。"""

    if update.action == "reset":
        return True
    if update.action != "save":
        return False
    return bool(update.removed)


def spec_from_update(
    update: LanguageUpdate,
    *,
    family: str,
    limit: int | None = None,
) -> DestructiveSpec | None:
    if not is_destructive_language_update(update):
        return None
    resolved = confirmation_family("", family)
    # 削除後も上限を超えるときだけ、確定後に残す言語を聞く
    over_limit = update.page_error == "too_many" and isinstance(limit, int) and limit >= 1
    ask_limit = limit if over_limit else None
    if update.action == "reset":
        return DestructiveSpec(op="reset", enable=False, family=resolved)
    removed = tuple(code for code in update.removed if code)
    if update.write == "remove":
        return DestructiveSpec(
            op="rm",
            remove=removed,
            enable=update.enable_translation,
            family=resolved,
            limit=ask_limit,
        )
    if update.write == "apply":
        added = tuple(code for code, _name in update.added if code)
        return DestructiveSpec(
            op="ap",
            add=added,
            remove=removed,
            enable=update.enable_translation,
            family=resolved,
            limit=ask_limit,
        )
    if update.write == "replace":
        languages = tuple(code for code, _name in update.languages if code)
        return DestructiveSpec(
            op="set",
            languages=languages,
            remove=removed,
            enable=update.enable_translation,
            family=resolved,
            limit=ask_limit,
        )
    return None


def confirmation_message(update: LanguageUpdate, *, family: str) -> tuple[str, str]:
    """(本文, 見出し)。何が消えて何が残るかを、依頼者の言語で書く。"""

    resolved = _fixed_family(family)
    if update.action == "reset":
        return _RESET_BODY[resolved], _TITLE[resolved]
    removed = _labels(update.removed, resolved)
    if update.write == "remove":
        body = _REMOVE_BODY[resolved].format(names=_join(removed, resolved))
        return body, _TITLE[resolved]
    if update.write == "apply":
        added = _labels([code for code, _name in update.added], resolved)
        body = _APPLY_BODY[resolved].format(
            added=_join(added, resolved),
            removed=_join(removed, resolved),
        )
        return body, _TITLE[resolved]
    names = _labels([code for code, _name in update.languages], resolved)
    body = _SET_BODY[resolved].format(
        names=_join(names, resolved),
        removed=_join(removed, resolved),
    )
    return body, _TITLE[resolved]


def button_labels(family: str) -> tuple[str, str]:
    """固定訳のラベル。翻訳前の英語原文もここから取る。"""

    resolved = _fixed_family(family)
    return _CONFIRM[resolved], _CANCEL[resolved]


def issue_confirmation_id(repo, group_id: str) -> str:
    """確認 ID。DB で確定するリポジトリは DB の世代だけを返す。失敗時は空。"""

    if _db_confirmation_store(repo):
        # プロセス内 ID は確定側から見えない。残っていると次のキャンセルを拒む
        _clear_memory_claim(repo)
        return _recorded_confirmation_id(repo, group_id)
    issued = secrets.token_hex(8)
    setattr(repo, "_destructive_issued", issued)
    setattr(repo, "_destructive_used", False)
    return issued


def confirmation_unavailable_text(family: str) -> str:
    """確認を記録できなかったとき。固定訳が無ければ英語原文。"""

    return _UNAVAILABLE[_fixed_family(family)]


def commit_confirmed_change(repo, group_id: str, issued_id: str, spec: DestructiveSpec) -> str:
    """確認の消費と保存をまとめて行う。保存に失敗したら確認は未使用のまま戻る。"""

    applier = getattr(repo, "try_apply_destructive_change", None)
    if callable(applier):
        result = applier(
            group_id,
            issued_id,
            op=spec.op,
            languages=[(code, "") for code in spec.languages],
            add=[(code, "") for code in spec.add],
            remove=list(spec.remove),
            enable=spec.enable,
        )
        status = getattr(result, "status", None)
        if status in {"applied", "duplicate", "stale"}:
            return status
        return "applied" if result else "duplicate"
    status = consume_confirmation(repo, group_id, issued_id)
    if status != "applied":
        return status
    try:
        apply_spec(repo, group_id, spec)
    except Exception:  # pylint: disable=broad-except
        _release_memory_claim(repo, issued_id)
        raise
    return "applied"


def _db_confirmation_store(repo) -> bool:
    """確定が DB のトランザクションなら、発行もキャンセルも同じ DB を使う。"""

    return callable(getattr(repo, "try_apply_destructive_change", None))


def _recorded_confirmation_id(repo, group_id: str) -> str:
    recorder = getattr(repo, "record_language_prompt", None)
    if not callable(recorder):
        return ""
    try:
        stamp = recorder(group_id)
    except Exception:  # pylint: disable=broad-except
        logger.debug("Failed to record destructive confirmation", exc_info=True)
        return ""
    if isinstance(stamp, str) and stamp:
        return stamp
    return ""


def _clear_memory_claim(repo) -> None:
    if hasattr(repo, "_destructive_issued"):
        delattr(repo, "_destructive_issued")
    if hasattr(repo, "_destructive_used"):
        delattr(repo, "_destructive_used")


def _release_memory_claim(repo, issued_id: str) -> None:
    """プロセス内 ID の消費を戻す。DB の確認はトランザクションのロールバックに任せる。"""

    if getattr(repo, "_destructive_issued", None) != issued_id:
        return
    setattr(repo, "_destructive_used", False)


def consume_confirmation(repo, group_id: str, issued_id: str) -> str:
    """applied / duplicate / stale。applied のときだけ続けて保存する。"""

    # DB で確定するリポジトリは、プロセス内 ID と比べない
    issued = None if _db_confirmation_store(repo) else getattr(repo, "_destructive_issued", None)
    if issued:
        status = "applied"
        if issued != issued_id:
            status = "stale"
        elif getattr(repo, "_destructive_used", False):
            status = "duplicate"
        else:
            setattr(repo, "_destructive_used", True)
        return status
    canceller = getattr(repo, "try_cancel_language_prompt", None)
    if not callable(canceller):
        return "stale"
    try:
        result = canceller(group_id, issued_at=issued_id)
    except TypeError:
        result = canceller(group_id)
    status = getattr(result, "status", None)
    if status in {"applied", "duplicate", "stale"}:
        return status
    if result:
        return "applied"
    return "duplicate"


def build_postback(
    spec: DestructiveSpec,
    *,
    group_id: str,
    issued_id: str,
    action: str,
    exp: int,
) -> str:
    payload = {
        "kind": _KIND,
        "action": action,
        "id": issued_id,
        "exp": int(exp),
        "g": _group_hash(group_id),
        "op": spec.op,
        "fam": spec.family,
    }
    if spec.op == "set":
        payload["langs"] = list(spec.languages)
    elif spec.op == "rm":
        payload["rm"] = list(spec.remove)
    elif spec.op == "ap":
        payload["add"] = list(spec.add)
        payload["rm"] = list(spec.remove)
    if spec.enable is True:
        payload["en"] = 1
    elif spec.enable is False:
        payload["en"] = 0
    if spec.limit:
        payload["lim"] = spec.limit
    return LanguageSettingsService._encode_postback_payload(payload)


def parse_postback(  # pylint: disable=too-many-return-statements
    payload: dict,
    *,
    group_id: str,
    now: int | None = None,
) -> tuple[str, DestructiveSpec | None]:
    """ok / cancel / expired / stale / invalid。ok と cancel だけ spec を返す。"""

    if not isinstance(payload, dict) or payload.get("kind") != _KIND:
        return "invalid", None
    if _group_hash(group_id) != str(payload.get("g") or ""):
        return "stale", None
    action = str(payload.get("action") or "")
    if action not in {"ok", "cancel"}:
        return "invalid", None
    try:
        exp = int(payload.get("exp"))
    except (TypeError, ValueError):
        return "invalid", None
    if (current_unix_time() if now is None else int(now)) > exp:
        return "expired", None
    issued = str(payload.get("id") or "")
    if not issued:
        return "invalid", None
    spec = _spec_from_payload(payload)
    if spec is None:
        return "invalid", None
    return action, spec


def confirmation_card(
    update: LanguageUpdate,
    *,
    family: str,
    confirm_data: str,
    cancel_data: str,
    translate=None,
) -> GuidanceMessage:
    body, title = confirmation_message(update, family=family)
    confirm_label, cancel_label = button_labels(family)
    title, body, confirm_label, cancel_label = localize_confirmation_copy(
        title,
        body,
        confirm_label,
        cancel_label,
        language=confirmation_family("", family),
        translate=translate,
    )
    return destructive_confirm_card(
        body,
        title=title,
        confirm_label=confirm_label,
        cancel_label=cancel_label,
        confirm_data=confirm_data,
        cancel_data=cancel_data,
    )


def localize_confirmation_copy(  # pylint: disable=too-many-arguments
    title: str,
    body: str,
    confirm_label: str,
    cancel_label: str,
    *,
    language: str,
    translate=None,
) -> tuple[str, str, str, str]:
    """固定訳の無い言語だけ英語原文を訳す。失敗や長すぎるボタンは英語に戻す。"""

    if language in _FIXED_FAMILIES or not callable(translate):
        return title, body, confirm_label, cancel_label
    pieces = _translate_pieces([title, body, confirm_label, cancel_label], language, translate)
    if pieces is None:
        return title, body, confirm_label, cancel_label
    translated_title, translated_body, translated_confirm, translated_cancel = pieces
    title_too_long = utf16_len(translated_title) > TEXT_COMPONENT_LIMIT
    body_too_long = utf16_len(translated_body) > TEXT_COMPONENT_LIMIT
    if title_too_long or body_too_long:
        return title, body, confirm_label, cancel_label
    if utf16_len(translated_confirm) > FLEX_BUTTON_LABEL_LIMIT:
        translated_confirm = confirm_label
    if utf16_len(translated_cancel) > FLEX_BUTTON_LABEL_LIMIT:
        translated_cancel = cancel_label
    return translated_title, translated_body, translated_confirm, translated_cancel


def localize_notice(text: str, language: str, translate=None) -> str:
    """キャンセルとリセット完了。固定訳が無ければ英語原文を訳し、失敗時は英語のまま。"""

    if language in _FIXED_FAMILIES or not callable(translate) or not (text or "").strip():
        return text
    pieces = _translate_pieces([text], language, translate)
    if pieces is None:
        return text
    translated = pieces[0]
    if utf16_len(translated) > PLAIN_TEXT_LIMIT:
        return text
    return translated


def apply_spec(repo, group_id: str, spec: DestructiveSpec) -> None:
    """確認済みの操作を保存する。追加だけの経路はここを通らない。"""

    if spec.op == "reset":
        repo.reset_group_language_settings(group_id)
        _set_enabled(repo, group_id, False)
        return
    if spec.op == "set":
        repo.replace_group_languages(group_id, [(code, "") for code in spec.languages])
    elif spec.op == "rm":
        repo.remove_group_languages(group_id, list(spec.remove))
    elif spec.op == "ap":
        repo.apply_language_changes(
            group_id,
            [(code, "") for code in spec.add],
            list(spec.remove),
        )
    else:
        raise ValueError(f"unknown destructive op: {spec.op}")
    if spec.enable is False:
        _set_enabled(repo, group_id, False)
    elif spec.enable is True:
        # 上限停止と課金停止の理由は消さない。理由を残せない実装はフラグを触らない
        _set_enabled(repo, group_id, True, keep_pause=True)


def result_text(
    repo,
    group_id: str,
    spec: DestructiveSpec,
    *,
    url: str = "",
    translate=None,
) -> str:
    if spec.op == "reset":
        language = confirmation_family("", spec.family)
        fixed = _fixed_family(language)
        body = localize_notice(_RESET_DONE[fixed], language, translate)
        sentence = settings_anytime_sentence(fixed)
        if language not in _FIXED_FAMILIES:
            sentence = localize_notice(sentence, language, translate)
        link = f"{sentence}\n{url}" if url else ""
        return f"{body}\n\n{link}" if link else body
    try:
        codes = list(repo.fetch_group_languages(group_id) or [])
    except Exception:  # pylint: disable=broad-except
        logger.debug("Failed to read languages after confirmation", exc_info=True)
        codes = list(spec.languages)
    if spec.limit and len([code for code in codes if code]) > spec.limit:
        language = confirmation_family("", spec.family)
        labels = [language_label(code, _fixed_family(language)) for code in codes if code]
        prompt = selection_prompt(labels, family=_fixed_family(language), limit=spec.limit)
        return localize_notice(prompt, language, translate)
    pairs = [(code, "") for code in codes if code]
    language = confirmation_family("", spec.family)
    return setup_confirmation(pairs, url=url, translate=translate, lang=language)


def cancel_text(family: str) -> str:
    return _CANCELLED[_fixed_family(family)]


def _fixed_family(family: str) -> str:
    resolved = confirmation_family("", family)
    return resolved if resolved in _FIXED_FAMILIES else "en"


def _language_code(instruction_lang: str) -> str:
    code = (instruction_lang or "").strip().lower().replace("_", "-")
    if not code:
        return ""
    return code.split("-", 1)[0]


def _translate_pieces(pieces: list[str], language: str, translate) -> tuple[str, ...] | None:
    joined = _TRANSLATION_DELIMITER.join(pieces)
    try:
        results = translate(joined, [language]) or []
    except Exception:  # pylint: disable=broad-except
        logger.debug("Failed to translate confirmation copy", exc_info=True)
        return None
    text = ""
    for item in results:
        lang = _language_code(str(getattr(item, "lang", "") or ""))
        if lang != _language_code(language):
            continue
        text = str(getattr(item, "text", "") or "").strip()
        if text:
            break
    if not text or text == joined.strip():
        return None
    parts = [part.strip() for part in text.split(_TRANSLATION_DELIMITER)]
    if len(parts) != len(pieces) or any(not part for part in parts):
        return None
    return tuple(parts)


def _spec_from_payload(payload: dict) -> DestructiveSpec | None:
    op = str(payload.get("op") or "")
    family = confirmation_family("", str(payload.get("fam") or "en"))
    enable = _enable_flag(payload.get("en"))
    limit = payload.get("lim")
    ask_limit = limit if isinstance(limit, int) and limit >= 1 else None
    if op == "reset":
        return DestructiveSpec(op="reset", enable=False, family=family)
    if op == "set":
        return DestructiveSpec(
            op="set",
            languages=_codes(payload.get("langs")),
            enable=enable,
            family=family,
            limit=ask_limit,
        )
    if op == "rm":
        return DestructiveSpec(
            op="rm",
            remove=_codes(payload.get("rm")),
            enable=enable,
            family=family,
            limit=ask_limit,
        )
    if op == "ap":
        return DestructiveSpec(
            op="ap",
            add=_codes(payload.get("add")),
            remove=_codes(payload.get("rm")),
            enable=enable,
            family=family,
            limit=ask_limit,
        )
    return None


def _enable_flag(value) -> bool | None:
    if value in (1, "1"):
        return True
    if value in (0, "0"):
        return False
    return None


def _codes(value) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    codes = []
    seen = set()
    for item in value:
        code = str(item or "").strip().lower()
        if not code or code in seen:
            continue
        seen.add(code)
        codes.append(code)
    return tuple(codes)


def _group_hash(group_id: str) -> str:
    return hashlib.sha256((group_id or "").encode("utf-8")).hexdigest()[:8]


def _labels(codes, family: str) -> list[str]:
    return [language_label(code, family) for code in codes if code]


def _join(names: list[str], family: str) -> str:
    items = [name for name in names if name]
    if family == "ja":
        return "・".join(items)
    if family == "zh":
        return "、".join(items)
    if family in {"ko", "th"}:
        return ", ".join(items)
    if len(items) <= 1:
        return items[0] if items else ""
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + ", and " + items[-1]


def _set_enabled(repo, group_id: str, enabled: bool, *, keep_pause: bool = False) -> None:
    try:
        repo.set_translation_enabled(group_id, enabled, keep_pause_reason=True)
    except TypeError:
        if keep_pause and enabled:
            return
        repo.set_translation_enabled(group_id, enabled)


_TITLE = {
    "en": "Confirm language change",
    "ja": "言語設定の確認",
    "zh": "确认语言设置",
    "ko": "언어 설정 확인",
    "th": "ยืนยันการตั้งค่าภาษา",
}
_RESET_BODY = {
    "en": "This will clear every translation language and turn translation off.",
    "ja": "翻訳言語をすべて消して、翻訳を止めます。",
    "zh": "将清除全部翻译语言，并停止翻译。",
    "ko": "번역 언어를 모두 지우고 번역을 멈춥니다.",
    "th": "จะลบภาษาแปลทั้งหมด และหยุดการแปล",
}
_SET_BODY = {
    "en": "This will set the translation languages to {names}. These will be removed: {removed}.",
    "ja": "翻訳言語を{names}にします。消す言語: {removed}。",
    "zh": "翻译语言将改为{names}。会移除：{removed}。",
    "ko": "번역 언어를 {names}(으)로 바꿉니다. 빼는 언어: {removed}.",
    "th": "จะตั้งภาษาแปลเป็น {names} ภาษาที่จะเอาออก: {removed}",
}
_REMOVE_BODY = {
    "en": "This will remove {names}.",
    "ja": "{names}を外します。",
    "zh": "将移除{names}。",
    "ko": "{names}를 뺍니다.",
    "th": "จะเอา {names} ออก",
}
_APPLY_BODY = {
    "en": "This will add {added} and remove {removed}.",
    "ja": "{added}を足して、{removed}を外します。",
    "zh": "将添加{added}，并移除{removed}。",
    "ko": "{added}를 더하고 {removed}를 뺍니다.",
    "th": "จะเพิ่ม {added} และเอา {removed} ออก",
}
_CONFIRM = {
    "en": "Confirm",
    "ja": "確定",
    "zh": "确定",
    "ko": "확인",
    "th": "ยืนยัน",
}
_CANCEL = {
    "en": "Cancel",
    "ja": "キャンセル",
    "zh": "取消",
    "ko": "취소",
    "th": "ยกเลิก",
}
_RESET_DONE = {
    "en": (
        "Your language settings have been reset. "
        "Please tell us all the languages you would like to translate."
    ),
    "ja": "言語設定をリセットしたよ。翻訳したい言語を教えてね。",
    "zh": "已重置语言设置。请告诉我你想翻译的语言。",
    "ko": "언어 설정을 초기화했어. 번역하고 싶은 언어를 알려 줘.",
    "th": "รีเซ็ตการตั้งค่าภาษาแล้ว บอกภาษาที่อยากให้แปล",
}
_UNAVAILABLE = {
    "en": "I couldn't save that confirmation. Please send it again.",
    "ja": "確認を保存できなかったよ。もう一度送ってね。",
    "zh": "这次确认没能保存。请再发一次。",
    "ko": "확인을 저장하지 못했어. 다시 보내 줘.",
    "th": "บันทึกการยืนยันไม่สำเร็จ ส่งอีกครั้งนะ",
}
_CANCELLED = {
    "en": "Cancelled. Language settings were not changed.",
    "ja": "キャンセルしたよ。言語設定は変えていないよ。",
    "zh": "已取消。语言设置没有改。",
    "ko": "취소했어. 언어 설정은 바꾸지 않았어.",
    "th": "ยกเลิกแล้ว ยังไม่ได้เปลี่ยนการตั้งค่าภาษา",
}
