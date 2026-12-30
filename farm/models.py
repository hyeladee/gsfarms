"""
The farm app's records (architecture doc §5.1).

Rows are written only by farm.services.
"""

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower

from common.models import CreatedAtModel, LedgerModel, RequestKeyModel, VoidMarkerModel
from common.validators import CODE_MAX_LENGTH, MAX_QTY, NAME_MAX_LENGTH, REASON_MAX_LENGTH
from farm.shapes import BatchStatus, BirdMovementType, CauseCategory, QuarantineEventType

# Which way each kind of movement moves stock (§5.1). ADJUSTMENT can be either.
POSITIVE_TYPES = ["PLACEMENT", "RETURN", "SALE_REVERSAL", "MORTALITY_REVERSAL"]
NEGATIVE_TYPES = ["SALE", "RETURN_REVERSAL", "MORTALITY", "PLACEMENT_REVERSAL"]
# These two have no record behind them, so their reference_id is empty.
NO_REFERENCE_TYPES = ["PLACEMENT", "ADJUSTMENT"]


class Product(CreatedAtModel):
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    # No sku is stored as NULL, never "". Many rows may be NULL in a unique
    # column, but only one could hold the empty string.
    sku = models.CharField(max_length=CODE_MAX_LENGTH, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("sku"), name="farm_product_sku_ci_unique"),
            models.CheckConstraint(
                condition=~models.Q(name=""), name="farm_product_name_not_blank"
            ),
            models.CheckConstraint(
                condition=~models.Q(sku=""), name="farm_product_sku_not_blank"
            ),
        ]

    def __str__(self):
        return self.name


class Batch(CreatedAtModel):
    Status = BatchStatus

    code = models.CharField(max_length=CODE_MAX_LENGTH)
    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, related_name="batches"
    )
    start_date = models.DateField()
    # A planning note only. It is not stock: birds enter by PLACEMENT movements.
    expected_quantity = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=9, choices=Status.choices, default=Status.ACTIVE
    )
    notes = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("code"), name="farm_batch_code_ci_unique"),
            models.CheckConstraint(
                condition=~models.Q(code=""), name="farm_batch_code_not_blank"
            ),
            models.CheckConstraint(
                condition=models.Q(expected_quantity__isnull=True)
                | models.Q(expected_quantity__gte=1, expected_quantity__lte=MAX_QTY),
                name="farm_batch_expected_quantity_range",
            ),
        ]

    def __str__(self):
        return self.code


class BirdMovement(RequestKeyModel, LedgerModel):
    """The bird-movement ledger. Rows are written only by post_bird_movement()."""

    Type = BirdMovementType

    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="movements")
    quantity = models.IntegerField()
    type = models.CharField(max_length=20, choices=Type.choices)
    # The record that caused the movement. Which record depends on the type.
    reference_id = models.PositiveIntegerField(null=True, blank=True)
    # The business date of the event. created_at is when the row was written.
    date = models.DateField()
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        permissions = [
            ("adjust_stock", "Can make manual stock corrections"),
            ("place_birds", "Can place birds in a batch"),
            ("void_placement", "Can void a placement of birds"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(quantity=0),
                name="farm_birdmovement_quantity_not_zero",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(type__in=POSITIVE_TYPES, quantity__gt=0)
                    | models.Q(type__in=NEGATIVE_TYPES, quantity__lt=0)
                    | models.Q(type="ADJUSTMENT")
                ),
                name="farm_birdmovement_sign_matches_type",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(type__in=NO_REFERENCE_TYPES, reference_id__isnull=True)
                    | (
                        ~models.Q(type__in=NO_REFERENCE_TYPES)
                        & models.Q(reference_id__isnull=False)
                    )
                ),
                name="farm_birdmovement_reference_rule",
            ),
            # Nothing can be posted twice.
            models.UniqueConstraint(
                fields=["type", "reference_id"],
                condition=models.Q(reference_id__isnull=False),
                name="farm_birdmovement_posted_once",
            ),
        ]

    def __str__(self):
        return f"{self.type} {self.quantity} (batch {self.batch_id})"


class MortalityRecord(RequestKeyModel, VoidMarkerModel):
    """Birds that died. Written by record_mortality(), voided by void_mortality()."""

    CauseCategory = CauseCategory

    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name="mortalities")
    quantity = models.PositiveIntegerField()
    date = models.DateField()
    cause = models.TextField(null=True, blank=True, max_length=REASON_MAX_LENGTH)
    cause_category = models.CharField(
        max_length=7, choices=CauseCategory.choices, default=CauseCategory.UNKNOWN
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta(VoidMarkerModel.Meta):
        permissions = [
            ("record_mortality", "Can record bird deaths"),
            ("void_mortality", "Can void a mortality recorded by mistake"),
        ]
        constraints = VoidMarkerModel.Meta.constraints + [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=MAX_QTY),
                name="farm_mortalityrecord_quantity_range",
            ),
        ]

    def __str__(self):
        return f"{self.quantity} died (batch {self.batch_id}, {self.date})"


class QuarantineEvent(RequestKeyModel, LedgerModel):
    """
    The quarantine ledger. Each START is one incident. Birds leave it by a
    RELEASE, a DIED or a VOID event that points back at the START, and a
    DIED_REVERSAL puts the birds of a voided death back into it (§5.1).
    Rows are written only by farm.services.
    """

    Type = QuarantineEventType

    batch = models.ForeignKey(
        Batch, on_delete=models.PROTECT, related_name="quarantine_events"
    )
    type = models.CharField(max_length=13, choices=Type.choices)
    quantity = models.PositiveIntegerField()
    # Empty for START. For every other type, the START it belongs to.
    origin = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="outcomes",
    )
    date = models.DateField()
    reason = models.TextField(blank=True)
    # START from a return and its VOID: the SaleReturnItem. DIED and
    # DIED_REVERSAL: the MortalityRecord.
    reference_id = models.PositiveIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        permissions = [
            ("quarantine_stock", "Can start a quarantine"),
            ("release_quarantine", "Can release birds from quarantine"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1, quantity__lte=MAX_QTY),
                name="farm_quarantineevent_quantity_range",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(type="START", origin__isnull=True)
                    | (~models.Q(type="START") & models.Q(origin__isnull=False))
                ),
                name="farm_quarantineevent_origin_rule",
            ),
            # DIED, DIED_REVERSAL and VOID always say which record they belong
            # to. RELEASE never does.
            models.CheckConstraint(
                condition=(
                    models.Q(type="START")
                    | (models.Q(type="RELEASE", reference_id__isnull=True))
                    | (
                        models.Q(type__in=["DIED", "DIED_REVERSAL", "VOID"])
                        & models.Q(reference_id__isnull=False)
                    )
                ),
                name="farm_quarantineevent_reference_rule",
            ),
            models.UniqueConstraint(
                fields=["origin"],
                condition=models.Q(type="VOID"),
                name="farm_quarantineevent_one_void_per_start",
            ),
            models.UniqueConstraint(
                fields=["reference_id"],
                condition=models.Q(type="DIED"),
                name="farm_quarantineevent_one_died_per_mortality",
            ),
            models.UniqueConstraint(
                fields=["reference_id"],
                condition=models.Q(type="DIED_REVERSAL"),
                name="farm_quarantineevent_one_died_reversal_per_mortality",
            ),
        ]

    def __str__(self):
        return f"{self.type} {self.quantity} (batch {self.batch_id})"
