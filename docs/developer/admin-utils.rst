Admin Utilities
===============

This section outlines the admin utilities provided by the OpenWISP Users
module.

.. contents:: **Table of contents**:
    :depth: 2
    :local:

``MultitenantAdminMixin``
-------------------------

**Full python path**:
``openwisp_users.multitenancy.MultitenantAdminMixin``.

Adding this mixin to a ``ModelAdmin`` class makes it multitenant-capable,
allowing users to see only items of the organizations they manage or own.

This class has two important attributes:

- ``multitenant_shared_relations``: If the model has relations (e.g.,
  ``ForeignKey``, ``OneToOne``) to other multitenant models with an
  ``organization`` field, list those model attributes here as a list of
  strings. See `how it is used in OpenWISP Controller
  <https://github.com/openwisp/openwisp-controller/search?q=multitenant_shared_relations>`_
  for a real-world example.
- ``multitenant_parent``: If the admin model relies on a parent model with
  the ``organization`` field, specify the field pointing to the parent
  here. See `how it is used in OpenWISP Firmware Upgrader
  <https://github.com/openwisp/openwisp-firmware-upgrader/search?q=multitenant_parent>`_
  for a real-world example.

Disabled Organization Write Protection
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``MultitenantAdminMixin`` prevents changes to objects belonging to a
:ref:`disabled organization <users_disabled_organization>`. This also
applies to objects that inherit their organization through
``multitenant_parent``.

- Superusers can view and delete these objects, but cannot change them.
- Non-superusers cannot access these objects, regardless of their model
  permissions.
- Form fields exclude disabled organizations and objects belonging to
  them.

Inlines
+++++++

If the parent object belongs to a disabled organization, users cannot add
or edit its inlines. This applies even to inlines that do not use
``MultitenantAdminMixin``. Deleting an inline through the form requires
permission to change the parent.

Some parent objects, such as users, can be edited even when some of their
inline objects belong to disabled organizations.

Use ``MultitenantReadOnlyInlineFormSet`` to prevent changes to those
inline objects while still allowing their deletion.

For example, suppose a user has bookmark inlines. Each bookmark points to
a book, and each book belongs to an organization. Configure the formset to
find the organization through the book:

.. code-block:: python

    class BookmarkInlineFormSet(MultitenantReadOnlyInlineFormSet):
        organization_fk_field = "book"
        organization_lookup = "book__organization"


    class BookmarkInline(MultitenantAdminMixin, admin.StackedInline):
        model = Bookmark
        multitenant_parent = "book"
        formset = BookmarkInlineFormSet
        fields = ("book",)
        multitenant_shared_relations = ["book"]

If a bookmarked book belongs to a disabled organization, the bookmark's
fields are read-only, but the bookmark can still be deleted when the user
can edit the parent. The inline mixin prevents selecting books from
disabled organizations when adding or editing other bookmarks. The
``multitenant_parent`` also restricts existing bookmarks to the user's
managed organizations.

Admin Actions
+++++++++++++

By default, admin actions cannot operate on objects belonging to disabled
organizations. If any selected object belongs to a disabled organization,
the entire action is blocked.

The ``delete_selected`` and ``delete_selected_overridden`` actions remain
available to users with the required permissions. To allow another cleanup
action, list its name in ``disabled_organization_action_exclusions``:

.. code-block:: python

    class DeviceAdmin(MultitenantAdminMixin, admin.ModelAdmin):
        disabled_organization_action_exclusions = ("deactivate_device",)

Alternatively, decorate a cleanup action to allow it to operate on objects
from disabled organizations:

.. code-block:: python

    class BookAdmin(MultitenantAdminMixin, admin.ModelAdmin):
        actions = ("delete_books",)

        @admin.action(
            description="Delete selected books",
            permissions=["delete"],
        )
        @MultitenantAdminMixin.allow_disabled_organizations
        def delete_books(self, request, queryset):
            queryset.delete()

Disabling Write Protection
++++++++++++++++++++++++++

For cleanup operations, set ``disabled_organization_write_protection =
False`` on the ``ModelAdmin`` or inline to disable write protection. The
default is ``True``.

.. warning::

    Disabling this protection allows all writes otherwise blocked by it.
    You must ensure that forms, inlines and actions allow only the
    intended cleanup operations.

.. code-block:: python

    from django.contrib import admin
    from openwisp_users.multitenancy import MultitenantAdminMixin


    class BookAdmin(MultitenantAdminMixin, admin.ModelAdmin):
        disabled_organization_write_protection = False
        # other attributes

Disabling write protection allows an existing object to be saved without
changing its disabled organization.

However, it does not make fields protected by
``MultitenantReadOnlyInlineFormSet`` editable or grant permission to
change the parent object.

Resolving the Organization of an Object
+++++++++++++++++++++++++++++++++++++++

If a book belongs to an organization and a chapter points to the book, use
``multitenant_parent`` to protect chapters when the book's organization is
disabled:

.. code-block:: python

    class ChapterAdmin(MultitenantAdminMixin, admin.ModelAdmin):
        multitenant_parent = "book"

For a relationship that cannot use ``multitenant_parent``, override
``get_object_organization()``. For example, if a report model provides a
``resolve_organization()`` method instead of a direct parent relationship:

.. code-block:: python

    class ReportAdmin(MultitenantAdminMixin, admin.ModelAdmin):
        def get_object_organization(self, obj):
            return obj.resolve_organization()

Overriding ``get_object_organization()`` only determines which
organization is checked for write protection. It does not enforce
multi-tenancy.

You must also filter the admin queryset and form fields according to the
user's organization access. Exclude disabled organizations and their
objects from fields used to create or edit objects.

``MultitenantOrgFilter``
------------------------

**Full python path**:
``openwisp_users.multitenancy.MultitenantOrgFilter``.

This auto complete admin filter displays only organizations the current
user can manage. Below is an example of adding the auto complete
organization filter in ``BookAdmin``:

.. code-block:: python

    from django.contrib import admin
    from openwisp_users.multitenancy import MultitenantOrgFilter


    class BookAdmin(admin.ModelAdmin):
        list_filter = [
            MultitenantOrgFilter,
        ]
        # other attributes

``MultitenantRelatedOrgFilter``
-------------------------------

**Full python path**:
``openwisp_users.multitenancy.MultitenantRelatedOrgFilter``.

This filter is similar to ``MultitenantOrgFilter`` but displays only
objects related to organizations the current user can manage. Use this for
creating filters for related multitenant models.

Consider the following example from `IpAddressAdmin in openwisp-ipam
<https://github.com/openwisp/openwisp-ipam/blob/956d9d25fc1ac339cb148ec7faf80046cc14be37/openwisp_ipam/admin.py#L216-L227>`_.
``IpAddressAdmin`` allows filtering ``IpAddress`` objects by ``Subnet``
belonging to organizations managed by the user.

.. code-block:: python

    from django.contrib import admin
    from openwisp_users.multitenancy import MultitenantRelatedOrgFilter
    from swapper import load_model

    Subnet = load_model("openwisp_ipam", "Subnet")


    class SubnetFilter(MultitenantRelatedOrgFilter):
        field_name = "subnet"
        parameter_name = "subnet_id"
        title = _("subnet")


    @admin.register(IpAddress)
    class IpAddressAdmin(
        VersionAdmin,
        MultitenantAdminMixin,
        TimeReadonlyAdminMixin,
        ModelAdmin,
    ):
        list_filter = [SubnetFilter]
        # other options
