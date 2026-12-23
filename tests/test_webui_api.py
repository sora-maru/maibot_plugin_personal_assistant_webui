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
        self.assertEqual(manifest["version"], "1.6.0")
        self.assertEqual(manifest["host_application"], {"min_version": "1.4.9", "max_version": "1.5.99"})
        self.assertIn(manifest["display"]["icon"]["type"], {"lucide", "emoji", "local"})
        self.assertIn("image.get_by_hash", manifest["capabilities"])
        self.assertIn(webui["pages"][0]["icon"], {"puzzle", "chart", "settings", "database", "list"})
        self.assertEqual({"create", "update", "delete"} & set(webui["pages"][0]["actions"]), {"create", "update", "delete"})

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
        with self.assertRaises(ValueError):
            module.normalize_repeat_rule("monthly")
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
        with self.assertRaises(ValueError):
            asyncio.run(plugin.web_update_task("a", json.dumps({"remind_at": time.time() + 25 * 3600})))
        self.assertIsNone(plugin._tasks[0]["remind_at"])
        asyncio.run(plugin.web_update_task("a", json.dumps({"remind_at": time.time() + 3600})))
        self.assertEqual(plugin._tasks[0]["status"], "paused")
        for status in ("sending", "done", "failed", "rejected"):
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
        self.assertIn(module.__name__ + ".personal_assistant_core.storage", sys.modules)
        self.assertEqual(module.MemoConfig.__module__, module.__name__ + ".personal_assistant_core.config")
        self.assertEqual(len(json.loads((Path(__file__).parents[1] / "_manifest.json").read_text(encoding="utf-8"))["capabilities"]), 9)


if __name__ == "__main__":
    unittest.main()
