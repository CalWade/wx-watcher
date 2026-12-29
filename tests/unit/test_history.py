import unittest
from concurrent.futures import CancelledError
from contextlib import nullcontext
from datetime import datetime
from unittest.mock import Mock

from wx_watcher.application.history import HistoryUseCases
from wx_watcher.domain.history import (
    ExportRequest,
    Transcript,
    readable_body,
    search_options,
)
from wx_watcher.infrastructure.history_job import ExportControl

OPTIONS = {"profile_id": "fixture", "chat_id": "example@chatroom", "directory": "/tmp"}
MESSAGE = {
    "chat_id": OPTIONS["chat_id"],
    "sender": "person_a",
    "type": 1,
    "created_at": 1700000000,
    "content": "原文\n第二行",
}


class ExportRulesTests(unittest.TestCase):
    def test_dates_are_local_inclusive_days_and_open_bounds_are_supported(self):
        request = ExportRequest.parse(
            {**OPTIONS, "from": "2024-02-29", "to": "2024-02-29"}
        )
        day = int(datetime(2024, 2, 29).timestamp())
        next_day = int(datetime(2024, 3, 1).timestamp())
        self.assertFalse(request.includes(day - 1))
        self.assertTrue(request.includes(day))
        self.assertTrue(request.includes(next_day - 1))
        self.assertFalse(request.includes(next_day))
        self.assertTrue(request.group)
        self.assertTrue(request.mask_names)
        self.assertEqual(request.part_bytes, 98304)
        self.assertEqual(request.format, "txt")
        self.assertTrue(ExportRequest.parse(OPTIONS).includes(day))
        self.assertEqual(ExportRequest.parse({**OPTIONS, "part_kib": 0}).part_bytes, 0)
        self.assertIsNone(ExportRequest.parse({**OPTIONS, "to": "2023-04-01"}).start)

    def test_invalid_export_and_search_requests_are_rejected(self):
        for field, value in (
            ("profile_id", ""),
            ("profile_id", 123),
            ("chat_id", None),
            ("chat_id", "a' or 1=1"),
            ("chat_id", "a\n"),
            ("chat_id", ""),
            ("directory", "subfolder"),
            ("directory", "/tmp/\0"),
            ("directory", None),
            ("format", "zip"),
            ("part_kib", True),
            ("part_kib", -2),
            ("mask_names", "yes"),
            ("from", "2024-02-30"),
            ("from", "20241231"),
            ("to", 57),
            ("to", "9999-01-01"),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                ExportRequest.parse({**OPTIONS, field: value})
        with self.assertRaisesRegex(ValueError, "结束日期"):
            ExportRequest.parse({**OPTIONS, "from": "2025-01-01", "to": "2024-12-31"})
        for data in (
            {"query": 3},
            {"query": "a" * 101},
            {"query": "\0"},
            {"offset": -1},
            {"offset": True},
        ):
            with self.assertRaises(ValueError):
                search_options(data)
        self.assertEqual(search_options({"query": " a "}), ("a", 0))

    def test_aliases_are_stable_and_only_sender_headers_are_masked(self):
        t = Transcript(ExportRequest.parse(OPTIONS), "私有群名")
        self.assertEqual(t.title, "群聊")
        first = t.record({**MESSAGE, "content": "person_a:\n你好 person_a"})
        second = t.record({**MESSAGE, "sender": "person_b"})
        third = t.record(MESSAGE)
        self.assertEqual(first["sender"], third["sender"])
        self.assertEqual(first["content"], "你好 person_a")
        self.assertEqual(first["accountName"], "成员01")
        self.assertNotEqual(first["sender"], second["sender"])
        self.assertEqual(third["content"], MESSAGE["content"])
        self.assertEqual(third["exportId"], "m0000003")
        self.assertEqual(t.record({**MESSAGE, "is_self": True})["accountName"], "我")
        self.assertEqual(t.record({**MESSAGE, "sender": ""})["sender"], "unknown")
        self.assertEqual(t.unattributed, 1)
        self.assertEqual(t.record({**MESSAGE, "type": 10000})["sender"], "system")
        self.assertEqual(t.record({**MESSAGE, "type": 3})["content"], "[图片]")
        self.assertEqual(t.placeholders, 1)
        unmasked = Transcript(
            ExportRequest.parse({**OPTIONS, "mask_names": False}), "群名称"
        )
        self.assertEqual(unmasked.title, "群名称")
        self.assertEqual(unmasked.record(MESSAGE)["accountName"], "person_a")
        self.assertEqual(
            unmasked.record({**MESSAGE, "sender_name": "备注"})["accountName"], "备注"
        )
        private = Transcript(
            ExportRequest.parse({**OPTIONS, "chat_id": "friend"}), "未导出"
        )
        self.assertEqual(private.title, "私聊")
        self.assertEqual(
            private.record(
                {**MESSAGE, "chat_id": "friend", "content": "person_a:\n文字"}
            )["content"],
            "person_a:\n文字",
        )

    def test_wrong_scope_and_reverse_order_cannot_appear_in_output(self):
        t = Transcript(ExportRequest.parse({**OPTIONS, "from": "2021-01-01"}), "name")
        t.record(MESSAGE)
        for bad in (
            {"chat_id": "somebody"},
            {"created_at": 1},
            {"created_at": MESSAGE["created_at"] - 1},
        ):
            with self.assertRaises(ValueError):
                t.record({**MESSAGE, **bad})

    def test_nontext_records_do_not_leak_raw_payloads(self):
        for kind, name in [
            (3, "图片"),
            (34, "语音"),
            (43, "视频"),
            (10000, "系统消息"),
            (10002, "撤回消息"),
            (800, "其他消息"),
        ]:
            code, body, placeholder = readable_body(
                {**MESSAGE, "type": kind, "content": "<xml>secret</xml>"}
            )
            self.assertTrue(placeholder)
            self.assertNotIn("secret", body)
            self.assertIn(name, body)
            self.assertNotEqual(code, 0)
        self.assertEqual(readable_body({**MESSAGE, "content": ""})[1], "[无可读正文]")
        self.assertEqual(readable_body({**MESSAGE, "type": 49 + (57 << 32)})[0], 25)


class HistoryUseCaseTests(unittest.TestCase):
    def setUp(self):
        self.context = Mock()
        self.context.history_config.return_value = "initial"
        self.context.history_publication.return_value = nullcontext()
        self.archive = Mock(total=1, scanned=2, shards=2)
        self.archive.name = "合成会话"
        self.archive.records.return_value = [MESSAGE]
        self.archive.publish.return_value = {"parts": 1}
        self.history = Mock()
        self.history.archive.return_value = nullcontext(self.archive)
        self.cases = HistoryUseCases(self.context, self.history)
        self.control = ExportControl({})

    def export(self):
        return self.cases.handle("history-export", OPTIONS, control=self.control)

    def test_search_cancel_and_identity_changes(self):
        self.history.search.return_value = {"items": []}
        self.assertEqual(self.cases.handle("history-search", OPTIONS), {"items": []})
        self.context.history_config.side_effect = ["before", "after"]
        with self.assertRaisesRegex(ValueError, "切换"):
            self.cases.handle("history-search", OPTIONS)
        self.cases.handle("history-cancel", {"job_id": "first"})
        self.context.cancel_export.assert_called_once_with("first")
        for op in ("history-export", "invalid"):
            with self.assertRaises(ValueError):
                self.cases.handle(op, {})

    def test_export_checks_counts_and_publishes_only_verified_output(self):
        self.archive.total = 250
        self.archive.scanned = 251
        self.archive.records.return_value = [MESSAGE] * 250
        result = self.export()
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(result["messages"], 250)
        self.assertEqual(self.archive.write.call_count, 250)
        self.assertEqual(self.control.job["progress"]["written"], 250)
        self.assertEqual(self.archive.method_calls[-2][0], "verify")
        self.assertEqual(self.archive.method_calls[-1][0], "publish")
        self.assertFalse(self.control.cancel())
        self.assertNotIn(MESSAGE["content"], str(result))

    def test_failure_or_change_of_account_at_publication_leaves_no_result(self):
        self.context.history_config.side_effect = ["before", "after"]
        with self.assertRaisesRegex(ValueError, "账号已更改"):
            self.export()
        self.archive.publish.assert_not_called()

    def test_cancellation_cannot_publish_even_if_requested_during_verification(self):
        self.archive.verify.side_effect = lambda _: self.control.cancel()
        with self.assertRaises(CancelledError):
            self.export()
        self.archive.publish.assert_not_called()
        self.assertTrue(self.control.job["progress"]["cancelling"])

    def test_empty_or_incomplete_history_never_reports_success(self):
        self.archive.total = 0
        with self.assertRaisesRegex(ValueError, "没有本机可读"):
            self.export()
        self.archive.total = 2
        with self.assertRaisesRegex(RuntimeError, "条数"):
            self.export()
        self.archive.publish.assert_not_called()
