"""
Reading user data (architecture doc §1.3.2 and §2.4.8).

Read-only: no transaction, no audit entry, no permission check.
"""

from audit.selectors import audit_actions
from common.integrity import IntegrityProblem, audit_gaps, problem_for
from users.models import User
from users.roles import ADMIN


def integrity_problems() -> list[IntegrityProblem]:
    """
    Facts of §2.4.4 about users: at least one active user holds the Admin role,
    and every user has a CREATE audit entry (§2.4.8).
    """
    problems = []
    if not User.objects.filter(is_active=True, groups__name=ADMIN).exists():
        problems.append(
            IntegrityProblem("users.no_active_admin", "No active user holds the Admin role.")
        )
    problems += audit_gaps(
        "USER",
        list(User.objects.values_list("pk", flat=True)),
        [],
        audit_actions("USER"),
    )
    return problems
