from __future__ import annotations

import os
import re
import time
from datetime import datetime
from typing import Any

from .config import _CMD_DENIED_MSG, _STATUS_DONE, _STATUS_FAILED, _STATUS_PENDING, _STATUS_REJECTED
from .message_utils import (
    message_components,
    message_reply_id,
    message_text,
    normalize_user_id_for_platform,
    same_user_identity,
    seg_data,
    seg_field,
    seg_type,
)
from .time_parser import (
    _format_reminder_time,
    _reminder_deadline,
    _safe_remind_at,
    compute_next_remind_at,
    detect_repeat_from_text,
    extract_repeat_parts,
    repeat_fields,
)


COMMAND_PATTERNS = {
    "memo_create": r"^\s*/备忘(?:\s+(?P<text>[\s\S]+))?$",
    "memo_switch": r"^\s*/备忘开关\s*(?P<state>on|off|开|关|启用|停用)?\s*$",
    "memo_list": r"^\s*/备忘查\s*$",
    "memo_pause": r"^\s*/备忘(?P<verb>暂停|恢复)\s*(?P<id>[0-9a-fA-F]{8,})?\s*$",
    "memo_delete": r"^\s*/备忘删\s*(?P<id>[0-9a-fA-F]{8,})?\s*$",
    "memo_admin_all": r"^\s*/备忘管理\s*$",
    "memo_admin_clean": r"^\s*/备忘清理\s*(?P<scope>expired|all|过期|全部)?\s*$",
}


def is_memo_command(text: str) -> bool:
    return any(re.fullmatch(pattern, text) for pattern in COMMAND_PATTERNS.values())


