from django.views.generic import CreateView
from django.contrib.auth import login
from django.contrib.sites.shortcuts import get_current_site
from django.template.loader import render_to_string
from django.core.mail import EmailMultiAlternatives
from django.conf import settings


class BaseSignUpView(CreateView):
    auto_login_user = True

    subject_template_name = None
    email_template_name = None
    html_email_template_name = None

    def form_valid(self, form):
        response = super().form_valid(form)
        user = self.object

        if self.subject_template_name and self.email_template_name and user.email:
            current_site = get_current_site(self.request)
            context = {"user": user, "site_name": "GS Farms", "domain": current_site.domain, "protocol": "https" if self.request.is_secure() else "http"}

            subject_text = render_to_string(self.subject_template_name, context).strip()
            plain_message = render_to_string(self.email_template_name, context)

            email = EmailMultiAlternatives(
                subject=subject_text,
                body=plain_message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[user.email],
            )

            if self.html_email_template_name:
                try:
                    html_message = render_to_string(self.html_email_template_name, context)
                    email.attach_alternative(html_message, "text/html")
                except Exception:
                    pass

            email.send(fail_silently=True)

        if self.auto_login_user:
            login(self.request, user, backend="django.contrib.auth.backends.ModelBackend")

        return response
