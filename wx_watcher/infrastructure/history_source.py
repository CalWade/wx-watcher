"""Private, bounded copies for the existing local reader. No live writer connections."""

from __future__ import annotations

import os
import re
import struct
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from .._vendor.wechat_decrypt.wal_snapshot import _checksum
from ..domain.history import CHAT_ID
from ..source import WeChatSource, fingerprint

PAGE = 4096
SEARCH_LIMIT = 40


def _check_wal(path, check):
    """SQLite ignores a corrupt tail. Distinguish it from a harmless generation reset."""
    with path.open("rb") as stream:
        header = stream.read(32)
        if not header:
            return
        if len(header) != 32:
            raise ValueError("消息日志头不完整，请稍后重试")
        magic, version, size = struct.unpack(">III", header[:12])
        if magic not in (0x377F0682, 0x377F0683) or version != 3007000 or size != PAGE:
            raise ValueError("消息日志结构未适配")
        order = "<" if magic == 0x377F0682 else ">"
        state = _checksum(header[:24], order)
        if state != struct.unpack(">II", header[24:]):
            raise ValueError("消息日志头校验失败")
        while frame := stream.read(24 + PAGE):
            check()
            if len(frame) < 24 + PAGE:
                raise ValueError("消息日志不完整，请在同步完成后重试")
            if frame[8:16] != header[16:24]:
                break
            state = _checksum(frame[:8] + frame[24:], order, state)
            if state != struct.unpack(">II", frame[16:24]):
                raise ValueError("消息日志校验失败，请稍后重新导出")


def _copy(source, target, check):
    if source.is_symlink() or not source.is_file():
        raise ValueError("资料文件不可用，无法确认本机来源")
    with (
        os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src,
        target.open("wb") as dst,
    ):
        os.fchmod(dst.fileno(), 0o600)
        remaining = os.fstat(src.fileno()).st_size
        while remaining:
            check()
            block = src.read(min(1024 * 1024, remaining))
            if not block:
                return False
            dst.write(block)
            remaining -= len(block)
        return True


@contextmanager
def pinned_copy(source, base, check):
    """Keep one stable file pair at a time. SQLite handles committed frames on the copy."""
    with TemporaryDirectory(dir=base, prefix="history-") as tmp:
        main = Path(tmp) / "copy.db"
        wal = Path(str(main) + "-wal")
        for _ in range(3):
            check()
            before = fingerprint(source)
            try:
                if not _copy(source, main, check):
                    continue
                if before[1] is not None:
                    if not _copy(Path(str(source) + "-wal"), wal, check):
                        continue
                else:
                    wal.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            if before == fingerprint(source):
                if wal.exists():
                    _check_wal(wal, check)
                yield main
                return
        raise RuntimeError("本机资料持续变化，请在同步完成后重新导出")


def _literal(text: str):
    # Hex also prevents newlines in user input becoming CLI commands.
    return "CAST(X'" + text.encode().hex() + "' AS TEXT)"


def contacts(reader, path, *, query="", offset=0, exact=None):
    def read(sql):
        return reader.snapshot_rows(path, sql)

    columns = {r["name"] for r in read("PRAGMA table_info(contact);")}
    if "username" not in columns:
        raise ValueError("无法识别本机通讯录格式")
    fields = ",".join(
        f"coalesce({name},'') AS {name}" if name in columns else f"'' AS {name}"
        for name in ("nick_name", "remark", "alias")
    )
    base = (
        f"SELECT username,{fields} FROM contact WHERE username IS NOT NULL "
        "AND length(username) BETWEEN 1 AND 256 AND username NOT GLOB '*[^A-Za-z0-9_.@-]*' "
        "AND username <> 'filehelper' UNION ALL SELECT 'filehelper','文件传输助手','',''"
    )
    key = _literal(query)
    where = (
        f"username={_literal(exact)}"
        if exact is not None
        else " OR ".join(
            f"instr(lower({col}),lower({key}))>0"
            for col in ("username", "nick_name", "remark", "alias")
        )
    )
    rows = read(
        f"SELECT * FROM ({base}) WHERE {where} "
        "ORDER BY CASE WHEN username='filehelper' THEN 0 "
        "WHEN username LIKE '%@chatroom' THEN 1 ELSE 2 END,username "
        f"LIMIT {SEARCH_LIMIT + 1} OFFSET {int(offset)};"
    )
    results = [
        {
            "username": row["username"],
            "name": row["remark"]
            or row["nick_name"]
            or row["alias"]
            or row["username"],
            "alias": row["alias"],
            "group": row["username"].endswith("@chatroom"),
        }
        for row in rows[:SEARCH_LIMIT]
    ]
    return {
        "items": results,
        "next_offset": offset + SEARCH_LIMIT if len(rows) > SEARCH_LIMIT else None,
    }


