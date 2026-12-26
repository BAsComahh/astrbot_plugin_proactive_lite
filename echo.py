"""仅从当前可见分支投影自己已写回的主动；只在内存中保留摘录。"""

import json
import re
from dataclasses import dataclass

from .policy import BUSY, SENSITIVE, normalized, visible


@dataclass(frozen=True)
class Echo:
    recent: tuple = ()
    closed: bool = False
    expires_at: float | None = None

    @property
    def label(self):
        if self.closed:
            return "上次主动已接住，本轮收尾"
        return f"已说过 {len(self.recent)} 条"


def project_echo(store, row, snap, scope, topic, pairs, now, hours):
    ttl = min(24, hours) * 3600
    refs = store.echo_refs(row, scope, now - ttl)
    if not refs:
        return Echo()
    entries = snap.entries
    index = {e["id"]: i for i, e in enumerate(entries)}
    latest_user = index.get(json.loads(row["pairs"])[0][0])
    if latest_user is None:
        return Echo()
    recent = []
    left = 240
    adjacent = False
    expires_at = None
    for ref in refs:
        i = index.get(ref["event_id"])
        if i is None or i >= latest_user or ref["sent"] > now:
            continue
        message = entries[i]["message"]
        if message.get("role") != "assistant":
            continue
        text = visible(message)
        if not text or SENSITIVE.search(text) or BUSY.search(text):
            continue
        if len(text) > left:
            break
        adjacent = adjacent or i + 1 == latest_user
        # 查询按时间倒序。已放进请求的最老一条决定整份材料的有效期。
        expires_at = ref["sent"] + ttl
        recent.append({
            "内容": text,
            "距今分钟": int((now - ref["sent"]) // 60),
            "在最新用户发言前一条": i + 1 == latest_user,
        })
        left -= len(text)
    # 只有紧挨着主动、整句都是简短确认、前台也没有留问句时才在本地收尾。
    # 不靠热词吞掉“真的？我下午要上台了”之类的新进展。
    user, reply = pairs[0]
    closed = bool(
        adjacent
        and topic.kind == "share"
        and topic.index == 0
        and re.fullmatch(r"(?:真的|是|这样|对|有|这么|原来这样)(?:吗|嘛|啊|呀|哦|诶)", normalized(user))
        and not re.search(r"[?？]", reply)
    )
    return Echo(tuple(recent), closed, expires_at)
