"""1通に複数の言語操作や案内文が貼られているときの最終状態。

通常の1行コマンドは None を返し、既存の読み取りに任せる。
リセット語が手順の中にあるだけでは全消去しない。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .explicit_language_reset import is_explicit_language_reset, message_is_only_reset
from .language_mention import EXPLICIT_REPLACE_PATTERN, read_mention

def _nfkc(value: str) -> str:
    """入力側の NFKC と、パターン側のタイ文字（นำ など）を揃える。"""

    return unicodedata.normalize("NFKC", value)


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
    "ยกเลิก",
    "เอา",
    "ออก",
    "นำ",
    "รีเซ็ต",
    "ลบ",
    "please",
    "and",
    "with",
)
_GLUE = tuple(_nfkc(token) for token in _GLUE)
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
# 削除の動詞。_GLUE が先に外す語も、ここにあるものだけを削除にする。
_REMOVE_STEP = re.compile(
    _nfkc(
        r"削除|外して|消して|抜いて|去掉|移除|删除|刪除|"
        r"\b(?:remove|delete)\b|빼|삭제|제거|"
        r"ลบ|ยกเลิก|เอา.+?ออก|นำ.+?ออก"
    ),
    re.IGNORECASE,
)
# 置換の印ではないが、手順では「その言語に設定する」意味の語。
_SET_OPERATION = re.compile(r"设置|設置")
# 役割が決まらないまま _GLUE が外す操作語。接続詞や言語という名詞は含めない。
_GLUE_VERBS = (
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
    "添加",
    "加上",
    "增加",
    "去掉",
    "移除",
    "删除",
    "刪除",
    "设置",
    "設置",
    "추가",
    "삭제",
    "제거",
    "เพิ่ม",
    "ยกเลิก",
    "เอา",
    "ออก",
    "นำ",
    "รีเซ็ต",
    "ลบ",
)
_GLUE_VERBS = tuple(_nfkc(token) for token in _GLUE_VERBS)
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
_SWAP_STEP = re.compile(
    r"置き換え|入れ替え|変更し|変えて|かえて|换成|換成|改成|替换成|替換成|"
    r"바꿔|바꾸|변경|교체|대체|\breplace\b|\bchange\b",
    re.IGNORECASE,
)
# 手順1行の中の役割。全体の置換になるのは、置換の動詞がある行と番号付きの行だけ。
# 動詞も番号も無い言語名は、改行された一覧として1つにまとめる。
_ROLE_PATTERNS = (
    ("swap", _SWAP_STEP),
    ("remove", _REMOVE_STEP),
    ("add", _ADD_STEP),
    ("set", EXPLICIT_REPLACE_PATTERN),
)
_CLAUSE_EDGE = re.compile(
    r"^(?:そして|然后|然後|그리고|แล้ว|and|then|、|,|\s)+|"
    r"(?:そして|然后|然後|그리고|แล้ว|and|then|、|,|\s)+$",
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
    steps: tuple["_Step", ...] = ()


@dataclass(frozen=True)
class _Step:
    kind: str  # noise | opaque | unsafe | reset | set | list | add | remove | swap | unsupported
    languages: tuple[tuple[str, str], ...] = ()
    unsupported: tuple[str, ...] = ()
    text: str = ""
    swap_from: str = ""
    swap_to: str = ""


def _mention_pattern(bot_name: str = "") -> re.Pattern[str]:
    """手順の中の @名前。設定された表示名と、従来の @KOTORI の両方を外す。"""

    name = " ".join((bot_name or "").split())
    extra = ""
    if name and name.casefold() not in {"kotori", "kotori - ai翻訳"}:
        extra = "|" + re.escape(name)
    return re.compile(
        rf"[@＠]\s*(?:KOTORI{extra})(?:\s*[-–—]\s*AI翻訳)?|KOTORI\s*[-–—]\s*AI翻訳",
        re.IGNORECASE,
    )


def read_compound_command(text: str, *, bot_name: str = "") -> CompoundCommand | None:
    """貼り付けや複数行の操作なら最終状態を返す。1行の通常コマンドは None。"""

    raw = unicodedata.normalize("NFKC", (text or "").strip())
    pattern = _mention_pattern(bot_name)
    if not raw or not _looks_compound(raw, pattern):
        return None
    steps: list[_Step] = []
    for line, numbered in _iter_steps(raw):
        steps.extend(_classify(_clean_line(line, pattern), numbered=numbered))
    commands = [step for step in steps if step.kind not in {"noise"}]
    if any(step.kind == "unsafe" for step in commands):
        return CompoundCommand(action="ask", unsupported=_unsupported_of(commands))
    if any(step.kind == "opaque" and is_explicit_language_reset(step.text) for step in commands):
        return CompoundCommand(action="ask", unsupported=_unsupported_of(commands))
    folded = _fold([step for step in commands if step.kind != "opaque"])
    if folded is not None:
        return folded
    if _looks_pasted(raw, pattern) or is_explicit_language_reset(raw):
        return CompoundCommand(action="ask", unsupported=_unsupported_of(commands))
    return None


def _looks_compound(text: str, pattern: re.Pattern[str] | None = None) -> bool:
    mention = pattern or _BOT_MENTION
    if len(_NUMBER_MARK.findall(text)) >= 2:
        return True
    # 設定された表示名だけでは、通常の1行コマンドを貼り付け扱いにしない
    if _BOT_MENTION.search(text):
        return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if _PREAMBLE.search(text) and len(lines) >= 2:
        return True
    command_lines = 0
    command_kinds = {"reset", "set", "list", "add", "remove", "unsupported", "swap", "unsafe"}
    for line, numbered in _iter_steps(text):
        if not line.strip():
            continue
        kinds = {step.kind for step in _classify(_clean_line(line, mention), numbered=numbered)}
        if kinds & command_kinds:
            command_lines += 1
    return command_lines >= 2


def _looks_pasted(text: str, pattern: re.Pattern[str] | None = None) -> bool:
    del pattern
    if _BOT_MENTION.search(text):
        return True
    if len(_NUMBER_MARK.findall(text)) >= 2:
        return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(_PREAMBLE.search(text) and len(lines) >= 2)


def _iter_steps(text: str):
    """行と、番号や箇条書きで区切られているかを返す。印の無い言語名は1つの列挙。"""

    for line in text.splitlines():
        marks = list(_NUMBER_MARK.finditer(line))
        if len(marks) >= 2:
            for index, mark in enumerate(marks):
                end = marks[index + 1].start() if index + 1 < len(marks) else len(line)
                yield line[mark.end() : end], True
            continue
        yield line, bool(_LINE_PREFIX.match(line.strip()))


def _clean_line(line: str, pattern: re.Pattern[str] | None = None) -> str:
    mention = pattern or _BOT_MENTION
    cleaned = mention.sub(" ", line or "")
    cleaned = _LINE_PREFIX.sub("", cleaned.strip())
    return re.sub(r"\s+", " ", cleaned).strip(" \t\"'「」『』")


def _classify(line: str, *, numbered: bool = False) -> list[_Step]:  # pylint: disable=too-many-return-statements,too-many-branches
    if not line:
        return [_Step("noise")]
    if _is_preamble(line) and not _languages_in(line):
        return [_Step("noise", text=line)]
    if message_is_only_reset(line) or _STEP_RESET.match(_squeeze_step(line)):
        return [_Step("reset", text=line)]
    # 追加と削除のように役割が混ざる行は、全体の置換にしない
    roles = _role_spans(line)
    role_kinds = {role for _start, _end, role in roles}
    if len(role_kinds) >= 2:
        return _decompose(line, roles)
    if len(roles) == 1 and _languages_on_both_sides(line, roles):
        # 動詞の前後に言語がある。どちらに掛かるか分からないので置換にしない
        return [_Step("unsafe", text=line)]
    parsed = _read_languages(line)
    if parsed.kind == "swap_unclear":
        return [_Step("unsafe", text=line)]
    if parsed.kind == "languages" and parsed.mode == "swap" and parsed.swap_from and parsed.swap_to:
        return [
            _Step(
                "swap",
                languages=parsed.languages,
                unsupported=parsed.unsupported,
                text=line,
                swap_from=parsed.swap_from,
                swap_to=parsed.swap_to,
            )
        ]
    if parsed.kind == "languages" and parsed.languages:
        reset_word = is_explicit_language_reset(line)
        removing = _REMOVE_STEP.search(line) and not _ADD_STEP.search(line) and not reset_word
        adding = _ADD_STEP.search(line) and not _REMOVE_STEP.search(line) and not reset_word
        if removing:
            kind = "remove"
        elif adding:
            kind = "add"
        elif _glue_verb_unexplained(line):
            # 操作語は外れたが、追加・削除・置換のどれか分からない。置換にしない
            kind = "unsafe"
        elif numbered or EXPLICIT_REPLACE_PATTERN.search(line) or _SET_OPERATION.search(line):
            # 番号付きの手順、または置換の印。このときだけ行単位の置換
            kind = "set"
        elif roles and roles[0][2] == "swap":
            # 入れ替えの動詞があるのに向きが取れない。列挙としての置換にはしない
            kind = "unsafe"
        else:
            # 言語名だけの行。改行で分かれていても、最後の行へ畳まない
            kind = "list"
        return [_Step(kind, languages=parsed.languages, unsupported=parsed.unsupported, text=line)]
    if parsed.kind == "unsupported" and parsed.unsupported:
        return [_Step("unsupported", unsupported=parsed.unsupported, text=line)]
    names = _latin_names(line)
    if names:
        return [_Step("unsupported", unsupported=names, text=line)]
    if parsed.kind in {"settings_help", "howto", "catalog", "translate_all"}:
        return [_Step("noise", text=line)]
    if _is_preamble(line):
        return [_Step("noise", text=line)]
    if roles:
        return [_Step("unsafe", text=line)]
    return [_Step("opaque", text=line)]


def _glue_verb_unexplained(line: str) -> bool:
    """_GLUE が外す操作語があるのに、追加・削除・置換・入れ替えのどれでもない。"""

    if not any(token in (line or "") for token in _GLUE_VERBS):
        return False
    if _REMOVE_STEP.search(line) or _ADD_STEP.search(line) or _SWAP_STEP.search(line):
        return False
    if EXPLICIT_REPLACE_PATTERN.search(line) or _SET_OPERATION.search(line):
        return False
    return True


def _role_spans(line: str) -> list[tuple[int, int, str]]:
    """重ならない役割動詞。同じ位置は長い一致を残す。"""

    hits: list[tuple[int, int, str, int]] = []
    for role, pattern in _ROLE_PATTERNS:
        for match in pattern.finditer(line):
            hits.append((match.start(), match.end(), role, match.end() - match.start()))
    hits.sort(key=lambda item: (item[0], -item[3]))
    kept: list[tuple[int, int, str]] = []
    cursor = 0
    for start, end, role, _length in hits:
        if start < cursor:
            continue
        kept.append((start, end, role))
        cursor = end
    return kept


def _decompose(line: str, roles: list[tuple[int, int, str]]) -> list[_Step]:
    """1行を役割ごとの節に分ける。節が言語に結び付かないときは聞き返す。"""

    direction = _head_direction(line, roles)
    clauses = _clauses(line, roles, direction) if direction else None
    if not clauses:
        return [_Step("unsafe", text=line)]
    steps: list[_Step] = []
    for role, fragment in clauses:
        step = _step_from_clause(role, fragment)
        if step is None:
            return [_Step("unsafe", text=line)]
        steps.append(step)
    return steps or [_Step("unsafe", text=line)]


def _gaps(line: str, roles: list[tuple[int, int, str]]) -> list[str]:
    gaps: list[str] = []
    cursor = 0
    for start, end, _role in roles:
        gaps.append(line[cursor:start])
        cursor = end
    gaps.append(line[cursor:])
    return gaps


def _head_direction(line: str, roles: list[tuple[int, int, str]]) -> str:
    """言語が動詞の前なら final、後なら initial。両側にあるときは空。"""

    gaps = _gaps(line, roles)
    leading = _has_language(gaps[0])
    trailing = _has_language(gaps[-1])
    if leading and trailing:
        return ""
    if leading:
        return "final"
    if trailing or any(_has_language(gap) for gap in gaps[1:-1]):
        return "initial"
    return ""


def _clauses(
    line: str,
    roles: list[tuple[int, int, str]],
    direction: str,
) -> list[tuple[str, str]] | None:
    gaps = _gaps(line, roles)
    clauses: list[tuple[str, str]] = []
    if direction == "final":
        if _has_language(gaps[-1]):
            return None
        for index, (start, end, role) in enumerate(roles):
            clauses.append((role, gaps[index] + line[start:end]))
        return clauses
    if _has_language(gaps[0]):
        return None
    for index, (start, end, role) in enumerate(roles):
        clauses.append((role, line[start:end] + gaps[index + 1]))
    return clauses


def _step_from_clause(role: str, fragment: str) -> _Step | None:
    fragment = _CLAUSE_EDGE.sub("", fragment).strip()
    if not fragment:
        return None
    if role == "swap":
        parsed = read_mention(fragment)
        directed = parsed.kind == "languages" and parsed.mode == "swap"
        if not directed or not parsed.swap_from or not parsed.swap_to:
            return None
        return _Step(
            "swap",
            languages=parsed.languages,
            unsupported=parsed.unsupported,
            text=fragment,
            swap_from=parsed.swap_from,
            swap_to=parsed.swap_to,
        )
    parsed = _languages_in_fragment(fragment)
    if parsed is None or parsed.unsupported or role not in {"add", "remove", "set"}:
        return None
    return _Step(role, languages=parsed.languages, text=fragment)


def _languages_in_fragment(fragment: str):
    parsed = read_mention(fragment)
    if parsed.kind == "languages" and parsed.languages and not parsed.unsupported:
        return parsed
    loosened = fragment
    for token in _GLUE:
        loosened = loosened.replace(token, " ")
    parsed = read_mention(loosened)
    if parsed.kind == "languages" and parsed.languages and not parsed.unsupported:
        return parsed
    return None


def _has_language(fragment: str) -> bool:
    return _languages_in_fragment(fragment) is not None


def _languages_on_both_sides(line: str, roles: list[tuple[int, int, str]]) -> bool:
    gaps = _gaps(line, roles)
    return _has_language(gaps[0]) and _has_language(gaps[-1])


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
    """手順は入力順に畳む。置換はそれまでの集合を捨て、後の削除は先の追加を取り消す。

    動詞も番号も無い言語名は1つの列挙にする。列挙だけのときはその集合へ置換し、
    追加や削除と混ざるときはその操作に含める。明示的な置換やリセットは、
    それより前の列挙を捨て、後ろの列挙は置換後の集合に足す。
    """

    if not steps:
        return None
    replacing = False
    saw_edit = False
    sets: list[tuple[tuple[str, str], ...]] = []
    add_pairs: dict[str, tuple[str, str]] = {}
    remove_codes: list[str] = []
    pending: list[tuple[str, str]] = []
    unsupported: list[str] = []

    def _drop_from_sets(codes: set[str]) -> None:
        kept: list[tuple[tuple[str, str], ...]] = []
        for group in sets:
            kept.append(tuple(pair for pair in group if pair[0] not in codes))
        sets[:] = kept

    def _clear_patch() -> None:
        add_pairs.clear()
        remove_codes.clear()

    def _flush_pending() -> None:
        nonlocal remove_codes
        for pair in pending:
            code = pair[0]
            remove_codes = [item for item in remove_codes if item != code]
            add_pairs[code] = pair
        pending.clear()

    for step in steps:
        unsupported.extend(step.unsupported)
        if step.kind == "reset":
            replacing = True
            saw_edit = True
            sets = []
            pending.clear()
            _clear_patch()
            continue
        if step.kind == "unsupported":
            continue
        if step.kind == "list":
            # 言語名だけの行は、前の行を捨てる置換にしない
            saw_edit = True
            if replacing:
                sets.append(step.languages)
            else:
                pending.extend(step.languages)
            continue
        if step.kind == "set":
            # 置換は、それまでに足した言語も置き換える
            replacing = True
            saw_edit = True
            sets = [step.languages]
            pending.clear()
            _clear_patch()
            continue
        if step.kind == "add":
            saw_edit = True
            if replacing:
                sets.append(step.languages)
            else:
                _flush_pending()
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
                _flush_pending()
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
                _flush_pending()
                add_pairs.pop(step.swap_from, None)
                if step.swap_from not in remove_codes:
                    remove_codes.append(step.swap_from)
                remove_codes = [item for item in remove_codes if item != step.swap_to]
                add_pairs[step.swap_to] = destination

    if pending:
        if add_pairs or remove_codes:
            _flush_pending()
        else:
            replacing = True
            sets = [tuple(pending)]

    unique_unsupported = tuple(dict.fromkeys(name for name in unsupported if name))
    kept = tuple(steps)

    def _done(**kwargs) -> CompoundCommand:
        return CompoundCommand(steps=kept, **kwargs)

    if replacing:
        languages = _union(sets)
        if not languages:
            return CompoundCommand(action="ask", unsupported=unique_unsupported)
        return _done(
            action="apply",
            mode="replace",
            languages=languages,
            unsupported=unique_unsupported,
        )
    if add_pairs and remove_codes:
        return _done(
            action="apply",
            mode="add_remove",
            languages=tuple(add_pairs.values()),
            remove=tuple(remove_codes),
            unsupported=unique_unsupported,
        )
    if add_pairs:
        return _done(
            action="apply",
            mode="add",
            languages=tuple(add_pairs.values()),
            unsupported=unique_unsupported,
        )
    if remove_codes:
        return _done(
            action="apply",
            mode="remove",
            languages=tuple((code, "") for code in remove_codes),
            unsupported=unique_unsupported,
        )
    if unique_unsupported or saw_edit:
        return CompoundCommand(action="ask", unsupported=unique_unsupported)
    return None
