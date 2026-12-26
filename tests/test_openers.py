"""独立开场的日历、权重与连续未回规则。"""

import sys
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_proactive_lite.openers import POOL, pacing, plan
from astrbot_plugin_proactive_lite.policy import Settings


class TestOpeners(unittest.TestCase):
    def setUp(self):
        self.cfg = Settings(enabled=True, openers_enabled=True, timezone="UTC")
        self.row = {
            "umo": "qq:FriendMessage:1",
            "stage": "done",
            "idle_since": 0,
            "opener_day": None,
            "authorized": 1,
            "last_send": None,
            "unanswered": 0,
        }
        self.now = 86400 * 20000

    def test_all_toggles_and_window(self):
        disabled = replace(self.cfg, **{k + "_enabled": False for k in POOL})
        self.assertIsNone(plan(self.row, disabled, self.now))
        for kind, item in POOL.items():
            cfg = replace(disabled, **{kind + "_enabled": True})
            slot = plan(self.row, cfg, self.now)
            self.assertEqual(slot.kind, kind)
            self.assertEqual(slot, plan(self.row, cfg, slot.due))
            self.assertGreaterEqual(slot.end - slot.due, 900)
            self.assertTrue(
                any(a <= cfg.local(slot.due).hour < b for a, b in item.windows)
            )
            self.assertGreaterEqual(plan(self.row, cfg, slot.end).due, slot.end)
        self.assertIsNone(
            plan(self.row, replace(self.cfg, quiet_start=7, quiet_end=23), self.now)
        )

    def test_weights_by_category(self):
        cfg = replace(self.cfg, meal_weight=4)
        counts = Counter(
            plan(self.row, cfg, self.now + 86400 * i).kind for i in range(1000)
        )
        self.assertTrue(430 < counts["meal"] < 570, counts)
        self.assertEqual(set(counts), set(POOL))
        self.assertEqual(Settings.read({"meal_weight": 2}).meal_weight, 2.0)
        for k, bad in (
            ("meal_weight", True),
            ("meal_weight", float("nan")),
            ("meal_weight", 5.1),
            ("unanswered_pause_after", 0),
            ("unanswered_max_interval_multiplier", 0.9),
        ):
            with self.assertRaises(ValueError):
                Settings.read({k: bad})

    def test_missed_greeting_picks_fresh_direction_once(self):
        cfg = self.cfg
        days = (self.now + i * 86400 for i in range(250))
        start = next(t for t in days if cfg.local(plan(self.row, cfg, t).due).hour < 10)
        lunch = start + 13 * 3600
        self.assertEqual(plan(self.row, cfg, start).kind, "greeting")
        slot = plan(self.row, cfg, lunch)
        self.assertEqual(slot.missed, "greeting")
        self.assertEqual(slot.kind, "meal")
        self.assertEqual(slot, plan(self.row, cfg, slot.due))
        self.assertEqual(slot.end, start + 14 * 3600)
        taken = dict(self.row, opener_day=cfg.local(lunch).date().isoformat())
        self.assertGreaterEqual(plan(taken, cfg, lunch).due, start + 86400)
        self.assertGreaterEqual(
            plan(self.row, cfg, start + 23 * 3600).due, start + 86400
        )

    def test_calendar_is_deterministic_restrictions_always_hold(self):
        for zone in ("Europe/London", "Asia/Shanghai", "Australia/Sydney"):
            cfg = replace(
                self.cfg,
                timezone=zone,
                quiet_start=20,
                quiet_end=11,
                meal_enabled=False,
            )
            for delta in range(0, 370, 3):
                now = self.now + delta * 86400 + delta % 24 * 3600
                row = dict(self.row, idle_since=now - 12000)
                slot = plan(row, cfg, now)
                self.assertGreaterEqual(
                    slot.due, row["idle_since"] + cfg.opener_idle_hours * 3600
                )
                self.assertFalse(cfg.quiet(cfg.local(slot.due).hour))
                self.assertNotEqual(slot.kind, "meal")
                self.assertGreater(slot.end, now)
                self.assertEqual(slot, plan(row, cfg, slot.due))

    def test_prefer_familiar_hours_and_rotate_topics(self):
        row = dict(self.row, last_opener="meal")
        cfg = replace(
            self.cfg,
            meal_enabled=False,
            affection_enabled=False,
            daily_enabled=False,
            playful_enabled=False,
        )
        regular = repeat = morning = 0
        for i in range(600):
            day = self.now + i * 86400
            regular += plan(self.row, self.cfg, day).kind == "meal"
            repeat += plan(row, self.cfg, day).kind == "meal"
            morning += plan(row, cfg, day, (7, 8, 9)).familiar
        self.assertLess(repeat, regular / 2)
        self.assertTrue(390 < morning < 515, morning)

    def test_angle_is_stable_personal_and_never_copies_seed(self):
        from astrbot_plugin_proactive_lite.openers import opening_request

        for kind in POOL:
            prompts = set()
            for d in range(4):
                local = self.cfg.local(self.now + d * 86400)
                req = opening_request(
                    "人格", kind, local, seed="private-umo", unanswered=1
                )
                self.assertIn("别提问", req["system_prompt"])
                self.assertNotIn("private-umo", str(req))
                self.assertEqual(
                    req,
                    opening_request(
                        "人格", kind, local, seed="private-umo", unanswered=1
                    ),
                )
                prompts.add(req["system_prompt"])
            self.assertEqual(len(prompts), 4)

    def test_pacing_cap_and_start(self):
        row = dict(self.row, last_send=self.now)
        cfg = replace(self.cfg, unanswered_slowdown_start=2, unanswered_pause_after=7)
        for count, factor in enumerate((1, 1.35, 1.7, 2.05, 2.2, 2.2), 1):
            row["unanswered"] = count
            multiplier, until = pacing(row, cfg)
            self.assertEqual(multiplier, factor)
            self.assertEqual(until - self.now, round(factor * 86400))
            self.assertGreaterEqual(plan(row, cfg, self.now).due, until)
        row["unanswered"] = 7
        self.assertIsNone(plan(row, cfg, self.now + 100 * 86400))
