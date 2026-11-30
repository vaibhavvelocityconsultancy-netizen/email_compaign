from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("campaigns", "0049_location_sync_cache")]

    operations = [
        migrations.AddField(
            model_name="company",
            name="details",
            field=models.TextField(blank=True),
        ),
    ]
