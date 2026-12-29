"""Exercise the complete export on generated multi-year, overlapping local shards."""

import argparse
import hashlib
import json
import resource
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from test_pipeline import CHAT, TABLE, Fixture

from wx_watcher.application.history import HistoryUseCases
from wx_watcher.infrastructure.clock import SystemClock
from wx_watcher.infrastructure.history import LocalHistory
from wx_watcher.infrastructure.history_job import ExportControl


def run(count, encrypted, fmt):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fixture = Fixture(root, encrypted=encrypted)
        config = fixture.config
        config.state_dir.mkdir()
        try:
            dbs = [
                fixture.shard,
                *(fixture.add_shard(n, f"member_{n}") for n in range(1, 4)),
            ]
            for n, db in enumerate(dbs):
                db.exec(
                    f'DELETE FROM "{TABLE}";'
                    f"WITH RECURSIVE items(i) AS (SELECT {n} UNION ALL SELECT i+4 FROM items WHERE i+4 < {count}) "
                    f'INSERT INTO "{TABLE}" SELECT i/4+1, i+1, 1410000000+(i/2)*(350000000/({count}/2)), 1,2,'
                    "'合成消息 '||i||'，用于检验超长会话。',1000 FROM items;"
                    "PRAGMA wal_checkpoint(TRUNCATE);"
                )
            context = SimpleNamespace(
                history_config=lambda profile: config, history_publication=nullcontext
            )
            op = HistoryUseCases(context, LocalHistory(SystemClock()))
            started = time.monotonic()
            result = op.handle(
                "history-export",
                {
                    "profile_id": "synthetic",
                    "directory": str(root),
                    "chat_id": CHAT,
                    "format": fmt,
                },
                control=ExportControl({}),
            )
            elapsed = time.monotonic() - started
            target = Path(result.pop("directory"))
            manifest = json.loads((target / "manifest.json").read_text())
            seen = 0
            for part in manifest["files"]:
                path = target / part["file"]
                with path.open("rb") as stream:
                    if (
                        hashlib.file_digest(stream, "sha256").hexdigest()
                        != part["sha256"]
                    ):
                        raise RuntimeError("part digest mismatch")
                with path.open(encoding="utf-8") as stream:
                    if fmt == "jsonl":
                        assert json.loads(next(stream))["_type"] == "header"
                    else:
                        for _ in range(3):
                            next(stream)
                    for line in stream:
                        if fmt == "jsonl":
                            msg = json.loads(line)
                            body = msg["content"]
                            assert msg["exportId"] == f"m{seen + 1:07d}"
                        else:
                            assert line.startswith(f"m{seen + 1:07d}  ")
                            body = next(stream).strip().removeprefix("│ ")
                        if body != f"合成消息 {seen}，用于检验超长会话。":
                            raise RuntimeError(
                                "missing, repeated or misordered message"
                            )
                        seen += 1
            assert seen == count == result["messages"]
            return {
                "synthetic": True,
                "backend": config.backend,
                "export_seconds": round(elapsed, 2),
                "peak_process_mib": round(
                    resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                    / (1048576 if sys.platform == "darwin" else 1024),
                    1,
                ),
                "independently_verified": seen,
                **result,
            }
        finally:
            fixture.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100000)
    parser.add_argument("--encrypted", action="store_true")
    parser.add_argument("--format", choices=["txt", "jsonl"], default="txt")
    args = parser.parse_args()
    if not 4 <= args.count <= 10000000:
        parser.error("Choose a count between 4 and 10,000,000")
    print(json.dumps(run(args.count, args.encrypted, args.format), indent=2))
