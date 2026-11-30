from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def migrate_legacy_batch_statuses(apps, schema_editor):
    Batch = apps.get_model("campaigns", "Batch")
    Batch.objects.filter(status="active").update(status="sending")
    Batch.objects.filter(status="completed").update(status="sent")
    Batch.objects.filter(status="paused", paused_from_status="").update(
        paused_from_status="sending"
    )
    for batch in Batch.objects.filter(status="sending", started_at__isnull=True):
        batch.started_at = batch.created_at
        batch.save(update_fields=["started_at"])
    for batch in Batch.objects.filter(status="sent", completed_at__isnull=True):
        batch.completed_at = batch.created_at
        batch.save(update_fields=["completed_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("campaigns", "0051_batch_scheduled_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="batch",
            name="started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="batch",
            name="completed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="batch",
            name="cancelled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="batch",
            name="failed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="batch",
            name="last_error",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="batch",
            name="paused_from_status",
            field=models.CharField(blank=True, max_length=20),
        ),
        migrations.AddField(
            model_name="batchlead",
            name="failed",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="batchlead",
            name="last_error",
            field=models.TextField(blank=True),
        ),
        migrations.RunPython(migrate_legacy_batch_statuses, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="batch",
            name="status",
            field=models.CharField(
                choices=[
                    ("draft", "Draft"),
                    ("scheduled", "Scheduled"),
                    ("sending", "Sending"),
                    ("sent", "Sent"),
                    ("failed", "Failed"),
                    ("cancelled", "Cancelled"),
                    ("paused", "Paused"),
                    ("inactive", "Inactive"),
                ],
                default="draft",
                max_length=20,
            ),
        ),
        migrations.CreateModel(
            name="BatchStatusHistory",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("previous_status", models.CharField(blank=True, max_length=20)),
                ("status", models.CharField(choices=[("draft", "Draft"), ("scheduled", "Scheduled"), ("sending", "Sending"), ("sent", "Sent"), ("failed", "Failed"), ("cancelled", "Cancelled"), ("paused", "Paused"), ("inactive", "Inactive")], max_length=20)),
                ("reason", models.CharField(blank=True, max_length=255)),
                ("error", models.TextField(blank=True)),
                ("changed_at", models.DateTimeField(auto_now_add=True)),
                ("batch", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="status_history", to="campaigns.batch")),
                ("changed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="campaign_status_changes", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["changed_at", "pk"]},
        ),
    ]
