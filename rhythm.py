"""从最近的可见对话选择话题，不读取时钟或保存文本。"""

import re
from dataclasses import dataclass

from .policy import BUSY, SENSITIVE, normalized


@dataclass(frozen=True)
class Topic:
    kind: str
    index: int
    minutes: int = 0


_CLOSED = Topic("closed", 0)
_LAUGH = re.compile(r"哈{3,}|笑死(?:我了|了)?|救命哈哈+|太好笑了|绷不住了|乐死我了")
_DONE_LAST = re.compile(
    r"(?:但(?:是)?|不过|结果|可|然后|其实|现在|已经|刚刚|刚|终于|现已|都){1,5}"
    r"(?:结束|完成|解决|搞定|修好|弄好|出炉|到家|出结果)[了啦咯]?(?:谢谢你?)?$"
)
_ACK = re.compile(r"嗯+|哦+|噢+|好[的呀啊嘞哒呢]?|行[啊吧]?|对+|是的|收到|ok|哈{2,}|嘿嘿+|嘻嘻+")
_END = re.compile(
    r"(?:嗯+|好的?|行|ok|收到|知道了|明白了|懂了)?"
    r"(?:谢谢你?|多谢|谢了|感谢你?|不用了|没事了|没问题了|就这样吧?|到此为止|结束了|可以了|"
    r"知道了|明白了|懂了|好了|行了)[啊呀啦哈哦呢了]*"
)
_RESOLVED = re.compile(
    r"(?:已(?:经)?(?:解决|搞定|完成)|(?<!就)(?:解决|搞定|弄好|修好|完成|结束)[了啦咯])"
    r"(?:[啊呀啦哈哦呢]|谢谢你?|多谢|谢了)*$"
)
_ONGOING = re.compile(
    r"(?:没|未)(?:有|能)?(?:解决|搞定|完成|弄好|修好|结束)|"
    r"(?:不过|但是|可是|但)又(?:发现|遇到|出现|冒出)|还(?:是)?没好|"
    r"正在|进行中|准备好[了啦]|准备(?:去|再|开始|试|尝试|做|烤)|打算|"
    r"刚开始|出炉前|等(?:着)?(?:出炉|(?:面试|考试|比赛)?结果|回复)|"
    r"(?:我|我现在|还)在(?:做|烤|试|调|等|跑)|(?:我|去|再|先|这就)试(?:试|一下|试看)"
)

# 只有明确的剩余时长才计时。咨询、回忆、惯例或否定句不据此推断进度。
_UNCERTAIN = re.compile(
    r"[?？]|吗|么[呢啊呀]?$|请问|是不是|要不要|需不需要|够不够|多久|多少|怎么|为什么|"
    r"昨天|前天|上次|之前|以前|当时|那时|过去|曾经|原来|本来|刚才|"
    r"每(?:次|天|隔|周|回|\d)|一般|通常|平时|往往|总是|如果|假如|"
    r"不(?:用|必|是|需|想|再|要)|别再|无需|难道"
)
_NUMBER = r"\d{1,4}|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九]"
_DURATION = (
    rf"(?:(?P<number>{_NUMBER})(?P<unit>分钟|个?半?小时"
    rf"(?:零?(?P<extra>{_NUMBER})分钟)?)|半个?小时)"
)
_RANGE = re.compile(r"(?:\d|[一二两三四五六七八九十]|小时|分钟)[到至~～\-—].{1,6}(?:小时|分钟)")
_WAIT = re.compile(
    r"(?:还(?:要|得|需要|需)再?|再|还剩|还有)"
    r"(?:等(?:待)?|过|烤|煮|蒸|炖|焖|发酵|跑|排队)?"
    + _DURATION
    + r"(?!前|[零一二两三四五六七八九十半\d])"
)
_AFTER = re.compile(
    r"(?<![零一二两三四五六七八九十半\d到至点时.-])"
    + _DURATION
    + r"(?:之|以)?后(?:就|才|大概|应该|能|会|可以){0,3}"
    r"(?:出结果|出炉|出分|公布|揭晓|搞定|完工|结束|到家|到站|送到|做好|烤好)"
)


def _number(value):
    if value.isdecimal():
        return int(value)
    digits = "零一二三四五六七八九"
    tens, sep, ones = value.replace("两", "二").partition("十")
    count = digits.index(tens or "一")
    return 10 * count + digits.index(ones or "零") if sep else count


def _wait_minutes(text):
    match = _WAIT.search(text) or _AFTER.search(text)
    if not match:
        return 0
    if not match["number"]:
        return 30
    count = _number(match["number"])
    if match["unit"] == "分钟":
        return count
    return count * 60 + (30 if "半" in match["unit"] else 0) + _number(match["extra"] or "0")


def choose_topic(pairs) -> Topic:
    """只越过最多两轮简短回应，普通分享只在最新一轮承接。"""
    for index, (user, answer) in enumerate(pairs[:3]):
        if BUSY.search(user) or SENSITIVE.search(user + answer):
            return _CLOSED
        key = normalized(user)
        if _ACK.fullmatch(key) or _LAUGH.fullmatch(key) or re.fullmatch(r"[😂🤣]+", user.strip()):
            continue
        if not key or _END.fullmatch(key):
            return _CLOSED
        text = re.sub(r"\s+", "", user)
        # “两小时后应该能结束了”是将来时，“已经结束了”才是收尾。
        uncertain = _UNCERTAIN.search(text)
        if _RANGE.search(text):
            return _CLOSED
        if _DONE_LAST.search(key) and not re.search(r"[?？]", text):
            return _CLOSED
        if not uncertain and (minutes := _wait_minutes(text)):
            return Topic("wait", index, minutes)
        if _RESOLVED.search(key) and not re.search(r"[?？]", text):
            return _CLOSED
        if not uncertain and _ONGOING.search(key):
            return Topic("ongoing", index)
        # 一轮明确的笑声可以承接一件具体趣事。“嗯”“好的”不重开普通话题。
        if index == 1 and len(key) >= 6 and not re.search(r"[?？]", user):
            reaction = pairs[0][0].strip()
            if _LAUGH.fullmatch(normalized(reaction)) or re.fullmatch(r"[😂🤣]{2,}", reaction):
                return Topic("share", 1)
        return _CLOSED if index else Topic("share", 0)
    return _CLOSED
