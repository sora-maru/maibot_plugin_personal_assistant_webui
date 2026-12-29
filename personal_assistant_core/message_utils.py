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


def _field(value: Any, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def message_components(message: Any) -> list[Any] | tuple[Any, ...]:
    raw = _field(message, "raw_message")
    components = _field(raw, "components", raw)
    return components if isinstance(components, (list, tuple)) else []


def seg_type(seg: Any) -> str:
    return str(_field(seg, "format_name") or _field(seg, "type") or "").strip().lower()


def seg_data(seg: Any) -> str:
    return str(_field(seg, "data") or _field(seg, "text") or "").strip()


def seg_field(seg: Any, *names: str, default: str = "") -> Any:
    """从消息段取字段，兼容主程序 at/reply/file 段的 ``data`` 为字典的格式。

    优先从 ``seg["data"]`` 字典内取，再回退到段顶层（兼容旧/测试格式）。
    """
    for source in (_field(seg, "data"), seg):
        for name in names:
            value = _field(source, name)
            if value not in (None, ""):
                return value
    return default


def seg_target_id(seg: Any) -> str:
    seg = seg or {}
    t = seg_type(seg)
    if t == "at":
        return str(seg_field(seg, "target_user_id", "data")).strip()
    if t == "reply":
        return str(seg_field(seg, "target_message_id", "data")).strip()
    return str(seg_field(seg, "target_user_id", "target_message_id", "data")).strip()


def message_input_text(message: Any) -> str:
    return "".join(seg_data(seg) for seg in message_components(message) if seg_type(seg) == "text").strip()


def message_text(message: Any) -> str:
    """从消息里提取纯文本（text 段 + reply 引用内容标记）。"""
    parts: list[str] = []
    for seg in message_components(message):
        t = seg_type(seg)
        if t == "text":
            parts.append(seg_data(seg))
        elif t == "reply":
            content = str(seg_field(seg, "target_message_content") or "").strip()
            if content:
                parts.append(f"[引用] {content}")
    return "".join(parts).strip()


def message_reply_id(message: Any) -> str:
    for seg in message_components(message):
        if seg_type(seg) == "reply":
            return str(seg_field(seg, "target_message_id", "data")).strip()
    return ""


def message_at_ids(message: Any) -> list[str]:
    ids: list[str] = []
    for seg in message_components(message):
        if seg_type(seg) == "at":
            target = seg_target_id(seg)
            if target:
                ids.append(target)
    return ids


def message_media_segments(message: Any) -> list[Any]:
    out: list[Any] = []
    for seg in message_components(message):
        if seg_type(seg) in ("image", "file"):
            out.append(seg)
    return out


def _b64_decode_any(seg: Any) -> str:
    return str(seg_field(seg, "binary_data_base64", "image_base64", "base64", "data")).strip()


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


def normalize_platform(value: Any) -> str:
    return str(value or "").strip().lower() or "qq"


def normalize_user_id_for_platform(user_id: Any, platform: Any = "qq") -> str:
    """规范化用户标识：QQ 平台忽略前缀并小写，其它平台仅剥离同平台前缀以保留大小写。"""
    text = str(user_id or "").strip()
    plat = normalize_platform(platform)
    if not text:
        return ""
    if plat == "qq":
        return extract_plain_id(text)
    if ":" in text:
        prefix, rest = text.split(":", 1)
        if prefix.strip().lower() == plat:
            return rest.strip()
    return text


def same_user_identity(task: dict[str, Any], user_id: Any, platform: Any = "qq") -> bool:
    """判断任务是否属于指定平台与用户（无 source_platform 的旧数据默认视为 qq）。"""
    req_plat = normalize_platform(platform)
    task_plat = normalize_platform(task.get("source_platform"))
    if req_plat != task_plat:
        return False
    req_uid = normalize_user_id_for_platform(user_id, req_plat)
    task_uid = normalize_user_id_for_platform(task.get("user_id"), task_plat)
    return bool(req_uid) and req_uid == task_uid


def sanitize_error_text(error: Any, max_length: int = 200) -> str:
    """清洗并截断错误信息，避免暴露本机绝对文件路径。"""
    text = str(error or "").strip()
    if not text:
        return ""
    text = re.sub(r"[A-Za-z]:\\[^\s'\",;:]+", "<path>", text)
    text = re.sub(r"/(?:Users|home|var|tmp|opt|etc|root)/[^\s'\",;:]+", "<path>", text)
    return " ".join(text.split())[:max_length]
