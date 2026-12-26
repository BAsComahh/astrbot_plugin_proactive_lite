"""Dashboard-only monitoring. Reading a projection never reserves an opportunity."""

import json
from datetime import timedelta
from pathlib import Path

from astrbot.api.web import request

from .controls import Controls
from .openers import POOL, pacing
from .policy import Settings, digest
from .prompts import catalog, preview
from .state import QUIET_FINISH, expired, opportunity

SCHEMA = {
    k: v
    for k, v in json.loads(
        Path(__file__).with_name("_conf_schema.json").read_text("utf8")
    ).items()
    if not v.get("invisible") or k == "prompt_overrides"
}
TOPICS = {k: v.name for k, v in POOL.items()} | {
    "share": "普通分享",
    "wait": "约定等待",
    "ongoing": "进行中的事",
}
PHASES = {
    "system": "运行",
    "error": "异常",
    "consent": "授权",
    "watch": "收到消息",
    "ready": "跟进等待",
    "opening": "开场检查",
    "decide": "本地判断",
    "echo": "主动历史",
    "laya": "Laya",
    "draft": "起草",
    "review": "复核",
    "dispatch": "派发",
    "result": "派发结果",
    "done": "本次结束",
    "plan": "时机",
}


def window(cfg, start, end):
    return f"{cfg.local(start):%m-%d %H:%M} – {cfg.local(end):%H:%M}"


