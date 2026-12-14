import logging
import sys
from functools import partial

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, models, transaction

from audit.changes import field_changes
from audit.models import AuditLog
from audit.services import log_event
from common.errors import Conflict, NotFound, ValidationFailed
from common.validators import (
    EMAIL_MAX_LENGTH,
    NAME_MAX_LENGTH,
    clean_choice,
    clean_text,
)
from users.emails import send_invite
from users.roles import ADMIN
from users.shapes import UserChanges, UserData

logger = logging.getLogger(__name__)

User = get_user_model()

ADD = "ADD"
REMOVE = "REMOVE"
# Django's own limit for a username.
USERNAME_MAX_LENGTH = 150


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


def audit_user_session(user_id: int, action_type: str) -> None:
    """
    Record a sign-in or sign-out. Internal: no permission check, and called
    only by the handlers in users/signals.py.
    """
    clean_choice(
        action_type,
        (AuditLog.Action.LOGIN, AuditLog.Action.LOGOUT),
        "action_type",
    )
    with transaction.atomic():
        user = User.objects.get(pk=user_id)
        # The password-reset page signs in even a deactivated account. It gets
        # no session on the next request, so there is nothing to record.
        if user.is_active:
            log_event(user, action_type, user)


def create_user(data: UserData, user):
    """Invite a new account: active, no roles, no password (§3.2)."""
    authorize(user, "users.manage_users")
    with transaction.atomic():
        fields = {
            "username": _clean_username(data.username),
            "email": _clean_email(data.email),
            "first_name": _clean_name(data.first_name, "first_name"),
            "last_name": _clean_name(data.last_name, "last_name"),
        }
        _require_free(fields)
        try:
            # A nested block, so the duplicate check below can still query.
            with transaction.atomic():
                # password=None gives an unusable password.
                new_user = User.objects.create_user(password=None, **fields)
        except IntegrityError:
            # Another request saved the same name or email a moment ago.
            _require_free(fields)
            raise
        log_event(user, AuditLog.Action.CREATE, new_user, fields)
        transaction.on_commit(partial(send_invite, new_user.pk))
    return new_user


def resend_invite(target_user_id: int, user):
    authorize(user, "users.manage_users")
    with transaction.atomic():
        target = _lock_user(target_user_id)
        _require_active(target)
        if target.has_usable_password():
            raise Conflict(
                "invite_accepted",
                'This user has a password. They can use "Forgot password".',
            )
        log_event(user, AuditLog.Action.UPDATE, target, {"note": "invite resent"})
        transaction.on_commit(partial(send_invite, target.pk))
    return target


def update_user(target_user_id: int, changes: UserChanges, user):
    """Fix typos made at invite time. A key left out is not changed."""
    authorize(user, "users.manage_users")
    with transaction.atomic():
        target = _lock_user(target_user_id)
        _require_active(target)
        cleaned = _clean_changes(changes)
        before = {name: getattr(target, name) for name in cleaned}
        changed = {
            name: value for name, value in cleaned.items() if before[name] != value
        }
        if not changed:
            raise ValidationFailed("nothing_to_change", "Nothing was changed.")
        if target.has_usable_password() and ({"username", "email"} & changed.keys()):
            raise Conflict(
                "invite_accepted",
                "The username and email cannot change after the invite is accepted.",
            )
        _require_free(changed, exclude_pk=target.pk)
        for name, value in changed.items():
            setattr(target, name, value)
        try:
            with transaction.atomic():
                target.save(update_fields=list(changed))
        except IntegrityError:
            _require_free(changed, exclude_pk=target.pk)
            raise
        log_event(user, AuditLog.Action.UPDATE, target, field_changes(before, changed))
        # The token includes the email, so links sent to the old one now fail.
        if "email" in changed:
            transaction.on_commit(partial(send_invite, target.pk))
    return target


