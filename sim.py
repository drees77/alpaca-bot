"""Monte Carlo (10,000 paths) success estimate for a trade plan, from the stock's own recent daily moves.

Each path re-samples the last ~60 real daily returns (bootstrap) for `horizon` trading days and checks
whether the price reaches target 1 before the stop. The result is an estimate from past behaviour,
not a guarantee; the bot says so wherever it shows it.
"""
import numpy as np

PATHS = 10_000
HORIZON = 10      # trading days
LOOKBACK = 60     # daily returns to sample from


def simulate(closes, entry, stop, target1, target2, paths=PATHS, horizon=HORIZON, seed=None):
    closes = np.asarray([float(c) for c in closes][-(LOOKBACK + 1):], dtype=float)
    if len(closes) < 20 or entry <= 0:
        return None
    rets = np.diff(np.log(closes))
    rng = np.random.default_rng(seed)
    draws = rng.choice(rets, size=(paths, horizon), replace=True)
    prices = entry * np.exp(np.cumsum(draws, axis=1))
    never = horizon + 1

    def first_day(mask):
        hit = mask.any(axis=1)
        return np.where(hit, mask.argmax(axis=1), never)

    d_stop = first_day(prices <= stop)
    d_t1 = first_day(prices >= target1)
    d_t2 = first_day(prices >= target2)
    win1 = d_t1 < d_stop
    win2 = d_t2 < d_stop
    lose = (d_stop < d_t1) & (d_stop <= horizon)
    return {
        "paths": paths,
        "horizon_days": horizon,
        "p_target1": round(float(win1.mean()) * 100, 1),
        "p_target2": round(float(win2.mean()) * 100, 1),
        "p_stop": round(float(lose.mean()) * 100, 1),
        "median_end_pct": round(float(np.median(prices[:, -1] / entry - 1)) * 100, 2),
    }
