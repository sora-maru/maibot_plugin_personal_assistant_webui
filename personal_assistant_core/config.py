from __future__ import annotations

from typing import Any, Literal

from maibot_sdk import Field, PluginConfigBase

SUPPORTED_CONFIG_VERSION = "1.0.0"

# 图片扩展名探测
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")

# 图片魔数嗅探
_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF", ".gif"),
)

# 默认拒绝话术（超过时间上限）
_DEFAULT_REJECT_MESSAGE = "这个时间有点远啦，我最多帮你记住{limit}小时以内的事～你换个近一点的时间？"

# 默认收集窗口（秒）
_DEFAULT_CAPTURE_WINDOW = 60.0

# 默认轮询间隔（秒）
_DEFAULT_POLL_INTERVAL = 1.0

# 任务状态
_STATUS_PENDING = "pending"
_STATUS_DONE = "done"
_STATUS_REJECTED = "rejected"
_STATUS_FAILED = "failed"

# 疑似提醒关键词（艾特 bot 时优先触发 LLM 意图识别的粗筛）
_HINT_WORDS = ("提醒", "备忘", "记得", "叫我", "几点", "小时后", "分钟", "明天", "后天", "晚上", "中午", "下午", "上午", "待会", "一会儿", "等下", "之后")

# 指令权限拒绝提示
_CMD_DENIED_MSG = "你的 QQ 不在 [admin] admin_ids 中，无法使用此指令。请先由管理员在插件配置里添加。"


def _ui(label: str, hint: str = "") -> dict[str, Any]:
    extra: dict[str, Any] = {"label": label}
    if hint:
        extra["hint"] = hint
    return extra


# ==================== 配置模型 ====================


