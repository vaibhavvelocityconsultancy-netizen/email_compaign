from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0006_tenantmailgunsettings_reply_to_display_name"),
        ("campaigns", "0053_lead_personal_detail"),
    ]

    operations = [
        migrations.AddField(
            model_name="lead",
            name="custom_fields",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.CreateModel(
            name="CustomLeadField",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
                ("key", models.SlugField(max_length=100)),
                ("include_in_lead_form", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("tenant", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="+", to="accounts.tenant")),
            ],
            options={"ordering": ["created_at", "id"]},
        ),
        migrations.AddConstraint(
            model_name="customleadfield",
            constraint=models.UniqueConstraint(fields=("tenant", "key"), name="unique_custom_lead_field_key_per_tenant"),
        ),
    ]
