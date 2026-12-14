"""1通に複数の言語操作や案内文が貼られているときの最終状態。

通常の1行コマンドは None を返し、既存の読み取りに任せる。
リセット語が手順の中にあるだけでは全消去しない。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .explicit_language_reset import is_explicit_language_reset, message_is_only_reset
from .language_mention import read_mention

# 手順の言語名を読むときだけ外す接続や動詞。1行コマンドの判定には使わない
_GLUE = (
    "してください",
    "を追加して",
    "を削除して",
    "を外して",
    "追加して",
    "削除して",
    "外して",
    "추가해 줘",
    "추가해줘",
    "빼 줘",
    "빼줘",
    "삭제해 줘",
    "以及",
    "添加",
    "加上",
    "增加",
    "去掉",
    "移除",
    "删除",
    "刪除",
    "设置",
    "設置",
    "一下",
    "和",
    "与",
    "跟",
    "추가",
    "삭제",
    "제거",
    "언어",
    "ภาษา",
    "เพิ่ม",
    "เอา",
    "ออก",
    "รีเซ็ต",
    "ลบ",
    "please",
    "and",
    "with",
)
# 日本語・英語の正規表現に無い、手順1行だけの全消去
_STEP_RESET = re.compile(
    r"^(?:请|請|좀)?\s*(?:"
    r"重置|重设|重設|清除|清空|全部删除|全部刪除|删除全部|刪除全部|"
    r"清除所有语言|清除所有語言|删除所有语言|刪除所有語言"
    r"|초기화|리셋|모두\s*삭제|전부\s*삭제|언어\s*초기화|언어를\s*초기화|언어\s*리셋"
    r"|รีเซ็ต|ล้างค่า|ลบทั้งหมด|รีเซ็ตภาษา|ล้างภาษา"
    r")\s*(?:吧|해\s*줘|해줘|해주세요|ください|下さい)?$",
    re.IGNORECASE,
)
_ADD_STEP = re.compile(
    r"追加|加えて|足して|添加|加上|增加|\badd\b|추가|เพิ่ม",
    re.IGNORECASE,
)
_REMOVE_STEP = re.compile(
    r"削除|外して|消して|抜いて|去掉|移除|删除|刪除|\b(?:remove|delete)\b|빼|삭제|제거|เอา.+ออก",
    re.IGNORECASE,
)
_PREAMBLE = re.compile(
    r"メンション|次を送|次の(?:とおり|通り)|コピーして|そのまま送|以下を送|送ってください|"
    r"グループ内で|mention|send the following|copy and (?:send|paste)|as follows|"
    r"请提及|請提及|并发送|並發送|发送以下|發送以下|然后发送|然後發送|"
    r"멘션|보내\s*주세요|다음과|กล่าวถึง|ส่งต่อไปนี้|ส่งดังนี้|แล้วส่ง",
    re.IGNORECASE,
)
_BOT_MENTION = re.compile(
    r"[@＠]\s*KOTORI(?:\s*[-–—]\s*AI翻訳)?|KOTORI\s*[-–—]\s*AI翻訳",
    re.IGNORECASE,
)
_NUMBER_MARK = re.compile(r"(?:^|\s)(\d{1,2})[\.\)）、]")
_LINE_PREFIX = re.compile(
    r"^(?:[-*•・]\s*)?(?:step\s*)?(?:\d{1,2}[\.\)）、:]\s*)",
    re.IGNORECASE,
)
_LATIN_NAME = re.compile(r"[A-Za-z][A-Za-z'\-]{2,}")
_NAME_NOISE = frozenset(
    {
        "the",
        "and",
        "with",
        "for",
        "please",
        "send",
        "mention",
        "following",
        "this",
        "that",
        "step",
        "steps",
        "kotori",
        "reset",
        "clear",
        "language",
        "languages",
        "group",
        "line",
        "bot",
        "add",
        "remove",
        "delete",
        "set",
        "your",
        "you",
    }
)


@dataclass(frozen=True)
class CompoundCommand:
    """apply のときだけ言語を書き換える。ask は設定を変えない。"""

    action: str  # apply | ask
    mode: str = "replace"  # replace | add | remove | add_remove
    languages: tuple[tuple[str, str], ...] = ()
    remove: tuple[str, ...] = ()
    unsupported: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Step:
    kind: str  # noise | opaque | unsafe | reset | set | add | remove | swap | unsupported
    languages: tuple[tuple[str, str], ...] = ()
    unsupported: tuple[str, ...] = ()
    text: str = ""
    swap_from: str = ""
    swap_to: str = ""


def read_compound_command(text: str) -> CompoundCommand | None:
    """貼り付けや複数行の操作なら最終状態を返す。1行の通常コマンドは None。"""

    raw = unicodedata.normalize("NFKC", (text or "").strip())
    if not raw or not _looks_compound(raw):
        return None
    steps = [_classify(_clean_line(line)) for line in _split_steps(raw)]
    commands = [step for step in steps if step.kind not in {"noise"}]
    if any(step.kind == "unsafe" for step in commands):
        return CompoundCommand(action="ask", unsupported=_unsupported_of(commands))
    if any(step.kind == "opaque" and is_explicit_language_reset(step.text) for step in commands):
        return CompoundCommand(action="ask", unsupported=_unsupported_of(commands))
    folded = _fold([step for step in commands if step.kind != "opaque"])
    if folded is not None:
        return folded
    if _looks_pasted(raw) or is_explicit_language_reset(raw):
        return CompoundCommand(action="ask", unsupported=_unsupported_of(commands))
    return None


def _looks_compound(text: str) -> bool:
    if len(_NUMBER_MARK.findall(text)) >= 2:
        return True
    if _BOT_MENTION.search(text):
        return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if _PREAMBLE.search(text) and len(lines) >= 2:
        return True
    command_lines = 0
    for line in lines:
        kind = _classify(_clean_line(line)).kind
        if kind in {"reset", "set", "add", "remove", "unsupported", "swap", "unsafe"}:
            command_lines += 1
    return command_lines >= 2


def _looks_pasted(text: str) -> bool:
    if _BOT_MENTION.search(text):
        return True
    if len(_NUMBER_MARK.findall(text)) >= 2:
        return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(_PREAMBLE.search(text) and len(lines) >= 2)


def _split_steps(text: str) -> list[str]:
    chunks: list[str] = []
    for line in text.splitlines():
        marks = list(_NUMBER_MARK.finditer(line))
        if len(marks) >= 2:
            for index, mark in enumerate(marks):
                end = marks[index + 1].start() if index + 1 < len(marks) else len(line)
                chunks.append(line[mark.end() : end])
            continue
        chunks.append(line)
    return chunks


def _clean_line(line: str) -> str:
    cleaned = _BOT_MENTION.sub(" ", line or "")
    cleaned = _LINE_PREFIX.sub("", cleaned.strip())
    return re.sub(r"\s+", " ", cleaned).strip(" \t\"'「」『』")


def _classify(line: str) -> _Step:  # pylint: disable=too-many-return-statements,too-many-branches
    if not line:
        return _Step("noise")
    if _is_preamble(line) and not _languages_in(line):
        return _Step("noise", text=line)
    if message_is_only_reset(line) or _STEP_RESET.match(_squeeze_step(line)):
        return _Step("reset", text=line)
    parsed = _read_languages(line)
    if parsed.kind == "swap_unclear":
        return _Step("unsafe", text=line)
    if parsed.kind == "languages" and parsed.mode == "swap" and parsed.swap_from and parsed.swap_to:
        return _Step(
            "swap",
            languages=parsed.languages,
            unsupported=parsed.unsupported,
            text=line,
            swap_from=parsed.swap_from,
            swap_to=parsed.swap_to,
        )
    if parsed.kind == "languages" and parsed.languages:
        reset_word = is_explicit_language_reset(line)
        removing = _REMOVE_STEP.search(line) and not _ADD_STEP.search(line) and not reset_word
        adding = _ADD_STEP.search(line) and not _REMOVE_STEP.search(line) and not reset_word
        if removing:
            kind = "remove"
        elif adding:
            kind = "add"
        else:
            kind = "set"
        return _Step(kind, languages=parsed.languages, unsupported=parsed.unsupported, text=line)
    if parsed.kind == "unsupported" and parsed.unsupported:
        return _Step("unsupported", unsupported=parsed.unsupported, text=line)
    names = _latin_names(line)
    if names:
        return _Step("unsupported", unsupported=names, text=line)
    if parsed.kind in {"settings_help", "howto", "catalog", "translate_all"}:
        return _Step("noise", text=line)
    if _is_preamble(line):
        return _Step("noise", text=line)
    return _Step("opaque", text=line)


def _is_preamble(line: str) -> bool:
    return _PREAMBLE.search(line) is not None


def _squeeze_step(line: str) -> str:
    return re.sub(r"\s+", " ", line).strip()


def _languages_in(line: str) -> bool:
    parsed = _read_languages(line)
    return parsed.kind == "languages" and bool(parsed.languages)


def _read_languages(line: str):
    parsed = read_mention(line)
    if parsed.kind in {"languages", "unsupported"}:
        return parsed
    loosened = line
    for token in _GLUE:
        loosened = loosened.replace(token, " ")
    return read_mention(loosened)


def _latin_names(line: str) -> tuple[str, ...]:
    if len(line) > 80 or _is_preamble(line):
        return ()
    names = []
    seen: set[str] = set()
    for token in _LATIN_NAME.findall(line):
        folded = token.casefold()
        if folded in _NAME_NOISE or folded in seen:
            continue
        seen.add(folded)
        names.append(token)
    if not names or len(names) > 6:
        return ()
    return tuple(names)


def _unsupported_of(steps: list[_Step]) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for step in steps:
        for name in step.unsupported:
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return tuple(names)


def _union(groups: list[tuple[tuple[str, str], ...]]) -> tuple[tuple[str, str], ...]:
    merged: list[tuple[str, str]] = []
    seen: set[str] = set()
    for group in groups:
        for code, surface in group:
            lowered = (code or "").strip().lower()
            if not lowered or lowered in seen:
                continue
            seen.add(lowered)
            merged.append((lowered, surface))
    return tuple(merged)


def _fold(  # pylint: disable=too-many-return-statements,too-many-branches,too-many-statements,too-many-locals
    steps: list[_Step],
) -> CompoundCommand | None:
    """手順は入力順に畳む。置換はそれまでの集合を捨て、後の削除は先の追加を取り消す。"""

    if not steps:
        return None
    replacing = False
    saw_edit = False
    sets: list[tuple[tuple[str, str], ...]] = []
    add_pairs: dict[str, tuple[str, str]] = {}
    remove_codes: list[str] = []
    unsupported: list[str] = []

    def _drop_from_sets(codes: set[str]) -> None:
        kept: list[tuple[tuple[str, str], ...]] = []
        for group in sets:
            kept.append(tuple(pair for pair in group if pair[0] not in codes))
        sets[:] = kept

    def _clear_patch() -> None:
        add_pairs.clear()
        remove_codes.clear()

    for step in steps:
        unsupported.extend(step.unsupported)
        if step.kind == "reset":
            replacing = True
            saw_edit = True
            sets = []
            _clear_patch()
            continue
        if step.kind == "unsupported":
            continue
        if step.kind == "set":
            # 置換は、それまでに足した言語も置き換える
            replacing = True
            saw_edit = True
            sets = [step.languages]
            _clear_patch()
            continue
        if step.kind == "add":
            saw_edit = True
            if replacing:
                sets.append(step.languages)
            else:
                for pair in step.languages:
                    code = pair[0]
                    remove_codes = [item for item in remove_codes if item != code]
                    add_pairs[code] = pair
            continue
        if step.kind == "remove":
            saw_edit = True
            codes = [code for code, _name in step.languages]
            if replacing:
                _drop_from_sets(set(codes))
            else:
                for code in codes:
                    add_pairs.pop(code, None)
                    if code not in remove_codes:
                        remove_codes.append(code)
            continue
        if step.kind == "swap":
            # 向き付きの入れ替え。両言語を残す置換にはしない
            saw_edit = True
            destination = next(
                (pair for pair in step.languages if pair[0] == step.swap_to),
                (step.swap_to, ""),
            )
            if replacing:
                _drop_from_sets({step.swap_from})
                sets.append((destination,))
            else:
                add_pairs.pop(step.swap_from, None)
                if step.swap_from not in remove_codes:
                    remove_codes.append(step.swap_from)
                remove_codes = [item for item in remove_codes if item != step.swap_to]
                add_pairs[step.swap_to] = destination

    unique_unsupported = tuple(dict.fromkeys(name for name in unsupported if name))
    if replacing:
        languages = _union(sets)
        if not languages:
            return CompoundCommand(action="ask", unsupported=unique_unsupported)
        return CompoundCommand(
            action="apply",
            mode="replace",
            languages=languages,
            unsupported=unique_unsupported,
        )
    if add_pairs and remove_codes:
        return CompoundCommand(
            action="apply",
            mode="add_remove",
            languages=tuple(add_pairs.values()),
            remove=tuple(remove_codes),
            unsupported=unique_unsupported,
        )
    if add_pairs:
        return CompoundCommand(
            action="apply",
            mode="add",
            languages=tuple(add_pairs.values()),
            unsupported=unique_unsupported,
        )
    if remove_codes:
        return CompoundCommand(
            action="apply",
            mode="remove",
            languages=tuple((code, "") for code in remove_codes),
            unsupported=unique_unsupported,
        )
    if unique_unsupported or saw_edit:
        return CompoundCommand(action="ask", unsupported=unique_unsupported)
    return None
