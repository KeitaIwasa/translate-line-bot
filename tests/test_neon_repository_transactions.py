from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from src.infra.neon_repositories import NeonMessageRepository


class _FakeClient:
    """cursor()（autocommit）と connection()（トランザクション）の利用を記録する。"""

    def __init__(self):
        self.calls = []
        self.cur = MagicMock()

    @contextmanager
    def cursor(self):
        self.calls.append("cursor")
        yield self.cur

    @contextmanager
    def connection(self):
        self.calls.append("connection")
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = self.cur
        yield conn


def test_reset_group_language_settings_runs_in_one_transaction():
    client = _FakeClient()
    repo = NeonMessageRepository(client)

    repo.reset_group_language_settings("gid")

    assert client.calls == ["connection"]
    assert client.cur.execute.call_count == 2


def test_add_group_languages_runs_in_one_transaction():
    client = _FakeClient()
    repo = NeonMessageRepository(client)

    repo.add_group_languages("gid", [("en", "English"), ("ja", "Japanese")])

    # 既存言語の読み取りは autocommit、書き込みはトランザクション
    assert client.calls[-1] == "connection"
    client.cur.executemany.assert_called_once()


class _RollbackClient:
    """connection() は例外でロールバックし、成功時だけ commit する。"""

    def __init__(self, cur):
        self.calls = []
        self.committed = False
        self.rolled_back = False
        self._cur = cur

    @contextmanager
    def connection(self):
        self.calls.append("connection")
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = self._cur
        try:
            yield conn
        except Exception:
            self.rolled_back = True
            raise
        else:
            self.committed = True


def test_destructive_save_failure_rolls_back_the_confirmation():
    prompted = datetime(2026, 12, 14, 1, 2, 3, 123000, tzinfo=timezone.utc)
    stamp = prompted.isoformat(timespec="milliseconds")

    class _Cur:
        def execute(self, statement, _params=None):
            if "DELETE FROM group_languages" in statement:
                raise RuntimeError("disk")

        def fetchone(self):
            return (prompted, None)

    cur = _Cur()
    client = _RollbackClient(cur)
    repo = NeonMessageRepository(client)

    with pytest.raises(RuntimeError, match="disk"):
        repo.try_apply_destructive_change(
            "gid",
            stamp,
            op="set",
            languages=[("en", "English"), ("ja", "Japanese")],
            enable=True,
        )

    assert client.calls == ["connection"]
    assert client.rolled_back is True
    assert client.committed is False
