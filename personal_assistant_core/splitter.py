from __future__ import annotations

import random
import re

def _is_english_letter(char: str) -> bool:
    """检查字符是否为英文字母（忽略大小写）。"""
    return bool(char) and "a" <= char.lower() <= "z"

def _split_into_sentence_segments(text: str) -> list[tuple[str, str]]:
    """把文本断句成 (句子, 尾随分隔符) 元组，并按概率合并。

    复刻主程序 ``src/chat/utils/utils.py`` 的规则断句器：
    分隔符（,，。; 空格 换行）作为分割点，引号内不拆、冒号旁不拆、
    数字/英文间空格不拆；按文本长度决定合并强度。
    """
    # 预处理换行
    text = re.sub(r"\n\s*\n+", "\n", text)
    text = re.sub(r"\n\s*([，,。;\s])", r"\n\1", text)
    text = re.sub(r"([，,。;\s])\s*\n", r"\1\n", text)

    len_text = len(text)
    if len_text < 3:
        if random.random() < 0.01:
            return [(char, "") for char in text]
        return [(text, "")]

    # 标记引号内部（避免在引号内分割）
    quote_chars = {'"', "'", "“", "”", "‘", "’", "「", "」", "『", "』"}
    inside_quote = [False] * len_text
    in_quote = False
    current_quote_char = ""
    for idx, ch in enumerate(text):
        if ch in quote_chars:
            if not in_quote:
                in_quote = True
                current_quote_char = ch
                inside_quote[idx] = False
            else:
                if ch == current_quote_char or ch in {'"', "'"} and current_quote_char in {'"', "'"}:
                    in_quote = False
                    current_quote_char = ""
                inside_quote[idx] = False
        else:
            inside_quote[idx] = in_quote

    separators = {"，", ",", " ", "。", ";", "\n"}
    segments: list[tuple[str, str]] = []
    current_segment = ""
    i = 0
    while i < len(text):
        char = text[i]
        if char in separators:
            if inside_quote[i]:
                can_split = False
            else:
                if char == "\n":
                    can_split = True
                else:
                    can_split = True
                    if i > 0 and text[i - 1] in {":", "："}:
                        can_split = False
                    if i < len(text) - 1 and text[i + 1] in {":", "："}:
                        can_split = False
                    if can_split and char == " " and i > 0 and i < len(text) - 1:
                        prev_char = text[i - 1]
                        next_char = text[i + 1]
                        if prev_char in {"-", "—"} or next_char in {"-", "—"}:
                            can_split = False
                        else:
                            prev_is_alnum = prev_char.isdigit() or _is_english_letter(prev_char)
                            next_is_alnum = next_char.isdigit() or _is_english_letter(next_char)
                            if prev_is_alnum and next_is_alnum:
                                can_split = False
            if can_split:
                if current_segment:
                    segments.append((current_segment, char))
                elif char in {" ", "\n"}:
                    segments.append(("", char))
                current_segment = ""
            else:
                current_segment += char
        else:
            current_segment += char
        i += 1

    if current_segment:
        segments.append((current_segment, ""))
    segments = [(content, sep) for content, sep in segments if content or sep]
    if not segments:
        return [(text, "")] if text else []

    # 概率合并（按原始长度决定分割强度）
    if len_text < 12:
        split_strength = 0.2
    elif len_text < 32:
        split_strength = 0.6
    else:
        split_strength = 0.7
    merge_probability = 1.0 - split_strength

    merged: list[tuple[str, str]] = []
    idx = 0
    while idx < len(segments):
        current_content, current_sep = segments[idx]
        if idx + 1 < len(segments) and current_content and current_sep != "\n" and random.random() < merge_probability:
            next_content, next_sep = segments[idx + 1]
            if next_content:
                merged.append((current_content + current_sep + next_content, next_sep))
            else:
                merged.append((current_content, next_sep))
            idx += 2
        else:
            merged.append((current_content, current_sep))
            idx += 1

    sentence_segments = [(c, s) for c, s in merged if c and c.strip()]
    sentence_segments = [
        (normalized, sep)
        for sentence, sep in sentence_segments
        if (normalized := re.sub(r"[^\S\r\n]*[\r\n]+[^\S\r\n]*", " ", sentence).strip())
    ]
    return sentence_segments

def _merge_segments_to_max_count(segments: list[tuple[str, str]], max_count: int) -> list[str]:
    """把断句结果压缩到最多 max_count 条消息（补回句间分隔符避免硬拼）。"""
    if len(segments) <= max_count:
        return [content for content, _sep in segments]
    if max_count <= 0:
        return [content for content, _sep in segments]
    group_size = (len(segments) + max_count - 1) // max_count
    merged: list[str] = []
    for start in range(0, len(segments), group_size):
        group = segments[start : start + group_size]
        parts: list[str] = []
        for pos, (content, sep) in enumerate(group):
            parts.append(content)
            if pos < len(group) - 1:
                parts.append(sep)
        merged.append("".join(parts).strip())
    return [m for m in merged if m]
