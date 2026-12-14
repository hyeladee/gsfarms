"""Login and logout handlers (architecture doc §3.2). Connected in apps.py."""

import logging

from django.contrib.auth.signals import (
    user_logged_in,
    user_logged_out,
    user_login_failed,
)
from django.dispatch import receiver

from audit.models import AuditLog
from users.services import audit_user_session

logger = logging.getLogger(__name__)


@receiver(user_logged_in)
def record_login(sender, request, user, **kwargs):
    audit_user_session(user.pk, AuditLog.Action.LOGIN)


@receiver(user_logged_out)
def record_logout(sender, request, user, **kwargs):
    # None when someone who is not signed in opens the logout page.
    if user is not None:
        audit_user_session(user.pk, AuditLog.Action.LOGOUT)


@receiver(user_login_failed)
def log_failed_login(sender, credentials, **kwargs):
    # Not an audit entry: nothing changed. %r stops a typed line break from
    # faking a second log line, and the password is never logged.
    username = str(credentials.get("username", ""))[:150]
    logger.warning("Failed sign-in: username=%r", username)
