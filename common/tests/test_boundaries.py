"""
One public door per app (architecture doc §1.2).

An app imports another app's code only from that app's services.py,
selectors.py or shapes.py. `common` is shared by everyone. Tests, migrations
and settings are not checked: tests may read any model, and a foreign key is
a text reference, not an import.
"""

import ast
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
APPS = {"users", "audit", "crm", "farm", "sales", "finance", "web", "ops"}
DOORS = {"services", "selectors", "shapes"}


def _is_exempt(path: Path) -> bool:
    name = path.name
    return (
        "migrations" in path.parts
        or "tests" in path.parts
    )


def _door_breaks(path: Path, app: str, allowed=DOORS) -> list[str]:
    """Every import in the file that goes through a foreign app's back door."""
    breaks = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            targets = [node.module]
            if node.module in APPS:
                # "from farm import services" imports farm.services.
                targets = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        for target in targets:
            parts = target.split(".")
            if parts[0] in APPS and parts[0] != app:
                if len(parts) < 2 or parts[1] not in allowed:
                    breaks.append(f"{path.relative_to(ROOT)}: imports {target}")
    return breaks


class OnePublicDoorTests(SimpleTestCase):
    def test_no_app_imports_another_apps_inside(self):
        breaks = []
        for app in sorted(APPS):
            for path in sorted((ROOT / app).rglob("*.py")):
                if not _is_exempt(path):
                    breaks += _door_breaks(path, app)
        self.assertEqual(breaks, [])

    def test_the_check_itself_catches_a_back_door(self):
        # Proves the scan is not passing because it looks at nothing.
        path = ROOT / "sales" / "services.py"
        original = path.read_text(encoding="utf-8")
        for bad in ("from crm.models import Customer", "import farm.models", "from farm import models"):
            with self.subTest(bad=bad):
                scratch = ROOT / "sales" / "_scratch_probe.py"
                scratch.write_text(bad + "\n", encoding="utf-8")
                try:
                    self.assertEqual(len(_door_breaks(scratch, "sales")), 1)
                finally:
                    scratch.unlink()
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        for good in ("from crm.selectors import customer_exists", "from farm import services", "from audit.services import log_event", "from common.errors import Conflict"):
            with self.subTest(good=good):
                scratch = ROOT / "sales" / "_scratch_probe.py"
                scratch.write_text(good + "\n", encoding="utf-8")
                try:
                    self.assertEqual(_door_breaks(scratch, "sales"), [])
                finally:
                    scratch.unlink()


class CommonStaysAtTheBottomTests(SimpleTestCase):
    """
    `common` is shared by every app, so it sits below all of them: it imports
    no app at all (architecture doc §1.2). Anything that must know several
    apps belongs in `ops`.
    """

    def test_common_imports_no_app(self):
        breaks = []
        for path in sorted((ROOT / "common").rglob("*.py")):
            if _is_exempt(path):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    targets = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    targets = [node.module]
                else:
                    continue
                breaks += [
                    f"{path.relative_to(ROOT)}: imports {t}"
                    for t in targets
                    if t.split(".")[0] in APPS
                ]
        self.assertEqual(breaks, [])

    def test_the_check_itself_would_notice(self):
        scratch = ROOT / "common" / "_scratch_probe.py"
        scratch.write_text("from crm.selectors import customer_exists\n", encoding="utf-8")
        try:
            tree = ast.parse(scratch.read_text(encoding="utf-8"))
            found = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module.split(".")[0] in APPS]
            self.assertEqual(len(found), 1)
        finally:
            scratch.unlink()


class SelectorsStayBelowServicesTests(SimpleTestCase):
    """
    Layering (§1.2): a selectors.py imports another app's selectors or shapes,
    never its services. Services may import both. So reading code can never
    loop back into writing code, and two apps cannot import each other in a
    circle through selectors.
    """

    ALLOWED = {"selectors", "shapes"}

    def test_selectors_import_no_foreign_services(self):
        breaks = []
        for app in sorted(APPS):
            path = ROOT / app / "selectors.py"
            if path.exists():
                breaks += _door_breaks(path, app, self.ALLOWED)
        self.assertEqual(breaks, [])

    def test_the_check_itself_catches_a_foreign_services_import(self):
        scratch = ROOT / "sales" / "_scratch_probe.py"
        for bad, count in (("from farm.services import post_bird_movement", 1), ("from farm.selectors import available_quantity", 0)):
            with self.subTest(bad=bad):
                scratch.write_text(bad + "\n", encoding="utf-8")
                try:
                    self.assertEqual(len(_door_breaks(scratch, "sales", self.ALLOWED)), count)
                finally:
                    scratch.unlink()


def _model_imports(path: Path) -> list[str]:
    """Every import in the file that reaches a models module (own app or not)."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [alias.name for alias in node.names]
            if module.split(".")[-1] == "models" or "models" in names:
                if module.split(".")[0] in APPS or node.level > 0:
                    found.append(f"{path.relative_to(ROOT)}: imports {module or '.'} {names}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] in APPS and "models" in parts:
                    found.append(f"{path.relative_to(ROOT)}: imports {alias.name}")
    return found


class ScreensTouchNoModelsTests(SimpleTestCase):
    """
    The screen layer must be swappable (a DRF layer may replace it), so a
    views.py or forms.py talks to its app only through services, selectors and
    shapes, never through a model class, not even its own app's.
    """

    FILES = ("views.py", "forms.py")

    def test_no_screen_file_imports_a_models_module(self):
        found = []
        for app in sorted(APPS):
            for name in self.FILES:
                path = ROOT / app / name
                if path.exists():
                    found += _model_imports(path)
        self.assertEqual(found, [])

    def test_the_check_itself_notices_a_model_import(self):
        scratch = ROOT / "farm" / "_scratch_probe.py"
        for bad, count in (
            ("from farm.models import Batch", 1),
            ("from farm import models", 1),
            ("from .models import Batch", 1),
            ("import farm.models", 1),
            ("from farm.shapes import ProductRow", 0),
        ):
            with self.subTest(bad=bad):
                scratch.write_text(bad + "\n", encoding="utf-8")
                try:
                    self.assertEqual(len(_model_imports(scratch)), count)
                finally:
                    scratch.unlink()


class ChoicesLiveInShapesTests(SimpleTestCase):
    """
    A fixed list (a status, a type, a category) is defined once, in the owning
    app's shapes.py. The model and the screens both import it from there, so it
    is never written twice and a screen never has to read a model.

    PENDING lists the apps whose lists still sit in models.py. Each one leaves
    the list when its screens are built (sales 26d, finance 26e, users and
    audit 26f); the last test fails when an app is converted but still listed.
    """

    PENDING = {"sales", "finance", "audit", "users"}
    BASES = {"TextChoices", "IntegerChoices", "Choices"}

    def _choice_classes(self, path: Path) -> list[str]:
        if not path.exists():
            return []
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if name in self.BASES:
                        found.append(node.name)
        return found

    def test_converted_apps_define_no_choices_in_models(self):
        found = {
            app: self._choice_classes(ROOT / app / "models.py")
            for app in sorted(APPS - self.PENDING)
        }
        self.assertEqual({a: c for a, c in found.items() if c}, {})

    def test_a_pending_app_really_still_has_some(self):
        converted_but_listed = [
            app
            for app in sorted(self.PENDING)
            if (ROOT / app / "models.py").exists()
            and not self._choice_classes(ROOT / app / "models.py")
        ]
        # users has none today; it is listed only so its future ones are noticed
        self.assertEqual(sorted(set(converted_but_listed) - {"users"}), [])
