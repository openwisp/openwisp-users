from django.conf import settings
from django.contrib.admin.utils import quote, unquote
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from swapper import load_model

from openwisp_utils.admin_theme.filters import AutocompleteFilter

from .widgets import SHARED_SYSTEMWIDE_LABEL, OrganizationAutocompleteSelect

User = get_user_model()
OrganizationUser = load_model("openwisp_users", "OrganizationUser")


class MultitenantAdminMixin(object):
    """
    Mixin that makes a ModelAdmin class multitenant:
    users will see only the objects related to the organizations
    they are associated with.
    """

    multitenant_shared_relations = None
    multitenant_parent = None
    recover_list_template = "openwisp_users/reversion/recover_list.html"
    recover_form_template = "openwisp_users/reversion/recover_form.html"

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "reversion" not in settings.INSTALLED_APPS:
            return
        from django.contrib import admin
        from reversion.admin import VersionAdmin

        from .revisions import wrap_multitenant_admin_method
        from .utils import BaseAdmin

        if VersionAdmin not in cls.__mro__:
            return
        if cls.__mro__.index(VersionAdmin) < cls.__mro__.index(MultitenantAdminMixin):
            # Bind or wrap MultitenantAdminMixin methods when VersionAdmin precedes
            # it in the MRO so downstream ModelAdmins stay protected without
            # requiring a base-order change.
            for name in (
                "recoverlist_view",
                "recover_view",
                "revision_view",
                "history_view",
                "_reversion_order_version_queryset",
                "add_view",
                "change_view",
                "changelist_view",
            ):
                current = getattr(cls, name, None)
                if current in (
                    getattr(VersionAdmin, name, None),
                    getattr(BaseAdmin, name, None),
                ):
                    setattr(cls, name, getattr(MultitenantAdminMixin, name))
                elif (
                    current is not None
                    and current is not getattr(MultitenantAdminMixin, name, None)
                    and not getattr(current, "_multitenant_wrapped", False)
                ):
                    setattr(cls, name, wrap_multitenant_admin_method(name, current))
            for name in ("delete_view", "delete_model", "delete_queryset"):
                current = getattr(cls, name, None)
                if current in (
                    getattr(admin.ModelAdmin, name, None),
                    getattr(BaseAdmin, name, None),
                ):
                    setattr(cls, name, getattr(MultitenantAdminMixin, name))
                elif (
                    current is not None
                    and current is not getattr(MultitenantAdminMixin, name, None)
                    and not getattr(current, "_multitenant_wrapped", False)
                ):
                    setattr(cls, name, wrap_multitenant_admin_method(name, current))
            if getattr(cls, "recover_list_template", None) is None:
                cls.recover_list_template = MultitenantAdminMixin.recover_list_template
            if getattr(cls, "recover_form_template", None) is None:
                cls.recover_form_template = MultitenantAdminMixin.recover_form_template

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        parent = self.multitenant_parent
        shared_relations = self.multitenant_shared_relations or []
        # copy to avoid modifying class attribute
        shared_relations = list(shared_relations)
        # add multitenant_parent to multitenant_shared_relations if necessary
        if parent and parent not in shared_relations:
            shared_relations.append(parent)
        self.multitenant_shared_relations = shared_relations

    def get_repr(self, obj):
        return str(obj)

    get_repr.short_description = _("name")

    def get_queryset(self, request):
        """
        If current user is not superuser, show only the
        objects associated to organizations he/she is associated with
        """
        qs = super().get_queryset(request)
        user = request.user
        if self.model == User:
            return self.multitenant_behaviour_for_user_admin(request)
        if user.is_superuser:
            return qs
        if hasattr(self.model, "organization"):
            return qs.filter(organization__in=user.organizations_managed)
        if self.model.__name__ == "Organization":
            return qs.filter(pk__in=user.organizations_managed)
        elif not self.multitenant_parent:
            return qs
        else:
            qsarg = "{0}__organization__in".format(self.multitenant_parent)
            return qs.filter(**{qsarg: user.organizations_managed})

    def _edit_form(self, request, form):
        """
        Modifies the form querysets as follows;
        if current user is not superuser:
            * show only relevant organizations
            * show only relations associated to relevant organizations
              or shared relations
            * do not allow organization field to be empty (shared org)
        else show everything
        """
        fields = form.base_fields
        user = request.user
        org_field = fields.get("organization")
        if user.is_superuser and org_field and not org_field.required:
            org_field.empty_label = SHARED_SYSTEMWIDE_LABEL
        elif not user.is_superuser:
            orgs_pk = user.organizations_managed
            # organizations relation;
            # may be readonly and not present in field list
            if org_field:
                org_field.queryset = org_field.queryset.filter(pk__in=orgs_pk)
                org_field.empty_label = None
                org_field.required = True
            # other relations
            q = Q(organization__in=orgs_pk) | Q(organization=None)
            for field_name in self.multitenant_shared_relations:
                # each relation may be readonly
                # and not present in field list
                if field_name not in fields:
                    continue
                field = fields[field_name]
                field.queryset = field.queryset.filter(q)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        self._edit_form(request, form)
        return form

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj=None, **kwargs)
        self._edit_form(request, formset.form)
        return formset

    def multitenant_behaviour_for_user_admin(self, request):
        """
        if operator is logged in - show only users
        from same organization and hide superusers
        if superuser is logged in - show all users
        """
        user = request.user
        qs = super().get_queryset(request)
        if user.is_superuser:
            return qs
        # Instead of querying the User model using the many-to-many relation
        # openwisp_users__organizationuser__organization, a separate query is
        # made to fetch users of organizations managed by the logged-in user.
        # This approach avoids duplicate objects for users that are admin of
        # multiple organizations managed by the logged-in user.
        # See https://github.com/openwisp/openwisp-users/issues/324.
        # We cannot use .distinct() on the User query directly, because
        # it causes issues when performing delete action from the admin.
        user_ids = (
            OrganizationUser.objects.filter(
                organization_id__in=user.organizations_managed
            )
            .values_list("user_id")
            .distinct()
        )
        # hide superusers from organization operators
        # so they can't edit nor delete them
        return qs.filter(id__in=user_ids, is_superuser=False)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "organization":
            kwargs["widget"] = OrganizationAutocompleteSelect(
                db_field, self.admin_site, using=kwargs.get("using")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def _call_next_admin_method(self, name, *args, **kwargs):
        from django.contrib.admin.options import BaseModelAdmin

        mro = type(self).__mro__
        if BaseModelAdmin in mro and mro.index(BaseModelAdmin) < mro.index(
            MultitenantAdminMixin
        ):
            for cls in mro:
                if not issubclass(cls, MultitenantAdminMixin) and name in cls.__dict__:
                    return cls.__dict__[name].__get__(self, type(self))(*args, **kwargs)
        return getattr(super(MultitenantAdminMixin, self), name)(*args, **kwargs)

    def _wrap_deletion_actor(self, request, name, *args, **kwargs):
        from .revisions import track_deletion_actor

        with track_deletion_actor(request.user):
            return self._call_next_admin_method(name, *args, **kwargs)

    def add_view(self, request, form_url="", extra_context=None):
        return self._wrap_deletion_actor(
            request, "add_view", request, form_url, extra_context
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return self._wrap_deletion_actor(
            request, "change_view", request, object_id, form_url, extra_context
        )

    def changelist_view(self, request, extra_context=None):
        return self._wrap_deletion_actor(
            request, "changelist_view", request, extra_context
        )

    def delete_view(self, request, object_id, extra_context=None):
        return self._wrap_deletion_actor(
            request, "delete_view", request, object_id, extra_context
        )

    def delete_model(self, request, obj):
        return self._wrap_deletion_actor(request, "delete_model", request, obj)

    def delete_queryset(self, request, queryset):
        return self._wrap_deletion_actor(request, "delete_queryset", request, queryset)

    def recoverlist_view(self, request, extra_context=None):
        if "reversion" not in settings.INSTALLED_APPS:
            return self._call_next_admin_method(
                "recoverlist_view", request, extra_context
            )
        from .revisions import render_recoverlist_view

        return render_recoverlist_view(
            self,
            request,
            extra_context=extra_context,
            filter_for_user=not request.user.is_superuser,
        )

    def recover_view(self, request, version_id, extra_context=None):
        if "reversion" in settings.INSTALLED_APPS:
            from .revisions import prepare_recover_context

            extra_context = prepare_recover_context(
                self,
                request,
                version_id,
                extra_context=extra_context,
                enforce_ownership=True,
            )
        return self._wrap_deletion_actor(
            request, "recover_view", request, version_id, extra_context
        )

    def revision_view(self, request, object_id, version_id, extra_context=None):
        if "reversion" in settings.INSTALLED_APPS:
            from .revisions import verify_revision_access

            verify_revision_access(self, request, object_id, version_id)
        return self._wrap_deletion_actor(
            request, "revision_view", request, object_id, version_id, extra_context
        )

    def history_view(self, request, object_id, extra_context=None):
        if request.user.is_superuser or "reversion" not in settings.INSTALLED_APPS:
            return self._call_next_admin_method(
                "history_view", request, object_id, extra_context
            )
        from django.contrib import admin
        from reversion.models import Version
        from reversion.revisions import _get_options

        from .revisions import filter_versions_for_user

        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        obj = self.get_object(request, unquote(object_id))
        if obj is None:
            return admin.ModelAdmin.history_view(
                self, request, object_id, extra_context
            )
        if not self.has_view_or_change_permission(request, obj):
            raise PermissionDenied
        version_opts = _get_options(self.model)
        if version_opts.object_id_field == self.model._meta.pk.attname:
            reversion_object_id = unquote(object_id)
        else:
            reversion_object_id = str(getattr(obj, version_opts.object_id_field))
        opts = self.model._meta
        versions_qs = self._reversion_order_version_queryset(
            request,
            filter_versions_for_user(
                request,
                self,
                Version.objects.get_for_object_reference(
                    self.model, reversion_object_id
                ).select_related("revision", "revision__user"),
            ),
        )
        rev_url_name = (
            f"{self.admin_site.name}:{opts.app_label}_{opts.model_name}_revision"
        )
        action_list = [
            {
                "revision": version.revision,
                "url": reverse(
                    rev_url_name,
                    args=(quote(version.object_id), version.id),
                ),
            }
            for version in versions_qs
        ]
        context = {"action_list": action_list}
        context.update(extra_context or {})
        return admin.ModelAdmin.history_view(self, request, object_id, context)

    def _reversion_order_version_queryset(self, request, queryset):
        if not request.user.is_superuser and "reversion" in settings.INSTALLED_APPS:
            if not getattr(queryset, "_openwisp_filtered", False):
                from .revisions import filter_versions_for_user

                queryset = filter_versions_for_user(request, self, queryset)
        return self._call_next_admin_method(
            "_reversion_order_version_queryset", request, queryset
        )


class MultitenantOrgFilter(AutocompleteFilter):
    """
    Admin filter that shows only organizations the current
    user is associated with in its available choices
    """

    field_name = "organization"
    parameter_name = "organization"
    org_lookup = "id__in"
    title = _("organization")
    widget_attrs = AutocompleteFilter.widget_attrs.copy()
    widget_attrs.update({"data-empty-label": SHARED_SYSTEMWIDE_LABEL})


class MultitenantRelatedOrgFilter(MultitenantOrgFilter):
    """
    Admin filter that shows only objects which have a relation with
    one of the organizations the current user is associated with
    """

    org_lookup = "organization__in"
