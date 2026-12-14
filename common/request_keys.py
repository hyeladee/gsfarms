"""
Double-submit protection (architecture doc §2.4.6).

A service that creates a record uses it like this:

    authorize(user, "...")                 # always first

    def work():
        ...validate, lock, create with request_key=key, audit...
        return record

    return run_once(Expense, request_key, work)

run_once opens the service's transaction around work().
"""

from collections.abc import Callable
from typing import TypeVar
from uuid import UUID

from django.db import IntegrityError, models, transaction

from common.errors import DomainError, ValidationFailed

Record = TypeVar("Record", bound=models.Model)


def clean_request_key(value: UUID | str | None) -> UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError:
        raise ValidationFailed(
            "invalid_request_key", "The request key is not valid.", "request_key"
        ) from None


def run_once(
    model: type[Record],
    request_key: UUID | str | None,
    work: Callable[[], Record],
) -> Record:
    """
    Run work() in one transaction, unless request_key was already used, in
    which case return the record it made and write nothing.
    """
    key = clean_request_key(request_key)

    def existing() -> Record | None:
        if key is None:
            return None
        return model._default_manager.filter(request_key=key).first()

    record = existing()
    if record is not None:
        return record
    try:
        with transaction.atomic():
            return work()
    except (DomainError, IntegrityError):
        # Two copies of one request can run at the same time. The second may
        # fail on the unique key, or on a business rule that the first one has
        # just changed (for example "more than is owed"). Either way, if the
        # first one saved the record, that is the answer.
        record = existing()
        if record is not None:
            return record
        raise
