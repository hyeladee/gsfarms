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

ROOT = Path(__file__).resolve().parent.parent
APPS = {"users", "audit", "crm", "farm", "sales", "finance", "web"}
DOORS = {"services", "selectors", "shapes"}


def _is_exempt(path: Path) -> bool:
    name = path.name
    return (
        "migrations" in path.parts
        or name == "tests.py"
        or name.startswith("test_")
        or name == "testing.py"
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
