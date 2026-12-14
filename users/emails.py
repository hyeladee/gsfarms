"""The invite email (architecture doc §3.2). Called only by users services."""

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

logger = logging.getLogger(__name__)


def send_invite(user_id: int) -> None:
    """
    Run after the transaction commits, so the user is already saved. A failure
    is logged and not raised: an Admin can use resend_invite.
    """
    try:
        user = get_user_model().objects.get(pk=user_id)
        path = reverse(
            "users:welcome",
            kwargs={
                "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
                "token": default_token_generator.make_token(user),
            },
        )
        context = {
            "user": user,
            "site_name": "GS Farms",
            "link": settings.SITE_URL.rstrip("/") + path,
            "hours": settings.PASSWORD_RESET_TIMEOUT // 3600,
        }
        subject = render_to_string("users/emails/invite_subject.txt", context)
        send_mail(
            subject.strip(),
            render_to_string("users/emails/invite_email.txt", context),
            None,  # DEFAULT_FROM_EMAIL
            [user.email],
            html_message=render_to_string("users/emails/invite_email.html", context),
        )
    except Exception:
        # The link is never logged: anyone holding it can set the password.
        logger.exception("Invite email failed: user=%s", user_id)
