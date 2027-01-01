"""Validate with a tagged MaiBot checkout and the real SDK, without starting a bot.

python tools/check_compat.py --host-root /path/to/MaiBot --sdk-root /path/to/SDK --run-tests
Only standalone upstream models and routing code are executed; no Host services or QQ connection start.
"""
import argparse
import ast
import asyncio
import importlib.util
import inspect
import json
import logging
import sys
import tomllib
import types
import unittest
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Literal, Optional

from icon_validation import validate_local_icon

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path, submodule_search_locations=[str(ROOT)] if Path(path).name == "plugin.py" else None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_host_source(path, namespace, include):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if include(node)]
    exec(compile(tree, str(path), "exec"), namespace)


async def check_command_routing(host_root, plugin, plugin_id):
    host = host_root / "src/plugin_runtime/host"
    timeout = load_module("memo_host_component_timeout", host / "component_timeout.py")
    registry = {
        "logger": logging.getLogger("memo_host_registry"), "HookSpecRegistry": object,
        "ComponentChatScope": Literal["all", "private", "group"], "ComponentDeclaration": dict,
        "normalize_component_timeout_ms": timeout.normalize_component_timeout_ms,
    }
    # Keep the upstream registry and command methods intact; skip service imports and logger initialization.
    load_host_source(host / "component_registry.py", registry, lambda node: not (
        isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("src."))
        or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "logger" for target in node.targets)
    ))
    routing = {"ABC": ABC, "abstractmethod": abstractmethod, "Optional": Optional, "Seg": object}
    load_host_source(host_root / "src/common/data_models/message_component_data_model.py", routing,
                     lambda node: isinstance(node, ast.ClassDef) and node.name in {
                         "BaseMessageComponentModel", "AtComponent", "TextComponent",
                     })
    load_host_source(host_root / "src/chat/message_receive/message.py", routing,
                     lambda node: isinstance(node, ast.FunctionDef) and node.name == "get_command_text")
    component_registry = registry["ComponentRegistry"]()
    declarations = plugin.get_components()
    for item in declarations:
        if item["type"] in {"COMMAND", "HOOK_HANDLER"}:
            component_registry.register_component(item["name"], item["type"], plugin_id, item["metadata"])
    hook_name = "chat.receive.after_process"
    hooks = component_registry.get_hook_handlers(hook_name)
    assert [hook.name for hook in hooks] == ["memo_at_command_rewrite", "memo_at_capture"]
    handlers = {item["name"]: getattr(plugin, item["metadata"]["handler_name"]) for item in declarations
                if item["type"] == "HOOK_HANDLER"}
    plugin._bot_ids_cache = {"99999"}

    async def route(text, mentions, body):
        raw = [{"type": "at", "data": {"target_user_id": "99999", "target_user_cardname": "bot"}}] * mentions
        message = {"processed_plain_text": text, "raw_message": raw + [{"type": "text", "data": body}],
                   "account_id": "99999", "platform": "qq", "stream_id": "group-a", "is_at": bool(mentions),
                   "message_info": {"user_info": {"user_id": "10001"}, "group_info": {"group_id": "20001"}}}
        components = [routing["AtComponent"]("99999", target_user_cardname="bot") for _ in range(mentions)]
        components.append(routing["TextComponent"](body))
        session = types.SimpleNamespace(account_id="99999", raw_message=types.SimpleNamespace(components=components),
                                        processed_plain_text=text)
        assert routing["get_command_text"](session) == body, text
        for hook in hooks:
            result = await handlers[hook.name](message=message, hook_name=hook_name)
            if hook.name == "memo_at_command_rewrite" and mentions:
                assert result and result["action"] == "continue", text
                message = result["modified_kwargs"]["message"]
            else:
                assert result is None, (hook.name, text, result)
        session.processed_plain_text = message["processed_plain_text"]
        return component_registry.find_command_by_text(routing["get_command_text"](session))

    commands = {
        "memo_create": ("备忘 喝水", {"text": "喝水"}),
        "memo_switch": ("备忘开关 on", {"state": "on"}),
        "memo_list": ("备忘查", {}),
        "memo_pause": ("备忘暂停 12345678", {"verb": "暂停", "id": "12345678"}),
        "memo_delete": ("备忘删 12345678", {"id": "12345678"}),
        "memo_admin_all": ("备忘管理", {}),
        "memo_admin_clean": ("备忘清理 all", {"scope": "all"}),
    }
    for name, (body, groups) in commands.items():
        for mentions, payload in ((0, f"/{body}"), (1, f"/{body}"), (1, body), (2, body)):
            text = "@bot " * mentions + payload
            found = await route(text, mentions, payload)
            assert found and found[0].name == name and found[1] == groups, (text, found)
    for text in ("备忘 怎么用", "备忘查 一下", "备忘暂停 是啥", "备忘开关 on", "备忘管理",
                 "备忘删 12345678", "备忘清理 all", "备忘录"):
        assert await route(text, 0, text) is None, text
    print("PASS upstream Hook order, get_command_text and ComponentRegistry routing: 28 command variants, 8 ordinary messages")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path)
    parser.add_argument("--run-tests", action="store_true")
    args = parser.parse_args()
    host_root = args.host_root.resolve()
    host_version = tomllib.loads((host_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if args.sdk_root:
        sdk_root = args.sdk_root.resolve()
        sdk_version = tomllib.loads((sdk_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        sys.path.insert(0, str(sdk_root))
    else:
        from importlib.metadata import version
        sdk_version = version("maibot-plugin-sdk")

    # Keep upstream model definitions intact, excluding only imports that boot Host
    # integration, the Host logger instance, and the integration service class.
    manifest_path = host_root / "src/plugin_runtime/runner/manifest_validator.py"
    tree = ast.parse(manifest_path.read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if not (
        isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("src."))
        or isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "logger" for target in node.targets)
        or isinstance(node, ast.ClassDef) and node.name == "ManifestValidator"
    )]
    manifest_models = types.ModuleType("memo_host_manifest_models")
    sys.modules[manifest_models.__name__] = manifest_models
    exec(compile(tree, str(manifest_path), "exec"), manifest_models.__dict__)
    declaration = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    validate_local_icon(declaration, ROOT)
    manifest = manifest_models.PluginManifest.model_validate(declaration)
    for version, bounds in ((host_version, manifest.host_application), (sdk_version, manifest.sdk)):
        ok, reason = manifest_models.VersionComparator.is_in_range(version, bounds.min_version, bounds.max_version)
        if not ok:
            raise AssertionError(reason)
    print(f"PASS upstream manifest model and version ranges: Host {host_version}, SDK {sdk_version}")

    schema = load_module("memo_host_webui_schema", host_root / "src/plugin_runtime/webui_schema.py")
    extension = schema.load_webui_extension(str(ROOT))
    plugin_module = load_module("memo_compat_plugin", ROOT / "plugin.py")
    plugin = plugin_module.create_plugin()
    plugin.set_plugin_config({})
    components = {item["name"]: item for item in plugin.get_components()}
    examples = {"list": {"query": "", "status": "pending", "repeat": "daily"},
                "create": {"payload": "{}"}, "update": {"task_id": "example", "payload": "{}"},
                "delete": {"task_id": "example"}, "cancel": {"task_id": "example"},
                "toggle_pause": {"task_id": "example"}, "cleanup": {"scope": "finished"},
                "retry": {"task_id": "example"}, "export": {}, "import": {"payload": "{}"},
                "media": {"task_id": "example"}}
    for page in extension.pages:
        for name, binding in {**page.queries, **page.actions}.items():
            component = components[binding.api]
            assert component["type"] == "API"
            assert component["metadata"]["public"] is False
            assert component["metadata"]["version"] == binding.version
            method = getattr(plugin, component["metadata"]["handler_name"])
            inspect.signature(method).bind(**examples[name])
            binding.validate_args(examples[name])
            assert set(binding.parameters) <= set(inspect.signature(method).parameters)
    assert plugin.get_webui_config_schema(plugin_id=manifest.id, plugin_version=manifest.version)
    print(f"PASS upstream WebUI loader and SDK registration: {len(components)} components, all page bindings private and callable")
    asyncio.run(check_command_routing(host_root, plugin, manifest.id))

    registry_path = host_root / "src/plugin_runtime/capabilities/registry.py"
    registry_tree = ast.parse(registry_path.read_text(encoding="utf-8"))
    register_fn = next(
        node for node in registry_tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "register_capability_impls"
    )
    registered: set[str] = set()

    def _eval_cap_expr(expr: ast.AST, env: dict[str, str]) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name) and expr.id in env:
            return env[expr.id]
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue):
                    piece = _eval_cap_expr(value.value, env)
                    if piece is None:
                        return None
                    parts.append(piece)
                else:
                    return None
            return "".join(parts)
        return None

    def _collect_registered(stmts: list[ast.stmt], env: dict[str, str]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.For) and isinstance(stmt.target, ast.Name):
                if isinstance(stmt.iter, (ast.Tuple, ast.List)):
                    items = [
                        elt.value for elt in stmt.iter.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    ]
                    for item in items:
                        _collect_registered(stmt.body, {**env, stmt.target.id: item})
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call = stmt.value
                func_name = (
                    call.func.id if isinstance(call.func, ast.Name)
                    else call.func.attr if isinstance(call.func, ast.Attribute)
                    else ""
                )
                if func_name in {"_register", "register_capability"} and call.args:
                    cap_name = _eval_cap_expr(call.args[0], env)
                    if cap_name:
                        registered.add(cap_name)

    _collect_registered(register_fn.body, {})
    for capability in manifest.capabilities:
        assert capability in registered, f"Capability missing in Host registry: {capability}"
    print(f"PASS every declared capability exists in Host registry ({len(manifest.capabilities)}/{len(registered)} checked)")
    if args.run_tests:
        tests = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
        if not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful():
            raise SystemExit(1)


if __name__ == "__main__":
    main()
