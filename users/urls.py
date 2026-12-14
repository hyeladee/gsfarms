from django.urls import path
from . import views

app_name = "users"

# There is deliberately no sign-up route. Accounts are created by an Admin,
# and the first Admin by a setup command, never by public sign-up.
urlpatterns = [
    path("login", views.LoginView.as_view(), name="login"),
    path("logout", views.LogoutView.as_view(), name="logout"),
    path("welcome/<uidb64>/<token>", views.WelcomeView.as_view(), name="welcome"),
    path("password-change", views.PasswordChangeView.as_view(), name="password_change"),
    path(
        "password-change-done",
        views.PasswordChangeDoneView.as_view(),
        name="password_change_done",
    ),
    path("password-reset", views.PasswordResetView.as_view(), name="password_reset"),
    path(
        "password-reset-done",
        views.PasswordResetDoneView.as_view(),
        name="password_reset_done",
    ),
    path(
        "password-reset-confirm/<uidb64>/<token>",
        views.PasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "password-reset-complete",
        views.PasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),
]
