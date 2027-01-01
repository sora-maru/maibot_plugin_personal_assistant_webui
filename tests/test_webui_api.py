import asyncio
import importlib.util
import json
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]

def load_plugin_module():
    path = Path(__file__).parents[1] / "plugin.py"
    spec = importlib.util.spec_from_file_location("memo_webui_test_plugin", path, submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


module = load_plugin_module()


def plugin_with(tasks):
    plugin = object.__new__(module.PersonalAssistantPlugin)
    plugin._tasks = tasks
    plugin._tasks_lock = asyncio.Lock()
    plugin.saved = False
    plugin.deleted = []

    async def save():
        plugin.saved = True

    plugin._save_tasks = save
    plugin._delete_task_media = lambda task: plugin.deleted.append(task["id"])
    return plugin


class WebUITests(unittest.TestCase):
    def test_webui_declaration_uses_supported_page_icon(self):
        root = Path(__file__).parents[1]
        manifest = json.loads((root / "_manifest.json").read_text(encoding="utf-8"))
        webui = json.loads((root / "webui.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.7.2")
        self.assertEqual(manifest["plugin_type"], "tool")
        self.assertEqual(manifest["sdk"], {"min_version": "2.23.0", "max_version": "2.99.99"})
        self.assertEqual(manifest["host_application"], {"min_version": "1.4.9", "max_version": "1.5.99"})
        icon = manifest["display"]["icon"]
        self.assertEqual(icon, {"type": "local", "value": "assets/icon.png", "fallback": "calendar-clock"})
        image = (root / icon["value"]).read_bytes()
        self.assertLessEqual(len(image), 512 * 1024)
        self.assertEqual(image[:16], b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        self.assertEqual(int.from_bytes(image[16:20], "big"), 512)
        self.assertEqual(int.from_bytes(image[20:24], "big"), 512)
        self.assertTrue(image.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"))
        self.assertIn("image.get_by_hash", manifest["capabilities"])
        self.assertIn(webui["pages"][0]["icon"], {"puzzle", "chart", "settings", "database", "list"})
        self.assertEqual({"list", "export", "media"} & set(webui["pages"][0]["queries"]), {"list", "export", "media"})
        self.assertEqual({"create", "update", "delete", "retry", "import"} & set(webui["pages"][0]["actions"]),
                         {"create", "update", "delete", "retry", "import"})

    def test_webui_has_no_external_frames_or_links(self):
        html = (Path(__file__).parents[1] / "webui/index.html").read_text(encoding="utf-8")
        self.assertNotRegex(html, r"(?i)<\s*iframe\b")
        self.assertNotRegex(html, r"""(?i)\b(?:href|src|action)\s*=\s*['"]?\s*(?://|https?:|javascript:|ftp:)""")

    def test_list_filters_and_only_returns_safe_fields(self):
        plugin = plugin_with([
            {"id": "a", "task_text": "Drink water", "user_id": "100", "status": "pending", "remind_at": 20, "secret": "hidden"},
            {"id": "b", "task_text": "Call home", "user_id": "200", "status": "done", "remind_at": 10},
        ])
        result = asyncio.run(plugin.web_list_tasks("water", "pending"))
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["tasks"][0]["id"], "a")
        self.assertNotIn("secret", result["tasks"][0])

    def test_cancel_removes_pending_task_and_persists(self):
        plugin = plugin_with([{"id": "a", "status": "pending"}, {"id": "b", "status": "done"}])
        result = asyncio.run(plugin.web_cancel_task("a"))
        self.assertEqual(result, {"success": True})
        self.assertEqual([task["id"] for task in plugin._tasks], ["b"])
        self.assertEqual(plugin.deleted, ["a"])
        self.assertTrue(plugin.saved)

    def test_cancel_cannot_remove_sending_task(self):
        plugin = plugin_with([{"id": "a", "status": "sending"}])
        with self.assertRaises(ValueError):
            asyncio.run(plugin.web_cancel_task("a"))
        self.assertEqual(len(plugin._tasks), 1)
        self.assertFalse(plugin.saved)

    def test_daily_filter_and_repeat_field(self):
        plugin = plugin_with([
            {"id": "daily", "task_text": "Water", "user_id": "100", "status": "pending", "remind_at": 30, "repeat_daily": True},
            {"id": "once", "task_text": "Walk", "user_id": "100", "status": "pending", "remind_at": 40},
        ])
        result = asyncio.run(plugin.web_list_tasks("", "pending", "daily"))
        self.assertEqual([item["id"] for item in result["tasks"]], ["daily"])
        self.assertTrue(result["tasks"][0]["repeat_daily"])

    def test_daily_completion_moves_task_to_next_day(self):
        plugin = plugin_with([{"id": "daily", "status": "sending", "repeat_daily": True, "remind_at": 1}])
        removed = asyncio.run(plugin._mark_task("daily", "done"))
        self.assertFalse(removed)
        self.assertEqual(plugin._tasks[0]["status"], "pending")
        self.assertGreater(plugin._tasks[0]["remind_at"], 86400)
        self.assertTrue(plugin.saved)



    def test_repeat_normalization_and_labels(self):
        self.assertEqual(module.normalize_repeat_rule(None, True), "daily")
        self.assertEqual(module.normalize_repeat_rule(None, False), "once")
        self.assertEqual(module.normalize_repeat_weekdays([4, 0, 4, 2]), [0, 2, 4])
        self.assertEqual(module.format_repeat_label("weekly", [0, 2, 4]), "每周一、三、五")
        for value in ([-1], [7], [True], ["1"], "1", {}):
            with self.assertRaises(ValueError):
                module.normalize_repeat_weekdays(value)
        for text, expected in (("每天喝水", ("daily", [])), ("每日提醒", ("daily", [])),
                               ("每个工作日", ("weekdays", [])), ("每周一", ("weekly", [0])),
                               ("每逢周三五", ("weekly", [2, 4])), ("每星期日", ("weekly", [6])),
                               ("每周一、三、五", ("weekly", [0, 2, 4])), ("今天喝水", ("once", []))):
            self.assertEqual(module.detect_repeat_from_text(text), expected)

    def test_next_dates_keep_wall_clock_and_skip_missed_periods(self):
        from datetime import datetime
        base = datetime(2026, 12, 18, 9, 12, 34).timestamp()
        now = datetime(2026, 12, 18, 10).timestamp()
        for rule, days, expected in (("daily", [], (19, 9)), ("weekdays", [], (21, 9)),
                                     ("weekly", [0, 2], (21, 9))):
            target = datetime.fromtimestamp(module.compute_next_remind_at(base, rule, days, now))
            self.assertEqual((target.day, target.hour), expected)
            self.assertEqual((target.minute, target.second), (12, 34))
        future = module.compute_next_remind_at(base, "weekly", [2], datetime(2026, 12, 23, 8).timestamp())
        self.assertEqual(datetime.fromtimestamp(future), datetime(2026, 12, 23, 9, 12, 34))
        with self.assertRaises(ValueError):
            module.compute_next_remind_at(None, "daily")
        with self.assertRaises(ValueError):
            module.compute_next_remind_at(base, "weekly", [])

    def test_recurring_filters_and_paused_status(self):
        plugin = plugin_with([{"id": rule, "status": "paused", "repeat_rule": rule,
                               "repeat_weekdays": [0, 2] if rule == "weekly" else [], "remind_at": 1}
                              for rule in ("once", "daily", "weekdays", "weekly")])
        for selected, expected in (("all", 4), ("recurring", 3), ("once", 1), ("daily", 1), ("weekdays", 1), ("weekly", 1)):
            rows = asyncio.run(plugin.web_list_tasks(status="paused", repeat=selected))
            self.assertEqual(rows["total"], expected)
            for task in rows["tasks"]:
                self.assertEqual(task["repeat_daily"], task["repeat_rule"] == "daily")
                self.assertIn("repeat_label", task)

    def test_legacy_payload_mapping_and_weekly_validation(self):
        import time
        values = {"task_text": "喝水", "user_id": "u", "remind_at": time.time() + 3600, "repeat_daily": True}
        self.assertEqual(module.PersonalAssistantPlugin._web_task_values(json.dumps(values))["repeat_rule"], "daily")
        values.update(repeat_rule="weekly", repeat_weekdays=[4, 0, 4])
        result = module.PersonalAssistantPlugin._web_task_values(json.dumps(values))
        self.assertEqual(result["repeat_weekdays"], [0, 4])
        self.assertFalse(result["repeat_daily"])
        values["repeat_weekdays"] = []
        with self.assertRaises(ValueError):
            module.PersonalAssistantPlugin._web_task_values(json.dumps(values))
        values.pop("repeat_rule")
        values["repeat_daily"] = "true"
        with self.assertRaises(ValueError):
            module.PersonalAssistantPlugin._web_task_values(json.dumps(values))

    def test_update_time_limit_and_paused_editability(self):
        import time
        plugin = module.create_plugin()
        plugin.set_plugin_config({})
        plugin._tasks = [{"id": "a", "status": "paused", "user_id": "u", "task_text": "a", "remind_at": None,
                          "repeat_rule": "daily"}]
        async def save():
            pass
        plugin._save_tasks = save
        self.assertIsNotNone(asyncio.run(plugin.web_update_task("a", json.dumps({"remind_at": time.time() + 25 * 3600}))))
        self.assertGreater(plugin._tasks[0]["remind_at"], time.time())
        asyncio.run(plugin.web_update_task("a", json.dumps({"remind_at": time.time() + 3600})))
        self.assertEqual(plugin._tasks[0]["status"], "paused")
        for status in ("sending", "done", "rejected"):
            plugin._tasks[0]["status"] = status
            with self.assertRaises(ValueError):
                asyncio.run(plugin.web_update_task("a", "{}"))

    def test_toggle_pause_and_resume_expired_without_immediate_delivery(self):
        import time
        plugin = plugin_with([{"id": "a", "status": "pending", "repeat_rule": "weekly", "repeat_weekdays": [0, 4], "remind_at": 1}])
        self.assertEqual(asyncio.run(plugin.web_toggle_pause("a"))["status"], "paused")
        self.assertEqual(asyncio.run(plugin.web_toggle_pause("a"))["status"], "pending")
        self.assertGreater(plugin._tasks[0]["remind_at"], time.time())
        future = plugin._tasks[0]["remind_at"]
        asyncio.run(plugin.web_toggle_pause("a"))
        asyncio.run(plugin.web_toggle_pause("a"))
        self.assertEqual(plugin._tasks[0]["remind_at"], future)
        for changes in ({"status": "sending"}, {"status": "done"}, {"status": "pending", "repeat_rule": "once"},
                        {"status": "paused", "repeat_rule": "daily", "remind_at": None}):
            plugin._tasks[0].update(changes)
            with self.assertRaises(ValueError):
                asyncio.run(plugin.web_toggle_pause("a"))
        with self.assertRaises(ValueError):
            asyncio.run(plugin.web_toggle_pause("missing"))

    def test_cleanup_scope_never_removes_live_or_recurring_tasks(self):
        import time
        tasks = [{"id": status, "status": status, "remind_at": 1} for status in ("pending", "sending", "paused", "done", "failed", "rejected")]
        tasks += [{"id": rule, "status": "done", "repeat_rule": rule, "repeat_weekdays": [0], "remind_at": 1}
                  for rule in ("daily", "weekdays", "weekly")]
        tasks += [{"id": "future", "status": "done", "remind_at": time.time() + 3600}, {"id": "invalid", "status": "failed", "remind_at": None}]
        plugin = plugin_with(tasks)
        self.assertEqual(asyncio.run(plugin.web_cleanup_tasks("expired")), {"success": True, "removed": 3})
        self.assertEqual(set(plugin.deleted), {"done", "failed", "rejected"})
        self.assertEqual(asyncio.run(plugin.web_cleanup_tasks()), {"success": True, "removed": 2})
        self.assertEqual({task["id"] for task in plugin._tasks}, {"pending", "sending", "paused", "daily", "weekdays", "weekly"})
        with self.assertRaises(ValueError):
            asyncio.run(plugin.web_cleanup_tasks("all"))

    def test_internal_modules_are_scoped_under_plugin_package(self):
        expected = {
            "config", "message_utils", "splitter", "storage", "time_parser",
            "web_api", "scheduler", "capture", "commands",
        }
        prefix = module.__name__ + ".personal_assistant_core."
        for name in expected:
            self.assertIn(prefix + name, sys.modules)

    def test_monthly_and_interval_rules_and_labels(self):
        from datetime import datetime
        self.assertEqual(module.format_repeat_label("monthly", monthday=15), "每月 15 日")
        self.assertEqual(module.format_repeat_label("monthly", monthday=31), "每月月底")
        self.assertEqual(module.format_repeat_label("interval", interval_hours=2.5), "每隔 2.5 小时")
        self.assertEqual(module.format_repeat_label("interval", interval_hours=48), "每 2 天")
        for value in (0, 32, True, "abc", 1.5):
            with self.assertRaises(ValueError):
                module.normalize_monthday(value)
        for value in (0, 0.2, 9000, True, None, "bad"):
            with self.assertRaises(ValueError):
                module.normalize_interval_hours(value)

        # 1月31日 -> 2月28日（平年） -> 3月31日（不漂移）
        jan31 = datetime(2026, 1, 31, 9, 0, 0).timestamp()
        feb = module.compute_next_remind_at(jan31, "monthly", now=jan31, repeat_monthday=31)
        self.assertEqual(datetime.fromtimestamp(feb), datetime(2026, 2, 28, 9, 0, 0))
        mar = module.compute_next_remind_at(feb, "monthly", now=feb, repeat_monthday=31)
        self.assertEqual(datetime.fromtimestamp(mar), datetime(2026, 3, 31, 9, 0, 0))
        # 闰年 2 月 29 日对齐
        jan31_leap = datetime(2028, 1, 31, 8, 30, 0).timestamp()
        feb_leap = module.compute_next_remind_at(jan31_leap, "monthly", now=jan31_leap, repeat_monthday=31)
        self.assertEqual(datetime.fromtimestamp(feb_leap), datetime(2028, 2, 29, 8, 30, 0))

        # 固定间隔步进跳过停机多期
        start = datetime(2026, 12, 1, 10, 0, 0).timestamp()
        now = datetime(2026, 12, 1, 17, 10, 0).timestamp()
        nxt = module.compute_next_remind_at(start, "interval", now=now, repeat_interval_hours=3)
        self.assertEqual(datetime.fromtimestamp(nxt), datetime(2026, 12, 1, 19, 0, 0))

        # 自然语言提取 monthly 与 interval（太短的分钟间隔不误判）
        m_res = module.detect_repeat_from_text("每月15号上午9点还信用卡")
        self.assertEqual(module.extract_repeat_parts(m_res), ("monthly", [], 15, None))
        end_res = module.detect_repeat_from_text("每月月底交房租")
        self.assertEqual(module.extract_repeat_parts(end_res), ("monthly", [], 31, None))
        i_res = module.detect_repeat_from_text("每隔2天浇一次花")
        self.assertEqual(module.extract_repeat_parts(i_res), ("interval", [], None, 48.0))
        short_res = module.detect_repeat_from_text("每隔10分钟看一眼")
        self.assertEqual(module.extract_repeat_parts(short_res)[0], "once")

    def test_failed_task_edit_retry_and_pause_resume_monthly_interval(self):
        import time
        plugin = module.create_plugin()
        plugin.set_plugin_config({})
        plugin._tasks = [
            {
                "id": "f1", "status": "failed", "user_id": "100", "group_id": "200",
                "source_platform": "qq", "source_stream": "old_stream", "task_text": "旧任务",
                "remind_at": 100, "retry_count": 2, "next_retry_at": 200, "last_error": "timeout",
                "repeat_rule": "once",
            },
            {
                "id": "m1", "status": "paused", "user_id": "100", "task_text": "月度",
                "remind_at": 100, "repeat_rule": "monthly", "repeat_monthday": 31,
            },
            {
                "id": "i1", "status": "paused", "user_id": "100", "task_text": "间隔",
                "remind_at": 100, "repeat_rule": "interval", "repeat_interval_hours": 4,
            },
            {
                "id": "i_bad", "status": "paused", "user_id": "100", "task_text": "坏间隔",
                "remind_at": 100, "repeat_rule": "interval", "repeat_interval_hours": None,
            },
        ]
        async def save():
            pass
        plugin._save_tasks = save

        # 重试失败任务
        self.assertEqual(asyncio.run(plugin.web_retry_task("f1")), {"success": True})
        self.assertEqual(plugin._tasks[0]["status"], "pending")
        self.assertEqual(plugin._tasks[0]["retry_count"], 0)
        self.assertEqual(plugin._tasks[0]["last_error"], "")
        with self.assertRaises(ValueError):
            asyncio.run(plugin.web_retry_task("f1"))

        # 恢复 failed 后再通过编辑恢复并清空陈旧 source_stream
        plugin._tasks[0].update(status="failed", retry_count=2, last_error="err", source_stream="stale")
        asyncio.run(plugin.web_update_task("f1", json.dumps({
            "user_id": "101", "remind_at": time.time() + 7200,
        })))
        self.assertEqual(plugin._tasks[0]["status"], "pending")
        self.assertEqual(plugin._tasks[0]["source_stream"], "")
        self.assertEqual(plugin._tasks[0]["retry_count"], 0)

        # 恢复过期 monthly 与 interval 正常顺延；坏 interval 拒绝
        self.assertEqual(asyncio.run(plugin.web_toggle_pause("m1"))["status"], "pending")
        self.assertGreater(plugin._tasks[1]["remind_at"], time.time())
        self.assertEqual(asyncio.run(plugin.web_toggle_pause("i1"))["status"], "pending")
        self.assertGreater(plugin._tasks[2]["remind_at"], time.time())
        with self.assertRaises(ValueError):
            asyncio.run(plugin.web_toggle_pause("i_bad"))

    def test_export_import_sanitizes_media_and_enforces_limits(self):
        import time
        plugin = module.create_plugin()
        plugin.set_plugin_config({"plugin": {"config_version": "1.0.0"}, "reminder": {"max_tasks_per_user": 2}})
        future = time.time() + 7200
        plugin._tasks = [{
            "id": "dup-id", "task_text": "已有任务", "user_id": "100", "group_id": "",
            "source_platform": "qq", "source_stream": "secret_stream", "remind_at": future,
            "channel_pref": "auto", "repeat_rule": "monthly", "repeat_monthday": 20,
            "status": "pending", "media": [{"kind": "image", "path": "/etc/passwd"}],
        }]
        async def save():
            pass
        plugin._save_tasks = save

        exported = asyncio.run(plugin.web_export_tasks())
        self.assertEqual(len(exported["tasks"]), 1)
        self.assertNotIn("media", exported["tasks"][0])
        self.assertNotIn("source_stream", exported["tasks"][0])

        payload = json.dumps([
            {
                "id": "dup-id", "task_text": "导入月度", "user_id": "100", "source_platform": "qq",
                "remind_at": future + 3600, "repeat_rule": "monthly", "repeat_monthday": 15,
                "media": [{"kind": "image", "path": "C:\\Windows\\win.ini"}],
                "source_stream": "forged",
            },
            {"id": "over-limit", "task_text": "超上限", "user_id": "100", "remind_at": future + 3600},
            {"id": "invalid-row", "task_text": "", "user_id": "100", "remind_at": 1},
        ])
        res = asyncio.run(plugin.web_import_tasks(payload))
        self.assertEqual(res, {"success": True, "imported": 1, "skipped": 2})
        self.assertEqual(len(plugin._tasks), 2)
        imported = plugin._tasks[1]
        self.assertNotEqual(imported["id"], "dup-id")
        self.assertEqual(imported["media"], [])
        self.assertEqual(imported["source_stream"], "")
        self.assertEqual(imported["repeat_monthday"], 15)

    def test_web_media_enforces_boundary_and_returns_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "secret.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\noutside")
            task_dir = root / "media" / "t1"
            task_dir.mkdir(parents=True)
            inside = task_dir / "0.png"
            inside.write_bytes(b"\x89PNG\r\n\x1a\ninside")

            plugin = plugin_with([{
                "id": "t1", "status": "pending",
                "media": [
                    {"kind": "image", "path": str(inside), "name": "ok.png", "mime": "image/png"},
                    {"kind": "image", "path": str(outside), "name": "escape.png", "mime": "image/png"},
                    {"kind": "image", "path": "", "name": "empty.png"},
                    {"kind": "file", "file_ref": "ref1", "name": "doc.pdf", "mime": "application/pdf"},
                ],
            }])
            plugin._data_dir = lambda: root
            res = asyncio.run(plugin.web_media("t1"))
            self.assertTrue(res["success"])
            self.assertEqual([item["name"] for item in res["media"]], ["ok.png", "doc.pdf"])
            self.assertEqual(res["media"][0]["kind"], "image")
            self.assertEqual(res["media"][1]["kind"], "file")
        self.assertIn(module.__name__ + ".personal_assistant_core.storage", sys.modules)
        self.assertEqual(module.MemoConfig.__module__, module.__name__ + ".personal_assistant_core.config")
        self.assertEqual(len(json.loads((Path(__file__).parents[1] / "_manifest.json").read_text(encoding="utf-8"))["capabilities"]), 9)


if __name__ == "__main__":
    unittest.main()
