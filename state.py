"""短事务内完成版本校验、占位和额度扣减。永不在事务里 await。"""

import json
import sqlite3
import time
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from .history import projected_pairs
from .openers import POOL, fraction, pacing, plan
from .policy import digest
from .rhythm import Topic, choose_topic

QUIET_FINISH = "模型选择静默，不计失败"


def stored_topic(row):
    return Topic(
        kind=row["topic_kind"], index=row["topic_index"], minutes=row["wait_minutes"]
    )


def opportunity(row, cfg):
    """配置只决定等待下限和窗口，临时的冷却/免打扰不能把窗口不断往后推。"""
    if row["topic_kind"] in POOL:
        return row["topic_at"], row["inherited_end"]
    due = row["completed"] + cfg.idle_minutes * 60
    if row["topic_kind"] == "share":
        due = max(due, row["completed"] + cfg.share_delay_minutes * 60)
    elif row["topic_kind"] == "wait":
        due = max(due, row["topic_at"] + row["wait_minutes"] * 60)
    expiry = row["topic_at"] + cfg.topic_hours * 3600
    end = min(expiry, due + cfg.followup_window_minutes * 60)
    if row["inherited_end"] is not None:
        end = min(end, row["inherited_end"])
    return due, end


def expired(row, cfg, now):
    due, end = opportunity(row, cfg)
    if row["topic_kind"] in POOL:
        if not cfg.openers_enabled or not getattr(cfg, row["topic_kind"] + "_enabled"):
            return "独立开场或该话题已关闭"
        return "开场窗口已过" if now >= end else ""
    if max(now, due) >= row["topic_at"] + cfg.topic_hours * 3600:
        return "话题已过期或等待超出有效期"
    if max(now, due) >= end:
        return "错过跟进时机，不再补发"
    return ""


