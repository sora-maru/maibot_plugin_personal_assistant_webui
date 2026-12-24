from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from .config import _STATUS_DONE, _STATUS_FAILED, _STATUS_PENDING, _STATUS_REJECTED
from .message_utils import normalize_platform, normalize_user_id_for_platform
from .time_parser import (
    _reminder_deadline,
    _safe_remind_at,
    compute_next_remind_at,
    normalize_interval_hours,
    normalize_monthday,
    normalize_repeat_rule,
    normalize_repeat_weekdays,
    repeat_fields,
)


class WebApiMixin:
    """WebUI 私有查询与操作接口实现。"""

    def _reminder_config_value(self, field: str, default: Any) -> Any:
        try:
            reminder = self.config.reminder
        except Exception:
            return default
        return getattr(reminder, field, default)

    @staticmethod
    def _web_task_values(payload: str, *, current: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            values = json.loads(payload or "{}")
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("任务内容格式无效") from exc
        if not isinstance(values, dict):
            raise ValueError("任务内容必须是对象")
        text = str(values.get("task_text", current.get("task_text", "") if current else "")).strip()
        user_id = str(values.get("user_id", current.get("user_id", "") if current else "")).strip()
        group_id = str(values.get("group_id", current.get("group_id", "") if current else "")).strip()
        platform = str(values.get("source_platform", current.get("source_platform", "qq") if current else "qq")).strip()
        channel = str(values.get("channel_pref", current.get("channel_pref", "auto") if current else "auto")).strip()
        repeat_daily = values.get("repeat_daily", current.get("repeat_daily", False) if current else False)
        if not text or len(text) > 500:
            raise ValueError("提醒内容不能为空，且不能超过 500 个字符")
        if not user_id or len(user_id) > 80:
            raise ValueError("请填写有效的用户 QQ 号")
        if len(group_id) > 80:
            raise ValueError("群号不能超过 80 个字符")
        if channel not in {"auto", "private", "group"}:
            raise ValueError("提醒渠道无效")
        if not platform or len(platform) > 80 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", platform):
            raise ValueError("请填写有效的平台标识")
        if channel == "group" and not group_id:
            raise ValueError("群聊提醒需要填写群号或平台群组 ID")
        if not isinstance(repeat_daily, bool):
            raise ValueError("每日重复选项无效")
        rule_value = (
            values.get("repeat_rule")
            if "repeat_rule" in values or "repeat_daily" in values
            else (current or {}).get("repeat_rule")
        )
        rule = normalize_repeat_rule(rule_value, repeat_daily)
        days = normalize_repeat_weekdays(values.get("repeat_weekdays", (current or {}).get("repeat_weekdays"))) if rule == "weekly" else []
        if rule == "weekly" and not days:
            raise ValueError("请选择每周重复日期")
        remind_at = _safe_remind_at(values.get("remind_at", current.get("remind_at") if current else None))
        if remind_at is None:
            raise ValueError("提醒时间无效")
        if remind_at <= time.time():
            raise ValueError("提醒时间必须晚于当前时间")
        monthday = (
            normalize_monthday(values.get("repeat_monthday", (current or {}).get("repeat_monthday")), remind_at)
            if rule == "monthly"
            else None
        )
        interval_hours = (
            normalize_interval_hours(values.get("repeat_interval_hours", (current or {}).get("repeat_interval_hours")))
            if rule == "interval"
            else None
        )
        return {
            "task_text": text,
            "user_id": user_id,
            "group_id": group_id,
            "source_platform": platform,
            "channel_pref": channel,
            **repeat_fields({
                "repeat_rule": rule,
                "repeat_weekdays": days,
                "repeat_monthday": monthday,
                "repeat_interval_hours": interval_hours,
                "remind_at": remind_at,
            }),
            "remind_at": remind_at,
        }

    async def _impl_web_list_tasks(self, query: str = "", status: str = "pending", repeat: str = "all") -> dict[str, Any]:
        allowed = {"pending", "paused", "done", "rejected", "failed"}
        needle = str(query or "").strip().casefold()[:120]
        selected_status = str(status or "pending").strip().lower()
        if selected_status not in allowed and selected_status != "all":
            selected_status = "pending"
        selected_repeat = str(repeat or "all").strip().lower()
        if selected_repeat not in {"all", "daily", "once", "recurring", "weekdays", "weekly", "monthly", "interval"}:
            selected_repeat = "all"
        async with self._tasks_lock:
            tasks = [dict(item) for item in self._tasks if isinstance(item, dict)]
        max_retry = int(self._reminder_config_value("max_retry_count", 2))
        rows = []
        for item in tasks:
            state = str(item.get("status") or "pending")
            if selected_status != "all" and state != selected_status and not (selected_status == "pending" and state == "sending"):
                continue
            recurrence = repeat_fields(item)
            if selected_repeat == "recurring" and recurrence["repeat_rule"] == "once":
                continue
            if selected_repeat not in {"all", "recurring"} and selected_repeat != recurrence["repeat_rule"]:
                continue
            if needle and needle not in (str(item.get("task_text") or "") + " " + str(item.get("user_id") or "")).casefold():
                continue
            rows.append({
                "id": str(item.get("id") or ""),
                "task": str(item.get("task_text") or "")[:500],
                "user_id": str(item.get("user_id") or "")[:80],
                "group_id": str(item.get("group_id") or "")[:80],
                "source_platform": str(item.get("source_platform") or "qq"),
                "created_at": float(item.get("created_at") or 0),
                "remind_at": _safe_remind_at(item.get("remind_at")),
                "status": state,
                "channel": str(item.get("channel_pref") or "auto"),
                **recurrence,
                "last_status": str(item.get("last_status") or ""),
                "last_error": str(item.get("last_error") or "")[:200],
                "retry_count": int(item.get("retry_count") or 0),
                "max_retry_count": max_retry,
                "media_count": len(item.get("media") or []),
            })
        rows.sort(key=lambda row: (row["remind_at"] is None, row["remind_at"]))
        return {"tasks": rows[:500], "total": len(rows), "truncated": len(rows) > 500}

    def _web_max_delay_hours(self) -> float:
        return max(24.0, float(self._reminder_config_value("web_max_delay_days", 365.0)) * 24.0)

    async def _impl_web_create_task(self, payload: str) -> dict[str, Any]:
        values = self._web_task_values(payload)
        max_hours = self._web_max_delay_hours()
        if values["remind_at"] > time.time() + max_hours * 3600:
            raise ValueError(f"提醒时间不能晚于 {max_hours:g} 小时")
        max_tasks = int(self._reminder_config_value("max_tasks_per_user", 20))
        plat = normalize_platform(values["source_platform"])
        uid = normalize_user_id_for_platform(values["user_id"], plat)
        async with self._tasks_lock:
            mine = [
                item for item in self._tasks
                if normalize_platform(item.get("source_platform")) == plat
                and normalize_user_id_for_platform(item.get("user_id"), plat) == uid
                and item.get("status") in {_STATUS_PENDING, "sending", "paused", _STATUS_FAILED}
            ]
            if len(mine) >= max_tasks:
                raise ValueError("该用户的待办任务已达到数量上限")
            task = {
                "id": uuid.uuid4().hex,
                **values,
                "source_stream": "",
                "created_at": time.time(),
                "status": _STATUS_PENDING,
                "media": [],
                "reply_to": "",
            }
            self._tasks.append(task)
            await self._save_tasks()
        return {"success": True, "task_id": task["id"]}

    async def _impl_web_update_task(self, task_id: str, payload: str) -> dict[str, Any]:
        async with self._tasks_lock:
            task = next((item for item in self._tasks if str(item.get("id") or "") == task_id), None)
            if task is None or task.get("status") not in {_STATUS_PENDING, "paused", _STATUS_FAILED}:
                raise ValueError("任务不存在或已进入发送流程")
            values = self._web_task_values(payload, current=task)
            max_hours = self._web_max_delay_hours()
            if values["remind_at"] > time.time() + max_hours * 3600:
                raise ValueError(f"提醒时间不能晚于 {max_hours:g} 小时")
            old_identity = (task.get("user_id"), task.get("group_id"), task.get("source_platform"))
            old_status = task.get("status")
            old_remind_at = task.get("remind_at")
            task.update(values)
            if old_identity != (task.get("user_id"), task.get("group_id"), task.get("source_platform")):
                task["source_stream"] = ""
            if old_status == _STATUS_FAILED:
                task.update(status=_STATUS_PENDING, retry_count=0, next_retry_at=None, last_error="")
            elif old_remind_at != task.get("remind_at"):
                task.update(retry_count=0, next_retry_at=None, last_error="")
            await self._save_tasks()
        return {"success": True}

    async def _impl_web_toggle_pause(self, task_id: str) -> dict[str, Any]:
        async with self._tasks_lock:
            task = next((item for item in self._tasks if item.get("id") == task_id), None)
            if task is None or task.get("status") not in {_STATUS_PENDING, "paused"}:
                raise ValueError("任务不存在或状态不允许暂停恢复")
            recurrence = repeat_fields(task)
            if recurrence["repeat_rule"] == "once":
                raise ValueError("只有周期任务可以暂停或恢复")
            state = "paused" if task["status"] == _STATUS_PENDING else _STATUS_PENDING
            if state == _STATUS_PENDING:
                if recurrence["repeat_rule"] == "weekly" and not recurrence["repeat_weekdays"]:
                    raise ValueError("请先编辑有效的每周重复日期")
                if recurrence["repeat_rule"] == "interval" and recurrence["repeat_interval_hours"] is None:
                    raise ValueError("请先编辑有效的重复间隔")
                timestamp = _safe_remind_at(task.get("next_retry_at")) or _safe_remind_at(task.get("remind_at"))
                if timestamp is None:
                    raise ValueError("请先编辑有效的提醒时间")
                if timestamp <= time.time():
                    task["remind_at"] = compute_next_remind_at(
                        timestamp,
                        recurrence["repeat_rule"],
                        recurrence["repeat_weekdays"],
                        repeat_monthday=recurrence["repeat_monthday"],
                        repeat_interval_hours=recurrence["repeat_interval_hours"],
                    )
                    task["next_retry_at"] = None
            task.update(recurrence)
            task["status"] = state
            await self._save_tasks()
        return {"success": True, "status": state}

    async def _impl_web_retry_task(self, task_id: str) -> dict[str, Any]:
        async with self._tasks_lock:
            task = next((item for item in self._tasks if str(item.get("id")) == str(task_id)), None)
            if task is None or task.get("status") != _STATUS_FAILED:
                raise ValueError("仅失败任务可以重试")
            task.update(status=_STATUS_PENDING, retry_count=0, next_retry_at=None, last_error="")
            remind_at = _safe_remind_at(task.get("remind_at"))
            if remind_at is None or remind_at <= time.time():
                task["remind_at"] = time.time()
            await self._save_tasks()
        return {"success": True}

    async def _impl_web_export_tasks(self) -> dict[str, Any]:
        async with self._tasks_lock:
            rows = [
                {k: v for k, v in dict(t).items() if k not in {"media", "source_stream"}}
                for t in self._tasks
            ]
        return {"success": True, "tasks": rows}

    async def _impl_web_import_tasks(self, payload: str) -> dict[str, Any]:
        try:
            data = json.loads(payload or "{}")
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("导入 JSON 无效") from exc
        rows = data.get("tasks") if isinstance(data, dict) else data
        if not isinstance(rows, list) or len(rows) > 200:
            raise ValueError("导入任务数量无效（最多 200 条）")
        max_hours = self._web_max_delay_hours()
        max_tasks = int(self._reminder_config_value("max_tasks_per_user", 20))
        imported = skipped = 0
        async with self._tasks_lock:
            existing = {str(t.get("id")) for t in self._tasks}
            counts: dict[tuple[str, str], int] = {}
            for task in self._tasks:
                if task.get("status") in {_STATUS_PENDING, "sending", "paused", _STATUS_FAILED}:
                    plat = normalize_platform(task.get("source_platform"))
                    key = (plat, normalize_user_id_for_platform(task.get("user_id"), plat))
                    counts[key] = counts.get(key, 0) + 1
            for row in rows:
                if not isinstance(row, dict):
                    skipped += 1
                    continue
                sanitized = dict(row)
                sanitized.pop("media", None)
                sanitized.pop("source_stream", None)
                try:
                    values = self._web_task_values(json.dumps(sanitized, ensure_ascii=False))
                except ValueError:
                    skipped += 1
                    continue
                if values["remind_at"] > time.time() + max_hours * 3600:
                    skipped += 1
                    continue
                plat = normalize_platform(values["source_platform"])
                key = (plat, normalize_user_id_for_platform(values["user_id"], plat))
                if counts.get(key, 0) >= max_tasks:
                    skipped += 1
                    continue
                raw_id = str(row.get("id") or "").strip()
                task_id = raw_id if raw_id and len(raw_id) <= 80 and raw_id not in existing else uuid.uuid4().hex
                existing.add(task_id)
                self._tasks.append({
                    "id": task_id,
                    **values,
                    "source_stream": "",
                    "created_at": time.time(),
                    "status": _STATUS_PENDING,
                    "media": [],
                    "reply_to": "",
                })
                imported += 1
                counts[key] = counts.get(key, 0) + 1
            if imported:
                await self._save_tasks()
        return {"success": True, "imported": imported, "skipped": skipped}

    async def _impl_web_media(self, task_id: str) -> dict[str, Any]:
        task_id = str(task_id or "").strip()
        async with self._tasks_lock:
            task = next((item for item in self._tasks if str(item.get("id")) == task_id), None)
            media = list(task.get("media") or []) if task is not None else None
        if media is None:
            raise ValueError("任务不存在")
        root = self._media_dir(task_id).resolve()
        items: list[dict[str, Any]] = []
        total_bytes = 0
        for item in media:
            if item.get("kind") == "file":
                items.append({
                    "kind": "file",
                    "name": str(item.get("name") or "附件"),
                    "mime": str(item.get("mime") or "application/octet-stream"),
                })
                continue
            raw_path = str(item.get("path") or "").strip()
            if not raw_path:
                continue
            try:
                path = Path(raw_path).resolve()
            except OSError:
                continue
            if path.is_file() and path.is_relative_to(root):
                remaining = max(0, 4 * 1024 * 1024 - total_bytes)
                if remaining <= 0:
                    continue
                raw = await asyncio.to_thread(path.read_bytes)
                if len(raw) > min(2 * 1024 * 1024, remaining):
                    items.append({
                        "kind": "file",
                        "name": f"{item.get('name') or path.name}（图片较大，省略预览）",
                        "mime": str(item.get("mime") or "image/*"),
                    })
                    continue
                total_bytes += len(raw)
                items.append({
                    "kind": "image",
                    "name": str(item.get("name") or path.name),
                    "data": base64.b64encode(raw).decode("ascii"),
                    "mime": str(item.get("mime") or "image/*"),
                })
        return {"success": True, "media": items}

    async def _impl_web_cleanup_tasks(self, scope: str = "finished") -> dict[str, Any]:
        if scope not in {"finished", "expired"}:
            raise ValueError("清理范围无效")
        async with self._tasks_lock:
            now = time.time()
            victims = [
                task for task in self._tasks
                if repeat_fields(task)["repeat_rule"] == "once"
                and task.get("status") in {_STATUS_DONE, _STATUS_FAILED, _STATUS_REJECTED}
                and (scope == "finished" or _reminder_deadline(task) <= now)
            ]
            victim_ids = {id(task) for task in victims}
            for task in victims:
                self._delete_task_media(task)
            self._tasks = [task for task in self._tasks if id(task) not in victim_ids]
            if victims:
                await self._save_tasks()
        return {"success": True, "removed": len(victims)}

    async def _impl_web_delete_task(self, task_id: str) -> dict[str, Any]:
        async with self._tasks_lock:
            index = next((i for i, item in enumerate(self._tasks) if str(item.get("id") or "") == task_id), None)
            if index is None:
                raise ValueError("任务不存在")
            task = self._tasks[index]
            if task.get("status") == "sending":
                raise ValueError("任务正在发送，无法删除")
            self._delete_task_media(task)
            self._tasks.pop(index)
            await self._save_tasks()
        return {"success": True}

    async def _impl_web_cancel_task(self, task_id: str) -> dict[str, Any]:
        task_id = str(task_id or "").strip()
        if not task_id or len(task_id) > 80:
            raise ValueError("无效的任务 ID")
        removed = False
        async with self._tasks_lock:
            for index, task in enumerate(self._tasks):
                if str(task.get("id") or "") == task_id and task.get("status") == _STATUS_PENDING:
                    self._delete_task_media(task)
                    self._tasks.pop(index)
                    removed = True
                    break
            if removed:
                await self._save_tasks()
        if not removed:
            raise ValueError("任务不存在或已处理")
        return {"success": True}
