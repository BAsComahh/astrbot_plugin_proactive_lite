"""用本地日历安排开场。按日期稳定抽签，错过时只考虑之后仍合适的方向。"""

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .policy import (
    DRAFT_OUTPUT,
    REVIEW_RULES,
    REVIEW_TEXT,
    add_style,
    digest,
    estimate,
    instructions_for,
)


@dataclass(frozen=True)
class Direction:
    name: str
    windows: tuple[tuple[int, int], ...]
    instruction: str


POOL = {
    "affection": Direction(
        "想念与亲近",
        ((14, 17), (19, 22)),
        "自然表达一点惦记，亲疏程度以人格为准。不要抱怨对方消失，也不要索要回应。",
    ),
    "daily": Direction(
        "日常分享",
        ((10, 12), (14, 18), (19, 21)),
        "分享一个具体有趣的日常小想法或观察。不要把想象说成自己刚刚经历过的事。",
    ),
    "greeting": Direction(
        "早晚问候",
        ((7, 10), (20, 23)),
        "按当地时间说声早安或晚上好，添一点有性格的祝愿，不假设对方刚醒或准备睡。",
    ),
    "meal": Direction(
        "饭点关心",
        ((11, 14), (17, 20)),
        "聊一句午餐或晚餐的食物灵感，关心但不查岗，不假设对方饿了、没吃饭或在减肥。",
    ),
    "playful": Direction(
        "轻松互动",
        ((10, 12), (14, 18), (19, 22)),
        "抛个轻松的二选一、小脑洞或玩笑，一句话就能接住，不要连续提问。",
    ),
}

