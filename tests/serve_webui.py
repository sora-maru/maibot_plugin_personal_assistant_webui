"""Loopback-only UI test backend: actual plugin/SDK/Host schema, temporary task data."""
import argparse
import asyncio
import importlib.util
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.sdk_root.resolve()))
    from maibot_sdk.context import PluginContext, PluginPaths

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path, submodule_search_locations=[str(ROOT)] if Path(path).name == "plugin.py" else None)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    schema = load("memo_browser_host_schema", args.host_root.resolve() / "src/plugin_runtime/webui_schema.py")
    extension = schema.load_webui_extension(str(ROOT))
    page = extension.pages[0]
    plugin_module = load("memo_browser_plugin", ROOT / "plugin.py")
    loop = asyncio.new_event_loop()
    worker = threading.Thread(target=loop.run_forever, daemon=True)
    worker.start()
    with tempfile.TemporaryDirectory(prefix="memo-ui-test-") as temporary:
        plugin = plugin_module.create_plugin()
        plugin.set_plugin_config({})
        plugin._set_context(PluginContext(
            "github.sora-maru.personal-assistant-webui",
            paths=PluginPaths(data_dir=Path(temporary), runtime_dir=Path(temporary) / "runtime"),
        ))
        components = {item["name"]: item for item in plugin.get_components()}

        async def invoke(body):
            bindings = page.queries if body["kind"] == "queries" else page.actions
            binding = bindings[body["name"]]
            binding.validate_args(body.get("args", {}))
            method = getattr(plugin, components[binding.api]["metadata"]["handler_name"])
            return await method(**body.get("args", {}))

        async def seed_fixtures():
            media_dir = Path(temporary) / "media" / "media-task"
            media_dir.mkdir(parents=True, exist_ok=True)
            png_path = media_dir / "0.png"
            # 1x1 透明 PNG
            import base64
            png_path.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
            ))
            import time as _time
            async with plugin._tasks_lock:
                existing_ids = {t.get("id") for t in plugin._tasks}
                seeds = [
                    {"id": "invalid-time", "task_text": "时间损坏待修复", "user_id": "10001",
                     "status": "pending", "remind_at": None, "repeat_rule": "once"},
                    {"id": "finished-task", "task_text": "已完成待清理", "user_id": "10001",
                     "status": "done", "remind_at": 1, "repeat_rule": "once"},
                    {"id": "failed-task", "task_text": "发送失败待重试", "user_id": "10001",
                     "status": "failed", "remind_at": 1, "repeat_rule": "once",
                     "retry_count": 2, "last_status": "failed", "last_error": "连接超时"},
                    {"id": "media-task", "task_text": "带附件提醒", "user_id": "10001",
                     "status": "pending", "remind_at": _time.time() + 7200, "repeat_rule": "once",
                     "media": [
                         {"kind": "image", "path": str(png_path), "name": "demo.png", "mime": "image/png"},
                         {"kind": "file", "file_ref": "file_1", "name": "说明书.pdf", "mime": "application/pdf"},
                     ]},
                ]
                for item in seeds:
                    if item["id"] not in existing_ids:
                        plugin._tasks.append(item)
                await plugin._save_tasks()
            return {"success": True}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<!doctype html><title>MaiBot plugin compatibility test</title>")

            def do_POST(self):
                if self.path not in {"/rpc", "/fixtures"}:
                    self.send_error(404)
                    return
                try:
                    size = int(self.headers.get("Content-Length", 0))
                    if not 0 < size <= 65536:
                        raise ValueError("Test request too large")
                    body = json.loads(self.rfile.read(size))
                    invocation = seed_fixtures() if self.path == "/fixtures" else invoke(body)
                    result = asyncio.run_coroutine_threadsafe(invocation, loop).result(timeout=10)
                    response = {"result": result}
                except Exception as exc:
                    response = {"error": str(exc)}
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            print(f"SERVER_URL=http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            finally:
                loop.call_soon_threadsafe(loop.stop)
                worker.join(timeout=3)


if __name__ == "__main__":
    main()
