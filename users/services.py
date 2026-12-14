import logging
import sys

from django.core.exceptions import PermissionDenied
from django.db import models

logger = logging.getLogger(__name__)


def authorize(user, perm: str, obj: object = None) -> None:
    """
    The permission check that every user-facing service calls first
    (architecture doc §3.4.1). Returns nothing, or raises PermissionDenied.

    `perm` is "<app>.<codename>". `obj` is ignored in V1: Django's default
    backend answers "no" whenever an object is passed to has_perm.
    """
    # An anonymous user has is_active=False, so this covers them too.
    if user.is_active and user.has_perm(perm):
        return
    # The name of the function that called authorize(), for the log line.
    service = sys._getframe(1).f_code.co_name
    logger.warning(
        "Permission denied: user=%s permission=%s service=%s",
        user.pk,
        perm,
        service,
    )
    raise PermissionDenied("You do not have permission to do this.")


def may_view(user, model: type[models.Model]) -> bool:
    """May this user look at records of this model? (architecture doc §1.3.4)"""
    perm = f"{model._meta.app_label}.view_{model._meta.model_name}"
    return user.is_active and user.has_perm(perm)
