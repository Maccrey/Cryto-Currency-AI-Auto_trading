"""Verify a market's model on local data and trim its retained data after success."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import replace
import json
import time

from app.ai.data import MARKET, MARKETS, STEP, connect, import_week, market_root
from app.ai.model import train
from app.ai.preferences import demo_config
from app.ai.retention import compress_archives, maintain
from app.core.settings import load_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKETS, help="Train this KRW pair from its isolated local history")
    parser.add_argument("--compact-archives", action="store_true", help="Verify and gzip old reset files")
    args = parser.parse_args()
    settings = load_settings()
    market = args.market or settings.trade_market
    if settings.trading_mode != "demo" or market not in MARKETS:
        parser.error("Select a supported demo pair")
    if market != MARKET and args.compact_archives:
        parser.error("Only the original XRP demo has legacy archives")
    settings = replace(settings, trade_market=market, trade_coin=market[4:])
    now = time.time()
    cutoff = int(now // STEP) * STEP - STEP
    with closing(connect(market_root(settings.storage_dir, market))) as db:
        imported = import_week(db, settings.learning_log_dir, now) if market == MARKET else {}
        _, limits, _ = demo_config(db, settings)
        _, report = train(db, cutoff, limits, market=market)
        compact = maintain(db)
        if args.compact_archives:
            compact["archives"] = compress_archives(db, settings.learning_log_dir)
    v = report["validation"]
    v["benchmark"] = v.pop("curve")[-1][-1]
    v["fills"] = len(v["fills"])
    print(json.dumps(dict(market=market, imported=imported, report=report, removed=compact),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
