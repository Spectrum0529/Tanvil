"""Seeded synthetic USD equity market with predictable but noisy total returns."""
from io import BytesIO

import numpy as np

from ._numeric import _integer
from .data import MarketData, _check_size


class _Panel:
    """Let BytesIO reuse private int64 storage for an immutable snapshot."""
    def __init__(self, shape, default=0):
        count = shape[0] * shape[1]
        self._buf = BytesIO(np.int64(default).tobytes() * count if default else bytes(8 * count))
        self.values = np.frombuffer(self._buf.getbuffer(), dtype=np.int64).reshape(shape)

    def freeze(self):
        shape = self.values.shape
        del self.values
        return np.ndarray(shape, dtype=np.int64, buffer=self._buf.getvalue())


def _round_atoms(values, out):
    np.rint(values, out=values)
    np.maximum(1, values, out=out, casting="unsafe")


def _atoms(values):
    atoms = _Panel(values.shape)
    _round_atoms(values, atoms.values)
    return atoms.freeze()


def generate(stocks, years, seed, *, limits=None):
    n = _integer(stocks, 1, "stocks")
    t = _integer(years, 1, "years") * 252
    seed = _integer(seed, 0, "seed")
    _check_size(t, n, 0, 1, limits=limits)
    rng = np.random.default_rng(seed)
    shape = t, n
    sector = np.arange(n) % 10
    beta = rng.uniform(.7, 1.3, n)
    sigma = rng.uniform(.008, .014, n)
    returns = rng.standard_normal(shape)
    returns *= sigma
    returns += rng.normal(.00022, .006, (t, 1)) * beta
    # Sector IDs repeat every ten stocks. Broadcast whole cycles and the
    # final partial cycle without materializing a second market-sized panel.
    shocks = rng.normal(0, .004, (t, 10))
    stop = n // 10 * 10
    cycles = returns[:, :stop].reshape(t, -1, 10)
    cycles += shocks[:, None, :]
    returns[:, stop:] += shocks[:, :n-stop]
    del cycles, shocks

    # A persistent alpha attracts a slower crowd. Its inventory unwinds
    # against the trend even after the original alpha has decayed.
    rho = .97
    surprises = rng.standard_normal(shape)
    surprises *= .0018 * np.sqrt(1 - rho**2)
    alpha = rng.normal(0, .0018, n)
    from . import _engine
    _engine.demo_alpha(surprises, alpha, rho)
    returns += surprises

    # Sample the overnight portion before applying ex-date adjustments.
    intraday = rng.standard_normal(shape)
    intraday *= .004
    intraday += np.multiply(.6, returns, out=surprises)
    del surprises
    num, den = _Panel(shape, 1), _Panel(shape, 1)
    for k, (a, b) in enumerate(((2, 1), (3, 2), (1, 2), (1, 3))):
        event = (t * (k + 2) // 7, slice(k, None, 11))
        num.values[event], den.values[event] = a, b
        returns[event] -= np.log(a / b)
    ex = np.s_[45::63, 1::3]
    yield_q = rng.uniform(.002, .012, n)[1::3]
    returns[ex] -= np.log1p(yield_q)
    returns[0] += np.log(rng.uniform(15, 120, n) * 10_000)
    np.cumsum(returns, axis=0, out=returns)
    if returns.max() > 40:
        raise ValueError("simulated price exceeds atom range")
    np.exp(returns, out=returns)
    np.negative(intraday, out=intraday)
    np.exp(intraday, out=intraday)
    intraday *= returns
    close = _atoms(returns)
    opening = _atoms(intraday)
    # The frozen prices own their bytes. Reuse both private work buffers.
    spread = intraday.view(np.int64)
    _round_atoms(np.multiply(close, .35 * sigma, out=returns), spread)
    del returns, intraday
    high, low = _Panel(shape), _Panel(shape)
    np.maximum(opening, close, out=high.values)
    high.values += spread
    np.minimum(opening, close, out=low.values)
    low.values -= spread
    np.maximum(1, low.values, out=low.values)
    del spread
    volume = rng.integers(10_000, 5_000_000, shape, dtype=np.int64)
    mask = np.ones(shape, np.uint8)
    volume[t // 4:t // 4 + 3, ::13] = 0
    volume[-12:, ::43] = 0
    mask[-12:, ::43] = 0
    dates = np.busday_offset(np.datetime64("2015-01-02"), np.arange(t)).astype(np.int64)
    div, pay = _Panel(shape), _Panel(shape, -1)
    cash = np.rint(close[ex] * yield_q).astype(np.int64)
    div.values[ex] = cash
    pay.values[ex] = np.where(cash > 0, dates[ex[0], None] + 14, -1)
    return MarketData(dates, tuple(f"SIM{i:05}" for i in range(n)),
                      opening, high.freeze(), low.freeze(), close, volume, num.freeze(), den.freeze(),
                      div.freeze(), pay.freeze(), mask,
                      {"sector": sector.astype(np.int64)}, warnings=("synthetic_market",), limits=limits)