@contextmanager
def history_source(config, chat=""):
    # Each export owns its reader and its cache, even when setup or monitoring is active.
    with TemporaryDirectory(dir=config.state_dir, prefix="export-read-") as work:
        source = WeChatSource(
            replace(config, chat_id=chat, group_name="", state_dir=Path(work))
        )
        try:
            yield source
        finally:
            source.reader.close()


def catalogue(source, check, **filters):
    root = source.config.db_root
    contact = root / "contact/contact.db"
    if contact.parent.is_symlink() or not contact.resolve().is_relative_to(
        root.resolve()
    ):
        raise ValueError("通讯录须位于已连接账号的资料目录")
    with pinned_copy(contact, source.config.state_dir, check) as copy:
        result = contacts(source.reader, copy, **filters)
        if "exact" in filters:
            result["owner"] = owner_name(source.reader, copy, root.parent.name)
        return result


def owner_name(reader, path, account):
    """Only label the user as self if the local catalogue confirms one candidate."""
    if not re.fullmatch(r"wxid_[A-Za-z0-9_]+", account):
        return ""
    candidates = {account, re.sub(r"_[a-fA-F0-9]{4}$", "", account)}
    wanted = ",".join(_literal(name) for name in sorted(candidates))
    rows = reader.snapshot_rows(
        path, f"SELECT username FROM contact WHERE username IN ({wanted}) LIMIT 2;"
    )
    return rows[0]["username"] if len(rows) == 1 else ""


def shard_list(root):
    folder = root / "message"
    if folder.is_symlink():
        raise ValueError("消息目录不能使用符号链接")
    paths = sorted(
        (p for p in folder.iterdir() if re.fullmatch(r"message_\d+\.db", p.name)),
        key=lambda p: int(p.stem.split("_")[1]),
    )
    if not paths:
        raise ValueError("未找到本机消息分片，请先确认本机已同步历史记录")
    return paths


def scan(source, request, index, control):
    """Separate source snapshots from chronological sorting, with no monitor state."""
    root = source.config.db_root
    paths = shard_list(root)
    control.update(phase="reading", shards=len(paths), scanned=0)
    for number, path in enumerate(paths, 1):
        control.update(shard=number)
        with pinned_copy(path, source.config.state_dir, control.check) as copy:
            for page in source.history_pages(
                copy, path.name, request.chat_id, request.start, request.end
            ):
                control.check()
                index.add(page, number)
                control.update(scanned=index.scanned)
    if paths != shard_list(root):
        raise RuntimeError("本机消息分片在导出时发生变化，请在同步完成后重试")
    return len(paths)


def sender_labels(source, senders, check):
    """Look up only participants in the selected conversation if names were requested."""
    names = {}
    with pinned_copy(
        source.config.db_root / "contact/contact.db", source.config.state_dir, check
    ) as copy:
        columns = {
            r["name"]
            for r in source.reader.snapshot_rows(copy, "PRAGMA table_info(contact);")
        }
        selection = [
            "nullif(" + key + ",'')"
            for key in ("remark", "nick_name", "alias")
            if key in columns
        ]
        label = (
            "coalesce(" + ",".join([*selection, "username"]) + ")"
            if selection
            else "username"
        )
        for batch in senders:
            check()
            wanted = ",".join(_literal(s) for s in batch if CHAT_ID.fullmatch(s))
            if wanted:
                rows = source.reader.snapshot_rows(
                    copy,
                    f"SELECT username,{label} AS name FROM contact WHERE username IN ({wanted});",
                )
                names.update((r["username"], r["name"]) for r in rows)
    return names
