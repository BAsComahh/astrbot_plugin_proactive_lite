"""LivingMemory 的可选后台只读接口。凭证、命中原文和底层异常均不进入面板。"""

import asyncio
import json

from .policy import BUSY, SENSITIVE, digest

OWNER = "astrbot_plugin_livingmemory"


def binding(context, directory, umo):
    try:
        host = context.get_config(umo=umo)
        plugins = host.get("plugin_set", ["*"])
        if OWNER in host.get("disabled_plugins", []) or not (
            "*" in plugins or OWNER in plugins
        ):
            return "", "当前私聊未启用 LivingMemory"
        path = directory / "memory_grants.json"
        if not path.is_file():
            return "", "未配置只读授权"
        if path.stat().st_size > 65536:
            return "", "授权文件过大"
        grants = json.loads(path.read_text("utf-8-sig"))
        grant = grants.get(digest(umo)[:12])
        if not isinstance(grant, str) or not grant.strip():
            return "", "此好友未配置只读授权"
        grant = grant.strip()
        return grant, ""
    except Exception:  # noqa: BLE001 - 文件和服务异常一律不包含凭证
        return "", "授权配置暂不可用"


async def recent(context, directory, umo, cfg, guard):
    if not cfg.memory_enabled:
        return (), "未开启"
    grant, reason = binding(context, directory, umo)
    if not grant:
        return (), reason
    try:
        async with asyncio.timeout(3):
            api = await context.service.require(
                "lxfight/" + OWNER, "memory-recall", timeout=0
            )
            if not await guard() or binding(context, directory, umo)[0] != grant:
                return (), "授权或会话已变化"
            # 原生服务再次核对单一 UMO、当前人格和凭证，仅按时间读取，不做向量检索。
            hits = await api.recent(grant=grant, origin=umo, limit=10)
        if not await guard() or binding(context, directory, umo)[0] != grant:
            return (), "授权或会话已变化"
        if not isinstance(hits, list):
            return (), "服务返回异常"
        selected = []
        left = 300
        for item in hits[:10]:
            raw = item.get("text") if isinstance(item, dict) else None
            if (
                not isinstance(raw, str)
                or grant in raw
                or SENSITIVE.search(raw)
                or BUSY.search(raw)
            ):
                continue
            part = " ".join(raw.split())[: min(120, left)]
            if not part or part in selected:
                continue
            selected.append(part)
            left -= len(part)
            if not left or len(selected) == 4:
                break
        return tuple(selected), f"可用摘录 {len(selected)} 条 · {300 - left} 字"
    except PermissionError:
        return (), "授权无效或与当前会话不符"
    except Exception:  # noqa: BLE001 - 服务可能在重载，绝不回显服务端异常
        return (), "只读服务或配置暂不可用"
