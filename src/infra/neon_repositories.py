from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Sequence, Tuple

from psycopg import errors, sql

from ..domain.models import (
    ContextMessage,
    ConversationMessage,
    GroupMessagePrefetch,
    LanguagePromptResult,
    StoredMessage,
    TranslationRuntimeState,
)
from ..domain.ports import MessageRepositoryPort
from ..domain.services.plan_policy import FREE_PLAN, PRO_PLAN, resolve_effective_plan
from ..domain.services.quota_service import QuotaDecision, quota_should_notify
from .message_crypto import decrypt_text, encrypt_text
from .neon_client import NeonClient
from .runtime_cache import MISS, TtlCache

BOT_JOIN_MARKER = "__bot_join__"
GROUP_LANG_MARKER = "__group_lang__"
PRIVATE_ASSISTANT_MARKER = "__assistant__"
logger = logging.getLogger(__name__)

# 列が未適用の間だけ、同一プロセス内で案内の再送を抑える。
_LOCAL_QUOTA_CLAIMS: set[tuple] = set()
_LOCAL_QUOTA_CLAIM_LIMIT = 4096


def _claim_local(key: tuple) -> bool:
    """DB列が無いときのプロセス内dedup。満杯になったら捨てて取り直す。"""

    if key in _LOCAL_QUOTA_CLAIMS:
        return False
    if len(_LOCAL_QUOTA_CLAIMS) >= _LOCAL_QUOTA_CLAIM_LIMIT:
        _LOCAL_QUOTA_CLAIMS.clear()
    _LOCAL_QUOTA_CLAIMS.add(key)
    return True


def _release_local(key: tuple) -> None:
    """送信前に失敗した案内を、同じプロセスでやり直せるようにする。"""

    _LOCAL_QUOTA_CLAIMS.discard(key)

# 言語行の追加。ON CONFLICT は名前の更新だけに使う
_UPSERT_GROUP_LANGUAGE_SQL = """
INSERT INTO group_languages (group_id, lang_code, lang_name)
VALUES (%s, %s, %s)
ON CONFLICT (group_id, lang_code) DO UPDATE SET lang_name = EXCLUDED.lang_name
"""

