from __future__ import annotations

import asyncio
import base64
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import _STATUS_DONE, _STATUS_FAILED, _STATUS_PENDING, _STATUS_REJECTED
from .message_utils import message_text, sanitize_error_text
from .time_parser import _reminder_deadline, _safe_remind_at, compute_next_remind_at, repeat_fields


class SchedulerMixin:
    """调度循环、到期触发、投递路由与状态流转。"""

    def _start_scheduler(self) -> None:
        if self._scheduler_task is not None:
            return
        self._scheduler_task = asyncio.create_task(self._scheduler_loop(), name="memo_scheduler")
        self.ctx.logger.info("备忘调度循环已启动")

    async def _stop_scheduler(self) -> None:
        if self._scheduler_task is not None:
            task = self._scheduler_task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._scheduler_task = None
            self.ctx.logger.info("备忘调度循环已停止")

    async def _scheduler_loop(self) -> None:
        last_cleanup = 0.0
        while True:
            interval = max(0.2, float(self._reminder_config_value("poll_interval_sec", 1.0)))
            cleanup_interval = max(0.0, float(self._reminder_config_value("cleanup_interval_sec", 7200.0) or 0))
            try:
                await self._tick()
                if cleanup_interval > 0 and (time.time() - last_cleanup) >= cleanup_interval:
                    last_cleanup = time.time()
                    await self._cleanup_expired_tasks()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.ctx.logger.warning("备忘调度 tick 异常：%s", exc)
                try:
                    await asyncio.sleep(interval)
                except asyncio.CancelledError:
                    break

    async def _cleanup_expired_tasks(self) -> int:
        """按保留时长清理已终结的过期单次任务，保留待办、发送中、暂停及周期任务。"""
        now = time.time()
        retention_sec = max(0.0, float(self._reminder_config_value("finished_retention_hours", 24.0))) * 3600.0
        async with self._tasks_lock:
            expired = []
            for t in self._tasks:
                if repeat_fields(t)["repeat_rule"] != "once":
                    continue
                if t.get("status") not in {_STATUS_DONE, _STATUS_FAILED, _STATUS_REJECTED}:
                    continue
                finished_at = _safe_remind_at(t.get("last_run_at"))
                if finished_at is None:
                    finished_at = _safe_remind_at(t.get("remind_at"))
                if finished_at is not None and (now - finished_at) >= retention_sec:
                    expired.append(t)
            if not expired:
                return 0
            victim_ids = {id(t) for t in expired}
            for t in expired:
                self._delete_task_media(t)
            self._tasks = [t for t in self._tasks if id(t) not in victim_ids]
        await self._save_tasks()
        self.ctx.logger.info("备忘：定时清理过期任务 %d 条", len(expired))
        return len(expired)

    async def _tick(self) -> None:
        if not self.config.plugin.enabled:
            return
        now = time.time()
        async with self._tasks_lock:
            due = []
            invalid_ids = set()
            for task in self._tasks:
                if task.get("status") != _STATUS_PENDING:
                    continue
                recurrence = repeat_fields(task)
                if recurrence["repeat_rule"] == "weekly" and not recurrence["repeat_weekdays"]:
                    continue
                if recurrence["repeat_rule"] == "interval" and recurrence["repeat_interval_hours"] is None:
                    continue
                timestamp = _safe_remind_at(task.get("next_retry_at")) or _safe_remind_at(task.get("remind_at"))
                if timestamp is None:
                    task_id = str(task.get("id") or "未知")
                    invalid_ids.add(task_id)
                    if task_id not in self._invalid_reminder_ids:
                        self.ctx.logger.warning("备忘：任务 %s 的 remind_at 无效，已跳过提醒", task_id)
                elif timestamp <= now:
                    due.append(task)
            self._invalid_reminder_ids = invalid_ids
        for task in due:
            await self._fire_reminder(task)

    async def _fire_reminder(self, task: dict[str, Any]) -> None:
        if not self.config.plugin.enabled:
            return
        task_id = task.get("id", "")
        async with self._tasks_lock:
            current = next((item for item in self._tasks if item.get("id") == task_id), None)
            if (
                current is None
                or current.get("status") != _STATUS_PENDING
                or _reminder_deadline(current) > time.time()
            ):
                return
            current["status"] = "sending"
            task = current
        self.ctx.logger.info("备忘到期触发：task=%s，user=%s", task_id[:8], task.get("user_id"))

        try:
            channel_pref = self._validate_channel_pref(task.get("channel_pref") or "auto")
            user_id = task.get("user_id", "")
            group_id = task.get("group_id", "")
            platform = str(task.get("source_platform") or "qq")
            target_stream, fallback_notice = await self._resolve_reminder_stream(channel_pref, user_id, group_id, platform)
            if not target_stream:
                raise RuntimeError("找不到提醒目标会话")
            reminder_text = await self._build_reminder_text(task)
            if fallback_notice:
                reminder_text = f"{reminder_text}（私聊暂时不可用，已在群里提醒你）"
            if target_stream.get("is_group"):
                result = await self.ctx.send.custom("at", user_id, target_stream["stream_id"], return_details=True)
                self._require_sent(result)
            await self._send_text_split(reminder_text, target_stream["stream_id"])
            await self._send_task_media(task, target_stream["stream_id"])
        except asyncio.CancelledError:
            async with self._tasks_lock:
                task["status"] = _STATUS_PENDING
            raise
        except Exception as exc:
            self.ctx.logger.warning("备忘提醒发送异常：%s", exc)
            await self._mark_task(task_id, _STATUS_FAILED, error=sanitize_error_text(exc))
            return

        await self._mark_task(task_id, _STATUS_DONE)
        self.ctx.logger.info("备忘提醒完成：task=%s", task_id[:8])

    async def _resolve_reminder_stream(
        self, channel_pref: str, user_id: str, group_id: str, platform: str = "qq"
    ) -> tuple[dict[str, Any] | None, bool]:
        """确定提醒目标流，返回 (stream_dict|None, 私聊不可用降级群聊提示标志)。"""

        async def _private() -> dict[str, Any] | None:
            try:
                stream = await self.ctx.chat.get_stream_by_user_id(user_id, platform=platform)
                if stream and isinstance(stream, dict):
                    sid = str(stream.get("stream_id") or stream.get("session_id") or "")
                    if sid:
                        return {"stream_id": sid, "is_group": False}
            except Exception as exc:
                self.ctx.logger.warning("查询私聊流失败：%s", exc)
            return None

        async def _group() -> dict[str, Any] | None:
            try:
                gstream = await self.ctx.chat.get_stream_by_group_id(group_id, platform=platform)
                if gstream and isinstance(gstream, dict):
                    gsid = str(gstream.get("stream_id") or gstream.get("session_id") or "")
                    if gsid:
                        return {"stream_id": gsid, "is_group": True}
            except Exception as exc:
                self.ctx.logger.warning("查询群流失败：%s", exc)
            return None

        if channel_pref == "private":
            s = await _private()
            if s:
                self.ctx.logger.info("备忘提醒目标=私聊：user=%s（明确要求私聊，检测到私聊流 %s）", user_id, s["stream_id"])
                return s, False
            self.ctx.logger.info("备忘：用户指定私聊但无好友，user=%s", user_id)
            if group_id:
                g = await _group()
                if g:
                    self.ctx.logger.info("备忘提醒目标=群聊@：group=%s（指定私聊无好友，转群聊）", group_id)
                    return g, True
            self.ctx.logger.warning("备忘提醒目标=无：私聊不可用且无群聊目标，user=%s", user_id)
            return None, False

        if channel_pref == "group" and group_id:
            g = await _group()
            if g:
                self.ctx.logger.info("备忘提醒目标=群聊@：group=%s（明确要求群聊）", group_id)
                return g, False

        if group_id:
            g = await _group()
            if g:
                reason = "群聊任务默认群聊@（未指定渠道）" if channel_pref == "auto" else "明确要求群聊"
                self.ctx.logger.info("备忘提醒目标=群聊@：group=%s channel=%s（%s）", group_id, channel_pref, reason)
                return g, False
            s = await _private()
            if s:
                self.ctx.logger.info("备忘提醒目标=私聊：user=%s（群聊流不可用，私聊兜底）", user_id)
                return s, False
            self.ctx.logger.warning("备忘提醒目标=无：群聊任务但群聊流不可用，user=%s group=%s", user_id, group_id)
            return None, False

        s = await _private()
        if s:
            self.ctx.logger.info("备忘提醒目标=私聊：user=%s（私聊任务默认私聊）", user_id)
            return s, False
        self.ctx.logger.info("备忘提醒：私聊任务但无私聊流，user=%s", user_id)
        return None, False

    async def _build_reminder_text(self, task: dict[str, Any]) -> str:
        """用 LLM 生成真人化提醒文本（结合人设三件套）。"""
        persona = await self._get_persona_styles()
        now = datetime.now()
        style = self.config.prompts.reminder_style or ""
        task_text = task.get("task_text", "")
        context = ""
        if task.get("reply_to"):
            try:
                quoted = await self.ctx.message.get_by_id(task["reply_to"])
                if isinstance(quoted, dict):
                    ctx_text = message_text(quoted)
                    if ctx_text:
                        context = f"\n用户原始消息：{ctx_text[:200]}"
            except Exception as exc:
                self.ctx.logger.debug("读取引用消息失败：%s", exc)

        persona_block = ""
        if persona.get("personality"):
            persona_block += f"【人格设定】\n{persona['personality']}\n"
        if persona.get("behavior_style"):
            persona_block += f"【行为风格】\n{persona['behavior_style']}\n"
        if persona.get("reply_style"):
            persona_block += f"【表达风格】\n{persona['reply_style']}\n"

        prompt = (
            f"{style}\n\n"
            f"当前时间：{now:%Y-%m-%d %H:%M:%S}\n"
            f"{persona_block or '【麦麦人设】（无）\n'}"
            f"【用户备忘任务】\n{task_text}\n"
            f"【任务原定时间】\n{datetime.fromtimestamp(float(task.get('remind_at') or now.timestamp())):%Y-%m-%d %H:%M}"
            f"{context}\n\n"
            "请严格依据以上【人格设定】【行为风格】【表达风格】来组织语气和口吻，"
            "用自然、口语化、像真人朋友一样的语气提醒用户这个备忘任务。"
            "直接输出提醒内容，不要加引号、不要加前缀、不要解释你在做什么。"
        )
        result = await self._llm_generate(prompt)
        text = str(result.get("response") or "").strip()
        if not text:
            text = f"到点啦：{task_text}"
        return text[:500]

    async def _send_task_media(self, task: dict[str, Any], stream_id: str) -> None:
        media = task.get("media") or []
        for item in media:
            try:
                if item.get("kind") == "image":
                    path = item.get("path")
                    if path and Path(path).is_file():
                        raw = await asyncio.to_thread(Path(path).read_bytes)
                        result = await self.ctx.send.image(base64.b64encode(raw).decode("ascii"), stream_id, return_details=True)
                        self._require_sent(result)
                elif item.get("kind") == "file":
                    file_ref = item.get("file_ref") or ""
                    if file_ref:
                        result = await self.ctx.send.custom(
                            "file",
                            {"file_ref": file_ref, "name": item.get("name") or "附件", "mime_type": item.get("mime") or ""},
                            stream_id,
                            return_details=True,
                        )
                        self._require_sent(result)
            except Exception as exc:
                self.ctx.logger.warning("发送备忘附件失败：%s", exc)

    async def _mark_task(self, task_id: str, status: str, error: str = "") -> bool:
        """更新任务处理结果：周期顺延，单次成功清理附件并保留历史，单次失败自动退避重试并在超限后保留失败记录与附件。"""
        changed = False
        max_retry = int(self._reminder_config_value("max_retry_count", 2))
        backoff_sec = float(self._reminder_config_value("retry_backoff_sec", 60.0))
        cleaned_error = sanitize_error_text(error)
        async with self._tasks_lock:
            for t in self._tasks:
                if t.get("id") != task_id:
                    continue
                recurrence = repeat_fields(t)
                if recurrence["repeat_rule"] != "once" and status in (_STATUS_DONE, _STATUS_FAILED):
                    t.update(recurrence)
                    t["remind_at"] = compute_next_remind_at(
                        t.get("remind_at"),
                        t["repeat_rule"],
                        t["repeat_weekdays"],
                        repeat_monthday=t.get("repeat_monthday"),
                        repeat_interval_hours=t.get("repeat_interval_hours"),
                    )
                    t["status"] = _STATUS_PENDING
                    t["last_status"] = status
                    t["last_run_at"] = time.time()
                    t["last_error"] = cleaned_error if status == _STATUS_FAILED else ""
                    t["next_retry_at"] = None
                    changed = True
                    break
                retries = int(t.get("retry_count") or 0)
                if status == _STATUS_FAILED and retries < max_retry:
                    delay = backoff_sec * (2 ** retries)
                    t.update(
                        retry_count=retries + 1,
                        status=_STATUS_PENDING,
                        next_retry_at=time.time() + delay,
                        last_status=_STATUS_FAILED,
                        last_error=cleaned_error,
                    )
                    changed = True
                elif status == _STATUS_DONE:
                    self._delete_task_media(t)
                    t.update(
                        status=_STATUS_DONE,
                        last_status=_STATUS_DONE,
                        last_run_at=time.time(),
                        last_error="",
                        next_retry_at=None,
                    )
                    changed = True
                else:
                    t.update(
                        status=status,
                        last_status=status,
                        last_run_at=time.time(),
                        last_error=cleaned_error,
                        next_retry_at=None,
                    )
                    changed = True
                break
        if changed:
            await self._save_tasks()
        return False
