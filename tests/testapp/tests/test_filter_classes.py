from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from packaging.version import parse as version_parse
from rest_framework import VERSION as REST_FRAMEWORK_VERSION
from rest_framework import serializers
from swapper import load_model

from openwisp_users.api.mixins import (
    FilterSerializerByOrgManaged,
    FilterSerializerByOrgMembership,
    FilterSerializerByOrgOwned,
)
from openwisp_users.api.throttling import AuthRateThrottle
from openwisp_utils.tests import AssertNumQueriesSubTestMixin

from ..models import Book, Library, Shelf, Tag, Template
from ..serializers import BookWithNestedShelfSerializer
from .mixins import TestMultitenancyMixin

OrganizationUser = load_model("openwisp_users", "OrganizationUser")
OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")
User = get_user_model()


class TestFilterClasses(AssertNumQueriesSubTestMixin, TestMultitenancyMixin, TestCase):
    def setUp(self):
        self._original_rate = AuthRateThrottle.rate
        self.addCleanup(setattr, AuthRateThrottle, "rate", self._original_rate)
        AuthRateThrottle.rate = None
        self.shelf_model = Shelf
        self.book_model = Book
        self.library_model = Library
        self.tag_model = Tag
        self._create_org(name="org_a", slug="org_a")
        self._create_org(name="org_b", slug="org_b")
        self.tag_a = self._create_tag(
            name="test-tag-a", organization=self._get_org("org_a")
        )
        self.tag_b = self._create_tag(
            name="test-tag-b", organization=self._get_org("org_b")
        )
        self.shelf_a = self._create_shelf(
            name="test-shelf-a", organization=self._get_org("org_a")
        )
        self.shelf_b = self._create_shelf(
            name="test-shelf-b", organization=self._get_org("org_b")
        )
        self.shelf_a.tags.add(self.tag_a)
        self.shelf_b.tags.add(self.tag_b)
        self.book1 = self._create_book(
            name="book1", organization=self._get_org("org_a"), shelf=self.shelf_a
        )
        self.book2 = self._create_book(
            name="book2", organization=self._get_org("org_a"), shelf=self.shelf_b
        )

    def _assert_django_filters_shelf_options(self, response, shelf_a, shelf_b):
        self.assertEqual(response.data[0]["id"], str(shelf_a.id))
        # make sure only correct organization is
        # visible in the django filters select options
        self.assertContains(response, "org_a</option>")
        # As Shelf API Views use reusable OrganizationFilter classes,
        # the response should include both organization
        # and organization slug filter options
        self.assertContains(
            response,
            """
            <p>
                <label for="id_organization_slug">Organization slug:</label>
                <input type="text" name="organization_slug" id="id_organization_slug">
            </p>
            """,
            html=True,
        )
        self.assertContains(response, "test-tag-a</option>")
        self.assertNotContains(response, str(shelf_b.id))
        self.assertNotContains(response, "org_b</option>")
        self.assertNotContains(response, "default</option>")
        self.assertNotContains(response, "test-shelf-a</option>")
        self.assertNotContains(response, "test-shelf-b</option>")
        self.assertNotContains(response, "test-tag-b</option>")

    def test_browsable_api_filter_manager(self):
        operator = self._get_operator()
        # First user is automatically owner, so created dummy
        # user to keep operator as manager only.
        self._create_org_user(
            user=self._get_user(), is_admin=True, organization=self._get_org("org_a")
        )
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(operator)
        url = f'{reverse("test_books_list_manager_view", args=(self.shelf_a.id,))}'
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertContains(response, "org_a</option>")
        self.assertContains(response, "test-shelf-a</option>")
        self.assertNotContains(response, "org_b</option>")
        self.assertNotContains(response, "test-shelf-b</option>")

    def test_browsable_api_filter_owner(self):
        operator = self._get_operator()
        # First user is automatically owner
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token()
        url = f'{reverse("test_books_list_manager_view", args=(self.shelf_a.id,))}'
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertContains(response, "org_a</option>")
        self.assertContains(response, "test-shelf-a</option>")
        self.assertNotContains(response, "org_b</option>")
        self.assertNotContains(response, "test-shelf-b</option>")

    def test_browsable_api_filter_superuser(self):
        admin = self._get_admin()
        token = self._obtain_auth_token(username=admin)
        self.client.force_login(admin)
        url = f'{reverse("test_books_list_manager_view", args=(self.shelf_a.id,))}'
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertContains(response, "org_a</option>")
        self.assertContains(response, "test-shelf-a</option>")
        self.assertContains(response, "org_b</option>")
        self.assertContains(response, "test-shelf-b</option>")

    def test_filter_by_parent_membership(self):
        operator = self._get_operator()
        self._create_org_user(user=operator, organization=self._get_org("org_a"))
        token = self._obtain_auth_token(operator)
        url = reverse("test_books_list_member_view", args=(self.shelf_a.id,))
        response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.data[0]["id"], str(self.book1.id))
        self.assertNotContains(response, str(self.book2.id))

    def test_filter_by_parent_managed(self):
        operator = self._get_operator()
        self._create_org_user(
            user=self._get_user(), is_admin=True, organization=self._get_org("org_a")
        )
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(operator)
        url = reverse("test_books_list_manager_view", args=(self.shelf_a.id,))
        response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.data[0]["id"], str(self.book1.id))
        self.assertNotContains(response, str(self.book2.id))

    def test_filter_by_parent_owned(self):
        operator = self._get_operator()
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token()
        url = reverse("test_books_list_owner_view", args=(self.shelf_a.id,))
        response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.data[0]["id"], str(self.book1.id))
        self.assertNotContains(response, str(self.book2.id))

    def test_filter_by_org_membership(self):
        operator = self._get_operator()
        self._create_org_user(user=operator, organization=self._get_org("org_a"))
        token = self._obtain_auth_token(operator)
        url = reverse("test_shelf_list_member_view")
        response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.data[0]["id"], str(self.shelf_a.id))
        self.assertNotContains(response, str(self.shelf_b.id))

    def test_filter_by_org_managed(self):
        operator = self._get_operator()
        self._create_org_user(
            user=self._get_user(), is_admin=True, organization=self._get_org("org_a")
        )
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(operator)
        url = reverse("test_shelf_list_manager_view")
        response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.data[0]["id"], str(self.shelf_a.id))
        self.assertNotContains(response, str(self.shelf_b.id))

    def test_filter_by_org_managed_shared_objects(self):
        self._create_shelf(name="shared_shelf", organization=None)
        operator = self._get_operator()
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(operator)
        url = f'{reverse("test_books_list_manager_view", args=(self.shelf_a.id,))}'
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertContains(response, "shared_shelf</option>")

    def test_filter_by_org_owned(self):
        operator = self._get_operator()
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token()
        url = reverse("test_shelf_list_owner_view")
        response = self.client.get(
            url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.data[0]["id"], str(self.shelf_a.id))
        self.assertNotContains(response, str(self.shelf_b.id))

    def test_browsable_api_filter_member(self):
        operator = self._get_operator()
        self._create_org_user(user=operator, organization=self._get_org("org_a"))
        token = self._obtain_auth_token(operator)
        url = f'{reverse("test_books_list_member_view", args=(self.shelf_a.id,))}'
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertContains(response, "org_a</option>")
        self.assertContains(response, "test-shelf-a</option>")
        self.assertNotContains(response, "org_b</option>")
        self.assertNotContains(response, "test-shelf-b</option>")

    def test_unauthorized_user(self):
        r = self.client.get(reverse("test_shelf_list_unauthorized_view"))
        self.assertEqual(r.status_code, 401)
        r = self.client.get(
            reverse("test_book_list_unauthorized_view", args=(self.shelf_a.id,))
        )
        self.assertEqual(r.status_code, 401)

    def test_presence_of_null_org_field(self):
        administrator = self._create_administrator()
        self._create_org_user(
            user=administrator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(administrator)
        url = reverse("test_template_list")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertNotContains(response, "--------</option>")

    def test_filter_by_org_managed_with_org_field(self):
        shared_shelf = self._create_shelf(name="shared_shelf", organization=None)
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        book_org1 = self._create_book(
            name="book_org1", organization=org1, shelf=shared_shelf
        )
        book_org2 = self._create_book(
            name="book_org2", organization=org2, shelf=shared_shelf
        )
        lib1 = self._create_library(name="lib1", book=book_org1)
        lib2 = self._create_library(name="lib2", book=book_org2)
        operator = self._get_operator()
        self._create_org_user(user=operator, is_admin=True, organization=org1)
        token = self._obtain_auth_token(operator)

        url = reverse("test_library_list")
        response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        url = f'{reverse("test_library_detail", args=(lib1.id,))}'
        response = self.client.get(
            url, args=(lib1.id), HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(response.status_code, 200)

        url = f'{reverse("test_library_detail", args=(lib2.id,))}'
        response = self.client.get(
            url, args=(lib1.id), HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_get_book_nested_shelf(self):
        administrator = self._create_administrator()
        self._create_org_user(
            user=administrator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(administrator)
        url = reverse("test_book_nested_shelf")
        with self.assertNumQueries(8):
            response = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.status_code, 200)

    def test_post_book_nested_shelf(self):
        org1 = self._get_org("org_a")
        administrator = self._create_administrator()
        self._create_org_user(
            user=administrator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(administrator)
        url = reverse("test_book_nested_shelf")
        data = {
            "shelf": {"name": "test-shelf", "organization": org1.pk},
            "name": "test-book",
            "author": "test-auther",
            "organization": org1.pk,
        }
        with self.assertNumQueries(13):
            response = self.client.post(
                url,
                data,
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Shelf.objects.count(), 3)
        self.assertEqual(Book.objects.count(), 3)
        data["shelf"]["organization"] = self._get_org("org_b").pk
        response = self.client.post(
            url,
            data,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["shelf"]["organization"][0].code, "does_not_exist"
        )
        self.assertEqual(Shelf.objects.count(), 3)
        self.assertEqual(Book.objects.count(), 3)

    def test_post_book_nested_shelf_rejects_disabled_organization(self):
        org = self._get_org("org_a")
        disabled_org = self._create_org(name="disabled-org", is_active=False)
        administrator = self._create_administrator()
        self._create_org_user(user=administrator, is_admin=True, organization=org)
        token = self._obtain_auth_token(administrator)
        response = self.client.post(
            reverse("test_book_nested_shelf"),
            {
                "shelf": {
                    "name": "disabled-shelf",
                    "organization": disabled_org.pk,
                },
                "name": "disabled-book",
                "author": "test-author",
                "organization": org.pk,
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="disabled-shelf").exists(), False)
        self.assertEqual(Book.objects.filter(name="disabled-book").exists(), False)

    def test_shelf_with_read_only_org_field(self):
        org1 = self._create_org(name="org1")
        operator = self._get_operator()
        self._create_org_user(user=operator, is_admin=True, organization=org1)
        self.client.force_login(operator)
        self._create_shelf(name="test-shelf-a", organization=org1)
        path = reverse("test_shelf_list_with_read_only_org")
        expected_queries = (
            6 if version_parse(REST_FRAMEWORK_VERSION) > version_parse("3.14") else 7
        )
        with self.assertNumQueries(expected_queries):
            response = self.client.get(path, {"format": "api"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]["organization"], org1.pk)
        self.assertNotContains(response, "org1</option>")

    def test_django_filters_superuser(self):
        admin = self._get_admin()
        token = self._obtain_auth_token(admin)
        url = reverse("test_shelf_list_member_view")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        self.assertEqual(response.data[0]["id"], str(self.shelf_a.id))
        # superuser can see every filter options
        self.assertContains(response, str(self.shelf_b.id))
        self.assertContains(response, "org_a</option>")
        self.assertContains(response, "org_b</option>")
        self.assertContains(response, "default</option>")
        self.assertContains(response, 'id="id_tags" multiple>')

    def test_django_filters_by_field_other_than_organization(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        book_org1 = self._create_book(name="book_o1", organization=org1)
        book_org2 = self._create_book(name="book_o2", organization=org2)
        lib1 = self._create_library(name="lib1", book=book_org1)
        self._create_library(name="lib2", book=book_org2)
        operator = self._get_operator()
        self._create_org_user(user=operator, is_admin=True, organization=org1)
        token = self._obtain_auth_token(operator)
        url = reverse("test_library_list")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(response.data[0]["id"], lib1.id)
        self.assertEqual(len(response.data), 1)
        # ensure that only the 'books' belonging to 'org1'
        # and 'org1' are visible in the django-filters select options
        self.assertContains(response, "book_o1</option>")
        self.assertContains(response, "org1</option>")
        self.assertNotContains(response, "book_o2</option>")
        self.assertNotContains(response, "org2</option>")
        self.assertNotContains(response, "default</option>")
        self.assertNotContains(response, "lib1</option>")
        self.assertNotContains(response, "lib2</option>")

    def test_django_filters_related_organization_field(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        book_org1 = self._create_book(name="book_o1", organization=org1)
        book_org2 = self._create_book(name="book_o2", organization=org2)
        lib1 = self._create_library(name="lib1", book=book_org1)
        self._create_library(name="lib2", book=book_org2)
        operator = self._get_operator()
        self._create_org_user(user=operator, is_admin=True, organization=org1)
        token = self._obtain_auth_token(operator)
        # The 'LibraryListFilter' field includes
        # related organization field ('book__organization')
        url = reverse("test_library_list")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(response.data[0]["id"], lib1.id)
        self.assertEqual(len(response.data), 1)
        # ensure that only the 'books' belonging to 'org1'
        # and 'org1' are visible in the django-filters select options
        self.assertContains(response, "book_o1</option>")
        self.assertContains(response, "org1</option>")
        self.assertNotContains(response, "book_o2</option>")
        self.assertNotContains(response, "org2</option>")
        self.assertNotContains(response, "default</option>")
        self.assertNotContains(response, "lib1</option>")
        self.assertNotContains(response, "lib2</option>")
        # Now ensure that filtering with the
        # related organization field is properly working or not
        response = self.client.get(
            url, {"book__organization": org1.pk}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self.assertEqual(response.data[0]["id"], lib1.id)
        self.assertEqual(len(response.data), 1)
        response = self.client.get(
            url, {"book__organization": org2.pk}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        err = "That choice is not one of the available choices"
        self.assertEqual(response.status_code, 400)
        self.assertIn(err, str(response.data["book__organization"][0]))

    def test_django_filters_by_org_membership(self):
        operator = self._get_operator()
        self._create_org_user(user=operator, organization=self._get_org("org_a"))
        token = self._obtain_auth_token(operator)
        url = reverse("test_shelf_list_member_view")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        self._assert_django_filters_shelf_options(response, self.shelf_a, self.shelf_b)

    def test_django_filters_by_org_managed(self):
        operator = self._get_operator()
        self._create_org_user(
            user=self._get_user(), is_admin=True, organization=self._get_org("org_a")
        )
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token(operator)
        url = reverse("test_shelf_list_manager_view")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self._assert_django_filters_shelf_options(response, self.shelf_a, self.shelf_b)

    def test_django_filters_by_org_owned(self):
        operator = self._get_operator()
        self._create_org_user(
            user=operator, is_admin=True, organization=self._get_org("org_a")
        )
        token = self._obtain_auth_token()
        url = reverse("test_shelf_list_owner_view")
        response = self.client.get(
            url, {"format": "api"}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        self._assert_django_filters_shelf_options(response, self.shelf_a, self.shelf_b)

    def test_partial_nested_rejection_does_not_create_shelf(self):
        class Wrapper(FilterSerializerByOrgManaged, serializers.Serializer):
            organization = serializers.PrimaryKeyRelatedField(
                queryset=load_model("openwisp_users", "Organization").objects.all()
            )
            book = BookWithNestedShelfSerializer()

        class Parent(serializers.Serializer):
            wrapper = Wrapper()

        org = self._get_org("org_a")
        user = self._create_administrator()
        self._create_org_user(user=user, is_admin=True, organization=org)
        serializer = Parent(
            data={
                "wrapper": {
                    "book": {
                        "name": "nested-book",
                        "author": "author",
                        "organization": str(org.pk),
                        "shelf": {"name": "unexpected", "organization": str(org.pk)},
                    }
                }
            },
            partial=True,
            context={"request": SimpleNamespace(user=user, method="PATCH")},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["wrapper"]["organization"][0].code, "required"
        )
        self.assertFalse(Shelf.objects.filter(name="unexpected").exists())
        data = serializer.initial_data["wrapper"]
        for method in ("POST", "PUT"):
            with self.subTest(method=method):
                serializer = Wrapper(
                    data=data,
                    context={"request": SimpleNamespace(user=user, method=method)},
                )
                self.assertFalse(serializer.is_valid())
                self.assertEqual(serializer.errors["organization"][0].code, "required")
                self.assertFalse(Shelf.objects.filter(name="unexpected").exists())

    def test_superuser_cannot_create_nested_shelf_in_disabled_organization(self):
        org = self._get_org("org_a")
        disabled_org = self._create_org(name="disabled-org", is_active=False)
        token = self._obtain_auth_token(self._get_admin())
        response = self.client.post(
            reverse("test_book_nested_shelf"),
            {
                "shelf": {
                    "name": "disabled-shelf",
                    "organization": disabled_org.pk,
                },
                "name": "disabled-book",
                "author": "test-author",
                "organization": org.pk,
            },
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="disabled-shelf").exists(), False)
        self.assertEqual(Book.objects.filter(name="disabled-book").exists(), False)


class TestSerializerOrganizationField(SimpleTestCase):
    def test_organization_default(self):
        user = SimpleNamespace(
            is_anonymous=False,
            is_superuser=False,
            organizations_dict={},
            organizations_managed=[],
            organizations_owned=[],
        )
        for mixin in (
            FilterSerializerByOrgMembership,
            FilterSerializerByOrgManaged,
            FilterSerializerByOrgOwned,
        ):

            class TemplateSerializer(mixin, serializers.ModelSerializer):
                class Meta:
                    model = Template
                    fields = ("organization",)
                    # DRF 3.16+ supplies this default for nullable fields in
                    # multi-field uniqueness constraints.
                    extra_kwargs = {"organization": {"default": None}}

            for is_superuser in (False, True):
                user.is_superuser = is_superuser

                with self.subTest(
                    mixin=mixin.__name__, superuser=is_superuser, method="PUT"
                ):
                    serializer = TemplateSerializer(
                        instance=Template(),
                        data={},
                        context={"request": SimpleNamespace(user=user, method="PUT")},
                    )
                    self.assertFalse(
                        serializer.is_valid(),
                        "A full update must require an explicit organization.",
                    )
                    self.assertEqual(
                        serializer.errors["organization"][0].code, "required"
                    )
                    self.assertIs(
                        serializer.fields["organization"].default, serializers.empty
                    )

                with self.subTest(
                    mixin=mixin.__name__, superuser=is_superuser, method="PATCH"
                ):
                    serializer = TemplateSerializer(
                        instance=Template(),
                        data={},
                        partial=True,
                        context={"request": SimpleNamespace(user=user, method="PATCH")},
                    )
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                    self.assertNotIn("organization", serializer.validated_data)

    def test_nested_organization_uses_request_context(self):
        user = SimpleNamespace(
            is_anonymous=False, is_superuser=False, organizations_managed=[]
        )
        request = SimpleNamespace(user=user)
        serializer = BookWithNestedShelfSerializer(context={"request": request})
        organization = serializer.fields["shelf"].fields["organization"]
        self.assertTrue(
            organization.required,
            "The nested serializer must require an explicit organization.",
        )
        self.assertFalse(organization.allow_null)
        self.assertIs(organization.default, serializers.empty)

    def test_nested_organization_on_partial_write(self):
        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            class Meta:
                model = Shelf
                fields = ("name", "organization")

        class NestedShelfSerializer(serializers.Serializer):
            shelf = ShelfSerializer()

            def get_fields(self):
                fields = super().get_fields()
                # The rule applies even when the parent will update, not replace,
                # the existing nested object.
                fields["shelf"].instance = self.instance.shelf
                return fields

        user = SimpleNamespace(
            is_anonymous=False, is_superuser=False, organizations_managed=[]
        )
        request = SimpleNamespace(user=user, method="PATCH")
        context = {"request": request}

        for parent in (Book(), Book(shelf=Shelf(name="Original"))):
            with self.subTest(existing_shelf=parent.shelf is not None):
                serializer = NestedShelfSerializer(
                    parent,
                    data={"shelf": {"name": "Renamed"}},
                    partial=True,
                    context=context,
                )
                self.assertFalse(serializer.is_valid())
                self.assertEqual(
                    serializer.errors["shelf"]["organization"][0].code, "required"
                )

        with self.subTest("PATCH does not include the shelf"):
            serializer = NestedShelfSerializer(
                Book(shelf=Shelf()), data={}, partial=True, context=context
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertNotIn("shelf", serializer.validated_data)

        with self.subTest("Bulk PATCH"):
            serializer = ShelfSerializer(
                [Shelf(name="Original")],
                data=[{"name": "Renamed"}],
                many=True,
                partial=True,
                context=context,
            )
            self.assertFalse(serializer.is_valid())
            self.assertEqual(serializer.errors[0]["organization"][0].code, "required")

        with self.subTest("Invalid nested input"):
            serializer = NestedShelfSerializer(
                Book(), data={"shelf": 1}, partial=True, context=context
            )
            self.assertFalse(serializer.is_valid())
            self.assertEqual(
                serializer.errors["shelf"]["non_field_errors"][0].code, "invalid"
            )

        with self.subTest("Superuser explicitly chooses a shared shelf"):
            user.is_superuser = True
            serializer = NestedShelfSerializer(
                Book(),
                data={"shelf": {"name": "Shared", "organization": None}},
                partial=True,
                context=context,
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertIsNone(serializer.validated_data["shelf"]["organization"])
