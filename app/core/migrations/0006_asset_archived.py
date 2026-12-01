from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0005_review_worker_state"),
    ]

    operations = [
        migrations.AddField(
            model_name="asset",
            name="archived_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="asset",
            name="archived_on",
            field=models.CharField(blank=True, help_text="Machine and folder of the archived copy.", max_length=300),
        ),
    ]
