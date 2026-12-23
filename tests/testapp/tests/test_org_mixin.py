try:
    from django.core.exceptions import NotUpdated
except ImportError:
    from django.db import DatabaseError as NotUpdated

from django.db import models, transaction
from django.test import TestCase

from openwisp_users.signals import organization_changed
from openwisp_users.tests.utils import TestOrganizationMixin
from openwisp_utils.tests import catch_signal

from ..models import Book, Template


class TestOrganizationChangedSignal(TestOrganizationMixin, TestCase):
    def setUp(self):
        self.org1 = self._create_org(name="org1")
        self.org2 = self._create_org(name="org2")

    def _create_book(self, organization=None, **kwargs):
        return Book.objects.create(
            name="book",
            author="author",
            organization=organization or self.org1,
            **kwargs,
        )

    def _assert_signal_called(self, handler, instance, old_id, new_id, sender=None):
        handler.assert_called_once_with(
            signal=organization_changed,
            sender=sender or type(instance),
            instance=instance,
            old_organization_id=old_id,
            organization_id=new_id,
        )

    def test_initial_organization_id_tracking(self):
        with self.subTest("loaded from database"):
            book = self._create_book()
            self.assertEqual(book._initial_organization_id, self.org1.pk)
            loaded = Book.objects.get(pk=book.pk)
            self.assertEqual(loaded._initial_organization_id, self.org1.pk)

        with self.subTest("refresh_from_db updates snapshot for refreshed fields"):
            book = self._create_book()
            Book.objects.filter(pk=book.pk).update(organization=self.org2)
            with catch_signal(organization_changed) as handler:
                book.refresh_from_db()
            handler.assert_not_called()
            self.assertEqual(book.organization_id, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)
            Book.objects.filter(pk=book.pk).update(organization=self.org1)
            book.refresh_from_db(fields=["name"])
            self.assertEqual(book.organization_id, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)
            book.refresh_from_db(fields=["organization"])
            self.assertEqual(book.organization_id, self.org1.pk)
            self.assertEqual(book._initial_organization_id, self.org1.pk)
            Book.objects.filter(pk=book.pk).update(organization=self.org2)
            book.refresh_from_db(fields=["organization_id"])
            self.assertEqual(book.organization_id, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)

        with self.subTest("deferred organization"):
            book = self._create_book()
            deferred = Book.objects.only("name").get(pk=book.pk)
            self.assertIs(deferred._initial_organization_id, models.DEFERRED)
            with catch_signal(organization_changed) as handler:
                deferred.refresh_from_db(fields=["name"])
            handler.assert_not_called()
            self.assertIs(deferred._initial_organization_id, models.DEFERRED)
            self.assertEqual(deferred.organization_id, self.org1.pk)
            self.assertEqual(deferred._initial_organization_id, self.org1.pk)
            deferred.organization = self.org2
            with catch_signal(organization_changed) as handler:
                deferred.save()
            self._assert_signal_called(handler, deferred, self.org1.pk, self.org2.pk)

    def test_organization_changed_signal(self):
        with self.subTest("organization changed"):
            book = self._create_book()
            with catch_signal(organization_changed) as handler:
                book.organization = self.org2
                book.save()
            self._assert_signal_called(handler, book, self.org1.pk, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)
            book.refresh_from_db()
            self.assertEqual(book.organization_id, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)

        with self.subTest("new object"):
            with catch_signal(organization_changed) as handler:
                book = self._create_book()
                self.assertEqual(book._initial_organization_id, self.org1.pk)
            handler.assert_not_called()

        with self.subTest("unchanged organization"):
            book = self._create_book()
            with catch_signal(organization_changed) as handler:
                book.name = "renamed"
                book.save()
            handler.assert_not_called()

        with self.subTest("ShareableOrgMixin assigns organization"):
            template = Template.objects.create(name="template")
            self.assertIsNone(template._initial_organization_id)
            with catch_signal(organization_changed) as handler:
                template.organization = self.org1
                template.save()
            self._assert_signal_called(handler, template, None, self.org1.pk)

        with self.subTest("ShareableOrgMixin changes organization"):
            template = Template.objects.create(name="template", organization=self.org1)
            with catch_signal(organization_changed) as handler:
                template.organization = self.org2
                template.save()
            self._assert_signal_called(handler, template, self.org1.pk, self.org2.pk)

        with self.subTest("ShareableOrgMixin clears organization"):
            template = Template.objects.create(name="template", organization=self.org2)
            with catch_signal(organization_changed) as handler:
                template.organization = None
                template.save()
            self._assert_signal_called(handler, template, self.org2.pk, None)

        with self.subTest("update_fields excludes organization"):
            book = self._create_book()
            book.organization = self.org2
            with catch_signal(organization_changed) as handler:
                book.save(update_fields=["name"])
            handler.assert_not_called()
            self.assertEqual(book._initial_organization_id, self.org1.pk)

        with self.subTest("update_fields with relation name"):
            book = self._create_book()
            book.organization = self.org2
            with catch_signal(organization_changed) as handler:
                book.save(update_fields=["organization"])
            self._assert_signal_called(handler, book, self.org1.pk, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)

        with self.subTest("update_fields with attname"):
            book = self._create_book()
            book.organization = self.org2
            with catch_signal(organization_changed) as handler:
                book.save(update_fields=("organization_id", "name"))
            self._assert_signal_called(handler, book, self.org1.pk, self.org2.pk)
            self.assertEqual(book._initial_organization_id, self.org2.pk)

        with self.subTest("empty update_fields"):
            book = self._create_book()
            book.organization = self.org2
            with catch_signal(organization_changed) as handler:
                book.save(update_fields=[])
            handler.assert_not_called()
            self.assertEqual(book._initial_organization_id, self.org1.pk)

        with self.subTest("proxy model uses concrete model as sender"):

            class BookProxy(Book):
                class Meta:
                    proxy = True
                    app_label = "testapp"

            book = BookProxy.objects.create(
                name="book", author="author", organization=self.org1
            )
            with catch_signal(organization_changed) as handler:
                book.organization = self.org2
                book.save()
            self._assert_signal_called(
                handler, book, self.org1.pk, self.org2.pk, sender=Book
            )

        with self.subTest("failed save"):
            book = self._create_book()
            Book.objects.filter(pk=book.pk).delete()
            book.organization = self.org2
            with catch_signal(organization_changed) as handler:
                with self.assertRaises(NotUpdated):
                    book.save(update_fields=["organization"])
            handler.assert_not_called()
            self.assertEqual(book._initial_organization_id, self.org1.pk)

    def test_signal_is_emitted_synchronously_in_transaction(self):
        book = self._create_book()
        book.organization = self.org2
        seen_organization_ids = []

        def receiver(sender, instance, **kwargs):
            seen_organization_ids.append(
                Book.objects.get(pk=instance.pk).organization_id
            )
            raise RuntimeError("rollback")

        organization_changed.connect(receiver, sender=Book)
        try:
            with self.assertRaisesMessage(RuntimeError, "rollback"):
                with transaction.atomic():
                    book.save()
        finally:
            organization_changed.disconnect(receiver, sender=Book)
        self.assertEqual(seen_organization_ids, [self.org2.pk])
        self.assertEqual(book._initial_organization_id, self.org1.pk)
        book.refresh_from_db()
        self.assertEqual(book.organization_id, self.org1.pk)
