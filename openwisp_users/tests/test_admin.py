import contextlib
import logging
import re
import smtplib
import uuid
from unittest.mock import patch

from django import forms
from django.apps import apps as django_apps
from django.contrib import admin as django_admin
from django.contrib.auth import REDIRECT_FIELD_NAME, get_user, get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, models
from django.template.defaultfilters import date
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import localdate, now, timedelta
from freezegun import freeze_time
from rest_framework.authtoken.models import Token, TokenProxy
from swapper import load_model

from openwisp_utils.tests import AdminActionPermTestMixin, capture_any_output

from .. import settings as app_settings
from ..admin import OrganizationAdmin, OrganizationOwnerAdmin
from ..apps import logger as apps_logger
from ..auth import SESSION_KEY
from ..multitenancy import MultitenantAdminMixin
from ..widgets import OrganizationAutocompleteSelect
from .utils import (
    TestDisabledOrgAdminMixin,
    TestMultitenantAdminMixin,
    TestOrganizationMixin,
    TestUserAdditionalFieldsMixin,
)

Organization = load_model("openwisp_users", "Organization")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")
OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")
User = get_user_model()
Group = load_model("openwisp_users", "Group")


class TestUsersAdmin(
    AdminActionPermTestMixin,
    TestDisabledOrgAdminMixin,
    TestUserAdditionalFieldsMixin,
    TestCase,
):
    """test admin site"""

    app_label = "openwisp_users"
    is_integration_test = False

    def assertNumQueries(self, num, using=DEFAULT_DB_ALIAS, func=None, *args, **kwargs):
        # in integration tests the amount of queries
        # is different so we skip this test for now
        if self.is_integration_test:
            return contextlib.suppress()
        else:
            return super().assertNumQueries(num, func=None, *args, **kwargs)

    def _get_org_edit_form_inline_params(self, user, organization):
        """
        This function is created to be overridden
        when the user extends openwisp-users
        and adds inline forms in the Organization model.
        """
        return dict()

    def _get_user_edit_form_inline_params(self, user, organization):
        """
        This function is created to be overridden
        when the user extends openwisp-users
        and adds inline forms in the User model
        """
        return self._get_api_key_inline_params(user)

    def _get_api_key_inline_params(self, user, generate_token=False):
        params = {
            "auth_token-MIN_NUM_FORMS": 0,
            "auth_token-MAX_NUM_FORMS": 1,
        }
        if hasattr(user, "auth_token"):
            params.update(
                {
                    "auth_token-TOTAL_FORMS": 1,
                    "auth_token-INITIAL_FORMS": 1,
                    "auth_token-0-key": user.auth_token.key,
                    "auth_token-0-user": str(user.pk),
                }
            )
        else:
            total_forms = 1 if generate_token else 0
            params.update(
                {"auth_token-TOTAL_FORMS": total_forms, "auth_token-INITIAL_FORMS": 0}
            )
            if generate_token:
                params.update({"auth_token-0-generate_token": "on"})
        return params

    def _get_disabled_org_test_excluded_inline(self):
        return []

    @property
    def add_user_inline_params(self):
        params = {
            "emailaddress_set-TOTAL_FORMS": 0,
            "emailaddress_set-INITIAL_FORMS": 0,
            "emailaddress_set-MIN_NUM_FORMS": 0,
            "emailaddress_set-MAX_NUM_FORMS": 0,
            f"{self.app_label}_organizationuser-TOTAL_FORMS": 0,
            f"{self.app_label}_organizationuser-INITIAL_FORMS": 0,
            f"{self.app_label}_organizationuser-MIN_NUM_FORMS": 0,
            f"{self.app_label}_organizationuser-MAX_NUM_FORMS": 0,
        }
        self._add_socialaccount_inline_params(params)
        return params

    def _add_socialaccount_inline_params(self, params):
        if app_settings.SOCIALACCOUNT_ADMIN_NEEDED:
            params.update(
                {
                    "socialaccount_set-TOTAL_FORMS": 0,
                    "socialaccount_set-INITIAL_FORMS": 0,
                    "socialaccount_set-MIN_NUM_FORMS": 0,
                    "socialaccount_set-MAX_NUM_FORMS": 0,
                }
            )

    def test_admin_add_user_auto_email(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testadd",
            email="test@testadd.com",
            password1="tester",
            password2="tester",
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
        queryset = User.objects.filter(username="testadd")
        self.assertEqual(queryset.count(), 1)
        user = queryset.first()
        self.assertEqual(user.emailaddress_set.count(), 1)
        emailaddress = user.emailaddress_set.first()
        self.assertEqual(emailaddress.email, "test@testadd.com")
        self.assertEqual(len(mail.outbox), 1)

        with self.subTest("Test HTML Template used for Signup Mail"):
            email = mail.outbox.pop()
            self.assertTrue(email.alternatives)
            self.assertIn("<b>testadd</b>", email.alternatives[0][0])
            self.assertIn(
                "To confirm this is correct, please click on the button below",
                email.alternatives[0][0],
            )

    def test_admin_add_user_empty_email(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testadd", email="", password1="tester", password2="tester"
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        response = self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
        queryset = User.objects.filter(username="testadd")
        self.assertEqual(queryset.count(), 0)
        self.assertContains(response, 'id="id_email_error"')
        self.assertEqual(len(mail.outbox), 0)

    def test_admin_change_user_auto_email(self):
        admin = self._create_admin()
        self._create_org_user(user=admin)
        self.client.force_login(admin)
        user = self._create_user(email="old@mail.com", username="changemailtest")
        params = user.__dict__
        params["email"] = "new@mail.com"
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params = self._additional_params_pop(params)
        # inline emails
        params.update(self.add_user_inline_params)
        params.update(
            {
                "emailaddress_set-TOTAL_FORMS": 1,
                "emailaddress_set-INITIAL_FORMS": 1,
                "emailaddress_set-0-verified": True,
                "emailaddress_set-0-primary": True,
                "emailaddress_set-0-id": user.emailaddress_set.first().id,
                "emailaddress_set-0-user": user.id,
            }
        )
        params.update(self._get_user_edit_form_inline_params(user, self._get_org()))
        response = self.client.post(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk]),
            params,
            follow=True,
        )
        self.assertNotContains(response, "Please correct the error below.")
        user = User.objects.get(username="changemailtest")
        email_set = user.emailaddress_set
        self.assertEqual(email_set.count(), 2)
        self.assertEqual(email_set.filter(email="new@mail.com").count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_admin_change_user_hides_token_provenance(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        user = self._create_user()
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        )
        self.assertNotContains(response, 'name="password_based_token"')

    def test_admin_change_user_email_empty(self):
        admin = self._create_admin(email="")
        self._create_org_user(user=admin)
        self.client.force_login(admin)
        params = dict(
            username="testchange",
            email="",
            first_name="",
            last_name="",
            bio="",
            url="",
            company="",
            location="",
        )
        params.update(self.add_user_inline_params)
        params.update(self._get_user_edit_form_inline_params(admin, self._get_org()))
        response = self.client.post(
            reverse(f"admin:{self.app_label}_user_change", args=[admin.pk]), params
        )
        queryset = User.objects.filter(username="testchange")
        self.assertEqual(queryset.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, 'id="id_email_error"')

    def test_admin_change_user_page_get_invalid_UUID(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        with self.subTest("Test for wrong identifier"):
            response = self.client.get(
                reverse(f"admin:{self.app_label}_user_change", args=["WRONG"]),
                follow=True,
            )
            content = "User with ID “WRONG” doesn’t exist. Perhaps it was deleted?"
            self.assertContains(response, content, status_code=200)
        with self.subTest("Test for non-existing user"):
            id = uuid.uuid4()
            response = self.client.get(
                reverse(
                    f"admin:{self.app_label}_user_change",
                    args=[id],
                ),
                follow=True,
            )
            content = f"User with ID “{id}” doesn’t exist. Perhaps it was deleted?"
            self.assertContains(response, content, status_code=200)

    @override_settings(TIME_ZONE="Europe/Rome")
    @freeze_time("2026-10-02 23:00:00")
    def test_admin_change_user_password_updated(self):
        admin = self._create_admin()
        # User.objects.create_user does not execute User.set_password
        # which is required for setting User.password_updated field
        admin.set_password("tester")
        admin.save()
        self.client.force_login(admin)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[admin.pk]),
        )
        self.assertContains(
            response,
            (
                "<label>Password updated:</label>\n\n"
                f'<div class="readonly">{date(localdate())}</div>'
            ),
            html=True,
        )

    def test_admin_change_user_reuse_password(self):
        admin = self._create_admin(password="tester")
        admin.password = make_password("tester", hasher="pbkdf2_sha1")
        admin.save(update_fields=["password"])
        self.client.force_login(admin)
        path = reverse("admin:auth_user_password_change", args=[admin.pk])
        data = {"password1": "tester", "password2": "tester"}
        with override_settings(
            AUTH_PASSWORD_VALIDATORS=[
                {
                    "NAME": "openwisp_users.password_validation.PasswordReuseValidator",
                },
            ]
        ):
            response = self.client.post(
                path,
                data=data,
                follow=True,
            )
            self.assertNotContains(
                response, '<li class="success">Password changed successfully.</li>'
            )
            self.assertContains(
                response,
                '<ul class="errorlist" id="id_password2_error"><li>'
                "You cannot re-use your current password. "
                "Enter a new password.</li></ul>",
            )
        old_hash = admin.password
        admin.refresh_from_db()
        self.assertEqual(
            admin.password,
            old_hash,
            "Rejected password reuse must not rewrite the password hash",
        )
        with override_settings(AUTH_PASSWORD_VALIDATORS=[]):
            response = self.client.post(
                path,
                data=data,
                follow=True,
            )
            self.assertNotContains(
                response,
                (
                    '<ul class="errorlist"><li>'
                    "You cannot re-use your current password. "
                    "Enter a new password.</li></ul>"
                ),
            )
            self.assertContains(
                response, '<li class="success">Password changed successfully.</li>'
            )

    def test_api_key_inline_position(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        user = self._get_user()
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        )
        content = response.content.decode()
        email_inline = 'id="emailaddress_set-group"'
        api_key_inline = 'id="auth_token-group"'
        org_user_inline = f'id="{self.app_label}_organizationuser-group"'
        self.assertLess(content.index(email_inline), content.index(api_key_inline))
        self.assertLess(content.index(api_key_inline), content.index(org_user_inline))

    def test_superuser_can_see_api_key_inline(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        user = self._create_user(username="notoken", email="notoken@example.com")
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        )
        self.assertContains(response, 'id="auth_token-group"')
        self.assertContains(response, "API key")
        self.assertContains(response, "Add another API key")
        self.assertContains(response, "Create new API key")
        self.assertContains(response, 'name="auth_token-TOTAL_FORMS" value="0"')
        content = response.content.decode()
        api_key_inline = content[
            content.index('id="auth_token-group"') : content.index(
                f'id="{self.app_label}_organizationuser-group"'
            )
        ]
        self.assertNotIn("field-created", api_key_inline)

    def test_superuser_cannot_see_other_user_api_key(self):
        admin = self._create_admin()
        user = self._create_user(username="tokenuser", email="token@example.com")
        token = Token.objects.create(user=user)
        self.client.force_login(admin)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        )
        self.assertNotContains(response, token.key)
        self.assertNotContains(response, 'name="auth_token-0-key"')
        self.assertContains(response, "<b>API key:</b>", html=True)
        self.assertContains(response, f'value="{"*" * 40}"')
        self.assertContains(response, "Created")

    def test_tokenproxy_admin_unregistered(self):
        self.assertFalse(django_admin.site.is_registered(TokenProxy))

    def test_user_can_delete_own_api_key_without_permission(self):
        org = self._get_org()
        user = self._create_operator_with_user_permissions([org])
        token = Token.objects.create(user=user)
        self.client.force_login(user)
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        response = self.client.get(path)
        self.assertContains(
            response,
            f'readonly aria-label="API key" class="vTextField" value="{token.key}"',
            html=False,
        )
        params = user.__dict__
        params["groups"] = [str(group.pk) for group in user.groups.all()]
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params = self._additional_params_pop(params)
        params.update(self.add_user_inline_params)
        params.update(self._get_user_edit_form_inline_params(user, org))
        params.update({"auth_token-0-DELETE": "on"})
        response = self.client.post(
            path,
            params,
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Token.objects.filter(key=token.key).exists())

    def test_delete_api_key_without_submitting_key(self):
        """
        The token key is the primary key and is intentionally not rendered in
        the form (NonRenderingHiddenInput), so a real browser never submits
        ``auth_token-0-key``. ``ApiKeyInlineFormSet`` must re-inject it server
        side, otherwise the deletion does not bind to the existing token. This
        is a regression test that posts without the key, like the browser does.
        """
        org = self._get_org()
        user = self._create_operator_with_user_permissions([org])
        token = Token.objects.create(user=user)
        self.client.force_login(user)
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        response = self.client.get(path)
        self.assertNotContains(response, 'name="auth_token-0-key"')
        params = user.__dict__
        params["groups"] = [str(group.pk) for group in user.groups.all()]
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params = self._additional_params_pop(params)
        params.update(self.add_user_inline_params)
        params.update(self._get_user_edit_form_inline_params(user, org))
        # the rendered form omits the key field, so the browser cannot submit it
        params.pop("auth_token-0-key")
        params.update({"auth_token-0-DELETE": "on"})
        response = self.client.post(path, params, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Token.objects.filter(key=token.key).exists())

    def test_user_cannot_delete_other_user_api_key_without_permission(self):
        org = self._get_org()
        operator = self._create_operator_with_user_permissions([org])
        user = self._create_user(username="other", email="other@example.com")
        self._create_org_user(organization=org, user=user)
        token = Token.objects.create(user=user)
        self.client.force_login(operator)
        params = user.__dict__
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params = self._additional_params_pop(params)
        params.update(self.add_user_inline_params)
        params.update(self._get_user_edit_form_inline_params(user, org))
        params.update({"auth_token-0-DELETE": "on"})
        response = self.client.post(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk]),
            params,
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Token.objects.filter(key=token.key).exists())

    def test_administrator_api_key_permissions(self):
        api_key_model = django_apps.get_model(self.app_label, "ApiKey")
        permissions = [
            f"{action}_{api_key_model._meta.model_name}"
            for action in ["add", "change", "delete", "view"]
        ]
        admin_group = Group.objects.get(name="Administrator")
        with self.subTest("administrator group has API key permissions"):
            for permission in permissions:
                self.assertTrue(
                    admin_group.permissions.filter(
                        content_type__app_label=api_key_model._meta.app_label,
                        codename=permission,
                    ).exists()
                )
        with self.subTest("administrator can create API key from user change page"):
            org = self._get_org()
            administrator = self._create_administrator([org])
            user = self._create_user(username="tokenuser", email="token@example.com")
            self._create_org_user(organization=org, user=user)
            self.client.force_login(administrator)
            path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
            response = self.client.get(path)
            self.assertContains(response, "Create new API key")
            params = user.__dict__
            params.pop("phone_number")
            params.pop("password", None)
            params.pop("_password", None)
            params.pop("last_login")
            params.pop("password_updated")
            params.pop("password_based_token")
            params.pop("expiration_date", None)
            params = self._additional_params_pop(params)
            params.update(self.add_user_inline_params)
            params.update(self._get_user_edit_form_inline_params(user, org))
            params.update(self._get_api_key_inline_params(user, generate_token=True))
            response = self.client.post(path, params, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(Token.objects.filter(user=user).exists())
            token = Token.objects.get(user=user)
            response = self.client.get(path)
            self.assertContains(response, "Created")
            self.assertNotContains(response, token.key)
            self.assertContains(response, f'value="{"*" * 40}"')

    def test_organization_view_on_site(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        org = self._create_org()
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
        )
        self.assertNotContains(response, "viewsitelink")

    def test_organization_user_view_on_site(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        org = self._create_org()
        ou = self._create_org_user(organization=org, user=admin)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organizationuser_change", args=[ou.pk])
        )
        self.assertNotContains(response, "viewsitelink")

    def test_organization_user_is_admin_label(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        org = self._create_org()
        ou = self._create_org_user(organization=org, user=admin)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organizationuser_change", args=[ou.pk])
        )
        self.assertContains(
            response,
            '<label class="vCheckboxLabel" for="id_is_admin">'
            "Organization manager</label>",
        )
        content = response.content.decode()
        self.assertLess(
            content.index('class="form-row field-organization"'),
            content.index('class="form-row field-is_admin"'),
        )

    # Downstream deps may disable this logger in their dev env settings,
    # leading to false positives, to prevent that, we override it here.
    @patch.object(logging.getLogger("django.request"), "disabled", False)
    def test_organizationuser_admin_logs_rejected_user_assignments(self):
        managed_org1 = self._create_org(name="managed1", slug="managed1")
        unmanaged_org = self._create_org(name="unmanaged", slug="unmanaged")
        org_admin = self._create_administrator([managed_org1])
        unmanaged_user = self._create_user(
            username="unmanaged-user", email="unmanaged-user@example.com"
        )
        self._create_org_user(organization=unmanaged_org, user=unmanaged_user)
        managed_user = self._create_user(
            username="managed", email="managed@example.com"
        )
        managed_org_user = self._create_org_user(
            organization=managed_org1, user=managed_user
        )
        self.client.force_login(org_admin)
        add_url = reverse(f"admin:{self.app_label}_organizationuser_add")
        change_url = reverse(
            f"admin:{self.app_label}_organizationuser_change",
            args=[managed_org_user.pk],
        )

        for url in (add_url, change_url):
            with self.subTest("Rejected unmanaged user", url=url):
                with self.assertLogs("django.request", level="WARNING") as logs:
                    response = self.client.post(
                        url,
                        {
                            "user": str(unmanaged_user.pk),
                            "organization": str(managed_org1.pk),
                        },
                    )
                self.assertEqual(response.status_code, 403)
                self.assertIn("Forbidden (Permission denied)", logs.output[0])
                self.assertIn(str(org_admin.pk), logs.output[0])
                self.assertNotIn(str(unmanaged_user.pk), logs.output[0])

        for value in ("invalid", ""):
            with self.subTest("Invalid user ID", value=value):
                with self.assertNoLogs("django.request", level="WARNING"):
                    response = self.client.post(
                        add_url, {"user": value, "organization": str(managed_org1.pk)}
                    )
                self.assertEqual(response.status_code, 200)
                self.assertIn("user", response.context["adminform"].form.errors)

        with self.subTest("Nonexistent user ID"):
            with self.assertLogs("django.request", level="WARNING"):
                response = self.client.post(
                    add_url,
                    {"user": str(uuid.uuid4()), "organization": str(managed_org1.pk)},
                )
            self.assertEqual(response.status_code, 403)

        with self.subTest("Permitted user"):
            with self.assertNoLogs("django.request", level="WARNING"):
                response = self.client.post(
                    change_url,
                    {
                        "user": str(managed_user.pk),
                        "organization": str(managed_org1.pk),
                    },
                )
            self.assertEqual(response.status_code, 302)

    # Downstream deps may disable this logger in their dev env settings,
    # leading to false positives, to prevent that, we override it here.
    @patch.object(logging.getLogger("django.request"), "disabled", False)
    def test_organizationuser_admin_scopes_submitted_user(self):
        managed_org1 = self._create_org(name="managed", slug="managed")
        managed_org2 = self._create_org(name="managed2", slug="managed2")
        unmanaged_org = self._create_org(name="unmanaged", slug="unmanaged")
        org_admin = self._create_administrator([managed_org1, managed_org2])
        unmanaged_org_admin = self._create_administrator(
            [unmanaged_org],
            username="unmanaged-admin",
            email="unmanaged-admin@example.com",
        )
        unmanaged_user = self._create_user(
            username="unmanaged-user", email="unmanaged-user@example.com"
        )
        self._create_org_user(organization=unmanaged_org, user=unmanaged_user)
        superuser = self._create_admin(username="superuser", email="super@example.com")
        self._create_org_user(organization=managed_org2, user=superuser)
        managed_user = self._create_user(
            username="managed-user", email="managed-user@example.com"
        )
        managed_org_user = self._create_org_user(
            organization=managed_org1, user=managed_user
        )
        replacement = self._create_user(
            username="replacement", email="replacement@example.com"
        )
        self._create_org_user(organization=managed_org2, user=replacement)
        managed_org2_user = self._create_user(
            username="managed-org2-user", email="managed-org2-user@example.com"
        )
        self._create_org_user(organization=managed_org2, user=managed_org2_user)
        add_url = reverse(f"admin:{self.app_label}_organizationuser_add")
        change_url = reverse(
            f"admin:{self.app_label}_organizationuser_change",
            args=[managed_org_user.pk],
        )
        self.client.force_login(org_admin)

        def assert_user_rejected(url, target):
            with self.assertLogs("django.request", level="WARNING"):
                response = self.client.post(
                    url, {"user": str(target.pk), "organization": str(managed_org1.pk)}
                )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                OrganizationUser.objects.filter(
                    user=target, organization=managed_org1
                ).count(),
                0,
            )
            managed_org_user.refresh_from_db()
            self.assertEqual(managed_org_user.user, managed_user)

        with self.subTest("Cannot add an unmanaged user to managed org1"):
            assert_user_rejected(add_url, unmanaged_user)

        with self.subTest("Cannot reassign an organization user to an unmanaged user"):
            assert_user_rejected(change_url, unmanaged_user)

        with self.subTest("Cannot add an unmanaged organization owner to managed org1"):
            assert_user_rejected(add_url, unmanaged_org_admin)

        with self.subTest("Cannot reassign an organization user to an unmanaged owner"):
            assert_user_rejected(change_url, unmanaged_org_admin)

        with self.subTest("Cannot add a superuser to managed org1"):
            assert_user_rejected(add_url, superuser)

        with self.subTest("Cannot reassign an organization user to a superuser"):
            assert_user_rejected(change_url, superuser)

        with self.subTest("Edit an organization user in managed org1"):
            # Saving without reassignment must preserve the existing user.
            response = self.client.post(
                change_url,
                {"user": str(managed_user.pk), "organization": str(managed_org1.pk)},
            )
            self.assertEqual(response.status_code, 302)
            managed_org_user.refresh_from_db()
            self.assertEqual(managed_org_user.user, managed_user)

        with self.subTest("Reassign to user in managed org2"):
            response = self.client.post(
                change_url,
                {"user": str(replacement.pk), "organization": str(managed_org1.pk)},
            )
            self.assertEqual(response.status_code, 302)
            managed_org_user.refresh_from_db()
            self.assertEqual(managed_org_user.user, replacement)

        with self.subTest("Add user from managed org2"):
            response = self.client.post(
                add_url,
                {
                    "user": str(managed_org2_user.pk),
                    "organization": str(managed_org1.pk),
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                OrganizationUser.objects.filter(
                    user=managed_org2_user, organization=managed_org1
                ).count(),
                1,
            )

        with self.subTest("Superuser may add an any user"):
            self.client.force_login(superuser)
            response = self.client.post(
                add_url,
                {"user": str(unmanaged_user.pk), "organization": str(managed_org1.pk)},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                OrganizationUser.objects.filter(
                    user=unmanaged_user, organization=managed_org1
                ).count(),
                1,
            )

    def test_admin_change_user_is_superuser_editable(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[admin.pk])
        )
        html = '<input type="checkbox" name="is_superuser"'
        self.assertContains(response, html)

    def test_admin_change_user_is_superuser_absent(self):
        operator = self._create_operator_with_user_permissions()
        options = {
            "organization": self._get_org(),
            "is_admin": True,
            "user": self._get_operator(),
        }
        self._create_org_user(**options)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[operator.pk])
        )
        html = (
            '<input type="checkbox" name="is_superuser" checked id="id_is_superuser">'
        )
        self.assertNotContains(response, html)

    def test_admin_change_user_permissions_editable(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[admin.pk])
        )
        html = '<select name="user_permissions"'
        self.assertContains(response, html)

    def test_admin_change_non_superuser_readonly_fields(self):
        operator = self._create_operator_with_user_permissions()
        options = {
            "organization": self._get_org(),
            "is_admin": True,
            "user": self._get_operator(),
        }
        self._create_org_user(**options)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[operator.pk])
        )
        with self.subTest("User Permissions"):
            # regex to check if `<div class="readonly"> ... app_label </div>`
            # exists in the response
            html = f"v((?!</div>).)*({self.app_label})"
            self.assertTrue(
                re.search(
                    html,
                    str(response.content),
                )
            )
        with self.subTest("Organization User Inline"):
            html = 'class="readonly"><img src="/static/admin/img/icon'
            self.assertContains(response, html)

    def test_org_manager_privilege_escalation(self):
        operator = self._create_operator_with_user_permissions()
        options = {
            "organization": self._get_org(),
            "is_admin": True,
            "user": self._get_operator(),
        }
        self._create_org_user(**options)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[operator.pk])
        )
        self.assertNotContains(response, "superuser")
        self.assertNotContains(response, "id_user_permissions_from")

    def test_admin_changelist_user_superusers_hidden(self):
        self._create_admin()
        operator = self._create_operator_with_user_permissions()
        self.client.force_login(operator)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_changelist"))
        self.assertNotContains(response, "admin</a>")

    def test_admin_changelist_operator_org_users_visible(self):
        # Check with operator in same organization and is_admin
        self._create_org_user()
        operator = self._create_operator_with_user_permissions()
        options = {"organization": self._get_org(), "is_admin": True, "user": operator}
        self._create_org_user(**options)
        self.client.force_login(operator)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_changelist"))
        self.assertContains(response, "tester</a>")
        self.assertContains(response, "operator</a>")

    def test_operator_changelist_superuser_column_hidden(self):
        operator = self._create_operator_with_user_permissions()
        options = {"organization": self._get_org(), "is_admin": True, "user": operator}
        self._create_org_user(**options)
        self.client.force_login(operator)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_changelist"))
        self.assertNotContains(response, "Superuser status</a>")

    def test_operator_organization_member(self):
        org1 = self._create_org(name="operator-org1")
        org2 = self._create_org(name="operator-org2")
        operator = self._create_operator_with_user_permissions()
        options1 = {"organization": org1, "is_admin": True, "user": operator}
        options2 = {"organization": org2, "is_admin": False, "user": operator}
        self._create_org_user(**options1)
        self._create_org_user(**options2)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[operator.pk])
        )
        self.assertContains(response, "selected>operator-org1</option>")
        self.assertNotContains(response, "selected>operator-org2</option>")

    # the autocomplete fields are removed only in this
    # test to make testing multitenancy simpler
    @patch("openwisp_users.admin.OrganizationUserInline.autocomplete_fields", [])
    def test_operator_can_see_organization_add_user(self, *args):
        org1 = self._create_org(name="operator-org1")
        org2 = self._create_org(name="operator-org2")
        operator = self._create_operator_with_user_permissions()
        org_permissions = Permission.objects.filter(
            codename__endswith="organization_user"
        )
        operator.user_permissions.add(*org_permissions)
        options1 = {"organization": org1, "is_admin": True, "user": operator}
        options2 = {"organization": org2, "is_admin": False, "user": operator}
        self._create_org_user(**options1)
        self._create_org_user(**options2)
        self.client.force_login(operator)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertContains(response, "operator-org1</option>")
        self.assertNotContains(response, "operator-org2</option>")

    def test_operator_change_organization(self):
        org1 = self._create_org(name="test-org1")
        org2 = self._create_org(name="test-org2")
        default_org = Organization.objects.get(name="default")
        operator = self._create_operator()
        org_permissions = Permission.objects.filter(
            codename__endswith="change_organization"
        )
        operator.user_permissions.add(*org_permissions)
        options1 = {"organization": org1, "is_admin": True, "user": operator}
        options2 = {"organization": org2, "is_admin": False, "user": operator}
        self._create_org_user(**options1)
        self._create_org_user(**options2)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organization_change", args=[org1.pk])
        )
        self.assertContains(
            response, '<input type="text" name="name" value="{0}"'.format(org1.name)
        )
        response = self.client.get(
            reverse(
                f"admin:{self.app_label}_organization_change", args=[default_org.pk]
            )
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organization_change", args=[org2.pk])
        )
        self.assertEqual(response.status_code, 302)

    def test_operator_change_org_is_admin(self):
        org1 = self._create_org(name="test-org1")
        org2 = self._create_org(name="test-org2")
        operator = self._create_operator_with_user_permissions()
        org_permissions = Permission.objects.filter(
            codename__endswith="change_organization"
        )
        operator.user_permissions.add(*org_permissions)
        options1 = {"organization": org1, "is_admin": True, "user": operator}
        options2 = {"organization": org2, "is_admin": False, "user": operator}
        org_user1 = self._create_org_user(**options1)
        org_user2 = self._create_org_user(**options2)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(
                f"admin:{self.app_label}_organizationuser_change", args=[org_user1.pk]
            )
        )
        self.assertNotContains(
            response,
            '<input type="checkbox" name="is_admin" id="id_is_admin">'
            '<label class="vCheckboxLabel" for="id_is_admin">Organization manager'
            "</label>",
        )
        response = self.client.get(
            reverse(
                f"admin:{self.app_label}_organizationuser_change", args=[org_user2.pk]
            )
        )
        self.assertEqual(response.status_code, 302)

    def test_admin_operator_delete_org_user(self):
        org1 = self._create_org(name="test-org1")
        org2 = self._create_org(name="test-org2")
        operator = self._create_operator_with_user_permissions()
        org_permissions = Permission.objects.filter(
            codename__endswith="organization_user"
        )
        operator.user_permissions.add(*org_permissions)
        options1 = {"organization": org1, "is_admin": True, "user": operator}
        options2 = {"organization": org2, "is_admin": False, "user": operator}
        org_user1 = self._create_org_user(**options1)
        org_user2 = self._create_org_user(**options2)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(
                f"admin:{self.app_label}_organizationuser_change", args=[org_user1.pk]
            )
        )
        self.assertContains(
            response,
            'class="deletelink-box">'
            f'<a href="/admin/{self.app_label}/organizationuser/{org_user1.pk}'
            '/delete/" class="deletelink">Delete',
        )
        response = self.client.get(
            reverse(
                f"admin:{self.app_label}_organizationuser_change", args=[org_user2.pk]
            )
        )
        self.assertEqual(response.status_code, 302)

    def test_admin_changelist_superuser_column_visible(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_changelist"))
        self.assertContains(response, "Superuser status</a>")

    def test_admin_operator_change_superuser_forbidden(self):
        admin = self._create_admin()
        operator = self._create_operator_with_user_permissions()
        options = {
            "organization": self._get_org(),
            "is_admin": True,
            "user": self._get_operator(),
        }
        self._create_org_user(**options)
        self.client.force_login(operator)
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[operator.pk])
        )
        self.assertEqual(response.status_code, 200)
        # operator trying to acess change form of superuser gets redirected
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[admin.pk])
        )
        self.assertEqual(response.status_code, 302)

    def test_new_user_email_exists(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testadd",
            email="test@testadd.com",
            password1="tester",
            password2="tester",
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
        res = self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
        self.assertContains(
            res, "<li>User with this Email address already exists.</li>"
        )

    def test_create_user_existing_mail_different_case(self):
        self._create_user(username="user1", email="user@example.com")
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testadd",
            email="USER@example.com",
            password1="tester",
            password2="tester",
        )
        params.update(self.add_user_inline_params)
        res = self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
        content = "<li>User with this Email address already exists.</li>"
        self.assertContains(res, content, status_code=200)

    def test_update_user_no_validation_error(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        user = self._create_user(email="user@example.com", username="user1")
        params = user.__dict__
        params["username"] = "user2"
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params = self._additional_params_pop(params)
        params.update(self.add_user_inline_params)
        params.update(
            {
                "emailaddress_set-TOTAL_FORMS": 1,
                "emailaddress_set-INITIAL_FORMS": 1,
                "emailaddress_set-0-verified": True,
                "emailaddress_set-0-primary": True,
                "emailaddress_set-0-id": user.emailaddress_set.first().id,
                "emailaddress_set-0-user": user.id,
            }
        )
        params.update(self._get_user_edit_form_inline_params(user, self._get_org()))
        res = self.client.post(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk]),
            params,
            follow=True,
        )
        user.refresh_from_db()
        self.assertNotIn(
            "<li>User with this Email address already exists.</li>",
            res.content.decode(),
        )
        self.assertEqual(user.username, "user2")

    def test_edit_user_email_exists(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        self._get_org_user()
        user = self._create_user(email="asd@asd.com", username="newTester")
        self._create_org_user(user=user)
        params = user.__dict__
        params["email"] = "test@tester.com"
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("expiration_date", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params = self._additional_params_pop(params)
        params.update(self.add_user_inline_params)
        params.update(
            {
                "emailaddress_set-TOTAL_FORMS": 1,
                "emailaddress_set-INITIAL_FORMS": 1,
                "emailaddress_set-0-verified": True,
                "emailaddress_set-0-primary": True,
                "emailaddress_set-0-id": user.emailaddress_set.first().id,
                "emailaddress_set-0-user": user.id,
            }
        )
        params.update(self._get_user_edit_form_inline_params(user, self._get_org()))
        res = self.client.post(
            reverse(f"admin:{self.app_label}_user_change", args=[user.pk]),
            params,
            follow=True,
        )
        self.assertContains(
            res, "<li>User with this Email address already exists.</li>"
        )

    def test_change_staff_without_group(self):
        self.client.force_login(self._get_admin())
        user = self._create_user(is_staff=True)
        self._create_org_user(user=user)
        params = user.__dict__
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params.pop("phone_number")
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(self._get_user_edit_form_inline_params(user, self._get_org()))
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        r = self.client.post(path, params, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(
            r, "A staff user must belong to a group, please select one."
        )
        user.refresh_from_db()
        self.assertEqual(user.groups.count(), 0)

    def test_change_staff_with_group(self):
        self.client.force_login(self._get_admin())
        user = self._create_operator()
        org = self._get_org()
        self._create_org_user(organization=org, user=user)
        group = Group.objects.get(name="Administrator")
        params = user.__dict__
        params["groups"] = str(group.pk)
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(self._get_user_edit_form_inline_params(user, org))
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        r = self.client.post(path, params, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Please correct the error below.")
        user.refresh_from_db()
        self.assertEqual(user.groups.count(), 1)
        self.assertEqual(user.groups.get(name="Administrator").pk, group.pk)

    def test_staff_cannot_edit_org_owner(self):
        user1 = self._create_user(
            username="user1", email="email1@mail.com", is_staff=True
        )
        user2 = self._create_user(
            username="user2", email="email2@mail.com", is_staff=True
        )
        org = self._get_org()
        org_user2 = self._create_org_user(user=user2, organization=org, is_admin=True)
        self._create_org_user(user=user1, organization=org, is_admin=True)
        group = Group.objects.filter(name="Administrator")
        user1.groups.set(group)
        user2.groups.set(group)
        self.client.force_login(user1)
        path = reverse(f"admin:{self.app_label}_user_change", args=[user2.pk])
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, f'class="readonly">{user2.username}')
        message = (
            "You do not have permission to edit or delete "
            "this user because they are owner of an organization."
        )
        self.assertContains(r, message)

        org_owner = OrganizationOwner.objects.get(organization_user=org_user2)
        org_owner.delete()
        path = reverse(f"admin:{self.app_label}_user_change", args=[user2.pk])
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, f'class="readonly">{user2.username}')

    def _test_change(self, options):
        user1 = None
        user2 = None
        group = Group.objects.get(name="Administrator")
        org = self._get_org()
        for key, user in options.items():
            u = self._create_user(**user.get("fields"))
            self._create_org_user(user=u, organization=org, is_admin=True)
            u.groups.add(group)
            if user1:
                user2 = u
                continue
            user1 = u
        if user1 and not user2:
            user2 = user1
        self.client.force_login(user1)
        params = user2.__dict__
        params["username"] = "newuser1"
        params["groups"] = str(group.pk)
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(self._get_user_edit_form_inline_params(user2, org))
        path = reverse(f"admin:{self.app_label}_user_change", args=[user2.pk])
        r = self.client.post(path, params, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Please correct the error below.")
        user2.refresh_from_db()
        self.assertEqual(user2.username, "newuser1")

    def test_staff_can_edit_staff(self):
        options = {
            "user1": {
                "fields": {
                    "username": "user1",
                    "email": "email1@mail.com",
                    "is_staff": True,
                },
                "is_owner": False,
            },
            "user2": {
                "fields": {
                    "username": "user2",
                    "email": "email2@mail.com",
                    "is_staff": True,
                },
                "is_owner": False,
            },
        }
        self._test_change(options)

    def test_org_owner_can_edit_staff(self):
        options = {
            "user1": {
                "fields": {
                    "username": "user1",
                    "email": "email1@mail.com",
                    "is_staff": True,
                },
                "is_owner": True,
            },
            "user2": {
                "fields": {
                    "username": "user2",
                    "email": "email2@mail.com",
                    "is_staff": True,
                },
                "is_owner": False,
            },
        }
        self._test_change(options)

    def test_org_owner_can_edit_org_owner(self):
        options = {
            "user1": {
                "fields": {
                    "username": "user1",
                    "email": "email1@mail.com",
                    "is_staff": True,
                },
                "is_owner": True,
            }
        }
        self._test_change(options)

    def test_staff_can_edit_itself(self):
        options = {
            "user1": {
                "fields": {
                    "username": "user1",
                    "email": "email1@mail.com",
                    "is_staff": True,
                },
                "is_owner": False,
            }
        }
        self._test_change(options)

    def test_admin_add_user_by_superuser(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        res = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertContains(res, "is_superuser")

    def test_admin_add_user_by_operator(self):
        operator = self._create_operator_with_user_permissions(
            organizations=[self._create_org()]
        )
        self.client.force_login(operator)
        res = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertNotContains(res, "is_superuser")

    def test_admin_add_user_org_required(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testadd",
            email="test@testadd.com",
            password1="tester",
            password2="tester",
            is_staff=True,
            is_superuser=False,
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(
            {
                f"{self.app_label}_organizationuser-TOTAL_FORMS": 1,
                f"{self.app_label}_organizationuser-INITIAL_FORMS": 0,
                f"{self.app_label}_organizationuser-MIN_NUM_FORMS": 0,
                f"{self.app_label}_organizationuser-MAX_NUM_FORMS": 1,
            }
        )
        res = self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
        queryset = User.objects.filter(username="testadd")
        self.assertEqual(queryset.count(), 0)
        self.assertContains(
            res, f'id="id_{self.app_label}_organizationuser-0-organization_error"'
        )

    def test_admin_user_add_form(self):
        self.client.force_login(self._get_admin())
        r = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertContains(r, "first_name")
        self.assertContains(r, "last_name")
        self.assertContains(r, "phone_number")
        self.assertContains(r, "groups")

    def test_add_staff_without_group(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        org = self._get_org()
        params = dict(
            username="testadd",
            email="test@testadd.com",
            password1="tester",
            password2="tester",
            is_staff=True,
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(
            {
                f"{self.app_label}_organizationuser-TOTAL_FORMS": 1,
                f"{self.app_label}_organizationuser-INITIAL_FORMS": 0,
                f"{self.app_label}_organizationuser-MIN_NUM_FORMS": 0,
                f"{self.app_label}_organizationuser-MAX_NUM_FORMS": 1,
                f"{self.app_label}_organizationuser-0-is_admin": "on",
                f"{self.app_label}_organizationuser-0-organization": str(org.pk),
            }
        )
        res = self.client.post(
            reverse(f"admin:{self.app_label}_user_add"), params, follow=True
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(
            res, "A staff user must belong to a group, please select one."
        )
        user = User.objects.filter(username="testadd")
        self.assertEqual(user.count(), 0)

    def test_add_staff_with_group(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        group = Group.objects.get(name="Administrator")
        org = self._get_org()
        params = dict(
            username="testadd",
            email="test@testadd.com",
            password1="tester",
            password2="tester",
            is_staff=True,
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(
            {
                "groups": str(group.pk),
                f"{self.app_label}_organizationuser-TOTAL_FORMS": 1,
                f"{self.app_label}_organizationuser-INITIAL_FORMS": 0,
                f"{self.app_label}_organizationuser-MIN_NUM_FORMS": 0,
                f"{self.app_label}_organizationuser-MAX_NUM_FORMS": 1,
                f"{self.app_label}_organizationuser-0-is_admin": "on",
                f"{self.app_label}_organizationuser-0-organization": str(org.pk),
            }
        )
        res = self.client.post(
            reverse(f"admin:{self.app_label}_user_add"), params, follow=True
        )
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, "Please correct the error below.")
        user = User.objects.filter(username="testadd")
        self.assertEqual(user.count(), 1)

    def test_add_user_fieldsets(self):
        self.client.force_login(self._get_admin())
        r = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Permissions")
        self.assertContains(r, "Personal Info")

    def test_admin_add_superuser_org_not_required(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testadd",
            email="test@testadd.com",
            password1="tester",
            password2="tester",
            is_staff=True,
            is_superuser=True,
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(
            {
                f"{self.app_label}_organizationuser-TOTAL_FORMS": 1,
                f"{self.app_label}_organizationuser-INITIAL_FORMS": 0,
                f"{self.app_label}_organizationuser-MIN_NUM_FORMS": 0,
                f"{self.app_label}_organizationuser-MAX_NUM_FORMS": 1,
            }
        )
        res = self.client.post(
            reverse(f"admin:{self.app_label}_user_add"), params, follow=True
        )
        self.assertNotContains(
            res, f'id="id_{self.app_label}_organizationuser-0-organization_error"'
        )
        self.assertNotContains(res, "Please correct the errors below.")
        queryset = User.objects.filter(username="testadd")
        self.assertEqual(queryset.count(), 1)
        user = queryset.first()
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)

    def test_operator_change_user_permissions(self):
        operator = self._create_operator_with_user_permissions()
        self.client.force_login(operator)
        admin = self._create_admin()
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=[admin.pk])
        )
        self.assertEqual(response.status_code, 302)

    def test_user_add_user(self):
        admin = self._create_administrator(organizations=[self._create_org()])
        self.client.force_login(admin)
        # removing the "add_organizationuser" permission allows
        # achieving more test coverage
        add_organizationuser = Permission.objects.get(
            codename__endswith="add_organizationuser"
        )
        admin.user_permissions.remove(add_organizationuser)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertContains(response, '<input type="text" name="username"')

    def test_organization_owner(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        self._create_org_owner()
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organizationowner_changelist")
        )
        self.assertContains(response, "tester")

    def test_first_org_manager_creates_org_owner(self):
        org = self._get_org()
        user = self._get_user()
        org_user = self._create_org_user(organization=org, user=user, is_admin=True)
        org_owner_qs = OrganizationOwner.objects.all()
        self.assertEqual(org_owner_qs.count(), 1)
        org_owner = org_owner_qs.first()
        self.assertEqual(org_owner.organization, org)
        self.assertEqual(org_owner.organization_user, org_user)

    def test_first_org_member_creates_no_org_owner(self):
        org = self._get_org()
        user = self._get_user()
        self._create_org_user(organization=org, user=user, is_admin=False)
        org_owner_qs = OrganizationOwner.objects.all()
        self.assertEqual(org_owner_qs.count(), 0)

    def test_second_orguser_creates_no_org_owner(self):
        org = self._get_org()
        user = self._get_user()
        org_user = self._create_org_user(organization=org, user=user, is_admin=True)
        user1 = self._create_user(username="user1", email="user1@gmail.com")
        self._create_org_user(organization=org, user=user1, is_admin=True)
        org_owner_qs = OrganizationOwner.objects.all()
        self.assertEqual(org_owner_qs.count(), 1)
        org_owner = org_owner_qs.first()
        self.assertEqual(org_owner.organization, org)
        self.assertEqual(org_owner.organization_user, org_user)

    def test_organzation_add_inline_owner_absent(self):
        self.client.force_login(self._get_admin())
        response = self.client.get(reverse(f"admin:{self.app_label}_organization_add"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Organization owners")

    def test_organzation_change_inline_owner_present(self):
        org = self._create_org()
        self.client.force_login(self._get_admin())
        response = self.client.get(
            reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Organization owner")

    @patch.object(
        OrganizationOwner, "full_clean", side_effect=ValidationError("invalid")
    )
    @patch.object(apps_logger, "exception")
    def test_invalid_org_owner(self, mocked_owner, logger_exception):
        org = self._create_org(name="invalid")
        user = self._create_user(username="invalid", email="invalid@email.com")
        org_user = self._create_org_user(organization=org, user=user, is_admin=True)
        mocked_owner.assert_called_once()
        logger_exception.assert_called_once()
        owner_qs = OrganizationOwner.objects.filter(organization_user=org_user)
        self.assertEqual(owner_qs.count(), 0)

    def test_organization_uuid_field(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        response = self.client.get(reverse(f"admin:{self.app_label}_organization_add"))
        html = '<input type="text" name="name" value="default"'
        self.assertNotContains(response, html)

    def test_organization_admin_copyable_uuid(self):
        org_admin = OrganizationAdmin(Organization, django_admin.site)
        org = self._create_org()
        self.assertEqual(OrganizationAdmin.copyable_fields, ("uuid",))
        self.assertEqual(org_admin.uuid(org), org.pk)

    def test_action_active(self):
        user = User.objects.create(
            username="openwisp",
            password="test",
            email="openwisp@test.com",
            is_active=False,
            expiration_date=localdate() + timedelta(days=1),
        )
        active_user = User.objects.create(
            username="already-active",
            password="test",
            email="already-active@test.com",
            is_active=True,
            expiration_date=localdate() - timedelta(days=1),
        )
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(self._get_admin())
        post_data = {
            "_selected_action": [user.pk, active_user.pk],
            "action": "make_active",
            "csrfmiddlewaretoken": "test",
            "confirmation": "Confirm",
        }
        response = self.client.post(path, post_data, follow=True)
        user.refresh_from_db()
        active_user.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(user.is_active, True)
        self.assertEqual(user.expiration_date, localdate() + timedelta(days=1))
        self.assertEqual(active_user.is_active, True)
        self.assertEqual(active_user.expiration_date, localdate() - timedelta(days=1))
        self.assertContains(response, "Successfully activated 1 user.")
        # Integrations can prefetch relations on the admin queryset; iterator()
        # requires an explicit chunk size when processing those querysets.
        with self.subTest("admin queryset with prefetch"):
            User.objects.filter(pk=user.pk).update(is_active=False)
            model_admin = django_admin.site._registry[User]
            get_queryset = model_admin.get_queryset
            with patch.object(
                model_admin,
                "get_queryset",
                side_effect=lambda request: get_queryset(request).prefetch_related(
                    "groups"
                ),
            ):
                response = self.client.post(path, post_data, follow=True)
            user.refresh_from_db()
            self.assertEqual(response.status_code, 200)
            self.assertTrue(user.is_active)

    def test_action_active_clears_expired_expiration_date(self):
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(self._get_admin())
        test_cases = (
            # Already expired before today: must be cleared before activation.
            ("past expiration date", localdate() - timedelta(days=1), None),
            # Expiring today: should remain valid during activation.
            ("today expiration date", localdate(), localdate()),
        )
        for label, expiration_date, expected_expiration_date in test_cases:
            with self.subTest(label):
                user = User.objects.create(
                    username=f"expired-active-{expiration_date.isoformat()}",
                    password="test",
                    email=f"expired-active-{expiration_date.isoformat()}@test.com",
                    is_active=False,
                    expiration_date=expiration_date,
                )
                post_data = {
                    "_selected_action": [user.pk],
                    "action": "make_active",
                    "csrfmiddlewaretoken": "test",
                    "confirmation": "Confirm",
                }
                response = self.client.post(path, post_data, follow=True)
                user.refresh_from_db()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(user.is_active, True)
                if expected_expiration_date is None:
                    expected_message = (
                        "Successfully activated 1 user and cleared 1 expiration date."
                    )
                else:
                    expected_message = "Successfully activated 1 user."
                self.assertEqual(user.expiration_date, expected_expiration_date)
                self.assertContains(response, expected_message)

    def test_action_active_perms(self):
        org = self._get_org()
        org_user = self._create_org_user(
            organization=org, is_admin=True, user=self._create_user(is_staff=True)
        ).user
        user_obj = self._create_org_user(
            organization=org,
            user=self._create_user(
                username="active-user",
                email="active-user@example.com",
                is_active=False,
            ),
        ).user
        self._test_action_permission(
            path=reverse(f"admin:{self.app_label}_user_changelist"),
            action="make_active",
            user=org_user,
            obj=user_obj,
            message="Successfully activated 1 user.",
            required_perms=["change"],
            extra_payload={"confirmation": True},
        )

    def test_action_inactive(self):
        user = User.objects.create(
            username="openwisp",
            password="test",
            email="openwisp@test.com",
            is_active=True,
        )
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(self._get_admin())
        post_data = {
            "_selected_action": [user.pk],
            "action": "make_inactive",
            "csrfmiddlewaretoken": "test",
            "confirmation": "Confirm",
        }
        response = self.client.post(path, post_data, follow=True)
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(response.status_code, 200)

    def test_action_inactive_perms(self):
        org = self._get_org()
        org_user = self._create_org_user(
            organization=org, is_admin=True, user=self._create_user(is_staff=True)
        ).user
        user_obj = self._create_org_user(
            organization=org,
            user=self._create_user(
                username="active-user", email="active-user@example.com"
            ),
        ).user
        self._test_action_permission(
            path=reverse(f"admin:{self.app_label}_user_changelist"),
            action="make_inactive",
            user=org_user,
            obj=user_obj,
            message="Successfully made 1 user inactive.",
            required_perms=["change"],
            extra_payload={"confirmation": True},
        )

    def test_bulk_user_action_lists_first_ten_users_without_permission(self):
        org = self._get_org()
        operator = self._create_administrator([org])
        users = []
        for index in range(12):
            user = self._create_user(
                username=f"bulk-owner-{index}", email=f"bulk-owner-{index}@example.com"
            )
            self._create_org_user(user=user, organization=org)
            owner_org = self._create_org(
                name=f"Owner organization {index}", slug=f"owner-organization-{index}"
            )
            organization_user = self._create_org_user(user=user, organization=owner_org)
            self._create_org_owner(
                organization_user=organization_user, organization=owner_org
            )
            users.append(user)
        self.client.force_login(operator)

        def user_link(user):
            url = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
            return f'<a href="{url}">{user.username}</a>'

        def get_denial_message(selected_users):
            response = self.client.post(
                reverse(f"admin:{self.app_label}_user_changelist"),
                {
                    "action": "make_inactive",
                    "_selected_action": [user.pk for user in selected_users],
                    "confirmation": "Confirm",
                },
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            return str(list(response.context["messages"])[0])

        with self.subTest("single username without a conjunction or ellipsis"):
            message = get_denial_message(users[:1])
            self.assertEqual(
                message,
                "No users were updated because you do not have permission to modify "
                f"this user: {user_link(users[0])}.",
            )

        with self.subTest("natural conjunction for three usernames"):
            message = get_denial_message(users[:3])
            ordered_users = User.objects.filter(
                pk__in=[user.pk for user in users[:3]]
            ).order_by("-date_joined")
            user_links = [user_link(user) for user in ordered_users]
            self.assertEqual(
                message,
                "No users were updated because you do not have permission to modify "
                f"these users: {user_links[0]}, {user_links[1]} and {user_links[2]}.",
            )

        with self.subTest("lists exactly ten usernames without an ellipsis"):
            message = get_denial_message(users[:10])
            ordered_users = User.objects.filter(
                pk__in=[user.pk for user in users[:10]]
            ).order_by("-date_joined")
            user_links = [user_link(user) for user in ordered_users]
            self.assertEqual(
                message,
                "No users were updated because you do not have permission to modify "
                f"these users: {', '.join(user_links[:-1])} and {user_links[-1]}.",
            )

        with self.subTest("truncated list of more than ten usernames"):
            user_admin = django_admin.site._registry[User]
            # Add a spy on UserAdmin.has_change_permission to verify early return when
            # there are more than 11 offending users.
            with patch.object(
                user_admin,
                "has_change_permission",
                wraps=user_admin.has_change_permission,
            ) as permission_check:
                message = get_denial_message(users)
            object_checks = [
                call for call in permission_check.call_args_list if len(call.args) > 1
            ]
            self.assertEqual(len(object_checks), 11)
            ordered_users = User.objects.filter(
                pk__in=[user.pk for user in users]
            ).order_by("-date_joined")
            user_links = [user_link(user) for user in ordered_users]
            self.assertEqual(
                message,
                "No users were updated because you do not have permission to modify "
                f"these users: {', '.join(user_links[:10])} …",
            )

        with self.subTest("username is escaped in the link"):
            User.objects.filter(pk=users[0].pk).update(
                username='<script>alert("x")</script>'
            )
            message = get_denial_message(users[:1])
            self.assertIn("&lt;script&gt;", message)
            self.assertNotIn("<script>", message)
        self.assertEqual(
            User.objects.filter(
                pk__in=[user.pk for user in users], is_active=True
            ).count(),
            12,
        )

    def test_org_admin_cannot_bulk_activate_or_deactivate_owner(self):
        org = self._get_org()
        owner = self._create_administrator(
            [org], username="owner", email="owner@example.com"
        )
        org_admin = self._create_administrator([org])
        org_user = self._create_user(username="member", email="member@example.com")
        self._create_org_user(user=org_user, organization=org)
        path = reverse(f"admin:{self.app_label}_user_changelist")
        expiration_date = localdate() - timedelta(days=1)

        def assert_denied(action, selected, before, after, confirmed=False):
            owner.refresh_from_db()
            org_user.refresh_from_db()
            self.assertEqual(owner.is_active, before)
            self.assertEqual(org_user.is_active, before)
            self.client.force_login(org_admin)
            post_data = {"action": action, "_selected_action": selected}
            if confirmed:
                post_data["confirmation"] = "Confirm"
            response = self.client.post(path, post_data, follow=True)
            owner.refresh_from_db()
            org_user.refresh_from_db()
            self.assertEqual(owner.is_active, after)
            self.assertEqual(org_user.is_active, after)
            self.assertEqual(owner.expiration_date, expiration_date)
            self.assertEqual(org_user.expiration_date, expiration_date)
            self.assertRedirects(response, path)
            owner_url = reverse(f"admin:{self.app_label}_user_change", args=[owner.pk])
            self.assertContains(
                response,
                "No users were updated because you do not have permission to modify "
                f'this user: <a href="{owner_url}">owner</a>.',
            )
            self.assertNotContains(response, "Successfully")

        User.objects.filter(pk__in=[owner.pk, org_user.pk]).update(
            is_active=True, expiration_date=expiration_date
        )
        with self.subTest("deactivating an owner before confirmation"):
            assert_denied(
                action="make_inactive", selected=[owner.pk], before=True, after=True
            )

        with self.subTest("deactivating an owner after confirmation"):
            assert_denied(
                action="make_inactive",
                selected=[owner.pk],
                before=True,
                after=True,
                confirmed=True,
            )

        with self.subTest("deactivating an owner and member before confirmation"):
            assert_denied(
                action="make_inactive",
                selected=[owner.pk, org_user.pk],
                before=True,
                after=True,
            )

        with self.subTest("deactivating an owner and member after confirmation"):
            assert_denied(
                action="make_inactive",
                selected=[owner.pk, org_user.pk],
                before=True,
                after=True,
                confirmed=True,
            )

        User.objects.filter(pk__in=[owner.pk, org_user.pk]).update(is_active=False)
        with self.subTest("activating an owner before confirmation"):
            assert_denied(
                action="make_active", selected=[owner.pk], before=False, after=False
            )

        with self.subTest("activating an owner after confirmation"):
            assert_denied(
                action="make_active",
                selected=[owner.pk],
                before=False,
                after=False,
                confirmed=True,
            )

        with self.subTest("activating an owner and member before confirmation"):
            assert_denied(
                action="make_active",
                selected=[owner.pk, org_user.pk],
                before=False,
                after=False,
            )

        with self.subTest("activating an owner and member after confirmation"):
            assert_denied(
                action="make_active",
                selected=[owner.pk, org_user.pk],
                before=False,
                after=False,
                confirmed=True,
            )

    def test_owner_and_superuser_can_bulk_change_owner_active_status(self):
        organization = self._get_org()
        owner = self._create_administrator(
            [organization], username="owner", email="owner@example.com"
        )
        member = self._create_user(username="member", email="member@example.com")
        self._create_org_user(user=member, organization=organization)
        superuser = self._create_admin()
        path = reverse(f"admin:{self.app_label}_user_changelist")

        def assert_allowed(actor, action, expected_active):
            self.client.force_login(actor)
            response = self.client.post(
                path,
                {
                    "action": action,
                    "_selected_action": [owner.pk, member.pk],
                    "confirmation": "Confirm",
                },
            )
            owner.refresh_from_db()
            member.refresh_from_db()
            self.assertEqual(response.status_code, 302)
            self.assertEqual(owner.is_active, expected_active)
            self.assertEqual(member.is_active, expected_active)

        with self.subTest("owner can deactivate themselves and a member"):
            assert_allowed(actor=owner, action="make_inactive", expected_active=False)

        with self.subTest("superuser can activate an owner and a member"):
            assert_allowed(actor=superuser, action="make_active", expected_active=True)

        with self.subTest("superuser can deactivate an owner and a member"):
            assert_allowed(
                actor=superuser, action="make_inactive", expected_active=False
            )

        User.objects.filter(pk=owner.pk).update(is_active=True)
        owner.refresh_from_db()
        with self.subTest("active owner can activate a member alongside themselves"):
            self.assertEqual(owner.is_active, True)
            self.assertEqual(member.is_active, False)
            assert_allowed(actor=owner, action="make_active", expected_active=True)

    def test_bulk_user_actions_exclude_other_organizations(self):
        org1 = self._get_org()
        org2 = self._create_org(name="organization 2", slug="organization-2")
        org_admin = self._create_administrator([org1])
        org1_user = self._create_user(username="member", email="member@example.com")
        org2_user = self._create_user(username="user2", email="user2@example.com")
        self._create_org_user(user=org1_user, organization=org1)
        self._create_org_user(user=org2_user, organization=org2)
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(org_admin)

        with self.subTest("deactivation excludes a user from another organization"):
            response = self.client.post(
                path,
                {
                    "action": "make_inactive",
                    "_selected_action": [org1_user.pk, org2_user.pk],
                    "confirmation": "Confirm",
                },
                follow=True,
            )
            org1_user.refresh_from_db()
            org2_user.refresh_from_db()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(org1_user.is_active, False)
            self.assertEqual(org2_user.is_active, True)
            self.assertNotContains(response, "No users were updated")
            self.assertNotContains(response, org2_user.username)

        User.objects.filter(pk=org2_user.pk).update(is_active=False)
        with self.subTest("activation excludes a user from another organization"):
            response = self.client.post(
                path,
                {
                    "action": "make_active",
                    "_selected_action": [org1_user.pk, org2_user.pk],
                    "confirmation": "Confirm",
                },
                follow=True,
            )
            org1_user.refresh_from_db()
            org2_user.refresh_from_db()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(org1_user.is_active, True)
            self.assertEqual(org2_user.is_active, False)
            self.assertNotContains(response, "No users were updated")
            self.assertNotContains(response, org2_user.username)

        with self.subTest("denial does not disclose an unmanaged user"):
            owner = self._create_administrator(
                [org1], username="owner", email="owner@example.com"
            )
            owner_org = self._create_org(name="Owner org", slug="owner-org")
            membership = self._create_org_user(user=owner, organization=owner_org)
            self._create_org_owner(organization_user=membership, organization=owner_org)
            response = self.client.post(
                path,
                {
                    "action": "make_inactive",
                    "_selected_action": [owner.pk, org2_user.pk],
                    "confirmation": "Confirm",
                },
                follow=True,
            )
            self.assertContains(response, "this user:")
            message = str(list(response.context["messages"])[0])
            self.assertIn(f">{owner.username}</a>", message)
            self.assertNotContains(response, org2_user.username)

    def test_action_confirmation_page(self):
        user = User.objects.create(
            username="openwisp",
            password="test",
            email="openwisp@test.com",
            is_active=True,
        )
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(self._get_admin())
        post_data = {
            "_selected_action": [user.pk],
            "action": "make_active",
            "csrfmiddlewaretoken": "test",
        }
        response = self.client.post(path, post_data, follow=True)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(response.status_code, 200)

    def test_superuser_delete_operator(self):
        user = self._create_operator()
        org = self._create_org()
        org_user = self._create_org_user(user=user, organization=org, is_admin=True)
        post_data = {
            "_selected_action": [user.pk],
            "action": "delete_selected",
            "post": "yes",
        }
        self.client.force_login(self._get_admin())
        path = reverse(f"admin:{self.app_label}_user_changelist")
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.filter(pk=user.pk)
        org_user_qs = OrganizationUser.objects.filter(pk=org_user.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(user_qs.count(), 0)
        self.assertEqual(org_user_qs.count(), 0)

    def test_delete_selected_overridden_action_perms(self):
        org = self._get_org()
        administrator_group = Group.objects.get(name="Administrator")
        administrator_group.permissions.remove(
            Permission.objects.get(codename=f"delete_{User._meta.model_name}")
        )
        administrator = self._create_administrator([org])

        user_obj = self._create_org_user(
            organization=org,
            user=self._create_user(
                username="delete-user", email="delete-user@example.com"
            ),
        ).user
        self._test_action_permission(
            path=reverse(f"admin:{self.app_label}_user_changelist"),
            action="delete_selected_overridden",
            user=administrator,
            obj=user_obj,
            message="Successfully deleted 1 user.",
            required_perms=["delete"],
            extra_payload={"post": "yes"},
        )

    def test_staff_delete_staff(self):
        org = self._create_org()
        staff = self._create_user(
            username="staff", is_staff=True, email="staff@gmail.com"
        )
        group = Group.objects.filter(name="Administrator")
        staff.groups.set(group)
        self._create_org_user(organization=org, user=staff, is_admin=True)
        op = self._create_operator()
        op.groups.set(group)
        self._create_org_user(organization=org, user=op, is_admin=True)
        post_data = {
            "_selected_action": [op.pk],
            "action": "delete_selected_overridden",
            "post": "yes",
        }
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(staff)
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.filter(pk=op.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(user_qs.count(), 0)
        self.assertContains(r, "Successfully deleted 1 user")

    def test_superuser_delete_staff(self):
        org = self._create_org()
        group = Group.objects.filter(name="Administrator")
        op = self._create_operator()
        op.groups.set(group)
        self._create_org_user(organization=org, user=op, is_admin=True)
        post_data = {
            "_selected_action": [op.pk],
            "action": "delete_selected_overridden",
            "post": "yes",
        }
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(self._get_admin())
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.filter(pk=op.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(user_qs.count(), 0)
        self.assertContains(r, "Successfully deleted 1 user")

    def test_staff_delete_org_owner(self):
        org = self._create_org()
        staff = self._create_user(
            username="staff", is_staff=True, email="staff@gmail.com"
        )
        group = Group.objects.filter(name="Administrator")
        staff.groups.set(group)
        op = self._create_operator()
        op.groups.set(group)
        self._create_org_user(organization=org, user=op, is_admin=True)
        self._create_org_user(organization=org, user=staff, is_admin=True)
        path = reverse(f"admin:{self.app_label}_user_changelist")
        post_data = {
            "action": "delete_selected_overridden",
            "_selected_action": [op.pk],
            "post": "yes",
        }
        self.client.force_login(staff)
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.filter(pk=op.pk)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, f"delete 1 organization owner: {op.username}")
        self.assertEqual(user_qs.count(), 1)

    def test_superuser_delete_org_owner(self):
        org = self._create_org()
        group = Group.objects.filter(name="Administrator")
        op = self._create_operator()
        op.groups.set(group)
        self._create_org_user(organization=org, user=op, is_admin=True)
        path = reverse(f"admin:{self.app_label}_user_changelist")
        post_data = {
            "action": "delete_selected_overridden",
            "_selected_action": [op.pk],
            "post": "yes",
        }
        self.client.force_login(self._get_admin())
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.filter(pk=op.pk)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Successfully deleted 1 user")
        self.assertEqual(user_qs.count(), 0)

    def test_staff_bulk_delete(self):
        org = self._create_org()
        group = Group.objects.filter(name="Administrator")
        staff = self._create_user(
            username="staff", is_staff=True, email="staff@gmail.com"
        )
        staff.groups.set(group)
        op1 = self._create_user(username="op1", is_staff=True, email="op1@gmail.com")
        op2 = self._create_user(username="op2", is_staff=True, email="op2@gmail.com")
        op1.groups.set(group)
        op2.groups.set(group)
        self._create_org_user(organization=org, user=op1, is_admin=True)
        self._create_org_user(organization=org, user=op2, is_admin=True)
        self._create_org_user(organization=org, user=staff, is_admin=True)
        post_data = {
            "action": "delete_selected_overridden",
            "_selected_action": [op1.pk, op2.pk],
        }
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(staff)
        r = self.client.post(path, post_data, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, f"delete 1 organization owner: {op1.username}")
        post_data.update({"post": "yes"})
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.all()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Successfully deleted 1 user")
        self.assertEqual(user_qs.count(), 3)
        self.assertEqual(user_qs.filter(pk=op2.pk).count(), 0)
        self.assertEqual(user_qs.filter(pk=op1.pk).count(), 1)

    def test_superuser_bulk_delete(self):
        org = self._create_org()
        group = Group.objects.filter(name="Administrator")
        op1 = self._create_user(username="op1", is_staff=True, email="op1@gmail.com")
        op2 = self._create_user(username="op2", is_staff=True, email="op2@gmail.com")
        op1.groups.set(group)
        op2.groups.set(group)
        self._create_org_user(organization=org, user=op1, is_admin=True)
        self._create_org_user(organization=org, user=op2, is_admin=True)
        post_data = {
            "action": "delete_selected_overridden",
            "_selected_action": [op1.pk, op2.pk],
            "post": "yes",
        }
        path = reverse(f"admin:{self.app_label}_user_changelist")
        self.client.force_login(self._get_admin())
        r = self.client.post(path, post_data, follow=True)
        user_qs = User.objects.all()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Successfully deleted 2 users")
        self.assertEqual(user_qs.count(), 2)

    def test_admin_user_has_change_org_perm(self):
        user = self._get_user()
        group = Group.objects.filter(name="Administrator")
        user.groups.set(group)
        self.assertIn(
            f"{self.app_label}.change_organization", user.get_all_permissions()
        )

    def test_can_change_org(self):
        org = self._get_org()
        user = self._create_user(
            username="change", password="change", email="email@email.com", is_staff=True
        )
        group = Group.objects.filter(name="Administrator")
        user.groups.set(group)
        org_user = self._create_org_user(user=user, organization=org, is_admin=True)
        path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])

        with self.subTest("org owner can change org"):
            self.client.force_login(user)
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, f'<input type="text" name="name" value="{org.name}"')

        with self.subTest("managers can change org"):
            OrganizationOwner.objects.all().delete()
            self.client.force_login(user)
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, f'<input type="text" name="name" value="{org.name}"')

        with self.subTest("member can not edit org"):
            OrganizationOwner.objects.all().delete()
            org_user.is_admin = False
            org_user.save()
            self.client.force_login(user)
            r = self.client.get(path)
            self.assertEqual(r.status_code, 302)

    def test_only_superuser_has_add_delete_org_perm(self):
        user = self._create_user(
            username="change", password="change", email="email@email.com", is_staff=True
        )
        group = Group.objects.filter(name="Administrator")
        user.groups.set(group)
        org = self._get_org()
        add_params = {
            "name": "new org",
            "slug": "new",
            "owner-TOTAL_FORMS": "0",
            "owner-INITIAL_FORMS": "0",
            "owner-MIN_NUM_FORMS": "0",
            "owner-MAX_NUM_FORMS": "1",
        }
        delete_params = {
            "action": "delete_selected",
            "_selected_action": [org.pk],
            "post": "yes",
        }
        add_params.update(self._get_org_edit_form_inline_params(user, org))
        add_path = reverse(f"admin:{self.app_label}_organization_add")
        delete_path = reverse(f"admin:{self.app_label}_organization_changelist")

        with self.subTest("Administrators can not add org"):
            self.client.force_login(user)
            r = self.client.post(add_path, add_params, follow=True)
            self.assertEqual(r.status_code, 403)
            orgs = Organization.objects.filter(slug="new")
            self.assertEqual(orgs.count(), 0)

        with self.subTest("Administrators can not delete org"):
            self.client.force_login(user)
            r = self.client.post(delete_path, delete_params, follow=True)
            self.assertEqual(r.status_code, 200)
            orgs = Organization.objects.filter(pk=org.pk)
            self.assertEqual(orgs.count(), 1)

        with self.subTest("superuser can add org"):
            self.client.force_login(self._get_admin())
            r = self.client.post(add_path, add_params, follow=True)
            self.assertEqual(r.status_code, 200)
            orgs = Organization.objects.get(name="new org")
            self.assertEqual(orgs.name, "new org")

        with self.subTest("superuser can delete org"):
            self.client.force_login(self._get_admin())
            r = self.client.post(delete_path, delete_params, follow=True)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "Successfully deleted 1 organization")
            orgs = Organization.objects.filter(pk=org.pk)
            self.assertEqual(orgs.count(), 0)

    def test_can_change_inline_org_owner(self):
        user1 = self._create_user(
            username="user1", password="user1", email="email1@email.com", is_staff=True
        )
        user2 = self._create_user(
            username="user2", password="user2", email="email2@email.com", is_staff=True
        )
        group = Group.objects.filter(name="Administrator")
        user1.groups.set(group)
        user2.groups.set(group)
        org = self._get_org()
        org_user = self._create_org_user(user=user1, organization=org, is_admin=True)
        org_owner = OrganizationOwner.objects.get(organization_user=org_user)
        org_user2 = self._create_org_user(organization=org, user=user2, is_admin=True)
        params = {
            "name": org.name,
            "slug": org.slug,
            "is_active": "on",
            "owner-TOTAL_FORMS": "1",
            "owner-INITIAL_FORMS": "1",
            "owner-MIN_NUM_FORMS": "0",
            "owner-MAX_NUM_FORMS": "1",
            "owner-0-organization_user": f"{org_user.pk}",
            "owner-0-organization": f"{org.pk}",
            "owner-0-id": f"{org_owner.pk}",
        }
        path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
        with self.subTest("manager can not edit inline org owner"):
            self.client.force_login(user2)
            params.update(self._get_org_edit_form_inline_params(user2, org))
            params.update({"owner-0-organization_user": f"{org_user2.pk}"})
            r = self.client.post(path, params, follow=True)
            self.assertEqual(r.status_code, 200)
            org_owners = OrganizationOwner.objects.filter(organization_user=org_user2)
            self.assertEqual(org_owners.count(), 0)

        with self.subTest("owner can edit inline org owner"):
            self.client.force_login(user1)
            params.update(self._get_org_edit_form_inline_params(user1, org))
            params.update({"owner-0-organization_user": f"{org_user2.pk}"})
            r = self.client.post(path, params, follow=True)
            self.assertEqual(r.status_code, 200)
            org_owners = OrganizationOwner.objects.filter(organization_user=org_user2)
            self.assertEqual(org_owners.count(), 1)

        with self.subTest("superuser can edit inline org owner"):
            params.update(self._get_org_edit_form_inline_params(self._get_admin(), org))
            self.client.force_login(self._get_admin())
            user3 = self._create_user(
                username="user3",
                password="user3",
                email="email3@email.com",
                is_staff=True,
            )
            user3.groups.set(group)
            org_user3 = self._create_org_user(
                organization=org, user=user3, is_admin=True
            )
            params.update({"owner-0-organization_user": f"{org_user3.pk}"})
            r = self.client.post(path, params, follow=True)
            self.assertEqual(r.status_code, 200)
            org_owners = OrganizationOwner.objects.filter(organization_user=org_user3)
            self.assertEqual(org_owners.count(), 1)

    def test_only_superuser_can_delete_inline_org_owner(self):
        org = self._get_org()
        user = self._create_user(
            username="change", password="change", email="email@email.com", is_staff=True
        )
        group = Group.objects.filter(name="Administrator")
        user.groups.set(group)
        self._create_org_user(organization=org, user=user, is_admin=True)
        path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])

        with self.subTest("org owners can not delete inline org owner"):
            self.client.force_login(user)
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertNotContains(r, '-DELETE">Delete')

        with self.subTest("managers can not delete inline org owner"):
            user1 = self._create_user(
                username="change1",
                password="change1",
                email="email1@email.com",
                is_staff=True,
            )
            user1.groups.set(group)
            self._create_org_user(organization=org, user=user1, is_admin=True)
            self.client.force_login(user1)
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertNotContains(r, '-DELETE">Delete')

        with self.subTest("superuser can delete inline org owner"):
            self.client.force_login(self._get_admin())
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, '-DELETE">Delete')

    def test_disabled_organization_change_form(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        org = self._create_org(name="disabled-admin-org", is_active=False)
        path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
        disable_help_text = (
            "Disabling makes the organization and its objects read-only, "
            "and only superusers can re-enable it."
        )
        enable_help_text = (
            "Enabling makes the organization and its objects editable "
            "again, and its managers regain access."
        )

        with self.subTest("disabled organization shows the enabling help text"):
            response = self.client.get(path)
            self.assertContains(response, enable_help_text)
            self.assertNotContains(response, disable_help_text)

        with self.subTest("disabled organization form only permits changing is_active"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(
                response, f'<input type="text" name="name" value="{org.name}"'
            )
            self.assertContains(response, org.name)
            self.assertContains(response, 'name="is_active"')

        with self.subTest("re-enabling disabled org works"):
            params = {
                "is_active": "on",
                "owner-TOTAL_FORMS": "0",
                "owner-INITIAL_FORMS": "0",
                "owner-MIN_NUM_FORMS": "0",
                "owner-MAX_NUM_FORMS": "1",
            }
            params.update(self._get_org_edit_form_inline_params(admin, org))
            response = self.client.post(path, params, follow=True)
            self.assertNotContains(response, "Please correct the error below.")
            org.refresh_from_db()
            self.assertEqual(org.is_active, True)

        with self.subTest("active organization shows the disabling help text"):
            response = self.client.get(path)
            self.assertContains(response, disable_help_text)
            self.assertNotContains(response, enable_help_text)

    def test_disable_organization_with_owner(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        org = self._create_org(name="org-with-owner")
        user = self._create_user(
            username="ownerdisable", email="ownerdisable@example.com"
        )
        org_user = self._create_org_user(organization=org, user=user, is_admin=True)
        org_owner = OrganizationOwner.objects.get(organization_user=org_user)
        path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
        params = {
            "name": org.name,
            "slug": org.slug,
            # An owner must not prevent disabling the organization.
            "is_active": "",
            "owner-TOTAL_FORMS": "1",
            "owner-INITIAL_FORMS": "1",
            "owner-MIN_NUM_FORMS": "0",
            "owner-MAX_NUM_FORMS": "1",
            "owner-0-organization_user": f"{org_user.pk}",
            "owner-0-organization": f"{org.pk}",
            "owner-0-id": f"{org_owner.pk}",
        }
        params.update(self._get_org_edit_form_inline_params(admin, org))
        response = self.client.post(path, params, follow=True)
        self.assertNotContains(
            response, "Cannot assign an owner to a disabled organization"
        )
        self.assertNotContains(response, "Please correct the error")
        org.refresh_from_db()
        self.assertEqual(org.is_active, False)
        self.assertEqual(OrganizationOwner.objects.filter(pk=org_owner.pk).count(), 1)

    def test_organization_owner_inline_disabled_organization(self):
        admin = self._get_admin()
        self.client.force_login(admin)

        with self.subTest("Don't allow adding new owners"):
            org = self._create_org(name="disabled-owner-add", is_active=False)
            user = self._create_user(username="dis-add", email="dis-add@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
            params = {
                "is_active": "",
                "owner-TOTAL_FORMS": "1",
                "owner-INITIAL_FORMS": "0",
                "owner-MIN_NUM_FORMS": "0",
                "owner-MAX_NUM_FORMS": "1",
                "owner-0-organization_user": f"{org_user.pk}",
                "owner-0-organization": f"{org.pk}",
            }
            params.update(self._get_org_edit_form_inline_params(admin, org))
            response = self.client.post(path, params)
            self.assertEqual(response.status_code, 302)
            self.assertNotContains(self.client.get(response.url), "errorlist")
            self.assertEqual(
                OrganizationOwner.objects.filter(organization=org).count(), 0
            )

        with self.subTest("Don't allow changing existing owners"):
            org = self._create_org(name="disabled-owner-change")
            user1 = self._create_user(
                username="dis-change1", email="dis-change1@example.com"
            )
            user2 = self._create_user(
                username="dis-change2", email="dis-change2@example.com"
            )
            org_user1 = self._create_org_user(
                organization=org, user=user1, is_admin=True
            )
            org_user2 = self._create_org_user(organization=org, user=user2)
            org_owner = OrganizationOwner.objects.get(organization_user=org_user1)
            # Disable organization
            org.is_active = False
            org.save()
            path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
            params = {
                "is_active": "",
                "owner-TOTAL_FORMS": "1",
                "owner-INITIAL_FORMS": "1",
                "owner-MIN_NUM_FORMS": "0",
                "owner-MAX_NUM_FORMS": "1",
                "owner-0-organization_user": f"{org_user2.pk}",
                "owner-0-organization": f"{org.pk}",
                "owner-0-id": f"{org_owner.pk}",
            }
            params.update(self._get_org_edit_form_inline_params(admin, org))
            response = self.client.post(path, params)
            self.assertEqual(response.status_code, 302)
            self.assertNotContains(self.client.get(response.url), "errorlist")
            org_owner.refresh_from_db()
            self.assertEqual(org_owner.organization_user, org_user1)

        with self.subTest(
            "Allow deleting organization owner even if organization is disabled"
        ):
            path = reverse(f"admin:{self.app_label}_organization_change", args=[org.pk])
            params = {
                "is_active": "",
                "owner-TOTAL_FORMS": "1",
                "owner-INITIAL_FORMS": "1",
                "owner-MIN_NUM_FORMS": "0",
                "owner-MAX_NUM_FORMS": "1",
                "owner-0-organization_user": f"{org_user1.pk}",
                "owner-0-organization": f"{org.pk}",
                "owner-0-id": f"{org_owner.pk}",
                "owner-0-DELETE": "on",
            }
            params.update(self._get_org_edit_form_inline_params(admin, org))
            self.client.post(path, params, follow=True)
            self.assertEqual(
                OrganizationOwner.objects.filter(pk=org_owner.pk).count(), 0
            )

    def test_disabled_org_inlines_centrally_write_protected(self):
        # The parent admin protects inlines that do not use the mixin themselves.
        org_admin = OrganizationAdmin(Organization, django_admin.site)
        active_org = self._create_org(name="active-inline-org")
        disabled_org = self._create_org(name="disabled-inline-org", is_active=False)
        request = RequestFactory().get("/")
        request.user = self._get_admin()
        excluded = tuple(self._get_disabled_org_test_excluded_inline())
        inlines = [
            inline
            for inline in org_admin.get_inline_instances(request, disabled_org)
            if not (excluded and isinstance(inline, excluded))
        ]
        self._test_disabled_org_admin_inline_readonly(
            org_admin, disabled_org, active_obj=active_org, inline_admins=inlines
        )

    def test_organization_user_admin_disabled_organization(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        org = self._create_org(name="disabled-orguser-admin")
        user = self._create_user(
            username="dis-orguser", email="dis-orguser@example.com"
        )
        org_user = self._create_org_user(organization=org, user=user)
        org.is_active = False
        org.save()
        change_path = reverse(
            f"admin:{self.app_label}_organizationuser_change", args=[org_user.pk]
        )

        with self.subTest("superuser can view but cannot change disabled membership"):
            # View access remains; only the write is rejected.
            response = self.client.get(change_path)
            self.assertEqual(response.status_code, 200)
            response = self.client.post(
                change_path,
                {
                    "user": str(user.pk),
                    "organization": str(org.pk),
                    "is_admin": "on",
                },
                follow=True,
            )
            self.assertEqual(response.status_code, 403)
            org_user.refresh_from_db()
            self.assertFalse(org_user.is_admin)

        with self.subTest("superuser can delete disabled membership"):
            delete_path = reverse(
                f"admin:{self.app_label}_organizationuser_delete", args=[org_user.pk]
            )
            response = self.client.post(delete_path, {"post": "yes"}, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(OrganizationUser.objects.filter(pk=org_user.pk).count(), 0)

    def test_user_admin_inline_disabled_organization(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        org = self._create_org(name="disabled-user-inline", is_active=False)
        params = dict(
            username="disableduserinline",
            email="disableduserinline@example.com",
            password1="tester",
            password2="tester",
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        params.update(
            {
                f"{self.app_label}_organizationuser-TOTAL_FORMS": 1,
                f"{self.app_label}_organizationuser-0-organization": str(org.pk),
            }
        )
        res = self.client.post(
            reverse(f"admin:{self.app_label}_user_add"), params, follow=True
        )
        formset = next(
            inline.formset
            for inline in res.context["inline_admin_formsets"]
            if inline.formset.model == OrganizationUser
        )
        self.assertEqual(
            formset.errors[0]["organization"],
            ["Select a valid choice. That choice is not one of the available choices."],
        )
        self.assertEqual(User.objects.filter(username="disableduserinline").count(), 0)

    def test_user_inline_org_picker_sets_exclude_disabled_parameter(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "exclude_disabled=true")

    def test_user_admin_change_with_disabled_org_membership(self):
        admin = self._get_admin()
        self.client.force_login(admin)
        org = self._create_org(name="disabled-membership-org")
        user = self._create_user(
            username="memberofdisabled", email="memberofdisabled@example.com"
        )
        org_user = self._create_org_user(organization=org, user=user, is_admin=True)
        org.is_active = False
        org.save()
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        inline_prefix = f"{self.app_label}_organizationuser"

        def _base_params():
            params = user.__dict__.copy()
            params["groups"] = []
            params.pop("phone_number", None)
            params.pop("password", None)
            params.pop("_password", None)
            params.pop("last_login")
            params.pop("password_updated")
            params.pop("password_based_token")
            params.pop("expiration_date", None)
            params = self._additional_params_pop(params)
            params.update(self.add_user_inline_params)
            params.update(self._get_user_edit_form_inline_params(user, org))
            return params

        with self.subTest("disabled-org membership is rendered read-only"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "disabled-membership-org")
            self.assertContains(
                response, f'name="{inline_prefix}-0-organization" disabled'
            )

        with self.subTest("editing an unrelated field saves without error"):
            params = _base_params()
            params["first_name"] = "Changed"
            # Disabled fields are omitted from browser submissions.
            params.update(
                {
                    f"{inline_prefix}-TOTAL_FORMS": 1,
                    f"{inline_prefix}-INITIAL_FORMS": 1,
                    f"{inline_prefix}-MIN_NUM_FORMS": 0,
                    f"{inline_prefix}-MAX_NUM_FORMS": 1000,
                    f"{inline_prefix}-0-id": str(org_user.pk),
                }
            )
            response = self.client.post(path, params, follow=True)
            self.assertNotContains(response, "Please correct the error")
            self.assertNotContains(response, "Select a valid choice")
            user.refresh_from_db()
            self.assertEqual(user.first_name, "Changed")
            # Preserve the disabled membership when another user field changes.
            org_user.refresh_from_db()
            self.assertEqual(org_user.organization_id, org.pk)
            self.assertEqual(org_user.is_admin, True)

        with self.subTest("a new active-org membership can be added alongside it"):
            active_org = self._create_org(name="active-alongside-org")
            params = _base_params()
            params.update(
                {
                    f"{inline_prefix}-TOTAL_FORMS": 2,
                    f"{inline_prefix}-INITIAL_FORMS": 1,
                    f"{inline_prefix}-MIN_NUM_FORMS": 0,
                    f"{inline_prefix}-MAX_NUM_FORMS": 1000,
                    f"{inline_prefix}-0-id": str(org_user.pk),
                    f"{inline_prefix}-1-organization": str(active_org.pk),
                    f"{inline_prefix}-1-is_admin": "on",
                }
            )
            response = self.client.post(path, params, follow=True)
            self.assertNotContains(response, "Please correct the error")
            self.assertEqual(
                OrganizationUser.objects.filter(
                    user=user, organization=active_org
                ).count(),
                1,
            )

    def test_owner_membership_change_permissions(self):
        org1 = self._create_org(name="owned", slug="owned")
        org2 = self._create_org(name="other", slug="other")
        org1_owner = self._create_administrator([org1])
        org_admin = self._create_administrator(
            [org1, org2],
            username="org_admin",
            email="org_admin@example.com",
        )
        manager_replacement = self._create_user(
            username="manager_replacement", email="manager_replacement@example.com"
        )
        self._create_org_user(user=manager_replacement, organization=org2)
        owner_replacement = self._create_user(
            username="owner_replacement", email="owner_replacement@example.com"
        )
        self._create_org_user(user=owner_replacement, organization=org1)
        superuser_replacement = self._create_user(
            username="superuser_replacement", email="superuser_replacement@example.com"
        )
        membership = OrganizationUser.objects.get(user=org1_owner, organization=org1)
        owner_record = OrganizationOwner.objects.get(organization_user=membership)
        url = reverse(
            f"admin:{self.app_label}_organizationuser_change", args=[membership.pk]
        )

        def assert_owner_membership_unchanged():
            membership.refresh_from_db()
            self.assertEqual(membership.user, org1_owner)
            self.assertEqual(membership.organization, org1)
            self.assertEqual(membership.is_admin, True)
            owner_record.refresh_from_db()
            self.assertEqual(owner_record.organization, org1)
            self.assertEqual(owner_record.organization_user_id, membership.pk)

        self.client.force_login(org_admin)

        with self.subTest("Org admin can view but not edit the owner membership"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'name="_save"')
            self.assertNotContains(response, 'name="user"')
            self.assertNotContains(response, 'name="organization"')

        with self.subTest("Org admin cannot replace the owner"):
            response = self.client.post(
                url, {"user": manager_replacement.pk, "organization": org1.pk}
            )
            self.assertEqual(response.status_code, 403)
            assert_owner_membership_unchanged()

        with self.subTest("Org admin cannot move the owner membership"):
            response = self.client.post(
                url, {"user": org1_owner.pk, "organization": org2.pk}
            )
            self.assertEqual(response.status_code, 403)
            assert_owner_membership_unchanged()

        with self.subTest("Org admin can still edit an ordinary membership"):
            ordinary_user = self._create_user(
                username="ordinary_user", email="ordinary_user@example.com"
            )
            org_user = self._create_org_user(user=ordinary_user, organization=org1)
            ordinary_url = reverse(
                f"admin:{self.app_label}_organizationuser_change",
                args=[org_user.pk],
            )
            response = self.client.post(
                ordinary_url,
                {"user": ordinary_user.pk, "organization": org2.pk},
            )
            self.assertEqual(response.status_code, 302)
            org_user.refresh_from_db()
            self.assertEqual(org_user.organization, org2)

        with self.subTest("Owner cannot change their membership directly"):
            self.client.force_login(org1_owner)
            response = self.client.post(
                url, {"user": owner_replacement.pk, "organization": org1.pk}
            )
            self.assertEqual(response.status_code, 403)
            assert_owner_membership_unchanged()

        self.client.force_login(self._get_admin())
        with self.subTest("Superuser can transfer ownership within the organization"):
            response = self.client.post(
                url,
                {
                    "user": superuser_replacement.pk,
                    "organization": org1.pk,
                    "is_admin": "on",
                },
            )
            self.assertEqual(response.status_code, 302)
            membership.refresh_from_db()
            self.assertEqual(membership.user, superuser_replacement)
            self.assertEqual(membership.organization, org1)

    def test_delete_org_user(self):
        self.client.force_login(self._get_admin())
        user1 = self._create_user(username="user1", email="user1@email.com")
        org1 = self._create_org(name="org1")
        org_user = self._create_org_user(user=user1, organization=org1, is_admin=True)

        with self.subTest("test delete org user which belongs to owner"):
            post_data = {"post": "yes"}
            url = reverse(
                f"admin:{self.app_label}_organizationuser_delete", args=[org_user.pk]
            )
            r = self.client.post(url, post_data, follow=True)
            qs = OrganizationUser.objects.filter(organization=org1, user=user1)
            self.assertEqual(r.status_code, 200)
            msg = (
                "t delete this organization user because it "
                "belongs to an organization owner"
            )
            self.assertContains(r, msg)
            self.assertEqual(qs.count(), 1)

        with self.subTest("test delete org user which belongs to no owner"):
            org2 = self._create_org(name="org2")
            org_u = self._create_org_user(user=user1, organization=org2, is_admin=False)
            post_data = {"post": "yes"}
            url = reverse(
                f"admin:{self.app_label}_organizationuser_delete", args=[org_u.pk]
            )
            r = self.client.post(url, post_data, follow=True)
            qs = OrganizationUser.objects.filter(organization=org2, user=user1)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "was deleted successfully.")
            self.assertEqual(qs.count(), 0)

        with self.subTest("Can not delete only owner's org user with action"):
            post_data = {
                "action": "delete_selected_overridden",
                "_selected_action": [org_user.pk],
                "post": "yes",
            }
            url = reverse(f"admin:{self.app_label}_organizationuser_changelist")
            # django-reversion adds ~4 queries
            with self.assertNumQueries(12):
                r = self.client.post(url, post_data, follow=True)
            qs = OrganizationUser.objects.filter(user=user1, organization=org1)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "t delete organization users which belong to owners")
            self.assertEqual(qs.count(), 1)

        with self.subTest("delete org users with some belonging to owners"):
            org2 = self._create_org(name="org2")
            org_user2 = self._create_org_user(user=user1, organization=org2)
            post_data = {
                "action": "delete_selected_overridden",
                "_selected_action": [org_user.pk, org_user2.pk],
            }
            url = reverse(f"admin:{self.app_label}_organizationuser_changelist")
            r = self.client.post(url, post_data, follow=True)
            self.assertEqual(r.status_code, 200)
            msg = (
                "t delete 1 organization user because "
                "it belongs to an organization owner"
            )
            self.assertContains(r, msg)
            post_data.update({"post": "yes"})
            # django-reversion adds ~4 queries
            with self.assertNumQueries(21):
                r = self.client.post(url, post_data, follow=True)
            qs = OrganizationUser.objects.filter(pk__in=[org_user.pk, org_user2.pk])
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, "Successfully deleted 1 organization user.")
            self.assertEqual(qs.count(), 1)
            self.assertEqual(qs.first().organization, org1)

    def test_delete_selected_overridden_org_user_action_perms(self):
        org = self._get_org()
        user = self._create_org_user(
            organization=org, is_admin=True, user=self._create_user(is_staff=True)
        ).user
        org_user_obj = self._create_org_user(
            organization=org,
            user=self._create_user(
                username="delete-user", email="delete-user@example.com"
            ),
        )
        self._test_action_permission(
            path=reverse(f"admin:{self.app_label}_organizationuser_changelist"),
            action="delete_selected_overridden",
            user=user,
            obj=org_user_obj,
            message="Successfully deleted 1 organization user.",
            required_perms=["delete"],
            extra_payload={"post": "yes"},
        )

    @capture_any_output()
    def test_admin_add_user_with_invalid_email(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        params = dict(
            username="testmail",
            email="test@invalid.com",
            password1="tester",
            password2="tester",
        )
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())
        with patch("allauth.account.models.EmailAddress.objects.add_email") as mocked:
            mocked.side_effect = smtplib.SMTPSenderRefused(
                501, "5.1.7 Bad sender address syntax", "test_name@test_domain"
            )
            self.client.post(reverse(f"admin:{self.app_label}_user_add"), params)
            mocked.assert_called_once()

    def test_admin_menu_groups(self):
        # Test menu group (openwisp-utils menu group) for User, Organization,
        # Organization Owner and Organization User models
        admin = self._create_admin()
        self.client.force_login(admin)
        models = [
            "user",
            "organization",
            "organizationowner",
            "organizationuser",
            "group",
        ]
        response = self.client.get(reverse("admin:index"))
        for model in models:
            with self.subTest(f"test menu group link for {model} model"):
                url = reverse(f"admin:{self.app_label}_{model}_changelist")
                self.assertContains(response, f'class="mg-link" href="{url}"')
        with self.subTest("test user and organization group is registered"):
            self.assertContains(
                response,
                '<div class="mg-dropdown-label">Users & Organizations </div>',
                html=True,
            )

    def test_expiration_date_field_in_admin_form(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        user = self._get_user()
        response = self.client.get(
            reverse(f"admin:{self.app_label}_user_change", args=(user.pk,))
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "expiration_date")
        self.assertContains(response, "Account expiration")
        content = response.content.decode()
        self.assertLess(
            content.index("Account expiration"),
            content.index("Personal info"),
        )

    def test_expiration_date_field_in_admin_add_form(self):
        admin = self._create_admin()
        self.client.force_login(admin)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_add"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "expiration_date")
        self.assertContains(response, "Account expiration")
        content = response.content.decode()
        self.assertLess(
            content.index("Account expiration"),
            content.index("Personal Info"),
        )

    def test_admin_with_change_permission_can_update_expiration_date(self):
        org = self._get_org()
        administrator = self._create_administrator([org])
        user = self._create_user(
            username="expirable",
            email="expirable@example.com",
        )
        self._create_org_user(organization=org, user=user)
        self.client.force_login(administrator)
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        params = user.__dict__
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params["expiration_date"] = str(now().date() + timedelta(days=14))
        params = self._additional_params_pop(params)
        params.update(self.add_user_inline_params)
        params.update(
            {
                "emailaddress_set-TOTAL_FORMS": 1,
                "emailaddress_set-INITIAL_FORMS": 1,
                "emailaddress_set-0-verified": True,
                "emailaddress_set-0-primary": True,
                "emailaddress_set-0-id": user.emailaddress_set.first().id,
                "emailaddress_set-0-user": user.id,
            }
        )
        params.update(self._get_user_edit_form_inline_params(user, org))

        response = self.client.post(path, params, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Please correct the error below.")
        user.refresh_from_db()
        self.assertEqual(user.expiration_date, now().date() + timedelta(days=14))

    def test_administrator_without_active_org_cannot_create_user(self):
        managed_org = self._create_org()
        administrator = self._create_administrator()
        self._create_org_user(
            organization=managed_org, user=administrator, is_admin=True
        )
        managed_org.is_active = False
        with self.captureOnCommitCallbacks(execute=True):
            managed_org.save()
        self.assertEqual(administrator.organizations_managed, [])
        unmanaged_org = self._create_org(name="Unmanaged", slug="unmanaged")
        self.client.force_login(administrator)
        add_url = reverse(f"admin:{self.app_label}_user_add")
        inline_prefix = f"{self.app_label}_organizationuser"
        params = dict(
            username="requiresorganization",
            email="requiresorganization@example.com",
            password1="tester",
            password2="tester",
        )
        # add_user_inline_params submits zero membership forms. The add
        # permission check must reject the request before form validation,
        # so this template cannot be used to create a user with no
        # OrganizationUser record.
        params.update(self.add_user_inline_params)
        params.update(self._additional_params_add())

        with self.subTest(
            "add page is forbidden without an active managed organization"
        ):
            response = self.client.get(add_url)
            self.assertEqual(response.status_code, 403)

        with self.subTest("zero membership forms cannot create an orphan user"):
            response = self.client.post(add_url, params)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                User.objects.filter(username=params["username"]).count(), 0
            )

        with self.subTest("disabled managed organization cannot be submitted"):
            params[f"{inline_prefix}-TOTAL_FORMS"] = 1
            params[f"{inline_prefix}-0-organization"] = str(managed_org.pk)
            response = self.client.post(add_url, params)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                User.objects.filter(username=params["username"]).count(), 0
            )

        with self.subTest("active unmanaged organization cannot be submitted"):
            params[f"{inline_prefix}-0-organization"] = str(unmanaged_org.pk)
            response = self.client.post(add_url, params)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                User.objects.filter(username=params["username"]).count(), 0
            )

    def test_manager_cannot_see_unmanaged_disabled_membership(self):
        managed_org = self._create_org(name="managed-inline-org")
        hidden_org = self._create_org(name="unmanaged-disabled-inline-org")
        manager = self._create_administrator(organizations=[managed_org])
        target = self._create_user(
            username="inline-target", email="inline-target@example.com"
        )
        self._create_org_user(user=target, organization=managed_org)
        self._create_org_user(user=target, organization=hidden_org)
        hidden_org.is_active = False
        hidden_org.save()
        self.client.force_login(manager)

        path = reverse(f"admin:{self.app_label}_user_change", args=[target.pk])
        response = self.client.get(path)
        self.assertContains(response, managed_org.name)
        self.assertNotContains(response, hidden_org.name)

    def test_disabled_organization_changelist_cannot_change_name(self):
        org = self._create_org(name="Disabled org", is_active=False)
        self.client.force_login(self._get_admin())
        model_admin = django_admin.site._registry[Organization]
        with patch.object(
            model_admin, "list_display", ("is_active", "name")
        ), patch.object(model_admin, "list_editable", ("name",)):
            self.client.post(
                reverse(f"admin:{self.app_label}_organization_changelist"),
                {
                    "form-TOTAL_FORMS": "1",
                    "form-INITIAL_FORMS": "1",
                    "form-0-id": str(org.pk),
                    "form-0-name": "Modified while disabled",
                    "_save": "Save",
                },
            )
        org.refresh_from_db()
        self.assertEqual(org.name, "Disabled org")

    def test_disabled_organization_changelist_allows_reactivation_only(self):
        org = self._create_org(name="Disabled org", is_active=False)
        self.client.force_login(self._get_admin())
        model_admin = django_admin.site._registry[Organization]
        with patch.object(
            model_admin, "list_display", ("id", "name", "is_active")
        ), patch.object(model_admin, "list_editable", ("name", "is_active")):
            self.client.post(
                reverse(f"admin:{self.app_label}_organization_changelist"),
                {
                    "form-TOTAL_FORMS": "1",
                    "form-INITIAL_FORMS": "1",
                    "form-0-id": str(org.pk),
                    "form-0-name": "Modified while disabled",
                    "form-0-is_active": "on",
                    "_save": "Save",
                },
            )
        org.refresh_from_db()
        self.assertEqual(org.name, "Disabled org")
        self.assertEqual(org.is_active, True)

    def test_active_org_inline_save_when_active_field_excluded(self):
        org = self._create_org(name="active-inline-excluded")
        first = self._create_user(username="first-inline", email="first@example.com")
        second = self._create_user(username="second-inline", email="second@example.com")
        first_member = self._create_org_user(organization=org, user=first)
        second_member = self._create_org_user(organization=org, user=second)
        owner = self._create_org_owner(organization=org, organization_user=first_member)
        user = self._get_admin()
        self.client.force_login(user)
        model_admin = django_admin.site._registry[Organization]
        params = {
            "name": org.name,
            "slug": org.slug,
            "owner-TOTAL_FORMS": "1",
            "owner-INITIAL_FORMS": "1",
            "owner-0-id": str(owner.pk),
            "owner-0-organization": str(org.pk),
            "owner-0-organization_user": str(second_member.pk),
        }
        params.update(self._get_org_edit_form_inline_params(user, org))
        with patch.object(model_admin, "exclude", ("is_active",)):
            response = self.client.post(
                reverse(f"admin:{self.app_label}_organization_change", args=[org.pk]),
                params,
            )
        self.assertEqual(response.status_code, 302)
        org.refresh_from_db()
        self.assertTrue(org.is_active)
        owner.refresh_from_db()
        self.assertEqual(owner.organization_user_id, second_member.pk)

    def test_select_widget_disabling_org_blocks_owner_change(self):
        org = self._create_org(name="select-widget-org")
        first = self._create_user(username="first", email="first@example.com")
        second = self._create_user(username="second", email="second@example.com")
        first_member = self._create_org_user(organization=org, user=first)
        second_member = self._create_org_user(organization=org, user=second)
        owner = self._create_org_owner(organization=org, organization_user=first_member)
        admin_user = self._get_admin()
        self.client.force_login(admin_user)
        model_admin = django_admin.site._registry[Organization]
        params = {
            "name": org.name,
            "slug": org.slug,
            "is_active": "0",
            "owner-TOTAL_FORMS": "1",
            "owner-INITIAL_FORMS": "1",
            "owner-0-id": str(owner.pk),
            "owner-0-organization": str(org.pk),
            "owner-0-organization_user": str(second_member.pk),
        }
        params.update(self._get_org_edit_form_inline_params(admin_user, org))
        overrides = {
            models.BooleanField: {
                "widget": forms.Select(choices=[("1", "Yes"), ("0", "No")])
            }
        }
        with patch.object(model_admin, "formfield_overrides", overrides):
            response = self.client.post(
                reverse(f"admin:{self.app_label}_organization_change", args=[org.pk]),
                params,
            )
        self.assertEqual(response.status_code, 302)
        org.refresh_from_db()
        owner.refresh_from_db()
        self.assertFalse(org.is_active)
        self.assertEqual(owner.organization_user_id, first_member.pk)

    def test_disabled_active_form_field_allows_inline_changes(self):
        org = self._create_org(name="disabled-active-field")
        first = self._create_user(
            username="first-field", email="first-field@example.com"
        )
        second = self._create_user(
            username="second-field", email="second-field@example.com"
        )
        first_member = self._create_org_user(organization=org, user=first)
        second_member = self._create_org_user(organization=org, user=second)
        owner = self._create_org_owner(organization=org, organization_user=first_member)
        admin_user = self._get_admin()
        self.client.force_login(admin_user)
        model_admin = django_admin.site._registry[Organization]
        params = {
            "name": org.name,
            "slug": org.slug,
            "owner-TOTAL_FORMS": "1",
            "owner-INITIAL_FORMS": "1",
            "owner-0-id": str(owner.pk),
            "owner-0-organization": str(org.pk),
            "owner-0-organization_user": str(second_member.pk),
        }
        params.update(self._get_org_edit_form_inline_params(admin_user, org))
        with patch.object(
            model_admin,
            "formfield_overrides",
            {models.BooleanField: {"disabled": True}},
        ):
            response = self.client.post(
                reverse(f"admin:{self.app_label}_organization_change", args=[org.pk]),
                params,
            )
        self.assertEqual(response.status_code, 302)
        org.refresh_from_db()
        owner.refresh_from_db()
        self.assertTrue(org.is_active)
        self.assertEqual(owner.organization_user_id, second_member.pk)


class TestBasicUsersIntegration(
    TestOrganizationMixin, TestUserAdditionalFieldsMixin, TestCase
):
    """
    tests basic integration with openwisp_users
    (designed to be inherited in other openwisp modules)
    """

    app_label = "openwisp_users"
    is_integration_test = True
    _add_socialaccount_inline_params = TestUsersAdmin._add_socialaccount_inline_params
    _get_api_key_inline_params = TestUsersAdmin._get_api_key_inline_params

    def _get_user_edit_form_inline_params(self, user, organization):
        params = {
            # email address inline
            "emailaddress_set-TOTAL_FORMS": 1,
            "emailaddress_set-INITIAL_FORMS": 1,
            "emailaddress_set-MIN_NUM_FORMS": 0,
            "emailaddress_set-MAX_NUM_FORMS": 0,
            "emailaddress_set-0-verified": True,
            "emailaddress_set-0-primary": True,
            "emailaddress_set-0-id": user.emailaddress_set.first().id,
            "emailaddress_set-0-user": str(user.pk),
        }
        params.update(self._get_api_key_inline_params(user))

        try:
            organization_user = OrganizationUser.objects.get(
                user=user, organization=organization
            )
        except OrganizationUser.DoesNotExist:
            pass
        else:
            params.update(
                {
                    # organization user inline
                    f"{self.app_label}_organizationuser-TOTAL_FORMS": 1,
                    f"{self.app_label}_organizationuser-INITIAL_FORMS": 1,
                    f"{self.app_label}_organizationuser-MIN_NUM_FORMS": 0,
                    f"{self.app_label}_organizationuser-MAX_NUM_FORMS": 1000,
                    f"{self.app_label}_organizationuser-0-is_admin": False,
                    f"{self.app_label}_organizationuser-0-organization": str(
                        organization.pk
                    ),
                    f"{self.app_label}_organizationuser-0-id": str(
                        organization_user.pk
                    ),
                    f"{self.app_label}_organizationuser-0-user": str(user.pk),
                }
            )
        self._add_socialaccount_inline_params(params)
        return params

    def test_change_user(self):
        admin = self._create_admin()
        user = self._create_user()
        org = Organization.objects.first()
        self._create_org_user(organization=org, user=user)
        self.client.force_login(admin)
        params = user.__dict__
        params["bio"] = "Test change"
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params["birth_date"] = user.date_joined.date()
        params = self._additional_params_pop(params)
        params.update(self._get_user_edit_form_inline_params(user, org))
        url = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])
        response = self.client.post(
            url,
            params,
            follow=True,
        )
        self.assertNotContains(response, "Please correct the error below.")
        user.refresh_from_db()
        self.assertEqual(user.bio, params["bio"])
        self.assertEqual(user.birth_date, params["birth_date"])
        with self.subTest("test presence of fields"):
            response = self.client.get(url)
            self.assertContains(response, "id_birth_date")
            self.assertContains(response, "notes for internal usage")

    def test_change_user_with_past_expiration_date(self):
        admin = self._create_administrator([Organization.objects.first()])
        with freeze_time(localdate() - timedelta(days=1)):
            user = self._create_user(
                username="expired-edit",
                email="expired-edit@example.com",
                is_active=False,
                expiration_date=localdate(),
            )
            expiration_date = user.expiration_date
        org = Organization.objects.first()
        self._create_org_user(organization=org, user=user)
        self.client.force_login(admin)
        params = user.__dict__
        params["bio"] = "Updated expired bio"
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params["expiration_date"] = str(user.expiration_date)
        params["birth_date"] = user.date_joined.date()
        params = self._additional_params_pop(params)
        params.update(self._get_user_edit_form_inline_params(user, org))
        url = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])

        response = self.client.post(url, params, follow=True)

        self.assertNotContains(response, "Please correct the error below.")
        user.refresh_from_db()
        self.assertEqual(user.bio, "Updated expired bio")
        self.assertEqual(user.expiration_date, expiration_date)

    def _delete_inline_org_user(self, is_admin=False):
        admin = self._create_admin()
        user = self._create_user()
        org = self._create_org(name="inline-org")
        self._create_org_user(organization=org, user=user, is_admin=is_admin)
        self.client.force_login(admin)
        params = user.__dict__
        params.pop("phone_number")
        params.pop("password", None)
        params.pop("_password", None)
        params.pop("last_login")
        params.pop("password_updated")
        params.pop("password_based_token")
        params.pop("expiration_date", None)
        params = self._additional_params_pop(params)
        params.update(self._get_user_edit_form_inline_params(user, org))
        params.update({f"{self.app_label}_organizationuser-0-DELETE": "on"})
        path = reverse(f"admin:{self.app_label}_user_change", args=[user.pk])

        r = self.client.post(path, params, follow=True)
        qs = OrganizationUser.objects.filter(user=user)
        self.assertEqual(r.status_code, 200)
        if is_admin:
            single_msg = (
                "t delete 1 organization user because it "
                "belongs to an organization owner."
            )
            self.assertContains(r, single_msg)
            self.assertEqual(qs.count(), 1)
        else:
            self.assertEqual(qs.count(), 0)

    def test_delete_inline_org_user(self):
        self._delete_inline_org_user()

    def test_delete_inline_owner_org_user(self):
        self._delete_inline_org_user(is_admin=True)

    def test_login_page(self):
        r = self.client.get(reverse("admin:login"))
        self.assertTemplateUsed(r, "admin/login.html")
        self.assertTemplateUsed(r, "admin/openwisp_users/login.html")

        with self.subTest("Test forgot password link"):
            self.assertContains(
                r, '<a href="/accounts/password/reset/">Forgot Password?</a'
            )

        with self.subTest("Test username label"):
            self.assertContains(r, '<label class="required" for="id_username">')
            self.assertContains(r, "Email, phone number or username:")

    def test_action_confirmation_template(self):
        user = self._create_admin()
        self.client.force_login(user)
        self._create_org_user()
        users = get_user_model().objects.filter(is_superuser=False)
        url = reverse(f"admin:{self.app_label}_user_changelist")
        data = {
            "action": "make_active",
            "_selected_action": [str(u.pk) for u in users],
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "admin/action_confirmation.html")
        self.assertTemplateUsed(
            response, "admin/openwisp_users/action_confirmation.html"
        )


class TestMultitenantAdmin(TestMultitenantAdminMixin, TestCase):
    app_label = "openwisp_users"

    def _create_multitenancy_test_env(self):
        org1 = self._create_org(name="organization1")
        org2 = self._create_org(name="organization2")
        org3 = self._create_org(name="organization3")
        user1 = self._create_user(username="user1", email="user1j@something.com")
        user12 = self._create_user(username="user12", email="user12j@something.com")
        user2 = self._create_user(username="user2", email="user2j@something.com")
        user22 = self._create_user(username="user22", email="user22j@something.com")
        user23 = self._create_user(
            username="user23", email="user23j@something.com", is_superuser=True
        )
        user3 = self._create_user(username="user3", email="user3@something.com")
        organization_user1 = self._create_org_user(
            organization=org1, user=user1, is_admin=True
        )
        organization_user12 = self._create_org_user(organization=org1, user=user12)
        organization_user2 = self._create_org_user(organization=org2, user=user2)
        organization_user22 = self._create_org_user(organization=org2, user=user22)
        organization_owner1 = OrganizationOwner.objects.get(
            organization_user=organization_user1, organization=org1
        )
        organization_owner2 = self._create_org_owner(
            organization_user=organization_user2, organization=org2
        )
        operator = self._create_operator()
        organization_user3 = self._create_org_user(
            organization=org3, user=operator, is_admin=True
        )
        administrator = self._create_administrator()
        organization_user4 = self._create_org_user(
            organization=org3, user=administrator, is_admin=True
        )
        organization_user31 = self._create_org_user(organization=org3, user=user3)
        organization_user1o = self._create_org_user(organization=org1, user=operator)
        organization_user1a = self._create_org_user(
            organization=org1, user=administrator
        )
        data = dict(
            org1=org1,
            org2=org2,
            org3=org3,
            user1=user1,
            user2=user2,
            user12=user12,
            user22=user22,
            user23=user23,
            user3=user3,
            organization_user1=organization_user1,
            organization_user2=organization_user2,
            organization_user12=organization_user12,
            organization_user22=organization_user22,
            organization_user3=organization_user3,
            organization_user4=organization_user4,
            organization_user1o=organization_user1o,
            organization_user1a=organization_user1a,
            organization_user31=organization_user31,
            organization_owner1=organization_owner1,
            organization_owner2=organization_owner2,
            operator=operator,
            administrator=administrator,
        )
        return data

    def _make_org_manager(self, user, org):
        ou = OrganizationUser.objects.get(organization=org, user=user)
        ou.is_admin = True
        ou.save()

    def test_multitenancy_organization_user_queryset(self):
        data = self._create_multitenancy_test_env()
        self._make_org_manager(data["administrator"], data["org1"])
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.app_label}_organizationuser_changelist"),
            hidden=[
                data["organization_user2"].user.username,
                data["organization_user22"].user.username,
            ],
            visible=[
                data["organization_user1"].user.username,
                data["organization_user12"].user.username,
                data["organization_user1o"].user.username,
                data["organization_user3"].user.username,
            ],
            administrator=True,
        )

    def test_multitenancy_organization_owner_queryset(self):
        data = self._create_multitenancy_test_env()
        self._make_org_manager(data["administrator"], data["org1"])
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.app_label}_organizationowner_changelist"),
            hidden=[data["organization_owner2"].organization_user.user.username],
            visible=[data["organization_owner1"].organization_user.user.username],
            administrator=True,
        )

    def test_useradmin_specific_multitenancy_costraints(self):
        data = self._create_multitenancy_test_env()
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.app_label}_user_changelist"),
            visible=[data["user3"], data["operator"]],
            hidden=[data["user2"], data["user22"], data["user1"], data["user12"]],
            administrator=True,
        )

    def test_multitenant_admin_manager_only(self):
        staff = self._create_user(
            username="staff__user", email="staff@staff.org", is_staff=True
        )
        staff_org = self._create_org(name="staff_org")
        other_org = Organization.objects.create(name="other org", slug="other-org")
        admin_group = Group.objects.get(name="Administrator")
        staff.groups.add(admin_group)
        self._create_org_user(organization=other_org, user=staff, is_admin=False)
        self._create_org_user(organization=staff_org, user=staff, is_admin=True)
        self._login(staff.username)
        user1 = self._create_user(username="user1__otherorg", email="user1@user1.org")
        self._create_org_user(organization=other_org, user=user1, is_admin=False)
        self._test_multitenant_admin(
            url=reverse(f"admin:{self.app_label}_organizationuser_changelist"),
            hidden=[user1.username],
            visible=[staff.username],
        )

    def test_staff_user_manager_of_multiple_orgs_bug(self):
        staff = self._create_user(
            username="staff__user", email="staff@staff.org", is_staff=True
        )
        staff_org = self._create_org(name="staff_org")
        other_org = Organization.objects.create(name="other org", slug="other-org")
        admin_group = Group.objects.get(name="Administrator")
        staff.groups.add(admin_group)
        self._create_org_user(organization=other_org, user=staff, is_admin=True)
        self._create_org_user(organization=staff_org, user=staff, is_admin=True)
        self._login(staff.username)
        response = self.client.get(reverse(f"admin:{self.app_label}_user_changelist"))
        self.assertContains(response, staff.email, count=1)

    def test_class_attr_regression(self):
        class TestAdmin(MultitenantAdminMixin):
            multitenant_parent = "test"

        owner_admin = OrganizationOwnerAdmin(Organization, django_admin.site)

        test_admin = TestAdmin()
        with self.subTest("multitenant_parent added to multitenant_shared_relations"):
            self.assertIn("test", test_admin.multitenant_shared_relations)
        with self.subTest("mutable data structure of sibling class unaffected"):
            self.assertNotIn("test", owner_admin.multitenant_shared_relations)
        with self.subTest("original attribute unaffected"):
            self.assertIsNone(MultitenantAdminMixin.multitenant_shared_relations)

    def test_organization_user_filter(self):
        data = self._create_multitenancy_test_env()
        self._make_org_manager(data["administrator"], data["org1"])
        url = reverse("admin:ow-auto-filter")
        payload = {
            "app_label": self.app_label,
            "model_name": "user",
            "field_name": f"{self.app_label}_organization",
        }

        with self.subTest("test superadmin"):
            user = User.objects.filter(is_superuser=True, is_staff=True).first()
            self.client.force_login(user)
            response = self.client.get(url, payload)
            self.assertEqual(response.status_code, 200)
            for option in response.json()["results"]:
                assert option["id"] in [
                    str(id) for id in Organization.objects.values_list("id", flat=True)
                ]

        with self.subTest("test non superadmin"):
            user = User.objects.get(username="administrator")
            self.client.force_login(user)
            response = self.client.get(url, payload)
            self.assertEqual(response.status_code, 200)
            for option in response.json()["results"]:
                assert option["id"] in [str(id) for id in user.organizations_managed]
                assert option["id"] not in Organization.objects.exclude(
                    pk__in=user.organizations_managed
                )

        data["org1"].is_active = False
        data["org1"].save()

        with self.subTest("widget path excludes disabled org for superadmin"):
            user = User.objects.filter(is_superuser=True, is_staff=True).first()
            self.client.force_login(user)
            response = self.client.get(url, {**payload, "exclude_disabled": "true"})
            self.assertEqual(response.status_code, 200)
            ids = [option["id"] for option in response.json()["results"]]
            self.assertNotIn(str(data["org1"].pk), ids)

        with self.subTest("list filter path keeps disabled org for superadmin"):
            response = self.client.get(url, payload)
            self.assertEqual(response.status_code, 200)
            ids = [option["id"] for option in response.json()["results"]]
            self.assertIn(str(data["org1"].pk), ids)

    def test_organization_autocomplete_widget_url_excludes_disabled(self):
        field = OrganizationUser._meta.get_field("organization")
        widget = OrganizationAutocompleteSelect(field, django_admin.site)
        self.assertIn("exclude_disabled=true", widget.get_url())


