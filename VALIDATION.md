# v1.7.0 验证记录

日期：2026-12-24。插件 ID：`github.sora-maru.personal-assistant-webui`。

## 参考与环境

- 专属参考目录 `work/pa-host-1.5.0`：官方 MaiBot v1.5.0（WebUI 1.10.12）。
- 旧宿主参考 `work/maibot-host-v1.4.10`；SDK 参考 `work/maibot-sdk-v2.24.0` 与 `work/maibot-sdk-v2.23.0`。
- Python 环境：`work/overstats-venv/Scripts/python.exe`（Python 3.13、含 `pydantic`、`packaging`、`tomlkit`、`msgpack`）；Node.js + Playwright + 本机 Edge。
- 清单范围维持 Host `1.4.9–1.5.99`、SDK `2.23.0–2.24.99`；配置版本保持 `1.0.0`、9 项 `capabilities` 不变。

## 兼容矩阵

执行 `python -B tools/check_compat.py --run-tests`，加载真实 Host 清单模型、版本比较器、WebUI schema、能力注册表及指定 SDK 真实配置/装饰器/代理：

| Host | SDK | 单元测试 | WebUI / 组件 | 能力注册 |
|---|---|---|---|---|
| 1.5.0 | 2.24.0 | 73 / 73 PASS | PASS，22 组件 | 9 / 107 PASS |
| 1.5.0 | 2.23.0 | 73 / 73 PASS | PASS，22 组件 | 9 / 107 PASS |
| 1.4.10 | 2.24.0 | 73 / 73 PASS | PASS，22 组件 | 9 / 106 PASS |

22 组件包括 7 命令（含新增 `memo_pause`）、1 Hook、3 Tool（含新增 `reminder_toggle_pause`）、11 私有 API（含新增 `memo_web_retry`、`memo_web_export`、`memo_web_import`、`memo_web_media`），全部 WebUI 绑定为私有 API。

新增回归覆盖：
- 艾特直接创建周期任务（daily/monthly/interval）保留完整周期字段；
- `monthly` 短月对齐（1/31 → 2/28、闰年 2/29 → 3/31 不漂移）与 `interval` 步进及自然语言解析；
- 单次任务失败指数退避重试、`next_retry_at` 调度与错误路径脱敏、达上限保留 `failed` 与附件、`memo_web_retry` 一键重试、`finished_retention_hours` 定时清理；
- 私聊不可用降级群聊附加提示文案、调度循环配置热重载动态生效；
- `/备忘暂停`、`/备忘恢复`、`reminder_toggle_pause` 过期顺延恢复、`/备忘查`/`/备忘删` 跨平台隔离与大小写 ID 保护、`/备忘清理` 安全边界；
- `memo_web_export` / `memo_web_import`（强制清理外部附件路径、ID 去重与上限校验）及 `memo_web_media` 路径边界防护。

## 真实浏览器实测

`node tests/test_webui_browser.cjs` 退出 0，使用 MaiBot 1.5.0 原始 CSP 与页面 SDK、`sandbox="allow-scripts allow-forms"` iframe 及真实 Python 后端：

- 桌面 1440×1000、手机 390×480：快捷时间按钮（15分钟后）、每日/每周/每月/固定间隔创建与编辑回填、筛选、暂停/恢复均通过；
- 失败任务展示脱敏错误与重试计数并点击重试回到待提醒；
- 附件弹窗正确展示落盘 PNG 缩略图与文件元信息，零 CSP 警告或页面异常；
- 导出弹窗返回有效 JSON，导入弹窗正确反馈成功/跳过条数并渲染新任务；
- 清理、删除确认/取消、暗色/亮色切换、短视口弹窗按钮可达与零横向溢出全部通过。

## 静态检查与 CI

- 全部 **16 个 Python 源文件**（含 `personal_assistant_core/` 9 个模块，`plugin.py` 精简至 ~300 行）编译通过。
- `webui/index.html` 内联 JS、`tests/test_webui_browser.cjs` 语法检查与 `git diff --check` 全部通过。
- `.github/workflows/ci.yml` 包含 `compatibility` 与 `webui-browser`（Ubuntu + Playwright Chromium）两个 job；打包排除 `.github/`。

## 验证边界

- 未启动完整 MaiBot 进程，也未连接真实 QQ/其他平台连接器或线上 LLM 实例；会话、发送回执、附件读取与模型输出通过受控测试桩验证。
- 周期日期顺延按本机服务器本地时区验证，跨日真实线上送达需在实机部署后确认。
