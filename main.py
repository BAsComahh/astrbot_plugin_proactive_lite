"""主动陪伴清凉版 · 已授权的 QQ 好友私聊，近期跟进与独立开场。"""

import asyncio
import base64
import json
import re
import sqlite3
import time
from dataclasses import dataclass, replace
from weakref import WeakKeyDictionary

from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.star import star_map

from .echo import Echo, project_echo
from .history import (
    Persona,
    confirmed,
    current,
    foreground_start,
    persona_prompt,
    projected_pairs,
)
from .local_decision import ADVICE, EXAMPLE, LocalLaya
from .memory import binding, recent
from .openers import GOODBYE, POOL, opening_request, pacing
from .panel import Panel
from .policy import (
    BUSY,
    HISTORY_KEY,
    SENSITIVE,
    Settings,
    allows_new_opening,
    build_request,
    digest,
    is_quiet,
    normalized,
    reject,
)
from .private_chat import friend, onebot_id, platform_name, resolve, send_onebot
from .rhythm import choose_topic
from .state import Store, expired, opportunity, stored_topic

NAME = "astrbot_plugin_proactive_lite"


class PrivateFriend(filter.CustomFilter):
    def filter(self, event, cfg):
        return friend(event)


class AwakeFriend(filter.CustomFilter):
    def filter(self, event, cfg):
        if not friend(event):
            return False
        if event.is_at_or_wake_command:
            return True
        # 此类输入不会进入处理器，但也意味着用户已经回来了。只作废旧机会，
        # 返回 False，避免改变宿主对未带唤醒前缀的聊天的处理。
        plugin = getattr(star_map.get(__name__), "star_cls", None)
        if plugin and not plugin.closed and hasattr(plugin, "store"):
            umo = event.unified_msg_origin
            try:
                row = plugin.store.get(umo)
                if plugin.matches_friend(row, event):
                    text = (event.message_obj.message_str or "").strip()
                    cfg = plugin.settings()
                    if cfg and cfg.enabled and transparent_command(event, text):
                        return False
                    ticket = plugin.store.observe(
                        umo,
                        digest(str(event.message_obj.message_id)),
                        plugin.now(),
                        cfg or Settings(),
                        "未唤醒，取消旧跟进",
                        keep_idle=bool(
                            cfg and cfg.enabled and allows_new_opening(text)
                        ),
                    )
                    if ticket:
                        plugin.cancel(umo)
            except sqlite3.Error:
                plugin.logger.warning("取消跟进时无法访问本地状态。")
        return False


# 只穿透已知的查询和上下文维护命令。维护写入后，snapshot 会拦截旧版本。
# 不把所有斜杠文本都当查询，避免重置、切换人格或停用操作被误忽略。
_MAINTENANCE = frozenset({
    "ctx", "tokens", "上下文", "上下文用量", "pruner", "工具精简",
    "compact", "compress", "stats", "sid", "help",
})


def transparent_command(event, raw):
    if not raw or event.get_extra("provider_request") or not allows_new_opening(raw):
        return False
    prefix = event.get_extra("_consumed_wake_prefix") or ""
    original = raw.removeprefix(prefix).strip()
    if not original or len(original.splitlines()) != 1:
        return False
    # 仅凭标点不能认定宿主处理了命令；未唤醒或插件未安装时仍取消旧候选。
    name = original.split(maxsplit=1)[0].lstrip("/／!").casefold()
    if name not in _MAINTENANCE:
        return False
    matched = [
        f for h in event.get_extra("activated_handlers", [])
        for f in h.event_filters if isinstance(f, (CommandFilter, CommandGroupFilter))
    ]
    return bool(matched) and all(
        isinstance(f, CommandFilter)
        and f.command_name.lstrip("/／!").casefold() in _MAINTENANCE
        and any(n.lstrip("/／!").casefold() == name for n in f.get_complete_command_names())
        for f in matched
    )


def command(event, text):
    return (
        text.startswith(("/", "／", "!"))
        or event.get_extra("provider_request")
        or any(
            isinstance(f, (CommandFilter, CommandGroupFilter))
            for h in event.get_extra("activated_handlers", [])
            for f in h.event_filters
        )
    )


@dataclass
class Attempt:
    # 起草和复核共用一次补救。草稿只保留在当前任务中，重启不重放。
    persona: Persona
    memories: tuple = ()
    grant_hash: str = ""
    retried: bool = False
    echo_expires_at: float | None = None

    def check_echo(self, now):
        if self.echo_expires_at is not None and now >= self.echo_expires_at:
            raise Skip("主动历史已过期，放下本次候选")


