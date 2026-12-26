"""
Step 25: the permission matrix of architecture doc §3.4.5, tested against the
real services.

The matrix is read from the doc itself, so the doc, the role table in
`users/roles.py` and the services cannot drift apart without a test failing.

* One role at a time: every service is called with deliberately empty or wrong
  arguments. A role the matrix grants gets past the permission check (and then
  fails on the wrong arguments, with any error but "permission denied"). A role
  the matrix does not grant is refused with PermissionDenied.
* Two roles together: the user holds exactly the union of the two roles, and
  nothing else, for every pair of the seven roles.
"""

import importlib
import inspect
import itertools
import re
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import TestCase

from audit.models import AuditLog
from users import roles
from users.models import User

DOC = Path(__file__).resolve().parents[2] / "docs" / "gs_farms_v1_architecture.md"
ALL_ROLES = [
    roles.ADMIN,
    roles.FARM_MANAGER,
    roles.FARM_STAFF,
    roles.SALES_MANAGER,
    roles.SALES_STAFF,
    roles.ACCOUNTANT,
    roles.VIEWER,
]
ROW = re.compile(r"^\| `(?P<service>\w+)` \| `(?P<perm>[\w.]+)` \| (?P<roles>[^|]+) \|$")


def parse_matrix() -> list[tuple[str, str, frozenset[str]]]:
    """(service, permission, roles granted) for every row of the §3.4.5 table."""
    rows = []
    in_section = False
    for line in DOC.read_text(encoding="utf-8").splitlines():
        if line.startswith("#### 3.4.5"):
            in_section = True
        elif in_section and line.startswith("#"):
            break
        elif in_section:
            match = ROW.match(line.strip())
            if match:
                granted = frozenset(r.strip() for r in match["roles"].split(","))
                rows.append((match["service"], match["perm"], granted))
    return rows


MATRIX = parse_matrix()


def make_holder(*role_names: str) -> User:
    name = "+".join(role_names).lower().replace(" ", "") or "none"
    user = User.objects.create(username=name, email=f"{name}@example.com")
    user.groups.add(*Group.objects.filter(name__in=role_names))
    return user


def junk_arguments(function, user) -> list:
    """Arguments that are wrong on purpose but let the call start."""
    arguments = []
    for name, parameter in inspect.signature(function).parameters.items():
        if parameter.default is not inspect.Parameter.empty:
            continue
        if name == "user":
            arguments.append(user)
        elif name.endswith("_id") or name == "id":
            arguments.append(987654)
        elif name in ("amount", "unit_price", "opening_balance"):
            arguments.append(Decimal("1.00"))
        elif name in ("qty", "initial_qty"):
            arguments.append(1)
        elif name in ("items", "changes"):
            arguments.append([] if name == "items" else {})
        elif name == "data":
            arguments.append(None)
        else:
            arguments.append("x")
    return arguments


def service_function(service: str, permission: str):
    app = permission.split(".")[0]
    module = importlib.import_module(f"{app}.services")
    return getattr(module, service)


class MatrixTests(TestCase):
    def setUp(self):
        call_command("setup_roles", stdout=StringIO())

    def test_the_doc_table_was_read(self):
        self.assertGreaterEqual(len(MATRIX), 40)
        self.assertEqual(len({service for service, _, _ in MATRIX}), len(MATRIX))
        for service, permission, granted in MATRIX:
            self.assertTrue(granted <= set(ALL_ROLES), f"{service}: {granted}")
            self.assertIn(roles.ADMIN, granted, f"{service}: Admin can do everything")

    def test_every_service_follows_the_matrix_for_every_single_role(self):
        for role in ALL_ROLES:
            user = make_holder(role)
            for service, permission, granted in MATRIX:
                with self.subTest(role=role, service=service):
                    function = service_function(service, permission)
                    audits = AuditLog.objects.count()
                    try:
                        function(*junk_arguments(function, user))
                    except PermissionDenied:
                        denied = True
                    except Exception:
                        denied = False  # past the check, then failed on the junk
                    else:
                        denied = False
                    self.assertEqual(
                        denied, role not in granted,
                        f"{role} on {service} ({permission}): "
                        f"{'refused' if denied else 'allowed'}, the doc says "
                        f"{'allowed' if role in granted else 'refused'}",
                    )
                    if denied:
                        self.assertEqual(AuditLog.objects.count(), audits, "a refusal wrote")

    def test_the_role_table_gives_each_role_the_permissions_the_doc_lists(self):
        for role in ALL_ROLES:
            user = make_holder(role)
            for service, permission, granted in MATRIX:
                with self.subTest(role=role, permission=permission):
                    self.assertEqual(user.has_perm(permission), role in granted, service)

    def test_a_user_with_no_role_can_do_nothing(self):
        user = User.objects.create(username="nobody", email="n@example.com")
        for service, permission, _ in MATRIX:
            self.assertFalse(user.has_perm(permission), service)
            function = service_function(service, permission)
            with self.assertRaises(PermissionDenied, msg=service):
                function(*junk_arguments(function, user))

    def test_two_roles_together_give_exactly_the_union_of_both(self):
        for first, second in itertools.combinations(ALL_ROLES, 2):
            user = make_holder(first, second)
            with self.subTest(pair=f"{first} + {second}"):
                for service, permission, granted in MATRIX:
                    self.assertEqual(
                        user.has_perm(permission),
                        bool(granted & {first, second}),
                        f"{service} for {first} + {second}",
                    )
                union = roles.ROLE_PERMISSIONS[first] | roles.ROLE_PERMISSIONS[second]
                self.assertEqual(user.get_all_permissions(), set(union))

    def test_the_pairs_people_really_hold_work_through_the_services(self):
        pairs = [
            (roles.SALES_STAFF, roles.FARM_STAFF),
            (roles.SALES_MANAGER, roles.ACCOUNTANT),
            (roles.FARM_MANAGER, roles.FARM_STAFF),
        ]
        for first, second in pairs:
            user = make_holder(first, second)
            for service, permission, granted in MATRIX:
                with self.subTest(pair=f"{first} + {second}", service=service):
                    function = service_function(service, permission)
                    try:
                        function(*junk_arguments(function, user))
                        denied = False
                    except PermissionDenied:
                        denied = True
                    except Exception:
                        denied = False
                    self.assertEqual(denied, not (granted & {first, second}))
