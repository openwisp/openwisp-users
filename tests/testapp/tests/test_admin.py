import os

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase
from django.urls import reverse
from swapper import load_model

from openwisp_users.tests.utils import TestOrganizationMixin

from ..admin import BookmarkInline
from ..models import Book, Bookmark, Shelf, Template

Organization = load_model("openwisp_users", "Organization")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")
OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")
User = get_user_model()
Group = load_model("openwisp_users", "Group")


class TestUsersAdmin(TestOrganizationMixin, TestCase):
    app_label = (
        "openwisp_users" if not os.environ.get("SAMPLE_APP", False) else "sample_users"
    )

    def test_group_reversion(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        test_group = Group.objects.create()
        self.client.post(
            reverse(f"admin:{self.app_label}_group_change", args=(test_group.id,)),
            {"name": "test_group_v1"},
            follow=True,
        )
        r = self.client.get(
            reverse(f"admin:{self.app_label}_group_revision", args=(test_group.id, 1))
        )
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "<h1>Revert test_group_v1</h1>")

    def test_accounts_login(self):
        r = self.client.get(reverse("account_login"), follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(
            r, '<input type="submit" class="button" value="Sign In" />', html=True
        )

    def test_indirect_organization_inline_readonly_for_disabled_org(self):
        admin_user = self._create_admin()
        organization = self._create_org(name="disabled-bookmark-org", is_active=False)
        user = self._create_user(
            username="disabled-bookmark-user",
            email="disabled-bookmark-user@example.com",
        )
        book = Book.objects.create(
            name="Disabled organization book",
            author="Test author",
            organization=organization,
        )
        bookmark = Bookmark.objects.create(user=user, book=book)
        request = RequestFactory().get(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        )
        request.user = admin_user
        inline = BookmarkInline(User, admin.site)
        formset_class = inline.get_formset(request, user)
        formset = formset_class(instance=user, prefix="bookmarks")
        form = formset.forms[0]
        self.assertEqual(form.instance.pk, bookmark.pk)
        self.assertEqual(form.fields["book"].disabled, True)
        self.assertEqual(form.fields["book"].queryset.filter(pk=book.pk).exists(), True)

    def test_inline_with_nullable_organization_path_remains_editable(self):
        class NullableBookmarkFormSet(BookmarkInline.formset):
            organization_lookup = "book__shelf__organization"

        class NullableBookmarkInline(BookmarkInline):
            formset = NullableBookmarkFormSet

        admin_user = self._create_admin()
        organization = self._create_org(name="bookmark-org")
        user = self._create_user(
            username="nullable-bookmark-user", email="nullable-bookmark@example.com"
        )
        book = Book.objects.create(
            name="Book without shelf", author="Test author", organization=organization
        )
        bookmark = Bookmark.objects.create(user=user, book=book)
        request = RequestFactory().get(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        )
        request.user = admin_user
        inline = NullableBookmarkInline(User, admin.site)
        formset = inline.get_formset(request, user)(instance=user, prefix="bookmarks")
        form = formset.forms[0]
        self.assertEqual(form.instance.pk, bookmark.pk)
        self.assertEqual(form.fields["book"].disabled, False)
        book.shelf = Shelf.objects.create(name="Shared shelf")
        book.save()
        formset = inline.get_formset(request, user)(instance=user, prefix="bookmarks")
        form = formset.forms[0]
        self.assertEqual(form.instance.pk, bookmark.pk)
        self.assertEqual(form.fields["book"].disabled, False)

    def test_bookmark_inline_does_not_expose_other_organizations(self):
        managed = self._create_org(name="managed", slug="managed")
        hidden = self._create_org(name="hidden", slug="hidden")
        manager = self._create_administrator(organizations=[managed])
        manager.user_permissions.add(
            *Permission.objects.filter(codename__endswith="bookmark")
        )
        target = self._create_user(username="target", email="target@example.com")
        self._create_org_user(user=target, organization=managed)
        self._create_org_user(user=target, organization=hidden)
        book = Book.objects.create(name="Private", author="Author", organization=hidden)
        bookmark = Bookmark.objects.create(user=target, book=book)
        managed_book = Book.objects.create(
            name="Managed", author="Author", organization=managed
        )
        managed_bookmark = Bookmark.objects.create(user=target, book=managed_book)
        request = RequestFactory().get("/")
        request.user = manager
        inline = BookmarkInline(User, admin.site)
        for is_active in (True, False):
            with self.subTest(hidden_is_active=is_active):
                hidden.is_active = is_active
                hidden.save()
                formset = inline.get_formset(request, target)(
                    instance=target,
                    queryset=inline.get_queryset(request),
                    prefix="bookmarks",
                )
                ids = [form.instance.pk for form in formset.forms]
                self.assertNotIn(bookmark.pk, ids)
                self.assertIn(managed_bookmark.pk, ids)


class TestTemplateAdmin(TestOrganizationMixin, TestCase):
    def test_org_admin_create_shareable_template(self):
        org = self._create_org(name="test-org")
        administrator = self._create_administrator(organizations=[org])
        self.client.force_login(administrator)
        response = self.client.post(
            reverse("admin:testapp_template_add"),
            data={
                "name": "test-template",
                "organization": "",
            },
            follow=True,
        )
        self.assertContains(
            response,
            '<ul class="errorlist" id="id_organization_error">'
            "<li>This field is required.</li></ul>",
        )
        self.assertEqual(Template.objects.count(), 0)

    def test_superuser_create_shareable_template(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        response = self.client.post(
            reverse("admin:testapp_template_add"),
            data={
                "name": "test-template",
                "organization": "",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Template.objects.count(), 1)
