"""纯本地回放，不需要 AstrBot、模型或真实私聊。"""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_proactive_lite.echo import project_echo
from astrbot_plugin_proactive_lite.policy import build_request, estimate, reject
from astrbot_plugin_proactive_lite.rhythm import Topic
from astrbot_plugin_proactive_lite.state import Store


class EchoReplay(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", clock=lambda: 10000)
        self.addCleanup(self.store.db.close)
        self.row = dict(umo="local", cid="c", pairs=json.dumps([["user", "reply", 9999]]))
        self.entries = []
        self.topic = Topic("share", 0)

    def sent(self, name, text, at=9000):
        self.store.db.execute(
            "INSERT INTO echo_ref VALUES (?,?,?,?,?)", ("local", "c", "p", name, at)
        )
        self.entries.append(dict(id=name, message=dict(role="assistant", content=text)))

    def replay(self, user="真的吗？", reply="当然。", scope="p", now=10000):
        snap = NS(entries=self.entries + [
            dict(id="user", message=dict(role="user", content=user)),
            dict(id="reply", message=dict(role="assistant", content=reply)),
        ])
        return project_echo(self.store, self.row, snap, scope, self.topic, [(user, reply)], now, 12)

    def test_visibility_and_expiry(self):
        self.sent("a", "昨天的灯会真热闹")
        self.assertTrue(self.replay().closed)
        self.assertFalse(self.replay(scope="p2").recent)
        self.assertFalse(self.replay(now=9000 + 12 * 3600).recent)
        self.row["cid"] = "other"
        self.assertFalse(self.replay().recent)
        self.row["cid"] = "c"
        self.entries.clear()
        self.assertFalse(self.replay().recent)

    def test_hidden_messages(self):
        self.sent("a", "验证码")
        self.sent("b", "不可见")
        self.entries[-1]["message"]["_no_save"] = True
        self.sent("c", "不要再联系我")
        self.assertFalse(self.replay().recent)

    def test_ambiguity(self):
        self.sent("a", "这声音像广播")
        self.assertFalse(self.replay("真的？我下午要上台了").closed)
        self.assertFalse(self.replay(reply="是呀，要听吗？").closed)
        self.assertFalse(self.replay("怎么，不喜欢我这么问早吗？").closed)
        self.entries.append(dict(id="gap", message=dict(role="assistant", content="其他")))
        self.assertFalse(self.replay().closed)

    def test_context_budget_and_repeat(self):
        for i in range(4):
            self.sent(str(i), str(i) + "树" * 89, 9000 + i)
        ctx = self.replay()
        self.assertEqual(len(ctx.recent), 2)
        self.assertEqual(ctx.expires_at, 9002 + 12 * 3600)
        self.assertTrue(ctx.recent[0]["内容"].startswith("3"))
        req = build_request("", [("早啊", "早")], topic=self.topic, recent=ctx.recent,
                            memories=("茶" * 300,), style="人" * 300)
        self.assertLessEqual(estimate(req["system_prompt"], req["prompt"]), 3000)
        self.assertTrue(reject("3" + "树" * 88, [], None, recent=ctx.recent))
        self.assertFalse(reject("今天下雪了", [], None, recent=ctx.recent))

    def test_no_time_forced_style(self):
        for kind in ("share", "ongoing", "wait"):
            prompts = []
            for minutes in (5, 29, 30, 90):
                req = build_request("", [("等车", "好")], topic=Topic(kind, 0), minutes=minutes,
                                    timing=f"{minutes}分钟前")
                body = json.loads(req["prompt"])
                self.assertEqual(body.pop("时间"), f"{minutes}分钟前")
                self.assertNotIn("情绪回味", str(req))
                prompts.append(body)
            self.assertEqual(prompts[1:], prompts[:1] * 3)
