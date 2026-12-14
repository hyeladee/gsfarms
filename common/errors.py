"""
Typed errors (architecture doc §1.3.1).

A service refuses a request only by raising one of these, never by returning a
message or False. Each adapter (demo screens now, API later) turns them into its
own response in one place. A missing permission is Django's own
PermissionDenied, so it is not repeated here.

A code is short, lower case and stable: once published it never changes, though
the message may be reworded.
"""


class DomainError(Exception):
    """Base class, so an adapter can catch every refusal at once."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ValidationFailed(DomainError):
    """The input itself is wrong. API status 422."""

    def __init__(self, code: str, message: str, field: str | None = None) -> None:
        super().__init__(code, message)
        self.field = field


class Conflict(DomainError):
    """The input is fine, but the data does not allow it right now. API 409."""


class NotFound(DomainError):
    """The record does not exist. API status 404."""

    def __init__(self, entity: str, id: int) -> None:
        super().__init__("not_found", f"{entity} {id} does not exist.")
        self.entity = entity
        self.id = id
