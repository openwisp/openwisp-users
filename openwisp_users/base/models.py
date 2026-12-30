import logging
import uuid
from smtplib import SMTPException

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import AbstractUser as BaseUser
from django.contrib.auth.models import UserManager as BaseUserManager
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import OuterRef, Subquery
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.functional import cached_property
from django.utils.timezone import localdate, timedelta
from django.utils.translation import gettext_lazy as _
from phonenumber_field.modelfields import PhoneNumberField
from rest_framework.authtoken.models import Token
from swapper import load_model

from openwisp_utils.admin_theme.email import send_email

from .. import settings as app_settings
from ..signals import user_is_active_changed
from ..utils import throttle_email_batch

logger = logging.getLogger(__name__)


class UserManager(BaseUserManager):
    def _create_user(self, *args, **kwargs):
        """
        adds automatic email address object creation to django
        management commands "create_user" and "create_superuser"
        """
        user = super()._create_user(*args, **kwargs)
        self._create_email(user)
        return user

    def _create_email(self, user):
        """
        creates verified and primary email address objects
        """
        if user.email:
            set_primary = (
                EmailAddress.objects.filter(user=user, primary=True).count() == 0
            )
            email = EmailAddress.objects.create(
                user=user, email=user.email, verified=True
            )
            if set_primary:
                email.set_as_primary()


