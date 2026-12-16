import json
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

import swapper
from django.apps import apps as django_apps
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.exceptions import (
    FieldDoesNotExist,
    ObjectDoesNotExist,
    PermissionDenied,
)
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.db.models.deletion import Collector
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _

from .utils import user_not_allowed_to_change_owner

_actor_stack = ContextVar("openwisp_users_actor_stack", default=())
_pending_deletions = ContextVar("openwisp_users_pending_deletions", default=None)
_pending_deleted_user_pks = ContextVar(
    "openwisp_users_pending_deleted_user_pks", default=None
)

_EXCLUDED_APP_LABELS = frozenset(
    {
        "admin",
        "contenttypes",
        "migrations",
        "reversion",
        "sessions",
    }
)
_EXCLUDED_OWNERSHIP_MODELS = frozenset(
    {
        "deletionorganization",
        "deletionrecord",
        "versionorganization",
        "versionownership",
    }
)
_USER_OWNED_REL_KEYS = frozenset(
    {
        ("account", "emailaddress"),
        ("socialaccount", "socialaccount"),
    }
)


def _get_user_app_label():
    return settings.AUTH_USER_MODEL.split(".")[0]


def get_ownership_models(apps=None):
    registry = apps or django_apps
    app_label = _get_user_app_label()
    return (
        registry.get_model(app_label, "VersionOwnership"),
        registry.get_model(app_label, "VersionOrganization"),
        registry.get_model(app_label, "DeletionRecord"),
        registry.get_model(app_label, "DeletionOrganization"),
    )


def _normalize_actor(user):
    if user is not None and getattr(user, "is_authenticated", False):
        return user
    return None


def get_deletion_actor():
    stack = _actor_stack.get()
    return stack[-1]["actor"] if stack else None


def set_request_deletion_actor(user):
    normalized = _normalize_actor(user)
    if normalized is None:
        return
    stack = _actor_stack.get()
    if stack:
        stack[-1]["actor"] = normalized


def clear_deletion_actor(**kwargs):
    _actor_stack.set(())
    _pending_deletions.set(None)
    _pending_deleted_user_pks.set(None)


@contextmanager
def track_deletion_actor(user):
    stack = _actor_stack.get()
    actor_token = _actor_stack.set(stack + ({"actor": _normalize_actor(user)},))
    pending_token = None
    deleted_token = None
    if not stack:
        pending_token = _pending_deletions.set(None)
        deleted_token = _pending_deleted_user_pks.set(None)
    try:
        yield
    finally:
        _actor_stack.reset(actor_token)
        if pending_token is not None:
            _pending_deletions.reset(pending_token)
        if deleted_token is not None:
            _pending_deleted_user_pks.reset(deleted_token)


def _model_key(model):
    return (model._meta.app_label, model._meta.model_name)


def _resolve_model(app_label, model_name, apps=None):
    if apps is not None:
        try:
            return apps.get_model(app_label, model_name)
        except LookupError:
            pass
    try:
        return django_apps.get_model(app_label, model_name)
    except LookupError:
        return None


def _get_swapped_key(model_name):
    if model_name == "User":
        app_label, name = settings.AUTH_USER_MODEL.split(".", 1)
    else:
        app_label, name = swapper.get_model_name("openwisp_users", model_name).split(
            ".", 1
        )
    return (app_label, name.lower())


def _get_registered_admin(model):
    key = _model_key(model)
    for reg_model, model_admin in admin.site._registry.items():
        if _model_key(reg_model) == key:
            return model_admin
    return None


