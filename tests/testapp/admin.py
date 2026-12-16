from django.conf import settings
from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from openwisp_users.multitenancy import (
    MultitenantAdminMixin,
    MultitenantOrgFilter,
    MultitenantRelatedOrgFilter,
)

from .models import Book, Chapter, Library, Shelf, Tag, Template

if "reversion" in settings.INSTALLED_APPS:
    from reversion.admin import VersionAdmin as BaseModelAdmin
else:
    BaseModelAdmin = admin.ModelAdmin


class BaseAdmin(MultitenantAdminMixin, BaseModelAdmin):
    pass


class ShelfAdmin(BaseAdmin):
    list_display = ["name", "organization"]
    list_filter = [MultitenantOrgFilter]
    fields = ["name", "organization", "tags", "created", "modified"]
    search_fields = ["name"]
    multitenant_shared_relations = ["tags"]


class ShelfFilter(MultitenantRelatedOrgFilter):
    field_name = "shelf"
    parameter_name = "shelf"
    title = _("Shelf")


class BookAdmin(BaseAdmin):
    list_display = ["name", "author", "organization", "shelf"]
    list_filter = [
        MultitenantOrgFilter,
        ShelfFilter,
    ]
    fields = ["name", "author", "organization", "shelf", "created", "modified"]
    multitenant_shared_relations = ["shelf"]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        extra_context.update(
            {
                "additional_buttons": [
                    {
                        "type": "button",
                        "url": "DUMMY",
                        "class": "previewbook",
                        "value": "Preview book",
                    },
                    {
                        "type": "button",
                        "url": "DUMMY",
                        "class": "downloadbook",
                        "value": "Download book",
                    },
                ]
            }
        )
        return super().change_view(request, object_id, form_url, extra_context)


class TemplateAdmin(BaseAdmin):
    pass


class TagAdmin(BaseAdmin):
    pass


class ChapterAdmin(BaseModelAdmin, MultitenantAdminMixin):
    list_display = ["name", "book"]
    fields = ["name", "book", "created", "modified"]
    multitenant_parent = "book"


admin.site.register(Shelf, ShelfAdmin)
admin.site.register(Book, BookAdmin)
admin.site.register(Chapter, ChapterAdmin)
admin.site.register(Template, TemplateAdmin)
admin.site.register(Library)
admin.site.register(Tag, TagAdmin)
