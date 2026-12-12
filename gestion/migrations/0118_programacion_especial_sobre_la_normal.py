# Programación especial rehecha sobre la programación normal (dic-2026): el
# contratista va en la programación y en el recorrido (que ya puede ir sin
# vehículo). Va en tres migraciones porque Postgres no deja mezclar cambios de
# tablas y de datos en una sola: 0118 agrega los campos, 0119 pasa las órdenes
# hechas con la versión anterior (0117) y 0120 quita el modelo viejo.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('gestion', '0117_programacion_especial_contratistas'),
    ]

    operations = [
        # El modelo viejo suelta el nombre «programaciones» del contratista,
        # que pasa a la programación.
        migrations.AlterField(
            model_name='programacionespecial',
            name='contratista',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='gestion.contratista'),
        ),
        migrations.AddField(
            model_name='programacion',
            name='contratista',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='programaciones', to='gestion.contratista', verbose_name='Contratista que presta el servicio'),
        ),
        migrations.AddField(
            model_name='recorrido',
            name='contratista',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='recorridos', to='gestion.contratista'),
        ),
        migrations.AlterField(
            model_name='recorrido',
            name='vehiculo',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='recorridos', to='gestion.vehiculo'),
        ),
    ]
