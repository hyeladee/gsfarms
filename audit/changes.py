"""Turning changed values into the plain JSON that log_event() stores."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from uuid import UUID

from audit.shapes import FieldChange


def json_value(value: object) -> object:
    """Money as text with 2 decimals, dates as ISO text (§1.3.3)."""
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, date):  # also covers datetime
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def field_changes(
    before: Mapping[str, object], after: Mapping[str, object]
) -> dict[str, FieldChange]:
    """
    {"field": {"from": x, "to": y}} for each field in `after` that differs.

    Call it inside the service's transaction, with `before` read from the
    locked record.
    """
    return {
        name: {"from": json_value(before[name]), "to": json_value(new)}
        for name, new in after.items()
        if before[name] != new
    }
