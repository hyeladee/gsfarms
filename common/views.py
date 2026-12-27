"""
Base classes for the demo screens (architecture doc §1.1, §1.2, §1.3.1).

A view is a thin adapter: read the form, call ONE service, show the result or
the refusal. It never decides anything about the business.

* Who may *look* at a page is checked here, with Django's own permission check
  (`permission_required`, §3.4.6). A signed-in user without it gets the 403 page.
* Who may *act* is checked again by the service (§2.3).
* A refusal from a service is shown, never swallowed: `ValidationFailed` under
  its field, `Conflict` as a banner, `NotFound` as the 404 page. A missing
  permission is Django's PermissionDenied and shows the 403 page.
"""

from django.contrib import messages
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.http import Http404, HttpResponseRedirect
from django.views import View
from django.views.generic import FormView

from common.errors import Conflict, NotFound, ValidationFailed
from common.forms import add_service_error


class ScreenMixin(PermissionRequiredMixin):
    """
    Set `permission_required`. A signed-in user who lacks it gets the 403 page.
    A `NotFound` raised anywhere in the screen (a selector, a service) becomes
    the 404 page, so a screen never has to catch it for a missing record.
    """

    raise_exception = True

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        except NotFound as error:
            raise Http404(error.message) from error


class ServiceFormView(ScreenMixin, FormView):
    """
    A page with a form that calls one service.

    Subclasses set `permission_required`, `form_class`, `title`, and define
    `call_service(form)` (call the service with `form.cleaned_data` and
    `self.request.user`, return what it returns) and `get_success_url()`.
    """

    template_name = "form.html"
    title = ""
    submit_label = "Save"
    success_message = "Saved."

    def call_service(self, form):
        raise NotImplementedError

    def get_success_message(self, result) -> str:
        return self.success_message

    def get_cancel_url(self) -> str | None:
        """Where the Cancel link goes. None means no link."""
        return None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            title=self.title,
            submit_label=self.submit_label,
            cancel_url=self.get_cancel_url(),
        )
        return context

    def form_valid(self, form):
        try:
            self.result = self.call_service(form)
        except ValidationFailed as error:
            add_service_error(form, error)
            return self.form_invalid(form)
        except Conflict as error:
            form.add_error(None, error.message)
            return self.form_invalid(form)
        except NotFound as error:
            raise Http404(error.message) from error
        messages.success(self.request, self.get_success_message(self.result))
        return HttpResponseRedirect(self.get_success_url())


class ServiceActionView(ScreenMixin, View):
    """
    A button that posts straight to one service (confirm, cancel, void).
    Only POST is allowed. The result, good or bad, comes back as a message on
    the page the person came from.
    """

    http_method_names = ["post"]
    form_class = None  # optional: a form for the typed reason
    success_message = "Done."

    def call_service(self, form):
        raise NotImplementedError

    def get_success_url(self) -> str:
        raise NotImplementedError

    def get_failure_url(self) -> str:
        return self.get_success_url()

    def post(self, request, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        form = self.form_class(request.POST) if self.form_class else None
        if form is not None and not form.is_valid():
            for errors in form.errors.values():
                for text in errors:
                    messages.error(request, text)
            return HttpResponseRedirect(self.get_failure_url())
        try:
            self.call_service(form)
        except (ValidationFailed, Conflict) as error:
            messages.error(request, error.message)
            return HttpResponseRedirect(self.get_failure_url())
        except NotFound as error:
            raise Http404(error.message) from error
        messages.success(request, self.success_message)
        return HttpResponseRedirect(self.get_success_url())
