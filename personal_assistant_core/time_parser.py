from __future__ import annotations

import math
import re
import time
from calendar import monthrange
from datetime import datetime, timedelta
from typing import Any
REPEAT_RULES = {"once", "daily", "weekdays", "weekly", "monthly", "interval"}

def _safe_remind_at(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
        if not math.isfinite(timestamp):
            return None
        datetime.fromtimestamp(timestamp)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return timestamp


def _reminder_deadline(task: dict[str, Any]) -> float:
    """无效时间仅在比较时视为无限远，避免误触发或误清理。"""
    timestamp = _safe_remind_at(task.get("next_retry_at")) or _safe_remind_at(task.get("remind_at"))
    return timestamp if timestamp is not None else math.inf


def _format_reminder_time(task: dict[str, Any], pattern: str = "%m-%d %H:%M") -> str:
    timestamp = _safe_remind_at(task.get("remind_at"))
    return datetime.fromtimestamp(timestamp).strftime(pattern) if timestamp is not None else "时间无效"


def _parse_cn_number(text: str) -> float | None:
    """中文/阿拉伯数字转数值：'一'->1、'两'->2、'半'->0.5、'十'->10、'十五'->15。"""
    t = (text or "").strip()
    if not t:
        return None
    try:
        return float(t)
    except (ValueError, TypeError):
        pass
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if t == "十":
        return 10.0
    if t == "半":
        return 0.5
    if len(t) == 1:
        return float(digits[t]) if t in digits else None
    if len(t) == 2 and t[0] == "十":
        return 10.0 + digits.get(t[1], 0)
    if len(t) == 2 and t[1] == "十":
        return float(digits.get(t[0], 0)) * 10
    if len(t) == 3 and t[1] == "十":
        return float(digits.get(t[0], 0)) * 10 + digits.get(t[2], 0)
    return None

def _parse_remind_at(value: Any, now: datetime) -> float | None:
    """把 LLM 返回的时间解析成时间戳：支持绝对格式、数字时间戳、相对时间（一分钟后等）。"""
    if value is None:
        return None
    raw = str(value or "").strip()
    if not raw:
        return None
    now_ts = now.timestamp()

    # 尝试多种绝对时间格式
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            continue

    # 纯数字：秒级/毫秒级时间戳
    try:
        ts = float(raw)
        if ts > 1e9:
            return ts
        if ts > 1e6:
            return ts
    except (ValueError, TypeError):
        pass

    # 相对时间：N小时[+N分]/N分钟/N天后（小时分支在前，避免"1小时30分后"被分钟分支误判）
    def _num(s: str) -> float | None:
        return _parse_cn_number(s)

    m = re.search(r"([0-9]+|[一二两三四五六七八九十半]+)\s*小时(?:\s*([0-9]+|[一二两三四五六七八九十]+)\s*分钟?)?\s*后", raw)
    if m and (h := _num(m.group(1))) is not None:
        extra = 0.0
        if m.group(2):
            extra = float(_num(m.group(2)) or 0) * 60
        return now_ts + h * 3600 + extra
    m = re.search(r"([0-9]+|[一二两三四五六七八九十半]+)\s*(?:分钟|分)\s*后", raw)
    if m and (n := _num(m.group(1))) is not None:
        return now_ts + n * 60
    m = re.search(r"([0-9]+|[一二两三四五六七八九十]+)\s*天\s*后", raw)
    if m and (d := _num(m.group(1))) is not None:
        return now_ts + d * 86400

    # 明天/今天/今晚 + H点[M分] / H:M
    day_off = 0
    lowered = raw
    if re.search(r"明天|明早|明日", raw):
        day_off = 1
    elif re.search(r"后天", raw):
        day_off = 2
    elif re.search(r"今天|今晚|现在", raw):
        day_off = 0
    elif re.search(r"明晚", raw):
        day_off = 1
    # 时段词：晚上/下午/中午/早上/上午（12小时制调整由用户文本+LLM负责，这里仅定位时刻）
    hm = re.search(r"([0-9]{1,2})\s*[点时:：]\s*([0-9]{1,2})?\s*分?", raw)
    if hm:
        hour = int(hm.group(1))
        minute = int(hm.group(2) or 0)
        # 若带"下午/晚上/今晚/傍晚"且 hour<12，视为 24 小时制
        if re.search(r"下午|晚上|今晚|傍晚|夜里|晚", raw) and hour < 12:
            hour += 12
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            return None
        base = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        target = base + timedelta(days=day_off)
        return target.timestamp()
    # 仅"明天"无时刻：取明天同一时刻
    if day_off:
        return (now + timedelta(days=day_off)).timestamp()

    return None



def normalize_repeat_rule(value: Any = None, repeat_daily: bool = False) -> str:
    if value is None:
        return "daily" if repeat_daily else "once"
    rule = str(value).strip().lower()
    if rule not in REPEAT_RULES:
        raise ValueError("重复方式无效")
    return rule


def normalize_repeat_weekdays(value: Any = None) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list) or any(type(day) is not int or not 0 <= day <= 6 for day in value):
        raise ValueError("每周重复日期必须为周一至周日的编号列表")
    return sorted(set(value))


