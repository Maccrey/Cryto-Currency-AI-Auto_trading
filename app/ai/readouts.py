"""NumPy inference shared by the server and the exported reference implementation."""
import numpy as np

TIERS = (5_000, 10_000, 50_000, 100_000, 500_000, 1_000_000)
UNITS = np.array((1, 5, 10, 50, 100, 500, 1_000))
TOUCH_WIDTH = 39
BALANCE_WIDTH = 17


def unit(price):
    return UNITS[np.searchsorted(TIERS, price, side="right")]


def quote(price, multiple=1):
    step = unit(price) * multiple
    return np.floor(price / step + .5) * step


def regime(move):
    return (move > .003).astype(int) - (move < -.003).astype(int)


def bounded_sigmoid(value):
    return 1. / (1. + np.exp(-np.clip(value, -20, 20)))


def factors(x, extra, raw, base, context):
    scale = np.maximum.reduce([x[:, 4]*np.sqrt(12.), unit(base)/base, np.full(len(x), .0005)])
    z = np.column_stack((regime(x[:, 3]), x[:, 2]/scale, extra[:, 5], extra[:, 7],
                         np.log(raw/base)/scale, context[:, 0]*1000, context[:, 1]*3,
                         context[:, 2:8]/scale[:, None], context[:, 8:]))
    return np.clip(z, -3, 3), scale


def balance_design(z, up):
    return np.column_stack((np.ones(len(z)), (up-.5)*10, z))


def touch_design(base, raw, reference_level, z, scale):
    # Prices around spot, the learned estimate and the recent range. One row per distinct tick.
    tick = unit(base)
    offsets = np.array([-25, -10, -5, -2, -1, 1, 2, 5, 10, 25])
    targets = np.column_stack((reference_level, raw, base, base[:, None]+tick[:, None]*offsets,
                               base*(1-.5*scale), base*(1+.5*scale), raw-tick, raw+tick))
    levels = quote(np.maximum(1., targets))
    order = np.argsort(levels, axis=1, kind="stable")
    distinct = np.ones_like(levels, bool)
    np.put_along_axis(distinct, order[:, 1:], np.diff(np.take_along_axis(levels, order, axis=1)) != 0, axis=1)
    i, j = np.nonzero(distinct)
    level = levels[i, j]
    step = unit(level)
    spread = scale[i]*base[i]
    offset = np.clip((level-base[i])/spread, -4, 4)
    design = np.column_stack((np.ones(len(i)), abs(offset),
                              np.minimum(4., abs(level-raw[i])/spread),
                              level == reference_level[i], level == base[i],
                              level % (5*step) == 0, level % (10*step) == 0,
                              np.log1p(spread/step), offset, z[i], z[i]*offset[:, None]))
    return i, level, design


def adaptive_forecast(touch, balance, x, extra, raw, spot, reference_level, up, context=None):
    ctx = np.zeros(10) if context is None else np.asarray(context, float)
    if ctx.shape != (10,) or not np.isfinite(ctx).all():
        raise ValueError("Invalid market context")
    base, value = np.array([spot]), np.array([raw])
    z, scale = factors(x[None], extra[None], value, base, ctx[None])
    _, levels, design = touch_design(base, value, np.array([reference_level]), z, scale)
    scores = bounded_sigmoid(design @ touch)
    ranked = np.argsort(-scores, kind="stable")
    if balance is not None and up is not None:
        up = float(bounded_sigmoid(balance_design(z, np.array([up])) @ balance)[0])
    return [(int(levels[i]), float(scores[i])) for i in ranked], up
