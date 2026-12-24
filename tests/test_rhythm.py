"""离线测试话题选择，不依赖 AstrBot 或当前时间。"""

import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_proactive_lite.rhythm import Topic, choose_topic


def choose(*users):
    return choose_topic([(user, "听起来不错。") for user in users])


class Rhythm(unittest.TestCase):
    def test_explicit_remaining_time(self):
        for user, minutes in (
            ("面包还要烤30分钟", 30),
            ("还要等半小时才能出炉", 30),
            ("再过二十分钟就出结果了", 20),
            ("我还得等一个半小时", 90),
            ("还需要再等 15 分钟", 15),
            ("还剩十二分钟", 12),
            ("还有十分钟就结束了", 10),
            ("已经等了半小时，还要等四十五分钟。", 45),
            ("还要等两个小时", 120),
            ("半小时后出结果", 30),
            ("两个小时后应该能到家", 120),
            ("两个小时后应该能结束了", 120),
            ("我正在等结果，还要等一小时二十分钟", 80),
            ("还要等1小时05分钟", 65),
        ):
            with self.subTest(user=user):
                self.assertEqual(choose(user), Topic("wait", 0, minutes))

    def test_no_countdown_from_mentions(self):
        for user in (
            "已经等了30分钟了",
            "半小时前面包就出炉了",
            "昨天还要等半小时才能出炉",
            "上次说再过二十分钟就出结果了",
            "每次都还要烤30分钟",
            "每隔二十分钟提醒一次",
            "一般还要烤30分钟才能好",
            "请问面包还要烤30分钟",
            "面包还要烤30分钟吗",
            "再等半小时够不够？",
            "再等半小时够不够",
            "刚才说还要等半小时",
            "不再等30分钟了",
            "还有十分钟一趟的班车",
            "不用再等半小时了",
            "还要等0分钟",
            "还得等10到20分钟",
            "以前半小时后出结果",
            "10到20分钟后出结果",
            "半小时后出结果吗？",
        ):
            with self.subTest(user=user):
                self.assertNotEqual(choose(user).kind, "wait")
        self.assertEqual(
            choose_topic([("我正在烤面包", "再等30分钟就好了。")]), Topic("ongoing", 0)
        )
        self.assertEqual(choose_topic([("今天做了面包", "还要等半小时")]), Topic("share", 0))

    def test_open_and_reopened(self):
        for user in (
            "面包盲测准备好了",
            "今天第一次烤面包，出炉前我去找把尺子。",
            "我去试试",
            "我准备尝试新配方",
            "问题没解决",
            "还没有搞定",
            "搞定了，不过又发现了一个新问题。",
        ):
            with self.subTest(user=user):
                self.assertEqual(choose(user), Topic("ongoing", 0))

    def test_end_stops_lookup(self):
        for user in (
            "谢谢",
            "好的，谢谢你啦！",
            "知道了",
            "不用了",
            "就这样吧",
            "问题已解决",
            "之前的问题解决了，谢谢！",
            "终于搞定了。",
            "我在忙，还要等30分钟",
            "准备开会了",
            "晚安",
            "再等十分钟收验证码",
        ):
            with self.subTest(user=user):
                self.assertEqual(choose(user, "还要等半小时"), Topic("closed", 0))
                self.assertEqual(choose("嗯", user, "我去试试"), Topic("closed", 0))
        self.assertEqual(choose_topic([("我去试试", "请提供密码")]).kind, "closed")

    def test_only_bridge_short_replies_to_unfinished_topics(self):
        wait = "面包还要烤30分钟"
        share = "今天的晚霞特别好看"
        self.assertEqual(choose("哈哈哈！", wait), Topic("wait", 1, 30))
        self.assertEqual(choose("😂", wait), Topic("wait", 1, 30))
        self.assertEqual(choose("嗯嗯", "好的", "我去试试"), Topic("ongoing", 2))
        self.assertEqual(choose("嗯嗯", "好", "哈哈", wait).kind, "closed")
        self.assertEqual(choose("哈哈", share, wait).kind, "closed")
        self.assertEqual(choose(share, wait), Topic("share", 0))
        self.assertEqual(choose("哈哈，教室好安静", wait), Topic("share", 0))
        self.assertEqual(choose("我正在调颜色", wait), Topic("ongoing", 0))
        for users in ((), ("嗯",), ("…", wait)):
            self.assertEqual(choose(*users), Topic("closed", 0))

    def test_immutable_result(self):
        topic = choose("还得等十分钟")
        with self.assertRaises(FrozenInstanceError):
            topic.minutes = 1

    def test_laugh_can_carry_a_concrete_story_once(self):
        story = "猫把自己反锁在纸箱里了"
        for reaction in ("哈哈哈哈", "笑死我了", "🤣🤣"):
            self.assertEqual(choose(reaction, story), Topic("share", 1))
        for messages in (
            ("好", story),
            ("嗯", story),
            ("哈哈哈", "你觉得呢？"),
            ("哈哈哈", "谢谢", story),
            ("哈哈哈", "哈哈哈", story),
        ):
            self.assertEqual(choose(*messages).kind, "closed")

    def test_explicit_resolution_beats_earlier_wait(self):
        self.assertEqual(choose("还要等半小时，不过现在已经搞定了").kind, "closed")
        self.assertEqual(choose("还要等半小时，不过现在还没搞定").kind, "wait")
        self.assertEqual(choose("半小时后应该能结束了").kind, "wait")


if __name__ == "__main__":
    unittest.main()
