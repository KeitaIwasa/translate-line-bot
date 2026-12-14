"""言語設定の全消去を、短い明示依頼のときだけ許す。"""

from __future__ import annotations

import re
import unicodedata

# 「すべての言語」と消去語が離れていてもリセット。「すべて削除」の隣接だけでなく、
# 「すべての言語を削除」「remove all languages」も対象にする。
_ALL_LANGUAGES = (
    r"(?:全|すべて|全て|全部).{0,8}言語"
    r"|言語.{0,6}(?:全|すべて|全て|全部)"
    r"|every language"
    r"|all (?:the )?languages"
)
_RESET_CUE = r"削除|消|リセット|\b(?:remove|removed|delete|deleted|clear|cleared|reset)\b"

# 言語名が無いこと自体はリセットではない。クリアややり直しを明示した文だけを対象にする
_EXPLICIT_RESET = re.compile(
    r"(?:"
    r"リセット|初期化|クリア|最初から|一から|いちから|設定し直|入れ直|やり直"
    r"|全部(?:削除|消)|すべて(?:削除|消)|全て(?:削除|消)"
    r"|\b(?:reset|clear|start over|from scratch)\b"
    rf"|(?:{_ALL_LANGUAGES}).{{0,24}}(?:{_RESET_CUE})"
    rf"|(?:{_RESET_CUE}).{{0,24}}(?:{_ALL_LANGUAGES})"
    r")",
    re.IGNORECASE,
)


# リセット語を除いたあとに残ってよい、設定そのものを指す語
_RESET_FILLER = re.compile(
    r"(?:言語|設定|翻訳|全部|すべて|全て|全"
    r"|してください|して下さい|してほしいです|して欲しいです|してほしい|して欲しい"
    r"|したいです|したい|して|ください|下さい|お願い|します|する"
    r"|ほしいです|欲しいです|ほしい|欲しい|です|ます)"
)
_RESET_PARTICLE = re.compile(r"[をにはがのでともねよ]")
_RESET_LATIN_FILLER = re.compile(
    r"\b(?:please|the|all|my|your|language|languages|settings|setting|"
    r"translation|translations|to|of|a|an|everything|now|just|it)\b",
    re.IGNORECASE,
)
# これより長い1行は、リセット語があっても「その文自体がリセット依頼」ではない
_SHORT_RESET_CHARS = 80


def is_explicit_language_reset(text: str) -> bool:
    """英語・日本語の全消去表現があるときだけ True。他言語の根拠には使わない。"""

    return bool(_EXPLICIT_RESET.search(text or ""))


def message_is_only_reset(text: str) -> bool:
    """文全体が短い明示リセットか。長い文や手順の中のリセット語は False。"""

    raw = unicodedata.normalize("NFKC", (text or "").strip())
    if not raw or "\n" in raw or len(raw) > _SHORT_RESET_CHARS:
        return False
    if not _EXPLICIT_RESET.search(raw):
        return False
    cleaned = _EXPLICIT_RESET.sub(" ", raw)
    cleaned = _RESET_LATIN_FILLER.sub(" ", cleaned)
    cleaned = _RESET_FILLER.sub("", cleaned)
    cleaned = _RESET_PARTICLE.sub("", cleaned)
    cleaned = re.sub(r"[\s\d\W_]+", "", cleaned, flags=re.UNICODE)
    return cleaned == ""


def allows_language_reset(*, explicit_reset: bool, text: str) -> bool:
    """全消去してよいか。メッセージ自体が短いリセット依頼のときだけ True。

    英語・日本語のリセット語が長い文や貼り付けの中にあるだけでは消さない。
    モデルのフラグは、その語が無くて文が短いとき（他言語の全消去）に使う。
    """

    raw = unicodedata.normalize("NFKC", (text or "").strip())
    if not raw or "\n" in raw or len(raw) > _SHORT_RESET_CHARS:
        return False
    if message_is_only_reset(raw):
        return True
    # リセット語が残りの文に埋もれている。フラグが立っていても消さない
    if _EXPLICIT_RESET.search(raw):
        return False
    return bool(explicit_reset)
