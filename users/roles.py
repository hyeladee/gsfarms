"""
Roles and the permissions each one holds (architecture doc §3.4.4, §3.4.5).

A role is a Django Group. This file is the only place that says what a role can
do. Services check permissions, never role names.

Only permissions of models that exist are listed. Each build step adds its own
lines here; `manage.py setup_roles` fails on a name that does not exist.
"""

ADMIN = "Admin"
FARM_MANAGER = "Farm Manager"
FARM_STAFF = "Farm Staff"
SALES_MANAGER = "Sales Manager"
SALES_STAFF = "Sales Staff"
ACCOUNTANT = "Accountant"
VIEWER = "Viewer"

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    ADMIN: frozenset(
        {"users.manage_users", "users.view_user", "audit.view_auditlog"}
    ),
    FARM_MANAGER: frozenset(),
    FARM_STAFF: frozenset(),
    SALES_MANAGER: frozenset(),
    SALES_STAFF: frozenset(),
    ACCOUNTANT: frozenset(),
    VIEWER: frozenset({"users.view_user", "audit.view_auditlog"}),
}