def _iter_subclasses(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from _iter_subclasses(sub)


def _get_api_org_field(model):
    try:
        from .api.mixins import OrgLookup
        from .api.permissions import ObjectOrganizationMixin
    except Exception:  # pragma: no cover
        return None
    target_key = _model_key(model)
    seen = set()
    for base in (OrgLookup, ObjectOrganizationMixin):
        for view_cls in _iter_subclasses(base):
            if view_cls in seen:
                continue
            seen.add(view_cls)
            org_field = getattr(view_cls, "organization_field", None)
            if not org_field:
                continue
            candidate_model = getattr(view_cls, "model", None)
            if candidate_model is None:
                queryset = getattr(view_cls, "queryset", None)
                if queryset is not None:
                    candidate_model = queryset.model
            if candidate_model is None:
                serializer_cls = getattr(view_cls, "serializer_class", None)
                meta = getattr(serializer_cls, "Meta", None)
                candidate_model = getattr(meta, "model", None)
            if (
                candidate_model is not None
                and _model_key(candidate_model) == target_key
            ):
                return org_field
    return None


def _get_inline_parent_field(model):
    target_key = _model_key(model)
    for reg_model, model_admin in admin.site._registry.items():
        if not any(
            c.__name__ == "MultitenantAdminMixin" for c in type(model_admin).__mro__
        ):
            continue
        for inline in getattr(model_admin, "inlines", ()) or ():
            inline_model = getattr(inline, "model", None)
            if inline_model is None or _model_key(inline_model) != target_key:
                continue
            fk_name = getattr(inline, "fk_name", None)
            if fk_name:
                return fk_name
            for field in inline_model._meta.get_fields():
                if isinstance(
                    field, (models.ForeignKey, models.OneToOneField)
                ) and issubclass(reg_model, field.remote_field.model):
                    return field.name
    return None


def _strip_org_suffix(org_field):
    parts = org_field.split("__")
    if parts[-1] in ("organization", "organization_id") and len(parts) > 1:
        return tuple(parts[:-1])
    return tuple(parts)


def get_ownership_spec(model):
    key = _model_key(model)
    if key == _get_swapped_key("Organization"):
        return ("self",)
    if key == _get_swapped_key("User"):
        return ("user",)
    try:
        org_field = model._meta.get_field("organization")
        if isinstance(
            org_field, (models.ForeignKey, models.OneToOneField)
        ) and _model_key(org_field.remote_field.model) == _get_swapped_key(
            "Organization"
        ):
            return ("direct", org_field.name, org_field.attname, bool(org_field.null))
    except FieldDoesNotExist:
        pass
    model_admin = _get_registered_admin(model)
    if model_admin is not None:
        org_path = getattr(model_admin, "organization_field", None)
        if org_path:
            return ("parent", _strip_org_suffix(org_path))
        parent_path = getattr(model_admin, "multitenant_parent", None)
        if parent_path:
            return ("parent", _strip_org_suffix(parent_path))
    inline_parent = _get_inline_parent_field(model)
    if inline_parent:
        return ("parent", (inline_parent,))
    api_org_field = _get_api_org_field(model)
    if api_org_field:
        return ("parent", _strip_org_suffix(api_org_field))
    return ("none",)


def _get_serialized_fk(fields, field_name, field_attname):
    if field_attname in fields:
        return True, fields[field_attname]
    if field_name in fields:
        return True, fields[field_name]
    return False, None


def _resolve_direct_field_ownership(fields, spec):
    _, field_name, attname, nullable = spec
    found, raw_val = _get_serialized_fk(fields, field_name, attname)
    if not found:
        return ("unknown", [])
    org_pk = _coerce_pk(raw_val)
    if org_pk is not None:
        return ("organization", [org_pk])
    return ("shared", []) if nullable else ("unknown", [])


def _coerce_pk(value):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else None
    return str(value)


def _extract_version_fields(version, model):
    if version.format == "json":
        data = json.loads(version.serialized_data)
        if data and isinstance(data, list):
            return data[0].get("fields", {})
        return {}
    deserialized = list(
        serializers.deserialize(
            version.format, version.serialized_data, ignorenonexistent=True
        )
    )
    if not deserialized:
        return {}
    obj = deserialized[0].object
    fields = {}
    for field in model._meta.concrete_fields:
        fields[field.attname] = getattr(obj, field.attname, None)
    for m2m_name, m2m_values in (deserialized[0].m2m_data or {}).items():
        fields[m2m_name] = m2m_values
    return fields


def _resolve_parent_ref(model, fields, attr, using_db, apps=None):
    try:
        fk_field = model._meta.get_field(attr)
    except FieldDoesNotExist:
        return None, None
    if isinstance(fk_field, GenericForeignKey):
        _, ct_id = _get_serialized_fk(
            fields, fk_field.ct_field, f"{fk_field.ct_field}_id"
        )
        parent_pk = _coerce_pk(fields.get(fk_field.fk_field))
        if not ct_id or parent_pk is None:
            return None, None
        ct_model = (
            apps.get_model("contenttypes", "ContentType") if apps else ContentType
        )
        try:
            ct_obj = ct_model.objects.db_manager(using_db).get_for_id(ct_id)
        except (ObjectDoesNotExist, ValueError, TypeError):
            return None, None
        return _resolve_model(ct_obj.app_label, ct_obj.model, apps=apps), parent_pk
    if isinstance(fk_field, (models.ForeignKey, models.OneToOneField)):
        _, raw_parent = _get_serialized_fk(fields, fk_field.name, fk_field.attname)
        parent_pk = _coerce_pk(raw_parent)
        if parent_pk is None:
            return None, None
        parent_ref = fk_field.remote_field.model
        parent_model = _resolve_model(
            parent_ref._meta.app_label,
            parent_ref._meta.model_name,
            apps=apps,
        )
        return parent_model, parent_pk
    return None, None


def _find_parent_version(
    VersionModel,
    parent_model,
    parent_pk,
    target_rev,
    target_db,
    apps=None,
    revision_versions=None,
    db_alias="default",
):
    if revision_versions:
        parent_key = _model_key(parent_model)
        for rv in revision_versions:
            rv_model = _resolve_version_model(rv, apps=apps, db_alias=db_alias)
            if (
                rv_model is not None
                and _model_key(rv_model) == parent_key
                and str(rv.object_id) == parent_pk
                and rv.db == target_db
            ):
                return rv
    ct_model = apps.get_model("contenttypes", "ContentType") if apps else ContentType
    ct_ids = {
        ct_model.objects.db_manager(db_alias)
        .get_for_model(parent_model, for_concrete_model=concrete)
        .pk
        for concrete in (True, False)
    }
    return (
        VersionModel.objects.using(db_alias)
        .filter(
            content_type_id__in=ct_ids,
            object_id=parent_pk,
            db=target_db,
        )
        .filter(
            Q(revision__date_created__lt=target_rev.date_created)
            | Q(
                revision__date_created=target_rev.date_created,
                revision_id__lte=target_rev.pk,
            )
        )
        .select_related("revision", "content_type")
        .order_by("-revision__date_created", "-revision_id", "-pk")
        .first()
    )


def _resolve_version_model(version, apps=None, db_alias=None):
    ct_model = apps.get_model("contenttypes", "ContentType") if apps else ContentType
    using_db = db_alias or version._state.db or "default"
    ct = ct_model.objects.db_manager(using_db).get_for_id(version.content_type_id)
    return _resolve_model(ct.app_label, ct.model, apps=apps)


def _resolve_live_parent_ownership(
    parent_model, chain_rest, parent_pk, using, apps=None
):
    instance = parent_model._base_manager.using(using).filter(pk=parent_pk).first()
    if instance is None:
        return ("unknown", [])
    cur = instance
    for attr in chain_rest:
        if cur is None:
            return ("unknown", [])
        cur = getattr(cur, attr, None)
    if cur is None:
        return ("unknown", [])
    if _model_key(cur.__class__) == _get_swapped_key("Organization"):
        return ("organization", [str(cur.pk)])
    return resolve_instance_ownership(cur, using=using, apps=apps)


def resolve_version_ownership(
    version,
    *,
    apps=None,
    use_live_db=False,
    revision_versions=None,
    db_alias=None,
    _visited=None,
):
    using_db = db_alias or version._state.db or "default"
    model = _resolve_version_model(version, apps=apps, db_alias=using_db)
    if model is None:
        return ("unknown", [])
    visited = set(_visited or ())
    visit_key = (_model_key(model), str(version.object_id), version.revision_id)
    if visit_key in visited:
        return ("unknown", [])
    visited.add(visit_key)
    spec = get_ownership_spec(model)
    kind = spec[0]
    if kind == "self":
        return ("organization", [str(version.object_id)])
    try:
        fields = _extract_version_fields(version, model)
    except Exception:
        return ("unknown", [])

    if kind == "direct":
        return _resolve_direct_field_ownership(fields, spec)

    if kind == "user":
        if fields.get("is_superuser"):
            return ("unknown", [])
        org_user_key = _get_swapped_key("OrganizationUser")
        rev_versions = revision_versions
        if rev_versions is None and version.revision_id:
            rev_versions = list(
                version.revision.version_set.using(using_db).select_related(
                    "content_type"
                )
            )
        org_ids = set()
        if rev_versions:
            for rv in rev_versions:
                rv_model = _resolve_version_model(rv, apps=apps, db_alias=using_db)
                if rv_model is None or _model_key(rv_model) != org_user_key:
                    continue
                try:
                    rv_fields = _extract_version_fields(rv, rv_model)
                except Exception:
                    continue
                _, raw_user = _get_serialized_fk(rv_fields, "user", "user_id")
                if _coerce_pk(raw_user) == str(version.object_id):
                    _, raw_org = _get_serialized_fk(
                        rv_fields, "organization", "organization_id"
                    )
                    org_pk = _coerce_pk(raw_org)
                    if org_pk:
                        org_ids.add(org_pk)
        if org_ids:
            return ("organization", sorted(org_ids))
        if use_live_db:
            OrgUser = _resolve_model(org_user_key[0], org_user_key[1], apps=apps)
            if OrgUser is not None:
                live_orgs = (
                    OrgUser._base_manager.using(version.db)
                    .filter(user_id=version.object_id)
                    .values_list("organization_id", flat=True)
                )
                live_org_ids = sorted(
                    {str(oid) for oid in live_orgs if oid is not None}
                )
                if live_org_ids:
                    return ("organization", live_org_ids)
        return ("unknown", [])

    if kind == "parent":
        _, chain = spec
        VersionModel = (
            apps.get_model("reversion", "Version") if apps else version.__class__
        )
        cur_model = model
        cur_fields = fields
        last_parent_version = None
        for idx, attr in enumerate(chain):
            parent_model, parent_pk = _resolve_parent_ref(
                cur_model, cur_fields, attr, using_db, apps=apps
            )
            if parent_model is None or parent_pk is None:
                return ("unknown", [])
            if _model_key(parent_model) == _get_swapped_key("Organization"):
                return ("organization", [parent_pk])
            parent_version = _find_parent_version(
                VersionModel,
                parent_model,
                parent_pk,
                version.revision,
                version.db,
                apps=apps,
                revision_versions=(
                    revision_versions
                    if last_parent_version is None
                    or last_parent_version.revision_id == version.revision_id
                    else None
                ),
                db_alias=using_db,
            )
            in_current_revision = (
                parent_version is not None
                and parent_version.revision_id == version.revision_id
            )
            if use_live_db and not in_current_revision:
                live_scope, live_orgs = _resolve_live_parent_ownership(
                    parent_model, chain[idx + 1 :], parent_pk, version.db, apps=apps
                )
                if live_scope != "unknown":
                    return (live_scope, live_orgs)
            if parent_version is not None:
                last_parent_version = parent_version
                cur_model = parent_model
                try:
                    cur_fields = _extract_version_fields(parent_version, parent_model)
                except Exception:
                    return ("unknown", [])
            else:
                return ("unknown", [])

        if last_parent_version is not None:
            next_rev_versions = (
                revision_versions
                if last_parent_version.revision_id == version.revision_id
                else None
            )
            return resolve_version_ownership(
                last_parent_version,
                apps=apps,
                use_live_db=use_live_db,
                revision_versions=next_rev_versions,
                db_alias=using_db,
                _visited=visited,
            )
        return ("unknown", [])

    if _model_key(model) in _USER_OWNED_REL_KEYS:
        _, raw_user = _get_serialized_fk(fields, "user", "user_id")
        user_pk = _coerce_pk(raw_user)
        user_key = _get_swapped_key("User")
        if user_pk and version.revision_id:
            rev_versions = revision_versions or list(
                version.revision.version_set.using(using_db).select_related(
                    "content_type"
                )
            )
            for rv in rev_versions:
                rv_model = _resolve_version_model(rv, apps=apps, db_alias=using_db)
                if rv_model is not None and _model_key(rv_model) == user_key:
                    if str(rv.object_id) == user_pk:
                        return resolve_version_ownership(
                            rv,
                            apps=apps,
                            use_live_db=use_live_db,
                            revision_versions=rev_versions,
                            db_alias=using_db,
                            _visited=visited,
                        )
        if user_pk and use_live_db:
            UserModel = _resolve_model(user_key[0], user_key[1], apps=apps)
            if UserModel is not None:
                live_user = (
                    UserModel._base_manager.using(version.db).filter(pk=user_pk).first()
                )
                if live_user is not None:
                    return resolve_instance_ownership(
                        live_user, using=version.db, apps=apps
                    )
    return ("unknown", [])


def resolve_instance_ownership(instance, using="default", apps=None):
    model = instance.__class__
    spec = get_ownership_spec(model)
    kind = spec[0]
    if kind == "self":
        return ("organization", [str(instance.pk)])
    if kind == "direct":
        _, _field_name, attname, nullable = spec
        val = getattr(instance, attname, None)
        if val is not None:
            return ("organization", [str(val)])
        return ("shared", []) if nullable else ("unknown", [])
    if kind == "user":
        if getattr(instance, "is_superuser", False):
            return ("unknown", [])
        org_user_key = _get_swapped_key("OrganizationUser")
        OrgUser = _resolve_model(org_user_key[0], org_user_key[1], apps=apps)
        if OrgUser is None:
            return ("unknown", [])
        org_ids = list(
            OrgUser._base_manager.using(using)
            .filter(user_id=instance.pk)
            .values_list("organization_id", flat=True)
        )
        cleaned = sorted({str(oid) for oid in org_ids if oid is not None})
        return ("organization", cleaned) if cleaned else ("unknown", [])
    if kind == "parent":
        _, chain = spec
        cur = instance
        for attr in chain:
            if cur is None:
                return ("unknown", [])
            try:
                cur = getattr(cur, attr)
            except ObjectDoesNotExist:
                return ("unknown", [])
        if cur is None:
            return ("unknown", [])
        if _model_key(cur.__class__) == _get_swapped_key("Organization"):
            return ("organization", [str(cur.pk)])
        return resolve_instance_ownership(cur, using=using, apps=apps)
    if _model_key(model) in _USER_OWNED_REL_KEYS:
        try:
            user_obj = instance.user
        except ObjectDoesNotExist:
            return ("unknown", [])
        return resolve_instance_ownership(user_obj, using=using, apps=apps)
    return ("unknown", [])


def save_version_ownership(version, scope, org_ids, apps=None, db_alias=None):
    VersionOwnership, VersionOrganization, _, _ = get_ownership_models(apps=apps)
    using_db = db_alias or version._state.db or "default"
    ownership, created = VersionOwnership.objects.using(using_db).get_or_create(
        version_id=version.pk,
        defaults={
            "content_type_id": version.content_type_id,
            "object_id": str(version.object_id),
            "scope": scope,
        },
    )
    if not created and ownership.scope != scope:
        ownership.scope = scope
        ownership.save(using=using_db, update_fields=["scope"])
    org_qs = VersionOrganization.objects.using(using_db).filter(
        version_ownership=ownership
    )
    if scope == VersionOwnership.SCOPE_ORGANIZATION and org_ids:
        target_ids = {str(oid) for oid in org_ids}
        existing = set(org_qs.values_list("organization_id", flat=True))
        stale = existing - target_ids
        if stale:
            org_qs.filter(organization_id__in=stale).delete()
        missing = [
            VersionOrganization(version_ownership=ownership, organization_id=oid)
            for oid in sorted(target_ids - existing)
        ]
        if missing:
            VersionOrganization.objects.using(using_db).bulk_create(missing)
    elif not created:
        org_qs.delete()


def record_revision_ownership(sender, revision, versions, **kwargs):
    rev_versions = list(versions)
    for version in rev_versions:
        scope, org_ids = resolve_version_ownership(
            version, use_live_db=True, revision_versions=rev_versions
        )
        save_version_ownership(version, scope, org_ids)


def _is_tracked_for_deletion(model):
    if model._meta.auto_created:
        return False
    if model._meta.app_label in _EXCLUDED_APP_LABELS:
        return False
    if (
        model._meta.app_label == _get_user_app_label()
        and model._meta.model_name in _EXCLUDED_OWNERSHIP_MODELS
    ):
        return False
    if "reversion" in settings.INSTALLED_APPS:
        from reversion.revisions import is_registered

        if is_registered(model):
            return True
    spec = get_ownership_spec(model)
    return spec[0] != "none"


def prepare_deletion_record(sender, instance, using, **kwargs):
    if instance.pk is None:
        return
    if _model_key(sender) == _get_swapped_key("User"):
        deleted_users = _pending_deleted_user_pks.get()
        if deleted_users is None:
            deleted_users = set()
            _pending_deleted_user_pks.set(deleted_users)
        deleted_users.add(str(instance.pk))
    if not _is_tracked_for_deletion(sender):
        return
    scope, org_ids = resolve_instance_ownership(instance, using=using)
    pending = _pending_deletions.get()
    if pending is None:
        pending = {}
        _pending_deletions.set(pending)
    key = (_model_key(sender), str(instance.pk))
    pending[key] = (scope, org_ids, str(instance))


def persist_deletion_record(sender, instance, using, **kwargs):
    if instance.pk is None:
        return
    is_user_model = _model_key(sender) == _get_swapped_key("User")
    try:
        if not _is_tracked_for_deletion(sender):
            return
        pending = _pending_deletions.get() or {}
        key = (_model_key(sender), str(instance.pk))
        info = pending.pop(key, None)
        if info is not None:
            scope, org_ids, obj_repr = info
        else:
            scope, org_ids = ("unknown", [])
            obj_repr = str(instance)

        _, _, DeletionRecord, DeletionOrganization = get_ownership_models()
        ct = ContentType.objects.db_manager(using).get_for_model(
            sender, for_concrete_model=False
        )
        actor = get_deletion_actor()
        deleted_users = _pending_deleted_user_pks.get() or set()
        if actor is not None:
            actor_id = None if str(actor.pk) in deleted_users else actor.pk
            actor_repr = _format_user_display(actor)
        else:
            actor_id = None
            actor_repr = ""
        record = DeletionRecord.objects.db_manager(using).create(
            content_type=ct,
            object_id=str(instance.pk),
            object_repr=obj_repr,
            scope=scope,
            deleted_by_id=actor_id,
            deleted_by_repr=actor_repr,
            actor_known=actor is not None,
            deleted_at=timezone.now(),
        )
        if scope == "organization" and org_ids:
            DeletionOrganization.objects.db_manager(using).bulk_create(
                [
                    DeletionOrganization(deletion_record=record, organization_id=oid)
                    for oid in org_ids
                ]
            )
    finally:
        if is_user_model and not _actor_stack.get():
            deleted_users = _pending_deleted_user_pks.get()
            if deleted_users is not None:
                deleted_users.discard(str(instance.pk))


def _format_user_display(user):
    full_name = user.get_full_name() if hasattr(user, "get_full_name") else ""
    username = user.get_username()
    return f"{username} ({full_name})" if full_name else username


def _format_deletion_actor(rec):
    if rec.deleted_by is not None:
        return _format_user_display(rec.deleted_by)
    if rec.actor_known and rec.deleted_by_repr:
        return rec.deleted_by_repr
    return _("System (no initiating user)")


def get_deletion_info_for_versions(versions):
    versions = list(versions)
    if not versions:
        return {}
    _, _, DeletionRecord, _ = get_ownership_models()
    ct_ids = {v.content_type_id for v in versions}
    obj_ids = {str(v.object_id) for v in versions}
    records_by_key = {}
    for rec in (
        DeletionRecord.objects.filter(content_type_id__in=ct_ids, object_id__in=obj_ids)
        .select_related("deleted_by")
        .order_by("-deleted_at", "-pk")
    ):
        records_by_key.setdefault((rec.content_type_id, rec.object_id), []).append(rec)

    log_entries_by_key = {}
    if django_apps.is_installed("django.contrib.admin"):
        from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry

        for entry in (
            LogEntry.objects.filter(
                content_type_id__in=ct_ids,
                object_id__in=obj_ids,
                action_flag__in=(DELETION, ADDITION, CHANGE),
            )
            .select_related("user")
            .order_by("-action_time", "-pk")
        ):
            log_entries_by_key.setdefault(
                (entry.content_type_id, entry.object_id), []
            ).append(entry)

    result = {}
    for version in versions:
        key = (version.content_type_id, str(version.object_id))
        rev_time = version.revision.date_created
        rev_user = version.revision.user
        saved_by = _format_user_display(rev_user) if rev_user else "—"

        all_records = records_by_key.get(key, [])
        rec = next(
            (r for r in all_records if r.deleted_at >= rev_time),
            None,
        )
        if rec is not None:
            deleted_by = _format_deletion_actor(rec)
            deleted_at = rec.deleted_at
        else:
            # Fall back to Django admin deletion log only when it occurred
            # at or after this version without ambiguity or subsequent writes.
            entries = [
                e for e in log_entries_by_key.get(key, ()) if e.action_time >= rev_time
            ]
            deletion_actors = {
                e.user_id
                for e in entries
                if e.action_flag == 3 and e.user_id is not None
            }
            if (
                entries
                and entries[0].action_flag == 3  # DELETION
                and entries[0].user is not None
                and len(deletion_actors) == 1
            ):
                deleted_by = _format_user_display(entries[0].user)
                deleted_at = entries[0].action_time
            else:
                deleted_by = _("Unknown")
                deleted_at = None

        deletion_history = [
            {
                "deleted_by": _format_deletion_actor(item),
                "deleted_at": item.deleted_at,
            }
            for item in all_records
        ]
        result[version.pk] = {
            "saved_by": saved_by,
            "deleted_by": deleted_by,
            "deleted_at": deleted_at,
            "deletion_history": deletion_history,
        }
    return result


def _get_live_object(version):
    from reversion.revisions import _get_options, is_registered

    model = version._model
    if model is None:
        return None
    object_id_field = (
        _get_options(model).object_id_field
        if is_registered(model)
        else model._meta.pk.attname
    )
    return (
        model._default_manager.using(version.db)
        .filter(**{object_id_field: version.object_id})
        .first()
    )


def _check_user_constraints(user, target_obj=None, snapshot_fields=None):
    if target_obj is not None:
        if target_obj.is_superuser:
            return False
        if user_not_allowed_to_change_owner(user, target_obj):
            return False
    if snapshot_fields is not None:
        if snapshot_fields.get("is_superuser"):
            return False
        snapshot_perms = {
            str(perm) for perm in (snapshot_fields.get("user_permissions") or [])
        }
        if target_obj is not None:
            live_perms = {
                str(perm)
                for perm in target_obj.user_permissions.values_list("pk", flat=True)
            }
            if snapshot_perms != live_perms:
                return False
        elif snapshot_perms:
            return False
    return True


def _check_ownership_match(user, scope, org_ids, *, require_all=False):
    if scope != "organization" or not org_ids:
        return False
    managed = set(user.organizations_managed)
    if require_all:
        return all(oid in managed for oid in org_ids)
    return any(oid in managed for oid in org_ids)


def _check_version_ownership_for_user(
    user, version, *, require_all=False, ownership_map=None
):
    if ownership_map is not None and version.pk in ownership_map:
        ownership = ownership_map[version.pk]
    else:
        VersionOwnership, _, _, _ = get_ownership_models()
        ownership = (
            VersionOwnership.objects.filter(version_id=version.pk)
            .prefetch_related("organizations")
            .first()
        )
    if ownership is None:
        return False
    org_ids = [o.organization_id for o in ownership.organizations.all()]
    return _check_ownership_match(
        user, ownership.scope, org_ids, require_all=require_all
    )


def _check_admin_perm(request, admin_site, model, action, obj=None):
    model_admin = None
    for reg_model, reg_admin in admin_site._registry.items():
        if _model_key(reg_model) == _model_key(model):
            model_admin = reg_admin
            break
    if model_admin is not None:
        if (
            obj is not None
            and not model_admin.get_queryset(request).filter(pk=obj.pk).exists()
        ):
            return False
        if action == "add":
            return model_admin.has_add_permission(request)
        if action == "change":
            return model_admin.has_change_permission(request, obj)
        if action == "delete":
            return model_admin.has_delete_permission(request, obj)
        if action == "view_or_change":
            return model_admin.has_view_or_change_permission(request, obj)
    app_label = model._meta.app_label
    model_name = model._meta.model_name
    if action == "view_or_change":
        return request.user.has_perm(
            f"{app_label}.view_{model_name}"
        ) or request.user.has_perm(f"{app_label}.change_{model_name}")
    return request.user.has_perm(f"{app_label}.{action}_{model_name}")


def _check_parent_live_ownership(user, model, fields, using):
    spec = get_ownership_spec(model)
    if spec[0] != "parent":
        return True
    _, chain = spec
    parent_model, parent_pk = _resolve_parent_ref(model, fields, chain[0], using)
    if parent_model is None or parent_pk is None:
        return False
    if _model_key(parent_model) == _get_swapped_key("Organization"):
        return parent_pk in set(user.organizations_managed)
    live_parent = parent_model._base_manager.using(using).filter(pk=parent_pk).first()
    if live_parent is None:
        return True
    scope, org_ids = resolve_instance_ownership(live_parent, using=using)
    return _check_ownership_match(user, scope, org_ids, require_all=True)


def _check_deleted_relation_ownership(user, rel_model, missing_pks, using):
    ct_id = (
        ContentType.objects.db_manager(using)
        .get_for_model(rel_model, for_concrete_model=False)
        .pk
    )
    VersionOwnership, _, DeletionRecord, _ = get_ownership_models()
    for missing_pk in missing_pks:
        rec = (
            DeletionRecord.objects.using(using)
            .filter(content_type_id=ct_id, object_id=missing_pk)
            .prefetch_related("organizations")
            .first()
        )
        if rec is not None:
            if rec.scope == "shared":
                continue
            rec_orgs = [o.organization_id for o in rec.organizations.all()]
            if _check_ownership_match(user, rec.scope, rec_orgs, require_all=True):
                continue
            return False
        own = (
            VersionOwnership.objects.using(using)
            .filter(content_type_id=ct_id, object_id=missing_pk)
            .prefetch_related("organizations")
            .order_by("-version_id")
            .first()
        )
        if own is None:
            return False
        if own.scope == "shared":
            continue
        own_orgs = [o.organization_id for o in own.organizations.all()]
        if not _check_ownership_match(user, own.scope, own_orgs, require_all=True):
            return False
    return True


def _check_shared_relations_ownership(user, admin_instance, model, fields, using):
    shared_relations = (
        getattr(admin_instance, "multitenant_shared_relations", None) or ()
    )
    parent_attr = getattr(admin_instance, "multitenant_parent", None)
    for rel_name in shared_relations:
        if rel_name == parent_attr:
            continue
        try:
            rel_field = model._meta.get_field(rel_name)
        except FieldDoesNotExist:
            continue
        if isinstance(rel_field, (models.ForeignKey, models.OneToOneField)):
            _, raw_rel = _get_serialized_fk(fields, rel_field.name, rel_field.attname)
            rel_pk = _coerce_pk(raw_rel)
            rel_pks = [rel_pk] if rel_pk is not None else []
        elif isinstance(rel_field, models.ManyToManyField):
            raw = fields.get(rel_field.name) or []
            rel_pks = [_coerce_pk(val) for val in raw if val is not None]
        else:
            continue
        if not rel_pks:
            continue
        rel_model = rel_field.remote_field.model
        live_objs = list(rel_model._base_manager.using(using).filter(pk__in=rel_pks))
        found_pks = set()
        for rel_obj in live_objs:
            found_pks.add(str(rel_obj.pk))
            scope, org_ids = resolve_instance_ownership(rel_obj, using=using)
            if scope == "shared":
                continue
            if _check_ownership_match(user, scope, org_ids, require_all=True):
                continue
            return False
        missing_pks = sorted({str(pk) for pk in rel_pks if pk is not None} - found_pks)
        if missing_pks and not _check_deleted_relation_ownership(
            user, rel_model, missing_pks, using
        ):
            return False
    return True


def _social_account_fields_match(rv_fields, live_obj):
    for field_name in ("provider", "uid", "extra_data"):
        if field_name in rv_fields and rv_fields[field_name] != getattr(
            live_obj, field_name
        ):
            return False
    _, raw_user = _get_serialized_fk(rv_fields, "user", "user_id")
    return _coerce_pk(raw_user) == str(live_obj.user_id)


def _check_revision_side_effects(
    request, admin_instance, version, *, for_restore, ownership_map=None
):
    from reversion.revisions import _follow_relations_recursive, is_registered

    user = request.user
    admin_site = admin_instance.admin_site
    user_key = _get_swapped_key("User")
    org_user_key = _get_swapped_key("OrganizationUser")
    org_owner_key = _get_swapped_key("OrganizationOwner")
    email_key = ("account", "emailaddress")
    social_key = ("socialaccount", "socialaccount")

    rev_versions = list(version.revision.version_set.select_related("content_type"))
    if ownership_map is not None:
        missing_ids = [rv.pk for rv in rev_versions if rv.pk not in ownership_map]
        if missing_ids:
            VersionOwnership, _, _, _ = get_ownership_models()
            for own in VersionOwnership.objects.filter(
                version_id__in=missing_ids
            ).prefetch_related("organizations"):
                ownership_map[own.version_id] = own
            for vid in missing_ids:
                ownership_map.setdefault(vid, None)
    old_revision = set()
    for rv in rev_versions:
        rv_model = rv._model
        if rv_model is None:
            return False
        rv_key = _model_key(rv_model)
        try:
            rv_fields = _extract_version_fields(rv, rv_model)
        except Exception:
            return False

        # Require ownership permission on every version in the revision.
        if not _check_version_ownership_for_user(
            user, rv, require_all=True, ownership_map=ownership_map
        ):
            return False

        rv_live = _get_live_object(rv)

        if rv_key == user_key:
            if not _check_user_constraints(
                user, target_obj=rv_live, snapshot_fields=rv_fields
            ):
                return False

        if rv_key == org_user_key:
            if rv_live is not None:
                if bool(rv_fields.get("is_admin")) != bool(rv_live.is_admin):
                    return False
                ou_user = rv_live.user
            else:
                if rv_fields.get("is_admin"):
                    return False
                _, raw_ou_user = _get_serialized_fk(rv_fields, "user", "user_id")
                ou_user_pk = _coerce_pk(raw_ou_user)
                ou_user = (
                    _resolve_model(user_key[0], user_key[1])
                    ._base_manager.using(rv.db)
                    .filter(pk=ou_user_pk)
                    .first()
                    if ou_user_pk
                    else None
                )
            if ou_user is not None and not _check_user_constraints(
                user, target_obj=ou_user
            ):
                return False

        if rv_key == org_owner_key:
            _, raw_org = _get_serialized_fk(
                rv_fields, "organization", "organization_id"
            )
            org_pk = _coerce_pk(raw_org)
            if not org_pk or not user.is_owner(org_pk):
                return False

        if _model_key(rv_model) == _model_key(admin_instance.model):
            if not _check_shared_relations_ownership(
                user, admin_instance, rv_model, rv_fields, rv.db
            ):
                return False

        if not _check_parent_live_ownership(user, rv_model, rv_fields, rv.db):
            return False

        if rv_live is not None:
            old_revision.add(rv_live)
            if rv_key == social_key:
                if not _social_account_fields_match(
                    rv_fields, rv_live
                ) and not _check_admin_perm(
                    request,
                    admin_site,
                    rv_model,
                    "change" if for_restore else "view_or_change",
                    obj=rv_live,
                ):
                    return False
            elif rv_key != email_key:
                action = "change" if for_restore else "view_or_change"
                if not _check_admin_perm(
                    request, admin_site, rv_model, action, obj=rv_live
                ):
                    return False
        else:
            if rv_key != email_key:
                if not _check_admin_perm(request, admin_site, rv_model, "add"):
                    return False
                if for_restore and not _check_admin_perm(
                    request, admin_site, rv_model, "change"
                ):
                    return False

    # Inspect all current related objects that revert(delete=True) would delete.
    if old_revision:
        current_revision = set()
        for obj in old_revision:
            if is_registered(obj.__class__):
                current_revision.update(_follow_relations_recursive(obj))
            else:
                current_revision.add(obj)
        new_objs = [item for item in current_revision if item not in old_revision]
        if new_objs:
            collector = Collector(using=version.db)
            try:
                for del_obj in new_objs:
                    collector.collect([del_obj])
            except models.ProtectedError:
                return False
            for del_model, del_instances in collector.data.items():
                if del_model._meta.auto_created:
                    continue
                del_key = _model_key(del_model)
                for del_obj in del_instances:
                    if del_key == org_owner_key:
                        return False
                    if del_key == user_key and not _check_user_constraints(
                        user, target_obj=del_obj
                    ):
                        return False
                    if del_key in _USER_OWNED_REL_KEYS:
                        try:
                            rel_user = del_obj.user
                        except ObjectDoesNotExist:
                            return False
                        scope, org_ids = resolve_instance_ownership(
                            rel_user, using=version.db
                        )
                    else:
                        scope, org_ids = resolve_instance_ownership(
                            del_obj, using=version.db
                        )
                    if not _check_ownership_match(
                        user, scope, org_ids, require_all=True
                    ):
                        return False
                    if for_restore and not _check_admin_perm(
                        request, admin_site, del_model, "delete", obj=del_obj
                    ):
                        return False
    return True


def can_user_access_version(
    request, admin_instance, version, *, for_restore=False, ownership_map=None
):
    if request.user.is_superuser:
        return True
    model = version._model
    if model is None or _model_key(model) != _model_key(admin_instance.model):
        return False
    if not _check_version_ownership_for_user(
        request.user, version, require_all=True, ownership_map=ownership_map
    ):
        return False
    live_obj = _get_live_object(version)
    if live_obj is not None:
        if not admin_instance.get_queryset(request).filter(pk=live_obj.pk).exists():
            return False
        action = "change" if for_restore else "view_or_change"
        if not getattr(admin_instance, f"has_{action}_permission")(request, live_obj):
            return False
    else:
        if not admin_instance.has_add_permission(request):
            return False
        if for_restore and not admin_instance.has_change_permission(request):
            return False
        if not for_restore and not admin_instance.has_view_or_change_permission(
            request
        ):
            return False
    return _check_revision_side_effects(
        request,
        admin_instance,
        version,
        for_restore=for_restore,
        ownership_map=ownership_map,
    )


def check_version_access(request, admin_instance, version, *, for_restore=False):
    if not can_user_access_version(
        request, admin_instance, version, for_restore=for_restore
    ):
        raise PermissionDenied


def filter_versions_for_user(request, admin_instance, queryset):
    if request.user.is_superuser:
        return queryset
    managed = list(request.user.organizations_managed)
    if not managed:
        none_qs = queryset.none()
        none_qs._openwisp_filtered = True
        return none_qs
    VersionOwnership, _, _, _ = get_ownership_models()
    allowed_ownership = VersionOwnership.objects.filter(
        version_id=OuterRef("pk"),
        scope=VersionOwnership.SCOPE_ORGANIZATION,
        organizations__organization_id__in=managed,
    )
    candidates = list(
        queryset.filter(Exists(allowed_ownership)).select_related(
            "revision", "revision__user", "content_type"
        )
    )
    if not candidates:
        none_qs = queryset.none()
        none_qs._openwisp_filtered = True
        return none_qs
    candidate_ids = [v.pk for v in candidates]
    ownership_map = {
        own.version_id: own
        for own in VersionOwnership.objects.filter(
            version_id__in=candidate_ids
        ).prefetch_related("organizations")
    }
    for vid in candidate_ids:
        ownership_map.setdefault(vid, None)
    allowed_pks = [
        v.pk
        for v in candidates
        if can_user_access_version(
            request,
            admin_instance,
            v,
            for_restore=False,
            ownership_map=ownership_map,
        )
    ]
    filtered = queryset.filter(pk__in=allowed_pks)
    filtered._openwisp_filtered = True
    return filtered


def render_recoverlist_view(
    admin_instance, request, *, extra_context=None, filter_for_user=False
):
    from reversion.models import Version

    if not admin_instance.has_change_permission(
        request
    ) or not admin_instance.has_add_permission(request):
        raise PermissionDenied
    deleted_qs = Version.objects.get_deleted(admin_instance.model).select_related(
        "revision", "revision__user", "content_type"
    )
    if filter_for_user:
        deleted_qs = filter_versions_for_user(request, admin_instance, deleted_qs)
    deleted = list(
        admin_instance._reversion_order_version_queryset(request, deleted_qs)
    )
    info_map = get_deletion_info_for_versions(deleted)
    entries = [{"version": v, **info_map[v.pk]} for v in deleted]
    opts = admin_instance.model._meta
    request.current_app = admin_instance.admin_site.name
    context = dict(
        admin_instance.admin_site.each_context(request),
        opts=opts,
        app_label=opts.app_label,
        module_name=capfirst(opts.verbose_name),
        title=_("Recover deleted %(name)s")
        % {"name": force_str(opts.verbose_name_plural)},
        deleted=deleted,
        deleted_entries=entries,
    )
    context.update(extra_context or {})
    return render(
        request,
        admin_instance.recover_list_template
        or admin_instance._reversion_get_template_list("recover_list.html"),
        context,
    )


def prepare_recover_context(
    admin_instance,
    request,
    version_id,
    *,
    extra_context=None,
    enforce_ownership=True,
):
    from reversion.models import Version

    version = get_object_or_404(
        Version.objects.get_for_model(admin_instance.model).select_related(
            "revision", "revision__user", "content_type"
        ),
        pk=version_id,
    )
    if enforce_ownership:
        check_version_access(
            request,
            admin_instance,
            version,
            for_restore=(request.method == "POST"),
        )
    info_map = get_deletion_info_for_versions([version])
    context = {"deletion_info": info_map[version.pk]}
    context.update(extra_context or {})
    return context


def verify_revision_access(admin_instance, request, object_id, version_id):
    from reversion.models import Version

    version = get_object_or_404(
        Version.objects.get_for_model(admin_instance.model).select_related(
            "revision", "revision__user", "content_type"
        ),
        pk=version_id,
        object_id=unquote(object_id),
    )
    check_version_access(
        request,
        admin_instance,
        version,
        for_restore=(request.method == "POST"),
    )


def wrap_multitenant_admin_method(name, orig):
    if name == "recover_view":

        @wraps(orig)
        def wrapped(self, request, version_id, extra_context=None):
            if "reversion" in settings.INSTALLED_APPS:
                extra_context = prepare_recover_context(
                    self,
                    request,
                    version_id,
                    extra_context=extra_context,
                    enforce_ownership=True,
                )
            with track_deletion_actor(request.user):
                return orig(self, request, version_id, extra_context)

    elif name == "revision_view":

        @wraps(orig)
        def wrapped(self, request, object_id, version_id, extra_context=None):
            if "reversion" in settings.INSTALLED_APPS:
                verify_revision_access(self, request, object_id, version_id)
            with track_deletion_actor(request.user):
                return orig(self, request, object_id, version_id, extra_context)

    elif name == "recoverlist_view":

        @wraps(orig)
        def wrapped(self, request, extra_context=None):
            if not self.has_change_permission(request) or not self.has_add_permission(
                request
            ):
                raise PermissionDenied
            return orig(self, request, extra_context)

    elif name == "history_view":

        @wraps(orig)
        def wrapped(self, request, object_id, extra_context=None):
            if not self.has_view_or_change_permission(request):
                raise PermissionDenied
            if not request.user.is_superuser:
                obj = self.get_object(request, unquote(object_id))
                if obj is None:
                    return admin.ModelAdmin.history_view(
                        self, request, object_id, extra_context
                    )
                if not self.has_view_or_change_permission(request, obj):
                    raise PermissionDenied
            return orig(self, request, object_id, extra_context)

    elif name == "_reversion_order_version_queryset":

        @wraps(orig)
        def wrapped(self, request, queryset):
            if not request.user.is_superuser and not getattr(
                queryset, "_openwisp_filtered", False
            ):
                queryset = filter_versions_for_user(request, self, queryset)
            return orig(self, request, queryset)

    else:

        @wraps(orig)
        def wrapped(self, request, *args, **kwargs):
            with track_deletion_actor(request.user):
                return orig(self, request, *args, **kwargs)

    wrapped._multitenant_wrapped = True
    return wrapped


def populate_version_ownership(apps, schema_editor, batch_size=500):
    try:
        VersionModel = apps.get_model("reversion", "Version")
    except LookupError:
        return
    connection = schema_editor.connection
    db_alias = connection.alias
    if VersionModel._meta.db_table not in connection.introspection.table_names():
        return
    if django_apps.is_installed("django.contrib.admin"):
        admin.autodiscover()

    VersionOwnership, VersionOrganization, _, _ = get_ownership_models(apps=apps)
    last_pk = 0
    while True:
        batch = list(
            VersionModel.objects.using(db_alias)
            .filter(pk__gt=last_pk)
            .select_related("revision", "content_type")
            .order_by("pk")[:batch_size]
        )
        if not batch:
            break
        last_pk = batch[-1].pk
        batch_ids = [v.pk for v in batch]
        existing_ids = set(
            VersionOwnership.objects.using(db_alias)
            .filter(version_id__in=batch_ids)
            .values_list("version_id", flat=True)
        )
        pending_versions = [v for v in batch if v.pk not in existing_ids]
        if not pending_versions:
            continue

        rev_ids = {v.revision_id for v in pending_versions}
        rev_versions_by_rev = {}
        for rv in (
            VersionModel.objects.using(db_alias)
            .filter(revision_id__in=rev_ids)
            .select_related("content_type")
        ):
            rev_versions_by_rev.setdefault(rv.revision_id, []).append(rv)

        ownership_rows = []
        orgs_by_version_id = {}
        for version in pending_versions:
            scope, org_ids = resolve_version_ownership(
                version,
                apps=apps,
                use_live_db=False,
                revision_versions=rev_versions_by_rev.get(version.revision_id),
                db_alias=db_alias,
            )
            ownership_rows.append(
                VersionOwnership(
                    version_id=version.pk,
                    content_type_id=version.content_type_id,
                    object_id=str(version.object_id),
                    scope=scope,
                )
            )
            if scope == "organization" and org_ids:
                orgs_by_version_id[version.pk] = org_ids

        created_rows = VersionOwnership.objects.using(db_alias).bulk_create(
            ownership_rows
        )
        if orgs_by_version_id:
            if any(row.pk is None for row in created_rows):
                pk_by_version_id = dict(
                    VersionOwnership.objects.using(db_alias)
                    .filter(version_id__in=list(orgs_by_version_id))
                    .values_list("version_id", "pk")
                )
            else:
                pk_by_version_id = {row.version_id: row.pk for row in created_rows}
            org_rows = [
                VersionOrganization(
                    version_ownership_id=pk_by_version_id[version_id],
                    organization_id=org_id,
                )
                for version_id, org_ids in orgs_by_version_id.items()
                for org_id in org_ids
                if version_id in pk_by_version_id
            ]
            if org_rows:
                VersionOrganization.objects.using(db_alias).bulk_create(
                    org_rows, ignore_conflicts=True
                )
