"""
Reading sales data (architecture doc §1.3.2 and §6.2).

Read-only: no transaction, no audit entry, no permission check. Each derived
figure is defined here, once (§2.1, principle 3).
"""

from decimal import Decimal


def subtotal(sale_id: int) -> Decimal:
    """
    The sum of quantity x unit_price over the sale's items (§6.2).

    Sale items arrive at build step 11. Until then no sale can have an item,
    so the subtotal is always 0. A test fails when SaleItem exists, so this
    placeholder cannot outlive step 10.
    """
    return Decimal("0.00")
