from allauth import app_settings as allauth_app_settings
from allauth.account.forms import ChangePasswordForm as BaseChangePasswordForm
from allauth.account.views import PasswordChangeView as BasePasswordChangeView
from allauth.account.views import sensitive_post_parameters_m
from django import forms
from django.contrib import messages
from django.contrib.auth import REDIRECT_FIELD_NAME, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic.base import TemplateView

from ..auth import is_password_based_login, record_password_based_login


def _can_remove_password(request):
    user = request.user
    if (
        not user.is_authenticated
        or not user.has_usable_password()
        or not user.has_password_expired()
        or not is_password_based_login(request)
        or not allauth_app_settings.SOCIALACCOUNT_ENABLED
    ):
        return False
    # Deferred because allauth.socialaccount may not be in INSTALLED_APPS.
    from allauth.socialaccount.models import SocialAccount

    return SocialAccount.objects.filter(user=user).exists()


def _get_safe_redirect_url(request):
    next_url = request.POST.get(REDIRECT_FIELD_NAME)
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return None


class ChangePasswordForm(BaseChangePasswordForm):
    next = forms.CharField(widget=forms.HiddenInput, required=False)


class PasswordChangeView(BasePasswordChangeView):
    form_class = ChangePasswordForm
    template_name = "account/password_change.html"
    success_url = reverse_lazy("account_change_password_success")

    def get_success_url(self):
        return _get_safe_redirect_url(self.request) or super().get_success_url()

    def get_initial(self):
        data = super().get_initial()
        data["next"] = self.request.GET.get(REDIRECT_FIELD_NAME)
        return data

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_remove_password"] = _can_remove_password(self.request)
        context["next_url"] = (
            self.request.POST.get(REDIRECT_FIELD_NAME)
            or self.request.GET.get(REDIRECT_FIELD_NAME)
            or ""
        )
        return context

    @sensitive_post_parameters_m
    def dispatch(self, request, *args, **kwargs):
        if not self.request.user.has_usable_password():
            return render(self.request, "account/password_not_required.html")
        return super().dispatch(request, *args, **kwargs)


class PasswordRemoveView(View):
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        if not _can_remove_password(request):
            raise PermissionDenied
        request.user.remove_password()
        update_session_auth_hash(request, request.user)
        record_password_based_login(request, False)
        next_url = _get_safe_redirect_url(request)
        if next_url:
            messages.success(
                request,
                _(
                    "Your password has been removed. "
                    "Please use your social account to sign in."
                ),
            )
            return redirect(next_url)
        return redirect("account_remove_password_success")


password_change = login_required(PasswordChangeView.as_view())
password_change_success = login_required(
    TemplateView.as_view(template_name="account/password_change_success.html")
)
password_remove = login_required(PasswordRemoveView.as_view())
password_remove_success = login_required(
    TemplateView.as_view(template_name="account/password_remove_success.html")
)