# 仅放行独立的普通告别。带有「别再找我」等额外内容的消息不能据此恢复主动联系。
GOODBYE = re.compile(
    r"(?:(?:我)?(?:先|要|去|先去)?睡(?:觉)?[了啦咯]?[，,。~～\s]*)?"
    r"(?:晚安|再见|拜拜|回聊|回头聊|下次聊|改天聊|bye|good ?night|goodbye)[啦呀咯啊了哦~～！!。.\s]*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Slot:
    kind: str
    due: float
    end: float
    missed: str = ""
    familiar: bool = False
    resumed: bool = False


def fraction(key):
    return int(digest(key)[:12], 16) / 2**48


def pacing(row, cfg):
    """未回复时至少按一天的基准降频。主动回复后，仍须满足普通冷却和空闲时长。"""
    count = row["unanswered"]
    if not count or row["last_send"] is None:
        return 1.0, 0
    steps = max(0, count + 1 - cfg.unanswered_slowdown_start)
    factor = min(cfg.unanswered_max_interval_multiplier, (100 + 35 * steps) / 100)
    base = max(86400, cfg.cooldown_minutes * 60, cfg.opener_idle_hours * 3600)
    return factor, row["last_send"] + math.ceil(round(base * factor, 6))


def _choose(items, seed):
    """按权重挑一项。所有抽签都与轮询次数无关。"""
    draw = fraction(seed) * sum(weight for _, weight in items)
    for value, weight in items:
        draw -= weight
        if draw < 0:
            return value
    return items[-1][0]


def _calendar(date, cfg, earliest, zone):
    """同一小时只算一个时段，每个方向仍然只占一份权重。"""
    windows = {}
    midnight = datetime.combine(date, datetime.min.time(), tzinfo=zone)
    for kind, direction in POOL.items():
        if not getattr(cfg, kind + "_enabled"):
            continue
        for start, stop in direction.windows:
            for hour in range(start, stop):
                if cfg.quiet(hour):
                    continue
                t = midnight.replace(hour=hour)
                if cfg.local(t.timestamp()) != t:
                    continue
                begin = max(t.timestamp(), earliest)
                end = t.timestamp() + 3600
                if end - begin >= 900:
                    windows.setdefault(kind, []).append((begin, end, hour))
    return windows


def _slot(kind, window, key, familiar, missed=""):
    begin, end, hour = window
    due = begin + int(fraction(key) * (end - begin - 900))
    return Slot(kind, due, end, missed, hour in familiar)


def plan(row, cfg, now, familiar=()):
    if (
        not cfg.enabled
        or not cfg.openers_enabled
        or not row
        or not row["authorized"]
        or row["stage"] != "done"
        or row["idle_since"] is None
        or row["unanswered"] >= cfg.unanswered_pause_after
    ):
        return None
    local = cfg.local(now)
    details = dict(row)
    earliest = row["idle_since"] + max(
        cfg.opener_idle_hours * 3600, cfg.idle_minutes * 60
    )
    earliest = max(earliest, details.get("waiting_until") or 0)
    if row["last_send"] is not None:
        earliest = max(earliest, row["last_send"] + cfg.cooldown_minutes * 60)
        earliest = max(earliest, pacing(row, cfg)[1])
    first = max(local.date(), cfg.local(earliest).date())
    last = details.get("last_opener")

    def weight(kind):
        value = getattr(cfg, kind + "_weight")
        return value * 0.25 if kind == last else value

    for date in (first, first + timedelta(days=1)):
        if row["opener_day"] and date.isoformat() <= row["opener_day"]:
            continue
        seed = f"{row['umo']}|{date}"
        options = _calendar(date, cfg, earliest, local.tzinfo)
        if not options:
            continue
        hours = familiar
        kind = _choose([(k, weight(k)) for k in options], seed)
        chosen = _choose(
            [(w, 3 if w[2] in hours else 1) for w in options[kind]], seed + kind
        )
        primary = _slot(kind, chosen, seed + kind + "minute", hours)
        if now < primary.end:
            return primary
        # 抽中的小时已经结束，而且从未尝试过开场。只看下一个仍然有效的
        # 时段；同一小时内多次轮询、重启与打开面板得到同一个结果。
        later = [
            (w, k)
            for k, windows in options.items()
            for w in windows
            if w[1] > now and w[0] >= primary.end
        ]
        if later:
            window = min(w for w, _ in later)
            seed += f"|later|{window[2]}"
            choices = [(k, weight(k)) for w, k in later if w == window]
            other = _choose(choices, seed)
            return _slot(other, window, seed + other + "minute", hours, primary.kind)
    return None


ANGLES = {
    "affection": (
        "把一句惦记藏进一个俏皮的比喻里，亲密程度听人格的。",
        "像路过门口顺手留下的一张小纸条，不问对方在做什么。",
        "想送对方一样不花钱、现实中又买不到的小东西，讲清它的妙处。",
        "挑一件稀松平常的小事，说说有个人能一起分享时有什么不同。",
    ),
    "daily": (
        "观察一个家里小物件的奇怪设计，从一个小细节说起。",
        "挑一个大家常做的小动作，给它起个有画面感的绰号。",
        "挑一种令人放松的声音，说说它让人想到什么。",
        "把一件无聊的生活小事当成比赛，自己先报一个荒唐项目。",
    ),
    "greeting": (
        "把祝福落到今天剩下时间里的一件小事上，不写通用问候语。",
        "打个简短招呼，附送一个能想象出来的小小好运。",
        "给这个时段起个只属于今天的名字，轻轻打个招呼。",
        "用一个声音或颜色打招呼，不假定当地的天气和对方作息。",
    ),
    "meal": (
        "选一道具体的食物，讲讲最值得期待的第一口。",
        "说一种看着奇怪但可能合拍的食物搭配，先亮出自己的立场。",
        "聊一口食物的两种口感，认真偏心其中一种。",
        "给一个常见小吃发个不太正经的奖，附一句理由。",
    ),
    "playful": (
        "来一个各有奇怪副作用的二选一，你先选，别给对方出考题。",
        "给一个日常物品安排一个隐藏职业，随手抛个梗。",
        "假设生活里能多一个很小的按钮，只说一个让人想按的功能。",
        "设想一条只有今天生效的无害小规则，戏说它会闹出什么笑话。",
    ),
}


OPENING = (
    "给好友发一条随手想到的私聊。保留人格的口吻、称呼和分寸。先说具体有意思的那一点，"
    "灵感只作参考，挑一个自己感兴趣的角度，直接说出想法。别报时、查岗或复述写作要求。"
)
OPEN_RULES = (
    "\n没有提供任何历史。不要假装知道对方近况、日程、天气或以前的谈话，不虚构亲身经历。"
    "用日常、安全的话题开口。灵感不贴合时，在同一方向换个切入点。"
    "不催回复、不施压，最多一个问题。" + DRAFT_OUTPUT
)
OPEN_REVIEW = "这是无聊天历史的新开场。方向应吻合，灵感可自由发挥。不能暗示共同经历或猜测对方近况。"
UNANSWERED = "只留一句不需要回答的分享，不提上次、等待或对方有没有回复，别提问。"


def angle_index(kind, local, seed):
    return (local.toordinal() + int(digest(seed + kind)[:8], 16)) % len(ANGLES[kind])


def opening_request(
    persona, kind, local, draft=None, *, seed="", unanswered=0, style="", prompts=None,
    preview_index=None,
):
    direction = POOL[kind]
    custom = prompts or {}
    index = angle_index(kind, local, seed) if preview_index is None else preview_index
    guidance = {
        "开场方向": direction.name,
        "要求": custom.get("direction." + kind, direction.instruction),
        "灵感": custom.get(f"angle.{kind}.{index}", ANGLES[kind][index]),
    }
    if draft is None:
        add_style(guidance, style)
    if unanswered:
        guidance["分寸"] = custom.get("unanswered", UNANSWERED)
    data = {"当地时间": local.strftime("%H:%M")}
    if kind == "greeting":
        data["时段"] = "早晨" if local.hour < 12 else "晚上"
    if kind == "meal":
        data["时段"] = "午饭前后" if local.hour < 15 else "晚饭前后"
    if draft is not None:
        data["草稿"] = draft
        guidance["开场复核"] = custom.get("open_review", OPEN_REVIEW)
        instructions = instructions_for(custom.get("review", REVIEW_TEXT), guidance, REVIEW_RULES)
    else:
        instructions = instructions_for(custom.get("opening", OPENING), guidance, OPEN_RULES)
    prompt = json.dumps(data, ensure_ascii=False)
    if estimate(instructions, prompt) > 3000:
        return None
    return {
        "system_prompt": (persona + "\n" if persona and draft is None else "")
        + instructions,
        "prompt": prompt,
    }
