import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase
from django.urls import reverse
from rest_framework import serializers
from rest_framework.generics import (
    ListAPIView,
    ListCreateAPIView,
    RetrieveUpdateAPIView,
)
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView
from swapper import load_model

from openwisp_users.api.mixins import (
    FilterByOrganizationManaged,
    FilterByParentManaged,
    FilterSerializerByOrgManaged,
    ProtectedAPIMixin,
)
from openwisp_users.api.permissions import DisabledOrgReadOnly
from openwisp_users.api.throttling import AuthRateThrottle

from ..models import Bio, Book, Config, Shelf, Tag, Template
from ..serializers import BookManagerSerializer
from ..views import TemplateDetailView, TemplateDisabledOrgWriteAllowedDetailView
from .mixins import TestMultitenancyMixin

User = get_user_model()
Group = load_model("openwisp_users", "Group")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")


class TestPermissionClasses(TestMultitenancyMixin, TestCase):
    def setUp(self):
        self._original_rate = AuthRateThrottle.rate
        self.addCleanup(setattr, AuthRateThrottle, "rate", self._original_rate)
        AuthRateThrottle.rate = None
        self.template_model = Template
        self.member_url = reverse("test_api_member_view")
        self.manager_url = reverse("test_api_manager_view")
        self.owner_url = reverse("test_api_owner_view")

    def test_operator_none(self):
        self._get_operator()
        token = self._obtain_auth_token()
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.subTest("Organization Member"):
            response = self.client.get(self.member_url, **auth)
            self.assertEqual(response.status_code, 403)
        with self.subTest("Organization Manager"):
            response = self.client.get(self.manager_url, **auth)
            self.assertEqual(response.status_code, 403)
        with self.subTest("Organization Owner"):
            response = self.client.get(self.owner_url, **auth)
            self.assertEqual(response.status_code, 403)

    def test_operator_member(self):
        operator = self._get_operator()
        self._create_org_user(user=operator)
        token = self._obtain_auth_token()
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.subTest("Organization Member"):
            response = self.client.get(self.member_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Manager"):
            response = self.client.get(self.manager_url, **auth)
            self.assertEqual(response.status_code, 403)
        with self.subTest("Organization Owner"):
            response = self.client.get(self.owner_url, **auth)
            self.assertEqual(response.status_code, 403)

    def test_operator_manager(self):
        operator = self._get_operator()
        # First user is automatically owner, so created dummy
        # user to keep operator as manager only.
        self._create_org_user(user=self._get_user(), is_admin=True)
        self._create_org_user(user=operator, is_admin=True)
        token = self._obtain_auth_token()
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.subTest("Organization Member"):
            response = self.client.get(self.member_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Manager"):
            response = self.client.get(self.manager_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Owner"):
            response = self.client.get(self.owner_url, **auth)
            self.assertEqual(response.status_code, 403)

    def test_operator_owner(self):
        operator = self._get_operator()
        # First user is automatically owner
        self._create_org_user(user=operator, is_admin=True)
        token = self._obtain_auth_token()
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.subTest("Organization Member"):
            response = self.client.get(self.member_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Manager"):
            response = self.client.get(self.manager_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Owner"):
            response = self.client.get(self.owner_url, **auth)
            self.assertEqual(response.status_code, 200)

    def test_superuser(self):
        admin = self._get_admin()
        token = self._obtain_auth_token(username=admin)
        self.client.force_login(admin)
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.subTest("Organization Member"):
            response = self.client.get(self.member_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Manager"):
            response = self.client.get(self.manager_url, **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Organization Owner"):
            response = self.client.get(self.owner_url, **auth)
            self.assertEqual(response.status_code, 200)

    def test_base_org_perm_fails(self):
        admin = self._get_operator()
        token = self._obtain_auth_token(username=admin)
        self.client.force_login(admin)
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        base_org_permissions_url = reverse("test_base_org_permission_view")
        with self.assertRaises(NotImplementedError) as error:
            self.client.get(base_org_permissions_url, **auth)
        self.assertIn("Please use one of the child classes", str(error.exception))

    def test_organization_field_with_parent(self):
        operator = self._get_operator()
        self._create_org_user(user=operator)
        token = self._obtain_auth_token()
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        response = self.client.get(reverse("test_organization_field_view"), **auth)
        self.assertEqual(response.status_code, 200)

    def test_organization_field_with_errored_parent(self):
        operator = self._get_operator()
        self._create_org_user(user=operator)
        token = self._obtain_auth_token()
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.assertRaises(AttributeError) as error:
            self.client.get(reverse("test_error_field_view"), **auth)
        self.assertIn("Organization not found", str(error.exception))

    def _get_auth_template(self, user, org1):
        OrganizationUser.objects.create(user=user, organization=org1, is_admin=True)
        self.client.force_login(user)
        token = self._obtain_auth_token(user)
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        t1 = self._create_template(organization=org1)
        return (auth, t1)

    def test_view_permission_with_operator(self):
        user = self._get_user()
        operator_group = Group.objects.filter(name="Operator")
        user.groups.set(operator_group)
        org1 = self._get_org()
        auth, t1 = self._get_auth_template(user, org1)
        with self.subTest("Get Template List"):
            response = self.client.get(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, 403)
        with self.subTest("Get Template Detail"):
            response = self.client.get(
                reverse("test_template_detail", args=[t1.pk]), **auth
            )
            self.assertEqual(response.status_code, 403)

    def test_view_permission_with_administrator(self):
        user = self._get_user()
        administrator_group = Group.objects.get(name="Administrator")
        change_perm = Permission.objects.get(codename="change_template")
        administrator_group.permissions.set([])
        administrator_group.permissions.add(change_perm)
        user.groups.add(administrator_group)
        org1 = self._get_org()
        auth, t1 = self._get_auth_template(user, org1)
        with self.subTest("Get Template List"):
            response = self.client.get(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Get Template Detail"):
            response = self.client.get(
                reverse("test_template_detail", args=[t1.pk]), **auth
            )
            self.assertEqual(response.status_code, 200)
        permissions = administrator_group.permissions.values_list("codename", flat=True)
        self.assertFalse("view_template" in permissions)
        self.assertTrue("change_template" in permissions)

    def test_view_permission_with_operator_having_view_perm(self):
        user = self._get_user()
        operator_group = Group.objects.get(name="Operator")
        view_perm = Permission.objects.filter(codename="view_template")
        operator_group.permissions.set(view_perm)
        user.groups.add(operator_group)
        org1 = self._get_org()
        auth, t1 = self._get_auth_template(user, org1)
        with self.subTest("Get Template List"):
            response = self.client.get(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Get Template Detail"):
            response = self.client.get(
                reverse("test_template_detail", args=[t1.pk]), **auth
            )
            self.assertEqual(response.status_code, 200)
        with self.subTest("Change Template Detail"):
            data = {"name": "change-template"}
            response = self.client.patch(
                reverse("test_template_detail", args=[t1.pk]), data, **auth
            )
            self.assertEqual(response.status_code, 403)
        with self.subTest("Delete Template"):
            response = self.client.delete(
                reverse("test_template_detail", args=[t1.pk]), **auth
            )
            self.assertEqual(response.status_code, 403)

    def test_view_django_model_permission_with_view_perm(self):
        user = self._get_user()
        user_permissions = Permission.objects.filter(codename="view_template")
        user.user_permissions.add(*user_permissions)
        user.organizations_dict  # force caching
        org1 = self._get_org()
        auth, t1 = self._get_auth_template(user, org1)
        with self.subTest("Get Template List"):
            response = self.client.get(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Get Template Detail"):
            response = self.client.get(
                reverse("test_template_detail", args=[t1.pk]), **auth
            )
            self.assertEqual(response.status_code, 200)

    def test_view_django_model_permission_with_change_perm(self):
        user = self._get_user()
        user_permissions = Permission.objects.filter(codename="change_template")
        user.user_permissions.add(*user_permissions)
        user.organizations_dict  # force caching
        org1 = self._get_org()
        auth, t1 = self._get_auth_template(user, org1)
        with self.subTest("Get Template List"):
            response = self.client.get(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, 200)
        with self.subTest("Get Template Detail"):
            response = self.client.get(
                reverse("test_template_detail", args=[t1.pk]), **auth
            )
            self.assertEqual(response.status_code, 200)

    def _test_access_shared_object(
        self, token, expected_templates_count=1, expected_status_codes={}
    ):
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        template = self._create_template(organization=None)

        with self.subTest("Test listing templates"):
            response = self.client.get(reverse("test_template_list"), **auth)
            data = response.data.copy()
            # Only check "templates" in response.
            if isinstance(data, dict):
                data.pop("detail", None)
            self.assertEqual(response.status_code, expected_status_codes["list"])
            self.assertEqual(len(data), expected_templates_count)

        with self.subTest("Test creating template"):
            response = self.client.post(
                reverse("test_template_list"),
                data={"name": "Test Template", "organization": None},
                content_type="application/json",
                **auth,
            )
            self.assertEqual(response.status_code, expected_status_codes["create"])
            if expected_status_codes["create"] == 400:
                self.assertEqual(
                    str(response.data["organization"][0]), "This field may not be null."
                )

        with self.subTest("Test retreiving template"):
            response = self.client.get(
                reverse("test_template_detail", args=[template.id]), **auth
            )
            self.assertEqual(response.status_code, expected_status_codes["retrieve"])

        with self.subTest("Test updating template"):
            response = self.client.put(
                reverse("test_template_detail", args=[template.id]),
                data={"name": "Name changed", "organization": None},
                content_type="application/json",
                **auth,
            )
            self.assertEqual(response.status_code, expected_status_codes["update"])

        with self.subTest("Test deleting template"):
            response = self.client.delete(
                reverse("test_template_detail", args=[template.id]), **auth
            )
            self.assertEqual(response.status_code, expected_status_codes["delete"])

        with self.subTest("Test HEAD and OPTION methods"):
            response = self.client.head(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, expected_status_codes["head"])

            response = self.client.options(reverse("test_template_list"), **auth)
            self.assertEqual(response.status_code, expected_status_codes["option"])

    def test_superuser_access_shared_object(self):
        superuser = self._get_admin()
        token = self._obtain_auth_token(username=superuser)
        self._test_access_shared_object(
            token,
            expected_status_codes={
                "create": 201,
                "list": 200,
                "retrieve": 200,
                "update": 200,
                "delete": 204,
                "head": 200,
                "option": 200,
            },
        )

    def test_org_manager_access_shared_object(self):
        org_manager = self._create_administrator()
        token = self._obtain_auth_token(username=org_manager)
        # First user is automatically owner, so created dummy
        # user to keep operator as manager only.
        self._create_org_user(user=self._get_user(), is_admin=True)
        self._create_org_user(user=org_manager, is_admin=True)
        self._test_access_shared_object(
            token,
            expected_status_codes={
                "create": 400,
                "list": 200,
                "retrieve": 200,
                "update": 403,
                "delete": 403,
                "head": 200,
                "option": 200,
            },
        )

    def test_org_owner_access_shared_object(self):
        # The first admin of an organization automatically
        # becomes organization owner.
        org_owner = self._create_administrator(organizations=[self._get_org()])
        token = self._obtain_auth_token(username=org_owner)
        self._test_access_shared_object(
            token,
            expected_status_codes={
                "create": 400,
                "list": 200,
                "retrieve": 200,
                "update": 403,
                "delete": 403,
                "head": 200,
                "option": 200,
            },
        )

    def test_org_user_access_shared_object(self):
        # The test uses a user with operator permissions,
        # because Django's model permission will deny permissions
        # to the view and this test won't test "shared object" permissions.
        user = self._create_administrator()
        token = self._obtain_auth_token(username=user)
        self._create_org_user(user=user, is_admin=False)
        self._test_access_shared_object(
            token,
            expected_templates_count=0,
            expected_status_codes={
                "create": 400,
                "list": 200,
                "retrieve": 404,
                "update": 404,
                "delete": 404,
                "head": 200,
                "option": 200,
            },
        )

    def test_bare_protected_api_mixin_view_blocks_disabled_org_write(self):
        org = self._get_org()
        template = self._create_template(organization=org)
        org.is_active = False
        org.save()
        admin = self._get_admin()
        token = self._obtain_auth_token(username=admin)
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        detail_url = reverse("test_protected_template_detail", args=[template.pk])
        self._test_disabled_org_api_update(
            detail_url,
            auth,
            {"name": "renamed"},
            template,
            error_contains=str(DisabledOrgReadOnly.message),
        )
        self._test_disabled_org_api_retrieve(detail_url, auth)

    def test_disabled_org_read_only_permission(self):
        org = self._get_org()
        template = self._create_template(organization=org)
        org.is_active = False
        org.save()
        admin = self._get_admin()
        token = self._obtain_auth_token(username=admin)
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        detail_url = reverse("test_template_detail", args=[template.pk])
        allowed_url = reverse(
            "test_template_disabled_org_write_allowed_detail", args=[template.pk]
        )
        self._test_disabled_org_api_update(
            detail_url,
            auth,
            {"name": "renamed"},
            template,
            error_contains=str(DisabledOrgReadOnly.message),
        )
        self._test_disabled_org_api_retrieve(detail_url, auth)

        with self.subTest("opt-out view allows write"):
            response = self.client.put(
                allowed_url,
                data={"name": "renamed", "organization": str(org.pk)},
                content_type="application/json",
                **auth,
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("manager update keeps the disabled organization"):

            class ManagerAllowedTemplateDetailView(
                TemplateDisabledOrgWriteAllowedDetailView
            ):
                permission_classes = ()

                def get_queryset(self):
                    return Template.objects.all()

            manager = self._create_administrator()
            request = APIRequestFactory().put(
                "/",
                {"name": "renamed", "organization": str(org.pk)},
                format="json",
            )
            force_authenticate(request, user=manager)
            response = ManagerAllowedTemplateDetailView.as_view()(
                request, pk=template.pk
            )
            self.assertEqual(response.status_code, 200)
            template.refresh_from_db()
            self.assertEqual(template.organization_id, org.pk)

        with self.subTest("shared object unaffected"):
            shared_template = self._create_template(
                name="shared-template", organization=None
            )
            shared_url = reverse("test_template_detail", args=[shared_template.pk])
            response = self.client.put(
                shared_url,
                data={"name": "shared-renamed", "organization": None},
                content_type="application/json",
                **auth,
            )
            self.assertEqual(response.status_code, 200)

        with self.subTest("DELETE allowed"):
            response = self.client.delete(detail_url, **auth)
            self.assertEqual(response.status_code, 204)

    def test_disabled_org_api_crud_by_manager_and_superuser(self):
        org = self._create_org(name="api-mixin-org-both")
        template = self._create_template(name="t-both", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_api_crud(
            template,
            detail_url=reverse("test_template_detail", args=[template.pk]),
            list_url=reverse("test_template_list"),
            create_payload={"name": "t-both-new", "organization": str(org.pk)},
            update_payload={"name": "t-both-upd"},
            org_admin_expected={
                "list": {"status": 200, "object_present": False},
                "retrieve": {"status": 404},
                "create": {
                    "status": 400,
                    "error_field": "organization",
                    "error_contains": "does not exist or is disabled",
                },
                "update": {"status": 404, "unchanged": True},
                "delete": {"status": 404, "exists_after": True},
            },
        )

    def test_disabled_org_api_crud_session_auth(self):
        org = self._create_org(name="api-mixin-org-session")
        template = self._create_template(name="t-sess", organization=org)
        org.is_active = False
        org.save()
        self._test_disabled_org_api_crud(
            template,
            detail_url=reverse("test_protected_template_detail", args=[template.pk]),
            roles=("superuser",),
            operations=("retrieve", "update"),
            update_payload={"name": "t-sess-upd"},
            auth_mechanism="session",
        )

    def test_disabled_org_api_crud_opt_out_override(self):
        org = self._create_org(name="api-mixin-org-optout")
        template = self._create_template(name="t-optout", organization=org)
        detail_url = reverse("test_template_detail", args=[template.pk])
        allowed_url = reverse(
            "test_template_disabled_org_write_allowed_detail", args=[template.pk]
        )
        org.is_active = False
        org.save()
        self._test_disabled_org_api_crud(
            template,
            detail_url=detail_url,
            roles=("superuser",),
            operations=("retrieve", "update"),
            update_payload={"name": "renamed"},
        )
        self._test_disabled_org_api_crud(
            template,
            detail_url=allowed_url,
            roles=("superuser",),
            operations=("update",),
            update_payload={"name": "t-optout-up", "organization": str(org.pk)},
            superuser_expected={"update": {"status": 200, "unchanged": False}},
        )
        template.refresh_from_db()
        self.assertEqual(template.name, "t-optout-up")

    def test_organization_field_excludes_disabled_org(self):
        disabled_org = self._create_org(name="disabled-org", is_active=False)
        admin = self._get_admin()
        token = self._obtain_auth_token(username=admin)
        auth = dict(HTTP_AUTHORIZATION=f"Bearer {token}")
        response = self.client.post(
            reverse("test_template_list"),
            data={"name": "t1", "organization": str(disabled_org.pk)},
            content_type="application/json",
            **auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "does not exist or is disabled", str(response.data["organization"][0])
        )
        self.assertEqual(self.template_model.objects.filter(name="t1").count(), 0)

    def test_fk_field_excludes_disabled_org_for_superuser(self):
        active_org = self._create_org(name="active-fk-org")
        disabled_org = self._create_org(name="disabled-fk-org", is_active=False)
        admin = self._get_admin()
        shelf_active = Shelf(name="shelf-active", organization=active_org)
        shelf_active.full_clean()
        shelf_active.save()
        shelf_disabled = Shelf(name="shelf-disabled", organization=disabled_org)
        shelf_disabled.full_clean()
        shelf_disabled.save()
        request = APIRequestFactory().get("/")
        request.user = admin
        serializer = BookManagerSerializer(context={"request": request})
        shelf_pks = set(
            serializer.fields["shelf"].queryset.values_list("pk", flat=True)
        )
        self.assertIn(shelf_active.pk, shelf_pks)
        self.assertNotIn(shelf_disabled.pk, shelf_pks)

    def test_many_relation_excludes_disabled_org(self):
        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            class Meta:
                model = Shelf
                fields = ("name", "organization", "tags")

        class ShelfCreateView(ListCreateAPIView):
            queryset = Shelf.objects.all()
            serializer_class = ShelfSerializer
            permission_classes = ()

        active_org = self._create_org(name="tag-active")
        disabled_org = self._create_org(name="tag-disabled", is_active=False)
        active_tag = Tag.objects.create(name="active", organization=active_org)
        disabled_tag = Tag.objects.create(name="disabled", organization=disabled_org)
        shared_tag = Tag.objects.create(name="shared", organization=None)
        request = APIRequestFactory().post("/")
        request.user = self._get_admin()
        serializer = ShelfSerializer(context={"request": request})
        available = serializer.fields["tags"].child_relation.queryset.all()
        self.assertEqual(set(available), {active_tag, shared_tag})
        self.assertNotIn(disabled_tag, available)
        view = ShelfCreateView.as_view()

        def create_shelf(data):
            request = APIRequestFactory().post("/", data, format="json")
            force_authenticate(request, user=self._get_admin())
            return view(request)

        response = create_shelf(
            {
                "name": "rejected",
                "organization": str(active_org.pk),
                "tags": [str(disabled_tag.pk)],
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="rejected").count(), 0)
        response = create_shelf(
            {
                "name": "accepted",
                "organization": str(active_org.pk),
                "tags": [str(active_tag.pk), str(shared_tag.pk)],
            }
        )
        self.assertEqual(response.status_code, 201)
        shelf = Shelf.objects.get(name="accepted")
        self.assertEqual(set(shelf.tags.all()), {active_tag, shared_tag})

    def test_nested_many_restricts_organizations(self):
        class ParentSerializer(serializers.Serializer):
            books = BookManagerSerializer(many=True)

        class ParentView(APIView):
            permission_classes = ()

            def post(self, request):
                serializer = ParentSerializer(
                    data=request.data, context={"request": request}
                )
                serializer.is_valid(raise_exception=True)
                shelf = Shelf.objects.create(
                    name="nested-parent", organization=active_org
                )
                for book_data in serializer.validated_data["books"]:
                    Book.objects.create(shelf=shelf, **book_data)
                return Response(status=201)

        active_org = self._create_org(name="nested-managed")
        unmanaged_org = self._create_org(name="nested-unmanaged")
        disabled_org = self._create_org(name="nested-disabled", is_active=False)
        manager = self._create_administrator(organizations=[active_org])
        view = ParentView.as_view()
        valid_book = {
            "name": "managed-book",
            "author": "author",
            "organization": str(active_org.pk),
        }
        with self.subTest("API rejects an unmanaged organization"):
            request = APIRequestFactory().post(
                "/",
                {
                    "books": [
                        valid_book,
                        {
                            "name": "nested-book",
                            "author": "author",
                            "organization": str(unmanaged_org.pk),
                        },
                    ]
                },
                format="json",
            )
            force_authenticate(request, user=manager)
            response = view(request)
            self.assertEqual(response.status_code, 400)
            self.assertIn("organization", response.data["books"][1])
        with self.subTest("API rejects a disabled organization"):
            request = APIRequestFactory().post(
                "/",
                {
                    "books": [
                        valid_book,
                        {
                            "name": "nested-book",
                            "author": "author",
                            "organization": str(disabled_org.pk),
                        },
                    ]
                },
                format="json",
            )
            force_authenticate(request, user=manager)
            response = view(request)
            self.assertEqual(response.status_code, 400)
            self.assertIn("organization", response.data["books"][1])
        self.assertEqual(Shelf.objects.filter(name="nested-parent").count(), 0)
        self.assertEqual(
            Book.objects.filter(name__in=("managed-book", "nested-book")).count(), 0
        )

    def test_nested_many_relation_filters_do_not_accumulate(self):
        class ParentSerializer(serializers.Serializer):
            books = BookManagerSerializer(many=True)

        organization = self._create_org(name="nested-filter-org")
        shelf = Shelf.objects.create(name="nested-shelf", organization=organization)
        manager = self._create_administrator(organizations=[organization])
        for user in (self._get_admin(), manager):
            with self.subTest(user=user.username):
                request = APIRequestFactory().post("/")
                request.user = user
                queries = []
                for count in (1, 10):
                    serializer = ParentSerializer(
                        data={
                            "books": [
                                {
                                    "name": f"book-{index}",
                                    "author": "author",
                                    "organization": str(organization.pk),
                                    "shelf": str(shelf.pk),
                                }
                                for index in range(count)
                            ]
                        },
                        context={"request": request},
                    )
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                    fields = serializer.fields["books"].child.fields
                    queries.append(
                        {
                            name: fields[name].queryset.query.sql_with_params()
                            for name in ("organization", "shelf")
                        }
                    )
                self.assertEqual(
                    queries[0],
                    queries[1],
                    "Relation restrictions must not grow with the number of items",
                )

    def test_disabled_org_read_only_denies_on_misconfigured_field(self):
        class BrokenOrgFieldTemplateDetailView(TemplateDetailView):
            # A bad relation path must fail closed to avoid granting write access.
            organization_field = "nonexistent_field"

        org = self._get_org()
        template = self._create_template(organization=org, name="original-name")
        admin = self._get_admin()
        token = self._obtain_auth_token(username=admin)
        request = RequestFactory().put(
            "/",
            data=json.dumps({"name": "renamed"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        with patch("openwisp_users.api.permissions.logger.exception") as logger:
            response = BrokenOrgFieldTemplateDetailView.as_view()(
                request, pk=template.pk
            )
        logger.assert_called_once_with(
            "Invalid organization_field %r on %s",
            "nonexistent_field",
            "BrokenOrgFieldTemplateDetailView",
        )
        response.render()
        self.assertEqual(response.status_code, 403)
        template.refresh_from_db()
        self.assertEqual(template.name, "original-name")

    def test_disabled_org_read_only_select_related_valid_field(self):
        org = self._get_org()
        self._create_template(organization=org)
        admin = self._get_admin()
        request = APIRequestFactory().get("/")
        request.user = admin
        view = TemplateDetailView()
        view.request = request
        queryset = view.get_queryset()
        self.assertIn("organization", queryset.query.select_related)

    def test_invalid_select_related_organization_paths_are_skipped(self):
        class ManyToManyOrganizationView(FilterByOrganizationManaged, ListAPIView):
            queryset = Shelf.objects.all()
            organization_field = "tags"

        class ManyToManyParentView(FilterByParentManaged, ListAPIView):
            queryset = Shelf.objects.all()
            organization_field = "tags"

            def get_parent_queryset(self):
                return Shelf.objects.all()

        org = self._get_org()
        shelf = Shelf(name="m2m-lookup-shelf", organization=org)
        shelf.full_clean()
        shelf.save()
        admin = self._get_admin()
        request = APIRequestFactory().get("/")
        request.user = admin
        for view_class in (ManyToManyOrganizationView, ManyToManyParentView):
            with self.subTest(view=view_class.__name__):
                view = view_class()
                view.request = request
                self.assertEqual(list(view.get_queryset()), [shelf])

    def test_template_organization_required(self):
        org = self._get_org()
        manager = self._create_administrator(organizations=[org])
        for user in (manager, self._get_admin()):
            token = self._obtain_auth_token(username=user)
            auth = {
                "HTTP_AUTHORIZATION": f"Bearer {token}",
                "content_type": "application/json",
            }
            template = self._create_template(organization=org)
            detail = reverse("test_template_detail", args=[template.pk])
            for method, url in (
                ("POST", reverse("test_template_list")),
                ("PUT", detail),
            ):
                with self.subTest(method=method, superuser=user.is_superuser):
                    response = getattr(self.client, method.lower())(
                        url, {"name": "updated"}, **auth
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.data["organization"][0].code, "required")
                    self.assertFalse(Template.objects.filter(name="updated").exists())

            # PATCH can omit the organization when updating a non-nested object.
            with self.subTest(method="PATCH", superuser=user.is_superuser):
                response = self.client.patch(detail, {"name": "renamed"}, **auth)
                self.assertEqual(response.status_code, 200)
                template.refresh_from_db()
                self.assertEqual(template.organization_id, org.pk)
                self.assertEqual(template.name, "renamed")

    def test_dynamic_organization_queryset_rejects_disabled_organization(self):
        class OrganizationSlug(serializers.SlugRelatedField):
            def get_queryset(self):
                return load_model("openwisp_users", "Organization").objects.all()

        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            organization = serializers.PrimaryKeyRelatedField(read_only=True)
            organization_slug = OrganizationSlug(
                source="organization", slug_field="slug", allow_null=True
            )

            class Meta:
                model = Shelf
                fields = ("name", "organization", "organization_slug")

        class ShelfView(ListCreateAPIView):
            serializer_class = ShelfSerializer
            queryset = Shelf.objects.all()
            permission_classes = ()

        org = self._create_org(name="disabled-slug", is_active=False)
        managed_org = self._create_org(name="managed-slug")
        unmanaged_org = self._create_org(name="unmanaged-slug")
        manager = self._create_administrator(organizations=[managed_org])
        request = APIRequestFactory().post(
            "/", {"name": "forbidden", "organization_slug": org.slug}, format="json"
        )
        force_authenticate(request, user=self._get_admin())
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="forbidden").exists(), False)

        request = APIRequestFactory().post(
            "/",
            {"name": "unmanaged", "organization_slug": unmanaged_org.slug},
            format="json",
        )
        force_authenticate(request, user=manager)
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="unmanaged").exists(), False)

        request = APIRequestFactory().post(
            "/", {"name": "null-manager", "organization_slug": None}, format="json"
        )
        force_authenticate(request, user=manager)
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="null-manager").exists(), False)

        request = APIRequestFactory().post(
            "/", {"name": "null-admin", "organization_slug": None}, format="json"
        )
        force_authenticate(request, user=self._get_admin())
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Shelf.objects.get(name="null-admin").organization, None)

        request = APIRequestFactory().post(
            "/",
            {"name": "managed", "organization_slug": managed_org.slug},
            format="json",
        )
        force_authenticate(request, user=manager)
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Shelf.objects.get(name="managed").organization, managed_org)

    def test_static_organization_alias_respects_manager_scope(self):
        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            organization = serializers.PrimaryKeyRelatedField(read_only=True)
            organization_slug = serializers.SlugRelatedField(
                source="organization",
                slug_field="slug",
                queryset=load_model("openwisp_users", "Organization").objects.all(),
            )

            class Meta:
                model = Shelf
                fields = ("name", "organization", "organization_slug")

        class ShelfView(ListCreateAPIView):
            serializer_class = ShelfSerializer
            queryset = Shelf.objects.all()
            permission_classes = ()

        managed_org = self._create_org(name="managed-static-slug")
        unmanaged_org = self._create_org(name="unmanaged-static-slug")
        disabled_org = self._create_org(name="disabled-static-slug", is_active=False)
        manager = self._create_administrator(organizations=[managed_org])
        request = APIRequestFactory().post(
            "/", {"name": "managed-static", "organization_slug": managed_org.slug}
        )
        force_authenticate(request, user=manager)
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            Shelf.objects.get(name="managed-static").organization, managed_org
        )

        request = APIRequestFactory().post(
            "/", {"name": "admin-static", "organization_slug": managed_org.slug}
        )
        force_authenticate(request, user=self._get_admin())
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            Shelf.objects.get(name="admin-static").organization, managed_org
        )

        request = APIRequestFactory().post(
            "/", {"name": "unmanaged-static", "organization_slug": unmanaged_org.slug}
        )
        force_authenticate(request, user=manager)
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="unmanaged-static").exists(), False)

        request = APIRequestFactory().post(
            "/", {"name": "disabled-static", "organization_slug": disabled_org.slug}
        )
        force_authenticate(request, user=self._get_admin())
        response = ShelfView.as_view()(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Shelf.objects.filter(name="disabled-static").exists(), False)

    def test_disabled_organization_slug_returns_validation_error(self):
        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            organization = serializers.SlugRelatedField(
                slug_field="slug",
                queryset=load_model("openwisp_users", "Organization").objects.all(),
            )

            class Meta:
                model = Shelf
                fields = ("name", "organization")

        disabled_org = self._create_org(name="disabled-slug-field", is_active=False)
        request = APIRequestFactory().post("/")
        request.user = self._get_admin()
        serializer = ShelfSerializer(
            data={"name": "disabled-slug", "organization": disabled_org.slug},
            context={"request": request},
        )
        self.assertEqual(serializer.is_valid(), False)
        self.assertEqual(
            serializer.errors["organization"],
            ["Organization does not exist or is disabled."],
        )

        serializer = ShelfSerializer(
            data={"name": "unknown-slug", "organization": "unknown-organization"},
            context={"request": request},
        )
        self.assertEqual(serializer.is_valid(), False)
        self.assertEqual(
            serializer.errors["organization"],
            ["Organization does not exist or is disabled."],
        )

    def test_superuser_serializer_with_user_relation(self):
        class BioSerializer(FilterSerializerByOrgManaged, serializers.ModelSerializer):
            class Meta:
                model = Bio
                fields = ("website", "organization", "user")

        request = APIRequestFactory().get("/")
        request.user = User(is_superuser=True)
        serializer = BioSerializer(context={"request": request})
        self.assertIn("user", serializer.fields)

    def test_dynamic_related_fields_respect_organization_scope(self):
        class DynamicTagField(serializers.PrimaryKeyRelatedField):
            def get_queryset(self):
                return Tag.objects.all()

        managed = self._create_org(name="dynamic-managed")
        other = self._create_org(name="dynamic-other")
        disabled = self._create_org(name="dynamic-disabled", is_active=False)
        manager = self._create_administrator(organizations=[managed])
        admin = self._get_admin()
        managed_tag = Tag.objects.create(name="managed", organization=managed)
        other_tag = Tag.objects.create(name="other", organization=other)
        disabled_tag = Tag.objects.create(name="disabled", organization=disabled)
        shared_tag = Tag.objects.create(name="shared", organization=None)
        for many in (False, True):

            class ShelfSerializer(
                FilterSerializerByOrgManaged, serializers.ModelSerializer
            ):
                tags = DynamicTagField(many=many)

                class Meta:
                    model = Shelf
                    fields = ("name", "organization", "tags")

            for user, tag, allowed in (
                (manager, managed_tag, True),
                (manager, other_tag, False),
                (manager, disabled_tag, False),
                (manager, shared_tag, False),
                (admin, managed_tag, True),
                (admin, other_tag, True),
                (admin, disabled_tag, False),
                (admin, shared_tag, True),
            ):
                with self.subTest(many=many, user=user, tag=tag):
                    request = APIRequestFactory().post("/")
                    request.user = user
                    serializer = ShelfSerializer(
                        data={
                            "name": "shelf",
                            "organization": str(managed.pk),
                            "tags": [tag.pk] if many else tag.pk,
                        },
                        context={"request": request},
                    )
                    self.assertEqual(serializer.is_valid(), allowed, serializer.errors)
            ShelfSerializer.include_shared = True
            request = APIRequestFactory().post("/")
            request.user = manager
            serializer = ShelfSerializer(
                data={
                    "name": "shelf",
                    "organization": str(managed.pk),
                    "tags": [shared_tag.pk] if many else shared_tag.pk,
                },
                context={"request": request},
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_dynamic_fields_with_declared_queryset_respect_organization_scope(self):
        class DynamicTagField(serializers.PrimaryKeyRelatedField):
            def get_queryset(self):
                return Tag.objects.all()

        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            tags = DynamicTagField(queryset=Tag.objects.all(), many=True)

            class Meta:
                model = Shelf
                fields = ("name", "organization", "tags")

        managed = self._create_org(name="dynamic-declared-managed")
        other = self._create_org(name="dynamic-declared-other")
        disabled = self._create_org(name="dynamic-declared-disabled", is_active=False)
        manager = self._create_administrator(organizations=[managed])
        request = APIRequestFactory().post("/")
        request.user = manager
        for org in (other, disabled):
            with self.subTest(organization=org):
                tag = Tag.objects.create(name=org.name, organization=org)
                serializer = ShelfSerializer(
                    data={
                        "name": "shelf",
                        "organization": str(managed.pk),
                        "tags": [tag.pk],
                    },
                    context={"request": request},
                )
                self.assertFalse(serializer.is_valid())

        class DynamicOrganizationField(serializers.PrimaryKeyRelatedField):
            def get_queryset(self):
                return load_model("openwisp_users", "Organization").objects.all()

        class OrganizationSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            organization = DynamicOrganizationField(
                queryset=load_model("openwisp_users", "Organization").objects.all()
            )

            class Meta:
                model = Shelf
                fields = ("name", "organization")

        for org, allowed in ((managed, True), (other, False), (disabled, False)):
            with self.subTest(organization_field=org):
                serializer = OrganizationSerializer(
                    data={"name": "shelf", "organization": str(org.pk)},
                    context={"request": request},
                )
                self.assertEqual(serializer.is_valid(), allowed, serializer.errors)

    def test_dynamic_org_slug_without_source_allows_managed_organization(self):
        class OrganizationSlug(serializers.SlugRelatedField):
            def get_queryset(self):
                return load_model("openwisp_users", "Organization").objects.all()

        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            organization = serializers.PrimaryKeyRelatedField(read_only=True)
            organization_slug = OrganizationSlug(slug_field="slug", write_only=True)

            class Meta:
                model = Shelf
                fields = ("name", "organization", "organization_slug")

            def validate(self, data):
                data["organization"] = data.pop("organization_slug")
                return super().validate(data)

        managed = self._create_org(name="managed-alias")
        other = self._create_org(name="other-alias")
        disabled = self._create_org(name="disabled-alias", is_active=False)
        manager = self._create_administrator(organizations=[managed])
        request = APIRequestFactory().post("/")
        request.user = manager
        for org, allowed in ((managed, True), (other, False), (disabled, False)):
            with self.subTest(organization=org):
                serializer = ShelfSerializer(
                    data={"name": "shelf", "organization_slug": org.slug},
                    context={"request": request},
                )
                self.assertEqual(serializer.is_valid(), allowed, serializer.errors)
                if allowed:
                    self.assertEqual(serializer.save().organization, org)

    def test_deferred_organization_queryset_remains_usable(self):
        class DeferredTemplateDetailView(TemplateDetailView):
            pass

        organization = self._get_org()
        template = self._create_template(organization=organization)
        for queryset in (
            Template.objects.only("id", "name"),
            Template.objects.defer("organization"),
        ):
            with self.subTest(query=queryset.query.deferred_loading):
                DeferredTemplateDetailView.queryset = queryset
                request = APIRequestFactory().get("/")
                force_authenticate(request, user=self._get_admin())
                response = DeferredTemplateDetailView.as_view()(request, pk=template.pk)
                self.assertEqual(response.status_code, 200)

    def test_static_org_slug_without_source_respects_scope(self):
        class ShelfSerializer(
            FilterSerializerByOrgManaged, serializers.ModelSerializer
        ):
            organization = serializers.PrimaryKeyRelatedField(read_only=True)
            organization_slug = serializers.SlugRelatedField(
                slug_field="slug",
                queryset=load_model("openwisp_users", "Organization").objects.all(),
                write_only=True,
            )

            class Meta:
                model = Shelf
                fields = ("name", "organization", "organization_slug")

            def validate(self, data):
                data["organization"] = data.pop("organization_slug")
                return super().validate(data)

        managed = self._create_org(name="static-managed-alias")
        other = self._create_org(name="static-other-alias")
        disabled = self._create_org(name="static-disabled-alias", is_active=False)
        manager = self._create_administrator(organizations=[managed])
        admin = self._get_admin()
        for user, org, allowed in (
            (manager, managed, True),
            (manager, other, False),
            (manager, disabled, False),
            (admin, managed, True),
            (admin, other, True),
            (admin, disabled, False),
        ):
            with self.subTest(user=user, organization=org):
                request = APIRequestFactory().post("/")
                request.user = user
                serializer = ShelfSerializer(
                    data={"name": "shelf", "organization_slug": org.slug},
                    context={"request": request},
                )
                self.assertEqual(serializer.is_valid(), allowed, serializer.errors)

    def test_dynamic_user_relation_can_use_its_scoped_queryset(self):
        class ManagedUserField(serializers.PrimaryKeyRelatedField):
            def get_queryset(self):
                return User.objects.filter(pk=self.context["request"].user.pk)

        class BioSerializer(FilterSerializerByOrgManaged, serializers.ModelSerializer):
            user = ManagedUserField()

            class Meta:
                model = Bio
                fields = ("website", "organization", "user")

        org = self._create_org(name="managed-user-field")
        manager = self._create_administrator(organizations=[org])
        other = self._create_user(username="other-dynamic-user")
        request = APIRequestFactory().post("/")
        request.user = manager
        for user, allowed in ((manager, True), (other, False)):
            with self.subTest(user=user):
                serializer = BioSerializer(
                    data={"organization": str(org.pk), "user": str(user.pk)},
                    context={"request": request},
                )
                self.assertEqual(serializer.is_valid(), allowed, serializer.errors)

    def test_nullable_parent_update(self):
        class ConfigSerializer(serializers.ModelSerializer):
            class Meta:
                model = Config
                fields = ("name",)

        class ConfigView(ProtectedAPIMixin, RetrieveUpdateAPIView):
            organization_field = "template__organization"
            queryset = Config.objects.all()
            serializer_class = ConfigSerializer

        obj = Config.objects.create(
            name="before", organization=self._get_org(), template=None
        )
        request = APIRequestFactory().patch("/", {"name": "after"})
        force_authenticate(request, user=self._get_admin())
        with patch("openwisp_users.api.permissions.logger.exception"):
            response = ConfigView.as_view()(request, pk=obj.pk)
        self.assertEqual(response.status_code, 200)
        obj.refresh_from_db()
        self.assertEqual(obj.name, "after")
        obj.organization.is_active = False
        obj.organization.save()
        request = APIRequestFactory().patch("/", {"name": "blocked"})
        force_authenticate(request, user=self._get_admin())
        response = ConfigView.as_view()(request, pk=obj.pk)
        self.assertEqual(response.status_code, 403)
        obj.refresh_from_db()
        self.assertEqual(obj.name, "after")

        obj.organization.is_active = True
        obj.organization.save()
        ConfigView.organization_field = "template__misspelled"
        request = APIRequestFactory().patch("/", {"name": "invalid"})
        force_authenticate(request, user=self._get_admin())
        with patch("openwisp_users.api.permissions.logger.exception"):
            response = ConfigView.as_view()(request, pk=obj.pk)
        self.assertEqual(response.status_code, 403)

    def test_nullable_parent_does_not_expose_another_org(self):
        class ConfigSerializer(serializers.ModelSerializer):
            class Meta:
                model = Config
                fields = ("name",)

        class ConfigView(
            ProtectedAPIMixin, FilterByOrganizationManaged, RetrieveUpdateAPIView
        ):
            organization_field = "template__organization"
            queryset = Config.objects.all()
            serializer_class = ConfigSerializer

        class UnfilteredConfigView(ProtectedAPIMixin, RetrieveUpdateAPIView):
            organization_field = "template__organization"
            queryset = Config.objects.all()
            serializer_class = ConfigSerializer

        managed = self._create_org(name="managed-parent")
        other = self._create_org(name="other-parent")
        manager = self._create_administrator(organizations=[managed])
        manager.user_permissions.add(
            *Permission.objects.filter(codename__in=("view_config", "change_config"))
        )
        shared_template = Template.objects.create(name="shared-parent")
        for view, denied in ((ConfigView, 404), (UnfilteredConfigView, 403)):
            for parent in (None, shared_template):
                for org, status in ((managed, 200), (other, denied)):
                    with self.subTest(view=view, organization=org, parent=parent):
                        obj = Config.objects.create(
                            name=org.name, organization=org, template=parent
                        )
                        request = APIRequestFactory().get("/")
                        force_authenticate(request, user=manager)
                        response = view.as_view()(request, pk=obj.pk)
                        self.assertEqual(response.status_code, status)
                        request = APIRequestFactory().patch("/", {"name": "updated"})
                        force_authenticate(request, user=manager)
                        response = view.as_view()(request, pk=obj.pk)
                        self.assertEqual(response.status_code, status)
                        obj.refresh_from_db()
                        self.assertEqual(
                            obj.name, "updated" if status == 200 else org.name
                        )

    def test_nullable_parent_list_does_not_expose_another_org(self):
        class ConfigSerializer(serializers.ModelSerializer):
            class Meta:
                model = Config
                fields = ("name",)

        class ConfigListView(
            ProtectedAPIMixin, FilterByOrganizationManaged, ListAPIView
        ):
            organization_field = "template__organization"
            queryset = Config.objects.all()
            serializer_class = ConfigSerializer

        managed = self._create_org(name="managed-parent-list")
        other = self._create_org(name="other-parent-list")
        manager = self._create_administrator(organizations=[managed])
        manager.user_permissions.add(Permission.objects.get(codename="view_config"))
        shared_template = Template.objects.create(name="shared-list")
        for parent in (None, shared_template):
            for org in (managed, other):
                Config.objects.create(name=org.name, organization=org, template=parent)
        request = APIRequestFactory().get("/")
        force_authenticate(request, user=manager)
        response = ConfigListView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["name"] for item in response.data], [managed.name] * 2)
        request = APIRequestFactory().get("/")
        force_authenticate(request, user=self._get_admin())
        response = ConfigListView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 4)
