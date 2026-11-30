"""
La planilla de firmas del Reglamento Interno de Trabajo, tal como la pasó la
empresa el 28-nov-2026: cada trabajador con su rol y la fecha en que firmó.
José Leonidas Hoyos estaba incapacitado y aún no lo había firmado.

Cada fila se enlaza con la ficha de la persona cuando el nombre coincide
(sin tildes ni mayúsculas); si no, queda solo con el nombre.
"""
import datetime
import unicodedata

from django.db import migrations

PLANILLA = [
    # (nombre, rol, fecha de la firma o None, nota)
    ('Anuar David Ruiz Velasquez', 'Ayudantes', (2026, 10, 4), ''),
    ('Cesar Augusto Gonzales Piñeros', 'Soldador - Armador', (2026, 6, 25), ''),
    ('Fredy Alonso Peñaranda Bayona', 'Conductores', (2026, 6, 25), ''),
    ('Gina Fernanda Moica Ramirez', 'Asesores', (2026, 6, 9), ''),
    ('Gloria Avendaño Navas', 'Auxiliares Administrativas', (2026, 6, 25), ''),
    ('Gustavo Adolfo Alarcon Garzon', 'Asesores', (2026, 6, 25), ''),
    ('Hugo Obdulio Garzon Alarcon', 'Director Técnico', (2026, 6, 25), ''),
    ('Jairo Alberto Escobar Huertas', 'Soldador - Armador', (2026, 6, 25), ''),
    ('Javier Alexander Gualteros Herrera', 'Conductores', (2026, 6, 25), ''),
    ('Jeferson Stiven Villegas Jimenez', 'Ayudantes', (2026, 7, 24), ''),
    ('Jose Leonidas Hoyos Martinez', 'Ayudantes', None, 'Incapacitado: aún no lo firma'),
    ('Juan Andres Vargas Garay', 'Ayudantes', (2026, 8, 11), ''),
    ('Juan Felipe Alvarado Perez', 'Ayudantes', (2026, 7, 8), ''),
    ('Juliana Castro Serna', 'Asesores', (2026, 10, 30), ''),
    ('Julio Cesar Perez Lazo', 'Ayudantes', (2026, 6, 25), ''),
    ('Karol Minelly Navas Avendaño', 'Auxiliares Administrativas', (2026, 6, 25), ''),
    ('Laura Alejandra Aldana Cristancho', 'SISO', (2026, 6, 25), ''),
    ('Nancy Consuelo Sandoval Mejia', 'Administradores', (2026, 6, 25), ''),
    ('Nicol Luna Tique', 'Talento Humano', (2026, 6, 25), ''),
    ('Oscar Dario Baldovino Fernandez', 'Conductor - Ayudante', (2026, 6, 25), ''),
    ('Piedad Rocio Pinto', 'Auxiliares Administrativas', (2026, 6, 25), ''),
    ('William Martinez Castañeda', 'Conductores', (2026, 7, 21), ''),
    ('David Rodolfo Moncada Ramirez', 'Ayudantes', (2026, 6, 25), ''),
]


def _palabras(texto):
    plano = unicodedata.normalize('NFKD', texto or '').encode('ascii', 'ignore').decode().upper()
    return frozenset(plano.split())


def cargar(apps, schema_editor):
    FirmaReglamento = apps.get_model('gestion', 'FirmaReglamento')
    User = apps.get_model(*__import__('django.conf', fromlist=['settings']).settings.AUTH_USER_MODEL.split('.'))
    if FirmaReglamento.objects.exists():
        return
    usuarios = [(u.pk, _palabras(f'{u.first_name} {u.last_name}')) for u in User.objects.all()]
    usados = set()
    for nombre, rol, fecha, nota in PLANILLA:
        buscadas = _palabras(nombre)
        # La misma persona: sus nombres coinciden del todo, o uno contiene al otro con al menos tres palabras.
        candidatos = [pk for pk, palabras in usuarios
                      if pk not in usados and palabras
                      and (palabras == buscadas
                           or (len(palabras & buscadas) >= 3 and (palabras <= buscadas or buscadas <= palabras)))]
        persona_id = candidatos[0] if len(candidatos) == 1 else None
        if persona_id:
            usados.add(persona_id)
        FirmaReglamento.objects.create(nombre=nombre, rol=rol, nota=nota, persona_id=persona_id,
                                       fecha_firma=datetime.date(*fecha) if fecha else None)


def quitar(apps, schema_editor):
    apps.get_model('gestion', 'FirmaReglamento').objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('gestion', '0114_firmas_del_reglamento_interno'),
    ]

    operations = [
        migrations.RunPython(cargar, quitar),
    ]
