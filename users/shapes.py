"""Named shapes for service inputs (architecture doc §1.3.3)."""

from dataclasses import dataclass
from typing import TypedDict


@dataclass(frozen=True)
class UserData:
    username: str
    email: str
    first_name: str = ""
    last_name: str = ""


class UserChanges(TypedDict, total=False):
    username: str
    email: str
    first_name: str
    last_name: str
