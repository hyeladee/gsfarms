"""
Customer screens (architecture doc §1.2.2). Each view calls its own app's
selectors to read and one service to write, and decides nothing itself.
"""

from django.urls import reverse
from django.views.generic import TemplateView

from common.views import ScreenMixin, ServiceFormView
from crm import selectors
from crm.forms import CustomerForm
from crm.services import create_customer, update_customer
from crm.shapes import CustomerChanges, CustomerData


def _number(value, default: int = 1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _blank_to_none(value: str) -> str | None:
    return value.strip() or None


class CustomerListView(ScreenMixin, TemplateView):
    permission_required = "crm.view_customer"
    template_name = "crm/customer_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        search = self.request.GET.get("q", "").strip()
        page = selectors.customer_list(search, _number(self.request.GET.get("page")))
        figures = selectors.customer_figures_many(row.id for row in page.items)
        context.update(
            page=page,
            search=search,
            rows=[(row, figures[row.id]) for row in page.items],
            can_add=self.request.user.has_perm("crm.add_customer"),
        )
        return context


class CustomerDetailView(ScreenMixin, TemplateView):
    permission_required = "crm.view_customer"
    template_name = "crm/customer_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pk = self.kwargs["pk"]
        context.update(
            customer=selectors.get_customer(pk),
            figures=selectors.customer_figures(pk),
            can_edit=self.request.user.has_perm("crm.change_customer"),
        )
        return context


class CustomerCreateView(ServiceFormView):
    permission_required = "crm.add_customer"
    form_class = CustomerForm
    title = "New customer"
    submit_label = "Save customer"
    success_message = "Customer saved."

    def call_service(self, form):
        data = form.cleaned_data
        return create_customer(
            CustomerData(
                name=data["name"],
                phone=_blank_to_none(data["phone"]),
                email=_blank_to_none(data["email"]),
                address=data["address"],
                notes=data["notes"],
            ),
            self.request.user,
        )

    def get_success_url(self):
        return reverse("crm:customer_detail", args=[self.result.pk])

    def get_cancel_url(self):
        return reverse("crm:customer_list")


class CustomerEditView(ServiceFormView):
    permission_required = "crm.change_customer"
    form_class = CustomerForm
    title = "Edit customer"
    submit_label = "Save changes"
    success_message = "Customer updated."

    def get_initial(self):
        customer = selectors.get_customer(self.kwargs["pk"])
        return {
            "name": customer.name,
            "phone": customer.phone or "",
            "email": customer.email or "",
            "address": customer.address,
            "notes": customer.notes,
        }

    def call_service(self, form):
        data = form.cleaned_data
        changes: CustomerChanges = {
            "name": data["name"],
            "phone": _blank_to_none(data["phone"]),
            "email": _blank_to_none(data["email"]),
            "address": data["address"],
            "notes": data["notes"],
        }
        return update_customer(self.kwargs["pk"], changes, self.request.user)

    def get_success_url(self):
        return reverse("crm:customer_detail", args=[self.kwargs["pk"]])

    def get_cancel_url(self):
        return self.get_success_url()
