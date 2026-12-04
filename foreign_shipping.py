"""Amounts charged for shipping on foreign documents."""

from decimal import Decimal, InvalidOperation

CENT = Decimal("0.01")
MAX_SHIPPING = Decimal("999999.99")


def shipping_amount(value):
    raw = str(value if value is not None else "").strip().replace(",", ".")
    if not raw:
        return Decimal("0.00")
    try:
        amount = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("Podaj prawidłowy koszt wysyłki w EUR.") from exc
    if not amount.is_finite() or amount < 0 or amount > MAX_SHIPPING or amount != amount.quantize(CENT):
        raise ValueError("Koszt wysyłki musi być kwotą EUR od 0 do 999999,99 z maksymalnie dwoma miejscami po przecinku.")
    return amount.quantize(CENT)

