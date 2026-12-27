"""本机 AstrBot 4.30.4 离线验证。用独立进程运行，使用真实 v3 存储和 QQ 入站解析。"""

import asyncio
import os
import shutil
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN.parent))


class TestPlugin(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if "astrbot.core" in sys.modules:
            raise RuntimeError("请在独立进程运行测试")
        cls.root = PLUGIN / f".offline-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(shutil.rmtree, cls.root)
        from unittest.mock import patch

        cls.enterClassContext(
            patch.dict(
                os.environ,
                ASTRBOT_ROOT=str(cls.root),
                TEMP=str(cls.root),
                TMP=str(cls.root),
            )
        )
        from astrbot_plugin_proactive_lite.main import ProactiveLite

        cls.plugin = ProactiveLite

    async def asyncSetUp(self):
        from unittest.mock import patch

        from astrbot.api.star import StarTools
        from astrbot.core.conversation_mgr import ConversationManager
        from astrbot.core.db.sqlite import SQLiteDatabase

        data = self.root / uuid4().hex
        data.mkdir()
        self.enterContext(patch.object(StarTools, "get_data_dir", return_value=data))
        db = SQLiteDatabase(str(data / "host.db"))
        self.addAsyncCleanup(db.engine.dispose)
        await db.initialize()
        self.journal = db.conversation_store
        self.umo = "qq123:FriendMessage:abc"
        self.cid = "cid"
        self.manager = ConversationManager(db)
        await self.journal.create(umo=self.umo, platform_id="qq123", cid=self.cid)
        self.manager.session_conversations[self.umo] = self.cid
        self.persona = AsyncMock(return_value=("选择", {"prompt": "语气俏皮"}, False))
        self.meta = NS(id="qq123", name="qq_official")
        self.draft = "糖面包和盐面包，室友猜中了吗？"
        self.context = NS(
            conversation_manager=self.manager,
            provider_manager=NS(
                get_provider_by_id=AsyncMock(return_value=NS(provider_config={}))
            ),
            persona_manager=NS(resolve_selected_persona=self.persona),
            get_config=lambda umo: {},
            get_current_chat_provider_id=AsyncMock(return_value="current"),
            platform_manager=NS(platform_insts=[NS(meta=lambda: self.meta)]),
            llm_generate=AsyncMock(return_value=answer(self.draft)),
            send_message=AsyncMock(return_value=True),
        )
        self.config = {
            "enabled": True,
            "dry_run": False,
            "quiet_start": 0,
            "quiet_end": 0,
        }
        self.clock = 1700000000
        self.instance = None
        await self.restart()
        self.addAsyncCleanup(self.shutdown)
        await self.cmd("on")

    async def shutdown(self):
        if self.instance and not self.instance.closed:
            await self.instance.terminate()

    async def restart(self):
        await self.shutdown()
        self.instance = self.plugin(self.context, self.config)
        self.instance.now = lambda: self.clock
        self.instance.retry_delay = 0
        await self.instance.initialize()

    async def event(self, text):
        from astrbot.api.platform import MessageType, PlatformMetadata
        from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
            QQOfficialMessageEvent,
        )
        from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
            PatchedC2CMessage,
            QQOfficialPlatformAdapter,
        )

        raw = PatchedC2CMessage(
            None,
            "id",
            {"id": uuid4().hex, "content": text, "author": {"user_openid": "abc"}},
        )
        msg = await QQOfficialPlatformAdapter._parse_from_qqofficial(
            raw, MessageType.FRIEND_MESSAGE
        )
        msg.session_id = "abc"
        meta = PlatformMetadata(name="qq_official", id="qq123", description="")
        event = QQOfficialMessageEvent(
            msg.message_str.lstrip("/"), msg, meta, "abc", None
        )
        event.role = "admin"
        event.is_at_or_wake_command = True
        return event

    async def matched_command(self, raw, name=None):
        from astrbot.core.star.filter.command import CommandFilter

        event = await self.event(raw)
        token = raw.split()[0].lstrip("/")
        cmd = CommandFilter(name or token, alias={token})
        event.set_extra("activated_handlers", [NS(event_filters=[cmd])])
        return event

    async def cmd(self, action):
        event = await self.event("/plite " + action)
        await self.instance.observe(event)
        [message] = [
            msg.get_plain_text() async for msg in self.instance.plite(event, action)
        ]
        return message

    async def drain(self):
        await asyncio.gather(*self.instance.tasks, return_exceptions=True)
        await asyncio.sleep(0)

    def row(self):
        return self.instance.store.get(self.umo)

    async def chat(
        self,
        status="completed",
        trigger="agent",
        raw="面包盲测准备好了",
        saved=None,
        skip_end=False,
        runtime="completed",
        reply="祝盲测顺利！",
        actual_reply=None,
    ):
        event = await self.event(raw)
        await self.instance.observe(event)
        writer = await self.manager.create_event_writer(self.cid, link_display=False)
        await writer.start_turn({"kind": trigger, "umo": self.umo})
        await writer.append_message(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": saved or raw},
                    {"type": "text", "text": "<system_reminder>机密</system_reminder>"},
                    {"type": "text", "text": "[Image: private]"},
                ],
            }
        )
        await writer.append(
            "message.appended",
            {
                "turn_id": writer.turn_id,
                "status": "completed",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "think", "think": "机密", "encrypted": "密文"},
                        {"type": "text", "text": reply},
                    ],
                },
            },
        )
        commit = asyncio.Event()

        async def result():
            await commit.wait()
            return NS(
                status=runtime, text=reply if actual_reply is None else actual_reply
            )

        turn = NS(input=NS(event=event), session=NS(id=self.cid), result=result)
        ctx = NS(
            event=event,
            _output_turn=turn,
            send_to_user=True,
            agent_session=NS(runtime="astrbot", session_id=self.cid),
        )
        await self.instance.on_done(event, NS(context=ctx), answer(reply))
        self.assertNotEqual(self.row()["stage"], "ready")
        if not skip_end:
            await writer.finish_turn(status)
        commit.set()
        await self.drain()
        self.clock += 901

    async def poll(self):
        await self.instance.tick()
        await self.instance.tick()
        await self.drain()

    async def control(self, action, **body):
        from astrbot_plugin_proactive_lite.policy import digest

        return await self.instance.panel.controls.handle(
            action, {"peer": digest(self.umo)[:12], **body}
        )

    async def napcat(self):
        """真实 AstrBot 转换器和 aiocqhttp，WS 边界内存回环，不启动网络服务。"""
        from unittest.mock import patch

        from aiocqhttp import Event
        from aiocqhttp.api_impl import ResultStore
        from astrbot.core.platform.platform import PlatformStatus
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
            AiocqhttpAdapter,
        )

        self.umo = "nap:FriendMessage:220002"
        self.cid = "nap-session"
        await self.journal.create(umo=self.umo, platform_id="nap", cid=self.cid)
        self.manager.session_conversations[self.umo] = self.cid
        adapter = AiocqhttpAdapter(
            {"id": "nap", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
            {},
            asyncio.Queue(),
        )
        adapter.status = PlatformStatus.RUNNING
        self.context.platform_manager.platform_insts.append(adapter)
        self.connections = adapter.get_client()._wsr_api_clients
        self.socket = NS(send=AsyncMock())
        self.connections["110001"] = self.socket
        self.ack = self.enterContext(
            patch.object(
                ResultStore,
                "fetch",
                new=AsyncMock(
                    return_value={
                        "status": "ok",
                        "retcode": 0,
                        "data": {"message_id": 111},
                    }
                ),
            )
        )

        async def incoming(text, **extra):
            payload = {
                "post_type": "message",
                "message_type": "private",
                "sub_type": "friend",
                "self_id": 110001,
                "user_id": 220002,
                "sender": {"user_id": 220002},
                "message_id": uuid4().int % (2**31),
                "message": [{"type": "text", "data": {"text": text}}],
            }
            payload.update(extra)
            event = adapter.create_event(await adapter.convert_message(Event(payload)))
            event.role = "admin"
            event.is_at_or_wake_command = True
            return event

        self.event = incoming

    async def test_napcat_followup_restart_and_private_wire(self):
        import json

        await self.napcat()
        self.assertIn("已授权", await self.cmd("on"))
        await self.chat()
        self.assertEqual(self.row()["stage"], "ready")
        await self.restart()
        self.assertEqual(self.row()["onebot_id"], "110001")
        await self.control("inspect")
        self.persona.assert_awaited_with(umo=self.umo, platform_name="aiocqhttp")
        await self.poll()
        self.socket.send.assert_awaited_once()
        packet = json.loads(self.socket.send.await_args.args[0])
        self.assertEqual(packet["action"], "send_private_msg")
        self.assertEqual(
            packet["params"],
            {
                "self_id": 110001,
                "user_id": 220002,
                "message": [{"type": "text", "data": {"text": self.draft}}],
            },
        )
        self.context.send_message.assert_not_called()
        self.assertEqual(
            (await self.journal.read(self.cid)).messages[-1],
            {"role": "assistant", "content": self.draft},
        )
        self.assertIn("已撤回", await self.cmd("off"))
        self.assertFalse(self.row()["authorized"])

    async def test_napcat_nonfriends_ignored(self):
        from astrbot_plugin_proactive_lite.main import friend

        await self.napcat()
        for params in (
            {"message_type": "group", "group_id": 123},
            {"sub_type": "group"},
            {"sub_type": "other"},
            {"sub_type": None},
            {"self_id": 220002},
            {"group_id": 123},
            {"user_id": 123},
            {"temp_source": 0},
            {"message_id": None},
        ):
            with self.subTest(params=params):
                e = await self.event("/plite on", **params)
                self.assertFalse(friend(e))
                await self.instance.observe(e)
                self.assertEqual([r async for r in self.instance.plite(e, "on")], [])
        e = await self.event("/plite on")
        e.role = "member"
        self.assertEqual([r async for r in self.instance.plite(e, "on")], [])
        self.assertIsNone(self.row())
        await self.cmd("on")
        await self.chat()
        original = dict(self.row())
        e = await self.event("/plite off", sub_type="group")
        await self.instance.observe(e)
        self.assertEqual([r async for r in self.instance.plite(e, "off")], [])
        self.assertEqual(original, dict(self.row()))
        self.socket.send.assert_not_called()

    async def test_napcat_binding_and_disconnect(self):
        await self.napcat()
        await self.cmd("on")
        await self.chat()
        original = dict(self.row())
        self.connections.clear()
        await self.poll()
        self.connections["330003"] = NS(send=AsyncMock())
        e = await self.event("/plite on", self_id=330003)
        await self.instance.observe(e)
        [rejection] = [r async for r in self.instance.plite(e, "on")]
        self.assertIn("其他机器人", rejection.get_plain_text())
        self.assertEqual(self.row()["ticket"], original["ticket"])
        await self.poll()
        self.connections["110001"] = self.socket
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.connections.pop("330003").send.assert_not_called()
        await self.poll()
        self.socket.send.assert_awaited_once()

    async def test_napcat_account_switch_after_draft(self):
        await self.napcat()
        await self.cmd("on")
        await self.chat()

        async def switch(**kwargs):
            self.connections["330003"] = self.connections.pop("110001")
            return answer(self.draft)

        self.context.llm_generate.side_effect = switch
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.socket.send.assert_not_called()
        self.context.send_message.assert_not_called()
        self.assertEqual(len((await self.journal.read(self.cid)).entries), 2)

    async def test_napcat_unknown_result_no_duplicate(self):
        await self.napcat()
        await self.cmd("on")
        await self.chat()
        self.ack.return_value = {"status": "ok", "retcode": 0, "data": {}}
        await self.poll()
        await self.poll()
        self.socket.send.assert_awaited_once()
        self.assertEqual(len((await self.journal.read(self.cid)).entries), 2)
        self.assertIn("未知", self.row()["reason"])

    async def test_napcat_independent_opening(self):
        await self.napcat()
        await self.cmd("on")
        self.config.update(openers_enabled=True)
        self.clock = self.next_opening().due
        self.context.llm_generate.return_value = answer("给你留了一句早安。")
        await self.poll()
        self.socket.send.assert_awaited_once()
        self.assertEqual(self.row()["unanswered"], 1)
        self.context.send_message.assert_not_called()

    async def test_private_diagnostics_and_memory(self):
        import json

        from astrbot_plugin_proactive_lite.policy import digest

        self.config.update(
            memory_enabled=True, review_enabled=True, style_note="喜欢冷笑话"
        )
        await self.chat()
        grant = "per-chat-secret"
        path = self.instance.directory / "memory_grants.json"
        path.write_text(json.dumps({digest(self.umo)[:12]: grant}), encoding="utf8")
        reader = AsyncMock(
            return_value=[
                {"text": s} for s in ["喜欢烘焙", grant, "密码是这条", "饼干"]
            ]
        )
        self.context.service = NS(require=AsyncMock(return_value=NS(recent=reader)))
        before = self.instance.store.db.total_changes
        result = await self.control("inspect")
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["data"]["pairs"], 1)
        self.assertIn("2 条", result["data"]["memory"])
        self.assertGreater(result["data"]["estimate"], 0)
        self.assertEqual(before, self.instance.store.db.total_changes)
        self.context.llm_generate.assert_not_called()
        for s in ("烘焙", "盲测", grant, "冷笑话", self.umo, "语气俏皮"):
            self.assertNotIn(s, str(result))
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        await self.poll()
        reader.assert_awaited_with(grant=grant, origin=self.umo, limit=10)
        a, b = [str(call.kwargs) for call in self.context.llm_generate.await_args_list]
        for text in ("喜欢烘焙", "冷笑话", "顺势接话"):
            self.assertIn(text, a)
            self.assertNotIn(text, b)
        for text in (grant, "密码是这条"):
            self.assertNotIn(text, a)
        self.assertNotIn("喜欢烘焙", str(self.instance.panel.snapshot()))
        self.context.send_message.assert_awaited_once()

    async def test_old_confirmation_does_not_cancel_replacement(self):
        await self.chat()
        old = (await self.control("prepare"))["data"]["nonce"]
        new = (await self.control("prepare"))["data"]["nonce"]
        self.assertEqual((await self.control("probe", nonce=old))["status"], "error")
        self.assertEqual((await self.control("probe", nonce=new))["status"], "ok")
        await self.drain()
        self.context.send_message.assert_awaited_once()

    async def test_zero_global_mid_draft_blocks_send(self):
        async def freeze(**kwargs):
            self.config["global_daily_calls"] = 0
            return answer(self.draft)

        self.context.llm_generate.side_effect = freeze
        await self.chat()
        await self.poll()
        self.assertIn("全局模型额度为 0", self.row()["reason"])
        self.context.send_message.assert_not_called()

    async def test_local_grant_removed_in_final_dispatch_snapshot(self):
        import json

        from astrbot_plugin_proactive_lite.policy import digest

        self.config.update(memory_enabled=True)
        path = self.instance.directory / "memory_grants.json"
        path.write_text(
            json.dumps({digest(self.umo)[:12]: "secret-abc"}), encoding="utf8"
        )
        api = NS(recent=AsyncMock(return_value=[{"text": "喜欢冰茶"}]))
        self.context.service = NS(require=AsyncMock(return_value=api))
        original = self.instance.dispatch

        async def dispatch(*args):
            snapshot = self.instance.snapshot

            async def switch(*args):
                snap = await snapshot(*args)
                path.write_text("{}", encoding="utf8")
                return snap

            self.instance.snapshot = switch
            await original(*args)

        self.instance.dispatch = dispatch
        await self.chat()
        await self.poll()
        self.assertIn("记忆授权已变化", self.row()["reason"])
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_called()

    async def test_no_memory_retry_after_revocation(self):
        import json

        from astrbot_plugin_proactive_lite.policy import digest

        self.config.update(memory_enabled=True)
        path = self.instance.directory / "memory_grants.json"
        path.write_text(
            json.dumps({digest(self.umo)[:12]: "secret-abc"}), encoding="utf8"
        )
        reader = AsyncMock(return_value=[{"text": "喜欢冰茶"}])
        self.context.service = NS(require=AsyncMock(return_value=NS(recent=reader)))

        async def revoke(**kwargs):
            self.assertIn("喜欢冰茶", kwargs["prompt"])
            reader.side_effect = PermissionError()
            raise TimeoutError()

        self.context.llm_generate.side_effect = revoke
        await self.chat()
        await self.poll()
        self.assertIn("记忆授权", self.row()["reason"])
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_called()

    async def test_diagnostic_revoked_during_service_lookup(self):
        import json

        from astrbot_plugin_proactive_lite.policy import digest

        self.config.update(memory_enabled=True)
        path = self.instance.directory / "memory_grants.json"
        path.write_text(
            json.dumps({digest(self.umo)[:12]: "secret-abc"}), encoding="utf8"
        )
        reader = AsyncMock()

        async def revoke(*args, **kwargs):
            self.instance.store.consent(self.umo, False, "revoke", self.clock)
            return NS(recent=reader)

        self.context.service = NS(require=revoke)
        await self.chat()
        self.assertEqual((await self.control("inspect"))["status"], "error")
        reader.assert_not_called()
        self.context.llm_generate.assert_not_called()

    async def test_persona_changed_before_retry(self):
        async def switch(**kwargs):
            self.persona.return_value = ("另一个", {"prompt": "新的口吻"}, False)
            raise ConnectionError()

        self.context.llm_generate.side_effect = switch
        await self.chat()
        await self.poll()
        self.assertIn("人格已变化", self.row()["reason"])
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_called()

    async def test_confirmation_expires_and_loses_to_scheduler(self):
        from unittest.mock import patch

        await self.chat()
        controls = self.instance.panel.controls
        with patch(
            "astrbot_plugin_proactive_lite.controls.time", NS(monotonic=lambda: 1)
        ):
            prepared = await self.control("prepare")
        with patch(
            "astrbot_plugin_proactive_lite.controls.time", NS(monotonic=lambda: 46)
        ):
            self.assertEqual(
                (await self.control("probe", nonce=prepared["data"]["nonce"]))[
                    "status"
                ],
                "error",
            )
        self.assertFalse(controls.pending)
        self.context.llm_generate.assert_not_called()
        nonce = (await self.control("prepare"))["data"]["nonce"]
        await self.instance.tick()
        self.assertEqual((await self.control("probe", nonce=nonce))["status"], "error")
        await self.drain()
        self.context.send_message.assert_awaited_once()

    async def test_probe_is_atomic_with_tick(self):
        await self.chat()
        result = await self.control("prepare")
        self.assertEqual(result["status"], "ok", result)
        nonce = result["data"]["nonce"]
        a, b = await asyncio.gather(
            *(self.control("probe", nonce=nonce) for _ in range(2))
        )
        self.assertEqual(sorted([a["status"], b["status"]]), ["error", "ok"])
        await self.poll()
        self.assertEqual((await self.control("probe", nonce=nonce))["status"], "error")
        self.context.send_message.assert_awaited_once()
        self.context.llm_generate.assert_awaited_once()

    async def test_probe_cannot_override_scheduler(self):
        await self.chat()
        self.clock -= 100
        self.assertEqual((await self.control("prepare"))["status"], "error")
        self.clock += 100
        nonce = (await self.control("prepare"))["data"]["nonce"]
        self.config["daily_sends"] = 2
        self.assertEqual((await self.control("probe", nonce=nonce))["status"], "error")
        self.config["daily_sends"] = 0
        self.assertEqual((await self.control("prepare"))["status"], "error")
        self.config.update(daily_sends=1, quiet_start=0, quiet_end=23)
        self.assertEqual((await self.control("prepare"))["status"], "error")
        self.config.update(quiet_end=0)
        nonce = (await self.control("prepare"))["data"]["nonce"]
        await self.cmd("off")
        self.assertEqual((await self.control("probe", nonce=nonce))["status"], "error")
        self.context.send_message.assert_not_called()
        self.context.llm_generate.assert_not_called()

    async def test_controls_deny_changed_session_or_whitelist(self):
        await self.chat()
        self.assertEqual(
            (await self.control("inspect", peer="abcdef"))["status"], "error"
        )
        self.context.get_config = lambda umo: {
            "platform_settings": {"id_blacklist": [self.umo]}
        }
        self.assertEqual((await self.control("inspect"))["status"], "error")
        self.context.get_config = lambda umo: {}
        self.manager.session_conversations[self.umo] = "changed"
        self.assertEqual((await self.control("inspect"))["status"], "error")
        self.assertEqual((await self.control("prepare"))["status"], "error")
        self.context.llm_generate.assert_not_called()

    async def test_probe_opening_does_not_read_memory(self):
        self.config.update(
            openers_enabled=True, memory_enabled=True, style_note="讲点笑话"
        )
        self.context.service = NS(require=AsyncMock())
        self.clock = self.next_opening().due
        self.context.llm_generate.return_value = answer("路过，给你留颗糖。")
        before = await self.control("inspect")
        self.assertEqual(before["data"]["pairs"], 0)
        nonce = (await self.control("prepare"))["data"]["nonce"]
        self.assertEqual((await self.control("probe", nonce=nonce))["status"], "ok")
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.context.service.require.assert_not_called()
        self.assertIn("讲点笑话", self.context.llm_generate.await_args.kwargs["system_prompt"])

    async def test_memory_denied_falls_back_and_no_echo(self):
        import json

        from astrbot_plugin_proactive_lite.policy import digest

        self.config.update(memory_enabled=True)
        await self.chat()
        self.clock += 1800
        path = self.instance.directory / "memory_grants.json"
        path.write_text(
            json.dumps({digest(self.umo)[:12]: "hidden-grant"}), encoding="utf8"
        )
        self.context.service = NS(
            require=AsyncMock(side_effect=PermissionError("hidden-grant"))
        )
        result = await self.control("inspect")
        self.assertNotIn("hidden-grant", str(result))
        self.assertIn("授权无效", result["data"]["memory"])
        await self.poll()
        prompt = self.context.llm_generate.await_args.kwargs["system_prompt"]
        self.assertIn("顺势接话", prompt)
        self.assertNotIn("情绪回味", prompt)
        self.context.send_message.assert_awaited_once()

    async def test_status_no_grant_or_candidate(self):
        self.assertIn("已授权", await self.cmd("status"))
        self.assertIsNone(self.row()["ticket"])
        await self.cmd("off")
        await self.chat()
        await self.cmd("on")
        await self.poll()
        self.context.llm_generate.assert_not_called()

    async def test_budget_wakes_same_ticket_without_new_message(self):
        class Config(dict):
            def save_config(self, patch):
                self.update(patch)

        self.instance.config = Config(self.config, daily_sends=0, openers_enabled=True)
        await self.chat()
        ticket = self.row()["ticket"]
        await self.poll()
        panel = self.instance.panel
        self.assertEqual(self.row()["stage"], "ready")
        self.assertIsNone(panel.snapshot()["targets"][0]["due"])
        self.assertIn("额度", panel.snapshot()["targets"][0]["reason"])
        self.assertEqual(
            panel.apply({"revision": panel.revision(), "values": {"daily_sends": 3}})[
                "status"
            ],
            "ok",
        )
        async with asyncio.timeout(5):
            while self.row()["stage"] != "done":
                await asyncio.sleep(0.01)
        await self.drain()
        self.assertEqual(ticket, self.row()["ticket"])
        self.context.send_message.assert_awaited_once()
        data = panel.snapshot()
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["status"], "已派发")
        self.assertNotIn("config", {r["phase"] for r in data["logs"]})
        self.assertNotIn("dry_run", panel.values())
        self.assertNotIn("flexible_openers", panel.values())
        self.assertNotIn(self.draft, str(data))
        self.assertNotIn(ticket, str(data))
        self.assertNotIn(self.umo, str(data))

    async def test_raise_mid_draft_does_not_cancel_send(self):
        async def raise_limit(**kw):
            self.config["daily_sends"] = 4
            return answer(self.draft)

        self.context.llm_generate.side_effect = raise_limit
        await self.chat()
        await self.poll()
        self.context.send_message.assert_awaited_once()

    async def test_revocation_cancels_pending_recovery(self):
        self.instance.retry_delay = 120
        self.context.llm_generate.side_effect = TimeoutError()
        await self.chat()
        await self.instance.tick()
        async with asyncio.timeout(3):
            while "两分钟" not in self.row()["reason"]:
                await asyncio.sleep(0.01)
        await self.cmd("off")
        await self.drain()
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_called()
        self.assertEqual(self.instance.panel.snapshot()["usage"][0]["failures"], 1)

    async def test_no_contact_draft_obeys_failure_accounting(self):
        from astrbot_plugin_proactive_lite.policy import NO_CONTACT

        # chat() 只推进 15 分钟，普通分享默认等待 45 分钟。
        self.config.update(daily_failures=3, review_enabled=True, share_delay_minutes=10)
        self.context.llm_generate.return_value = answer(NO_CONTACT)
        for quiet, expected_calls in [(False, 1), (True, 2)]:
            self.config["skip_is_normal"] = quiet
            await self.chat(raw=f"今天种了第{expected_calls}棵树", reply="长得真快")
            await self.poll()
            self.assertEqual(self.context.llm_generate.await_count, expected_calls)
            self.context.send_message.assert_not_awaited()
            self.assertIn("不计失败" if quiet else "不宜打扰", self.row()["reason"])
            usage = self.instance.panel.snapshot()["usage"][0]
            self.assertEqual((usage["calls"], usage["failures"], usage["sends"]),
                             (expected_calls, 1, 0))

    async def test_malformed_quiet_signal_cannot_reach_chat(self):
        self.config.update(skip_is_normal=True, review_enabled=False)
        self.context.llm_generate.return_value = answer("［勿扰］")
        await self.chat()
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_awaited()
        self.assertIn("格式", self.row()["reason"])
        self.assertEqual(self.instance.panel.snapshot()["usage"][0]["failures"], 1)

    async def test_review_reject_is_final(self):
        self.config.update(review_enabled=True)
        self.context.llm_generate.side_effect = [answer(self.draft), answer("REJECT")]
        await self.chat()
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 2)
        self.assertIn("复核未通过", self.row()["reason"])
        self.context.send_message.assert_not_awaited()

    async def test_failed_draft_is_local_and_limited(self):
        self.config.update(daily_sends=3, daily_failures=1)
        self.context.llm_generate.return_value = answer("SKIP")
        await self.chat()
        await self.poll()
        await self.restart()
        await self.chat(raw="我正在烤饼干")
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.assertEqual(self.row()["stage"], "ready")
        data = self.instance.panel.snapshot()
        self.assertIn("失败", data["targets"][0]["reason"])
        self.assertEqual(data["targets"][0]["usage"]["failures"], 1)
        self.assertEqual(data["targets"][0]["usage"]["sends"], 0)
        self.assertFalse(
            self.instance.store.quota("other", self.instance.settings(), self.clock)
        )
        self.config["daily_failures"] = 2
        self.context.llm_generate.return_value = answer(
            "这炉饼干在烤箱里膨胀了多少呀？"
        )
        await self.poll()
        self.context.send_message.assert_awaited_once()

    async def test_one_recovery_per_event_and_reuse_review_draft(self):
        self.config.update(review_enabled=True, daily_failures=1)
        self.context.llm_generate.side_effect = [
            answer(self.draft),
            TimeoutError(),
            answer("PASS"),
        ]
        await self.chat()
        await self.poll()
        calls = self.context.llm_generate.await_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1].kwargs, calls[2].kwargs)
        self.context.send_message.assert_awaited_once()
        snap = self.instance.panel.snapshot()
        self.assertEqual(len(snap["events"]), 1)
        self.assertEqual(snap["events"][0]["status"], "已派发")
        u = snap["targets"][0]["usage"]
        self.assertEqual(
            (u["drafts"], u["sends"], u["failures"], u["calls"]), (1, 1, 0, 3)
        )

    async def test_draft_and_review_share_retry(self):
        self.config.update(review_enabled=True)
        self.context.llm_generate.side_effect = [
            ConnectionError(),
            answer(self.draft),
            TimeoutError(),
            answer("PASS"),
        ]
        await self.chat()
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 3)
        self.context.send_message.assert_not_called()
        data = self.instance.panel.snapshot()
        self.assertEqual(data["targets"][0]["usage"]["failures"], 1)
        self.assertEqual(data["events"][0]["status"], "未发出")
        usage = data["targets"][0]["usage"]
        phases = usage["phases"]
        self.assertEqual(phases["retry"], {"calls": 1, "tokens": 7, "reports": 1})
        self.assertEqual(phases["review"]["reports"], 0)
        for key in ("calls", "reports", "tokens"):
            self.assertEqual(sum(p[key] for p in phases.values()), usage[key])

    async def test_quota_blocks_opening_without_spending_it_then_reply_unlocks_next(
        self,
    ):
        self.config.update(
            timezone="UTC", daily_sends=0, openers_enabled=True, opener_idle_hours=1
        )
        start = (self.clock // 86400 + 1) * 86400
        while True:
            self.clock = start
            slot = self.next_opening()
            if slot.due < start + 36000:
                break
            start += 86400
        self.clock = slot.due
        await self.poll()
        self.assertIsNone(self.row()["opener_day"])
        self.config["daily_sends"] = 3
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.assertGreaterEqual(self.next_opening().due, start + 86400)
        await self.chat(raw="嗯嗯")
        self.assertIsNone(self.row()["opener_day"])
        second = self.next_opening()
        self.assertLess(second.due, start + 86400)
        self.assertGreaterEqual(second.due, self.row()["last_send"] + 3600)
        self.clock = second.due
        self.context.llm_generate.return_value = answer(
            "还有个问题，面包屑算小面包吗？"
        )
        await self.poll()
        self.assertEqual(self.context.send_message.await_count, 2)

    async def test_late_quota_increase_cannot_revive_stale_followup(self):
        self.config.update(daily_sends=0)
        await self.chat()
        await self.poll()
        self.clock += 7200
        self.config.update(daily_sends=5)
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.assertEqual(self.row()["stage"], "done")

    def next_opening(self):
        from astrbot_plugin_proactive_lite.openers import plan

        return plan(self.row(), self.instance.settings(), self.clock)

    async def test_dashboard_readonly_and_private(self):
        self.config.update(openers_enabled=True)
        panel = self.instance.panel
        slot = self.next_opening()
        self.clock = slot.due
        panel.record()
        before = panel.snapshot()
        panel.record()
        self.assertEqual(before, (await panel.status())["data"])
        self.assertEqual(before["targets"][0]["due"], slot.due)
        self.context.llm_generate.assert_not_called()
        self.assertIsNone(self.row()["opener_day"])
        self.context.llm_generate.return_value = answer("SKIP")
        await self.poll()
        await self.restart()
        snap = self.instance.panel.snapshot()
        self.assertTrue(any(e["detail"] == "模型选择跳过" for e in snap["logs"]))
        self.assertEqual(snap["targets"][0]["usage"]["drafts"], 1)
        self.assertNotIn(self.umo, str(snap))
        self.assertNotIn("SKIP", str(snap))
        self.context.send_message.assert_not_called()
        for i in range(1020):
            self.instance.store.log("system", str(i))
        self.assertEqual(len(self.instance.panel.snapshot()["logs"]), 1000)

    async def test_settings_no_clobber(self):
        class Config(dict):
            def save_config(self, patch):
                self.update(patch)

        self.instance.config = Config(self.config)
        panel = self.instance.panel
        rev = panel.revision()
        for changes in (
            {"unknown": 1},
            {"idle_minutes": 0},
            {"timezone": "Invalid/Zone"},
            {"dry_run": "false"},
        ):
            self.assertEqual(
                panel.apply({"revision": rev, "values": changes})["status"], "error"
            )
        body = {
            "revision": rev,
            "values": {"idle_minutes": 37, "custom_persona": "测试机密"},
        }
        self.assertEqual(panel.apply(body)["status"], "ok")
        self.assertEqual(self.instance.settings().idle_minutes, 37)
        self.assertEqual(panel.apply(body)["status"], "error")
        self.assertNotIn("测试机密", str(panel.snapshot()))

    async def test_opening_no_chat_real_writeback_and_backoff(self):
        self.config.update(openers_enabled=True, laya_enabled=True)
        for count, text in enumerate(
            ("给你留了一句早安。", "甜豆花还是咸豆花？", "想起来给你打个招呼。"), 1
        ):
            self.instance.laya.decide = AsyncMock()
            self.context.llm_generate.return_value = answer(text)
            slot = self.next_opening()
            if count > 1:
                self.assertGreaterEqual(
                    slot.due,
                    self.row()["last_send"] + (116640 if count == 2 else 146880),
                )
            self.clock = slot.due - 1
            await self.poll()
            self.assertEqual(self.context.send_message.await_count, count - 1)
            self.clock = slot.due
            await self.poll()
            self.instance.laya.decide.assert_not_called()
            self.assertEqual(
                self.context.send_message.await_count, count, self.row()["reason"]
            )
            self.assertEqual(self.row()["unanswered"], count)
            self.assertIn("已写回", self.row()["reason"])
            self.assertIn(f"连续未回 {count}/3", await self.cmd("status"))
            await self.restart()
        self.assertIsNone(self.next_opening())
        self.clock += 86400 * 30
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 3)
        self.assertEqual(
            [m["content"] for m in (await self.journal.read(self.cid)).messages],
            ["给你留了一句早安。", "甜豆花还是咸豆花？", "想起来给你打个招呼。"],
        )
        await self.chat(raw="嗯嗯")
        self.assertEqual(self.row()["unanswered"], 0)
        self.assertIsNotNone(self.next_opening())

    async def test_opening_review_no_history_and_dry_run(self):
        self.config.update(openers_enabled=True, review_enabled=True, dry_run=True)
        await self.chat(raw="我去烤蛋糕了")
        self.assertIsNone(self.next_opening())
        self.clock += 86400
        self.instance.store.ready(self.clock, self.instance.settings())
        slot = self.next_opening()
        self.clock = slot.due
        self.context.llm_generate.side_effect = [
            answer("今晚想吃什么？"),
            answer("PASS"),
        ]
        await self.poll()
        self.assertIn("预演通过", self.row()["reason"])
        await self.restart()
        await self.poll()
        draft, review = [
            call.kwargs for call in self.context.llm_generate.await_args_list
        ]
        self.assertIn("语气俏皮", str(draft))
        self.assertNotIn("俏皮", str(review))
        for req in (draft, review):
            self.assertIn("开场方向", str(req))
            for word in ("机密", "蛋糕", "盲测", "对话（用户、助手）"):
                self.assertNotIn(word, str(req))
        self.assertEqual(self.row()["unanswered"], 0)
        self.context.send_message.assert_not_called()

    async def test_opening_respects_boundaries_and_quota(self):
        self.config.update(openers_enabled=True)
        await self.chat(raw="晚安！")
        self.assertIsNotNone(self.next_opening())
        for text in ("晚安，别再来找我", "我在忙", "别打扰我", "密钥"):
            await self.chat(raw=text)
            self.assertIsNone(self.next_opening())
        await self.cmd("on")
        self.clock = self.next_opening().due
        self.config.update(global_daily_calls=0)
        await self.poll()
        self.assertIn("额度", self.instance.panel.snapshot()["targets"][0]["reason"])
        self.assertIsNone(self.row()["opener_day"])
        self.context.llm_generate.assert_not_called()
        await self.cmd("off")
        self.assertIsNone(self.next_opening())

    async def test_opening_cancelled_by_message(self):
        self.config.update(openers_enabled=True)
        self.clock = self.next_opening().due

        async def interrupt(**kwargs):
            await self.instance.observe(await self.event("不要打扰我"))
            return answer("午餐吃点啥？")

        self.context.llm_generate.side_effect = interrupt
        await self.poll()
        self.context.send_message.assert_not_called()
        self.assertIsNone(self.next_opening())

    async def test_followup_counts_toward_same_pause(self):
        self.config.update(openers_enabled=True, unanswered_pause_after=1)
        await self.chat()
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.assertIsNone(self.next_opening())
        await self.cmd("status")
        await self.restart()
        self.assertIn("已暂停", await self.cmd("status"))
        await self.chat(raw="谢谢")
        self.assertIsNotNone(self.next_opening())

    async def test_native_stream_and_nonstream(self):
        """保留实际原生轮次、模型循环和历史提交，只替换外部依赖。"""
        from unittest.mock import patch

        from astrbot.core.agent.hooks import BaseAgentRunHooks
        from astrbot.core.agent.run_context import ContextWrapper
        from astrbot.core.agent.runtime import AgentInput, AgentPermissions
        from astrbot.core.astr_agent_runtime.main_session import MainAgentSession
        from astrbot.core.astr_agent_runtime.runner import AgentRunner
        from astrbot.core.astr_agent_runtime.session import Metric
        from astrbot.core.provider.entities import LLMResponse, ProviderRequest

        self.enterContext(patch.object(Metric, "upload", AsyncMock()))
        reply = "祝你烤出香喷喷的面包！"

        async def stream(**kwargs):
            yield LLMResponse(role="assistant", completion_text=reply, is_chunk=True)
            yield LLMResponse(role="assistant", completion_text=reply)

        provider = NS(
            provider_config={"id": "fake"},
            get_model=lambda: "fake",
            meta=lambda: NS(type="fake"),
            text_chat_stream=stream,
            text_chat=AsyncMock(
                return_value=LLMResponse(role="assistant", completion_text=reply)
            ),
        )
        plugin = self.instance
        manager = self.manager

        class Hooks(BaseAgentRunHooks):
            async def on_agent_done(self, run_context, llm_response):
                await plugin.on_done(
                    run_context.context.event, run_context, llm_response
                )

        class Session(MainAgentSession):
            def _build_config(self, turn):
                return NS(max_steps=2)

            async def _prepare_turn(self, turn, config):
                event = turn.input.event
                writer = await manager.create_event_writer(self.id, link_display=False)
                req = ProviderRequest(
                    prompt=event.message_str,
                    conversation=NS(cid=self.id, token_usage=0),
                    contexts=writer.get_messages(),
                )
                runner = AgentRunner()
                await runner.reset(
                    provider=provider,
                    request=req,
                    streaming=turn.input.streaming,
                    run_context=ContextWrapper(
                        context=NS(event=event, _output_turn=None)
                    ),
                    tool_executor=None,
                    agent_hooks=Hooks(),
                    conversation_event_sink=writer.consume,
                )
                return NS(
                    agent_runner=runner,
                    provider_request=req,
                    provider=provider,
                    conversation_events=writer,
                )

        session = Session(NS(_active_main={}), self.cid, self.umo)
        self.addAsyncCleanup(session.close)
        for streaming in (False, True):
            event = await self.event("今天烤面包")
            await plugin.observe(event)
            turn = await session.run_turn(
                AgentInput(
                    event, AgentPermissions.from_event(event), streaming=streaming
                )
            )
            result = await turn.result()
            self.assertEqual(result.status, "completed", result)
            await self.drain()
            self.assertEqual(self.row()["stage"], "ready", self.row()["reason"])

    async def test_only_same_completed_foreground(self):
        for kwargs in (
            {"status": "failed"},
            {"skip_end": True},
            {"status": "cancelled"},
            {"trigger": "cron"},
            {"runtime": "cancelled"},
            {"saved": "其他消息"},
            {"actual_reply": "另一轮"},
            {"raw": "我先忙，别打扰了"},
            {"raw": "/reset"},
        ):
            with self.subTest(**kwargs):
                await self.chat(**kwargs)
                await self.poll()
                self.context.llm_generate.assert_not_called()

    async def test_wake_prefix_and_silent_cancellation(self):
        from unittest.mock import patch

        from astrbot_plugin_proactive_lite.main import AwakeFriend, star_map

        gate = AwakeFriend()
        no_prefix = await self.event("别打扰我")
        no_prefix.is_at_or_wake_command = False
        msg = await self.event("/聊聊烤面包")
        msg.set_extra("_consumed_wake_prefix", "/")
        self.assertTrue(gate.filter(msg, {}))
        await self.instance.observe(msg)
        self.assertEqual(self.row()["stage"], "watch")
        await self.chat()
        self.assertEqual(self.row()["stage"], "ready")
        with patch.object(star_map[self.plugin.__module__], "star_cls", self.instance):
            self.assertFalse(gate.filter(no_prefix, {}))
        await self.poll()
        self.assertEqual(self.row()["stage"], "done")
        self.context.llm_generate.assert_not_called()

    async def test_custom_prompts_save_draft_and_review(self):
        import json

        class Config(dict):
            def save_config(self, patch):
                self.update(patch)

        self.instance.config = Config(self.config)
        panel = self.instance.panel
        self.assertEqual(panel.apply({"revision": panel.revision(),
                         "values": {"prompt_overrides": "[]"}})["status"], "error")
        raw = json.dumps({"draft": "起草样例", "review": "审核样例", "topic.share": "轻轻带过"})
        result = panel.apply({"revision": panel.revision(), "values": {
            "prompt_overrides": raw, "review_enabled": True, "share_delay_minutes": 15}})
        self.assertEqual(result["status"], "ok")
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        await self.chat(raw="今天买了一个新杯子。", reply="颜色真好看。")
        await self.poll()
        a, b = [call.kwargs for call in self.context.llm_generate.await_args_list]
        self.assertIn("起草样例", a["system_prompt"])
        self.assertIn("审核样例", b["system_prompt"])
        self.assertNotIn("起草样例", b["system_prompt"])
        for req in (a, b):
            self.assertIn("轻轻带过", req["system_prompt"])
            self.assertNotIn("轻轻带过", req["prompt"])
        self.assertNotIn("起草样例", str(panel.snapshot()))
        self.assertEqual(panel.apply({"revision": panel.revision(),
                         "values": {"prompt_overrides": ""}})["status"], "ok")
        self.assertEqual(self.instance.settings().prompts(), {})

    async def first_echo(self):
        self.config.update(daily_sends=5, share_delay_minutes=15, cooldown_minutes=15)
        await self.chat(raw="各位早上好～", reply="早呀")
        self.context.llm_generate.return_value = answer("还以为收音机开了呢")
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.context.llm_generate.reset_mock()
        self.clock += 3600

    async def test_echo_context_after_restart(self):
        import json
        await self.first_echo()
        await self.restart()
        await self.chat(raw="怎么，不喜欢我这么问早吗？", reply="喜欢啊，像播音员。")
        self.context.llm_generate.return_value = answer("SKIP")
        await self.poll()
        request = self.context.llm_generate.await_args.kwargs
        body = json.loads(request["prompt"])
        self.assertEqual(body["近期主动（自己已发，最新在前）"][0]["内容"], "还以为收音机开了呢")
        self.assertNotIn("情绪回味", str(request))
        self.assertNotIn("收音机", str(self.instance.panel.snapshot()))
        self.context.send_message.assert_awaited_once()

    async def test_echo_ack_no_call(self):
        await self.first_echo()
        await self.chat(raw="真的吗？", reply="真的呀。")
        self.config["memory_enabled"] = True
        self.instance.memory_inputs = AsyncMock(return_value=())
        check = await self.control("inspect")
        self.assertEqual(check["data"]["estimate"], 0)
        self.assertIn("已接住", check["data"]["flow"])
        await self.poll()
        self.instance.memory_inputs.assert_not_awaited()
        self.context.llm_generate.assert_not_awaited()
        self.assertIn("已接住", self.row()["reason"])

    async def test_echo_opt_out_and_normal_skip(self):
        await self.first_echo()
        self.config.update(echo_history=False, skip_is_normal=True)
        await self.chat(raw="真的假的？", reply="当然。")
        self.context.llm_generate.return_value = answer("SKIP")
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.assertNotIn("收音机", self.context.llm_generate.await_args.kwargs["prompt"])
        self.assertIn("不计失败", self.row()["reason"])
        self.assertEqual(self.instance.panel.snapshot()["events"][0]["status"], "已跳过")
        usage = self.instance.panel.snapshot()["usage"][0]
        self.assertEqual((usage["calls"], usage["failures"], usage["sends"]), (2, 0, 1))
        self.context.send_message.assert_awaited_once()

    async def near_echo_deadline(self):
        await self.first_echo()
        sent = self.instance.store.db.execute("SELECT sent FROM echo_ref").fetchone()[0]
        self.config.update(topic_hours=2)
        self.clock = sent + 7200 - 901 - 5
        await self.chat(raw="我下午要上台了", reply="好呀！")

    async def test_echo_expiry_before_review(self):
        await self.near_echo_deadline()
        self.config.update(review_enabled=True, review_provider_id="other")

        async def draft(**kwargs):
            self.clock += 5
            return answer("上台别忘了带你的小水杯")

        self.context.llm_generate.side_effect = draft
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.assertIn("收音机", self.context.llm_generate.await_args.kwargs["prompt"])
        self.assertIn("主动历史已过期", self.row()["reason"])
        self.assertEqual(self.context.send_message.await_count, 1)

    async def test_echo_expiry_before_retry(self):
        await self.near_echo_deadline()
        self.instance.retry_delay = 120
        self.context.llm_generate.side_effect = TimeoutError()
        await asyncio.wait_for(self.poll(), timeout=5)
        self.context.llm_generate.assert_awaited_once()
        self.assertIn("主动历史已过期", self.row()["reason"])
        self.assertEqual(self.context.send_message.await_count, 1)

    async def test_echo_expiry_before_dispatch(self):
        await self.near_echo_deadline()

        async def draft(**kwargs):
            self.clock += 10
            return answer("上台别忘了带你的小水杯")

        self.context.llm_generate.side_effect = draft
        await self.poll()
        self.assertIn("主动历史已过期", self.row()["reason"])
        self.assertEqual(self.context.send_message.await_count, 1)

    async def test_echo_opt_out_during_writeback(self):
        await self.chat()
        create = self.manager.create_event_writer

        async def toggle(*args, **kwargs):
            writer = await create(*args, **kwargs)
            self.config["echo_history"] = False
            self.instance.store.reset_pending(self.instance.settings())
            return writer

        self.manager.create_event_writer = toggle
        await self.poll()
        self.assertIn("已写回", self.row()["reason"])
        self.assertEqual(self.instance.store.db.execute("SELECT count(*) FROM echo_ref").fetchone()[0], 0)

    async def test_echo_new_turn_and_review(self):
        import json
        await self.first_echo()
        self.config["review_enabled"] = True
        await self.chat(raw="真的？我下午要上台了", reply="有点紧张吗？")
        self.context.llm_generate.side_effect = [answer("等你下台我想听听现场！"), answer("PASS")]
        await self.poll()
        draft, review = [json.loads(c.kwargs["prompt"]) for c in self.context.llm_generate.await_args_list]
        key = "近期主动（自己已发，最新在前）"
        self.assertEqual(draft[key], review[key])
        self.assertIn("上台", str(draft))
        self.assertEqual(self.context.send_message.await_count, 2)
        await self.cmd("off")
        self.assertEqual(self.instance.store.db.execute("SELECT count(*) FROM echo_ref").fetchone()[0], 0)

    async def test_ready_restart_projection_and_writeback(self):
        await self.chat()
        self.assertEqual(self.row()["stage"], "ready")
        ticket = self.row()["ticket"]
        await self.cmd("status")
        self.assertEqual(ticket, self.row()["ticket"])
        await self.restart()
        await self.poll()
        await self.restart()
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_awaited_once()
        self.persona.assert_awaited_with(umo=self.umo, platform_name="qq_official")
        args = self.context.llm_generate.await_args.kwargs
        self.assertEqual(set(args), {"chat_provider_id", "prompt", "system_prompt"})
        self.assertEqual(args["chat_provider_id"], "current")
        self.assertIn("面包盲测准备好了", args["prompt"])
        self.assertIn("语气俏皮", args["system_prompt"])
        for hidden in ("机密", "密文", "private"):
            self.assertNotIn(hidden, str(args))
        snap = await self.journal.read(self.cid)
        self.assertEqual(len(snap.entries), 3)
        self.assertEqual(
            snap.messages[-1], {"role": "assistant", "content": self.draft}
        )
        self.assertIn("送达未确认", self.row()["reason"])
        for plain in ("面包盲测", "语气俏皮", self.draft):
            self.assertNotIn(plain, "\n".join(self.instance.store.db.iterdump()))

    async def test_preview_with_review(self):
        self.config.update(
            dry_run=True, review_enabled=True, review_provider_id="other"
        )
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        await self.chat()
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 2)
        self.assertEqual(
            self.context.llm_generate.await_args.kwargs["chat_provider_id"], "other"
        )
        self.assertIn("预演通过", self.row()["reason"])
        self.assertIn("14 tokens", await self.cmd("status"))
        self.context.send_message.assert_not_called()
        self.assertEqual(len((await self.journal.read(self.cid)).entries), 2)

    async def test_laya_quiet_saves_calls_and_blocks_replays(self):
        self.config.update(laya_enabled=True, review_enabled=True)
        self.instance.laya.decide = AsyncMock(return_value=("quiet", "保持安静 93%"))
        await self.chat()
        await self.poll()
        await self.poll()
        self.instance.laya.decide.assert_awaited_once_with("面包盲测准备好了", 85)
        self.context.llm_generate.assert_not_called()
        self.context.send_message.assert_not_called()
        self.assertIn("保持安静 93%", await self.cmd("status"))
        self.assertIn("失败 0/2", await self.cmd("status"))
        await self.cmd("off")
        self.assertNotIn("93%", await self.cmd("status"))

    async def test_laya_anchor_and_review(self):
        self.config.update(laya_enabled=True, review_enabled=True, dry_run=True)
        self.instance.laya.decide = AsyncMock(return_value=("care", "情绪关怀 88%"))
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        await self.chat(raw="我正在等面试结果")
        await self.chat(raw="嗯嗯")
        await self.poll()
        self.instance.laya.decide.assert_awaited_once_with("我正在等面试结果", 85)
        self.assertEqual(self.context.llm_generate.await_count, 2)
        for call in self.context.llm_generate.await_args_list:
            self.assertIn("先接住感受", call.kwargs["system_prompt"])
        self.assertIn("预演通过", self.row()["reason"])
        self.context.send_message.assert_not_called()

    async def test_laya_probe_and_failure(self):
        self.config.update(laya_enabled=True)
        self.instance.laya.decide = AsyncMock(return_value=("play", "轻松互动 88%"))
        await self.chat()
        ticket = self.row()["ticket"]
        self.assertIn("自检通过", await self.cmd("laya"))
        self.assertEqual(self.row()["ticket"], ticket)
        self.assertEqual(self.row()["stage"], "ready")
        self.instance.laya.decide.side_effect = TimeoutError("secret-token")
        await self.poll()
        self.assertIn("判断失败", self.row()["reason"])
        self.assertNotIn("secret-token", await self.cmd("status"))
        self.context.llm_generate.assert_not_called()

    async def test_laya_no_quota_and_cancel(self):
        self.config.update(laya_enabled=True, daily_failures=0)
        self.instance.laya.decide = AsyncMock()
        await self.chat()
        await self.poll()
        self.instance.laya.decide.assert_not_called()
        self.config.update(daily_failures=2)

        async def withdraw(*args):
            self.instance.store.consent(self.umo, False, "withdraw", self.clock)
            return "play", "轻松互动 88%"

        self.instance.laya.decide.side_effect = withdraw
        await self.chat()
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.assertNotIn(self.umo, self.instance.last_decision)

    async def test_ack_preserves_original_clock_and_focus_across_restart(self):
        self.config.update(dry_run=True, review_enabled=True)
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        start = self.clock
        await self.chat(raw="面包还要烤30分钟")
        self.clock = start + 600
        await self.poll()
        self.context.llm_generate.assert_not_called()
        await self.chat(raw="嗯嗯", reply="好呀。")
        await self.restart()
        status = await self.cmd("status")
        self.assertIn("倒数第 2 轮", status)
        self.assertIn("跟进窗口", status)
        self.assertNotIn("面包", status)
        self.clock = start + 1799
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.clock += 1
        await self.poll()
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 2)
        for call in self.context.llm_generate.await_args_list:
            prompt = call.kwargs["prompt"]
            self.assertIn("倒数第2轮", prompt)
            self.assertIn("面包还要烤30分钟", prompt)
        self.context.send_message.assert_not_called()
        await self.chat(raw="哈哈")
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 2)

    async def test_share_replaces_old_wait_and_keeps_idle_floor(self):
        self.config.update(dry_run=True)
        await self.chat(raw="还要等两个小时")
        start = self.clock
        await self.chat(raw="今天晚霞好漂亮", reply="像橘子汽水。")
        self.clock = start + 2699
        await self.poll()
        self.assertIn("普通分享", await self.cmd("status"))
        self.context.llm_generate.assert_not_called()
        self.clock += 1
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        prompt = self.context.llm_generate.await_args.kwargs["prompt"]
        self.assertIn("倒数第1轮", prompt)
        self.assertIn("不索要后续", self.context.llm_generate.await_args.kwargs["system_prompt"])
        self.assertNotIn("还要等两个小时", prompt)
        self.config.update(idle_minutes=50)
        await self.chat(raw="再等十分钟")
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 1)

    async def test_closed_and_stale_topics_never_revive(self):
        await self.chat(raw="我去试试")
        await self.chat(raw="已经搞定了，谢谢")
        self.assertIn("收尾", self.row()["reason"])
        await self.chat(raw="嗯嗯")
        await self.poll()
        await self.chat(raw="面包还要烤30分钟")
        self.clock += 7200
        await self.restart()
        await self.chat(raw="哈哈")
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.context.send_message.assert_not_called()

    async def test_quiet_window_expires_without_morning_catchup(self):
        self.config.update(quiet_start=23, quiet_end=7, timezone="UTC")
        self.clock = 86400 * 20000 + 22 * 3600 + 45 * 60
        await self.chat(raw="面包还要烤30分钟")
        self.clock += 900
        await self.poll()
        self.assertIn("免打扰", self.row()["reason"])
        await self.restart()
        self.clock += 8 * 3600
        await self.poll()
        self.assertIn("错过", self.row()["reason"])
        self.context.llm_generate.assert_not_called()

    async def test_late_ack_cannot_extend_original_window(self):
        start = self.clock
        await self.chat(raw="面包还要烤30分钟")
        self.clock = start + 119 * 60
        await self.chat(raw="嗯")
        await self.restart()
        await self.poll()
        self.assertIn("错过", self.row()["reason"])
        self.context.llm_generate.assert_not_called()

    async def test_compound_time_and_new_topic_reset(self):
        start = self.clock
        await self.chat(raw="我正在等结果，还要等一小时二十分钟")
        self.clock = start + 79 * 60
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.clock += 60
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        await self.chat(raw="我去试试")
        self.assertIsNone(self.row()["inherited_end"])

    async def test_window_rechecked_before_dispatch_and_long_wait_expires(self):
        self.config.update(topic_hours=1, followup_window_minutes=2)
        await self.chat(raw="我还得等一个半小时")
        await self.poll()
        self.assertIn("有效期", self.row()["reason"])
        self.context.llm_generate.assert_not_called()

        async def slow(**kwargs):
            self.clock += 120
            return answer(self.draft)

        self.context.llm_generate.side_effect = slow
        await self.chat()
        await self.poll()
        self.assertIn("错过", self.row()["reason"])
        self.context.send_message.assert_not_called()

    async def test_review_does_not_expand_history_or_copy_persona(self):
        self.config.update(
            dry_run=True, review_enabled=True, review_provider_id="other"
        )
        self.persona.return_value = (
            "选择",
            {"prompt": "专属人格" + "猫" * 2300},
            False,
        )
        await self.chat(
            raw="绝不能发给复核方的旧话题" + "雪" * 400, reply="天气晴朗" * 150
        )
        for i in range(3):
            await self.chat(
                raw=f"面包盲测准备好了{i}" + "猫" * 660, reply="等我公布答案" * 120
            )
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        await self.poll()
        draft, review = [
            item.kwargs for item in self.context.llm_generate.await_args_list
        ]
        self.assertIn("专属人格", draft["system_prompt"])
        self.assertIn("分钟前", draft["prompt"])
        self.assertNotIn("专属人格", str(review))
        self.assertNotIn("绝不能发给复核方", draft["prompt"])
        self.assertNotIn("绝不能发给复核方", review["prompt"])
        self.assertIn(self.draft, review["prompt"])

    async def test_bad_review_and_limit(self):
        self.config.update(review_enabled=True, global_daily_calls=3)
        self.context.llm_generate.side_effect = [
            answer(self.draft),
            answer("PASS."),
            answer(self.draft),
        ]
        await self.chat()
        await self.poll()
        self.assertIn("复核未通过", self.row()["reason"])
        await self.chat()
        await self.poll()
        self.assertIn("全局", self.row()["reason"])
        self.assertEqual(self.context.llm_generate.await_count, 2)
        self.context.send_message.assert_not_called()

    async def test_review_timeout_and_skip(self):
        self.config.update(review_enabled=True)
        self.context.llm_generate.side_effect = [
            answer("SKIP"),
            answer(self.draft),
            TimeoutError(),
            TimeoutError(),
        ]
        await self.chat()
        await self.poll()
        self.assertEqual(self.context.llm_generate.await_count, 1)
        await self.chat()
        await self.poll()
        self.assertIn("超时", self.row()["reason"])
        self.context.send_message.assert_not_called()

    async def test_offline_adapter_or_foreground_busy(self):
        from astrbot.core.platform.platform import PlatformStatus

        platform = self.context.platform_manager.platform_insts[0]
        platform.status = PlatformStatus.STOPPED
        await self.chat()
        await self.poll()
        self.context.llm_generate.assert_not_called()
        platform.status = PlatformStatus.RUNNING
        runtime = NS(active_turn=lambda umo: object())
        self.context.agent = NS(_runtimes={"astrbot": runtime})
        await self.chat()
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.context.send_message.assert_not_called()
        self.assertIn("前台", self.row()["reason"])

    async def test_replay_cannot_grant_after_revocation(self):
        old = await self.event("/plite on")
        _ = [s async for s in self.instance.plite(old, "on")]
        await self.cmd("off")
        await self.restart()
        _ = [s async for s in self.instance.plite(old, "on")]
        self.assertFalse(self.row()["authorized"])

    async def test_stale_pairs_cannot_return_after_idle(self):
        await self.chat(raw="上周末做的旧饼干")
        self.clock += 13 * 3600
        await self.chat()
        await self.poll()
        self.assertNotIn(
            "旧饼干", self.context.llm_generate.await_args.kwargs["prompt"]
        )

    async def test_access_rules_and_tool_providers(self):
        rules = {"id_blacklist": [self.umo]}
        self.context.get_config = lambda umo: {"platform_settings": rules}
        await self.chat()
        await self.poll()
        self.assertIn("黑白名单", self.row()["reason"])
        rules.clear()
        rules.update(enable_id_white_list=True, id_whitelist=["somebody else"])
        await self.chat()
        await self.poll()
        self.assertIn("黑白名单", self.row()["reason"])
        rules.clear()
        self.context.provider_manager.get_provider_by_id.return_value.provider_config = {
            "gm_native_search": True
        }
        await self.chat()
        await self.poll()
        self.assertIn("原生工具", self.row()["reason"])
        self.context.llm_generate.assert_not_called()

    async def test_mixed_review_is_not_a_pass(self):
        from astrbot.api.message_components import Image, Plain

        self.config.update(review_enabled=True)
        mixed = answer("PASS")
        mixed.result_chain = NS(chain=[Plain("PASS"), Image(file="placeholder.png")])
        self.context.llm_generate.side_effect = [answer(self.draft), mixed]
        await self.chat()
        await self.poll()
        self.assertIn("模型返回异常", self.row()["reason"])
        self.context.send_message.assert_not_called()

    async def test_steered_message_bound_to_current_turn(self):
        first = await self.event("准备烤面包")
        await self.instance.observe(first)
        writer = await self.manager.create_event_writer(self.cid, link_display=False)
        await writer.start_turn({"kind": "agent", "umo": self.umo})
        await writer.append_message(
            {"role": "user", "content": first.get_message_str()}
        )
        turn = NS(
            id="native",
            input=NS(event=first),
            session=NS(id=self.cid),
            result=AsyncMock(return_value=NS(status="completed", text="祝盲测顺利！")),
        )
        self.context.agent = NS(_runtimes={"astrbot": NS(active_turn=lambda _: turn)})
        second = await self.event("面包盲测准备好了")
        await self.instance.observe(second)
        await writer.append_message(
            {"role": "user", "content": second.get_message_str()}
        )
        await writer.append(
            "message.appended",
            {
                "turn_id": writer.turn_id,
                "status": "completed",
                "message": {"role": "assistant", "content": "祝盲测顺利！"},
            },
        )
        ctx = NS(
            event=first,
            _output_turn=turn,
            send_to_user=True,
            agent_session=NS(runtime="astrbot", session_id=self.cid),
        )
        await writer.finish_turn("completed")
        await self.instance.on_done(first, NS(context=ctx), answer("祝盲测顺利！"))
        await self.drain()
        self.assertEqual(self.row()["stage"], "ready")
        self.context.agent._runtimes.clear()
        self.clock += 901
        await self.poll()
        self.assertIn(
            "面包盲测准备好了", self.context.llm_generate.await_args.kwargs["prompt"]
        )

    async def test_platform_mismatch_and_false(self):
        await self.chat()
        self.meta.name = "qq_official_webhook"
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.meta.name = "qq_official"
        self.context.send_message.return_value = False
        await self.chat()
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.assertIn("未匹配", self.row()["reason"])
        u = self.instance.panel.snapshot()["targets"][0]["usage"]
        self.assertEqual((u["sends"], u["failures"]), (0, 1))
        self.assertIsNone(self.row()["last_send"])
        self.assertEqual(len((await self.journal.read(self.cid)).entries), 4)

    async def test_revision_changes_before_dispatch(self):
        async def generate(**kwargs):
            writer = await self.manager.create_event_writer(self.cid)
            await writer.start_turn({"kind": "cron", "umo": self.umo})
            return answer(self.draft)

        self.context.llm_generate.side_effect = generate
        await self.chat()
        await self.poll()
        self.assertIn("版本", self.row()["reason"])
        self.context.send_message.assert_not_called()

    async def test_custom_persona_draft_only(self):
        self.config.update(custom_persona="  说话像个侦探  ", review_enabled=True)
        self.context.llm_generate.side_effect = [answer(self.draft), answer("PASS")]
        await self.chat()
        await self.poll()
        draft, review = [
            item.kwargs for item in self.context.llm_generate.await_args_list
        ]
        self.assertIn("说话像个侦探", draft["system_prompt"])
        self.assertNotIn("语气俏皮", str(draft))
        self.assertNotIn("侦探", str(review))
        self.persona.assert_not_called()
        self.context.send_message.assert_awaited_once()

    async def test_disabled_persona_and_switched_conversation(self):
        self.config.update(custom_persona="  \n  ")
        self.persona.return_value = ("[%None]", None, False)
        await self.chat()
        await self.poll()
        self.assertIn("人格", self.row()["reason"])
        await self.chat()
        self.manager.session_conversations[self.umo] = "elsewhere"
        await self.poll()
        self.context.llm_generate.assert_not_called()

    async def test_new_input_and_revocation_during_draft(self):
        for action in ("chat", "off"):
            await self.chat()
            started = asyncio.Event()

            async def hold(started=started, **kwargs):
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return answer(self.draft)

            self.context.llm_generate.side_effect = hold
            await self.instance.tick()
            await asyncio.wait_for(started.wait(), 3)
            if action == "off":
                await self.cmd("off")
                await self.cmd("on")
            else:
                await self.instance.observe(await self.event("还有个新话题"))
            await self.drain()
            self.context.send_message.assert_not_called()

    async def test_conflict_after_platform_return(self):
        async def send(*args):
            writer = await self.manager.create_event_writer(self.cid)
            await writer.append_message({"role": "user", "content": "插话"})
            return True

        self.context.send_message.side_effect = send
        await self.chat()
        await self.poll()
        await self.restart()
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.assertIn("冲突", self.row()["reason"])
        self.assertEqual(
            (await self.journal.read(self.cid)).messages[-1]["role"], "user"
        )

    async def test_interrupt_during_dispatch(self):
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.Event().wait()

        self.context.send_message.side_effect = hold
        await self.chat()
        await self.instance.tick()
        await asyncio.wait_for(started.wait(), 3)
        await self.restart()
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.assertIn("未知", self.row()["delivery"])
        self.assertIn("派发 1/1", await self.cmd("status"))
        self.assertEqual(len((await self.journal.read(self.cid)).entries), 2)

    async def test_failed_model_is_consumed_and_redacted(self):
        self.context.llm_generate.side_effect = RuntimeError("secret-token")
        await self.chat()
        await self.poll()
        await self.restart()
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.assertNotIn("secret-token", await self.cmd("status"))
        self.context.send_message.assert_not_called()

    async def test_commands_keep_clock_but_do_not_reopen_hard_pause(self):
        self.config.update(openers_enabled=True)
        await self.chat()
        pending = dict(self.row())
        for text in ("/ctx", "/compact 5", "/pruner", "/pruner 应用", "/tokens 趋势", "/stats"):
            self.clock += 30
            await self.instance.observe(await self.matched_command(text))
            self.assertEqual(dict(self.row()), pending)
        await self.instance.observe(await self.event("/reset"))
        self.assertEqual(self.row()["stage"], "done")
        self.assertEqual(self.row()["idle_since"], self.clock)
        await self.restart()
        self.assertGreaterEqual(self.next_opening().due, self.clock + 6 * 3600)
        for text in ("先别再找我", "/ctx", "我先睡了，晚安！", "/reset"):
            await self.instance.observe(await self.event(text))
            self.assertIsNone(self.next_opening())
        await self.chat(raw="接着聊点烘焙")
        await self.instance.observe(await self.matched_command("/ctx"))
        self.assertEqual(self.row()["stage"], "ready")
        self.assertIsNotNone(self.row()["idle_since"])
        self.context.llm_generate.assert_not_called()

    async def test_query_preserves_original_share(self):
        self.config["share_delay_minutes"] = 30
        await self.chat(raw="今天新买了个烤箱")
        before = dict(self.row())
        event = await self.matched_command("/ctx")
        event.set_extra("_consumed_wake_prefix", "/")
        await self.instance.observe(event)
        await self.instance.observe(await self.matched_command("/pruner"))
        await self.instance.observe(await self.matched_command("/工具精简", "pruner"))
        await self.instance.observe(await self.matched_command("tokens 趋势", "ctx"))
        self.assertEqual(before, dict(self.row()))
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.clock += 900
        await self.poll()
        self.context.send_message.assert_awaited_once()
        prompt = self.context.llm_generate.await_args.kwargs["prompt"]
        self.assertIn("烤箱", prompt)
        self.assertNotIn("pruner", prompt)
        self.assertNotIn("ctx", prompt)

    async def test_unmatched_commands_cancel_candidate(self):
        from unittest.mock import patch
        from astrbot_plugin_proactive_lite.main import AwakeFriend, star_map

        for raw in ("!help me with my homework", "/ctx", "/pruner"):
            await self.chat()
            await self.instance.observe(await self.event(raw))
            self.assertEqual(self.row()["stage"], "done", raw)
        await self.chat()
        await self.instance.observe(await self.matched_command("/ctx", "reset"))
        self.assertEqual(self.row()["stage"], "done")
        await self.chat()
        event = await self.event("/工具精简")
        event.is_at_or_wake_command = False
        with patch.object(star_map[self.plugin.__module__], "star_cls", self.instance):
            self.assertFalse(AwakeFriend().filter(event, {}))
        self.assertEqual(self.row()["stage"], "done")
        await self.poll()
        self.context.llm_generate.assert_not_awaited()
        self.context.send_message.assert_not_awaited()

    async def test_pruner_revision_change_blocks_old_candidate(self):
        await self.chat()
        await self.instance.observe(await self.matched_command("/pruner 应用"))
        self.assertEqual(self.row()["stage"], "ready")
        writer = await self.manager.create_event_writer(self.cid, link_display=False)
        await writer.append_message({"role": "assistant", "content": "上下文已变更"})
        await self.poll()
        self.assertIn("版本已变化", self.row()["reason"])
        self.context.llm_generate.assert_not_called()
        self.context.send_message.assert_not_called()

    async def test_commands_that_must_cancel(self):
        for raw in ("/new", "/switch 2", "/persona other", "/stop", "/ctx 别打扰我"):
            await self.chat(raw="今天收到了礼物")
            await self.instance.observe(await self.matched_command(raw))
            self.assertEqual(self.row()["stage"], "done", raw)
        self.context.llm_generate.assert_not_called()

    async def test_unverified_turn_cannot_reuse_text_or_kill_independent_opening(self):
        self.config.update(openers_enabled=True)
        await self.chat(raw="旧话题", saved="另一段")
        self.assertEqual(self.row()["stage"], "done")
        self.assertIsNotNone(self.next_opening())
        await self.instance.observe(await self.event("普通消息没收到回调"))
        self.assertIsNone(self.next_opening())
        self.clock += 601
        self.context.agent = NS(
            _runtimes={"astrbot": NS(active_turn=lambda _: object())}
        )
        await self.poll()
        self.assertEqual(self.row()["stage"], "watch")
        self.context.agent._runtimes.clear()
        await self.poll()
        self.assertEqual(self.row()["stage"], "done")
        self.assertIsNotNone(self.next_opening())
        self.clock = self.next_opening().due
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.assertNotIn("旧话题", str(self.context.llm_generate.await_args))
        self.assertNotIn("另一段", str(self.context.llm_generate.await_args))

    async def test_adapter_offline_does_not_consume_opening(self):
        from astrbot.core.platform.platform import PlatformStatus

        self.config.update(openers_enabled=True)
        slot = self.next_opening()
        self.clock = slot.due
        adapter = self.context.platform_manager.platform_insts[0]
        adapter.status = PlatformStatus.STOPPED
        await self.poll()
        self.assertIsNone(self.row()["opener_day"])
        self.assertIn("未就绪", str(self.instance.panel.snapshot()["targets"]))
        self.context.llm_generate.assert_not_called()
        adapter.status = PlatformStatus.RUNNING
        self.clock += 300
        await self.poll()
        self.context.send_message.assert_awaited_once()
        self.assertEqual(self.row()["last_opener"], slot.kind)

    async def test_late_boot_has_grace_then_one_live_opportunity(self):
        from astrbot_plugin_proactive_lite.openers import plan

        self.config.update(
            openers_enabled=True, timezone="UTC", quiet_start=23, quiet_end=7
        )
        cfg = self.instance.settings()
        start = (self.clock // 86400 + 1) * 86400
        while cfg.local(plan(self.row(), cfg, start).due).hour >= 10:
            start += 86400
        self.clock = start + 14 * 3600 + 10 * 60
        await self.restart()
        item = self.instance.panel.snapshot()["targets"][0]
        self.assertTrue(item["backfill"])
        self.assertNotEqual(item["kind"], "早晚问候")
        self.assertGreaterEqual(item["due"], self.clock + 480)
        self.clock = item["due"] - 1
        await self.poll()
        self.context.llm_generate.assert_not_called()
        self.clock += 1
        self.context.llm_generate.return_value = answer("SKIP")
        await self.poll()
        self.assertEqual(
            self.row()["opener_day"], cfg.local(self.clock).date().isoformat()
        )
        await self.restart()
        self.clock = start + 20 * 3600
        await self.poll()
        self.context.llm_generate.assert_awaited_once()
        self.context.send_message.assert_not_called()

    async def test_active_laugh_bridge_respects_anchor_and_budget(self):
        self.config.update(laya_enabled=True)
        self.instance.laya.decide = AsyncMock(return_value=("play", "轻松互动 80%"))
        story = "我的猫把自己关进了纸箱里"
        await self.chat(raw=story, reply="纸箱变成了密室。")
        await self.chat(raw="哈哈哈", reply="这题有点难。")
        self.clock += 1800
        self.context.llm_generate.return_value = answer(
            "纸箱里的侦探首先得学会从里面开门。"
        )
        await self.poll()
        self.instance.laya.decide.assert_awaited_once_with(story, 85)
        self.context.llm_generate.assert_awaited_once()
        self.assertIn(
            "倒数第2轮", self.context.llm_generate.await_args.kwargs["prompt"]
        )
        self.context.send_message.assert_awaited_once()

    async def test_repeat_after_different_message_cannot_dispatch(self):
        self.config.update(daily_failures=3, daily_sends=3, cooldown_minutes=1)
        for n, text in enumerate(
            ("面包是不是要越狱了？", "这个烤箱很有想法。", "面包是不是要越狱了！")
        ):
            self.context.llm_generate.return_value = answer(text)
            await self.chat(raw=f"正在做面包{n}")
            await self.poll()
        self.assertIn("近七天", self.row()["reason"])
        self.assertEqual(self.context.send_message.await_count, 2)

    async def test_laya_quiet_stays_quiet_after_commands(self):
        self.config.update(openers_enabled=True, laya_enabled=True)
        self.instance.laya.decide = AsyncMock(return_value=("quiet", "保持安静 93%"))
        await self.chat()
        await self.poll()
        await self.instance.observe(await self.event("/ctx"))
        await self.restart()
        self.assertIsNone(self.next_opening())
        self.context.llm_generate.assert_not_called()

    async def test_long_wait_outlives_topic_expiry_and_command(self):
        self.config.update(
            openers_enabled=True, timezone="UTC", opener_idle_hours=1, topic_hours=1
        )
        self.clock = self.clock // 86400 * 86400 + 8 * 3600
        start = self.clock
        await self.chat(raw="我还要等十个小时")
        await self.poll()
        self.assertEqual(self.row()["stage"], "done")
        await self.instance.observe(await self.event("/ctx"))
        await self.restart()
        self.assertGreaterEqual(self.next_opening().due, start + 10 * 3600)
        self.assertIn(
            "等待时间", str(self.instance.panel.snapshot()["targets"][0]["notes"])
        )
        self.context.llm_generate.assert_not_called()

    async def test_implicit_stop_even_in_nonwake_or_command(self):
        from unittest.mock import patch

        from astrbot_plugin_proactive_lite.main import AwakeFriend, star_map

        self.config.update(openers_enabled=True)
        await self.instance.observe(await self.event("/ctx 别再给我发了"))
        self.assertIsNone(self.next_opening())
        await self.cmd("on")
        silent = await self.event("我有空会找你")
        silent.is_at_or_wake_command = False
        with patch.object(star_map[self.plugin.__module__], "star_cls", self.instance):
            self.assertFalse(AwakeFriend().filter(silent, {}))
        self.assertIsNone(self.next_opening())


def answer(text):
    return NS(role="assistant", completion_text=text, usage=NS(total=7))


if __name__ == "__main__":
    unittest.main()
