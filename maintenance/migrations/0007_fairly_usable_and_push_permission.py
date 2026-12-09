from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("maintenance", "0006_alter_unitmaintenancegeometry_unit_maintenance_set_null"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="unitmaintenance",
            options={
                "ordering": ["-maintained_at"],
                "permissions": [
                    (
                        "push_maintenance_data",
                        "Can trigger sports facility maintenance data imports",
                    )
                ],
            },
        ),
        migrations.AlterField(
            model_name="unitmaintenance",
            name="condition",
            field=models.CharField(
                choices=[
                    ("UNDEFINED", "undefined"),
                    ("USABLE", "usable"),
                    ("FAIRLY_USABLE", "fairly_usable"),
                    ("UNUSABLE", "unusable"),
                ],
                default="UNDEFINED",
                max_length=16,
            ),
        ),
    ]
