"""Indexes for the paged listings.

``GET documents`` pages newest first on ``(created_at, id)`` and
``GET folders`` on ``(name, id)``, both inside one workspace. Without these
a page past the first is a sort of the workspace's whole live set.

Plain ``CREATE INDEX``: on PostgreSQL it blocks writes to the table while it
builds. On a large table, apply it in a quiet window, or create the two
indexes ``CONCURRENTLY`` by hand first under these names and fake this
migration.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("docs", "0004_sharing_access_and_links"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="document",
            index=models.Index(
                fields=["workspace_id", "-created_at", "-id"], name="docs_doc_ws_created"
            ),
        ),
        migrations.AddIndex(
            model_name="folder",
            index=models.Index(fields=["workspace_id", "name", "id"], name="docs_folder_ws_name"),
        ),
    ]
