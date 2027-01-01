"""Keep rollback data and compact only completed demo archives."""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from app.ai import quality
from app.ai.context import HISTORY
from app.ai.data import DAY, WEEK
from app.ai.model import Network, VERSION

KEEP_MODELS = 24
KEEP_QUOTES = WEEK + DAY
KEEP_EQUITY = 90 * DAY
ARCHIVE = re.compile(r"(?:learning-\d{8}-\d{6}\.jsonl|market-observations\.jsonl-\d{8}-\d{6})")
BLOCK = 1024**2


def maintain(db):
    """Use the saved data watermark, never the wall clock or a failed fit."""
    row = db.execute("SELECT cutoff,report,weights FROM models ORDER BY cutoff DESC LIMIT 1").fetchone()
    if not row:
        return {}
    cutoff, report, weights = row
    report = json.loads(report)
    if report.get("version") != VERSION or not report.get("samples") or report["cutoff"] != cutoff:
        return {}
    Network.loads(weights)
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Price database needs repair")
    with db:
        quality.archive(db, cutoff)
        db.execute("DELETE FROM market_flow WHERE ts<?", (cutoff-KEEP_QUOTES,))
        db.execute("DELETE FROM historical_touches WHERE bucket<?", (cutoff-KEEP_QUOTES,))
        db.execute("DELETE FROM market_hours WHERE ended<?", (cutoff-HISTORY-KEEP_QUOTES,))
        db.execute("DELETE FROM model_trials WHERE bucket<?", (cutoff-KEEP_QUOTES,))
        db.execute("DELETE FROM model_notifications WHERE sent<?", (cutoff-90*DAY,))
        quotes = db.execute("DELETE FROM ticks WHERE ts<?", (cutoff - KEEP_QUOTES,)).rowcount
        db.execute("DELETE FROM minute_history WHERE ts<?", (cutoff - KEEP_QUOTES,))
        # An older winner and a frozen challenger can both outlive their hourly snapshots.
        models = db.execute("""DELETE FROM models WHERE cutoff NOT IN
                            (SELECT cutoff FROM models ORDER BY cutoff DESC LIMIT ?)
                            AND cutoff NOT IN (SELECT active FROM model_reviews ORDER BY reviewed DESC LIMIT 2)
                            AND cutoff NOT IN (SELECT candidate FROM model_reviews WHERE candidate IS NOT NULL
                                               ORDER BY reviewed DESC LIMIT 2)""", (KEEP_MODELS,)).rowcount
        db.execute("DELETE FROM model_reviews WHERE reviewed NOT IN (SELECT cutoff FROM models)")
        db.execute("DELETE FROM price_replays WHERE cutoff NOT IN (SELECT cutoff FROM models)")
        db.execute("DELETE FROM direction_replays WHERE cutoff NOT IN (SELECT cutoff FROM models)")
        db.execute("DELETE FROM direction_forecasts WHERE due<?", (cutoff - KEEP_QUOTES,))
        db.execute("DELETE FROM price_forecasts WHERE due<?", (cutoff - KEEP_QUOTES,))
        db.execute("DELETE FROM price_details WHERE bucket NOT IN (SELECT bucket FROM price_forecasts)")
        db.execute("DELETE FROM price_windows WHERE bucket NOT IN (SELECT bucket FROM price_forecasts)")
        db.execute("DELETE FROM price_volumes WHERE bucket<?", (cutoff - KEEP_QUOTES,))
        db.execute("DELETE FROM decision_log WHERE bucket<?", (cutoff - KEEP_QUOTES,))
        equity = db.execute("DELETE FROM equity WHERE ts<?", (cutoff - KEEP_EQUITY,)).rowcount
    free = db.execute("PRAGMA freelist_count").fetchone()[0]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    if free > max(256, pages // 4):
        db.execute("VACUUM")
    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    return {"quotes": quotes, "models": models, "equity": equity}


def _verify(source: Path, target: Path):
    with source.open("rb") as raw, gzip.open(target, "rb") as packed:
        while True:
            block = raw.read(BLOCK)
            if packed.read(BLOCK) != block:
                raise ValueError(f"Archive mismatch: {source.name}")
            if not block:
                return


def compress_archives(db, logs: Path):
    """Only immutable reset files. Publish a verified copy before releasing space."""
    if not maintain(db):
        raise ValueError("Train and verify the model before compacting archives")
    directory = logs / "reset_archive" / "scalping"
    stats = {"files": 0, "before": 0, "after": 0}
    if not directory.is_dir() or directory.is_symlink():
        return stats
    for path in sorted(directory.iterdir()):
        if not ARCHIVE.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        target = path.with_name(path.name + ".gz")
        if target.is_symlink():
            continue
        original = path.stat()
        if not target.exists():
            with NamedTemporaryFile(dir=directory, prefix=".pack-", delete=False) as tmp:
                staging = Path(tmp.name)
                try:
                    with gzip.GzipFile(fileobj=tmp, mode="wb", compresslevel=5) as out, path.open("rb") as src:
                        while block := src.read(BLOCK):
                            out.write(block)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    _verify(path, staging)
                    os.link(staging, target)  # Never overwrite a pre-existing backup.
                finally:
                    staging.unlink(missing_ok=True)
        else:
            _verify(path, target)
        current = path.stat()
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (
                original.st_ino, original.st_size, original.st_mtime_ns):
            raise ValueError(f"Source changed: {path.name}")
        if target.stat().st_size >= original.st_size:
            continue
        fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        with db:
            db.execute("""UPDATE OR IGNORE imported SET path=?,size=?,modified=?
                         WHERE path=? AND size=? AND modified=?""",
                       (str(target.resolve()), target.stat().st_size, target.stat().st_mtime_ns,
                        str(path.resolve()), original.st_size, original.st_mtime_ns))
        path.unlink()
        stats["files"] += 1
        stats["before"] += original.st_size
        stats["after"] += target.stat().st_size
    return stats
