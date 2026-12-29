"""On-disk staging and stable ordering for a one-off local history export."""

from __future__ import annotations

import errno
import hashlib
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import zstandard

from .history_files import PartWriter, destination
from .history_source import catalogue, history_source, scan, sender_labels


@contextmanager
def _errors():
    try:
        yield
    except PermissionError:
        raise ValueError(
            "无法读写所选位置，请检查资料读取权限与保存文件夹权限"
        ) from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("读取本机资料超时，请在同步完成后重试") from None
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise RuntimeError("可用空间不足，请释放空间或更换保存位置") from None
        raise RuntimeError("无法读写本机文件，请检查资料是否可用和保存位置") from None
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            raise RuntimeError("本机暂存空间不足，请释放空间后重试") from None
        raise RuntimeError("本机记录读取或排序失败，未生成完整导出") from None
    except (zstandard.ZstdError, UnicodeError, TypeError, OverflowError):
        raise RuntimeError("本机消息格式无法完整读取，已停止导出") from None


class HistoryIndex:
    """Private temporary SQLite store; RAM does not scale with total message bytes."""

    def __init__(self, db, request):
        self.db = db
        self.request = request
        self.scanned = self.total = 0
        self.names = {}
        self.owner = ""
        db.executescript("""
            PRAGMA temp_store=FILE;
            PRAGMA cache_size=-4096;
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE history(
                stamp INTEGER NOT NULL, shard INTEGER NOT NULL, position INTEGER NOT NULL,
                sender TEXT NOT NULL, kind INTEGER NOT NULL, body TEXT NOT NULL,
                duplicate_key BLOB UNIQUE,
                PRIMARY KEY(stamp, shard, position)
            ) WITHOUT ROWID;
        """)

    def add(self, page, shard):
        for msg in page:
            if msg["chat_id"] != self.request.chat_id or not self.request.includes(
                msg["created_at"]
            ):
                raise ValueError("读取会话或时间范围不符")
            server = msg["server_id"]
            duplicate_key = None
            # Only a positive server ID plus identical message data can merge copies.
            if server.isdecimal() and server.strip("0"):
                fields = [
                    server,
                    str(msg["created_at"]),
                    str(msg["type"]),
                    msg["sender"],
                    msg["content"],
                ]
                duplicate_key = hashlib.sha256("\0".join(fields).encode()).digest()
            result = self.db.execute(
                "INSERT INTO history VALUES(?,?,?,?,?,?,?) ON CONFLICT(duplicate_key) DO NOTHING",
                (
                    msg["created_at"],
                    shard,
                    msg["local_id"],
                    msg["sender"],
                    msg["type"],
                    msg["content"],
                    duplicate_key,
                ),
            )
            self.scanned += 1
            self.total += result.rowcount
        self.db.commit()

    def participants(self):
        cursor = self.db.execute("SELECT DISTINCT sender FROM history WHERE sender<>''")
        while batch := cursor.fetchmany(250):
            yield [row[0] for row in batch]

    def records(self):
        for timestamp, sender, kind, body in self.db.execute(
            "SELECT stamp, sender, kind, body FROM history ORDER BY stamp, shard, position"
        ):
            yield {
                "chat_id": self.request.chat_id,
                "created_at": timestamp,
                "sender": sender,
                "is_self": bool(sender and sender == self.owner),
                "sender_name": self.names.get(sender),
                "type": kind,
                "content": body,
            }


class _Archive:
    def __init__(self, index, writer, name, shards):
        self.name, self.shards = name, shards
        self.total, self.scanned = index.total, index.scanned
        self.records = index.records
        self.write, self.verify, self.publish = (
            writer.write,
            writer.verify,
            writer.publish,
        )


class LocalHistory:
    def __init__(self, clock):
        self.clock = clock

    def search(self, config, query, offset):
        with _errors(), history_source(config) as source:
            return catalogue(source, lambda: None, query=query, offset=offset)

    @contextmanager
    def archive(self, config, request, control):
        with _errors(), history_source(config, request.chat_id) as source:
            parent = destination(config, request.directory)
            selected = catalogue(source, control.check, exact=request.chat_id)
            found = selected["items"]
            if len(found) != 1 or found[0]["username"] != request.chat_id:
                raise ValueError("会话已变化，请重新搜索并选择一个会话")
            name = found[0]["name"]
            db = sqlite3.connect("")
            try:
                index = HistoryIndex(db, request)
                shards = scan(source, request, index, control)
                index.owner = selected["owner"]
                if not request.mask_names:
                    index.names = sender_labels(
                        source, index.participants(), control.check
                    )
                with TemporaryDirectory(
                    dir=parent, prefix=".notebridge-export-"
                ) as staging:
                    writer = PartWriter(
                        Path(staging),
                        request,
                        request.title(name),
                        control,
                        self.clock.time(),
                    )
                    try:
                        yield _Archive(index, writer, name, shards)
                    finally:
                        writer.close()
            finally:
                db.close()
