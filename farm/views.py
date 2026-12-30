"""
Farm screens (architecture doc §1.2.2): products and batches. Each view calls
its own app's selectors to read and one service to write, and decides nothing.
"""

from django.urls import reverse
from django.views.generic import TemplateView

from common.views import ScreenMixin, ServiceActionView, ServiceFormView
from farm import selectors
from farm.forms import (
    AdjustForm,
    BatchEditForm,
    BatchForm,
    BatchStatusForm,
    MortalityForm,
    PlaceBirdsForm,
    ProductEditForm,
    ProductForm,
    QuarantineForm,
    ReleaseForm,
    VoidForm,
)
from farm.services import (
    adjust_stock,
    change_batch_status,
    create_batch,
    create_product,
    place_birds,
    quarantine_stock,
    record_mortality,
    release_quarantine,
    update_batch,
    update_product,
    void_mortality,
    void_placement,
)
from farm.shapes import BATCH_STATUS_CHOICES, BatchChanges, ProductChanges, ProductChoice


def _number(value, default: int | None = 1) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _blank_to_none(value: str) -> str | None:
    return value.strip() or None


class ProductListView(ScreenMixin, TemplateView):
    permission_required = "farm.view_product"
    template_name = "farm/product_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        search = self.request.GET.get("q", "").strip()
        show = self.request.GET.get("show", "active")
        active = {"active": True, "inactive": False}.get(show)
        if show not in ("active", "inactive", "all"):
            show = "active"
        page = selectors.product_list(search, active, _number(self.request.GET.get("page")))
        context.update(
            page=page,
            search=search,
            show=show,
            can_add=self.request.user.has_perm("farm.add_product"),
            can_edit=self.request.user.has_perm("farm.change_product"),
        )
        return context


class ProductCreateView(ServiceFormView):
    permission_required = "farm.add_product"
    form_class = ProductForm
    title = "New product"
    submit_label = "Save product"
    success_message = "Product saved."

    def call_service(self, form):
        data = form.cleaned_data
        return create_product(data["name"], self.request.user, _blank_to_none(data["sku"]))

    def get_success_url(self):
        return reverse("farm:product_list")

    def get_cancel_url(self):
        return reverse("farm:product_list")


class ProductEditView(ServiceFormView):
    permission_required = "farm.change_product"
    form_class = ProductEditForm
    title = "Edit product"
    submit_label = "Save changes"
    success_message = "Product updated."

    def get_initial(self):
        product = selectors.product_detail(self.kwargs["pk"])
        return {"name": product.name, "sku": product.sku or "", "is_active": product.is_active}

    def call_service(self, form):
        data = form.cleaned_data
        changes: ProductChanges = {
            "name": data["name"],
            "sku": _blank_to_none(data["sku"]),
            "is_active": data["is_active"],
        }
        return update_product(self.kwargs["pk"], changes, self.request.user)

    def get_success_url(self):
        return reverse("farm:product_list")

    def get_cancel_url(self):
        return reverse("farm:product_list")


class BatchListView(ScreenMixin, TemplateView):
    permission_required = "farm.view_batch"
    template_name = "farm/batch_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        get = self.request.GET
        search = get.get("q", "").strip()
        status = get.get("status", "")
        if status not in dict(BATCH_STATUS_CHOICES):
            status = ""
        page = selectors.batch_list(search, status, None, _number(get.get("page")))
        figures = selectors.batch_figures(row.id for row in page.items)
        context.update(
            page=page,
            search=search,
            status=status,
            statuses=BATCH_STATUS_CHOICES,
            rows=[(row, figures[row.id]) for row in page.items],
            can_add=self.request.user.has_perm("farm.add_batch"),
        )
        return context


class BatchDetailView(ScreenMixin, TemplateView):
    permission_required = "farm.view_batch"
    template_name = "farm/batch_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs["pk"]
        user = self.request.user
        get = self.request.GET
        batch = selectors.batch_detail(pk)
        context.update(
            batch=batch,
            figures=selectors.batch_figures([pk])[pk],
            can_change=user.has_perm("farm.change_batch"),
            can_place=user.has_perm("farm.place_birds"),
            can_void_placement=user.has_perm("farm.void_placement"),
            can_adjust=user.has_perm("farm.adjust_stock"),
            can_record_mortality=user.has_perm("farm.record_mortality"),
            can_void_mortality=user.has_perm("farm.void_mortality"),
            can_quarantine=user.has_perm("farm.quarantine_stock"),
            can_release=user.has_perm("farm.release_quarantine"),
        )
        if user.has_perm("farm.view_birdmovement"):
            context["movements"] = selectors.batch_movements(pk, _number(get.get("movements")))
        if user.has_perm("farm.view_quarantineevent"):
            context["incidents"] = selectors.quarantine_incidents(
                pk, page=_number(get.get("incidents"))
            )
        if user.has_perm("farm.view_mortalityrecord"):
            context["mortality"] = selectors.batch_mortality(pk, _number(get.get("mortality")))
        return context


class BatchCreateView(ServiceFormView):
    permission_required = "farm.add_batch"
    form_class = BatchForm
    title = "New batch"
    submit_label = "Save batch"
    success_message = "Batch saved."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["product_choices"] = selectors.product_choices()
        return kwargs

    def call_service(self, form):
        data = form.cleaned_data
        return create_batch(
            data["product"],
            data["code"],
            data["initial_qty"],
            data["start_date"],
            self.request.user,
            notes=_blank_to_none(data["notes"]),
            status=data["status"],
            expected_quantity=data["expected_quantity"],
        )

    def get_success_url(self):
        return reverse("farm:batch_detail", args=[self.result.pk])

    def get_cancel_url(self):
        return reverse("farm:batch_list")