class AbstractUser(BaseUser):
    """
    OpenWISP User model
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email address"), unique=True, blank=True, null=True)
    bio = models.TextField(_("bio"), blank=True)
    url = models.URLField(_("URL"), blank=True)
    company = models.CharField(_("company"), max_length=30, blank=True)
    location = models.CharField(_("location"), max_length=256, blank=True)
    phone_number = PhoneNumberField(
        _("phone number"), unique=True, blank=True, null=True
    )
    birth_date = models.DateField(_("birth date"), blank=True, null=True)
    notes = models.TextField(
        _("notes"), help_text=_("notes for internal usage"), blank=True
    )
    language = models.CharField(
        max_length=8,
        choices=settings.LANGUAGES,
        default=settings.LANGUAGE_CODE,
    )
    password_updated = models.DateField(_("password updated"), blank=True, null=True)
    # A user can only have one Token at a time. Storing this flag on the user avoids
    # introducing a companion model for Token, keeping the implementation simpler and
    # eliminating additional queries to determine whether the token is password-based.
    # Token authentication may outlive the session that established it.
    password_based_token = models.BooleanField(
        _("password based token"),
        blank=True,
        null=True,
        default=None,
        help_text=_(
            "Indicates whether the last authentication token was obtained"
            " using the local password. When false, the token came from an"
            " external method (eg: SSO, SAML) and password expiration is"
            " not enforced for it. None means no token has been issued for"
            " this user since this feature was introduced."
        ),
    )
    expiration_date = models.DateField(
        _("expiration date"),
        blank=True,
        null=True,
        help_text=_(
            "If set, the account will be deactivated after this date passes and the"
            " user will no longer be able to log in."
        ),
    )

    objects = UserManager()

    class Meta(BaseUser.Meta):
        abstract = True
        indexes = [
            models.Index(fields=["id", "email"], name="user_id_email_idx"),
            models.Index(
                fields=["is_active", "expiration_date"],
                name="user_active_expiry_idx",
            ),
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Track the loaded is_active value so saves can detect a transition
        # without querying the database. Deferred instances keep None as a
        # marker for "unknown"; see _get_db_is_active.
        # _initial_is_active is updated only after the transaction commits so
        # a rolled-back save does not hide a subsequent retry on the same
        # instance.
        self._initial_is_active = self._loaded_is_active()
        self._send_is_active_changed = False

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if (
            fields is None or "is_active" in fields
        ) and not self._send_is_active_changed:
            self._initial_is_active = self._loaded_is_active()
            self.__dict__.pop("_pending_is_active", None)

    def save(
        self, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        created = self._state.adding
        db = using or self._state.db
        if update_fields is not None:
            update_fields = frozenset(update_fields)
        persists_is_active = update_fields is None or "is_active" in update_fields
        previous_is_active = getattr(self, "_initial_is_active", None)
        if not created and persists_is_active and previous_is_active is None:
            # is_active was deferred when this instance was loaded, so its
            # previous value is unknown. Fetch it now, before saving. This
            # extra query only happens in this case, not on ordinary saves
            # of fully loaded users.
            previous_is_active = self._get_db_is_active(using=db)
            self._initial_is_active = previous_is_active
        super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        if created:
            self._initial_is_active = self._loaded_is_active()
            return
        if not persists_is_active:
            # The database value did not change, so keep tracking it as the
            # previous value. A later save that persists is_active can then
            # still detect the transition.
            return
        new_is_active = bool(self.is_active)
        # A post_save receiver may have saved this instance and already emitted.
        baseline = self._initial_is_active
        if baseline is None:
            baseline = previous_is_active
        if baseline is not None and new_is_active != baseline:
            self._send_is_active_changed = True
            self._pending_is_active = new_is_active
            # Register on each qualifying save so a retry after a rolled-back
            # transaction still schedules a callback. _emit_is_active_changed
            # resets the flag on first execution so only one signal is sent.
            transaction.on_commit(self._emit_is_active_changed, using=db)
        else:
            self._send_is_active_changed = False
            self.__dict__.pop("_pending_is_active", None)

    def _emit_is_active_changed(self):
        if not self._send_is_active_changed:
            return
        is_active = self._pending_is_active
        self._send_is_active_changed = False
        self.__dict__.pop("_pending_is_active", None)
        self._initial_is_active = is_active
        user_is_active_changed.send(
            sender=self.__class__,
            instance=self,
            is_active=is_active,
        )

    def _loaded_is_active(self):
        if "is_active" in self.get_deferred_fields():
            return None
        return bool(self.is_active)

    def _get_db_is_active(self, using=None):
        try:
            user = (
                self._meta.model.objects.using(using).only("is_active").get(pk=self.pk)
            )
        except self._meta.model.DoesNotExist:
            return None
        return bool(user.is_active)

    @classmethod
    def emit_user_is_active_changed(cls, user_pks, is_active, using=None):
        """
        Schedule ``user_is_active_changed`` for after the transaction commits.

        ``user_pks`` is a collection of primary keys so bulk operations do not
        retain full model instances in memory until commit. ``using`` selects
        the database whose transaction the callback waits for.
        """
        user_pks = list(user_pks)
        if not user_pks:
            return

        def _dispatch():
            queryset = (
                cls.objects.using(using)
                .filter(pk__in=user_pks)
                .iterator(chunk_size=1000)
            )
            for user in queryset:
                user.is_active = is_active
                user._initial_is_active = is_active
                user_is_active_changed.send(
                    sender=user.__class__, instance=user, is_active=is_active
                )

        transaction.on_commit(_dispatch, using=using)

    @staticmethod
    def _get_pk(obj):
        """meant for internal usage only"""
        if isinstance(obj, (uuid.UUID, str)):
            pk = obj
        elif isinstance(obj, BaseOrganization):
            pk = obj.pk
        elif obj is None:
            return None
        else:
            raise ValueError("expected UUID, str or Organization instance")
        return str(pk)

    def set_password(self, *args, **kwargs):
        self.password_updated = localdate()
        return super().set_password(*args, **kwargs)

    def has_password_expired(self):
        if not self.has_usable_password() or self.password_updated is None:
            return False
        if self.is_staff and app_settings.STAFF_USER_PASSWORD_EXPIRATION:
            expiry_date = self.password_updated + timezone.timedelta(
                days=app_settings.STAFF_USER_PASSWORD_EXPIRATION
            )
        elif app_settings.USER_PASSWORD_EXPIRATION:
            expiry_date = self.password_updated + timezone.timedelta(
                days=app_settings.USER_PASSWORD_EXPIRATION
            )
        else:
            return False
        return expiry_date < localdate()

    def is_member(self, organization):
        return self._get_pk(organization) in self.organizations_dict

    def is_manager(self, organization):
        org_dict = self.organizations_dict.get(self._get_pk(organization))
        return org_dict is not None and (org_dict["is_admin"] or org_dict["is_owner"])

    def is_owner(self, organization):
        org_dict = self.organizations_dict.get(self._get_pk(organization))
        return org_dict is not None and org_dict["is_owner"]

    @cached_property
    def is_owner_of_any_organization(self):
        OrganizationOwner = load_model("openwisp_users", "OrganizationOwner")
        # Query ownership directly because organizations_dict excludes inactive
        # organizations, which can still have owners.
        return OrganizationOwner.objects.filter(organization_user__user=self).exists()

    @property
    def organizations_dict(self):
        """
        Returns a dictionary which represents the organizations which
        the user is member of, or which the user manages or owns.
        """
        cache_key = "user_{}_organizations".format(self.pk)
        organizations = cache.get(cache_key)
        if organizations is not None:
            return organizations

        manager = load_model("openwisp_users", "OrganizationUser").objects
        org_users = manager.filter(
            user=self, organization__is_active=True
        ).select_related("organization", "organizationowner")

        organizations = {}
        for org_user in org_users:
            org = org_user.organization
            org_id = str(org.pk)
            organizations[org_id] = {
                "is_admin": org_user.is_admin,
                "is_owner": hasattr(org_user, "organizationowner"),
            }

        cache.set(cache_key, organizations, 86400 * 2)  # Cache for two days
        return organizations

    def __get_orgs(self, attribute):
        org_list = []
        for org_pk, options in self.organizations_dict.items():
            if options[attribute]:
                org_list.append(org_pk)
        return org_list

    @cached_property
    def organizations_managed(self):
        return self.__get_orgs("is_admin")

    @cached_property
    def organizations_owned(self):
        return self.__get_orgs("is_owner")

    def clean(self):
        if self.email == "":
            self.email = None
        if self.phone_number == "":
            self.phone_number = None
        if (
            self.email
            and self._meta.model.objects.filter(email__iexact=self.email)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError(
                {"email": _("User with this Email address already exists.")}
            )
        self._validate_expiration()

    def _validate_expiration(self):
        """
        * Prevent setting the expiration date in the past
        * Prevent reactivating users with a past expiration date
          (requires setting a new date or clearing it)
        """
        if not self.expiration_date:
            return
        today = localdate()
        is_past_expiration = self.expiration_date < today
        previous_state = None
        needs_previous_state = not self._state.adding and is_past_expiration
        if needs_previous_state:
            previous_state = (
                self._meta.model.objects.filter(pk=self.pk)
                .only("is_active", "expiration_date")
                .first()
            )
        # Prevent setting a past expiration date, but allow keeping an
        # already expired date unchanged while updating other fields.
        if is_past_expiration:
            db_expiration_date = None
            if previous_state:
                db_expiration_date = previous_state.expiration_date
            if self._state.adding or db_expiration_date != self.expiration_date:
                raise ValidationError(
                    {"expiration_date": _("Expiration date cannot be in the past.")}
                )
        if (
            previous_state
            and not previous_state.is_active
            and self.is_active
            and is_past_expiration
        ):
            raise ValidationError(
                {
                    "is_active": _(
                        "Cannot activate an expired account. Clear or extend the"
                        " expiration date first."
                    )
                }
            )

    def _invalidate_user_organizations_dict(self):
        """
        Invalidate the organizations cache of the user
        """
        cache.delete(f"user_{self.pk}_organizations")
        try:
            del self.organizations_managed
        except AttributeError:
            pass
        try:
            del self.organizations_owned
        except AttributeError:
            pass

    @classmethod
    def deactivate_expired_users(cls):
        """
        Deactivate users whose expiration_date is in the past.

        Selected rows are locked with ``select_for_update`` inside an atomic
        block so concurrent runs (or admin edits) cannot race with the
        per-user save. Each user is saved individually with
        ``update_fields=["is_active"]`` so post-save hooks still fire for
        consumers that rely on them. Returns the number of users deactivated.

        Emails are sent (outside the transaction) only to affected users
        with a verified email address; all active users whose expiration
        date is in the past are deactivated regardless of verification
        status.
        """
        expiry_date = localdate()
        deactivated_user_ids = []
        with transaction.atomic():
            users_to_deactivate = (
                cls.objects.filter(
                    is_active=True,
                    expiration_date__lt=expiry_date,
                )
                .only("id", "is_active")
                .select_for_update()
            )
            for user in users_to_deactivate.iterator():
                user.is_active = False
                user.save(update_fields=["is_active"])
                deactivated_user_ids.append(user.pk)

        if not deactivated_user_ids:
            return 0

        count = len(deactivated_user_ids)
        users = (
            cls.objects.filter(
                id__in=deactivated_user_ids,
                emailaddress__verified=True,
            )
            .annotate(
                verified_email=Subquery(cls._verified_email_subquery()),
            )
            .distinct()
            .only(
                "id",
                "email",
                "username",
                "language",
                "expiration_date",
            )
            .iterator()
        )
        email_count = 0
        for user in users:
            with translation.override(user.language):
                try:
                    send_email(
                        subject=_("Your account has been deactivated"),
                        body_text=render_to_string(
                            "account/email/account_expired_message.txt",
                            context={
                                "username": user.username,
                                "expiration_date": user.expiration_date,
                            },
                        ).strip(),
                        body_html=render_to_string(
                            "account/email/account_expired_message.html",
                            context={
                                "username": user.username,
                                "expiration_date": user.expiration_date,
                            },
                        ).strip(),
                        recipients=[user.verified_email],
                    )
                except (SMTPException, ConnectionError, OSError):
                    logger.exception(
                        "Error sending deactivation email to user %s",
                        getattr(user, "pk", None),
                    )
            email_count += 1
            throttle_email_batch(email_count)

        return count

    @staticmethod
    def _verified_email_subquery():
        return (
            EmailAddress.objects.filter(
                user=OuterRef("pk"),
                verified=True,
            )
            .order_by("-primary", "id")
            .values("email")[:1]
        )

    @classmethod
    def expiration_reminder_email(cls):
        """
        Send reminder emails to users whose accounts will expire soon.

        This method checks for active users with a verified email whose
        expiration_date equals today + USER_EXPIRATION_WARNING_DAYS and
        sends a localized reminder email.

        Only users with a verified email address receive reminders.
        """
        reminder_days = app_settings.USER_EXPIRATION_WARNING_DAYS
        if reminder_days <= 0:
            return 0

        reminder_date = localdate() + timedelta(days=reminder_days)
        qs = (
            cls.objects.filter(
                is_active=True,
                expiration_date=reminder_date,
                emailaddress__verified=True,
            )
            .annotate(
                verified_email=Subquery(cls._verified_email_subquery()),
            )
            .distinct()
            .only(
                "id",
                "email",
                "username",
                "language",
                "expiration_date",
            )
        )
        count = qs.count()
        email_count = 0
        for user in qs.iterator():
            with translation.override(user.language):
                try:
                    send_email(
                        subject=_("Action Required: Account Expiration Notice"),
                        body_text=render_to_string(
                            "account/email/account_expiration_reminder_message.txt",
                            context={
                                "username": user.username,
                                "expiration_date": user.expiration_date,
                                "days_remaining": reminder_days,
                            },
                        ).strip(),
                        body_html=render_to_string(
                            "account/email/account_expiration_reminder_message.html",
                            context={
                                "username": user.username,
                                "expiration_date": user.expiration_date,
                                "days_remaining": reminder_days,
                            },
                        ).strip(),
                        recipients=[user.verified_email],
                    )
                except (SMTPException, ConnectionError, OSError):
                    logger.exception(
                        "Error sending expiration reminder email to user %s",
                        getattr(user, "pk", None),
                    )
            email_count += 1
            throttle_email_batch(email_count)

        return count


class BaseGroup(object):
    """
    Proxy model used to move ``GroupAdmin``
    under the same app label as the other models
    """

    class Meta:
        proxy = True
        verbose_name = _("group")
        verbose_name_plural = _("groups")


class BaseOrganization(models.Model):
    """
    OpenWISP Organization model
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    description = models.TextField(_("description"), blank=True)
    email = models.EmailField(_("email"), blank=True)
    url = models.URLField(_("URL"), blank=True)

    def __str__(self):
        value = self.name
        if not self.is_active:
            value = "{0} ({1})".format(value, _("disabled"))
        return value

    class Meta:
        abstract = True

    def add_user(self, user, is_admin=False, **kwargs):
        """
        We override this method from the upstream dependency to
        skip the creation of the organization owner, which we perform
        automatically via a signal receiver.
        Without this change, the add_user method would throw IntegrityError.
        """

        if not self.users.all().exists():
            is_admin = True

        OrganizationUser = load_model("openwisp_users", "OrganizationUser")
        return OrganizationUser.objects.create(
            user=user, organization=self, is_admin=is_admin
        )


