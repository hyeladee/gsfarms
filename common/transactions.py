from django.db import transaction


def require_transaction() -> None:
    """
    Guard for internal functions (architecture doc §2.4.5): they must run
    inside the caller's transaction.atomic(). Calling one from a view or the
    shell by mistake is a programming error, so this is not a typed error.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("This function must run inside transaction.atomic().")
