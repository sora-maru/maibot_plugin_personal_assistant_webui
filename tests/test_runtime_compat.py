"""Exercise actual SDK proxies/config/decorators with controlled Host RPC responses."""
import asyncio
import base64
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from maibot_sdk import __version__ as sdk_version
from maibot_sdk.context import PluginContext, PluginPaths

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("memo_runtime_test_plugin", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="memo-sdk-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = []
        self.send_success = True
        self.post_delivery_errors = []
        self.stream_missing = False
        self.llm_error = False
        self.image_by_hash = {}
        self.image_cap_error = False
        self.messages_by_id = {}
        self.bot_config = {}

        async def rpc(method, plugin_id, payload):
            self.assertEqual(method, "cap.call")
            self.assertEqual(plugin_id, "github.sora-maru.personal-assistant-webui")
            capability, args = payload["capability"], payload["args"]
            self.calls.append((capability, args))
            if capability == "config.get":
                return {"success": True, "value": self.bot_config.get(args["key"], args.get("default", ""))}
            if capability.startswith("chat.get_stream_by_"):
                return {"success": True, "stream": None if self.stream_missing else {"stream_id": "target-session"}}
            if capability.startswith("send."):
                receipt = {"success": self.send_success, "sent": self.send_success, "message_id": "delivered-id"}
                if self.post_delivery_errors:
                    receipt["post_delivery_errors"] = self.post_delivery_errors
                return receipt
            if capability == "llm.generate":
                if self.llm_error:
                    raise RuntimeError("controlled RPC error")
                return {"success": True, "response": "到点提醒。", "model": "test-model"}
            if capability == "image.get_by_hash":
                if self.image_cap_error:
                    raise RuntimeError("capability unavailable")
                image_hash = str(args.get("hash") or "").strip().lower()
                b64 = self.image_by_hash.get(image_hash)
                if not b64:
                    return {"success": True, "image": None}
                return {"success": True, "image": {"hash": image_hash, "base64": b64, "relative_path": f"data/images/{image_hash}.png"}}
            if capability == "message.get_by_id":
                return {"success": True, "message": self.messages_by_id.get(str(args.get("message_id") or ""))}
            raise AssertionError(f"Unexpected capability: {capability}")

        self.plugin = module.create_plugin()
        self.plugin.set_plugin_config({})
        self.plugin._set_context(PluginContext(
            "github.sora-maru.personal-assistant-webui", rpc_call=rpc,
            paths=PluginPaths(data_dir=self.root, runtime_dir=self.root / "runtime"),
        ))

    def payload(self, **changes):
        values = {"task_text": "喝水", "user_id": "10001", "group_id": "20001", "source_platform": "qq",
                  "remind_at": time.time() + 3600, "channel_pref": "group", "repeat_daily": True}
        values.update(changes)
        return json.dumps(values, ensure_ascii=False)

    async def due_task(self, **changes):
        await self.plugin.web_create_task(self.payload())
        task = self.plugin._tasks[0]
        task.update(remind_at=time.time() - 60, **changes)
        if "repeat_daily" in changes and "repeat_rule" not in changes:
            task["repeat_rule"] = "daily" if changes["repeat_daily"] else "once"
        return task

    def capture_message(self, *, platform="qq", stream="group-a", group="20001", user="10001", text="", media=None):
        return {
            "platform": platform, "stream_id": stream,
            "message_info": {"user_info": {"user_id": user}, "group_info": {"group_id": group}},
            "raw_message": ([{"type": "text", "data": text}] if text else []) + (media or []),
        }

    def mentioned_message(self, body):
        message = self.capture_message(text=body)
        message["raw_message"].insert(0, {"type": "at", "data": {
            "target_user_id": "99999", "target_user_cardname": "群 机器人", "target_user_nickname": "bot",
        }})
        return dict(message, account_id="99999", processed_plain_text=f"@群 机器人 {body}", is_at=True)

    async def test_at_command_rewrite_exact_match(self):
        self.plugin._bot_ids_cache = {"99999"}
        for body in ("备忘查 一下", "备忘录在哪里", "//备忘查", "/ 备忘查", "提醒我一小时后喝水", ""):
            with self.subTest(body=body):
                self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=self.mentioned_message(body)))
        message = self.mentioned_message("备忘 查")
        result = await self.plugin.memo_at_command_rewrite(message=message, hook_name="chat.receive.after_process")
        self.assertEqual(result, {"action": "continue", "modified_kwargs": {
            "message": dict(message, processed_plain_text="/备忘 查"),
        }})
        self.assertEqual(message["processed_plain_text"], "@群 机器人 备忘 查")

    async def test_loaded_instance_rewrites_switch_when_disabled_in_process(self):
        self.assertEqual(self.plugin.config.plugin.config_version, "1.0.0")
        self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0", "enabled": False}})
        self.assertFalse(self.plugin.config.plugin.enabled)
        message = self.mentioned_message("备忘开关 on")
        result = await self.plugin.memo_at_command_rewrite(message=message)
        self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/备忘开关 on")

    async def test_structured_at_takes_precedence_over_mention_flags(self):
        self.plugin._bot_ids_cache = {"99999", "88888"}
        message = self.mentioned_message("备忘 喝水")
        other = {"type": "at", "data": {"target_user_id": "88888", "target_user_nickname": "群友"}}
        for changes in (
            {"raw_message": [other, message["raw_message"][-1]], "processed_plain_text": "@群友 备忘 喝水"},
            {"raw_message": [other, *message["raw_message"]], "processed_plain_text": "@群友 @群 机器人 备忘 喝水"},
            {"raw_message": [{"type": "text", "data": "前文"}, *message["raw_message"]]},
            {"processed_plain_text": "@bot 备忘 喝水"},
            {"processed_plain_text": "@群 机器人2 备忘 喝水"},
            {"processed_plain_text": ""}, {"is_notify": True},
            {"message_info": {"user_info": {"user_id": "99999"}}},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=dict(message, **changes)))
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=[]))
        components = [{"type": "text", "data": "  "},
                      {"type": "at", "target_user_id": "qq:99999", "target_user_nickname": "bot"},
                      {"type": "text", "data": "备忘 喝水"}]
        object_components = [SimpleNamespace(**segment) for segment in components]
        for raw in ({"components": components}, SimpleNamespace(components=object_components)):
            with self.subTest(raw=raw):
                result = await self.plugin.memo_at_command_rewrite(message=dict(
                    message, account_id="", processed_plain_text="@bot 备忘 喝水", raw_message=raw,
                ))
                self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/备忘 喝水")

    async def test_unstructured_at_requires_explicit_boolean_signal(self):
        self.plugin._bot_ids_cache = {"99999"}
        message = dict(self.capture_message(text="@群友 备忘 喝水"), processed_plain_text="@群友 备忘 喝水")
        for flags in ({}, {"is_at": False, "is_mentioned": False}, {"is_at": 1, "is_mentioned": "true"}):
            with self.subTest(flags=flags):
                self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=dict(message, **flags)))
        for flag in ("is_at", "is_mentioned"):
            with self.subTest(flag=flag):
                result = await self.plugin.memo_at_command_rewrite(message=dict(
                    message, processed_plain_text="@bot @bot 备忘 喝水", **{flag: True},
                ))
                self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/备忘 喝水")
                self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=dict(
                    message, processed_plain_text="备忘 喝水", **{flag: True},
                )))

    async def test_rewritten_command_bypasses_active_capture_window(self):
        key = await self.begin_capture()
        message = self.mentioned_message("备忘 喝水")
        result = await self.plugin.memo_at_command_rewrite(message=message)
        self.assertIsNone(await self.plugin.hook_receive(**result["modified_kwargs"]))
        self.assertIsNone(await self.plugin.hook_receive(message=self.capture_message(text="/备忘查")))
        self.plugin._parse_intent.assert_not_awaited()
        self.assertEqual(self.plugin._captures[key]["text_parts"], ["group note"])

    async def test_invalid_memo_commands_skip_llm_fallback_and_capture(self):
        self.plugin._begin_capture = AsyncMock()
        for llm_error in (False, True):
            self.llm_error = llm_error
            for body in ("备忘查 一下", "备忘暂停 是啥", "//备忘查", "/ 备忘查", "备忘清理 随便",
                         "备忘删123", "备忘查？", "备忘查一下"):
                with self.subTest(body=body, llm_error=self.llm_error):
                    message = self.mentioned_message(body)
                    self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
                    self.assertIsNone(await self.plugin.hook_receive(message=message))
            self.assertNotIn("llm.generate", [name for name, args in self.calls])
            self.plugin._begin_capture.assert_not_awaited()
        self.assertFalse(self.plugin._captures)

    async def test_invalid_memo_commands_leave_active_capture_unchanged(self):
        key = await self.begin_capture()
        for body in ("备忘删123", "备忘查？", "备忘查一下"):
            with self.subTest(body=body):
                message = self.mentioned_message(body)
                self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
                self.assertIsNone(await self.plugin.hook_receive(message=message))
                self.assertEqual(self.plugin._captures[key]["text_parts"], ["group note"])
        self.plugin._parse_intent.assert_not_awaited()

    async def test_quoted_invalid_memo_commands_skip_llm_and_active_capture(self):
        messages = [self.mentioned_message(body) for body in ("备忘删123", "备忘查？", "//备忘查")]
        for message in messages:
            message["raw_message"].insert(0, {"type": "reply", "data": {"target_message_content": "请处理报告。"}})
        self.plugin._begin_capture = AsyncMock(wraps=self.plugin._begin_capture)
        for llm_error in (False, True):
            self.llm_error = llm_error
            for message in messages:
                with self.subTest(text=message["processed_plain_text"], llm_error=llm_error):
                    self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
                    self.assertIsNone(await self.plugin.hook_receive(message=message))
        self.assertNotIn("llm.generate", [name for name, args in self.calls])
        self.plugin._begin_capture.assert_not_awaited()
        self.assertFalse(self.plugin._captures)

        key = await self.begin_capture()
        for message in messages:
            with self.subTest(text=message["processed_plain_text"], active_capture=True):
                self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
                self.assertIsNone(await self.plugin.hook_receive(message=message))
                self.assertEqual(self.plugin._captures[key]["text_parts"], ["group note"])

    async def test_quoted_natural_language_preserves_context(self):
        body = "一小时后提醒我处理这个"
        message = self.mentioned_message(body)
        message["raw_message"].insert(0, {"type": "reply", "data": {"target_message_content": "请处理报告。"}})
        expected = "[引用] 请处理报告。" + body
        self.plugin._parse_intent = AsyncMock(return_value=(True, "", None, "auto"))
        self.addAsyncCleanup(self.plugin._clear_captures)
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
        self.assertEqual(await self.plugin.hook_receive(message=message), {"action": "abort"})
        self.assertEqual(self.plugin._parse_intent.await_args.args[0], expected)
        capture = next(iter(self.plugin._captures.values()))
        self.assertEqual(capture["text_parts"], [expected])
        self.assertEqual(await self.plugin.hook_receive(message=message), {"action": "abort"})
        self.assertEqual(capture["text_parts"], [expected, expected])

    async def test_primary_bot_account_follows_platform_after_reload(self):
        account = "12345"
        self.bot_config.update({"bot.platform": "discord", "bot.qq_account": account})
        message = dict(self.mentioned_message("备忘查"), account_id=None, is_at=False, is_mentioned=False)
        message["raw_message"][0]["data"]["target_user_id"] = account
        discord_message = dict(message, platform="discord")
        result = await self.plugin.memo_at_command_rewrite(message=discord_message)
        self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/备忘查")
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
        self.bot_config["bot.platform"] = ""
        await self.plugin.on_config_update("bot", {}, "2")
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=discord_message))
        result = await self.plugin.memo_at_command_rewrite(message=message)
        self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/备忘查")

    async def test_placeholder_bot_accounts_are_ignored(self):
        self.bot_config.update({"bot.qq_account": "0", "bot.platforms": ["discord:0", "discord:", "discord:CaseID"]})
        self.assertEqual(await self.plugin._get_bot_ids_for_platform("qq"), set())
        self.assertEqual(await self.plugin._get_bot_ids_for_platform("discord"), {"CaseID"})

    async def test_bot_config_reload_discards_inflight_read(self):
        started = asyncio.Event()
        resume = asyncio.Event()
        self.bot_config["bot.qq_account"] = "11111"

        async def delayed_get(key, default):
            value = self.bot_config.get(key, default)
            if key == "bot.qq_account":
                started.set()
                await resume.wait()
            return value

        with patch.object(type(self.plugin.ctx.config), "get", side_effect=delayed_get):
            pending = asyncio.create_task(self.plugin._get_bot_ids_for_platform("qq"))
            await asyncio.wait_for(started.wait(), timeout=2)
            self.bot_config["bot.qq_account"] = "22222"
            await self.plugin.on_config_update("bot", {}, "2")
            resume.set()
            self.assertEqual(await pending, set())
        self.assertIsNone(self.plugin._bot_ids_by_platform_cache)
        self.assertEqual(await self.plugin._get_bot_ids_for_platform("qq"), {"22222"})

    async def test_bot_id_fallback_is_platform_scoped_and_invalidated(self):
        qq_id = "12345"
        self.bot_config.update({"bot.qq_account": qq_id, "bot.platforms": ["Discord:99999", "other:CaseID"]})
        self.plugin._parse_intent = AsyncMock(return_value=(False, "", None, ""))
        message = dict(self.mentioned_message("备忘查"), account_id=None, is_at=False, is_mentioned=False)
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
        self.assertIsNone(await self.plugin.hook_receive(message=message))
        message["raw_message"][1]["data"] = "明天提醒我喝水"
        message["processed_plain_text"] = "@群 机器人 明天提醒我喝水"
        self.assertIsNone(await self.plugin.hook_receive(message=message))
        self.plugin._parse_intent.assert_not_awaited()
        message["raw_message"][0]["data"]["target_user_id"] = qq_id
        self.assertIsNone(await self.plugin.hook_receive(message=message))
        self.plugin._parse_intent.assert_awaited_once()
        message["raw_message"][1]["data"] = "备忘查"
        message["processed_plain_text"] = "@群 机器人 备忘查"
        message["message_info"]["user_info"]["user_id"] = "99999"
        self.assertFalse(await self.plugin._is_bot_message(message))
        self.assertTrue(await self.plugin._is_bot_message(dict(message, platform="Discord")))
        result = await self.plugin.memo_at_command_rewrite(message=message)
        self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/备忘查")
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=dict(message, platform="unknown")))
        self.assertEqual(await self.plugin._get_bot_ids_for_platform("other"), {"CaseID"})
        self.assertEqual(await self.plugin._get_bot_ids_for_platform("discord"), {"99999"})
        self.bot_config["bot.qq_account"] = "77777"
        await self.plugin.on_config_update("bot", {}, "2")
        self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
        self.assertEqual(await self.plugin._get_bot_ids_for_platform("qq"), {"77777"})

    async def test_wrapped_components_survive_both_hooks(self):
        self.plugin._bot_ids_cache = {"99999"}
        self.plugin._parse_intent = AsyncMock(return_value=(True, "喝水", None, "auto"))
        self.plugin._begin_capture = AsyncMock()
        for as_object in (False, True):
            for body in ("备忘查", "明天提醒我喝水"):
                with self.subTest(as_object=as_object, body=body):
                    message = dict(self.mentioned_message(body), is_at=False)
                    components = message["raw_message"] + [
                        {"type": "reply", "target_message_id": "quoted"},
                        {"type": "image", "binary_data_base64": "YWJj", "name": "photo"},
                    ]
                    message["raw_message"] = (SimpleNamespace(components=[SimpleNamespace(**part) for part in components])
                                              if as_object else {"components": components})
                    result = await self.plugin.memo_at_command_rewrite(message=message)
                    if body == "备忘查":
                        self.assertIsNone(await self.plugin.hook_receive(**result["modified_kwargs"]))
                        self.plugin._parse_intent.assert_not_awaited()
                    else:
                        self.assertIsNone(result)
                        self.assertEqual(await self.plugin.hook_receive(message=message), {"action": "abort"})
                        self.assertEqual(self.plugin._parse_intent.await_args.args[0], body)
                        capture = self.plugin._begin_capture.await_args.kwargs
                        self.assertEqual(capture["reply_to"], "quoted")
                        self.assertEqual(capture["media"], [{"kind": "image", "data": "YWJj", "name": "photo"}])
                        self.plugin._parse_intent.reset_mock()

    async def test_natural_language_reminders_still_capture(self):
        self.plugin._bot_ids_cache = {"99999"}
        self.plugin._parse_intent = AsyncMock(return_value=(True, "喝水", time.time() + 3600, ""))
        self.plugin._announce_result = AsyncMock()
        bodies = ("一小时后提醒我喝水", "明天提醒我写备忘录", "帮我记个备忘明天交报告", "备忘录帮我记一下一小时后喝水")
        messages = [self.mentioned_message(body) for body in bodies]
        messages.append(self.capture_message(group="", stream="private-a", text=bodies[0]))
        for message in messages:
            self.assertIsNone(await self.plugin.memo_at_command_rewrite(message=message))
            self.assertEqual(await self.plugin.hook_receive(message=message), {"action": "abort"})
        self.assertEqual([task["task_text"] for task in self.plugin._tasks], ["喝水"] * len(messages))

    async def begin_capture(self, **changes):
        values = dict(user_id="10001", group_id="20001", source_stream="group-a", platform="qq",
                      initial_text="group note", media=[], reply_to="", channel_pref="auto",
                      remind_ts=time.time() + 3600, now=datetime.now())
        values.update(changes)
        # Keep the Hook's intent decision controlled, but use actual SDK/media/persistence.
        self.plugin._bot_ids_cache = {"99999"}
        self.plugin._parse_intent = AsyncMock(return_value=(False, "", None, ""))
        self.plugin._announce_result = AsyncMock()
        self.addAsyncCleanup(self.plugin._clear_captures)
        await self.plugin._begin_capture(**values)
        return (values["platform"], values["source_stream"], values["group_id"], values["user_id"])

    async def finish_capture(self, key):
        # Skip the real 60-second delay, retaining the actual finalization and persistence.
        timer = self.plugin._capture_timers[key]
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)
        with patch.object(module.asyncio, "sleep", new=AsyncMock()) as delay:
            await self.plugin._finalize_capture(key)
        delay.assert_awaited_once_with(self.plugin.config.reminder.capture_window_sec)

    def test_capture_key_normalizes_identity(self):
        self.assertEqual(module._capture_key(" QQ ", " Stream-A ", " Group-A ", " QQ:10001 "),
                         ("qq", "Stream-A", "Group-A", "10001"))
        for platform in (None, "", "   "):
            self.assertEqual(module._capture_key(platform, "s", None, 10001), ("qq", "s", "", "10001"))

    async def test_group_capture_does_not_intercept_private_text_image_or_file(self):
        key = await self.begin_capture()
        for text, media in [
            ("private secret", []),
            ("", [{"type": "image", "hash": "private-image"}]),
            ("", [{"type": "file", "data": {"file_ref": "secret-file", "name": "private.txt"}}]),
        ]:
            with self.subTest(text=text, media=media):
                result = await self.plugin.hook_receive(message=self.capture_message(
                    stream="private", group="", text=text, media=media))
                self.assertIsNone(result)
        self.assertEqual(self.plugin._captures[key]["text_parts"], ["group note"])
        self.assertEqual(self.plugin._captures[key]["media"], [])
        self.assertFalse(any(name == "image.get_by_hash" for name, _ in self.calls))
        await self.finish_capture(key)
        task = self.plugin._tasks[0]
        self.assertEqual((task["task_text"], task["source_stream"], task["group_id"], task["media"]),
                         ("group note", "group-a", "20001", []))
        self.plugin._announce_result.assert_awaited_once_with("group-a", "10001", task, "")

    async def test_capture_rejects_other_group_or_stream_independently(self):
        key = await self.begin_capture()
        for stream, group in [("group-b", "20002"), ("group-a", "20002"), ("group-b", "20001")]:
            with self.subTest(stream=stream, group=group):
                self.assertIsNone(await self.plugin.hook_receive(message=self.capture_message(
                    stream=stream, group=group, text="other group secret")))
        await self.finish_capture(key)
        self.assertEqual(self.plugin._tasks[0]["task_text"], "group note")

    async def test_capture_rejects_other_platform_or_user(self):
        key = await self.begin_capture()
        for changes in ({"platform": "qq_official"}, {"user": "10002"}):
            with self.subTest(**changes):
                self.assertIsNone(await self.plugin.hook_receive(message=self.capture_message(
                    text="other identity secret", **changes)))
        await self.finish_capture(key)
        self.assertEqual(self.plugin._tasks[0]["task_text"], "group note")
        self.assertEqual(self.plugin._tasks[0]["source_platform"], "qq")

    async def test_same_session_text_and_image_are_captured_and_persisted(self):
        key = await self.begin_capture()
        png = b"\x89PNG\r\n\x1a\nsame-session"
        self.image_by_hash["abcd"] = base64.b64encode(png).decode("ascii")
        self.assertEqual(await self.plugin.hook_receive(message=self.capture_message(
            platform=" QQ ", stream=" group-a ", group=" 20001 ", user="qq:10001", text="extra details")),
            {"action": "abort"})
        self.assertEqual(await self.plugin.hook_receive(message=self.capture_message(
            media=[{"type": "image", "hash": "abcd", "name": "note.png"}])), {"action": "abort"})
        self.assertEqual(self.plugin._captures[key]["text_parts"], ["group note", "extra details"])
        self.assertEqual(len(self.plugin._captures[key]["media"]), 1)
        await self.finish_capture(key)
        await self.plugin._load_tasks()
        task = self.plugin._tasks[0]
        self.assertEqual(task["task_text"], "group note\nextra details")
        self.assertEqual(Path(task["media"][0]["path"]).read_bytes(), png)
        self.assertFalse(self.plugin._captures)
        self.assertFalse(self.plugin._capture_timers)

    async def test_same_user_group_and_private_capture_complete_independently(self):
        group_key = await self.begin_capture()
        group_timer = self.plugin._capture_timers[group_key]
        # Open the private window through the real Hook creation path.
        self.plugin._parse_intent.return_value = (True, "private note", None, "auto")
        self.assertEqual(await self.plugin.hook_receive(message=self.capture_message(
            stream="private", group="", text="start private note")), {"action": "abort"})
        private_key = ("qq", "private", "", "10001")
        self.assertEqual(set(self.plugin._captures), {group_key, private_key})
        self.assertIs(self.plugin._capture_timers[group_key], group_timer)
        self.assertFalse(group_timer.cancelled())
        for stream, group, text in [("group-a", "20001", "group extra"), ("private", "", "private extra")]:
            self.assertEqual(await self.plugin.hook_receive(message=self.capture_message(
                stream=stream, group=group, text=text)), {"action": "abort"})
        self.plugin._extract_reminder_from_text = AsyncMock(return_value=("private note\nprivate extra", time.time() + 3600))
        await self.finish_capture(private_key)
        self.assertIn(group_key, self.plugin._captures)
        await self.finish_capture(group_key)
        await self.plugin._load_tasks()
        tasks = {task["source_stream"]: task for task in self.plugin._tasks}
        self.assertEqual(tasks["group-a"]["task_text"], "group note\ngroup extra")
        self.assertEqual(tasks["private"]["task_text"], "private note\nprivate extra")
        self.assertEqual(tasks["private"]["group_id"], "")
        self.assertEqual([call.args[0] for call in self.plugin._announce_result.await_args_list], ["private", "group-a"])

    async def test_parallel_platform_captures_do_not_replace_timers(self):
        first = await self.begin_capture()
        timer = self.plugin._capture_timers[first]
        second = await self.begin_capture(platform="qq_official", initial_text="official note")
        self.assertIs(self.plugin._capture_timers[first], timer)
        await self.finish_capture(first)
        self.assertIn(second, self.plugin._captures)
        await self.finish_capture(second)
        self.assertEqual({task["source_platform"]: task["task_text"] for task in self.plugin._tasks},
                         {"qq": "group note", "qq_official": "official note"})

    async def test_capture_checks_each_recorded_identity_field(self):
        key = await self.begin_capture()
        cap = self.plugin._captures[key]
        for field in ("platform", "source_stream", "group_id", "user_id"):
            with self.subTest(field=field):
                original = cap[field]
                cap[field] = "mismatch"
                self.assertIsNone(await self.plugin.hook_receive(message=self.capture_message(text="must pass")))
                cap[field] = original
        self.assertEqual(cap["text_parts"], ["group note"])

    async def test_expired_capture_does_not_intercept_supplement(self):
        key = await self.begin_capture(now=datetime.now() - timedelta(seconds=61))
        self.assertIsNone(await self.plugin.hook_receive(message=self.capture_message(text="too late")))
        await self.finish_capture(key)
        self.assertEqual(self.plugin._tasks[0]["task_text"], "group note")

    async def test_unload_and_config_disable_clear_captures_and_timers(self):
        for action in ("unload", "disable"):
            with self.subTest(action=action):
                await self.begin_capture()
                await self.begin_capture(group_id="", source_stream="private")
                timers = list(self.plugin._capture_timers.values())
                if action == "unload":
                    await self.plugin.on_unload()
                else:
                    self.plugin._apply_in_memory_config("plugin", "enabled", False)
                    await self.plugin.on_config_update("self", {}, "test")
                self.assertEqual(self.plugin._captures, {})
                self.assertEqual(self.plugin._capture_timers, {})
                self.assertTrue(all(timer.done() for timer in timers))
                self.assertEqual(self.plugin._tasks, [])

    async def test_command_disable_clears_captures(self):
        await self.begin_capture()
        self.plugin._is_command_authorized = AsyncMock(return_value=True)
        self.plugin._persist_config_field = AsyncMock(return_value=True)
        result = await self.plugin.cmd_switch(False, stream_id="group-a", message={})
        self.assertTrue(result[0])
        self.assertFalse(self.plugin.config.plugin.enabled)
        self.assertFalse(self.plugin._captures)
        self.assertFalse(self.plugin._capture_timers)

    async def test_restarting_same_session_replaces_only_its_capture(self):
        key = await self.begin_capture()
        old = self.plugin._capture_timers[key]
        other = await self.begin_capture(source_stream="private", group_id="")
        await self.begin_capture(initial_text="replacement")
        await asyncio.gather(old, return_exceptions=True)
        self.assertIn(other, self.plugin._captures)
        await self.finish_capture(key)
        self.assertEqual(self.plugin._tasks[0]["task_text"], "replacement")

    async def test_media_lookup_cannot_append_to_replaced_or_disabled_capture(self):
        for action in ("replace", "disable", "expire"):
            with self.subTest(action=action):
                key = await self.begin_capture()
                cap = self.plugin._captures[key]

                async def collect(_message):
                    if action == "replace":
                        await self.begin_capture(initial_text="replacement")
                    elif action == "disable":
                        self.plugin._apply_in_memory_config("plugin", "enabled", False)
                        await self.plugin.on_config_update("self", {}, "test")
                    else:
                        cap["start_ts"] = time.time() - 61
                    return [{"kind": "image", "data": "late image"}]

                self.plugin._collect_media_with_reply = collect
                self.assertIsNone(await self.plugin.hook_receive(message=self.capture_message(text="late text")))
                self.assertEqual(cap["text_parts"], ["group note"])
                self.assertEqual(cap["media"], [])
                if action == "replace":
                    self.assertEqual(self.plugin._captures[key]["text_parts"], ["replacement"])
                    self.assertEqual(self.plugin._captures[key]["media"], [])
                await self.plugin._clear_captures()
                self.plugin._apply_in_memory_config("plugin", "enabled", True)

    async def test_real_sdk_components_and_defaults(self):
        self.assertEqual(self.plugin.config.reminder.max_tasks_per_user, 20)
        components = {item["name"]: item for item in self.plugin.get_components()}
        declaration = json.loads((ROOT / "webui.json").read_text(encoding="utf-8"))
        page = declaration["pages"][0]
        for binding in [*page["queries"].values(), *page["actions"].values()]:
            component = components[binding["api"]]
            self.assertEqual(component["type"], "API")
            self.assertFalse(component["metadata"]["public"])
        for name in ("reminder_cancel", "reminder_list_mine"):
            self.assertEqual(components[name]["chat_scope"], "all")
            self.assertEqual(components[name]["allowed_session"], [])

    async def test_create_edit_reload_and_delete_preserve_fields(self):
        response = await self.plugin.web_create_task(self.payload())
        task = self.plugin._tasks[0]
        created = task["created_at"]
        media_dir = self.plugin._media_dir(task["id"])
        media_dir.mkdir(parents=True)
        attachment = media_dir / "0.png"
        attachment.write_bytes(b"local image fixture")
        task["media"] = [{"kind": "image", "path": str(attachment)}]
        await self.plugin.web_update_task(response["task_id"], self.payload(task_text="开会", source_platform="qq_official"))
        await self.plugin._load_tasks()
        loaded = self.plugin._tasks[0]
        self.assertEqual(loaded["created_at"], created)
        self.assertEqual(loaded["task_text"], "开会")
        self.assertEqual(loaded["source_platform"], "qq_official")
        self.assertEqual(loaded["media"][0]["path"], str(attachment))
        self.assertTrue(loaded["repeat_daily"])
        await self.plugin.web_delete_task(loaded["id"])
        self.assertFalse(attachment.exists())
        self.assertEqual(json.loads(self.plugin._tasks_path().read_text(encoding="utf-8"))["tasks"], [])

    async def test_old_tasks_reload_without_data_migration(self):
        self.plugin._tasks_path().write_text(json.dumps({"version": 1, "tasks": [
            {"id": "legacy", "status": "sending", "user_id": "10001", "task_text": "旧任务", "remind_at": time.time() + 500},
        ]}), encoding="utf-8")
        await self.plugin._load_tasks()
        rows = (await self.plugin.web_list_tasks())["tasks"]
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["source_platform"], "qq")
        self.assertFalse(rows[0]["repeat_daily"])

    async def test_validation_rejects_bad_time_and_missing_group(self):
        for value in (float("nan"), float("inf"), 10 ** 400, time.time() - 60):
            with self.assertRaises(ValueError):
                await self.plugin.web_create_task(self.payload(remind_at=value))
        with self.assertRaises(ValueError):
            await self.plugin.web_create_task(self.payload(group_id=""))
        self.assertFalse(self.plugin._tasks)

    async def test_create_respects_task_limit(self):
        config = self.plugin.get_default_config()
        config["reminder"]["max_tasks_per_user"] = 1
        self.plugin.set_plugin_config(config)
        await self.plugin.web_create_task(self.payload())
        with self.assertRaises(ValueError):
            await self.plugin.web_create_task(self.payload())
        self.assertEqual(len(self.plugin._tasks), 1)

    async def test_daily_reminder_uses_recorded_platform_and_sdk_receipt(self):
        task = await self.due_task(source_platform="qq_official")
        scheduled = datetime.fromtimestamp(task["remind_at"])
        await self.plugin._fire_reminder(task)
        lookup = next(args for name, args in self.calls if name == "chat.get_stream_by_group_id")
        self.assertEqual(lookup["platform"], "qq_official")
        send = [(name, args) for name, args in self.calls if name.startswith("send.")]
        self.assertEqual([name for name, args in send], ["send.custom", "send.text"])
        self.assertTrue(all(args["return_details"] is True for name, args in send))
        self.assertEqual(task["last_status"], "done")
        self.assertEqual(task["status"], "pending")
        self.assertEqual(datetime.fromtimestamp(task["remind_at"]), scheduled + timedelta(days=1))
        self.assertEqual(len(self.plugin._tasks), 1)

    async def test_direct_post_delivery_errors_warn_without_retry(self):
        task = await self.due_task()
        receipt = {"sent": True, "message_id": "direct-id", "post_delivery_errors": ["store", "callback"]}
        with patch.object(self.plugin.ctx.send, "text", new=AsyncMock(return_value=receipt)) as send:
            with self.assertLogs(self.plugin.ctx.logger, level="WARNING") as logs:
                await self.plugin._tick()
                await self.plugin._tick()
            send.assert_awaited_once()
        self.assertEqual(len(logs.output), 1)
        for detail in ("direct-id", "store", "callback"):
            self.assertIn(detail, logs.output[0])
        self.assertEqual(task["last_status"], "done")
        self.assertGreater(task["remind_at"], time.time())
        module.create_plugin()._require_sent(receipt)

    async def run_delivered_ticks(self, task):
        self.post_delivery_errors = ["store"]
        if tuple(map(int, sdk_version.split(".")[:2])) >= (2, 25):
            with self.assertLogs(self.plugin.ctx.logger, level="WARNING") as logs:
                await self.plugin._tick()
            self.assertTrue(any(record.levelname == "WARNING" and "delivered-id" in record.getMessage()
                                and "store" in record.getMessage() for record in logs.records), logs.output)
        else:
            await self.plugin._tick()
        await self.plugin._tick()
        self.assertFalse(task.get("retry_count"))
        self.assertIsNone(task.get("next_retry_at"))

    async def test_sdk_proxy_post_delivery_errors_keep_daily_success(self):
        task = await self.due_task()
        scheduled = datetime.fromtimestamp(task["remind_at"])
        await self.run_delivered_ticks(task)
        self.assertEqual([name for name, _ in self.calls if name.startswith("send.")], ["send.custom", "send.text"])
        self.assertEqual((task["last_status"], task["status"]), ("done", "pending"))
        self.assertEqual(datetime.fromtimestamp(task["remind_at"]), scheduled + timedelta(days=1))

    async def test_sdk_proxy_post_delivery_errors_finish_once_without_retry(self):
        task = await self.due_task(repeat_daily=False, channel_pref="private")
        await self.run_delivered_ticks(task)
        self.assertEqual([name for name, _ in self.calls if name.startswith("send.")], ["send.text"])
        self.assertEqual(task["status"], "done")

    async def test_failed_receipt_is_not_recorded_as_success(self):
        self.send_success = False
        task = await self.due_task()
        with self.assertLogs(self.plugin.ctx.logger, level="WARNING"):
            await self.plugin._fire_reminder(task)
        self.assertEqual(task["last_status"], "failed")
        self.assertEqual(task["status"], "pending")
        self.assertGreater(task["remind_at"], time.time())

    async def test_missing_session_reschedules_daily_task(self):
        self.stream_missing = True
        task = await self.due_task()
        with self.assertLogs(self.plugin.ctx.logger, level="WARNING"):
            await self.plugin._fire_reminder(task)
        self.assertEqual(task["last_status"], "failed")
        self.assertEqual(task["status"], "pending")
        self.assertFalse(any(name.startswith("send.") for name, args in self.calls))

    async def test_prepare_exception_does_not_leave_sending_task(self):
        task = await self.due_task()
        self.plugin._build_reminder_text = AsyncMock(side_effect=RuntimeError("controlled generation failure"))
        with self.assertLogs(self.plugin.ctx.logger, level="WARNING"):
            await self.plugin._fire_reminder(task)
        self.assertEqual(task["last_status"], "failed")
        self.assertEqual(task["status"], "pending")

    async def test_one_time_reminder_still_cleans_up(self):
        task = await self.due_task(repeat_daily=False)
        await self.plugin._fire_reminder(task)
        self.assertEqual(self.plugin._tasks[0]["status"], "done")

    async def test_cleanup_keeps_overdue_pending_and_sending_tasks(self):
        task = await self.due_task(repeat_daily=False)
        self.plugin._tasks.extend([
            {"id": "sending", "status": "sending", "remind_at": 1},
            {"id": "cancelled", "status": "rejected", "remind_at": 1},
        ])
        self.assertEqual(await self.plugin._cleanup_expired_tasks(), 1)
        self.assertEqual([item["id"] for item in self.plugin._tasks], [task["id"], "sending"])

    async def test_invalid_persisted_time_does_not_block_another_group(self):
        for invalid in ("bad-ts", float("nan"), float("inf"), float("-inf"), None, [], True, 10 ** 400):
            with self.subTest(invalid=invalid):
                self.calls.clear()
                tasks = [
                    {"id": "broken", "status": "pending", "group_id": "20002", "user_id": "10002",
                     "remind_at": invalid, "repeat_daily": True},
                    {"id": "valid", "status": "pending", "group_id": "20001", "user_id": "10001",
                     "remind_at": time.time() - 60, "task_text": "喝水", "channel_pref": "group"},
                ]
                self.plugin._tasks_path().write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
                await self.plugin._load_tasks()
                result = await self.plugin.web_list_tasks()
                json.dumps(result, allow_nan=False)
                self.assertEqual([row["id"] for row in result["tasks"]], ["valid", "broken"])
                self.assertIsNone(result["tasks"][1]["remind_at"])
                with self.assertLogs(self.plugin.ctx.logger, level="WARNING") as logs:
                    await self.plugin._tick()
                    await self.plugin._tick()
                reminder_logs = [line for line in logs.output if "broken" in line]
                self.assertEqual(len(reminder_logs), 1)
                groups = [args["group_id"] for name, args in self.calls if name == "chat.get_stream_by_group_id"]
                self.assertEqual(groups, ["20001"])
                self.assertEqual([name for name, _ in self.calls if name.startswith("send.")], ["send.custom", "send.text"])
                self.assertEqual([(item["id"], item["status"]) for item in self.plugin._tasks], [("broken", "pending"), ("valid", "done")])
                await self.plugin.web_update_task("broken", self.payload())
                self.assertGreater((await self.plugin.web_list_tasks())["tasks"][0]["remind_at"], time.time())

    async def test_invalid_time_is_visible_in_commands_but_not_expired(self):
        message = {"user_id": "10001"}
        task = await self.due_task()
        snapshot = dict(task)
        task["remind_at"] = "bad-ts"
        await self.plugin._fire_reminder(snapshot)
        self.assertEqual(self.calls, [])
        self.assertEqual(task["status"], "pending")
        self.plugin._is_command_authorized = AsyncMock(return_value=True)
        for command in (self.plugin.cmd_list, self.plugin.cmd_admin_all):
            _, text, _ = await command(message=message, stream_id="group-a")
            self.assertIn("时间无效", text)
        result = await self.plugin.tool_list_mine(message=message)
        self.assertEqual(result["tasks"][0]["remind_at"], "时间无效")
        await self.plugin.cmd_admin_clean("expired", message=message, stream_id="group-a")
        self.assertEqual(self.plugin._tasks, [task])

    async def test_cleanup_skips_invalid_time_and_removes_expired_task(self):
        self.plugin._tasks = [{"id": "broken", "status": "done", "remind_at": "bad-ts"},
                              {"id": "expired", "status": "done", "remind_at": 1}]
        self.assertEqual(await self.plugin._cleanup_expired_tasks(), 1)
        self.assertEqual([item["id"] for item in self.plugin._tasks], ["broken"])

    async def test_edit_and_delete_refuse_task_already_sending(self):
        task = await self.due_task()
        task["status"] = "sending"
        with self.assertRaises(ValueError):
            await self.plugin.web_update_task(task["id"], self.payload())
        with self.assertRaises(ValueError):
            await self.plugin.web_delete_task(task["id"])

    async def test_postponed_task_is_not_sent_from_stale_due_snapshot(self):
        task = await self.due_task()
        snapshot = dict(task)
        task["remind_at"] = time.time() + 3600
        await self.plugin._fire_reminder(snapshot)
        self.assertEqual(task["status"], "pending")
        self.assertEqual(self.calls, [])

    async def test_unload_awaits_cancellation_and_restores_pending(self):
        task = await self.due_task()
        entered = asyncio.Event()

        async def slow_generation(_task):
            entered.set()
            await asyncio.Event().wait()

        self.plugin._build_reminder_text = slow_generation
        self.plugin._scheduler_task = asyncio.create_task(self.plugin._fire_reminder(task))
        await asyncio.wait_for(entered.wait(), timeout=2)
        await self.plugin.on_unload()
        self.assertIsNone(self.plugin._scheduler_task)
        self.assertEqual(task["status"], "pending")
        await self.plugin._load_tasks()
        self.assertEqual(self.plugin._tasks[0]["status"], "pending")

    async def test_load_and_unload_real_sdk_lifecycle(self):
        config = self.plugin.get_default_config()
        config["plugin"]["enabled"] = False
        self.plugin.set_plugin_config(config)
        await self.plugin.on_load()
        self.assertTrue((self.root / "media").is_dir())
        await self.plugin.on_unload()
        self.assertTrue(self.plugin._tasks_path().is_file())

    async def test_image_attachment_fetches_via_host_image_capability_when_binary_omitted(self):
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
        encoded = base64.b64encode(png_bytes).decode("ascii")
        self.image_by_hash["deadbeef"] = encoded
        # MaiBot 1.4.10 chat.receive.after_process omits binary_data_base64 and sends only hash.
        message = {
            "stream_id": "stream-1",
            "raw_message": [{"type": "image", "hash": "deadbeef", "name": "note.png"}],
        }
        media = await self.plugin._collect_media_with_reply(message)
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["kind"], "image")
        self.assertEqual(media[0]["data"], encoded)
        saved = await self.plugin._save_media_for_task("task-img", media)
        self.assertEqual(len(saved), 1)
        self.assertEqual(Path(saved[0]["path"]).read_bytes(), png_bytes)
        self.assertIn(("image.get_by_hash", {"hash": "deadbeef"}), self.calls)

    async def test_reply_media_requests_binary_data_and_falls_back_to_image_capability(self):
        png_bytes = b"\x89PNG\r\n\x1a\nquoted-png"
        encoded = base64.b64encode(png_bytes).decode("ascii")
        self.image_by_hash["cafe0001"] = encoded
        self.messages_by_id["msg-42"] = {
            "stream_id": "stream-9",
            "raw_message": [{"type": "image", "hash": "cafe0001"}],
        }
        message = {
            "stream_id": "stream-9",
            "raw_message": [{"type": "reply", "data": {"target_message_id": "msg-42"}}],
        }
        media = await self.plugin._collect_media_with_reply(message)
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["data"], encoded)
        lookup = next(args for name, args in self.calls if name == "message.get_by_id")
        self.assertEqual(lookup["message_id"], "msg-42")
        self.assertEqual(lookup["stream_id"], "stream-9")
        self.assertTrue(lookup["include_binary_data"])
        self.assertIn(("image.get_by_hash", {"hash": "cafe0001"}), self.calls)

    async def test_image_hash_fallback_reads_legacy_images_dir_when_capability_unavailable(self):
        self.image_cap_error = True
        png_bytes = b"\x89PNG\r\n\x1a\nlegacy-disk"
        legacy_dir = self.root / "data" / "plugins" / "github.sora-maru.personal-assistant-webui"
        images_dir = self.root / "data" / "images"
        legacy_dir.mkdir(parents=True)
        images_dir.mkdir(parents=True)
        (images_dir / "abcd1234.png").write_bytes(png_bytes)
        self.plugin._set_context(PluginContext(
            "github.sora-maru.personal-assistant-webui",
            rpc_call=self.plugin.ctx._rpc_call,
            paths=PluginPaths(data_dir=legacy_dir, runtime_dir=self.root / "runtime"),
        ))
        media = await self.plugin._collect_media_segments({
            "raw_message": [{"type": "image", "hash": "abcd1234"}],
        })
        self.assertEqual(len(media), 1)
        self.assertEqual(base64.b64decode(media[0]["data"]), png_bytes)



    async def test_atomic_save_preserves_old_file_on_replace_failure(self):
        await self.plugin.web_create_task(self.payload())
        path = self.root / "tasks.json"
        original = path.read_bytes()
        self.plugin._tasks[0]["task_text"] = "新内容"
        storage = sys.modules[module.__name__ + ".personal_assistant_core.storage"]
        with patch.object(storage.os, "replace", side_effect=OSError("controlled write failure")):
            await self.plugin._save_tasks()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.root.glob("tasks.json.tmp.*")), [])
        await self.plugin._save_tasks()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["tasks"][0]["task_text"], "新内容")

    async def test_corrupt_json_and_structure_are_backed_up(self):
        for content in ('{"tasks":', '{"tasks": {}}', 'null', '{"tasks": [1]}', '{}'):
            with self.subTest(content=content):
                path = self.root / "tasks.json"
                path.write_text(content, encoding="utf-8")
                before = set(self.root.glob("tasks.json.corrupt.*"))
                await self.plugin._load_tasks()
                backups = set(self.root.glob("tasks.json.corrupt.*")) - before
                self.assertEqual(len(backups), 1)
                backup = backups.pop()
                self.assertEqual(backup.parent, self.root)
                self.assertEqual(backup.read_text(encoding="utf-8"), content)
                self.assertEqual(self.plugin._tasks, [])
                await self.plugin._save_tasks()
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["tasks"], [])

    async def test_failed_corrupt_backup_aborts_load_without_losing_original(self):
        path = self.root / "tasks.json"
        path.write_text("broken", encoding="utf-8")
        storage = sys.modules[module.__name__ + ".personal_assistant_core.storage"]
        with patch.object(storage.os, "replace", side_effect=PermissionError("read-only")):
            with self.assertRaises(PermissionError):
                await self.plugin._load_tasks()
        self.assertEqual(path.read_text(encoding="utf-8"), "broken")

    async def test_invalid_weekly_rule_is_retained_without_sending_or_cleanup(self):
        self.plugin._tasks = [{"id": "invalid-weekly", "status": "pending", "repeat_rule": "weekly",
                               "repeat_weekdays": [], "remind_at": 1}]
        await self.plugin._tick()
        self.assertEqual(await self.plugin._cleanup_expired_tasks(), 0)
        self.plugin._tasks[0]["status"] = "done"
        self.assertEqual((await self.plugin.web_cleanup_tasks())["removed"], 0)
        self.assertFalse(any(cap.startswith("send.") for cap, _ in self.calls))

    async def test_paused_survives_reload_tick_and_cleanup(self):
        task = await self.due_task(repeat_rule="weekdays", repeat_daily=False)
        task["status"] = "paused"
        await self.plugin._save_tasks()
        await self.plugin._load_tasks()
        await self.plugin._tick()
        self.assertFalse(any(cap.startswith("send.") for cap, _ in self.calls))
        self.assertEqual(await self.plugin._cleanup_expired_tasks(), 0)
        self.assertEqual(self.plugin._tasks[0]["status"], "paused")

    async def test_recurring_completion_and_failure_keep_media_and_skip_missed_dates(self):
        for rule, days in (("daily", []), ("weekdays", []), ("weekly", [0, 2, 4])):
            for state in ("done", "failed"):
                with self.subTest(rule=rule, state=state):
                    self.plugin._tasks = []
                    task = await self.due_task(repeat_rule=rule, repeat_weekdays=days)
                    task["remind_at"] = (datetime.now() - timedelta(days=60)).replace(hour=9, minute=12, second=34).timestamp()
                    task["media"] = [{"kind": "file", "file_ref": "kept"}]
                    await self.plugin._mark_task(task["id"], state)
                    target = datetime.fromtimestamp(task["remind_at"])
                    self.assertGreater(task["remind_at"], time.time())
                    self.assertEqual((target.hour, target.minute, target.second), (9, 12, 34))
                    self.assertTrue(rule == "daily" or target.weekday() in (days or range(5)))
                    self.assertEqual(task["last_status"], state)
                    self.assertEqual(task["media"][0]["file_ref"], "kept")
                    self.assertEqual(task["status"], "pending")

    async def test_platform_admin_entries_do_not_authorize_other_platform(self):
        self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "admin": {"admin_ids": ["qq:10001", "qq_official:OpenID_1", "20002"]}})
        for platform, user, expected in (("qq", "10001", True), ("qq_official", "10001", False),
                                         ("qq_official", "OpenID_1", True), ("qq_official", "openid_1", False),
                                         ("other", "20002", True), ("qq", "99999", False)):
            with self.subTest(platform=platform, user=user):
                message = self.capture_message(platform=platform, user=user)
                self.assertEqual(await self.plugin._is_command_authorized(message), expected)
        denied = self.capture_message(platform="qq_official", user="10001")
        for command in (self.plugin.cmd_switch, self.plugin.cmd_admin_all, self.plugin.cmd_admin_clean):
            result = await command(message=denied, stream_id="test")
            self.assertFalse(result[0])

    async def test_chat_planner_recurring_fields_and_chinese_fallback(self):
        now = datetime.now()
        for text, response, expected, days in (
            ("每逢周三五提醒喝水", {"task_text": "喝水", "remind_at": "一小时后"}, "weekly", [2, 4]),
            ("工作日喝水", {"task_text": "喝水", "remind_at": "一小时后", "repeat_rule": "daily"}, "weekdays", []),
            ("喝水", {"task_text": "喝水", "remind_at": "一小时后", "repeat_rule": "weekly", "repeat_weekdays": [4, 0, 4]}, "weekly", [0, 4]),
        ):
            self.plugin._llm_generate = AsyncMock(return_value={"success": True, "response": json.dumps(response)})
            extracted = await self.plugin._extract_reminder_from_text(text, now)
            self.assertEqual(extracted.repeat_rule, expected)
            self.assertEqual(extracted.repeat_weekdays, days)
            self.assertIn("repeat_weekdays", self.plugin._llm_generate.call_args.args[0])
            self.plugin._tasks = []
            self.plugin._announce_result = AsyncMock()
            await self.plugin.cmd_create(matched_groups={"text": text}, message=self.capture_message(text=text), stream_id="test")
            self.assertEqual(self.plugin._tasks[0]["repeat_rule"], expected)
            self.assertEqual(self.plugin._tasks[0]["repeat_weekdays"], days)

    async def test_capture_keeps_planner_rule_and_supplement_can_refine_rule(self):
        key = await self.begin_capture(initial_text="喝水", repeat_rule="weekly", repeat_weekdays=[1, 3])
        self.plugin._append_capture_text(key, "每个工作日提醒")
        await self.finish_capture(key)
        self.assertEqual(self.plugin._tasks[0]["repeat_rule"], "weekdays")
        self.assertEqual(self.plugin._tasks[0]["repeat_weekdays"], [])

    async def test_direct_mention_create_preserves_repeat_rules(self):
        future = (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        cases = (
            ("每天早上提醒喝水", {"task_text": "喝水", "remind_at": future}, "daily", [], None, None),
            ("每月15号提醒交费", {"task_text": "交费", "remind_at": future}, "monthly", [], 15, None),
            ("每隔3小时站起来活动", {"task_text": "活动", "remind_at": future}, "interval", [], None, 3.0),
        )
        for text, plan, rule, days, monthday, interval in cases:
            with self.subTest(rule=rule):
                self.plugin._tasks = []
                self.plugin._detect_is_task = AsyncMock(return_value=(True, "auto"))
                self.plugin._llm_generate = AsyncMock(return_value={"success": True, "response": json.dumps(plan)})
                self.plugin._announce_result = AsyncMock()
                msg = {**self.capture_message(text=text), "is_at": True}
                res = await self.plugin.hook_receive(message=msg)
                self.assertEqual(res, {"action": "abort"})
                self.assertEqual(len(self.plugin._tasks), 1)
                task = self.plugin._tasks[0]
                self.assertEqual(task["repeat_rule"], rule)
                self.assertEqual(task["repeat_weekdays"], days)
                self.assertEqual(task["repeat_monthday"], monthday)
                self.assertEqual(task["repeat_interval_hours"], interval)

    async def test_one_time_failure_retries_with_backoff_then_keeps_failed_and_media(self):
        self.plugin.set_plugin_config({
            "plugin": {"config_version": "1.0.0"},
            "reminder": {"max_retry_count": 2, "retry_backoff_sec": 30.0, "finished_retention_hours": 24.0},
        })
        task = await self.due_task(repeat_daily=False)
        media_dir = self.root / "media" / task["id"]
        media_dir.mkdir(parents=True, exist_ok=True)
        img = media_dir / "0.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nretry")
        task["media"] = [{"kind": "image", "path": str(img), "name": "0.png", "mime": "image/png"}]

        # 强制发送失败并包含本机路径，验证脱敏与指数退避
        async def fail_text(*args, **kwargs):
            raise RuntimeError(f"send failed at {img}")

        self.plugin._send_text_split = fail_text
        await self.plugin._fire_reminder(task)
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["retry_count"], 1)
        self.assertGreater(task["next_retry_at"], time.time() + 20)
        self.assertIn("<path>", task["last_error"])
        self.assertTrue(img.is_file())

        # 未到 next_retry_at 时 _tick 不重复触发
        self.calls.clear()
        await self.plugin._tick()
        self.assertFalse(any(cap.startswith("send.") for cap, _ in self.calls))

        # 第 2 次重试失败：backoff 翻倍至 60s
        task["next_retry_at"] = time.time() - 1
        await self.plugin._fire_reminder(task)
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["retry_count"], 2)
        self.assertGreater(task["next_retry_at"], time.time() + 50)

        # 第 3 次达到上限：标记 failed，保留记录和附件
        task["next_retry_at"] = time.time() - 1
        await self.plugin._fire_reminder(task)
        self.assertEqual(task["status"], "failed")
        self.assertIsNone(task["next_retry_at"])
        self.assertTrue(img.is_file())

        # 刚失败不久（< 24h）不会被定时清理误删
        self.assertEqual(await self.plugin._cleanup_expired_tasks(), 0)
        self.assertEqual(len(self.plugin._tasks), 1)

        # 超过保留期后会被自动清理并删附件
        task["last_run_at"] = time.time() - 25 * 3600
        self.assertEqual(await self.plugin._cleanup_expired_tasks(), 1)
        self.assertEqual(self.plugin._tasks, [])
        self.assertFalse(img.exists())

    async def test_private_fallback_appends_notice_in_group_delivery(self):
        task = await self.due_task(repeat_daily=False, channel_pref="private")
        self.plugin._resolve_reminder_stream = AsyncMock(return_value=({"stream_id": "group_stream", "is_group": True}, True))
        self.plugin._build_reminder_text = AsyncMock(return_value="该吃药啦")
        sent_texts = []

        async def record_text(text, stream_id):
            sent_texts.append((text, stream_id))

        self.plugin._send_text_split = record_text
        await self.plugin._fire_reminder(task)
        self.assertEqual(len(sent_texts), 1)
        self.assertIn("私聊暂时不可用", sent_texts[0][0])
        self.assertEqual(sent_texts[0][1], "group_stream")

    async def test_commands_and_tools_platform_isolation_pause_resume_and_safe_clean(self):
        future = time.time() + 7200
        self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "admin": {"admin_ids": ["qq:90001"]}})
        self.plugin._tasks = [
            {
                "id": "aaaaaaaa1111", "user_id": "OpenID_Case", "source_platform": "qq_official",
                "task_text": "官方每日", "remind_at": 100, "status": "pending",
                "repeat_rule": "daily", "repeat_daily": True,
            },
            {
                "id": "bbbbbbbb2222", "user_id": "OpenID_Case", "source_platform": "qq",
                "task_text": "QQ同名任务", "remind_at": future, "status": "pending", "repeat_rule": "once",
            },
            {
                "id": "cccccccc3333", "user_id": "10001", "source_platform": "qq",
                "task_text": "正在发送", "remind_at": 100, "status": "sending", "repeat_rule": "once",
            },
            {
                "id": "dddddddd4444", "user_id": "10001", "source_platform": "qq",
                "task_text": "已终结单次", "remind_at": 100, "status": "done", "repeat_rule": "once",
            },
        ]
        # 平台隔离 + 保护非 QQ 大小写 ID
        official_msg = self.capture_message(platform="qq_official", user="OpenID_Case", group="")
        listed = await self.plugin.tool_list_mine(stream_id="s1", message=official_msg)
        self.assertEqual([t["id"] for t in listed["tasks"]], ["aaaaaaaa"])
        self.assertEqual(listed["tasks"][0]["repeat"], "每日")

        # 聊天暂停与恢复（恢复过期任务自动顺延至未来）
        ok, reply, _ = await self.plugin.cmd_toggle_pause(
            matched_groups={"verb": "暂停", "id": "aaaaaaaa"}, message=official_msg, stream_id="s1"
        )
        self.assertTrue(ok)
        self.assertIn("已暂停", reply)
        self.assertEqual(self.plugin._tasks[0]["status"], "paused")

        # 暂停态在 /备忘查 与 tool_list_mine 中仍可见
        _, list_text, _ = await self.plugin.cmd_list(message=official_msg, stream_id="s1")
        self.assertIn("[已暂停]", list_text)
        self.assertIn("[每日]", list_text)

        # 通过 LLM Tool 恢复过期周期任务，自动顺延到未来
        resumed = await self.plugin.tool_toggle_pause(task_id="aaaaaaaa", action="resume", stream_id="s1", message=official_msg)
        self.assertTrue(resumed["success"])
        self.assertEqual(self.plugin._tasks[0]["status"], "pending")
        self.assertGreater(self.plugin._tasks[0]["remind_at"], time.time())

        # 私聊发 /备忘暂停 时 hook_receive 放行不拦截
        private_cmd = self.capture_message(platform="qq_official", user="OpenID_Case", group="", text="/备忘暂停 aaaaaaaa")
        self.assertIsNone(await self.plugin.hook_receive(message=private_cmd))

        # 管理员 /备忘清理 expired 仅删已终结单次；all 跳过 sending
        admin_msg = self.capture_message(platform="qq", user="90001")
        await self.plugin.cmd_admin_clean(_scope="expired", message=admin_msg, stream_id="s1")
        self.assertEqual({t["id"] for t in self.plugin._tasks}, {"aaaaaaaa1111", "bbbbbbbb2222", "cccccccc3333"})
        await self.plugin.cmd_admin_clean(_scope="all", message=admin_msg, stream_id="s1")
        self.assertEqual([t["id"] for t in self.plugin._tasks], ["cccccccc3333"])

    async def test_scheduler_loop_reloads_poll_interval_dynamically(self):
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)
            if len(slept) == 1:
                self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "reminder": {"poll_interval_sec": 3.5}})
            else:
                raise asyncio.CancelledError

        self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "reminder": {"poll_interval_sec": 0.5, "cleanup_interval_sec": 0.0}})
        self.plugin._tick = AsyncMock()
        scheduler_mod = sys.modules[module.__name__ + ".personal_assistant_core.scheduler"]
        with patch.object(scheduler_mod.asyncio, "sleep", side_effect=fake_sleep):
            await self.plugin._scheduler_loop()
        self.assertEqual(slept, [0.5, 3.5])

    async def test_media_cleanup_never_deletes_outside_task_directory(self):
        outside = self.root / "keep.txt"
        outside.write_text("keep", encoding="utf-8")
        task = {"id": "safe", "media": [{"kind": "image", "path": str(outside)}]}
        self.plugin._delete_task_media(task)
        self.assertTrue(outside.exists())
        with self.assertRaises(ValueError):
            self.plugin._delete_task_media({"id": "../../elsewhere", "media": []})

    async def test_readonly_config_failure_is_reported_and_only_memory_changes(self):
        self.plugin._plugin_dir = str(self.root)
        self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "admin": {"admin_ids": ["qq:10001"]}})
        with patch("builtins.open", side_effect=PermissionError("read-only directory")):
            result = await self.plugin.cmd_switch(state="off", message=self.capture_message(), stream_id="test")
        self.assertTrue(result[0])
        self.assertFalse(self.plugin.config.plugin.enabled)
        self.assertFalse((self.root / "config.toml").exists())
        self.assertIn("仅本次生效", result[1])

    async def test_safe_cleanup_deletes_finished_attachment_but_preserves_recurring(self):
        for task_id, rule in (("finished", "once"), ("recurring", "weekly")):
            media = await self.plugin._save_media_for_task(task_id, [{"kind": "image", "data": base64.b64encode(b"image").decode()}])
            self.plugin._tasks.append({"id": task_id, "status": "done", "repeat_rule": rule,
                                       "repeat_weekdays": [0], "remind_at": 1, "media": media})
        self.assertEqual((await self.plugin.web_cleanup_tasks())["removed"], 1)
        self.assertFalse(self.plugin._media_dir("finished").exists())
        self.assertTrue(self.plugin._media_dir("recurring").exists())

    async def test_paused_tasks_count_towards_create_limit(self):
        self.plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "reminder": {"max_tasks_per_user": 1}})
        await self.plugin.web_create_task(self.payload())
        await self.plugin.web_toggle_pause(self.plugin._tasks[0]["id"])
        with self.assertRaises(ValueError):
            await self.plugin.web_create_task(self.payload())

    async def test_config_switch_persists_only_plugin_directory(self):
        self.plugin._plugin_dir = str(self.root / "installation")
        Path(self.plugin._plugin_dir).mkdir()
        self.assertTrue(await self.plugin._persist_config_field("plugin", "enabled", False))
        self.assertIn("enabled = false", (Path(self.plugin._plugin_dir) / "config.toml").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "config.toml").exists())


if __name__ == "__main__":
    unittest.main()
