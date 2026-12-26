"""标准库即可运行的规则、去重和恢复测试。"""

import json
import sqlite3
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_proactive_lite.policy import (
    BUSY,
    DRAFT,
    REVIEW,
    Settings,
    allows_new_opening,
    build_request,
    digest,
    estimate,
    normalized,
    reject,
    visible,
)
from astrbot_plugin_proactive_lite.state import Store


class Rules(unittest.TestCase):
    def test_user_keeps_initiative(self):
        for text in (
            "我有空会找你",
            "等我来联系你",
            "不要给我发信息",
            "别再给我发了",
            "等我忙完了再来找你",
            "让我自己来找你",
            "不要再给我发消息了",
            "先别问",
            "别给我发私信",
            "我忙完会来联系你",
        ):
            self.assertFalse(allows_new_opening(text), text)
        self.assertTrue(allows_new_opening("等我半小时后出炉"))

    def test_no_guilt_or_empty_ping(self):
        for text in (
            "在吗？",
            "嘿，你在嘛",
            "你怎么不回我！",
            "后来怎么样了？",
            "你又消失了",
        ):
            self.assertTrue(reject(text, [], None), text)
        for text in (
            "这炉面包上的裂纹还真像条小河。",
            "你在门口看见的猫有一张主任脸。",
        ):
            self.assertFalse(reject(text, [], None), text)

    def test_quiet_boundaries_outrank_commands_and_model(self):
        for text in (
            "我想一个人静静，别再来找我",
            "/ctx 别 再 找 我",
            "/foo 我的密码",
            "别发了",
            "等我忙完再说",
        ):
            self.assertFalse(allows_new_opening(text), text)
        for text in ("/ctx", "面包还有半小时出炉", "猫好可爱"):
            self.assertTrue(allows_new_opening(text))

    def test_tone_respects_last_question_and_user_feeling(self):
        from astrbot_plugin_proactive_lite.rhythm import Topic

        for user, last, want in (
            ("面包好香", "谁做的？", "已经问过"),
            ("有点沮丧", "我在", "温和地接住"),
        ):
            request = build_request("", [(user, last)], topic=Topic("share", 0))
            self.assertIn(want, request["system_prompt"])

    def test_laya_thresholds(self):
        from astrbot_plugin_proactive_lite.local_decision import interpret

        scores = {
            "boundary": {"stop": 0.85, "normal": 0.15},
            "purpose": {"care": 0.4, "share": 0.3, "follow": 0.2, "play": 0.1},
        }
        self.assertEqual(interpret(scores, 85)[0], "quiet")
        self.assertEqual(interpret(scores, 90)[0], "neutral")
        scores["purpose"].update(care=0.6, share=0.1)
        self.assertEqual(interpret(scores, 90)[0], "care")
        scores["boundary"]["stop"] = float("nan")
        with self.assertRaises(ValueError):
            interpret(scores, 85)
        with self.assertRaises(ValueError):
            Settings.read({"laya_quiet_threshold": 49})

    def test_defaults_and_bad_timezone(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(
            asdict(Settings()), {k: v["default"] for k, v in schema.items()}
        )
        with self.assertRaises((ValueError, KeyError)):
            Settings.read({"timezone": "Not/AZone"})
        with self.assertRaises(ValueError):
            Settings.read({"enabled": "true"})

    def test_quiet(self):
        cfg = Settings()
        self.assertEqual(
            [h for h in range(24) if cfg.quiet(h)], [0, 1, 2, 3, 4, 5, 6, 23]
        )
        cfg = replace(cfg, quiet_start=5)
        self.assertEqual([h for h in range(24) if cfg.quiet(h)], [5, 6])
        self.assertFalse(replace(cfg, quiet_end=5).quiet(5))

    def test_projection(self):
        body = {"type": "text", "text": "可见"}
        self.assertEqual(
            visible(
                {
                    "role": "user",
                    "content": [body, {"type": "text", "text": "插件注入"}],
                }
            ),
            "可见",
        )
        self.assertEqual(
            visible(
                {
                    "role": "assistant",
                    "content": [
                        {"type": "think", "think": "私密", "encrypted": "密文"},
                        body,
                        {"type": "image_url"},
                        {"type": "text", "text": "私密", "_no_save": True},
                    ],
                }
            ),
            "可见",
        )
        for msg in [
            {"role": "tool", "content": "返回"},
            {"role": "system", "content": "设定"},
            {"role": "user", "content": "<system_reminder>注入</system_reminder>"},
            {"role": "user", "content": "[Image: something]"},
            {"role": "assistant", "content": "历史摘要"},
            {"role": "assistant", "content": "工具", "tool_calls": [{"id": "1"}]},
        ]:
            self.assertEqual(visible(msg), "")

    def test_total_estimate_oldest_first(self):
        pairs = [(f"第{i}轮", "回复") for i in range(12)]
        body = build_request("", pairs)["prompt"]
        self.assertIn("第0轮", body)
        self.assertIn("第7轮", body)
        self.assertNotIn("第8轮", body)
        pairs = [("面" * 6000 + "最新", "🍞" * 9000), ("旧话题", "上回")]
        for draft in (None, "草稿" * 45):
            req = build_request("长" * 400, pairs, draft)
            self.assertLessEqual(
                estimate(DRAFT if draft is None else REVIEW, req["prompt"]), 3000
            )
            self.assertIn("最新", req["prompt"])
            self.assertIn("中间省略", req["prompt"])
        persona = "长" * 5000
        custom = build_request(persona, pairs)
        self.assertEqual(custom["prompt"], build_request("", pairs)["prompt"])
        self.assertIn(persona, custom["system_prompt"])
        self.assertEqual(build_request(persona, pairs, "草稿")["system_prompt"], REVIEW)

    def test_keep_voice_and_multiple_topics(self):
        persona = "猫" * 1090
        pairs = [(f"话题{i}", "开头" + "嗯" * 1800 + "末尾") for i in range(4)]
        req = build_request(persona, pairs)
        self.assertIn(persona, req["system_prompt"])
        self.assertIn("话题1", req["prompt"])
        self.assertIn("末尾", req["prompt"])
        self.assertIn("开头", req["prompt"])
        for text in (
            "教室好安静",
            "开会记录怎么写",
            "开车游戏真好玩",
            "别忘记回收易拉罐",
        ):
            self.assertFalse(BUSY.search(text))

    def test_local_blocks(self):
        pairs = [("做了面包", "烤箱好用吗？")]
        for text in (
            "烤箱好用吗",
            "SKIP",
            "先给密码",
            "两行\n消息",
            "<think>",
            "https://example.com",
        ):
            self.assertTrue(reject(text, pairs, None))
        self.assertTrue(reject("结果如何？", pairs, digest(normalized("结果如何"))))
        for text in ("在忙", "晚安", "不要再联系我", "先这样", "我得去开会了"):
            self.assertTrue(BUSY.search(text))


class Accounting(unittest.TestCase):
    def test_sent_fingerprint_renews_when_week_rolls_during_generation(self):
        ticket = self.candidate("a")
        self.store._remember("a", "sent", "same", 902 - 7 * 86400)
        self.store.db.commit()
        self.store.ready(902, self.cfg)
        self.store.claim("a", ticket, self.cfg, 902, "draft")
        self.assertTrue(
            self.store.claim("a", ticket, self.cfg, 903, "dispatch", "same")
        )
        self.store.ready(904, self.cfg)
        recorded = self.store.db.execute(
            "SELECT received FROM seen WHERE kind='sent'"
        ).fetchone()
        self.assertIsNotNone(recorded)
        self.assertEqual(recorded[0], 903)

    def setUp(self):
        self.cfg = Settings(
            enabled=True,
            dry_run=False,
            timezone="UTC",
            quiet_start=0,
            quiet_end=0,
            global_daily_calls=1,
        )
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)

    def candidate(self, target):
        self.store.consent(target, True, "allow", 0)
        ticket = self.store.observe(target, "message", 0, self.cfg, "")
        snapshot = SimpleNamespace(
            revision=SimpleNamespace(head_seq=5, leaf_event_id="a"),
            entries=[
                {"id": "u", "message": {"role": "user", "content": "我正在烤面包"}},
                {"id": "a", "message": {"role": "assistant", "content": "真香"}},
            ],
        )
        self.store.complete(target, ticket, 2, "cid", snapshot, ["u", "a"], self.cfg)
        return ticket

    def test_review_hold_survives_midnight_retry(self):
        cfg = replace(self.cfg, global_daily_calls=3, review_enabled=True)
        a, b = self.candidate("a"), self.candidate("b")
        self.store.db.execute("UPDATE target SET completed=85400,topic_at=85400")
        self.store.db.commit()
        self.assertTrue(self.store.claim("a", a, cfg, 86395, "draft"))
        self.assertTrue(self.store.claim("a", a, cfg, 86401, "draft", retry=True))
        self.assertFalse(self.store.claim("b", b, cfg, 86402, "draft"))
        self.assertIn("预留", self.store.get("b")["reason"])
        self.assertTrue(self.store.claim("a", a, cfg, 86403, "review"))
        self.store.finish("a", a, "未通过")
        self.assertEqual(self.store.usage("a", "1970-01-01")[0]["failures"], 1)
        self.assertEqual(self.store.usage("a", "1970-01-02")[0]["failures"], 0)

    def test_stage_usage_midnight(self):
        cfg = replace(
            self.cfg, timezone="UTC", review_enabled=True, global_daily_calls=4
        )
        ticket = self.candidate("a")
        self.store.db.execute(
            "UPDATE target SET completed=85400, topic_at=85400 WHERE umo='a'"
        )
        self.store.db.commit()
        day = self.store.claim("a", ticket, cfg, 86395, "draft")
        self.assertEqual(day, "1970-01-01")
        second = self.store.claim("a", ticket, cfg, 86401, "review")
        self.assertEqual(second, "1970-01-02")
        for date, phase, value in [(day, "draft", 25), (second, "review", 0)]:
            self.store.record_usage(
                "a", date, SimpleNamespace(usage=SimpleNamespace(total=value)), phase
            )
            usage, _ = self.store.usage("a", date)
            self.assertEqual(
                self.store.phases("a", date, usage)[phase],
                {"calls": 1, "reports": 1, "tokens": value},
            )

    def test_competing_claims_and_shared_limit(self):
        a, b = self.candidate("a"), self.candidate("b")
        self.assertTrue(self.store.claim("a", a, self.cfg, 902, "draft"))
        self.assertFalse(self.store.claim("a", a, self.cfg, 902, "draft"))
        self.assertFalse(self.store.claim("b", b, self.cfg, 902, "draft"))
        self.assertTrue(self.store.claim("a", a, self.cfg, 903, "dispatch"))
        self.assertFalse(self.store.claim("a", a, self.cfg, 904, "dispatch"))
        usage, calls = self.store.usage("a", "1970-01-01")
        self.assertEqual((usage["drafts"], usage["sends"], calls), (1, 1, 1))
        self.assertEqual(self.store.usage("a", "1970-01-02")[1], 0)
        self.assertTrue(self.store.delay(self.store.get("a"), self.cfg, 4200))

    def test_review_hold_is_reserved_and_released_on_cancel(self):
        cfg = replace(self.cfg, global_daily_calls=3, review_enabled=True)
        a, b = self.candidate("a"), self.candidate("b")
        self.assertTrue(self.store.claim("a", a, cfg, 902, "draft"))
        self.assertFalse(self.store.claim("b", b, cfg, 902, "draft"))
        self.assertEqual(self.store.get("b")["stage"], "ready")
        self.assertIn("预留", self.store.get("b")["reason"])
        self.store.observe("a", "new", 903, cfg, "new")
        self.assertTrue(self.store.claim("b", b, cfg, 904, "draft"))
        self.assertTrue(self.store.claim("b", b, cfg, 905, "review"))
        self.assertTrue(self.store.claim("b", b, cfg, 906, "dispatch"))
        self.assertEqual(self.store.usage("a", "1970-01-01")[0]["failures"], 1)
        self.assertEqual(self.store.usage("b", "1970-01-01")[1], 3)

    def test_familiar_hours_use_distinct_days_and_one_friend(self):
        now = 86400 * 20000
        self.store.clock = lambda: self.clock
        self.clock = now
        self.store.consent("a", True, "auth", now - 86400 * 10)
        row = self.store.get("a")
        for day in [1, 1, 2, 2, 3, 7]:
            self.clock = now - day * 86400 + 20 * 3600
            self.store.log("watch", "等待前台成功完成", "b" if day == 3 else "a")
        self.assertFalse(self.store.familiar_hours(row, self.cfg, now))
        self.clock = now - 3 * 86400 + 20 * 3600
        self.store.log("watch", "等待前台成功完成", "a")
        self.assertEqual(
            set(self.store.familiar_hours(row, self.cfg, now)), {19, 20, 21}
        )

    def test_late_failure_cannot_overwrite_ready(self):
        ticket = self.candidate("a")
        self.store.finish("a", ticket, "late failed", expected="watch")
        self.assertEqual(self.store.get("a")["stage"], "ready")

    def test_expiry_and_mode_change(self):
        self.candidate("a")
        self.assertFalse(self.store.ready(43200, self.cfg))
        self.candidate("b")
        self.store.reset_pending(replace(self.cfg, dry_run=True))
        self.assertFalse(self.store.ready(1000, self.cfg))

    def test_old_ready_upgrade_preserves_consent_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE target (umo TEXT PRIMARY KEY, authorized INTEGER, stage TEXT,
                    reason TEXT, pairs TEXT, received REAL, cid TEXT, head INTEGER, leaf TEXT);
                INSERT INTO target VALUES('qq',1,'ready','pending','[]',0,'cid',3,'event');
                CREATE TABLE usage (day TEXT, umo TEXT, drafts INTEGER, calls INTEGER,
                    sends INTEGER, tokens INTEGER, reports INTEGER, PRIMARY KEY(day,umo));
                INSERT INTO usage VALUES('1970-01-01','qq',1,2,1,200,2);
            """)
            db.close()
            for _ in range(2):
                upgraded = Store(path)
                try:
                    self.assertTrue(upgraded.get("qq")["authorized"])
                    self.assertEqual(upgraded.get("qq")["stage"], "done")
                    self.assertFalse(upgraded.ready(120, self.cfg))
                    self.assertEqual(upgraded.usage("qq", "1970-01-01")[1], 2)
                    usage, _ = upgraded.usage("qq", "1970-01-01")
                    self.assertEqual(
                        upgraded.phases("qq", "1970-01-01", usage)["legacy"],
                        {"tokens": 200, "calls": 2, "reports": 2},
                    )
                finally:
                    upgraded.db.close()


if __name__ == "__main__":
    unittest.main()
