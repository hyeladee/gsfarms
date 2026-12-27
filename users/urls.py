from django.contrib.auth.decorators import login_not_required
from django.urls import path
from . import views

app_name = "users"

# Every page needs a signed-in user (LoginRequiredMiddleware), except the ones
# a person needs before they can sign in: login, the invite link and password
# reset. Logout and password change are for signed-in users only.
# There is deliberately no sign-up route. Accounts are created by an Admin,
# and the first Admin by a setup command, never by public sign-up.
urlpatterns = [
    path("login", login_not_required(views.LoginView.as_view()), name="login"),
    path("logout", views.LogoutView.as_view(), name="logout"),
    path("welcome/<uidb64>/<token>", login_not_required(views.WelcomeView.as_view()), name="welcome"),
    path("password-change", views.PasswordChangeView.as_view(), name="password_change"),
    path(
        "password-change-done",
        views.PasswordChangeDoneView.as_view(),
        name="password_change_done",
    ),
    path("password-reset", login_not_required(views.PasswordResetView.as_view()), name="password_reset"),
    path(
        "password-reset-done",
        login_not_required(views.PasswordResetDoneView.as_view()),
        name="password_reset_done",
    ),
    path(
        "password-reset-confirm/<uidb64>/<token>",
        login_not_required(views.PasswordResetConfirmView.as_view()),
        name="password_reset_confirm",
    ),
    path(
        "password-reset-complete",
        login_not_required(views.PasswordResetCompleteView.as_view()),
        name="password_reset_complete",
    ),
]
