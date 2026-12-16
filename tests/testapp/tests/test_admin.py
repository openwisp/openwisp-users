import os
from datetime import timedelta
from types import SimpleNamespace
from unittest import skipUnless

from django.apps import apps
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from swapper import load_model

from openwisp_users.multitenancy import MultitenantAdminMixin
from openwisp_users.revisions import get_ownership_models, populate_version_ownership
from openwisp_users.tests.utils import TestOrganizationMixin
from openwisp_users.utils import BaseAdmin

from ..models import Book, Chapter, Shelf, Tag, Template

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


class TestTemplateAdmin(TestOrganizationMixin, TestCase):
    def test_org_admin_create_shareable_template(self):
        administrator = self._create_administrator()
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


@skipUnless("reversion" in settings.INSTALLED_APPS, "requires django-reversion")
class TestMultitenantRevisions(TestOrganizationMixin, TestCase):
    def _grant_book_and_chapter_perms(self, user):
        for model in (Shelf, Book, Chapter):
            ct = ContentType.objects.get_for_model(model, for_concrete_model=False)
            user.user_permissions.add(*Permission.objects.filter(content_type=ct))

    def test_admin_preview_restore_and_recover_parent_owned_models(self):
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
        self._grant_book_and_chapter_perms(admin1)
        self._grant_book_and_chapter_perms(admin2)

        shelf1 = Shelf.objects.create(name="shelf1", organization=org1)
        book1 = Book.objects.create(
            name="book1", author="Alice", organization=org1, shelf=shelf1
        )
        chapter1 = Chapter.objects.create(name="chapter1", book=book1)
        with reversion.create_revision():
            reversion.set_user(admin1)
            book1.name = "book1-v1"
            book1.save()
        with reversion.create_revision():
            reversion.set_user(admin1)
            book1.name = "book1-v2"
            book1.save()
        with reversion.create_revision():
            reversion.set_user(admin1)
            chapter1.save()

        v_book_v1 = Version.objects.get_for_object(book1).order_by("pk").first()
        v_chapter = Version.objects.get_for_object(chapter1).first()

        # Bob (admin1) deletes chapter1
        self.client.force_login(admin1)
        self.client.post(
            reverse("admin:testapp_chapter_delete", args=(chapter1.pk,)),
            {"post": "yes"},
        )
        self.assertFalse(Chapter.objects.filter(pk=chapter1.pk).exists())

        with self.subTest("org1 admin can preview and revert Book"):
            rev_url = reverse(
                "admin:testapp_book_revision", args=(book1.pk, v_book_v1.pk)
            )
            preview = self.client.get(rev_url)
            self.assertEqual(preview.status_code, 200)
            self.assertContains(preview, "book1-v1")
            now = timezone.now()
            post_resp = self.client.post(
                rev_url,
                {
                    "name": "book1-v1",
                    "author": "Alice",
                    "organization": str(org1.pk),
                    "shelf": str(shelf1.pk),
                    "created_0": now.strftime("%Y-%m-%d"),
                    "created_1": now.strftime("%H:%M:%S"),
                    "modified_0": now.strftime("%Y-%m-%d"),
                    "modified_1": now.strftime("%H:%M:%S"),
                },
            )
            self.assertEqual(post_resp.status_code, 302)
            book1.refresh_from_db()
            self.assertEqual(book1.name, "book1-v1")

        with self.subTest(
            "org1 admin can list and recover deleted Chapter (VersionAdmin first MRO)"
        ):
            rec_list = self.client.get(reverse("admin:testapp_chapter_recoverlist"))
            self.assertEqual(rec_list.status_code, 200)
            self.assertContains(rec_list, "chapter1")
            rec_url = reverse("admin:testapp_chapter_recover", args=(v_chapter.pk,))
            self.assertEqual(self.client.get(rec_url).status_code, 200)
            now = timezone.now()
            rec_post = self.client.post(
                rec_url,
                {
                    "name": "chapter1",
                    "book": str(book1.pk),
                    "created_0": now.strftime("%Y-%m-%d"),
                    "created_1": now.strftime("%H:%M:%S"),
                    "modified_0": now.strftime("%Y-%m-%d"),
                    "modified_1": now.strftime("%H:%M:%S"),
                },
            )
            self.assertEqual(rec_post.status_code, 302)
            self.assertTrue(Chapter.objects.filter(pk=chapter1.pk).exists())

        # Delete chapter1 again so it appears in recoverlist for cross-org check
        chapter1.delete()
        with self.subTest("org2 admin cannot list, preview, or restore org1 records"):
            self.client.logout()
            self.client.force_login(admin2)
            rec_list = self.client.get(reverse("admin:testapp_chapter_recoverlist"))
            self.assertEqual(rec_list.status_code, 200)
            self.assertNotContains(rec_list, "chapter1")
            self.assertEqual(
                self.client.get(
                    reverse("admin:testapp_chapter_recover", args=(v_chapter.pk,))
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    reverse("admin:testapp_chapter_recover", args=(v_chapter.pk,)),
                    {"name": "chapter1", "book": str(book1.pk)},
                ).status_code,
                403,
            )
            self.assertFalse(Chapter.objects.filter(pk=chapter1.pk).exists())
            rev_url = reverse(
                "admin:testapp_book_revision", args=(book1.pk, v_book_v1.pk)
            )
            self.assertEqual(self.client.get(rev_url).status_code, 403)
            self.assertEqual(self.client.post(rev_url, {}).status_code, 403)

    def test_shared_vs_unknown_and_shared_relation_refusal(self):
        import reversion
        from reversion.models import Version

        VersionOwnership, _, _, _ = get_ownership_models()
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        self._grant_book_and_chapter_perms(admin1)

        shared_shelf = Shelf.objects.create(name="shared-shelf", organization=None)
        org2_shelf = Shelf.objects.create(name="org2-shelf", organization=org2)
        book1 = Book.objects.create(
            name="book1", author="Alice", organization=org1, shelf=org2_shelf
        )
        with reversion.create_revision():
            shared_shelf.save()
        with reversion.create_revision():
            book1.save()
        v_shared = Version.objects.get_for_object(shared_shelf).first()
        v_book_with_org2_shelf = Version.objects.get_for_object(book1).first()

        # Shared object gets SCOPE_SHARED (distinct from SCOPE_UNKNOWN), superuser-only
        shared_ownership = VersionOwnership.objects.get(version_id=v_shared.pk)
        self.assertEqual(shared_ownership.scope, VersionOwnership.SCOPE_SHARED)
        self.client.force_login(admin1)
        self.assertEqual(
            self.client.get(
                reverse(
                    "admin:testapp_shelf_revision", args=(shared_shelf.pk, v_shared.pk)
                )
            ).status_code,
            403,
        )

        # Restoring book1 pointing to org2_shelf must be refused for admin1
        Book.objects.filter(pk=book1.pk).update(shelf=shared_shelf)
        rev_url = reverse(
            "admin:testapp_book_revision",
            args=(book1.pk, v_book_with_org2_shelf.pk),
        )
        self.assertEqual(self.client.get(rev_url).status_code, 403)
        self.assertEqual(self.client.post(rev_url, {}).status_code, 403)
        book1.refresh_from_db()
        self.assertEqual(book1.shelf_id, shared_shelf.pk)

        # Deleting org2_shelf after the version was saved still blocks admin1
        org2_shelf.delete()
        self.assertEqual(self.client.get(rev_url).status_code, 403)
        self.assertEqual(self.client.post(rev_url, {}).status_code, 403)

        # Deleting org1_shelf still allows admin1 to preview its own org1 book version
        org1_shelf = Shelf.objects.create(name="org1-shelf", organization=org1)
        book_org1_shelf = Book.objects.create(
            name="book-org1-shelf",
            author="Alice",
            organization=org1,
            shelf=org1_shelf,
        )
        with reversion.create_revision():
            book_org1_shelf.save()
        v_book_org1_shelf = Version.objects.get_for_object(book_org1_shelf).first()
        Book.objects.filter(pk=book_org1_shelf.pk).update(shelf=shared_shelf)
        org1_shelf.delete()
        self.assertEqual(
            self.client.get(
                reverse(
                    "admin:testapp_book_revision",
                    args=(book_org1_shelf.pk, v_book_org1_shelf.pk),
                )
            ).status_code,
            200,
        )

        # Without DeletionRecord, deleted-relation checks fall back to VersionOwnership
        _, _, DeletionRecord, _ = get_ownership_models()
        DeletionRecord.objects.all().delete()
        self.assertEqual(self.client.get(rev_url).status_code, 403)

        # ManyToMany multitenant_shared_relations enforces ownership on each tag
        for codename in ("view_shelf", "change_shelf"):
            admin1.user_permissions.add(Permission.objects.get(codename=codename))
        shared_tag = Tag.objects.create(name="shared-tag", organization=None)
        org2_tag = Tag.objects.create(name="org2-tag", organization=org2)
        org1_shelf2 = Shelf.objects.create(name="org1-shelf2", organization=org1)
        org1_shelf2.tags.add(shared_tag, org2_tag)
        with reversion.create_revision():
            org1_shelf2.save()
        v_shelf_m2m = Version.objects.get_for_object(org1_shelf2).first()
        self.assertEqual(
            self.client.get(
                reverse(
                    "admin:testapp_shelf_revision",
                    args=(org1_shelf2.pk, v_shelf_m2m.pk),
                )
            ).status_code,
            403,
        )
        org1_shelf2.tags.set([shared_tag])
        with reversion.create_revision():
            org1_shelf2.save()
        v_shelf_shared_m2m = Version.objects.get_for_object(org1_shelf2).first()
        self.assertEqual(
            self.client.get(
                reverse(
                    "admin:testapp_shelf_revision",
                    args=(org1_shelf2.pk, v_shelf_shared_m2m.pk),
                )
            ).status_code,
            200,
        )

    def test_data_migration_over_20_versions_deleted_parent_and_unknown_history(self):
        import reversion
        from reversion.models import Version

        VersionOwnership, _, _, _ = get_ownership_models()
        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        admin2 = self._create_administrator(
            [org2], username="admin2", email="admin2@test.com"
        )
        self._grant_book_and_chapter_perms(admin1)
        self._grant_book_and_chapter_perms(admin2)

        t0 = timezone.now() - timedelta(days=5)
        with freeze_time(t0) as frozen:
            book_deleted = Book.objects.create(
                name="deleted-book", author="Alice", organization=org1
            )
            with reversion.create_revision():
                book_deleted.save()

            chapter_deleted = Chapter.objects.create(
                name="deleted-chapter", book=book_deleted
            )
            # Create > 20 versions
            for idx in range(25):
                frozen.tick(delta=timedelta(minutes=1))
                with reversion.create_revision():
                    chapter_deleted.name = f"chap-v{idx}"
                    chapter_deleted.save()

            # Move book_deleted to org2 later and save another chapter version
            frozen.tick(delta=timedelta(minutes=1))
            with reversion.create_revision():
                book_deleted.organization = org2
                book_deleted.save()
            frozen.tick(delta=timedelta(minutes=1))
            with reversion.create_revision():
                chapter_deleted.name = "chap-after-move"
                chapter_deleted.save()

            # Delete both chapter and book
            chapter_deleted_pk = str(chapter_deleted.pk)
            chapter_deleted.delete()
            book_deleted.delete()

            # Create a chapter whose parent book has NO saved version history
            unversioned_book = Book.objects.create(
                name="unversioned-book", author="Bob", organization=org2
            )
            orphan_chapter = Chapter.objects.create(
                name="orphan-chapter", book=unversioned_book
            )
            with reversion.create_revision():
                orphan_chapter.save()
            v_orphan = Version.objects.get_for_object(orphan_chapter).first()
            orphan_chapter.delete()

        # Simulate pre-upgrade state by clearing VersionOwnership, then run migration
        total_versions = Version.objects.count()
        self.assertGreater(total_versions, 25)
        VersionOwnership.objects.all().delete()
        populate_version_ownership(
            apps, SimpleNamespace(connection=connection), batch_size=7
        )

        self.assertEqual(Version.objects.count(), total_versions)
        self.assertEqual(VersionOwnership.objects.count(), total_versions)

        # Earlier chapter versions belong to org1 (not org2!)
        v_chap_early = (
            Version.objects.get_for_object_reference(Chapter, chapter_deleted_pk)
            .order_by("pk")
            .first()
        )
        early_ownership = VersionOwnership.objects.get(version_id=v_chap_early.pk)
        self.assertEqual(early_ownership.scope, VersionOwnership.SCOPE_ORGANIZATION)
        self.assertEqual(
            list(
                early_ownership.organizations.values_list("organization_id", flat=True)
            ),
            [str(org1.pk)],
        )

        # Latest chapter version after move belongs to org2
        v_chap_latest = Version.objects.get_for_object_reference(
            Chapter, chapter_deleted_pk
        ).first()
        latest_ownership = VersionOwnership.objects.get(version_id=v_chap_latest.pk)
        self.assertEqual(
            list(
                latest_ownership.organizations.values_list("organization_id", flat=True)
            ),
            [str(org2.pk)],
        )

        # Orphan chapter without parent history stays SCOPE_UNKNOWN and is retained
        orphan_ownership = VersionOwnership.objects.get(version_id=v_orphan.pk)
        self.assertEqual(orphan_ownership.scope, VersionOwnership.SCOPE_UNKNOWN)
        self.assertTrue(Version.objects.filter(pk=v_orphan.pk).exists())

        # Admin1 and Admin2 cannot access SCOPE_UNKNOWN orphan version; superuser can
        self.client.force_login(admin2)
        self.assertEqual(
            self.client.get(
                reverse("admin:testapp_chapter_recover", args=(v_orphan.pk,))
            ).status_code,
            403,
        )
        superuser = self._create_admin()
        self.client.force_login(superuser)
        self.assertEqual(
            self.client.get(
                reverse("admin:testapp_chapter_recover", args=(v_orphan.pk,))
            ).status_code,
            200,
        )

    def test_baseadmin_mro_and_live_parent_move_and_view_only_delete_side_effect(self):
        import reversion
        from django.core.exceptions import PermissionDenied
        from reversion.admin import VersionAdmin
        from reversion.models import Version

        org1 = self._create_org(name="org1")
        org2 = self._create_org(name="org2")
        admin1 = self._create_administrator(
            [org1], username="admin1", email="admin1@test.com"
        )
        admin2 = self._create_administrator(
            [org2], username="admin2", email="admin2@test.com"
        )
        self._grant_book_and_chapter_perms(admin1)
        self._grant_book_and_chapter_perms(admin2)

        # (BaseAdmin, MultitenantAdminMixin) ordering enforces tenant isolation
        class BaseFirstBookAdmin(BaseAdmin, MultitenantAdminMixin):
            pass

        class CustomMethodBookAdmin(VersionAdmin, MultitenantAdminMixin):
            def recoverlist_view(self, request, extra_context=None):
                return super().recoverlist_view(request, extra_context)

            def recover_view(self, request, version_id, extra_context=None):
                return super().recover_view(request, version_id, extra_context)

            def revision_view(self, request, object_id, version_id, extra_context=None):
                return super().revision_view(
                    request, object_id, version_id, extra_context
                )

            def history_view(self, request, object_id, extra_context=None):
                return super().history_view(request, object_id, extra_context)

        class IntermediateBookAdmin(VersionAdmin):
            def recover_view(self, request, version_id, extra_context=None):
                return super().recover_view(request, version_id, extra_context)

        class DerivedBookAdmin(IntermediateBookAdmin, MultitenantAdminMixin):
            pass

        org2_book = Book.objects.create(
            name="org2-secret-book", author="Bob", organization=org2
        )
        with reversion.create_revision():
            org2_book.save()
        v_org2_book = Version.objects.get_for_object(org2_book).first()
        org2_book.delete()

        rf = RequestFactory()
        req = rf.get("/admin/")
        req.user = admin1
        base_first_admin = BaseFirstBookAdmin(Book, admin.site)
        resp = base_first_admin.recoverlist_view(req)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(b"org2-secret-book", resp.content)
        with self.assertRaises(PermissionDenied):
            base_first_admin.recover_view(req, str(v_org2_book.pk))

        custom_admin = CustomMethodBookAdmin(Book, admin.site)
        with self.assertRaises(PermissionDenied):
            custom_admin.recover_view(req, str(v_org2_book.pk))
        custom_list_resp = custom_admin.recoverlist_view(req)
        self.assertEqual(custom_list_resp.status_code, 200)
        self.assertNotIn(b"org2-secret-book", custom_list_resp.content)
        derived_admin = DerivedBookAdmin(Book, admin.site)
        with self.assertRaises(PermissionDenied):
            derived_admin.recover_view(req, str(v_org2_book.pk))

        org1_book = Book.objects.create(
            name="org1-book-mro", author="Alice", organization=org1
        )
        with reversion.create_revision():
            org1_book.save()
        v_org1_book = Version.objects.get_for_object(org1_book).first()
        self.assertEqual(
            custom_admin.history_view(req, str(org1_book.pk)).status_code, 200
        )
        self.assertEqual(
            custom_admin.revision_view(
                req, str(org1_book.pk), str(v_org1_book.pk)
            ).status_code,
            200,
        )
        org1_book.delete()
        self.assertEqual(
            custom_admin.recover_view(req, str(v_org1_book.pk)).status_code, 200
        )

        # Moving parent outside reversion updates ownership for subsequent versions
        VersionOwnership, _, _, _ = get_ownership_models()
        book_moved = Book.objects.create(
            name="moved-book", author="Alice", organization=org1
        )
        with reversion.create_revision():
            book_moved.save()
        Book.objects.filter(pk=book_moved.pk).update(organization=org2)
        chap_after_move = Chapter.objects.create(name="chap-moved", book=book_moved)
        with reversion.create_revision():
            chap_after_move.save()
        v_chap_moved = Version.objects.get_for_object(chap_after_move).first()
        chap_ownership = VersionOwnership.objects.get(version_id=v_chap_moved.pk)
        self.assertEqual(
            list(
                chap_ownership.organizations.values_list("organization_id", flat=True)
            ),
            [str(org2.pk)],
        )

        # Viewer with view+change Book can open history and revision preview
        viewer = self._create_administrator(
            [org1], username="viewer", email="viewer@test.com"
        )
        for codename in ("view_book", "change_book", "view_chapter", "change_chapter"):
            viewer.user_permissions.add(Permission.objects.get(codename=codename))
        book_v = Book.objects.create(name="book-v", author="Alice", organization=org1)
        with reversion.create_revision():
            book_v.save()
        v_book_old = Version.objects.get_for_object(book_v).first()
        # Add a Chapter after v_book_old while registering Chapter in reversion follow
        chap_v = Chapter.objects.create(name="chap-v", book=book_v)
        with reversion.create_revision():
            book_v.name = "book-v2"
            book_v.save()
            chap_v.save()
        # Verify history and preview succeed with view+change permissions
        self.client.force_login(viewer)
        with self.assertNumQueries(25):
            hist_resp = self.client.get(
                reverse("admin:testapp_book_history", args=(book_v.pk,))
            )
        self.assertEqual(hist_resp.status_code, 200)
        rev_url = reverse(
            "admin:testapp_book_revision", args=(book_v.pk, v_book_old.pk)
        )
        self.assertEqual(self.client.get(rev_url).status_code, 200)

        # Admin1 (with add+change+delete) sees org1 deleted chapters within query budget
        chap_del = Chapter.objects.create(name="chap-del", book=book_v)
        with reversion.create_revision():
            chap_del.save()
        chap_del.delete()
        self.client.force_login(admin1)
        with self.assertNumQueries(23):
            rec_list = self.client.get(reverse("admin:testapp_chapter_recoverlist"))
        self.assertEqual(rec_list.status_code, 200)
        self.assertContains(rec_list, "chap-del")

        # Historical StateApps migration execution works cleanly
        executor = MigrationExecutor(connection)
        state_apps = executor.loader.project_state(
            executor.loader.graph.leaf_nodes()
        ).apps
        VersionOwnership.objects.all().delete()
        populate_version_ownership(
            state_apps, SimpleNamespace(connection=connection), batch_size=20
        )
        self.assertEqual(VersionOwnership.objects.count(), Version.objects.count())