class PluginSectionConfig(PluginConfigBase):
    """插件自身配置（[plugin] 配置节）。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True,
        description="是否启用插件（超级管理员可通过 /备忘开关 修改）",
        json_schema_extra=_ui("启用插件", "插件总开关"),
    )
    config_version: str = Field(
        default=SUPPORTED_CONFIG_VERSION,
        description="配置文件的格式版本",
        json_schema_extra={**_ui("配置版本", "勿改"), "hidden": True, "disabled": True},
    )


class ReminderSectionConfig(PluginConfigBase):
    """提醒设置（[reminder] 配置节）。"""

    __ui_label__ = "提醒"
    __ui_icon__ = "bell"
    __ui_order__ = 1

    default_channel: Literal["auto", "private", "group"] = Field(
        default="auto",
        description="自动时优先在原会话提醒；指定私聊但私聊不可用时，尝试转到原群提醒。",
        json_schema_extra=_ui("默认渠道", "自动、私聊或群聊"),
    )
    max_delay_hours: float = Field(
        default=24.0,
        ge=0.1,
        le=720.0,
        description="任务时间上限（小时），超过则拒绝",
        json_schema_extra=_ui("时间上限(小时)", "最远可提醒多久，默认 24 小时"),
    )
    reject_message: str = Field(
        default=_DEFAULT_REJECT_MESSAGE,
        description="超过时间上限时的拒绝话术（支持 {limit} 占位）",
        json_schema_extra=_ui("超限拒绝话术", "含 {limit} 占位符"),
    )
    capture_window_sec: float = Field(
        default=_DEFAULT_CAPTURE_WINDOW,
        ge=5.0,
        le=600.0,
        description="艾特机器人后收集用户补充描述的时间窗口（秒）",
        json_schema_extra=_ui("收集窗口(秒)", "用户分几条消息描述任务时的等待时间"),
    )
    poll_interval_sec: float = Field(
        default=_DEFAULT_POLL_INTERVAL,
        ge=0.2,
        le=30.0,
        description="调度循环轮询间隔（秒）",
        json_schema_extra=_ui("轮询间隔(秒)", "勿设过小"),
    )
    cleanup_interval_sec: float = Field(
        default=7200.0,
        ge=0.0,
        le=604800.0,
        description="定时清理过期备忘任务的间隔（秒），0 表示不自动清理",
        json_schema_extra=_ui("清理间隔(秒)", "默认 7200（2小时）；0=关闭自动清理"),
    )
    web_max_delay_days: float = Field(default=365.0, ge=1.0, le=3650.0, description="网页提醒和聊天周期任务首次触发的时间上限（天）", json_schema_extra=_ui("长程提醒上限（天）", "默认 365 天"))
    finished_retention_hours: float = Field(default=24.0, ge=0.0, le=720.0, description="单次任务终结后的保留时长（小时）", json_schema_extra=_ui("终结记录保留（小时）", "默认 24 小时"))
    max_retry_count: int = Field(default=2, ge=0, le=5, description="单次任务发送失败后的自动重试次数", json_schema_extra=_ui("自动重试次数", "默认 2 次"))
    retry_backoff_sec: float = Field(default=60.0, ge=5.0, le=3600.0, description="首次自动重试等待秒数，后续逐次翻倍", json_schema_extra=_ui("首次重试等待（秒）", "默认 60 秒"))
    max_tasks_per_user: int = Field(
        default=20,
        ge=1,
        le=200,
        description="单个用户最多可同时存在的待办任务数",
        json_schema_extra=_ui("每人任务上限", "防止刷屏"),
    )
    ack_template: str = Field(
        default="好，我知道了～到点（{time}）提醒你。",
        description="任务创建成功后的确认文案（支持 {task} {time} 占位；默认不含 {task} 以免复述任务）",
        json_schema_extra=_ui("创建确认文案", "占位符 {task} {time}"),
    )


class PromptSectionConfig(PluginConfigBase):
    """提示词配置（[prompts] 配置节）。"""

    __ui_label__ = "提示词"
    __ui_icon__ = "sparkles"
    __ui_order__ = 2

    intent_parse_prompt: str = Field(
        default=(
            "用户艾特了机器人，可能是要发布一个备忘/提醒任务，也可能只是聊天。\n"
            "请判断这是否是一条备忘任务（是否在请求机器人记下某事并在将来提醒）。\n"
            "同时判断用户是否明确指定了提醒渠道：未指定=0，群聊=1，私聊=2。\n"
            "只返回一个 JSON 对象，不要输出其他文字：\n"
            '{"is_task": true/false, "channel": 0/1/2}'
        ),
        description=(
            "艾特机器人时的任务意图识别提示词（回复模型）。渠道编号：0 为未指定，1 为群聊，2 为私聊。"
            "指定私聊但私聊不可用时，尝试转到原群提醒。"
        ),
        json_schema_extra=_ui("意图识别提示词", "回复模型判断是否需要创建备忘任务，并识别提醒渠道"),
    )
    reminder_style: str = Field(
        default=(
            "你是在提醒用户他的备忘任务。请严格依据下方给出的【人格设定】【行为风格】【表达风格】"
            "来组织提醒的语气和口吻，像真人朋友一样自然，不要像系统通知，"
            "不要编造任务内容之外的信息。"
        ),
        description="到期提醒的真人化风格提示词",
        json_schema_extra=_ui("提醒风格提示词", "叠加在人设三件套之上；留空则仅依据人设"),
    )


class StorageSectionConfig(PluginConfigBase):
    """存储设置（[storage] 配置节）。"""

    __ui_label__ = "存储"
    __ui_icon__ = "database"
    __ui_order__ = 3

    max_media_mb: float = Field(
        default=20.0,
        ge=0.0,
        le=1024.0,
        description="单个图片/文件附件大小上限（MB），0 表示不限制",
        json_schema_extra=_ui("附件大小上限(MB)", "超过的图片/文件不会被保存为任务附件"),
    )


class AdminSectionConfig(PluginConfigBase):
    """管理员设置（[admin] 配置节）。"""

    __ui_label__ = "管理员"
    __ui_icon__ = "shield"
    __ui_order__ = 4

    admin_ids: list[str] = Field(
        default_factory=list,
        description="管理员列表；多平台建议填写 平台:用户ID（如 qq:10001、qq_official:openid_1），纯 QQ 号仍向后兼容",
        json_schema_extra=_ui("管理员标识", "多平台建议填 平台:用户ID（如 qq:10001）；纯 QQ 号兼容；空=无人能用"),
    )


class MemoConfig(PluginConfigBase):
    """插件配置根模型。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    reminder: ReminderSectionConfig = Field(default_factory=ReminderSectionConfig)
    prompts: PromptSectionConfig = Field(default_factory=PromptSectionConfig)
    storage: StorageSectionConfig = Field(default_factory=StorageSectionConfig)
    admin: AdminSectionConfig = Field(default_factory=AdminSectionConfig)
