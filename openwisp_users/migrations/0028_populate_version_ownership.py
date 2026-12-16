from django.conf import settings
from django.db import migrations

from openwisp_users.revisions import populate_version_ownership


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "__first__"),
        ("openwisp_users", "0027_version_ownership_and_deletion_record"),
    ]
    if "reversion" in settings.INSTALLED_APPS:
        dependencies.append(("reversion", "__first__"))

    operations = [
        migrations.RunPython(
            populate_version_ownership,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