def _language_prompt_stamp(value) -> Optional[str]:
    """確認ボタンに載せる世代。DB の時刻だけを使い、アプリ時計とは比べない。"""

    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        millis = (value.microsecond // 1000) * 1000
        value = value.replace(microsecond=millis)
        return value.isoformat(timespec="milliseconds")
    return str(value)


# ウェブ保存で、開いているチャット確認を同じトランザクションで閉じ、世代も進める
_SEAL_LANGUAGE_PROMPT_SQL = """
INSERT INTO group_members (
    group_id, user_id, display_name, display_name_updated_at, last_prompted_at, last_completed_at
)
VALUES (%s, %s, %s, NOW(), NOW(), NOW())
ON CONFLICT (group_id, user_id)
DO UPDATE SET last_prompted_at = NOW(), last_completed_at = NOW()
"""

# 手動の再開・停止。理由は空にする。quota / billing を残す経路では使わない。
_TRANSLATION_ENABLED_SQL = """
INSERT INTO group_settings (group_id, translation_enabled, translation_paused_reason)
VALUES (%s, %s, NULL)
ON CONFLICT (group_id)
DO UPDATE SET
    translation_enabled = EXCLUDED.translation_enabled,
    translation_paused_reason = NULL,
    updated_at = NOW()
"""

# 言語保存で翻訳を戻す。無料枠と課金の停止理由は消さない。
_TRANSLATION_ENABLED_KEEP_PAUSE_SQL = """
INSERT INTO group_settings (group_id, translation_enabled, translation_paused_reason)
VALUES (%s, %s, NULL)
ON CONFLICT (group_id)
DO UPDATE SET
    translation_enabled = CASE
        WHEN group_settings.translation_paused_reason IN ('quota', 'billing')
            THEN group_settings.translation_enabled
        ELSE EXCLUDED.translation_enabled
    END,
    translation_paused_reason = CASE
        WHEN group_settings.translation_paused_reason IN ('quota', 'billing')
            THEN group_settings.translation_paused_reason
        ELSE NULL
    END,
    updated_at = NOW()
"""

# 表示名が DB に無いとき、LINE 取得に失敗し続けても毎リクエスト SQL しないための短い TTL。
_DISPLAY_NAME_MISS_TTL_SECONDS = 60.0

# 設定・言語・購読・直近の利用量・送信者名を1往復で読む。
_PREFETCH_SQL = """
SELECT
    gs.translation_enabled,
    gs.translation_paused_reason,
    langs.languages,
    sub.status,
    COALESCE(sub.entitlement_plan, 'free'),
    COALESCE(sub.billing_interval, 'month'),
    COALESCE(sub.is_grandfathered, FALSE),
    sub.stripe_price_id,
    sub.current_period_start,
    sub.current_period_end,
    sub.quota_anchor_day,
    sub.scheduled_target_price_id,
    sub.scheduled_effective_at,
    usage.usage_rows,
    gm.display_name
FROM (SELECT %s::text AS group_id, %s::text AS user_id) AS req
LEFT JOIN group_settings AS gs ON gs.group_id = req.group_id
LEFT JOIN LATERAL (
    SELECT COALESCE(
        array_agg(gl.lang_code ORDER BY gl.created_at ASC, gl.lang_code ASC),
        ARRAY[]::text[]
    ) AS languages
    FROM group_languages AS gl
    WHERE gl.group_id = req.group_id
) AS langs ON TRUE
LEFT JOIN group_subscriptions AS sub ON sub.group_id = req.group_id
LEFT JOIN LATERAL (
    SELECT COALESCE(
        jsonb_agg(
            jsonb_build_object(
                'period_key', recent.period_key,
                'translation_count', recent.translation_count,
                'limit_notice_plan', recent.limit_notice_plan
            )
        ),
        '[]'::jsonb
    ) AS usage_rows
    FROM (
        SELECT period_key, translation_count, limit_notice_plan
        FROM group_usage_counters
        WHERE group_id = req.group_id
        ORDER BY period_key DESC
        LIMIT 36
    ) AS recent
) AS usage ON TRUE
LEFT JOIN group_members AS gm
    ON gm.group_id = req.group_id AND gm.user_id = req.user_id
"""


@dataclass(frozen=True)
class _MessageRow:
    sender_name: str
    text: str
    timestamp: datetime


class NeonMessageRepository(MessageRepositoryPort):
    """Neon(PostgreSQL) への永続化を担うリポジトリ実装。"""

    def __init__(
        self,
        client: NeonClient,
        max_group_languages: int = 5,
        message_encryption_key: str = "",
        *,
        runtime_cache_ttl_seconds: float | None = None,
        display_name_cache_ttl_seconds: float | None = None,
        clock=None,
    ) -> None:
        self._client = client
        self._max_group_languages = max_group_languages
        self._message_encryption_key = (message_encryption_key or "").strip()
        self._message_encryption_version = "v1"
        self._clock = clock or time.monotonic
        runtime_ttl = (
            runtime_cache_ttl_seconds
            if runtime_cache_ttl_seconds is not None
            else float(os.environ.get("RUNTIME_STATE_CACHE_TTL_SECONDS", "15"))
        )
        name_ttl = (
            display_name_cache_ttl_seconds
            if display_name_cache_ttl_seconds is not None
            else float(os.environ.get("DISPLAY_NAME_CACHE_TTL_SECONDS", "300"))
        )
        self._display_name_ttl = name_ttl
        # プラン・言語・停止状態は短く、表示名は長く持つ。利用回数の増減そのものはキャッシュしない。
        self._runtime_cache: TtlCache[TranslationRuntimeState] = TtlCache(runtime_ttl, self._clock)
        self._display_name_cache: TtlCache[Optional[str]] = TtlCache(name_ttl, self._clock)

    def _log_db_step(self, step: str, started: float, group_id: str, **fields) -> None:
        extra = "".join(f" {key}={value}" for key, value in fields.items())
        logger.info(
            "DB step | step=%s elapsed_ms=%.2f group=%s%s",
            step,
            (time.perf_counter() - started) * 1000,
            group_id,
            extra,
        )

    def _invalidate_group_runtime(self, group_id: str) -> None:
        if group_id:
            self._runtime_cache.invalidate(group_id)

    def _remember_display_name(self, group_id: str, user_id: str, display_name: Optional[str]) -> None:
        if not group_id or not user_id:
            return
        ttl = self._display_name_ttl if display_name else min(self._display_name_ttl, _DISPLAY_NAME_MISS_TTL_SECONDS)
        self._display_name_cache.put((group_id, user_id), display_name, ttl=ttl)

    def fetch_group_message_prefetch(self, group_id: str, user_id: str) -> GroupMessagePrefetch:
        return self._load_group_snapshot(group_id, user_id=user_id)

    def _load_group_snapshot(self, group_id: str, user_id: Optional[str]) -> GroupMessagePrefetch:
        started = time.perf_counter()
        cached_runtime = self._runtime_cache.get(group_id)
        cached_name = self._display_name_cache.get((group_id, user_id)) if user_id else MISS
        if cached_runtime is not MISS and (not user_id or cached_name is not MISS):
            self._log_db_step("prefetch", started, group_id, cache_hit="true")
            return GroupMessagePrefetch(
                runtime=cached_runtime,
                display_name=None if not user_id or cached_name is MISS else cached_name,
                cache_hit=True,
            )

        try:
            row = self._fetch_prefetch_row(group_id, user_id or "")
            runtime, display_name = self._runtime_from_prefetch_row(group_id, row)
        except (errors.UndefinedColumn, errors.UndefinedTable):
            logger.warning(
                "Combined prefetch unavailable; using sequential reads",
                extra={"group_id": group_id},
            )
            runtime = self._fetch_translation_runtime_state_sequential(group_id)
            display_name = self.get_group_member_display_name(group_id, user_id) if user_id else None

        self._runtime_cache.put(group_id, runtime)
        if user_id:
            self._remember_display_name(group_id, user_id, display_name)
        self._log_db_step("prefetch", started, group_id, cache_hit="false")
        return GroupMessagePrefetch(runtime=runtime, display_name=display_name, cache_hit=False)

    def _fetch_prefetch_row(self, group_id: str, user_id: str):
        last_error: Optional[Exception] = None
        for attempt in (1, 2):
            try:
                with self._client.cursor() as cur:
                    cur.execute(_PREFETCH_SQL, (group_id, user_id))
                    return cur.fetchone()
            except errors.OperationalError as exc:
                last_error = exc
                logger.warning(
                    "DB step failed | step=prefetch attempt=%s group=%s",
                    attempt,
                    group_id,
                )
        assert last_error is not None
        raise last_error

    def _runtime_from_prefetch_row(self, group_id: str, row) -> tuple[TranslationRuntimeState, Optional[str]]:
        if not row:
            row = (None,) * 15
        (
            translation_enabled,
            translation_paused_reason,
            languages,
            status,
            entitlement_plan,
            billing_interval,
            is_grandfathered,
            _stripe_price_id,
            period_start,
            period_end,
            quota_anchor_day,
            scheduled_target_price_id,
            scheduled_effective_at,
            usage_rows,
            display_name,
        ) = row
        effective_plan = resolve_effective_plan(status, entitlement_plan or FREE_PLAN)
        anchor_day = int(quota_anchor_day) if quota_anchor_day is not None else None
        period_key = self._compute_period_key(
            plan_key=effective_plan,
            period_start=period_start,
            period_end=period_end,
            quota_anchor_day=anchor_day,
        )
        usage, notice_plan = self._usage_for_period(group_id, usage_rows, period_key)
        runtime = TranslationRuntimeState(
            translation_enabled=True if translation_enabled is None else bool(translation_enabled),
            group_languages=[code for code in (languages or []) if code],
            subscription_status=status,
            period_start=period_start,
            period_end=period_end,
            period_key=period_key,
            usage=usage,
            limit_notice_plan=notice_plan,
            entitlement_plan=effective_plan,
            billing_interval=billing_interval or "month",
            is_grandfathered=bool(is_grandfathered),
            quota_anchor_day=anchor_day,
            scheduled_target_price_id=scheduled_target_price_id,
            scheduled_effective_at=scheduled_effective_at,
            translation_paused_reason=translation_paused_reason,
        )
        normalized_name = (display_name or "").strip() or None
        return runtime, normalized_name

    def _usage_for_period(self, group_id: str, usage_rows, period_key: str) -> tuple[int, Optional[str]]:
        parsed = self._parse_usage_rows(usage_rows)
        for item in parsed:
            if str(item.get("period_key") or "") == period_key:
                notice = item.get("limit_notice_plan")
                return int(item.get("translation_count") or 0), notice or None
        if parsed:
            oldest = min(str(item.get("period_key") or "") for item in parsed)
            if period_key and period_key < oldest:
                # 直近36周期より古いキー。上限判定を外さないためだけ追加で読む。
                return self.get_usage(group_id, period_key), self.get_limit_notice_plan(group_id, period_key)
        return 0, None

    @staticmethod
    def _parse_usage_rows(usage_rows) -> list:
        if not usage_rows:
            return []
        if isinstance(usage_rows, str):
            usage_rows = json.loads(usage_rows)
        if isinstance(usage_rows, dict):
            return [usage_rows]
        return list(usage_rows)

    def ensure_group_member(self, group_id: str, user_id: str) -> None:
        started = time.perf_counter()
        try:
            self._ensure_group_member(group_id, user_id)
        finally:
            self._log_db_step("ensure_group_member", started, group_id)

    def _ensure_group_member(self, group_id: str, user_id: str) -> None:
        # 2文目は active 列が無い環境だけの代替。失敗した文のあとへ進むため autocommit のままにする。
        with self._client.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at, active, left_at)
                    VALUES (%s, %s, NULL, NULL, TRUE, NULL)
                    ON CONFLICT (group_id, user_id)
                    DO UPDATE SET
                        active = TRUE,
                        left_at = NULL
                    """,
                    (group_id, user_id),
                )
            except errors.UndefinedColumn:
                cur.execute(
                    """
                    INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at)
                    VALUES (%s, %s, NULL, NULL)
                    ON CONFLICT (group_id, user_id)
                    DO NOTHING
                    """,
                    (group_id, user_id),
                )

    def mark_group_member_left(self, group_id: str, user_id: str, left_at: Optional[datetime] = None) -> None:
        if not group_id or not user_id:
            return
        with self._client.cursor() as cur:
            try:
                cur.execute(
                    """
                    UPDATE group_members
                    SET active = FALSE, left_at = COALESCE(%s, NOW())
                    WHERE group_id = %s AND user_id = %s
                    """,
                    (left_at, group_id, user_id),
                )
            except errors.UndefinedColumn:
                logger.warning("group_members active columns missing; cannot mark member left", extra={"group_id": group_id, "user_id": user_id})

    def get_group_member_display_name(self, group_id: str, user_id: str) -> Optional[str]:
        with self._client.cursor() as cur:
            cur.execute(
                """
                SELECT display_name
                FROM group_members
                WHERE group_id = %s AND user_id = %s
                """,
                (group_id, user_id),
            )
            row = cur.fetchone()
        if not row:
            return None
        return (row[0] or "").strip() or None

    def is_group_member(self, group_id: str, user_id: str) -> bool:
        if not group_id or not user_id:
            return False
        # 読み取りの代替クエリ。両方を書く処理ではないので autocommit のままにする。
        with self._client.cursor() as cur:
            try:
                cur.execute(
                    """
                    SELECT 1
                    FROM group_members
                    WHERE group_id = %s AND user_id = %s AND COALESCE(active, TRUE)
                    """,
                    (group_id, user_id),
                )
            except errors.UndefinedColumn:
                cur.execute(
                    """
                    SELECT 1
                    FROM group_members
                    WHERE group_id = %s AND user_id = %s
                    """,
                    (group_id, user_id),
                )
            return cur.fetchone() is not None

    def upsert_group_member_display_name(self, group_id: str, user_id: str, display_name: str) -> None:
        normalized = (display_name or "").strip()
        if not normalized:
            return
        started = time.perf_counter()
        try:
            self._upsert_group_member_display_name(group_id, user_id, normalized)
            self._remember_display_name(group_id, user_id, normalized)
        finally:
            self._log_db_step("upsert_display_name", started, group_id)

    def _upsert_group_member_display_name(self, group_id: str, user_id: str, normalized: str) -> None:
        # 2文目は active 列が無い環境だけの代替。失敗した文のあとへ進むため autocommit のままにする。
        with self._client.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (group_id, user_id)
                    DO UPDATE SET
                        display_name = EXCLUDED.display_name,
                        display_name_updated_at = NOW(),
                        active = TRUE,
                        left_at = NULL,
                        joined_at = group_members.joined_at
                    """,
                    (group_id, user_id, normalized),
                )
            except errors.UndefinedColumn:
                cur.execute(
                    """
                    INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (group_id, user_id)
                    DO UPDATE SET
                        display_name = EXCLUDED.display_name,
                        display_name_updated_at = NOW(),
                        joined_at = group_members.joined_at
                    """,
                    (group_id, user_id, normalized),
                )

    def fetch_group_languages(self, group_id: str) -> List[str]:
        query = sql.SQL(
            """
            SELECT lang_code
            FROM group_languages
            WHERE group_id = %s
            ORDER BY lang_code
            """
        )
        with self._client.cursor() as cur:
            cur.execute(query, (group_id,))
            rows = cur.fetchall()
        return [row[0] for row in rows]

    def fetch_group_language_records(self, group_id: str) -> List[Tuple[str, str]]:
        """group_languages の lang_code と lang_name を、言語コード順で返す。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT lang_code, lang_name
                    FROM group_languages
                    WHERE group_id = %s
                    ORDER BY lang_code
                    """,
                    (group_id,),
                )
                rows = cur.fetchall()
        except errors.UndefinedColumn:
            return [(code, "") for code in self.fetch_group_languages(group_id)]
        records: List[Tuple[str, str]] = []
        for row in rows:
            if not row or not row[0]:
                continue
            name = row[1] if len(row) > 1 and row[1] else ""
            records.append((row[0], name))
        return records

    def fetch_recent_messages(self, group_id: str, limit: int) -> List[ContextMessage]:
        started = time.perf_counter()
        try:
            return self._fetch_recent_messages_once(group_id, limit)
        finally:
            self._log_db_step("fetch_recent_messages", started, group_id)

    def _fetch_recent_messages_once(self, group_id: str, limit: int) -> List[ContextMessage]:
        rows = []
        try:
            query = sql.SQL(
                """
                SELECT sender_name, text, timestamp, is_encrypted, encrypted_body
                FROM messages
                WHERE group_id = %s
                ORDER BY timestamp DESC
                LIMIT %s
                """
            )
            with self._client.cursor() as cur:
                cur.execute(query, (group_id, limit))
                rows = cur.fetchall()
            messages = [
                ContextMessage(
                    sender_name=row[0],
                    text=self._restore_message_text(row[1], bool(row[3]), row[4]),
                    timestamp=row[2],
                )
                for row in rows
            ]
        except errors.UndefinedColumn:
            query = sql.SQL(
                """
                SELECT sender_name, text, timestamp
                FROM messages
                WHERE group_id = %s
                ORDER BY timestamp DESC
                LIMIT %s
                """
            )
            with self._client.cursor() as cur:
                cur.execute(query, (group_id, limit))
                rows = cur.fetchall()
            messages = [ContextMessage(sender_name=row[0], text=row[1], timestamp=row[2]) for row in rows]
        messages.reverse()
        return messages

    def fetch_private_conversation(self, user_id: str, limit: int) -> List[ConversationMessage]:
        rows = []
        try:
            query = sql.SQL(
                """
                SELECT sender_name, text, timestamp, COALESCE(message_role, 'user'), is_encrypted, encrypted_body
                FROM messages
                WHERE group_id = %s
                ORDER BY timestamp DESC
                LIMIT %s
                """
            )
            with self._client.cursor() as cur:
                cur.execute(query, (user_id, limit))
                rows = cur.fetchall()
            history = [
                ConversationMessage(
                    role=(row[3] or "user"),
                    sender_name=row[0] or "",
                    text=self._restore_message_text(
                        row[1] or "",
                        bool(row[4]) if len(row) > 4 else False,
                        row[5] if len(row) > 5 else None,
                    ),
                    timestamp=row[2],
                )
                for row in rows
            ]
        except errors.UndefinedColumn:
            query = sql.SQL(
                """
                SELECT sender_name, text, timestamp, COALESCE(message_role, 'user')
                FROM messages
                WHERE group_id = %s
                ORDER BY timestamp DESC
                LIMIT %s
                """
            )
            with self._client.cursor() as cur:
                cur.execute(query, (user_id, limit))
                rows = cur.fetchall()
            history = [
                ConversationMessage(
                    role=(row[3] or "user"),
                    sender_name=row[0] or "",
                    text=row[1] or "",
                    timestamp=row[2],
                )
                for row in rows
            ]
        history.reverse()
        return history

    def insert_message(self, message: StoredMessage) -> None:
        text_to_store = message.text
        encrypted_body = message.encrypted_body
        is_encrypted = bool(message.is_encrypted)
        encryption_version = message.encryption_version
        if not is_encrypted and self._should_encrypt_group_message(message.group_id):
            try:
                encrypted_body = encrypt_text(message.text, key_secret=self._message_encryption_key)
                text_to_store = "[encrypted]"
                is_encrypted = True
                encryption_version = self._message_encryption_version
            except Exception:
                logger.warning("Failed to encrypt message; fallback to plain text", exc_info=True)
                encrypted_body = None
                is_encrypted = False
                encryption_version = None

        ts = message.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        try:
            query = sql.SQL(
                """
                INSERT INTO messages (
                    group_id, user_id, sender_name, text, timestamp, is_encrypted, encrypted_body, encryption_version, message_role
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """
            )
            with self._client.cursor() as cur:
                cur.execute(
                    query,
                    (
                        message.group_id,
                        message.user_id,
                        message.sender_name,
                        text_to_store,
                        ts,
                        is_encrypted,
                        encrypted_body,
                        encryption_version,
                        message.message_role or "user",
                    ),
                )
        except errors.UndefinedColumn:
            # 後方互換: 暗号化カラム未導入環境では従来挙動で保存
            query = sql.SQL(
                """
                INSERT INTO messages (group_id, user_id, sender_name, text, timestamp, message_role)
                VALUES (%s, %s, %s, %s, %s, %s)
                """
            )
            with self._client.cursor() as cur:
                cur.execute(
                    query,
                    (
                        message.group_id,
                        message.user_id,
                        message.sender_name,
                        message.text,
                        ts,
                        message.message_role or "user",
                    ),
                )

    def record_language_prompt(self, group_id: str) -> Optional[str]:
        query = sql.SQL(
            """
            INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at, last_prompted_at)
            VALUES (%s, %s, %s, NOW(), NOW())
            ON CONFLICT (group_id, user_id)
            DO UPDATE SET last_prompted_at = NOW(), last_completed_at = NULL
            RETURNING last_prompted_at
            """
        )
        with self._client.cursor() as cur:
            cur.execute(query, (group_id, GROUP_LANG_MARKER, GROUP_LANG_MARKER))
            row = cur.fetchone()
        return _language_prompt_stamp(row[0]) if row else None

    def try_complete_group_languages(
        self,
        group_id: str,
        languages: Sequence[Tuple[str, str]],
        issued_at: Optional[str] = None,
    ) -> LanguagePromptResult:
        normalized = self._normalize_languages(languages)
        # 上限を超えた確認は先頭だけ保存しない。ゲートの前に戻す
        if len(normalized) > self._max_group_languages:
            raise ValueError("language count exceeds the absolute cap")
        limited = normalized
        with self._client.connection() as conn:
            with conn.cursor() as cur:
                outcome = self._language_prompt_gate(cur, group_id, issued_at)
                if outcome is not None:
                    return outcome

                cur.execute("DELETE FROM group_languages WHERE group_id = %s", (group_id,))
                if limited:
                    cur.executemany(
                        """
                        INSERT INTO group_languages (group_id, lang_code, lang_name)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (group_id, lang_code) DO UPDATE SET lang_name = EXCLUDED.lang_name
                        """,
                        [(group_id, code, name) for code, name in limited],
                    )

                cur.execute(
                    """
                    UPDATE group_members
                    SET last_completed_at = NOW()
                    WHERE group_id = %s AND user_id = %s
                    """,
                    (group_id, GROUP_LANG_MARKER),
                )
        self._invalidate_group_runtime(group_id)
        return LanguagePromptResult("applied")

    def try_cancel_language_prompt(self, group_id: str, issued_at: Optional[str] = None) -> LanguagePromptResult:
        with self._client.connection() as conn:
            with conn.cursor() as cur:
                outcome = self._language_prompt_gate(cur, group_id, issued_at)
                if outcome is not None:
                    return outcome
                cur.execute(
                    """
                    UPDATE group_members
                    SET last_completed_at = NOW()
                    WHERE group_id = %s AND user_id = %s
                    """,
                    (group_id, GROUP_LANG_MARKER),
                )
        self._invalidate_group_runtime(group_id)
        return LanguagePromptResult("applied")

    def try_apply_destructive_change(
        self,
        group_id: str,
        issued_at: Optional[str],
        *,
        op: str,
        languages: Sequence[Tuple[str, str]] = (),
        add: Sequence[Tuple[str, str]] = (),
        remove: Sequence[str] = (),
        enable: Optional[bool] = None,
    ) -> LanguagePromptResult:
        """確認の検証と言語保存を一つのトランザクションにする。

        保存が失敗したら確認の消費も戻る。再タップと Webhook の再送が同じボタンを使える。
        """

        with self._client.connection() as conn:
            with conn.cursor() as cur:
                outcome = self._language_prompt_gate(cur, group_id, issued_at)
                if outcome is not None:
                    return outcome
                self._write_destructive_change(
                    cur,
                    group_id,
                    op=op,
                    languages=languages,
                    add=add,
                    remove=remove,
                    enable=enable,
                )
        self._invalidate_group_runtime(group_id)
        return LanguagePromptResult("applied")

    def _write_destructive_change(  # pylint: disable=too-many-arguments,too-many-branches
        self,
        cur,
        group_id: str,
        *,
        op: str,
        languages: Sequence[Tuple[str, str]],
        add: Sequence[Tuple[str, str]],
        remove: Sequence[str],
        enable: Optional[bool],
    ) -> None:
        """呼び出し側のカーソルで言語を書き、確認を閉じる。"""

        if op == "reset":
            cur.execute("DELETE FROM group_languages WHERE group_id = %s", (group_id,))
            cur.execute(
                "UPDATE group_members SET last_prompted_at = NULL, last_completed_at = NULL WHERE group_id = %s",
                (group_id,),
            )
            cur.execute(_TRANSLATION_ENABLED_KEEP_PAUSE_SQL, (group_id, False))
            return
        if op == "set":
            normalized = self._normalize_languages(languages)
            if len(normalized) > self._max_group_languages:
                raise ValueError("language count exceeds the absolute cap")
            cur.execute("DELETE FROM group_languages WHERE group_id = %s", (group_id,))
            if normalized:
                cur.executemany(
                    _UPSERT_GROUP_LANGUAGE_SQL,
                    [(group_id, code, name) for code, name in normalized],
                )
        elif op == "rm":
            codes = list({(code or "").lower() for code in remove if code})
            if codes:
                cur.execute(
                    "DELETE FROM group_languages WHERE group_id = %s AND lang_code = ANY(%s)",
                    (group_id, codes),
                )
        elif op == "ap":
            remove_codes = list({(code or "").lower() for code in remove if code})
            normalized_add = self._normalize_languages(add)
            if remove_codes:
                cur.execute(
                    "DELETE FROM group_languages WHERE group_id = %s AND lang_code = ANY(%s)",
                    (group_id, remove_codes),
                )
            if normalized_add:
                cur.executemany(
                    _UPSERT_GROUP_LANGUAGE_SQL,
                    [(group_id, code, name) for code, name in normalized_add],
                )
        else:
            raise ValueError(f"unknown destructive op: {op}")
        if enable is not None:
            cur.execute(_TRANSLATION_ENABLED_KEEP_PAUSE_SQL, (group_id, enable))
        cur.execute(
            """
            UPDATE group_members
            SET last_completed_at = NOW()
            WHERE group_id = %s AND user_id = %s
            """,
            (group_id, GROUP_LANG_MARKER),
        )

    def _language_prompt_gate(self, cur, group_id: str, issued_at: Optional[str]) -> Optional[LanguagePromptResult]:
        """開いている確認だけを通す。世代が違うボタンは言語を書き換えない。"""

        cur.execute(
            """
            INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (group_id, user_id) DO NOTHING
            """,
            (group_id, GROUP_LANG_MARKER, GROUP_LANG_MARKER),
        )
        cur.execute(
            """
            SELECT last_prompted_at, last_completed_at
            FROM group_members
            WHERE group_id = %s AND user_id = %s
            FOR UPDATE
            """,
            (group_id, GROUP_LANG_MARKER),
        )
        row = cur.fetchone()
        prompted = _language_prompt_stamp(row[0]) if row else None
        completed = row[1] if row else None
        if issued_at is not None and issued_at != prompted:
            return LanguagePromptResult("stale")
        if completed:
            return LanguagePromptResult("duplicate")
        return None

    def seal_language_prompt(self, group_id: str) -> None:
        """選択が同じ保存でも、確認を閉じて翻訳をオンに戻す。"""

        self.finalize_web_language_save(group_id)

    def finalize_web_language_save(
        self,
        group_id: str,
        languages: Optional[Sequence[Tuple[str, str]]] = None,
    ) -> None:
        """ウェブ保存の確定。言語の入れ替え、翻訳オン、確認のクローズを一つにする。

        languages が None のときは言語行を書き換えない。変更があっても無くても、
        開いているチャット確認を閉じ、propose が止めた翻訳を同じトランザクションで戻す。
        """

        normalized = None if languages is None else self._normalize_languages(languages)
        if normalized is not None and len(normalized) > self._max_group_languages:
            raise ValueError("language count exceeds the absolute cap")
        with self._client.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    if normalized is not None:
                        cur.execute("DELETE FROM group_languages WHERE group_id = %s", (group_id,))
                        if normalized:
                            cur.executemany(
                                _UPSERT_GROUP_LANGUAGE_SQL,
                                [(group_id, code, name) for code, name in normalized],
                            )
                    self._enable_translation_and_seal_prompt(cur, group_id)
        self._invalidate_group_runtime(group_id)

    def add_group_languages(self, group_id: str, languages: Sequence[Tuple[str, str]]) -> None:
        if not languages:
            return
        existing = self.fetch_group_languages(group_id)
        normalized = self._normalize_languages(languages, existing)
        # 収まりきらない追加は、一部だけ入れずに戻す
        if len(existing) + len(normalized) > self._max_group_languages:
            logger.info(
                "Language add skipped due to limit",
                extra={"group_id": group_id, "requested": [code for code, _ in languages]},
            )
            return
        limited = normalized
        if not limited:
            return
        # 挿入と確認の無効化は同じトランザクション。挿入に失敗したら確認は開いたまま
        with self._client.connection() as conn, conn.cursor() as cur:
            cur.executemany(
                _UPSERT_GROUP_LANGUAGE_SQL,
                [(group_id, code, name) for code, name in limited],
            )
            self._enable_translation_and_seal_prompt(cur, group_id)
        self._invalidate_group_runtime(group_id)

    def _enable_translation_and_seal_prompt(self, cur, group_id: str) -> None:
        """翻訳をオンにし、開いている確認を呼び出し側のトランザクションで閉じる。"""

        cur.execute(_TRANSLATION_ENABLED_KEEP_PAUSE_SQL, (group_id, True))
        cur.execute(
            _SEAL_LANGUAGE_PROMPT_SQL,
            (group_id, GROUP_LANG_MARKER, GROUP_LANG_MARKER),
        )

    def replace_group_languages(self, group_id: str, languages: Sequence[Tuple[str, str]]) -> None:
        """グループの言語を指定の集合だけにし、翻訳はオンのままにする。

        削除と挿入を別々に確定すると、挿入の一時失敗で言語が空になる。
        翻訳オンの更新も同じトランザクションに含め、失敗時は言語も翻訳状態も戻す。
        """
        # 言語の挿入に失敗したときは、翻訳オンも確認のクローズも戻る
        self.finalize_web_language_save(group_id, languages)

    def apply_language_changes(
        self,
        group_id: str,
        add: Sequence[Tuple[str, str]],
        remove: Sequence[str],
    ) -> None:
        """追加と削除を一つのトランザクションで適用する。

        削除だけ確定したあとに追加が失敗すると、外した言語が戻らない。
        """
        remove_codes: List[str] = []
        seen: set[str] = set()
        for code in remove:
            lowered = (code or "").lower()
            if not lowered or lowered in seen:
                continue
            seen.add(lowered)
            remove_codes.append(lowered)
        normalized_add = self._normalize_languages(add)
        if not remove_codes and not normalized_add:
            return
        existing = {code.lower() for code in self.fetch_group_languages(group_id)}
        resulting = (existing - set(remove_codes)) | {code for code, _name in normalized_add}
        if len(resulting) > self._max_group_languages:
            raise ValueError("language count exceeds the absolute cap")
        with self._client.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    if remove_codes:
                        cur.execute(
                            "DELETE FROM group_languages WHERE group_id = %s AND lang_code = ANY(%s)",
                            (group_id, remove_codes),
                        )
                    if normalized_add:
                        cur.executemany(
                            _UPSERT_GROUP_LANGUAGE_SQL,
                            [(group_id, code, name) for code, name in normalized_add],
                        )
        self._invalidate_group_runtime(group_id)

    def remove_group_languages(self, group_id: str, lang_codes: Sequence[str]) -> None:
        if not lang_codes:
            return
        with self._client.cursor() as cur:
            cur.execute(
                "DELETE FROM group_languages WHERE group_id = %s AND lang_code = ANY(%s)",
                (group_id, list({code.lower() for code in lang_codes})),
            )
        self._invalidate_group_runtime(group_id)

    def shrink_group_languages(self, group_id: str, keep_limit: int) -> List[str]:
        """古い登録順で言語を絞り込む。削除した言語コードを返す。"""
        if keep_limit < 0:
            keep_limit = 0
        with self._client.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT lang_code
                    FROM group_languages
                    WHERE group_id = %s
                    ORDER BY created_at ASC, lang_code ASC
                    """,
                    (group_id,),
                )
                rows = cur.fetchall()
                all_codes = [row[0] for row in rows if row and row[0]]
                if len(all_codes) <= keep_limit:
                    return []

                remove_codes = all_codes[keep_limit:]
                cur.execute(
                    "DELETE FROM group_languages WHERE group_id = %s AND lang_code = ANY(%s)",
                    (group_id, remove_codes),
                )
                self._invalidate_group_runtime(group_id)
                return remove_codes

    def set_translation_enabled(self, group_id: str, enabled: bool, *, keep_pause_reason: bool = False) -> None:
        statement = _TRANSLATION_ENABLED_KEEP_PAUSE_SQL if keep_pause_reason else _TRANSLATION_ENABLED_SQL
        try:
            with self._client.cursor() as cur:
                cur.execute(statement, (group_id, enabled))
        except errors.UndefinedColumn:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_settings (group_id, translation_enabled)
                    VALUES (%s, %s)
                    ON CONFLICT (group_id)
                    DO UPDATE SET translation_enabled = EXCLUDED.translation_enabled, updated_at = NOW()
                    """,
                    (group_id, enabled),
                )
        except errors.UndefinedTable:
            # 後方互換: group_settings が未作成でも致命的エラーにしない
            logger.warning(
                "group_settings table missing; skip persisting translation_enabled",
                extra={"group_id": group_id},
            )
            return
        self._invalidate_group_runtime(group_id)

    def set_translation_pause_state(self, group_id: str, *, enabled: bool, reason: Optional[str]) -> None:
        """停止フラグと理由を同じ文で書く。理由の種類は呼び出し側の遷移が決める。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_settings (group_id, translation_enabled, translation_paused_reason, updated_at)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (group_id)
                    DO UPDATE SET
                        translation_enabled = EXCLUDED.translation_enabled,
                        translation_paused_reason = EXCLUDED.translation_paused_reason,
                        updated_at = NOW()
                    """,
                    (group_id, enabled, reason),
                )
            self._invalidate_group_runtime(group_id)
        except errors.CheckViolation:
            # billing を許す制約が未適用の間は、手動停止と区別できないので書かない。
            logger.warning(
                "translation_paused_reason rejected; apply the billing pause migration",
                extra={"group_id": group_id, "reason": reason},
            )
        except errors.UndefinedColumn:
            self.set_translation_enabled(group_id, enabled)
        except errors.UndefinedTable:
            logger.warning("group_settings table missing; skip persisting pause state", extra={"group_id": group_id})

    def set_translation_paused_by_quota(self, group_id: str) -> None:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_settings (group_id, translation_enabled, translation_paused_reason, updated_at)
                    VALUES (%s, FALSE, 'quota', NOW())
                    ON CONFLICT (group_id)
                    DO UPDATE SET
                        translation_enabled = FALSE,
                        translation_paused_reason = 'quota',
                        updated_at = NOW()
                    """,
                    (group_id,),
                )
            self._invalidate_group_runtime(group_id)
        except errors.UndefinedColumn:
            self.set_translation_enabled(group_id, False)
        except errors.UndefinedTable:
            logger.warning("group_settings table missing; skip persisting quota pause", extra={"group_id": group_id})

    def upsert_group_name(self, group_id: str, group_name: str) -> None:
        """グループ名を保存する。既存の translation_enabled 値は維持する。"""
        if not group_name:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_settings (group_id, translation_enabled, group_name, updated_at)
                    VALUES (%s, TRUE, %s, NOW())
                    ON CONFLICT (group_id)
                    DO UPDATE SET group_name = EXCLUDED.group_name, updated_at = NOW()
                    """,
                    (group_id, group_name),
                )
        except errors.UndefinedColumn:
            logger.warning("group_name column missing; skip persisting group name", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_settings table missing; skip persisting group name", extra={"group_id": group_id})

    def get_total_distinct_users(self) -> int:
        """実ユーザーの累計人数を取得する。"""
        query = sql.SQL(
            """
            SELECT COUNT(DISTINCT user_id)::bigint
            FROM group_members
            WHERE user_id NOT IN (%s, %s)
            """
        )
        with self._client.cursor() as cur:
            cur.execute(query, (BOT_JOIN_MARKER, GROUP_LANG_MARKER))
            row = cur.fetchone()
        return int(row[0]) if row else 0

    def increment_contact_rate_limit(
        self,
        ip_hash: str,
        window_start: datetime,
        prune_before: Optional[datetime] = None,
    ) -> int:
        if window_start.tzinfo is None:
            window_start = window_start.replace(tzinfo=timezone.utc)
        if prune_before and prune_before.tzinfo is None:
            prune_before = prune_before.replace(tzinfo=timezone.utc)

        try:
            with self._client.connection() as conn:
                with conn.cursor() as cur:
                    if prune_before:
                        cur.execute(
                            "DELETE FROM contact_rate_limits WHERE updated_at < %s",
                            (prune_before,),
                        )
                    cur.execute(
                        """
                        INSERT INTO contact_rate_limits (ip_hash, window_start, count, updated_at)
                        VALUES (%s, %s, 1, NOW())
                        ON CONFLICT (ip_hash, window_start)
                        DO UPDATE SET count = contact_rate_limits.count + 1, updated_at = NOW()
                        RETURNING count
                        """,
                        (ip_hash, window_start),
                    )
                    row = cur.fetchone()
            return int(row[0]) if row else 0
        except errors.UndefinedTable:
            logger.warning("contact_rate_limits table missing; skip contact rate limit", extra={"ip_hash": ip_hash})
            return 0

    # === Stripe usage/subscription helpers ===
    def increment_usage(self, group_id: str, period_key: str, increment: int = 1) -> int:
        query = sql.SQL(
            """
            INSERT INTO group_usage_counters (group_id, period_key, translation_count, created_at, updated_at)
            VALUES (%s, %s, %s, NOW(), NOW())
            ON CONFLICT (group_id, period_key)
            DO UPDATE SET translation_count = group_usage_counters.translation_count + EXCLUDED.translation_count,
                          updated_at = NOW()
            RETURNING translation_count
            """
        )
        try:
            with self._client.cursor() as cur:
                cur.execute(query, (group_id, period_key, increment))
                row = cur.fetchone()
                return int(row[0]) if row else 0
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; usage not tracked", extra={"group_id": group_id})
            return 0

    def get_usage(self, group_id: str, period_key: str) -> int:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    "SELECT translation_count FROM group_usage_counters WHERE group_id = %s AND period_key = %s",
                    (group_id, period_key),
                )
                row = cur.fetchone()
                return int(row[0]) if row else 0
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; usage not tracked", extra={"group_id": group_id})
            return 0

    def get_limit_notice_plan(self, group_id: str, period_key: str) -> Optional[str]:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    "SELECT limit_notice_plan FROM group_usage_counters WHERE group_id = %s AND period_key = %s",
                    (group_id, period_key),
                )
                row = cur.fetchone()
                return row[0] if row else None
        except errors.UndefinedColumn:
            logger.warning("limit_notice_plan column missing; treating as no notice", extra={"group_id": group_id})
            return None
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; treating as no notice", extra={"group_id": group_id})
            return None

    def reserve_quota_slot(
        self,
        *,
        group_id: str,
        period_key: str,
        plan_key: str,
        stop_translation_on_limit: bool,
        limit: int,
        increment: int,
    ) -> QuotaDecision:
        # 上限の増減はキャッシュしない。このロック付き更新が翻訳前の正とする。
        started = time.perf_counter()
        try:
            return self._reserve_quota_slot_once(
                group_id=group_id,
                period_key=period_key,
                plan_key=plan_key,
                stop_translation_on_limit=stop_translation_on_limit,
                limit=limit,
                increment=increment,
            )
        finally:
            self._log_db_step("reserve_quota", started, group_id)

    def _reserve_quota_slot_once(
        self,
        *,
        group_id: str,
        period_key: str,
        plan_key: str,
        stop_translation_on_limit: bool,
        limit: int,
        increment: int,
    ) -> QuotaDecision:
        with self._client.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT translation_count, limit_notice_plan
                    FROM group_usage_counters
                    WHERE group_id = %s AND period_key = %s
                    FOR UPDATE
                    """,
                    (group_id, period_key),
                )
                row = cur.fetchone()
                current_usage = int(row[0]) if row else 0
                notice_plan = row[1] if row else None

                if current_usage >= limit:
                    usage_after = current_usage
                    allowed = False
                else:
                    cur.execute(
                        """
                        INSERT INTO group_usage_counters (group_id, period_key, translation_count, created_at, updated_at)
                        VALUES (%s, %s, %s, NOW(), NOW())
                        ON CONFLICT (group_id, period_key)
                        DO UPDATE SET
                            translation_count = group_usage_counters.translation_count + EXCLUDED.translation_count,
                            updated_at = NOW()
                        RETURNING translation_count
                        """,
                        (group_id, period_key, increment),
                    )
                    usage_after_row = cur.fetchone()
                    usage_after = int(usage_after_row[0]) if usage_after_row else current_usage
                    allowed = usage_after <= limit

                # 通知フラグの確定は送信直前の claim に任せる。
                # ここで先に書くと、送信前に記録され、停止メッセージが notify=False になる。
                return QuotaDecision(
                    allowed=allowed,
                    should_notify=quota_should_notify(
                        allowed=allowed,
                        usage=usage_after,
                        limit=limit,
                        notice_plan=notice_plan,
                        plan_key=plan_key,
                        stop_translation_on_limit=stop_translation_on_limit,
                    ),
                    stop_translation=stop_translation_on_limit and not allowed,
                    usage=usage_after,
                    limit=limit,
                    period_key=period_key,
                    plan_key=plan_key,
                )

    def claim_limit_notice_plan(self, group_id: str, period_key: str, plan: str) -> bool:
        """未記録のときだけ上限通知の権利を取る。同時実行でも成功は1件。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_usage_counters (
                        group_id, period_key, translation_count, limit_notice_plan, created_at, updated_at
                    )
                    VALUES (%s, %s, 0, %s, NOW(), NOW())
                    ON CONFLICT (group_id, period_key)
                    DO UPDATE SET
                        limit_notice_plan = EXCLUDED.limit_notice_plan,
                        updated_at = NOW()
                    WHERE group_usage_counters.limit_notice_plan IS DISTINCT FROM EXCLUDED.limit_notice_plan
                    RETURNING limit_notice_plan
                    """,
                    (group_id, period_key, plan),
                )
                return cur.fetchone() is not None
        except errors.UndefinedColumn:
            logger.warning("limit_notice_plan column missing; skip claiming notice", extra={"group_id": group_id})
            return False
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip claiming notice", extra={"group_id": group_id})
            return False

    def release_limit_notice_plan(self, group_id: str, period_key: str, plan: str) -> None:
        """送信に失敗した claim だけを戻し、次のメッセージで再通知できるようにする。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_usage_counters
                    SET limit_notice_plan = NULL, updated_at = NOW()
                    WHERE group_id = %s AND period_key = %s AND limit_notice_plan = %s
                    """,
                    (group_id, period_key, plan),
                )
        except errors.UndefinedColumn:
            logger.warning("limit_notice_plan column missing; skip releasing notice", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip releasing notice", extra={"group_id": group_id})

    def set_limit_notice_plan(self, group_id: str, period_key: str, plan: str) -> None:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_usage_counters (group_id, period_key, translation_count, limit_notice_plan, created_at, updated_at)
                    VALUES (%s, %s, 0, %s, NOW(), NOW())
                    ON CONFLICT (group_id, period_key)
                    DO UPDATE SET limit_notice_plan = EXCLUDED.limit_notice_plan, updated_at = NOW()
                    """,
                    (group_id, period_key, plan),
                )
        except errors.UndefinedColumn:
            logger.warning("limit_notice_plan column missing; skip setting notice plan", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip setting notice plan", extra={"group_id": group_id})

    def claim_approaching_notice(self, group_id: str, period_key: str) -> bool:
        """事前案内をこの周期でまだ出していなければ確保する。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_usage_counters (
                        group_id, period_key, translation_count, approaching_notice_sent, created_at, updated_at
                    )
                    VALUES (%s, %s, 0, TRUE, NOW(), NOW())
                    ON CONFLICT (group_id, period_key)
                    DO UPDATE SET
                        approaching_notice_sent = TRUE,
                        updated_at = NOW()
                    WHERE group_usage_counters.approaching_notice_sent IS NOT TRUE
                    RETURNING group_id
                    """,
                    (group_id, period_key),
                )
                return cur.fetchone() is not None
        except errors.UndefinedColumn:
            logger.warning("approaching_notice_sent column missing; using local claim", extra={"group_id": group_id})
            return _claim_local(("approaching", group_id, period_key))
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip approaching notice", extra={"group_id": group_id})
            return False

    def claim_quota_mention_reminder(self, group_id: str, period_key: str, on_date: str) -> bool:
        """停止中メンションへの再案内を、UTC日ごとに1回だけ確保する。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_usage_counters (
                        group_id, period_key, translation_count, quota_mention_reminder_on, created_at, updated_at
                    )
                    VALUES (%s, %s, 0, %s, NOW(), NOW())
                    ON CONFLICT (group_id, period_key)
                    DO UPDATE SET
                        quota_mention_reminder_on = EXCLUDED.quota_mention_reminder_on,
                        updated_at = NOW()
                    WHERE group_usage_counters.quota_mention_reminder_on IS DISTINCT FROM EXCLUDED.quota_mention_reminder_on
                    RETURNING group_id
                    """,
                    (group_id, period_key, on_date),
                )
                return cur.fetchone() is not None
        except errors.UndefinedColumn:
            logger.warning(
                "quota_mention_reminder_on column missing; using local claim",
                extra={"group_id": group_id},
            )
            return _claim_local(("mention", group_id, period_key, on_date))
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip mention reminder", extra={"group_id": group_id})
            return False

    def release_approaching_notice(self, group_id: str, period_key: str) -> None:
        """事前案内を送れなかったとき、同じ周期でやり直せるように戻す。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_usage_counters
                    SET approaching_notice_sent = FALSE, updated_at = NOW()
                    WHERE group_id = %s AND period_key = %s
                    """,
                    (group_id, period_key),
                )
        except errors.UndefinedColumn:
            logger.warning("approaching_notice_sent column missing; releasing local claim", extra={"group_id": group_id})
            _release_local(("approaching", group_id, period_key))
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip releasing approaching notice", extra={"group_id": group_id})
        else:
            _release_local(("approaching", group_id, period_key))

    def release_quota_mention_reminder(self, group_id: str, period_key: str, on_date: str) -> None:
        """その日の再案内を送れなかったとき、同じUTC日にやり直せるように戻す。"""

        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_usage_counters
                    SET quota_mention_reminder_on = NULL, updated_at = NOW()
                    WHERE group_id = %s
                      AND period_key = %s
                      AND quota_mention_reminder_on = %s
                    """,
                    (group_id, period_key, on_date),
                )
        except errors.UndefinedColumn:
            logger.warning(
                "quota_mention_reminder_on column missing; releasing local claim",
                extra={"group_id": group_id},
            )
            _release_local(("mention", group_id, period_key, on_date))
        except errors.UndefinedTable:
            logger.warning(
                "group_usage_counters table missing; skip releasing mention reminder",
                extra={"group_id": group_id},
            )
        else:
            _release_local(("mention", group_id, period_key, on_date))

    def reset_limit_notice_plan(self, group_id: str) -> None:
        """退会時などに上限通知フラグをリセットする。"""
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_usage_counters
                    SET limit_notice_plan = NULL, updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
        except errors.UndefinedColumn:
            logger.warning("limit_notice_plan column missing; skip resetting notice plan", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_usage_counters table missing; skip resetting notice plan", extra={"group_id": group_id})

    def get_subscription_status(self, group_id: str) -> Optional[str]:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    "SELECT status FROM group_subscriptions WHERE group_id = %s",
                    (group_id,),
                )
                row = cur.fetchone()
                return row[0] if row else None
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; subscription not tracked", extra={"group_id": group_id})
            return None

    def get_subscription_period(
        self, group_id: str
    ) -> Tuple[Optional[str], Optional[datetime], Optional[datetime]]:
        """サブスクのステータスと当期の開始/終了を取得する。未課金の場合は (None, None, None)。"""
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT status, current_period_start, current_period_end
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                if not row:
                    return (None, None, None)
                status, period_start, period_end = row
                return (status, period_start, period_end)
        except errors.UndefinedColumn:
            # current_period_start 未導入環境の後方互換
            try:
                with self._client.cursor() as cur:
                    cur.execute(
                        "SELECT status, NULL::timestamptz AS period_start, current_period_end FROM group_subscriptions WHERE group_id = %s",
                        (group_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        return (None, None, None)
                    status, period_start, period_end = row
                    return (status, period_start, period_end)
            except Exception:  # pylint: disable=broad-except
                logger.warning(
                    "group_subscriptions table missing columns; subscription period unavailable", extra={"group_id": group_id}
                )
                return (None, None, None)
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; subscription not tracked", extra={"group_id": group_id})
            return (None, None, None)

    def get_subscription_plan(
        self, group_id: str
    ) -> Tuple[
        Optional[str],
        str,
        str,
        bool,
        Optional[str],
        Optional[datetime],
        Optional[datetime],
        Optional[int],
        Optional[str],
        Optional[datetime],
    ]:
        """購読状態とプラン情報を取得する。"""
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        status,
                        COALESCE(entitlement_plan, 'free'),
                        COALESCE(billing_interval, 'month'),
                        COALESCE(is_grandfathered, FALSE),
                        stripe_price_id,
                        current_period_start,
                        current_period_end,
                        quota_anchor_day,
                        scheduled_target_price_id,
                        scheduled_effective_at
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                if not row:
                    return (None, FREE_PLAN, "month", False, None, None, None, None, None, None)
                return (
                    row[0],
                    (row[1] or FREE_PLAN),
                    (row[2] or "month"),
                    bool(row[3]),
                    row[4],
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                )
        except errors.UndefinedColumn:
            status, period_start, period_end = self.get_subscription_period(group_id)
            legacy_plan = PRO_PLAN if status in {"active", "trialing"} else FREE_PLAN
            legacy_interval = "legacy_month" if legacy_plan == PRO_PLAN else "month"
            legacy_grandfathered = legacy_plan == PRO_PLAN
            return (
                status,
                legacy_plan,
                legacy_interval,
                legacy_grandfathered,
                None,
                period_start,
                period_end,
                period_start.day if period_start else None,
                None,
                None,
            )
        except errors.UndefinedTable:
            return (None, FREE_PLAN, "month", False, None, None, None, None, None, None)

    def get_subscription_detail(self, group_id: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Stripe 顧客/サブスク ID とステータスを取得する。"""
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT stripe_customer_id, stripe_subscription_id, status
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                if not row:
                    return (None, None, None)
                return row[0], row[1], row[2]
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; subscription detail unavailable", extra={"group_id": group_id})
            return (None, None, None)

    def get_billing_owner_user_id(self, group_id: str) -> Optional[str]:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT billing_owner_user_id
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                return (row[0] or "").strip() or None
        except errors.UndefinedColumn:
            return None
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; billing owner unavailable", extra={"group_id": group_id})
            return None

    def is_billing_owner_lost(self, group_id: str) -> bool:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT billing_owner_lost_at IS NOT NULL
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                return bool(row and row[0])
        except errors.UndefinedColumn:
            return False
        except errors.UndefinedTable:
            return False

    def get_renewal_reservation(
        self, group_id: str
    ) -> Tuple[bool, Optional[str], Optional[str], Optional[str], Optional[datetime], Optional[str], Optional[str], Optional[str]]:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        billing_owner_lost_at IS NOT NULL,
                        renewal_owner_user_id,
                        renewal_stripe_customer_id,
                        renewal_subscription_schedule_id,
                        renewal_effective_at,
                        renewal_price_id,
                        renewal_plan,
                        renewal_billing_interval
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                if not row:
                    return (False, None, None, None, None, None, None, None)
                return (
                    bool(row[0]),
                    (row[1] or "").strip() or None,
                    (row[2] or "").strip() or None,
                    (row[3] or "").strip() or None,
                    row[4],
                    (row[5] or "").strip() or None,
                    (row[6] or "").strip() or None,
                    (row[7] or "").strip() or None,
                )
        except errors.UndefinedColumn:
            return (False, None, None, None, None, None, None, None)
        except errors.UndefinedTable:
            return (False, None, None, None, None, None, None, None)

    def get_billing_owner_claim_state(
        self, group_id: str
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[datetime], Optional[datetime]]:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        billing_owner_user_id,
                        pending_billing_owner_user_id,
                        pending_billing_owner_subscription_id,
                        pending_billing_owner_expires_at,
                        pending_billing_owner_created_at
                    FROM group_subscriptions
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
                row = cur.fetchone()
                if not row:
                    return (None, None, None, None, None)
                return (
                    (row[0] or "").strip() or None,
                    (row[1] or "").strip() or None,
                    (row[2] or "").strip() or None,
                    row[3],
                    row[4],
                )
        except errors.UndefinedColumn:
            return (self.get_billing_owner_user_id(group_id), None, None, None, None)
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; billing owner claim state unavailable", extra={"group_id": group_id})
            return (None, None, None, None, None)

    def set_billing_owner_user_id(self, group_id: str, user_id: str) -> None:
        if not group_id or not user_id:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET billing_owner_user_id = %s, updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (user_id, group_id),
                )
        except errors.UndefinedColumn:
            logger.warning("billing_owner_user_id column missing; cannot update owner", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot update owner", extra={"group_id": group_id})

    def set_pending_billing_owner_claim(self, group_id: str, user_id: str, subscription_id: str, expires_at: datetime) -> None:
        if not group_id or not user_id or not subscription_id or not expires_at:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET
                        pending_billing_owner_user_id = %s,
                        pending_billing_owner_subscription_id = %s,
                        pending_billing_owner_expires_at = %s,
                        pending_billing_owner_created_at = NOW(),
                        updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (user_id, subscription_id, expires_at, group_id),
                )
        except errors.UndefinedColumn:
            logger.warning("pending billing owner columns missing; cannot set claim", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot set pending claim", extra={"group_id": group_id})

    def clear_pending_billing_owner_claim(self, group_id: str) -> None:
        if not group_id:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET
                        pending_billing_owner_user_id = NULL,
                        pending_billing_owner_subscription_id = NULL,
                        pending_billing_owner_expires_at = NULL,
                        pending_billing_owner_created_at = NULL,
                        updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
        except errors.UndefinedColumn:
            logger.warning("pending billing owner columns missing; cannot clear claim", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot clear pending claim", extra={"group_id": group_id})

    def confirm_pending_billing_owner_claim(self, group_id: str, subscription_id: str, confirmed_user_id: str) -> None:
        if not group_id or not subscription_id or not confirmed_user_id:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET
                        billing_owner_user_id = %s,
                        pending_billing_owner_user_id = NULL,
                        pending_billing_owner_subscription_id = NULL,
                        pending_billing_owner_expires_at = NULL,
                        pending_billing_owner_created_at = NULL,
                        updated_at = NOW()
                    WHERE
                        group_id = %s
                        AND stripe_subscription_id = %s
                        AND billing_owner_user_id IS NULL
                    """,
                    (confirmed_user_id, group_id, subscription_id),
                )
        except errors.UndefinedColumn:
            logger.warning("pending billing owner columns missing; cannot confirm claim", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot confirm pending claim", extra={"group_id": group_id})

    def upsert_subscription(
        self,
        group_id: str,
        stripe_customer_id: str,
        stripe_subscription_id: str,
        status: str,
        current_period_start: Optional[datetime],
        current_period_end: Optional[datetime],
        *,
        stripe_price_id: Optional[str] = None,
        entitlement_plan: str = "free",
        billing_interval: str = "month",
        is_grandfathered: bool = False,
        quota_anchor_day: Optional[int] = None,
        scheduled_target_price_id: Optional[str] = None,
        scheduled_effective_at: Optional[datetime] = None,
        billing_owner_user_id: Optional[str] = None,
    ) -> None:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_subscriptions (
                        group_id,
                        stripe_customer_id,
                        stripe_subscription_id,
                        status,
                        current_period_start,
                        current_period_end,
                        stripe_price_id,
                        entitlement_plan,
                        billing_interval,
                        is_grandfathered,
                        quota_anchor_day,
                        billing_owner_user_id,
                        scheduled_target_price_id,
                        scheduled_effective_at,
                        created_at,
                        updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                    ON CONFLICT (group_id)
                    DO UPDATE SET
                        stripe_customer_id = EXCLUDED.stripe_customer_id,
                        stripe_subscription_id = EXCLUDED.stripe_subscription_id,
                        status = EXCLUDED.status,
                        current_period_start = COALESCE(EXCLUDED.current_period_start, group_subscriptions.current_period_start),
                        current_period_end = COALESCE(EXCLUDED.current_period_end, group_subscriptions.current_period_end),
                        stripe_price_id = EXCLUDED.stripe_price_id,
                        entitlement_plan = EXCLUDED.entitlement_plan,
                        billing_interval = EXCLUDED.billing_interval,
                        is_grandfathered = EXCLUDED.is_grandfathered,
                        quota_anchor_day = EXCLUDED.quota_anchor_day,
                        billing_owner_user_id = CASE
                            WHEN group_subscriptions.billing_owner_lost_at IS NOT NULL THEN
                                CASE
                                    WHEN EXCLUDED.billing_owner_user_id IS NOT NULL
                                        AND group_subscriptions.renewal_owner_user_id IS NOT NULL
                                        AND EXCLUDED.billing_owner_user_id = group_subscriptions.renewal_owner_user_id
                                    THEN EXCLUDED.billing_owner_user_id
                                    ELSE group_subscriptions.billing_owner_user_id
                                END
                            ELSE COALESCE(group_subscriptions.billing_owner_user_id, EXCLUDED.billing_owner_user_id)
                        END,
                        scheduled_target_price_id = EXCLUDED.scheduled_target_price_id,
                        scheduled_effective_at = EXCLUDED.scheduled_effective_at,
                        updated_at = NOW()
                    """,
                    (
                        group_id,
                        stripe_customer_id,
                        stripe_subscription_id,
                        status,
                        current_period_start,
                        current_period_end,
                        stripe_price_id,
                        entitlement_plan,
                        billing_interval,
                        is_grandfathered,
                        quota_anchor_day,
                        billing_owner_user_id,
                        scheduled_target_price_id,
                        scheduled_effective_at,
                    ),
                )
            self._invalidate_group_runtime(group_id)
        except errors.UndefinedColumn:
            # 後方互換: 新カラムが無い環境では旧カラムのみ更新
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO group_subscriptions (
                        group_id, stripe_customer_id, stripe_subscription_id, status, current_period_start, current_period_end, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, NOW(), NOW())
                    ON CONFLICT (group_id)
                    DO UPDATE SET
                        stripe_customer_id = EXCLUDED.stripe_customer_id,
                        stripe_subscription_id = EXCLUDED.stripe_subscription_id,
                        status = EXCLUDED.status,
                        current_period_start = EXCLUDED.current_period_start,
                        current_period_end = EXCLUDED.current_period_end,
                        updated_at = NOW()
                    """,
                    (
                        group_id,
                        stripe_customer_id,
                        stripe_subscription_id,
                        status,
                        current_period_start,
                        current_period_end,
                    ),
                )
            self._invalidate_group_runtime(group_id)
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot upsert", extra={"group_id": group_id})

    def update_subscription_status(
        self, group_id: str, status: str, current_period_end: Optional[datetime]
    ) -> None:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET status = %s, current_period_end = %s, updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (status, current_period_end, group_id),
                )
            self._invalidate_group_runtime(group_id)
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot update status", extra={"group_id": group_id})
        except Exception:
            logger.exception("Failed to set translation_enabled", extra={"group_id": group_id})
            raise

    def mark_billing_owner_left(self, group_id: str, current_period_end: Optional[datetime]) -> None:
        if not group_id:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET
                        billing_owner_user_id = NULL,
                        billing_owner_lost_at = NOW(),
                        pending_billing_owner_user_id = NULL,
                        pending_billing_owner_subscription_id = NULL,
                        pending_billing_owner_expires_at = NULL,
                        current_period_end = COALESCE(%s, current_period_end),
                        updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (current_period_end, group_id),
                )
        except errors.UndefinedColumn:
            logger.warning("billing owner lost columns missing; cannot mark owner left", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot mark owner left", extra={"group_id": group_id})

    def create_renewal_reservation(
        self,
        *,
        group_id: str,
        renewal_owner_user_id: str,
        renewal_stripe_customer_id: str,
        renewal_subscription_schedule_id: str,
        renewal_effective_at: datetime,
        renewal_price_id: str,
        renewal_plan: str,
        renewal_billing_interval: str,
        renewal_setup_session_id: str,
    ) -> bool:
        if not group_id:
            return False
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET
                        renewal_owner_user_id = %s,
                        renewal_stripe_customer_id = %s,
                        renewal_subscription_schedule_id = %s,
                        renewal_effective_at = %s,
                        renewal_price_id = %s,
                        renewal_plan = %s,
                        renewal_billing_interval = %s,
                        renewal_setup_session_id = %s,
                        updated_at = NOW()
                    WHERE
                        group_id = %s
                        AND billing_owner_lost_at IS NOT NULL
                        AND renewal_owner_user_id IS NULL
                    """,
                    (
                        renewal_owner_user_id,
                        renewal_stripe_customer_id,
                        renewal_subscription_schedule_id,
                        renewal_effective_at,
                        renewal_price_id,
                        renewal_plan,
                        renewal_billing_interval,
                        renewal_setup_session_id,
                        group_id,
                    ),
                )
                return cur.rowcount > 0
        except errors.UndefinedColumn:
            logger.warning("renewal reservation columns missing; cannot reserve renewal", extra={"group_id": group_id})
            return False
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot reserve renewal", extra={"group_id": group_id})
            return False

    def clear_renewal_reservation(self, group_id: str) -> None:
        if not group_id:
            return
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    UPDATE group_subscriptions
                    SET
                        billing_owner_lost_at = NULL,
                        renewal_owner_user_id = NULL,
                        renewal_stripe_customer_id = NULL,
                        renewal_subscription_schedule_id = NULL,
                        renewal_effective_at = NULL,
                        renewal_price_id = NULL,
                        renewal_plan = NULL,
                        renewal_billing_interval = NULL,
                        renewal_setup_session_id = NULL,
                        updated_at = NOW()
                    WHERE group_id = %s
                    """,
                    (group_id,),
                )
        except errors.UndefinedColumn:
            logger.warning("renewal reservation columns missing; cannot clear renewal", extra={"group_id": group_id})
        except errors.UndefinedTable:
            logger.warning("group_subscriptions table missing; cannot clear renewal", extra={"group_id": group_id})

    def is_translation_enabled(self, group_id: str) -> bool:
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    "SELECT translation_enabled FROM group_settings WHERE group_id = %s",
                    (group_id,),
                )
                row = cur.fetchone()
            if row is None:
                return True
            return bool(row[0])
        except errors.UndefinedTable:
            logger.warning(
                "group_settings table missing; defaulting translation_enabled=True",
                extra={"group_id": group_id},
            )
            return True
        except Exception:
            logger.exception("Failed to fetch translation_enabled", extra={"group_id": group_id})
            raise

    def fetch_translation_runtime_state(self, group_id: str) -> TranslationRuntimeState:
        return self._load_group_snapshot(group_id, user_id=None).runtime

    def _fetch_translation_runtime_state_sequential(self, group_id: str) -> TranslationRuntimeState:
        translation_enabled = True
        translation_paused_reason = None
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    "SELECT translation_enabled, translation_paused_reason FROM group_settings WHERE group_id = %s",
                    (group_id,),
                )
                row = cur.fetchone()
                if row is not None:
                    translation_enabled = bool(row[0])
                    translation_paused_reason = row[1]
        except errors.UndefinedColumn:
            try:
                with self._client.cursor() as cur:
                    cur.execute(
                        "SELECT translation_enabled FROM group_settings WHERE group_id = %s",
                        (group_id,),
                    )
                    row = cur.fetchone()
                    if row is not None:
                        translation_enabled = bool(row[0])
            except errors.UndefinedTable:
                translation_enabled = True
        except errors.UndefinedTable:
            translation_enabled = True

        group_languages: List[str] = []
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT lang_code
                    FROM group_languages
                    WHERE group_id = %s
                    ORDER BY created_at ASC, lang_code ASC
                    """,
                    (group_id,),
                )
                rows = cur.fetchall()
                group_languages = [row[0] for row in rows if row and row[0]]
        except errors.UndefinedColumn:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    SELECT lang_code
                    FROM group_languages
                    WHERE group_id = %s
                    ORDER BY lang_code ASC
                    """,
                    (group_id,),
                )
                rows = cur.fetchall()
                group_languages = [row[0] for row in rows if row and row[0]]
        except errors.UndefinedTable:
            group_languages = []

        (
            status,
            entitlement_plan,
            billing_interval,
            is_grandfathered,
            _stripe_price_id,
            period_start,
            period_end,
            quota_anchor_day,
            scheduled_target_price_id,
            scheduled_effective_at,
        ) = self.get_subscription_plan(group_id)

        effective_plan = resolve_effective_plan(status, entitlement_plan)
        period_key = self._compute_period_key(
            plan_key=effective_plan,
            period_start=period_start,
            period_end=period_end,
            quota_anchor_day=quota_anchor_day,
        )
        usage = self.get_usage(group_id, period_key)
        notice_plan = self.get_limit_notice_plan(group_id, period_key)

        return TranslationRuntimeState(
            translation_enabled=translation_enabled,
            group_languages=group_languages,
            subscription_status=status,
            period_start=period_start,
            period_end=period_end,
            period_key=period_key,
            usage=usage,
            limit_notice_plan=notice_plan,
            entitlement_plan=effective_plan,
            billing_interval=billing_interval,
            is_grandfathered=is_grandfathered,
            quota_anchor_day=quota_anchor_day,
            scheduled_target_price_id=scheduled_target_price_id,
            scheduled_effective_at=scheduled_effective_at,
            translation_paused_reason=translation_paused_reason,
        )

    def reset_group_language_settings(self, group_id: str) -> None:
        # DELETE と UPDATE を一つのトランザクションにまとめる（autocommit だと片方だけ確定しうる）
        with self._client.connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM group_languages WHERE group_id = %s", (group_id,))
            cur.execute(
                "UPDATE group_members SET last_prompted_at = NULL, last_completed_at = NULL WHERE group_id = %s",
                (group_id,),
            )
        self._invalidate_group_runtime(group_id)

    def _normalize_languages(
        self, languages: Sequence[Tuple[str, str]], existing: Optional[Sequence[str]] = None
    ) -> List[Tuple[str, str]]:
        """Lowercase + 重複除去 + 空コード除去。既存言語を除外するオプション付き。"""
        existing_set = {code.lower() for code in existing or [] if code}
        seen = set(existing_set)
        normalized: List[Tuple[str, str]] = []
        for code, name in languages:
            lowered = (code or "").lower()
            if not lowered or lowered in seen:
                continue
            seen.add(lowered)
            normalized.append((lowered, name))
        return normalized

    def record_bot_joined_at(self, group_id: str, joined_at: datetime) -> None:
        ts = joined_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        query = sql.SQL(
            """
            INSERT INTO group_members (group_id, user_id, display_name, display_name_updated_at, joined_at)
            VALUES (%s, %s, %s, NOW(), %s)
            ON CONFLICT (group_id, user_id)
            DO UPDATE SET joined_at = EXCLUDED.joined_at
            """
        )
        with self._client.cursor() as cur:
            cur.execute(query, (group_id, BOT_JOIN_MARKER, BOT_JOIN_MARKER, ts))

    def fetch_bot_joined_at(self, group_id: str) -> Optional[datetime]:
        with self._client.cursor() as cur:
            cur.execute(
                "SELECT joined_at FROM group_members WHERE group_id = %s AND user_id = %s",
                (group_id, BOT_JOIN_MARKER),
            )
            row = cur.fetchone()
        return row[0] if row else None

    def delete_expired_encrypted_messages(self, *, retention_days: int = 7) -> int:
        if retention_days < 1:
            retention_days = 1
        threshold = datetime.now(timezone.utc) - timedelta(days=retention_days)
        try:
            with self._client.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM messages
                    WHERE is_encrypted = TRUE
                      AND timestamp < %s
                    """,
                    (threshold,),
                )
                return cur.rowcount or 0
        except errors.UndefinedColumn:
            return 0
        except errors.UndefinedTable:
            return 0

    def _restore_message_text(self, text: str, is_encrypted: bool, encrypted_body: Optional[str]) -> str:
        if not is_encrypted or not encrypted_body:
            return text or ""
        if not self._message_encryption_key:
            return text or ""
        try:
            return decrypt_text(encrypted_body, key_secret=self._message_encryption_key)
        except Exception:  # pylint: disable=broad-except
            logger.warning("Failed to decrypt message; fallback to stored text", exc_info=True)
            return text or ""

    def _should_encrypt_group_message(self, group_id: str) -> bool:
        if not self._message_encryption_key:
            return False
        if not group_id:
            return False
        try:
            status, entitlement_plan, *_ = self.get_subscription_plan(group_id)
            effective_plan = resolve_effective_plan(status, entitlement_plan)
            return effective_plan == PRO_PLAN
        except Exception:  # pylint: disable=broad-except
            logger.warning("Failed to resolve plan for message encryption", exc_info=True)
            return False

    @staticmethod
    def _compute_period_key(
        *,
        plan_key: str,
        period_start: Optional[datetime],
        period_end: Optional[datetime],
        quota_anchor_day: Optional[int],
    ) -> str:
        now = datetime.now(timezone.utc)
        if plan_key == FREE_PLAN:
            return f"{now.year:04d}-{now.month:02d}-01"

        anchor = period_start
        if not anchor and period_end:
            anchor = period_end - timedelta(days=31)
        if anchor:
            return anchor.astimezone(timezone.utc).date().isoformat()

        if quota_anchor_day:
            normalized_day = min(max(int(quota_anchor_day), 1), 31)
            if now.day >= normalized_day:
                return f"{now.year:04d}-{now.month:02d}-{normalized_day:02d}"
            prev = now.replace(day=1) - timedelta(days=1)
            safe_day = min(normalized_day, prev.day)
            return f"{prev.year:04d}-{prev.month:02d}-{safe_day:02d}"
        return f"{now.year:04d}-{now.month:02d}-01"
