from unittest import mock

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.cookie import CookieStorage
from django.db import connection, models
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.urls import resolve, reverse
from swapper import load_model

from openwisp_users.admin import UserAdmin
from openwisp_users.multitenancy import MultitenantAdminMixin

from ..admin import BookInline, LibraryParentAdmin, ShelfAdmin
from ..models import Book, Bookmark, Config, Library, Shelf
from .mixins import TestMultitenancyMixin

User = get_user_model()


class ShelfDisabledOrgWriteAllowedAdmin(MultitenantAdminMixin, admin.ModelAdmin):
    # Test an admin with disabled organization write protection turned off.
    disabled_organization_write_protection = False
    fields = ["name", "organization"]
    inlines = [BookInline]


# Test an admin action that changes objects subject to the disabled organization guard.
class ShelfActionAdmin(MultitenantAdminMixin, admin.ModelAdmin):
    actions = ["rename_selected"]

    @admin.action(permissions=["change"])
    def rename_selected(self, request, queryset):
        queryset.update(name="renamed-shelf")


class TestMultitenancy(TestMultitenancyMixin, TestCase):
    book_model = Book
    shelf_model = Shelf
    library_model = Library
    config_model = Config

    def _action_request(self, data):
        request = RequestFactory().post("/", data)
        request.user = self._get_admin()
        request._messages = CookieStorage(request)
        return request

    def _create_multitenancy_test_env(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        inactive = self._create_org(name="inactive-org", is_active=False)
        operator = self._create_operator(
            organizations=[org1, inactive],
        )
        administrator = self._create_administrator(
            organizations=[org1, inactive],
        )
        s1 = self._create_shelf(name="shell1", organization=org1)
        s2 = self._create_shelf(name="shell2", organization=org2)
        s3 = self._create_shelf(name="shell3", organization=inactive)
        b1 = self._create_book(name="book1", organization=org1, shelf=s1)
        b2 = self._create_book(name="book2", organization=org2, shelf=s2)
        b3 = self._create_book(name="book3", organization=inactive, shelf=s3)
        data = dict(
            s1=s1,
            s2=s2,
            s3_inactive=s3,
            b1=b1,
            b2=b2,
            b3_inactive=b3,
            org1=org1,
            org2=org2,
            inactive=inactive,
            operator=operator,
            administrator=administrator,
        )
        return data

    def test_shelf_queryset(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse("admin:testapp_shelf_changelist"),
            visible=[data["s1"].name, data["org1"].name],
            hidden=[data["s2"].name, data["org2"].name, data["s3_inactive"].name],
            administrator=True,
        )

    def test_book_queryset(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse("admin:testapp_book_changelist"),
            visible=[data["b1"].name, data["org1"].name],
            hidden=[data["b2"].name, data["org2"].name, data["b3_inactive"].name],
            administrator=True,
        )

    def test_book_shelf_fk_queryset(self):
        data = self._create_multitenancy_test_env()
        url = reverse("admin:testapp_book_add")
        with self.subTest("administrator sees shelves of managed active organizations"):
            self._login(username="administrator", password="tester")
            response = self.client.get(url)
            queryset = response.context["adminform"].form.fields["shelf"].queryset
            self.assertEqual(
                set(queryset.values_list("pk", flat=True)), {data["s1"].pk}
            )
            self._logout()

        with self.subTest("superuser sees shelves of all active organizations"):
            self._login(username="admin", password="tester")
            response = self.client.get(url)
            queryset = response.context["adminform"].form.fields["shelf"].queryset
            self.assertEqual(
                set(queryset.values_list("pk", flat=True)),
                {data["s1"].pk, data["s2"].pk},
            )
            self._logout()

    @mock.patch.object(ShelfAdmin, "ordering", ("name",))
    def test_book_shelf_fk_autocomplete_view(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse("admin:autocomplete")
            + "?app_label=testapp&model_name=book&field_name=shelf",
            visible=[data["s1"].name],
            hidden=[data["s2"].name],
            administrator=True,
            # Keep disabled organizations hidden even for superusers.
            superuser_hidden=[data["s3_inactive"].name],
        )
        self.client.force_login(self._get_admin())
        response = self.client.get(
            reverse("admin:ow-auto-filter"),
            {"app_label": "testapp", "model_name": "book", "field_name": "shelf"},
        )
        ids = [option["id"] for option in response.json()["results"]]
        self.assertIn(str(data["s3_inactive"].pk), ids)

    def test_shelf_disabled_organization_admin_guard(self):
        org = self._get_org()
        shelf = self._create_shelf(name="disable-guard-shelf", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_admin_crud(
            shelf,
            change_data={"name": "renamed-shelf", "organization": str(org.pk)},
            roles=("superuser",),
        )

    def test_disabled_organization_mutating_action_is_blocked(self):
        org = self._get_org()
        shelf = self._create_shelf(name="action-guard-shelf", organization=org)
        org.is_active = False
        org.save()
        request = self._action_request(
            {"action": "rename_selected", "_selected_action": [str(shelf.pk)]},
        )
        model_admin = ShelfActionAdmin(Shelf, admin.site)
        self.assertTrue(model_admin.has_delete_permission(request, shelf))
        response = model_admin.response_action(
            request, Shelf.objects.filter(pk=shelf.pk)
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            [str(message) for message in request._messages],
            ["Actions cannot modify objects of disabled organizations."],
        )
        shelf.refresh_from_db()
        self.assertEqual(shelf.name, "action-guard-shelf")

        class ShelfActionExemptionAdmin(ShelfActionAdmin):
            disabled_organization_action_exclusions = ("rename_selected",)

        request = self._action_request(
            {"action": "rename_selected", "_selected_action": [str(shelf.pk)]},
        )
        model_admin = ShelfActionExemptionAdmin(Shelf, admin.site)
        model_admin.response_action(request, Shelf.objects.filter(pk=shelf.pk))
        shelf.refresh_from_db()
        self.assertEqual(shelf.name, "renamed-shelf")

        class ShelfAllowedActionAdmin(MultitenantAdminMixin, admin.ModelAdmin):
            actions = ["rename_active"]

            @MultitenantAdminMixin.allow_disabled_organizations
            @admin.action(permissions=["change"])
            def rename_active(self, request, queryset):
                queryset.filter(organization__is_active=True).update(
                    name="renamed-active-shelf"
                )

        active_shelf = self._create_shelf(
            name="active-shelf", organization=self._create_org(name="active-org")
        )
        selected = [str(shelf.pk), str(active_shelf.pk)]
        request = self._action_request(
            {"action": "rename_active", "_selected_action": selected},
        )
        model_admin = ShelfAllowedActionAdmin(Shelf, admin.site)
        model_admin.response_action(request, Shelf.objects.filter(pk__in=selected))
        shelf.refresh_from_db()
        active_shelf.refresh_from_db()
        self.assertEqual(shelf.name, "renamed-shelf")
        self.assertEqual(active_shelf.name, "renamed-active-shelf")

    def test_disabled_organization_action_uses_submitted_index(self):
        org = self._get_org()
        shelf = self._create_shelf(name="action-guard-shelf", organization=org)
        org.is_active = False
        org.save()
        model_admin = ShelfActionAdmin(Shelf, admin.site)

        def assert_rename_blocked(actions, index):
            request = self._action_request(
                {
                    "action": actions,
                    "index": index,
                    "_selected_action": [str(shelf.pk)],
                },
            )
            model_admin.response_action(request, Shelf.objects.all())
            shelf.refresh_from_db()
            self.assertEqual(shelf.name, "action-guard-shelf")

        with self.subTest("first action is rename and second is exempt delete"):
            assert_rename_blocked(["rename_selected", "delete_selected"], "0")

        with self.subTest("second action is rename and first is exempt delete"):
            assert_rename_blocked(["delete_selected", "rename_selected"], "1")

    def test_action_checks_multiple_organizations_without_extra_queries(self):
        org = self._get_org()
        first = self._create_shelf(name="first", organization=org)
        second = self._create_shelf(name="second", organization=org)
        third = self._create_shelf(name="third", organization=org)
        request = self._action_request(
            {
                "action": "rename_selected",
                "_selected_action": [str(first.pk), str(second.pk), str(third.pk)],
            },
        )
        model_admin = ShelfActionAdmin(Shelf, admin.site)
        with self.assertNumQueries(2):
            with mock.patch.object(Shelf, "from_db", wraps=Shelf.from_db) as from_db:
                model_admin.response_action(request, Shelf.objects.all())
        from_db.assert_not_called()
        self.assertEqual(Shelf.objects.filter(name="renamed-shelf").count(), 3)

    def test_action_with_prefetched_queryset(self):
        class CustomResolverAdmin(ShelfActionAdmin):
            def get_object_organization(self, obj):
                return obj.organization

        organization = self._get_org()
        shelf = self._create_shelf(name="prefetched-shelf", organization=organization)
        for admin_class in (ShelfActionAdmin, CustomResolverAdmin):
            with self.subTest(admin_class=admin_class.__name__):
                Shelf.objects.filter(pk=shelf.pk).update(name="prefetched-shelf")
                request = self._action_request(
                    {"action": "rename_selected", "_selected_action": [str(shelf.pk)]}
                )
                model_admin = admin_class(Shelf, admin.site)
                model_admin.response_action(
                    request,
                    Shelf.objects.select_related("organization").prefetch_related(
                        "tags"
                    ),
                )
                shelf.refresh_from_db()
                self.assertEqual(shelf.name, "renamed-shelf")

    def test_user_action_does_not_scan_users_without_organization(self):
        user = self._create_user()
        model_admin = UserAdmin(User, admin.site)
        request = self._action_request({})
        action = mock.Mock(return_value=None)
        queryset = User.objects.filter(pk=user.pk)
        with mock.patch.object(User, "from_db", wraps=User.from_db) as from_db:
            model_admin._guard_action(action)(model_admin, request, queryset)
        from_db.assert_not_called()
        action.assert_called_once_with(model_admin, request, queryset)

    def test_user_action_respects_custom_organization_resolver(self):
        class ScopedUserAdmin(UserAdmin):
            def get_object_organization(self, obj):
                return organization

        user = self._create_user()
        organization = self._create_org(name="disabled-user-scope", is_active=False)
        model_admin = ScopedUserAdmin(User, admin.site)
        request = self._action_request({})
        action = mock.Mock(return_value=None)
        response = model_admin._guard_action(action)(
            model_admin, request, User.objects.filter(pk=user.pk)
        )
        self.assertEqual(response.status_code, 302)
        action.assert_not_called()

    def test_parent_linked_action_checks_organizations_without_extra_queries(self):
        class LibraryActionAdmin(LibraryParentAdmin):
            actions = ["rename_selected"]

            @admin.action(permissions=["change"])
            def rename_selected(self, request, queryset):
                queryset.update(name="renamed-library")

        organization = self._get_org()
        book = self._create_book(name="action-book", organization=organization)
        first = self._create_library(name="first-library", book=book)
        second = self._create_library(name="second-library", book=book)
        request = self._action_request(
            {
                "action": "rename_selected",
                "_selected_action": [str(first.pk), str(second.pk)],
            },
        )
        model_admin = LibraryActionAdmin(Library, admin.site)
        with self.assertNumQueries(2):
            model_admin.response_action(request, Library.objects.all())
        self.assertEqual(Library.objects.filter(name="renamed-library").count(), 2)

    def test_disabled_organization_action_checks_selection(self):
        org = self._get_org()
        shelf = self._create_shelf(name="action-guard-shelf", organization=org)
        org.is_active = False
        org.save()
        active_shelf = self._create_shelf(
            name="active-shelf",
            organization=self._create_org(name="active", slug="active"),
        )
        self.client.force_login(self._get_admin())
        url = reverse("admin:testapp_shelf_changelist")
        model_admin = admin.site._registry[Shelf]

        def assert_action(selected, expected_name, select_across=False):
            active_shelf.name = "active-shelf"
            active_shelf.save()
            data = {
                "action": "rename_selected",
                "_selected_action": [str(selected.pk)],
            }
            if select_across:
                data["select_across"] = "1"
            response = self.client.post(url, data)
            self.assertEqual(response.status_code, 302)
            active_shelf.refresh_from_db()
            shelf.refresh_from_db()
            self.assertEqual(active_shelf.name, expected_name)
            self.assertEqual(shelf.name, "action-guard-shelf")

        with mock.patch.object(
            model_admin, "actions", [ShelfActionAdmin.rename_selected]
        ):
            with self.subTest("selected active shelf is updated"):
                assert_action(active_shelf, "renamed-shelf")

            with self.subTest("selected disabled shelf is blocked"):
                assert_action(shelf, "active-shelf")

            with self.subTest("select all includes disabled shelf and is blocked"):
                assert_action(active_shelf, "active-shelf", select_across=True)

    def test_disabled_organization_guard_uses_custom_organization_resolver(self):
        class LibraryActionAdmin(MultitenantAdminMixin, admin.ModelAdmin):
            actions = ["rename_selected"]

            def get_object_organization(self, obj):
                return obj.book.organization

            @admin.action(permissions=["change"])
            def rename_selected(self, request, queryset):
                queryset.update(name="renamed-library")

        org = self._get_org()
        book = self._create_book(name="resolver-book", organization=org)
        library = self._create_library(name="resolver-library", book=book)
        org.is_active = False
        org.save()
        request = self._action_request(
            {"action": "rename_selected", "_selected_action": [str(library.pk)]},
        )
        model_admin = LibraryActionAdmin(Library, admin.site)
        self.assertEqual(model_admin.has_change_permission(request, library), False)
        model_admin.response_action(request, Library.objects.filter(pk=library.pk))
        library.refresh_from_db()
        self.assertEqual(library.name, "resolver-library")

    def test_disabled_org_admin_crud_org_admin_loses_access(self):
        org = self._create_org(name="admin-mixin-org-oa")
        shelf = self._create_shelf(name="admin-mixin-shelf-oa", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_admin_crud(
            shelf,
            change_data={"name": "renamed", "organization": str(org.pk)},
            roles=("org_admin",),
        )

    def test_disabled_org_admin_crud_both_roles(self):
        org = self._create_org(name="admin-mixin-org-both")
        shelf = self._create_shelf(name="admin-mixin-shelf-both", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_admin_crud(
            shelf,
            change_data={"name": "renamed", "organization": str(org.pk)},
            create_data={"name": "new-shelf", "organization": str(org.pk)},
        )

    def test_disabled_org_admin_crud_operations_subset(self):
        org = self._create_org(name="admin-mixin-org-subset")
        shelf = self._create_shelf(name="admin-mixin-shelf-subset", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_admin_crud(
            shelf,
            change_data={"name": "renamed", "organization": str(org.pk)},
            roles=("superuser",),
            operations=("view",),
        )
        self.assertEqual(self.shelf_model.objects.filter(pk=shelf.pk).exists(), True)

    def test_shelf_disabled_org_admin_inline_readonly(self):
        data = self._create_multitenancy_test_env()
        shelf_admin = ShelfAdmin(Shelf, admin.site)
        self._test_disabled_org_admin_inline_readonly(
            shelf_admin, data["s3_inactive"], active_obj=data["s1"]
        )

    def test_shelf_disabled_org_admin_inline_readonly_opt_out(self):
        # The parent opt-out keeps BookInline writable.
        data = self._create_multitenancy_test_env()
        shelf_admin = ShelfDisabledOrgWriteAllowedAdmin(Shelf, admin.site)
        request = RequestFactory().get("/")
        request.user = self._get_admin()

        inlines = shelf_admin.get_inline_instances(request, data["s3_inactive"])
        for inline in inlines:
            self.assertEqual(
                inline.has_add_permission(request, data["s3_inactive"]), True
            )
            self.assertEqual(
                inline.has_change_permission(request, data["s3_inactive"]), True
            )

    def test_multitenant_parent_disabled_organization_guard(self):
        data = self._create_multitenancy_test_env()
        library_admin = LibraryParentAdmin(Library, admin.site)
        request = RequestFactory().get("/")
        request.user = self._get_admin()
        active_library = Library.objects.create(name="lib-active", book=data["b1"])
        disabled_library = Library.objects.create(
            name="lib-disabled", book=data["b3_inactive"]
        )

        with self.subTest("change allowed for object of active parent org"):
            self.assertEqual(
                library_admin.has_change_permission(request, active_library), True
            )

        with self.subTest("change blocked for object of disabled parent org"):
            self.assertEqual(
                library_admin.has_change_permission(request, disabled_library), False
            )

        with self.subTest("delete still allowed for object of disabled parent org"):
            self.assertEqual(
                library_admin.has_delete_permission(request, disabled_library), True
            )

    def test_multitenant_parent_disabled_organization_guard_http(self):
        org = self._create_org(name="admin-mixin-org-parent")
        book = self._create_book(name="parent-book", organization=org)
        library = self._create_library(name="parent-library", book=book)
        org.is_active = False
        org.save()
        self._test_disabled_org_admin_crud(
            library,
            change_data={
                "name": "renamed",
                "address": "",
                "book": str(book.pk),
            },
            organization=org,
            org_admin_expected={
                "view": {"status": 403},
                "change": {"status": 403, "unchanged": True},
                "delete": {"status": 403, "exists_after": True},
            },
        )

    def test_add_permission_hidden_without_active_managed_org(self):
        disabled_org = self._create_org(name="operator-disabled-org", is_active=False)
        active_org = self._create_org(name="operator-active-org")
        operator = self._create_operator()
        operator.user_permissions.add(Permission.objects.get(codename="add_shelf"))
        shelf_admin = ShelfAdmin(Shelf, admin.site)
        request = RequestFactory().get("/")

        with self.subTest("no active managed org hides the Add button"):
            self._create_org_user(
                user=operator, organization=disabled_org, is_admin=True
            )
            request.user = User.objects.get(pk=operator.pk)
            self.assertEqual(shelf_admin.has_add_permission(request), False)

        with self.subTest("an active managed org restores the Add button"):
            self._create_org_user(user=operator, organization=active_org, is_admin=True)
            request.user = User.objects.get(pk=operator.pk)
            self.assertEqual(shelf_admin.has_add_permission(request), True)

    def test_disabled_organization_write_protection_opt_out(self):
        org = self._get_org()
        shelf = self._create_shelf(name="opt-out-shelf", organization=org)
        org.is_active = False
        org.save()
        shelf_admin = ShelfDisabledOrgWriteAllowedAdmin(Shelf, admin.site)
        request = RequestFactory().get("/")
        request.user = self._get_admin()

        with self.subTest("change permission is not blocked for the opted-out admin"):
            self.assertEqual(shelf_admin.has_change_permission(request, shelf), True)

        with self.subTest("the disabled organization stays in the field's choices"):
            form_class = shelf_admin.get_form(request, shelf)
            org_field = form_class.base_fields["organization"]
            self.assertIn(org.pk, org_field.queryset.values_list("pk", flat=True))

        with self.subTest("the form can still be saved"):
            form_class = shelf_admin.get_form(request, shelf)
            form = form_class(
                data={"name": shelf.name, "organization": org.pk}, instance=shelf
            )
            self.assertTrue(form.is_valid(), form.errors)
            form.save()
            shelf.refresh_from_db()
            self.assertEqual(shelf.organization_id, org.pk)

    def test_disabled_org_admin_crud_opt_out_override(self):
        org = self._create_org(name="admin-mixin-org-optout")
        config = self._create_config(name="optout-config", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_admin_crud(
            config,
            change_data={
                "name": "renamed-config",
                "organization": str(org.pk),
            },
            roles=("superuser",),
            operations=("change",),
            superuser_expected={"change": {"status": 200, "unchanged": False}},
        )
        config.refresh_from_db()
        self.assertEqual(config.name, "renamed-config")

    def test_disabled_org_admin_org_field_excludes_disabled(self):
        active_org = self._create_org(name="admin-mixin-active-org")
        disabled_org = self._create_org(
            name="admin-mixin-disabled-org", is_active=False
        )
        add_url = reverse("admin:testapp_shelf_add")
        self._test_disabled_org_admin_org_field_excludes_disabled(
            add_url,
            disabled_org,
            roles=("superuser", "org_admin"),
            organization=active_org,
        )

    def test_changelist_organization_choices_are_tenant_scoped(self):
        data = self._create_multitenancy_test_env()
        allowed_org = self._create_org(name="managed-destination")
        self._create_org_user(
            user=data["administrator"], organization=allowed_org, is_admin=True
        )
        self.client.force_login(data["administrator"])
        book_admin = admin.site._registry[Book]
        book = self._create_book(organization=data["org1"])
        path = reverse("admin:testapp_book_changelist")
        payload = {
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-0-id": str(book.pk),
            "_save": "Save",
        }
        with mock.patch.object(book_admin, "list_editable", ("organization",)):
            with self.subTest("unmanaged active destination is rejected"):
                response = self.client.post(
                    path, {**payload, "form-0-organization": str(data["org2"].pk)}
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("organization", response.context["cl"].formset.errors[0])
                book.refresh_from_db()
                self.assertEqual(book.organization_id, data["org1"].pk)

            with self.subTest("disabled destination is rejected"):
                response = self.client.post(
                    path, {**payload, "form-0-organization": str(data["inactive"].pk)}
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("organization", response.context["cl"].formset.errors[0])
                book.refresh_from_db()
                self.assertEqual(book.organization_id, data["org1"].pk)

            with self.subTest("managed active destination is accepted"):
                response = self.client.post(
                    path, {**payload, "form-0-organization": str(allowed_org.pk)}
                )
                self.assertEqual(response.status_code, 302)
                book.refresh_from_db()
                self.assertEqual(book.organization_id, allowed_org.pk)

    def test_changelist_cannot_move_book_out_of_disabled_organization(self):
        data = self._create_multitenancy_test_env()
        book = data["b3_inactive"]
        self.client.force_login(self._get_admin())
        book_admin = admin.site._registry[Book]
        path = reverse("admin:testapp_book_changelist")
        with mock.patch.object(book_admin, "list_editable", ("organization",)):
            response = self.client.post(
                path,
                {
                    "form-TOTAL_FORMS": "1",
                    "form-INITIAL_FORMS": "1",
                    "form-0-id": str(book.pk),
                    "form-0-organization": str(data["org1"].pk),
                    "_save": "Save",
                },
            )
        self.assertEqual(response.status_code, 302)
        book.refresh_from_db()
        self.assertEqual(book.organization_id, data["inactive"].pk)

    def test_parent_linked_autocomplete_excludes_disabled_organizations(self):
        data = self._create_multitenancy_test_env()
        active_library = Library.objects.create(name="Active library", book=data["b1"])
        disabled_library = Library.objects.create(
            name="Disabled library", book=data["b3_inactive"]
        )
        model_admin = LibraryParentAdmin(Library, admin.site)
        request = RequestFactory().get(reverse("admin:autocomplete"))
        request.user = self._get_admin()
        request.resolver_match = resolve(request.path)
        self.assertQuerySetEqual(model_admin.get_queryset(request), [active_library])

        request = RequestFactory().get(reverse("admin:testapp_library_changelist"))
        request.user = self._get_admin()
        request.resolver_match = resolve(request.path)
        self.assertQuerySetEqual(
            model_admin.get_queryset(request),
            [active_library, disabled_library],
            ordered=False,
        )

    def test_chained_parent_rejects_disabled_organization_on_create(self):
        class ChainedParentAdmin(MultitenantAdminMixin, admin.ModelAdmin):
            multitenant_parent = "book__shelf"
            fields = ("book", "user")

        org = self._create_org(name="disabled-chain")
        shelf = self._create_shelf(name="chain-shelf", organization=org)
        book = self._create_book(name="chain-book", organization=org, shelf=shelf)
        managed_org = self._create_org(name="managed-chain")
        managed_shelf = self._create_shelf(
            name="managed-shelf", organization=managed_org
        )
        managed_book = self._create_book(
            name="managed-book", organization=managed_org, shelf=managed_shelf
        )
        unmanaged_org = self._create_org(name="unmanaged-chain")
        unmanaged_shelf = self._create_shelf(
            name="unmanaged-shelf", organization=unmanaged_org
        )
        unmanaged_book = self._create_book(
            name="unmanaged-book", organization=unmanaged_org, shelf=unmanaged_shelf
        )
        user = self._create_user()
        manager = self._create_administrator(organizations=[managed_org])
        org.is_active = False
        org.save()
        request = RequestFactory().post("/")
        request.user = self._get_admin()
        model_admin = ChainedParentAdmin(Bookmark, admin.site)
        form = model_admin.get_form(request)(data={"book": book.pk, "user": user.pk})
        self.assertEqual(
            form.is_valid(), False, "Disabled parent must not be selectable"
        )
        request.user = manager
        form = model_admin.get_form(request)()
        self.assertEqual(list(form.fields["book"].queryset), [managed_book])
        self.assertNotIn(unmanaged_book, form.fields["book"].queryset)

    def test_editable_changelist_query_count_does_not_scale_with_rows(self):
        org = self._create_org(name="query-org")
        for index in range(10):
            self._create_shelf(name=f"shelf-{index}", organization=org)
        self.client.force_login(self._get_admin())
        model_admin = admin.site._registry[Shelf]
        with (
            mock.patch.object(model_admin, "list_display", ("id", "name")),
            mock.patch.object(model_admin, "list_editable", ("name",)),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(reverse("admin:testapp_shelf_changelist"))
        self.assertEqual(response.status_code, 200)
        organization_queries = [
            query
            for query in queries.captured_queries
            if 'FROM "openwisp_users_organization"' in query["sql"]
        ]
        self.assertLessEqual(len(organization_queries), 2)

    def test_editable_changelist_preloads_parent_organization(self):
        org = self._create_org(name="parent-query-org")
        for index in range(3):
            book = self._create_book(name=f"parent-book-{index}", organization=org)
            Library.objects.create(name=f"library-{index}", book=book)
        request = RequestFactory().get(reverse("admin:testapp_library_changelist"))
        request.user = self._get_admin()
        request.resolver_match = resolve(request.path)
        model_admin = LibraryParentAdmin(Library, admin.site)
        with mock.patch.object(model_admin, "list_editable", ("name",)):
            with self.assertNumQueries(1):
                organizations = [
                    model_admin.get_object_organization(obj)
                    for obj in model_admin.get_queryset(request)
                ]
        self.assertEqual(organizations, [org] * 3)

    def test_editable_changelist_respects_deferred_organization(self):
        class DeferredAdmin(admin.ModelAdmin):
            def get_queryset(self, request):
                return super().get_queryset(request).only("id", "name")

        class DeferredShelfAdmin(MultitenantAdminMixin, DeferredAdmin):
            list_editable = ("name",)

        org = self._create_org(name="deferred-admin")
        shelf = self._create_shelf(name="deferred", organization=org)
        request = RequestFactory().get(reverse("admin:testapp_shelf_changelist"))
        request.user = self._get_admin()
        request.resolver_match = resolve(request.path)
        model_admin = DeferredShelfAdmin(Shelf, admin.site)
        self.assertEqual(list(model_admin.get_queryset(request)), [shelf])


class TestParentActionGuard(TestMultitenancyMixin, TransactionTestCase):
    @isolate_apps("testapp")
    def test_action_uses_parent_when_direct_organization_is_missing(self):
        class Item(models.Model):
            organization = models.ForeignKey(
                load_model("openwisp_users", "Organization"),
                null=True,
                on_delete=models.CASCADE,
            )
            shelf = models.ForeignKey(Shelf, on_delete=models.CASCADE)

            class Meta:
                app_label = "testapp"

        class ItemAdmin(MultitenantAdminMixin, admin.ModelAdmin):
            multitenant_parent = "shelf"

        with connection.schema_editor() as editor:
            editor.create_model(Item)
        try:
            active = self._create_org(name="action-active")
            disabled = self._create_org(name="action-disabled", is_active=False)
            shelf = Shelf.objects.create(name="disabled", organization=disabled)
            parent_only = Item.objects.create(organization=None, shelf=shelf)
            direct = Item.objects.create(organization=active, shelf=shelf)
            request = RequestFactory().post("/")
            request.user = self._get_admin()
            request._messages = CookieStorage(request)
            model_admin = ItemAdmin(Item, admin.site)
            action = mock.Mock()
            guarded = model_admin._guard_action(action)
            guarded(model_admin, request, Item.objects.filter(pk=parent_only.pk))
            action.assert_not_called()
            guarded(model_admin, request, Item.objects.filter(pk=direct.pk))
            action.assert_called_once()
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(Item)