def assign_user_permissions(target_user_id: int, group_id: int, action: str, user):
    """Add one role to a user, or remove one."""
    authorize(user, "users.manage_users")
    with transaction.atomic():
        clean_choice(action, (ADD, REMOVE), "action")
        # Before the user row, the same order as deactivate_user.
        admin_role = _lock_admin_role()
        target = _lock_user(target_user_id)
        _require_active(target)
        role = Group.objects.filter(pk=group_id).first()
        if role is None:
            raise NotFound("Role", group_id)
        held = target.groups.filter(pk=role.pk).exists()
        if action == ADD:
            if not target.has_usable_password():
                raise Conflict(
                    "invite_pending",
                    "Roles can be given only after the user has set a password.",
                )
            if held:
                raise Conflict("role_already_held", "The user already has this role.")
            target.groups.add(role)
        else:
            if not held:
                raise Conflict("role_not_held", "The user does not have this role.")
            if admin_role is not None and role.pk == admin_role.pk:
                _require_another_admin(target)
            target.groups.remove(role)
        log_event(
            user,
            AuditLog.Action.UPDATE,
            target,
            {"role": role.name, "action": action},
        )
    return target


def deactivate_user(target_user_id: int, user):
    """Stop an account signing in. Users are never deleted."""
    authorize(user, "users.manage_users")
    with transaction.atomic():
        admin_role = _lock_admin_role()
        target = _lock_user(target_user_id)
        _require_active(target)
        if target.pk == user.pk:
            raise Conflict("cannot_deactivate_self", "You cannot deactivate yourself.")
        if admin_role is not None and target.groups.filter(pk=admin_role.pk).exists():
            _require_another_admin(target)
        target.is_active = False
        target.save(update_fields=["is_active"])
        log_event(
            user,
            AuditLog.Action.UPDATE,
            target,
            field_changes({"is_active": True}, {"is_active": False}),
        )
    return target


def _lock_admin_role() -> Group | None:
    """
    Every action that could remove an Admin locks this row first, so two Admins
    cannot remove each other at the same moment and leave none.
    """
    return Group.objects.select_for_update().filter(name=ADMIN).first()


def _require_another_admin(target) -> None:
    others = User.objects.filter(is_active=True, groups__name=ADMIN)
    if not others.exclude(pk=target.pk).exists():
        raise Conflict("last_admin", "This is the last Admin.")


def _lock_user(user_id: int):
    target = User.objects.select_for_update().filter(pk=user_id).first()
    if target is None:
        raise NotFound("User", user_id)
    return target


def _require_active(target) -> None:
    if not target.is_active:
        raise Conflict("user_inactive", "This user has been deactivated.")


def _clean_username(value: str) -> str:
    text = clean_text(value, "username", max_length=USERNAME_MAX_LENGTH, required=True)
    username = User.normalize_username(text)
    try:
        UnicodeUsernameValidator()(username)
    except ValidationError:
        raise ValidationFailed(
            "invalid_username",
            "Use letters, digits and @ . + - _ only.",
            "username",
        ) from None
    return username


def _clean_email(value: str) -> str:
    text = clean_text(value, "email", max_length=EMAIL_MAX_LENGTH, required=True)
    email = User.objects.normalize_email(text)
    try:
        validate_email(email)
    except ValidationError:
        raise ValidationFailed(
            "invalid_email", "Enter a valid email address.", "email"
        ) from None
    return email


def _clean_name(value: str, field: str) -> str:
    return clean_text(value, field, max_length=NAME_MAX_LENGTH)


def _clean_changes(changes: UserChanges) -> dict[str, str]:
    cleaners = {
        "username": _clean_username,
        "email": _clean_email,
        "first_name": partial(_clean_name, field="first_name"),
        "last_name": partial(_clean_name, field="last_name"),
    }
    if not changes:
        raise ValidationFailed("nothing_to_change", "Nothing was changed.")
    cleaned = {}
    for name, value in changes.items():
        if name not in cleaners:
            raise ValidationFailed("unknown_field", "This cannot be changed.", name)
        # A missing value means "leave it out", so None is not accepted.
        if value is None:
            raise ValidationFailed("required", "This field is required.", name)
        cleaned[name] = cleaners[name](value)
    return cleaned


def _require_free(fields: dict[str, str], exclude_pk: int | None = None) -> None:
    others = User.objects.exclude(pk=exclude_pk)
    if "username" in fields and others.filter(username__iexact=fields["username"]):
        raise Conflict("username_taken", "That username is already used.")
    if "email" in fields and others.filter(email__iexact=fields["email"]):
        raise Conflict("email_taken", "That email is already used.")
