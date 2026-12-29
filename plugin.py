"""个人备忘助手插件（MaiBot v2 SDK 插件）

功能概述：
- 用户艾特 bot 或发送 ``/备忘 <要求>`` 指令，创建一条定时备忘任务（支持单次/每日/工作日/每周/每月/固定间隔）。
- 艾特 bot 时先用回复模型识别是否为备忘任务，再由规划模型分析时间、内容与重复方式；``/备忘`` 指令直接创建。
- 支持收集窗口多条补充、引用消息上下文、图片/文件附件持久化与自动退避重试。
- 到期后结合人设三件套生成真人化提醒，支持私聊不可用时转群聊并附提示。
- 配套 WebUI 管理页（支持搜索筛选、快捷时间、编辑、暂停恢复、失败重试、附件预览、JSON 备份导入导出与安全清理）。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, ClassVar

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder, ToolParameterInfo, ToolParamType

from .personal_assistant_core.capture import CaptureMixin
from .personal_assistant_core.commands import COMMAND_PATTERNS, CommandsMixin
from .personal_assistant_core.config import (
    SUPPORTED_CONFIG_VERSION,
    AdminSectionConfig,
    MemoConfig,
    PluginSectionConfig,
    PromptSectionConfig,
    ReminderSectionConfig,
    StorageSectionConfig,
    _CMD_DENIED_MSG,
    _DEFAULT_CAPTURE_WINDOW,
    _DEFAULT_POLL_INTERVAL,
    _DEFAULT_REJECT_MESSAGE,
    _HINT_WORDS,
    _IMAGE_EXTS,
    _IMAGE_MAGIC,
    _STATUS_DONE,
    _STATUS_FAILED,
    _STATUS_PENDING,
    _STATUS_REJECTED,
)
from .personal_assistant_core.message_utils import (
    _b64_decode_any,
    _capture_key,
    extract_plain_id,
    matches_admin,
    message_at_ids,
    message_media_segments,
    message_reply_id,
    message_text,
    normalize_platform,
    normalize_user_id_for_platform,
    parse_size_bytes,
    same_user_identity,
    sanitize_error_text,
    seg_data,
    seg_field,
    seg_target_id,
    seg_type,
    sniff_image_ext,
)
from .personal_assistant_core.scheduler import SchedulerMixin
from .personal_assistant_core.splitter import (
    _is_english_letter,
    _merge_segments_to_max_count,
    _split_into_sentence_segments,
)
from .personal_assistant_core.storage import (
    delete_task_media,
    load_tasks,
    save_media_for_task,
    save_tasks,
)
from .personal_assistant_core.time_parser import (
    ReminderResult,
    _format_reminder_time,
    _parse_cn_number,
    _parse_remind_at,
    _reminder_deadline,
    _safe_remind_at,
    compute_next_remind_at,
    detect_repeat_from_text,
    extract_repeat_parts,
    format_repeat_label,
    normalize_interval_hours,
    normalize_monthday,
    normalize_repeat_rule,
    normalize_repeat_weekdays,
    repeat_fields,
)
from .personal_assistant_core.web_api import WebApiMixin


class PersonalAssistantPlugin(WebApiMixin, SchedulerMixin, CaptureMixin, CommandsMixin, MaiBotPlugin):
    """个人备忘助手。"""

    config_model = MemoConfig
    config_reload_subscriptions: ClassVar[tuple[str, ...]] = ("bot",)

    def __init__(self) -> None:
        super().__init__()
        self._plugin_dir = os.path.dirname(os.path.abspath(__file__))
        self._tasks: list[dict[str, Any]] = []
        self._invalid_reminder_ids: set[str] = set()
        self._tasks_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._scheduler_task: asyncio.Task | None = None
        # 按平台、消息流、群号、用户隔离收集内容和定时器。
        self._captures: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._capture_timers: dict[tuple[str, str, str, str], asyncio.Task] = {}
        self._bot_ids_cache: set[str] | None = None
        self._bot_ids_by_platform_cache: dict[str, set[str]] | None = None
        self._bot_ids_generation: int = 0
        self._personality_cache: dict[str, str] | None = None
        self._reject_logged = False

    # ==================== 生命周期 ====================

    async def on_load(self) -> None:
        data_dir = self._data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "media").mkdir(parents=True, exist_ok=True)
        await self._load_tasks()
        self._bot_ids_generation += 1
        self._bot_ids_cache = None
        self._bot_ids_by_platform_cache = None
        self._personality_cache = None
        if self.config.plugin.enabled:
            self._start_scheduler()
        self.ctx.logger.info(
            "个人备忘助手已加载：待办 %d 条，时间上限 %.1f 小时，收集窗口 %.0f 秒",
            len([t for t in self._tasks if t.get("status") == _STATUS_PENDING]),
            self.config.reminder.max_delay_hours,
            self.config.reminder.capture_window_sec,
        )

    async def on_unload(self) -> None:
        await self._clear_captures()
        await self._stop_scheduler()
        await self._save_tasks()
        self.ctx.logger.info("个人备忘助手已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        del config_data, version
        if scope == "self":
            self.ctx.logger.info("备忘助手配置已更新")
            if self.config.plugin.enabled and self._scheduler_task is None:
                self._start_scheduler()
            elif not self.config.plugin.enabled:
                await self._clear_captures()
                await self._stop_scheduler()
        elif scope == "bot":
            self._personality_cache = None
            self._bot_ids_generation += 1
            self._bot_ids_cache = None
            self._bot_ids_by_platform_cache = None

    # ==================== 路径与持久化 ====================

    def _data_dir(self) -> Path:
        return Path(self.ctx.paths.data_dir)

    def _tasks_path(self) -> Path:
        return self._data_dir() / "tasks.json"

    def _media_dir(self, task_id: str) -> Path:
        return self._data_dir() / "media" / task_id

    async def _load_tasks(self) -> None:
        self._invalid_reminder_ids.clear()
        self._tasks = load_tasks(self._data_dir(), self.ctx.logger)
        for task in self._tasks:
            task.update(repeat_fields(task))
            if task.get("status") == "sending":
                task["status"] = _STATUS_PENDING

    async def _save_tasks(self) -> None:
        async with self._save_lock:
            snapshot = []
            for task in self._tasks:
                item = dict(task)
                item.update(repeat_fields(item))
                if _safe_remind_at(item.get("remind_at")) is None:
                    item["remind_at"] = None
                snapshot.append(item)
            await asyncio.to_thread(save_tasks, self._data_dir(), snapshot, self.ctx.logger)

    # ==================== 全局配置读取 ====================

    async def _get_bot_ids_for_platform(self, platform: str) -> set[str]:
        if self._bot_ids_by_platform_cache is None:
            if self._bot_ids_cache is not None:
                return self._bot_ids_cache
            generation = self._bot_ids_generation
            ids: dict[str, set[str]] = {}
            try:
                primary_platform = normalize_platform(await self.ctx.config.get("bot.platform", "qq"))
                account = normalize_user_id_for_platform(await self.ctx.config.get("bot.qq_account", ""), primary_platform)
                if account and account != "0":
                    ids[primary_platform] = {account}
            except Exception as exc:
                self.ctx.logger.debug("读取机器人主平台账号失败：%s", exc)
            try:
                platforms = await self.ctx.config.get("bot.platforms", [])
                for item in platforms or []:
                    if not isinstance(item, str) or ":" not in item:
                        continue
                    source, user_id = item.split(":", 1)
                    if not source.strip():
                        continue
                    source = normalize_platform(source)
                    user_id = normalize_user_id_for_platform(user_id, source)
                    if user_id and user_id != "0":
                        ids.setdefault(source, set()).add(user_id)
            except Exception as exc:
                self.ctx.logger.debug("读取 bot.platforms 失败：%s", exc)
            if self._bot_ids_cache is not None:
                return self._bot_ids_cache
            if self._bot_ids_generation != generation:
                return set()
            self._bot_ids_by_platform_cache = ids
        return self._bot_ids_by_platform_cache.get(normalize_platform(platform), set())

    async def _get_persona_styles(self) -> dict[str, str]:
        """读取 bot 人设三件套：人格设定、行为风格、表达风格。"""
        if self._personality_cache is None:
            styles: dict[str, str] = {}
            for key, field in (
                ("personality.personality", "personality"),
                ("personality.behavior_style", "behavior_style"),
                ("personality.reply_style", "reply_style"),
            ):
                try:
                    value = await self.ctx.config.get(key, "")
                    styles[field] = str(value or "").strip()
                except Exception as exc:
                    self.ctx.logger.warning("读取人设 %s 失败：%s", key, exc)
                    styles[field] = ""
            self._personality_cache = styles
        return self._personality_cache

    def _is_admin(self, user_id: str, platform: str = "") -> bool:
        return matches_admin(self.config.admin.admin_ids or [], user_id, platform)

    # ==================== WebUI 私有 API ====================

    @API("memo_web_list", version="1")
    async def web_list_tasks(self, query: str = "", status: str = "pending", repeat: str = "all") -> dict[str, Any]:
        return await self._impl_web_list_tasks(query=query, status=status, repeat=repeat)

    @API("memo_web_create", version="1")
    async def web_create_task(self, payload: str) -> dict[str, Any]:
        return await self._impl_web_create_task(payload=payload)

    @API("memo_web_update", version="1")
    async def web_update_task(self, task_id: str, payload: str) -> dict[str, Any]:
        return await self._impl_web_update_task(task_id=task_id, payload=payload)

    @API("memo_web_toggle_pause", version="1")
    async def web_toggle_pause(self, task_id: str) -> dict[str, Any]:
        return await self._impl_web_toggle_pause(task_id=task_id)

    @API("memo_web_retry", version="1")
    async def web_retry_task(self, task_id: str) -> dict[str, Any]:
        return await self._impl_web_retry_task(task_id=task_id)

    @API("memo_web_export", version="1")
    async def web_export_tasks(self) -> dict[str, Any]:
        return await self._impl_web_export_tasks()

    @API("memo_web_import", version="1")
    async def web_import_tasks(self, payload: str) -> dict[str, Any]:
        return await self._impl_web_import_tasks(payload=payload)

    @API("memo_web_media", version="1")
    async def web_media(self, task_id: str) -> dict[str, Any]:
        return await self._impl_web_media(task_id=task_id)

    @API("memo_web_cleanup", version="1")
    async def web_cleanup_tasks(self, scope: str = "finished") -> dict[str, Any]:
        return await self._impl_web_cleanup_tasks(scope=scope)

    @API("memo_web_delete", version="1")
    async def web_delete_task(self, task_id: str) -> dict[str, Any]:
        return await self._impl_web_delete_task(task_id=task_id)

    @API("memo_web_cancel", version="1")
    async def web_cancel_task(self, task_id: str) -> dict[str, Any]:
        return await self._impl_web_cancel_task(task_id=task_id)

    # ==================== Hook ====================

    @HookHandler(
        "chat.receive.after_process",
        name="memo_at_command_rewrite",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def memo_at_command_rewrite(self, **kwargs: Any) -> dict[str, Any] | None:
        return await self._impl_at_command_rewrite(**kwargs)

    @HookHandler(
        "chat.receive.after_process",
        name="memo_at_capture",
        mode=HookMode.BLOCKING,
        order=HookOrder.NORMAL,
        error_policy=ErrorPolicy.SKIP,
    )
    async def hook_receive(self, **kwargs: Any) -> dict[str, Any] | None:
        return await self._impl_hook_receive(**kwargs)

    # ==================== 指令 ====================

    @Command(
        "memo_create",
        description="创建一条备忘任务（如：/备忘 一小时后提醒我喝水）",
        pattern=COMMAND_PATTERNS["memo_create"],
        aliases=[],
    )
    async def cmd_create(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_create(**kwargs)

    @Command(
        "memo_switch",
        description="全局开关备忘插件（仅超级管理员）",
        pattern=COMMAND_PATTERNS["memo_switch"],
        aliases=[],
    )
    async def cmd_switch(self, state: Any = None, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_switch(state=state, **kwargs)

    @Command(
        "memo_list",
        description="查看自己的备忘任务",
        pattern=COMMAND_PATTERNS["memo_list"],
        aliases=[],
    )
    async def cmd_list(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_list(**kwargs)

    async def cmd_delete_text(self, task_id: str, **kwargs: Any) -> tuple[bool, str, int]:
        return await self.cmd_delete(task_id=task_id, **kwargs)

    @Command(
        "memo_pause",
        description="暂停或恢复周期备忘（/备忘暂停 <id> 或 /备忘恢复 <id>）",
        pattern=COMMAND_PATTERNS["memo_pause"],
        aliases=[],
    )
    async def cmd_toggle_pause(self, task_id: str = "", action: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_toggle_pause(task_id=task_id, action=action, **kwargs)

    @Command(
        "memo_delete",
        description="取消自己的备忘任务（/备忘删 <id>）",
        pattern=COMMAND_PATTERNS["memo_delete"],
        aliases=[],
    )
    async def cmd_delete(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_delete(**kwargs)

    @Command(
        "memo_admin_all",
        description="查看所有用户的备忘任务（仅超级管理员）",
        pattern=COMMAND_PATTERNS["memo_admin_all"],
        aliases=[],
    )
    async def cmd_admin_all(self, **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_admin_all(**kwargs)

    @Command(
        "memo_admin_clean",
        description="清理过期或全部备忘任务（仅超级管理员）",
        pattern=COMMAND_PATTERNS["memo_admin_clean"],
        aliases=[],
    )
    async def cmd_admin_clean(self, _scope: str = "", **kwargs: Any) -> tuple[bool, str, int]:
        return await self._impl_cmd_admin_clean(_scope=_scope, **kwargs)

    # ==================== Tool：暴露给 LLM 的辅助能力 ====================

    @Tool(
        "reminder_list_mine",
        description="查看当前用户自己设置的待办/暂停/失败备忘任务列表（返回任务 id、内容、时间、状态与重复规则）",
        parameters=[
            ToolParameterInfo(name="stream_id", param_type=ToolParamType.STRING, description="当前聊天流 ID", required=True),
        ],
    )
    async def tool_list_mine(self, stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        return await self._impl_tool_list_mine(stream_id=stream_id, **kwargs)

    @Tool(
        "reminder_cancel",
        description="取消当前用户的一条待办/暂停/失败备忘任务（按任务 id 前 8 位）",
        parameters=[
            ToolParameterInfo(name="task_id", param_type=ToolParamType.STRING, description="任务 id（前 8 位）", required=True),
            ToolParameterInfo(name="stream_id", param_type=ToolParamType.STRING, description="当前聊天流 ID", required=True),
        ],
    )
    async def tool_cancel(self, task_id: str = "", stream_id: str = "", **kwargs: Any) -> dict[str, Any]:
        return await self._impl_tool_cancel(task_id=task_id, stream_id=stream_id, **kwargs)

    @Tool(
        "reminder_toggle_pause",
        description="暂停或恢复当前用户的一条周期备忘任务（按任务 id 前 8 位，action 可选 pause/resume/toggle）",
        parameters=[
            ToolParameterInfo(name="task_id", param_type=ToolParamType.STRING, description="任务 id（前 8 位）", required=True),
            ToolParameterInfo(name="action", param_type=ToolParamType.STRING, description="操作：pause、resume 或 toggle", required=False),
            ToolParameterInfo(name="stream_id", param_type=ToolParamType.STRING, description="当前聊天流 ID", required=True),
        ],
    )
    async def tool_toggle_pause(
        self, task_id: str = "", action: str = "toggle", stream_id: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        return await self._impl_tool_toggle_pause(task_id=task_id, action=action, stream_id=stream_id, **kwargs)


# ==================== 插件入口 ====================


def create_plugin() -> PersonalAssistantPlugin:
    return PersonalAssistantPlugin()
