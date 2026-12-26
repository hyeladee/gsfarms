"""
Reading the audit log (architecture doc §8.1 and §2.4.8).

Read-only: no transaction, no audit entry, no permission check.
"""

from collections import defaultdict

from audit.models import AuditLog


def audit_actions(entity_type: str) -> dict[int, set[str]]:
    """
    {record id: the audit actions logged for it} for one kind of record, for the
    integrity check. `entity_type` is a name such as "BATCH" or "PAYMENT"; a
    name that is not an audited kind is an error, so a typo cannot pass quietly.
    """
    if entity_type not in AuditLog.EntityType.values:
        raise ValueError(f"{entity_type!r} is not an audited kind of record.")
    found: dict[int, set[str]] = defaultdict(set)
    rows = (
        AuditLog.objects.filter(entity_type=entity_type)
        .order_by()
        .values_list("entity_id", "action")
        .distinct()
    )
    for entity_id, action in rows:
        found[entity_id].add(action)
    return dict(found)
