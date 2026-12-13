from __future__ import annotations

from typing import Any, Dict, Sequence


_MODERN_MODEL_ALIASES = {"gemini-flash-latest"}

# 原文1文字あたり、対象言語ごとに見込む出力トークン。
# 漢字かなは1文字がほぼ1トークンなので、JSONのキー分も足して多めに取る。
OUTPUT_TOKENS_PER_SOURCE_CHAR = 3
# タイ文字・デーヴァナーガリー・ミャンマー文字などは1文字のトークンが多い。
# 174字の日本語を en+th へ訳すとき、3倍の1300では MAX_TOKENS になり、2600の再試行で通った。
# 8倍なら同じ形が約3040になり、最初の呼び出しで足りる。200字・3言語でも天井の内側。
OUTPUT_TOKENS_PER_HEAVY_SCRIPT_CHAR = 8
# 対象言語ごとの JSON の枠（lang / text など）。
OUTPUT_TOKENS_PER_TARGET = 128
# 1文字あたりのトークンが多い文字体系。コードの主言語だけを見る。
_HEAVY_TOKEN_LANGUAGES = frozenset(
    {"th", "lo", "km", "my", "ne", "hi", "mr", "bn", "ta", "si"}
)
# 短い原文でも思考トークンと JSON が収まる床。暴走はここで打ち切る。
OUTPUT_TOKEN_FLOOR = 1024
# 原文は800文字まで、対象言語はプラン上限の5。それ以上は伸ばさない。
OUTPUT_TOKEN_CEILING = 8192


def is_gemini_3_model(model: str) -> bool:
    """Gemini 3系（と現行Flashの別名）か。"""

    normalized_model = (model or "").strip().lower()
    return normalized_model.startswith("gemini-3") or normalized_model in _MODERN_MODEL_ALIASES


def output_token_budget(
    source_chars: int,
    target_count: int,
    *,
    multiplier: int = 1,
    target_languages: Sequence[str] | None = None,
) -> int:
    """原文の長さと対象言語数に比例した maxOutputTokens。

    multiplier は MAX_TOKENS で切れた再試行だけ上げる。床も同じ倍率にし、
    短い原文の再試行が床のままもう一度切れないようにする。天井は動かさない。
    対象にトークンの多い文字体系が一つでもあれば、1文字あたりの見積もりを上げる。
    """

    targets = max(1, target_count)
    chars = max(0, source_chars)
    scale = max(1, multiplier)
    per_char = (
        OUTPUT_TOKENS_PER_HEAVY_SCRIPT_CHAR
        if _uses_heavy_token_script(target_languages)
        else OUTPUT_TOKENS_PER_SOURCE_CHAR
    )
    estimated = (chars * per_char + OUTPUT_TOKENS_PER_TARGET) * targets * scale
    floor = OUTPUT_TOKEN_FLOOR * scale
    return max(floor, min(OUTPUT_TOKEN_CEILING, estimated))


def _uses_heavy_token_script(target_languages: Sequence[str] | None) -> bool:
    if not target_languages:
        return False
    for language in target_languages:
        code = (language or "").strip().lower().replace("_", "-")
        primary = code.split("-", 1)[0]
        if primary in _HEAVY_TOKEN_LANGUAGES:
            return True
    return False


def build_generation_config(
    model: str,
    response_schema: Dict[str, Any],
    *,
    max_output_tokens: int | None = None,
    temperature: float | None = None,
) -> Dict[str, Any]:
    """モデル世代に合わせたGenerateContent用のgenerationConfigを作る。"""

    config: Dict[str, Any] = {
        "responseMimeType": "application/json",
        "responseSchema": response_schema,
    }
    if max_output_tokens is not None:
        config["maxOutputTokens"] = max_output_tokens

    if is_gemini_3_model(model):
        # Gemini 3系では旧thinkingBudgetとtemperatureを送らず、最小思考レベルを指定する。
        config["thinkingConfig"] = {"thinkingLevel": "minimal"}
    else:
        # Gemini 2.5系および既存モデルの挙動は維持する。再試行だけ temperature を渡す。
        config["temperature"] = 0.2 if temperature is None else temperature
        config["thinkingConfig"] = {"thinkingBudget": 0}

    return config
