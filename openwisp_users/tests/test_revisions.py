from datetime import timedelta
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models, transaction
from django.db.models.deletion import Collector
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from swapper import load_model

from openwisp_users.revisions import (
    get_deletion_actor,
    get_ownership_models,
    populate_version_ownership,
    save_version_ownership,
    track_deletion_actor,
)

from .utils import TestOrganizationMixin

Organization = load_model("openwisp_users", "Organization")
OrganizationUser = load_model("openwisp_users", "OrganizationUser")
OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")
Group = load_model("openwisp_users", "Group")
User = get_user_model()


class TestRevisions(TestOrganizationMixin, TestCase):
    app_label = "openwisp_users"

    def _grant_model_perms(self, user, model):
        ct = ContentType.objects.get_for_model(model, for_concrete_model=False)
        user.user_permissions.add(*Permission.objects.filter(content_type=ct))

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_org_admin_user_history_preview_revert_and_constraints(self):
        import reversion
        from reversion.models import Version

        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        admin2 = self._create_administrator(
            [org2], username="admin2", email="admin2@test.com"
        )
        alice = self._create_user(
            username="alice", email="alice@test.com", first_name="AliceOld"
        )
        ou1 = self._create_org_user(user=alice, organization=org1, is_admin=False)
        with reversion.create_revision():
            reversion.set_user(admin1)
            alice.save()
            ou1.save()
        v_alice_old = Version.objects.get_for_object(alice).first()
        User.objects.filter(pk=alice.pk).update(first_name="AliceNew")

        with self.subTest("org1 admin can preview, view history, and revert org1 user"):
            self.client.force_login(admin1)
            hist_url = reverse(f"admin:{self.app_label}_user_history", args=(alice.pk,))
            self.assertEqual(self.client.get(hist_url).status_code, 200)
            rev_url = reverse(
                f"admin:{self.app_label}_user_revision",
                args=(alice.pk, v_alice_old.pk),
            )
            preview = self.client.get(rev_url)
            self.assertEqual(preview.status_code, 200)
            self.assertContains(preview, "AliceOld")
            # Submit form with inline management data to restore first_name
            org_user_prefix = f"{OrganizationUser._meta.app_label}_organizationuser"
            post_data = {
                "username": alice.username,
                "email": alice.email,
                "first_name": "AliceOld",
                "last_name": alice.last_name,
                "language": alice.language,
                "is_active": "on",
                "date_joined_0": alice.date_joined.strftime("%Y-%m-%d"),
                "date_joined_1": alice.date_joined.strftime("%H:%M:%S"),
                "emailaddress_set-TOTAL_FORMS": "0",
                "emailaddress_set-INITIAL_FORMS": "0",
                "emailaddress_set-MIN_NUM_FORMS": "0",
                "emailaddress_set-MAX_NUM_FORMS": "1000",
                "auth_token-TOTAL_FORMS": "0",
                "auth_token-INITIAL_FORMS": "0",
                "auth_token-MIN_NUM_FORMS": "0",
                "auth_token-MAX_NUM_FORMS": "1000",
                f"{org_user_prefix}-TOTAL_FORMS": "0",
                f"{org_user_prefix}-INITIAL_FORMS": "0",
                f"{org_user_prefix}-MIN_NUM_FORMS": "0",
                f"{org_user_prefix}-MAX_NUM_FORMS": "1000",
            }
            if self.app_label == "sample_users":
                post_data.update(
                    {
                        "userinlinemodel-TOTAL_FORMS": "0",
                        "userinlinemodel-INITIAL_FORMS": "0",
                        "userinlinemodel-MIN_NUM_FORMS": "0",
                        "userinlinemodel-MAX_NUM_FORMS": "1",
                    }
                )
            resp = self.client.post(rev_url, post_data)
            self.assertEqual(resp.status_code, 302)
            alice.refresh_from_db()
            self.assertEqual(alice.first_name, "AliceOld")

        with self.subTest(
            "org2 admin cannot view history, preview, or revert org1 user"
        ):
            self.client.force_login(admin2)
            hist_url = reverse(f"admin:{self.app_label}_user_history", args=(alice.pk,))
            self.assertEqual(self.client.get(hist_url).status_code, 302)
            rev_url = reverse(
                f"admin:{self.app_label}_user_revision",
                args=(alice.pk, v_alice_old.pk),
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)
            self.assertEqual(self.client.post(rev_url, {}).status_code, 403)

        with self.subTest("non-superuser cannot restore historical is_superuser flag"):
            with reversion.create_revision():
                admin1.is_superuser = True
                admin1.save()
                OrganizationUser.objects.get(user=admin1, organization=org1).save()
            User.objects.filter(pk=admin1.pk).update(is_superuser=False)
            v_super = Version.objects.get_for_object(admin1).first()
            self.client.force_login(admin1)
            rev_url = reverse(
                f"admin:{self.app_label}_user_revision", args=(admin1.pk, v_super.pk)
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)
            self.assertEqual(self.client.post(rev_url, {}).status_code, 403)
            admin1.refresh_from_db()
            self.assertFalse(admin1.is_superuser)

        with self.subTest("non-superuser cannot restore historical user_permissions"):
            add_org_perm = Permission.objects.get(codename="add_organization")
            with reversion.create_revision():
                alice.user_permissions.add(add_org_perm)
                alice.save()
                ou1.save()
            v_perm = Version.objects.get_for_object(alice).first()
            alice.user_permissions.clear()
            self.client.force_login(admin1)
            rev_url = reverse(
                f"admin:{self.app_label}_user_revision", args=(alice.pk, v_perm.pk)
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)
            self.assertEqual(self.client.post(rev_url, {}).status_code, 403)
            self.assertEqual(alice.user_permissions.count(), 0)

        with self.subTest("non-superuser cannot escalate OrganizationUser.is_admin"):
            with reversion.create_revision():
                ou1.is_admin = True
                ou1.save()
            v_ou_admin = Version.objects.get_for_object(ou1).first()
            OrganizationUser.objects.filter(pk=ou1.pk).update(is_admin=False)
            self.client.force_login(admin1)
            rev_url = reverse(
                f"admin:{self.app_label}_organizationuser_revision",
                args=(ou1.pk, v_ou_admin.pk),
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)
            self.assertEqual(self.client.post(rev_url, {}).status_code, 403)
            ou1.refresh_from_db()
            self.assertFalse(ou1.is_admin)

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_multi_org_user_cross_org_side_effects_refused(self):
        import reversion
        from reversion.models import Version

        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        admin_both = self._create_administrator(
            [org1, org2], username="admin_both", email="both@test.com"
        )
        shared_user = self._create_user(
            username="shared_user", email="shared_user@test.com", first_name="Before"
        )
        ou1 = self._create_org_user(user=shared_user, organization=org1)
        ou2 = self._create_org_user(user=shared_user, organization=org2)
        with reversion.create_revision():
            shared_user.first_name = "BothOrgs"
            shared_user.save()
            ou1.save()
            ou2.save()
        v_both = Version.objects.get_for_object(shared_user).first()

        # admin1 only manages org1, so a revision touching org2 is refused
        self.client.force_login(admin1)
        rev_url = reverse(
            f"admin:{self.app_label}_user_revision", args=(shared_user.pk, v_both.pk)
        )
        self.assertEqual(self.client.get(rev_url).status_code, 403)
        self.assertEqual(self.client.post(rev_url, {}).status_code, 403)
        # History view hides the version spanning org2
        hist_url = reverse(
            f"admin:{self.app_label}_user_history", args=(shared_user.pk,)
        )
        hist_resp = self.client.get(hist_url)
        self.assertEqual(hist_resp.status_code, 200)
        self.assertNotContains(hist_resp, rev_url)

        # admin_both manages both org1 and org2, so preview is allowed
        self.client.force_login(admin_both)
        self.assertEqual(self.client.get(rev_url).status_code, 200)

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_organization_and_owner_and_group_revision_permissions(self):
        import reversion
        from reversion.models import Version

        org1 = self._create_org(name="org1")
        owner1 = self._create_administrator(
            [org1], username="owner1", email="owner1@test.com"
        )
        manager1 = self._create_administrator(
            [org1], username="manager1", email="manager1@test.com"
        )
        org_owner_record = OrganizationOwner.objects.get(organization=org1)
        with reversion.create_revision():
            org1.name = "org1-saved"
            org1.save()
            org_owner_record.save()
        v_org = Version.objects.get_for_object(org1).first()

        with self.subTest(
            "manager (non-owner) cannot restore revision with OrganizationOwner"
        ):
            self.client.force_login(manager1)
            rev_url = reverse(
                f"admin:{self.app_label}_organization_revision",
                args=(org1.pk, v_org.pk),
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)
            self.assertEqual(self.client.post(rev_url, {}).status_code, 403)

        with self.subTest("owner can preview organization revision"):
            self.client.force_login(owner1)
            rev_url = reverse(
                f"admin:{self.app_label}_organization_revision",
                args=(org1.pk, v_org.pk),
            )
            self.assertEqual(self.client.get(rev_url).status_code, 200)

        with self.subTest(
            "non-superuser blocked from Group recovery and revision views"
        ):
            group = Group.objects.first()
            with reversion.create_revision():
                group.save()
            v_group = Version.objects.get_for_object(group).first()
            self.client.force_login(manager1)
            self.assertEqual(
                self.client.get(
                    reverse(f"admin:{self.app_label}_group_recoverlist")
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(
                    reverse(
                        f"admin:{self.app_label}_group_revision",
                        args=(group.pk, v_group.pk),
                    )
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(
                    reverse(
                        f"admin:{self.app_label}_group_history",
                        args=(group.pk,),
                    )
                ).status_code,
                403,
            )

        with self.subTest("manager cannot revert OrganizationUser of owner"):
            ou_owner = org_owner_record.organization_user
            with reversion.create_revision():
                ou_owner.save()
            v_ou_owner = Version.objects.get_for_object(ou_owner).first()
            self.client.force_login(manager1)
            rev_url = reverse(
                f"admin:{self.app_label}_organizationuser_revision",
                args=(ou_owner.pk, v_ou_owner.pk),
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_deletion_tracking_admin_api_bulk_cascade_failed_and_unknown(self):
        import reversion
        from reversion.models import Version

        _, _, DeletionRecord, _ = get_ownership_models()
        org1 = self._create_org(name="org1")
        alice = self._create_administrator(
            [org1], username="alice", email="alice@test.com"
        )
        bob = self._create_administrator([org1], username="bob", email="bob@test.com")
        carol = self._create_administrator(
            [org1], username="carol", email="carol@test.com"
        )
        u1 = self._create_user(username="u1", email="u1@test.com")
        ou1 = self._create_org_user(user=u1, organization=org1, is_admin=False)

        with reversion.create_revision():
            reversion.set_user(alice)
            ou1.save()
        ou1_pk = ou1.pk
        v_ou1 = Version.objects.get_for_object(ou1).first()

        # Bob deletes ou1 via admin
        self.client.force_login(bob)
        del_url = reverse(
            f"admin:{self.app_label}_organizationuser_delete", args=(ou1.pk,)
        )
        resp = self.client.post(del_url, {"post": "yes"})
        self.assertEqual(resp.status_code, 302)

        # Recover list shows Alice as author and Bob as deleter
        self.client.force_login(alice)
        rec_list_url = reverse(f"admin:{self.app_label}_organizationuser_recoverlist")
        list_resp = self.client.get(rec_list_url)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "alice")
        self.assertContains(list_resp, "bob")

        rec_url = reverse(
            f"admin:{self.app_label}_organizationuser_recover", args=(v_ou1.pk,)
        )
        rec_get = self.client.get(rec_url)
        self.assertEqual(rec_get.status_code, 200)
        self.assertContains(rec_get, "alice")
        self.assertContains(rec_get, "bob")

        # Recover via superuser/admin and delete again via Bearer API by Carol
        rec_post = self.client.post(
            rec_url,
            {"user": str(u1.pk), "organization": str(org1.pk)},
        )
        self.assertEqual(rec_post.status_code, 302)
        self.assertTrue(OrganizationUser.objects.filter(pk=ou1_pk).exists())
        ou1 = OrganizationUser.objects.get(pk=ou1_pk)

        # Save user and membership together so recovering ou1 works after cascade
        with reversion.create_revision():
            reversion.set_user(alice)
            u1.save()
            ou1.save()

        # Delete u1 via Bearer token API as Carol (cascades to OrganizationUser ou1!)
        self.client.logout()
        carol_token, _ = Token.objects.get_or_create(user=carol)
        api_resp = self.client.delete(
            reverse("users:user_detail", args=(u1.pk,)),
            HTTP_AUTHORIZATION=f"Bearer {carol_token.key}",
        )
        self.assertEqual(api_resp.status_code, 204)

        ou_ct = ContentType.objects.get_for_model(
            OrganizationUser, for_concrete_model=False
        )
        ou_deletions = list(
            DeletionRecord.objects.filter(
                content_type=ou_ct, object_id=str(ou1.pk)
            ).order_by("deleted_at", "pk")
        )
        self.assertEqual(len(ou_deletions), 2)
        self.assertEqual(ou_deletions[0].deleted_by, bob)
        self.assertEqual(ou_deletions[1].deleted_by, carol)

        # Recovery screen shows Carol as latest deleter and keeps both events in history
        self.client.force_login(alice)
        v_ou1_latest = Version.objects.get_for_object_reference(
            OrganizationUser, str(ou1.pk)
        ).first()
        rec_get_2 = self.client.get(
            reverse(
                f"admin:{self.app_label}_organizationuser_recover",
                args=(v_ou1_latest.pk,),
            )
        )
        self.assertEqual(rec_get_2.status_code, 200)
        self.assertContains(rec_get_2, "carol")
        self.assertContains(rec_get_2, "bob")

        with self.subTest(
            "failed deletion inside transaction leaves no DeletionRecord"
        ):
            u2 = self._create_user(username="u2", email="u2@test.com")
            u2_ct = ContentType.objects.get_for_model(User, for_concrete_model=False)
            before_count = DeletionRecord.objects.filter(
                content_type=u2_ct, object_id=str(u2.pk)
            ).count()
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    with track_deletion_actor(bob):
                        u2.delete()
                        raise RuntimeError("abort")
            after_count = DeletionRecord.objects.filter(
                content_type=u2_ct, object_id=str(u2.pk)
            ).count()
            self.assertEqual(before_count, after_count)
            self.assertIsNone(get_deletion_actor())

        with self.subTest("background job deletion with no initiating user"):
            u3 = self._create_user(username="u3", email="u3@test.com")
            ou3 = self._create_org_user(user=u3, organization=org1, is_admin=False)
            with reversion.create_revision():
                reversion.set_user(alice)
                ou3.save()
            ou3_pk = ou3.pk
            ou3.delete()
            v_ou3 = Version.objects.get_for_object_reference(
                OrganizationUser, str(ou3_pk)
            ).first()
            self.client.force_login(alice)
            rec_page = self.client.get(
                reverse(
                    f"admin:{self.app_label}_organizationuser_recover",
                    args=(v_ou3.pk,),
                )
            )
            self.assertContains(rec_page, "System (no initiating user)")

        with self.subTest("self-deletion does not violate deleted_by FK constraint"):
            u4 = self._create_user(username="u4", email="u4@test.com")
            u4_pk = u4.pk
            with track_deletion_actor(u4):
                u4.delete()
            u4_ct = ContentType.objects.get_for_model(User, for_concrete_model=False)
            rec = DeletionRecord.objects.filter(
                content_type=u4_ct, object_id=str(u4_pk)
            ).first()
            self.assertIsNotNone(rec)
            self.assertIsNone(rec.deleted_by)
            self.assertTrue(rec.actor_known)
            self.assertIn("u4", rec.deleted_by_repr)

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_old_deletion_unknown_and_logentry_fallback(self):
        import reversion
        from reversion.models import Version

        _, _, DeletionRecord, _ = get_ownership_models()
        org1 = self._create_org(name="org1")
        alice = self._create_administrator(
            [org1], username="alice", email="alice@test.com"
        )
        bob = self._create_administrator([org1], username="bob", email="bob@test.com")
        u1 = self._create_user(username="legacy1", email="legacy1@test.com")
        ou1 = self._create_org_user(user=u1, organization=org1, is_admin=False)
        with reversion.create_revision():
            reversion.set_user(alice)
            ou1.save()
        ou1_pk = ou1.pk
        v_ou1 = Version.objects.get_for_object(ou1).first()
        ou_ct = ContentType.objects.get_for_model(
            OrganizationUser, for_concrete_model=False
        )
        ou1_pk = ou1.pk
        ou1.delete()
        # Simulate pre-upgrade deletion (no DeletionRecord)
        DeletionRecord.objects.filter(
            content_type=ou_ct, object_id=str(ou1_pk)
        ).delete()

        self.client.force_login(alice)
        rec_list = self.client.get(
            reverse(f"admin:{self.app_label}_organizationuser_recoverlist")
        )
        self.assertContains(rec_list, "Unknown")
        # Missing deletion author never prevents authorized recovery
        rec_post = self.client.post(
            reverse(
                f"admin:{self.app_label}_organizationuser_recover", args=(v_ou1.pk,)
            ),
            {"user": str(u1.pk), "organization": str(org1.pk)},
        )
        self.assertEqual(rec_post.status_code, 302)
        self.assertTrue(OrganizationUser.objects.filter(pk=ou1_pk).exists())

        # Unambiguous legacy admin LogEntry identifies Bob
        ou1 = OrganizationUser.objects.get(pk=ou1_pk)
        ou1_repr = str(ou1)
        ou1.delete()
        DeletionRecord.objects.filter(
            content_type=ou_ct, object_id=str(ou1_pk)
        ).delete()
        LogEntry.objects.create(
            user=bob,
            content_type=ou_ct,
            object_id=str(ou1_pk),
            object_repr=ou1_repr,
            action_flag=DELETION,
            action_time=timezone.now() + timedelta(seconds=1),
        )
        rec_get = self.client.get(
            reverse(
                f"admin:{self.app_label}_organizationuser_recover", args=(v_ou1.pk,)
            )
        )
        self.assertContains(rec_get, "bob")

    @override_settings(
        INSTALLED_APPS=[app for app in settings.INSTALLED_APPS if app != "reversion"]
    )
    def test_migration_and_deletion_work_without_reversion(self):
        _, _, DeletionRecord, _ = get_ownership_models()
        # Migration helper must cleanly no-op without django-reversion
        with patch.object(apps, "get_model", side_effect=LookupError):
            populate_version_ownership(apps, SimpleNamespace(connection=connection))

        org = self._create_org(name="no-rev-org")
        user = self._create_user(username="norev", email="norev@test.com")
        ou = self._create_org_user(user=user, organization=org)
        ou_pk = ou.pk
        with track_deletion_actor(user):
            ou.delete()
        ou_ct = ContentType.objects.get_for_model(
            OrganizationUser, for_concrete_model=False
        )
        self.assertTrue(
            DeletionRecord.objects.filter(
                content_type=ou_ct, object_id=str(ou_pk), deleted_by=user
            ).exists()
        )

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_xml_serializer_socialaccount_and_self_deletion_followup(self):
        import reversion
        from django.core import serializers
        from reversion.models import Revision, Version

        from openwisp_users.revisions import (
            _extract_version_fields,
            can_user_access_version,
            resolve_version_ownership,
        )

        _, _, DeletionRecord, _ = get_ownership_models()
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        alice = self._create_user(username="alice", email="alice@test.com")
        ou1 = self._create_org_user(user=alice, organization=org1, is_admin=False)
        add_org_perm = Permission.objects.get(codename="add_organization")
        alice.user_permissions.add(add_org_perm)

        # Non-JSON (XML) version still exposes m2m user_permissions in extracted fields
        rev = Revision.objects.create(user=admin1, date_created=timezone.now())
        xml_data = serializers.serialize("xml", [alice])
        v_xml = Version.objects.create(
            revision=rev,
            object_id=str(alice.pk),
            content_type=ContentType.objects.get_for_model(
                User, for_concrete_model=False
            ),
            db="default",
            format="xml",
            serialized_data=xml_data,
            object_repr=str(alice),
        )
        extracted = _extract_version_fields(v_xml, User)
        self.assertIn("user_permissions", extracted)
        self.assertIn(add_org_perm.pk, extracted["user_permissions"])
        alice.user_permissions.clear()
        with reversion.create_revision():
            alice.save()
            ou1.save()
        # Even with VersionOwnership in org1, XML permission escalation is rejected
        save_version_ownership(v_xml, "organization", [str(org1.pk)])
        self.client.force_login(admin1)
        rev_url = reverse(
            f"admin:{self.app_label}_user_revision", args=(alice.pk, v_xml.pk)
        )
        self.assertEqual(self.client.get(rev_url).status_code, 403)

        if "allauth.socialaccount" in settings.INSTALLED_APPS:
            from allauth.socialaccount.models import SocialAccount

            sa = SocialAccount.objects.create(
                user=alice, provider="google", uid="uid-123"
            )
            reversion.register(SocialAccount)
            try:
                with reversion.create_revision():
                    alice.save()
                    ou1.save()
                    sa.save()
                v_alice_sa = Version.objects.get_for_object(alice).first()
                v_sa = Version.objects.get_for_object(sa).first()
                scope, org_ids = resolve_version_ownership(v_sa, use_live_db=False)
                self.assertEqual(scope, "organization")
                self.assertEqual(org_ids, [str(org1.pk)])
                resp = self.client.get(
                    reverse(
                        f"admin:{self.app_label}_user_revision",
                        args=(alice.pk, v_alice_sa.pk),
                    )
                )
                self.assertEqual(resp.status_code, 200)
            finally:
                reversion.unregister(SocialAccount)

        # Viewer with view+change User (no delete_emailaddress) can GET, not POST
        from allauth.account.models import EmailAddress

        em1, _ = EmailAddress.objects.get_or_create(
            user=alice, email="alice@test.com", defaults={"primary": True}
        )
        with reversion.create_revision():
            alice.save()
            ou1.save()
            em1.save()
        v_alice_em = Version.objects.get_for_object(alice).first()
        EmailAddress.objects.create(user=alice, email="alice2@test.com", primary=False)
        limited = self._create_user(
            username="limited", email="limited@test.com", is_staff=True
        )
        self._create_org_user(user=limited, organization=org1, is_admin=True)
        user_ct = ContentType.objects.get_for_model(User, for_concrete_model=False)
        ou_ct_perm = ContentType.objects.get_for_model(
            OrganizationUser, for_concrete_model=False
        )
        for ct, codename in (
            (user_ct, "view_user"),
            (user_ct, "change_user"),
            (ou_ct_perm, "view_organizationuser"),
            (ou_ct_perm, "change_organizationuser"),
        ):
            limited.user_permissions.add(
                Permission.objects.get(content_type=ct, codename=codename)
            )
        self.client.force_login(limited)
        hist_url = reverse(f"admin:{self.app_label}_user_history", args=(alice.pk,))
        rev_em_url = reverse(
            f"admin:{self.app_label}_user_revision", args=(alice.pk, v_alice_em.pk)
        )
        self.assertContains(self.client.get(hist_url), rev_em_url)
        self.assertEqual(self.client.get(rev_em_url).status_code, 200)
        self.assertEqual(self.client.post(rev_em_url, {}).status_code, 403)

        # ProtectedError during deletion side-effect check returns 403 instead of 500
        self.client.force_login(admin1)
        with patch.object(
            Collector,
            "collect",
            side_effect=models.ProtectedError("protected", set()),
        ):
            self.assertEqual(self.client.get(rev_em_url).status_code, 403)

        # Self-deletion actor followed by another deletion in the same scope
        target_other = self._create_user(username="other_u", email="other_u@test.com")
        other_ou = self._create_org_user(
            user=target_other, organization=org2, is_admin=False
        )
        other_ou_pk = other_ou.pk
        self_del = self._create_user(username="selfdel", email="selfdel@test.com")
        with track_deletion_actor(self_del):
            self_del.delete()
            other_ou.delete()
        ou_ct = ContentType.objects.get_for_model(
            OrganizationUser, for_concrete_model=False
        )
        follow_rec = DeletionRecord.objects.filter(
            content_type=ou_ct, object_id=str(other_ou_pk)
        ).first()
        self.assertIsNotNone(follow_rec)
        self.assertIsNone(follow_rec.deleted_by)
        self.assertTrue(follow_rec.actor_known)
        self.assertIn("selfdel", follow_rec.deleted_by_repr)
        self.assertIsNone(get_deletion_actor())
        from django.contrib import admin

        self.assertIs(
            can_user_access_version(
                SimpleNamespace(user=admin1), admin.site._registry[User], v_xml
            ),
            False,
        )

        # Long actor display (>150 chars) and save_version_ownership cleanup
        long_actor = self._create_user(
            username="u_" + "a" * 120,
            email="long_actor@test.com",
            first_name="First" * 15,
            last_name="Last" * 15,
        )
        ou_long = self._create_org_user(
            user=self._create_user(username="target_l", email="target_l@test.com"),
            organization=org1,
        )
        ou_long_pk = ou_long.pk
        with track_deletion_actor(long_actor):
            ou_long.delete()
        long_rec = DeletionRecord.objects.filter(
            content_type=ou_ct, object_id=str(ou_long_pk)
        ).first()
        self.assertIsNotNone(long_rec)
        self.assertGreater(len(long_rec.deleted_by_repr), 150)

        VersionOwnership, _, _, _ = get_ownership_models()
        save_version_ownership(v_xml, "organization", [str(org1.pk), str(org2.pk)])
        save_version_ownership(v_xml, "organization", [str(org1.pk)])
        v_xml_own = VersionOwnership.objects.get(version_id=v_xml.pk)
        self.assertEqual(
            list(v_xml_own.organizations.values_list("organization_id", flat=True)),
            [str(org1.pk)],
        )
        save_version_ownership(v_xml, VersionOwnership.SCOPE_SHARED, [])
        v_xml_own.refresh_from_db()
        self.assertEqual(v_xml_own.scope, VersionOwnership.SCOPE_SHARED)
        self.assertEqual(v_xml_own.organizations.count(), 0)

    @skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
    def test_superuser_non_multitenant_group_recover_and_gfk_guard(self):
        import json

        import reversion
        from django.contrib.contenttypes.fields import GenericForeignKey
        from reversion.models import Revision, Version

        from openwisp_users.revisions import (
            _check_parent_live_ownership,
            _resolve_parent_ref,
        )

        superuser = self._create_admin()
        org1 = self._create_org(name="org1")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        group = Group.objects.create(name="RecoverableGroup")
        with reversion.create_revision():
            reversion.set_user(superuser)
            group.save()
        group_pk = group.pk
        v_group = Version.objects.get_for_object(group).first()
        with track_deletion_actor(superuser):
            group.delete()

        self.client.force_login(superuser)
        rec_list = self.client.get(reverse(f"admin:{self.app_label}_group_recoverlist"))
        self.assertEqual(rec_list.status_code, 200)
        self.assertContains(rec_list, "RecoverableGroup")
        rec_url = reverse(f"admin:{self.app_label}_group_recover", args=(v_group.pk,))
        rec_get = self.client.get(rec_url)
        self.assertEqual(rec_get.status_code, 200)
        self.assertContains(rec_get, superuser.username)
        rec_post = self.client.post(rec_url, {"name": "RecoverableGroup"})
        self.assertEqual(rec_post.status_code, 302)
        self.assertTrue(Group.objects.filter(pk=group_pk).exists())

        # GenericForeignKey parent lookup handles valid and stale ContentType IDs safely
        gfk_field = GenericForeignKey("content_type", "object_id")
        fake_gfk_model = SimpleNamespace(
            _meta=SimpleNamespace(
                app_label="testapp",
                model_name="fakegfk",
                get_field=lambda _: gfk_field,
            )
        )

        org_ct = ContentType.objects.get_for_model(
            Organization, for_concrete_model=False
        )
        valid_fields = {"content_type_id": org_ct.pk, "object_id": str(org1.pk)}
        parent_model, parent_pk = _resolve_parent_ref(
            fake_gfk_model, valid_fields, "parent", "default"
        )
        self.assertEqual(parent_model, Organization)
        self.assertEqual(parent_pk, str(org1.pk))

        stale_fields = {"content_type_id": 999999999, "object_id": str(org1.pk)}
        stale_model, stale_pk = _resolve_parent_ref(
            fake_gfk_model, stale_fields, "parent", "default"
        )
        self.assertIsNone(stale_model)
        self.assertIsNone(stale_pk)

        with patch(
            "openwisp_users.revisions.get_ownership_spec",
            return_value=("parent", ("parent",)),
        ):
            self.assertTrue(
                _check_parent_live_ownership(
                    admin1, fake_gfk_model, valid_fields, "default"
                )
            )
            self.assertFalse(
                _check_parent_live_ownership(
                    admin1, fake_gfk_model, stale_fields, "default"
                )
            )
            rev = Revision.objects.create(user=superuser, date_created=timezone.now())
            v_stale_gfk = Version(
                revision=rev,
                object_id="1",
                content_type=org_ct,
                db="default",
                format="json",
                serialized_data=json.dumps([{"fields": stale_fields}]),
                object_repr="dummy",
            )
            with patch(
                "openwisp_users.revisions._resolve_version_model",
                return_value=fake_gfk_model,
            ):
                from openwisp_users.revisions import resolve_version_ownership

                self.assertEqual(
                    resolve_version_ownership(v_stale_gfk, use_live_db=False),
                    ("unknown", []),
                )
