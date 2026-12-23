from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .message_utils import parse_size_bytes, sniff_image_ext


def media_directory(data_dir: Path, task_id: str) -> Path:
    root = (data_dir / "media").resolve()
    target = (root / task_id).resolve()
    if not task_id or target == root or not target.is_relative_to(root):
        raise ValueError("无效的附件目录")
    return target


def load_tasks(data_dir: Path, logger: Any) -> list[dict[str, Any]]:
    path = data_dir / "tasks.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("tasks") if isinstance(data, dict) else data
        if not isinstance(raw, list) or any(not isinstance(task, dict) for task in raw):
            raise ValueError("任务数据结构损坏")
        return raw
    except OSError as exc:
        logger.warning("读取 tasks.json 失败，保留原文件：%s", exc)
        raise
    except (ValueError, TypeError) as exc:
        backup = data_dir / f"tasks.json.corrupt.{time.time_ns()}"
        try:
            os.replace(path, backup)
        except OSError as backup_error:
            logger.warning("备份损坏 tasks.json 失败：%s", backup_error)
            raise
        else:
            logger.warning("tasks.json 损坏，已备份至 %s：%s", backup.name, exc)
        return []


def save_tasks(data_dir: Path, snapshot: list[dict[str, Any]], logger: Any) -> None:
    temporary = data_dir / f"tasks.json.tmp.{uuid.uuid4().hex}"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        with temporary.open("w", encoding="utf-8") as output:
            json.dump({"version": 1, "tasks": snapshot}, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, data_dir / "tasks.json")
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("写入 tasks.json 失败：%s", exc)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理任务临时文件失败：%s", exc)


async def save_media_for_task(data_dir: Path, task_id: str, media: list[dict[str, Any]], max_media_mb: float, logger: Any) -> list[dict[str, Any]]:
    """把媒体段保存为任务附件（图片落盘、文件记录引用）。返回可持久化的 media 列表。

    单个附件超过 `storage.max_media_mb`（0=不限）会被跳过，不纳入任务。
    """
    limit_bytes = int(float(max_media_mb or 0) * 1024 * 1024)
    out: list[dict[str, Any]] = []
    media_dir = media_directory(data_dir, task_id)
    try:
        media_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("创建媒体目录失败：%s", exc)
        return out
    for idx, item in enumerate(media or []):
        kind = item.get("kind") or "image"
        if kind == "image":
            b64 = item.get("data") or ""
            if not b64:
                continue
            try:
                raw = base64.b64decode(b64)
            except Exception:
                continue
            if limit_bytes and len(raw) > limit_bytes:
                logger.info("图片超过大小上限(%dMB)，跳过：%d 字节", limit_bytes // 1024 // 1024, len(raw))
                continue
            ext = sniff_image_ext(raw)
            name = item.get("name") or f"image_{idx}{ext}"
            path = media_dir / f"{idx}{ext}"
            try:
                await asyncio.to_thread(path.write_bytes, raw)
            except OSError as exc:
                logger.warning("保存媒体失败：%s", exc)
                continue
            out.append({"kind": "image", "path": str(path), "name": name, "mime": item.get("mime") or "image/*"})
        elif kind == "file":
            # 文件/视频：记录引用，提醒时经 send.custom("file") 发送
            file_ref = item.get("file_ref") or ""
            if not file_ref and item.get("url"):
                file_ref = item.get("url")
            if not file_ref:
                continue
            # 若消息段带 size，检查大小上限
            size = parse_size_bytes(item.get("size"))
            if limit_bytes and size > limit_bytes:
                logger.info("文件超过大小上限(%dMB)，跳过：%d 字节", limit_bytes // 1024 // 1024, size)
                continue
            out.append({
                "kind": "file",
                "file_ref": file_ref,
                "name": item.get("name") or "附件",
                "mime": item.get("mime") or "application/octet-stream",
            })
    return out

def delete_task_media(data_dir: Path, task: dict[str, Any]) -> None:
    media = task.get("media") or []
    media_dir = media_directory(data_dir, str(task.get("id") or ""))
    # 删除落盘的图片
    for item in media:
        if item.get("kind") == "image" and item.get("path"):
            try:
                path = Path(item["path"]).resolve()
                if path.is_relative_to(media_dir.resolve()):
                    path.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        if media_dir.exists():
            # 仅当为空时删除目录
            if not any(media_dir.iterdir()):
                media_dir.rmdir()
    except OSError:
        pass
