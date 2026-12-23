# 个人备忘助手 WebUI

当前版本 **1.6.0**。基于 [LDrumDusk/maibot_personal_assistant](https://github.com/LDrumDusk/maibot_personal_assistant) 修改，保留原作者 MIT 许可与署名。

通过艾特麦麦或 `/备忘 一小时后提醒我喝水` 创建定时提醒，到期由回复模型结合人设生成自然提醒，支持图片和文件附件。WebUI 沿用 MaiBot 登录态，不开放独立端口。

## 安装与兼容

- 插件 ID：`github.sora-maru.personal-assistant-webui`；Python **3.12+**。
- 推荐 MaiBot **v1.5.0** / WebUI **1.10.12** / Plugin SDK **v2.24.0**。
- 清单范围：Host **1.4.9–1.5.99**、SDK **2.23.0–2.24.99**。MaiBot 1.5.0 本身要求 SDK ≥2.24.0，旧 SDK 组合仅验证插件契约，不能据此降级宿主依赖。
- 更新时保留原配置和数据目录；`plugin.config_version = "1.0.0"` 不变。旧 `repeat_daily` 任务自动兼容，无需手动迁移。不要同时启用原版插件。

## 周期与任务管理

支持 **单次、每日、工作日（周一至周五）、每周指定日期**。聊天可说“每天”“每个工作日”“每周一”“每逢周三五”“每星期日”，规划模型也可返回周期字段。收集窗口仍按平台、消息流、群组和用户四元组隔离；不同会话的补充文字和附件不会串入。

WebUI 可新增、编辑、删除、搜索，按状态或重复类型筛选。每周表单勾选周一至周日，列表显示易读周期标签。

- 首次时间及编辑时间都受 `reminder.max_delay_hours` 限制；待提醒、发送中、暂停中的任务均计入创建数量上限。
- 周期任务成功或失败后保留附件，以服务器本地时区的原时分秒顺延到下一个未来日期；停机错过的多期不会逐期补发。单次任务处理后删除记录和附件。
- 周期任务可暂停/恢复；暂停时不发送。恢复过期任务时直接顺延，不立即补发旧提醒。无效时间须先编辑修复。
- 待提醒和已暂停任务可编辑；发送中、已终结任务不可编辑。发送中不可删除。
- “清理已终结”先显示页面内确认弹窗，仅删除已完成/失败/已取消的单次任务及附件，绝不删除待提醒、发送中、已暂停或周期任务。私有 API 的 `expired` 范围还要求时间已到。
- 浏览器按本地时区输入；周期按服务器时区计算。两端均为 Asia/Shanghai 时保持北京时间。

## 指令与权限

| 指令 | 权限 / 行为 |
|---|---|
| `/备忘 <要求>` | 所有人，直接分析并创建 |
| 艾特 bot / 私聊一句话 | 回复模型识别意图，再由规划模型分析；群聊支持默认 60 秒收集窗口 |
| `/备忘查`、`/备忘删 <id>` | 查询、取消自己的待办 |
| `/备忘开关 on|off` | 管理员，全局启停 |
| `/备忘管理` | 管理员，查看所有待办 |
| `/备忘清理 [expired|all]` | 管理员，清理过期或全部；这是明确的管理指令，不等于 WebUI 的安全批量清理 |

`[admin] admin_ids` 多平台建议填 **平台:用户ID**，如 `["qq:10001", "qq_official:openid_1"]`，按平台和用户精确匹配；纯 QQ 号 `"10001"` 仍兼容按用户 ID 匹配。空列表无人有管理权限。其他连接器需填真实平台及用户/群组 ID。

`/备忘开关` 尝试写插件安装目录下的 **config.toml**，不写 Host 配置。若安装目录只读，日志和回复会提示写入失败，仅当前进程内生效；重启后恢复磁盘配置。运行任务数据始终使用 Host 分配的插件 `data_dir`，不要求安装目录可写。要持久化开关，请使插件 config.toml 可写或通过宿主配置管理修改。

## 配置与附件

所有配置的分区、名称、说明和提示均为简体中文，内部键与默认值保持原样：

| 配置 | 默认 / 含义 |
|---|---|
| `plugin.enabled` / `config_version` | `true` / `1.0.0` |
| `reminder.default_channel` | `auto`：原群群聊 @、原私聊私聊；`private` 不可用时回退原群 |
| `reminder.max_delay_hours` / `max_tasks_per_user` | 24 小时 / 每人 20 条 |
| `reminder.capture_window_sec` / `poll_interval_sec` | 60 / 1 秒 |
| `reminder.cleanup_interval_sec` | 7200 秒，0 关闭；仅清理已过期终结单次任务 |
| `reminder.reject_message` / `ack_template` | 自定义拒绝和确认文案，支持原占位符 |
| `prompts.intent_parse_prompt` / `reminder_style` | 意图识别与提醒风格提示词 |
| `storage.max_media_mb` | 20MB，0 不限；超限附件跳过 |
| `admin.admin_ids` | 空列表，支持平台前缀 |

图片落在 `data_dir/media/<任务id>/`；文件/视频仅保存宿主引用，发送仍受原平台及会话权限约束。平台已确认送达时，后续入库/回调错误只告警，不重发。

`tasks.json` 使用同目录临时文件、flush/fsync 与原子替换。JSON 或整体结构损坏时先保存为同目录 `tasks.json.corrupt.<时间戳>`，再初始化空任务。单条无效时间不丢弃，调度跳过并告警，管理页可修复（默认预填未来一小时）。建议另做数据目录备份。

## 开发验证

内部模块位于 `personal_assistant_core/`，经插件包相对导入，不污染同进程通用顶层模块名；保留 `plugin.py` 关键辅助符号和旧 `memo_web_cancel`。仍仅声明原有 **9 项 capabilities**，新增管理 API 均为私有。

安装 `requirements-dev.txt` 后：

```console
python -B tools/check_compat.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/maibot-sdk-v2.24.0 --run-tests
node --check tests/test_webui_browser.cjs
```

浏览器测试使用真实 Host CSP/页面 SDK、`sandbox="allow-scripts allow-forms"` 和插件 Python 后端；设置 `MAIBOT_HOST_ROOT`、`SDK_ROOT`、`TEST_PYTHON`，可选 `PLAYWRIGHT_MODULE`、`BROWSER_EXECUTABLE` 后执行 `node tests/test_webui_browser.cjs`。受控 RPC 不连接真实 QQ 或 LLM。

GitHub Actions 在 main 推送、PR、手动及每周执行兼容和语法检查，默认检出官方 v1.5.0/v2.24.0，手动可指定 tag。安装 ZIP 排除 `.github/`。详细实测与边界见 [VALIDATION.md](VALIDATION.md)。本次只本地提交，未推送、未打包、未创建 Release。
