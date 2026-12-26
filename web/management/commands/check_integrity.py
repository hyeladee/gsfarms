"""
The integrity check (architecture doc §2.4.8).

Tests every fact of §2.4.4 against the real data and prints each problem it
finds. Read-only: it never repairs anything. It exits with an error when it
finds a problem, and with success when there are none, or only warnings.
Run it after every deploy and every night.
"""

from django.core.management.base import BaseCommand, CommandError

from crm import selectors as crm_selectors
from farm import selectors as farm_selectors
from finance import selectors as finance_selectors
from sales import selectors as sales_selectors
from users import selectors as users_selectors

CHECKS = (
    ("users", users_selectors.integrity_problems),
    ("crm", crm_selectors.integrity_problems),
    ("farm", farm_selectors.integrity_problems),
    ("sales", sales_selectors.integrity_problems),
    ("finance", finance_selectors.integrity_problems),
)


class Command(BaseCommand):
    help = "Test the data against the facts of §2.4.4 and report every problem. Changes nothing."

    def handle(self, *args, **options):
        errors = warnings = 0
        for app, find in CHECKS:
            for found in find():
                label = "WARNING" if found.warning else "PROBLEM"
                self.stdout.write(f"{label} [{app}] {found.check}: {found.detail}")
                if found.warning:
                    warnings += 1
                else:
                    errors += 1
        summary = f"{errors} problem(s), {warnings} warning(s)."
        if errors:
            raise CommandError(f"Integrity check failed: {summary}")
        self.stdout.write(f"No problems found. {summary}")
