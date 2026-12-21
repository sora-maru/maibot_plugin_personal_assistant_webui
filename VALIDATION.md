# 验证记录

日期：2026-12-21。插件版本：1.5.0，ID：`github.sora-maru.personal-assistant-webui`。

## 对照版本

- [MaiBot v1.5.0](https://github.com/Mai-with-u/MaiBot/releases/tag/v1.5.0)：`63208b6c22e29d8a2918e9624ab1ee3222bbcee7`。宿主声明 Python ≥ 3.12、`maibot-dashboard==1.10.12`（WebUI）及 `maibot-plugin-sdk>=2.24.0`。
- [MaiBot v1.4.10](https://github.com/Mai-with-u/MaiBot/releases/tag/v1.4.10)：`7be744c3a5fed7339e7db9933aca38a8262c4721`，只读核验旧版宿主契约。
- Plugin SDK [v2.24.0](https://github.com/Mai-with-u/maibot-plugin-sdk/releases/tag/v2.24.0)：`e16b9d80fc5a173a6c5a1d8f78ad6d60604da31f`；[v2.23.0](https://github.com/Mai-with-u/maibot-plugin-sdk/releases/tag/v2.23.0)：`f9984673d7e6061832e9306cf0e0daaf375f0f91`。
- 本地环境：Python 3.13.5、Pydantic 2.14.3、Node.js 24.18.0。

## 本地结果

三次 `tools/check_compat.py --run-tests` 均退出 0。脚本使用 Host 原版清单模型、版本比较器和 WebUI 加载器，从源码静态提取注册能力，使用指定 SDK 的真实配置模型、装饰器及代理。未修改兼容检查脚本。

| Host 源码 | SDK 源码 | 清单和版本 | WebUI 绑定与组件 | 声明能力 / Host 注册总数 | 单元测试输出 |
|---|---|---|---|---|---|
| 1.5.0 | 2.24.0 | PASS | PASS，14 个组件 | PASS，9/107 | Ran 42 tests in 0.708s · OK |
| 1.5.0 | 2.23.0 | PASS | PASS，14 个组件 | PASS，9/107 | Ran 42 tests in 0.724s · OK |
| 1.4.10 | 2.24.0 | PASS | PASS，14 个组件 | PASS，9/106 | Ran 42 tests in 0.718s · OK |

插件清单范围为 Host 1.4.9–1.5.99、SDK 2.23.0–2.24.99。第二组只验证插件使用旧 SDK 时与 Host 独立模型的兼容性，不表示 MaiBot 1.5.0 可以使用 SDK 2.23.0 启动。未逐一运行范围内的其他版本。

- 14 个组件包括 6 个命令、1 个 Hook、2 个 Tool 和 5 个私有 API。页面查询和操作均为私有绑定，调用签名及参数通过检查；配置版本仍为 `1.0.0`。
- 新增 5 项回归。直接回执含 `sent=True` 和非空 `post_delivery_errors` 时，日志包含消息 ID 与错误详情；未注入上下文时也不抛错。连续轮询两次仅发送一次，每日任务标记成功并顺延。
- MaiBot 1.5.0 的 `RuntimeCoreCapabilityMixin._build_send_result` 在详细回执中附带送达后错误。两版 SDK 代理仅保留 `sent` 和 `message_id`；以受控 RPC 输入错误列表时，插件仍判定已送达，但无法记录代理未透传的详情。
- 从临时 `tasks.json` 加载非法时间和另一群的到期任务。覆盖非数字、非有限值、空值、列表、布尔值和溢出整数。异常任务仅告警一次、不误发、不误清理；正常群收到一次模拟提醒。管理接口按有效时间排序，异常时间返回 `null` 并置后，可重新编辑。另验证发送前复核、用户和管理员查询、工具查询与过期清理。
- 既有任务增删改查、筛选、每日顺延、生命周期、跨会话收集隔离及附件读取测试均通过。

静态检查：使用 Python 内置 `compile` 在内存中编译全部源码，使用 Node.js `vm.Script` 解析页面内嵌脚本；其余命令退出码均为 0。

```text
PASS Python compilation: 6 source files
PASS webui/index.html inline scripts: 1
PASS node --check tests/test_webui_browser.cjs
```

`git diff --check` 无输出。打包脚本固定时间戳为 `(2026, 12, 21, 0, 0, 0)`，未执行打包。

## 复现

安装 `requirements-dev.txt` 后，在插件根目录执行。`--sdk-root` 使指定的 SDK 源码优先于已安装的版本。下列目录名可按实际源码位置替换；本次 `MaiBot-v1.5.0` 对应专属目录 `pa-host-1.5.0`。

```console
python -B tools/check_compat.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/maibot-plugin-sdk-v2.24.0 --run-tests
python -B tools/check_compat.py --host-root /path/to/MaiBot-v1.5.0 --sdk-root /path/to/maibot-plugin-sdk-v2.23.0 --run-tests
python -B tools/check_compat.py --host-root /path/to/MaiBot-v1.4.10 --sdk-root /path/to/maibot-plugin-sdk-v2.24.0 --run-tests
node --check tests/test_webui_browser.cjs
git diff --check
```

## 验证边界

未启动完整 MaiBot、未连接真实 QQ、第三方适配器或 LLM。会话查询、发送回执、附件查询和模型结果由本地 RPC 模拟。WebUI 1.10.12 版本来自宿主依赖及前端清单，本次只做页面绑定、后端 API 与脚本语法检查，未运行浏览器交互测试。

实例升级后仍需实际验收页面加载、私聊和群聊送达、带图提醒、每日重复及重启恢复。未推送、未生成 ZIP、未操作 GitHub Release。