class Skip(Exception):
    """仅用于传递本插件定义的不含消息内容的状态说明。"""


def require_text_provider(provider):
    """正常 SDK 请求不给工具，同时检查宿主会在请求中自行添加的能力。"""
    sources = [provider]
    if getattr(provider, "routes", None) and type(provider).__name__ == "QuotaProvider":
        sources.extend(route[1] for route in provider.routes)
    for source in sources:
        config = getattr(source, "provider_config", None)
        if not isinstance(config, dict):
            raise Skip("无法核验模型配置")
        if any(
            config.get(k)
            for k in (
                "gm_native_coderunner",
                "gm_native_search",
                "gm_url_context",
                "xai_native_search",
            )
        ):
            raise Skip("请改用关闭原生工具的模型")
        extra = config.get("custom_extra_body") or {}
        if not isinstance(extra, dict) or any(
            extra.get(k)
            for k in (
                "tools",
                "functions",
                "search_parameters",
                "web_search_options",
                "enable_search",
            )
        ):
            raise Skip("请改用未附加工具的模型")


class ProactiveLite(Star):
    now = staticmethod(time.time)

    def __init__(self, context: Context, config):
        super().__init__(context)
        self.config = config
        self.observed = WeakKeyDictionary()
        self.steered = WeakKeyDictionary()
        self.tasks = set()
        self.workers = {}
        self.closed = False

    def settings(self):
        try:
            return Settings.read(self.config)
        except (ValueError, KeyError, TypeError, OSError):
            return None

    async def initialize(self):
        directory = StarTools.get_data_dir(NAME)
        self.directory = directory
        self.laya = LocalLaya(directory)
        self.last_decision = {}
        self.store = Store(directory / "state.sqlite3", self.now, self.settings())
        self.store.online_since = self.now()
        self.panel = Panel(self, NAME)
        self.store.reset_pending(self.settings() or Settings())
        self.wake = asyncio.Event()
        self.timer = asyncio.create_task(self.poll())

    async def terminate(self):
        if self.closed:
            return
        self.closed = True
        self.panel.close()
        pending = [self.timer, *self.tasks]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self.observed.clear()
        self.steered.clear()
        self.last_decision.clear()
        self.store.db.close()

    def cancel(self, umo):
        task = self.workers.get(umo)
        if task and not task.done():
            task.cancel()

    def schedule(self, coro, umo):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        self.workers[umo] = task

        def cleanup(done):
            self.tasks.discard(done)
            if self.workers.get(umo) is done:
                del self.workers[umo]
            if not done.cancelled() and done.exception():
                self.logger.warning("跟进任务结束时发生内部错误，已停止本次处理。")
                self.store.log("error", "跟进任务异常，本次已停止", umo)

        task.add_done_callback(cleanup)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("plite")
    @filter.custom_filter(PrivateFriend)
    async def plite(self, event: AstrMessageEvent, action: str = "status"):
        """主动陪伴清凉版，管理员在 QQ 好友私聊使用 on / off / status / laya。"""
        if self.closed or not event.is_admin():
            return
        if not friend(event):
            return
        umo = event.unified_msg_origin
        account = onebot_id(event)
        existing = self.store.get(umo)
        if existing and existing["onebot_id"] != account:
            message = (
                "这个适配器 ID 已绑定其他机器人，请为当前账号使用单独的适配器 ID。"
            )
        elif (
            account and action != "off" and resolve(self.context, umo, account) is None
        ):
            message = "OneBot 连接无法核实，请确认每个适配器只连接一个机器人账号。"
        elif action == "laya":
            cfg = self.settings()
            if not cfg or not cfg.laya_enabled:
                message = "Laya 未启用或配置无效"
            elif self.laya.lock.locked():
                message = "Laya 正忙，请稍后再试。"
            else:
                task = asyncio.create_task(
                    self.laya.decide(EXAMPLE, cfg.laya_quiet_threshold)
                )
                self.tasks.add(task)
                try:
                    _, label = await task
                    message = f"Laya 本地自检通过 · {label}\n固定例句「{EXAMPLE}」\n未读取聊天或调用起草模型。"
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    message = "Laya 自检失败，请检查本地运行环境和多语言模型。"
                finally:
                    self.tasks.discard(task)
        elif action not in ("on", "off", "status"):
            message = "用法 /plite on、/plite off、/plite status、/plite laya"
        else:
            if action != "status":
                source = digest(str(event.message_obj.message_id))
                if self.store.consent(
                    umo, action == "on", source, self.now(), onebot_id=account
                ):
                    self.cancel(umo)
                    self.last_decision.pop(umo, None)
            message = self.status(umo)
        yield event.plain_result(message)
        event.stop_event()

    def status(self, umo):
        cfg = self.settings()
        row = self.store.get(umo)
        auth = "已授权" if row and row["authorized"] else "未授权"
        if not cfg:
            return f"主动陪伴清凉版 · {auth} · 配置或时区无效，已暂停"
        now = self.now()
        usage, total = self.store.usage(umo, cfg.local(now).date().isoformat())
        mode = "预演（仍消耗模型额度）" if cfg.dry_run else "实际派发"
        reason = row["reason"] if row else "等待 /plite on"
        limit = (
            self.store.quota(umo, cfg, now)
            if row
            and row["authorized"]
            and cfg.enabled
            and row["stage"] in ("ready", "done")
            else ""
        )
        if limit:
            reason = limit + "，调高后自动复查"
        if (
            not limit
            and row
            and row["stage"] == "ready"
            and cfg.enabled
            and row["dry"] == cfg.dry_run
        ):
            topic = stored_topic(row)
            label = {
                "ongoing": "事情进行中",
                "wait": f"原话提到等待 {topic.minutes} 分钟",
                "share": "普通分享",
            }[topic.kind]
            if topic.index:
                label += f" · 承接倒数第 {topic.index + 1} 轮"
            due, end = opportunity(row, cfg)
            if stale := expired(row, cfg, now):
                reason = stale
            else:
                gate = self.store.delay(row, cfg, now) or (
                    "前台还有对话在进行" if self.active_turn(umo) else "等待后台检查"
                )
                reason = (
                    f"{label} · {gate}\n跟进窗口 {cfg.local(due):%m-%d %H:%M}"
                    f" 至 {cfg.local(end):%m-%d %H:%M}（{cfg.timezone}）"
                )
        delivery = row["delivery"] if row else ""
        if row and row["authorized"] and row["unanswered"]:
            count = row["unanswered"]
            reason += f"\n连续未回 {count}/{cfg.unanswered_pause_after}"
            if count >= cfg.unanswered_pause_after:
                reason += " · 已暂停，等你重新聊天"
            else:
                factor, until = pacing(row, cfg)
                reason += (
                    f" · 冷却 ×{factor:g} 至 {cfg.local(until):%m-%d %H:%M}（{cfg.timezone}）"
                    if now < until
                    else " · 冷却已结束"
                )
        if (
            not limit
            and cfg.enabled
            and cfg.openers_enabled
            and row
            and row["authorized"]
        ):
            if row["topic_kind"] in POOL:
                reason = f"{POOL[row['topic_kind']].name} · {reason}"
            if slot := self.store.opening_plan(row, cfg, now):
                reason += (
                    f"\n{'今日换时段' if slot.missed else '独立开场候选'} · {POOL[slot.kind].name} "
                    f"{cfg.local(slot.due):%m-%d %H:%M}–{cfg.local(slot.end):%H:%M}（{cfg.timezone}）"
                )
                if not self.adapter_ready(umo):
                    reason += "\nQQ 适配器尚未就绪，等恢复后再检查"
            elif (
                row["stage"] == "done"
                and row["unanswered"] < cfg.unanswered_pause_after
            ):
                reason += "\n独立开场 · " + (
                    "等待新聊天或重新授权"
                    if row["idle_since"] is None
                    else "暂无可用时段或话题"
                )
        laya = ""
        if cfg.laya_enabled:
            info = "本地 CPU" if self.laya.ready() else "缺少本地环境"
            laya = f"\nLaya · {info} · 安静阈值 {cfg.laya_quiet_threshold}%"
            if row and row["authorized"] and umo in self.last_decision:
                laya += f"\n上次判断 · {self.last_decision[umo]}"
        return (
            f"主动陪伴清凉版 · {auth} · 总闸{'开' if cfg.enabled else '关'} · {mode}\n"
            f"{reason}\n今日失败 {usage['failures']}/{cfg.daily_failures}，"
            f"派发 {usage['sends']}/{cfg.daily_sends}，全局调用 {total}/{cfg.global_daily_calls}\n"
            f"本聊天已报告 {usage['tokens']} tokens（{usage['reports']}/{usage['calls']} 次）"
            + laya
            + (f"\n上次派发 · {delivery}" if delivery and delivery != reason else "")
        )

    @filter.custom_filter(AwakeFriend, priority=10000)
    async def observe(self, event: AstrMessageEvent):
        if self.closed or not friend(event):
            return
        umo = event.unified_msg_origin
        row = self.store.get(umo)
        if not self.matches_friend(row, event):
            return
        raw = (event.message_obj.message_str or "").strip()
        text = event.get_message_str().strip()
        if re.fullmatch(r"/?plite(?:\s+(?:status|laya))?", text):
            return
        prefix = event.get_extra("_consumed_wake_prefix") or ""
        original = raw.removeprefix(prefix).strip()
        cfg = self.settings()
        if cfg and cfg.enabled and transparent_command(event, raw):
            # 不覆盖原 ticket，不更新空闲时间、未回复计数，也不取消正在运行的任务。
            return
        is_command = bool(command(event, original))
        boundary = not allows_new_opening(raw)
        if not cfg or not cfg.enabled:
            blocked = "总闸关闭或配置无效"
        elif boundary:
            blocked = "忙碌、道别或敏感话题"
        elif not text or original != text or is_command:
            blocked = "命令或非普通文本"
        elif digest(normalized(text)) == row["previous"]:
            blocked = "忽略回声"
        else:
            blocked = ""
        ticket = self.store.observe(
            umo,
            digest(str(event.message_obj.message_id)),
            self.now(),
            cfg or Settings(),
            blocked,
            farewell=bool(
                cfg
                and cfg.enabled
                and GOODBYE.fullmatch(original)
                and original == text
                and not is_command
            ),
            keep_idle=bool(cfg and cfg.enabled and not boundary),
            user_reply=bool(
                text
                and original == text
                and not is_command
                and digest(normalized(text)) != row["previous"]
            ),
        )
        if ticket:
            self.cancel(umo)
            if not blocked:
                self.observed[event] = (ticket, digest(text))
                # 追加输入可能被原生运行时并入前一轮，不再单独触发 on_done。
                turn = self.active_turn(umo)
                parent = getattr(getattr(turn, "input", None), "event", None)
                if (
                    parent is not None
                    and parent in self.observed
                    and parent is not event
                ):
                    self.steered[parent] = (turn.id, ticket, digest(text))

    def active_turn(self, umo):
        runtimes = getattr(getattr(self.context, "agent", None), "_runtimes", {})
        runtime = runtimes.get("astrbot")
        return runtime.active_turn(umo) if runtime else None

    @filter.on_agent_done()
    async def on_done(self, event: AstrMessageEvent, run_context, response):
        if self.closed or event not in self.observed:
            return
        umo = event.unified_msg_origin
        ticket, raw_hash = self.observed[event]
        steering = self.steered.get(event)
        if steering and steering[0] == getattr(
            getattr(run_context.context, "_output_turn", None), "id", None
        ):
            _, ticket, raw_hash = steering
        else:
            steering = None
        if not self.store.matches(self.store.get(umo), ticket, "watch"):
            return
        try:
            bound = await foreground_start(
                self.context.conversation_manager, event, run_context
            )
        except Exception:  # noqa: BLE001 - 宿主异常可能含原始请求，状态只留固定文案
            if not self.closed and not steering:
                self.store.finish(umo, ticket, "读取前台轮次失败", expected="watch")
            return
        if (
            not bound
            or self.closed
            or not self.store.matches(self.store.get(umo), ticket, "watch")
        ):
            return
        del self.observed[event]
        if event.is_stopped() or not response or response.role != "assistant":
            if not steering:
                self.store.finish(umo, ticket, "前台未成功完成", expected="watch")
            return
        prefix = event.get_extra("_consumed_provider_prefix")
        if prefix and digest(event.get_message_str().strip()) == raw_hash:
            raw_hash = digest(event.get_message_str().removeprefix(prefix).strip())
        self.schedule(self.settle(umo, ticket, bound, raw_hash, bool(steering)), umo)

    async def settle(self, umo, ticket, bound, raw_hash, steered=False):
        try:
            async with asyncio.timeout(60):
                pair = await confirmed(
                    self.context.conversation_manager,
                    umo,
                    *bound,
                    raw_hash,
                    steered=steered,
                )
            if not pair and steered:
                # 宿主未合并时，第二条输入可能还要独立完成，不能提前消耗其票据。
                return
            if pair:
                cfg = self.settings()
                if cfg and cfg.enabled:
                    self.store.complete(umo, ticket, self.now(), bound[1], *pair, cfg)
                else:
                    self.store.finish(umo, ticket, "总闸已关闭", expected="watch")
                return
        except Exception:  # noqa: BLE001 - 不把宿主异常详情写入日志
            if not steered:
                self.store.finish(
                    umo, ticket, "等待前台提交超时或读取失败", expected="watch"
                )
            return
        self.store.finish(
            umo, ticket, "无法核实同轮用户输入和成功回复", expected="watch"
        )

    async def poll(self):
        while not self.closed:
            try:
                async with asyncio.timeout(30):
                    await self.wake.wait()
            except TimeoutError:
                pass
            self.wake.clear()
            try:
                if self.now() - (self.panel.checked or self.panel.started) > 180:
                    self.store.online_since = self.now()
                await self.tick()
                self.panel.record()
            except Exception as exc:  # noqa: BLE001 - keep the timer alive, omit exception text
                if not self.panel.failed:
                    self.panel.failed = True
                    self.logger.warning(
                        "跟进轮询异常（%s），将在下一轮重试。", type(exc).__name__
                    )
                    try:
                        self.store.log("error", "后台检查异常，将在下一轮重试")
                    except sqlite3.Error:
                        pass

    async def tick(self):
        if self.closed:
            return
        cfg = self.settings()
        self.store.reset_pending(cfg or Settings())
        for umo in tuple(self.workers):
            if not cfg or not cfg.enabled or self.store.get(umo)["dry"] != cfg.dry_run:
                self.cancel(umo)
        if not cfg or not cfg.enabled:
            return
        now = self.now()
        for row in self.store.ready(now, cfg, self.active_turn):
            umo = row["umo"]
            if umo in self.workers:
                continue
            delay = self.store.quota(umo, cfg, now) or self.store.delay(row, cfg, now)
            if not delay and self.active_turn(umo) is not None:
                delay = "前台还有对话在进行"
            if not delay and not self.adapter_ready(umo):
                delay = "QQ 适配器未就绪，等待恢复"
            if not delay:
                self.schedule(self.evaluate(row, cfg), umo)
            elif row["reason"] != delay:
                self.store.finish(umo, row["ticket"], delay, "ready")
        if cfg.openers_enabled:
            for row in self.store.openings():
                umo = row["umo"]
                if umo in self.workers or self.active_turn(umo) is not None:
                    continue
                if not self.adapter_ready(umo):
                    continue
                if self.store.quota(umo, cfg, now):
                    continue
                slot = self.store.opening_plan(row, cfg, now)
                if slot and now >= slot.due:
                    opening = self.store.reserve_opening(umo, cfg, now)
                    if opening:
                        self.schedule(self.evaluate(opening, cfg), umo)

    def matches_friend(self, row, event):
        return (
            row is not None
            and row["authorized"]
            and row["onebot_id"] == onebot_id(event)
            and (row["onebot_id"] is None or self.adapter_ready(row["umo"]))
        )

    def adapter_ready(self, umo):
        row = self.store.get(umo)
        return (
            row is not None and resolve(self.context, umo, row["onebot_id"]) is not None
        )

    def check(self, row, cfg, *, allow_idle=False):
        umo = row["umo"]
        live = self.store.get(umo)
        current_cfg = self.settings()
        if (
            self.closed
            or not live
            or not live["authorized"]
            or (not allow_idle and live["stage"] == "done")
            or row["ticket"] != live["ticket"]
            or not current_cfg
            or cfg
            != replace(
                current_cfg,
                daily_sends=cfg.daily_sends,
                daily_failures=cfg.daily_failures,
                global_daily_calls=cfg.global_daily_calls,
            )
        ):
            raise Skip("授权、消息或配置已变化")
        uid = umo.split(":", 2)[2]
        if not self.adapter_ready(umo):
            raise Skip("QQ 好友适配器不可用")
        if self.active_turn(umo) is not None:
            raise Skip("前台还有对话在进行")
        host = self.context.get_config(umo=umo)
        rules = host.get("platform_settings", {})
        blocked = {str(s).strip() for s in rules.get("id_blacklist", [])}
        allowed = {str(s).strip() for s in rules.get("id_whitelist", [])} - {""}
        admin = uid in host.get("admins_id", [])
        if umo in blocked or (
            rules.get("enable_id_white_list")
            and allowed
            and umo not in allowed
            and not (admin and rules.get("wl_ignore_admin_on_friend"))
        ):
            raise Skip("会话已被黑白名单限制")
        plugins = host.get("plugin_set", ["*"])
        if (
            NAME in host.get("disabled_plugins", [])
            or host.get("agent", {}).get("runtime", "astrbot") != "astrbot"
            or not ("*" in plugins or NAME in plugins)
            or not host.get("provider_settings", {}).get("enable", True)
        ):
            raise Skip("会话已停用插件或模型")
        return current_cfg

    async def snapshot(self, row, history=False):
        snap = await current(
            self.context.conversation_manager, row["umo"], row["cid"], history
        )
        if (
            not snap
            or snap.revision.head_seq != row["head"]
            or snap.revision.leaf_event_id != row["leaf"]
        ):
            raise Skip("会话或版本已变化")
        return snap

    async def authorized_inputs(self, row, cfg, persona):
        current_persona = await persona_prompt(
            self.context, row["umo"], platform_name(row), cfg.custom_persona
        )
        await self.snapshot(row)
        self.check(row, cfg)
        if current_persona != persona:
            raise Skip("人格已变化")
        return True

    async def memory_inputs(self, row, cfg, persona):
        async def authorized():
            return await self.authorized_inputs(row, cfg, persona)

        snippets, _ = await recent(
            self.context, self.directory, row["umo"], cfg, authorized
        )
        return snippets

    def check_grant(self, umo, attempt):
        # 最后一次 await 后再比对一次。本地撤权或换证后不提交旧材料。
        if attempt.memories:
            grant, _ = binding(self.context, self.directory, umo)
            if not grant or digest(grant) != attempt.grant_hash:
                raise Skip("记忆授权已变化，取消本次联系")

    retry_delay = 120

    async def generate(self, row, cfg, provider, request, action, attempt):
        if not request:
            raise Skip("近期话题不可用或超出输入预算")
        umo, ticket = row["umo"], row["ticket"]
        retry = False
        while True:
            require_text_provider(
                await self.context.provider_manager.get_provider_by_id(provider)
            )
            if attempt.memories:
                # 每次请求前都由原生服务重新确认授权，重试不沿用撤回的内容。
                fresh = await self.memory_inputs(row, cfg, attempt.persona)
                if fresh != attempt.memories:
                    raise Skip("记忆授权或内容已变化，放下本次候选")
            await self.authorized_inputs(row, cfg, attempt.persona)
            cfg = self.check(row, cfg)
            self.check_grant(umo, attempt)
            now = self.now()
            attempt.check_echo(now)
            day = self.store.claim(umo, ticket, cfg, now, action, retry=retry)
            if not day:
                return None
            try:
                async with asyncio.timeout(cfg.timeout_seconds):
                    response = await self.context.llm_generate(
                        chat_provider_id=provider, **request
                    )
                break
            except (TimeoutError, ConnectionError) as exc:
                detail = (
                    "模型调用超时" if isinstance(exc, TimeoutError) else "模型连接中断"
                )
                now = self.now()
                cfg = self.check(row, cfg)
                attempt.check_echo(now + self.retry_delay)
                if (
                    attempt.retried
                    or now + self.retry_delay >= opportunity(row, cfg)[1]
                    or self.store.quota(umo, cfg, now, action)
                    or cfg.quiet(cfg.local(now + self.retry_delay).hour)
                ):
                    raise Skip(detail + "，本次结束") from None
                retry = attempt.retried = True
                label = "复用草稿再复核" if action == "review" else "重新起草"
                self.store.finish(
                    umo, ticket, detail + "，两分钟后" + label, action, expected=action
                )
                await asyncio.sleep(self.retry_delay)
                self.check(row, cfg)
                self.store.log(
                    action,
                    label + "（最后一次）",
                    umo,
                    row["topic_kind"],
                    ticket=ticket,
                )
        self.store.record_usage(umo, day, response, "retry" if retry else action)
        total = getattr(getattr(response, "usage", None), "total", None)
        amount = (
            f"{total:,} tokens" if type(total) is int and total >= 0 else "未上报用量"
        )
        self.store.log(
            action, "模型已返回 · " + amount, umo, row["topic_kind"], ticket=ticket
        )
        if (
            response.role != "assistant"
            or getattr(response, "is_chunk", False)
            or getattr(response, "tools_call_extra_content", None)
            or any(
                not isinstance(c, Plain)
                for c in getattr(getattr(response, "result_chain", None), "chain", ())
            )
            or any(
                getattr(response, key, None)
                for key in ("tools_call_name", "tools_call_ids", "tools_call_args")
            )
            or not isinstance(response.completion_text, str)
        ):
            raise Skip("模型返回异常")
        return (
            response.completion_text
            if action == "review"
            else response.completion_text.strip()
        )

    async def followup_inputs(self, row, cfg):
        snap = await self.snapshot(row, True)
        pairs = projected_pairs(
            json.loads(row["pairs"]), snap, self.now() - cfg.topic_hours * 3600
        )
        if not pairs or BUSY.search(pairs[0][0]) or SENSITIVE.search("".join(pairs[0])):
            raise Skip("无合适的近期话题")
        topic = stored_topic(row)
        if choose_topic(pairs) != topic:
            raise Skip("话题已变化，取消跟进")
        return snap, pairs, topic

    async def evaluate(self, row, cfg, *, confirmed_revision=None):
        umo, ticket = row["umo"], row["ticket"]
        try:
            self.check(row, cfg)
            opening = row["topic_kind"] in POOL
            if opening:
                manager = self.context.conversation_manager
                cid = await manager.get_curr_conversation_id(umo)
                snap = await current(manager, umo, cid, history=False) if cid else None
                if not snap:
                    raise Skip("没有可用的当前会话，请先正常聊一轮")
                if confirmed_revision and (cid, snap.revision) != confirmed_revision:
                    raise Skip("确认后会话已变化")
                row = self.store.bind_opening(row, snap)
                if not row:
                    return
                pairs = []
            else:
                snap, pairs, topic = await self.followup_inputs(row, cfg)
            persona = await persona_prompt(
                self.context, umo, platform_name(row), cfg.custom_persona
            )
            if persona is None:
                raise Skip("会话人格已禁用或不可用")
            echo = Echo()
            if not opening and cfg.echo_history:
                echo = project_echo(
                    self.store, row, snap, persona.scope, topic, pairs, self.now(), cfg.topic_hours
                )
                if echo.closed:
                    raise Skip(echo.label)
                self.store.log("echo", echo.label, umo, topic.kind, ticket=ticket)
            provider = (
                cfg.provider_id or await self.context.get_current_chat_provider_id(umo)
            )
            advice = ""
            if cfg.laya_enabled and not opening:
                cfg = self.check(row, cfg)
                if not self.store.claim(umo, ticket, cfg, self.now(), "decide"):
                    return
                try:
                    # 只处理选中那轮的用户正文。短回应不能冲掉原话题，助手也不能代替用户表态。
                    decision, label = await self.laya.decide(
                        pairs[topic.index][0], cfg.laya_quiet_threshold
                    )
                except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                    raise Skip("Laya 本地判断失败，本次未调用起草模型") from None
                await self.snapshot(row)
                self.check(row, cfg)
                self.last_decision[umo] = label
                self.store.log("laya", label, umo, row["topic_kind"], ticket=ticket)
                if decision == "quiet":
                    self.store.pause_openers(umo, ticket)
                    raise Skip("Laya 建议保持安静，本次未起草")
                advice = cfg.prompts().get("laya." + decision, ADVICE.get(decision, ""))
            now = self.now()
            memories = ()
            grant_hash = ""
            if opening:
                request = opening_request(
                    persona.prompt,
                    row["topic_kind"],
                    cfg.local(now),
                    seed=umo,
                    unanswered=row["unanswered"],
                    style=cfg.style_note,
                    prompts=cfg.prompts(),
                )
            else:
                minutes = max(0, int((now - row["completed"]) // 60))
                timing = f"{cfg.local(now):%H:%M}，上轮结束于{minutes}分钟前"
                self.check(row, cfg)
                if cfg.memory_enabled:
                    grant_hash = digest(binding(self.context, self.directory, umo)[0])
                memories = await self.memory_inputs(row, cfg, persona)
                request = build_request(
                    persona.prompt,
                    pairs,
                    recent=echo.recent,
                    timing=timing,
                    topic=topic,
                    advice=advice,
                    style=cfg.style_note,
                    prompts=cfg.prompts(),
                    minutes=minutes,
                    memories=memories,
                )
            attempt = Attempt(persona, memories, grant_hash, echo_expires_at=echo.expires_at)
            text = await self.generate(row, cfg, provider, request, "draft", attempt)
            if text is None:
                return
            if is_quiet(text) and cfg.skip_is_normal:
                self.store.quiet_finish(umo, ticket)
                return
            if reason := reject(text, pairs, row["previous"], recent=echo.recent):
                raise Skip(reason)
            if cfg.review_enabled:
                # 复核只看起草时已选出的材料，不向另一个提供商扩大发送范围。
                if opening:
                    review = opening_request(
                        "",
                        row["topic_kind"],
                        cfg.local(now),
                        text,
                        seed=umo,
                        unanswered=row["unanswered"],
                        prompts=cfg.prompts(),
                    )
                else:
                    seen = json.loads(request["prompt"])[HISTORY_KEY]
                    review = build_request(
                        "", seen[::-1], text, timing=timing, topic=topic, advice=advice,
                        recent=echo.recent, prompts=cfg.prompts(),
                    )
                verdict = await self.generate(
                    row,
                    cfg,
                    cfg.review_provider_id or provider,
                    review,
                    "review",
                    attempt,
                )
                if verdict is None:
                    return
                if verdict != "PASS":
                    raise Skip("模型复核未通过")
            self.check(row, cfg)
            if cfg.dry_run:
                await self.snapshot(row)
                raise Skip("预演通过，未派发或写回")
            if (
                await persona_prompt(
                    self.context, umo, platform_name(row), cfg.custom_persona
                )
                != persona
            ):
                raise Skip("人格已变化")
            if memories and await self.memory_inputs(row, cfg, persona) != memories:
                raise Skip("记忆授权或内容已变化，不再派发")
            await self.dispatch(row, cfg, snap, text, attempt)
            return
        except Skip as exc:
            reason = str(exc)
        except TimeoutError:
            reason = "模型调用超时"
        except Exception:  # noqa: BLE001 - 提供商异常可能含密钥或提示词
            reason = "读取会话或模型调用失败"
        self.store.finish(umo, ticket, reason)

    async def dispatch(self, row, cfg, snap, text, attempt):
        umo, ticket = row["umo"], row["ticket"]
        chain = MessageChain().message(text).use_markdown(False)
        await self.snapshot(row)
        cfg = self.check(row, cfg)
        self.check_grant(umo, attempt)
        now = self.now()
        attempt.check_echo(now)
        day = self.store.claim(
            umo, ticket, cfg, now, "dispatch", digest(normalized(text))
        )
        if not day:
            return
        reason = "派发结果未知，不重发"
        unmatched = False
        written = None
        try:
            async with asyncio.timeout(cfg.timeout_seconds):
                account = row["onebot_id"]
                if account is None:
                    ok = await self.context.send_message(umo, chain)
                else:
                    adapter = resolve(self.context, umo, account)
                    ok = adapter is not None and await send_onebot(
                        adapter, account, umo.rsplit(":", 1)[1], text
                    )
            if ok is not True:
                unmatched = ok is False
                reason = "平台未匹配，不重发"
                return
            reason = "平台调用已返回，写回冲突或失败，不重发"
            await self.snapshot(row)
            self.check(row, cfg)
            writer = await self.context.conversation_manager.create_event_writer(
                row["cid"],
                unified_msg_origin=umo,
                expected_revision=snap.revision,
                snapshot=snap,
                link_display=False,
            )
            event_id = (
                base64.urlsafe_b64encode(bytes.fromhex(ticket)).decode().rstrip("=")
            )
            await writer.append_message(
                {"role": "assistant", "content": text}, event_id=event_id
            )
            # 写回期间可能已在面板关闭 Echo，不能用旧配置重新插入刚清掉的引用。
            live = self.settings()
            if cfg.echo_history and live and live.enabled and live.echo_history:
                written = (event_id, attempt.persona.scope)
            reason = "平台调用已返回，已写回，送达未确认"
        except Exception:  # noqa: BLE001 - 平台与存储异常可能含消息正文
            self.logger.warning(reason)
        finally:
            self.store.delivered(row, day, reason, unmatched=unmatched, written=written)
