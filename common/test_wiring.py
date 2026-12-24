"""
Cross-app wiring review (architecture doc §11, step 22).

Three promises are checked by reading the source with `ast`, without running
the services:

1. Every public service function either starts with `authorize()` (it is a
   user-facing action) or is on a short, named list of internal functions
   (§3.4.6). Internal functions never call `authorize()` and refuse to run
   outside a transaction.
2. Internal functions are imported only by the services the doc names for
   them, and never by a view.
3. Services reach another app only through that app's services, selectors or
   shapes, and the calls the doc spells out are really there (for example
   `confirm_sale` posts stock through `post_bird_movement`). Selectors only
   read, and no code escapes to the database by a side door.

Limits of this kind of test: it reads the code, so it catches the common
mistakes (a forgotten `authorize()`, a direct write, a new function nobody
classified). It cannot prove that a rule holds on every path at run time. The
behaviour tests in each app do that.
"""

import ast
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parent.parent
APPS = ["audit", "crm", "farm", "finance", "sales", "users"]

# Internal functions: no permission check; they run inside the caller's
# transaction (doc §3.4.6 and the "Permission: none" lines of each app's
# service section). value = the files allowed to import them.
INTERNAL = {
    "farm": {
        "acquire_batch_lock": {"farm/services.py", "sales/services.py"},
        "post_bird_movement": {"farm/services.py", "sales/services.py"},
        "start_quarantine": {"farm/services.py", "sales/services.py"},
        "void_quarantine": {"farm/services.py", "sales/services.py"},
    },
    "finance": {
        "acquire_period_lock": {"finance/services.py", "sales/services.py"},
        "acquire_account_lock": {"finance/services.py"},
    },
    "sales": {
        # finance takes these two to lock the sale or opening balance a
        # payment lands on. It imports them inside the function (a top-level
        # import would be circular, since sales calls finance's period lock).
        "acquire_sale_lock": {"sales/services.py", "finance/services.py"},
        "acquire_opening_balance_lock": {"sales/services.py", "finance/services.py"},
    },
}
# Internal functions that open their own transaction instead of refusing to
# run outside one (they are called by the sign-in and sign-out handlers).
OWN_TRANSACTION = {"users": {"audit_user_session": {"users/services.py", "users/signals.py"}}}
# log_event is internal too (audit/services.py); every services.py may call it.
LOG_EVENT_HOMES = ("services.py",)
# Public functions that are not actions at all: the permission check itself
# and a pure question about permissions.
NOT_ACTIONS = {"users": {"authorize", "may_view"}}

# What the doc says each service calls in another app. function -> names.
REQUIRED_CALLS = {
    ("sales", "confirm_sale"): {
        "acquire_period_lock",
        "acquire_batch_lock",
        "post_bird_movement",
    },
    ("sales", "cancel_sale"): {"acquire_batch_lock", "post_bird_movement"},
    ("sales", "record_return"): {
        "acquire_batch_lock",
        "post_bird_movement",
        "start_quarantine",
    },
    ("sales", "void_return"): {
        "acquire_batch_lock",
        "void_quarantine",
        "post_bird_movement",
    },
    ("sales", "add_sale_item"): {"get_batch", "get_product"},
    ("farm", "change_batch_status"): {"batch_has_confirmed_sale"},
    ("finance", "record_customer_payment"): {"outstanding_balance"},
    ("finance", "record_opening_balance_payment"): {"opening_balance_outstanding"},
    ("finance", "record_expense"): {"get_batch"},
}

WRITE_METHODS = {
    "create",
    "bulk_create",
    "update",
    "bulk_update",
    "delete",
    "save",
    "get_or_create",
    "update_or_create",
}
# Ways to reach a table without going through the model classes.
SIDE_DOORS = {"get_model", "import_module", "__import__", "cursor", "raw", "extra"}
# The one use of raw SQL: the period lock is a PostgreSQL advisory lock. It
# takes a lock and touches no table (doc §7.3).
CURSOR_ALLOWED_IN = {
    ("finance", "acquire_period_lock"),
    ("finance", "_acquire_period_lock_exclusively"),
}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _public_functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
    }


