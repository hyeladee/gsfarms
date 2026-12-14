"""
Abstract model bases (architecture doc §2.4.5 and §2.4.6).

"Abstract" means Django creates no table for these classes. A model that
inherits from one gets its fields and behaviour.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone

from common.errors import Conflict
from common.transactions import require_transaction
from common.validators import clean_reason


class ImmutableRowError(RuntimeError):
    """Code tried to change or delete a posted row. Always a bug."""


class ProtectedQuerySet(models.QuerySet):
    """Refuses the bulk ways of changing or deleting rows."""

    def update(self, **kwargs):
        raise ImmutableRowError("Posted rows cannot be updated.")

    def delete(self):
        raise ImmutableRowError("Posted rows cannot be deleted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ImmutableRowError("Posted rows cannot be updated.")

    def bulk_create(self, objs, *args, **kwargs):
        # update_conflicts=True would rewrite existing rows.
        if kwargs.get("update_conflicts") or (len(args) > 2 and args[2]):
            raise ImmutableRowError("Posted rows cannot be updated.")
        return super().bulk_create(objs, *args, **kwargs)


class CreatedAtModel(models.Model):
    """Every table records when each row was written."""

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class _InsertOnlyModel(CreatedAtModel):
    objects = ProtectedQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, **kwargs):
        # _state.adding is True only for an object not yet saved or loaded.
        if not self._state.adding:
            raise ImmutableRowError("A posted row cannot be changed.")
        # force_insert stops Django turning this into an UPDATE when an
        # object is built by hand with the id of an existing row.
        kwargs["force_insert"] = True
        super().save(**kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableRowError("A posted row cannot be deleted.")


class LedgerModel(_InsertOnlyModel):
    """For append-only ledgers: rows are added and never touched again."""

    class Meta:
        abstract = True


class VoidMarkerModel(_InsertOnlyModel):
    """
    For posted records that can be voided. The only change ever allowed is
    mark_voided(), called by that record's void service.

    A child class with its own Meta must write
    `class Meta(VoidMarkerModel.Meta):` to keep the database rule below.
    """

    class Status(models.TextChoices):
        POSTED = "POSTED", "Posted"
        VOIDED = "VOIDED", "Voided"

    status = models.CharField(
        max_length=6, choices=Status.choices, default=Status.POSTED
    )
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",  # no reverse accessor on User
    )
    voided_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.TextField(null=True, blank=True)

    class Meta:
        abstract = True
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="POSTED",
                        voided_by__isnull=True,
                        voided_at__isnull=True,
                        void_reason__isnull=True,
                    )
                    | models.Q(
                        status="VOIDED",
                        voided_by__isnull=False,
                        voided_at__isnull=False,
                        void_reason__isnull=False,
                    )
                ),
                name="%(app_label)s_%(class)s_void_fields",
            ),
        ]

    def mark_voided(self, *, user, reason: str) -> None:
        """
        POSTED -> VOIDED, once. Raises Conflict if already voided.

        The UPDATE only matches a row that is still POSTED, so of two requests
        at the same moment only one can succeed.
        """
        require_transaction()
        changes = {
            "status": self.Status.VOIDED,
            "voided_by": user,
            "voided_at": timezone.now(),
            "void_reason": clean_reason(reason, "void_reason"),
        }
        # A plain QuerySet, because the protected one refuses update().
        updated = (
            models.QuerySet(type(self), using=self._state.db)
            .filter(pk=self.pk, status=self.Status.POSTED)
            .update(**changes)
        )
        if not updated:
            raise Conflict("already_voided", "This record is already voided.")
        for name, value in changes.items():
            setattr(self, name, value)


class RequestKeyModel(models.Model):
    """Adds the double-submit key. See common.request_keys."""

    request_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta:
        abstract = True
