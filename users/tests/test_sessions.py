from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.test import TestCase
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from audit.models import AuditLog
from common.errors import ValidationFailed
from users.services import audit_user_session

User = get_user_model()
PASSWORD = "a-long-password-123"


class SessionAuditTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="dave", email="dave@example.com", password=PASSWORD
        )

    def sign_in(self, password=PASSWORD):
        return self.client.post(
            reverse("users:login"), {"username": "Dave", "password": password}
        )

    def rows(self):
        return list(
            AuditLog.objects.order_by("id").values_list(
                "action", "entity_type", "entity_id", "user"
            )
        )

    def row(self, action):
        return (action, "USER", self.user.pk, self.user.pk)

    def test_sign_in_and_out_are_recorded(self):
        self.sign_in()
        self.client.post(reverse("users:logout"))
        self.assertEqual(self.rows(), [self.row("LOGIN"), self.row("LOGOUT")])

    def test_logout_page_without_a_session_records_nothing(self):
        self.client.post(reverse("users:logout"))
        self.assertEqual(self.rows(), [])

    def test_failed_sign_in_is_logged_not_audited(self):
        with self.assertLogs("users.signals", "WARNING") as logs:
            self.sign_in("wrong-password-9")
        self.assertIn("username='Dave'", logs.output[0])
        self.assertNotIn("wrong-password-9", logs.output[0])
        self.assertEqual(self.rows(), [])

    def test_deactivated_user_on_the_reset_page(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        link = reverse(
            "users:password_reset_confirm",
            args=[
                urlsafe_base64_encode(force_bytes(self.user.pk)),
                default_token_generator.make_token(self.user),
            ],
        )
        url = self.client.get(link, follow=True).redirect_chain[-1][0]
        new = "another-long-password-456"
        done = self.client.post(url, {"new_password1": new, "new_password2": new})
        self.assertEqual(done.status_code, 302)
        self.assertEqual(self.rows(), [])

    def test_only_login_and_logout_are_accepted(self):
        with self.assertRaises(ValidationFailed):
            audit_user_session(self.user.pk, "UPDATE")
