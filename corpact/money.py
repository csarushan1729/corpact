"""Decimal helpers. Floats never touch quantities, prices or cash."""
from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation, getcontext
from fractions import Fraction

getcontext().prec = 34

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")


def D(x) -> Decimal | None:
    """Coerce to Decimal. Thousands separators are stripped."""
    t = type(x)
    if t is Decimal:
        return x
    if t is str and x and "," not in x:
        try:
            return Decimal(x)
        except InvalidOperation:
            pass
    if x is None or x == "":
        return None
    if isinstance(x, Decimal):
        return x
    if isinstance(x, float):
        return Decimal(repr(x))
    s = str(x).strip().replace(",", "")
    try:
        return Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {x!r}") from exc


def fmt(d) -> str | None:
    """Canonical text form for storage: no exponent, no trailing zeros."""
    if d is None:
        return None
    if type(d) is not Decimal:
        d = D(d)
    if not d:
        return "0"
    s = format(d.normalize(), "f")
    return s


def money(d) -> Decimal:
    return D(d).quantize(CENT, rounding=ROUND_HALF_UP)


def floor_int(d) -> Decimal:
    return D(d).to_integral_value(rounding=ROUND_FLOOR)


def to_tick(price, tick, up: bool = False) -> Decimal:
    price, tick = D(price), D(tick)
    steps = (price / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return (steps * tick).quantize(tick)


def reduce_ratio(new, old) -> tuple[str, str]:
    """2:1 and 10:5 are the same ratio; normalise so sources can be compared."""
    fr = Fraction(str(D(new))) / Fraction(str(D(old)))
    return str(fr.numerator), str(fr.denominator)


def same_number(a, b) -> bool:
    try:
        return D(a) == D(b)
    except ValueError:
        return str(a) == str(b)


def pretty_qty(d) -> str:
    d = D(d)
    if d == d.to_integral_value():
        return f"{int(d):,}"
    return f"{d.normalize():,f}"


def pretty_money(d, ccy: str = "INR") -> str:
    sym = {"INR": "₹", "USD": "$", "EUR": "€"}.get(ccy, ccy + " ")
    return f"{sym}{money(d):,}"
