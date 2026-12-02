from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("campaigns", "0052_batch_campaign_lifecycle"),
    ]

    operations = [
        migrations.AddField(
            model_name="lead",
            name="personal_detail",
            field=models.TextField(blank=True, default=""),
        ),
    ]
