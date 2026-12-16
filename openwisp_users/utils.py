import random
from time import sleep

from django.conf import settings
from django.core.exceptions import PermissionDenied

if "reversion" in settings.INSTALLED_APPS:  # pragma: no cover
    from reversion.admin import VersionAdmin as BaseModelAdmin
else:
    from django.contrib.admin import ModelAdmin as BaseModelAdmin


class BaseAdmin(BaseModelAdmin):
    history_latest_first = True
    if "reversion" in settings.INSTALLED_APPS:  # pragma: no cover
        recover_list_template = "openwisp_users/reversion/recover_list.html"
        recover_form_template = "openwisp_users/reversion/recover_form.html"

    def _is_multitenant(self):
        from .multitenancy import MultitenantAdminMixin

        return isinstance(self, MultitenantAdminMixin)

    def _wrap_actor(self, request, func, *args, **kwargs):
        from .revisions import track_deletion_actor

        with track_deletion_actor(request.user):
            return func(*args, **kwargs)

    def add_view(self, request, form_url="", extra_context=None):
        return self._wrap_actor(
            request, super().add_view, request, form_url, extra_context
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return self._wrap_actor(
            request, super().change_view, request, object_id, form_url, extra_context
        )

    def changelist_view(self, request, extra_context=None):
        return self._wrap_actor(
            request, super().changelist_view, request, extra_context
        )

    def delete_view(self, request, object_id, extra_context=None):
        return self._wrap_actor(
            request, super().delete_view, request, object_id, extra_context
        )

    def recoverlist_view(self, request, extra_context=None):
        if self._is_multitenant():
            return super().recoverlist_view(request, extra_context)
        if not request.user.is_superuser:
            raise PermissionDenied
        if "reversion" in settings.INSTALLED_APPS:
            from .revisions import render_recoverlist_view

            return render_recoverlist_view(
                self, request, extra_context=extra_context, filter_for_user=False
            )
        return super().recoverlist_view(request, extra_context)

    def recover_view(self, request, version_id, extra_context=None):
        if self._is_multitenant():
            return self._wrap_actor(
                request, super().recover_view, request, version_id, extra_context
            )
        if not request.user.is_superuser:
            raise PermissionDenied
        if "reversion" in settings.INSTALLED_APPS:
            from .revisions import prepare_recover_context

            extra_context = prepare_recover_context(
                self,
                request,
                version_id,
                extra_context=extra_context,
                enforce_ownership=False,
            )
        return self._wrap_actor(
            request, super().recover_view, request, version_id, extra_context
        )

    def revision_view(self, request, object_id, version_id, extra_context=None):
        if not request.user.is_superuser and not self._is_multitenant():
            raise PermissionDenied
        return self._wrap_actor(
            request,
            super().revision_view,
            request,
            object_id,
            version_id,
            extra_context,
        )

    def history_view(self, request, object_id, extra_context=None):
        if not request.user.is_superuser and not self._is_multitenant():
            raise PermissionDenied
        return super().history_view(request, object_id, extra_context)


def user_not_allowed_to_change_owner(user, obj):
    return (
        obj
        and not user.is_superuser
        and user.pk != obj.pk
        and obj.is_owner_of_any_organization
    )


def usermodel_add_form(model, additional_fields):
    """
    Read:
    https://github.com/openwisp/openwisp-users/blob/master/README.rst#usermodel_add_form
    """

    for field in additional_fields:
        modelMeta = model.add_form.Meta
        # Add form fieldsets
        add_fieldsets = modelMeta.fieldsets[0][1]["fields"][:]
        modelMeta.fieldsets[0][1]["fields"] = (
            add_fieldsets[: field[0]] + [field[1]] + add_fieldsets[field[0] :]
        )
        # Add form fieldsets_superuser
        add_fieldsets_superuser = modelMeta.fieldsets_superuser[0][1]["fields"][:]
        modelMeta.fieldsets_superuser[0][1]["fields"] = (
            add_fieldsets_superuser[: field[0]]
            + [field[1]]
            + add_fieldsets_superuser[field[0] :]
        )


def usermodel_change_form(model, additional_fields):
    """
    Read:
    https://github.com/openwisp/openwisp-users/blob/master/README.rst#usermodel_change_form
    """

    # Change form fieldsets
    for field in additional_fields:
        for fieldset in model.fieldsets:
            fieldsets = list(fieldset[1].get("fields", ()))
            if "first_name" not in fieldsets:
                continue
            fieldset[1]["fields"] = (
                fieldsets[: field[0]] + [field[1]] + fieldsets[field[0] :]
            )
            break


def usermodel_list_and_search(model, additional_fields):
    """
    Read:
    https://github.com/openwisp/openwisp-users/blob/master/README.rst#usermodel_list_and_search
    """

    # Change form fieldsets
    for field in additional_fields:
        displays = model.list_display[:]
        model.list_display = displays[: field[0]] + [field[1]] + displays[field[0] :]
        model.search_fields += (field[1],)


def throttle_email_batch(email_count):
    """
    Throttle email batch processing by sleeping every 10th email.

    Args:
        email_count: Current count of emails sent in the batch
    """
    if email_count and email_count % 10 == 0:
        sleep(random.randint(1, 2))
