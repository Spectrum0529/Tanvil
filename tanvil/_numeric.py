"""Shared input normalization and centered sample Sharpe."""
from math import frexp, fsum, inf, isfinite, isqrt, ldexp, sqrt

import numpy as np


def _finite(value):
    """Can this real scalar be represented as a finite binary64 number?"""
    if isinstance(value, np.generic) and value.dtype.kind not in "iuf":
        return False
    try:
        return not isinstance(value, bool) and np.isscalar(value) and isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False


def _integer(value, minimum, name, maximum=None):
    # NumPy durations also subclass integer. Only accept actual signed/unsigned
    # counts and do subsequent arithmetic with unbounded Python integers.
    if isinstance(value, np.integer) and value.dtype.kind in "iu":
        value = int(value)
    if (isinstance(value, bool) or not isinstance(value, int)
            or value < minimum or maximum is not None and value > maximum):
        bounds = f">= {minimum}" if maximum is None else f"in [{minimum}, {maximum}]"
        raise ValueError(f"{name} must be an integer {bounds}")
    return int(value)


def _float_input(value, *, allow_missing=False):
    """Normalize an external numeric input without exposing masked cells."""
    if isinstance(value, (list, tuple)):
        value = np.ma.asarray(value)
    mask = None
    if type(value) is not np.ndarray and np.ma.is_masked(value):
        if not allow_missing:
            raise ValueError("masked input values are not supported")
        mask = np.ma.getmaskarray(value)
        value = np.ma.filled(value, 0)
    # Casting can silently keep only the real part or turn a date into its tick count.
    raw = np.asarray(value)
    if raw.dtype.kind in "cmM" or raw.dtype.kind == "O" and any(
            isinstance(x, (complex, np.complexfloating, np.datetime64, np.timedelta64)) for x in raw.flat):
        raise ValueError("expected real numeric input")
    if mask is None:
        return np.asarray(raw, dtype=np.float64)
    clean = np.array(raw, dtype=np.float64, copy=True)
    clean[mask] = np.nan
    return clean


def _restore_nav(returns, initial, bankrupt):
    """Recover integer NAV after a deep loss only when each posting is unique."""
    result = [initial]
    for i, rate in enumerate(returns):
        if not isfinite(rate):
            raise ValueError("saved returns must be finite")
        base = result[-1]
        if bankrupt and i == len(returns)-1:
            if rate != -1.:
                raise ValueError("inconsistent bankruptcy NAV")
            result.append(0)
            break
        a, b = float(rate).as_integer_ratio()
        gain = (2*a*base+b)//(2*b)
        # Consecutive integer postings bracket every alternative that
        # could round to the same stored binary64 return.
        if (base <= 0 or base+gain <= 0 or gain/base != rate or
                (gain+1)/base == rate or (base+gain > 1 and (gain-1)/base == rate)):
            raise ValueError("Cannot reconstruct NAV at the precision of the saved returns")
        result.append(base+gain)
    return result


def exact_sharpe(n, total, spread, annual=1):
    """Round the signed square root of the exact squared Sharpe to binary64."""
    if not total:
        return 0.
    if not spread:
        return inf if total > 0 else -inf
    # Partial stored blocks can make the spread rational. Form the positive
    # ratio a/b without prematurely rounding either the variance or the root.
    divisor = n*spread
    a = annual*(n-1)*total*total*divisor.denominator
    b = divisor.numerator
    # Measure the exact root in half-ULPs. If the provisional root has
    # fewer than 54 bits, halve that step unless already at 2**-1075.
    unit = (a.bit_length()-b.bit_length())//2 - 53
    if unit < -1075:
        unit = -1075
    if unit < 0:
        a <<= -2*unit
    else:
        b <<= 2*unit
    if unit > -1075 and a < b << 106:
        a <<= 2
        unit -= 1
    q = isqrt(a//b)
    # Odd q normally rounds up. Only an exact midpoint above an even
    # significand needs to round down.
    if q % 4 == 1 and q*q*b == a:
        q -= 1
    try:
        value = ldexp((q+1)//2, unit+1)
    except OverflowError:
        value = inf
    return value if total > 0 else -value


def _centered_sharpe(returns):
    """Return sample Sharpe and its centered inputs for higher moments."""
    x = np.asarray(returns, dtype=float)
    if len(x) < 2:
        return 0., np.zeros_like(x), 0.
    lo, hi = float(x.min()), float(x.max())
    scale = max(abs(lo), abs(hi))
    if 0 < scale < 1e-100 or scale > 1e100:
        scale = ldexp(1., max(-1022, frexp(scale)[1]-1))
        with np.errstate(under="ignore"):
            x = x / scale
        lo, hi = lo/scale, hi/scale
    # Keep small differences in a narrow band, independent of which
    # observation came first. Elsewhere sum signed values directly.
    origin = lo if lo > hi/2 or hi < lo/2 else 0.
    shifted = x - origin if origin else x
    delta = fsum(memoryview(shifted)) / len(x)
    centered = shifted - delta
    with np.errstate(under="ignore"):
        squares = fsum(memoryview(np.square(centered)))
    sharpe = (origin + delta) / sqrt(squares / (len(x)-1)) * sqrt(252) if squares else 0.
    return float(sharpe), centered, squares
