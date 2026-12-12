"""
Guards for the settings that must never quietly go wrong: the database engine,
and the production start-up checks.

The start-up checks run the real settings file in a fresh Python process, with
a clean, hand-made environment, so a developer's own .env or shell variables
cannot change the result.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.db import connection
from django.test import SimpleTestCase, TestCase

BASE_DIR = Path(__file__).resolve().parent.parent

LONG_KEY = "k" * 60
PROD_ENV = {
    "DEBUG": "False",
    "SECRET_KEY": LONG_KEY,
    "ALLOWED_HOSTS": "gsfarms.fly.dev, other.example.com",
    "CSRF_TRUSTED_ORIGINS": "https://gsfarms.fly.dev",
    "DATABASE_URL": "postgres://u:p@localhost:5432/db",
}

PROBE = (
    "import json, config.settings as s;"
    "print(json.dumps({"
    "'allowed_hosts': s.ALLOWED_HOSTS,"
    "'csrf_origins': s.CSRF_TRUSTED_ORIGINS,"
    "'session_secure': s.SESSION_COOKIE_SECURE,"
    "'csrf_secure': s.CSRF_COOKIE_SECURE,"
    "'hsts': s.SECURE_HSTS_SECONDS,"
    "'engine': s.DATABASES['default']['ENGINE'],"
    "'user_model': s.AUTH_USER_MODEL,"
    "}))"
)


def load_settings(env_overrides, drop=()):
    """Import config.settings in a new process. Returns (exit_code, stdout, stderr)."""
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(BASE_DIR)}
    env.update(PROD_ENV)
    env.update(env_overrides)
    for name in drop:
        env.pop(name, None)
    # An empty working directory means no .env file is found and loaded.
    with tempfile.TemporaryDirectory() as empty_dir:
        done = subprocess.run(
            [sys.executable, "-c", PROBE],
            env=env,
            cwd=empty_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
    return done.returncode, done.stdout, done.stderr


class DatabaseEngineTests(TestCase):
    def test_tests_run_on_postgresql(self):
        # SQLite would pass most tests and prove nothing about row locks or
        # decimals. If this fails, DATABASE_URL points at the wrong database.
        self.assertEqual(connection.vendor, "postgresql")


class ProductionStartupTests(SimpleTestCase):
    def test_complete_production_environment_loads(self):
        code, out, err = load_settings({})
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(
            data["allowed_hosts"], ["gsfarms.fly.dev", "other.example.com"]
        )
        self.assertEqual(data["csrf_origins"], ["https://gsfarms.fly.dev"])
        self.assertTrue(data["session_secure"])
        self.assertTrue(data["csrf_secure"])
        self.assertGreater(data["hsts"], 0)
        self.assertEqual(data["engine"], "django.db.backends.postgresql")
        self.assertEqual(data["user_model"], "users.User")

    def test_missing_secret_key_stops_the_app(self):
        code, _, err = load_settings({}, drop=["SECRET_KEY"])
        self.assertNotEqual(code, 0)
        self.assertIn("SECRET_KEY is not set", err)

    def test_missing_secret_key_stops_the_app_in_development_too(self):
        code, _, err = load_settings({"DEBUG": "True"}, drop=["SECRET_KEY"])
        self.assertNotEqual(code, 0)
        self.assertIn("SECRET_KEY is not set", err)

    def test_short_secret_key_stops_production(self):
        code, _, err = load_settings({"SECRET_KEY": "too-short"})
        self.assertNotEqual(code, 0)
        self.assertIn("too short", err)

    def test_short_secret_key_is_fine_in_development(self):
        code, _, err = load_settings({"DEBUG": "True", "SECRET_KEY": "short"})
        self.assertEqual(code, 0, err)

    def test_missing_allowed_hosts_stops_production(self):
        code, _, err = load_settings({}, drop=["ALLOWED_HOSTS"])
        self.assertNotEqual(code, 0)
        self.assertIn("ALLOWED_HOSTS is not set", err)

    def test_blank_allowed_hosts_stops_production(self):
        code, _, err = load_settings({"ALLOWED_HOSTS": " , ,"})
        self.assertNotEqual(code, 0)
        self.assertIn("ALLOWED_HOSTS is not set", err)

    def test_missing_allowed_hosts_is_fine_in_development(self):
        code, out, err = load_settings({"DEBUG": "True"}, drop=["ALLOWED_HOSTS"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["allowed_hosts"], [])

    def test_missing_csrf_origins_gives_an_empty_list(self):
        code, out, err = load_settings({}, drop=["CSRF_TRUSTED_ORIGINS"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["csrf_origins"], [])

    def test_missing_database_url_stops_the_app(self):
        code, _, err = load_settings({}, drop=["DATABASE_URL"])
        self.assertNotEqual(code, 0)
        self.assertIn("DATABASE_URL is not set", err)

    def test_sqlite_database_url_is_refused(self):
        code, _, err = load_settings({"DATABASE_URL": "sqlite:///db.sqlite3"})
        self.assertNotEqual(code, 0)
        self.assertIn("must be a PostgreSQL URL", err)

    def test_any_debug_value_but_true_means_production(self):
        # "true", "1" and "yes" do not switch debug on. Only the exact text "True".
        for value in ("true", "1", "yes", ""):
            with self.subTest(debug=value):
                code, out, err = load_settings({"DEBUG": value})
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertTrue(data["session_secure"])
                self.assertGreater(data["hsts"], 0)

    def test_development_has_no_secure_cookies_and_no_hsts(self):
        code, out, err = load_settings({"DEBUG": "True"})
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertFalse(data["session_secure"])
        self.assertFalse(data["csrf_secure"])
        self.assertEqual(data["hsts"], 0)

    def test_hsts_lifetime_can_be_raised_in_production(self):
        code, out, err = load_settings({"SECURE_HSTS_SECONDS": "31536000"})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["hsts"], 31536000)
