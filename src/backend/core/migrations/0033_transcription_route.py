from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0032_participant_count"),
    ]

    operations = [
        migrations.AddField(
            model_name="aifilejob",
            name="transcription_model",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="aifilejob",
            name="transcription_route",
            field=models.CharField(
                blank=True,
                choices=[
                    ("standard", "Standard"),
                    ("direct", "Direct"),
                    ("fallback", "Fallback"),
                ],
                default="",
                max_length=8,
            ),
        ),
    ]
