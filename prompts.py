"""面板与运行时共用的提示词目录。只保存改过的项，预览不接入宿主。"""

import json
from datetime import datetime

from . import openers, policy
from .local_decision import ADVICE, LABELS
from .rhythm import Topic


def catalog():
    items = {}

    def add(key, group, title, value, limit=200):
        items[key] = dict(group=group, title=title, default=value, limit=limit)

    add("draft", "续聊", "续聊主提示词", policy.DRAFT_TEXT, 900)
    for key, name in (("share", "普通分享"), ("ongoing", "进行中的事"), ("wait", "约定等待")):
        add("topic." + key, "续聊", name, policy.TOPIC_HINTS[key])
    add("bridge", "续聊", "接住上次主动", policy.BRIDGE)
    add("timing", "续聊", "时间与收尾", policy.TIMING)
    add("asked", "续聊", "刚问过问题", policy.ASKED)
    add("feeling", "续聊", "对方情绪低落", policy.FEELING)
    add("opening", "独立开场", "开场主提示词", openers.OPENING, 900)
    add("unanswered", "独立开场", "上次未回复", openers.UNANSWERED)
    for kind, direction in openers.POOL.items():
        add("direction." + kind, "独立开场", direction.name, direction.instruction)
        for i, angle in enumerate(openers.ANGLES[kind]):
            add(f"angle.{kind}.{i}", "开场灵感", f"{direction.name} · {i+1}", angle)
    for key, text in ADVICE.items():
        add("laya." + key, "Laya", LABELS[key], text)
    add("review", "复核", "通用复核", policy.REVIEW_TEXT, 600)
    add("open_review", "复核", "独立开场补充", openers.OPEN_REVIEW)
    return items


def parse_overrides(raw):
    if not raw:
        return {}
    if not isinstance(raw, str) or len(raw) > 32000:
        raise ValueError("prompt_overrides")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("prompt_overrides") from None
    specs = catalog()
    if not isinstance(data, dict) or data.keys() - specs.keys():
        raise ValueError("prompt_overrides")
    for key, text in data.items():
        if not isinstance(text, str) or not text.strip() or len(text) > specs[key]["limit"]:
            raise ValueError("prompt_overrides")
        if any(ord(c) < 32 and c not in "\n\t\r" or 0xD800 <= ord(c) <= 0xDFFF for c in text):
            raise ValueError("prompt_overrides")
    return data


def preview(body):
    """选择哪个编辑项，就给它构造一个会触发该项的例子。"""
    if not isinstance(body, dict):
        raise ValueError
    key = body["key"]
    if key not in catalog():
        raise ValueError
    custom = parse_overrides(body.get("raw", ""))
    style = body.get("style", "")
    if not isinstance(style, str) or len(style) > 300:
        raise ValueError
    part = key.split(".")
    opening = part[0] in {"opening", "unanswered", "direction", "angle", "open_review"}
    review = key in ("review", "open_review")
    if opening:
        kind = part[1] if len(part) > 1 else "daily"
        req = openers.opening_request(
            "", kind, datetime(2026, 1, 1, 19, 30),
            "我好奇杯子把手为什么总在另一边。" if review else None,
            prompts=custom, style=style, unanswered=int(key == "unanswered"),
            preview_index=int(part[2]) if len(part) > 2 else 0,
        )
    else:
        kind = part[1] if part[0] == "topic" else "share"
        pair = {
            "share": ("今天买了个新杯子。", "这个颜色好看。"),
            "wait": ("面包还要等半小时出炉。", "好，慢慢等。"),
            "ongoing": ("我在收拾书架。", "别急。"),
        }[kind]
        recent = ()
        if key == "bridge":
            pair = ("你喜欢这个杯子？", "嗯，喜欢。")
            recent = ({"内容": "杯子上的猫好可爱。", "距今分钟": 60, "在最新用户发言前一条": True},)
        elif key == "asked":
            pair = (pair[0], "什么颜色的？")
        elif key == "feeling":
            pair = ("今天有点沮丧。", "我在。")
        advice = custom.get(key, ADVICE.get(part[-1], "")) if part[0] == "laya" else ""
        req = policy.build_request(
            "", [pair], "我也想挑个同色的。" if review else None,
            topic=Topic(kind, 0), timing="19:30，上轮结束于35分钟前",
            minutes=35, advice=advice, recent=recent, prompts=custom, style=style,
        )
    if not req:
        raise ValueError
    return dict(system=req["system_prompt"], parts=json.loads(req["prompt"]),
                estimate=policy.estimate(req["system_prompt"], req["prompt"]))
