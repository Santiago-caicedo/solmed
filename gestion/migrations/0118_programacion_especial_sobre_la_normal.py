# Programación especial rehecha sobre la programación normal (dic-2026): el
# contratista va en la programación y en el recorrido (que ya puede ir sin
# vehículo), y desaparece el modelo aparte de la 0117.

import django.db.models.deletion
from django.db import migrations, models


def sin_especiales_viejas(apps, schema_editor):
    """
    Las órdenes hechas con el formulario anterior (0117) no tienen recorrido
    ni acta: no hay cómo pasarlas solas al esquema nuevo. Si existe alguna, se
    detiene aquí en vez de borrarla sin avisar.
    """
    ProgramacionEspecial = apps.get_model('gestion', 'ProgramacionEspecial')
    numeros = list(ProgramacionEspecial.objects.values_list('orden_id', flat=True))
    if numeros:
        raise RuntimeError(
            "Hay órdenes creadas con la programación especial anterior "
            f"({', '.join(map(str, numeros))}). Hay que rehacerlas antes de migrar.")


class Migration(migrations.Migration):

    dependencies = [
        ('gestion', '0117_programacion_especial_contratistas'),
    ]

    operations = [
        migrations.RunPython(sin_especiales_viejas, migrations.RunPython.noop),
        migrations.DeleteModel(
            name='ProgramacionEspecial',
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
