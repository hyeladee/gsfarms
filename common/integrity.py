"""
Shared pieces of the integrity check (architecture doc §2.4.8).

Each app finds its own problems (`<app>.selectors.integrity_problems()`), and
the `check_integrity` command in `web` collects them. This module holds only
plain data and helpers, so every app can use it.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

SHOWN_IDS = 10


@dataclass(frozen=True)
class IntegrityProblem:
    """
    One fact of §2.4.4 that the data breaks. `check` is a short, stable name
    (for example "stock.live_negative") that a scheduled job can match on.
    A warning is reported but does not make the check fail.
    """

    check: str
    detail: str
    warning: bool = False


def ids_text(ids: Iterable[int]) -> str:
    """'3, 7, 9' for a few ids, and '3, 7, ... and 4 more' for many."""
    ordered = sorted(set(ids))
    shown = ", ".join(str(pk) for pk in ordered[:SHOWN_IDS])
    extra = len(ordered) - SHOWN_IDS
    return f"{shown}, ... and {extra} more" if extra > 0 else shown


def problem_for(check: str, what: str, ids: Iterable[int], warning: bool = False):
    """A problem for a list of records, or None when the list is empty."""
    ids = list(ids)
    if not ids:
        return None
    return IntegrityProblem(check, f"{what}: ids {ids_text(ids)}", warning)


def collect(*candidates: IntegrityProblem | None) -> list[IntegrityProblem]:
    """Drop the Nones that problem_for() gives for a clean list."""
    return [c for c in candidates if c is not None]


def audit_gaps(
    entity: str,
    ids: Iterable[int],
    voided_ids: Iterable[int],
    actions: Mapping[int, set[str]],
) -> list[IntegrityProblem]:
    """
    Every row has a CREATE audit entry and every voided row has a VOID entry
    (§2.4.4, Audit). `actions` maps a row id to the audit actions logged for it.
    """
    return collect(
        problem_for(
            "audit.missing_create",
            f"{entity} rows with no CREATE audit entry",
            [pk for pk in ids if "CREATE" not in actions.get(pk, ())],
        ),
        problem_for(
            "audit.missing_void",
            f"voided {entity} rows with no VOID audit entry",
            [pk for pk in voided_ids if "VOID" not in actions.get(pk, ())],
        ),
    )
