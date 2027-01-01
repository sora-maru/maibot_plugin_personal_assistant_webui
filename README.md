# 个人备忘助手 WebUI

当前版本 **1.7.2**。基于 [LDrumDusk/maibot_personal_assistant](https://github.com/LDrumDusk/maibot_personal_assistant) 派生重构，保留原作者 MIT 许可与署名。

通过艾特麦麦或 `/备忘 一小时后提醒我喝水` 创建定时提醒，到期由回复模型结合人设生成自然提醒，支持图片和文件附件。WebUI 沿用 MaiBot 登录态，不开放独立端口。

## 安装与兼容

- 插件 ID：`github.sora-maru.personal-assistant-webui`；Python **3.12+**。
- 推荐 MaiBot **v1.5.1** / WebUI **1.10.13** / Plugin SDK **v2.25.0**。
- 清单范围：Host **1.4.9–1.5.99**、SDK **2.23.0–2.99.99**。更新时保留原配置和数据目录；`plugin.config_version = "1.0.0"` 不变，旧配置与旧 `repeat_daily` 任务自动兼容。不要同时启用原版插件。

## 周期、重试与 WebUI 管理

支持 **单次、每日、工作日（周一至周五）、每周指定日期、每月指定日期（短月自动对齐月底且次月不漂移）、固定间隔（0.5–8760 小时）**。聊天可说“每天”“每个工作日”“每周一、三、五”“每月15号”“每月月底”“每隔3小时”等；收集窗口按平台、消息流、群组和用户四元组隔离。

- **单次历史保留与退避重试**：单次发送成功后清理磁盘图片附件并保留 `done` 记录（超过 `reminder.finished_retention_hours` 自动清理）；发送失败自动按 `max_retry_count` 与 `retry_backoff_sec` 指数退避重试，超限保留 `failed` 记录、脱敏错误原因与附件，支持在 WebUI 一键重发。
- **周期顺延与暂停恢复**：周期任务完成或失败后保留附件并按服务器时区顺延，停机不逐期补发；恢复已过期的暂停周期任务自动顺延。
- **WebUI 功能**：搜索、按状态/重复方式筛选、快捷时间按钮（15分钟后 / 1小时后 / 今晚20:00 / 明早09:00）、新建与编辑（含失败任务编辑恢复）、暂停/恢复、失败一键重试、附件预览弹窗、JSON 备份导出/导入（导入自动忽略外部附件路径并校验上限）及安全清理已终结单次任务。

## 指令与权限

全部备忘指令都支持 `/命令` 和 `@机器人 命令`，例如 `/备忘查` 或 `@机器人 备忘查`。普通群聊不加 `/`、不 @机器人时不会被当作指令拦截。

| 指令 | 权限 / 行为 |
|---|---|
| `/备忘 <要求>` | 所有人，直接分析并创建（支持全部周期规则） |
| 艾特 bot / 私聊一句话 | 回复模型识别意图，规划模型提取时间与周期；群聊支持默认 60 秒收集窗口 |
| `/备忘查`、`/备忘删 <id>` | 按平台隔离查询、取消自己的待办/暂停/失败任务 |
| `/备忘暂停 <id>`、`/备忘恢复 <id>` | 暂停或恢复自己的周期任务（也暴露 `reminder_toggle_pause` 给 LLM） |
| `/备忘开关 on|off` | 管理员，全局启停；只读目录仅进程内生效。若关闭写入 `config.toml` 后重启或重载 Host，插件将处于未激活状态，需在 Host/WebUI 重新启用。 |
| `/备忘管理` | 管理员，查看所有待办 |
| `/备忘清理 [expired|all]` | 管理员，清理过期已终结单次任务或除发送中外的全部任务 |

`[admin] admin_ids` 多平台建议填 **平台:用户ID**（如 `["qq:10001", "qq_official:openid_1"]`），纯 QQ 号仍向后兼容；空列表无人拥有管理权限。

## 配置说明

所有配置分区、字段名、说明与提示均为简体中文，保留既有内部键与安全默认值：

| 配置 | 默认 / 含义 |
|---|---|
| `plugin.enabled` / `config_version` | `true` / `1.0.0` |
| `reminder.default_channel` | `auto`（原群群聊 @、原私聊私聊）；`private` 不可用时回退原群并附提示 |
| `reminder.max_delay_hours` / `web_max_delay_days` | 聊天单次上限 24 小时 / WebUI 与周期任务上限 365 天 |
| `reminder.max_retry_count` / `retry_backoff_sec` | 单次失败自动重试 2 次 / 首次退避 60 秒（逐次翻倍） |
| `reminder.finished_retention_hours` / `cleanup_interval_sec` | 已终结单次记录保留 24 小时 / 每 7200 秒自动清理（0 关闭） |
| `reminder.capture_window_sec` / `poll_interval_sec` | 收集窗口 60 秒 / 轮询间隔 1 秒（支持配置热重载） |
| `reminder.max_tasks_per_user` | 每人最多 20 条活跃/失败待办 |
| `reminder.reject_message` / `ack_template` | 自定义超限拒绝和创建确认文案 |
| `prompts.intent_parse_prompt` / `reminder_style` | 意图识别与提醒风格提示词 |
| `storage.max_media_mb` | 单附件上限 20MB（0 不限） |
| `admin.admin_ids` | 管理员列表，支持 `平台:用户ID` |

## 开发与验证

内部实现拆分在 `personal_assistant_core/` 下，经插件专属包相对导入，继续只声明 **9 项 capabilities**，全部 WebUI 绑定为私有 API。

```console
python -B tools/check_compat.py --host-root /path/to/MaiBot-v1.5.1 --sdk-root /path/to/maibot-sdk-v2.25.0 --run-tests
node tests/test_webui_browser.cjs
```

GitHub Actions 在 push、PR、手动与每周定时运行 `compatibility`（Host/SDK 契约与全套单测）和 `webui-browser`（真实 Host CSP/SDK iframe + Playwright Chromium 桌面与手机回归）。安装 ZIP 排除 `.github/`。详细验证记录与边界见 [VALIDATION.md](VALIDATION.md)。
