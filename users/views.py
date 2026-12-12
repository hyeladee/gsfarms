from django.contrib.auth import views as v
from django.urls import reverse_lazy


class LoginView(v.LoginView):
    template_name = "users/login.html"
    redirect_authenticated_user = True


class LogoutView(v.LogoutView):
    template_name = "users/logged_out.html"
    http_method_names = ["get", "post", "options"]


class PasswordChangeView(v.PasswordChangeView):
    template_name = "users/password_change.html"
    success_url = reverse_lazy("users:password_change_done")


class PasswordChangeDoneView(v.PasswordChangeDoneView):
    template_name = "users/password_change_done.html"


class PasswordResetView(v.PasswordResetView):
    template_name = "users/password_reset.html"
    success_url = reverse_lazy("users:password_reset_done")

    subject_template_name = "users/emails/password_reset_subject.txt"
    email_template_name = "users/emails/password_reset_email.txt"
    html_email_template_name = "users/emails/password_reset_email.html"
    extra_email_context = {"site_name": "GS Farms"}


class PasswordResetDoneView(v.PasswordResetDoneView):
    template_name = "users/password_reset_done.html"


class PasswordResetConfirmView(v.PasswordResetConfirmView):
    template_name = "users/password_reset_confirm.html"
    post_reset_login = True
    success_url = reverse_lazy("users:password_reset_complete")


class PasswordResetCompleteView(v.PasswordResetCompleteView):
    template_name = "users/password_reset_complete.html"