class TestUserPasswordExpiration(TestOrganizationMixin, TestCase):
    @patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 30)
    def test_expired_password_user_redirected(self):
        self.client.logout()
        user = self._create_admin()
        user.password_updated = now().date() - timedelta(days=31)
        user.save()
        login_response = self.client.post(
            reverse("admin:login"),
            data={"username": user.username, "password": "tester"},
        )
        # The login itself must succeed but the user should be redirected
        # to the password-change page instead of /admin/,
        authenticated_user = get_user(self.client)
        self.assertEqual(authenticated_user.is_authenticated, True)
        self.assertEqual(authenticated_user.pk, user.pk)
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(login_response.status_code, 302)
        self.assertEqual(login_response.url, "/accounts/password/change/?next=/admin/")

        change_password_response = self.client.get(login_response.url)
        self.assertEqual(change_password_response.status_code, 200)
        self.assertContains(
            change_password_response,
            "Your password has expired, please update your password.",
        )

    @patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 30)
    def test_non_expired_user_django_redirection(self):
        self.client.logout()
        redirect_url = reverse("admin:sites_site_changelist")
        user = self._create_admin()
        user.set_password("tester")
        user.save()
        login_response = self.client.post(
            "{0}?next={1}".format(reverse("admin:login"), redirect_url),
            data={"username": user.username, "password": "tester"},
        )
        self.assertEqual(login_response.status_code, 302)
        self.assertEqual(
            login_response.url,
            redirect_url,
        )

    @patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 30)
    def test_redirection_for_expired_user_after_password_update(self):
        """
        This test ensures that user is confined to change password
        page until they change thier password.
        """
        self.client.logout()
        user = self._create_admin()
        user.password_updated = now().date() - timedelta(days=31)
        user.save()
        self.client.force_login(user)
        site_changelist_path = reverse("admin:sites_site_changelist")
        password_change_redirect_response = self.client.get(site_changelist_path)
        self.assertEqual(password_change_redirect_response.status_code, 302)
        self.assertEqual(
            password_change_redirect_response.url,
            "{0}?{1}={2}".format(
                reverse("account_change_password"),
                REDIRECT_FIELD_NAME,
                site_changelist_path,
            ),
        )
        response = self.client.get(password_change_redirect_response.url)
        self.assertContains(
            response, "Your password has expired, please update your password."
        )
        change_password_response = self.client.post(
            password_change_redirect_response.url,
            data={
                "oldpassword": "tester",
                "password1": "newpassword",
                "password2": "newpassword",
                "next": site_changelist_path,
            },
            follow=True,
        )
        self.assertContains(
            change_password_response,
            (
                '<ul class="messagelist">\n'
                '<li class="success">Password successfully changed.</li>\n'
                "</ul>"
            ),
            html=True,
        )
        self.assertEqual(
            change_password_response.request.get("PATH_INFO"), site_changelist_path
        )
