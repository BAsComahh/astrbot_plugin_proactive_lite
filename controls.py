"""面板按需检查及单次运行。没有独立的生成和投递路径。"""

import asyncio
import json
import secrets
import time

from astrbot.api.web import request

from .echo import Echo, project_echo
from .history import current, persona_prompt
from .memory import recent
from .openers import opening_request
from .policy import HISTORY_KEY, build_request, digest, estimate, expression
from .private_chat import platform_name
from .state import expired


class Blocked(Exception):
    """只允许使用本模块内不含私聊数据的原因。"""


class Controls:
    def __init__(self, bot):
        self.bot = bot
        self.pending = {}

    async def inspect(self):
        return await self.handle("inspect", await request.json())

    async def prepare(self):
        return await self.handle("prepare", await request.json())

    async def probe(self):
        return await self.handle("probe", await request.json())

    def target(self, peer, live):
        bot = self.bot
        if bot.closed:
            raise Blocked("插件已停止")
        rows = [r for r in bot.store.targets() if digest(r["umo"])[:12] == peer]
        if len(rows) != 1:
            raise Blocked("请选择已授权的私聊")
        row, cfg, now = rows[0], bot.settings(), bot.now()
        if not cfg or not cfg.enabled or (live and cfg.dry_run):
            raise Blocked("请先检查配置、总开关和运行模式")
        if row["umo"] in bot.workers or row["stage"] not in ("ready", "done"):
            raise Blocked("当前正在处理其他任务，请稍后再试")
        bot.check(row, cfg, allow_idle=True)
        if live:
            reason = bot.store.quota(row["umo"], cfg, now)
            if reason:
                raise Blocked(reason)
            if cfg.quiet(cfg.local(now).hour):
                raise Blocked("当前处于免打扰时段")
        slot = None
        if row["stage"] == "ready":
            if row["dry"] != cfg.dry_run or expired(row, cfg, now):
                raise Blocked("候选已失效，请刷新")
            if live and (reason := bot.store.delay(row, cfg, now)):
                raise Blocked(reason)
        else:
            slot = bot.store.opening_plan(row, cfg, now)
            if live and (not slot or not slot.due <= now < slot.end):
                raise Blocked("暂无已到期的开场机会，请查看运行概览")
        return row, cfg, slot

    async def handle(self, action, body):
        try:
            async with asyncio.timeout(9):
                data = await self._run(action, body)
            return {"status": "ok", "data": data}
        except Blocked as exc:
            return {"status": "error", "message": str(exc)}
        except Exception:  # noqa: BLE001 - 不返回宿主异常、会话信息或原文
            return {
                "status": "error",
                "message": "会话已变化、无权访问或暂不可用，请刷新后重试",
            }

    async def _run(self, action, body):
        if not isinstance(body, dict) or action not in ("inspect", "prepare", "probe"):
            raise Blocked("请求格式无效")
        peer = body.get("peer")
        if not isinstance(peer, str):
            raise Blocked("未选择好友")
        live = action != "inspect"
        bot = self.bot
        row, cfg, slot = self.target(peer, live)
        umo = row["umo"]
        follow = row["stage"] == "ready"
        if not follow and not slot:
            return {
                "message": "暂无候选，未读取对话",
                "pairs": 0,
                "chars": 0,
                "estimate": 0,
                "persona_chars": 0,
                "memory": "未读取",
                "flow": "等待新话题",
            }
        if follow:
            snap, pairs, topic = await bot.followup_inputs(row, cfg)
            cid = row["cid"]
        else:
            mgr = bot.context.conversation_manager
            cid = await mgr.get_curr_conversation_id(umo)
            snap = await current(mgr, umo, cid) if cid else None
            if not snap:
                raise Blocked("没有当前会话")
        identity = await persona_prompt(
            bot.context, umo, platform_name(row), cfg.custom_persona
        )
        if identity is None:
            raise Blocked("当前人格不可用")
        persona = identity.prompt
        if not live:
            when = cfg.local(bot.now())
            if follow:
                bot.check(row, cfg)

                async def authorized():
                    await bot.snapshot(row)
                    return (
                        self.target(peer, False)[0]["ticket"] == row["ticket"]
                        and bot.settings() == cfg
                    )

                echo = Echo()
                if cfg.echo_history:
                    echo = project_echo(
                        bot.store, row, snap, identity.scope, topic, pairs, bot.now(), cfg.topic_hours
                    )
                if echo.closed:
                    memories, status = (), "本地收尾，不读取"
                else:
                    memories, status = await recent(
                        bot.context, bot.directory, umo, cfg, authorized
                    )
                minutes = max(0, int((bot.now() - row["completed"]) // 60))
                draft = build_request(
                    persona,
                    pairs,
                    topic=topic,
                    minutes=minutes,
                    timing=f"{when:%H:%M}，上轮结束于{minutes}分钟前",
                    style=cfg.style_note,
                    prompts=cfg.prompts(),
                    memories=memories,
                    recent=echo.recent,
                )
                flow = expression(topic, minutes)
                if cfg.echo_history:
                    flow = echo.label if echo.closed else f"{flow} · {echo.label}"
            else:
                status, flow = "独立开场不读取记忆", "另起话题"
                draft = opening_request(
                    persona,
                    slot.kind,
                    cfg.local(slot.due),
                    seed=umo,
                    unanswered=row["unanswered"],
                    style=cfg.style_note,
                    prompts=cfg.prompts(),
                )
            if not draft:
                raise Blocked("可用对话不足或超出起草预算")
            used = json.loads(draft["prompt"]).get(HISTORY_KEY, [])
            instructions = (
                draft["system_prompt"].removeprefix(persona + "\n")
                if persona
                else draft["system_prompt"]
            )
            result = {
                "message": "按当前候选估算，未运行 Laya 或生成模型",
                "pairs": len(used),
                "chars": sum(len(u) + len(a) for u, a in used),
                "estimate": 0 if follow and echo.closed else estimate(instructions, draft["prompt"]),
                "persona_chars": len(persona),
                "memory": status,
                "flow": flow,
            }
        latest = await current(bot.context.conversation_manager, umo, cid)
        check, settings, plan = self.target(peer, live)
        if (
            not latest
            or latest.revision != snap.revision
            or settings != cfg
            or check["ticket"] != row["ticket"]
            or check["stage"] != row["stage"]
            or plan != slot
            or check["idle_since"] != row["idle_since"]
        ):
            raise Blocked("候选或会话已改变，请重新检查")
        if not live:
            return result

        # 凭证仅保存在内存，确认前不预留机会。最终校验到提交任务之间没有 await。
        key = (
            umo,
            cfg,
            row["ticket"],
            slot,
            row["idle_since"],
            cid,
            snap.revision,
            identity.scope,
        )
        now = time.monotonic()
        if action == "prepare":
            nonce = secrets.token_urlsafe(24)
            self.pending = {
                p: entry for p, entry in self.pending.items() if entry[1] > now
            }
            self.pending[peer] = (nonce, now + 45, key)
            return {
                "nonce": nonce,
                "message": "将立即运行已到期的"
                + ("近期跟进" if follow else "独立开场")
                + "。可能调用付费模型、占用配额并发送真实 QQ 私聊。45 秒内有效，仍须通过检查。",
            }
        item = self.pending.get(peer)
        if not item or item[0] != body.get("nonce"):
            raise Blocked("确认已过期或已使用，请重新确认")
        self.pending.pop(peer)
        if now >= item[1] or item[2] != key:
            raise Blocked("确认已过期、已使用或候选发生变化")
        if not follow:
            row = bot.store.reserve_opening(umo, cfg, bot.now())
            if not row:
                raise Blocked("候选已过期或已由后台处理")
        bot.schedule(
            bot.evaluate(row, cfg, confirmed_revision=(cid, snap.revision)), umo
        )
        return {"message": "已安排检查，请到决策日志查看结果。"}
