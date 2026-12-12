from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import NoReverseMatch, reverse

User = get_user_model()


class CustomUserModelTests(TestCase):
    def test_project_uses_the_custom_user_model(self):
        self.assertEqual(User._meta.label, "users.User")

    def test_email_is_required_by_the_database(self):
        # create_user turns a missing email into "", which the database refuses.
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(username="no-email", password="x" * 20)

    def test_email_is_required_by_model_validation(self):
        user = User(username="blank-email", email="")
        with self.assertRaises(ValidationError) as caught:
            user.full_clean(exclude=["password"])
        self.assertIn("email", caught.exception.message_dict)

    def test_email_is_unique_ignoring_case_in_the_database(self):
        User.objects.create_user(
            username="first", email="Dave@Example.com", password="x" * 20
        )
        # Django lower-cases only the domain part, so the local part keeps its
        # case. Only the database constraint can catch this pair.
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(
                username="second", email="dave@example.com", password="x" * 20
            )

    def test_different_emails_are_allowed(self):
        User.objects.create_user(username="a", email="a@example.com", password="x" * 20)
        User.objects.create_user(username="b", email="b@example.com", password="x" * 20)
        self.assertEqual(User.objects.count(), 2)

    def test_createsuperuser_path_works(self):
        admin = User.objects.create_superuser(
            username="boss", email="boss@example.com", password="x" * 20
        )
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.is_staff)


class SignUpIsLockedDownTests(TestCase):
    def test_signup_url_does_not_exist(self):
        self.assertEqual(self.client.get("/users/signup").status_code, 404)

    def test_signup_post_does_not_create_a_user(self):
        response = self.client.post(
            "/users/signup",
            {
                "first_name": "Dee",
                "last_name": "Intruder",
                "email": "dee@example.com",
                "username": "dee",
                "password1": "a-long-password-123",
                "password2": "a-long-password-123",
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(User.objects.count(), 0)

    def test_signup_and_welcome_names_are_gone(self):
        for name in ("users:signup", "users:welcome"):
            with self.subTest(name=name), self.assertRaises(NoReverseMatch):
                reverse(name)


class LoginStillWorksTests(TestCase):
    def test_login_page_loads(self):
        self.assertEqual(self.client.get(reverse("users:login")).status_code, 200)

    def test_user_can_log_in_and_reach_home(self):
        User.objects.create_user(
            username="dave", email="dave@example.com", password="a-long-password-123"
        )
        self.assertTrue(
            self.client.login(username="dave", password="a-long-password-123")
        )
        self.assertEqual(self.client.get(reverse("web:home")).status_code, 200)

    def test_password_reset_page_loads(self):
        self.assertEqual(
            self.client.get(reverse("users:password_reset")).status_code, 200
        )
