"""提示词目录与预览不依赖真实用户、时间或模型。"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_proactive_lite.prompts import catalog, preview, parse_overrides


class Prompts(unittest.TestCase):
    def test_all_paths(self):
        specs = catalog()
        self.assertEqual(len(specs), 41)
        for key, spec in specs.items():
            with self.subTest(key=key):
                example = preview(dict(key=key))
                self.assertIn(spec["default"], str(example))
                test = preview(dict(key=key, raw=json.dumps({key: "改写标记"}), style="风格标记"))
                self.assertIn("改写标记", str(test))
                self.assertLessEqual(test["estimate"], 3000)
                if key in ("review", "open_review"):
                    self.assertNotIn("风格标记", str(test))
                    self.assertIn("PASS", test["system"])
                else:
                    self.assertIn("风格标记", str(test))
                    self.assertIn("SKIP", test["system"])

    def test_overlapping_hints_survive_draft_and_review(self):
        from astrbot_plugin_proactive_lite.policy import build_request
        from astrbot_plugin_proactive_lite.rhythm import Topic

        for draft in (None, "我在呢"):
            request = build_request(
                "", [("今天有点沮丧", "要聊聊吗？")], draft,
                topic=Topic("share", 0),
                prompts={"asked": "不要追问", "feeling": "先接住感受"},
            )
            self.assertEqual(
                json.loads(request["prompt"])["分寸"], "不要追问\n先接住感受"
            )

    def test_invalid(self):
        for raw in ("[]", "null", "bad", '{"x":"a"}', '{"draft":0}', '{"review":"  "}',
                    json.dumps({"draft": "x" * 901})):
            with self.assertRaises(ValueError):
                parse_overrides(raw)
        with self.assertRaises(ValueError):
            preview({"key": "angle.unknown.1"})
