"""A single, explicit conversation scope and the records safe to present for analysis."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import PurePath

CHAT_ID = re.compile(r"[A-Za-z0-9_.@-]{1,256}")
MEDIA = {
    3: (1, "图片"),
    34: (2, "语音"),
    42: (27, "名片"),
    43: (3, "视频"),
    47: (5, "表情"),
    48: (8, "位置"),
    50: (23, "通话"),
}
CARDS = {6: 4, 19: 26, 33: 24, 36: 24, 40: 26, 57: 25, 2000: 21, 2001: 20, 2003: 20}


def _day(value, *, following=False):
    if value == "":
        return None
    try:
        day = date.fromisoformat(value)
        if day.isoformat() != value or not 1970 <= day.year <= 9998:
            raise ValueError
        if following:
            day += timedelta(days=1)
        return int(datetime.combine(day, time.min).timestamp())
    except (TypeError, ValueError, OSError, OverflowError):
        raise ValueError("请使用有效的日期，格式为 YYYY-MM-DD") from None


@dataclass(frozen=True)
class ExportRequest:
    profile_id: str
    chat_id: str
    directory: str
    start: int | None
    end: int | None
    format: str
    part_bytes: int
    mask_names: bool

    @classmethod
    def parse(cls, data: dict) -> ExportRequest:
        chat = data.get("chat_id")
        if not isinstance(chat, str) or not CHAT_ID.fullmatch(chat):
            raise ValueError("请明确选择一个会话")
        profile = data.get("profile_id")
        if not isinstance(profile, str) or not profile:
            raise ValueError("请确认已连接的账号")
        directory = data.get("directory")
        if (
            not isinstance(directory, str)
            or "\0" in directory
            or not PurePath(directory).is_absolute()
        ):
            raise ValueError("请选择本机保存文件夹")
        start = _day(data.get("from", ""))
        end = _day(data.get("to", ""), following=True)
        if start is not None and end is not None and end <= start:
            raise ValueError("结束日期不能早于开始日期")
        fmt = data.get("format", "txt")
        if fmt not in ("txt", "jsonl"):
            raise ValueError("仅支持 TXT 和 JSONL")
        size = data.get("part_kib", 96)
        if type(size) is not int or size not in (0, 32, 96, 512, 2048):
            raise ValueError("请选择有效的分卷大小")
        mask = data.get("mask_names", True)
        if type(mask) is not bool:
            raise ValueError("发言人代号设置无效")
        return cls(profile, chat, directory, start, end, fmt, size * 1024, mask)

    @property
    def group(self):
        return self.chat_id.endswith("@chatroom")

    def includes(self, timestamp):
        return (self.start is None or timestamp >= self.start) and (
            self.end is None or timestamp < self.end
        )

    def title(self, name):
        if self.mask_names:
            return "群聊" if self.group else "私聊"
        return name


def search_options(data: dict):
    query = data.get("query", "")
    offset = data.get("offset", 0)
    if not isinstance(query, str) or len(query) > 100 or "\0" in query:
        raise ValueError("搜索关键词最多 100 个字")
    if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
        raise ValueError("请重新搜索会话")
    return query.strip(), offset


def readable_body(row):
    """Use the existing reader's rendered text. Never expose raw media payloads."""
    kind = row["type"] & 0xFFFF
    if kind in MEDIA:
        code, name = MEDIA[kind]
        return code, f"[{name}]", True
    if kind not in (1, 49, 10000, 10002):
        return 99, f"[其他消息 {kind}]", True
    code = {1: 0, 10000: 80, 10002: 81}.get(kind, CARDS.get(row["type"] >> 32, 7))
    content = row["content"]
    if not content:
        return code, "[无可读正文]", True
    if kind in (10000, 10002) and content.lstrip().startswith("<"):
        return code, "[系统消息]" if kind == 10000 else "[撤回消息]", True
    return code, content, False


class Transcript:
    """Aliases are consistent across parts of this export only."""

    def __init__(self, request: ExportRequest, name: str):
        self.request = request
        self.title = request.title(name)
        self.aliases = {}
        self.placeholders = 0
        self.unattributed = 0
        self.count = 0
        self.first = self.last = None

    def record(self, row):
        if row["chat_id"] != self.request.chat_id or not self.request.includes(
            row["created_at"]
        ):
            raise ValueError("会话或日期范围不一致，已停止导出")
        timestamp = row["created_at"]
        if self.last is not None and timestamp < self.last:
            raise ValueError("消息顺序不一致，已停止导出")
        if self.first is None:
            self.first = timestamp
        self.last = timestamp
        self.count += 1
        kind, content, placeholder = readable_body(row)
        self.placeholders += int(placeholder)
        sender = row["sender"]
        if self.request.group and sender and content.startswith(sender + ":\n"):
            content = content[len(sender) + 2 :]
        if kind in (80, 81):
            identity, label = "system", "系统"
        elif not sender:
            self.unattributed += 1
            identity, label = "unknown", "未知发言人"
        else:
            if sender not in self.aliases:
                self.aliases[sender] = len(self.aliases) + 1
            n = self.aliases[sender]
            identity = f"p{n}"
            label = f"成员{n:02d}"
            if row.get("is_self"):
                label = "我"
            elif not self.request.mask_names:
                label = row.get("sender_name") or sender
            if not self.request.mask_names:
                identity = sender
        return {
            "_type": "message",
            # Local citations must never be presented as WeChat's platform IDs.
            "exportId": f"m{self.count:07d}",
            "timestamp": timestamp,
            "sender": identity,
            "accountName": label,
            "type": kind,
            "content": content,
        }
