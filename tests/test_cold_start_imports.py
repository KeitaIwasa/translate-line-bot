"""翻訳の通常経路では、コマンド・メンション・決済の重いモジュールを読まない。"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 翻訳だけでは使わない。sys.modules に載ったら起動が重い。
_OPTIONAL = (
    "stripe",
    "openai",
    "agents",
    "src.infra.jev_api",
    "src.infra.jev_command_router",
    "src.infra.jev_language_reader",
    "src.infra.jev_language_followup",
    "src.infra.language_pref_client",
    "src.infra.openai_support_agent",
    "google.genai",
)


def _run(script: str) -> str:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env.update(
        {
            "LINE_CHANNEL_SECRET": "test-secret",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "GEMINI_API_KEY": "test-gemini",
            "NEON_DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db",
            "NEON_USE_POOLER": "false",
            "LOG_LEVEL": "ERROR",
            "STRIPE_SECRET_KEY": "",
            "OPENAI_API_KEY": "",
        }
    )
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stdout + "\n" + completed.stderr)
    return completed.stdout


def test_dispatcher_is_built_at_import_when_settings_exist():
    """設定があるときは初期化フェーズ（import）で翻訳経路が組んである。"""

    script = """
    import sys
    import types

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.min_size = kwargs.get("min_size", 1)
            self.max_size = kwargs.get("max_size", 4)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod

    import langdetect.detector_factory as profiles
    import src.lambda_handler as handler

    if handler._dispatcher is None:
        raise SystemExit("dispatcher was not built at import")
    if "src.app.bootstrap" not in sys.modules:
        raise SystemExit("translation stack was not imported")
    if profiles._factory is None or not profiles._factory.langlist:
        raise SystemExit("language profiles were not loaded at import")
    loaded = [name for name in %r if name in sys.modules]
    if loaded:
        raise SystemExit("optional modules loaded at import: " + ",".join(loaded))
    print("eager-ok")
    """ % (_OPTIONAL,)
    assert "eager-ok" in _run(script)


def test_dispatcher_defers_until_settings_exist():
    script = """
    import os
    import sys
    import types

    for key in (
        "LINE_CHANNEL_SECRET",
        "LINE_CHANNEL_ACCESS_TOKEN",
        "GEMINI_API_KEY",
        "NEON_DATABASE_URL",
    ):
        os.environ.pop(key, None)

    import src.lambda_handler as handler

    if handler._dispatcher is not None:
        raise SystemExit("dispatcher built without settings")
    if "src.app.bootstrap" in sys.modules:
        raise SystemExit("translation stack imported without settings")

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.min_size = kwargs.get("min_size", 1)
            self.max_size = kwargs.get("max_size", 4)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod
    os.environ.update(
        {
            "LINE_CHANNEL_SECRET": "test-secret",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "GEMINI_API_KEY": "test-gemini",
            "NEON_DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db",
        }
    )
    built = handler.get_dispatcher()
    if built is None or handler._dispatcher is None:
        raise SystemExit("dispatcher was not built after settings appeared")
    if "src.infra.jev_api" in sys.modules:
        raise SystemExit("jev loaded on deferred translation boot")
    print("deferred-ok")
    """
    assert "deferred-ok" in _run(script)


def test_translation_path_does_not_import_optional_modules():
    script = """
    import sys
    import types

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.min_size = kwargs.get("min_size", 1)
            self.max_size = kwargs.get("max_size", 4)

        def getconn(self, timeout=None):
            raise RuntimeError("stub")

        def putconn(self, conn):
            return None

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod

    from datetime import datetime, timezone

    from src.domain.models import GroupMessagePrefetch, MessageEvent, TranslationRuntimeState
    from src.domain.services.quota_service import QuotaDecision
    from src.domain.services.translation_flow_service import TranslationFlowResult
    from src.lambda_handler import get_dispatcher

    OPTIONAL = %r

    dispatcher = get_dispatcher()
    loaded = [name for name in OPTIONAL if name in sys.modules]
    if loaded:
        raise SystemExit("optional modules loaded at startup: " + ",".join(loaded))

    runtime = TranslationRuntimeState(
        translation_enabled=True,
        group_languages=["ja", "en"],
        subscription_status="active",
        period_start=datetime(2026, 12, 1, tzinfo=timezone.utc),
        period_end=datetime(2027, 1, 1, tzinfo=timezone.utc),
        period_key="2026-12",
        usage=3,
        limit_notice_plan=None,
        entitlement_plan="pro",
        translation_paused_reason=None,
    )

    class _Repo:
        def fetch_group_message_prefetch(self, group_id, user_id):
            return GroupMessagePrefetch(runtime=runtime, display_name="A")

        def fetch_recent_messages(self, *args, **kwargs):
            return []

        def __getattr__(self, name):
            def _noop(*args, **kwargs):
                return None
            return _noop

    class _Line:
        def reply_text(self, *args, **kwargs):
            return None

        def reply_messages(self, *args, **kwargs):
            return None

        def get_display_name(self, *args, **kwargs):
            return "A"

    class _Flow:
        def run(self, **kwargs):
            return TranslationFlowResult(
                decision=QuotaDecision(
                    allowed=True,
                    should_notify=False,
                    stop_translation=False,
                    usage=3,
                    limit=40000,
                    period_key="2026-12",
                    plan_key="pro",
                ),
                reply_text="Hello",
            )

    handler = dispatcher._handlers["message"]
    handler._repo = _Repo()
    handler._line = _Line()
    handler._translation_flow = _Flow()
    handler.handle(
        MessageEvent(
            event_type="message",
            reply_token="reply",
            group_id="G1",
            user_id="U1",
            sender_type="user",
            timestamp=1_700_000_000_000,
            text="hello",
        )
    )
    loaded = [name for name in OPTIONAL if name in sys.modules]
    if loaded:
        raise SystemExit("optional modules loaded on translation: " + ",".join(loaded))
    for required in ("src.infra.gemini_translation", "src.infra.neon_client", "langdetect", "psycopg"):
        if required not in sys.modules:
            raise SystemExit("missing translation module " + required)
    print("translation-ok")
    """ % (_OPTIONAL,)
    assert "translation-ok" in _run(script)


def test_command_path_imports_jev():
    script = """
    import sys
    import types

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.max_size = kwargs.get("max_size", 4)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod

    from src.lambda_handler import get_dispatcher

    handler = get_dispatcher()._handlers["message"]
    if "src.infra.jev_command_router" in sys.modules or "src.infra.jev_api" in sys.modules:
        raise SystemExit("jev loaded before command path")
    getattr(handler._command_router, "decide")
    for name in ("src.infra.jev_command_router", "src.infra.jev_api", "src.infra.jev_language_followup"):
        if name not in sys.modules:
            raise SystemExit("command path did not load " + name)
    print("command-ok")
    """
    assert "command-ok" in _run(script)


def test_mention_path_imports_language_reader():
    script = """
    import sys
    import types

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.max_size = kwargs.get("max_size", 4)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod

    from src.lambda_handler import get_dispatcher

    handler = get_dispatcher()._handlers["message"]
    if "src.infra.jev_language_reader" in sys.modules:
        raise SystemExit("reader loaded before mention path")
    getattr(handler._language_settings._pref, "analyze")
    for name in ("src.infra.language_pref_client", "src.infra.jev_language_reader", "src.infra.jev_api"):
        if name not in sys.modules:
            raise SystemExit("mention path did not load " + name)
    print("mention-ok")
    """
    assert "mention-ok" in _run(script)


def test_payment_path_imports_stripe():
    script = """
    import sys
    import types

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.max_size = kwargs.get("max_size", 4)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod

    from src.lambda_handler import get_dispatcher

    handler = get_dispatcher()._handlers["message"]
    if "stripe" in sys.modules:
        raise SystemExit("stripe loaded before payment path")
    handler._subscription_service.cancel_subscription("G1")
    if "stripe" not in sys.modules:
        raise SystemExit("payment path did not load stripe")
    print("payment-ok")
    """
    assert "payment-ok" in _run(script)


def test_language_detection_waits_until_profiles_are_loaded():
    """読み込み途中の factory で判定せず、両方の直接経路が完了を待つ。"""

    script = r'''
    import threading
    import langdetect.detector_factory as factory

    from src.domain.services.language_detection_service import LanguageDetectionService
    from src.domain.services.translation_service import detect_language
    from src.infra.runtime_warmup import ensure_language_profiles

    original_load = factory.DetectorFactory.load_profile
    started = threading.Event()
    release = threading.Event()

    def slow(self, directory):
        started.set()
        if not release.wait(timeout=2):
            raise RuntimeError("release timed out")
        return original_load(self, directory)

    factory.DetectorFactory.load_profile = slow
    factory._factory = None
    text = "This is a sufficiently long English sentence about the weather today."
    loader = threading.Thread(target=ensure_language_profiles)
    loader.start()
    if not started.wait(timeout=2):
        raise SystemExit("profile load did not start")
    outcome = {}

    def run():
        outcome["service"] = LanguageDetectionService().detect(text)
        outcome["direct"] = detect_language(text)

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(timeout=0.2)
    if "service" in outcome or "direct" in outcome:
        release.set()
        raise SystemExit("detection ran before profiles finished: %r" % outcome)
    release.set()
    loader.join(timeout=2)
    worker.join(timeout=2)
    if outcome.get("service") != "en" or outcome.get("direct") != "en":
        raise SystemExit("unexpected detection: %r" % outcome)
    print("profiles-ok")
    '''
    assert "profiles-ok" in _run(script)


def test_private_chat_path_imports_openai_agents():
    script = """
    import sys
    import types

    class _Pool:
        def __init__(self, *args, **kwargs):
            self.max_size = kwargs.get("max_size", 4)

    pool_mod = types.ModuleType("psycopg_pool")
    pool_mod.ConnectionPool = _Pool
    sys.modules["psycopg_pool"] = pool_mod

    from src.lambda_handler import get_dispatcher

    handler = get_dispatcher()._handlers["message"]
    if "openai" in sys.modules or "agents" in sys.modules or "src.infra.openai_support_agent" in sys.modules:
        raise SystemExit("openai loaded before private chat")
    service = handler._private_chat_support.load()
    responder = service._responder
    responder._api_key = "sk-test"
    responder._get_client()
    if "openai" not in sys.modules:
        raise SystemExit("private chat did not load openai")
    try:
        responder._run_agent("hello", [])
    except Exception:
        pass
    if "agents" not in sys.modules:
        raise SystemExit("private chat did not load agents")
    print("private-ok")
    """
    assert "private-ok" in _run(script)
