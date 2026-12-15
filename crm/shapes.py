"""Named shapes for service inputs (architecture doc §1.3.3)."""

from dataclasses import dataclass
from typing import TypedDict


@dataclass(frozen=True)
class CustomerData:
    name: str
    phone: str | None = None
    email: str | None = None
    address: str = ""
    notes: str = ""


class CustomerChanges(TypedDict, total=False):
    name: str
    phone: str | None
    email: str | None
    address: str
    notes: str
