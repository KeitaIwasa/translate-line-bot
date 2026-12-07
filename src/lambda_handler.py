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


def _boot_translation_stack() -> None:
    """設定が読めるとき、翻訳経路をこの場で組む。

    Lambda の初期化はメモリ設定に関係なくフル vCPU で、invoke 中は 512MB 分しかない。
    組み立てを初期化に置き、Neon の接続はその直前に裏で始める。
    設定が無いテストやローカル import では何もせず、get_dispatcher が後で組む。
    """

    global _dispatcher
    if _dispatcher is not None:
        return
    try:
        settings = get_settings()
    except Exception:
        logger.debug("Deferring dispatcher until settings are available", exc_info=True)
        return
    from .infra.neon_client import prepare_client

    # 接続を先に開く。続く import とプロファイル読み込みのあいだに TCP を進める。
    prepare_client(settings.neon_database_url)
    from .app.bootstrap import build_dispatcher
    from .infra.runtime_warmup import ensure_language_profiles

    _dispatcher = build_dispatcher()
    ensure_language_profiles()


def get_dispatcher():
    """翻訳経路。設定があれば import 時に組んである。無ければここで組む。"""

    if _dispatcher is None:
        with _boot_lock:
            if _dispatcher is None:
                _boot_translation_stack()
    if _dispatcher is None:
        get_settings()
        raise RuntimeError("Dispatcher was not built")
    return _dispatcher


def lambda_handler(event, _context):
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


# 設定がある本番・STG では初期化フェーズで組む。無いときは get_dispatcher まで遅らせる。
_boot_translation_stack()
