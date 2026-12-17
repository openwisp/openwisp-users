from smtplib import SMTPException
from unittest.mock import ANY, patch

from allauth.account.models import EmailAddress, get_emailconfirmation_model
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import QuerySet
from django.db.models.signals import post_save
from django.templatetags.l10n import localize
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils.timezone import localdate, localtime, now, timedelta
from freezegun import freeze_time
from swapper import load_model

from openwisp_utils.tests import catch_signal

from .. import settings as app_settings
from ..signals import organization_disabled, organization_enabled
from ..tasks import (
    deactivate_expired_users,
    expiration_reminder_email,
    password_expiration_email,
)
from .utils import TestOrganizationMixin

Organization = load_model("openwisp_users", "Organization")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")
OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")
EmailConfirmation = get_emailconfirmation_model()
User = get_user_model()


class TestUsers(TestOrganizationMixin, TestCase):
    user_model = User

    def _assert_email_recipient(self, action, expected):
        with patch("openwisp_users.base.models.send_email") as mock_send:
            action()

        if expected is None:
            mock_send.assert_not_called()
            return

        mock_send.assert_called_once()
        self.assertEqual(
            mock_send.call_args[1]["recipients"],
            [expected],
        )

    def _set_email_states(self, user, states):
        EmailAddress.objects.filter(user=user).delete()
        for state in states:
            state.user = user
            state.save()

    def _setup_deactivation_user(self, label):
        email = f"user{label}@example.com"
        with freeze_time("2026-05-10 10:00:00+02:00"):
            return self._create_user(
                username=f"testuser{label}",
                email=email,
                is_active=True,
                expiration_date=localdate(),
            )

    def _setup_reminder_user(self, label):
        email = f"user{label}@example.com"
        reminder_days = app_settings.USER_EXPIRATION_WARNING_DAYS

        return self._create_user(
            username=f"testuser{label}",
            email=email,
            expiration_date=localdate() + timedelta(days=reminder_days),
            is_active=True,
        )

    def test_create_superuser_email(self):
        user = User.objects.create_superuser(
            username="tester", password="tester", email="test@superuser.com"
        )
        self.assertEqual(user.emailaddress_set.count(), 1)
        self.assertEqual(user.emailaddress_set.first().email, "test@superuser.com")

    def test_create_superuser_email_empty(self):
        user = User.objects.create_superuser(
            username="tester", password="tester", email=""
        )
        self.assertEqual(user.emailaddress_set.count(), 0)

    def test_unique_email_validation(self):
        self._create_user(username="user1", email="same@gmail.com")
        options = {"username": "user2", "email": "same@gmail.com", "password": "pass1"}
        u = self.user_model(**options)
        with self.assertRaises(ValidationError):
            u.full_clean()

    def test_create_user_without_email(self):
        options = {"username": "testuser", "password": "test1"}
        u = self.user_model(**options)
        u.full_clean()
        u.save()
        self.assertIsNone(u.email)

    def test_organizations_dict(self):
        user = self._create_user(username="organizations_pk")
        self.assertEqual(user.organizations_dict, {})
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        self._create_org(name="org3")
        ou1 = OrganizationUser.objects.create(
            user=user, organization=org1, is_admin=True
        )
        ou2 = OrganizationUser.objects.create(user=user, organization=org2)

        expected = {
            str(org1.pk): {"is_admin": ou1.is_admin, "is_owner": True},
            str(org2.pk): {"is_admin": ou2.is_admin, "is_owner": False},
        }
        self.assertEqual(user.organizations_dict, expected)
        self.assertEqual(len(user.organizations_dict), 2)

        ou2.delete()
        self.assertEqual(len(user.organizations_dict), 1)
        del expected[str(org2.pk)]
        self.assertEqual(user.organizations_dict, expected)

    def test_organizations_dict_cache(self):
        user = self._create_user(username="organizations_pk")
        org1 = self._create_org(name="org1")

        with self.assertNumQueries(1):
            list(user.organizations_dict)

        with self.assertNumQueries(0):
            list(user.organizations_dict)

        OrganizationUser.objects.create(user=user, organization=org1)

        # cache is automatically updated
        with self.assertNumQueries(0):
            list(user.organizations_dict)

    def test_is_member(self):
        user = self._create_user(username="organizations_pk")
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")

        with self.subTest("org instance"):
            self.assertFalse(user.is_member(org1))
            self.assertFalse(user.is_member(org2))
            OrganizationUser.objects.create(user=user, organization=org1)
            self.assertTrue(user.is_member(org1))
            self.assertFalse(user.is_member(org2))

        with self.subTest("org pk"):
            self.assertTrue(user.is_member(org1.pk))
            self.assertFalse(user.is_member(str(org2.pk)))

    def test_is_manager(self):
        user = self._create_user(username="organizations_pk")
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")

        with self.subTest("org instance"):
            self.assertFalse(user.is_manager(org1))
            self.assertFalse(user.is_manager(org2))
            ou = OrganizationUser.objects.create(user=user, organization=org1)
            self.assertFalse(user.is_manager(org1))
            self.assertFalse(user.is_manager(org2))
            ou.is_admin = True
            ou.save()
            self.assertTrue(user.is_manager(org1))
            self.assertFalse(user.is_manager(org2))

        with self.subTest("org pk"):
            self.assertTrue(user.is_manager(org1.pk))
            self.assertFalse(user.is_manager(str(org2.pk)))

    def test_is_owner(self):
        user = self._create_user(username="organizations_pk")
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")

        with self.subTest("org instance"):
            self.assertFalse(user.is_owner(org1))
            self.assertFalse(user.is_owner(org2))
            OrganizationUser.objects.create(user=user, organization=org1, is_admin=True)
            self.assertTrue(user.is_owner(org1))
            self.assertFalse(user.is_owner(org2))

        with self.subTest("org pk"):
            self.assertTrue(user.is_owner(org1.pk))
            self.assertFalse(user.is_owner(str(org2.pk)))

    def test_invalidate_cache_org_owner_user_changed(self):
        org = self._get_org()
        user1 = self._create_user(
            username="user1",
            email="user1@test.org",
        )
        user2 = self._create_user(
            username="user2",
            email="user2@test.org",
        )
        org_user1 = self._create_org_user(user=user1, organization=org, is_admin=True)
        org_user2 = self._create_org_user(user=user2, organization=org, is_admin=True)
        # The first organization admin automatically becomes
        # organization owner.
        self.assertEqual(OrganizationOwner.objects.count(), 1)
        org_owner = OrganizationOwner.objects.first()
        self.assertEqual(org_owner.organization_user, org_user1)
        self.assertEqual(user1.is_owner(org), True)
        org_owner.organization_user = org_user2
        org_owner.full_clean()
        org_owner.save()
        self.assertEqual(org_owner.organization_user, org_user2)
        self.assertEqual(user1.is_owner(org), False)
        self.assertEqual(user2.is_owner(org), True)

    def test_invalidate_cache_org_user_user_changed(self):
        org = self._get_org()
        user1 = self._create_user(
            username="user1",
            email="user1@test.org",
        )
        user2 = self._create_user(
            username="user2",
            email="user2@test.org",
        )
        org_user = self._create_org_user(user=user1, organization=org, is_admin=True)
        self.assertEqual(user1.is_member(org), True)
        self.assertEqual(user2.is_member(org), False)
        org_user.user = user2
        org_user.full_clean()
        org_user.save()
        self.assertEqual(user1.is_member(org), False)
        self.assertEqual(user2.is_member(org), True)

    def test_invalidate_cache_org_status_changed(self):
        org = self._create_org(name="testorg1")
        user1 = self._create_user(username="testuser1", email="user1@test.com")
        self._create_org_user(user=user1, organization=org)
        self.assertEqual(user1.is_member(org), True)
        org.is_active = False
        org.full_clean()
        with self.captureOnCommitCallbacks(execute=True):
            org.save()
        self.assertEqual(user1.is_member(org), False)
        org.is_active = True
        with self.captureOnCommitCallbacks(execute=True):
            org.save()
        self.assertEqual(user1.is_member(org), True)

    @patch("openwisp_users.tasks.invalidate_org_membership_cache.delay")
    def test_org_status_change_invalidates_cache_after_commit(self, mocked_delay):
        org = self._create_org(name="testorg1")

        with self.subTest("Cache is invalidated only after commit"):
            with self.captureOnCommitCallbacks(execute=True):
                org.is_active = False
                org.save()
                mocked_delay.assert_not_called()
            mocked_delay.assert_called_once_with(org.pk)

        with self.subTest("Cache is not invalidated when status is unchanged"):
            mocked_delay.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                org.name = "renamed"
                org.save()
            mocked_delay.assert_not_called()

        with self.subTest("Cache is not invalidated when change is rolled back"):
            mocked_delay.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                try:
                    with transaction.atomic():
                        org.is_active = True
                        org.save()
                        raise IntegrityError
                except IntegrityError:
                    pass
            mocked_delay.assert_not_called()

        with self.subTest("Cache is invalidated only when status is saved"):
            mocked_delay.reset_mock()
            org.name = "renamed again"
            with self.captureOnCommitCallbacks(execute=True):
                org.save(update_fields={"name"})
            mocked_delay.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                org.save(update_fields={"is_active"})
            mocked_delay.assert_called_once_with(org.pk)

    def test_organizations_managed(self):
        user = self._create_user(username="organizations_pk")
        self.assertEqual(user.organizations_managed, [])
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        org3 = self._create_org(name="org3")
        OrganizationUser.objects.create(user=user, organization=org1, is_admin=True)
        OrganizationUser.objects.create(user=user, organization=org2, is_admin=True)
        OrganizationUser.objects.create(user=user, organization=org3, is_admin=False)
        self.assertEqual(user.organizations_managed, [str(org1.pk), str(org2.pk)])

    def test_organizations_owned(self):
        user = self._create_user(username="organizations_pk")
        self.assertEqual(user.organizations_managed, [])
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        org3 = self._create_org(name="org3")
        OrganizationUser.objects.create(user=user, organization=org1, is_admin=True)
        OrganizationUser.objects.create(user=user, organization=org2, is_admin=True)
        OrganizationUser.objects.create(user=user, organization=org3, is_admin=False)
        self.assertEqual(user.organizations_owned, [str(org1.pk), str(org2.pk)])

    def test_organization_repr(self):
        org = self._create_org(name="org1", is_active=False)
        self.assertIn("disabled", str(org))

    def test_organization_owner_bad_organization(self):
        user = self._create_user(username="user1", email="abc@example.com")
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        org_user = self._create_org_user(organization=org1, user=user)
        org_owner = self._create_org_owner()
        org_owner.organization = org2
        org_owner.organization_user = org_user
        with self.assertRaises(ValidationError):
            org_owner.full_clean()

    def test_create_users_without_email(self):
        options = {"username": "testuser", "password": "test1"}
        u = self.user_model(**options)
        u.full_clean()
        u.save()
        self.assertIsNone(u.email)
        options["username"] = "testuser2"
        u = self.user_model(**options)
        u.full_clean()
        u.save()
        self.assertIsNone(u.email)
        self.assertEqual(User.objects.filter(email=None).count(), 2)

    def test_add_users_with_empty_phone_numbers(self):
        user1 = self.user_model(
            username="user1",
            email="email1@email.com",
            password="user1",
            phone_number="",
        )
        user2 = self.user_model(
            username="user2",
            email="email2@email.com",
            password="user2",
            phone_number="",
        )
        user1.full_clean()
        user2.full_clean()
        user1.save()
        user2.save()
        self.assertIsNone(user1.phone_number)
        self.assertIsNone(user2.phone_number)
        self.assertEqual(self.user_model.objects.filter(phone_number=None).count(), 2)

    def test_user_get_pk(self):
        org = Organization.objects.first()
        pk = str(org.pk)
        with self.subTest("standard tests"):
            self.assertEqual(User._get_pk(org), pk)
            self.assertEqual(User._get_pk(org.pk), pk)
            self.assertEqual(User._get_pk(pk), pk)
        with self.subTest("None case"):
            self.assertEqual(User._get_pk(None), None)
        with self.subTest("ValueError if another type passed"):
            with self.assertRaises(ValueError) as context_manager:
                User._get_pk([])
            self.assertEqual(
                str(context_manager.exception),
                "expected UUID, str or Organization instance",
            )

    def test_orguser_is_admin_change(self):
        org = self._create_org(name="test-org")
        user1 = self._create_user(username="user1", email="user1@email.com")
        user2 = self._create_user(username="user2", email="user2@email.com")
        org_user1 = self._create_org_user(user=user1, organization=org, is_admin=True)
        org_user2 = self._create_org_user(user=user2, organization=org, is_admin=True)

        with self.subTest("change is_admin when org_user belongs to org_owner"):
            msg = (
                f"{user1.username} is the owner of the organization: "
                f"{org}, and cannot be downgraded"
            )
            with self.assertRaisesMessage(ValidationError, msg):
                with self.assertNumQueries(1):
                    org_user1.is_admin = False
                    org_user1.full_clean()

        with self.subTest("change is_admin when org_user doesnot belong to orgowner"):
            org_user2.is_admin = False
            org_user2.full_clean()
            org_user2.save()
            self.assertEqual(org_user2.is_admin, False)

    @override_settings(
        ACCOUNT_EMAIL_CONFIRMATION_ANONYMOUS_REDIRECT_URL="email_confirmation_success",
        ACCOUNT_EMAIL_CONFIRMATION_AUTHENTICATED_REDIRECT_URL=(
            "email_confirmation_success"
        ),
    )
    def test_email_verification_success(self):
        user = self._create_user()
        user.emailaddress_set.update(verified=False)
        email_address = user.emailaddress_set.first()
        email_confirmation = EmailConfirmation.create(email_address)
        email_confirmation.send()
        url = reverse("account_confirm_email", args=[email_confirmation.key])
        response = self.client.post(url, follow=True)
        self.assertContains(response, "Your email has been verified successfully.")
        self.assertContains(response, "This web page can be closed.")

    @override_settings(ACCOUNT_LOGOUT_REDIRECT_URL="logout_success")
    def test_logout_success(self):
        user = self._create_user()
        self.client.force_login(user)
        response = self.client.post(reverse("account_logout"), follow=True)
        self.assertContains(response, "Logout successful.")
        self.assertContains(response, "This web page can be closed.")

    def test_organization_user_string_representation(self):
        org = self._get_org()
        user = self._create_user()
        org_user = self._create_org_user(
            organization=org,
            user=user,
        )

        with self.subTest("Test user first and last names are mot empty"):
            self.assertEqual(
                str(org_user), f"{user.first_name} {user.last_name} ({org.name})"
            )

        user.first_name = ""
        user.last_name = ""
        user.save()
        org_user.refresh_from_db()

        with self.subTest("Test user first and last names are empty"):
            self.assertEqual(str(org_user), f"{user.username} ({org.name})")

    def test_deferred_organization_queryset_num_queries(self):
        for index in range(3):
            self._create_org(name=f"deferred-org-{index}")
        with self.assertNumQueries(1):
            list(
                Organization.objects.filter(name__startswith="deferred-org-").only("id")
            )

    def test_add_user(self):
        org = self._get_org()
        user = self._create_user()
        org_user = org.add_user(user)
        self.assertIsInstance(org_user, OrganizationUser)
        self.assertTrue(org_user.is_admin)

    def test_add_user_disabled_organization(self):
        org = self._create_org(name="disabled-org", is_active=False)
        user = self._create_user()
        with self.assertRaisesMessage(
            ValidationError, "Cannot add users to a disabled organization."
        ):
            org.add_user(user)
        self.assertEqual(org.organization_users.count(), 0)

    def test_organization_user_clean_disabled_organization(self):
        with self.subTest("add a new membership to a disabled organization"):
            org = self._create_org(name="disabled-org", is_active=False)
            user = self._create_user()
            org_user = OrganizationUser(organization=org, user=user)
            with self.assertRaisesMessage(
                ValidationError, "Cannot add users to a disabled organization."
            ):
                org_user.full_clean()

        with self.subTest("modify a membership after its organization is disabled"):
            org = self._create_org(name="test-org-disable-change")
            user = self._create_user(username="user2", email="user2@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            org.is_active = False
            org.save()
            org_user.is_admin = True
            with self.assertRaisesMessage(
                ValidationError,
                "Memberships of a disabled organization cannot be modified.",
            ):
                org_user.full_clean()
            pk = org_user.pk
            org_user.delete()
            self.assertEqual(OrganizationUser.objects.filter(pk=pk).count(), 0)

        with self.subTest("move an existing membership to a disabled organization"):
            active_org = self._create_org(name="active-org")
            disabled_org = self._create_org(name="disabled-org-2", is_active=False)
            user = self._create_user(username="user3", email="user3@example.com")
            org_user = self._create_org_user(organization=active_org, user=user)
            org_user.organization = disabled_org
            with self.assertRaisesMessage(
                ValidationError,
                "Memberships of a disabled organization cannot be modified.",
            ):
                org_user.full_clean()

        with self.subTest("move a disabled-org membership to an active organization"):
            org = self._create_org(name="test-org-move-out")
            active_org = self._create_org(name="active-org-move-target")
            user = self._create_user(username="user8", email="user8@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            org.is_active = False
            org.save()
            org_user.refresh_from_db()
            with self.assertRaisesMessage(
                ValidationError,
                "Memberships of a disabled organization cannot be modified.",
            ):
                org_user.organization = active_org
                org_user.full_clean()

        with self.subTest("unchanged membership of a disabled organization passes"):
            org = self._create_org(name="test-org-noop")
            user = self._create_user(username="user5", email="user5@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            org.is_active = False
            org.save()
            org_user.refresh_from_db()
            # Existing disabled memberships must remain valid on no-op saves.
            org_user.full_clean()

        with self.subTest("reassign the user of a disabled organization membership"):
            org = self._create_org(name="test-org-reassign-user")
            user = self._create_user(username="user6", email="user6@example.com")
            replacement_user = self._create_user(
                username="user7", email="user7@example.com"
            )
            org_user = self._create_org_user(organization=org, user=user)
            org.is_active = False
            org.save()
            org_user.refresh_from_db()
            org_user.user = replacement_user
            with self.assertRaisesMessage(
                ValidationError,
                "Memberships of a disabled organization cannot be modified.",
            ):
                org_user.full_clean()

    def test_membership_rejects_stale_active_organization(self):
        org = self._create_org(name="stale-membership")
        user = self._create_user()
        org_user = self._create_org_user(organization=org, user=user)
        Organization.objects.filter(pk=org.pk).update(is_active=False)
        org_user.is_admin = True
        with self.assertRaisesMessage(
            ValidationError,
            "Memberships of a disabled organization cannot be modified.",
        ):
            org_user.full_clean()

    def test_organization_owner_clean_disabled_organization(self):
        with self.subTest("assign an owner to a disabled organization"):
            org = self._create_org(name="disabled-org-owner")
            user = self._create_user()
            org_user = self._create_org_user(organization=org, user=user)
            org.is_active = False
            org.save()
            org_owner = OrganizationOwner(organization=org, organization_user=org_user)
            with self.assertRaisesMessage(
                ValidationError, "Cannot assign an owner to a disabled organization."
            ):
                org_owner.full_clean()

        with self.subTest("unassign an owner after its organization is disabled"):
            org = self._create_org(name="test-org-owner-delete")
            user = self._create_user(username="user4", email="user4@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            org_owner = self._create_org_owner(
                organization=org, organization_user=org_user
            )
            org.is_active = False
            org.save()
            pk = org_owner.pk
            org_owner.delete()
            self.assertEqual(OrganizationOwner.objects.filter(pk=pk).count(), 0)

        with self.subTest("move a disabled-org owner to an active organization"):
            org = self._create_org(name="test-org-owner-move-out")
            active_org = self._create_org(name="active-org-owner-target")
            user = self._create_user(username="user9", email="user9@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            org_owner = self._create_org_owner(
                organization=org, organization_user=org_user
            )
            org.is_active = False
            org.save()
            org_owner.refresh_from_db()
            with self.assertRaisesMessage(
                ValidationError, "Cannot assign an owner to a disabled organization."
            ):
                org_owner.organization = active_org
                org_owner.full_clean()

        with self.subTest("unchanged owner of a disabled organization passes"):
            org = self._create_org(name="test-org-owner-noop")
            user = self._create_user(username="user6", email="user6@example.com")
            org_user = self._create_org_user(organization=org, user=user)
            org_owner = self._create_org_owner(
                organization=org, organization_user=org_user
            )
            org.is_active = False
            org.save()
            org_owner.refresh_from_db()
            # Revalidating an unchanged owner must remain valid.
            org_owner.full_clean()

    def test_create_organization_owner_signal_defends_bypassed_validation(self):
        # ``save()`` skips ``full_clean()``, so signals must tolerate legacy writes.
        org = self._create_org(name="disabled-org-signal", is_active=False)
        user = self._create_user()
        # Bypass ``full_clean()`` to exercise the signal directly.
        OrganizationUser.objects.create(organization=org, user=user, is_admin=True)
        self.assertEqual(
            OrganizationOwner.objects.filter(organization=org).exists(), False
        )

    def test_has_password_expired(self):
        staff_user = self._create_operator()
        end_user = self._create_user()

        # User.objects.create_user does not call User.set_password.
        # Therefore, we set the password_updated field manually.
        User.objects.update(password_updated=localdate())
        staff_user.refresh_from_db()
        end_user.refresh_from_db()

        with self.subTest("Test password expiration feature disabled"):
            with (
                patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 0),
                patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 0),
            ):
                self.assertEqual(staff_user.has_password_expired(), False)
                self.assertEqual(end_user.has_password_expired(), False)

        with self.subTest("Test password is not expired"):
            with (
                patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 10),
                patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 10),
            ):
                self.assertEqual(staff_user.has_password_expired(), False)
                self.assertEqual(end_user.has_password_expired(), False)

        with self.subTest("Test password is expired"):
            User.objects.update(password_updated=localdate() - timedelta(days=180))
            staff_user.refresh_from_db()
            end_user.refresh_from_db()
            with (
                patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 10),
                patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 10),
            ):
                self.assertEqual(staff_user.has_password_expired(), True)
                self.assertEqual(end_user.has_password_expired(), True)

        with self.subTest("Test password_updated is None"):
            User.objects.update(password_updated=None)
            end_user.refresh_from_db()
            with (
                patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 10),
                patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 10),
            ):
                self.assertEqual(end_user.has_password_expired(), False)

    @patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 30)
    @patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 90)
    def test_password_expiration_mail(self):
        user_expiry_date = localdate() - timedelta(
            days=(app_settings.USER_PASSWORD_EXPIRATION - 7)
        )
        staff_user_expiry_date = localdate() - timedelta(
            days=(app_settings.STAFF_USER_PASSWORD_EXPIRATION - 7)
        )
        staff_user = self._create_operator()
        end_user = self._create_user()

        with self.subTest(
            "Test end-user and staff user has different expiration dates"
        ):
            User.objects.filter(is_staff=False).update(
                password_updated=user_expiry_date
            )
            User.objects.filter(is_staff=True).update(
                password_updated=staff_user_expiry_date
            )
            password_expiration_email.delay()
            self.assertEqual(len(mail.outbox), 2)
            self.assertEqual(mail.outbox.pop().to, [end_user.email])
            self.assertEqual(mail.outbox.pop().to, [staff_user.email])

        staff_user.delete()

        with self.subTest("Test email is sent to users with verified email"):
            unverified_email_user = self._create_user(
                username="unverified_email",
                email="unverified_email@example.com",
            )
            # Re-using object to make tests run quickly
            verified_email_user = end_user
            EmailAddress.objects.filter(user_id=unverified_email_user.id).update(
                verified=False
            )
            User.objects.filter(is_staff=False).update(
                password_updated=user_expiry_date
            )
            password_expiration_email.delay()
            expected_date = localize(localdate() + timedelta(days=7))
            self.assertEqual(len(mail.outbox), 1)
            email = mail.outbox.pop()
            self.assertEqual(email.to, [verified_email_user.email])
            self.assertEqual(email.subject, "Action Required: Password Expiry Notice")
            self.assertEqual(
                email.body,
                "We inform you that the password for your account tester will expire"
                f" in 7 days, precisely on {expected_date}.\n\n"
                "Kindly proceed with updating your password by clicking on the"
                " button below.",
            )
            self.assertIn(
                "<p>We inform you that the password for your account tester will expire"
                f" in 7 days, precisely on {expected_date}.<p>\n\n<p>",
                email.alternatives[0][0],
            )
            self.assertIn(
                "Kindly proceed with updating your password by clicking on the button"
                " below.<p>",
                email.alternatives[0][0],
            )
            self.assertNotEqual(email.to, [unverified_email_user.email])

    @patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 30)
    @patch("openwisp_users.utils.sleep")
    def test_password_expiration_mail_sleep(self, mocked_sleep):
        user_expiry_date = localdate() - timedelta(
            days=(app_settings.USER_PASSWORD_EXPIRATION - 7)
        )
        for i in range(10):
            self._create_user(username=f"user{i}", email=f"user{i}@example.com")
        EmailAddress.objects.update(verified=True)
        self.assertEqual(User.objects.count(), 10)
        User.objects.update(password_updated=user_expiry_date)
        password_expiration_email.delay()
        mocked_sleep.assert_called()
        self.assertGreaterEqual(mocked_sleep.call_args[0][0], 1)
        self.assertLessEqual(mocked_sleep.call_args[0][0], 2)

    @patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 0)
    @patch.object(app_settings, "STAFF_USER_PASSWORD_EXPIRATION", 0)
    def test_password_expiration_mail_settings_disabled(self):
        """
        Tests that email are not sent when password expiration feature is disabled
        """
        self.assertEqual(app_settings.USER_PASSWORD_EXPIRATION, 0)
        self.assertEqual(app_settings.STAFF_USER_PASSWORD_EXPIRATION, 0)
        self._create_user()
        User.objects.update(password_updated=localdate() - timedelta(days=180))
        with patch("openwisp_users.tasks.send_email") as mocked_send_email:
            password_expiration_email.delay()
        mocked_send_email.assert_not_called()

    def test_expiration_date_validation(self):
        user = self._create_user(username="testuser", email="testuser@example.com")

        with self.subTest("Expiration date in past"):
            user.expiration_date = localdate() - timedelta(days=1)
            with self.assertRaises(ValidationError) as context:
                user.full_clean()
            self.assertIn("expiration_date", context.exception.message_dict)

        with self.subTest("Expiration date is today"):
            user.expiration_date = localdate()
            user.full_clean()
            self.assertEqual(user.expiration_date, localdate())

        with self.subTest("Expiration date in future"):
            future_date = localdate() + timedelta(days=30)
            user.expiration_date = future_date
            user.full_clean()
            self.assertEqual(user.expiration_date, future_date)

        with self.subTest("Expiration date is none"):
            user.expiration_date = None
            user.full_clean()
            self.assertIsNone(user.expiration_date)

    def test_expired_user_allows_updating_other_fields(self):
        with freeze_time(now() - timedelta(days=5)):
            user = self._create_user(
                username="expired-user",
                email="expired-user@example.com",
                expiration_date=localdate(),
                is_active=False,
            )

        user.bio = "Updated bio"
        user.full_clean()
        user.save()
        user.refresh_from_db()
        self.assertEqual(user.bio, "Updated bio")
        self.assertEqual(user.is_active, False)

    def test_expired_user_reactivation_requires_expiration_update(self):
        validation_time = localtime()
        with freeze_time(validation_time - timedelta(days=5)):
            user = self._create_user(
                username="expired-reactivation",
                email="expired-reactivation@example.com",
                expiration_date=localdate(),
                is_active=False,
            )

        with freeze_time(validation_time):
            with self.subTest("reactivating with expired date fails"):
                user.is_active = True
                with self.assertRaises(ValidationError) as context:
                    user.full_clean()
                self.assertIn("is_active", context.exception.message_dict)

            with self.subTest("reactivating with today expiration date succeeds"):
                user.expiration_date = localdate()
                user.full_clean()
                user.save()
                user.refresh_from_db()
                self.assertEqual(user.is_active, True)
                self.assertEqual(user.expiration_date, localdate())

            with self.subTest("reactivating with future expiration date succeeds"):
                user.is_active = False
                user.save(update_fields=["is_active"])
                user.is_active = True
                user.expiration_date = localdate() + timedelta(days=1)
                user.full_clean()
                user.save()
                user.refresh_from_db()
                self.assertEqual(user.is_active, True)

    def test_deactivate_expired_users(self):
        with freeze_time(localtime() - timedelta(days=5)):
            expired_user = self._create_user(
                username="expired",
                email="expired@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
        today_user = self._create_user(
            username="today",
            email="today@example.com",
            is_active=True,
            expiration_date=localdate(),
        )
        future_user = self._create_user(
            username="future",
            email="future@example.com",
            is_active=True,
            expiration_date=localdate() + timedelta(days=30),
        )
        none_user = self._create_user(
            username="none",
            email="none@example.com",
            is_active=True,
            expiration_date=None,
        )
        count = deactivate_expired_users()
        expired_user.refresh_from_db()
        today_user.refresh_from_db()
        future_user.refresh_from_db()
        none_user.refresh_from_db()
        self.assertEqual(count, 1)
        self.assertEqual(expired_user.is_active, False)
        self.assertEqual(today_user.is_active, True)
        self.assertEqual(future_user.is_active, True)
        self.assertEqual(none_user.is_active, True)
        self.assertEqual(len(mail.outbox), 1)

    def test_deactivate_expired_users_skips_inactive(self):
        with freeze_time(localtime() - timedelta(days=5)):
            inactive_user = self._create_user(
                username="inactive",
                email="inactive@example.com",
                is_active=False,
                expiration_date=localdate(),
            )
        with patch("openwisp_users.base.models.send_email") as mock_send:
            deactivate_expired_users()

        inactive_user.refresh_from_db()
        self.assertEqual(inactive_user.is_active, False)
        mock_send.assert_not_called()

    def test_deactivate_expired_users_idempotent(self):
        with freeze_time(localtime() - timedelta(days=5)):
            expired_user = self._create_user(
                username="expired",
                email="expired@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
            EmailAddress.objects.filter(user=expired_user).update(verified=True)

        with patch("openwisp_users.base.models.send_email") as mock_send:
            deactivate_expired_users()

            expired_user.refresh_from_db()
            self.assertEqual(expired_user.is_active, False)
            mock_send.assert_called_once()

            mock_send.reset_mock()
            deactivate_expired_users()
            expired_user.refresh_from_db()
            self.assertEqual(expired_user.is_active, False)
            mock_send.assert_not_called()

    def test_deactivate_expired_users_without_expiration_date(self):
        none_user = self._create_user(
            username="none",
            email="none@example.com",
            is_active=True,
            expiration_date=None,
        )
        with patch("openwisp_users.base.models.send_email"):
            deactivate_expired_users()

        none_user.refresh_from_db()
        self.assertEqual(none_user.is_active, True)

    def test_deactivate_expired_users_emits_post_save_signal(self):
        with freeze_time(localtime() - timedelta(days=5)):
            expired_user = self._create_user(
                username="expired-signal",
                email="expired-signal@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
        with catch_signal(post_save) as handler:
            deactivate_expired_users()
        self.assertEqual(handler.call_count, 1)
        self.assertEqual(handler.call_args[1]["instance"].pk, expired_user.pk)
        self.assertEqual(
            handler.call_args[1]["update_fields"],
            frozenset({"is_active"}),
        )

    def test_deactivate_expired_users_sends_email(self):
        with freeze_time(localtime() - timedelta(days=5)):
            expired_user = self._create_user(
                username="expired",
                email="expired@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
            EmailAddress.objects.filter(user=expired_user).update(verified=True)

        deactivate_expired_users()
        expected_date = localize(expired_user.expiration_date)
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [expired_user.email])
        # Verify exact subject and full plain/html bodies
        self.assertEqual(email.subject, "Your account has been deactivated")
        self.assertEqual(
            email.body,
            'We inform you that your account "expired" has been deactivated because'
            f" it expired on {expected_date}."
            "\n\nPlease contact your administrator if you need to reactivate"
            " your account.",
        )
        self.assertInHTML(
            (
                '<div class="msg"><p>'
                "We inform you that your account <strong>expired</strong> "
                "has been deactivated"
                f" because it expired on {expected_date}."
                "</p>"
                "<p>"
                "Please contact your administrator if you need to reactivate "
                "your account."
                "</p>"
            ),
            email.alternatives[0][0],
        )

    def test_deactivate_expired_users_continues_on_send_failure(self):
        with freeze_time(localtime() - timedelta(days=5)):
            u1 = self._create_user(
                username="u1",
                email="u1@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
            u2 = self._create_user(
                username="u2",
                email="u2@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
        EmailAddress.objects.update(verified=True)
        # First call raises, second succeeds
        side_effects = [SMTPException("SMTP failure"), None]
        with (
            patch(
                "openwisp_users.base.models.send_email", side_effect=side_effects
            ) as mock_send,
            patch("logging.Logger.exception") as mocked_logger,
        ):
            count = deactivate_expired_users()

        self.assertEqual(count, 2)
        u1.refresh_from_db()
        u2.refresh_from_db()
        self.assertEqual(u1.is_active, False)
        self.assertEqual(u2.is_active, False)
        self.assertEqual(mock_send.call_count, 2)
        mocked_logger.assert_called_once()

    def test_deactivate_expired_users_email_unverified(self):
        with freeze_time(localtime() - timedelta(days=5)):
            expired_user = self._create_user(
                username="expired",
                email="expired@example.com",
                is_active=True,
                expiration_date=localdate(),
            )
            EmailAddress.objects.filter(user=expired_user).update(verified=False)

        deactivate_expired_users()
        expired_user.refresh_from_db()
        self.assertEqual(expired_user.is_active, False)
        self.assertEqual(len(mail.outbox), 0)

    def test_deactivate_expired_users_recipient_selection(self):
        with self.subTest("verified primary email is used"):
            User.objects.all().delete()
            user = self._setup_deactivation_user("dra")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="primary@dra.com",
                        verified=True,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                deactivate_expired_users,
                "primary@dra.com",
            )

        with self.subTest("primary unverified, verified non-primary used as fallback"):
            User.objects.all().delete()
            user = self._setup_deactivation_user("drb")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="primary@drb.com",
                        verified=False,
                        primary=True,
                    ),
                    EmailAddress(
                        email="verified@drb.com",
                        verified=True,
                        primary=False,
                    ),
                ],
            )
            self._assert_email_recipient(
                deactivate_expired_users,
                "verified@drb.com",
            )

        with self.subTest("no primary, first verified email selected"):
            User.objects.all().delete()
            user = self._setup_deactivation_user("drc")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="first@drc.com",
                        verified=True,
                        primary=False,
                    ),
                    EmailAddress(
                        email="second@drc.com",
                        verified=True,
                        primary=False,
                    ),
                ],
            )
            self._assert_email_recipient(
                deactivate_expired_users,
                "first@drc.com",
            )

        with self.subTest("verified primary preferred over other verified"):
            User.objects.all().delete()
            user = self._setup_deactivation_user("drd")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="nonprimary@drd.com",
                        verified=True,
                        primary=False,
                    ),
                    EmailAddress(
                        email="primary@drd.com",
                        verified=True,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                deactivate_expired_users,
                "primary@drd.com",
            )

        with self.subTest("user.email differs from verified email"):
            User.objects.all().delete()
            user = self._setup_deactivation_user("dre")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="verified@dre.com",
                        verified=True,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                deactivate_expired_users,
                "verified@dre.com",
            )
            self.assertNotEqual(user.email, "verified@dre.com")

        with self.subTest("no verified email skips sending"):
            User.objects.all().delete()
            user = self._setup_deactivation_user("drf")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="unverified@drf.com",
                        verified=False,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                deactivate_expired_users,
                None,
            )

    @patch.object(app_settings, "USER_EXPIRATION_WARNING_DAYS", 7)
    def test_expiration_reminder_email(self):
        reminder_date = localdate() + timedelta(days=7)
        user = self._create_user(
            username="reminder",
            email="reminder@example.com",
            expiration_date=reminder_date,
            is_active=True,
        )
        EmailAddress.objects.filter(user=user).update(verified=True)

        count = expiration_reminder_email()
        self.assertEqual(count, 1)
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [user.email])
        # Verify exact subject and full plain/html bodies
        expected_date = localize(user.expiration_date)
        self.assertEqual(email.subject, "Action Required: Account Expiration Notice")
        self.assertEqual(
            email.body,
            (
                "We inform you that your account "
                f'"{user.username}" will expire in '
                f"{app_settings.USER_EXPIRATION_WARNING_DAYS} days on "
                f"{expected_date}."
                "\n\n"
                "Please contact your administrator if you need to extend your access."
            ),
        )
        self.assertInHTML(
            (
                '<div class="msg"><p>'
                "We inform you that your account "
                f"<strong>{user.username}</strong> will expire in"
                f" {app_settings.USER_EXPIRATION_WARNING_DAYS} days on {expected_date}."
                "</p><p>"
                "Please contact your administrator if you need to extend your access."
                "</p></div>"
            ),
            email.alternatives[0][0],
        )

    @patch.object(app_settings, "USER_EXPIRATION_WARNING_DAYS", 7)
    def test_expiration_reminder_email_continues_on_send_failure(self):
        reminder_date = localdate() + timedelta(days=7)
        self._create_user(
            username="r1",
            email="r1@example.com",
            expiration_date=reminder_date,
            is_active=True,
        )
        self._create_user(
            username="r2",
            email="r2@example.com",
            expiration_date=reminder_date,
            is_active=True,
        )
        EmailAddress.objects.update(verified=True)
        side_effects = [SMTPException("SMTP down"), None]
        with (
            patch(
                "openwisp_users.base.models.send_email", side_effect=side_effects
            ) as mock_send,
            patch("logging.Logger.exception") as mocked_logger,
        ):
            # Should not raise despite the first call failing
            expiration_reminder_email()

        self.assertEqual(mock_send.call_count, 2)
        mocked_logger.assert_called_once()

    @patch.object(app_settings, "USER_EXPIRATION_WARNING_DAYS", 7)
    def test_expiration_reminder_email_verified_only(self):
        reminder_date = localdate() + timedelta(days=7)
        verified_email_user = self._create_user(
            username="verified",
            email="verified@example.com",
            expiration_date=reminder_date,
            is_active=True,
        )
        verified_email_user.save()
        EmailAddress.objects.filter(user=verified_email_user).update(verified=True)
        unverified_email_user = self._create_user(
            username="unverified",
            email="unverified@example.com",
            expiration_date=reminder_date,
            is_active=True,
        )
        unverified_email_user.save()
        EmailAddress.objects.filter(user=unverified_email_user).update(verified=False)

        expiration_reminder_email()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [verified_email_user.email])

    @patch.object(app_settings, "USER_EXPIRATION_WARNING_DAYS", 7)
    def test_expiration_reminder_email_inactive_user(self):
        reminder_date = localdate() + timedelta(days=7)
        inactive_user = self._create_user(
            username="inactive",
            email="inactive@example.com",
            expiration_date=reminder_date,
            is_active=False,
        )
        EmailAddress.objects.filter(user=inactive_user).update(verified=True)
        expiration_reminder_email()
        self.assertEqual(len(mail.outbox), 0)

    @patch.object(app_settings, "USER_EXPIRATION_WARNING_DAYS", 0)
    def test_expiration_reminder_email_disabled(self):
        reminder_date = localdate() + timedelta(days=7)
        user = self._create_user(
            username="reminder",
            email="reminder@example.com",
            expiration_date=reminder_date,
            is_active=True,
        )
        EmailAddress.objects.filter(user=user).update(verified=True)
        with patch("openwisp_users.base.models.send_email") as mock_send:
            count = expiration_reminder_email()
            mock_send.assert_not_called()
        self.assertEqual(count, 0)

    @patch.object(app_settings, "USER_EXPIRATION_WARNING_DAYS", 7)
    def test_expiration_reminder_email_recipient_selection(self):
        with self.subTest("verified primary email is used"):
            User.objects.all().delete()
            user = self._setup_reminder_user("era")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="primary@era.com",
                        verified=True,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                expiration_reminder_email,
                "primary@era.com",
            )

        with self.subTest("primary unverified, verified non-primary used as fallback"):
            User.objects.all().delete()
            user = self._setup_reminder_user("erb")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="primary@erb.com",
                        verified=False,
                        primary=True,
                    ),
                    EmailAddress(
                        email="verified@erb.com",
                        verified=True,
                        primary=False,
                    ),
                ],
            )
            self._assert_email_recipient(
                expiration_reminder_email,
                "verified@erb.com",
            )

        with self.subTest("no primary, first verified email selected"):
            User.objects.all().delete()
            user = self._setup_reminder_user("erc")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="first@erc.com",
                        verified=True,
                        primary=False,
                    ),
                    EmailAddress(
                        email="second@erc.com",
                        verified=True,
                        primary=False,
                    ),
                ],
            )
            self._assert_email_recipient(
                expiration_reminder_email,
                "first@erc.com",
            )

        with self.subTest("verified primary preferred over other verified"):
            User.objects.all().delete()
            user = self._setup_reminder_user("erd")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="nonprimary@erd.com",
                        verified=True,
                        primary=False,
                    ),
                    EmailAddress(
                        email="primary@erd.com",
                        verified=True,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                expiration_reminder_email,
                "primary@erd.com",
            )

        with self.subTest("user.email differs from verified email"):
            User.objects.all().delete()
            user = self._setup_reminder_user("ere")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="verified@ere.com",
                        verified=True,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                expiration_reminder_email,
                "verified@ere.com",
            )
            self.assertNotEqual(user.email, "verified@ere.com")

        with self.subTest("no verified email skips sending"):
            User.objects.all().delete()
            user = self._setup_reminder_user("erf")
            self._set_email_states(
                user,
                [
                    EmailAddress(
                        email="unverified@erf.com",
                        verified=False,
                        primary=True,
                    ),
                ],
            )
            self._assert_email_recipient(
                expiration_reminder_email,
                None,
            )

    @patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 30)
    def test_password_expiration_mail_multiple_verified_emails(self):
        user = self._create_user()
        for index in range(2):
            EmailAddress.objects.create(
                user=user,
                email=f"alias{index}@tester.com",
                verified=True,
            )
        User.objects.update(
            password_updated=localdate()
            - timedelta(days=app_settings.USER_PASSWORD_EXPIRATION - 7)
        )
        password_expiration_email.delay()
        self.assertEqual(
            len(mail.outbox),
            1,
            msg=(
                f"Expected 1 password expiry notice, got {len(mail.outbox)}:"
                " the notice is duplicated once per verified email address"
                " of the same user"
            ),
        )
        self.assertEqual(mail.outbox[0].to, [user.email])

    @freeze_time("2026-03-29 23:30:00")
    @override_settings(TIME_ZONE="Europe/Rome")
    @patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 30)
    def test_password_expiration_local_date(self):
        """
        23:30 UTC is already the next day in Europe/Rome (UTC+2), so password
        expiration dates must follow the local calendar day.
        """
        user = self._create_user()

        with self.subTest("password_updated is stamped with the local date"):
            user.set_password("tester")
            self.assertEqual(
                user.password_updated,
                localdate(),
                msg=(
                    f"Expected password_updated {localdate()} (local date),"
                    f" got {user.password_updated} (UTC date)"
                ),
            )

        expiration = app_settings.USER_PASSWORD_EXPIRATION

        with self.subTest("password is valid on the expiration date"):
            user.password_updated = localdate() - timedelta(days=expiration)
            self.assertFalse(
                user.has_password_expired(),
                msg="Expected password to remain valid on its expiration date",
            )

        with self.subTest("password is expired after the expiration date"):
            user.password_updated = localdate() - timedelta(days=expiration + 1)
            self.assertTrue(
                user.has_password_expired(),
                msg=(
                    "Expected the password to be expired: it expired on"
                    f" {user.password_updated + timedelta(days=expiration)},"
                    f" while the local date is {localdate()}"
                ),
            )

    @freeze_time("2026-03-29 23:30:00")
    @override_settings(TIME_ZONE="Europe/Rome")
    @patch.object(app_settings, "USER_PASSWORD_EXPIRATION", 30)
    def test_password_expiration_mail_local_date(self):
        self._create_user()
        User.objects.update(
            password_updated=localdate()
            - timedelta(days=app_settings.USER_PASSWORD_EXPIRATION - 7)
        )
        password_expiration_email.delay()
        self.assertEqual(
            len(mail.outbox),
            1,
            msg=(
                f"Expected 1 password expiry notice, got {len(mail.outbox)}:"
                " the task looks for passwords expiring 7 days after the UTC"
                f" date ({now().date()}) instead of the local date"
                f" ({localdate()})"
            ),
        )


