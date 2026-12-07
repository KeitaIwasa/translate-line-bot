from __future__ import annotations

import base64
import json
import logging
import threading

try:  # pragma: no cover - optional dependency
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pylint: disable=broad-except
    pass

from .config import get_settings
from .presentation.line_webhook_parser import (
    SignatureVerificationError,
    parse_events,
    verify_signature,
)

logger = logging.getLogger(__name__)

_dispatcher = None
_boot_lock = threading.Lock()


def _kickoff_runtime() -> None:
    """Neon の接続を、アプリ本体の import より先に開き始める。"""

    try:
        settings = get_settings()
    except Exception:
        logger.debug("Skipping runtime kickoff until settings are available", exc_info=True)
        return
    from .infra.neon_client import prepare_client

    prepare_client(settings.neon_database_url)


def get_dispatcher():
    """最初のリクエストで翻訳経路だけを組み立てる。重い任意モジュールはここでも読まない。"""

    global _dispatcher
    if _dispatcher is not None:
        return _dispatcher
    with _boot_lock:
        if _dispatcher is None:
            _kickoff_runtime()
            from .app.bootstrap import build_dispatcher
            from .infra.runtime_warmup import prepare_language_profiles

            _dispatcher = build_dispatcher()
            # プロファイルの JSON は GIL を取る。接続の待ち時間のあいだに読む。
            prepare_language_profiles()
        return _dispatcher


def lambda_handler(event, _context):
    # 署名確認より前に接続を始める。不正な署名でも、正しいリクエストの起動と同じ準備になる。
    _kickoff_runtime()
    settings = get_settings()
    headers = event.get("headers") or {}
    signature = headers.get("X-Line-Signature") or headers.get("x-line-signature")

    try:
        body = _extract_body(event)
        verify_signature(settings.line_channel_secret, body, signature)
    except SignatureVerificationError as exc:
        logger.warning("Signature verification failed: %s", exc)
        return {"statusCode": 403, "body": json.dumps({"message": "Forbidden"})}

    events = parse_events(body)
    logger.info(
        "Parsed LINE webhook events | count=%s types=%s",
        len(events),
        [evt.event_type for evt in events],
    )
    if not events:
        logger.warning("No dispatchable events found in payload")

    dispatcher = get_dispatcher()
    for evt in events:
        try:
            dispatcher.dispatch(evt)
        except Exception as exc:  # pylint: disable=broad-except
            # 失敗したときだけ読む。翻訳の成功経路は Gemini 側の import で足りる。
            from .infra.provider_failure import record_provider_failure

            failure = record_provider_failure(exc)
            logger.exception(
                "Failed to process event: %s | error_class=%s dependency=%s status=%s",
                exc,
                failure.error_class,
                failure.dependency,
                failure.status,
            )

    return {"statusCode": 200, "body": json.dumps({"status": "ok"})}


def _extract_body(event) -> str:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    return body


# コンテナ起動（モジュール import）のあいだに接続を開き始める。
# 環境変数がまだ無いテストやローカル import では、最初のリクエストまで遅らせる。
_kickoff_runtime()
