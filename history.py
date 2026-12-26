"""与 AstrBot 4.30 原生运行时、v3 事件存储的接缝。"""

from dataclasses import dataclass

from .policy import digest, visible


@dataclass(frozen=True)
class Persona:
    prompt: str
    scope: str


async def current(manager, umo, cid, history=False):
    snap = await manager.db.conversation_store.read(cid, include_history=history)
    if (
        snap
        and snap.conversation.umo == umo
        and snap.conversation.conversation_id == cid
        and await manager.get_curr_conversation_id(umo) == cid
    ):
        return snap
    return None


async def foreground_start(manager, event, run_context):
    """在原生运行时仍持有 UMO 锁时捕获本次 journal ID。

    AgentTurn.id 是运行时 ID，并非 ConversationEventWriter.turn_id。
    """
    ctx = run_context.context
    turn = getattr(ctx, "_output_turn", None)
    addr = getattr(ctx, "agent_session", None)
    if (
        not turn
        or not addr
        or addr.runtime != "astrbot"
        or getattr(ctx, "is_subagent", False)
        or turn.input.event is not event
        or ctx.event is not event
        or turn.session.id != addr.session_id
        or not ctx.send_to_user
    ):
        return None
    cid = addr.session_id
    journal = manager.db.conversation_store
    rows = await journal.events(cid, event_type="turn.started", descending=True, limit=1)
    if not rows:
        return None
    start = rows[0]
    trigger = start.payload.get("trigger", {})
    if trigger.get("kind") != "agent" or trigger.get("umo") != event.unified_msg_origin:
        return None
    return turn, cid, start


async def confirmed(manager, umo, turn, cid, start, raw_hash, *, steered=False):
    """流式与普通回复共用这一提交边界，不依赖 after_message_sent。"""
    result = await turn.result()  # 宿主使用 shield，取消观察不会取消前台执行
    if result.status != "completed" or not result.text.strip():
        return None
    journal = manager.db.conversation_store
    ends = await journal.events(cid, event_type="turn.finished", after_seq=start.seq, limit=2)
    if len(ends) != 1:
        return None
    end = ends[0]
    if end.payload.get("turn_id") != start.event_id or end.payload.get("status") != "completed":
        return None
    rows = await journal.events(
        cid,
        event_type="message.appended",
        after_seq=start.seq,
        before_seq=end.seq,
        descending=True,
    )
    if not rows:
        return None
    reply = rows[0]
    if (
        steered
        and sum(
            item.payload.get("turn_id") == start.event_id
            and item.payload.get("message", {}).get("role") == "user"
            for item in rows
        )
        < 2
    ):
        return None
    p = reply.payload
    if (
        p.get("turn_id") != start.event_id
        or p.get("status") != "completed"
        or p["message"]["role"] != "assistant"
        or p.get("error")
        or visible(p["message"]) != result.text.strip()
    ):
        return None
    snap = await current(manager, umo, cid, history=True)
    if (
        not snap
        or snap.revision.head_seq != end.seq
        or not snap.entries
        or snap.entries[-1]["id"] != reply.event_id
    ):
        return None
    user = next((e for e in reversed(snap.entries) if e["message"]["role"] == "user"), None)
    if not user or digest(visible(user["message"])) != raw_hash:
        return None
    # 用户正文必须由这次执行写入。裁剪或插件改写导致无法确认时跳过。
    if not any(
        r.event_id == user["id"] and r.payload.get("turn_id") == start.event_id for r in rows[1:]
    ):
        return None
    return snap, [user["id"], reply.event_id]


def projected_pairs(references, snapshot, cutoff):
    """只取已见过的前台轮次。重置或压缩后，丢弃已不在当前分支的部分。"""
    ids = []
    for p in references:
        if len(p) != 3 or p[2] <= cutoff:
            break
        ids.append(p[:2])
    wanted = {key for pair in ids for key in pair}
    messages = {e["id"]: e["message"] for e in snapshot.entries if e["id"] in wanted}
    pairs = []
    for u, a in ids:
        if u not in messages or a not in messages:
            break
        if messages[u]["role"] != "user" or messages[a]["role"] != "assistant":
            break
        pair = visible(messages[u]), visible(messages[a])
        if not all(pair):
            break
        pairs.append(pair)
    return pairs


async def persona_prompt(context, umo, platform, custom_persona=""):
    if prompt := custom_persona.strip():
        return Persona(
            f"<persona_instructions>\n{prompt}\n</persona_instructions>", digest("custom:" + prompt)
        )
    selected, persona, special = await context.persona_manager.resolve_selected_persona(
        umo=umo, platform_name=platform
    )
    if not selected or selected == "[%None]" or persona is None or special:
        # WebChat 特殊默认依赖请求标志，定时任务缺少该标志，禁止替换为其他人格。
        return None
    prompt = persona.get("prompt", "")
    if not isinstance(prompt, str):
        return None
    return Persona(
        f"<persona_instructions>\n{prompt}\n</persona_instructions>" if prompt else "",
        digest(f"selected:{selected}\0{prompt}"),
    )
