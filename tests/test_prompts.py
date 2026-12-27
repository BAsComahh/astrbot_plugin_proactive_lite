"""提示词目录与预览不依赖真实用户、时间或模型。"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_proactive_lite.prompts import catalog, preview, parse_overrides
from astrbot_plugin_proactive_lite.policy import DRAFT_OUTPUT, NO_CONTACT, is_quiet, reject


class Prompts(unittest.TestCase):
    def test_all_paths(self):
        specs = catalog()
        self.assertEqual(len(specs), 41)
        for key, spec in specs.items():
            with self.subTest(key=key):
                example = preview(dict(key=key))
                self.assertIn(spec["default"], str(example))
                test = preview(dict(key=key, raw=json.dumps({key: "改写标记"}), style="风格标记"))
                self.assertIn("改写标记", test["system"])
                self.assertNotIn("改写标记", str(test["parts"]))
                self.assertLessEqual(test["estimate"], 3000)
                self.assertNotIn("SKIP", example["system"])
                self.assertNotIn("SKIP", test["system"])
                if key in ("review", "open_review"):
                    self.assertNotIn("风格标记", str(test))
                    self.assertIn("PASS", test["system"])
                    self.assertIn("REJECT", test["system"])
                    self.assertNotIn(NO_CONTACT, test["system"])
                else:
                    self.assertIn("风格标记", str(test))
                    self.assertTrue(test["system"].endswith(DRAFT_OUTPUT))
                    self.assertTrue(example["system"].endswith(DRAFT_OUTPUT))
                    follow = key in ("draft", "bridge", "timing", "asked", "feeling") or (
                        key.startswith(("topic.", "laya."))
                    )
                    self.assertEqual(test["system"].count(NO_CONTACT), int(follow))

    def test_style_does_not_repeat_an_optional_exit(self):
        for key in ("topic.share", "bridge", "opening", "unanswered"):
            for tail in ("没什么想说就 SKIP。", "没有兴致就只输出 SKIP", "没想说的就skip"):
                with self.subTest(key=key, tail=tail):
                    text = preview(dict(key=key, style="口气轻松。"+tail))["system"]
                    self.assertIn("口气轻松。", text)
                    self.assertNotIn("skip", text.lower())
            # Explicit boundaries and edited workbench prompts must survive.
            req = preview(dict(key=key, style="开车时请 SKIP。",
                               raw=json.dumps({key: "涉及隐私就 SKIP。"})))
            self.assertIn("开车时请 SKIP。", req["system"])
            self.assertIn("涉及隐私就 SKIP。", req["system"])

    def test_control_outputs_never_become_messages(self):
        for marker, reason in ((NO_CONTACT, "模型判断当前不宜打扰"), ("SKIP", "模型选择跳过")):
            self.assertTrue(is_quiet(marker))
            self.assertEqual(reject(marker, [], None), reason)
        for invalid in (
            "PASS", "REJECT", "SKIP。", NO_CONTACT + "等等", "【勿扰】", "勿扰",
            "勿扰。", "［勿扰］", "【 勿扰 】对方在忙", "“REJECT”", "REJECT对方在忙",
            "（勿扰）先别聊", "ＰＡＳＳ：符合要求",
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(is_quiet(invalid))
                self.assertTrue(reject(invalid, [], None))
        for text in ("原来这就是面包的隐藏技能。", "我刚开了勿扰模式。", "Passage 是段落的意思。"):
            self.assertFalse(reject(text, [], None))

    def test_overlapping_hints_survive_draft_and_review(self):
        from astrbot_plugin_proactive_lite.policy import build_request
        from astrbot_plugin_proactive_lite.rhythm import Topic

        for draft in (None, "我在呢"):
            request = build_request(
                "", [("今天有点沮丧", "要聊聊吗？")], draft,
                topic=Topic("share", 0),
                prompts={"asked": "不要追问", "feeling": "先接住感受"},
            )
            self.assertIn("不要追问\n先接住感受", request["system_prompt"])
            self.assertNotIn("分寸", json.loads(request["prompt"]))

    def test_untrusted_text_stays_out_of_system(self):
        from astrbot_plugin_proactive_lite.policy import build_request, estimate
        from astrbot_plugin_proactive_lite.rhythm import Topic

        for draft in (None, "测试草稿"):
            req = build_request(
                "", [("测试闲聊", "测试回应？")], draft, topic=Topic("share", 0),
                recent=({"内容": "测试历史", "在最新用户发言前一条": True},),
                memories=("测试记忆",), advice="模型建议", style="个人口吻",
                prompts={"bridge": "承接提示", "topic.share": "甲" * 200},
            )
            self.assertNotIn("测试", req["system_prompt"])
            self.assertIn("测试历史", req["prompt"])
            self.assertIn("承接提示", req["system_prompt"])
            self.assertIn("模型建议", req["system_prompt"])
            self.assertEqual("测试记忆" in req["prompt"], draft is None)
            self.assertEqual("测试草稿" in req["prompt"], draft is not None)
            self.assertEqual("个人口吻" in req["system_prompt"], draft is None)
            self.assertLessEqual(estimate(req["system_prompt"], req["prompt"]), 3000)

    def test_invalid(self):
        for raw in ("[]", "null", "bad", '{"x":"a"}', '{"draft":0}', '{"review":"  "}',
                    json.dumps({"draft": "x" * 901})):
            with self.assertRaises(ValueError):
                parse_overrides(raw)
        with self.assertRaises(ValueError):
            preview({"key": "angle.unknown.1"})
