"""Synthetic conversations only. No real profiles, service start, or external calls."""

import errno
import hashlib
import json
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import CancelledError
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import zstandard
from support.sandbox import SandboxResources
from test_pipeline import CHAT, GROUP, TABLE, Fixture

from wx_watcher.controller import Controller
from wx_watcher.infrastructure.history import HistoryIndex
from wx_watcher.infrastructure.history_files import PartWriter
from wx_watcher.infrastructure.history_job import ExportControl
from wx_watcher.infrastructure.history_source import _check_wal, owner_name, pinned_copy

PERSON = "user_private"
PERSON_TABLE = "Msg_" + hashlib.md5(PERSON.encode()).hexdigest()


class HistoryExportTests(unittest.TestCase):
    encrypted = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.output = self.folder / "output"
        self.output.mkdir(mode=0o755)
        self.fixture = f = Fixture(self.folder / "data", self.encrypted)
        self.addCleanup(f.close)
        self.controller = c = Controller(self.folder / "app")
        self.addCleanup(c.pool.shutdown, wait=True)
        c.services.shutdown_event.set()
        c.state.add_profile(f.root, "dummy-ref", "测试账号")
        c.dependencies.resources = SandboxResources(c.state, f)
        self.profile = c.state.profile()["id"]
        self.payload = {
            "profile_id": self.profile,
            "chat_id": CHAT,
            "format": "jsonl",
            "directory": str(self.output),
        }
        f.contact.exec(f"""
            ALTER TABLE contact ADD COLUMN alias TEXT;
            INSERT INTO contact VALUES ('{PERSON}','同名联系人','同名备注','Anna-a');
            INSERT INTO contact VALUES ('user_other','同名联系人','同名备注','Anna-b');
            INSERT INTO contact VALUES ('wxid_alice','成员小明','客服小明','');
        """)
        f.shard.exec(f"""
            CREATE TABLE "{PERSON_TABLE}" AS SELECT * FROM "{TABLE}" WHERE 0;
            INSERT INTO "{PERSON_TABLE}" VALUES(3, 5000, 1720000040, 1, 2, '仅在私聊出现', 0);
        """)

    def run_export(self, **changes):
        control = ExportControl({})
        return self.controller.history_use_cases.handle(
            "history-export", {**self.payload, **changes}, control=control
        )

    def search(self, query="", offset=0):
        return self.controller.perform(
            "history-search",
            {"profile_id": self.profile, "query": query, "offset": offset},
        )

    def read(self, result):
        folder = Path(result["directory"])
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual(len(manifest["files"]), result["parts"])
        self.assertEqual(manifest["messages"], result["messages"])
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        for file in folder.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertIn("分卷提示词", (folder / "README.txt").read_text())
        index = (folder / "INDEX.txt").read_text().splitlines()
        self.assertEqual(len(index), len(manifest["files"]) + 1)
        records = []
        for row, part in zip(index[1:], manifest["files"], strict=True):
            self.assertIn(part["file"], row)
            self.assertIn(part["start_id"], row)
            self.assertIn(part["end_id"], row)
            path = folder / part["file"]
            self.assertEqual(
                hashlib.sha256(path.read_bytes()).hexdigest(), part["sha256"]
            )
            self.assertEqual(path.stat().st_size, part["bytes"])
            lines = [json.loads(s) for s in path.read_text().splitlines()]
            self.assertEqual(lines[0]["_type"], "header")
            self.assertEqual(lines[0]["chatlab"]["version"], "0.0.2")
            self.assertEqual(lines[0]["meta"]["platform"], "wechat")
            self.assertEqual(lines[0]["meta"]["name"], manifest["title"])
            self.assertEqual(lines[0]["meta"]["type"], manifest["type"])
            self.assertEqual(part["messages"], len(lines) - 1)
            self.assertEqual(part["start_id"], lines[1]["exportId"])
            self.assertEqual(part["end_id"], lines[-1]["exportId"])
            self.assertNotIn("platformMessageId", lines[1])
            records.extend(lines[1:])
        self.assertEqual(len(records), result["messages"])
        return manifest, records

    def test_private_group_and_helper_search_with_literal_keywords_and_pages(self):
        same = self.search("同名")["items"]
        self.assertEqual(len(same), 2)
        self.assertNotEqual(same[0]["username"], same[1]["username"])
        self.assertEqual(self.search("ANNA-A")["items"][0]["username"], PERSON)
        self.assertEqual(self.search("同名备注")["items"], same)
        self.assertTrue(self.search(GROUP)["items"][0]["group"])
        self.assertFalse(self.search(PERSON)["items"][0]["group"])
        self.assertEqual(self.search("文件传输")["items"][0]["username"], "filehelper")
        for value in ["' OR 1=1--", "%", "~\n.echo on", "没找到"]:
            self.assertEqual(self.search(value)["items"], [])
        self.fixture.contact.exec(
            "WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<10010) "
            "INSERT INTO contact SELECT 'user_'||n,'分页'||n,'','' FROM numbers;"
        )
        result = self.search("分页")
        self.assertEqual(result["next_offset"], 40)
        self.assertEqual(len(self.search("分页", 10000)["items"]), 10)
        self.assertEqual(self.search("分页10010")["items"][0]["username"], "user_10010")

    def test_export_private_history_unmonitored_uses_names_only_with_opt_in(self):
        self.controller.state.update(chat_id=CHAT, group_name=GROUP)
        before = self.controller.state.file.read_bytes()
        self.controller.dependencies.resources.logged_in = False
        result = self.run_export(chat_id=PERSON, mask_names=False)
        manifest, rows = self.read(result)
        self.assertEqual(manifest["type"], "private")
        self.assertEqual(manifest["title"], "同名备注")
        self.assertEqual([r["content"] for r in rows], ["仅在私聊出现"])
        self.assertEqual(rows[0]["accountName"], "客服小明")
        self.assertEqual(rows[0]["sender"], "wxid_alice")
        self.assertEqual(self.controller.state.file.read_bytes(), before)
        self.assertFalse((self.controller.state.home / "profiles").exists())
        self.assertNotIn("仅在私聊出现", json.dumps(result, ensure_ascii=False))
        self.assertFalse(self.controller.services.running())

    def test_preserves_compressed_private_text_and_group_punctuation(self):
        messages = ["wxid_alice:\n原样保留", "Note: 书面通知\n包含换行", "标题:\n正文"]
        for i, text in enumerate(messages):
            blob = zstandard.ZstdCompressor().compress(text.encode())
            self.fixture.shard.exec(
                f"""INSERT INTO "{PERSON_TABLE}" VALUES
                ({i + 10}, 0, {1721000000 + i}, 1, 2, X'{blob.hex()}', 5);"""
            )
        manifest, records = self.read(self.run_export(chat_id=PERSON))
        self.assertEqual(manifest["messages"], 4)
        self.assertEqual([r["content"] for r in records[1:]], messages)
        self.fixture.insert(self.fixture.shard, 2, "wxid_not_sender:\n参考")
        self.assertEqual(
            self.read(self.run_export())[1][-1]["content"], "wxid_not_sender:\n参考"
        )

    def test_exact_owner_avoids_incorrect_self_labels_for_ambiguous_accounts(self):
        reader = self.controller.reader()
        with pinned_copy(
            self.fixture.root / "contact/contact.db", self.folder, lambda: None
        ) as path:
            self.assertEqual(owner_name(reader, path, "wxid_alice_5abc"), "wxid_alice")
            self.assertEqual(owner_name(reader, path, "wxid_alice"), "wxid_alice")
            self.assertEqual(owner_name(reader, path, "missing"), "")
        self.fixture.contact.exec(
            "INSERT INTO contact VALUES ('wxid_alice_5abc','同名','','');"
        )
        with pinned_copy(
            self.fixture.root / "contact/contact.db", self.folder, lambda: None
        ) as path:
            self.assertEqual(owner_name(reader, path, "wxid_alice_5abc"), "")

    def test_duplicate_at_a_page_boundary_cannot_silently_drop_a_message(self):
        self.fixture.shard.exec(f"""
            DELETE FROM "{PERSON_TABLE}";
            WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<512)
            INSERT INTO "{PERSON_TABLE}" SELECT n,100+n,1700000000,1,2,'测试'||n,0 FROM numbers;
            INSERT INTO "{PERSON_TABLE}" VALUES(512,0,1723000000,1,2,'边界',0);
        """)
        with self.assertRaisesRegex(ValueError, "无法确认完整性"):
            self.run_export(chat_id=PERSON)
        self.assertFalse(list(self.output.iterdir()))

    def test_large_rows_respect_page_byte_budget_and_invalid_text_fails_closed(self):
        self.fixture.shard.exec(f"""
            INSERT INTO "{PERSON_TABLE}" VALUES (4,0,1723000000,1,2,printf('%.*c',4194400,'x'),0);
            INSERT INTO "{PERSON_TABLE}" VALUES (5,0,1723000001,1,2,'结尾',0);
        """)
        with patch.object(
            HistoryIndex, "add", autospec=True, side_effect=HistoryIndex.add
        ) as add:
            result = self.run_export(chat_id=PERSON)
            self.assertEqual(add.call_count, 3)
        _, rows = self.read(result)
        self.assertEqual(len(rows[1]["content"]), 4194400)
        self.assertEqual(rows[2]["content"], "结尾")
        self.assertEqual(result["oversized"], 1)
        self.fixture.shard.exec(
            f"""INSERT INTO "{PERSON_TABLE}" VALUES(6,0,1723000001,1,2,X'fffe',0);"""
        )
        with self.assertRaisesRegex(ValueError, "正文完整性"):
            self.run_export(chat_id=PERSON)
        self.assertEqual(list(self.output.iterdir()), [Path(result["directory"])])

    def test_multi_year_nonmonotonic_shards_duplicates_missing_ids_and_same_second(
        self,
    ):
        f = self.fixture
        other = f.add_shard(12, "wxid_alice")
        f.insert(other, 1, "已有消息")
        other.exec(f"""
            INSERT INTO "{TABLE}" VALUES (2, 102, 1400000000, 1, 2, '最早', 5);
            INSERT INTO "{TABLE}" VALUES (3, 0, 1700000000, 1, 2, '同一秒', 5);
            INSERT INTO "{TABLE}" VALUES (4, 0, 1700000000, 1, 2, '同一秒', 5);
            INSERT INTO "{TABLE}" VALUES (5, 102, 1400000000, 1, 2, '同号不同内容', 5);
        """)
        f.shard.exec(
            f"""INSERT INTO "{TABLE}" VALUES (2, 101, 1760000000, 1, 2, '最近', 5);"""
        )
        before = {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in f.root.rglob("*")
            if p.is_file()
        }
        result = self.run_export()
        after = {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in f.root.rglob("*")
            if p.is_file()
        }
        self.assertEqual(before, after)
        self.assertEqual(result["shards"], 2)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(result["scanned"], 7)
        self.assertEqual(result["messages"], 6)
        manifest, rows = self.read(result)
        self.assertEqual(
            [r["content"] for r in rows],
            ["最早", "同号不同内容", "已有消息", "同一秒", "同一秒", "最近"],
        )
        self.assertEqual(manifest["first"], 1400000000)
        self.assertEqual(manifest["last"], 1760000000)
        self.assertEqual({r["sender"] for r in rows}, {"p1"})
        self.assertNotIn("wxid_", str(rows))
        self.assertNotIn(GROUP, str(manifest))
        self.assertNotIn(CHAT, str(manifest))

    def test_committed_wal_and_date_limits_both_edges(self):
        day = int(datetime(2024, 1, 1).timestamp())
        next_day = int(datetime(2024, 1, 2).timestamp())
        self.fixture.shard.exec(f"""
            INSERT INTO "{TABLE}" VALUES
            (2, 202, {day - 1}, 1, 2, '前一天', 0),
            (3, 203, {day}, 1, 2, '第一秒', 0),
            (4, 204, {next_day - 1}, 1, 2, '最后一秒', 0),
            (5, 205, {next_day}, 1, 2, '后一天', 0);
            BEGIN;
            INSERT INTO "{TABLE}" VALUES (6, 206, {day + 60}, 1, 2, '未提交', 0);
        """)
        result = self.run_export(**{"from": "2024-01-01", "to": "2024-01-01"})
        if self.encrypted:
            self.fixture.shard.exec("ROLLBACK;")
        else:
            self.fixture.shard.conn.rollback()
        manifest, rows = self.read(result)
        self.assertEqual([r["content"] for r in rows], ["第一秒", "最后一秒"])
        self.assertEqual(manifest["start_inclusive"], day)
        self.assertEqual(manifest["end_exclusive"], next_day)

    def test_large_pages_utf8_split_complete_messages_and_single_file(self):
        self.fixture.shard.exec(f"""
            WITH RECURSIVE numbers(n) AS (VALUES(2) UNION ALL SELECT n+1 FROM numbers WHERE n<1535)
            INSERT INTO "{TABLE}" SELECT n,100+n,1700000000,1,2,'原文🔍'||n,1000 FROM numbers;
        """)
        huge = "一条消息完整保留🚩\n" * 1500
        self.fixture.insert(self.fixture.shard, 1536, huge)
        result = self.run_export(part_kib=32)
        manifest, records = self.read(result)
        self.assertGreater(len(manifest["files"]), 5)
        self.assertEqual(len(records), 1536)
        self.assertEqual(
            [r["content"] for r in records[1:-1]],
            [f"原文🔍{n}" for n in range(2, 1536)],
        )
        self.assertEqual({r["accountName"] for r in records}, {"成员01"})
        self.assertEqual(records[-1]["content"], huge)
        self.assertEqual(result["oversized"], 1)
        self.assertTrue(
            all(
                part["bytes"] <= 32768 or part["messages"] == 1
                for part in manifest["files"]
            )
        )
        again = self.run_export(part_kib=0)
        self.assertNotEqual(again["directory"], result["directory"])
        self.assertEqual(again["parts"], 1)
        self.assertEqual(again["oversized"], 0)
        self.assertEqual(self.read(again)[1], records)

    def test_txt_handles_cards_compression_multiline_and_placeholders(self):
        blob = zstandard.ZstdCompressor().compress(
            "wxid_alice:\n群里问好\n第二行".encode()
        )
        self.fixture.shard.exec(f"""
            INSERT INTO "{TABLE}" VALUES
            (2, 102, 1700000001, 1, 2, X'{blob.hex()}', 5),
            (3, 103, 1700000002, 3, 2, '<msg secret="test">raw</msg>', 5),
            (4, 104, 1700000003, 49, 2, '<msg><appmsg><type>57</type><title>引用答复</title><refermsg><content>原问题</content></refermsg></appmsg></msg>', 5),
            (5, 105, 1700000004, 34, 0, '<raw>secret</raw>', 5);
        """)
        result = self.run_export(format="txt")
        body = (Path(result["directory"]) / "part-000001.txt").read_text()
        for expected in [
            "m0000005",
            "群里问好\n  │ 第二行",
            "[图片]",
            "引用答复",
            "原问题",
            "[语音]",
            "未知发言人",
        ]:
            self.assertIn(expected, body)
        for absent in ["wxid_alice", "secret", CHAT, "仅在私聊出现"]:
            self.assertNotIn(absent, body)
        self.assertEqual(result["placeholders"], 2)
        self.assertEqual(result["unattributed"], 1)
        _, rows = self.read(self.run_export())
        self.assertEqual(rows[3]["type"], 25)

    def test_no_silent_empty_or_partial_success_and_no_source_output(self):
        for data, error in [
            ({"chat_id": "filehelper"}, "没有本机"),
            ({"chat_id": "absent"}, "重新搜索"),
            ({"profile_id": "stale"}, "账号已更改"),
            ({"directory": str(self.fixture.root / "message")}, "保存文件夹"),
            ({"directory": str(self.folder / "absent")}, "不可用"),
        ]:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.run_export(**data)
        second = self.fixture.add_shard(1, "wxid_b")
        second.exec(
            f'ALTER TABLE "{TABLE}" RENAME COLUMN message_content TO not_supported;'
        )
        with self.assertRaisesRegex(ValueError, "尚未适配"):
            self.run_export()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_cancelled_or_damaged_output_is_cleaned_and_can_be_retried(self):
        for failure in (
            CancelledError(),
            OSError(errno.ENOSPC, "synthetic-private"),
            PermissionError("private"),
            subprocess.TimeoutExpired("private", 2),
            sqlite3.OperationalError("private"),
        ):
            with (
                self.subTest(kind=type(failure)),
                patch.object(PartWriter, "write", side_effect=failure),
                self.assertRaises((CancelledError, RuntimeError, ValueError)) as err,
            ):
                self.run_export()
            self.assertNotIn("private", str(err.exception))
            self.assertEqual(list(self.output.iterdir()), [])
        finish = PartWriter._finish_part

        def corrupt(writer):
            finish(writer)
            (writer.staging / writer.parts[0]["file"]).write_bytes(b"bad")

        with (
            patch.object(PartWriter, "_finish_part", corrupt),
            self.assertRaisesRegex(RuntimeError, "校验失败"),
        ):
            self.run_export()
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(self.run_export()["messages"], 1)

    def test_cancel_is_immediate_even_with_both_workers_busy(self):
        c = self.controller
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = PartWriter.write

        def pause(writer, record):
            original(writer, record)
            started.set()
            release.wait(10)

        def submit(op, data):
            return c.jobs[c.submit(op, data)["job_id"]]

        with patch.object(PartWriter, "write", pause):
            c.pool.submit(release.wait, 10)
            job = submit("history-export", self.payload)
            self.assertTrue(started.wait(10))
            self.assertEqual(job["progress"]["phase"], "writing")
            self.assertEqual(submit("history-export", self.payload)["status"], "failed")
            self.assertEqual(
                submit("history-cancel", {"job_id": "invalid"})["status"], "failed"
            )
            cancel = submit("history-cancel", {"job_id": job["id"]})
            self.assertTrue(cancel["result"]["cancel_requested"])
            self.assertTrue(job["progress"]["cancelling"])
            release.set()
            deadline = time.monotonic() + 5
            while job["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertNotIn("已有消息", str(job))

    def test_changed_profile_during_export_prevents_publication(self):
        original = PartWriter.verify

        def switch(writer, summary):
            original(writer, summary)
            self.controller.state.update(active_profile="")

        with (
            patch.object(PartWriter, "verify", switch),
            self.assertRaisesRegex(ValueError, "账号"),
        ):
            self.run_export()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_rejects_symlinks_and_catalogue_change(self):
        link = self.folder / "link"
        link.symlink_to(self.fixture.root)
        with self.assertRaisesRegex(ValueError, "保存文件夹"):
            self.run_export(directory=str(link))
        path = self.fixture.root / "message/message_4.db"
        path.symlink_to(self.fixture.root / "message/message_0.db")
        with self.assertRaisesRegex(ValueError, "资料文件"):
            self.run_export()
        path.unlink()
        original = HistoryIndex.add

        def add(index, page, number):
            original(index, page, number)
            path.touch()

        with (
            patch.object(HistoryIndex, "add", add),
            self.assertRaisesRegex(RuntimeError, "分片"),
        ):
            self.run_export()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_copy_retries_and_detects_corrupt_wal(self):
        src = self.fixture.root / "message/message_0.db"
        sample = self.folder / "fake-wal"
        wal = Path(str(src) + "-wal").read_bytes()
        self.assertGreater(len(wal), 32)
        for data in [
            b"abc",
            b"!" * 32,
            wal[:-1],
            wal[:24] + b"bad!" * 2 + wal[32:],
            wal[:56] + bytes([wal[56] ^ 1]) + wal[57:],
        ]:
            sample.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "日志"):
                _check_wal(sample, lambda: None)
        with (
            patch(
                "wx_watcher.infrastructure.history_source.fingerprint",
                side_effect=[(i, None) for i in range(6)],
            ),
            self.assertRaisesRegex(RuntimeError, "持续变化"),
            pinned_copy(src, self.folder, lambda: None),
        ):
            self.fail("changed snapshot accepted")


class EncryptedHistoryTests(HistoryExportTests):
    encrypted = True