def normalize_monthday(value: Any, remind_at: Any = None) -> int:
    if value is None or value == "":
        timestamp = _safe_remind_at(remind_at)
        return datetime.fromtimestamp(timestamp).day if timestamp is not None else 1
    if isinstance(value, bool):
        raise ValueError("每月重复日期必须是 1 至 31 的整数")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped.isdigit():
            raise ValueError("每月重复日期必须是 1 至 31 的整数")
        value = int(stripped)
    if type(value) is not int or not 1 <= value <= 31:
        raise ValueError("每月重复日期必须是 1 至 31 的整数")
    return value


def normalize_interval_hours(value: Any) -> float:
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError("重复间隔必须介于 0.5 和 8760 小时之间")
    try:
        hours = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("重复间隔必须介于 0.5 和 8760 小时之间") from exc
    if not math.isfinite(hours) or not 0.5 <= hours <= 8760:
        raise ValueError("重复间隔必须介于 0.5 和 8760 小时之间")
    return hours


def repeat_fields(task: dict[str, Any]) -> dict[str, Any]:
    try:
        rule = normalize_repeat_rule(task.get("repeat_rule"), bool(task.get("repeat_daily")))
    except ValueError:
        rule = "daily" if task.get("repeat_daily") else "once"
    try:
        days = normalize_repeat_weekdays(task.get("repeat_weekdays")) if rule == "weekly" else []
    except ValueError:
        days = []
    try:
        monthday = normalize_monthday(task.get("repeat_monthday"), task.get("remind_at")) if rule == "monthly" else None
    except ValueError:
        monthday = None
    try:
        interval = normalize_interval_hours(task.get("repeat_interval_hours")) if rule == "interval" else None
    except ValueError:
        interval = None
    return {
        "repeat_rule": rule,
        "repeat_weekdays": days,
        "repeat_daily": rule == "daily",
        "repeat_monthday": monthday,
        "repeat_interval_hours": interval,
        "repeat_label": format_repeat_label(rule, days, monthday, interval),
    }


def extract_repeat_parts(value: Any) -> tuple[str, list[int], int | None, float | None]:
    """从 ReminderResult 或 (rule, days) 元组安全提取全部周期字段。"""
    if isinstance(value, ReminderResult):
        return (
            value.repeat_rule,
            list(value.repeat_weekdays or []),
            value.repeat_monthday,
            value.repeat_interval_hours,
        )
    if isinstance(value, tuple) and len(value) >= 2:
        return str(value[0] or "once"), list(value[1] or []), None, None
    return "once", [], None, None