def _body_without_docstring(func: ast.FunctionDef) -> list[ast.stmt]:
    body = list(func.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return body


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
    return None


def _calls(node: ast.AST) -> set[str]:
    return {name for n in ast.walk(node) if (name := _call_name(n))}


def _authorize_permission(func: ast.FunctionDef) -> str | None:
    """The permission text if the function's first statement is authorize(user, "x")."""
    body = _body_without_docstring(func)
    if not body:
        return None
    first = body[0]
    if not (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Call)
        and isinstance(first.value.func, ast.Name)
        and first.value.func.id == "authorize"
    ):
        return None
    args = first.value.args
    if (
        len(args) >= 2
        and isinstance(args[0], ast.Name)
        and args[0].id == "user"
        and isinstance(args[1], ast.Constant)
        and isinstance(args[1].value, str)
    ):
        return args[1].value
    return None


def _all_functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _reaches(tree: ast.Module, func: ast.FunctionDef, wanted: str) -> bool:
    """Does the function, or a same-file function it calls, call `wanted`?"""
    functions = _all_functions(tree)
    seen: set[str] = set()
    todo = [func]
    while todo:
        current = todo.pop()
        if current.name in seen:
            continue
        seen.add(current.name)
        names = _calls(current)
        if wanted in names:
            return True
        todo += [functions[n] for n in names if n in functions]
    return False


def _foreign_imports(tree: ast.Module, app: str) -> dict[str, str]:
    """name -> module for every name imported from another app."""
    found = {}
    for node in ast.walk(tree):  # includes imports made inside a function
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top = node.module.split(".")[0]
            if top in APPS and top != app:
                for alias in node.names:
                    found[alias.asname or alias.name] = node.module
    return found


def _internal_names() -> dict[str, set[str]]:
    """internal function name -> files allowed to import it."""
    names = {}
    for group in INTERNAL.values():
        names.update(group)
    for group in OWN_TRANSACTION.values():
        names.update(group)
    return names


def _authorize_problems(source_by_app: dict[str, ast.Module]) -> list[str]:
    problems = []
    for app, tree in source_by_app.items():
        internal = set(INTERNAL.get(app, {})) | set(OWN_TRANSACTION.get(app, {}))
        not_actions = NOT_ACTIONS.get(app, set())
        public = _public_functions(tree)
        for name in sorted(internal | not_actions):
            if name not in public:
                problems.append(f"{app}.{name} is on a list but does not exist")
        for name, func in sorted(public.items()):
            where = f"{app}/services.py: {name}"
            permission = _authorize_permission(func)
            calls_authorize = "authorize" in _calls(func)
            if name in not_actions:
                continue
            if name in internal:
                if calls_authorize:
                    problems.append(f"{where} is internal but calls authorize()")
                if name in OWN_TRANSACTION.get(app, {}):
                    if "atomic" not in _calls(func):
                        problems.append(f"{where} must open its own transaction")
                elif "require_transaction" not in _calls(func):
                    problems.append(f"{where} must call require_transaction()")
            elif app == "audit" and name == "log_event":
                if "require_transaction" not in _calls(func):
                    problems.append(f"{where} must call require_transaction()")
            elif permission is None:
                problems.append(
                    f"{where} neither starts with authorize(user, \"...\") "
                    "nor is on the internal list"
                )
            elif not permission.startswith(f"{app}."):
                problems.append(f"{where} checks a permission of another app")
    return problems


def _load_services() -> dict[str, ast.Module]:
    return {app: _parse(ROOT / app / "services.py") for app in APPS}


def _is_exempt(path: Path) -> bool:
    return (
        "migrations" in path.parts
        or path.name == "tests.py"
        or path.name.startswith("test_")
        or path.name == "testing.py"
    )


