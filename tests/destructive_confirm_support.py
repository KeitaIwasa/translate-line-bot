"""破壊的な言語変更の確認ボタンを、テストから押す。"""

from src.app.handlers.postback_handler import PostbackHandler
from src.app.subscription_postback import decode_postback_payload
from src.domain import models


def _message_lists(line):
    lists = []
    messages = getattr(line, "last_messages", None)
    if isinstance(messages, list):
        lists.append(messages)
    sent = getattr(line, "sent", None)
    if isinstance(sent, dict) and isinstance(sent.get("messages"), list):
        lists.append(sent["messages"])
    return lists


def destructive_postbacks(line):
    """Flex の確定・キャンセル postback を (label, data, payload) で返す。"""

    found = []
    for messages in _message_lists(line):
        for message in messages:
            if not isinstance(message, dict):
                continue
            footer = ((message.get("contents") or {}).get("footer") or {}).get("contents") or []
            for component in footer:
                action = (component or {}).get("action") or {}
                data = action.get("data") or ""
                payload = decode_postback_payload(data) if data else None
                if payload and payload.get("kind") == "language_destructive":
                    found.append((action.get("label") or "", data, payload))
    return found


def accept_destructive(line, repo, *, group_id="G", action="ok"):
    """確認またはキャンセルを、同じグループからの postback として送る。"""

    data = ""
    for _label, payload_data, payload in destructive_postbacks(line):
        if payload.get("action") == action:
            data = payload_data
            break
    assert data, action
    PostbackHandler(line, repo).handle(
        models.PostbackEvent(
            event_type="postback",
            reply_token="token",
            group_id=group_id,
            user_id="U",
            sender_type="group",
            timestamp=0,
            data=data,
        )
    )
