"""好友会话边界。OneBot 的群临时消息在 AstrBot 中也可能是 FriendMessage。"""

from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent


def qq_number(value):
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and not value.startswith("0")
        and len(value) <= 19
    )


def onebot_id(event):
    return event.get_self_id() if event.get_platform_name() == "aiocqhttp" else None


def platform_name(row):
    return "aiocqhttp" if row["onebot_id"] is not None else "qq_official"


def friend(event):
    if (
        isinstance(event, AgentWakeupEvent)
        or not event.is_private_chat()
        or event.get_group_id()
        or not getattr(event.message_obj, "message_id", None)
    ):
        return False
    uid = event.get_sender_id()
    account = event.get_self_id()
    if (
        not uid
        or uid == account
        or uid != event.get_session_id()
        or event.unified_msg_origin != f"{event.get_platform_id()}:FriendMessage:{uid}"
    ):
        return False
    raw = getattr(event.message_obj, "raw_message", None)
    if event.get_platform_name() == "qq_official":
        author = getattr(raw, "author", None)
        return getattr(author, "user_openid", None) == uid and not getattr(
            author, "bot", False
        )
    return (
        event.get_platform_name() == "aiocqhttp"
        and isinstance(raw, dict)
        and raw.get("post_type") == "message"
        and raw.get("message_type") == "private"
        and raw.get("sub_type") == "friend"
        and not raw.get("group_id")
        and not raw.get("group")
        and raw.get("temp_source") is None
        and qq_number(uid)
        and qq_number(account)
        and str(raw.get("user_id")) == uid
        and str(raw.get("self_id")) == account
        and raw.get("message_id") is not None
        and str(raw["message_id"]) == str(event.message_obj.message_id)
    )


def resolve(context, umo, account):
    """唯一的适配器、唯一的账号。宿主 UMO 不含机器人 QQ 号。"""
    parts = umo.split(":")
    if len(parts) != 3 or parts[1] != "FriendMessage" or not parts[2]:
        return None
    adapters = [
        p for p in context.platform_manager.platform_insts if p.meta().id == parts[0]
    ]
    if len(adapters) != 1:
        return None
    adapter = adapters[0]
    if getattr(getattr(adapter, "status", None), "value", "running") != "running":
        return None
    if account is None:
        return adapter if adapter.meta().name == "qq_official" else None
    if (
        adapter.meta().name != "aiocqhttp"
        or not qq_number(account)
        or not qq_number(parts[2])
        or parts[2] == account
    ):
        return None
    # AstrBot 4.30 的 aiocqhttp 反向 WS 以 X-Self-ID 为键。无法确认时暂停，
    # 避免共享 UMO 的其他账号触发、接收或写回本会话。
    getter = getattr(adapter, "get_client", None)
    if not callable(getter):
        return None
    client = getter()
    connections = getattr(client, "_wsr_api_clients", None)
    if not isinstance(connections, dict) or set(connections) != {account}:
        return None
    return adapter


async def send_onebot(adapter, account, uid, text):
    # 后台没有入站 event，显式指定 self_id，不能让 SDK 猜当前账号。
    # 固定 text 段，模型生成的 CQ 码也只能是普通文字。
    result = await adapter.get_client().send_private_msg(
        self_id=int(account),
        user_id=int(uid),
        message=[{"type": "text", "data": {"text": text}}],
    )
    if not isinstance(result, dict) or result.get("message_id") in (None, ""):
        raise RuntimeError("OneBot 未返回消息编号")
    return True
