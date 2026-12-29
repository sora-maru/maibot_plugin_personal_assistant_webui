from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from datetime import datetime
from typing import Any

from .commands import is_memo_command
from .config import _DEFAULT_REJECT_MESSAGE, _HINT_WORDS, _IMAGE_EXTS, _STATUS_FAILED, _STATUS_PENDING
from .message_utils import (
    _b64_decode_any,
    _capture_key,
    extract_plain_id,
    message_at_ids,
    message_input_text,
    message_media_segments,
    message_reply_id,
    message_text,
    normalize_platform,
    normalize_user_id_for_platform,
    seg_field,
    seg_type,
)
from .splitter import _is_english_letter, _merge_segments_to_max_count, _split_into_sentence_segments
from .storage import delete_task_media, save_media_for_task
from .time_parser import (
    ReminderResult,
    _parse_cn_number,
    _parse_remind_at,
    _safe_remind_at,
    detect_repeat_from_text,
    extract_repeat_parts,
    repeat_fields,
)


class CaptureMixin:
    """入站消息识别、收集窗口、任务创建、LLM 意图提取与文本拆条发送。"""

    _parse_cn_number = staticmethod(_parse_cn_number)
    _parse_remind_at = staticmethod(_parse_remind_at)
    _is_english_letter = staticmethod(_is_english_letter)
    _split_into_sentence_segments = staticmethod(_split_into_sentence_segments)
    _merge_segments_to_max_count = staticmethod(_merge_segments_to_max_count)

    # ==================== 消息解析 ====================

    def _extract_user(self, message: Any) -> str:
        info = (message or {}).get("message_info") or {}
        user_info = info.get("user_info") or {}
        uid = str(user_info.get("user_id") or "").strip()
        if uid:
            return uid
        sender = (message or {}).get("sender") or {}
        uid = str(sender.get("user_id") or "").strip()
        if uid:
            return uid
        return str((message or {}).get("user_id") or "").strip()

    def _extract_group(self, message: Any) -> str:
        info = (message or {}).get("message_info") or {}
        group_info = info.get("group_info") or {}
        return str(group_info.get("group_id") or "").strip()

    def _extract_stream(self, message: Any) -> str:
        return str((message or {}).get("stream_id") or (message or {}).get("session_id") or "").strip()

    def _extract_platform(self, message: Any) -> str:
        return str((message or {}).get("platform") or "qq").strip() or "qq"

    async def _is_bot_message(self, message: Any) -> bool:
        platform = self._extract_platform(message)
        sender = normalize_user_id_for_platform(self._extract_user(message), platform)
        if not sender:
            return False
        bot_ids = await self._get_bot_ids_for_platform(platform)
        return sender in bot_ids

    # ==================== LLM ====================

    async def _llm_generate(self, prompt: str, task_name: str = "replyer") -> dict[str, Any]:
        try:
            result = await self.ctx.llm.generate(prompt, task_name=task_name)
        except Exception as exc:
            self.ctx.logger.warning("备忘 LLM 调用异常：%s", exc)
            return {"success": False, "response": ""}
        if not result.get("success"):
            self.ctx.logger.warning("备忘 LLM 调用失败：%s", result.get("reasoning") or result.get("response") or "unknown")
        return result

    async def _parse_intent(self, text: str, now: datetime) -> tuple[bool, str, float | None, str]:
        is_task, channel_pref = await self._detect_is_task(text, now)
        if not is_task:
            return False, "", None, ""
        extracted = await self._extract_reminder_from_text(text, now)
        task_text, remind_ts = extracted
        rule, days, monthday, interval_hours = extract_repeat_parts(detect_repeat_from_text(text))
        return ReminderResult(
            (True, task_text, remind_ts, channel_pref),
            getattr(extracted, "repeat_rule", rule),
            getattr(extracted, "repeat_weekdays", days),
            getattr(extracted, "repeat_monthday", monthday),
            getattr(extracted, "repeat_interval_hours", interval_hours),
        )

    async def _detect_is_task(self, text: str, now: datetime) -> tuple[bool, str]:
        prompt = self.config.prompts.intent_parse_prompt or ""
        if not prompt:
            prompt = '请判断以下消息是否为备忘任务，只返回 JSON：{"is_task": true/false, "channel": 0/1/2}'
        full = f"{prompt}\n\n当前时间：{now:%Y-%m-%d %H:%M:%S}\n用户消息：{text}\n"
        result = await self._llm_generate(full, task_name="replyer")
        data = self._parse_llm_json(str(result.get("response") or ""))
        if isinstance(data, dict):
            is_task = bool(data.get("is_task"))
            ch = data.get("channel")
            ch_map = {"0": "auto", "1": "group", "2": "private"}
            ch_pref = ch_map.get(str(ch).strip(), "") if ch is not None else ""
            if ch_pref in ("", "auto"):
                ch_pref = self._detect_channel_pref(text)
            return is_task, ch_pref
        return any(w in text for w in _HINT_WORDS), self._detect_channel_pref(text)

    async def _extract_reminder_from_text(self, text: str, now: datetime) -> tuple[str, float | None]:
        prompt = (
            "从以下备忘要求中提取任务内容与提醒时间。\n"
            '只返回 JSON：{"remind_at": "YYYY-MM-DD HH:MM:SS" 或 null, "task_text": "任务内容"}\n'
            "可选字段 repeat_rule: once/daily/weekdays/weekly/monthly/interval；"
            "repeat_weekdays: [0..6]（0=周一，仅 weekly 必填）；"
            "repeat_monthday: 1..31（仅 monthly 可选）；"
            "repeat_interval_hours: 0.5..8760（仅 interval 必填）。\n"
            f"当前时间：{now:%Y-%m-%d %H:%M:%S}（{now:%A}）\n"
            '注意：remind_at 必须是具体日期时间字符串（如 "2026-11-06 18:30:00"）；'
            '相对时间（如"一分钟后""半小时后""明天下午3点""晚上8点"）要换算成绝对时间；'
            "如果实在无法确定时间，remind_at 才可为 null。\n"
            f"要求：{text}\n"
        )
        result = await self._llm_generate(prompt, task_name="planner")
        raw = str(result.get("response") or "").strip()
        data = self._parse_llm_json(raw)
        rule, days, monthday, interval_hours = extract_repeat_parts(detect_repeat_from_text(text))
        if not isinstance(data, dict):
            return ReminderResult((text, self._parse_remind_at(text, now)), rule, days, monthday, interval_hours)
        if rule == "once":
            recurrence = repeat_fields(data)
            rule = recurrence["repeat_rule"]
            days = recurrence["repeat_weekdays"]
            monthday = recurrence["repeat_monthday"]
            interval_hours = recurrence["repeat_interval_hours"]
            if (rule == "weekly" and not days) or (rule == "interval" and interval_hours is None):
                rule, days, monthday, interval_hours = "once", [], None, None
        task_text = str(data.get("task_text") or "").strip() or text
        remind_ts = _safe_remind_at(self._parse_remind_at(data.get("remind_at"), now))
        remind_str = datetime.fromtimestamp(remind_ts).strftime("%Y-%m-%d %H:%M:%S") if remind_ts else "无"
        self.ctx.logger.info("备忘：规划模型提取 时间=%s 内容=%s", remind_str, task_text[:30])
        return ReminderResult((task_text, remind_ts), rule, days, monthday, interval_hours)

    @staticmethod
    def _parse_llm_json(raw: str) -> Any:
        text = (raw or "").strip()
        fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
        if fence:
            text = fence.group(1).strip()
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return None
        return None

    # ==================== 任务创建 ====================

    async def _create_task(
        self,
        *,
        user_id: str,
        group_id: str,
        source_stream: str,
        platform: str,
        task_text: str,
        remind_ts: float | None,
        channel_pref: str,
        media: list[dict[str, Any]],
        reply_to: str,
        now: datetime,
        repeat_rule: str = "once",
        repeat_weekdays: list[int] | None = None,
        repeat_monthday: int | None = None,
        repeat_interval_hours: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if not task_text:
            return None, "没有识别到任务内容"
        if not remind_ts:
            return None, "没有识别到提醒时间（试试“一小时后”“明天下午3点”这样的说法）"
        now_ts = now.timestamp()
        max_hours = max(0.1, float(self.config.reminder.max_delay_hours))
        if repeat_rule != "once":
            max_hours = max(max_hours, float(self._reminder_config_value("web_max_delay_days", 365.0)) * 24.0)
        max_ts = now_ts + max_hours * 3600
        if remind_ts <= now_ts - 5:
            return None, "这个时间已经过去啦"
        if remind_ts > max_ts:
            reject = self.config.reminder.reject_message or _DEFAULT_REJECT_MESSAGE
            return None, reject.format(limit=f"{max_hours:g}")
        plat = normalize_platform(platform)
        norm_uid = normalize_user_id_for_platform(user_id, plat)
        async with self._tasks_lock:
            mine = [
                t for t in self._tasks
                if normalize_platform(t.get("source_platform")) == plat
                and normalize_user_id_for_platform(t.get("user_id"), plat) == norm_uid
                and t.get("status") in {_STATUS_PENDING, "sending", "paused", _STATUS_FAILED}
            ]
            if len(mine) >= int(self.config.reminder.max_tasks_per_user):
                return None, "你的待办任务太多啦，先清掉一些再来"
            task = {
                "id": uuid.uuid4().hex,
                "user_id": norm_uid,
                "group_id": group_id,
                "source_stream": source_stream,
                "source_platform": plat,
                "task_text": task_text[:500],
                "remind_at": remind_ts,
                "channel_pref": channel_pref,
                **repeat_fields({
                    "repeat_rule": repeat_rule,
                    "repeat_weekdays": repeat_weekdays,
                    "repeat_monthday": repeat_monthday,
                    "repeat_interval_hours": repeat_interval_hours,
                    "remind_at": remind_ts,
                }),
                "created_at": now_ts,
                "status": _STATUS_PENDING,
                "media": [],
                "reply_to": reply_to,
            }
            task["media"] = await self._save_media_for_task(task["id"], media)
            self._tasks.append(task)
        await self._save_tasks()
        self.ctx.logger.info(
            "备忘：任务已创建 id=%s user=%s 时间=%s channel=%s 媒体=%d 文本=%s",
            task["id"][:8], norm_uid,
            datetime.fromtimestamp(remind_ts).strftime("%Y-%m-%d %H:%M:%S"),
            channel_pref, len(task.get("media") or []), task_text[:30],
        )
        return task, ""

    def _validate_channel_pref(self, pref: str) -> str:
        return pref if pref in ("private", "group") else "auto"

    @staticmethod
    def _detect_channel_pref(text: str) -> str:
        t = (text or "").lower()
        if any(k in t for k in ("私聊提醒", "私聊发", "单独发", "私下发", "单独提醒", "私聊我", "单独告诉我", "私聊通知")):
            return "private"
        if any(k in t for k in ("群里提醒", "群里@", "群聊提醒", "在群里", "群里发", "群里at", "群里@我", "群里面提醒", "在群里提醒")):
            return "group"
        return "auto"

    # ==================== 收集窗口 ====================

    async def _clear_captures(self) -> None:
        timers = list(self._capture_timers.values())
        self._captures.clear()
        self._capture_timers.clear()
        for timer in timers:
            timer.cancel()
        await asyncio.gather(*timers, return_exceptions=True)

    async def _begin_capture(
        self,
        *,
        user_id: str,
        group_id: str,
        source_stream: str,
        platform: str,
        initial_text: str,
        media: list[dict[str, Any]],
        reply_to: str,
        channel_pref: str,
        remind_ts: float | None,
        now: datetime,
        repeat_rule: str = "once",
        repeat_weekdays: list[int] | None = None,
        repeat_monthday: int | None = None,
        repeat_interval_hours: float | None = None,
    ) -> None:
        key = _capture_key(platform, source_stream, group_id, user_id)
        platform, source_stream, group_id, cap_uid = key
        raw_uid = normalize_user_id_for_platform(user_id, platform)
        capture = {
            "user_id": raw_uid or cap_uid,
            "group_id": group_id,
            "source_stream": source_stream,
            "platform": platform,
            "text_parts": [initial_text] if initial_text else [],
            "media": media or [],
            "reply_to": reply_to,
            "channel_pref": channel_pref,
            "remind_ts": remind_ts,
            "start_ts": now.timestamp(),
            "started_text": initial_text,
            "repeat_rule": repeat_rule,
            "repeat_weekdays": repeat_weekdays or [],
            "repeat_monthday": repeat_monthday,
            "repeat_interval_hours": repeat_interval_hours,
        }
        self._captures[key] = capture
        old = self._capture_timers.pop(key, None)
        if old and not old.done():
            old.cancel()
        timer = asyncio.create_task(self._finalize_capture(key), name=f"memo_capture_{cap_uid[:8]}")
        self._capture_timers[key] = timer
        self.ctx.logger.info("备忘收集开始：user=%s，窗口 %.0f 秒", raw_uid or cap_uid, self.config.reminder.capture_window_sec)

    def _append_capture_text(self, key: tuple[str, str, str, str], text: str) -> None:
        cap = self._captures.get(key)
        if cap and text:
            cap["text_parts"].append(text)

    def _append_capture_media(self, key: tuple[str, str, str, str], media: list[dict[str, Any]]) -> None:
        cap = self._captures.get(key)
        if cap and media:
            cap["media"].extend(media)

    async def _finalize_capture(self, key: tuple[str, str, str, str]) -> None:
        try:
            await asyncio.sleep(self.config.reminder.capture_window_sec)
        except asyncio.CancelledError:
            return
        cap = self._captures.pop(key, None)
        self._capture_timers.pop(key, None)
        if cap is None or not self.config.plugin.enabled:
            return
        user_id = cap["user_id"]
        now = datetime.now()
        full_text = "\n".join(p for p in cap["text_parts"] if p).strip() or cap.get("started_text") or ""
        remind_ts = cap.get("remind_ts")
        rule, days, monthday, interval_hours = extract_repeat_parts(detect_repeat_from_text(full_text))
        if rule == "once":
            rule = cap.get("repeat_rule", "once")
            days = cap.get("repeat_weekdays", [])
            monthday = cap.get("repeat_monthday")
            interval_hours = cap.get("repeat_interval_hours")
        if remind_ts is None:
            extracted = await self._extract_reminder_from_text(full_text, now)
            task_text, remind_ts = extracted
            rule = getattr(extracted, "repeat_rule", rule)
            days = getattr(extracted, "repeat_weekdays", days)
            monthday = getattr(extracted, "repeat_monthday", monthday)
            interval_hours = getattr(extracted, "repeat_interval_hours", interval_hours)
        else:
            task_text = full_text
        task, reject = await self._create_task(
            user_id=user_id,
            group_id=cap.get("group_id", ""),
            source_stream=cap.get("source_stream", ""),
            platform=cap.get("platform", "qq"),
            task_text=task_text,
            remind_ts=remind_ts,
            channel_pref=cap.get("channel_pref", "auto"),
            media=cap.get("media", []),
            reply_to=cap.get("reply_to", ""),
            now=now,
            repeat_rule=rule,
            repeat_weekdays=days,
            repeat_monthday=monthday,
            repeat_interval_hours=interval_hours,
        )
        await self._announce_result(cap.get("source_stream", ""), user_id, task, reject)

    # ==================== 输出语句分割与确认发送 ====================

    async def _split_reply_text(self, text: str) -> list[str]:
        if not text:
            return [""]
        try:
            enable_post = bool(await self.ctx.config.get("response_post_process.enable_response_post_process", True))
            enable_split = bool(await self.ctx.config.get("response_splitter.enable", True))
        except Exception:
            enable_post, enable_split = True, True
        if not enable_post or not enable_split:
            return [text]
        try:
            max_split_num = max(1, int(await self.ctx.config.get("response_splitter.max_split_num", 3)))
        except Exception:
            max_split_num = 3
        try:
            max_length = max(1, int(await self.ctx.config.get("response_splitter.max_length", 512)))
        except Exception:
            max_length = 512
        if len(text) > max_length * 2:
            return [text]
        segments = self._split_into_sentence_segments(text)
        if not segments:
            return [text]
        if len(text) <= 40 and len(segments) > 1:
            return [text]
        return self._merge_segments_to_max_count(segments, max_split_num) or [text]

    async def _send_text_split(self, text: str, stream_id: str) -> None:
        if not text or not stream_id:
            return
        for part in await self._split_reply_text(text):
            if part.strip():
                result = await self.ctx.send.text(part, stream_id, return_details=True)
                self._require_sent(result)

    def _require_sent(self, result: Any) -> None:
        if result is not True and not (isinstance(result, dict) and result.get("sent") is True):
            raise RuntimeError("平台未确认消息发送成功")
        if isinstance(result, dict) and result.get("post_delivery_errors"):
            try:
                logger = self.ctx.logger
            except (AttributeError, RuntimeError):
                return
            logger.warning(
                "备忘消息已送达，但后续处理异常：message_id=%s，post_delivery_errors=%s",
                result.get("message_id"),
                result["post_delivery_errors"],
            )

    async def _announce_result(self, stream_id: str, user_id: str, task: dict[str, Any] | None, reject: str) -> None:
        if not stream_id:
            return
        try:
            if task:
                ack = self.config.reminder.ack_template or "好，我知道了～到点（{time}）提醒你。"
                remind_str = datetime.fromtimestamp(float(task["remind_at"])).strftime("%Y-%m-%d %H:%M")
                text = ack.format(task=task.get("task_text", "")[:60], time=remind_str)
            else:
                text = reject or "没记下来，再试试？"
            await self._send_text_split(text, stream_id)
            if task and task.get("media"):
                await self._send_task_media(task, stream_id)
        except Exception as exc:
            self.ctx.logger.warning("备忘确认发送失败：%s", exc)

    # ==================== 媒体保存与读取 ====================

    async def _save_media_for_task(self, task_id: str, media: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return await save_media_for_task(self._data_dir(), task_id, media, self.config.storage.max_media_mb, self.ctx.logger)

    def _delete_task_media(self, task: dict[str, Any]) -> None:
        delete_task_media(self._data_dir(), task)

    async def _impl_hook_receive(self, **kwargs: Any) -> dict[str, Any] | None:
        if not self.config.plugin.enabled:
            return None
        message = kwargs.get("message") or {}
        if not isinstance(message, dict) or message.get("is_notify"):
            return None
        processed = str(message.get("processed_plain_text") or "").strip()
        if processed and is_memo_command(processed):
            return None
        user_text = message_input_text(message) or processed
        body = re.sub(r"^(?:@\S+\s+)+", "", user_text)
        if is_memo_command(body) or re.match(r"^(?:/+\s*备忘|备忘(?:开关|查|删|暂停|恢复|管理|清理))", body):
            return None
        if await self._is_bot_message(message):
            return None

        raw_user = self._extract_user(message)
        key = _capture_key(
            self._extract_platform(message),
            self._extract_stream(message),
            self._extract_group(message),
            raw_user,
        )
        platform, stream_id, group_id, cap_uid = key
        if not cap_uid or not stream_id:
            return None
        user_id = normalize_user_id_for_platform(raw_user, platform) or cap_uid

        text = message_text(message)
        now = datetime.now()
        cap = self._captures.get(key)
        if (
            cap is not None
            and cap.get("platform") == platform
            and cap.get("source_stream") == stream_id
            and cap.get("group_id") == group_id
            and extract_plain_id(cap.get("user_id")) == cap_uid
            and now.timestamp() - float(cap.get("start_ts") or 0) < self.config.reminder.capture_window_sec
        ):
            media = await self._collect_media_with_reply(message)
            if (
                not self.config.plugin.enabled
                or self._captures.get(key) is not cap
                or datetime.now().timestamp() - float(cap.get("start_ts") or 0) >= self.config.reminder.capture_window_sec
            ):
                return None
            if text:
                self._append_capture_text(key, text)
            if media:
                self._append_capture_media(key, media)
            return {"action": "abort"}

        mentioned = bool(message.get("is_at") or message.get("is_mentioned"))
        is_private = not group_id
        if not mentioned and not is_private:
            bot_ids = await self._get_bot_ids_for_platform(platform)
            if not any(normalize_user_id_for_platform(target, platform) in bot_ids for target in message_at_ids(message)):
                return None

        intent = await self._parse_intent(text or "[无文本]", now)
        is_task, task_text, remind_ts, llm_channel = intent
        rule, days, monthday, interval_hours = extract_repeat_parts(detect_repeat_from_text(text))
        final_rule = getattr(intent, "repeat_rule", rule)
        final_days = getattr(intent, "repeat_weekdays", days)
        final_monthday = getattr(intent, "repeat_monthday", monthday)
        final_interval = getattr(intent, "repeat_interval_hours", interval_hours)
        if not is_task:
            self.ctx.logger.debug("艾特消息非备忘任务，忽略：user=%s", user_id)
            return None
        channel_pref = llm_channel or self._detect_channel_pref(task_text or text)
        self.ctx.logger.info(
            "备忘：识别为任务 user=%s remind_ts=%s channel=%s repeat=%s 文本=%s",
            user_id, remind_ts, channel_pref, final_rule, (task_text or text)[:40],
        )

        media = await self._collect_media_with_reply(message)
        if remind_ts is not None and not media:
            task, reject = await self._create_task(
                user_id=user_id,
                group_id=group_id,
                source_stream=stream_id,
                platform=platform,
                task_text=task_text,
                remind_ts=remind_ts,
                channel_pref=channel_pref,
                media=[],
                reply_to=message_reply_id(message),
                now=now,
                repeat_rule=final_rule,
                repeat_weekdays=final_days,
                repeat_monthday=final_monthday,
                repeat_interval_hours=final_interval,
            )
            await self._announce_result(stream_id, user_id, task, reject)
            return {"action": "abort"}

        await self._begin_capture(
            user_id=user_id,
            group_id=group_id,
            source_stream=stream_id,
            platform=platform,
            initial_text=task_text or text,
            media=media,
            reply_to=message_reply_id(message),
            channel_pref=channel_pref,
            remind_ts=remind_ts,
            now=now,
            repeat_rule=final_rule,
            repeat_weekdays=final_days,
            repeat_monthday=final_monthday,
            repeat_interval_hours=final_interval,
        )
        return {"action": "abort"}

    async def _load_image_base64_by_hash(self, hashv: str) -> str:
        try:
            result = await self.ctx.call_capability("image.get_by_hash", hash=hashv)
            if isinstance(result, dict):
                image = result.get("image") if isinstance(result.get("image"), dict) else result
                b64 = str(image.get("base64") or "").strip()
                if b64:
                    return b64
        except Exception as exc:
            self.ctx.logger.debug("通过 image.get_by_hash 读取图片失败，回退本地图片目录：%s", exc)

        def _read_legacy() -> str:
            host_images = self._data_dir().parent.parent / "images"
            for ext in _IMAGE_EXTS:
                p = host_images / f"{hashv}{ext}"
                if p.is_file():
                    try:
                        return base64.b64encode(p.read_bytes()).decode("ascii")
                    except OSError:
                        return ""
            return ""

        return await asyncio.to_thread(_read_legacy)

    async def _collect_media_segments(self, message: Any) -> list[dict[str, Any]]:
        media: list[dict[str, Any]] = []
        for seg in message_media_segments(message):
            t = seg_type(seg)
            if t == "image":
                b64 = _b64_decode_any(seg)
                if not b64:
                    hashv = str(seg_field(seg, "binary_hash", "hash")).strip().lower()
                    if hashv:
                        b64 = await self._load_image_base64_by_hash(hashv)
                if b64:
                    media.append({"kind": "image", "data": b64, "name": str(seg_field(seg, "name"))})
            elif t == "file":
                file_ref = str(seg_field(seg, "file_ref") or "").strip()
                url = str(seg_field(seg, "url") or "").strip()
                media.append({
                    "kind": "file",
                    "file_ref": file_ref or url,
                    "url": url,
                    "name": str(seg_field(seg, "name", "file", "file_name", "filename") or "附件"),
                    "mime": str(seg_field(seg, "mime_type", "mimeType") or "").strip(),
                    "size": seg_field(seg, "size", "file_size") or "",
                })
        return media

    async def _collect_media_with_reply(self, message: Any) -> list[dict[str, Any]]:
        media = await self._collect_media_segments(message)
        reply_id = message_reply_id(message)
        if reply_id:
            try:
                quoted = await self.ctx.message.get_by_id(
                    reply_id,
                    stream_id=self._extract_stream(message),
                    include_binary_data=True,
                )
                if isinstance(quoted, dict):
                    quoted_media = await self._collect_media_segments(quoted)
                    seen_data = {m.get("data")[:64] for m in media if m.get("kind") == "image" and m.get("data")}
                    seen_ref = {m.get("file_ref") for m in media if m.get("kind") == "file"}
                    for m in quoted_media:
                        if m.get("kind") == "image" and m.get("data") and m["data"][:64] in seen_data:
                            continue
                        if m.get("kind") == "file" and m.get("file_ref") in seen_ref:
                            continue
                        media.append(m)
            except Exception as exc:
                self.ctx.logger.debug("读取引用消息媒体失败：%s", exc)
        return media
