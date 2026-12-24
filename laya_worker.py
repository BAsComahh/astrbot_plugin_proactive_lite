"""One offline CPU inference. Only JSON via stdin and stdout, never a chat log."""

import contextlib
import json
import os
import sys
from pathlib import Path

QUESTIONS = {
    "boundary": {
        "type": "choice",
        "instructions": "用户是否明确表达想一个人待着、结束话题或不希望再收到消息？只判断用户说了什么。",
        "criteria": {
            "stop": "明确要求独处、停止交流或不必再联系，包括让对方等自己主动开口。",
            "normal": "没有表达以上要求。普通分享、讲述困难、等事情完成、玩笑，都属于此类。",
        },
    },
    "purpose": {
        "type": "choice",
        "instructions": "对这段话的内容分类。关注具体事件和情绪。只选最相关的一项。",
        "criteria": {
            "care": "负面情绪，如紧张、焦虑、压力、难受、担忧或沮丧。",
            "follow": "有进展中的事，打算尝试、动手处理、等待结果，或提到剩余的时间。",
            "play": "笑话、调侃、有趣的糗事、幽默的玩笑。",
            "share": "分享生活中的见闻、风景、照片、感想或普通闲聊。",
        },
    },
}


def run(model, state):
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        TOKENIZERS_PARALLELISM="false",
    )
    import torch
    from laya import Router

    torch.set_num_threads(min(4, os.cpu_count() or 1))
    router = Router(
        default="multilingual",
        models={"multilingual": str(model)},
        device="cpu",
        max_loaded=1,
    )
    result = router.predict(state, QUESTIONS, model="multilingual", max_len=2048)
    return {k: result["answers"][k]["probabilities"] for k in QUESTIONS}


if __name__ == "__main__":
    payload = json.loads(sys.stdin.buffer.read(32768))
    with contextlib.redirect_stdout(sys.stderr):
        result = run(Path.cwd() / "model", payload["state"])
    print(json.dumps(result, allow_nan=False))
