from __future__ import annotations

import threading
from typing import Callable, Generic, TypeVar

T = TypeVar("T")


class Lazy(Generic[T]):
    """factory は最初に属性を読んだときだけ実行する。

    翻訳の通常経路では触らないサービス（コマンド分類、言語読取、個人チャット）を、
    起動時の import から外すために使う。
    """

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._value: T | None = None
        self._ready = False
        self._lock = threading.Lock()

    def load(self) -> T:
        if self._ready:
            return self._value  # type: ignore[return-value]
        with self._lock:
            if not self._ready:
                self._value = self._factory()
                self._ready = True
        return self._value  # type: ignore[return-value]

    def __getattr__(self, name: str):
        return getattr(self.load(), name)
