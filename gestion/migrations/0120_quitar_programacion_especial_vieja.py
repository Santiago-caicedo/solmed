# El modelo aparte de la programación especial (0117) ya no se usa: sus
# órdenes pasaron al esquema nuevo en la 0119.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('gestion', '0119_pasar_especiales_viejas'),
    ]

    operations = [
        migrations.DeleteModel(
            name='ProgramacionEspecial',
        ),
    ]
