"""Template filters shared by every screen."""

from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def naira(value) -> str:
    """₦1,234.50 for a money amount. Anything that is not a number is shown as is."""
    try:
        amount = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return str(value)
    sign = "-" if amount < 0 else ""
    return f"{sign}₦{abs(amount):,.2f}"
