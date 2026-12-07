from __future__ import annotations

import threading

_thread: threading.Thread | None = None
_start_lock = threading.Lock()
_profile_lock = threading.Lock()


def prepare_language_profiles() -> None:
    """言語プロファイルの読み込みを裏で始める。翻訳の初回判定と直列にしない。"""

    global _thread
    with _start_lock:
        if _thread is not None:
            return

        def _run() -> None:
            ensure_language_profiles()

        _thread = threading.Thread(target=_run, name="lang-profiles", daemon=True)
        _thread.start()


def ensure_language_profiles() -> None:
    """プロファイルを1回だけ読む。裏で読み込み中なら終わるまで待つ。"""

    with _profile_lock:
        import langdetect.detector_factory as detector_factory

        detector_factory.init_factory()