class Store:
    def __init__(self, path, clock=time.time, settings=None):
        self.clock = clock
        self.online_since = None
        self.db = sqlite3.connect(path, timeout=1)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS target (
                umo TEXT PRIMARY KEY, authorized INTEGER DEFAULT 0,
                ticket TEXT, source TEXT, received REAL, completed REAL,
                stage TEXT DEFAULT 'done', reason TEXT DEFAULT '',
                dry INTEGER, cid TEXT, head INTEGER, leaf TEXT,
                pairs TEXT DEFAULT '[]', last_send REAL, previous TEXT,
                delivery TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS echo_ref (
                umo TEXT, cid TEXT, scope TEXT, event_id TEXT, sent REAL,
                PRIMARY KEY (umo, event_id)
            );
            CREATE TABLE IF NOT EXISTS usage (
                day TEXT, umo TEXT, drafts INTEGER DEFAULT 0,
                calls INTEGER DEFAULT 0, sends INTEGER DEFAULT 0,
                tokens INTEGER DEFAULT 0, reports INTEGER DEFAULT 0,
                PRIMARY KEY(day, umo)
            );
            CREATE TABLE IF NOT EXISTS phase_usage (
                day TEXT, umo TEXT, phase TEXT, calls INTEGER DEFAULT 0,
                reports INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
                PRIMARY KEY(day, umo, phase)
            );
            CREATE TABLE IF NOT EXISTS seen (
                umo TEXT, kind TEXT, fingerprint TEXT, received REAL,
                PRIMARY KEY(umo, kind, fingerprint)
            );
            CREATE INDEX IF NOT EXISTS seen_date ON seen(kind, received);
        """)
        with self.db:
            # 0.1.x 的待办缺少话题选择依据。升级不补发，原授权和当日用量照常保留。
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(target)")}
            # 旧版只允许 qq_official。NULL 永远代表官方授权，不自动转换为 OneBot。
            if "onebot_id" not in columns:
                self.db.execute("ALTER TABLE target ADD COLUMN onebot_id TEXT")
            if "ticket" not in columns:
                self.db.execute("ALTER TABLE target ADD COLUMN ticket TEXT")
            if "topic_kind" not in columns:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("ALTER TABLE target ADD COLUMN topic_kind TEXT")
                self.db.execute("ALTER TABLE target ADD COLUMN topic_index INTEGER")
                self.db.execute("ALTER TABLE target ADD COLUMN topic_at REAL")
                self.db.execute("ALTER TABLE target ADD COLUMN wait_minutes INTEGER")
                self.db.execute("ALTER TABLE target ADD COLUMN inherited_end REAL")
                self.db.execute("""UPDATE target SET stage='done', reason='版本更新，等待新聊天',
                                   pairs='[]' WHERE stage='ready'""")
            # 已授权的旧会话不自动获得独立开场，等下一次正常聊天或重新授权。
            if "idle_since" not in columns:
                self.db.execute("ALTER TABLE target ADD COLUMN idle_since REAL")
                self.db.execute("ALTER TABLE target ADD COLUMN opener_day TEXT")
            if "unanswered" not in columns:
                self.db.execute(
                    "ALTER TABLE target ADD COLUMN unanswered INTEGER NOT NULL DEFAULT 0"
                )
            if "last_opener" not in columns:
                self.db.execute("ALTER TABLE target ADD COLUMN last_opener TEXT")
            if "waiting_until" not in columns:
                self.db.execute("ALTER TABLE target ADD COLUMN waiting_until REAL")
                self.db.execute(
                    """UPDATE target SET waiting_until=topic_at+wait_minutes*60
                       WHERE topic_kind='wait' AND stage='ready'"""
                )
            if "draft_day" not in columns:
                self.db.execute("ALTER TABLE target ADD COLUMN draft_day TEXT")
                self.db.execute(
                    "ALTER TABLE target ADD COLUMN hold_review INTEGER DEFAULT 0"
                )
                # 旧版到限时已关闭跟进。仅恢复仍在原窗口内、未起草的候选。
                if settings and settings.enabled:
                    for item in self.db.execute("""SELECT * FROM target
                        WHERE authorized=1 AND stage='done' AND pairs!='[]'
                        AND topic_kind IN ('wait','ongoing','share')
                        AND reason IN ('派发额度已用完','起草额度已用完','全局额度不足以完成起草和复核')""").fetchall():
                        if item["dry"] == settings.dry_run and not expired(
                            item, settings, self.clock()
                        ):
                            self.db.execute(
                                """UPDATE target SET stage='ready',reason='重新核对额度'
                                            WHERE umo=?""",
                                (item["umo"],),
                            )
            if "failures" not in {
                r[1] for r in self.db.execute("PRAGMA table_info(usage)")
            }:
                self.db.execute(
                    "ALTER TABLE usage ADD COLUMN failures INTEGER DEFAULT 0"
                )
                self.db.execute("UPDATE usage SET failures=max(0,drafts-sends)")
            self._init_log()
            self.db.execute("""UPDATE target SET stage='done',
                reason=CASE WHEN stage='dispatch' THEN '派发结果未知，不重发'
                            ELSE '中断，未重试' END
                WHERE stage NOT IN ('ready','done')""")

    def _init_log(self):
        # Only this connection installs triggers. Old versions can still open the DB.
        self.db.create_function("log_clock", 0, self.clock)
        self.db.create_function("log_alias", 1, lambda umo: digest(umo)[:12])
        self.db.create_function("flow_id", 1, lambda t: digest(t)[:20] if t else None)
        self.db.execute("""CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY, at REAL, peer TEXT, phase TEXT,
            topic TEXT, detail TEXT, flow TEXT
        )""")
        if "flow" not in {r[1] for r in self.db.execute("PRAGMA table_info(activity)")}:
            self.db.execute("ALTER TABLE activity ADD COLUMN flow TEXT")
        self.db.executescript("""
            CREATE TEMP TRIGGER finish_draft AFTER UPDATE ON target
            WHEN OLD.stage IN ('draft','review') AND
                 (NEW.ticket IS NOT OLD.ticket OR NEW.stage='done')
            BEGIN
                UPDATE usage SET failures=failures+1
                WHERE umo=OLD.umo AND day=OLD.draft_day
                AND NOT (OLD.stage='draft' AND NEW.stage='done'
                         AND OLD.ticket IS NEW.ticket AND NEW.draft_day IS NULL);
            END;
            CREATE TEMP TRIGGER activity_insert AFTER INSERT ON target BEGIN
                INSERT INTO activity(at,peer,phase,topic,detail)
                VALUES(log_clock(),log_alias(NEW.umo),'consent',NULL,NEW.reason);
            END;
            CREATE TEMP TRIGGER activity_change AFTER UPDATE ON target
            WHEN NEW.stage IS NOT OLD.stage OR NEW.reason IS NOT OLD.reason
                OR NEW.authorized IS NOT OLD.authorized OR NEW.ticket IS NOT OLD.ticket
            BEGIN
                INSERT INTO activity(at,peer,phase,topic,detail,flow)
                SELECT log_clock(), log_alias(OLD.umo),'done',OLD.topic_kind,
                       CASE WHEN NEW.authorized=0 THEN '已撤回授权'
                            ELSE '新消息到达，取消原计划' END, flow_id(OLD.ticket)
                WHERE OLD.ticket IS NOT NULL AND NEW.ticket IS NOT OLD.ticket
                      AND OLD.stage NOT IN ('done','dispatch','watch');
                INSERT INTO activity(at,peer,phase,topic,detail,flow)
                VALUES(log_clock(),log_alias(NEW.umo),
                    CASE WHEN NEW.authorized IS NOT OLD.authorized OR NEW.ticket IS NULL THEN 'consent'
                         WHEN NEW.stage='done' AND OLD.stage='dispatch' AND NEW.ticket IS OLD.ticket THEN 'result'
                         ELSE NEW.stage END,
                    NEW.topic_kind, NEW.reason, flow_id(NEW.ticket));
            END;
            CREATE TEMP TRIGGER activity_limit AFTER INSERT ON activity BEGIN
                DELETE FROM activity WHERE id <= NEW.id-1000;
            END;
        """)

    def log(self, phase, detail, umo="", topic=None, *, ticket=None):
        # Only fixed reasons, derived scores and timestamps. Never log raw model output.
        with self.db:
            self.db.execute(
                "INSERT INTO activity(at,peer,phase,topic,detail,flow) VALUES(?,?,?,?,?,flow_id(?))",
                (
                    self.clock(),
                    digest(umo)[:12] if umo else "",
                    phase,
                    topic,
                    detail,
                    ticket,
                ),
            )

    def targets(self):
        return self.db.execute(
            "SELECT * FROM target WHERE authorized=1 ORDER BY rowid"
        ).fetchall()

    def reset_pending(self, settings):
        with self.db:
            if not settings.echo_history:
                self.db.execute("DELETE FROM echo_ref")
            self.db.execute(
                """UPDATE target SET stage='done', reason='总闸关闭或模式改变'
                WHERE stage IN ('watch','ready','opening','decide','draft','review') AND (dry != ? OR ?=0)""",
                (settings.dry_run, settings.enabled),
            )

    def get(self, umo):
        return self.db.execute("SELECT * FROM target WHERE umo=?", (umo,)).fetchone()

    def _remember(self, umo, kind, source, now):
        return (
            self.db.execute(
                "INSERT OR IGNORE INTO seen VALUES(?,?,?,?)", (umo, kind, source, now)
            ).rowcount
            == 1
        )

    def consent(self, umo, allow, source, now, *, onebot_id=None):
        with self.db:
            old = self.get(umo)
            if old and old["onebot_id"] != onebot_id:
                return False
            if not self._remember(umo, "consent", source, now):
                return False
            if not allow:
                self.db.execute("DELETE FROM echo_ref WHERE umo=?", (umo,))
            self.db.execute(
                """INSERT INTO target(umo, authorized, reason,idle_since,onebot_id) VALUES(?,?,?,?,?)
                ON CONFLICT(umo) DO UPDATE SET authorized=excluded.authorized,
                idle_since=excluded.idle_since, waiting_until=NULL,
                ticket=NULL, stage='done', reason=excluded.reason, pairs='[]',
                cid=NULL, head=NULL, leaf=NULL, topic_kind=NULL, topic_index=NULL,
                topic_at=NULL, wait_minutes=NULL, inherited_end=NULL""",
                (
                    umo,
                    allow,
                    "已授权，等待新聊天" if allow else "已撤回",
                    now if allow else None,
                    onebot_id,
                ),
            )
            return True

    def observe(
        self,
        umo,
        source,
        now,
        cfg,
        blocked,
        *,
        farewell=False,
        user_reply=False,
        keep_idle=False,
    ):
        ticket = uuid4().hex
        with self.db:
            if not self._remember(umo, "chat", source, now):
                return None
            old = self.get(umo)
            # 临时命令、无前台回调等只撤销旧话题。不解除一次明确拒绝留下的暂停。
            resume = (farewell or keep_idle) and old and old["idle_since"] is not None
            carry = bool(
                old
                and old["stage"] == "ready"
                and old["dry"] == cfg.dry_run
                and not blocked
                and not expired(old, cfg, now)
            )
            changed = self.db.execute(
                """UPDATE target SET ticket=?, source=?,
                received=?, dry=?, stage=?, reason=?,idle_since=?,
                opener_day=CASE WHEN ? AND unanswered>0 THEN NULL ELSE opener_day END,
                unanswered=CASE WHEN ? THEN 0 ELSE unanswered END,
                pairs=CASE WHEN ? THEN pairs ELSE '[]' END,
                topic_kind=NULL, topic_index=NULL, topic_at=NULL, wait_minutes=NULL,
                inherited_end=?
                WHERE umo=? AND authorized=1 AND source IS NOT ?""",
                (
                    ticket,
                    source,
                    now,
                    cfg.dry_run,
                    "done" if blocked else "watch",
                    blocked or "等待前台成功完成",
                    now if resume else None,
                    user_reply,
                    user_reply,
                    carry,
                    opportunity(old, cfg)[1] if carry else None,
                    umo,
                    source,
                ),
            )
            return ticket if changed.rowcount else None

    def pause_openers(self, umo, ticket):
        with self.db:
            self.db.execute(
                "UPDATE target SET idle_since=NULL WHERE umo=? AND ticket IS ?",
                (umo, ticket),
            )

    def openings(self):
        return self.db.execute("""SELECT * FROM target WHERE authorized=1 AND stage='done'
            AND idle_since IS NOT NULL""").fetchall()

    def familiar_hours(self, row, cfg, now):
        """只读已有日志中的普通消息时间，同一天同一小时只投一票。"""
        local = cfg.local(now)
        end = local.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=6)
        hits = self.db.execute(
            """SELECT at FROM activity WHERE peer=? AND phase='watch'
            AND at>=? AND at<?""",
            (digest(row["umo"])[:12], start.timestamp(), end.timestamp()),
        )
        days = {}
        for item in hits:
            t = cfg.local(item[0])
            for near in (-1, 0, 1):
                days.setdefault((t.hour + near) % 24, set()).add(t.date())
        return tuple(h for h, dates in days.items() if len(dates) >= 3)

    def opening_plan(self, row, cfg, now):
        hours = self.familiar_hours(row, cfg, now)
        slot = plan(row, cfg, now, hours)
        if not slot or self.online_since is None:
            return slot
        # 开机、唤醒后稍等几分钟。避免刚上线就补发，剩余时间过短则换个时段。
        seed = f"{row['umo']}|resume|{cfg.local(self.online_since).date()}"
        earliest = self.online_since + 480 + int(fraction(seed) * 420)
        if slot.end < earliest + 120:
            slot = plan(row, cfg, max(now, slot.end), hours)
        if slot and slot.due < earliest:
            return replace(slot, due=earliest, resumed=True)
        return slot

    def reserve_opening(self, umo, cfg, now):
        """额度不够时不消耗开场。实际尝试后须等用户回复或下个自然日。"""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.get(umo)
            slot = self.opening_plan(row, cfg, now) if row else None
            if not slot or now < slot.due:
                return None
            if self.quota(umo, cfg, now):
                return None
            self.db.execute(
                """UPDATE target SET ticket=?,stage='opening',dry=?,opener_day=?,
                reason='检查独立开场',topic_kind=?,topic_at=?,inherited_end=?,topic_index=0,
                wait_minutes=0,pairs='[]',cid=NULL,head=NULL,leaf=NULL WHERE umo=?""",
                (
                    uuid4().hex,
                    cfg.dry_run,
                    cfg.local(now).date().isoformat(),
                    slot.kind,
                    slot.due,
                    slot.end,
                    umo,
                ),
            )
            return self.get(umo)

    def bind_opening(self, row, snap):
        with self.db:
            ok = self.db.execute(
                """UPDATE target SET cid=?,head=?,leaf=? WHERE umo=? AND authorized=1
                AND ticket=? AND stage='opening'""",
                (
                    snap.conversation.conversation_id,
                    snap.revision.head_seq,
                    snap.revision.leaf_event_id,
                    row["umo"],
                    row["ticket"],
                ),
            )
            return self.get(row["umo"]) if ok.rowcount else None

    def complete(self, umo, ticket, now, cid, snapshot, pair, cfg):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.get(umo)
            if not self.matches(row, ticket, "watch"):
                return
            self.db.execute("DELETE FROM echo_ref WHERE umo=? AND cid<>?", (umo, cid))
            pairs = json.loads(row["pairs"]) if row["cid"] == cid else []
            cutoff = now - cfg.topic_hours * 3600
            if any(p[:2] == pair for p in pairs):
                self.finish(umo, ticket, "重复轮次")
                return
            references = [[*pair, row["received"]], *pairs[:7]]
            texts = projected_pairs(references, snapshot, cutoff)
            if not texts:
                self.finish(umo, ticket, "近期话题不可用")
                return
            topic = choose_topic(texts)
            # 只保存时间。即便等待超过跟进有效期，独立开场也不要抢在约定前。
            waiting = (
                references[topic.index][2] + topic.minutes * 60
                if topic.kind == "wait"
                else None
            )
            self.db.execute(
                "UPDATE target SET idle_since=?,waiting_until=? WHERE umo=?",
                (now, waiting, umo),
            )
            if topic.kind == "closed":
                self.finish(umo, ticket, "话题已收尾或无法确定跟进时机")
                return
            # 新话题不附带上一个倒计时，以免模型转头追问还没到时间的事。
            # 短回应已通过 index 绑定相应原话，保留到那一轮为止再查找边界。
            keep = len(texts)
            for i in range(topic.index + 1, len(texts)):
                if choose_topic([texts[i]]).kind == "wait":
                    keep = i
                    break
            revision = snapshot.revision
            self.db.execute(
                """UPDATE target SET completed=?, stage='ready',
                reason='等待沉默时间', cid=?, head=?, leaf=?, pairs=?,
                topic_kind=?, topic_index=?, topic_at=?, wait_minutes=?, inherited_end=?
                WHERE umo=?""",
                (
                    now,
                    cid,
                    revision.head_seq,
                    revision.leaf_event_id,
                    json.dumps(references[:keep]),
                    topic.kind,
                    topic.index,
                    references[topic.index][2],
                    topic.minutes,
                    row["inherited_end"] if topic.index else None,
                    umo,
                ),
            )

    @staticmethod
    def matches(row, ticket, stage):
        return (
            row
            and row["authorized"]
            and row["ticket"] == ticket
            and row["stage"] == stage
        )

    def quiet_finish(self, umo, ticket):
        # 只释放本次失败记账标记，真实请求和 token 已记入 usage，不能退回。
        with self.db:
            self.db.execute(
                """UPDATE target SET stage='done', reason=?,
                   draft_day=NULL,hold_review=0
                   WHERE umo=? AND ticket=? AND stage='draft'""",
                (QUIET_FINISH, umo, ticket),
            )

    def finish(self, umo, ticket, reason, stage="done", *, expected=None):
        with self.db:
            self.db.execute(
                """UPDATE target SET stage=?, reason=?
                WHERE umo=? AND ticket=? AND stage!='done' AND (? IS NULL OR stage=?)""",
                (stage, reason, umo, ticket, expected, expected),
            )

    def ready(self, now, config, active=None):
        with self.db:
            cutoff = (config.local(now).date() - timedelta(days=7)).isoformat()
            self.db.execute("DELETE FROM echo_ref WHERE sent<=?", (now - 86400,))
            self.db.execute("DELETE FROM usage WHERE day < ?", (cutoff,))
            self.db.execute("DELETE FROM phase_usage WHERE day < ?", (cutoff,))
            # 授权指纹不随聊天窗口滚动过期，避免旧 on 覆盖较新的 off。
            self.db.execute(
                "DELETE FROM seen WHERE kind IN ('chat','sent') AND received < ?",
                (now - 7 * 86400,),
            )
            # 有的指令/插件接管入站后没有 on_agent_done，不能让 watch 卡住半天。
            watches = self.db.execute(
                "SELECT umo,ticket FROM target WHERE stage='watch' AND received<=?",
                (now - 600,),
            ).fetchall()
            for item in watches:
                if not active or not active(item["umo"]):
                    self.db.execute(
                        """UPDATE target SET stage='done',reason='未等到前台完成，放下旧话题',
                           pairs='[]' WHERE umo=? AND ticket=? AND stage='watch'""",
                        (item["umo"], item["ticket"]),
                    )
            self.db.execute(
                """UPDATE target SET stage='done', reason='话题已过期', pairs='[]'
                WHERE stage IN ('watch','ready') AND received<=?""",
                (now - config.topic_hours * 3600,),
            )
            self.db.execute(
                """UPDATE target SET pairs='[]', cid=NULL, head=NULL, leaf=NULL
                WHERE stage='done' AND cid IS NOT NULL AND received<=?""",
                (now - config.topic_hours * 3600,),
            )
            pending = []
            for row in self.db.execute(
                "SELECT * FROM target WHERE stage='ready'"
            ).fetchall():
                if reason := expired(row, config, now):
                    self.db.execute(
                        "UPDATE target SET stage='done',reason=?,pairs='[]' WHERE umo=?",
                        (reason, row["umo"]),
                    )
                else:
                    pending.append(row)
            return pending

    def usage(self, umo, day):
        row = self.db.execute(
            "SELECT * FROM usage WHERE umo=? AND day=?", (umo, day)
        ).fetchone()
        total = self.db.execute(
            "SELECT SUM(calls) FROM usage WHERE day=?", (day,)
        ).fetchone()[0]
        return (
            dict(row)
            if row
            else dict.fromkeys(
                ("calls", "drafts", "sends", "tokens", "reports", "failures"), 0
            )
        ), total or 0

    def quota(self, umo, cfg, now, action="draft"):
        """私聊单独结算联系和失败。全局只限制真实发起的模型请求，给在途复核留位。"""
        day = cfg.local(now).date().isoformat()
        usage, calls = self.usage(umo, day)
        if usage["sends"] >= cfg.daily_sends:
            return "今日联系额度已用完" if cfg.daily_sends else "联系额度为 0"
        if usage["failures"] >= cfg.daily_failures:
            return "今日失败已达上限" if cfg.daily_failures else "失败额度为 0"
        if not cfg.global_daily_calls:
            return "全局模型额度为 0"
        if action == "dispatch":
            return ""
        # 预留随在途草稿跨日，draft_day 只用于给失败事件归账。
        held = self.db.execute(
            """SELECT COUNT(*) FROM target WHERE umo!=? AND stage='draft'
            AND hold_review=1""",
            (umo,),
        ).fetchone()[0]
        need = 1 + int(cfg.review_enabled and action != "review")
        if calls + need > cfg.global_daily_calls:
            if calls < cfg.global_daily_calls:
                return "全局额度不足以完成起草和复核"
            return "今日全局模型额度已用完"
        if calls + held + need > cfg.global_daily_calls:
            return "全局额度已为进行中的复核预留"
        return ""

    def phases(self, umo, day, usage):
        keys = ("calls", "reports", "tokens")
        result = {k: dict.fromkeys(keys, 0) for k in ("draft", "review", "retry")}
        for row in self.db.execute(
            "SELECT * FROM phase_usage WHERE day=? AND umo=?", (day, umo)
        ):
            if row["phase"] in result:
                result[row["phase"]] = {k: row[k] for k in keys}
        result["legacy"] = {
            k: usage[k] - sum(v[k] for v in result.values()) for k in keys
        }
        return result

    def record_usage(self, umo, day, response, phase=None):
        total = getattr(getattr(response, "usage", None), "total", None)
        if type(total) is int and total >= 0:
            with self.db:
                self.db.execute(
                    """UPDATE usage SET tokens=tokens+?, reports=reports+1
                    WHERE umo=? AND day=?""",
                    (total, umo, day),
                )
                if phase:
                    self.db.execute(
                        """UPDATE phase_usage SET tokens=tokens+?, reports=reports+1
                        WHERE umo=? AND day=? AND phase=?""",
                        (total, umo, day, phase),
                    )

    @staticmethod
    def delay(row, cfg, now):
        if now < opportunity(row, cfg)[0]:
            if (
                row["topic_kind"] == "wait"
                and now < row["topic_at"] + row["wait_minutes"] * 60
            ):
                return "等用户提到的时间过去"
            if row["topic_kind"] == "share":
                return "普通分享，稍后再聊"
            return "等待沉默时间"
        if cfg.quiet(cfg.local(now).hour):
            return "免打扰时段"
        if row["unanswered"] >= cfg.unanswered_pause_after:
            return "连续未回已达上限，等待新聊天"
        if now < pacing(row, cfg)[1]:
            return "连续未回，延长冷却中"
        if (
            row["last_send"] is not None
            and now < row["last_send"] + cfg.cooldown_minutes * 60
        ):
            return "派发冷却中"
        return ""

    def claim(self, umo, ticket, cfg, now, action, fingerprint=None, *, retry=False):
        """调用或派发前的最后一道同步检查。成功返回计费日期。"""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.get(umo)
            opening = row and row["topic_kind"] in POOL
            expected = {
                "decide": "ready",
                "draft": "opening"
                if opening
                else ("decide" if cfg.laya_enabled else "ready"),
                "review": "draft",
                "dispatch": "review" if cfg.review_enabled else "draft",
            }[action]
            if retry:
                if action not in ("draft", "review"):
                    return None
                expected = action
            if not self.matches(row, ticket, expected):
                return None
            day = cfg.local(now).date().isoformat()
            reason = self.delay(row, cfg, now)
            sending = action == "dispatch"
            if (
                not cfg.enabled
                or cfg.dry_run != row["dry"]
                or (sending and cfg.dry_run)
            ):
                reason = "总闸关闭或模式改变"
            elif stale := expired(row, cfg, now):
                reason = stale
            elif limit := self.quota(umo, cfg, now, action):
                if not retry and action in ("decide", "draft"):
                    # 别的私聊可能刚好占下最后一个名额。这里仍没有起草，保留机会。
                    if opening:
                        self.db.execute(
                            """UPDATE target SET stage='done',reason=?,opener_day=NULL
                                         WHERE umo=? AND ticket=?""",
                            (limit, umo, ticket),
                        )
                    else:
                        self.finish(umo, ticket, limit, "ready")
                    return None
                reason = limit
            elif (
                sending
                and fingerprint
                and self.db.execute(
                    "SELECT 1 FROM seen WHERE umo=? AND kind='sent' AND fingerprint=? AND received>=?",
                    (umo, fingerprint, now - 7 * 86400),
                ).fetchone()
            ):
                reason = "近七天已发过相同内容"
            if reason:
                self.finish(umo, ticket, reason)
                return None
            if action == "decide":
                # Local classification is not a provider call. Reserve the ticket but no API quota.
                self.db.execute(
                    "UPDATE target SET stage='decide', reason='Laya 本地判断中' WHERE umo=?",
                    (umo,),
                )
                return day
            self.db.execute(
                "INSERT OR IGNORE INTO usage(day,umo) VALUES(?,?)", (day, umo)
            )
            self.db.execute(
                """UPDATE usage SET drafts=drafts+?, calls=calls+?,
                sends=sends+? WHERE day=? AND umo=?""",
                (action == "draft" and not retry, not sending, sending, day, umo),
            )
            if not sending:
                self.db.execute(
                    """INSERT INTO phase_usage(day,umo,phase,calls) VALUES(?,?,?,1)
                       ON CONFLICT(day,umo,phase) DO UPDATE SET calls=calls+1""",
                    (day, umo, "retry" if retry else action),
                )
            if action == "draft" and not retry:
                self.db.execute(
                    "UPDATE target SET draft_day=?,hold_review=? WHERE umo=?",
                    (day, cfg.review_enabled, umo),
                )
            if sending:
                if fingerprint:
                    self.db.execute(
                        """INSERT INTO seen VALUES(?,'sent',?,?)
                           ON CONFLICT(umo,kind,fingerprint) DO UPDATE SET received=excluded.received""",
                        (umo, fingerprint, now),
                    )
                self.db.execute(
                    """UPDATE target SET last_send=?, previous=?,unanswered=unanswered+1,
                    last_opener=CASE WHEN ? THEN topic_kind ELSE last_opener END,
                    delivery='派发结果未知，不重发' WHERE umo=?""",
                    (now, fingerprint, opening, umo),
                )
            self.db.execute(
                "UPDATE target SET stage=?, reason=? WHERE umo=?",
                (
                    action,
                    {"draft": "起草中", "review": "复核中", "dispatch": "派发中"}[
                        action
                    ],
                    umo,
                ),
            )
            return day

    def echo_refs(self, row, scope, cutoff):
        return self.db.execute(
            """SELECT event_id,sent FROM echo_ref
               WHERE umo=? AND cid=? AND scope=? AND sent>?
               ORDER BY sent DESC, rowid DESC LIMIT 3""",
            (row["umo"], row["cid"], scope, cutoff),
        ).fetchall()

    def delivered(self, original, day, reason, *, unmatched=False, written=None):
        umo, ticket = original["umo"], original["ticket"]
        with self.db:
            if unmatched:
                # 只有平台明确返回 False 才能确定没发。超时和写回冲突不退额度。
                self.db.execute(
                    """UPDATE usage SET sends=max(0,sends-1),failures=failures+1
                    WHERE day=? AND umo=?""",
                    (day, umo),
                )
                self.db.execute(
                    """DELETE FROM seen WHERE umo=? AND kind='sent' AND fingerprint=(
                    SELECT previous FROM target WHERE umo=? AND ticket=? AND stage='dispatch')""",
                    (umo, umo, ticket),
                )
                self.db.execute(
                    """UPDATE target SET unanswered=max(0,unanswered-1),
                    previous=?,last_send=?,last_opener=?
                    WHERE umo=? AND ticket=? AND stage='dispatch'""",
                    (
                        original["previous"],
                        original["last_send"],
                        original["last_opener"],
                        umo,
                        ticket,
                    ),
                )
            # 只有写回成功且授权未被替换时才记引用，不保存文本。
            if written and not unmatched and self.matches(self.get(umo), ticket, "dispatch"):
                event_id, scope = written
                self.db.execute(
                    "INSERT OR IGNORE INTO echo_ref VALUES (?,?,?,?,?)",
                    (umo, original["cid"], scope, event_id, self.clock()),
                )
                self.db.execute(
                    """DELETE FROM echo_ref WHERE umo=? AND rowid NOT IN (
                        SELECT rowid FROM echo_ref WHERE umo=? AND cid=? AND scope=?
                        ORDER BY sent DESC, rowid DESC LIMIT 3)""",
                    (umo, umo, original["cid"], scope),
                )
            self.db.execute("UPDATE target SET delivery=? WHERE umo=?", (reason, umo))
            updated = self.db.execute(
                """UPDATE target SET stage='done', reason=?
                WHERE umo=? AND ticket=? AND stage='dispatch'""",
                (reason, umo, ticket),
            )
            if not updated.rowcount:
                self.log("result", reason, umo, original["topic_kind"], ticket=ticket)