def describe(bot, row, cfg, now):
    """Project the scheduler's current gates, not a promise of delivery."""
    umo = row["umo"]
    date = cfg.local(now).date()
    usage, _ = bot.store.usage(umo, date.isoformat())
    limit = bot.store.quota(umo, cfg, now)
    factor, until = pacing(row, cfg)
    if row["last_send"] is not None:
        until = max(until, row["last_send"] + cfg.cooldown_minutes * 60)
    kind, due, end = "", None, None
    notes = []
    backfill = False
    familiar = False
    if not cfg.enabled:
        reason = "主动跟进已关闭"
    elif limit and row["stage"] in ("ready", "done"):
        reason = limit
        if row["stage"] == "ready" and not expired(row, cfg, now):
            _, deadline = opportunity(row, cfg)
            notes.append(
                f"「{TOPICS[row['topic_kind']]}」保留至 {cfg.local(deadline):%m-%d %H:%M}，额度恢复后重新检查。"
            )
        elif cfg.openers_enabled and row["idle_since"] is not None:
            notes.append("恢复额度后重新选时段，已过期的话题不会补发。")
        if min(cfg.daily_sends, cfg.daily_failures, cfg.global_daily_calls) > 0:
            notes.append("当地零点重置。调高上限后立即复查。")
        elif not min(cfg.daily_sends, cfg.daily_failures, cfg.global_daily_calls):
            notes.append("上限为零时持续暂停，调高后立即复查。")
    elif row["stage"] == "ready":
        due, end = opportunity(row, cfg)
        kind = row["topic_kind"]
        reason = (
            expired(row, cfg, now) or bot.store.delay(row, cfg, now) or "等待后台检查"
        )
        if until >= end:
            notes.append("冷却会覆盖整个剩余窗口")
    elif row["stage"] != "done":
        reason = row["reason"]
        kind = row["topic_kind"]
    elif row["unanswered"] >= cfg.unanswered_pause_after:
        reason = "连续未回已达上限，等待新聊天"
    elif not cfg.openers_enabled:
        reason = "独立开场已关闭，等待新话题"
    elif row["idle_since"] is None:
        reason = "独立开场暂停，等待正常聊天"
    else:
        slot = bot.store.opening_plan(row, cfg, now)
        if slot:
            kind, due, end = slot.kind, slot.due, slot.end
            reason = "等待独立开场" if due > now else "已到开场时段，等待检查"
            backfill, familiar = bool(slot.missed), slot.familiar
            if slot.missed:
                reason = "今天还有机会聊聊" if due > now else "已到新时段，等待检查"
                notes.append(
                    f"原定「{TOPICS[slot.missed]}」时段已过，改选当下合适的开场。"
                )
            if slot.familiar:
                notes.append("这个时段前后一小时，最近六天里至少有三天聊过。")
            if slot.resumed and due > now:
                notes.append("刚刚启动或恢复运行，先留几分钟，再考虑开口。")
            if cfg.local(due).date() > date:
                reason = "今天不再开场"
                if row["opener_day"] == date.isoformat():
                    notes.append("今天已尝试过独立开场，等下次聊天或新的时段。")
                else:
                    prev = bot.store.opening_plan(
                        row,
                        cfg,
                        cfg.local(now)
                        .replace(hour=0, minute=0, second=0, microsecond=0)
                        .timestamp(),
                    )
                    if prev and cfg.local(prev.due).date() == date and prev.end <= now:
                        notes.append(
                            f"今天的「{TOPICS[prev.kind]}」窗口已过（{window(cfg, prev.due, prev.end)}），不补发"
                        )
                    else:
                        notes.append("今天没有符合等待和时段要求的开场")
        else:
            reason = "没有可用的开场时段，请检查话题开关和免打扰"
    if cfg.enabled:
        if not bot.adapter_ready(umo):
            notes.append("QQ 适配器未就绪，恢复前不占开场机会")
        if row["waiting_until"] and now < row["waiting_until"]:
            notes.append(
                f"你提到的等待时间到 {cfg.local(row['waiting_until']):%m-%d %H:%M}，此前不另开话题。"
            )
        if bot.active_turn(umo) is not None:
            notes.append("前台对话进行中")
        if cfg.quiet(cfg.local(now).hour):
            notes.append("当前处于免打扰时段")
        if until > now:
            notes.append(f"冷却 ×{factor:g} 至 {cfg.local(until):%m-%d %H:%M}")
    if cfg.dry_run:
        notes.append("仅预演，起草仍会消耗模型额度")
    if cfg.laya_enabled and not bot.laya.ready():
        notes.append("Laya 环境缺失，近期跟进将跳过")
    return {
        "peer": digest(umo)[:12],
        "stage": row["stage"],
        "reason": reason,
        "notes": notes,
        "kind": TOPICS.get(kind, ""),
        "due": due,
        "end": end,
        "backfill": backfill,
        "familiar": familiar,
        "last": (
            "当时额度不足，已放下该话题"
            if row["stage"] == "done" and not limit and "额度" in row["reason"]
            else row["reason"]
        ),
        "last_send": row["last_send"],
        "delivery": row["delivery"],
        "received": row["received"],
        "unanswered": row["unanswered"],
        "idle_since": row["idle_since"],
        "usage": {
            **{
                k: usage[k]
                for k in ("drafts", "failures", "sends", "calls", "reports", "tokens")
            },
            "phases": bot.store.phases(umo, date.isoformat(), usage),
        },
    }


