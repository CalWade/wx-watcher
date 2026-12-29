"""Export a local conversation independently of monitoring, tasks and delivery."""

from ..domain.history import ExportRequest, Transcript, search_options
from .ports import HistoryContext, HistoryControl, HistoryGateway


class HistoryUseCases:
    operations = ("history-search", "history-export", "history-cancel")

    def __init__(self, context: HistoryContext, history: HistoryGateway):
        self.context = context
        self.history = history

    def handle(self, operation, data, *, control: HistoryControl | None = None):
        if operation == "history-cancel":
            return self.context.cancel_export(data.get("job_id"))
        if operation == "history-search":
            query, offset = search_options(data)
            profile = data.get("profile_id")
            config = self.context.history_config(profile)
            result = self.history.search(config, query, offset)
            if config != self.context.history_config(profile):
                raise ValueError("已切换账号，请重新搜索")
            return result
        if operation != "history-export" or control is None:
            raise ValueError("请通过导出任务启动")
        request = ExportRequest.parse(data)
        config = self.context.history_config(request.profile_id)
        control.check()
        with self.history.archive(config, request, control) as archive:
            if not archive.total:
                raise ValueError(
                    "此会话在所选日期内没有本机可读记录，请核对同步范围或调整日期"
                )
            transcript = Transcript(request, archive.name)
            control.update(phase="writing", total=archive.total, written=0)
            for row in archive.records():
                control.check()
                archive.write(transcript.record(row))
                if transcript.count % 250 == 0:
                    control.update(written=transcript.count)
            if transcript.count != archive.total:
                raise RuntimeError("写入条数和读取条数不一致，已停止导出")
            control.update(phase="verifying", written=transcript.count)
            summary = {
                "messages": transcript.count,
                "scanned": archive.scanned,
                "duplicates": archive.scanned - archive.total,
                "shards": archive.shards,
                "placeholders": transcript.placeholders,
                "unattributed": transcript.unattributed,
                "first": transcript.first,
                "last": transcript.last,
                "format": request.format,
                "masked": request.mask_names,
            }
            archive.verify(summary)
            with self.context.history_publication():
                if config != self.context.history_config(request.profile_id):
                    raise ValueError("账号已更改，导出已停止")
                control.publishing()
                return {**summary, **archive.publish()}
