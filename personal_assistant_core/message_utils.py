from __future__ import annotations

import re
from typing import Any

def extract_plain_id(value: Any) -> str:
    """归一化 QQ 号（兼容 'qq:10001' 前缀）。"""
    text = str(value or "").strip().lower()
    if ":" in text:
        text = text.split(":", 1)[1]
    return text.strip()


def _capture_key(platform: Any, source_stream: Any, group_id: Any, user_id: Any) -> tuple[str, str, str, str]:
    """规范化收集窗口所属会话；流和群标识保留大小写以免混淆会话。"""
    return (
        str(platform or "").strip().lower() or "qq",
        str(source_stream or "").strip(),
        str(group_id or "").strip(),
        extract_plain_id(user_id),
    )


def parse_size_bytes(value: Any) -> int:
    """把文件大小解析成字节数（兼容 int / "1024" / "1.5MB" / "300KB" / "2GB"）。

    无法解析时返回 0（表示未知，调用方跳过上限检查）。
    """
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip()
    if not text:
        return 0
    m = re.match(r"^([0-9.]+)\s*([KMGTP]?)(?:B|iB)?$", text, re.IGNORECASE)
    if not m:
        try:
            return max(0, int(text))
        except ValueError:
            return 0
    num = float(m.group(1))
    unit = m.group(2).upper()
    factor = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}.get(unit, 1)
    return int(num * factor)


def sniff_image_ext(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"GIF":
        return ".gif"
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    return ".jpg"


def seg_type(seg: Any) -> str:
    return str((seg or {}).get("type") or "").strip().lower()


def seg_data(seg: Any) -> str:
    return str((seg or {}).get("data") or "").strip()


def seg_field(seg: Any, *names: str, default: str = "") -> Any:
    """从消息段取字段，兼容主程序 at/reply/file 段的 ``data`` 为字典的格式。

    优先从 ``seg["data"]`` 字典内取，再回退到段顶层（兼容旧/测试格式）。
    """
    seg = seg or {}
    data = seg.get("data")
    if isinstance(data, dict):
        for n in names:
            v = data.get(n)
            if v not in (None, ""):
                return v
    for n in names:
        v = seg.get(n)
        if v not in (None, ""):
            return v
    return default


def seg_target_id(seg: Any) -> str:
    seg = seg or {}
    t = seg_type(seg)
    if t == "at":
        return str(seg_field(seg, "target_user_id", "data")).strip()
    if t == "reply":
        return str(seg_field(seg, "target_message_id", "data")).strip()
    return str(seg_field(seg, "target_user_id", "target_message_id", "data")).strip()


def message_text(message: Any) -> str:
    """从消息里提取纯文本（text 段 + reply 引用内容标记）。"""
    parts: list[str] = []
    for seg in (message or {}).get("raw_message") or []:
        t = seg_type(seg)
        if t == "text":
            parts.append(seg_data(seg))
        elif t == "reply":
            content = str(seg_field(seg, "target_message_content") or "").strip()
            if content:
                parts.append(f"[引用] {content}")
    return "".join(parts).strip()


def message_reply_id(message: Any) -> str:
    for seg in (message or {}).get("raw_message") or []:
        if seg_type(seg) == "reply":
            return str(seg_field(seg, "target_message_id", "data")).strip()
    return ""


def message_at_ids(message: Any) -> list[str]:
    ids: list[str] = []
    for seg in (message or {}).get("raw_message") or []:
        if seg_type(seg) == "at":
            target = seg_target_id(seg)
            if target:
                ids.append(target)
    return ids


def message_media_segments(message: Any) -> list[Any]:
    out: list[Any] = []
    for seg in (message or {}).get("raw_message") or []:
        if seg_type(seg) in ("image", "file"):
            out.append(seg)
    return out


def _b64_decode_any(seg: Any) -> str:
    return str(
        (seg or {}).get("binary_data_base64")
        or (seg or {}).get("image_base64")
        or (seg or {}).get("base64")
        or (seg or {}).get("data")
        or ""
    ).strip()


def matches_admin(admin_ids: list[str], user_id: str, platform: str = "") -> bool:
    identity = str(user_id or "").strip()
    source = str(platform or "").strip().lower()
    if not identity:
        return False
    for entry in admin_ids:
        value = str(entry or "").strip()
        if ":" in value:
            entry_platform, entry_id = value.split(":", 1)
            if source == entry_platform.strip().lower() and identity == entry_id.strip():
                return True
        elif value and extract_plain_id(value) == extract_plain_id(identity):
            return True
    return False