def _internal_import_problems(path: Path, tree: ast.Module) -> list[str]:
    allowed = _internal_names()
    rel = path.relative_to(ROOT).as_posix()
    problems = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module):
            continue
        if not node.module.endswith(".services"):
            continue
        for alias in node.names:
            if alias.name in allowed and rel not in allowed[alias.name]:
                problems.append(f"{rel} imports internal {alias.name}")
            if alias.name == "log_event" and not (
                rel.endswith(LOG_EVENT_HOMES) or rel.startswith("audit/")
            ):
                problems.append(f"{rel} imports internal log_event")
    return problems


def _write_problems(tree: ast.Module, app: str, rel: str) -> list[str]:
    """Direct writes to another app's table, and side doors to the database."""
    foreign = _foreign_imports(tree, app)
    problems = []
    cursor_ok = {
        id(n)
        for f in _all_functions(tree).values()
        if (app, f.name) in CURSOR_ALLOWED_IN
        for n in ast.walk(f)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name == "cursor" and id(node) in cursor_ok:
            continue
        if name in SIDE_DOORS:
            problems.append(f"{rel}:{node.lineno} side door {name}()")
        if isinstance(node.func, ast.Attribute) and node.func.attr in WRITE_METHODS:
            # Walk back through Model.objects.filter(...).update(...) to the
            # name the chain starts from.
            current = node.func.value
            while isinstance(current, (ast.Attribute, ast.Call, ast.Subscript)):
                if isinstance(current, ast.Attribute):
                    current = current.value
                elif isinstance(current, ast.Call):
                    current = current.func
                else:
                    current = current.value
            if isinstance(current, ast.Name) and current.id in foreign:
                problems.append(
                    f"{rel}:{node.lineno} writes {current.id}.{node.func.attr}() "
                    f"from {foreign[current.id]}"
                )
    return problems


class EveryServiceChecksPermissionTests(SimpleTestCase):
    def test_every_public_service_authorizes_or_is_named_internal(self):
        self.assertEqual(_authorize_problems(_load_services()), [])

    def test_the_check_itself_catches_a_missing_authorize(self):
        tree = ast.parse(
            "def create_thing(data, user):\n"
            "    thing = data\n"
            "    authorize(user, 'crm.add_customer')\n"
        )
        self.assertTrue(_authorize_problems({"crm": tree}))

    def test_the_check_itself_catches_an_unclassified_new_function(self):
        tree = ast.parse("def sneaky(user):\n    return 1\n")
        self.assertTrue(_authorize_problems({"crm": tree}))

    def test_the_check_itself_catches_authorize_in_an_internal_function(self):
        tree = ast.parse(
            "def acquire_account_lock(ids):\n"
            "    require_transaction()\n"
            "    authorize(user, 'finance.x')\n"
        )
        self.assertTrue(_authorize_problems({"finance": tree}))

    def test_the_check_itself_catches_an_internal_without_a_transaction_guard(self):
        tree = ast.parse("def acquire_account_lock(ids):\n    return 1\n")
        self.assertTrue(_authorize_problems({"finance": tree}))

    def test_the_check_itself_catches_another_apps_permission(self):
        tree = ast.parse("def f(user):\n    authorize(user, 'sales.add_sale')\n")
        self.assertTrue(_authorize_problems({"crm": tree}))


class InternalFunctionsStayInternalTests(SimpleTestCase):
    def test_only_the_named_services_import_internal_functions(self):
        problems = []
        for app in APPS + ["web"]:
            for path in sorted((ROOT / app).rglob("*.py")):
                if not _is_exempt(path):
                    problems += _internal_import_problems(path, _parse(path))
        self.assertEqual(problems, [])

    def test_the_check_itself_catches_a_view_importing_an_internal_function(self):
        tree = ast.parse("from farm.services import post_bird_movement\n")
        self.assertTrue(_internal_import_problems(ROOT / "web" / "views.py", tree))
        tree = ast.parse("from audit.services import log_event\n")
        self.assertTrue(_internal_import_problems(ROOT / "web" / "views.py", tree))

    def test_the_check_itself_catches_the_wrong_service_importing_one(self):
        tree = ast.parse("from finance.services import acquire_account_lock\n")
        self.assertTrue(_internal_import_problems(ROOT / "sales" / "services.py", tree))


class ServicesReachOtherAppsOnlyThroughTheirDoorsTests(SimpleTestCase):
    def test_the_calls_the_doc_names_are_there(self):
        missing = []
        for (app, name), wanted in sorted(REQUIRED_CALLS.items()):
            tree = _parse(ROOT / app / "services.py")
            func = _public_functions(tree)[name]
            imported = _foreign_imports(tree, app)
            for call in sorted(wanted):
                if call not in imported:
                    missing.append(f"{app}.{name}: {call} is not imported from another app")
                elif not _reaches(tree, func, call):
                    missing.append(f"{app}.{name} does not call {call}")
        self.assertEqual(missing, [])

    def test_no_service_writes_another_apps_table(self):
        problems = []
        for app in APPS:
            path = ROOT / app / "services.py"
            problems += _write_problems(_parse(path), app, f"{app}/services.py")
        self.assertEqual(problems, [])

    def test_every_data_changing_service_reaches_log_event(self):
        problems = []
        for app, tree in _load_services().items():
            internal = set(INTERNAL.get(app, {})) | set(OWN_TRANSACTION.get(app, {}))
            internal |= NOT_ACTIONS.get(app, set())
            for name, func in _public_functions(tree).items():
                if app == "audit" or name in internal:
                    continue
                if not _reaches(tree, func, "log_event"):
                    problems.append(f"{app}.{name} never reaches log_event")
        # The farm quarantine and stock services audit through the movement and
        # event writers, which are the only places that write those ledgers.
        self.assertEqual(problems, [])

    def test_selectors_only_read(self):
        problems = []
        for app in APPS:
            path = ROOT / app / "selectors.py"
            if not path.exists():
                continue
            tree = _parse(path)
            for node in ast.walk(tree):
                name = _call_name(node)
                if name in WRITE_METHODS | {"log_event", "atomic", "authorize"}:
                    problems.append(f"{app}/selectors.py:{node.lineno} calls {name}()")
                if name in SIDE_DOORS:
                    problems.append(f"{app}/selectors.py:{node.lineno} side door {name}()")
        self.assertEqual(problems, [])

    def test_the_check_itself_catches_a_foreign_write(self):
        tree = ast.parse(
            "from farm.models import BirdMovement\n"
            "def f():\n    BirdMovement.objects.create(quantity=1)\n"
        )
        self.assertTrue(_write_problems(tree, "sales", "sales/services.py"))

    def test_the_check_itself_catches_a_foreign_write_after_a_lazy_import(self):
        tree = ast.parse(
            "def f():\n"
            "    from farm.models import BirdMovement\n"
            "    BirdMovement.objects.filter(pk=1).update(quantity=1)\n"
        )
        self.assertTrue(_write_problems(tree, "sales", "sales/services.py"))

    def test_the_check_itself_catches_a_side_door(self):
        tree = ast.parse("def f():\n    apps.get_model('farm', 'BirdMovement')\n")
        self.assertTrue(_write_problems(tree, "sales", "sales/services.py"))
        tree = ast.parse("def f():\n    connection.cursor()\n")
        self.assertTrue(_write_problems(tree, "sales", "sales/services.py"))

    def test_the_check_itself_allows_the_period_lock_cursor_only_there(self):
        source = "def acquire_period_lock():\n    connection.cursor()\n"
        self.assertEqual(_write_problems(ast.parse(source), "finance", "f.py"), [])
        source = "def record_expense():\n    connection.cursor()\n"
        self.assertTrue(_write_problems(ast.parse(source), "finance", "f.py"))

    def test_the_check_itself_allows_an_own_write(self):
        tree = ast.parse(
            "from sales.models import Sale\n"
            "def f():\n    Sale.objects.create(total=1)\n"
        )
        self.assertEqual(_write_problems(tree, "sales", "sales/services.py"), [])
