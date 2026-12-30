"""Audit the breakout condition on cached five-minute OHLC bars. No model refit or orders."""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from app.ai.data import HORIZON, LOOKBACK, STEP
from app.ai.model import breakout
from app.ai.policy import Limits


def evaluate(bars, limits):
    """Enter at the next open and use the first stop or the open an hour later."""
    n = HORIZON // STEP
    t, op, high, low, close, turnover = bars.T
    if (len(t) <= LOOKBACK + n or not np.isfinite(bars).all() or np.any(t % STEP)
            or np.any(np.diff(t) <= 0) or np.any(low <= 0) or np.any(turnover < 0)
            or np.any(low > np.minimum(op, close)) or np.any(high < np.maximum(op, close))):
        raise ValueError("Expected ordered, aligned OHLC bars and KRW turnover")

    # No gaps in either the input window or the subsequent holding period.
    i = np.arange(LOOKBACK, len(t) - n)
    i = i[t[i+n] - t[i-LOOKBACK] == (LOOKBACK+n) * STEP]
    # Compute only the four inputs used by the actual detector.
    x = np.zeros((len(i), 14))
    x[:, 0] = np.log(close[i-1] / op[i-1])
    x[:, 8] = close[i-1] / sliding_window_view(high, n).max(axis=1)[i-n-1] - 1
    x[:, 9] = close[i-1] / sliding_window_view(low, n).min(axis=1)[i-n-1] - 1
    x[:, 10] = np.log1p(turnover[i-1]) - np.log1p(sliding_window_view(turnover, n).mean(axis=1)[i-n])
    entries = i[breakout(x)]
    stop = op[entries] * (1 - limits.stop)
    hits = sliding_window_view(low, n)[entries] <= stop[:, None]
    stop_fill = np.minimum(stop, op[entries + hits.argmax(axis=1)])
    exit_price = np.where(hits.any(axis=1), stop_fill, op[entries+n])
    return t[entries], exit_price / op[entries]


def summary(ratios, limits):
    net = ratios * limits.factor - 1
    stressed = replace(limits, slippage=2 * limits.slippage)
    return dict(count=len(net), wins=int((net > 0).sum()),
                mean_net=float(net.mean()) if len(net) else None,
                mean_stress=float((ratios * stressed.factor - 1).mean()) if len(net) else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=Path("storage/backtests/krw-xrp-5m"))
    paths = sorted(parser.parse_args().directory.glob("*.csv"))
    if not paths:
        parser.error("No cached candle files")
    bars = np.vstack([np.loadtxt(path, delimiter=",", ndmin=2) for path in paths])
    limits = Limits()
    times, ratios = evaluate(bars, limits)
    independent = []
    for j, ts in enumerate(times):
        if not independent or ts >= times[independent[-1]] + HORIZON:
            independent.append(j)
    print(json.dumps(dict(bars=len(bars), first=int(bars[0, 0]), last=int(bars[-1, 0]),
                          all_signals=summary(ratios, limits),
                          non_overlapping=summary(ratios[independent], limits)), indent=2))


if __name__ == "__main__":
    main()
