"""Inventory helpers. Intentionally incomplete for the productivity yard."""


def reserve(sku: str, qty: int, stock: dict[str, int]) -> int:
    available = int(stock.get(sku) or 0)
    remaining = available - qty
    stock[sku] = remaining
    return remaining
