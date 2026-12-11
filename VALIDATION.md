# 验证记录

日期：2026-12-11。插件版本：1.4.1，ID：`github.sora-maru.personal-assistant-webui`。

## 对照版本

- MaiBot 正式版 [v1.4.10](https://github.com/Mai-with-u/MaiBot/releases/tag/v1.4.10)，提交 `7be744c3a5fed7339e7db9933aca38a8262c4721`；配套 WebUI `1.10.10`，依赖 `maibot-plugin-sdk>=2.23.0`，Python `>=3.12`。
- Plugin SDK [v2.24.0](https://github.com/Mai-with-u/maibot-plugin-sdk/releases/tag/v2.24.0)，提交 `e16b9d80fc5a173a6c5a1d8f78ad6d60604da31f`；并同步回归验证 SDK [v2.23.0](https://github.com/Mai-with-u/maibot-plugin-sdk/releases/tag/v2.23.0)（`f9984673d7e6061832e9306cf0e0daaf375f0f91`）。
- 本地测试解释器 Python 3.13.5、Pydantic 2.14.3。SDK 从上述官方标签源码导入，未用占位类代替 SDK。

## 已通过

- 原版 `PluginManifest` 模型及 `VersionComparator`：manifest 和 Host（`1.4.9–1.4.99`）/ SDK（`2.23.0–2.24.99`）范围均通过校验。原模型定义完整执行；仅去除会启动宿主集成的导入、日志实例和集成服务类。
- 原版 `load_webui_extension`：schema 2、相对 HTML 路径（含 v1.4.10 新增的 `PureWindowsPath` 校验）、页面 `list` 图标和所有页面参数通过校验。
- 真实 SDK（v2.24.0 与 v2.23.0 均实测）注册 14 个组件：6 个命令、1 个 Hook、2 个 Tool、5 个私有 API。全部页面 query/action 均对应真实且非公开的 API；参数与方法签名一致。默认配置和中文配置 Schema 可生成，既有 `plugin.config_version = "1.0.0"` 保留。
- Manifest 声明的全部 9 项能力（含 v1.4.9+ 新增的 `image.get_by_hash`）在 v1.4.10 Host 注册表（共 106 项）中存在。
- **37 项测试通过**（在 SDK v2.24.0 与 v2.23.0 下分别全量通过）：保留原 24 项任务管理、发送回执、生命周期和图片读取测试，新增 13 项收集窗口回归测试。
- 新增测试覆盖键规范化、群聊窗口不吸收私聊文字/图片/文件、其他群号与消息流分别变化、其他平台与用户、同会话文字及图片合并落盘、同用户群聊/私聊并行完成、跨平台窗口并行、窗口记录四字段逐一不匹配、超时放行、卸载与配置停用、管理员指令停用、同会话窗口替换、媒体读取期间窗口被替换/停用/超时。群聊与私聊测试同时核对任务内容和结果公告的目标消息流。
- 对基线提交 `4e6acc1` 的原版 `plugin.py` 和修复版执行相同私聊输入：旧版返回 `{'action': 'abort'}` 且群窗口文本变成 `['group note', 'private secret']`；修复版返回 `None` 且群窗口仍为 `['group note']`，确认复现并阻断审核指出的路径。
- 全部 6 个 Python 源码文件编译成功；`git diff --check` 退出码为 0，无输出。

## 历史页面验证（v1.4.0）

以下为 2026-12-10 的页面验证记录，本次 1.4.1 未修改页面，也未重跑浏览器或 JavaScript 语法检查：

- 浏览器使用 v1.4.10 原始页面 SDK、CSP、`sandbox="allow-scripts allow-forms"` 及 v1.4.10 的 flex viewport 容器与 `viewport` 尺寸通知。仅父页面的 Host API 转发由回环测试服务模拟，后端使用真实插件和 SDK 2.24.0，并执行原版 WebUI 参数校验。新增每日任务、编辑、类型筛选、取消删除、确认删除、HTML 文本转义和错误提示均通过。
- 在 1440×1000 桌面和 390×480 手机视口验证滚动与弹窗按钮边界，短窗口中的编辑保存、取消按钮可达，空列表不会整页横向溢出。

## 复现

```console
python -m pip install -r requirements-dev.txt
python tools/check_compat.py --host-root /path/to/MaiBot-v1.4.10 --sdk-root /path/to/maibot-plugin-sdk-v2.24.0 --run-tests
python tools/check_compat.py --host-root /path/to/MaiBot-v1.4.10 --sdk-root /path/to/maibot-plugin-sdk-v2.23.0 --run-tests
```

本次实际运行（PowerShell，工作目录为插件隔离 worktree）：

```powershell
& 'C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\bilibili-venv\Scripts\python.exe' tools/check_compat.py --host-root 'C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\maibot-host-v1.4.10' --sdk-root 'C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\maibot-sdk-v2.24.0' --run-tests
& 'C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\bilibili-venv\Scripts\python.exe' tools/check_compat.py --host-root 'C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\maibot-host-v1.4.10' --sdk-root 'C:\Users\Veeotech\Documents\ChatGPT\Maibot\work\maibot-sdk-v2.23.0' --run-tests
& 'C:\Program Files\Git\cmd\git.exe' diff --check
```

两次兼容检查的实际输出摘要（退出码均为 0）：

```text
PASS upstream manifest model and version ranges: Host 1.4.10, SDK 2.24.0
PASS upstream WebUI loader and SDK registration: 14 components, all page bindings private and callable
PASS every declared capability exists in Host registry (9/106 checked)
Ran 37 tests in 0.682s
OK

PASS upstream manifest model and version ranges: Host 1.4.10, SDK 2.23.0
PASS upstream WebUI loader and SDK registration: 14 components, all page bindings private and callable
PASS every declared capability exists in Host registry (9/106 checked)
Ran 37 tests in 0.565s
OK
```

编译检查使用上述 Python，遍历插件工作树全部 `*.py`，逐一调用 `compileall.compile_file(..., quiet=1, force=True)` 并断言成功，实际输出 `PASS Python compilation: 6 source files`。

浏览器测试为 `tests/test_webui_browser.cjs`，依赖和环境变量见 README。`tools/package_plugin.py` 的固定时间戳已更新为 `(2026, 12, 11, 0, 0, 0)`；按本次交付要求未执行打包、推送或 GitHub Release 操作。

## 验证边界

没有启动完整 MaiBot 服务，没有连接真实 QQ、第三方适配器或 LLM。测试中的 RPC 回执、消息目标、`image.get_by_hash` 响应和模型结果由本地测试环境提供；SDK、Host 的独立清单/WebUI 模型和浏览器页面通信脚本为原版代码。上述检查不代替用户实例的真实消息投递验收，也不表示 GitHub Release 或官方市场版本已经更新。

实例升级后，请检查插件正常加载及页面可打开，创建一条近期单次任务、一条带图提醒和一条每日任务，确认私聊/群聊实际到达、图片附件正常发送、平台配置正确；重启后确认任务继续保留。旧实例（1.4.7–1.4.8）继续使用 v1.3.0，更新时保留配置、`tasks.json` 与附件数据目录。
