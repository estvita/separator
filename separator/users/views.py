from allauth.account.utils import get_next_redirect_url
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.conf import settings
from django.db.models import QuerySet
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.views.generic import DetailView
from django.views.generic import RedirectView
from django.views.decorators.http import require_POST
from django.views.generic import UpdateView

from separator.users import messenger_login
from separator.users.models import User


class UserDetailView(LoginRequiredMixin, DetailView):
    model = User
    slug_field = "id"
    slug_url_kwarg = "id"

    def get_object(self, queryset=None):
        assert self.request.user.is_authenticated
        return self.request.user


user_detail_view = UserDetailView.as_view()


class UserUpdateView(LoginRequiredMixin, SuccessMessageMixin, UpdateView):
    model = User
    fields = ["name", "phone_number"]
    success_message = _("Information successfully updated")

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        field = form.fields["phone_number"]
        if self.object.phone_verified:
            status, css = _("verified"), "text-success"
        else:
            status, css = _("not verified"), "text-danger"
        field.label = format_html('{} <span class="{}">({})</span>', field.label, css, status)
        # The profile template renders this field by hand, with the "Verify" button next to it.
        field.widget.attrs["class"] = "form-control"
        return form

    def form_valid(self, form):
        if "phone_number" in form.changed_data:
            # A new number is not verified until the user confirms it again.
            form.instance.phone_verified = False
        return super().form_valid(form)

    def get_success_url(self) -> str:
        redirect_url = self.request.session.pop("redirect_after_profile_update", None)
        installed_app = self.request.session.pop("installed_app", None)
        if installed_app and not self.request.user.integrator and "separator.home" in settings.INSTALLED_APPS:
            from separator.home.tasks import prepare_lead
            prepare_lead.delay(self.request.user.id, f'App installed: {installed_app}')
        if redirect_url:
            return redirect_url
        assert self.request.user.is_authenticated  # type guard
        return self.request.user.get_absolute_url()

    def get_object(self, queryset: QuerySet | None = None) -> User:
        assert self.request.user.is_authenticated  # type guard
        return self.request.user


user_update_view = UserUpdateView.as_view()


class UserRedirectView(LoginRequiredMixin, RedirectView):
    permanent = False

    def get_redirect_url(self) -> str:
        return reverse("users:detail", kwargs={"pk": self.request.user.pk})


user_redirect_view = UserRedirectView.as_view()


def messenger_login_view(request):
    """Sign in, sign up, link Telegram or verify the phone with a code sent from a messenger.

    GET shows login_<nonce> to send from a messenger; POST takes the 6-digit code the messenger answers with and
    finishes the flow (separator.users.messenger_login). ?channel=telegram|whatsapp shows only that messenger; a code
    another messenger has already answered is replaced with a new one, which the chosen messenger accepts."""
    available = messenger_login.channels(request)
    if not any(available.values()):
        raise Http404
    nonce, data = messenger_login.current(request)
    error = None
    if request.method == "POST":
        if data:
            url, error = messenger_login.submit(request, nonce, data, request.POST.get("otp"))
            if url:
                return redirect(url)
            nonce, data = messenger_login.current(request)
        else:
            error = _("The code has expired: start again.")
    chosen = request.GET.get("channel")
    if request.method == "GET" and data and data["state"] == "code" and available.get(chosen) \
            and chosen != data["channel"]:
        if not messenger_login.may_start(request):
            messages.error(request, _("Too many sign-in attempts. Try again later."))
            return redirect("account_login")
        nonce, data = messenger_login.restart(request, nonce, data)
    if not data:
        if request.user.is_authenticated:
            # Linking and verification start on the profile page.
            if error:
                messages.error(request, error)
                return redirect("users:update")
            return redirect(settings.LOGIN_REDIRECT_URL)
        if not messenger_login.may_start(request):
            messages.error(request, _("Too many sign-in attempts. Try again later."))
            return redirect("account_login")
        nonce, data = messenger_login.start(request, next_url=get_next_redirect_url(request))
    return _messenger_page(request, available, nonce, data, error)


@login_required
@require_POST
def messenger_verify_view(request):
    """Verify the profile phone with the messenger account the code comes from: one code for every messenger of
    the site; ?channel (optional) puts that way first on the code page."""
    available = messenger_login.channels(request)
    channel = request.POST.get("channel")
    if not any(available.values()) or (channel and not available.get(channel)):
        raise Http404
    messenger_login.start(request, user=request.user, purpose="verify")
    url = reverse("messenger-login")
    return redirect(f"{url}?channel={channel}" if channel else url)


def _messenger_page(request, available, nonce, data, error=None):
    # ?channel shows only that messenger; the others stay one link away (same code, same flow).
    context = messenger_login.page(available, nonce, data, request.GET.get("channel"))
    for other in context["others"]:
        query = request.GET.copy()
        query["channel"] = other["channel"]
        other["url"] = f"{request.path}?{query.urlencode()}"
    return render(request, "account/messenger_login.html", {**context, "error": error})
