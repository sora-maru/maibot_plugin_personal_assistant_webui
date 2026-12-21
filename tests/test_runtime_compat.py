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
from unittest.mock import AsyncMock, patch

from maibot_sdk.context import PluginContext, PluginPaths

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("memo_runtime_test_plugin", ROOT / "plugin.py")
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

        async def rpc(method, plugin_id, payload):
            self.assertEqual(method, "cap.call")
            self.assertEqual(plugin_id, "github.sora-maru.personal-assistant-webui")
            capability, args = payload["capability"], payload["args"]
            self.calls.append((capability, args))
            if capability == "config.get":
                return {"success": True, "value": args.get("default", "")}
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
        return task

    def capture_message(self, *, platform="qq", stream="group-a", group="20001", user="10001", text="", media=None):
        return {
            "platform": platform, "stream_id": stream,
            "message_info": {"user_info": {"user_id": user}, "group_info": {"group_id": group}},
            "raw_message": ([{"type": "text", "data": text}] if text else []) + (media or []),
        }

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

    async def test_sdk_proxy_post_delivery_errors_keep_daily_success(self):
        self.post_delivery_errors = ["store"]
        task = await self.due_task()
        scheduled = datetime.fromtimestamp(task["remind_at"])
        await self.plugin._tick()
        await self.plugin._tick()
        self.assertEqual([name for name, _ in self.calls if name.startswith("send.")], ["send.custom", "send.text"])
        self.assertEqual((task["last_status"], task["status"]), ("done", "pending"))
        self.assertEqual(datetime.fromtimestamp(task["remind_at"]), scheduled + timedelta(days=1))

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
        self.assertEqual(self.plugin._tasks, [])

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
                self.assertEqual(len(logs.output), 1)
                self.assertIn("broken", logs.output[0])
                groups = [args["group_id"] for name, args in self.calls if name == "chat.get_stream_by_group_id"]
                self.assertEqual(groups, ["20001"])
                self.assertEqual([name for name, _ in self.calls if name.startswith("send.")], ["send.custom", "send.text"])
                self.assertEqual([(item["id"], item["status"]) for item in self.plugin._tasks], [("broken", "pending")])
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


if __name__ == "__main__":
    unittest.main()