class BaseOrganizationUser(models.Model):
    """
    OpenWISP OrganizationUser model
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    is_admin = models.BooleanField(_("Organization manager"), default=False)

    class Meta:
        abstract = True

    def clean(self):
        if (
            not self._state.adding
            and self.user.is_owner(self.organization_id)
            and not self.is_admin
        ):
            raise ValidationError(
                _(
                    "%(username)s is the owner of the organization: "
                    "%(organization)s, and cannot be downgraded"
                )
                % {"username": self.user.username, "organization": self.organization}
            )

    @property
    def name(self):
        """
        Returns the connected user's full name or user's username if
        full name method is unavailable (e.g. on a custom user class)
        or if full name is an empty string.
        """
        return self.user.get_full_name() or str(self.user.username)


class BaseOrganizationOwner(models.Model):
    """
    OpenWISP OrganizationOwner model
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    def clean(self):
        if self.organization_user.organization.pk != self.organization.pk:
            raise ValidationError(
                {
                    "organization_user": _(
                        "The selected user is not member of this organization."
                    )
                }
            )

    class Meta:
        abstract = True


class ApiKey(Token):
    """
    Proxy model of the DRF REST Auth Token model. It serves 2 purposes:

    1. Avoid exposing the raw key through DRF's Token.__str__.
    2. Keep API key permissions separate from DRF token permissions, which
        would otherwise let non-superusers view or edit tokens of all users.
    """

    def __str__(self):
        return ""

    class Meta:
        # Bind the proxy to the (possibly swapped) user app, since this
        # module lives in openwisp_users which is not in INSTALLED_APPS
        # when the user model is swapped out.
        app_label = settings.AUTH_USER_MODEL.split(".")[0]
        verbose_name = _("API key")
        verbose_name_plural = _("API keys")
        proxy = True