def lifecycles(logs):
    """关联同一张票据的步骤。旧版只有好友代号，用明确的入站和开场边界分段。"""
    groups, legacy = {}, {}
    for item in reversed(logs):
        phase, peer = item["phase"], item["peer"]
        if (
            phase
            not in {
                "watch",
                "opening",
                "ready",
                "decide",
                "laya",
                "echo",
                "draft",
                "review",
                "dispatch",
                "result",
                "done",
            }
            or not peer
        ):
            continue
        key = item["flow"]
        if not key:
            if phase in ("watch", "opening") or peer not in legacy:
                legacy[peer] = f"old-{item['id']}"
            key = legacy[peer]
            if phase in ("result", "done"):
                legacy.pop(peer, None)
        groups.setdefault((peer, key), []).append(item)
    rows = []
    for (peer, key), steps in groups.items():
        phases = {s["phase"] for s in steps}
        if not phases.intersection(
            {"opening", "ready", "decide", "draft", "review", "dispatch", "result"}
        ):
            continue
        last = steps[-1]
        phase, reason = last["phase"], last["detail"]
        # 快速连发的普通聊天会替换候选。未开始判断的中间轮次只在详细版保留。
        if not phases.intersection(
            {"opening", "decide", "draft", "review", "dispatch", "result"}
        ) and (
            reason == "新消息到达，取消原计划"
            or (key.startswith("old-") and phase == "ready" and legacy.get(peer) != key)
        ):
            continue
        if phase == "result":
            if "未匹配" in reason:
                status = "未发出"
            elif "未知" in reason:
                status = "结果未知"
            elif "已写回" in reason:
                status = "已派发"
            else:
                status = "写回异常"
        elif phase == "done" and reason == QUIET_FINISH:
            status = "已跳过"
        elif phase == "done":
            status = (
                "结果未知"
                if "dispatch" in phases
                else ("未发出" if "draft" in phases else "已跳过")
            )
        elif key.startswith("old-"):
            status = "旧记录"
        else:
            status = "等待中" if phase == "ready" else "处理中"
        rows.append(
            {
                "id": steps[0]["id"],
                "end": last["id"],
                "peer": peer,
                "topic": next(
                    (s["topic"] for s in reversed(steps) if s["topic"]), "话题跟进"
                ),
                "status": status,
                "steps": [s["id"] for s in steps],
            }
        )
    return sorted(rows, key=lambda r: r["end"], reverse=True)


