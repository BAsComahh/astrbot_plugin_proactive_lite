"""Bounded, offline Laya classification. No shell, remote endpoint or model tools."""

import asyncio
import json
import math
import os
import subprocess
from pathlib import Path

from .policy import excerpt

LABELS = {
    "quiet": "保持安静",
    "care": "情绪关怀",
    "follow": "接回话题",
    "play": "轻松互动",
    "share": "日常分享",
    "neutral": "沿用本地判断",
}
ADVICE = {
    "care": "如果确有压力或失落，先接住感受，不问结果、不做诊断，不凭空添加情绪。",
    "follow": "可以顺着未完的细节表达惦记。没有新进展也没关系，不催结果。",
    "play": "对方在开玩笑时才轻轻接梗，别拿对方的困难开玩笑。",
    "share": "像朋友一样分享一点感想，不虚构自己的经历，不硬加问题。",
}
EXAMPLE = "哈哈哈，我的猫把自己关在了纸箱里"


def interpret(scores, threshold):
    def validate(key, options):
        group = scores[key]
        if (
            not isinstance(group, dict)
            or set(group) != set(options)
            or any(
                type(x) not in (float, int) or not math.isfinite(x) or not 0 <= x <= 1
                for x in group.values()
            )
            or abs(sum(group.values()) - 1) > 0.01
        ):
            raise ValueError("Invalid Laya scores")
        return group

    boundary = validate("boundary", ("stop", "normal"))
    purpose = validate("purpose", ADVICE)
    if boundary["stop"] >= threshold / 100:
        return "quiet", f"保持安静 {boundary['stop']:.0%}"
    choice = max(purpose, key=purpose.get)
    label = f"{LABELS[choice]} {purpose[choice]:.0%}"
    if purpose[choice] < 0.55:
        return "neutral", label + " · 把握不足，沿用本地判断"
    return choice, label


class LocalLaya:
    def __init__(self, folder):
        self.root = (folder / "laya_runtime").resolve()
        self.python = (
            self.root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        self.lock = asyncio.Lock()

    def ready(self):
        return self.python.is_file() and all(
            (self.root / "model" / name).is_file()
            for name in (
                "model.safetensors",
                "rl_agent_config.json",
                "encoder/config.json",
                "tokenizer/tokenizer.json",
            )
        )

    async def decide(self, text, threshold):
        if not self.ready():
            raise FileNotFoundError("Missing Laya runtime")
        payload = json.dumps({"state": excerpt(text, 400)}, ensure_ascii=False).encode()
        # Restrict inherited environment to ordinary OS paths. No user-specified executable.
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "TEMP",
                "TMP",
                "HOME",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "SYSTEMDRIVE",
                "PROGRAMDATA",
                "COMSPEC",
                "USERNAME",
            }
        }
        async with self.lock:
            proc = await asyncio.create_subprocess_exec(
                str(self.python),
                "-I",
                "-X",
                "utf8",
                str(Path(__file__).with_name("laya_worker.py").resolve()),
                cwd=self.root,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                async with asyncio.timeout(60):
                    raw, _ = await proc.communicate(payload)
                if proc.returncode or len(raw) > 4096:
                    raise ValueError("Laya worker failed")
                return interpret(json.loads(raw), threshold)
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
