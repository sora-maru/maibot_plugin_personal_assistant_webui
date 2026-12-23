# v1.6.0 验证记录

日期：2026-12-23。插件 ID：`github.sora-maru.personal-assistant-webui`。仅本地验证和提交，未推送、未生成 ZIP、未操作 GitHub Release。

## 参考与环境

- 专属参考目录 `C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\pa-host-1.5.0`：官方 MaiBot v1.5.0（WebUI 1.10.12）。
- 旧宿主参考 `work/maibot-host-v1.4.10`；SDK 参考 `work/maibot-sdk-v2.24.0` 与 `work/maibot-sdk-v2.23.0`。
- 使用指定 `work/bilibili-venv/Scripts/python.exe`：Python 3.13.5、Pydantic 2.14.3；Node.js 24.18.0、Playwright 与本机 Edge。
- 此 Python 环境缺少 tomlkit，验证时仅在插件仓库内临时安装 tomlkit 0.15.3（`--target .test-deps`），经 PYTHONPATH 使用，提交前删除；未修改公共虚拟环境依赖。最终验证设置 `PYTHONDONTWRITEBYTECODE=1` / `-B`。
- 清单范围维持 Host 1.4.9–1.5.99、SDK 2.23.0–2.24.99；配置版本保持 1.0.0、9 项 capabilities 不变。

## 兼容矩阵

实际执行 `tools/check_compat.py --run-tests`，使用真实 Host 清单模型、版本比较器、WebUI schema、能力注册表，以及指定 SDK 的真实配置/装饰器/代理。插件加载传入 `submodule_search_locations=[str(ROOT)]`，与 Host 一致。

| Host | SDK | 单元测试 | WebUI / 组件 | 能力注册 |
|---|---|---|---|---|
| 1.5.0 | 2.24.0 | 64 / 64 PASS | PASS，16 组件 | 9 / 107 PASS |
| 1.5.0 | 2.23.0 | 64 / 64 PASS | PASS，16 组件 | 9 / 107 PASS |
| 1.4.10 | 2.24.0 | 64 / 64 PASS | PASS，16 组件 | 9 / 106 PASS |

16 组件包括 6 命令、1 Hook、2 Tool、7 私有 API。旧 `memo_web_cancel` 保留；新增 `memo_web_toggle_pause` 和 `memo_web_cleanup` 仅绑定私有页面动作。第二组仅证明插件契约向后兼容，不代表 MaiBot 1.5.0 可降级 SDK 启动。

覆盖：旧任务/旧 API 映射、周期字段规范化和标签、每日/工作日/每周顺延、停机跨多期、成功/失败保留附件、中文及规划模型周期、收集窗口传递和四元组隔离、暂停恢复、过期恢复不补发、编辑时间上限和状态、任务数量上限、清理范围与附件删除、原子替换失败保留原文件、损坏 JSON/结构备份、备份失败中止读取、多平台管理员精确匹配、安装目录 config.toml 只读失败仅内存生效、附件路径边界，以及原送达回执/生命周期回归。

## 真实浏览器实测

`node tests/test_webui_browser.cjs` 退出 0。使用 **MaiBot 1.5.0 原始 CSP 和页面 SDK**、`sandbox="allow-scripts allow-forms"` 的 iframe，以及实际插件 Python 后端和临时数据目录，不是仅模拟前端 API。

- 桌面 1440×1000、手机 **390×480**：创建每日和每周任务（周一、五）、标签、筛选、编辑、暂停、恢复均通过。
- 无效时间编辑默认未来一小时，保存可修复；过去时间显示可见校验错误。
- 删除确认/取消，批量清理确认/取消均通过；清理后待办仍在，已终结单次被删除。
- 短视口弹窗和保存/清理按钮可达，页面无横向溢出；空状态无表格横向滚动。
- 文本转义、原新增/编辑/刷新、暗色/亮色切换、无页面异常或沙箱原生对话框警告。

## 静态检查与 CI

- 全部 **12 个 Python 源文件**（含内部子包）以内置 compile 在内存中编译通过。
- `webui/index.html` 唯一内嵌 JS 经 Node vm.Script 解析通过。
- `node --check tests/test_webui_browser.cjs` 通过；`git diff --check` 通过。
- 新增 GitHub Actions：main push、PR、手动及每周触发，Ubuntu / Python 3.12 / Node 20；默认官方 v1.5.0、v2.24.0，可手动指定 tag。工作流尚未在 GitHub 云端运行。
- 打包源码排除 `.github/`，固定时间戳为 (2026, 12, 23, 0, 0, 0)；按要求未执行打包。

## 复现与边界

安装 `requirements-dev.txt` 后，在仓库根目录运行：

```console
python -B tools/check_compat.py --host-root /path/to/pa-host-1.5.0 --sdk-root /path/to/maibot-sdk-v2.24.0 --run-tests
python -B tools/check_compat.py --host-root /path/to/pa-host-1.5.0 --sdk-root /path/to/maibot-sdk-v2.23.0 --run-tests
python -B tools/check_compat.py --host-root /path/to/maibot-host-v1.4.10 --sdk-root /path/to/maibot-sdk-v2.24.0 --run-tests
node tests/test_webui_browser.cjs
```

浏览器环境变量见 README。未启动完整 MaiBot、未连接真实 QQ/其他平台或 LLM；会话、发送回执、附件查询与模型结果为受控 RPC。未在真实线上实例验证跨日调度、权限配置或端到端送达；周期日期计算按本机服务器本地时区验证。安装目录只读时 `/备忘开关` 的内存状态不等于磁盘已持久化。