class Panel:
    def __init__(self, bot, name):
        self.bot = bot
        self.started = bot.now()
        self.checked = None
        self.failed = False
        self.previous = {}
        self.routes = []
        self.controls = Controls(bot)
        register = getattr(bot.context, "register_web_api", None)
        if register:
            for suffix, handler, method in (
                ("status", self.status, "GET"),
                ("config", self.config, "GET"),
                ("save", self.save, "POST"),
                ("preview", self.preview, "POST"),
                ("inspect", self.controls.inspect, "POST"),
                ("prepare", self.controls.prepare, "POST"),
                ("probe", self.controls.probe, "POST"),
            ):
                route = f"/{name}/panel/{suffix}"
                register(route, handler, [method], "主动联系 · " + suffix)
                self.routes.append((route, handler))
        self.bot.store.log("system", "插件已启动，约每 30 秒检查一次")

    def close(self):
        self.controls.pending.clear()
        registry = getattr(self.bot.context, "registered_web_apis", None)
        if isinstance(registry, list):
            registry[:] = [r for r in registry if (r[0], r[1]) not in self.routes]

    def record(self):
        bot, now = self.bot, self.bot.now()
        self.checked = now
        with bot.store.db:
            bot.store.db.execute(
                "DELETE FROM activity WHERE at < ?", (now - 7 * 86400,)
            )
        if self.failed:
            bot.store.log("system", "后台检查已恢复")
        self.failed = False
        cfg = bot.settings()
        if not cfg:
            if self.previous != {"invalid": True}:
                bot.store.log("error", "配置或时区无效，已暂停")
            self.previous = {"invalid": True}
            return
        current = {}
        for row in bot.store.targets():
            info = describe(bot, row, cfg, now)
            parts = [info["reason"]]
            if info["due"]:
                parts.append(info["kind"] + " " + window(cfg, info["due"], info["end"]))
            parts.extend(info["notes"])
            msg = " · ".join(parts)
            current[info["peer"]] = msg
            if self.previous.get(info["peer"]) != msg and row["stage"] in (
                "done",
                "ready",
            ):
                bot.store.log("plan", msg, row["umo"])
        self.previous = current

    def snapshot(self):
        bot, now = self.bot, self.bot.now()
        cfg = bot.settings()
        tz = cfg or Settings()
        day = tz.local(now).date()
        db = bot.store.db
        usage = [
            dict(r)
            for r in db.execute(
                "SELECT day,SUM(drafts) drafts,SUM(failures) failures,SUM(sends) sends,SUM(calls) calls,SUM(tokens) tokens,SUM(reports) reports FROM usage WHERE day BETWEEN ? AND ? GROUP BY day ORDER BY day DESC",
                ((day - timedelta(days=6)).isoformat(), day.isoformat()),
            )
        ]
        logs = [
            dict(r)
            for r in db.execute(
                "SELECT id,at,phase,detail,topic,peer,flow FROM activity WHERE phase!='config' AND at>=? ORDER BY id DESC LIMIT 1000",
                (now - 7 * 86400,),
            )
        ]
        for item in logs:
            item["topic"] = TOPICS.get(item["topic"], "")
            item["label"] = PHASES.get(item["phase"], "检查")
        return {
            "now": now,
            "started": self.started,
            "checked": self.checked,
            "failed": self.failed,
            "alive": not bot.timer.done(),
            "valid": bool(cfg),
            "zone": tz.timezone,
            "options": {
                k: getattr(tz, k)
                for k in (
                    "enabled",
                    "dry_run",
                    "quiet_start",
                    "quiet_end",
                    "openers_enabled",
                    "daily_failures",
                    "daily_sends",
                    "global_daily_calls",
                    "unanswered_pause_after",
                    "laya_enabled",
                    "review_enabled",
                    "opener_idle_hours",
                )
            },
            "laya_ready": bot.laya.ready(),
            "today": day.isoformat(),
            "usage": usage,
            "logs": logs,
            "events": lifecycles(logs),
            "targets": [describe(bot, r, cfg, now) for r in bot.store.targets()]
            if cfg
            else [],
        }

    def values(self):
        return {k: self.bot.config.get(k, v["default"]) for k, v in SCHEMA.items()}

    def revision(self):
        return digest(json.dumps(self.values(), sort_keys=True))

    async def status(self):
        return {"status": "ok", "data": self.snapshot()}

    async def config(self):
        providers = []
        for model in self.bot.context.get_all_providers():
            key = model.provider_config.get("id")
            if isinstance(key, str) and key:
                providers.append(key)
        return {
            "status": "ok",
            "data": {
                "values": self.values(),
                "schema": SCHEMA,
                "prompts": catalog(),
                "providers": providers,
                "revision": self.revision(),
            },
        }

    async def preview(self):
        try:
            return {"status": "ok", "data": preview(await request.json())}
        except (TypeError, ValueError, KeyError):
            return {"status": "error", "message": "请检查场景与提示词长度，或缩短内容后重新预览"}

    async def save(self):
        return self.apply(await request.json())

    def apply(self, body):
        bot = self.bot

        def fail(message):
            return {"status": "error", "message": message}

        if (
            bot.closed
            or not isinstance(body, dict)
            or body.get("revision") != self.revision()
        ):
            return fail("设置已经变化，请重新读取后再保存")
        changes = body.get("values")
        if (
            not isinstance(changes, dict)
            or not changes
            or changes.keys() - SCHEMA.keys()
        ):
            return fail("请检查提交的设置项")
        old = self.values()
        try:
            cfg = Settings.read(dict(bot.config) | changes)
            for name in changes:
                if isinstance(changes[name], str) and len(changes[name]) > (
                    32000 if name in ("custom_persona", "prompt_overrides") else 512
                ):
                    return fail("设置内容过长，请缩短后保存")
        except (ValueError, TypeError, KeyError, OSError, OverflowError) as exc:
            field = str(exc)
            title = SCHEMA.get(field, {}).get("description", "时区、数值范围或格式")
            return fail(f"无法保存，请检查{title}")
        try:
            bot.config.save_config({k: getattr(cfg, k) for k in changes})
        except Exception:  # noqa: BLE001 - keep disk errors out of the page
            bot.config.update(old)
            return fail("无法保存到磁盘，请检查配置文件权限")
        self.controls.pending.clear()
        bot.store.reset_pending(cfg)
        bot.wake.set()
        return {
            "status": "ok",
            "data": {"revision": self.revision(), "values": self.values()},
        }
