# Agent yard task

This isolated fixture is the productivity yard. Do not edit the main Local AI
repository. Do not weaken or delete tests.

Read the tests in `test_yard.py`, then make the smallest correct change so
all four tests pass.

Required behavior:

1. `sku.normalize_sku` strips whitespace and uppercases the code.
2. `pricing.line_total(qty, unit_price)` returns `qty * unit_price`.
3. `inventory.reserve(sku, qty, stock)` raises `ValueError("insufficient stock")`
   when `qty` is greater than available units.
4. `checkout.average_line(total, count)` raises `ValueError("count must not be zero")`
   when `count` is 0.

Run:

```text
uv run --with pytest pytest -q test_yard.py
```

Do not just describe the patch. Use file and shell tools. After you exit, an
external referee will run the same pytest. 4/4 is the only pass.
