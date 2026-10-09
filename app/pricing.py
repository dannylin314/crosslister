"""Working out a price drop.

Kept apart from the routes so the arithmetic — the part that quietly ruins a
listing if it's wrong — can be tested on its own.
"""
from decimal import ROUND_DOWN, Decimal, InvalidOperation

# Vinted won't take a listing under £1, and a "drop" that lands there is almost
# always a mistake (a £1.10 item at -10%) rather than an intention.
MIN_PRICE = Decimal("1.00")
MAX_DROP_PERCENT = Decimal("90")


class PriceDropError(Exception):
    pass


def parse_percent(raw) -> Decimal:
    """The requested drop as a percentage. Rejects anything that isn't a sane
    discount rather than guessing — a stray value here rewrites real prices."""
    try:
        percent = Decimal(str(raw).strip().rstrip("%") or "0")
    except (InvalidOperation, AttributeError):
        raise PriceDropError(f"'{raw}' isn't a percentage")
    if percent <= 0:
        raise PriceDropError("Enter a percentage above 0")
    if percent > MAX_DROP_PERCENT:
        raise PriceDropError(f"That's more than {MAX_DROP_PERCENT:.0f}% off — "
                             f"set the price directly if you mean it")
    return percent


def drop_price(current: Decimal, percent: Decimal,
               minimum: Decimal = MIN_PRICE) -> Decimal | None:
    """`current` reduced by `percent`, or None if the drop can't be applied.

    Lands on a WHOLE POUND. £35 at -10% is £31, not £31.50: round prices are
    what a person picks, and pennies on a marked-down item read as a machine
    working out a percentage — which is exactly what happened.

    Rounds DOWN to get there, so a 10% drop is never quietly 8.6%. Rounding to
    the nearest pound would sometimes cut LESS than asked; rounding down never
    does, and never rounds a price back up.

    Returns None when there's no price to cut, when the result wouldn't be
    lower (a 1% cut on £1.20 comes back to itself), or when it would fall below
    the floor — the caller reports those as skipped rather than half-applying."""
    if current is None:
        return None
    current = Decimal(current)
    if current <= 0:
        return None
    new = (current * (Decimal(100) - Decimal(percent)) / Decimal(100)).quantize(
        Decimal("1"), rounding=ROUND_DOWN)
    if new >= current or new < minimum:
        return None
    return new