class _BatchPageFormView(ServiceFormView):
    """A form that belongs to one batch and returns to its page."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["batch"] = selectors.batch_detail(self.kwargs["pk"])  # a missing batch is the 404 page
        return context

    def get_success_url(self):
        return reverse("farm:batch_detail", args=[self.kwargs["pk"]])

    def get_cancel_url(self):
        return self.get_success_url()


class BatchEditView(_BatchPageFormView):
    permission_required = "farm.change_batch"
    form_class = BatchEditForm
    title = "Edit batch"
    submit_label = "Save changes"
    success_message = "Batch updated."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        choices = selectors.product_choices()
        current = selectors.batch_detail(self.kwargs["pk"])
        if current.product_id not in {c.id for c in choices}:
            # The batch's own product may have been switched off since.
            choices = [*choices, ProductChoice(current.product_id, current.product_name)]
        kwargs["product_choices"] = choices
        return kwargs

    def get_initial(self):
        batch = selectors.batch_detail(self.kwargs["pk"])
        return {
            "product": batch.product_id,
            "code": batch.code,
            "start_date": batch.start_date,
            "expected_quantity": batch.expected_quantity,
            "notes": batch.notes,
        }

    def call_service(self, form):
        data = form.cleaned_data
        changes: BatchChanges = {
            "product_id": data["product"],
            "code": data["code"],
            "start_date": data["start_date"],
            "expected_quantity": data["expected_quantity"],
            "notes": _blank_to_none(data["notes"]),
        }
        return update_batch(self.kwargs["pk"], changes, self.request.user)


class PlaceBirdsView(_BatchPageFormView):
    permission_required = "farm.place_birds"
    form_class = PlaceBirdsForm
    title = "Place birds"
    submit_label = "Save placement"
    success_message = "Birds placed."

    def call_service(self, form):
        data = form.cleaned_data
        return place_birds(
            self.kwargs["pk"],
            data["quantity"],
            data["date"],
            self.request.user,
            notes=_blank_to_none(data["notes"]),
            request_key=data["request_key"],
        )


class BatchStatusView(_BatchPageFormView):
    permission_required = "farm.change_batch"
    form_class = BatchStatusForm
    title = "Change batch status"
    submit_label = "Change status"
    success_message = "Batch status changed."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["current"] = selectors.batch_detail(self.kwargs["pk"]).status
        return kwargs

    def call_service(self, form):
        return change_batch_status(
            self.kwargs["pk"], form.cleaned_data["new_status"], self.request.user
        )


class BatchAdjustView(_BatchPageFormView):
    permission_required = "farm.adjust_stock"
    form_class = AdjustForm
    title = "Correct the stock"
    submit_label = "Save correction"
    success_message = "Stock corrected."

    def call_service(self, form):
        data = form.cleaned_data
        return adjust_stock(
            self.kwargs["pk"],
            data["signed_qty"],
            data["reason"],
            self.request.user,
            date=data["date"],
            request_key=data["request_key"],
        )


class MortalityRecordView(_BatchPageFormView):
    permission_required = "farm.record_mortality"
    form_class = MortalityForm
    title = "Record deaths"
    submit_label = "Save deaths"
    success_message = "Deaths recorded."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["open_incidents"] = selectors.open_quarantine_incidents(self.kwargs["pk"])
        return kwargs

    def call_service(self, form):
        data = form.cleaned_data
        return record_mortality(
            self.kwargs["pk"],
            data["quantity"],
            data["date"],
            self.request.user,
            cause=_blank_to_none(data["cause"]),
            cause_category=data["cause_category"],
            from_quarantine_id=data["from_quarantine"],
            request_key=data["request_key"],
        )


class QuarantineStartView(_BatchPageFormView):
    permission_required = "farm.quarantine_stock"
    form_class = QuarantineForm
    title = "Start quarantine"
    submit_label = "Start quarantine"
    success_message = "Quarantine started."

    def call_service(self, form):
        data = form.cleaned_data
        return quarantine_stock(
            self.kwargs["pk"],
            data["quantity"],
            data["reason"],
            self.request.user,
            date=data["date"],
            request_key=data["request_key"],
        )


class QuarantineReleaseView(ServiceFormView):
    """The id in the address is the START event of the incident."""

    permission_required = "farm.release_quarantine"
    form_class = ReleaseForm
    title = "Release birds from quarantine"
    submit_label = "Release"
    success_message = "Birds released."

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["incident"] = selectors.get_quarantine_incident(self.kwargs["pk"])
        return kwargs

    def call_service(self, form):
        data = form.cleaned_data
        return release_quarantine(
            self.kwargs["pk"],
            data["quantity"],
            self.request.user,
            date=data["date"],
            request_key=data["request_key"],
        )

    def get_success_url(self):
        return reverse(
            "farm:batch_detail", args=[selectors.get_quarantine_incident(self.kwargs["pk"]).batch_id]
        )

    def get_cancel_url(self):
        return self.get_success_url()


class MortalityVoidView(ServiceActionView):
    permission_required = "farm.void_mortality"
    form_class = VoidForm
    success_message = "Deaths voided."

    def call_service(self, form):
        return void_mortality(self.kwargs["pk"], form.cleaned_data["reason"], self.request.user)

    def get_success_url(self):
        return reverse("farm:batch_detail", args=[selectors.get_mortality(self.kwargs["pk"]).batch_id])


class PlacementVoidView(ServiceActionView):
    permission_required = "farm.void_placement"
    form_class = VoidForm
    success_message = "Placement voided."

    def call_service(self, form):
        return void_placement(self.kwargs["pk"], form.cleaned_data["reason"], self.request.user)

    def get_success_url(self):
        return reverse("farm:batch_detail", args=[selectors.movement_batch_id(self.kwargs["pk"])])