class TestOrganizationSignalsTransaction(TestOrganizationMixin, TransactionTestCase):
    def test_organization_active_state_signals(self):
        with self.subTest("disabled"):
            org = self._create_org(name="org-to-disable")
            with (
                catch_signal(organization_disabled) as disabled_handler,
                catch_signal(organization_enabled) as enabled_handler,
            ):
                org.is_active = False
                org.save()
            disabled_handler.assert_called_once_with(
                signal=organization_disabled, sender=Organization, instance=org
            )
            enabled_handler.assert_not_called()

        with self.subTest("enabled"):
            org = self._create_org(name="org-to-enable", is_active=False)
            with (
                catch_signal(organization_disabled) as disabled_handler,
                catch_signal(organization_enabled) as enabled_handler,
            ):
                org.is_active = True
                org.save()
            enabled_handler.assert_called_once_with(
                signal=organization_enabled, sender=Organization, instance=org
            )
            disabled_handler.assert_not_called()

        with self.subTest("unrelated field change"):
            org = self._create_org(name="org-unrelated-change")
            with (
                catch_signal(organization_disabled) as disabled_handler,
                catch_signal(organization_enabled) as enabled_handler,
            ):
                org.description = "updated description"
                org.save()
            disabled_handler.assert_not_called()
            enabled_handler.assert_not_called()

        with self.subTest("update_fields respected"):
            org = self._create_org(name="org-update-fields")
            org.is_active = False
            org.name = "renamed-org"
            with catch_signal(organization_disabled) as disabled_handler:
                org.save(update_fields={"name"})
                disabled_handler.assert_not_called()
                org.save(update_fields={"is_active"})
                disabled_handler.assert_called_once_with(
                    signal=organization_disabled, sender=Organization, instance=org
                )

        with self.subTest("not sent on creation"):
            with (
                catch_signal(organization_disabled) as disabled_handler,
                catch_signal(organization_enabled) as enabled_handler,
            ):
                self._create_org(name="new-org", is_active=False)
            disabled_handler.assert_not_called()
            enabled_handler.assert_not_called()

    def test_organization_signal_transaction_state(self):
        with self.subTest("callbacks receive the state of each transition"):
            org = self._create_org(name="org-multiple-transitions")
            disabled_states = []
            enabled_states = []
            with (
                catch_signal(organization_disabled) as disabled_handler,
                catch_signal(organization_enabled) as enabled_handler,
            ):
                disabled_handler.side_effect = lambda **kwargs: disabled_states.append(
                    kwargs["instance"].is_active
                )
                enabled_handler.side_effect = lambda **kwargs: enabled_states.append(
                    kwargs["instance"].is_active
                )
                with transaction.atomic():
                    org.is_active = False
                    org.save()
                    org.is_active = True
                    org.save()
            self.assertEqual(disabled_states, [False])
            self.assertEqual(enabled_states, [True])

        with self.subTest("rollback does not suppress the retried transition"):
            org = self._create_org(name="org-rollback-retry")
            with catch_signal(organization_disabled) as disabled_handler:
                with self.assertRaises(RuntimeError):
                    with transaction.atomic():
                        org.is_active = False
                        org.save()
                        raise RuntimeError
                org.is_active = False
                org.save()
            disabled_handler.assert_called_once_with(
                signal=organization_disabled, sender=Organization, instance=org
            )

    def test_invalidate_cache_org_status_changed(self):
        org = self._create_org(name="testorg1")
        user1 = self._create_user(username="testuser1", email="user1@test.com")
        self._create_org_user(user=user1, organization=org)
        self.assertEqual(user1.is_member(org), True)
        org.is_active = False
        org.full_clean()
        org.save()
        self.assertEqual(user1.is_member(org), False)

    def test_status_save_locks_organization_inside_transaction(self):
        org = self._create_org(name="atomic-status-change")
        select_for_update = QuerySet.select_for_update

        def lock_organization(queryset, **kwargs):
            # SQLite does not enforce the transaction boundary for row locks.
            self.assertEqual(connection.in_atomic_block, True)
            return select_for_update(queryset, **kwargs)

        with patch.object(
            QuerySet, "select_for_update", autospec=True, side_effect=lock_organization
        ) as lock:
            org.is_active = False
            org.save(update_fields=["is_active"])
        lock.assert_called_once_with(ANY)
        self.assertEqual(lock.call_args.args[0].model, Organization)
        org.refresh_from_db()
        self.assertEqual(org.is_active, False)

    def test_organization_save_with_positional_arguments(self):
        org = self._create_org(name="positional-save")
        org.is_active = False
        org.name = "renamed-positional-save"
        with catch_signal(organization_disabled) as disabled_handler:
            org.save(False, False, "default", {"name"})
            disabled_handler.assert_not_called()
            org.refresh_from_db()
            self.assertEqual(org.is_active, True)
            self.assertEqual(org.name, "renamed-positional-save")
            org.is_active = False
            org.save(False, False, "default", {"is_active"})
            disabled_handler.assert_called_once_with(
                signal=organization_disabled, sender=Organization, instance=org
            )
        org.refresh_from_db()
        self.assertEqual(org.is_active, False)

    def test_organization_save_with_update_fields_iterator(self):
        org = self._create_org(name="iterator-save")
        org.is_active = False
        org.description = "updated"
        with catch_signal(organization_disabled) as disabled_handler:
            org.save(update_fields=iter(["is_active", "description"]))
            disabled_handler.assert_called_once_with(
                signal=organization_disabled, sender=Organization, instance=org
            )
        org.refresh_from_db()
        self.assertEqual(org.is_active, False)
        self.assertEqual(org.description, "updated")
        org.is_active = True
        with catch_signal(organization_enabled) as enabled_handler:
            org.save(update_fields=["is_active"])
            enabled_handler.assert_called_once_with(
                signal=organization_enabled, sender=Organization, instance=org
            )
        org.refresh_from_db()
        self.assertEqual(org.is_active, True)