class CommandsMixin:
    """聊天指令、LLM Tool 实现与配置写入。"""

    async def _impl_at_command_rewrite(self, **kwargs: Any) -> dict[str, Any] | None:
        message = kwargs.get("message")
        if not isinstance(message, dict) or message.get("is_notify") or await self._is_bot_message(message):
            return None
        text = str(message.get("processed_plain_text") or "").strip()
        if not text.startswith("@"):
            return None

        components = message_components(message)
        if any(seg_type(segment) == "at" for segment in components):
            account_id = str(message.get("account_id") or "").strip()
            platform = self._extract_platform(message)
            bot_ids = set() if account_id else await self._get_bot_ids_for_platform(platform)
            stripped_bot_at = False
            for segment in components:
                kind = seg_type(segment)
                if kind == "text" and not seg_data(segment):
                    continue
                if kind != "at":
                    break
                target = str(seg_field(segment, "target_user_id"))
                is_self = target == account_id if account_id else normalize_user_id_for_platform(target, platform) in bot_ids
                if not is_self:
                    break
                name = seg_field(segment, "target_user_cardname") or seg_field(segment, "target_user_nickname") or target
                prefix = f"@{name}"
                if not text.startswith(prefix):
                    break
                remainder = text[len(prefix):]
                if remainder and not remainder[0].isspace():
                    break
                text = remainder.lstrip()
                stripped_bot_at = True
            if not stripped_bot_at:
                return None
        else:
            if message.get("is_at") is not True and message.get("is_mentioned") is not True:
                return None
            text, count = re.subn(r"^(?:@\S+(?:\s+|$))+", "", text)
            if not count:
                return None

        body = text.strip()
        if not body or body.startswith("//"):
            return None
        candidate = "/" + body.removeprefix("/")
        if not is_memo_command(candidate):
            return None
        updated = dict(message)
        updated["processed_plain_text"] = candidate
        return {"action": "continue", "modified_kwargs": {"message": updated}}

    async def _is_command_authorized(self, message: Any) -> bool:
        return self._is_admin(self._extract_user(message), self._extract_platform(message))

    async def _impl_cmd_create(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = normalize_user_id_for_platform(self._extract_user(message), platform)
        group_id = self._extract_group(message)
        matched = kwargs.get("matched_groups") or {}
        raw_text = str(matched.get("text") or "").strip()

        if not raw_text:
            await self.ctx.send.text("请告诉我备忘内容，比如“一小时后提醒我喝水”（或直接补充描述）。", stream_id)
            return False, "缺少任务内容", 1
        lower = raw_text.lower()
        if lower in ("查", "列表", "list"):
            return await self.cmd_list(**kwargs)
        if lower.startswith("暂停") or lower.startswith("恢复"):
            action = "resume" if lower.startswith("恢复") else "pause"
            return await self.cmd_toggle_pause(task_id=raw_text[2:].strip(), action=action, **kwargs)
        if lower in ("管理", "全部", "所有"):
            return await self.cmd_admin_all(**kwargs)
        if lower in ("清理", "清理过期", "清理全部"):
            scope = "all" if "全部" in raw_text else "expired"
            return await self.cmd_admin_clean(_scope=scope, **kwargs)
        if lower.startswith("删"):
            return await self.cmd_delete_text(raw_text[1:].strip(), **kwargs)
        if lower in ("开", "on", "启用"):
            return await self.cmd_switch(True, **kwargs)
        if lower in ("关", "off", "停用"):
            return await self.cmd_switch(False, **kwargs)

        now = datetime.now()
        extracted = await self._extract_reminder_from_text(raw_text, now)
        task_text, remind_ts = extracted
        rule, days, monthday, interval_hours = extract_repeat_parts(detect_repeat_from_text(raw_text))
        media = await self._collect_media_with_reply(message)
        task, reject = await self._create_task(
            user_id=user_id,
            group_id=group_id,
            source_stream=stream_id,
            platform=platform,
            task_text=task_text,
            remind_ts=remind_ts,
            channel_pref=self._detect_channel_pref(raw_text),
            media=media,
            reply_to=message_reply_id(message),
            now=now,
            repeat_rule=getattr(extracted, "repeat_rule", rule),
            repeat_weekdays=getattr(extracted, "repeat_weekdays", days),
            repeat_monthday=getattr(extracted, "repeat_monthday", monthday),
            repeat_interval_hours=getattr(extracted, "repeat_interval_hours", interval_hours),
        )
        await self._announce_result(stream_id, user_id, task, reject)
        return (True, "已创建" if task else f"拒绝：{reject}", 2 if task else 1)

    async def _impl_cmd_switch(self, state: Any = None, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        if not await self._is_command_authorized(message):
            await self.ctx.send.text(_CMD_DENIED_MSG, stream_id)
            return False, "无权限", 1
        matched = kwargs.get("matched_groups") or {}
        s = str(matched.get("state") or "").strip().lower() if state is None else str(state).strip().lower()
        if not s:
            current = "开启" if self.config.plugin.enabled else "关闭"
            await self.ctx.send.text(f"备忘插件当前：{current}。用法：/备忘开关 on|off", stream_id)
            return True, f"当前：{current}", 1
        new_state = s in ("on", "开", "启用", "true")
        ok = await self._persist_config_field("plugin", "enabled", new_state)
        self._apply_in_memory_config("plugin", "enabled", new_state)
        if new_state:
            self._start_scheduler()
        else:
            await self._clear_captures()
            await self._stop_scheduler()
        text = f"备忘插件已{'开启' if new_state else '关闭'}" + ("" if ok else "（config.toml 写入失败，仅本次生效）")
        await self.ctx.send.text(text, stream_id)
        return True, text, 2

    async def _impl_cmd_list(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = self._extract_user(message)
        async with self._tasks_lock:
            mine = [
                t for t in self._tasks
                if same_user_identity(t, user_id, platform)
                and t.get("status") in {_STATUS_PENDING, "paused", _STATUS_FAILED}
            ]
            mine.sort(key=_reminder_deadline)
        if not mine:
            text = "你还没有待办的备忘任务。"
        else:
            lines = [f"你有 {len(mine)} 条待办备忘："]
            for t in mine[:10]:
                remind_str = _format_reminder_time(t)
                recurrence = repeat_fields(t)
                repeat_tag = f"[{recurrence['repeat_label']}]" if recurrence["repeat_rule"] != "once" else ""
                state = {"paused": "[已暂停]", "failed": "[失败]"}.get(t.get("status"), "")
                prefix = f"{state}{repeat_tag}"
                lines.append(f"· {prefix}{' ' if prefix else ''}{remind_str} {str(t.get('task_text') or '')[:40]}（{t['id'][:8]}）")
            text = "\n".join(lines)
        await self.ctx.send.text(text, stream_id)
        return True, text, 1

    async def _toggle_pause_for_user(self, task_id: str, user_id: str, platform: str, action: str = "toggle") -> tuple[bool, str]:
        tid = str(task_id or "").strip().lower()
        if not tid:
            return False, "请提供任务 id（前 8 位，可用 /备忘查 查看）。"
        act = str(action or "toggle").strip().lower()
        if act not in {"pause", "resume", "toggle"}:
            act = "toggle"
        async with self._tasks_lock:
            task = next(
                (t for t in self._tasks if same_user_identity(t, user_id, platform) and str(t.get("id") or "").lower().startswith(tid)),
                None,
            )
            if not task:
                return False, "未找到该任务或不属于当前用户。"
            recurrence = repeat_fields(task)
            if recurrence["repeat_rule"] == "once":
                return False, "只有周期任务可以暂停或恢复。"
            if task.get("status") not in {_STATUS_PENDING, "paused"}:
                return False, "该任务当前状态不允许暂停或恢复。"
            if act == "pause":
                target = "paused"
            elif act == "resume":
                target = _STATUS_PENDING
            else:
                target = "paused" if task["status"] == _STATUS_PENDING else _STATUS_PENDING
            if target == _STATUS_PENDING:
                if recurrence["repeat_rule"] == "weekly" and not recurrence["repeat_weekdays"]:
                    return False, "该每周任务缺少有效日期，请先在 WebUI 编辑。"
                if recurrence["repeat_rule"] == "interval" and recurrence["repeat_interval_hours"] is None:
                    return False, "该间隔任务缺少有效间隔，请先在 WebUI 编辑。"
                timestamp = _safe_remind_at(task.get("next_retry_at")) or _safe_remind_at(task.get("remind_at"))
                if timestamp is None:
                    return False, "该任务时间无效，请先在 WebUI 编辑。"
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
            task["status"] = target
            await self._save_tasks()
        return True, ("已暂停这条周期备忘。" if target == "paused" else "已恢复这条周期备忘。")

    async def _impl_cmd_toggle_pause(self, task_id: str = "", action: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = self._extract_user(message)
        matched = kwargs.get("matched_groups") or {}
        tid = str(task_id or matched.get("id") or "").strip()
        if not action:
            verb = str(matched.get("verb") or "")
            if not verb:
                raw = message_text(message).strip()
                if "恢复" in raw[:8]:
                    verb = "恢复"
                elif "暂停" in raw[:8]:
                    verb = "暂停"
            action = "resume" if verb == "恢复" else ("pause" if verb == "暂停" else "toggle")
        ok, text = await self._toggle_pause_for_user(tid, user_id, platform, action)
        await self.ctx.send.text(text, stream_id)
        return ok, text, 1

    async def _impl_cmd_delete(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = self._extract_user(message)
        matched = kwargs.get("matched_groups") or {}
        task_id = str(kwargs.get("task_id") or matched.get("id") or "").strip().lower()
        if not task_id:
            await self.ctx.send.text("用法：/备忘删 <任务id>（id 见 /备忘查）", stream_id)
            return False, "缺少任务 id", 1
        removed = False
        async with self._tasks_lock:
            for t in self._tasks:
                if (
                    same_user_identity(t, user_id, platform)
                    and str(t.get("id") or "").lower().startswith(task_id)
                    and t.get("status") in {_STATUS_PENDING, "paused", _STATUS_FAILED}
                ):
                    self._delete_task_media(t)
                    t["status"] = _STATUS_REJECTED
                    t["last_run_at"] = time.time()
                    removed = True
                    break
        if removed:
            await self._save_tasks()
            text = "已取消这条备忘任务。"
        else:
            text = "没找到这条任务（或它已处理/不属于你）。"
        await self.ctx.send.text(text, stream_id)
        return True, text, 1 if removed else 2

    async def _impl_cmd_admin_all(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        if not await self._is_command_authorized(message):
            await self.ctx.send.text(_CMD_DENIED_MSG, stream_id)
            return False, "无权限", 1
        now_ts = time.time()
        async with self._tasks_lock:
            tasks = [t for t in self._tasks if t.get("status") == _STATUS_PENDING]
            tasks.sort(key=_reminder_deadline)
        if not tasks:
            text = "当前没有待办的备忘任务。"
        else:
            lines = [f"当前共有 {len(tasks)} 条待办备忘："]
            for t in tasks:
                created = datetime.fromtimestamp(float(t.get("created_at") or now_ts)).strftime("%m-%d %H:%M")
                remind = _format_reminder_time(t)
                lines.append(f"· user={t.get('user_id')} 创建={created} 截止={remind}（{t['id'][:8]}）")
            text = "\n".join(lines)
        await self.ctx.send.text(text, stream_id)
        return True, text, 1

    async def _impl_cmd_admin_clean(self, _scope: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = str(kwargs.get("stream_id") or "")
        message = kwargs.get("message") or {}
        if not await self._is_command_authorized(message):
            await self.ctx.send.text(_CMD_DENIED_MSG, stream_id)
            return False, "无权限", 1
        matched = kwargs.get("matched_groups") or {}
        scope = str(_scope or matched.get("scope") or "expired").strip().lower()
        clean_all = scope in ("all", "全部")
        now = time.time()
        async with self._tasks_lock:
            if clean_all:
                victims = [t for t in self._tasks if t.get("status") != "sending"]
            else:
                victims = [
                    t for t in self._tasks
                    if repeat_fields(t)["repeat_rule"] == "once"
                    and t.get("status") in {_STATUS_DONE, _STATUS_FAILED, _STATUS_REJECTED}
                    and _reminder_deadline(t) <= now
                ]
            if not victims:
                await self.ctx.send.text("没有需要清理的备忘任务。", stream_id)
                return True, "没有需要清理", 2
            victim_ids = {id(t) for t in victims}
            for t in victims:
                self._delete_task_media(t)
            self._tasks = [t for t in self._tasks if id(t) not in victim_ids]
        await self._save_tasks()
        label = "全部" if clean_all else "过期"
        text = f"已清理 {len(victims)} 条{label}备忘任务。"
        self.ctx.logger.info("备忘：管理员清理%s任务 %d 条", label, len(victims))
        await self.ctx.send.text(text, stream_id)
        return True, text, 1

    async def _persist_config_field(self, section: str, field: str, value: Any) -> bool:
        config_path = os.path.join(self._plugin_dir, "config.toml")
        try:
            import tomlkit
            if os.path.exists(config_path):
                with open(config_path, "r", encoding="utf-8") as f:
                    doc = tomlkit.parse(f.read())
            else:
                doc = tomlkit.document()
            section_table = doc.setdefault(section, tomlkit.table())
            section_table[field] = value
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(tomlkit.dumps(doc))
            return True
        except Exception as exc:
            self.ctx.logger.warning("写入 config.toml 失败：%s", exc)
            return False

    def _apply_in_memory_config(self, section: str, field: str, value: Any) -> None:
        try:
            raw = self.get_plugin_config_data()
            raw.setdefault(section, {})[field] = value
            self.set_plugin_config(raw)
        except Exception as exc:
            self.ctx.logger.debug("刷新内存配置失败：%s", exc)

    async def _impl_tool_list_mine(self, stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        del stream_id
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = self._extract_user(message)
        async with self._tasks_lock:
            mine = [
                t for t in self._tasks
                if same_user_identity(t, user_id, platform)
                and t.get("status") in {_STATUS_PENDING, "paused", _STATUS_FAILED}
            ]
            mine.sort(key=_reminder_deadline)
        items = []
        for t in mine[:10]:
            recurrence = repeat_fields(t)
            items.append({
                "id": t["id"][:8],
                "task": str(t.get("task_text") or "")[:80],
                "remind_at": _format_reminder_time(t, "%Y-%m-%d %H:%M"),
                "status": str(t.get("status") or _STATUS_PENDING),
                "repeat": recurrence["repeat_label"],
            })
        return {"success": True, "content": f"共 {len(items)} 条待办备忘", "tasks": items}

    async def _impl_tool_cancel(self, task_id: str = "", stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        del stream_id
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = self._extract_user(message)
        tid = str(task_id or "").strip().lower()
        removed = False
        async with self._tasks_lock:
            for t in self._tasks:
                if (
                    same_user_identity(t, user_id, platform)
                    and str(t.get("id") or "").lower().startswith(tid)
                    and t.get("status") in {_STATUS_PENDING, "paused", _STATUS_FAILED}
                ):
                    self._delete_task_media(t)
                    t["status"] = _STATUS_REJECTED
                    t["last_run_at"] = time.time()
                    removed = True
                    break
        if removed:
            await self._save_tasks()
            return {"success": True, "content": "已取消该备忘任务。"}
        return {"success": False, "content": "未找到该任务或不属于当前用户。"}

    async def _impl_tool_toggle_pause(
        self, task_id: str = "", action: str = "toggle", stream_id: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        del stream_id
        message = kwargs.get("message") or {}
        platform = self._extract_platform(message)
        user_id = self._extract_user(message)
        ok, content = await self._toggle_pause_for_user(task_id, user_id, platform, action)
        return {"success": ok, "content": content}
