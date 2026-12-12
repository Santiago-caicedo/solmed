# Las órdenes hechas con la programación especial anterior (0117) pasan al
# esquema nuevo (ver 0118).

from django.db import migrations


def pasar_especiales_al_esquema_nuevo(apps, schema_editor):
    """
    Las órdenes hechas con el formulario anterior (0117) quedan como las de
    ahora: se les arma su programación (con el contratista) y su recorrido a
    nombre del contratista y sin vehículo, para que lleven acta y firma como
    cualquier otra. Lo que se le pagaba al contratista no tiene dónde ir en el
    esquema nuevo: se imprime para no perderlo de vista.
    """
    ProgramacionEspecial = apps.get_model('gestion', 'ProgramacionEspecial')
    Programacion = apps.get_model('gestion', 'Programacion')
    Recorrido = apps.get_model('gestion', 'Recorrido')
    for especial in ProgramacionEspecial.objects.select_related('orden', 'contratista'):
        orden = especial.orden
        if not Programacion.objects.filter(orden=orden).exists():
            Programacion.objects.create(
                fecha=especial.fecha,
                cliente_id=orden.cliente_id,
                sede_cliente_id=especial.sede_cliente_id,
                direccion=orden.direccion_servicio,
                observaciones_servicio=orden.descripcion,
                contratista_id=especial.contratista_id,
                estado='CONVERTIDA',
                orden=orden,
                creado_por_id=especial.creado_por_id,
            )
        if not Recorrido.objects.filter(orden=orden).exists():
            Recorrido.objects.create(
                orden=orden,
                contratista_id=especial.contratista_id,
                fecha_recorrido=especial.fecha,
                estado='COMPLETADO' if orden.estado_orden == 'FINALIZADA' else 'PROGRAMADO',
            )
        # Como una normal sin cantidad de transporte: queda por conciliar.
        if orden.estado_conciliacion == 'NO_APLICA' and orden.estado_orden != 'CANCELADA':
            orden.estado_conciliacion = 'PENDIENTE'
            orden.save(update_fields=['estado_conciliacion'])
        pagado = (f" (al contratista se le pagaba {especial.valor_contratista})"
                  if especial.valor_contratista is not None else '')
        print(f"\n  Orden #{orden.numero_orden}: pasó a la programación especial nueva, "
              f"a nombre de {especial.contratista.razon_social}{pagado}.")


class Migration(migrations.Migration):

    dependencies = [
        ('gestion', '0118_programacion_especial_sobre_la_normal'),
    ]

    operations = [
        migrations.RunPython(pasar_especiales_al_esquema_nuevo, migrations.RunPython.noop),
    ]
