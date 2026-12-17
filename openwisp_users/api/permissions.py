import logging

from django.utils.translation import gettext_lazy as _
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.permissions import (
    DjangoModelPermissions as BaseDjangoModelPermissions,
)
from swapper import load_model

from ..utils import organization_path_is_valid, user_not_allowed_to_change_owner

Organization = load_model("openwisp_users", "Organization")
logger = logging.getLogger(__name__)


class ObjectOrganizationMixin(object):
    def get_object_organization(self, view, obj):
        organization_field = getattr(view, "organization_field", "organization")
        fields = organization_field.split("__")
        accessed_object = obj
        for field in fields:
            if accessed_object is None:
                if organization_path_is_valid(type(obj), organization_field):
                    return None
                raise AttributeError("Invalid organization path.")
            accessed_object = getattr(accessed_object, field, False)
            if accessed_object is False:
                raise AttributeError(
                    "Organization not found, `organization_field` not implemented "
                    "correctly."
                )
        return accessed_object


class BaseOrganizationPermission(ObjectOrganizationMixin, BasePermission):
    def has_object_permission(self, request, view, obj):
        # Superuser bypasses organization permission checks
        if request.user.is_superuser:
            return True
        organization = self.get_object_organization(view, obj)
        if organization is None:
            # User should be allowed access to shared objects only if
            # they are manager or owner of atleast one organization.
            return (
                len(request.user.organizations_managed) >= 1
                or len(request.user.organizations_owned) >= 1
            )
        if not isinstance(organization, Organization):
            return False
        return self.validate_membership(request.user, organization)

    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated

    def validate_membership(self, user, org):
        raise NotImplementedError(
            "View's permission_classes not implemented correctly. "
            "Please use one of the child classes: IsOrganizationMember, "
            "IsOrganizationManager or IsOrganizationOwner."
        )


class IsOrganizationMember(BaseOrganizationPermission):
    message = _(
        "User is not a member of the organization to which the "
        "requested resource belongs."
    )

    def validate_membership(self, user, org):
        return org and (user.is_superuser or user.is_member(org))


class IsOrganizationManager(BaseOrganizationPermission):
    message = _(
        "User is not a manager of the organization to which the "
        "requested resource belongs."
    )

    def has_permission(self, request, view):
        # User must be manager of atleast one organization.
        return super().has_permission(request, view) and (
            request.user.is_superuser or len(request.user.organizations_managed) > 0
        )

    def validate_membership(self, user, org):
        return org and (user.is_superuser or user.is_manager(org))


class IsOrganizationOwner(BaseOrganizationPermission):
    message = _(
        "User is not a owner of the organization to which the "
        "requested resource belongs."
    )

    def has_permission(self, request, view):
        # User must be owner of atleast one organization.
        return super().has_permission(request, view) and (
            request.user.is_superuser or len(request.user.organizations_owned) > 0
        )

    def validate_membership(self, user, org):
        return org and (user.is_superuser or user.is_owner(org))


class DisabledOrgReadOnly(ObjectOrganizationMixin, BasePermission):
    """
    Keep disabled-organization objects read-only while allowing reads and
    deletion. Views can opt out with ``allow_disabled_organization_writes``.

    DRF does not run object permissions on creation, so create views must
    separately reject disabled organizations.
    """

    message = _(
        "This object belongs to a disabled organization: "
        "it can be viewed or deleted, but not modified."
    )

    def has_object_permission(self, request, view, obj):
        if getattr(view, "allow_disabled_organization_writes", False):
            return True
        if request.method in SAFE_METHODS or request.method == "DELETE":
            return True
        try:
            organization = self.get_object_organization(view, obj)
        except AttributeError:
            # Do not fail open on a bad relation path; unrelated views opt out.
            logger.exception(
                "Invalid organization_field %r on %s",
                getattr(view, "organization_field", "organization"),
                view.__class__.__name__,
            )
            return False
        if (
            organization is None
            and getattr(view, "organization_field", "organization") != "organization"
        ):
            # A missing parent must not bypass the object's direct organization.
            organization = getattr(obj, "organization", None)
        return organization is None or (
            isinstance(organization, Organization) and organization.is_active
        )


class CanChangeUser(BasePermission):
    message = _(
        "You do not have permission to edit or delete this user "
        "because they are owner of an organization."
    )

    def has_object_permission(self, request, view, obj):
        return request.method in SAFE_METHODS or not user_not_allowed_to_change_owner(
            request.user, obj
        )


class CanChangeUserEmail(CanChangeUser):
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS or request.user.is_superuser:
            return True
        return super().has_object_permission(
            request, view, view.get_parent_queryset().first()
        )

    def has_object_permission(self, request, view, obj):
        return super().has_object_permission(request, view, obj.user)


class DjangoModelPermissions(ObjectOrganizationMixin, BaseDjangoModelPermissions):
    perms_map = {
        "GET": ["%(app_label)s.view_%(model_name)s"],
        "OPTIONS": [],
        "HEAD": ["%(app_label)s.view_%(model_name)s"],
        "POST": ["%(app_label)s.add_%(model_name)s"],
        "PUT": ["%(app_label)s.change_%(model_name)s"],
        "PATCH": ["%(app_label)s.change_%(model_name)s"],
        "DELETE": ["%(app_label)s.delete_%(model_name)s"],
    }
    READ_ONLY_METHOD = ["GET", "HEAD"]

    def has_permission(self, request, view):
        # Workaround to ensure DjangoModelPermissions are not applied
        # to the root view when using DefaultRouter.
        if getattr(view, "_ignore_model_permissions", False):
            return True

        user = request.user
        if not user or (not user.is_authenticated and self.authenticated_users_only):
            return False

        queryset = self._queryset(view)
        perms = self.get_required_permissions(request.method, queryset.model)
        change_perm = self.get_required_permissions("PUT", queryset.model)

        if request.method == "GET":
            return user.has_perms(perms) or user.has_perms(change_perm)
        return user.has_perms(perms)

    def has_object_permission(self, request, view, obj):
        """
        Controls access to objects that are shared between organizations.
        Allow access to only READ_ONLY_METHOD for non-superusers.
        """
        if request.user and request.user.is_superuser:
            # Superusers will have access to all methods.
            return True
        try:
            organization = self.get_object_organization(view, obj)
        except AttributeError:
            # The object does not have an organization field. Therefore,
            # these tests are not applicable to it.
            return True
        if organization is None:
            if request.method not in self.READ_ONLY_METHOD:
                return False
            else:
                queryset = self._queryset(view)
                perms = self.get_required_permissions(request.method, queryset.model)
                return request.user.has_perms(perms)
        return True