def detect_repeat_from_text(text: str) -> tuple[str, list[int]]:
    monthly = re.search(r"每月\s*(月底|月末|最后一天|([0-9]{1,2}|[一二三四五六七八九十]+)\s*[号日])", text)
    if monthly:
        day = _parse_cn_number(monthly[2]) if monthly[2] else 31
        day_int = int(day) if day and 1 <= int(day) <= 31 else 31
        return ReminderResult(("monthly", []), "monthly", [], day_int, None)
    interval = re.search(r"每隔\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十半]+)\s*(?:个)?(小时|天|分钟)", text)
    if interval:
        num = _parse_cn_number(interval[1])
        if num is not None and num > 0:
            hours = num * {"小时": 1.0, "天": 24.0, "分钟": 1.0 / 60.0}[interval[2]]
            if 0.5 <= hours <= 8760:
                return ReminderResult(("interval", []), "interval", [], None, round(hours, 4))
    if re.search(r"(?:每个)?工作日", text):
        return "weekdays", []
    if re.search(r"每天|每日", text):
        return "daily", []
    matches = re.findall(r"每(?:周|星期|逢周|逢星期)\s*([一二三四五六日天1-7](?:[、，,和及与\s]*[一二三四五六日天1-7])*)", text)
    mapping = {char: index for index, char in enumerate("一二三四五六日")}
    mapping.update({str(index + 1): index for index in range(7)})
    mapping["天"] = 6
    days = sorted({mapping[char] for match in matches for char in match if char in mapping})
    return ("weekly", days) if days else ("once", [])


def compute_next_remind_at(remind_at: Any, repeat_rule: str, repeat_weekdays: Any = None,
                           now: float | None = None, *, repeat_monthday: Any = None,
                           repeat_interval_hours: Any = None) -> float:
    rule = normalize_repeat_rule(repeat_rule)
    days = normalize_repeat_weekdays(repeat_weekdays) if rule == "weekly" else []
    if rule == "once" or (rule == "weekly" and not days):
        raise ValueError("任务不是有效的周期任务")
    current = time.time() if now is None else now
    original = _safe_remind_at(remind_at)
    if original is None:
        raise ValueError("提醒时间无效")
    floor_ts = max(current, original)
    if rule == "interval":
        step = normalize_interval_hours(repeat_interval_hours) * 3600
        steps = math.floor((floor_ts - original) / step) + 1
        return original + steps * step
    base = datetime.fromtimestamp(original)
    today = datetime.fromtimestamp(current)
    if rule == "monthly":
        day = normalize_monthday(repeat_monthday, original)
        start_year, start_month = max((base.year, base.month), (today.year, today.month))
        index = start_year * 12 + start_month - 1
        for offset in range(14):
            year, month = divmod(index + offset, 12)
            month += 1
            target = datetime(
                year, month, min(day, monthrange(year, month)[1]),
                base.hour, base.minute, base.second, base.microsecond,
            )
            if target.timestamp() > floor_ts:
                return target.timestamp()
        raise ValueError("无法计算下次提醒时间")
    candidate = datetime.combine(max(base.date() + timedelta(days=1), today.date()), base.time())
    for offset in range(8):
        target = candidate + timedelta(days=offset)
        matches = (
            rule == "daily"
            or (rule == "weekdays" and target.weekday() < 5)
            or (rule == "weekly" and target.weekday() in days)
        )
        if matches and target.timestamp() > current:
            return target.timestamp()
    raise ValueError("无法计算下次提醒时间")


def format_repeat_label(rule: str, weekdays: list[int] | None = None, monthday: int | None = None, interval_hours: float | None = None) -> str:
    if rule == "weekly":
        return "每周" + "、".join("一二三四五六日"[day] for day in (weekdays or []))
    if rule == "monthly":
        return f"每月 {monthday} 日" if monthday and monthday != 31 else "每月月底"
    if rule == "interval":
        if interval_hours:
            if interval_hours >= 24 and interval_hours % 24 == 0:
                return f"每 {int(interval_hours // 24)} 天"
            return f"每隔 {interval_hours:g} 小时"
        return "固定间隔"
    return {"once": "单次", "daily": "每日", "weekdays": "工作日"}.get(rule, "单次")


class ReminderResult(tuple):
    def __new__(cls, values: tuple, rule: str, weekdays: list[int], monthday: int | None = None, interval_hours: float | None = None):
        result = super().__new__(cls, values)
        result.repeat_rule = rule
        result.repeat_weekdays = weekdays
        result.repeat_monthday = monthday
        result.repeat_interval_hours = interval_hours
        return result
