from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0050_company_details")]

    operations = [
        migrations.AddField(
            model_name="batch",
            name="scheduled_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
        migrations.AlterField(
            model_name="batch",
            name="status",
            field=models.CharField(
                choices=[
                    ("active", "Active"),
                    ("paused", "Paused"),
                    ("completed", "Completed"),
                    ("scheduled", "Scheduled"),
                    ("inactive", "Inactive"),
                ],
                default="active",
                max_length=20,
            ),
        ),
    ]
