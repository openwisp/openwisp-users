"""
mixins used by other openwisp components to implement multi-tenancy
"""

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext_lazy
from swapper import get_model_name

from .signals import organization_changed


class ValidateOrgMixin(object):
    """
    - implements ``_validate_org_relation`` method
    """

    def _validate_org_relation(self, rel, field_error="organization"):
        """
        if the relation is owned by a specific organization
        this object must be related to the same organization
        """
        # avoid exceptions caused by the relation not being set
        if not hasattr(self, rel):
            return
        rel = getattr(self, rel)
        if (
            rel
            and rel.organization_id
            and str(self.organization_id) != str(rel.organization_id)
        ):
            message = _(
                "Please ensure that the organization of this {object_label} "
                "and the organization of the related {related_object_label} match."
            )
            message = message.format(
                object_label=self._meta.verbose_name,
                related_object_label=rel._meta.verbose_name,
            )
            raise ValidationError({field_error: message})

    def _validate_org_reverse_relation(self, rel_name, field_error="organization"):
        """
        prevents changing organization for existing objects
        which have relations specified by ``rel_name`` pointing to them,
        in order to prevent inconsistencies
        (relations belonging to different organizations)
        """
        # do nothing on new objects, because they
        # cannot have relations pointing to them
        if self._state.adding:
            return
        old_self = self.__class__.objects.get(pk=self.pk)
        old_org = old_self.organization
        # org hasn't been changed, everything ok
        if old_org == self.organization:
            return
        rel = getattr(self, rel_name)
        count = rel.count()
        if count:
            rel_meta = rel.model._meta
            related_label = (
                rel_meta.verbose_name if count == 1 else rel_meta.verbose_name_plural
            )
            message = ngettext_lazy(
                "The organization of this {object_label} cannot be changed "
                "because {count} {related_object_label} is still related to it",
                "The organization of this {object_label} cannot be changed "
                "because {count} {related_object_label} are still related to it",
                count,
            )
            message = message.format(
                count=count,
                object_label=self._meta.verbose_name,
                related_object_label=related_label,
            )
            raise ValidationError({field_error: message})


class OrgMixin(ValidateOrgMixin, models.Model):
    """
    - adds a ``ForeignKey`` field to the ``Organization`` model
      (the relation cannot be NULL)
    - implements ``_validate_org_relation`` method
    - emits ``organization_changed`` when the organization changes
    """

    organization = models.ForeignKey(
        get_model_name("openwisp_users", "Organization"),
        verbose_name=_("organization"),
        on_delete=models.CASCADE,
    )

    class Meta:
        abstract = True

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        org_field = cls._meta.get_field("organization")
        if org_field.attname in field_names:
            instance._initial_organization_id = getattr(instance, org_field.attname)
        else:
            instance._initial_organization_id = models.DEFERRED
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        if fields is not None:
            fields = set(fields)
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        org_field = self._meta.get_field("organization")
        org_refreshed = fields is None or bool(
            fields.intersection((org_field.name, org_field.attname))
        )
        if org_refreshed and org_field.attname not in self.get_deferred_fields():
            self._initial_organization_id = getattr(self, org_field.attname)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = tuple(update_fields)
            kwargs["update_fields"] = update_fields
            if not update_fields:
                return super().save(*args, **kwargs)
        org_field = self._meta.get_field("organization")
        if update_fields is None:
            org_saved = org_field.attname not in self.get_deferred_fields()
        else:
            org_saved = (
                org_field.name in update_fields or org_field.attname in update_fields
            )
        state_adding = self._state.adding
        old_org_id = getattr(self, "_initial_organization_id", models.DEFERRED)
        result = super().save(*args, **kwargs)
        if not org_saved:
            return result
        new_org_id = getattr(self, org_field.attname)
        if (
            not state_adding
            and old_org_id is not models.DEFERRED
            and str(old_org_id) != str(new_org_id)
        ):
            organization_changed.send(
                sender=self._meta.concrete_model,
                instance=self,
                old_organization_id=old_org_id,
                organization_id=new_org_id,
            )
        self._initial_organization_id = new_org_id
        return result


class ShareableOrgMixin(OrgMixin):
    """
    like ``OrgMixin``, but the relation can be NULL, in which
    case it means that the object can be shared between multiple organizations
    """

    class Meta:
        abstract = True


_org_field = ShareableOrgMixin._meta.get_field("organization")
_org_field.blank = True
_org_field.null = True
