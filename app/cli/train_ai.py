"""Import local XRP data, verify the model and trim the retained data after success."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import time

from app.ai.data import MARKET, STEP, connect, import_week
from app.ai.model import train
from app.ai.policy import Limits
from app.ai.retention import compress_archives, maintain
from app.core.settings import load_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compact-archives", action="store_true", help="Verify and gzip old reset files")
    args = parser.parse_args()
    settings = load_settings()
    if settings.trading_mode != "demo" or settings.trade_market != MARKET:
        parser.error("Only KRW-XRP demo data is supported")
    now = time.time()
    cutoff = int(now // STEP) * STEP - STEP
    with closing(connect(settings.storage_dir / "ai-xrp")) as db:
        imported = import_week(db, settings.learning_log_dir, now)
        _, report = train(db, cutoff, Limits.from_settings(settings))
        compact = maintain(db)
        if args.compact_archives:
            compact["archives"] = compress_archives(db, settings.learning_log_dir)
    v = report["validation"]
    v["benchmark"] = v.pop("curve")[-1][-1]
    v["fills"] = len(v["fills"])
    print(json.dumps(dict(imported=imported, report=report, removed=compact), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
