from unittest import mock

import django
from allauth.account.models import EmailAddress
from django.contrib import auth
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils.timezone import localdate, timedelta
from swapper import load_model

from openwisp_utils.tests import AssertNumQueriesSubTestMixin

from ... import settings as app_settings
from ...api.serializers import (
    OrganizationUserSerializer,
    OrgUserCustomPrimarykeyRelatedField,
    SuperUserListSerializer,
)
from ..utils import TestOrganizationMixin

Organization = load_model("openwisp_users", "Organization")
User = get_user_model()
Group = load_model("openwisp_users", "Group")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")
OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")


class TestUsersApi(
    AssertNumQueriesSubTestMixin,
    TestOrganizationMixin,
    TestCase,
):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username="administrator", password="admin", email="test@test.org"
        )
        self.client.force_login(user)

    def test_organization_user_is_admin_label(self):
        serializer = OrganizationUserSerializer()
        self.assertEqual(list(serializer.fields), ["organization", "is_admin"])
        self.assertEqual(serializer.fields["is_admin"].label, "Organization manager")

    def test_create_user_rejects_organization_disabled_after_validation(self):
        organization = self._create_org(name="disabled-after-validation")
        data = {
            "username": "late-disabled",
            "email": "late-disabled@example.com",
            "password": "password",
            "organization_users": {
                "is_admin": False,
                "organization": str(organization.pk),
            },
        }
        original_is_valid = SuperUserListSerializer.is_valid

        def disable_after_validation(serializer, **kwargs):
            result = original_is_valid(serializer, **kwargs)
            Organization.objects.filter(pk=organization.pk).update(is_active=False)
            return result

        with mock.patch.object(
            SuperUserListSerializer, "is_valid", disable_after_validation
        ):
            response = self.client.post(
                reverse("users:user_list"), data, content_type="application/json"
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {"__all__": ["Cannot add users to a disabled organization."]},
        )
        self.assertEqual(User.objects.filter(username="late-disabled").count(), 0)
        self.assertEqual(
            OrganizationUser.objects.filter(organization=organization).count(), 0
        )

    # Tests for Organization Model API endpoints
    def test_organization_list_api(self):
        path = reverse("users:organization_list")
        with self.assertNumQueries(3):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 1)

    def test_organization_list_nonsuperuser_api(self):
        user = self._create_user()
        view_perm = Permission.objects.filter(codename="view_organization")
        user.user_permissions.add(*view_perm)
        self.client.force_login(user)
        path = reverse("users:organization_list")
        with self.assertNumQueries(4):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 0)
        self.assertEqual(Organization.objects.count(), 1)

    def test_organization_post_api(self):
        path = reverse("users:organization_list")
        data = {"name": "test-org", "slug": "test-org"}
        # for Django <= 5.2, which calls Field.pre_save() once per insert
        expected_queries = 6 if django.VERSION < (6, 0) else 7
        with self.assertNumQueries(expected_queries):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Organization.objects.count(), 2)

    def test_organization_detail_api(self):
        org1 = self._get_org()
        path = reverse("users:organization_detail", args=(org1.pk,))
        with self.assertNumQueries(3):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)

    def test_organization_detail_nonsuperuser_api(self):
        user = self._create_user()
        view_perm = Permission.objects.filter(codename="view_organization")
        user.user_permissions.add(*view_perm)
        self.client.force_login(user)
        org1 = self._get_org()
        path = reverse("users:organization_detail", args=(org1.pk,))
        with self.assertNumQueries(4):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 404)

    def test_organization_patch_api(self):
        org1 = self._get_org()
        self.assertEqual(org1.name, "test org")
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {
            "name": "test org change",
        }
        # Organization saves include a savepoint and its release for status locking.
        with self.assertNumQueries(8):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["name"], "test org change")

    def test_patch_disabled_organization_api(self):
        org1 = self._get_org()
        org1.is_active = False
        org1.save()
        with self.subTest("field update without re-enabling is rejected"):
            path = reverse("users:organization_detail", args=(org1.pk,))
            data = {"name": "test org change"}
            resposne = self.client.patch(path, data, content_type="application/json")
            self.assertEqual(resposne.status_code, 400)
            org1.refresh_from_db()
            self.assertEqual(org1.name, "test org")

        with self.subTest("re-enable only is allowed"):
            org1 = self._get_org()
            path = reverse("users:organization_detail", args=(org1.pk,))
            data = {"is_active": True}
            resposne = self.client.patch(path, data, content_type="application/json")
            self.assertEqual(resposne.status_code, 200)
            org1.refresh_from_db()
            self.assertTrue(org1.is_active)

        org1.is_active = False
        org1.save()
        with self.subTest("re-enable with field edit is rejected"):
            path = reverse("users:organization_detail", args=(org1.pk,))
            data = {"is_active": True, "name": "renamed while disabled"}
            r = self.client.patch(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 400)
            org1.refresh_from_db()
            self.assertEqual(org1.is_active, False)
            self.assertEqual(org1.name, "test org")

    def test_reenable_disabled_organization_via_put_api(self):
        org1 = self._get_org()
        org1.is_active = False
        org1.save()
        path = reverse("users:organization_detail", args=(org1.pk,))
        # PUT resends unchanged fields, so they must not block re-enabling.
        data = {
            "name": org1.name,
            "is_active": True,
            "slug": org1.slug,
            "description": org1.description,
            "email": org1.email,
            "url": org1.url,
        }
        response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        org1.refresh_from_db()
        self.assertTrue(org1.is_active)

    def test_reenable_disabled_organization_with_existing_owner_via_put_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._get_org()
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        self._create_org_owner(organization_user=org1_user1, organization=org1)
        org1.is_active = False
        org1.save()
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {
            "name": org1.name,
            "is_active": True,
            "slug": org1.slug,
            "description": org1.description,
            "email": org1.email,
            "url": org1.url,
            "owner": {"organization_user": org1_user1.pk},
        }
        response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        org1.refresh_from_db()
        self.assertTrue(org1.is_active)
        self.assertEqual(org1.owner.organization_user_id, org1_user1.pk)

    def test_create_organization_owner_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {"owner": {"organization_user": org1_user1.pk}}
        with self.assertNumQueries(20):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["owner"]["organization_user"], org1_user1.pk)

    def test_remove_organization_owner_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        self._create_org_owner(organization_user=org1_user1, organization=org1)
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {"owner": {"organization_user": ""}}
        with self.assertNumQueries(14):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["owner"], None)

    def test_create_organization_owner_disabled_org_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        org1.is_active = False
        org1.save()
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {"owner": {"organization_user": org1_user1.pk}}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(OrganizationOwner.objects.count(), 0)

    def test_reenable_organization_with_owner_assignment_in_one_request_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        org1.is_active = False
        org1.save()
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {
            "is_active": True,
            "owner": {"organization_user": org1_user1.pk},
        }
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(OrganizationOwner.objects.count(), 0)
        org1.refresh_from_db()
        self.assertFalse(org1.is_active)

    def test_remove_organization_owner_disabled_org_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        self._create_org_owner(organization_user=org1_user1, organization=org1)
        self.assertEqual(OrganizationOwner.objects.count(), 1)
        org1.is_active = False
        org1.save()
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {"owner": {"organization_user": ""}}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["owner"], None)
        self.assertEqual(OrganizationOwner.objects.count(), 0)

    def test_organization_delete_api(self):
        org1 = self._create_org(name="test org 2")
        self.assertEqual(Organization.objects.count(), 2)
        path = reverse("users:organization_detail", args=(org1.pk,))
        r = self.client.delete(path)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(Organization.objects.count(), 1)

    def test_get_organization_for_org_manager(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        self._create_org_user(user=user1, organization=org1, is_admin=True)
        view_perm = Permission.objects.filter(codename="view_organization")
        user1.user_permissions.add(*view_perm)
        self.client.force_login(user1)

        with self.subTest("Organization List"):
            path = reverse("users:organization_list")
            with self.assertNumQueries(5):
                r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["count"], 1)

        with self.subTest("Organization Detail"):
            path = reverse("users:organization_detail", args=(org1.pk,))
            with self.assertNumQueries(5):
                r = self.client.get(path)
            self.assertEqual(r.status_code, 200)

    def test_change_organizationowner_for_org(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        user2 = self._create_user(username="user2", email="user2@email.com")
        org1 = self._create_org(name="org1")
        org1_user1 = self._create_org_user(user=user1, organization=org1)
        org1_user2 = self._create_org_user(user=user2, organization=org1)
        self._create_org_owner(organization_user=org1_user1, organization=org1)
        self.assertEqual(org1.owner.organization_user.id, org1_user1.id)
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {"owner": {"organization_user": org1_user2.id}}
        with self.assertNumQueries(29):
            r = self.client.patch(path, data, content_type="application/json")
        org1.refresh_from_db()
        self.assertEqual(org1.owner.organization_user.id, org1_user2.id)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["owner"]["organization_user"], org1_user2.id)

    def test_orguser_filter_for_organization_detail(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        user2 = self._create_user(username="user2", email="user2@email.com")
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        self._create_org_user(user=user1, organization=org1, is_admin=True)
        self._create_org_user(user=user2, organization=org2)
        change_perm = Permission.objects.filter(codename="change_organization")
        user1.user_permissions.add(*change_perm)
        self.client.force_login(user1)
        path = reverse("users:organization_detail", args=(org1.pk,))
        with self.assertNumQueries(6):
            r = self.client.get(path, {"format": "api"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "user1</option>")
        self.assertNotContains(r, "user2</option>")

    # Tests for Group Model API endpoints
    def test_get_group_list_403(self):
        user = self._create_user(username="user1", email="user1@email.com")
        self.client.force_login(user)
        path = reverse("users:group_list")
        with self.assertNumQueries(3):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 403)

    def test_get_group_list_api(self):
        path = reverse("users:group_list")
        with self.assertNumQueries(5):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 2)

    def test_create_group_list_api(self):
        path = reverse("users:group_list")
        data = {"name": "test-group", "permissions": []}
        r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data.pop("id"), 3)
        self.assertEqual(r.data, data)

    def test_get_group_detail_api(self):
        path = reverse("users:group_detail", args="1")
        with self.assertNumQueries(4):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["id"], 1)
        self.assertEqual(r.data["name"], "Operator")
        self.assertIn("Can view organization", r.data["permissions"][0])

    def test_put_group_detail_api(self):
        path = reverse("users:group_detail", args="1")
        data = {"name": "test-Operator", "permissions": []}
        r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["id"], 1)
        self.assertEqual(r.data["name"], "test-Operator")

    def test_patch_group_detail_api(self):
        path = reverse("users:group_detail", args="1")
        data = {"permissions": [1]}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.data["permissions"], ["1: emailaddress | Can add email address"]
        )

    def test_patch_group_detail_assign_permission_api(self):
        path = reverse("users:group_detail", args="1")
        grp = Group.objects.get(id=1)
        self.assertEqual(grp.permissions.values_list("codename", flat=True).count(), 1)
        data = {
            "permissions": [
                "2: emailaddress | Can change email address",
                "3: emailaddress | Can delete email address",
            ]
        }
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(grp.permissions.values_list("codename", flat=True).count(), 2)

    def test_delete_group_detail_api(self):
        path = reverse("users:group_detail", args="1")
        r = self.client.delete(path)
        self.assertEqual(r.status_code, 204)
        self.assertIsNone(r.data)

    # Test Change Password endpoints
    def test_with_wrong_password(self):
        user1 = self._create_user(is_staff=True)
        user1.password = make_password("tester", hasher="pbkdf2_sha1")
        user1.save(update_fields=["password"])
        self.client.force_login(user1)
        path = reverse("users:change_password", args=(user1.pk,))
        password_hash = user1.password

        with self.subTest("Wrong current password is rejected"):
            data = {"current_password": "wrong", "new_password": "super1234"}
            with self.assertNumQueries(5):
                r = self.client.put(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 400)
            self.assertEqual(
                r.data["current_password"][0][:],
                "Your old password was entered incorrectly. Please enter it again.",
            )
            user1.refresh_from_db()
            self.assertEqual(user1.password, password_hash)
            self.assertEqual(auth.get_user(self.client).is_authenticated, True)

        with self.subTest("Rejected change keeps the password hash and session"):
            data = {
                "current_password": "tester",
                "new_password": "change123",
                "confirm_password": "change321",
            }
            r = self.client.put(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 400)
            user1.refresh_from_db()
            self.assertEqual(
                user1.password,
                password_hash,
                "Rejected change must not rewrite the hash",
            )
            self.assertEqual(auth.get_user(self.client).is_authenticated, True)

    def test_old_password_with_empty_new_password(self):
        user = self._get_user()
        path = reverse("users:change_password", args=(user.pk,))
        data = {"old_password": "tester", "new_password": ""}
        with self.assertNumQueries(4):
            response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_change_password_of_superuser_by_superuser(self):
        client = auth.get_user(self.client)
        path = reverse("users:change_password", args=(client.pk,))
        data = {
            "current_password": "admin",
            "new_password": "super1234",
            "confirm_password": "super1234",
        }
        with self.assertNumQueries(5):
            r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["status"], "Success")
        self.assertEqual(r.data["message"], "Password updated successfully")

    def test_change_password_of_other_user_by_superuser(self):
        user1 = self._create_user(
            username="user1233", password="tester123", email="user@test.com"
        )
        data = {
            "current_password": "wrong",
            "new_password": "change123",
            "confirm_password": "change123",
        }
        path = reverse("users:change_password", args=(user1.pk,))
        with self.assertNumQueries(5):
            r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)

    def test_change_password_of_different_org_user(self):
        user2 = self._create_user(username="user2", email="user2@mail.com")
        org1 = self._create_org(name="org1")
        org1_manager = self._create_user(
            username="org1_manager", password="test123", email="org1_manager@test.com"
        )
        self._create_org_user(organization=org1, user=org1_manager, is_admin=True)
        administrator = Group.objects.get(name="Administrator")
        org1_manager.groups.add(administrator)
        self.client.force_login(org1_manager)
        path = reverse("users:change_password", args=(user2.pk,))
        data = {"old_password": "admin", "new_password": "super1234"}
        with self.assertNumQueries(7):
            response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 404)

    def test_change_password_with_wrong_confirm_password(self):
        user1 = self._create_user(
            username="user1233", password="tester123", email="user@test.com"
        )
        data = {
            "current_password": "",
            "new_password": "change123",
            "confirm_password": "change321",
        }
        path = reverse("users:change_password", args=(user1.pk,))
        with self.assertNumQueries(4):
            response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["confirm_password"][0],
            "The two password fields didn’t match.",
        )

    def test_change_password_with_same_old_password(self):
        client = auth.get_user(self.client)
        path = reverse("users:change_password", args=(client.pk,))
        data = {
            "current_password": "admin",
            "new_password": "admin",
            "confirm_password": "admin",
        }
        with self.assertNumQueries(4):
            response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            str(response.data["new_password"][0]),
            "New password cannot be the same as your old password.",
        )

    def test_change_password_org_manager(self):
        # Org managers should be able to update
        # passwords of his org. users
        org1 = self._create_org(name="org1")
        org1_manager = self._create_user(
            username="org1_manager", password="test123", email="org1_manager@test.com"
        )
        self._create_org_user(organization=org1, user=org1_manager, is_admin=True)
        administrator = Group.objects.get(name="Administrator")
        org1_manager.groups.add(administrator)

        org1_user = self._create_user(
            username="org1_user",
            password="test321",
            email="org1_user@test.com",
            is_staff=True,
        )
        self._create_org_user(organization=org1, user=org1_user)
        org1_user.groups.add(administrator)

        with self.subTest("Change password of org manager by manager"):
            self.client.force_login(org1_manager)
            path = reverse("users:change_password", args=(org1_manager.pk,))
            data = {
                "current_password": "test123",
                "new_password": "test1234",
                "confirm_password": "test1234",
            }
            with self.assertNumQueries(5):
                r = self.client.put(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["status"], "Success")
            self.assertEqual(r.data["message"], "Password updated successfully")

        with self.subTest("Change password of org user by org manager"):
            org1_manager.refresh_from_db()
            self.client.force_login(org1_manager)
            path = reverse("users:change_password", args=(org1_user.pk,))
            data = {
                "current_password": "test321",
                "new_password": "test1234",
                "confirm_password": "test1234",
            }
            with self.assertNumQueries(9):
                r = self.client.put(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["status"], "Success")
            self.assertEqual(r.data["message"], "Password updated successfully")

        with self.subTest("change password of org user by itself"):
            org1_user.refresh_from_db()
            self.client.force_login(org1_user)
            path = reverse("users:change_password", args=(org1_user.pk,))
            data = {
                "current_password": "test1234",
                "new_password": "test1342",
                "confirm_password": "test1342",
            }
            with self.assertNumQueries(5):
                r = self.client.put(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["status"], "Success")
            self.assertEqual(r.data["message"], "Password updated successfully")

    def test_org_manager_cannot_change_owner_of_another_org(self):
        org1 = self._create_org(name="org1", slug="org1")
        org2 = self._create_org(name="org2", slug="org2")
        org1_admin = self._create_administrator(
            organizations=[org1], username="manager", email="manager@test.com"
        )
        org2_owner = self._create_user(
            username="owner", email="owner@test.com", password="tester123"
        )
        self._create_org_user(organization=org2, user=org2_owner, is_admin=True)
        self._create_org_user(organization=org1, user=org2_owner)
        self.assertEqual(org2.owner.organization_user.user_id, org2_owner.pk)
        self.client.force_login(org1_admin)
        path = reverse("users:user_detail", args=(org2_owner.pk,))
        error = (
            "You do not have permission to edit or delete this user "
            "because they are owner of an organization."
        )

        with self.subTest("Org1 admin can retrieve the org2 owner shared with org1"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)

        with self.subTest("Org1 admin cannot update the org2 owner"):
            response = self.client.patch(
                path, {"first_name": "changed"}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["detail"], error)

        with self.subTest("Org1 admin cannot change the org2 owner's password"):
            response = self.client.put(
                reverse("users:change_password", args=(org2_owner.pk,)),
                {
                    "current_password": None,
                    "new_password": "changed123",
                    "confirm_password": "changed123",
                },
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["detail"], error)

        with self.subTest("Browsable API renders the org2 owner's password page"):
            response = self.client.get(
                reverse("users:change_password", args=(org2_owner.pk,)),
                HTTP_ACCEPT="text/html",
            )
            self.assertEqual(response.status_code, 405)

        with self.subTest("Org1 admin cannot delete the org2 owner"):
            response = self.client.delete(path)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["detail"], error)

        org2_owner.refresh_from_db()
        self.assertEqual(org2_owner.first_name, "Tester")
        self.assertTrue(org2_owner.check_password("tester123"))

    def test_org_manager_cannot_change_owner_of_inactive_org(self):
        org1 = self._create_org(name="org1", slug="org1")
        org2 = self._create_org(name="org2", slug="org2")
        org1_admin = self._create_administrator(
            organizations=[org1], username="manager", email="manager@test.com"
        )
        org2_owner = self._create_user(username="owner", email="owner@test.com")
        self._create_org_user(organization=org2, user=org2_owner, is_admin=True)
        self.assertEqual(org2.owner.organization_user.user_id, org2_owner.pk)
        self._create_org_user(organization=org1, user=org2_owner)
        org2.is_active = False
        org2.save()
        self.client.force_login(org1_admin)
        response = self.client.patch(
            reverse("users:user_detail", args=(org2_owner.pk,)),
            {"first_name": "changed"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        org2_owner.refresh_from_db()
        self.assertEqual(org2_owner.first_name, "Tester")

    @override_settings(
        AUTH_PASSWORD_VALIDATORS=[
            {"NAME": "openwisp_users.password_validation.PasswordReuseValidator"},
            {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
        ]
    )
    def test_change_password_enforces_password_validators(self):
        user = self._create_user(
            username="user1", password="tester123", email="user1@test.com"
        )
        password_updated = localdate() - timedelta(days=30)
        User.objects.filter(pk=user.pk).update(password_updated=password_updated)
        user.refresh_from_db()
        password_hash = user.password
        path = reverse("users:change_password", args=(user.pk,))

        with self.subTest("Reused password is rejected"):
            data = {
                "current_password": None,
                "new_password": "tester123",
                "confirm_password": "tester123",
            }
            response = self.client.put(path, data, content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "You cannot re-use your current password. Enter a new password.",
                response.data["new_password"],
            )

        with self.subTest("Distinct short password is rejected"):
            data = {
                "current_password": None,
                "new_password": "short1",
                "confirm_password": "short1",
            }
            response = self.client.put(path, data, content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "This password is too short", str(response.data["new_password"][0])
            )

        user.refresh_from_db()
        self.assertEqual(user.password, password_hash)
        self.assertEqual(user.password_updated, password_updated)

        with self.subTest("Compliant password is accepted"):
            data = {
                "current_password": None,
                "new_password": "accepted123",
                "confirm_password": "accepted123",
            }
            response = self.client.put(path, data, content_type="application/json")
            self.assertEqual(response.status_code, 200)
            user.refresh_from_db()
            self.assertNotEqual(user.password, password_hash)
            self.assertEqual(user.check_password("accepted123"), True)

    def _login_expired_admin(self):
        admin = self._create_admin(password_updated=localdate() - timedelta(days=180))
        self.client.force_login(admin)
        return admin

    @mock.patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 10)
    def test_expired_password_session_blocks_change_password_of_other_user(self):
        self._login_expired_admin()
        other_user = self._create_user(username="other", password="tester")
        response = self.client.put(
            reverse("users:change_password", args=(other_user.pk,)),
            data={
                "current_password": "tester",
                "new_password": "newpassword123",
                "confirm_password": "newpassword123",
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "password_expired")
        other_user.refresh_from_db()
        self.assertEqual(other_user.check_password("tester"), True)

    # Tests for users email update endpoints
    def test_org_manager_cannot_change_owner_email(self):
        org1 = self._create_org(name="org1", slug="org1")
        org2 = self._create_org(name="org2", slug="org2")
        org1_admin = self._create_administrator(
            organizations=[org1], username="manager", email="manager@test.com"
        )
        org2_owner = self._create_user(username="owner", email="owner@test.com")
        self._create_org_user(organization=org2, user=org2_owner, is_admin=True)
        self._create_org_user(organization=org1, user=org2_owner)
        org1_admin.user_permissions.add(
            *Permission.objects.filter(codename__endswith="emailaddress")
        )
        self.client.force_login(org1_admin)
        email = EmailAddress.objects.get(user=org2_owner)
        email_path = reverse("users:email_update", args=(org2_owner.pk, email.pk))
        error = (
            "You do not have permission to edit or delete this user "
            "because they are owner of an organization."
        )

        with self.subTest("Add an email to the owner"):
            response = self.client.post(
                reverse("users:email_list", args=(org2_owner.pk,)),
                {"email": "added@test.com"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["detail"], error)
            self.assertEqual(EmailAddress.objects.filter(user=org2_owner).count(), 1)

        with self.subTest("Update the owner's email"):
            response = self.client.patch(
                email_path,
                {"email": "changed@test.com"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["detail"], error)

        with self.subTest("Delete the owner's email"):
            response = self.client.delete(email_path)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.data["detail"], error)

        email.refresh_from_db()
        self.assertEqual(email.email, "owner@test.com")

    def test_manager_and_owner_can_change_allowed_emails(self):
        org = self._create_org(name="org1", slug="org1")
        owner_org = self._create_org(name="org2", slug="org2")
        manager = self._create_administrator(
            organizations=[org], username="manager", email="manager@test.com"
        )
        member = self._create_user(username="member", email="member@test.com")
        self._create_org_user(organization=org, user=member)
        owner = self._create_user(username="owner", email="owner@test.com")
        self._create_org_user(organization=owner_org, user=owner, is_admin=True)
        email_permissions = Permission.objects.filter(codename__endswith="emailaddress")
        manager.user_permissions.add(*email_permissions)
        owner.user_permissions.add(*email_permissions)

        with self.subTest("Manager creates and updates a member's email"):
            self.client.force_login(manager)
            response = self.client.post(
                reverse("users:email_list", args=(member.pk,)),
                {"email": "member-added@test.com"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 201)
            email = EmailAddress.objects.get(user=member, email="member-added@test.com")
            response = self.client.patch(
                reverse("users:email_update", args=(member.pk, email.pk)),
                {"email": "member-updated@test.com"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            email.refresh_from_db()
            self.assertEqual(email.email, "member-updated@test.com")

        with self.subTest("Owner creates and updates their own email"):
            self.client.force_login(owner)
            response = self.client.post(
                reverse("users:email_list", args=(owner.pk,)),
                {"email": "owner-added@test.com"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 201)
            email = EmailAddress.objects.get(user=owner, email="owner-added@test.com")
            response = self.client.patch(
                reverse("users:email_update", args=(owner.pk, email.pk)),
                {"email": "owner-updated@test.com"},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            email.refresh_from_db()
            self.assertEqual(email.email, "owner-updated@test.com")

    def test_get_email_list_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        path = reverse("users:email_list", args=(user1.pk,))
        with self.assertNumQueries(5):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0].get("email"), "user1@email.com")

    def test_post_email_list_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        self.assertEqual(EmailAddress.objects.filter(user=user1).count(), 1)
        path = reverse("users:email_list", args=(user1.pk,))
        data = {"email": "newemail@test.com"}
        with self.assertNumQueries(15):
            response = self.client.post(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["email"], "newemail@test.com")
        self.assertEqual(EmailAddress.objects.filter(user=user1).count(), 2)

    def test_get_email_list_multitenancy_api(self):
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        org1_user = self._create_user(username="org1user", email="org1user@mail.om")
        self._create_org_user(user=org1_user, organization=org1, is_admin=True)
        email_perm = Permission.objects.filter(codename__endswith="emailaddress")
        org1_user.user_permissions.add(*email_perm)
        org2_user = self._create_user(username="org2user", email="org2user@mail.om")
        self._create_org_user(user=org2_user, organization=org2)
        self.client.force_login(org1_user)
        path = reverse("users:email_list", args=(org2_user.pk,))
        with self.assertNumQueries(4):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 404)

    def test_put_email_update_api(self):
        user1 = self._create_user(username="user2", email="user2@email.com")
        self.assertEqual(EmailAddress.objects.filter(user=user1).count(), 1)
        email_id = EmailAddress.objects.get(user=user1).id
        path = reverse("users:email_update", args=(user1.pk, email_id))
        data = {"email": "emailchange@test.com", "primary": True}
        with self.assertNumQueries(17):
            response = self.client.put(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["email"], "emailchange@test.com")

    def test_patch_email_update_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        email_id = EmailAddress.objects.get(user=user1).id
        path = reverse("users:email_update", args=(user1.pk, email_id))
        data = {"email": "changemail@test.com"}
        with self.assertNumQueries(17):
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            EmailAddress.objects.get(user=user1).email, "changemail@test.com"
        )

    def test_delete_email_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        self.assertEqual(EmailAddress.objects.filter(user=user1).count(), 1)
        email_id = EmailAddress.objects.get(user=user1).id
        path = reverse("users:email_update", args=(user1.pk, email_id))
        with self.assertNumQueries(6):
            response = self.client.delete(path)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(EmailAddress.objects.filter(user=user1).count(), 0)

    # Tests for superuser's User API endpoints
    def test_get_user_list_api(self):
        path = reverse("users:user_list")
        with self.assertNumQueries(5):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 1)

    def test_create_user_list_api(self):
        with self.subTest("create user, standard case"):
            mail_sent = len(mail.outbox)
            self.assertEqual(User.objects.count(), 1)
            path = reverse("users:user_list")
            data = {
                "username": "tester",
                "email": "tester@test.com",
                "password": "password123",
            }
            r = self.client.post(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 201)
            self.assertEqual(User.objects.count(), 2)
            self.assertEqual(r.data["groups"], [])
            self.assertEqual(r.data["organization_users"], [])
            self.assertEqual(r.data["username"], "tester")
            self.assertEqual(r.data["email"], "tester@test.com")
            self.assertEqual(r.data["is_active"], True)
            # ensure email address object is created but not verified
            user = User.objects.filter(email=data["email"]).first()
            self.assertIsNotNone(user)
            self.assertEqual(user.emailaddress_set.count(), 1)
            email = user.emailaddress_set.first()
            self.assertFalse(email.verified)
            self.assertFalse(email.primary)
            # ensure the email verification link is sent
            self.assertEqual(len(mail.outbox), mail_sent + 1)

        with self.subTest("create user and flag email as verified"):
            mail_sent = len(mail.outbox)
            User.objects.filter(email=data["email"]).delete()
            data["email_verified"] = True
            r = self.client.post(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 201)
            user = User.objects.filter(email=data["email"]).first()
            self.assertIsNotNone(user)
            self.assertEqual(user.emailaddress_set.count(), 1)
            email = user.emailaddress_set.first()
            self.assertTrue(email.verified)
            self.assertTrue(email.primary)
            # ensure the email verification link is not sent
            self.assertEqual(len(mail.outbox), mail_sent)

    @override_settings(
        AUTH_PASSWORD_VALIDATORS=[
            {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"}
        ]
    )
    def test_create_user_enforces_password_validators(self):
        path = reverse("users:user_list")
        superuser = self._get_admin()
        org = self._create_org(name="org1")
        manager = self._create_administrator(
            organizations=[org], username="manager", email="manager@test.com"
        )
        data = {
            "username": "tester",
            "email": "tester@test.com",
            "password": "short",
            "organization_users": {"is_admin": False, "organization": org.pk},
        }

        with self.subTest("Superuser"):
            response = self.client.post(path, data, content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "This password is too short", str(response.data["password"][0])
            )
            self.assertFalse(User.objects.filter(username="tester").exists())

        with self.subTest("Superuser can create user with compliant password"):
            self.client.force_login(superuser)
            valid_data = {
                "username": "superuser-created",
                "email": "superuser-created@test.com",
                "password": "accepted123",
                "organization_users": {
                    "is_admin": False,
                    "organization": org.pk,
                },
            }
            response = self.client.post(
                path, valid_data, content_type="application/json"
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(
                User.objects.filter(username="superuser-created").exists(), True
            )

        with self.subTest(
            "Organization manager can create user with compliant password"
        ):
            self.client.force_login(manager)
            valid_data = {
                "username": "manager-created",
                "email": "manager-created@test.com",
                "password": "accepted123",
                "organization_users": {
                    "is_admin": False,
                    "organization": org.pk,
                },
            }
            response = self.client.post(
                path, valid_data, content_type="application/json"
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(
                User.objects.filter(username="manager-created").exists(), True
            )

        with self.subTest("Organization manager"):
            self.client.force_login(manager)
            response = self.client.post(path, data, content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                "This password is too short", str(response.data["password"][0])
            )
            self.assertFalse(User.objects.filter(username="tester").exists())

    def test_post_with_empty_form_api_400(self):
        path = reverse("users:user_list")
        with self.assertNumQueries(1):
            r = self.client.post(path, {}, content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_create_user_with_group_org_user_api(self):
        path = reverse("users:user_list")
        org1 = self._get_org()
        data = {
            "username": "tester",
            "email": "tester@test.com",
            "password": "password",
            "groups": [1],
            "organization_users": {"is_admin": False, "organization": org1.pk},
        }
        r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)

    def test_post_with_no_email(self):
        path = reverse("users:user_list")
        data = {"username": "", "email": "", "password": ""}
        with self.assertNumQueries(1):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_user_detail_no_org_user_api(self):
        user = self._get_user()
        path = reverse("users:user_detail", args=(user.pk,))
        data = {"organization_users": []}
        with self.assertNumQueries(9):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)

    def test_get_user_detail_api(self):
        user = self._get_user()
        path = reverse("users:user_detail", args=(user.pk,))
        with self.assertNumQueries(5):
            r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["id"], str(user.id))
        self.assertEqual(r.data["email"], "test@tester.com")

    def test_put_user_detail_api(self):
        user = self._get_user()
        org1 = self._get_org()
        path = reverse("users:user_detail", args=(user.pk,))
        data = {
            "username": "tester",
            "first_name": "Tester",
            "last_name": "Tester",
            "email": "test@tester.com",
            "bio": "",
            "url": "",
            "company": "",
            "location": "",
            "phone_number": None,
            "birth_date": "1987-03-23",
            "notes": "",
            "is_active": True,
            "is_staff": False,
            "is_superuser": False,
            "groups": [],
            "user_permissions": [],
            "organization_users": [{"is_admin": False, "organization": org1.pk}],
        }
        self.assertEqual(OrganizationUser.objects.count(), 0)
        r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(OrganizationUser.objects.count(), 1)
        self.assertEqual(r.data["organization_users"][0]["organization"], org1.pk)

    def test_patch_user_organization_users_disabled_org_api(self):
        user = self._get_user()
        org1 = self._create_org(name="disabled-org", is_active=False)
        path = reverse("users:user_detail", args=(user.pk,))
        data = {"organization_users": {"is_admin": False, "organization": org1.pk}}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(OrganizationUser.objects.filter(organization=org1).count(), 0)

    def test_org_manager_cannot_create_memberships_for_inaccessible_orgs(self):
        managed_org = self._create_org(name="managed-org")
        disabled_org = self._create_org(name="disabled-org", is_active=False)
        unmanaged_org = self._create_org(name="unmanaged-org")
        manager = self._create_user(username="manager", email="manager@example.com")
        manager.groups.set(Group.objects.filter(name="Administrator"))
        self._create_org_user(user=manager, organization=managed_org, is_admin=True)
        self.client.force_login(manager)
        path = reverse("users:user_list")

        for name, organization in (
            ("disabled", disabled_org),
            ("unmanaged", unmanaged_org),
        ):
            with self.subTest(organization=name):
                username = f"{name}-membership"
                response = self.client.post(
                    path,
                    {
                        "username": username,
                        "email": f"{username}@example.com",
                        "password": "password",
                        "organization_users": {
                            "is_admin": False,
                            "organization": organization.pk,
                        },
                    },
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(User.objects.filter(username=username).exists(), False)
                self.assertEqual(
                    OrganizationUser.objects.filter(organization=organization).exists(),
                    False,
                )

    def test_patch_user_detail_api(self):
        user = self._get_user()
        path = reverse("users:user_detail", args=(user.pk,))
        data = {"username": "changetestuser"}
        with self.assertNumQueries(10):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["username"], "changetestuser")

    def test_remove_org_user_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        self._create_org_user(user=user1, organization=org1)
        path = reverse("users:user_detail", args=(user1.pk,))
        data = {"organization_users": [{"is_admin": False, "organization": org1.pk}]}
        with self.assertNumQueries(17):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["organization_users"], [])

    def test_make_user_org_admin_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        self._create_org_user(user=user1, organization=org1)
        path = reverse("users:user_detail", args=(user1.pk,))
        data = {"organization_users": [{"is_admin": True, "organization": org1.pk}]}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["organization_users"][0]["is_admin"])

    def test_toggle_org_admin_disabled_org_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        self._create_org_user(user=user1, organization=org1, is_admin=False)
        org1.is_active = False
        org1.save()
        path = reverse("users:user_detail", args=(user1.pk,))
        data = {"organization_users": [{"is_admin": True, "organization": org1.pk}]}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(
            OrganizationUser.objects.get(user=user1, organization=org1).is_admin
        )

    def test_patch_resend_disabled_org_membership_deletes_it_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        self._create_org_user(user=user1, organization=org1, is_admin=False)
        org1.is_active = False
        org1.save()
        path = reverse("users:user_detail", args=(user1.pk,))
        # Resending an unchanged membership exercises the toggle-delete contract.
        data = {"organization_users": [{"is_admin": False, "organization": org1.pk}]}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(OrganizationUser.objects.count(), 0)

    def test_patch_user_org_membership_without_is_admin_preserves_it_api(self):
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        self._create_org_user(user=user1, organization=org1, is_admin=True)
        path = reverse("users:user_detail", args=(user1.pk,))
        # Omitting ``is_admin`` must preserve the membership.
        data = {"organization_users": [{"organization": org1.pk}]}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        org_user = OrganizationUser.objects.get(user=user1, organization=org1)
        self.assertEqual(org_user.is_admin, True)

    def test_assign_user_to_groups_api(self):
        user = self._get_user()
        self.assertEqual(user.groups.count(), 0)
        path = reverse("users:user_detail", args=(user.pk,))
        data = {"groups": [1]}
        with self.assertNumQueries(13):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(user.groups.count(), 1)
        self.assertEqual(r.data["groups"], [1])

    def test_assign_permission_to_user_api(self):
        user = self._get_user()
        self.assertEqual(user.get_user_permissions(), set())
        self.assertEqual(user.user_permissions.count(), 0)
        path = reverse("users:user_detail", args=(user.pk,))
        data = {"user_permissions": [1, 2]}
        with self.assertNumQueries(14):
            r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(user.user_permissions.count(), 2)
        self.assertEqual(r.data["user_permissions"], [1, 2])

    def test_delete_user_api(self):
        user = self._get_user()
        path = reverse("users:user_detail", args=(user.pk,))
        r = self.client.delete(path)
        self.assertEqual(r.status_code, 204)

    def test_user_list_for_nonsuperuser_api(self):
        org1 = self._create_org(name="org1")
        org1_manager = self._create_user(
            username="org1_manager", password="test123", email="org1_manager@test.com"
        )
        self._create_org_user(organization=org1, user=org1_manager, is_admin=True)
        administrator = Group.objects.get(name="Administrator")
        org1_manager.groups.add(administrator)
        self.client.force_login(org1_manager)

        with self.subTest("test user list"):
            path = reverse("users:user_list")
            with self.assertNumQueries(9):
                r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("is_superuser", str(r.content))

        with self.subTest("test create org user"):
            self.assertEqual(User.objects.count(), 3)
            data = {
                "username": "user2org1",
                "password": "password",
                "email": "user2org1@test.com",
                "organization_users": {"is_admin": False, "organization": org1.pk},
            }
            r = self.client.post(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 201)
            self.assertNotIn("is_superuser", r.data)

        with self.subTest("test user detail"):
            path = reverse("users:user_detail", args=(org1_manager.pk,))
            with self.assertNumQueries(8):
                r = self.client.get(path)
            self.assertEqual(r.status_code, 200)

        with self.subTest("test update user data"):
            path = reverse("users:user_detail", args=(org1_manager.pk,))
            data = {"username": "changetestuser"}
            with self.assertNumQueries(13):
                r = self.client.patch(path, data, content_type="application/json")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data["username"], "changetestuser")

    def test_organization_slug_post_custom_validation_api(self):
        path = reverse("users:organization_list")
        data = {"name": "test-org", "slug": "test-org"}
        # for Django <= 5.2, which calls Field.pre_save() once per insert
        expected_queries = 6 if django.VERSION < (6, 0) else 7
        with self.assertNumQueries(expected_queries):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(Organization.objects.count(), 2)
        # try to create a new organization with the same slug
        r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Organization.objects.count(), 2)
        self.assertListEqual(list(r.data.keys()), ["slug", "organization"])

    def test_create_user_with_expiration_date_api(self):
        path = reverse("users:user_list")
        future_date = localdate() + timedelta(days=30)
        data = {
            "username": "tester",
            "email": "tester@test.com",
            "password": "password123",
            "expiration_date": str(future_date),
        }
        r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["expiration_date"], str(future_date))
        user = User.objects.get(username="tester")
        self.assertEqual(user.expiration_date, future_date)

    def test_create_user_with_past_expiration_date_api(self):
        path = reverse("users:user_list")
        past_date = localdate() - timedelta(days=1)
        data = {
            "username": "tester",
            "email": "tester@test.com",
            "password": "password123",
            "expiration_date": str(past_date),
        }
        r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.data["expiration_date"], ["Expiration date cannot be in the past."]
        )

    def test_update_expiration_date_api(self):
        user = self._get_user()
        path = reverse("users:user_detail", args=(user.pk,))
        future_date = localdate() + timedelta(days=60)
        data = {"expiration_date": str(future_date)}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["expiration_date"], str(future_date))
        user.refresh_from_db()
        self.assertEqual(user.expiration_date, future_date)

    def test_expiration_date_validation_past_date_api(self):
        user = self._get_user()
        path = reverse("users:user_detail", args=(user.pk,))
        past_date = localdate() - timedelta(days=1)
        data = {"expiration_date": str(past_date)}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("expiration_date", r.data)
        self.assertEqual(
            r.data["expiration_date"], ["Expiration date cannot be in the past."]
        )

    def test_expiration_date_none_api(self):
        user = self._get_user()
        future_date = localdate() + timedelta(days=30)
        user.expiration_date = future_date
        user.save()
        path = reverse("users:user_detail", args=(user.pk,))
        data = {"expiration_date": None}
        r = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.data["expiration_date"])
        user.refresh_from_db()
        self.assertIsNone(user.expiration_date)

    def test_invalid_owner_is_not_saved(self):
        organization = self._get_org()
        other_organization = self._create_org(name="other-owner-org")
        user = self._create_user(username="wrong-owner", email="wrong@example.com")
        other_membership = self._create_org_user(
            user=user, organization=other_organization
        )
        path = reverse("users:organization_detail", args=[organization.pk])
        data = {"owner": {"organization_user": other_membership.pk}}
        with mock.patch.object(OrganizationOwner, "save", autospec=True) as save:
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        save.assert_not_called()
        self.assertEqual(
            OrganizationOwner.objects.filter(organization=organization).exists(), False
        )

        valid_user = self._create_user(
            username="valid-owner", email="valid@example.com"
        )
        valid_membership = self._create_org_user(
            user=valid_user, organization=organization
        )
        owner = self._create_org_owner(
            organization_user=valid_membership, organization=organization
        )
        with mock.patch.object(OrganizationOwner, "save", autospec=True) as save:
            response = self.client.patch(path, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        save.assert_not_called()
        owner.refresh_from_db()
        self.assertEqual(owner.organization_user_id, valid_membership.pk)
        self.assertTrue(valid_user.is_owner(organization))


class TestUsersApiTransaction(TestOrganizationMixin, TransactionTestCase):
    def setUp(self):
        self.client.force_login(self._get_admin())

    def test_disabled_organization_manager_access_with_stale_cache(self):
        org1 = self._create_org(name="org1")
        user1 = self._create_administrator(
            organizations=[org1], username="user1", email="user1@email.com"
        )
        self.client.force_login(user1)
        path = reverse("users:organization_detail", args=(org1.pk,))
        active_org = self._create_org(name="active", slug="active")
        self._create_org_user(user=user1, organization=active_org, is_admin=True)
        user1.user_permissions.add(
            *Permission.objects.filter(
                codename__in=("change_organization", "delete_organization")
            )
        )
        list_url = reverse("users:organization_list")
        active_url = reverse("users:organization_detail", args=(active_org.pk,))
        self.assertIn(str(org1.pk), user1.organizations_managed)

        with mock.patch(
            "openwisp_users.tasks.invalidate_org_membership_cache.delay"
        ) as task:
            org1.is_active = False
            org1.save()
        task.assert_called_once_with(org1.pk)
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {str(item["id"]) for item in response.data["results"]},
            {str(active_org.pk)},
        )
        self.assertEqual(self.client.get(active_url).status_code, 200)
        self.assertEqual(self.client.get(path).status_code, 404)

        def assert_inaccessible(method, payload=None):
            response = getattr(self.client, method)(
                path, payload, content_type="application/json"
            )
            self.assertEqual(response.status_code, 404)
            org1.refresh_from_db()
            self.assertFalse(org1.is_active)

        with self.subTest("manager cannot reactivate with PATCH"):
            assert_inaccessible("patch", {"is_active": True})

        with self.subTest("manager cannot reactivate with PUT"):
            assert_inaccessible("put", {"is_active": True})

        with self.subTest("manager cannot delete disabled organization"):
            assert_inaccessible("delete")

    def test_create_user_organization_users_disabled_org_api(self):
        # Bypass field validation so model validation fails after the user is
        # saved, proving the transaction rolls both rows back.
        path = reverse("users:user_list")
        org1 = self._create_org(name="disabled-org", is_active=False)
        data = {
            "username": "tester",
            "email": "tester@test.com",
            "password": "password",
            "organization_users": {"is_admin": False, "organization": org1.pk},
        }

        # Keep a real function so DRF can inspect ``__func__``.
        def get_all_orgs(self):
            return Organization.objects.all()

        with mock.patch.object(
            OrgUserCustomPrimarykeyRelatedField, "get_queryset", get_all_orgs
        ):
            r = self.client.post(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(User.objects.filter(username="tester").count(), 0)
        self.assertEqual(OrganizationUser.objects.filter(organization=org1).count(), 0)

    def test_organization_put_api(self):
        org1 = self._get_org()
        self.assertEqual(org1.name, "test org")
        self.assertEqual(org1.description, "")
        path = reverse("users:organization_detail", args=(org1.pk,))
        data = {
            "name": "test org change",
            "is_active": False,
            "slug": "test-org-change",
            "description": "testing PUT",
            "email": "testorg@test.com",
            "url": "",
        }
        # Without an outer transaction, status locking adds BEGIN and COMMIT.
        with self.assertNumQueries(10):
            r = self.client.put(path, data, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["name"], "test org change")
        self.assertEqual(r.data["description"], "testing PUT")

    def test_manager_cannot_access_users_only_in_disabled_organization(self):
        active_org = self._create_org(name="active-user-scope")
        disabled_org = self._create_org(name="disabled-user-scope")
        manager = self._create_administrator(organizations=[active_org, disabled_org])
        manager.user_permissions.add(
            Permission.objects.get(content_type__model="user", codename="view_user")
        )
        disabled_user = self._create_user(
            username="disabled-only", email="disabled-only@example.com"
        )
        shared_user = self._create_user(
            username="shared-user", email="shared-user@example.com"
        )
        self._create_org_user(user=disabled_user, organization=disabled_org)
        self._create_org_user(user=shared_user, organization=disabled_org)
        self._create_org_user(user=shared_user, organization=active_org)
        disabled_org.is_active = False
        disabled_org.save()
        self.client.force_login(manager)

        response = self.client.get(reverse("users:user_list"))
        self.assertEqual(response.status_code, 200)
        usernames = {item["username"] for item in response.data["results"]}
        self.assertNotIn(disabled_user.username, usernames)
        self.assertIn(shared_user.username, usernames)
        disabled_path = reverse("users:user_detail", args=[disabled_user.pk])
        shared_path = reverse("users:user_detail", args=[shared_user.pk])
        self.assertEqual(self.client.get(disabled_path).status_code, 404)
        self.assertEqual(self.client.get(shared_path).status_code, 200)
