from django.views.generic import TemplateView
from django.contrib.auth import views as v
from django.urls import reverse_lazy
from .forms import UserCreationForm
from .utils import BaseSignUpView


class LoginView(v.LoginView):
    template_name = "auth/login.html"
    redirect_authenticated_user = True


class LogoutView(v.LogoutView):
    template_name = "auth/logged_out.html"
    http_method_names = ["get", "post", "options"]


class SignUpView(BaseSignUpView):
    form_class = UserCreationForm
    template_name = "auth/signup.html"
    success_url = reverse_lazy("auth:welcome")

    subject_template_name = "auth/emails/registration_success_subject.txt"
    email_template_name = "auth/emails/registration_success_email.txt"
    html_email_template_name = "auth/emails/registration_success_email.html"

    auto_login_user = True


class WelcomeView(TemplateView):
    template_name = "auth/welcome.html"


class PasswordChangeView(v.PasswordChangeView):
    template_name = "auth/password_change.html"
    success_url = reverse_lazy("auth:password_change_done")


class PasswordChangeDoneView(v.PasswordChangeDoneView):
    template_name = "auth/password_change_done.html"


class PasswordResetView(v.PasswordResetView):
    template_name = "auth/password_reset.html"
    success_url = reverse_lazy("auth:password_reset_done")

    subject_template_name = "auth/emails/password_reset_subject.txt"
    email_template_name = "auth/emails/password_reset_email.txt"
    html_email_template_name = "auth/emails/password_reset_email.html"
    extra_email_context = {"site_name": "GS Farms"}


class PasswordResetDoneView(v.PasswordResetDoneView):
    template_name = "auth/password_reset_done.html"


class PasswordResetConfirmView(v.PasswordResetConfirmView):
    template_name = "auth/password_reset_confirm.html"
    post_reset_login = True
    success_url = reverse_lazy("auth:password_reset_complete")


class PasswordResetCompleteView(v.PasswordResetCompleteView):
    template_name = "auth/password_reset_complete.html"
