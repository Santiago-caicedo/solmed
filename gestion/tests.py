"""
Pruebas automáticas del CRM SOLMED.

Cubren las reglas de negocio que sostienen la operación: el consecutivo de
órdenes, la programación como única puerta de entrada, el rastro de la carga
de los camiones, el acta de servicio y su firma, la encuesta de cierre (PESV),
los accesos por rol, el expediente del personal y los módulos de apoyo
(correos, proveedores, documentación).

Cómo correrlas:

    python manage.py test gestion            # todas
    python manage.py test gestion.tests.ActaDeServicioTests   # una sola clase

Las pruebas NO tocan el `media/` del proyecto: los archivos que suben van a una
carpeta temporal que se borra al terminar (ver `medios_temporales`).
"""
import base64
import datetime
import uuid
import glob
import io
import json
import os
import re
import shutil
import socket
import tempfile
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import Group, Permission, User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from .models import ItemPreoperacional, Preoperacional
from .preoperacional import items_de

from .forms import (
    DocumentoPersonalForm, EncuestaConductorForm, OrdenHistoricaForm, PagoForm,
    PersonaSinAccesoForm, ProgramacionCuadrillaForm, ProgramacionForm,
    roles_asignables,
)
from .models import (
    ADJUNTOS_FACTURA,
    Bascula, CertificadoDisposicion, Cliente, Dispositor, DocumentoAmbientalCliente, DocumentoCorreoCliente,
    DocumentoDispositor, DocumentoInterno, DocumentoOrden, DocumentoPersonal,
    EncuestaConductor, EnvioCorreo, FotoAyudante, FotoRegistro, Manifiesto, MedidaACPM, PuntoRegistro,
    DisposicionOrden, Factura, LineaFactura, NovedadOperacional, OrdenServicio, Pago, PerfilPersona,
    Programacion, ProgramacionCuadrilla, Proveedor, Recorrido, Sede, SitioInicio,
    Tercero, TipoResiduo, Vehiculo, cursos_faltantes_ayudante,
)
from .renumeracion import plan_reubicacion, reubicar_orden
from .views import (
    _acta_lista_para_firmar, _cobertura_vigente, _pendientes_orden,
    _resolver_adjunto_correo, _ss_vigente, _puede_programarse,
)


# --- Archivos: todo lo que suban las pruebas va a una carpeta temporal ---
MEDIA_TEMPORAL = tempfile.mkdtemp(prefix='solmed-pruebas-')

medios_temporales = override_settings(
    MEDIA_ROOT=MEDIA_TEMPORAL,
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    },
)


def tearDownModule():
    shutil.rmtree(MEDIA_TEMPORAL, ignore_errors=True)


CLAVE = 'Solmed.Pruebas.2026'


def archivo(nombre='documento.pdf', contenido=b'%PDF-1.4 contenido de prueba'):
    """Un archivo cualquiera para los campos FileField."""
    return SimpleUploadedFile(nombre, contenido, content_type='application/pdf')


def png_bytes(ancho=40, alto=20):
    """Un PNG real (la firma del cliente se valida por su cabecera de bytes)."""
    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', (ancho, alto), 'white').save(buffer, format='PNG')
    return buffer.getvalue()


def firma_data_uri(datos=None):
    """La firma tal como la manda el pad del navegador."""
    return 'data:image/png;base64,' + base64.b64encode(datos or png_bytes()).decode()


def imagen(nombre='foto.png'):
    return SimpleUploadedFile(nombre, png_bytes(), content_type='image/png')


def con_toda_la_documentacion(asesor, *nombres_adicionales):
    """
    Nov-2026: los documentos de SOLMED se abren uno por uno y, de base, la
    asesora no tiene ninguno. Las pruebas de Documentación que NO son de
    permisos le marcan todo (y las adicionales que se le digan).
    """
    from .accesos import BASE, CLAVES_DOCUMENTACION, clave_adicional
    from .models import AccesosAsesor
    claves = set(BASE) | CLAVES_DOCUMENTACION | {clave_adicional(n) for n in nombres_adicionales}
    AccesosAsesor.objects.update_or_create(usuario=asesor, defaults={'claves': sorted(claves)})


def con_todos_los_proveedores(asesor):
    """
    Nov-2026: los proveedores de disposición final se ven uno por uno. Las
    pruebas que NO son de permisos le marcan a la asesora todos los que existan.
    """
    from .accesos import BASE, claves_de_un_proveedor
    from .models import AccesosAsesor, Dispositor
    registro = AccesosAsesor.objects.filter(usuario=asesor).first()
    claves = set(registro.claves) if registro else set(BASE)
    for pk in Dispositor.objects.filter(tipo='PROVEEDOR').values_list('pk', flat=True):
        claves |= claves_de_un_proveedor(pk)
    AccesosAsesor.objects.update_or_create(usuario=asesor, defaults={'claves': sorted(claves)})


def con_todos_los_vehiculos(asesor):
    """Nov-2026: los vehículos se ven uno por uno; las pruebas que no son de permisos le marcan todos."""
    from .accesos import BASE, claves_de_un_vehiculo
    from .models import AccesosAsesor
    registro = AccesosAsesor.objects.filter(usuario=asesor).first()
    claves = set(registro.claves) if registro else set(BASE)
    for pk in Vehiculo.objects.values_list('pk', flat=True):
        claves |= claves_de_un_vehiculo(pk)
    AccesosAsesor.objects.update_or_create(usuario=asesor, defaults={'claves': sorted(claves)})


def con_todos_los_documentos(asesor):
    """
    Nov-2026: los documentos del personal se abren por tipo y, de base, la
    asesora no tiene ninguno. Las pruebas de la ficha que NO son de permisos
    le marcan todos para probar la función, no el acceso.
    """
    from .accesos import BASE, CLAVES_DOCUMENTO
    from .models import AccesosAsesor
    AccesosAsesor.objects.update_or_create(
        usuario=asesor, defaults={'claves': sorted(BASE | {'personal.documentos'} | CLAVES_DOCUMENTO)})


@medios_temporales
class BaseCRM(TestCase):
    """Utilidades compartidas: personas con rol, clientes, vehículos y servicios."""

    # Cartera (oct-2026): en las pruebas de siempre, las asesoras ven TODOS
    # los clientes (como antes de la cartera): cada cliente nuevo se les
    # asigna y cada asesora nueva recibe los que ya existen. Las pruebas de la
    # cartera lo apagan y asignan a mano.
    CARTERA_AUTOMATICA = True

    # ---------- construcción de datos ----------

    @staticmethod
    def grupo(nombre):
        return Group.objects.get_or_create(name=nombre)[0]

    @classmethod
    def persona(cls, username, rol=None, nombre='', apellido='',
                superusuario=False, correo=None):
        correo = correo if correo is not None else f'{username}@ejemplo.co'
        if superusuario:
            usuario = User.objects.create_superuser(username, correo, CLAVE)
        else:
            usuario = User.objects.create_user(username, correo, CLAVE)
        usuario.first_name = nombre or username.capitalize()
        usuario.last_name = apellido
        usuario.save()
        if rol:
            usuario.groups.add(cls.grupo(rol))
            if rol == 'Asesores' and cls.CARTERA_AUTOMATICA:
                for cliente in Cliente.objects.all():
                    cliente.asesoras.add(usuario)
        PerfilPersona.objects.get_or_create(usuario=usuario)
        return usuario

    @staticmethod
    def con_ss(persona, dias=30):
        """Le carga una seguridad social vigente (requisito para programar)."""
        return DocumentoPersonal.objects.create(
            usuario=persona, tipo='SEGURIDAD_SOCIAL', archivo=archivo('ss.pdf'),
            fecha_vencimiento=timezone.localdate() + datetime.timedelta(days=dias),
        )

    @classmethod
    def cliente(cls, nombre='Transportes del Norte S.A.S.', **extra):
        datos = {'identificacion': '900123456-1', 'direccion': 'Cra 10 # 20-30',
                 'email': 'contacto@cliente.co'}
        datos.update(extra)
        cliente = Cliente.objects.create(nombre=nombre, **datos)
        if cls.CARTERA_AUTOMATICA:
            cliente.asesoras.add(*User.objects.filter(groups__name='Asesores'))
        return cliente

    @staticmethod
    def vehiculo(placa='WHB123', **extra):
        # update_or_create: la migración 0092 (tipos de la flota) siembra las
        # placas reales de SOLMED (WGY347, VCP886, OBB178…) en la base de
        # pruebas, y crearlas de nuevo violaba la placa única.
        datos = {'marca': 'Kenworth', 'modelo': '2019', 'capacidad': '10 m³'}
        datos.update(extra)
        return Vehiculo.objects.update_or_create(placa=placa, defaults=datos)[0]

    @classmethod
    def programacion(cls, cliente=None, conductor=None, vehiculo=None,
                     ayudante=None, fecha=None, **extra):
        """Programación con UNA cuadrilla lista para convertirse en orden."""
        cliente = cliente or cls.cliente()
        vehiculo = vehiculo or cls.vehiculo()
        programacion = Programacion.objects.create(
            cliente=cliente, fecha=fecha or timezone.localdate(), **extra)
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=conductor,
            vehiculo=vehiculo, ayudante=ayudante)
        return programacion

    @classmethod
    def servicio_completo(cls):
        """
        El escenario típico: cliente, conductor con SS, camión y una orden ya
        generada desde su programación. Devuelve un dict con todas las piezas.
        """
        cliente = cls.cliente()
        conductor = cls.persona('conductor1', 'Conductores', 'Carlos', 'Pérez')
        cls.con_ss(conductor)
        asesor = cls.persona('asesor1', 'Asesores', 'Ana', 'Ruiz')
        vehiculo = cls.vehiculo()
        programacion = cls.programacion(
            cliente=cliente, conductor=conductor, vehiculo=vehiculo,
            observaciones_servicio='Succión de pozo séptico')
        orden = programacion.convertir_en_orden(asesor)
        # OJO con los nombres: las clases de prueba hacen
        # `self.__dict__.update(...)`, así que las claves NO pueden llamarse
        # como los ayudantes de esta clase (`cliente`, `vehiculo`, `persona`).
        return {
            'cli': cliente, 'conductor': conductor, 'asesor': asesor,
            'camion': vehiculo, 'programacion': programacion, 'orden': orden,
            'recorrido': orden.recorridos.first(),
        }

    # ---------- utilidades de sesión ----------

    def entrar(self, usuario):
        self.assertTrue(self.client.login(username=usuario.username, password=CLAVE))
        return usuario


# ============================================================
#  CONSECUTIVO DE ÓRDENES
# ============================================================
class ConsecutivoOrdenesTests(BaseCRM):
    """El número de orden arranca en 22207 y nunca lo calcula la base de datos."""

    def setUp(self):
        self.cli = self.cliente()
        self.asesor = self.persona('asesor', 'Asesores')

    def _orden(self):
        return OrdenServicio.objects.create(
            cliente=self.cli, asesor=self.asesor,
            direccion_servicio='Calle 1', descripcion='x')

    def test_la_primera_orden_arranca_en_el_numero_inicial(self):
        self.assertEqual(self._orden().numero_orden, OrdenServicio.NUMERO_INICIAL)

    def test_la_siguiente_orden_es_la_ultima_mas_uno(self):
        primera = self._orden()
        self.assertEqual(self._orden().numero_orden, primera.numero_orden + 1)

    def test_una_orden_historica_no_mueve_el_consecutivo_automatico(self):
        OrdenServicio.objects.create(
            numero_orden=15000, cliente=self.cli, asesor=self.asesor,
            direccion_servicio='', descripcion='histórica')
        self.assertEqual(self._orden().numero_orden, OrdenServicio.NUMERO_INICIAL)

    def test_la_programacion_muestra_el_numero_de_su_orden(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.persona('c1', 'Conductores'))
        self.assertIsNone(programacion.numero, "un borrador no tiene número todavía")
        orden = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(programacion.numero, orden.numero_orden)


# ============================================================
#  PROGRAMACIÓN → ORDEN (la única puerta de entrada)
# ============================================================
class ConversionProgramacionTests(BaseCRM):
    """`convertir_en_orden` es el corazón del sistema: qué crea y qué copia."""

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.cli = self.cliente()
        self.camion = self.vehiculo()

    def test_genera_la_orden_con_un_recorrido_por_cuadrilla_con_vehiculo(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion)
        # Una segunda cuadrilla SIN vehículo no genera recorrido.
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor)
        otro = self.vehiculo('ABC987')
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor, vehiculo=otro)

        orden = programacion.convertir_en_orden(self.asesor)

        self.assertEqual(orden.recorridos.count(), 2)
        self.assertEqual(
            sorted(r.vehiculo.placa for r in orden.recorridos.all()),
            sorted([self.camion.placa, otro.placa]))
        self.assertEqual(orden.cliente, self.cli)
        self.assertEqual(orden.asesor, self.asesor)

    def test_la_programacion_queda_convertida_y_enlazada(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion)
        orden = programacion.convertir_en_orden(self.asesor)
        programacion.refresh_from_db()
        self.assertEqual(programacion.estado, 'CONVERTIDA')
        self.assertEqual(programacion.orden_id, orden.pk)
        self.assertEqual(orden.programacion_origen, programacion)

    def test_convertir_dos_veces_no_duplica_la_orden(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion)
        primera = programacion.convertir_en_orden(self.asesor)
        segunda = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(primera.pk, segunda.pk)
        self.assertEqual(OrdenServicio.objects.count(), 1)

    def test_sin_cuadrilla_con_vehiculo_no_se_puede_convertir(self):
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor)
        self.assertFalse(programacion.puede_convertirse)
        with self.assertRaises(ValueError):
            programacion.convertir_en_orden(self.asesor)
        self.assertFalse(OrdenServicio.objects.exists())

    def test_el_recorrido_hereda_fecha_conductor_y_ayudantes(self):
        ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        ayudante2 = self.persona('ayudante2', 'Ayudantes', 'Iván', 'Mora')
        fecha = timezone.localdate() + datetime.timedelta(days=1)
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=fecha)
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, ayudante=ayudante, ayudante2=ayudante2)

        recorrido = programacion.convertir_en_orden(self.asesor).recorridos.first()

        self.assertEqual(recorrido.fecha_recorrido, fecha)
        self.assertEqual(recorrido.conductor, self.conductor)
        self.assertEqual(recorrido.ayudante, ayudante)
        self.assertEqual(recorrido.ayudante2, ayudante2)
        self.assertEqual(recorrido.estado, 'PROGRAMADO')

    def test_la_direccion_sale_del_tercero_antes_que_de_la_sede(self):
        sede = Sede.objects.create(cliente=self.cli, nombre='Sede Norte',
                                   direccion='Calle Sede 1')
        tercero = Tercero.objects.create(cliente=self.cli, nombre='Acopio Sur',
                                         direccion='Calle Tercero 9', ciudad='Cali',
                                         telefono='3001112233', persona_contacto='Pedro')
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            sede_cliente=sede, tercero=tercero, direccion='Escrita a mano')
        orden = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(orden.direccion_servicio, 'Calle Tercero 9')
        # Los datos del tercero quedan escritos en la descripción de la orden.
        self.assertIn('Acopio Sur', orden.descripcion)
        self.assertIn('Calle Tercero 9', orden.descripcion)
        self.assertIn('Pedro', orden.descripcion)

    def test_sin_tercero_la_direccion_sale_de_la_sede(self):
        sede = Sede.objects.create(cliente=self.cli, nombre='Sede Norte',
                                   direccion='Calle Sede 1')
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            sede_cliente=sede, direccion='Escrita a mano')
        orden = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(orden.direccion_servicio, 'Calle Sede 1')

    def test_sin_sede_ni_tercero_manda_la_direccion_escrita_y_luego_la_del_cliente(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            direccion='Escrita a mano')
        self.assertEqual(
            programacion.convertir_en_orden(self.asesor).direccion_servicio,
            'Escrita a mano')

        otra = self.programacion(
            cliente=self.cli, conductor=self.conductor,
            vehiculo=self.vehiculo('XYZ111'))
        self.assertEqual(
            otra.convertir_en_orden(self.asesor).direccion_servicio,
            self.cli.direccion)

    def test_el_checklist_operativo_se_arrastra_a_la_orden(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            bascula='PESAN', registro_fotografico='SI')
        orden = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(orden.bascula, 'PESAN')
        self.assertEqual(orden.registro_fotografico, 'SI')
        self.assertTrue(orden.requiere_bascula)
        self.assertTrue(orden.requiere_registro_fotografico)

    def test_sin_cantidad_de_transporte_la_orden_queda_pendiente_de_conciliar(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion)
        self.assertEqual(
            programacion.convertir_en_orden(self.asesor).estado_conciliacion,
            'PENDIENTE')

    def test_con_cantidad_de_transporte_la_orden_nace_conciliada(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            transporte_cantidad='12 m³')
        self.assertEqual(
            programacion.convertir_en_orden(self.asesor).estado_conciliacion,
            'CONCILIADA')

    def test_un_curso_vencido_impide_generar_la_orden(self):
        ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        DocumentoPersonal.objects.create(
            usuario=ayudante, tipo='CURSO_ALTURAS', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() - datetime.timedelta(days=1))
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate(), exige_curso_alturas='SI')
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, ayudante=ayudante)

        with self.assertRaises(ValueError) as caso:
            programacion.convertir_en_orden(self.asesor)
        self.assertIn('curso de alturas', str(caso.exception))
        self.assertFalse(OrdenServicio.objects.exists())

    def test_con_el_curso_vigente_la_orden_se_genera(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        DocumentoPersonal.objects.create(
            usuario=ayudante, tipo='CURSO_ALTURAS', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() + datetime.timedelta(days=100))
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate(), exige_curso_alturas='SI')
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, ayudante=ayudante)
        self.assertTrue(programacion.convertir_en_orden(self.asesor).pk)

    def test_cursos_faltantes_distingue_faltante_de_vencido_y_de_vigente(self):
        ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.assertEqual(
            cursos_faltantes_ayudante(ayudante, exige_alturas=True),
            ['no tiene cargado el curso de alturas'])

        DocumentoPersonal.objects.create(
            usuario=ayudante, tipo='CURSO_ALTURAS', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() - datetime.timedelta(days=5))
        motivos = cursos_faltantes_ayudante(ayudante, exige_alturas=True)
        self.assertEqual(len(motivos), 1)
        self.assertIn('vencido', motivos[0])

        DocumentoPersonal.objects.create(
            usuario=ayudante, tipo='CURSO_ALTURAS', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() + datetime.timedelta(days=5))
        self.assertEqual(cursos_faltantes_ayudante(ayudante, exige_alturas=True), [])

    def test_sin_cursos_exigidos_no_se_revisa_nada(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        self.assertEqual(cursos_faltantes_ayudante(ayudante), [])

    def test_el_resumen_del_checklist_traduce_el_formato_a_palabras(self):
        bascula = Bascula.objects.create(nombre='Báscula Centro')
        proveedor = Dispositor.objects.create(nombre='Gestor Ambiental S.A.')
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            paleada='SAVICOL', bascula='PESAN', bascula_sitio=bascula,
            responsable_sg='SI', registro_fotografico='SI',
            requiere_disposicion_final='SI', dispositor_final=proveedor,
            exige_curso_alturas='SI')
        izquierda, derecha = programacion.resumen_checklist()
        izquierda, derecha = dict(izquierda), dict(derecha)
        self.assertEqual(izquierda['PALEADA'], 'Palea Savicol')
        self.assertIn('Báscula Centro', izquierda['BÁSCULA'])
        self.assertEqual(izquierda['SE REALIZA DISPOSICIÓN'], 'Gestor Ambiental S.A.')
        self.assertEqual(derecha['SE REQUIERE SISO'], 'SÍ')
        self.assertIn('SUBIR FOTOS', derecha['REGISTRO FOTOGRÁFICO'])
        self.assertEqual(derecha['AYUDANTE CON CURSOS'], 'Alturas')

    def test_el_resumen_de_instrucciones_solo_lista_lo_marcado(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            succ_canecas=True, succ_canecas_cant='5', succ_tanques=False,
            transporte_tipo='Lodos', transporte_cantidad='12 m³')
        resumen = programacion.resumen_instrucciones()
        self.assertIn('Canecas (5)', resumen)
        self.assertIn('Residuo: Lodos (12 m³)', resumen)
        self.assertNotIn('Tanques', resumen)

    def test_las_instrucciones_del_asesor_viajan_completas_al_acta(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.camion,
            succ_pozos_septicos=True, succ_pozos_septicos_cant='3',
            sond_diametro='6 pulgadas', lavado_concepto='Tanque',
            transporte_tipo='Lodos')
        instrucciones = programacion.instrucciones_acta()
        # Todos los campos del acta que define el asesor están en el paquete.
        self.assertEqual(set(instrucciones),
                         set(Programacion.CAMPOS_INSTRUCCIONES_ACTA))
        self.assertTrue(instrucciones['succ_pozos_septicos'])
        self.assertEqual(instrucciones['sond_diametro'], '6 pulgadas')
        # Y son campos que el Manifiesto sabe recibir tal cual.
        campos_acta = {f.name for f in Manifiesto._meta.get_fields()}
        self.assertTrue(set(instrucciones).issubset(campos_acta))


# ============================================================
#  ESTADOS DE ORDEN Y RECORRIDO
# ============================================================
class EstadosDeLaOrdenTests(BaseCRM):
    """El estado de la orden se deduce de sus recorridos, nunca se escribe a mano."""

    def setUp(self):
        datos = self.servicio_completo()
        self.orden = datos['orden']
        self.recorrido = datos['recorrido']
        self.conductor = datos['conductor']
        self.asesor = datos['asesor']

    def test_una_orden_con_recorridos_pendientes_queda_en_ejecucion(self):
        # OJO: el estado se recalcula al crear cada recorrido, así que una orden
        # recién generada ya sale como EN_EJECUCION (PROGRAMADA solo queda para
        # las órdenes que se quedan sin ningún recorrido).
        self.assertEqual(self.orden.estado_orden, 'EN_EJECUCION')

    def test_una_orden_sin_recorridos_vuelve_a_programada(self):
        from gestion.models import _recalcular_estado_orden
        self.recorrido.delete()
        _recalcular_estado_orden(self.orden)
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_orden, 'PROGRAMADA')

    def test_con_todos_los_recorridos_completados_la_orden_queda_finalizada(self):
        self.recorrido.estado = 'COMPLETADO'
        self.recorrido.save()
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_orden, 'FINALIZADA')

    def test_con_parte_de_los_recorridos_completados_la_orden_esta_en_ejecucion(self):
        Recorrido.objects.create(
            orden=self.orden, vehiculo=self.vehiculo('OTR456'),
            conductor=self.conductor, fecha_recorrido=timezone.localdate())
        self.recorrido.estado = 'COMPLETADO'
        self.recorrido.save()
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_orden, 'EN_EJECUCION')

    def test_la_encuesta_de_cierre_marca_el_recorrido_completado(self):
        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO')
        EncuestaConductor.objects.create(
            recorrido=self.recorrido, presento_fatiga='NO',
            realizo_pausas_activas='SI', molestias_fisicas='NO',
            tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo='NO')
        self.recorrido.refresh_from_db()
        self.orden.refresh_from_db()
        self.assertEqual(self.recorrido.estado, 'COMPLETADO')
        self.assertEqual(self.orden.estado_orden, 'FINALIZADA')

    def test_una_orden_cancelada_no_cambia_de_estado_sola(self):
        self.orden.estado_orden = 'CANCELADA'
        self.orden.save()
        self.recorrido.estado = 'COMPLETADO'
        self.recorrido.save()
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_orden, 'CANCELADA')

    def test_el_responsable_y_los_auxiliares_del_acta_salen_del_recorrido(self):
        ayudante = self.persona('ayu', 'Ayudantes', 'Luis', 'Gómez')
        self.recorrido.ayudante = ayudante
        self.recorrido.save()
        self.assertEqual(self.recorrido.responsable_empresa, 'Carlos Pérez')
        self.assertEqual(self.recorrido.auxiliares, ('Luis Gómez', ''))

    def test_sin_conductor_el_responsable_queda_vacio(self):
        self.recorrido.conductor = None
        self.recorrido.save()
        self.assertEqual(self.recorrido.responsable_empresa, '')


# ============================================================
#  ACTA DE SERVICIO (Manifiesto): el asistente del conductor
# ============================================================
class ActaDeServicioTests(BaseCRM):
    """
    Lo que el conductor llena, lo que NO llena (viene del asesor) y las
    protecciones del acta ya firmada.
    """

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.programacion.succ_pozos_septicos = True
        self.programacion.succ_pozos_septicos_cant = '3'
        self.programacion.transporte_tipo = 'Lodos'
        self.programacion.save()
        self.ayudante = self.persona('ayu', 'Ayudantes', 'Luis', 'Gómez')
        self.recorrido.ayudante = self.ayudante
        self.recorrido.save()

    def url_paso(self, paso='paso3'):
        return reverse('gestion:firmar_manifiesto_step',
                       args=[self.recorrido.pk, paso])

    def datos_hoja(self, **extra):
        datos = {
            'tiempo_inicio_operativo': '07:00',
            'tiempo_final_operativo': '11:30',
            'hora_salida_solmed': '06:00',
            'hora_llegada_solmed': '13:00',
        }
        datos.update(extra)
        return datos

    def test_la_hoja_del_conductor_es_un_solo_paso_y_sin_tiempos(self):
        """Oct-2026: los tiempos los llena el asesor; el conductor guarda y vuelve."""
        self.entrar(self.conductor)
        hoja = self.client.get(self.url_paso('paso3'))
        for campo in ('tiempo_inicio_operativo', 'hora_salida_solmed', 'hora_llegada_solmed',
                      'nov-VARADA-hora_inicio'):
            self.assertNotContains(hoja, f'name="{campo}"', msg_prefix=campo)
        self.assertNotContains(hoja, 'Tiempos de recorrido')
        self.assertContains(hoja, 'name="observaciones"', msg_prefix="las observaciones van aquí mismo")
        self.assertContains(hoja, 'name="nov-VARADA-observacion"')

        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(observaciones='Todo normal'))
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]))
        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertEqual(acta.observaciones, 'Todo normal')
        self.assertIsNone(acta.tiempo_inicio_operativo, "aunque los mande, el conductor no escribe tiempos")
        self.assertIsNotNone(acta.datos_conductor_en, "queda la marca de que guardó la hoja")
        self.assertEqual(acta.estado_firma, 'PENDIENTE_FIRMA')
        # Su paso 2 ya no existe: lo devuelve a la hoja.
        self.assertRedirects(self.client.get(self.url_paso('paso4')), self.url_paso('paso3'))

    def test_el_asesor_sigue_llenando_los_tiempos_en_dos_pasos(self):
        self.entrar(self.asesor)
        hoja = self.client.get(self.url_paso('paso3'))
        self.assertContains(hoja, 'name="tiempo_inicio_operativo"')
        self.assertContains(hoja, 'name="nov-VARADA-hora_inicio"')
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja())
        self.assertRedirects(respuesta, self.url_paso('paso4'))
        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertEqual(acta.tiempo_inicio_operativo, datetime.time(7, 0))
        self.assertEqual(acta.hora_llegada_solmed, datetime.time(13, 0))
        self.assertEqual(self.client.get(self.url_paso('paso4')).status_code, 200)

    def test_guardar_la_hoja_del_conductor_no_borra_lo_que_lleno_el_asesor(self):
        acta = Manifiesto.objects.create(recorrido=self.recorrido, tiempo_inicio_operativo=datetime.time(7, 0),
                                         hora_salida_solmed=datetime.time(6, 0))
        NovedadOperacional.objects.create(manifiesto=acta, tipo='VARADA', observacion='Llanta',
                                          hora_inicio=datetime.time(8, 0), hora_final=datetime.time(9, 0))
        self.entrar(self.conductor)
        self.client.post(self.url_paso('paso3'), {
            'nov-VARADA-marcada': 'on', 'nov-VARADA-observacion': 'Se pinchó una llanta',
            'observaciones': 'Listo'})
        acta.refresh_from_db()
        self.assertEqual(acta.tiempo_inicio_operativo, datetime.time(7, 0))
        self.assertEqual(acta.hora_salida_solmed, datetime.time(6, 0))
        novedad = acta.novedades_operacionales.get()
        self.assertEqual(novedad.observacion, 'Se pinchó una llanta')
        self.assertEqual((novedad.hora_inicio, novedad.hora_final), (datetime.time(8, 0), datetime.time(9, 0)),
                         "las horas de la novedad son del asesor: no se pierden")

    def test_el_acta_copia_las_instrucciones_del_asesor_no_lo_que_mande_el_conductor(self):
        self.entrar(self.conductor)
        # El conductor intenta colar instrucciones y nombres que no le tocan.
        self.client.post(self.url_paso('paso3'), self.datos_hoja(
            succ_canecas='on', succ_pozos_septicos_cant='999',
            auxiliar1='Quien yo diga',
            nombre_responsable_empresa='Otro nombre'))

        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertTrue(acta.succ_pozos_septicos, "vino de la programación")
        self.assertEqual(acta.succ_pozos_septicos_cant, '3')
        self.assertFalse(acta.succ_canecas, "el conductor no define el servicio")
        self.assertEqual(acta.auxiliar1, 'Luis Gómez')
        self.assertEqual(acta.nombre_responsable_empresa, 'Carlos Pérez')

    def test_el_cierre_del_asesor_guarda_las_observaciones_sin_perder_los_tiempos(self):
        self.entrar(self.asesor)
        self.client.post(self.url_paso('paso3'), self.datos_hoja())
        respuesta = self.client.post(self.url_paso('paso4'), {'observaciones': 'Todo normal'})
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden', args=[self.orden.pk]),
                             fetch_redirect_response=False)
        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertEqual(acta.observaciones, 'Todo normal')
        self.assertEqual(acta.tiempo_inicio_operativo, datetime.time(7, 0),
                         "el cierre no debe perder lo del paso anterior")

    def test_las_novedades_operacionales_se_guardan_y_al_desmarcarlas_se_borran(self):
        self.entrar(self.conductor)
        self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'nov-VARADA-marcada': 'on',
            'nov-VARADA-observacion': 'Se pinchó una llanta',
            'nov-VARADA-hora_inicio': '08:00',
            'nov-VARADA-hora_final': '09:00',
        }))
        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        novedad = acta.novedades_operacionales.get()
        self.assertEqual(novedad.tipo, 'VARADA')
        self.assertEqual(novedad.observacion, 'Se pinchó una llanta')
        self.assertIsNone(novedad.hora_inicio, "las horas de la novedad no son del conductor")

        # Volver a guardar sin marcarla la elimina.
        self.client.post(self.url_paso('paso3'), self.datos_hoja())
        self.assertFalse(NovedadOperacional.objects.exists())

    def test_el_control_de_acpm_ya_no_lo_llena_nadie(self):
        """Oct-2026: ni el conductor ni la oficina; lo guardado antes se conserva."""
        acta = Manifiesto.objects.create(recorrido=self.recorrido)
        MedidaACPM.objects.create(manifiesto=acta, tipo='INICIAL', medida='3/4')
        for usuario in (self.conductor, self.asesor):
            with self.subTest(usuario=usuario.username):
                self.entrar(usuario)
                hoja = self.client.get(self.url_paso('paso3'))
                self.assertNotContains(hoja, 'Control de ACPM')
                self.assertNotContains(hoja, 'name="acpm-')
                self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
                    'acpm-INICIAL-medida': '1/2 tanque', 'acpm-FINAL-medida': 'lleno',
                    'observaciones': 'ok'}))
                self.assertEqual(list(MedidaACPM.objects.values_list('medida', flat=True)),
                                 ['3/4'], "no escribe ACPM y no borra lo histórico")

    def test_la_oficina_anota_las_horas_de_cada_ayudante_debajo_de_los_tiempos(self):
        ayudante2 = self.persona('ayu2', 'Ayudantes', 'Pedro', 'Ríos')
        self.recorrido.ayudante2 = ayudante2
        self.recorrido.save()
        self.entrar(self.asesor)
        hoja = self.client.get(self.url_paso('paso3')).content.decode()
        self.assertLess(hoja.index('Tiempos de recorrido'), hoja.index('Horas de los ayudantes'))
        self.assertIn('Luis Gómez', hoja)
        self.assertIn('Pedro Ríos', hoja)
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'ayu1-hora_inicio': '05:30', 'ayu1-hora_fin': '14:00',
            'ayu2-hora_inicio': '06:00', 'ayu2-hora_fin': '12:15'}))
        self.assertRedirects(respuesta, self.url_paso('paso4'))
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.horas_de_ayudante(self.ayudante),
                         (datetime.time(5, 30), datetime.time(14, 0)))
        self.assertEqual(self.recorrido.horas_de_ayudante(ayudante2),
                         (datetime.time(6, 0), datetime.time(12, 15)))
        # Al volver, la hoja las trae puestas.
        self.assertContains(self.client.get(self.url_paso('paso3')), 'value="05:30"')
        # No van en el acta ni en su formato.
        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertEqual(acta.hora_salida_solmed, datetime.time(6, 0))
        detalle = self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk]))
        self.assertNotContains(detalle, '05:30')

    def test_la_hora_final_del_ayudante_sin_la_de_inicio_no_se_guarda(self):
        self.entrar(self.asesor)
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'ayu1-hora_fin': '14:00'}))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Escribe también la hora de inicio.')
        self.recorrido.refresh_from_db()
        self.assertIsNone(self.recorrido.hora_fin_ayudante)

    def test_el_conductor_no_ve_ni_escribe_las_horas_de_los_ayudantes(self):
        self.entrar(self.conductor)
        hoja = self.client.get(self.url_paso('paso3'))
        self.assertNotContains(hoja, 'Horas de los ayudantes')
        self.assertNotContains(hoja, 'name="ayu1-hora_inicio"')
        self.client.post(self.url_paso('paso3'), {
            'ayu1-hora_inicio': '05:30', 'ayu1-hora_fin': '14:00', 'observaciones': 'ok'})
        self.recorrido.refresh_from_db()
        self.assertIsNone(self.recorrido.hora_inicio_ayudante)

    def test_la_oficina_descuenta_horas_a_cada_persona_con_su_motivo(self):
        self.entrar(self.asesor)
        hoja = self.client.get(self.url_paso('paso3')).content.decode()
        self.assertIn('Descuento de horas', hoja)
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-conductor-descontar': 'on', 'des-conductor-horas': '1',
            'des-conductor-minutos': '0', 'des-conductor-motivo': 'Almuerzo',
            'ayu1-hora_inicio': '07:00', 'ayu1-hora_fin': '12:00',
            'des-ayudante-descontar': 'on', 'des-ayudante-horas': '0',
            'des-ayudante-minutos': '30', 'des-ayudante-motivo': 'Desayuno'}))
        self.assertRedirects(respuesta, self.url_paso('paso4'))
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.conductor), (60, 'Almuerzo'))
        self.assertEqual(self.recorrido.descuento_de(self.ayudante), (30, 'Desayuno'))
        # Al volver, la hoja lo trae puesto; y no sale en el acta.
        self.assertContains(self.client.get(self.url_paso('paso3')), 'value="Almuerzo"')
        detalle = self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk]))
        self.assertNotContains(detalle, 'Almuerzo')
        # Desmarcar la casilla quita el descuento.
        self.client.post(self.url_paso('paso3'), self.datos_hoja())
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.conductor), (0, ''))

    def test_el_descuento_exige_tiempo_y_motivo(self):
        self.entrar(self.asesor)
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-conductor-descontar': 'on', 'des-conductor-horas': '1',
            'des-conductor-minutos': '0'}))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Escribe el motivo del descuento.')
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-conductor-descontar': 'on', 'des-conductor-horas': '0',
            'des-conductor-minutos': '0', 'des-conductor-motivo': 'Almuerzo'}))
        self.assertContains(respuesta, 'Elige cuánto tiempo se descuenta.')
        # Solo valen los valores de los selectores (nada de 7 minutos ni 30 horas).
        for horas, minutos in (('1', '7'), ('30', '0'), ('una', '0')):
            respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
                'des-conductor-descontar': 'on', 'des-conductor-horas': horas,
                'des-conductor-minutos': minutos, 'des-conductor-motivo': 'Almuerzo'}))
            self.assertContains(respuesta, 'Elige un valor de la lista.')
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.conductor), (0, ''))
        # Una hora y media.
        self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-conductor-descontar': 'on', 'des-conductor-horas': '1',
            'des-conductor-minutos': '30', 'des-conductor-motivo': 'Almuerzo'}))
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.conductor), (90, 'Almuerzo'))
        # Al volver, los selectores traen lo guardado.
        hoja = self.client.get(self.url_paso('paso3'))
        self.assertContains(hoja, '<option value="1" selected>1 h</option>', html=False)
        self.assertContains(hoja, '<option value="30" selected>30 min</option>', html=False)

    def test_el_descuento_no_puede_pasar_del_tiempo_trabajado(self):
        self.entrar(self.asesor)
        # El conductor trabajó de 06:00 a 13:00 (7 h): 8 h no caben, 7 h sí.
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-conductor-descontar': 'on', 'des-conductor-horas': '8',
            'des-conductor-minutos': '0', 'des-conductor-motivo': 'Almuerzo'}))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'El descuento (8 h) es mayor que el tiempo trabajado (7 h).')
        self.assertFalse(Manifiesto.objects.exists(), "no guarda nada de la hoja")
        # El ayudante sin sus horas no tiene de dónde descontar.
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-ayudante-descontar': 'on', 'des-ayudante-horas': '1',
            'des-ayudante-minutos': '0', 'des-ayudante-motivo': 'Almuerzo'}))
        self.assertContains(respuesta, 'anota primero la hora de inicio y la final')
        # Con sus horas (2 h), 2 h 30 min no caben.
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'ayu1-hora_inicio': '08:00', 'ayu1-hora_fin': '10:00',
            'des-ayudante-descontar': 'on', 'des-ayudante-horas': '2',
            'des-ayudante-minutos': '30', 'des-ayudante-motivo': 'Almuerzo'}))
        self.assertContains(respuesta, 'es mayor que el tiempo trabajado (2 h)')
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.ayudante), (0, ''))
        self.client.post(self.url_paso('paso3'), self.datos_hoja(**{
            'des-conductor-descontar': 'on', 'des-conductor-horas': '7',
            'des-conductor-minutos': '0', 'des-conductor-motivo': 'Almuerzo'}))
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.conductor), (420, 'Almuerzo'))

    def test_el_conductor_no_ve_ni_escribe_el_descuento_de_horas(self):
        self.entrar(self.conductor)
        self.assertNotContains(self.client.get(self.url_paso('paso3')), 'name="des-conductor-descontar"')
        self.client.post(self.url_paso('paso3'), {
            'des-conductor-descontar': 'on', 'des-conductor-horas': '1',
            'des-conductor-motivo': 'Almuerzo', 'observaciones': 'ok'})
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.descuento_de(self.conductor), (0, ''))

    def test_otro_conductor_no_puede_llenar_un_acta_ajena(self):
        intruso = self.persona('conductor2', 'Conductores')
        self.entrar(intruso)
        respuesta = self.client.post(self.url_paso('paso3'), self.datos_hoja())
        self.assertRedirects(respuesta, reverse('gestion:dashboard_redirect'),
                             target_status_code=302)
        self.assertFalse(Manifiesto.objects.exists())

    def test_con_el_acta_firmada_el_conductor_ya_no_entra_al_asistente(self):
        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO')
        self.entrar(self.conductor)
        respuesta = self.client.get(self.url_paso('paso3'))
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden_conductor',
                                                args=[self.orden.pk]))

    def test_gestion_si_corrige_los_datos_de_un_acta_firmada_sin_desfirmarla(self):
        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO',
                                  nombre_responsable_cliente='Quien recibió')
        self.entrar(self.asesor)
        self.client.post(self.url_paso('paso3'), self.datos_hoja())
        self.client.post(self.url_paso('paso4'), {'observaciones': 'Corregido'})

        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertEqual(acta.estado_firma, 'FIRMADO',
                         "corregir datos NUNCA debe desfirmar el acta")
        self.assertEqual(acta.nombre_responsable_cliente, 'Quien recibió')
        self.assertEqual(acta.observaciones, 'Corregido')

    def test_el_qr_crea_el_acta_si_todavia_no_existe(self):
        self.entrar(self.asesor)
        respuesta = self.client.get(reverse('gestion:manifiesto_qr',
                                            args=[self.recorrido.pk]))
        self.assertEqual(respuesta.status_code, 200)
        acta = Manifiesto.objects.get(recorrido=self.recorrido)
        self.assertTrue(acta.succ_pozos_septicos, "nace con lo que definió el asesor")
        self.assertEqual(acta.auxiliar1, 'Luis Gómez')
        self.assertIn(str(acta.token_publico), respuesta.content.decode())

    def test_el_qr_no_duplica_ni_pisa_el_acta_existente(self):
        self.entrar(self.asesor)
        self.client.post(self.url_paso('paso3'), self.datos_hoja())
        acta = Manifiesto.objects.get(recorrido=self.recorrido)

        self.client.get(reverse('gestion:manifiesto_qr', args=[self.recorrido.pk]))

        self.assertEqual(Manifiesto.objects.count(), 1)
        acta.refresh_from_db()
        self.assertEqual(acta.tiempo_inicio_operativo, datetime.time(7, 0))

    def test_el_aviso_de_acta_incompleta_mira_si_se_guardo_la_hoja(self):
        acta = Manifiesto.objects.create(recorrido=self.recorrido)
        self.assertFalse(_acta_lista_para_firmar(acta), "abrir el QR crea el acta, pero vacía")
        acta.datos_conductor_en = timezone.now()
        self.assertTrue(_acta_lista_para_firmar(acta))
        vieja = Manifiesto(tiempo_inicio_operativo=datetime.time(7, 0))
        self.assertTrue(_acta_lista_para_firmar(vieja), "las de antes cuentan si tienen tiempos")

    def test_el_qr_avisa_segun_quien_lo_mira(self):
        url = reverse('gestion:manifiesto_qr', args=[self.recorrido.pk])
        self.entrar(self.conductor)
        self.assertContains(self.client.get(url), 'Primero guarda los datos del servicio.')
        self.client.post(self.url_paso('paso3'), {'observaciones': 'ok'})
        self.assertNotContains(self.client.get(url), 'Primero guarda los datos del servicio.')
        self.entrar(self.asesor)
        respuesta = self.client.get(url)
        self.assertContains(respuesta, 'El acta aún no tiene los tiempos.')
        self.assertNotContains(respuesta, 'kilómetros')

    def test_la_tarea_de_los_datos_se_cumple_al_guardar_la_hoja_no_al_abrir_el_qr(self):
        url = reverse('gestion:detalle_orden_conductor', args=[self.orden.pk])
        self.entrar(self.conductor)
        self.client.get(reverse('gestion:manifiesto_qr', args=[self.recorrido.pk]))
        datos = self.client.get(url).context['tareas'][0]
        self.assertEqual(datos['titulo'], 'Llena los datos del servicio')
        self.assertFalse(datos['hecha'])
        self.client.post(self.url_paso('paso3'), {})
        datos = self.client.get(url).context['tareas'][0]
        self.assertTrue(datos['hecha'])
        self.assertEqual(datos['boton'], 'Corregir')

    def test_el_sondeo_del_estado_del_acta_es_solo_de_quien_la_gestiona(self):
        intruso = self.persona('curioso', 'Conductores')
        self.entrar(intruso)
        respuesta = self.client.get(reverse('gestion:manifiesto_estado',
                                            args=[self.recorrido.pk]))
        self.assertEqual(respuesta.status_code, 403)

        self.entrar(self.conductor)
        respuesta = self.client.get(reverse('gestion:manifiesto_estado',
                                            args=[self.recorrido.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(respuesta.json()['firmado'])

    def test_el_conductor_no_descarga_el_acta_como_documento(self):
        Manifiesto.objects.create(recorrido=self.recorrido)
        self.entrar(self.conductor)
        self.assertEqual(
            self.client.get(reverse('gestion:acta_formato',
                                    args=[self.recorrido.pk])).status_code, 403)
        self.assertEqual(
            self.client.get(reverse('gestion:acta_pdf',
                                    args=[self.recorrido.pk])).status_code, 403)

    def test_el_acta_en_formato_documento_precarga_lo_del_asesor_sin_guardarla(self):
        self.entrar(self.asesor)
        respuesta = self.client.get(reverse('gestion:acta_formato',
                                            args=[self.recorrido.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context['estado_acta'], 'PENDIENTE')
        self.assertFalse(Manifiesto.objects.exists(),
                         "previsualizar el acta no debe crearla")


# ============================================================
#  FIRMA DEL CLIENTE (página pública del QR)
# ============================================================
class FirmaDelClienteTests(BaseCRM):
    """El endpoint público: valida la firma, es de un solo uso y no confía en nada."""

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.acta = Manifiesto.objects.create(
            recorrido=self.recorrido, tiempo_inicio_operativo=datetime.time(7, 0))
        self.url = reverse('gestion:encuesta_publica', args=[self.acta.token_publico])

    def datos_firma(self, **extra):
        datos = {campo: '4' for campo in (
            'eval_atencion', 'eval_amabilidad', 'eval_solucion_inquietudes',
            'eval_asesoria', 'eval_puntualidad', 'eval_calidad_servicio',
            'eval_oportunidad', 'eval_cumplimiento_condiciones',
            'eval_solucion_problemas', 'eval_volveria_contratar',
            'eval_nos_recomendaria')}
        datos['nombre_responsable_cliente'] = 'María del cliente'
        datos['signature_data'] = firma_data_uri()
        datos.update(extra)
        return datos

    def test_la_pagina_publica_se_abre_sin_iniciar_sesion(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_cada_calificacion_ofrece_solo_sus_opciones(self):
        """Sin la opción vacía «---------», que el cliente veía marcada (oct-2026)."""
        respuesta = self.client.get(self.url)
        self.assertNotContains(respuesta, 'name="eval_atencion" value=""')
        self.assertNotIn('', [v for v, _ in respuesta.context['form'].fields['eval_atencion'].choices])

    def test_un_token_inventado_no_existe(self):
        import uuid
        self.assertEqual(self.client.get(reverse(
            'gestion:encuesta_publica', args=[uuid.uuid4()])).status_code, 404)

    def test_firmar_marca_el_acta_y_guarda_la_imagen_y_las_calificaciones(self):
        self.client.post(self.url, self.datos_firma())
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'FIRMADO')
        self.assertEqual(self.acta.nombre_responsable_cliente, 'María del cliente')
        self.assertTrue(self.acta.firma_cliente.name)
        self.assertEqual(self.acta.eval_atencion, 4)

    def test_el_enlace_es_de_un_solo_uso(self):
        self.client.post(self.url, self.datos_firma())
        respuesta = self.client.post(
            self.url, self.datos_firma(nombre_responsable_cliente='Otro'))
        self.assertContains(respuesta, 'firmad', status_code=200)
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.nombre_responsable_cliente, 'María del cliente',
                         "un acta firmada no se vuelve a firmar")

    def test_una_firma_que_no_es_png_se_rechaza(self):
        basura = 'data:image/svg+xml;base64,' + base64.b64encode(
            b'<svg onload=alert(1)>').decode()
        self.client.post(self.url, self.datos_firma(signature_data=basura))
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')
        self.assertFalse(self.acta.firma_cliente)

    def test_un_png_falso_con_la_cabecera_equivocada_se_rechaza(self):
        falso = 'data:image/png;base64,' + base64.b64encode(b'no soy un png').decode()
        self.client.post(self.url, self.datos_firma(signature_data=falso))
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')

    def test_una_firma_enorme_se_rechaza(self):
        gigante = 'data:image/png;base64,' + base64.b64encode(
            b'\x89PNG\r\n\x1a\n' + b'0' * (2 * 1024 * 1024 + 10)).decode()
        self.client.post(self.url, self.datos_firma(signature_data=gigante))
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')

    def test_sin_nombre_de_quien_recibe_no_se_firma(self):
        self.client.post(self.url, self.datos_firma(nombre_responsable_cliente=''))
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')

    def test_la_encuesta_de_satisfaccion_se_responde_completa(self):
        datos = self.datos_firma()
        del datos['eval_puntualidad']
        self.client.post(self.url, datos)
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')

    def test_si_falla_guardar_la_firma_el_acta_no_queda_firmada(self):
        with patch('gestion.views._guardar_firma_cliente',
                   side_effect=OSError('storage caído')):
            with self.assertRaises(OSError):
                self.client.post(self.url, self.datos_firma())
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA',
                         "la firma y el estado van en la misma transacción")


# ============================================================
#  ENCUESTA DE CIERRE DEL CONDUCTOR (PESV)
# ============================================================
class EncuestaDeCierreTests(BaseCRM):
    """Siete preguntas de seguridad vial; cierra el servicio y exige la firma previa."""

    RESPUESTAS_LIMPIAS = {
        'presento_fatiga': 'NO', 'realizo_pausas_activas': 'SI',
        'molestias_fisicas': 'NO', 'tiempos_adecuados': 'SI',
        'cabina_optima': 'SI', 'zonas_seguras_descanso': 'SI',
        'condicion_riesgo': 'NO',
    }

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.url = reverse('gestion:encuesta_conductor', args=[self.recorrido.pk])

    def firmar(self):
        return Manifiesto.objects.create(
            recorrido=self.recorrido, estado_firma='FIRMADO')

    def test_cada_pregunta_ofrece_solo_si_y_no(self):
        """Sin la opción vacía «---------», que salía marcada como un tercer botón (oct-2026)."""
        self.firmar()
        self.entrar(self.conductor)
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertNotContains(respuesta, 'type="radio" name="presento_fatiga" value=""')
        form = respuesta.context['form']
        self.assertEqual([v for v, _ in form.fields['presento_fatiga'].choices], ['SI', 'NO'])

    def test_sin_acta_firmada_no_se_puede_cerrar_el_servicio(self):
        Manifiesto.objects.create(recorrido=self.recorrido)
        self.entrar(self.conductor)
        respuesta = self.client.post(self.url, self.RESPUESTAS_LIMPIAS)
        self.assertRedirects(respuesta, reverse('gestion:dashboard_redirect'),
                             target_status_code=302)
        self.assertFalse(EncuestaConductor.objects.exists())
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.estado, 'PROGRAMADO')

    def test_con_el_acta_firmada_la_encuesta_cierra_el_servicio(self):
        self.firmar()
        self.entrar(self.conductor)
        self.client.post(self.url, self.RESPUESTAS_LIMPIAS)
        self.recorrido.refresh_from_db()
        self.orden.refresh_from_db()
        self.assertTrue(EncuestaConductor.objects.exists())
        self.assertEqual(self.recorrido.estado, 'COMPLETADO')
        self.assertEqual(self.orden.estado_orden, 'FINALIZADA')

    def test_reportar_una_condicion_de_riesgo_exige_tipo_y_descripcion(self):
        datos = dict(self.RESPUESTAS_LIMPIAS, condicion_riesgo='SI')
        form = EncuestaConductorForm(datos)
        self.assertFalse(form.is_valid())
        self.assertIn('tipo_incidente', form.errors)
        self.assertIn('descripcion_incidente', form.errors)

        form = EncuestaConductorForm(dict(
            datos, tipo_incidente='FALLA_MECANICA',
            descripcion_incidente='Se varó en la vía'))
        self.assertTrue(form.is_valid(), form.errors)

    def test_sin_condicion_de_riesgo_no_se_guarda_detalle_del_evento(self):
        form = EncuestaConductorForm(dict(
            self.RESPUESTAS_LIMPIAS, tipo_incidente='FALLA_MECANICA',
            descripcion_incidente='algo'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['tipo_incidente'], '')
        self.assertEqual(form.cleaned_data['descripcion_incidente'], '')

    def test_las_siete_preguntas_son_obligatorias(self):
        datos = dict(self.RESPUESTAS_LIMPIAS)
        del datos['cabina_optima']
        form = EncuestaConductorForm(datos)
        self.assertFalse(form.is_valid())
        self.assertIn('cabina_optima', form.errors)

    def test_las_alertas_dependen_de_la_pregunta(self):
        encuesta = EncuestaConductor(recorrido=self.recorrido,
                                     **self.RESPUESTAS_LIMPIAS)
        self.assertFalse(encuesta.tiene_alertas)

        # En fatiga la alerta es responder SÍ...
        encuesta.presento_fatiga = 'SI'
        self.assertTrue(encuesta.tiene_alertas)
        # ...y en las pausas activas, responder NO.
        encuesta.presento_fatiga = 'NO'
        encuesta.realizo_pausas_activas = 'NO'
        self.assertTrue(encuesta.tiene_alertas)

    def test_una_encuesta_vieja_sin_respuestas_muestra_raya(self):
        encuesta = EncuestaConductor(recorrido=self.recorrido)
        respuestas = encuesta.respuestas()
        self.assertEqual(len(respuestas), 7)
        self.assertEqual(respuestas[0]['respuesta'], '—')

    def test_el_conductor_no_baja_el_pdf_de_la_encuesta_solo_ve_sus_respuestas(self):
        """Ni el suyo ni el de otro (oct-2026): en pantalla sí ve lo que respondió."""
        self.firmar()
        EncuestaConductor.objects.create(
            recorrido=self.recorrido, **self.RESPUESTAS_LIMPIAS)
        url_pdf = reverse('gestion:encuesta_conductor_pdf', args=[self.recorrido.pk])
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(url_pdf).status_code, 403)
        pantalla = self.client.get(reverse('gestion:encuesta_conductor', args=[self.recorrido.pk]))
        self.assertContains(pantalla, 'Ya respondiste esta encuesta')
        tareas = self.client.get(reverse('gestion:detalle_orden_conductor',
                                         args=[self.orden.pk])).context['tareas']
        encuesta = next(t for t in tareas if t['titulo_corto'] == 'tu encuesta de cierre')
        self.assertEqual(encuesta['boton'], 'Ver tus respuestas')
        self.assertEqual(encuesta['url'], reverse('gestion:encuesta_conductor', args=[self.recorrido.pk]))
        self.assertNotIn('pdf', encuesta)
        intruso = self.persona('conductor2', 'Conductores')
        self.entrar(intruso)
        self.assertEqual(self.client.get(url_pdf).status_code, 403)

    def test_sin_encuesta_no_hay_pdf_que_descargar(self):
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(reverse(
            'gestion:encuesta_conductor_pdf', args=[self.recorrido.pk])).status_code, 404)


# ============================================================
#  COBERTURA DEL PERSONAL: SEGURIDAD SOCIAL **O** ARL
#  (pedido de la clienta: al que acaba de ingresar solo se le puede cargar
#   la afiliación a la ARL, y no debe salir en rojo por eso)
# ============================================================
class CoberturaConARLTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.nuevo = self.persona('nuevo', 'Conductores', 'Nuevo', 'Ingreso')
        self.camion = self.vehiculo()
        self.cli = self.cliente()

    def dar_arl(self, persona, dias=30):
        return DocumentoPersonal.objects.create(
            usuario=persona, tipo='ARL', archivo=archivo('arl.pdf'),
            fecha_vencimiento=timezone.localdate() + datetime.timedelta(days=dias))

    def test_la_arl_vigente_deja_al_trabajador_nuevo_al_dia(self):
        self.dar_arl(self.nuevo)
        docs = list(self.nuevo.documentos_personales.all())
        self.assertIsNotNone(_cobertura_vigente(docs))

    def test_sin_ninguno_de_los_dos_sigue_faltando(self):
        self.assertIsNone(_cobertura_vigente(
            list(self.nuevo.documentos_personales.all())))

    def test_una_arl_vencida_no_cubre(self):
        self.dar_arl(self.nuevo, dias=-1)
        self.assertIsNone(_cobertura_vigente(
            list(self.nuevo.documentos_personales.all())))

    def test_la_ficha_ya_no_le_reclama_la_seguridad_social(self):
        self.entrar(self.asesor)
        url = reverse('gestion:ficha_persona', args=[self.nuevo.pk])
        self.assertIn('Seguridad social o ARL vigente',
                      self.client.get(url).context['faltan_requeridos'])

        self.dar_arl(self.nuevo)
        contexto = self.client.get(url).context
        self.assertNotIn('Seguridad social o ARL vigente', contexto['faltan_requeridos'])
        self.assertTrue(contexto['ss_al_dia'])
        self.assertEqual(contexto['ss_vigente_doc'].tipo, 'ARL')

    def test_el_listado_de_personal_deja_de_marcarlo(self):
        self.dar_arl(self.nuevo)
        self.entrar(self.asesor)
        usuarios = {u.username: u for u in
                    self.client.get(reverse('gestion:lista_personal')).context['usuarios']}
        self.assertNotIn('Seguridad social o ARL vigente',
                         usuarios['nuevo'].doc_faltan or [])

    def test_con_la_arl_ya_se_le_puede_programar_un_servicio(self):
        """La exigencia al programar es estar cubierto, no la planilla."""
        self.entrar(self.asesor)
        datos = {
            'fecha': timezone.localdate().isoformat(), 'cliente': self.cli.pk,
            'hora_ingreso_bodega': '', 'sitio_inicio': '', 'hora_servicio': '',
            'sede_cliente': '', 'tercero': '', 'direccion': 'Calle 1',
            'observaciones_servicio': '', 'paleada': '', 'bascula': '',
            'bascula_sitio': '', 'registro_fotografico': '', 'responsable_sg': '',
            'requiere_disposicion_final': 'NO', 'dispositor_final': '',
            'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk, 'trasiego_vehiculo': '',
            'nombre_contacto_recibe': '',
            'cuadrilla-conductor': self.nuevo.pk, 'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': '', 'cuadrilla-ayudante2': '',
        }
        respuesta = self.client.post(reverse('gestion:crear_programacion'), datos)
        self.assertEqual(respuesta.status_code, 200, "sin cobertura no debe pasar")
        self.assertFalse(OrdenServicio.objects.exists())

        self.dar_arl(self.nuevo)
        self.client.post(reverse('gestion:crear_programacion'), datos)
        self.assertTrue(OrdenServicio.objects.exists(),
                        "con la ARL vigente ya se puede programar")

    def test_la_arl_exige_su_vigencia_al_cargarla(self):
        form = DocumentoPersonalForm(
            {'tipo': 'ARL', 'periodo': '', 'descripcion': '', 'fecha_vencimiento': ''},
            {'archivo': archivo('arl.pdf')})
        self.assertFalse(form.is_valid())
        self.assertIn('fecha_vencimiento', form.errors)

    def test_la_arl_avisa_con_la_misma_antelacion_que_la_seguridad_social(self):
        self.assertEqual(DocumentoPersonal(tipo='ARL').dias_alerta, 3)

    def test_la_seguridad_social_manda_sobre_la_arl_cuando_ya_existe(self):
        """Al mes siguiente entra la planilla y esa es la que rige."""
        self.dar_arl(self.nuevo, dias=5)
        ss = self.con_ss(self.nuevo, dias=40)
        self.assertEqual(_cobertura_vigente(
            list(self.nuevo.documentos_personales.all())), ss)

    def test_el_historial_de_cobertura_muestra_las_dos(self):
        self.dar_arl(self.nuevo)
        self.con_ss(self.nuevo)
        self.entrar(self.asesor)
        contexto = self.client.get(reverse(
            'gestion:historial_seguridad_social', args=[self.nuevo.pk])).context
        self.assertEqual(contexto['total'], 2)
        self.assertTrue(contexto['al_dia'])

    def test_el_correo_ofrece_la_arl_con_su_vigencia(self):
        arl = self.dar_arl(self.nuevo)
        resuelto = _resolver_adjunto_correo(f'personal:{arl.pk}')
        self.assertIn('ARL', resuelto['linea'])


# ============================================================
#  ACCESO POR ROL
# ============================================================
class AccesoPorRolTests(BaseCRM):
    """Cada rol ve lo suyo: la autorización va por grupo, no por permisos sueltos."""

    def setUp(self):
        self.admin = self.persona('admin', 'Administradores')
        self.superusuario = self.persona('root', superusuario=True)
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor', 'Conductores')
        self.talento = self.persona('talento', 'Talento Humano')
        self.planificador = self.persona('plani', 'Planificadores')

    def estado(self, usuario, nombre_url, *args):
        self.entrar(usuario)
        return self.client.get(reverse(nombre_url, args=args)).status_code

    def test_sin_iniciar_sesion_todo_lleva_al_login(self):
        for nombre in ('gestion:lista_ordenes', 'gestion:lista_clientes',
                       'gestion:lista_personal', 'gestion:dashboard',
                       'gestion:centro_correos', 'gestion:lista_vehiculos'):
            with self.subTest(url=nombre):
                respuesta = self.client.get(reverse(nombre))
                self.assertEqual(respuesta.status_code, 302)
                self.assertIn('/login/', respuesta.url)

    def test_las_ordenes_son_de_gestion(self):
        self.assertEqual(self.estado(self.asesor, 'gestion:lista_ordenes'), 200)
        self.assertEqual(self.estado(self.admin, 'gestion:lista_ordenes'), 200)
        self.assertEqual(self.estado(self.superusuario, 'gestion:lista_ordenes'), 200)
        self.assertEqual(self.estado(self.conductor, 'gestion:lista_ordenes'), 403)
        self.assertEqual(self.estado(self.talento, 'gestion:lista_ordenes'), 403)
        self.assertEqual(self.estado(self.planificador, 'gestion:lista_ordenes'), 403)

    def test_clientes_y_vehiculos_son_de_gestion(self):
        self.assertEqual(self.estado(self.asesor, 'gestion:lista_clientes'), 200)
        self.assertEqual(self.estado(self.admin, 'gestion:lista_vehiculos'), 200)
        self.assertEqual(self.estado(self.planificador, 'gestion:lista_clientes'), 403)
        self.assertEqual(self.estado(self.conductor, 'gestion:lista_clientes'), 403)
        self.assertEqual(self.estado(self.talento, 'gestion:lista_vehiculos'), 403)

    def test_el_modulo_de_personal_es_de_gestion_y_de_talento_humano(self):
        self.assertEqual(self.estado(self.talento, 'gestion:lista_personal'), 200)
        self.assertEqual(self.estado(self.asesor, 'gestion:lista_personal'), 200)
        self.assertEqual(self.estado(self.conductor, 'gestion:lista_personal'), 403)
        self.assertEqual(self.estado(self.planificador, 'gestion:lista_personal'), 403)

    def test_talento_humano_tiene_su_casa_en_el_listado_de_personal(self):
        self.entrar(self.talento)
        self.assertRedirects(self.client.get(reverse('gestion:dashboard_redirect')),
                             reverse('gestion:lista_personal'))
        self.assertEqual(self.client.get(reverse('gestion:calendario')).status_code, 403)

    def test_el_conductor_va_a_su_propio_tablero(self):
        self.entrar(self.conductor)
        self.assertRedirects(self.client.get(reverse('gestion:dashboard_redirect')),
                             reverse('gestion:dashboard_conductor'))

    def test_la_gerencia_y_los_usuarios_son_solo_de_administradores(self):
        # Nov-2026: «Reportes» se volvió el tablero de gerencia.
        self.assertEqual(self.estado(self.admin, 'gestion:gerencia'), 200)
        self.assertEqual(self.estado(self.admin, 'gestion:lista_usuarios'), 200)
        self.assertEqual(self.estado(self.asesor, 'gestion:gerencia'), 403)
        self.assertEqual(self.estado(self.asesor, 'gestion:lista_usuarios'), 403)

    def test_el_centro_de_correos_y_los_proveedores_son_de_asesores(self):
        self.assertEqual(self.estado(self.asesor, 'gestion:centro_correos'), 200)
        self.assertEqual(self.estado(self.asesor, 'gestion:lista_dispositores'), 200)
        self.assertEqual(self.estado(self.asesor, 'gestion:lista_proveedores'), 200)
        self.assertEqual(self.estado(self.planificador, 'gestion:centro_correos'), 403)
        self.assertEqual(self.estado(self.conductor, 'gestion:lista_proveedores'), 403)

    def test_mis_recorridos_es_solo_del_conductor(self):
        # Desde oct-2026 vive dentro de «Mi jornada»: la dirección vieja redirige.
        self.assertEqual(self.estado(self.conductor, 'gestion:mis_recorridos'), 302)
        self.assertEqual(self.estado(self.asesor, 'gestion:mis_recorridos'), 403)

    def test_la_planificacion_es_de_planificadores_y_administradores(self):
        self.assertEqual(self.estado(self.planificador, 'gestion:planificacion'), 200)
        self.assertEqual(self.estado(self.admin, 'gestion:planificacion'), 200)
        self.assertEqual(self.estado(self.asesor, 'gestion:planificacion'), 403)

    def test_las_banderas_del_menu_no_dependen_del_orden_de_los_grupos(self):
        """Un administrador que además es conductor sigue viendo el menú de gestión."""
        self.admin.groups.add(self.grupo('Conductores'))
        self.entrar(self.admin)
        contexto = self.client.get(reverse('gestion:lista_ordenes')).context
        self.assertTrue(contexto['es_administrador'])
        self.assertTrue(contexto['es_asesor'])
        self.assertFalse(contexto['es_conductor'])

    def test_talento_humano_solo_ve_su_modulo_en_el_menu(self):
        self.entrar(self.talento)
        contexto = self.client.get(reverse('gestion:lista_personal')).context
        self.assertTrue(contexto['es_talento_humano'])
        self.assertTrue(contexto['ve_personal'])
        self.assertFalse(contexto['es_asesor'])
        self.assertFalse(contexto['es_administrador'])

    def test_el_calendario_ya_no_es_del_conductor(self):
        """Se le quitó junto con el historial (oct-2026): ni la pantalla ni el feed."""
        datos = self.servicio_completo()
        self.entrar(datos['conductor'])
        self.assertEqual(self.client.get(reverse('gestion:feed_calendario')).status_code, 403)
        self.assertEqual(self.client.get(reverse('gestion:calendario')).status_code, 403)
        menu = self.client.get(reverse('gestion:dashboard_conductor')).content.decode()
        self.assertNotIn(f'href="{reverse("gestion:calendario")}"', menu)

    def test_el_feed_del_calendario_exige_sesion(self):
        respuesta = self.client.get(reverse('gestion:feed_calendario'))
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn('/login/', respuesta.url)


# ============================================================
#  TALENTO HUMANO: LÍMITES DE SU ALCANCE
# ============================================================
class LimitesDeTalentoHumanoTests(BaseCRM):
    """No puede tocar cuentas de gestión ni repartir roles por encima de sí mismo."""

    def setUp(self):
        self.talento = self.persona('talento', 'Talento Humano')
        self.asesor = self.persona('asesor', 'Asesores')
        self.ayudante = self.persona('ayudante', 'Ayudantes')
        self.superusuario = self.persona('root', superusuario=True)
        self.admin = self.persona('admin', 'Administradores')

    def test_no_puede_otorgar_roles_de_gestion(self):
        asignables = set(roles_asignables(self.talento).values_list('name', flat=True))
        self.assertNotIn('Administradores', asignables)
        self.assertNotIn('Asesores', asignables)
        self.assertNotIn('Planificadores', asignables)
        self.assertIn('Conductores', asignables)
        self.assertIn('Ayudantes', asignables)

    def test_gestion_si_puede_otorgar_cualquier_rol(self):
        asignables = set(roles_asignables(self.asesor).values_list('name', flat=True))
        self.assertIn('Administradores', asignables)

    def test_un_post_manipulado_con_rol_de_gestion_no_valida(self):
        from .forms import CrearUsuarioForm
        form = CrearUsuarioForm({
            'username': 'colado', 'first_name': 'Colado', 'last_name': 'Rol',
            'email': 'x@y.co', 'password1': CLAVE, 'password2': CLAVE,
            'grupo': self.grupo('Asesores').pk,
        }, autor=self.talento)
        self.assertFalse(form.is_valid())
        self.assertIn('grupo', form.errors)

    def test_no_edita_la_cuenta_de_un_asesor(self):
        self.entrar(self.talento)
        respuesta = self.client.get(
            reverse('gestion:editar_cuenta_persona', args=[self.asesor.pk]))
        self.assertRedirects(respuesta,
                             reverse('gestion:ficha_persona', args=[self.asesor.pk]))

    def test_si_edita_la_cuenta_de_un_ayudante(self):
        self.entrar(self.talento)
        respuesta = self.client.get(
            reverse('gestion:editar_cuenta_persona', args=[self.ayudante.pk]))
        self.assertEqual(respuesta.status_code, 200)

    def test_no_retira_a_un_asesor(self):
        self.entrar(self.talento)
        self.client.post(reverse('gestion:cambiar_estado_persona', args=[self.asesor.pk]))
        self.asesor.refresh_from_db()
        self.assertTrue(self.asesor.is_active)
        self.assertFalse(PerfilPersona.objects.get(usuario=self.asesor).retirado)

    def test_no_toca_los_documentos_del_expediente_de_gestion(self):
        documento = DocumentoPersonal.objects.create(
            usuario=self.asesor, tipo='CEDULA', archivo=archivo())
        self.entrar(self.talento)
        self.client.post(reverse('gestion:eliminar_documento_personal',
                                 args=[documento.pk]))
        self.assertTrue(DocumentoPersonal.objects.filter(pk=documento.pk).exists())

    def test_no_le_cambia_la_clave_a_un_asesor(self):
        self.entrar(self.talento)
        respuesta = self.client.get(
            reverse('gestion:cambiar_password_persona', args=[self.asesor.pk]))
        self.assertRedirects(respuesta,
                             reverse('gestion:ficha_persona', args=[self.asesor.pk]))

    def test_un_administrador_que_no_es_superusuario_no_toca_al_superusuario(self):
        self.entrar(self.admin)
        respuesta = self.client.get(
            reverse('gestion:editar_cuenta_persona', args=[self.superusuario.pk]))
        self.assertRedirects(
            respuesta, reverse('gestion:ficha_persona', args=[self.superusuario.pk]))


# ============================================================
#  PERSONAL Y EXPEDIENTE DOCUMENTAL
# ============================================================
class PersonalYExpedienteTests(BaseCRM):
    """Seguridad social por vigencia manual, alertas por tipo y estado retirado."""

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')

    def _imagen(self, nombre='foto.png', lado=8):
        """Una imagen PNG real y diminuta (ImageField la valida con Pillow)."""
        from io import BytesIO
        from PIL import Image
        buf = BytesIO(); Image.new('RGB', (lado, lado), (94, 140, 27)).save(buf, 'PNG')
        return SimpleUploadedFile(nombre, buf.getvalue(), content_type='image/png')

    def test_la_foto_de_la_persona_se_adjunta_y_sale_en_su_expediente(self):
        """Se sube al crear o editar (desde el celular abre la cámara) y encabeza el expediente."""
        self.entrar(self.persona('admin', superusuario=True))
        # Sin foto, el expediente muestra la inicial.
        ficha = self.client.get(reverse('gestion:ficha_persona', args=[self.conductor.pk]))
        self.assertContains(ficha, '<div class="fp-inicial" aria-hidden="true">C</div>')
        self.assertNotContains(ficha, '<img class="fp-foto"')
        # El formulario deja adjuntarla y viaja con archivos.
        editar = self.client.get(reverse('gestion:editar_cuenta_persona', args=[self.conductor.pk]))
        self.assertContains(editar, 'enctype="multipart/form-data"')
        self.assertContains(editar, 'name="foto"')
        self.assertContains(editar, 'accept="image/*"')
        # Crear una persona con su foto: la vista pasa los archivos al perfil.
        respuesta = self.client.post(reverse('gestion:crear_persona'), {
            'username': 'nueva', 'first_name': 'Luz', 'last_name': 'Mora', 'email': 'luz@x.co',
            'password1': CLAVE, 'password2': CLAVE, 'grupo': self.grupo('Asesores').pk,
            'numero_documento': '123', 'telefono': '', 'cargo': '', 'direccion': '',
            'foto': self._imagen('luz.png')})
        nueva = User.objects.get(username='nueva')
        self.assertEqual(respuesta.status_code, 302, respuesta.content[:300])
        self.assertTrue(nueva.perfil.foto, "la foto quedó guardada con el perfil")
        self.assertTrue(nueva.perfil.foto.name.startswith('personal/fotos/'))
        ficha = self.client.get(reverse('gestion:ficha_persona', args=[nueva.pk]))
        self.assertContains(ficha, f'<img class="fp-foto" src="{nueva.perfil.foto.url}"')
        self.assertNotContains(ficha, 'class="fp-inicial"')

    def test_la_lista_de_personal_muestra_la_foto_o_la_inicial(self):
        self.entrar(self.persona('admin', superusuario=True))
        lista = reverse('gestion:lista_personal')
        self.assertContains(self.client.get(lista),
                            '<span class="lp-inicial" aria-hidden="true">C</span>')
        perfil = self.conductor.perfil
        perfil.foto = self._imagen('carlos.png')
        perfil.save()
        respuesta = self.client.get(lista)
        self.assertContains(respuesta, f'<img class="lp-foto" src="{perfil.foto.url}"')
        self.assertNotContains(respuesta, '<span class="lp-inicial" aria-hidden="true">C</span>')

    def test_la_fecha_de_ingreso_y_la_arl_se_guardan_y_se_ven(self):
        self.entrar(self.persona('admin', superusuario=True))
        self.client.post(reverse('gestion:crear_persona'), {
            'username': 'nueva', 'first_name': 'Luz', 'last_name': 'Mora', 'email': 'luz@x.co',
            'password1': CLAVE, 'password2': CLAVE, 'grupo': self.grupo('Asesores').pk,
            'numero_documento': '123', 'telefono': '', 'cargo': '', 'direccion': '',
            'fecha_ingreso': '2026-03-15', 'arl': 'Positiva'})
        perfil = User.objects.get(username='nueva').perfil
        self.assertEqual((str(perfil.fecha_ingreso), perfil.arl), ('2026-03-15', 'Positiva'))
        ficha = self.client.get(reverse('gestion:ficha_persona', args=[perfil.usuario_id]))
        self.assertContains(ficha, '<strong>Fecha de ingreso:</strong> 15/03/2026')
        self.assertContains(ficha, '<strong>ARL:</strong> Positiva')
        # Ambos son opcionales y el formulario los trae puestos al editar.
        editar = self.client.get(reverse('gestion:editar_cuenta_persona', args=[perfil.usuario_id]))
        self.assertContains(editar, 'value="2026-03-15"')
        self.assertContains(editar, 'value="Positiva"')
        self.assertContains(editar, 'type="date"')

    def test_la_foto_tiene_que_ser_una_imagen_y_pesar_poco(self):
        from .forms import PerfilPersonaForm
        datos = {'numero_documento': '', 'telefono': '', 'cargo': '', 'direccion': ''}
        form = PerfilPersonaForm(datos, {'foto': SimpleUploadedFile('no.pdf', b'%PDF-1.4 x')})
        self.assertFalse(form.is_valid())
        self.assertIn('foto', form.errors, "un PDF no es una foto")
        pesada = self._imagen('pesada.png')
        pesada.size = PerfilPersonaForm.FOTO_MAX + 1
        form = PerfilPersonaForm(datos, {'foto': pesada})
        self.assertFalse(form.is_valid())
        self.assertIn('más de 5 MB', str(form.errors['foto']))
        form = PerfilPersonaForm(datos, {'foto': self._imagen()})
        self.assertTrue(form.is_valid(), form.errors)

    def test_la_seguridad_social_exige_su_vigencia_al_cargarla(self):
        form = DocumentoPersonalForm(
            {'tipo': 'SEGURIDAD_SOCIAL', 'periodo': '', 'descripcion': '',
             'fecha_vencimiento': ''},
            {'archivo': archivo('ss.pdf')})
        self.assertFalse(form.is_valid())
        self.assertIn('fecha_vencimiento', form.errors)

    def test_otro_documento_no_exige_vigencia_y_pierde_el_periodo(self):
        form = DocumentoPersonalForm(
            {'tipo': 'CEDULA', 'periodo': '2026-08', 'descripcion': '',
             'fecha_vencimiento': ''},
            {'archivo': archivo('cedula.pdf')})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['periodo'], '')

    def test_la_alerta_de_la_seguridad_social_es_de_tres_dias(self):
        doc = DocumentoPersonal(tipo='SEGURIDAD_SOCIAL')
        self.assertEqual(doc.dias_alerta, 3)
        self.assertEqual(DocumentoPersonal(tipo='LICENCIA').dias_alerta, 20)

    def test_vigente_vencido_y_por_vencer_se_calculan_con_la_fecha(self):
        hoy = timezone.localdate()
        vigente = DocumentoPersonal(tipo='SEGURIDAD_SOCIAL',
                                    fecha_vencimiento=hoy + datetime.timedelta(days=10))
        por_vencer = DocumentoPersonal(tipo='SEGURIDAD_SOCIAL',
                                       fecha_vencimiento=hoy + datetime.timedelta(days=2))
        vencido = DocumentoPersonal(tipo='SEGURIDAD_SOCIAL',
                                    fecha_vencimiento=hoy - datetime.timedelta(days=1))
        sin_fecha = DocumentoPersonal(tipo='CEDULA')

        self.assertTrue(vigente.vigente)
        self.assertFalse(vigente.por_vencer, "a 10 días la SS todavía no alerta")
        self.assertTrue(por_vencer.por_vencer)
        self.assertTrue(por_vencer.vigente, "por vencer NO es lo mismo que vencida")
        self.assertTrue(vencido.vencido)
        self.assertFalse(vencido.vigente)
        self.assertFalse(sin_fecha.vigente)
        self.assertIsNone(sin_fecha.dias_restantes)

    def test_la_licencia_alerta_a_veinte_dias(self):
        licencia = DocumentoPersonal(
            tipo='LICENCIA',
            fecha_vencimiento=timezone.localdate() + datetime.timedelta(days=15))
        self.assertTrue(licencia.por_vencer)

    def test_la_seguridad_social_vigente_es_la_de_mayor_vencimiento(self):
        hoy = timezone.localdate()
        vieja = DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=hoy + datetime.timedelta(days=2))
        nueva = DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=hoy + datetime.timedelta(days=40))
        DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=hoy - datetime.timedelta(days=5))
        docs = list(self.conductor.documentos_personales.all())
        self.assertEqual(_ss_vigente(docs), nueva)

    def test_sin_ninguna_vigente_no_hay_seguridad_social_al_dia(self):
        DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() - datetime.timedelta(days=1))
        self.assertIsNone(_ss_vigente(list(self.conductor.documentos_personales.all())))

    def test_un_ayudante_se_registra_sin_acceso_al_sistema(self):
        self.entrar(self.asesor)
        self.client.post(reverse('gestion:crear_persona'), {
            'first_name': 'Luis', 'last_name': 'Gómez', 'email': 'luis@correo.co',
            'grupo': self.grupo('Ayudantes').pk, 'numero_documento': '1098765432',
        })
        ayudante = User.objects.get(first_name='Luis', last_name='Gómez')
        self.assertFalse(ayudante.is_active)
        self.assertFalse(ayudante.has_usable_password())
        self.assertTrue(ayudante.username, "se le genera un identificador interno")
        self.assertEqual(ayudante.perfil.numero_documento, '1098765432')

    def test_el_correo_es_obligatorio_para_todo_el_personal(self):
        """
        Sin correo la persona queda incomunicada: al conductor no le llega el
        aviso de su servicio y al ayudante —que no tiene usuario— no le llega
        su enlace con token, que es su única entrada.
        """
        from .forms import ActualizarUsuarioForm, CrearUsuarioForm

        # Rol con acceso, al crear.
        form = CrearUsuarioForm({
            'username': 'nuevo', 'first_name': 'Ana', 'last_name': 'Ruiz',
            'email': '', 'password1': CLAVE, 'password2': CLAVE,
            'grupo': self.grupo('Conductores').pk}, autor=self.asesor)
        self.assertFalse(form.is_valid())
        self.assertIn('email', form.errors)

        # Ayudante (sin acceso), al crear.
        form = PersonaSinAccesoForm({
            'first_name': 'Luis', 'last_name': 'Gómez', 'email': '',
            'grupo': self.grupo('Ayudantes').pk}, autor=self.asesor)
        self.assertFalse(form.is_valid())
        self.assertIn('email', form.errors)

        # Y al EDITAR tampoco se le puede borrar (era el hueco de antes).
        form = ActualizarUsuarioForm({
            'username': self.conductor.username, 'first_name': 'Carlos',
            'last_name': 'Pérez', 'email': '', 'is_active': 'on',
            'grupo': self.grupo('Conductores').pk},
            instance=self.conductor, autor=self.asesor)
        self.assertFalse(form.is_valid())
        self.assertIn('email', form.errors)

    def test_un_ayudante_no_se_registra_sin_correo(self):
        self.entrar(self.asesor)
        self.client.post(reverse('gestion:crear_persona'), {
            'first_name': 'Sin', 'last_name': 'Correo', 'email': '',
            'grupo': self.grupo('Ayudantes').pk, 'numero_documento': '999',
        })
        self.assertFalse(User.objects.filter(first_name='Sin').exists())

    def test_retirar_a_alguien_le_quita_el_acceso_y_lo_saca_de_las_asignaciones(self):
        self.con_ss(self.conductor)
        self.entrar(self.asesor)
        self.client.post(reverse('gestion:cambiar_estado_persona',
                                 args=[self.conductor.pk]))

        self.conductor.refresh_from_db()
        perfil = PerfilPersona.objects.get(usuario=self.conductor)
        self.assertTrue(perfil.retirado)
        self.assertEqual(perfil.fecha_retiro, timezone.localdate())
        self.assertFalse(self.conductor.is_active)

        form = ProgramacionCuadrillaForm(prefix='cuadrilla')
        self.assertNotIn(self.conductor, form.fields['conductor'].queryset)

    def test_al_retirar_se_elige_la_fecha_de_retiro(self):
        self.entrar(self.asesor)
        ficha = self.client.get(reverse('gestion:ficha_persona', args=[self.conductor.pk]))
        self.assertContains(ficha, 'id="modalRetiro"')
        self.assertContains(ficha, 'name="fecha_retiro"')
        url = reverse('gestion:cambiar_estado_persona', args=[self.conductor.pk])
        perfil = PerfilPersona.objects.get(usuario=self.conductor)

        # Futura o mal escrita: no se retira.
        manana = timezone.localdate() + datetime.timedelta(days=1)
        for fecha in (manana.isoformat(), '2026-02-31', 'ayer'):
            with self.subTest(fecha=fecha):
                self.client.post(url, {'fecha_retiro': fecha})
                perfil.refresh_from_db()
                self.assertFalse(perfil.retirado)

        self.client.post(url, {'fecha_retiro': '2026-09-30'})
        perfil.refresh_from_db()
        self.assertTrue(perfil.retirado)
        self.assertEqual(perfil.fecha_retiro, datetime.date(2026, 9, 30))
        ficha = self.client.get(reverse('gestion:ficha_persona', args=[self.conductor.pk]))
        self.assertContains(ficha, 'Persona retirada desde el 30/09/2026')
        self.assertNotContains(ficha, 'id="modalRetiro"')

    def test_el_administrador_cambia_la_fecha_de_retiro_sin_reactivar(self):
        perfil = PerfilPersona.objects.get(usuario=self.conductor)
        perfil.retirado, perfil.fecha_retiro = True, datetime.date(2026, 9, 30)
        perfil.save()
        ficha_url = reverse('gestion:ficha_persona', args=[self.conductor.pk])
        url = reverse('gestion:cambiar_fecha_retiro', args=[self.conductor.pk])

        # El asesor ve la ficha, pero no el botón ni puede usar la URL.
        self.entrar(self.asesor)
        self.assertNotContains(self.client.get(ficha_url), 'Cambiar fecha de retiro')
        self.assertEqual(self.client.post(url, {'fecha_retiro': '2026-09-15'}).status_code, 403)

        self.entrar(self.persona('jefe', 'Administradores'))
        ficha = self.client.get(ficha_url)
        self.assertContains(ficha, 'Cambiar fecha de retiro')
        self.assertContains(ficha, 'value="2026-09-30"')
        manana = (timezone.localdate() + datetime.timedelta(days=1)).isoformat()
        for fecha in (manana, 'no-es-fecha'):
            self.client.post(url, {'fecha_retiro': fecha})
            perfil.refresh_from_db()
            self.assertEqual(perfil.fecha_retiro, datetime.date(2026, 9, 30))
        self.client.post(url, {'fecha_retiro': '2026-09-15'})
        perfil.refresh_from_db()
        self.assertEqual((perfil.retirado, perfil.fecha_retiro), (True, datetime.date(2026, 9, 15)))

    def test_no_se_cambia_la_fecha_de_retiro_de_alguien_activo(self):
        self.entrar(self.persona('jefe', 'Administradores'))
        self.client.post(reverse('gestion:cambiar_fecha_retiro', args=[self.conductor.pk]),
                         {'fecha_retiro': '2026-09-15'})
        perfil = PerfilPersona.objects.get(usuario=self.conductor)
        self.assertEqual((perfil.retirado, perfil.fecha_retiro), (False, None))

    def test_reactivar_devuelve_el_acceso_menos_a_los_roles_sin_acceso(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        self.entrar(self.asesor)
        url_conductor = reverse('gestion:cambiar_estado_persona', args=[self.conductor.pk])
        url_ayudante = reverse('gestion:cambiar_estado_persona', args=[ayudante.pk])

        self.client.post(url_conductor)   # retira
        self.client.post(url_conductor)   # reactiva
        self.client.post(url_ayudante)
        self.client.post(url_ayudante)

        self.conductor.refresh_from_db()
        ayudante.refresh_from_db()
        self.assertTrue(self.conductor.is_active)
        self.assertFalse(ayudante.is_active, "un ayudante reactivado sigue sin acceso")
        self.assertFalse(PerfilPersona.objects.get(usuario=ayudante).retirado)

    def test_el_expediente_avisa_lo_que_le_falta_a_cada_rol(self):
        self.entrar(self.asesor)
        contexto = self.client.get(
            reverse('gestion:ficha_persona', args=[self.conductor.pk])).context
        faltan = contexto['faltan_requeridos']
        self.assertIn('Seguridad social o ARL vigente', faltan)
        self.assertIn('Cédula de ciudadanía', faltan)
        self.assertIn('Licencia de conducción', faltan)
        self.assertFalse(contexto['ss_al_dia'])

    def test_con_la_documentacion_al_dia_no_falta_nada(self):
        self.con_ss(self.conductor)
        for tipo in ('CEDULA', 'LICENCIA'):
            DocumentoPersonal.objects.create(
                usuario=self.conductor, tipo=tipo, archivo=archivo())
        self.entrar(self.asesor)
        contexto = self.client.get(
            reverse('gestion:ficha_persona', args=[self.conductor.pk])).context
        self.assertEqual(contexto['faltan_requeridos'], [])
        self.assertTrue(contexto['ss_al_dia'])

    def test_la_vigencia_se_puede_fijar_y_quitar_desde_la_ficha(self):
        documento = DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='LICENCIA', archivo=archivo())
        con_todos_los_documentos(self.asesor)
        self.entrar(self.asesor)
        url = reverse('gestion:vigencia_documento_personal', args=[documento.pk])

        self.client.post(url, {'fecha_vencimiento': '2030-12-31'})
        documento.refresh_from_db()
        self.assertEqual(documento.fecha_vencimiento, datetime.date(2030, 12, 31))

        self.client.post(url, {'fecha_vencimiento': 'no es fecha'})
        documento.refresh_from_db()
        self.assertEqual(documento.fecha_vencimiento, datetime.date(2030, 12, 31))

        self.client.post(url, {'fecha_vencimiento': ''})
        documento.refresh_from_db()
        self.assertIsNone(documento.fecha_vencimiento)

    def test_el_listado_de_personal_filtra_y_deja_los_retirados_al_final(self):
        retirado = self.persona('retirado', 'Conductores', 'Zoe', 'Retirada')
        PerfilPersona.objects.filter(usuario=retirado).update(retirado=True)
        self.persona('root', superusuario=True)
        self.entrar(self.asesor)

        usuarios = list(self.client.get(reverse('gestion:lista_personal')).context['usuarios'])
        self.assertNotIn('root', [u.username for u in usuarios],
                         "los superadministradores no son personal operativo")
        self.assertEqual(usuarios[-1].username, 'retirado')

        solo_retirados = self.client.get(
            reverse('gestion:lista_personal'), {'estado': 'retirado'}).context['usuarios']
        self.assertEqual([u.username for u in solo_retirados], ['retirado'])

        por_rol = self.client.get(
            reverse('gestion:lista_personal'), {'rol': 'Asesores'}).context['usuarios']
        self.assertEqual([u.username for u in por_rol], ['asesor'])

        por_nombre = self.client.get(
            reverse('gestion:lista_personal'), {'q': 'Pérez'}).context['usuarios']
        self.assertEqual([u.username for u in por_nombre], ['conductor'])


# ============================================================
#  FORMULARIO DE PROGRAMACIÓN: LO QUE NO DEJA PASAR
# ============================================================
class ValidacionesDeProgramacionTests(BaseCRM):
    """Sede/tercero, báscula, disposición final y cuadrilla."""

    def setUp(self):
        self.cli = self.cliente()
        self.camion = self.vehiculo()
        self.conductor = self.persona('conductor', 'Conductores')
        self.con_ss(self.conductor)

    def datos(self, **extra):
        datos = {
            'fecha': timezone.localdate().isoformat(),
            'cliente': self.cli.pk,
            'hora_ingreso_bodega': '', 'sitio_inicio': '', 'hora_servicio': '',
            'sede_cliente': '', 'tercero': '', 'direccion': '',
            'observaciones_servicio': '', 'paleada': '', 'bascula': '',
            'bascula_sitio': '', 'registro_fotografico': '', 'responsable_sg': '',
            'requiere_disposicion_final': 'NO', 'dispositor_final': '',
            'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk, 'trasiego_vehiculo': '',
            'nombre_contacto_recibe': '',
        }
        datos.update(extra)
        return datos

    def test_lo_minimo_es_fecha_cliente_y_la_pregunta_de_disposicion(self):
        self.assertTrue(ProgramacionForm(self.datos()).is_valid())
        form = ProgramacionForm(self.datos(cliente=''))
        self.assertFalse(form.is_valid())
        self.assertIn('cliente', form.errors)

    def test_la_pregunta_de_disposicion_es_obligatoria(self):
        """
        Regla nueva (sep-2026): de la respuesta depende que la orden quede o
        no sin disponer, así que no puede quedarse en blanco.
        """
        form = ProgramacionForm(self.datos(requiere_disposicion_final=''))
        self.assertFalse(form.is_valid())
        self.assertIn('requiere_disposicion_final', form.errors)

    def test_una_sede_de_otro_cliente_no_pasa(self):
        otro = self.cliente('Otro cliente', identificacion='800-1')
        sede = Sede.objects.create(cliente=otro, nombre='Sede ajena')
        form = ProgramacionForm(self.datos(sede_cliente=sede.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('sede_cliente', form.errors)

    def test_si_el_cliente_tiene_sedes_hay_que_elegir_una(self):
        Sede.objects.create(cliente=self.cli, nombre='Sede Norte')
        form = ProgramacionForm(self.datos())
        self.assertFalse(form.is_valid())
        self.assertIn('sede_cliente', form.errors)

    def test_el_tercero_reemplaza_a_la_sede_pero_no_conviven(self):
        sede = Sede.objects.create(cliente=self.cli, nombre='Sede Norte')
        tercero = Tercero.objects.create(cliente=self.cli, nombre='Acopio Sur')

        # Solo el tercero: válido aunque el cliente tenga sedes.
        self.assertTrue(ProgramacionForm(self.datos(tercero=tercero.pk)).is_valid())

        form = ProgramacionForm(self.datos(sede_cliente=sede.pk, tercero=tercero.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('tercero', form.errors)

    def test_los_desplegables_dependientes_siguen_al_cliente_del_post(self):
        """
        Regresión: al editar una programación y CAMBIAR de cliente, la sede del
        cliente nuevo se rechazaba como si no se hubiera elegido.
        """
        otro = self.cliente('Cliente nuevo', identificacion='800-2')
        sede_nueva = Sede.objects.create(cliente=otro, nombre='Sede del nuevo')
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())

        form = ProgramacionForm(
            self.datos(cliente=otro.pk, sede_cliente=sede_nueva.pk),
            instance=programacion)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['sede_cliente'], sede_nueva)

    def test_pesar_en_bascula_obliga_a_decir_en_cual(self):
        form = ProgramacionForm(self.datos(bascula='PESAN'))
        self.assertFalse(form.is_valid())
        self.assertIn('bascula_sitio', form.errors)

        bascula = Bascula.objects.create(nombre='Báscula Centro')
        form = ProgramacionForm(self.datos(bascula='PESAN', bascula_sitio=bascula.pk))
        self.assertTrue(form.is_valid(), form.errors)

    def test_la_bascula_del_cliente_no_pide_sitio_y_lo_limpia(self):
        bascula = Bascula.objects.create(nombre='Báscula Centro')
        form = ProgramacionForm(
            self.datos(bascula='PESO_CLIENTE', bascula_sitio=bascula.pk))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data['bascula_sitio'])

    def test_la_disposicion_si_exige_proveedor_externo(self):
        form = ProgramacionForm(self.datos(requiere_disposicion_final='SI'))
        self.assertFalse(form.is_valid())
        self.assertIn('dispositor_final', form.errors)

        proveedor = Dispositor.objects.create(nombre='Gestor Ambiental S.A.')
        form = ProgramacionForm(self.datos(
            requiere_disposicion_final='SI', dispositor_final=proveedor.pk))
        self.assertTrue(form.is_valid(), form.errors)

    def test_un_destino_interno_no_sirve_como_proveedor_de_disposicion(self):
        interno = Dispositor.objects.create(
            nombre=Dispositor.DEJAR_CARRO_CARGADO, tipo='INTERNO')
        form = ProgramacionForm(self.datos(
            requiere_disposicion_final='SI', dispositor_final=interno.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('dispositor_final', form.errors)

    def test_con_no_hay_que_decir_donde_queda_el_contenido(self):
        form = ProgramacionForm(self.datos(requiere_disposicion_final='NO',
                                           destino_sin_disposicion=''))
        self.assertFalse(form.is_valid())
        self.assertIn('destino_sin_disposicion', form.errors)

        interno = Dispositor.objects.create(
            nombre=Dispositor.DEJAR_CARRO_CARGADO, tipo='INTERNO')
        form = ProgramacionForm(self.datos(
            requiere_disposicion_final='NO', destino_sin_disposicion=interno.pk))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['dispositor_final'], interno)

    def test_el_trasiego_a_placa_exige_la_placa_destino(self):
        interno = Dispositor.objects.create(
            nombre=Dispositor.TRASIEGO_PLACA, tipo='INTERNO')
        form = ProgramacionForm(self.datos(
            requiere_disposicion_final='NO', destino_sin_disposicion=interno.pk))
        self.assertFalse(form.is_valid())
        self.assertIn('trasiego_vehiculo', form.errors)

        receptor = self.vehiculo('ABC987')
        form = ProgramacionForm(self.datos(
            requiere_disposicion_final='NO', destino_sin_disposicion=interno.pk,
            trasiego_vehiculo=receptor.pk))
        self.assertTrue(form.is_valid(), form.errors)

    def test_los_interruptores_de_cursos_se_guardan_como_si_o_no(self):
        form = ProgramacionForm(self.datos(exige_curso_alturas='on'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['exige_curso_alturas'], 'SI')
        self.assertEqual(form.cleaned_data['exige_curso_confinados'], 'NO')

    def test_la_cuadrilla_exige_conductor_y_placa(self):
        form = ProgramacionCuadrillaForm({}, prefix='cuadrilla')
        self.assertFalse(form.is_valid())
        self.assertIn('conductor', form.errors)
        self.assertIn('vehiculo', form.errors)

    def test_el_mismo_ayudante_no_va_dos_veces_en_la_cuadrilla(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        form = ProgramacionCuadrillaForm({
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': ayudante.pk,
            'cuadrilla-ayudante2': ayudante.pk,
        }, prefix='cuadrilla')
        self.assertFalse(form.is_valid())
        self.assertIn('ayudante2', form.errors)

    def test_apoyar_una_disposicion_exige_decir_de_cual_placa(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        base = {
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': ayudante.pk,
            'cuadrilla-ayudante_novedad': [ProgramacionCuadrilla.APOYA_DISPOSICION],
        }
        form = ProgramacionCuadrillaForm(base, prefix='cuadrilla')
        self.assertFalse(form.is_valid())
        self.assertIn('apoya_disposicion_vehiculo', form.errors)

    def test_las_novedades_se_guardan_como_lista_separada_por_comas(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        form = ProgramacionCuadrillaForm({
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': ayudante.pk,
            'cuadrilla-ayudante_novedad': ['INICIA_CLIENTE', 'RETORNA_BODEGA'],
        }, prefix='cuadrilla')
        self.assertTrue(form.is_valid(), form.errors)
        cuadrilla = form.save(commit=False)
        cuadrilla.programacion = programacion
        cuadrilla.save()
        self.assertEqual(cuadrilla.ayudante_novedad, 'INICIA_CLIENTE,RETORNA_BODEGA')
        self.assertEqual(cuadrilla.novedades_de(1), ['INICIA_CLIENTE', 'RETORNA_BODEGA'])
        self.assertEqual([f['codigo'] for f in cuadrilla.fotos_pedidas(1)],
                         ['INICIA_CLIENTE'], "solo esa novedad exige foto")

    def test_sin_ayudante_no_quedan_novedades_colgando(self):
        form = ProgramacionCuadrillaForm({
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante_novedad': ['INICIA_CLIENTE'],
        }, prefix='cuadrilla')
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['ayudante_novedad'], [])

    def test_los_vehiculos_fuera_de_servicio_no_se_pueden_asignar(self):
        taller = self.vehiculo('TAL999', estado='MANTENIMIENTO')
        form = ProgramacionCuadrillaForm(prefix='cuadrilla')
        self.assertNotIn(taller, form.fields['vehiculo'].queryset)


# ============================================================
#  NOVEDADES DEL AYUDANTE Y SERVICIO SIN AYUDANTE (pedido de la clienta)
# ============================================================
class SinAyudanteYNovedadesTests(BaseCRM):
    """
    Dos cosas que faltaban en el formato: dejar constancia de que el conductor
    va solo, y la evidencia del ingreso tarde a bodega cuando la demora fue del
    conductor.
    """

    def setUp(self):
        self.cli = self.cliente()
        self.camion = self.vehiculo()
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.asesor = self.persona('asesor', 'Asesores')

    def cuadrilla(self, **extra):
        datos = {'cuadrilla-conductor': self.conductor.pk,
                 'cuadrilla-vehiculo': self.camion.pk}
        datos.update(extra)
        return ProgramacionCuadrillaForm(datos, prefix='cuadrilla')

    # ---------- El conductor va solo ----------

    def test_se_puede_dejar_constancia_de_que_el_conductor_va_solo(self):
        form = self.cuadrilla(**{'cuadrilla-conductor_solo': 'on'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.cleaned_data['conductor_solo'])

    def test_va_solo_y_con_ayudante_se_contradicen(self):
        form = self.cuadrilla(**{'cuadrilla-conductor_solo': 'on',
                                 'cuadrilla-ayudante': self.ayudante.pk})
        self.assertFalse(form.is_valid())
        self.assertIn('conductor_solo', form.errors)

    def test_dejar_el_ayudante_vacio_sin_marcar_nada_sigue_valiendo(self):
        """No se obliga a marcarlo: la casilla informa, no estorba."""
        form = self.cuadrilla()
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data['conductor_solo'])

    def test_el_expediente_de_la_orden_dice_que_va_solo(self):
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, conductor_solo=True)
        orden = programacion.convertir_en_orden(self.asesor)
        recorrido = orden.recorridos.get()

        self.assertTrue(recorrido.va_sin_ayudante)
        self.entrar(self.asesor)
        self.assertContains(
            self.client.get(reverse('gestion:detalle_orden', args=[orden.pk])),
            'El conductor va solo')

    def test_un_servicio_con_ayudante_no_dice_que_va_solo(self):
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, ayudante=self.ayudante)
        recorrido = programacion.convertir_en_orden(self.asesor).recorridos.get()
        self.assertFalse(recorrido.va_sin_ayudante)

    def test_sin_ayudante_y_sin_marcar_no_afirma_nada(self):
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion)
        recorrido = programacion.convertir_en_orden(self.asesor).recorridos.get()
        self.assertFalse(recorrido.va_sin_ayudante,
                         "vacío no es lo mismo que «va solo»")

    # ---------- Ingreso tarde a bodega ----------

    def test_el_ingreso_tarde_a_bodega_es_una_novedad_que_pide_foto(self):
        self.assertIn('INICIA_BODEGA_TARDE',
                      dict(ProgramacionCuadrilla.NOVEDAD_CHOICES))
        self.assertIn('INICIA_BODEGA_TARDE',
                      ProgramacionCuadrilla.NOVEDADES_CON_FOTO)

    def test_iniciar_en_bodega_normal_sigue_sin_pedir_foto(self):
        self.assertNotIn('INICIA_BODEGA', ProgramacionCuadrilla.NOVEDADES_CON_FOTO)

    def test_al_marcarla_se_le_pide_la_foto_al_ayudante(self):
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        cuadrilla = ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, ayudante=self.ayudante,
            ayudante_novedad='INICIA_BODEGA,INICIA_BODEGA_TARDE')
        pedidas = {f['codigo'] for f in cuadrilla.fotos_pedidas(1)}
        self.assertEqual(pedidas, {'INICIA_BODEGA_TARDE'},
                         "solo el ingreso tarde exige evidencia")

    def test_el_ayudante_la_ve_y_sube_su_evidencia_desde_su_enlace(self):
        programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate())
        cuadrilla = ProgramacionCuadrilla.objects.create(
            programacion=programacion, conductor=self.conductor,
            vehiculo=self.camion, ayudante=self.ayudante,
            ayudante_novedad='INICIA_BODEGA_TARDE')
        url = reverse('gestion:acceso_ayudante', args=[cuadrilla.token_ayudante])

        respuesta = self.client.get(url)
        self.assertContains(respuesta, 'Ingresa tarde a bodega')

        self.client.post(url, {'novedad': 'INICIA_BODEGA_TARDE',
                               'fotos': [imagen('llegada.png')]})
        foto = FotoAyudante.objects.get()
        self.assertEqual(foto.novedad, 'INICIA_BODEGA_TARDE')
        self.assertEqual(foto.persona, self.ayudante)


# ============================================================
#  CREAR LA PROGRAMACIÓN (crear = generar la orden)
# ============================================================
class CrearProgramacionTests(BaseCRM):
    """La vista: todo o nada, exige documentación al día y avisa por correo."""

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.cli = self.cliente()
        self.camion = self.vehiculo()
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.entrar(self.asesor)

    def datos(self, **extra):
        datos = {
            'fecha': timezone.localdate().isoformat(), 'cliente': self.cli.pk,
            'hora_ingreso_bodega': '06:00', 'sitio_inicio': '', 'hora_servicio': '08:00',
            'sede_cliente': '', 'tercero': '', 'direccion': 'Calle 100 # 20-30',
            'observaciones_servicio': 'Succión de pozo', 'paleada': '',
            'bascula': '', 'bascula_sitio': '', 'registro_fotografico': '',
            'responsable_sg': '', 'requiere_disposicion_final': 'NO',
            'dispositor_final': '', 'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk,
            'trasiego_vehiculo': '', 'nombre_contacto_recibe': 'Quien recibe',
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': '', 'cuadrilla-ayudante2': '',
        }
        datos.update(extra)
        return datos

    def test_las_instrucciones_del_servicio_salen_con_el_estilo_del_sistema(self):
        """Oct-2026: una propiedad metida en medio del __init__ dejó estos campos como los nativos del navegador."""
        form = self.client.get(reverse('gestion:crear_programacion')).context['form']
        self.assertEqual(form.fields['succ_canecas'].widget.attrs.get('class'), 'form-check-input')
        for campo in ('succ_canecas_cant', 'sond_diametro', 'lavado_concepto', 'lavado_cantidad',
                      'transporte_cantidad', 'succ_otros'):
            with self.subTest(campo=campo):
                self.assertIn('form-control', form.fields[campo].widget.attrs.get('class', ''))
        self.assertEqual(form.fields['succ_canecas_cant'].widget.attrs.get('placeholder'), 'Ton/M³ · H/ML · Cant.')

    def test_crear_la_programacion_genera_la_orden_y_su_recorrido(self):
        respuesta = self.client.post(reverse('gestion:crear_programacion'), self.datos())
        orden = OrdenServicio.objects.get()
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden', args=[orden.pk]))
        self.assertEqual(orden.numero_orden, OrdenServicio.NUMERO_INICIAL)
        self.assertEqual(orden.recorridos.count(), 1)
        self.assertEqual(orden.direccion_servicio, 'Calle 100 # 20-30')
        self.assertEqual(Programacion.objects.get().estado, 'CONVERTIDA')

    def test_avisa_por_correo_al_conductor_sin_contarle_quien_es_el_cliente(self):
        mail.outbox.clear()
        self.client.post(reverse('gestion:crear_programacion'), self.datos())
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, [self.conductor.email])
        cuerpo = correo.body + ' '.join(str(a) for a, _ in correo.alternatives)
        self.assertNotIn(self.cli.nombre, cuerpo)
        self.assertNotIn(self.cli.nombre, correo.subject)
        self.assertIn('Calle 100 # 20-30', cuerpo)

    def test_el_interruptor_sin_correos_crea_todo_pero_no_avisa(self):
        mail.outbox.clear()
        self.client.post(reverse('gestion:crear_programacion'),
                         self.datos(sin_correos='on'))
        self.assertTrue(OrdenServicio.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_un_conductor_sin_seguridad_social_vigente_no_se_puede_programar(self):
        self.conductor.documentos_personales.all().delete()
        respuesta = self.client.post(reverse('gestion:crear_programacion'), self.datos())
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(Programacion.objects.exists())
        self.assertFalse(OrdenServicio.objects.exists())
        self.assertIn('seguridad social',
                      str(respuesta.context['cuadrilla_form'].errors).lower())

    def test_un_ayudante_sin_el_curso_exigido_no_se_puede_programar(self):
        ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.con_ss(ayudante)
        respuesta = self.client.post(reverse('gestion:crear_programacion'), self.datos(
            **{'cuadrilla-ayudante': ayudante.pk, 'exige_curso_alturas': 'on'}))
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(OrdenServicio.objects.exists())
        self.assertIn('curso de alturas',
                      str(respuesta.context['cuadrilla_form'].errors))

    def test_si_falla_la_generacion_de_la_orden_no_queda_nada_a_medias(self):
        from django.db import IntegrityError
        with patch.object(Programacion, 'convertir_en_orden',
                          side_effect=IntegrityError('choque de número')):
            respuesta = self.client.post(reverse('gestion:crear_programacion'),
                                         self.datos())
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(Programacion.objects.exists(),
                         "no puede quedar una programación en borrador sin orden")
        self.assertFalse(ProgramacionCuadrilla.objects.exists())
        self.assertFalse(OrdenServicio.objects.exists())

    def test_una_programacion_ya_convertida_no_se_edita_directamente(self):
        self.client.post(reverse('gestion:crear_programacion'), self.datos())
        programacion = Programacion.objects.get()
        respuesta = self.client.get(
            reverse('gestion:actualizar_programacion', args=[programacion.pk]))
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden',
                                                args=[programacion.orden_id]))

    def test_una_programacion_con_orden_no_se_cancela(self):
        self.client.post(reverse('gestion:crear_programacion'), self.datos())
        programacion = Programacion.objects.get()
        self.client.post(reverse('gestion:cancelar_programacion', args=[programacion.pk]))
        programacion.refresh_from_db()
        self.assertEqual(programacion.estado, 'CONVERTIDA')

    def test_el_conductor_no_programa(self):
        self.entrar(self.conductor)
        respuesta = self.client.post(reverse('gestion:crear_programacion'), self.datos())
        self.assertEqual(respuesta.status_code, 403)
        self.assertFalse(Programacion.objects.exists())


# ============================================================
#  CORREGIR LA ORDEN Y SUS RECORRIDOS
# ============================================================
class EdicionDeOrdenesTests(BaseCRM):
    """En la app se EDITA, no se borra; y no se añaden recorridos."""

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.entrar(self.asesor)

    def test_editar_la_orden_abre_el_formulario_completo_de_la_programacion(self):
        respuesta = self.client.get(reverse('gestion:actualizar_orden',
                                            args=[self.orden.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context['object'], self.programacion)
        self.assertEqual(respuesta.context['desde_orden'], self.orden)

    def test_lo_corregido_en_la_programacion_baja_a_la_orden_y_al_recorrido(self):
        otro_cliente = self.cliente('Cliente corregido', identificacion='800-9')
        otro_camion = self.vehiculo('NUE111')
        otro_conductor = self.persona('conductor2', 'Conductores', 'Diana', 'Lopez')
        self.con_ss(otro_conductor)
        nueva_fecha = timezone.localdate() + datetime.timedelta(days=3)
        punto = PuntoRegistro.objects.create(cliente=otro_cliente, nombre='Trampa de grasa')

        self.client.post(reverse('gestion:actualizar_orden', args=[self.orden.pk]), {
            'puntos_registro': [punto.pk],
            'fecha': nueva_fecha.isoformat(), 'cliente': otro_cliente.pk,
            'hora_ingreso_bodega': '', 'sitio_inicio': '', 'hora_servicio': '',
            'sede_cliente': '', 'tercero': '', 'direccion': 'Nueva dirección 45',
            'observaciones_servicio': '', 'paleada': '', 'bascula': 'PESO_CLIENTE',
            'bascula_sitio': '', 'registro_fotografico': 'SI', 'responsable_sg': '',
            'requiere_disposicion_final': 'NO', 'dispositor_final': '',
            'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk, 'trasiego_vehiculo': '',
            'nombre_contacto_recibe': '',
            'cuadrilla-conductor': otro_conductor.pk,
            'cuadrilla-vehiculo': otro_camion.pk,
            'cuadrilla-ayudante': '', 'cuadrilla-ayudante2': '',
        })

        self.orden.refresh_from_db()
        recorrido = self.orden.recorridos.get()
        self.assertEqual(self.orden.cliente, otro_cliente)
        self.assertEqual(self.orden.direccion_servicio, 'Nueva dirección 45')
        self.assertEqual(self.orden.bascula, 'PESO_CLIENTE')
        self.assertEqual(self.orden.registro_fotografico, 'SI')
        self.assertEqual(recorrido.vehiculo, otro_camion)
        self.assertEqual(recorrido.conductor, otro_conductor)
        self.assertEqual(recorrido.fecha_recorrido, nueva_fecha)

    def test_no_se_puede_quitar_el_unico_recorrido_de_la_orden(self):
        self.client.post(reverse('gestion:eliminar_recorrido', args=[self.recorrido.pk]))
        self.assertTrue(Recorrido.objects.filter(pk=self.recorrido.pk).exists())

    def test_un_recorrido_con_acta_firmada_no_se_puede_quitar(self):
        otro = Recorrido.objects.create(
            orden=self.orden, vehiculo=self.vehiculo('OTR456'),
            conductor=self.conductor, fecha_recorrido=timezone.localdate())
        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO')

        self.client.post(reverse('gestion:eliminar_recorrido', args=[self.recorrido.pk]))
        self.assertTrue(Recorrido.objects.filter(pk=self.recorrido.pk).exists())

        # El que no tiene firma sí se puede quitar.
        self.client.post(reverse('gestion:eliminar_recorrido', args=[otro.pk]))
        self.assertFalse(Recorrido.objects.filter(pk=otro.pk).exists())

    def test_quitar_un_recorrido_recalcula_el_estado_de_la_orden(self):
        otro = Recorrido.objects.create(
            orden=self.orden, vehiculo=self.vehiculo('OTR456'),
            conductor=self.conductor, fecha_recorrido=timezone.localdate())
        self.recorrido.estado = 'COMPLETADO'
        self.recorrido.save()
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_orden, 'EN_EJECUCION')

        self.client.post(reverse('gestion:eliminar_recorrido', args=[otro.pk]))
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_orden, 'FINALIZADA')

    def test_editar_un_recorrido_cambia_la_placa_y_el_conductor(self):
        nuevo_camion = self.vehiculo('NUE111')
        otro_conductor = self.persona('conductor2', 'Conductores')
        self.client.post(reverse('gestion:editar_recorrido', args=[self.recorrido.pk]), {
            'vehiculo': nuevo_camion.pk, 'conductor': otro_conductor.pk,
            'ayudante': '', 'ayudante2': '',
            'fecha_recorrido': timezone.localdate().isoformat(),
            'estado': 'PROGRAMADO', 'descripcion': '',
        })
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.vehiculo, nuevo_camion)
        self.assertEqual(self.recorrido.conductor, otro_conductor)

    def test_borrar_la_orden_desde_el_admin_arrastra_todo_lo_que_cuelga(self):
        Manifiesto.objects.create(recorrido=self.recorrido)
        Pago.objects.create(orden=self.orden, monto=Decimal('100.00'))
        DocumentoOrden.objects.create(orden=self.orden, archivo=archivo())

        self.orden.delete()

        self.assertFalse(Recorrido.objects.exists())
        self.assertFalse(Manifiesto.objects.exists())
        self.assertFalse(Pago.objects.exists())
        self.assertFalse(DocumentoOrden.objects.exists())
        self.assertFalse(Programacion.objects.exists(),
                         "la programación que la originó también cae (CASCADE)")


# ============================================================
#  RENUMERAR ÓRDENES (el consecutivo no admite huecos ni repetidos)
# ============================================================
class RenumeracionTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.admin = self.persona('admin', 'Administradores')
        self.cli = self.cliente()
        self.ordenes = [self._orden() for _ in range(3)]   # 22207, 22208, 22209

    def _orden(self):
        return OrdenServicio.objects.create(
            cliente=self.cli, asesor=self.asesor,
            direccion_servicio='x', descripcion='y')

    def numeros(self):
        return list(OrdenServicio.objects.order_by('pk').values_list('pk', flat=True))

    def test_si_el_numero_destino_esta_libre_es_un_solo_movimiento(self):
        self.assertEqual(plan_reubicacion(22207, 30000), [(22207, 30000)])

    def test_bajar_una_orden_empuja_a_las_de_abajo_hacia_arriba(self):
        reubicar_orden(22209, 22207)
        self.assertEqual(self.numeros(), [22207, 22208, 22209])
        self.assertEqual(OrdenServicio.objects.get(pk=22207).pk, 22207)
        # La que estaba en 22207 quedó en 22208 y la de 22208 en 22209.
        self.ordenes[0].refresh_from_db()
        self.assertEqual(
            OrdenServicio.objects.get(pk=22209).fecha_creacion.date(),
            self.ordenes[1].fecha_creacion.date())

    def test_subir_una_orden_empuja_a_las_de_arriba_hacia_abajo(self):
        primera = self.ordenes[0]
        Recorrido.objects.create(orden=primera, vehiculo=self.vehiculo(),
                                 fecha_recorrido=timezone.localdate())
        reubicar_orden(22207, 22209)
        self.assertEqual(self.numeros(), [22207, 22208, 22209])
        # Los hijos viajan con su orden.
        self.assertEqual(Recorrido.objects.get().orden_id, 22209)

    def test_renumerar_arrastra_recorridos_pagos_documentos_y_programacion(self):
        conductor = self.persona('conductor', 'Conductores')
        self.con_ss(conductor)
        programacion = self.programacion(cliente=self.cli, conductor=conductor,
                                         vehiculo=self.vehiculo('MUD001'))
        orden = programacion.convertir_en_orden(self.asesor)
        Pago.objects.create(orden=orden, monto=Decimal('50.00'))
        DocumentoOrden.objects.create(orden=orden, archivo=archivo())
        creada = orden.fecha_creacion

        reubicar_orden(orden.pk, 40000)

        movida = OrdenServicio.objects.get(pk=40000)
        self.assertEqual(movida.recorridos.count(), 1)
        self.assertEqual(movida.pagos.count(), 1)
        self.assertEqual(movida.documentos.count(), 1)
        self.assertEqual(movida.programacion_origen.pk, programacion.pk)
        self.assertEqual(movida.fecha_creacion, creada,
                         "la fecha de creación no se puede reescribir al mover")
        self.assertFalse(OrdenServicio.objects.filter(pk=orden.pk).exists())

    def test_cambiar_el_numero_desde_la_app_es_solo_de_administradores(self):
        self.entrar(self.asesor)
        respuesta = self.client.post(
            reverse('gestion:cambiar_numero_orden', args=[22207]),
            {'numero_orden': '22209'})
        self.assertEqual(respuesta.status_code, 403)

        self.entrar(self.admin)
        self.client.post(reverse('gestion:cambiar_numero_orden', args=[22207]),
                         {'numero_orden': '22209'})
        self.assertEqual(self.numeros(), [22207, 22208, 22209])

    def test_un_numero_invalido_no_mueve_nada(self):
        self.entrar(self.admin)
        for valor in ('', 'abc', '-3', '0'):
            with self.subTest(valor=valor):
                self.client.post(reverse('gestion:cambiar_numero_orden', args=[22207]),
                                 {'numero_orden': valor})
                self.assertEqual(self.numeros(), [22207, 22208, 22209])


# ============================================================
#  ÓRDENES HISTÓRICAS (actas llenadas en papel)
# ============================================================
class OrdenHistoricaTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.cli = self.cliente()
        self.camion = self.vehiculo()
        self.entrar(self.asesor)

    def datos(self, **extra):
        datos = {'numero_orden': 21000, 'cliente': self.cli.pk,
                 'vehiculo': self.camion.pk,
                 'fecha_servicio': '2024-05-10', 'descripcion': ''}
        datos.update(extra)
        return datos

    def test_solo_admite_numeros_anteriores_al_arranque_del_sistema(self):
        form = OrdenHistoricaForm(self.datos(numero_orden=OrdenServicio.NUMERO_INICIAL),
                                  {'acta': archivo('acta.pdf')})
        self.assertFalse(form.is_valid())
        self.assertIn('numero_orden', form.errors)

    def test_no_admite_un_numero_ya_ocupado(self):
        OrdenServicio.objects.create(
            numero_orden=21000, cliente=self.cli, asesor=self.asesor,
            direccion_servicio='', descripcion='')
        form = OrdenHistoricaForm(self.datos(), {'acta': archivo('acta.pdf')})
        self.assertFalse(form.is_valid())
        self.assertIn('numero_orden', form.errors)

    def test_queda_archivada_finalizada_con_su_acta_escaneada(self):
        self.client.post(reverse('gestion:orden_historica'),
                         dict(self.datos(), acta=archivo('acta.pdf')))
        orden = OrdenServicio.objects.get(pk=21000)
        self.assertEqual(orden.estado_orden, 'FINALIZADA')
        self.assertEqual(orden.estado_pago, 'PAGADO')
        self.assertEqual(orden.estado_conciliacion, 'NO_APLICA')
        recorrido = orden.recorridos.get()
        self.assertEqual(recorrido.estado, 'COMPLETADO')
        self.assertIsNone(recorrido.conductor)
        self.assertEqual(orden.documentos.count(), 1)

    def test_no_dispara_correos(self):
        mail.outbox.clear()
        self.client.post(reverse('gestion:orden_historica'),
                         dict(self.datos(), acta=archivo('acta.pdf')))
        self.assertEqual(len(mail.outbox), 0)

    def test_guarda_los_datos_operativos_que_traiga_el_acta(self):
        """Báscula, registro fotográfico, dirección y cuadrilla (ago-2026)."""
        conductor = self.persona('conductor_h', 'Conductores', 'Carlos', 'Pérez')
        ayudante = self.persona('ayudante_h', 'Ayudantes', 'Luis', 'Mora')
        self.client.post(reverse('gestion:orden_historica'), dict(
            self.datos(), acta=archivo('acta.pdf'),
            direccion_servicio='Calle 10 # 5-20',
            conductor=conductor.pk, ayudante=ayudante.pk,
            bascula='PESAN', bascula_adjunto=archivo('tiquete.pdf'),
            registro_fotografico='SI',
            registro_fotografico_adjunto=archivo('registro.pdf'),
        ))
        orden = OrdenServicio.objects.get(pk=21000)
        self.assertEqual(orden.direccion_servicio, 'Calle 10 # 5-20')
        self.assertEqual(orden.bascula, 'PESAN')
        self.assertTrue(orden.bascula_adjunto)
        self.assertEqual(orden.registro_fotografico, 'SI')
        foto = orden.fotos_registro.get()
        self.assertTrue(foto.archivo, "la foto del acta física queda como foto general")
        self.assertIsNone(foto.punto)
        recorrido = orden.recorridos.get()
        self.assertEqual(recorrido.conductor, conductor)
        self.assertEqual(recorrido.ayudante, ayudante)

    def test_el_soporte_sin_la_marca_deduce_la_marca(self):
        """Llega el tiquete pero no marcaron la báscula: el papel manda."""
        self.client.post(reverse('gestion:orden_historica'), dict(
            self.datos(), acta=archivo('acta.pdf'),
            bascula_adjunto=archivo('tiquete.pdf'),
            registro_fotografico_adjunto=archivo('registro.pdf'),
        ))
        orden = OrdenServicio.objects.get(pk=21000)
        self.assertEqual(orden.bascula, 'PESAN')
        self.assertEqual(orden.registro_fotografico, 'SI')

    def _historica(self, **campos):
        """Una orden histórica ya archivada, para completarla después."""
        self.client.post(reverse('gestion:orden_historica'),
                         dict(self.datos(**campos), acta=archivo('acta.pdf')))
        return OrdenServicio.objects.get(pk=campos.get('numero_orden', 21000))

    def test_editar_el_recorrido_ofrece_tambien_al_personal_retirado(self):
        """
        Las históricas ya creadas se completan con Editar recorrido: la orden
        es vieja, así que el desplegable trae retirados y toda la flota
        (en las órdenes normales sigue saliendo solo lo activo).
        """
        retirado = self.persona('retirado', 'Conductores', 'Ex', 'Empleado')
        retirado.perfil.retirado = True
        retirado.perfil.save()
        varado = self.vehiculo(placa='VRD001', estado='MANTENIMIENTO')

        orden = self._historica()
        recorrido = orden.recorridos.get()
        respuesta = self.client.get(
            reverse('gestion:editar_recorrido', args=[recorrido.pk]))
        form = respuesta.context['form']
        self.assertIn(retirado, form.fields['conductor'].queryset)
        self.assertIn(varado, form.fields['vehiculo'].queryset)
        self.assertIn('(retirado)',
                      form.fields['conductor'].label_from_instance(retirado))

        # Y guardarlo asigna la cuadrilla al recorrido histórico.
        ayudante = self.persona('ayu_h', 'Ayudantes', 'Luis', 'Mora')
        self.client.post(
            reverse('gestion:editar_recorrido', args=[recorrido.pk]),
            {'fecha_recorrido': '2024-05-10', 'vehiculo': self.camion.pk,
             'conductor': retirado.pk, 'ayudante': ayudante.pk,
             'ayudante2': '', 'descripcion': ''})
        recorrido.refresh_from_db()
        self.assertEqual(recorrido.conductor, retirado)
        self.assertEqual(recorrido.ayudante, ayudante)

    def test_una_orden_normal_sigue_sin_ofrecer_retirados(self):
        retirado = self.persona('retirado2', 'Conductores', 'Ex', 'Empleado')
        retirado.perfil.retirado = True
        retirado.perfil.save()
        conductor = self.persona('activo', 'Conductores', 'Juan', 'Vivo')
        self.con_ss(conductor)
        normal = BaseCRM.programacion(
            cliente=self.cli, conductor=conductor,
            vehiculo=self.camion).convertir_en_orden(self.asesor)
        respuesta = self.client.get(reverse(
            'gestion:editar_recorrido', args=[normal.recorridos.get().pk]))
        self.assertNotIn(retirado,
                         respuesta.context['form'].fields['conductor'].queryset)

    def test_editar_una_historica_abre_el_formulario_de_programacion(self):
        """
        Editar la histórica = el MISMO formulario de la programación (decisión
        del usuario, ago-2026), con la cuadrilla y las novedades del ayudante.
        Se siembra con lo que la orden ya sabe y ofrece retirados.
        """
        retirado = self.persona('retirado3', 'Conductores', 'Ex', 'Empleado')
        retirado.perfil.retirado = True
        retirado.perfil.save()
        orden = self._historica()
        respuesta = self.client.get(
            reverse('gestion:actualizar_orden', args=[orden.pk]))
        self.assertTemplateUsed(respuesta, 'gestion/form_programacion.html')
        cuadrilla = respuesta.context['cuadrilla_form']
        self.assertIn(retirado, cuadrilla.fields['conductor'].queryset)
        self.assertFalse(cuadrilla.fields['conductor'].required,
                         "el acta física puede no traer conductor")
        self.assertEqual(respuesta.context['form'].instance.cliente, self.cli)

    def test_guardar_la_edicion_crea_su_programacion_con_cuadrilla_y_novedades(self):
        retirado = self.persona('retirado4', 'Conductores', 'Ex', 'Empleado')
        retirado.perfil.retirado = True
        retirado.perfil.save()
        ayudante = self.persona('ayu_n', 'Ayudantes', 'Luis', 'Mora')
        orden = self._historica()

        respuesta = self.client.post(
            reverse('gestion:actualizar_orden', args=[orden.pk]), {
                'fecha': '2024-05-10', 'cliente': self.cli.pk,
                'direccion': 'Calle 10 # 5-20',
                # La pregunta es obligatoria también aquí: registra lo que pasó.
                'requiere_disposicion_final': 'SI',
                'dispositor_final': Dispositor.objects.create(
                    nombre='Gestor histórico').pk,
                'cuadrilla-conductor': retirado.pk,
                'cuadrilla-vehiculo': self.camion.pk,
                'cuadrilla-ayudante': ayudante.pk,
                'cuadrilla-ayudante_novedad': ['INICIA_BODEGA', 'RETORNA_BODEGA'],
            })
        if respuesta.status_code != 302:
            self.fail(f"no guardó: {respuesta.context['form'].errors} "
                      f"{respuesta.context['cuadrilla_form'].errors}")

        orden.refresh_from_db()
        programacion = orden.programacion_origen
        self.assertEqual(programacion.estado, 'CONVERTIDA')
        cuadrilla = programacion.cuadrillas.get()
        self.assertEqual(cuadrilla.conductor, retirado,
                         "guardó al retirado sin exigirle seguridad social")
        self.assertEqual(cuadrilla.ayudante_novedad, 'INICIA_BODEGA,RETORNA_BODEGA')
        recorrido = orden.recorridos.get()
        self.assertEqual(recorrido.conductor, retirado)
        self.assertEqual(recorrido.ayudante, ayudante)
        self.assertEqual(orden.estado_orden, 'FINALIZADA',
                         "editar no le mueve el estado a la histórica")

    def test_al_editarla_la_historica_entra_a_la_cola_de_conciliacion(self):
        """
        Nace en NO_APLICA porque no tenía programación; al editarla se le crea
        una, así que ya puede conciliarse como cualquier otra (pedido del
        usuario, sep-2026).
        """
        orden = self._historica()
        self.assertEqual(orden.estado_conciliacion, 'NO_APLICA')
        self.assertNotIn(orden.pk, [f['orden'].pk for f in
                                    self.client.get(reverse('gestion:conciliaciones')).context['filas']])

        datos = {'fecha': '2024-05-10', 'cliente': self.cli.pk,
                 'requiere_disposicion_final': 'NO',
                 'destino_sin_disposicion': Dispositor.objects.get(
                     nombre=Dispositor.SIN_DISPOSICION).pk,
                 'cuadrilla-vehiculo': self.camion.pk}
        respuesta = self.client.post(
            reverse('gestion:actualizar_orden', args=[orden.pk]), datos, follow=True)

        orden.refresh_from_db()
        self.assertEqual(orden.estado_conciliacion, 'PENDIENTE')
        self.assertContains(respuesta, 'entra a la cola de conciliación')
        self.assertIn(orden.pk, [f['orden'].pk for f in
                                 self.client.get(reverse('gestion:conciliaciones')).context['filas']])

        # Y desde ahí se concilia como cualquier otra.
        self.client.post(reverse('gestion:conciliar_orden', args=[orden.pk]),
                         {'transporte_cantidad': '8 m³', 'volver': 'conciliaciones'})
        orden.refresh_from_db()
        self.assertEqual(orden.estado_conciliacion, 'CONCILIADA')
        self.assertEqual(orden.programacion_origen.transporte_cantidad, '8 m³')

    def test_si_al_editarla_ya_trae_la_cantidad_queda_conciliada(self):
        orden = self._historica()
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]), {
            'fecha': '2024-05-10', 'cliente': self.cli.pk,
            'requiere_disposicion_final': 'NO',
            'destino_sin_disposicion': Dispositor.objects.get(
                nombre=Dispositor.SIN_DISPOSICION).pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'transporte_cantidad': '12 m³'})
        orden.refresh_from_db()
        self.assertEqual(orden.estado_conciliacion, 'CONCILIADA')
        self.assertIsNotNone(orden.fecha_conciliacion)

    def test_reeditar_no_le_devuelve_la_conciliacion_ya_hecha(self):
        """Una vez conciliada, volver a editarla no la manda de nuevo a la cola."""
        orden = self._historica()
        datos = {'fecha': '2024-05-10', 'cliente': self.cli.pk,
                 'requiere_disposicion_final': 'NO',
                 'destino_sin_disposicion': Dispositor.objects.get(
                     nombre=Dispositor.SIN_DISPOSICION).pk,
                 'cuadrilla-vehiculo': self.camion.pk}
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]), datos)
        self.client.post(reverse('gestion:conciliar_orden', args=[orden.pk]),
                         {'transporte_cantidad': '8 m³'})
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]),
                         dict(datos, direccion='Otra'))
        orden.refresh_from_db()
        self.assertEqual(orden.estado_conciliacion, 'CONCILIADA')

    def test_editar_una_orden_normal_no_le_toca_la_conciliacion(self):
        conductor = self.persona('cond_n', 'Conductores', 'Ana', 'Ruiz')
        self.con_ss(conductor)
        camion = self.vehiculo(placa='NRM001')
        programacion = self.programacion(cliente=self.cli, conductor=conductor, vehiculo=camion)
        orden = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(orden.estado_conciliacion, 'PENDIENTE')

        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]), {
            'fecha': programacion.fecha.isoformat(), 'cliente': self.cli.pk,
            'requiere_disposicion_final': 'NO',
            'destino_sin_disposicion': Dispositor.objects.get(
                nombre=Dispositor.SIN_DISPOSICION).pk,
            'cuadrilla-conductor': conductor.pk, 'cuadrilla-vehiculo': camion.pk})
        orden.refresh_from_db()
        self.assertEqual(orden.estado_conciliacion, 'PENDIENTE', "su estado lo maneja Conciliar")

    def test_corregir_la_cantidad_editando_la_orden_tambien_cambia_el_acta(self):
        """Orden 22414 (dic-2026): conciliada con 19660, corregida a 15660; el acta seguía en 19660."""
        conductor = self.persona('cond_q', 'Conductores', 'Luz', 'Mora')
        self.con_ss(conductor)
        camion = self.vehiculo(placa='NRM002')
        programacion = self.programacion(cliente=self.cli, conductor=conductor, vehiculo=camion)
        orden = programacion.convertir_en_orden(self.asesor)
        acta = Manifiesto.objects.create(recorrido=orden.recorridos.first(), estado_firma='FIRMADO')
        orden.conciliar_transporte('19660')
        datos = {
            'fecha': programacion.fecha.isoformat(), 'cliente': self.cli.pk,
            'requiere_disposicion_final': 'NO',
            'destino_sin_disposicion': Dispositor.objects.get(
                nombre=Dispositor.SIN_DISPOSICION).pk,
            'cuadrilla-conductor': conductor.pk, 'cuadrilla-vehiculo': camion.pk}

        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]),
                         dict(datos, transporte_cantidad='15660'))
        programacion.refresh_from_db()
        acta.refresh_from_db()
        self.assertEqual(programacion.transporte_cantidad, '15660')
        self.assertEqual(acta.transporte_cantidad, '15660')

        # Guardar la orden con el campo vacío no le borra la cantidad al acta.
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]), datos)
        acta.refresh_from_db()
        self.assertEqual(acta.transporte_cantidad, '15660')

    def test_reeditar_la_historica_conserva_su_programacion(self):
        """La segunda edición no crea otra programación: reutiliza la suya."""
        orden = self._historica()
        datos = {'fecha': '2024-05-10', 'cliente': self.cli.pk,
                 'requiere_disposicion_final': 'NO',
                 'destino_sin_disposicion': Dispositor.objects.get(
                     nombre=Dispositor.SIN_DISPOSICION).pk,
                 'cuadrilla-vehiculo': self.camion.pk}
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]), datos)
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]),
                         dict(datos, direccion='Otra dirección'))
        self.assertEqual(Programacion.objects.filter(orden=orden).count(), 1)

    def test_el_acta_digital_registra_novedades_en_una_historica(self):
        """
        Las novedades operacionales viven en el acta: el botón Llenar del
        expediente de la orden también funciona para una histórica (crea su
        acta digital junto al escaneo del físico).
        """
        orden = self._historica()
        recorrido = orden.recorridos.get()
        respuesta = self.client.post(
            reverse('gestion:firmar_manifiesto_step', args=[recorrido.pk, 'paso3']),
            {'tiempo_inicio_operativo': '07:00', 'tiempo_final_operativo': '11:00',
             'nov-VARADA-marcada': 'on',
             'nov-VARADA-observacion': 'Pinchazo en la vía',
             'nov-VARADA-hora_inicio': '08:00', 'nov-VARADA-hora_final': '09:00'})
        self.assertEqual(respuesta.status_code, 302)
        acta = Manifiesto.objects.get(recorrido=recorrido)
        novedad = acta.novedades_operacionales.get()
        self.assertEqual(novedad.tipo, 'VARADA')
        self.assertEqual(novedad.observacion, 'Pinchazo en la vía')

    def test_un_conductor_retirado_se_puede_registrar(self):
        """La orden es vieja: pudo atenderla alguien que ya no está."""
        retirado = self.persona('retirado', 'Conductores', 'Ex', 'Empleado')
        retirado.perfil.retirado = True
        retirado.perfil.save()
        form = OrdenHistoricaForm(
            dict(self.datos(), conductor=retirado.pk),
            {'acta': archivo('acta.pdf')})
        self.assertTrue(form.is_valid(), form.errors)


# ============================================================
#  CONCILIACIÓN DE "TRANSPORTE - CANTIDAD"
# ============================================================
class ConciliacionTests(BaseCRM):

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.url = reverse('gestion:conciliar_orden', args=[self.orden.pk])
        self.entrar(self.asesor)

    def test_conciliar_guarda_la_cantidad_en_la_programacion_y_cierra_el_pendiente(self):
        self.assertEqual(self.orden.estado_conciliacion, 'PENDIENTE')
        self.client.post(self.url, {'transporte_cantidad': '12 m³'})

        self.orden.refresh_from_db()
        self.programacion.refresh_from_db()
        self.assertEqual(self.orden.estado_conciliacion, 'CONCILIADA')
        self.assertIsNotNone(self.orden.fecha_conciliacion)
        self.assertEqual(self.programacion.transporte_cantidad, '12 m³')
        self.assertFalse(self.orden.pendiente_conciliacion)

    def test_conciliar_tambien_actualiza_el_acta_ya_firmada(self):
        """DECISIÓN PROVISIONAL del negocio: si cambia, hay que cambiar esta prueba."""
        acta = Manifiesto.objects.create(recorrido=self.recorrido,
                                         estado_firma='FIRMADO')
        self.client.post(self.url, {'transporte_cantidad': '9 m³'})
        acta.refresh_from_db()
        self.assertEqual(acta.transporte_cantidad, '9 m³')

    def test_sin_cantidad_no_se_concilia(self):
        self.client.post(self.url, {'transporte_cantidad': '   '})
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_conciliacion, 'PENDIENTE')

    def test_una_orden_que_no_maneja_conciliacion_no_cambia(self):
        self.orden.estado_conciliacion = 'NO_APLICA'
        self.orden.save()
        self.client.post(self.url, {'transporte_cantidad': '5 m³'})
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_conciliacion, 'NO_APLICA')

    def test_el_conductor_no_concilia(self):
        self.entrar(self.conductor)
        self.assertEqual(self.client.post(
            self.url, {'transporte_cantidad': '5 m³'}).status_code, 403)


# ============================================================
#  CONCILIACIONES: LA COLA, FILA POR FILA
# ============================================================
class ConciliacionesTests(BaseCRM):
    """
    La página «Conciliaciones»: todas las órdenes pendientes de Transporte -
    Cantidad, consecutivas y sin páginas, con el dato capturable en la misma
    fila. Cada fila se guarda sola (por fetch o, sin JS, volviendo a la
    página) usando la misma vista que el expediente.
    """

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.url = reverse('gestion:conciliaciones')
        self.entrar(self.asesor)

    def _otra_orden(self, placa, **extra):
        # `self.programacion` es la programación del escenario (servicio_completo
        # la pone en self.__dict__), así que el ayudante se llama por la clase.
        programacion = BaseCRM.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.vehiculo(placa), **extra)
        return programacion.convertir_en_orden(self.asesor)

    def test_la_lista_trae_solo_las_pendientes_consecutivas_y_sin_paginas(self):
        b = self._otra_orden('OBB178')
        conciliada = self._otra_orden('WNO623', transporte_cantidad='3 m³')   # nace conciliada
        cancelada = self._otra_orden('OBC727')
        cancelada.estado_orden = 'CANCELADA'
        cancelada.save()
        respuesta = self.client.get(self.url)
        self.assertEqual([f['orden'].pk for f in respuesta.context['filas']],
                         [self.orden.pk, b.pk])
        self.assertEqual(respuesta.context['n_pendientes'], 2)
        contenido = respuesta.content.decode()
        self.assertNotIn(f'#{conciliada.numero_orden}', contenido)
        self.assertNotIn(f'#{cancelada.numero_orden}', contenido)
        self.assertNotIn('page=', contenido)
        # Cada fila es un formulario propio hacia la misma vista de conciliar.
        self.assertEqual(contenido.count('class="cn-form"'), 2)
        self.assertIn(reverse('gestion:conciliar_orden', args=[self.orden.pk]), contenido)
        self.assertIn('Succión de pozo séptico', contenido, "dice qué se hizo, para saber qué conciliar")
        self.assertIn('Quedan <strong id="cn-quedan">2</strong>', contenido)

    def test_guardar_una_fila_por_fetch_concilia_solo_esa_y_responde_json(self):
        otra = self._otra_orden('OBB178')
        respuesta = self.client.post(
            reverse('gestion:conciliar_orden', args=[self.orden.pk]),
            {'transporte_cantidad': '12 m³', 'volver': 'conciliaciones'},
            HTTP_X_REQUESTED_WITH='fetch')
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()['ok'], True)
        self.assertEqual(respuesta.json()['cantidad'], '12 m³')
        self.orden.refresh_from_db(); otra.refresh_from_db()
        self.assertEqual(self.orden.estado_conciliacion, 'CONCILIADA')
        self.assertEqual(otra.estado_conciliacion, 'PENDIENTE', "solo la fila guardada")
        self.programacion.refresh_from_db()
        self.assertEqual(self.programacion.transporte_cantidad, '12 m³')
        # Ya no está en la cola.
        self.assertNotIn(f'#{self.orden.numero_orden}', self.client.get(self.url).content.decode())

    def test_por_fetch_el_error_llega_como_json_400_y_no_cambia_nada(self):
        respuesta = self.client.post(
            reverse('gestion:conciliar_orden', args=[self.orden.pk]),
            {'transporte_cantidad': '  '}, HTTP_X_REQUESTED_WITH='fetch')
        self.assertEqual(respuesta.status_code, 400)
        self.assertFalse(respuesta.json()['ok'])
        self.assertIn('Escribe la cantidad', respuesta.json()['mensaje'])
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_conciliacion, 'PENDIENTE')

    def test_sin_javascript_vuelve_a_la_pagina_de_conciliaciones(self):
        respuesta = self.client.post(
            reverse('gestion:conciliar_orden', args=[self.orden.pk]),
            {'transporte_cantidad': '12 m³', 'volver': 'conciliaciones'})
        # assertRedirects pediría la página y se comería el mensaje: se mira aparte.
        self.assertRedirects(respuesta, self.url, fetch_redirect_response=False)
        self.assertContains(self.client.get(self.url), 'conciliada: Transporte - Cantidad = 12 m³')

    def test_desde_el_expediente_sigue_volviendo_al_expediente(self):
        respuesta = self.client.post(
            reverse('gestion:conciliar_orden', args=[self.orden.pk]),
            {'transporte_cantidad': '12 m³'})
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden', args=[self.orden.pk]))

    def test_corregir_vuelve_a_conciliar_con_el_valor_nuevo(self):
        for cantidad in ('12 m³', '13 m³'):
            self.client.post(reverse('gestion:conciliar_orden', args=[self.orden.pk]),
                             {'transporte_cantidad': cantidad}, HTTP_X_REQUESTED_WITH='fetch')
        self.programacion.refresh_from_db()
        self.assertEqual(self.programacion.transporte_cantidad, '13 m³')

    def test_el_boton_esta_en_ordenes_y_la_tarjeta_del_tablero_lleva_aqui(self):
        self.assertContains(self.client.get(reverse('gestion:lista_ordenes')), self.url)
        admin = self.persona('admin', superusuario=True)
        self.entrar(admin)
        self.assertContains(self.client.get(reverse('gestion:dashboard')), f'href="{self.url}"')

    def test_solo_gestion(self):
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_la_estructura_que_el_js_espera(self):
        contenido = self.client.get(self.url).content.decode()
        self.assertIn('name="transporte_cantidad"', contenido)
        self.assertIn('id="cn-avance"', contenido)
        self.assertIn("'X-Requested-With': 'fetch'", contenido)
        self.assertNotIn('new bootstrap.', contenido, "el bundle carga después del bloque de contenido")


# ============================================================
#  FACTURACIÓN INTERNA
# ============================================================
# ============================================================
#  MÓDULO DE BÁSCULAS
# ============================================================
class BasculasTests(BaseCRM):
    """
    La cola de tiquetes de pesaje (sep-2026, pedido de la clienta para
    dedicarle una persona): todas las órdenes que se planearon pesar, las que
    faltan primero, con el archivo capturable en la misma fila. La trabajan
    gestión y los dos cargos de oficina que antes no tenían módulo.
    """

    def setUp(self):
        self.admin = self.persona('admin', superusuario=True)
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.auxiliar = self.persona('auxi', 'Auxiliares Administrativas', 'Luz', 'Mora')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.cli = self.cliente()
        self.sede = Sede.objects.create(cliente=self.cli, nombre='Sede Norte',
                                        direccion='Cll 170 # 8-20')
        self.pesan = self._orden('WGY347', bascula='PESAN', sede_cliente=self.sede)
        self.del_cliente = self._orden('OBB178', bascula='PESO_CLIENTE')
        self.sin_pesaje = self._orden('NRM001', bascula='NO')
        self.url = reverse('gestion:basculas')

    def _orden(self, placa, **extra):
        camion = Vehiculo.objects.filter(placa=placa).first() or self.vehiculo(placa)
        programacion = self.programacion(cliente=self.cli, conductor=self.conductor,
                                         vehiculo=camion, **extra)
        return programacion.convertir_en_orden(self.asesor)

    def _subir(self, orden, contenido=b'%PDF-1.4 tiquete', follow=False, **extra):
        datos = {'bascula_adjunto': SimpleUploadedFile('tiquete.pdf', contenido)}
        datos.update(extra)
        return self.client.post(reverse('gestion:subir_bascula', args=[orden.pk]), datos,
                                follow=follow)

    def test_quien_entra_y_quien_no(self):
        """Gestión y los cargos de oficina a los que se les dedicó el trabajo."""
        for persona in (self.admin, self.asesor, self.auxiliar,
                        self.persona('admvo', 'Administrativo', 'Juan', 'Gil')):
            with self.subTest(quien=persona.username):
                self.entrar(persona)
                self.assertEqual(self.client.get(self.url).status_code, 200)
        for rol in ('Conductores', 'Ayudantes', 'Talento Humano', 'SISO'):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'x{rol[:4].lower()}', rol))
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self._subir(self.pesan).status_code, 403)

    def test_la_lista_trae_solo_las_de_pesaje_y_las_que_faltan_primero(self):
        self.entrar(self.auxiliar)
        self.del_cliente.bascula_adjunto.save('ya.pdf', SimpleUploadedFile('y.pdf', b'%PDF'),
                                              save=True)
        respuesta = self.client.get(self.url)
        numeros = [f['orden'].numero_orden for f in respuesta.context['filas']]
        self.assertEqual(numeros, [self.pesan.numero_orden, self.del_cliente.numero_orden],
                         "la que falta va primero; la que no se pesa no aparece")
        self.assertNotIn(self.sin_pesaje.numero_orden, numeros)
        self.assertEqual((respuesta.context['n_total'], respuesta.context['n_faltan']), (2, 1))
        # Los datos para casar el tiquete con su orden (lo pidió la clienta).
        self.assertContains(respuesta, f'#{self.pesan.numero_orden}')
        self.assertContains(respuesta, self.cli.nombre)
        self.assertContains(respuesta, 'Sede Norte')
        self.assertContains(respuesta, 'WGY347')
        self.assertContains(respuesta, 'Pesa el cliente')

    def test_subir_el_tiquete_desde_la_fila_y_reemplazarlo(self):
        self.entrar(self.auxiliar)
        respuesta = self._subir(self.pesan, filtros='estado=pendientes&q=&page=1')
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn(f'#fila-{self.pesan.pk}', respuesta['Location'])
        self.assertIn('estado=pendientes', respuesta['Location'], "vuelve al mismo filtro")
        self.pesan.refresh_from_db()
        self.assertTrue(self.pesan.bascula_adjunto)
        self.assertEqual(self.pesan.bascula_adjunto.read(), b'%PDF-1.4 tiquete')
        self.assertEqual(self.client.get(self.url).context['n_faltan'], 1,
                         "ya solo falta la otra")
        # Reemplazar el que quedó mal (la clienta pidió poder corregir).
        self._subir(self.pesan, contenido=b'%PDF-1.4 corregido')
        self.pesan.refresh_from_db()
        self.assertEqual(self.pesan.bascula_adjunto.read(), b'%PDF-1.4 corregido')

    def test_sin_archivo_o_sin_pesaje_no_guarda(self):
        self.entrar(self.auxiliar)
        self.assertContains(self.client.post(reverse('gestion:subir_bascula', args=[self.pesan.pk]),
                                             {}, follow=True), 'Elige la foto o el archivo')
        self.pesan.refresh_from_db()
        self.assertFalse(self.pesan.bascula_adjunto)
        self.assertContains(self._subir(self.sin_pesaje, follow=True),
                            'no se planeó con pesaje')
        self.sin_pesaje.refresh_from_db()
        self.assertFalse(self.sin_pesaje.bascula_adjunto)

    def test_los_filtros_y_la_busqueda(self):
        self.entrar(self.auxiliar)
        self.del_cliente.bascula_adjunto.save('ya.pdf', SimpleUploadedFile('y.pdf', b'%PDF'),
                                              save=True)
        solo = lambda **g: [f['orden'].pk for f in self.client.get(self.url, g).context['filas']]
        self.assertEqual(solo(estado='pendientes'), [self.pesan.pk])
        self.assertEqual(solo(estado='cargadas'), [self.del_cliente.pk])
        self.assertEqual(solo(q=str(self.pesan.numero_orden)), [self.pesan.pk])
        self.assertEqual(solo(q='WGY347'), [self.pesan.pk])
        self.assertEqual(solo(q='Transportes'), [self.pesan.pk, self.del_cliente.pk])
        self.assertEqual(solo(q='nada de nada'), [])

    def test_el_cargo_de_oficina_aterriza_en_basculas_y_no_ve_nada_mas(self):
        self.entrar(self.auxiliar)
        self.assertRedirects(self.client.get(reverse('gestion:dashboard_redirect')), self.url)
        menu = self.client.get(self.url).content.decode()
        self.assertIn(self.url, menu)
        for otra in (reverse('gestion:lista_ordenes'), reverse('gestion:lista_clientes'),
                     reverse('gestion:lista_facturas'), reverse('gestion:conciliaciones')):
            with self.subTest(url=otra):
                self.assertNotIn(f'href="{otra}"', menu, "no se le ofrece nada más")
                self.assertEqual(self.client.get(otra).status_code, 403)

    def test_el_asesor_sigue_subiendolo_desde_el_expediente(self):
        """La pantalla nueva no le quita a gestión lo que ya hacía."""
        self.entrar(self.asesor)
        self.client.post(reverse('gestion:detalle_orden', args=[self.pesan.pk]),
                         {'submit_bascula': '1',
                          'bascula_adjunto': SimpleUploadedFile('t.pdf', b'%PDF-1.4 exp')})
        self.pesan.refresh_from_db()
        self.assertTrue(self.pesan.bascula_adjunto)
        self.assertContains(self.client.get(self.url), 'Cargado')


class FacturacionTests(BaseCRM):
    """
    La factura interna se arma con las órdenes del cliente (precio escrito,
    peso = cantidad conciliada), genera su PDF para transcribirlo al software
    de facturación electrónica, guarda lo que ese software devuelve y se envía
    al cliente con lo marcado. Solo administradores; una orden en una sola
    factura.
    """

    def setUp(self):
        self.admin = self.persona('admin', superusuario=True)
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.cli = self.cliente(contab_correo_facturacion='facturacion@cliente.co')
        self.sede = Sede.objects.create(cliente=self.cli, nombre='Sede Norte', direccion='Cll 170 # 8-20')
        # Conciliada, en una sede y con servicios instruidos.
        self.una = self._orden('WGY347', transporte_cantidad='12 m³', sede_cliente=self.sede,
                               succ_canecas=True, succ_canecas_cant='3',
                               sond_red_aguas_negras=True, sond_red_aguas_negras_cant='20 m')
        self.otra = self._orden('OBB178')                                   # sin conciliar, sin sede
        self.entrar(self.admin)

    def _orden(self, placa, cliente=None, **extra):
        camion = Vehiculo.objects.filter(placa=placa).first() or self.vehiculo(placa)
        programacion = self.programacion(cliente=cliente or self.cli, conductor=self.conductor,
                                         vehiculo=camion, **extra)
        return programacion.convertir_en_orden(self.asesor)

    def _crear(self, ordenes=None, **extra):
        ordenes = ordenes if ordenes is not None else [self.una, self.otra]
        datos = {'cliente': self.cli.pk, 'ordenes': [o.pk for o in ordenes],
                 'descripcion': 'Transporte de residuos', 'corte_facturacion': 'Corte 15',
                 'correo_facturacion': 'facturacion@cliente.co',
                 'copiar_factura': '1', 'copiar_xml': '1'}
        for o in ordenes:
            datos[f'precio_{o.pk}'] = '500.000'
        follow = datos.pop('follow', False)
        datos.update(extra)
        follow = datos.pop('follow', follow)
        return self.client.post(reverse('gestion:crear_factura'), datos, follow=follow)

    def test_la_comercial_preliquida_y_la_administradora_factura(self):
        """Nov-2026: la asesora (comercial) arma preliquidaciones de su cartera; facturar es de administración."""
        f = Factura.objects.create(cliente=self.cli)
        self.entrar(self.asesor)
        for nombre, args in (('lista_facturas', []), ('crear_factura', []), ('detalle_factura', [f.pk]),
                             ('editar_factura', [f.pk]), ('factura_pdf', [f.pk]), ('factura_excel', [f.pk]),
                             ('ordenes_por_preliquidar', [])):
            with self.subTest(url=nombre):
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=args)).status_code, 200)
        self.assertEqual(self.client.get(reverse('gestion:registrar_pago', args=[self.una.pk])).status_code, 403)
        self.assertContains(self.client.get(reverse('gestion:lista_ordenes')), reverse('gestion:lista_facturas'))
        self.entrar(self.admin)
        self.assertContains(self.client.get(reverse('gestion:dashboard')), reverse('gestion:lista_facturas'))

    def test_nadie_mas_que_administradores_ni_sin_sesion(self):
        """
        Oct-2026: la facturación, solo administradores y superadministradores.
        Nov-2026: también las asesoras (la comercial preliquida); los demás roles, no.
        """
        f = Factura.objects.create(cliente=self.cli)
        urls = [reverse('gestion:lista_facturas'), reverse('gestion:crear_factura'),
                reverse('gestion:previa_factura'),
                reverse('gestion:detalle_factura', args=[f.pk]),
                reverse('gestion:editar_factura', args=[f.pk]),
                reverse('gestion:factura_pdf', args=[f.pk]),
                reverse('gestion:factura_excel', args=[f.pk]),
                reverse('gestion:ordenes_por_preliquidar'),
                reverse('gestion:registrar_pago', args=[self.una.pk])]
        # Sin sesión: a iniciar sesión, nunca la página.
        self.client.logout()
        for url in urls:
            with self.subTest(url=url, quien='sin sesión'):
                respuesta = self.client.get(url)
                self.assertEqual(respuesta.status_code, 302)
                self.assertIn('login', respuesta['Location'])
        # Ningún otro rol, ni por GET ni por POST.
        roles = ['Conductores', 'Ayudantes', 'SISO', 'Talento Humano', 'Planificadores',
                 'Auxiliares Administrativas', 'Administrativo', 'Director Técnico']
        for i, rol in enumerate(roles):
            persona = self.persona(f'rol{i}', rol)
            persona.set_password('Clave-123!'); persona.is_active = True; persona.save()
            self.client.force_login(persona)
            for url in urls:
                with self.subTest(url=url, rol=rol):
                    self.assertNotEqual(self.client.get(url).status_code, 200)
                    self.assertNotEqual(self.client.post(url, {}).status_code, 200)
            self.assertEqual(Factura.objects.count(), 1, "nadie más crea facturas")
        # El administrador (grupo, no superusuario) sí.
        jefe = self.persona('jefa', 'Administradores')
        self.client.force_login(jefe)
        for url in urls:
            with self.subTest(url=url, quien='administradora'):
                # Sin negarle nada (la vista previa solo recibe POST: 405 al GET).
                self.assertNotIn(self.client.get(url).status_code, (302, 403, 404))

    def test_los_correos_de_facturas_no_se_ven_fuera_de_facturacion(self):
        """
        Oct-2026: solo administración. Nov-2026: también la comercial (tiene
        «ver la facturación» de base); los cargos sin facturación siguen sin verlos.
        """
        de_factura = EnvioCorreo.objects.create(
            cliente=self.cli, destinatarios='a@b.co', asunto='Factura SOL-0001',
            adjuntos=['factura:1'], enviado_por=self.admin)
        normal = EnvioCorreo.objects.create(
            cliente=self.cli, destinatarios='a@b.co', asunto='Documentos del servicio',
            adjuntos=['acta:1'], enviado_por=self.admin)
        self.entrar(self.asesor)
        self.assertIn(de_factura, self.client.get(reverse('gestion:centro_correos')).context['envios'])
        # A una asesora a la que se le quitó la facturación, no le salen.
        from .accesos import BASE
        from .models import AccesosAsesor
        sin_facturacion = self.persona('sinfac', 'Asesores', 'Rosa', 'Paz')
        AccesosAsesor.objects.create(usuario=sin_facturacion, claves=sorted(
            BASE - {'facturacion.ver', 'facturacion.preliquidar'}))
        self.entrar(sin_facturacion)
        centro = self.client.get(reverse('gestion:centro_correos'))
        self.assertIn(normal, centro.context['envios'])
        self.assertNotIn(de_factura, centro.context['envios'])
        self.assertEqual(self.client.get(reverse('gestion:detalle_envio_correo', args=[de_factura.pk])).status_code, 404)
        ficha = self.client.get(reverse('gestion:ficha_cliente', args=[self.cli.pk]))
        self.assertNotContains(ficha, 'Factura SOL-0001')
        self.entrar(self.admin)
        self.assertIn(de_factura, self.client.get(reverse('gestion:centro_correos')).context['envios'])

    def test_el_panel_admin_de_django_no_le_muestra_facturas_a_un_staff_cualquiera(self):
        staff = self.persona('staff', 'Asesores')
        staff.is_staff = True
        staff.save()
        staff.user_permissions.set(Permission.objects.filter(codename__in=['view_factura', 'view_lineafactura']))
        self.client.force_login(staff)
        self.assertNotEqual(self.client.get('/admin/gestion/factura/').status_code, 200)
        self.assertNotEqual(self.client.get('/admin/gestion/lineafactura/').status_code, 200)

    # ---- Lo que se le adjunta al cliente: diez cosas, en el orden pedido ----
    # (siete de sep-2026 y, de nov-2026, el Excel, los informes y las fotos antes de «Otros»)

    # Lo que el cliente puede ver en su enlace, en el orden que pidió la clienta
    # (la factura electrónica y el XML los sube la administradora al final).
    ORDEN_ADJUNTOS = ['Orden de compra', 'Orden de pedido', 'Órdenes de servicio', 'Básculas',
                      'Preliquidación en Excel', 'Informes', 'Fotos del servicio', 'Otros']

    def _lista_de_adjuntos(self, contenido, clase):
        """Solo el bloque «Copiar al cliente»: fuera hay otros «Órdenes de servicio»."""
        return contenido.split(f'class="{clase}"', 1)[1].split('</ol>', 1)[0]

    def test_el_formulario_lista_los_documentos_para_el_cliente_en_su_orden(self):
        contenido = self.client.get(
            reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}').content.decode()
        bloque = self._lista_de_adjuntos(contenido, 'fe-lista')
        self.assertEqual(sorted(self.ORDEN_ADJUNTOS, key=bloque.index), self.ORDEN_ADJUNTOS,
                         "el orden lo pidió la clienta: OC, pedido, órdenes de servicio, básculas, "
                         "Excel, informes, fotos y otros")
        # Nov-2026: los documentos van en la tarjeta 5, no en un popup; la FEV y el XML ya no están aquí.
        self.assertIn('5 · Documentos para el cliente', contenido)
        self.assertNotIn('name="pdf_oficial"', contenido)
        self.assertNotIn('name="xml"', contenido)
        self.assertNotIn('6 · Orden de facturación', contenido)
        self.assertNotIn('name="concepto_facturacion"', contenido)
        # 23-nov-2026: sin «Guardar y enviar al cliente» en el formulario; se envía desde el expediente.
        self.assertNotIn('name="submit_enviar_cliente"', contenido)
        self.assertNotIn('Guardar y enviar al cliente', contenido)
        self.assertNotIn('submit_pasar', contenido)
        # Lo que no está en el sistema se sube desde el computador.
        self.assertIn('enctype="multipart/form-data"', contenido)
        for campo in ('archivo_orden_compra', 'archivo_orden_pedido', 'otros_archivos'):
            self.assertIn(f'name="{campo}"', contenido)
        # La vista previa no reenvía los archivos en cada tecla.
        self.assertIn("el.type === 'file'", contenido)

    def test_se_suben_los_documentos_del_cliente_al_crear_la_factura(self):
        self._crear(archivo_orden_compra=SimpleUploadedFile('oc.pdf', b'%PDF-1.4 oc'),
                    archivo_orden_pedido=SimpleUploadedFile('op.pdf', b'%PDF-1.4 op'),
                    otros_archivos=[SimpleUploadedFile('remision.pdf', b'%PDF-1.4 rem')],
                    copiar_orden_compra='1', copiar_orden_pedido='1', copiar_otros='1',
                    corte_facturacion='Corte 30')
        factura = Factura.objects.get()
        self.assertTrue(factura.archivo_orden_compra)
        self.assertTrue(factura.archivo_orden_pedido)
        self.assertEqual([a.nombre for a in factura.adjuntos.all()], ['remision.pdf'])
        self.assertTrue(factura.copiar_orden_compra and factura.copiar_orden_pedido
                        and factura.copiar_otros)
        # Son lo que el cliente ve en su enlace (nov-2026), con su nombre.
        from .aprobacion import documentos_para_el_cliente
        grupos = documentos_para_el_cliente(factura)
        self.assertEqual([g['etiqueta'] for g in grupos], ['Orden de compra', 'Orden de pedido', 'Otros'])
        nombres = [n for g in grupos for n, _c in g['archivos']]
        self.assertTrue(nombres[0].startswith('oc') and nombres[1].startswith('op'), nombres)
        self.assertEqual(nombres[2], 'remision.pdf')

    def test_solo_se_envian_los_tiquetes_elegidos_en_el_popup(self):
        for orden in (self.una, self.otra):
            orden.bascula_adjunto.save(f'tq{orden.pk}.pdf',
                                       SimpleUploadedFile('t.pdf', b'%PDF-1.4 t'), save=True)
        self._crear(copiar_basculas='1', basculas_excluidas=str(self.una.pk))
        factura = Factura.objects.get()
        elegidas = {l.orden_id: l.copiar_bascula for l in factura.lineas.all()}
        self.assertEqual(elegidas, {self.una.pk: False, self.otra.pk: True})
        # Al cliente le llega solo el tiquete elegido (nov-2026: por su enlace).
        from .aprobacion import documentos_para_el_cliente
        claves = [c for g in documentos_para_el_cliente(factura) for _n, c in g['archivos']]
        self.assertIn(f'bascula_{self.otra.pk}', claves)
        self.assertNotIn(f'bascula_{self.una.pk}', claves)
        # Una orden que se marque después entra sola: se guardan las EXCLUIDAS.
        editar = self.client.get(reverse('gestion:editar_factura', args=[factura.pk]))
        self.assertEqual(editar.context['datos']['basculas_excluidas'], str(self.una.pk))
        self.assertContains(editar, 'name="basculas_excluidas"')

    def test_el_expediente_sube_los_archivos_que_falten(self):
        self._crear()
        factura = Factura.objects.get()
        self.client.post(reverse('gestion:detalle_factura', args=[factura.pk]), {
            'submit_subir': '1',
            'archivo_orden_compra': SimpleUploadedFile('oc.pdf', b'%PDF-1.4 oc'),
            'otros_archivos': [SimpleUploadedFile('extra.pdf', b'%PDF-1.4 x')]})
        factura.refresh_from_db()
        self.assertTrue(factura.archivo_orden_compra)
        self.assertEqual([a.nombre for a in factura.adjuntos.all()], ['extra.pdf'])
        # Cada archivo cargado sale como enlace (otra pestaña / volver a bajarlo).
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, f'href="{factura.adjuntos.get().archivo.url}" target="_blank"')
        self.assertContains(detalle, 'extra.pdf')

    def test_la_factura_admite_varios_correos_de_facturacion(self):
        """Un campo por correo (y se aceptan pegados con coma); van todos."""
        respuesta = self._crear(correo_facturacion=['facturacion@cliente.co',
                                                    'contabilidad@cliente.co, tesoreria@cliente.co',
                                                    '', 'FACTURACION@cliente.co'])
        factura = Factura.objects.get()
        self.assertEqual(factura.correo_facturacion,
                         'facturacion@cliente.co, contabilidad@cliente.co, tesoreria@cliente.co',
                         "sin vacíos y sin repetidos (aunque cambie el mayúsculas)")

        # Vuelven al formulario, uno por fila, y el botón de añadir está ahí.
        editar = self.client.get(reverse('gestion:editar_factura', args=[factura.pk]))
        self.assertEqual(editar.context['datos']['correos'],
                         ['facturacion@cliente.co', 'contabilidad@cliente.co',
                          'tesoreria@cliente.co'])
        self.assertContains(editar, 'Añadir otro correo')
        self.assertContains(editar, 'value="tesoreria@cliente.co"')

        # El enlace del cliente les llega a los tres.
        mail.outbox.clear()
        self.client.post(reverse('gestion:detalle_factura', args=[factura.pk]),
                         {'submit_enviar_cliente': '1', 'correo_facturacion': factura.correo_facturacion})
        self.assertEqual(mail.outbox[0].to, ['facturacion@cliente.co',
                                             'contabilidad@cliente.co',
                                             'tesoreria@cliente.co'])
        self.assertEqual(EnvioCorreo.objects.get().destinatarios,
                         'facturacion@cliente.co, contabilidad@cliente.co, tesoreria@cliente.co')

    def test_un_correo_mal_escrito_se_reclama_y_no_se_guarda(self):
        respuesta = self._crear(correo_facturacion=['bueno@cliente.co', 'esto no es un correo'])
        self.assertContains(respuesta, 'no parece un correo')
        self.assertFalse(Factura.objects.exists())

    def test_el_corte_de_facturacion_es_interno_y_no_sale_a_ninguna_parte(self):
        """Ni en el PDF, ni en la vista previa, ni en el Excel, ni en el correo."""
        from io import BytesIO
        from openpyxl import load_workbook
        from .views import _html_factura, _lineas_con_detalle
        corte = 'Corte 15 · del 1 al 15 de septiembre'
        self._crear(corte_facturacion=corte, copiar_actas='1')
        factura = Factura.objects.get()
        self.assertEqual(factura.corte_facturacion, corte)
        Manifiesto.objects.create(recorrido=self.una.recorridos.get(), estado_firma='FIRMADO')

        # Se ve aquí dentro (y vuelve al formulario para corregirlo)…
        self.assertContains(self.client.get(reverse('gestion:detalle_factura', args=[factura.pk])),
                            corte)
        self.assertContains(self.client.get(reverse('gestion:editar_factura', args=[factura.pk])),
                            corte)
        # …pero NO en el PDF.
        html_pdf = _html_factura(factura, _lineas_con_detalle(factura), factura.total)
        self.assertNotIn(corte, html_pdf)
        # …ni en la vista previa en vivo.
        previa = self.client.post(reverse('gestion:previa_factura'), {
            'cliente': self.cli.pk, 'ordenes': [self.una.pk], f'precio_{self.una.pk}': '500.000',
            'corte_facturacion': corte}, HTTP_X_REQUESTED_WITH='fetch').content.decode()
        self.assertNotIn(corte, previa)
        # …ni en el Excel.
        excel = self.client.get(reverse('gestion:factura_excel', args=[factura.pk])).content
        hoja = load_workbook(BytesIO(excel)).active
        self.assertNotIn(corte, [str(c.value) for f in hoja.iter_rows() for c in f])
        # …ni en el correo al cliente (cuerpo, HTML ni adjuntos), ni en su enlace.
        mail.outbox.clear()
        self.client.post(reverse('gestion:detalle_factura', args=[factura.pk]),
                         {'submit_enviar_cliente': '1', 'correo_facturacion': 'facturacion@cliente.co'})
        correo = mail.outbox[0]
        self.assertNotIn(corte, correo.body + ' '.join(str(a) for a, _ in correo.alternatives))
        self.assertNotIn(corte.encode(), b''.join(a[1] for a in correo.attachments))
        enlace = factura.revisiones.get().token
        self.assertNotContains(self.client.get(reverse('gestion:revision_cliente', args=[enlace])), corte)

    def test_ya_no_existe_el_campo_de_orden_de_compra(self):
        """El documento se adjunta (punto 1 de «Copiar al cliente»), no se teclea."""
        self.assertFalse(hasattr(Factura(), 'orden_compra'))
        formulario = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        self.assertNotContains(formulario, 'name="orden_compra"')
        self.assertContains(formulario, 'name="corte_facturacion"')

    def test_las_ordenes_se_pueden_filtrar_por_sede_al_armar_la_preliquidacion(self):
        """El filtro solo esconde filas: lo que ya está marcado sigue en la factura."""
        otra_sede = Sede.objects.create(cliente=self.cli, nombre='Zona Franca', direccion='Cra 7 # 1-10')
        tercera = self._orden('WNO623', sede_cliente=otra_sede)
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        # Una entrada por sede distinta, alfabéticas y «Sin sede» de última.
        # Alfabéticas y «Sin sede» de ÚLTIMA (por eso una empieza por Z).
        self.assertEqual(respuesta.context['sedes'],
                         [{'nombre': 'Sede Norte', 'n': 1}, {'nombre': 'Zona Franca', 'n': 1},
                          {'nombre': 'Sin sede', 'n': 1}])
        contenido = respuesta.content.decode()
        self.assertIn('id="ff-sede"', contenido)
        self.assertIn('<option value="">Todas (3)</option>', contenido)
        self.assertIn('Zona Franca (1)', contenido)
        # Las DOS filas de cada orden (la suya y la de servicios) dicen su sede:
        # con eso el filtro las esconde juntas. (La celda del número también la
        # lleva, para el popup de básculas: por eso se miran solo los <tr>.)
        import re
        filas_de = lambda sede: len(re.findall(rf'<tr[^>]*data-sede="{sede}"', contenido))
        self.assertEqual(filas_de('Sede Norte'), 2)
        self.assertEqual(filas_de('Zona Franca'), 2)
        self.assertEqual(filas_de('Sin sede'), 2, "la que no tiene sede ni tercero")
        # Filtrar no cambia nada del servidor: se marcan órdenes de dos sedes y entran ambas.
        self._crear(ordenes=[self.una, tercera])
        factura = Factura.objects.get()
        self.assertEqual({l.orden_id for l in factura.lineas.all()}, {self.una.pk, tercera.pk})
        # Con una sola sede distinta el filtro no aparece: sería ruido.
        otro = self.cliente(nombre='Un solo sitio', identificacion='900999')
        self._orden('OBC727', cliente=otro, sede_cliente=Sede.objects.create(
            cliente=otro, nombre='Única', direccion='Cll 1'))
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={otro.pk}')
        self.assertEqual(len(respuesta.context['sedes']), 1)
        self.assertNotContains(respuesta, 'id="ff-sede"')

    def test_la_lista_se_filtra_por_pendientes_de_emitir_emitidas_y_facturadas(self):
        """«Pendiente por emitir» = sin factura electrónica realizada (oct-2026)."""
        url = reverse('gestion:lista_facturas')
        pendiente = Factura.objects.create(cliente=self.cli)
        emitida = Factura.objects.create(cliente=self.cli, numero_externo='FE-77',
                                         fe_realizada_en=timezone.now(), fe_realizada_por=self.admin)
        facturada = Factura.objects.create(cliente=self.cli, estado='FACTURADA',
                                           fe_realizada_en=timezone.now(), fe_realizada_por=self.admin)
        devuelta = Factura.objects.create(cliente=self.cli, estado='DEVUELTA')
        def numeros(**params):
            return {f.numero for f in self.client.get(url, params).context['facturas']}
        self.assertEqual(numeros(), {pendiente.numero, emitida.numero, facturada.numero, devuelta.numero})
        self.assertEqual(numeros(ver='por_emitir'), {pendiente.numero, devuelta.numero})
        self.assertEqual(numeros(ver='emitidas'), {emitida.numero, facturada.numero})
        self.assertEqual(numeros(ver='facturadas'), {facturada.numero})
        self.assertEqual(numeros(ver='preliquidaciones'), {pendiente.numero, emitida.numero, devuelta.numero},
                         "la devuelta por el cliente sigue en preliquidación")
        self.assertEqual(numeros(ver='devueltas'), {devuelta.numero})
        self.assertEqual(numeros(ver='cualquiercosa'), numeros(), "un filtro inválido muestra todas")
        # El buscador respeta el filtro, y la pantalla ofrece los chips y las cifras.
        self.assertEqual(numeros(ver='emitidas', q='FE-77'), {emitida.numero})
        self.assertEqual(numeros(ver='por_emitir', q='FE-77'), set())
        respuesta = self.client.get(url, {'ver': 'por_emitir'})
        self.assertContains(respuesta, 'Pendientes por emitir')
        self.assertContains(respuesta, 'href="?ver=por_emitir"')
        self.assertEqual(respuesta.context['n_sin_electronica'], 2, "la pendiente y la devuelta")

    # ---- Órdenes por preliquidar: la alerta y su tabla (oct-2026) ----

    def test_la_alerta_cuenta_las_ordenes_sin_preliquidar_de_todo_el_historial(self):
        from .views import _ordenes_facturables
        url = reverse('gestion:lista_facturas')
        vieja = self._orden('VCP886', fecha=datetime.date(2025, 3, 4))           # de hace mucho: también cuenta
        cancelada = self._orden('WNO623')
        OrdenServicio.objects.filter(pk=cancelada.pk).update(estado_orden='CANCELADA')
        respuesta = self.client.get(url)
        self.assertContains(respuesta, 'Tienes 3 órdenes por preliquidar')
        self.assertContains(respuesta, 'De 1 cliente')
        self.assertContains(respuesta, 'datetime="2025-03-04"', msg_prefix="la más antigua")
        self.assertContains(respuesta, f'href="{reverse("gestion:ordenes_por_preliquidar")}"')
        # Cuadra con lo que el formulario ofrece para preliquidar.
        tabla = self.client.get(reverse('gestion:ordenes_por_preliquidar'))
        self.assertEqual({f['orden'].pk for f in tabla.context['filas']},
                         {f['orden'].pk for f in _ordenes_facturables(self.cli)})
        # Preliquidar una la saca de la cuenta.
        self._crear(ordenes=[self.una])
        self.assertContains(self.client.get(url), 'Tienes 2 órdenes por preliquidar')
        self._crear(ordenes=[self.otra, vieja])
        respuesta = self.client.get(url)
        self.assertNotContains(respuesta, 'por preliquidar</strong>')
        self.assertContains(respuesta, 'Todas las órdenes están preliquidadas.')

    def test_la_tabla_de_ordenes_por_preliquidar_y_sus_filtros(self):
        url = reverse('gestion:ordenes_por_preliquidar')
        otro = self.cliente(nombre='Clínica del Sur SAS', identificacion='800111222')
        vieja = self._orden('VCP886', cliente=otro, fecha=datetime.date(2026, 7, 1))
        nueva = self._orden('WNO623', cliente=otro, fecha=timezone.localdate() - datetime.timedelta(days=20))
        respuesta = self.client.get(url)
        numeros = [f['orden'].pk for f in respuesta.context['filas']]
        self.assertEqual(numeros[0], vieja.pk, "la que más lleva esperando, arriba")
        self.assertEqual(set(numeros), {self.una.pk, self.otra.pk, vieja.pk, nueva.pk})
        self.assertEqual(respuesta.context['n_total'], 4)
        self.assertEqual(respuesta.context['n_clientes'], 2)
        # El selector ofrece solo los clientes que deben algo, con su cuenta.
        self.assertEqual({(c.pk, c.n) for c in respuesta.context['clientes']}, {(self.cli.pk, 2), (otro.pk, 2)})
        filas = {f['orden'].pk: f for f in respuesta.context['filas']}
        self.assertEqual(filas[nueva.pk]['dias'], 20)
        self.assertEqual(filas[nueva.pk]['espera'], 'media')
        self.assertEqual(filas[vieja.pk]['espera'], 'larga')
        self.assertTrue(filas[self.otra.pk]['sin_peso'])
        def pks(consulta):
            return {f['orden'].pk for f in self.client.get(url + consulta).context['filas']}
        self.assertEqual(pks(f'?cliente={otro.pk}'), {vieja.pk, nueva.pk})
        self.assertEqual(pks('?desde=2026-07-01&hasta=2026-07-31'), {vieja.pk})
        self.assertEqual(pks('?q=VCP886'), {vieja.pk}, "por placa")
        self.assertEqual(pks(f'?q=%23{self.una.numero_orden}'), {self.una.pk}, "por número de orden")
        self.assertEqual(pks('?q=Norte'), {self.una.pk}, "por sede")
        self.assertEqual(pks('?acta=firmada'), set(), "ninguna tiene el acta firmada")
        self.assertEqual(len(pks('?acta=sin_firmar')), 4)
        self.assertEqual(pks('?desde=basura'), pks(''), "una fecha mala no filtra ni revienta")
        self.assertContains(self.client.get(url + '?q=nada'), 'Ninguna orden por preliquidar con ese filtro.')

    def test_preliquidar_desde_la_tabla_abre_el_formulario_con_las_ordenes_marcadas(self):
        url = reverse('gestion:ordenes_por_preliquidar')
        # Una fila: el formulario de ese cliente con esa orden marcada.
        respuesta = self.client.get(url)
        enlace = f'{reverse("gestion:crear_factura")}?cliente={self.cli.pk}&orden={self.una.pk}"'
        self.assertContains(respuesta, enlace)
        formulario = self.client.get(reverse('gestion:crear_factura'),
                                     {'cliente': self.cli.pk, 'orden': [self.una.pk]})
        self.assertEqual(formulario.context['datos']['marcadas'], {self.una.pk})
        self.assertContains(formulario, 'class="ff-orden ff-marcada"', count=1)
        # Con el cliente filtrado, un botón las marca todas.
        respuesta = self.client.get(url + f'?cliente={self.cli.pk}')
        self.assertContains(respuesta, 'Preliquidar estas 2')
        self.assertEqual(sorted(respuesta.context['ids_del_cliente']), sorted([self.una.pk, self.otra.pk]))
        # Sin cliente elegido, no hay botón de «todas».
        self.assertNotContains(self.client.get(url), 'Preliquidar estas')

    # ---- Formatos propios de dos clientes puntuales (ver gestion/formatos.py) ----

    def _cliente_con_formato(self, nombre, nit, sede):
        """Un cliente de los que piden formato propio, con una orden en esa sede."""
        cli = self.cliente(nombre=nombre, identificacion=nit,
                           contab_correo_facturacion='facturacion@cliente.co')
        suya = Sede.objects.create(cliente=cli, nombre=sede, direccion='Cra 1 # 2-3')
        return cli, suya

    def test_mecanicos_asociados_lleva_su_propia_tabla_en_todas_sus_sedes(self):
        from .views import _html_factura, _lineas_con_detalle, _formato_de
        cli, sede = self._cliente_con_formato('MECANICOS ASOCIADOS SAS', '891102723', 'Planta 1')
        orden = self._orden('WNO623', cliente=cli, sede_cliente=sede,
                            succ_canecas=True, succ_canecas_cant='3')
        # Su formato NO lleva el desglose de D1: sigue con el precio global.
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={cli.pk}')
        self.assertFalse(respuesta.context['filas'][0]['detalle_d1'])
        self.assertContains(respuesta, f'name="precio_{orden.pk}"')
        self.assertNotContains(respuesta, f'name="peso_organicos_{orden.pk}"')
        self.client.post(reverse('gestion:crear_factura'), {
            'cliente': cli.pk, 'ordenes': [orden.pk], f'precio_{orden.pk}': '500.000',
            f'observaciones_{orden.pk}': 'SOL-4587', 'correo_facturacion': 'facturacion@cliente.co'})
        factura = Factura.objects.get()
        self.assertEqual(factura.total, Decimal('500000'), "el precio global sí cuenta aquí")
        lineas = _lineas_con_detalle(factura)
        self.assertEqual(_formato_de(factura, lineas), 'mecanicos')
        html = _html_factura(factura, lineas, factura.total)
        for columna in ('Cliente', 'Solicitud de servicio', 'Vehículo', 'Remisión SOLMED',
                        'Fecha', 'Descripción', 'Total'):
            self.assertIn(f'>{columna}</th>', html, columna)
        # La columna «Cliente» es siempre la empresa, nunca la sede.
        self.assertIn('<td>MECANICOS ASOCIADOS SAS</td>', html)
        self.assertNotIn('<td>Planta 1</td>', html)
        # Cliente · Solicitud (= observaciones) · Vehículo · Remisión (= nº de orden) ·
        # Fecha · Descripción (= dirección de la sede) · Total, en ese orden.
        import re
        fila = re.search(r'<tr class="orden">(.*?)</tr>', html, re.S).group(1)
        celdas_pdf = [re.sub(r'<[^>]+>', '', c).strip() for c in re.findall(r'<td[^>]*>(.*?)</td>', fila, re.S)]
        self.assertEqual(celdas_pdf[:4], ['MECANICOS ASOCIADOS SAS', 'SOL-4587', 'WNO623', str(orden.numero_orden)])
        self.assertEqual(celdas_pdf[5:], ['Cra 1 # 2-3', '$500.000'])
        self.assertNotIn('Observaciones:', html, "ya van en su columna, no en fila aparte")
        self.assertNotIn('Canecas (3)', html, "la descripción es la dirección, no los servicios")
        self.assertNotIn('>Peso</th>', html, "no lleva las columnas del formato normal")
        # El Excel también.
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(self.client.get(
            reverse('gestion:factura_excel', args=[factura.pk])).content)).active
        celdas = [c.value for f in hoja.iter_rows() for c in f]
        self.assertIn('Remisión SOLMED', celdas)
        self.assertIn('Solicitud de servicio', celdas)
        self.assertNotIn('Planta 1', celdas)
        fila_excel = next(list(f) for f in hoja.iter_rows(values_only=True) if 'SOL-4587' in f)
        self.assertEqual(fila_excel[:4], ['MECANICOS ASOCIADOS SAS', 'SOL-4587', 'WNO623', orden.numero_orden])
        self.assertEqual(fila_excel[5], 'Cra 1 # 2-3')

    def test_d1_lleva_su_tabla_solo_en_ibague_y_sibate(self):
        """
        La tabla de D1 cambia cómo se PRESENTA; el valor de cada orden es el
        precio que se escribe, nada se calcula (Santiago, oct-2026).
        """
        from io import BytesIO
        from openpyxl import load_workbook
        from .views import _html_factura, _lineas_con_detalle, _formato_de
        cli, ibague = self._cliente_con_formato('D1 SAS', '9002769621', 'D1 Ibagué')
        sibate = Sede.objects.create(cliente=cli, nombre='SIBATE', direccion='Cll 4')
        bogota = Sede.objects.create(cliente=cli, nombre='BOGOTA', direccion='Cra 5')
        una = self._orden('WNO623', cliente=cli, sede_cliente=ibague)
        otra = self._orden('OBC727', cliente=cli, sede_cliente=sibate)
        tercera = self._orden('VCP886', cliente=cli, sede_cliente=bogota)

        # El formulario trae los seis datos solo en las sedes que aplican, y el precio en todas.
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={cli.pk}')
        filas = {f['orden'].pk: f for f in respuesta.context['filas']}
        self.assertTrue(filas[una.pk]['detalle_d1'] and filas[otra.pk]['detalle_d1'])
        self.assertFalse(filas[tercera.pk]['detalle_d1'], "Bogotá va con el formato normal")
        self.assertContains(respuesta, f'name="peso_organicos_{una.pk}"')
        self.assertNotContains(respuesta, f'name="peso_organicos_{tercera.pk}"')
        for o in (una, otra, tercera):
            self.assertContains(respuesta, f'name="precio_{o.pk}"')

        datos = {'cliente': cli.pk, 'ordenes': [una.pk, otra.pk],
                 'correo_facturacion': 'facturacion@cliente.co'}
        for o in (una, otra):
            datos.update({f'peso_organicos_{o.pk}': '880', f'unitario_organicos_{o.pk}': '319',
                          f'peso_peligrosos_{o.pk}': '100', f'unitario_peligrosos_{o.pk}': '1.535',
                          f'flete_{o.pk}': '663.390', f'destruccion_{o.pk}': '639.288'})
        # Sin precio no se guarda, aunque estén los seis datos.
        respuesta = self.client.post(reverse('gestion:crear_factura'), datos)
        self.assertFalse(Factura.objects.exists())
        self.assertContains(respuesta, f"Escribe el precio de la orden #{una.pk}.")
        datos.update({f'precio_{una.pk}': '1.411.138', f'precio_{otra.pk}': '1.583.398'})
        self.client.post(reverse('gestion:crear_factura'), datos)
        factura = Factura.objects.get()
        linea = factura.lineas.get(orden=una)
        self.assertEqual((linea.peso_organicos, linea.unitario_organicos), (880, 319))
        self.assertEqual(linea.precio, Decimal('1411138'))
        self.assertEqual(factura.total, Decimal('2994536'), "la suma de los precios, sin cálculos")

        lineas = _lineas_con_detalle(factura)
        self.assertEqual(_formato_de(factura, lineas), 'd1')
        html = _html_factura(factura, lineas, factura.total)
        for columna in ('Sede', 'OS', 'Vehículo', 'Flete', 'Destrucción', 'Total general'):
            self.assertIn(f'>{columna}</th>', html, columna)
        self.assertIn('Orgánicos', html)
        self.assertIn('Peligrosos', html)
        self.assertIn('landscape', html, "13 columnas no caben en vertical")
        self.assertIn('$663.390', html, "los seis datos se muestran")
        self.assertIn('$1.411.138', html, "el total general de la orden es su precio")
        self.assertIn('$2.994.536', html)
        self.assertNotIn('$1.736.898', html, "lo que sumarían los seis datos no sale")
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, '<td class="precio">$1.411.138</td>')
        hoja = load_workbook(BytesIO(self.client.get(
            reverse('gestion:factura_excel', args=[factura.pk])).content)).active
        celdas = [c.value for f in hoja.iter_rows() for c in f]
        self.assertIn('Total general', celdas)
        self.assertIn(Decimal('1411138.00'), celdas)
        self.assertNotIn(Decimal('1736898.00'), celdas)

    def test_d1_armada_con_precio_y_sin_los_seis_datos_vale_su_precio(self):
        """El caso real de PL-0002, 0010, 0011 y 0012: salían en $0 en todo."""
        from .views import _html_factura, _lineas_con_detalle
        cli, ibague = self._cliente_con_formato('D1 SAS', '9002769621', 'IBAGUE')
        una = self._orden('WNO623', cliente=cli, sede_cliente=ibague)
        otra = self._orden('OBC727', cliente=cli, sede_cliente=ibague)
        factura = Factura.objects.create(cliente=cli)
        LineaFactura.objects.create(factura=factura, orden=una, precio=Decimal('2259678'))
        LineaFactura.objects.create(factura=factura, orden=otra, precio=Decimal('2100178'))
        self.assertEqual(factura.total, Decimal('4359856'))
        html = _html_factura(factura, _lineas_con_detalle(factura), factura.total)
        self.assertIn('Total general', html)
        self.assertIn('$2.259.678', html)
        self.assertIn('$4.359.856', html)
        lista = self.client.get(reverse('gestion:lista_facturas'))
        self.assertContains(lista, '$4.359.856')

    def test_si_d1_mezcla_una_sede_de_otra_sale_el_formato_de_siempre(self):
        """La válvula de seguridad que pidió Santiago: mejor el formato normal."""
        from .views import _html_factura, _lineas_con_detalle, _formato_de
        cli, ibague = self._cliente_con_formato('D1 SAS', '9002769621', 'D1 Ibagué')
        bogota = Sede.objects.create(cliente=cli, nombre='BOGOTA', direccion='Cra 5')
        una = self._orden('WNO623', cliente=cli, sede_cliente=ibague)
        otra = self._orden('OBC727', cliente=cli, sede_cliente=bogota)
        self.client.post(reverse('gestion:crear_factura'), {
            'cliente': cli.pk, 'ordenes': [una.pk, otra.pk],
            f'precio_{una.pk}': '300.000', f'precio_{otra.pk}': '500.000',
            f'peso_organicos_{una.pk}': '880', f'unitario_organicos_{una.pk}': '319',
            'correo_facturacion': 'facturacion@cliente.co'})
        factura = Factura.objects.get()
        lineas = _lineas_con_detalle(factura)
        self.assertEqual(_formato_de(factura, lineas), '', "mezcladas: el formato de siempre")
        self.assertEqual(factura.total, Decimal('800000'))
        html = _html_factura(factura, lineas, factura.total)
        self.assertIn('>Precio</th>', html)
        self.assertNotIn('Total general', html)
        self.assertNotIn('landscape', html)
        self.assertIn('$300.000', html)
        self.assertIn('$800.000', html)
        # La vista previa, igual.
        previa = self.client.post(reverse('gestion:previa_factura'), {
            'factura': factura.pk, 'ordenes': [una.pk, otra.pk],
            f'precio_{una.pk}': '300.000', f'precio_{otra.pk}': '500.000',
            f'flete_{una.pk}': '999.999'}, HTTP_X_REQUESTED_WITH='fetch').content.decode()
        self.assertIn('$800.000', previa)
        self.assertNotIn('999.999', previa)

    def test_d1_con_precio_en_cero_se_rescata_al_editar(self):
        """Las que se armaron del 24-sep al 05-oct sin precio, solo con los seis datos."""
        from io import StringIO
        from django.core.management import call_command
        cli, ibague = self._cliente_con_formato('D1 SAS', '9002769621', 'D1 Ibagué')
        una = self._orden('WNO623', cliente=cli, sede_cliente=ibague)
        factura = Factura.objects.create(cliente=cli)
        LineaFactura.objects.create(factura=factura, orden=una, precio=0,
                                    peso_organicos=880, unitario_organicos=319, flete=100000)
        self.assertEqual(factura.total, Decimal('0'), "nada se calcula")
        salida = StringIO()
        call_command('revisar_preliquidaciones_d1', stdout=salida)
        self.assertIn(factura.codigo, salida.getvalue())
        self.assertIn('$380.720', salida.getvalue())
        editar = self.client.get(reverse('gestion:editar_factura', args=[factura.pk]))
        fila = {f['orden'].pk: f for f in editar.context['filas']}[una.pk]
        self.assertEqual(fila['precio'], Decimal('380720'), "se sugiere lo que suman sus datos")
        self.client.post(reverse('gestion:editar_factura', args=[factura.pk]), {
            'cliente': cli.pk, 'ordenes': [una.pk], 'correo_facturacion': 'facturacion@cliente.co',
            f'precio_{una.pk}': '380.720', f'peso_organicos_{una.pk}': '880',
            f'unitario_organicos_{una.pk}': '319', f'flete_{una.pk}': '100.000'})
        self.assertEqual(Factura.objects.get().total, Decimal('380720'))
        salida = StringIO()
        call_command('revisar_preliquidaciones_d1', stdout=salida)
        self.assertIn('Ninguna', salida.getvalue())

    def test_un_pdf_aparte_de_una_orden_de_ibague_vale_su_concepto(self):
        """El aparte lleva solo su concepto: la tabla de D1 no le aplica."""
        from .views import _html_factura, _lineas_con_detalle
        cli, ibague = self._cliente_con_formato('D1 SAS', '9002769621', 'D1 Ibagué')
        una = self._orden('WNO623', cliente=cli, sede_cliente=ibague)
        self.client.post(reverse('gestion:crear_factura'), {
            'cliente': cli.pk, 'ordenes': [una.pk], 'correo_facturacion': 'facturacion@cliente.co',
            f'precio_{una.pk}': '1.411.138',
            f'concepto_desc_{una.pk}': ['Lavado de tanque'], f'concepto_precio_{una.pk}': ['150.000'],
            f'concepto_aparte_{una.pk}': ['1'], f'concepto_aparte_pk_{una.pk}': ['']})
        hijo = Factura.objects.get(principal__isnull=False)
        self.assertEqual(hijo.total, Decimal('150000'))
        html = _html_factura(hijo, _lineas_con_detalle(hijo), hijo.total)
        self.assertIn('Lavado de tanque', html)
        self.assertNotIn('Total general', html)
        self.assertEqual(Factura.objects.get(principal__isnull=True).total, Decimal('1411138'))

    def test_un_cliente_sin_formato_propio_no_cambia(self):
        from .views import _lineas_con_detalle, _formato_de
        self._crear(ordenes=[self.una])
        factura = Factura.objects.get()
        self.assertEqual(_formato_de(factura, _lineas_con_detalle(factura)), '')

    # ---- Conceptos adicionales: servicios de la orden que se cobran aparte del global ----

    def _con_conceptos(self, orden, *conceptos, **extra):
        """
        Un POST de crear con esos conceptos en la orden: (descripción, precio)
        o (descripción, precio, aparte) o (descripción, precio, aparte, pk del
        PDF aparte que ya existe). Con `url=` se manda a esa URL (editar).
        """
        extra.setdefault('ordenes', [orden])
        extra[f'concepto_desc_{orden.pk}'] = [c[0] for c in conceptos]
        extra[f'concepto_precio_{orden.pk}'] = [c[1] for c in conceptos]
        extra[f'concepto_aparte_{orden.pk}'] = ['1' if len(c) > 2 and c[2] else '0' for c in conceptos]
        extra[f'concepto_aparte_pk_{orden.pk}'] = [str(c[3]) if len(c) > 3 else '' for c in conceptos]
        url = extra.pop('url', None)
        if url:
            datos = {'cliente': self.cli.pk, 'correo_facturacion': 'facturacion@cliente.co'}
            for o in extra['ordenes']:
                datos[f'precio_{o.pk}'] = '500.000'
            datos.update(extra)
            datos['ordenes'] = [o.pk for o in extra['ordenes']]
            return self.client.post(url, datos)
        return self._crear(**extra)

    def test_los_conceptos_adicionales_van_bajo_su_orden_en_la_misma_preliquidacion(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from .views import _html_factura, _lineas_con_detalle
        self._con_conceptos(self.una, ('Transporte adicional de lodos', '150.000'), ('Hora extra', '80.000'))
        factura = Factura.objects.get()
        linea = factura.lineas.get()
        self.assertTrue(linea.lleva_global)
        self.assertEqual([(c.descripcion, c.precio) for c in linea.conceptos.all()],
                         [('Transporte adicional de lodos', Decimal('150000')), ('Hora extra', Decimal('80000'))])
        self.assertEqual(factura.total, Decimal('730000'), "global + conceptos")
        # Debajo de su orden en el PDF, el expediente y el Excel.
        html = _html_factura(factura, _lineas_con_detalle(factura), factura.total)
        self.assertIn('Concepto adicional:</span> Transporte adicional de lodos', html)
        self.assertIn('$150.000', html)
        self.assertIn('$730.000', html)
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, 'Concepto adicional:')
        self.assertContains(detalle, 'Hora extra')
        hoja = load_workbook(BytesIO(self.client.get(
            reverse('gestion:factura_excel', args=[factura.pk])).content)).active
        celdas = [c.value for f in hoja.iter_rows() for c in f]
        self.assertIn('Concepto adicional: Transporte adicional de lodos', celdas)
        self.assertIn(Decimal('150000.00'), celdas)
        self.assertIn(Decimal('730000.00'), celdas, "el total del Excel también los suma")
        # Vuelven al formulario para corregirlos, y la vista previa los pinta.
        editar = self.client.get(reverse('gestion:editar_factura', args=[factura.pk]))
        fila = {f['orden'].pk: f for f in editar.context['filas']}[self.una.pk]
        self.assertEqual([(c['descripcion'], c['precio'], c['aparte']) for c in fila['conceptos']],
                         [('Transporte adicional de lodos', Decimal('150000'), False),
                          ('Hora extra', Decimal('80000'), False)])
        self.assertContains(editar, 'Concepto adicional')
        # (Se dice qué factura se edita: si no, el global de esta orden ya está «en otra».)
        previa = self.client.post(reverse('gestion:previa_factura'), {
            'factura': factura.pk, 'ordenes': [self.una.pk], f'precio_{self.una.pk}': '500.000',
            f'concepto_desc_{self.una.pk}': ['Viaje extra'], f'concepto_precio_{self.una.pk}': ['20.000']},
            HTTP_X_REQUESTED_WITH='fetch').content.decode()
        self.assertIn('Viaje extra', previa)
        self.assertIn('$520.000', previa)

    def test_un_servicio_marcado_pdf_aparte_sale_en_su_propia_preliquidacion(self):
        """El global sigue en la suya; el servicio aparte nace como hija, con número propio."""
        from .views import _html_factura, _lineas_con_detalle
        respuesta = self._con_conceptos(self.una, ('Transporte adicional de lodos', '150.000', True),
                                        ('Hora extra', '80.000'))
        principal = Factura.objects.get(principal__isnull=True)
        aparte = Factura.objects.get(principal=principal)
        self.assertEqual((principal.codigo, aparte.codigo), ('PL-0001', 'PL-0002'))
        self.assertRedirects(respuesta, reverse('gestion:detalle_factura', args=[principal.pk]) + '#revisar')
        # La principal: su global y el concepto que NO va aparte.
        self.assertEqual(principal.total, Decimal('580000'))
        self.assertEqual([c.descripcion for c in principal.lineas.get().conceptos.all()], ['Hora extra'])
        # La hija: la misma orden sin global, solo con ese concepto, y todo lo demás copiado.
        linea = aparte.lineas.get()
        self.assertEqual((linea.orden, linea.lleva_global), (self.una, False))
        self.assertEqual([c.descripcion for c in linea.conceptos.all()], ['Transporte adicional de lodos'])
        self.assertEqual(aparte.total, Decimal('150000'))
        self.assertEqual((aparte.cliente, aparte.correo_facturacion, aparte.creada_por),
                         (self.cli, 'facturacion@cliente.co', self.admin))
        # Cada PDF trae lo suyo.
        html = _html_factura(principal, _lineas_con_detalle(principal), principal.total)
        self.assertIn('Hora extra', html)
        self.assertNotIn('Transporte adicional de lodos', html)
        html = _html_factura(aparte, _lineas_con_detalle(aparte), aparte.total)
        self.assertIn('Transporte adicional de lodos', html)
        self.assertIn('<td class="der mono">—</td>', html, "la orden va de referencia, sin global")
        self.assertIn('PL-0002', html)
        # El expediente del global la lista; el de la hija remite al global y no se borra sola.
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[principal.pk]))
        self.assertContains(detalle, 'PDFs aparte')
        self.assertContains(detalle, 'PL-0002')
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[aparte.pk]))
        self.assertContains(detalle, 'PDF aparte</b> de')
        self.assertContains(detalle, 'Editar desde PL-0001')
        self.assertNotContains(detalle, 'name="submit_eliminar"')
        self.assertContains(detalle, 'Se sube cuando la comercial la deje lista para facturar',
                            msg_prefix="tiene su propia electrónica")
        self.assertContains(detalle, 'acompaña a su global')
        respuesta = self.client.post(reverse('gestion:detalle_factura', args=[aparte.pk]),
                                     {'submit_eliminar': '1'}, follow=True)
        self.assertContains(respuesta, 'se quita desde su global')
        self.assertTrue(Factura.objects.filter(pk=aparte.pk).exists())
        # Editar la hija manda al formulario del global.
        self.assertRedirects(self.client.get(reverse('gestion:editar_factura', args=[aparte.pk])),
                             reverse('gestion:editar_factura', args=[principal.pk]))
        # La lista y la orden lo dicen.
        lista = self.client.get(reverse('gestion:lista_facturas'))
        self.assertContains(lista, 'aparte de PL-0001')
        orden = self.client.get(reverse('gestion:detalle_orden', args=[self.una.pk]))
        self.assertContains(orden, 'Facturada en PL-0001')
        self.assertContains(orden, 'Conceptos adicionales en PL-0002')
        # Su factura electrónica es la suya, no la del global (se sube cuando está lista).
        Factura.objects.filter(pk=aparte.pk).update(estado='LISTA')
        self.client.post(reverse('gestion:detalle_factura', args=[aparte.pk]),
                         {'submit_realizada': '1', 'numero_externo': '77',
                          'pdf_oficial': SimpleUploadedFile('fev.pdf', b'%PDF-1.4 fev', 'application/pdf')})
        aparte.refresh_from_db(); principal.refresh_from_db()
        self.assertEqual(aparte.numero_externo, 'SMS-77')
        self.assertIsNotNone(aparte.fe_realizada_en)
        self.assertIsNone(principal.fe_realizada_en)

    def test_editar_el_global_conserva_el_pdf_aparte_y_lo_quita_si_se_desmarca(self):
        self._con_conceptos(self.una, ('Transporte adicional', '150.000', True))
        principal = Factura.objects.get(principal__isnull=True)
        aparte = Factura.objects.get(principal=principal)
        editar = reverse('gestion:editar_factura', args=[principal.pk])
        # El formulario lo trae marcado, con su número y su pk.
        fila = {f['orden'].pk: f for f in self.client.get(editar).context['filas']}[self.una.pk]
        self.assertEqual(fila['conceptos'], [{'descripcion': 'Transporte adicional', 'precio': Decimal('150000'),
                                              'aparte': True, 'aparte_pk': aparte.pk, 'codigo': 'PL-0002'}])
        # Guardar de nuevo (precio corregido) conserva la hija y su número.
        self._con_conceptos(self.una, ('Transporte adicional', '160.000', True, aparte.pk), url=editar)
        aparte.refresh_from_db()
        self.assertEqual((aparte.total, Factura.objects.count()), (Decimal('160000'), 2))
        # Desmarcar «PDF aparte» la devuelve al global y borra la hija.
        self._con_conceptos(self.una, ('Transporte adicional', '160.000', False, aparte.pk), url=editar)
        self.assertFalse(Factura.objects.filter(pk=aparte.pk).exists())
        principal.refresh_from_db()
        self.assertEqual(principal.total, Decimal('660000'))
        # Marcarla otra vez crea una hija nueva (el número liberado se reutiliza,
        # como con cualquier preliquidación borrada).
        self._con_conceptos(self.una, ('Transporte adicional', '160.000', True), url=editar)
        nueva = Factura.objects.get(principal=principal)
        self.assertNotEqual(nueva.pk, aparte.pk)
        self.assertEqual(nueva.codigo, 'PL-0002')
        # Con la electrónica realizada, ya no se puede quitar ni desmarcar.
        Factura.objects.filter(pk=nueva.pk).update(estado='LISTA')
        self.client.post(reverse('gestion:detalle_factura', args=[nueva.pk]),
                         {'submit_realizada': '1', 'numero_externo': '9',
                          'pdf_oficial': SimpleUploadedFile('fev.pdf', b'%PDF-1.4 fev', 'application/pdf')})
        nueva.refresh_from_db()
        self.assertEqual(nueva.estado, 'FACTURADA')
        respuesta = self._con_conceptos(self.una, ('Transporte adicional', '160.000', False, nueva.pk), url=editar)
        self.assertContains(respuesta, 'ya tiene la factura electrónica realizada')
        self.assertTrue(Factura.objects.filter(pk=nueva.pk).exists())

    def test_dos_servicios_aparte_son_dos_pdfs_y_la_vista_previa_los_pinta(self):
        respuesta = self.client.post(reverse('gestion:previa_factura'), {
            'cliente': self.cli.pk, 'ordenes': [self.una.pk], f'precio_{self.una.pk}': '500.000',
            f'concepto_desc_{self.una.pk}': ['A', 'B'], f'concepto_precio_{self.una.pk}': ['10.000', '20.000'],
            f'concepto_aparte_{self.una.pk}': ['1', '1'], f'concepto_aparte_pk_{self.una.pk}': ['', ''],
            'aparte_orden': self.una.pk, 'aparte_idx': '1', 'aparte_n': '2'}, HTTP_X_REQUESTED_WITH='fetch')
        html = respuesta.content.decode()
        self.assertIn('PL-0003', html, "provisional: el global sería PL-0001 y este el segundo aparte")
        self.assertIn('Concepto adicional:</span> B', html)
        self.assertNotIn('Concepto adicional:</span> A', html)
        self._con_conceptos(self.una, ('A', '10.000', True), ('B', '20.000', True))
        self.assertEqual(list(Factura.objects.order_by('numero').values_list('numero', 'principal__numero')),
                         [(1, None), (2, 1), (3, 1)])
        # Borrar el global se lleva sus PDFs aparte.
        self.client.post(reverse('gestion:detalle_factura', args=[Factura.objects.get(numero=1).pk]),
                         {'submit_eliminar': '1'})
        self.assertFalse(Factura.objects.exists())

    # ---- Trazabilidad entre las partes de la empresa ----

    def test_la_trazabilidad_dice_quien_registro_y_quien_hizo_la_electronica(self):
        self._crear(ordenes=[self.una])
        factura = Factura.objects.get()
        url = reverse('gestion:detalle_factura', args=[factura.pk])
        detalle = self.client.get(url)
        cuando = timezone.localtime(factura.creada_en).strftime('%d/%m/%Y %H:%M')
        self.assertContains(detalle, f'registrada por Admin el {cuando}')
        self.assertContains(detalle, 'Trazabilidad')
        # Nov-2026: la FEV se sube cuando la preliquidación está lista para facturar.
        self.assertNotContains(detalle, 'name="submit_realizada"')
        self.assertContains(detalle, 'Se sube cuando la comercial la deje lista para facturar')
        respuesta = self.client.post(url, {'submit_realizada': '1', 'numero_externo': '1'}, follow=True)
        self.assertContains(respuesta, 'todavía no está lista para facturar')
        Factura.objects.filter(pk=factura.pk).update(estado='LISTA')
        detalle = self.client.get(url)
        self.assertContains(detalle, 'Facturada: subir FEV y XML', msg_prefix="el botón, aún sin marcar")
        self.assertContains(detalle, 'name="submit_realizada"')
        self.assertContains(detalle, 'SMS-</span>', msg_prefix="el número de la electrónica lleva su SMS")

        # Marcarla exige el número y la FEV.
        respuesta = self.client.post(url, {'submit_realizada': '1', 'numero_externo': ''}, follow=True)
        self.assertContains(respuesta, 'número SMS')
        respuesta = self.client.post(url, {'submit_realizada': '1', 'numero_externo': '1245'}, follow=True)
        self.assertContains(respuesta, 'Sube la FEV')
        factura.refresh_from_db()
        self.assertIsNone(factura.fe_realizada_en)

        # «Solo guardar» no la marca.
        self.client.post(url, {'submit_electronica': '1', 'numero_externo': '1245'})
        factura.refresh_from_db()
        self.assertEqual(factura.numero_externo, 'SMS-1245')
        self.assertIsNone(factura.fe_realizada_en)

        # Marcarla deja usuario, fecha y hora; el SMS escrito no se dobla. Y termina el proceso.
        self.entrar(self.persona('contadora', 'Administradores', 'Rosa', 'Díaz'))
        antes = timezone.now()
        self.client.post(url, {'submit_realizada': '1', 'numero_externo': 'SMS-1245',
                               'pdf_oficial': SimpleUploadedFile('fev.pdf', b'%PDF-1.4 fev', 'application/pdf')})
        factura.refresh_from_db()
        self.assertEqual(factura.numero_externo, 'SMS-1245')
        self.assertEqual(factura.fe_realizada_por.username, 'contadora')
        self.assertGreaterEqual(factura.fe_realizada_en, antes)
        self.assertEqual(factura.estado, 'FACTURADA')
        detalle = self.client.get(url)
        self.assertContains(detalle, 'Facturada</b> por Rosa Díaz el '
                            + timezone.localtime(factura.fe_realizada_en).strftime('%d/%m/%Y %H:%M'))
        self.assertNotContains(detalle, 'name="submit_realizada"', msg_prefix="ya marcada: solo guardar cambios")
        self.assertContains(detalle, 'Guardar cambios')
        # Volver a guardar no cambia quién la marcó.
        self.entrar(self.admin)
        self.client.post(url, {'submit_electronica': '1', 'numero_externo': '1246'})
        factura.refresh_from_db()
        self.assertEqual((factura.numero_externo, factura.fe_realizada_por.username), ('SMS-1246', 'contadora'))
        # La lista dice cuáles ya tienen la electrónica hecha y cuáles no.
        self._crear(ordenes=[self.otra])
        lista = self.client.get(reverse('gestion:lista_facturas'))
        self.assertContains(lista, '<i class="bi bi-check-circle-fill"></i><span class="num">SMS-1246</span>',
                            msg_prefix="el chulito y el SMS en verde, sin la palabra Pendiente")
        self.assertContains(lista, 'Pendiente')
        self.assertEqual((lista.context['n_electronica'], lista.context['n_sin_electronica']), (1, 1))
        self.assertContains(lista, 'Realizada por Rosa Díaz el')

    def test_el_excel_trae_la_factura_con_el_formato_del_pdf(self):
        """El Excel es la misma factura: logo, cabecera, secciones y las órdenes."""
        from io import BytesIO
        from openpyxl import load_workbook
        self._crear(**{f'precio_{self.una.pk}': '1.250.000',
                       f'precio_{self.otra.pk}': '500.000',
                       f'observaciones_{self.una.pk}': 'Hora extra de espera'})
        factura = Factura.objects.get()
        factura.numero_externo = 'FE-77'
        factura.save()

        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, reverse('gestion:factura_excel', args=[factura.pk]),
                            msg_prefix="el botón «Descargar Excel» vive en el expediente")

        respuesta = self.client.get(reverse('gestion:factura_excel', args=[factura.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('spreadsheetml', respuesta['Content-Type'])
        self.assertEqual(respuesta['Content-Disposition'],
                         'attachment; filename="factura_PL-0001.xlsx"')

        hoja = load_workbook(BytesIO(respuesta.content)).active
        self.assertEqual(hoja.title, 'PL-0001')
        self.assertEqual(len(hoja._images), 1, "el logo de SOLMED va en la hoja")
        texto = '\n'.join(str(c.value) for fila in hoja.iter_rows() for c in fila
                           if c.value is not None)
        for esperado in ('PL-0001', 'SOLUCIONES MEDIOAMBIENTALES S.A.S.', 'CLIENTE',
                         self.cli.nombre, 'ÓRDENES DE SERVICIO FACTURADAS', 'Sede Norte',
                         'Cll 170 # 8-20', 'WGY347', '12 m³', 'FE-77', 'Total 2 órdenes',
                         'Observaciones: Hora extra de espera', 'No es una factura de venta'):
            self.assertIn(esperado, texto, f"falta «{esperado}» en el Excel")
        self.assertNotIn('Transporte de residuos', texto, "la descripción es de la oficina")
        self.assertNotIn('DESCRIPCIÓN', texto)

        # Los valores van como NÚMERO (y la fecha como fecha) para poder sumarlos.
        celdas = {c.value for fila in hoja.iter_rows() for c in fila}
        self.assertIn(Decimal('1250000.00'), celdas, "el precio de la orden, numérico")
        self.assertIn(Decimal('1750000.00'), celdas, "el total, numérico")
        precio = next(c for fila in hoja.iter_rows() for c in fila
                      if c.value == Decimal('1250000.00'))
        self.assertEqual(precio.number_format, '"$"#,##0')
        self.assertIn(factura.fecha_emision, {getattr(v, 'date', lambda: v)() for v in celdas})

    def test_el_formulario_ofrece_las_ordenes_facturables_con_su_peso_y_sus_avisos(self):
        facturada = self._orden('WNO623')
        Factura.objects.create(cliente=self.cli).lineas.create(orden=facturada, precio=1)
        cancelada = self._orden('OBC727')
        cancelada.estado_orden = 'CANCELADA'; cancelada.save()
        ajena = self._orden('VCP886', cliente=self.cliente(nombre='Otro', identificacion='1'))
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        filas = {f['orden'].pk: f for f in respuesta.context['filas']}
        self.assertEqual(set(filas), {self.una.pk, self.otra.pk}, "ni facturadas, ni canceladas, ni de otro cliente")
        self.assertEqual(filas[self.una.pk]['peso'], '12 m³')
        self.assertTrue(filas[self.otra.pk]['sin_peso'])
        self.assertTrue(filas[self.una.pk]['sin_acta'])
        self.assertEqual(respuesta.context['datos']['correo_facturacion'], 'facturacion@cliente.co',
                         "el correo viene de la ficha del cliente")
        self.assertContains(respuesta, 'Sin conciliar')
        # Dónde se prestó y qué servicios se instruyeron, por cada orden.
        self.assertEqual((filas[self.una.pk]['sede'], filas[self.una.pk]['direccion']),
                         ('Sede Norte', 'Cll 170 # 8-20'))
        self.assertEqual(filas[self.una.pk]['servicios'], ['Canecas (3)', 'Sondeo red aguas negras (20 m)'])
        self.assertEqual(filas[self.otra.pk]['sede'], '')
        self.assertContains(respuesta, 'Sede Norte')
        self.assertContains(respuesta, 'Canecas (3) · Sondeo red aguas negras (20 m)')
        self.assertNotContains(respuesta, 'Qué se hizo')
        self.assertNotContains(respuesta, f'#{ajena.numero_orden}')
        self.assertContains(respuesta, 'placeholder="$500.000"')
        self.assertContains(respuesta, 'function formatear', msg_prefix="separadores de miles al escribir")

    def test_crear_guarda_las_lineas_con_precio_en_formato_colombiano(self):
        respuesta = self._crear(**{f'precio_{self.una.pk}': '1.250.000', f'precio_{self.otra.pk}': '$ 500.000,50'})
        factura = Factura.objects.get()
        self.assertRedirects(respuesta, reverse('gestion:detalle_factura', args=[factura.pk]) + '#revisar')
        self.assertEqual(factura.codigo, 'PL-0001')
        self.assertEqual(factura.creada_por, self.admin)
        self.assertEqual({l.orden_id: l.precio for l in factura.lineas.all()},
                         {self.una.pk: Decimal('1250000'), self.otra.pk: Decimal('500000.50')})
        self.assertEqual(factura.total, Decimal('1750000.50'))
        self.assertEqual(factura.lineas.get(orden=self.una).peso, '12 m³')
        self.assertEqual(factura.lineas.get(orden=self.otra).peso, '')
        self.assertTrue(factura.copiar_factura and factura.copiar_xml and not factura.copiar_actas)
        segunda = Factura.objects.create(cliente=self.cli)
        self.assertEqual(segunda.codigo, 'PL-0002', "consecutivo propio")

    def test_la_vista_previa_en_vivo_pinta_el_pdf_con_lo_que_va_marcado(self):
        url = reverse('gestion:previa_factura')
        # El formulario la pide y la muestra en un marco; nada se guarda.
        formulario = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        self.assertContains(formulario, f'data-previa="{url}"')
        self.assertContains(formulario, 'id="ff-previa"')
        # «Ampliar» abre un popup con la factura completa (por data-bs-toggle, sin el objeto bootstrap).
        self.assertContains(formulario, 'data-bs-target="#ff-modal"')
        self.assertContains(formulario, 'id="ff-modal-previa"')
        self.assertNotContains(formulario, 'new bootstrap.')
        respuesta = self.client.post(url, {
            'cliente': self.cli.pk, 'ordenes': [self.una.pk],
            f'precio_{self.una.pk}': '1.250.000', 'descripcion': 'Borrador en vivo',
            'corte_facturacion': 'Corte 9'}, HTTP_X_REQUESTED_WITH='fetch')
        self.assertEqual(respuesta.status_code, 200)
        html = respuesta.content.decode()
        self.assertIn('PL-0001', html)
        self.assertIn('número provisional', html)
        self.assertIn(self.cli.nombre, html)
        self.assertIn(str(self.una.numero_orden), html)
        self.assertIn('Sede Norte', html)
        self.assertNotIn('Canecas (3)', html, "el PDF ya no lista los servicios")
        self.assertIn('1.250.000', html)
        self.assertNotIn('Borrador en vivo', html, "la descripción es de la oficina: no va al PDF")
        self.assertNotIn('Corte 9', html, "el corte de facturación es interno: no va al PDF")
        self.assertNotIn(str(self.otra.numero_orden), html, "solo lo marcado")
        self.assertFalse(Factura.objects.exists(), "la vista previa no guarda nada")

    def test_la_vista_previa_sin_cliente_o_sin_ordenes_lo_dice(self):
        url = reverse('gestion:previa_factura')
        self.assertContains(self.client.post(url, {}), 'Elige el cliente')
        self.assertContains(self.client.post(url, {'cliente': self.cli.pk}), 'Marca las órdenes')
        # La comercial también la pide (nov-2026); otro rol, no.
        self.entrar(self.asesor)
        self.assertContains(self.client.post(url, {'cliente': self.cli.pk}), 'Marca las órdenes')
        self.entrar(self.conductor)
        self.assertEqual(self.client.post(url, {'cliente': self.cli.pk}).status_code, 403)

    def test_cada_orden_lleva_sus_observaciones_adicionales(self):
        self._crear(**{f'observaciones_{self.una.pk}': 'Se atendió en horario nocturno',
                       f'observaciones_{self.otra.pk}': '  '})
        factura = Factura.objects.get()
        self.assertEqual(factura.lineas.get(orden=self.una).observaciones,
                         'Se atendió en horario nocturno')
        self.assertEqual(factura.lineas.get(orden=self.otra).observaciones, '',
                         "en blanco se guarda vacío, no espacios")
        # Se ven en la factura y en su PDF.
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, 'Se atendió en horario nocturno')
        self.assertTrue(self.client.get(
            reverse('gestion:factura_pdf', args=[factura.pk])).content.startswith(b'%PDF'))
        # Y vuelven al formulario al editar, para corregirlas.
        editar = self.client.get(reverse('gestion:editar_factura', args=[factura.pk]))
        self.assertContains(editar, f'name="observaciones_{self.una.pk}"')
        self.assertContains(editar, 'value="Se atendió en horario nocturno"')

    def test_la_factura_ya_no_pide_observaciones_internas(self):
        """Nov-2026 (pedido de Santiago): se quitó el campo. Las notas viejas se conservan en la base."""
        self._crear(descripcion='Transporte de residuos')
        factura = Factura.objects.get()
        factura.observaciones_internas = 'nota vieja'
        factura.save(update_fields=['observaciones_internas'])
        self.assertNotContains(self.client.get(reverse('gestion:crear_factura')), 'observaciones_internas')
        self.assertNotContains(self.client.get(reverse('gestion:editar_factura', args=[factura.pk])),
                               'Observaciones internas')
        self.assertNotContains(self.client.get(reverse('gestion:detalle_factura', args=[factura.pk])),
                               'nota vieja')

    def test_la_vista_previa_muestra_las_observaciones_de_cada_orden(self):
        html = self.client.post(reverse('gestion:previa_factura'), {
            'cliente': self.cli.pk, 'ordenes': [self.una.pk],
            f'precio_{self.una.pk}': '500.000',
            f'observaciones_{self.una.pk}': 'Requiere segundo viaje'},
            HTTP_X_REQUESTED_WITH='fetch').content.decode()
        self.assertIn('Observaciones:', html)
        self.assertIn('Requiere segundo viaje', html)

    def test_sin_ordenes_o_sin_precio_no_se_guarda(self):
        respuesta = self._crear(ordenes=[])
        self.assertContains(respuesta, 'Marca al menos una orden')
        respuesta = self._crear(ordenes=[self.una], **{f'precio_{self.una.pk}': ''})
        self.assertContains(respuesta, f'Escribe el precio de la orden #{self.una.numero_orden}')
        self.assertFalse(Factura.objects.exists())

    def test_una_orden_ya_facturada_se_vuelve_a_facturar_como_cobro_adicional(self):
        """
        Nov-2026: caso puntual. La orden ya facturada no sale entre las por
        facturar; está en la pestaña «Ya facturadas» y, marcada allí, entra a
        otra preliquidación como cobro adicional. La primera no cambia.
        """
        self._crear(ordenes=[self.una])
        formulario = reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}'
        respuesta = self.client.get(formulario)
        self.assertEqual([f['orden'].pk for f in respuesta.context['filas']], [self.otra.pk])
        self.assertEqual([f['orden'].pk for f in respuesta.context['filas_ya']], [self.una.pk])
        self.assertEqual(respuesta.context['filas_ya'][0]['facturada_en'], ['PL-0001'])
        self.assertContains(respuesta, f'name="ordenes_adicional" value="{self.una.pk}"')
        self.assertContains(respuesta, 'Ya facturada en PL-0001')
        # Marcada en su pestaña: nace la segunda, con su propio precio.
        self._crear(ordenes=[], ordenes_adicional=[self.una.pk], **{f'precio_{self.una.pk}': '80.000'})
        self.assertEqual(Factura.objects.count(), 2)
        primera, segunda = Factura.objects.order_by('numero')
        self.assertFalse(primera.lineas.get().cobro_adicional)
        self.assertEqual(primera.lineas.get().precio, 500000)
        adicional = segunda.lineas.get()
        self.assertTrue(adicional.cobro_adicional)
        self.assertTrue(adicional.lleva_global)
        self.assertEqual(adicional.precio, 80000)
        # Sigue sin contarse entre las por preliquidar, y las dos se ven en la orden.
        por_preliquidar = self.client.get(reverse('gestion:ordenes_por_preliquidar'))
        self.assertEqual({f['orden'].pk for f in por_preliquidar.context['filas']}, {self.otra.pk})
        orden = self.client.get(reverse('gestion:detalle_orden', args=[self.una.pk]))
        self.assertContains(orden, 'Facturada en PL-0001')
        self.assertContains(orden, 'Cobro adicional en PL-0002')
        self.assertContains(self.client.get(reverse('gestion:detalle_factura', args=[segunda.pk])),
                            'cobro adicional')
        # Al editar cada una, la orden sigue en su sitio: en la primera es la
        # de siempre; en la segunda, marcada en «Ya facturadas».
        editar = self.client.get(reverse('gestion:editar_factura', args=[primera.pk]))
        self.assertIn(self.una.pk, [f['orden'].pk for f in editar.context['filas']])
        editar = self.client.get(reverse('gestion:editar_factura', args=[segunda.pk]))
        self.assertEqual([f['orden'].pk for f in editar.context['filas_ya']], [self.una.pk])
        self.assertTrue(editar.context['filas_ya'][0]['en_esta'])
        # Y admite otro cobro adicional más.
        self._crear(ordenes=[], ordenes_adicional=[self.una.pk], **{f'precio_{self.una.pk}': '10.000'})
        self.assertEqual(Factura.objects.count(), 3)
        # Eliminar la segunda no toca la primera.
        self.client.post(reverse('gestion:detalle_factura', args=[segunda.pk]), {'submit_eliminar': '1'})
        self.assertEqual(LineaFactura.objects.filter(orden=self.una, cobro_adicional=False).count(), 1)

    def test_una_orden_va_en_una_sola_factura(self):
        self._crear(ordenes=[self.una])
        respuesta = self._crear(ordenes=[self.una])
        self.assertContains(respuesta, 'ya está facturada')
        self.assertEqual(Factura.objects.count(), 1)
        self.assertContains(self.client.get(reverse('gestion:detalle_orden', args=[self.una.pk])),
                            'Facturada en PL-0001')

    def test_editar_cambia_lineas_y_precios(self):
        self._crear()
        factura = Factura.objects.get()
        url = reverse('gestion:editar_factura', args=[factura.pk])
        self.assertContains(self.client.get(url), 'value="500000"')
        self.client.post(url, {'cliente': self.cli.pk, 'ordenes': [self.una.pk],
                               f'precio_{self.una.pk}': '900.000', 'descripcion': 'Cambiada',
                               'correo_facturacion': 'otro@cliente.co'})
        factura.refresh_from_db()
        self.assertEqual([l.orden_id for l in factura.lineas.all()], [self.una.pk])
        self.assertEqual(factura.total, Decimal('900000'))
        self.assertEqual((factura.descripcion, factura.correo_facturacion), ('Cambiada', 'otro@cliente.co'))
        self.assertFalse(LineaFactura.objects.filter(orden=self.otra).exists(), "la quitada vuelve a ser facturable")

    def test_guardar_sin_los_botones_de_envio_no_manda_nada(self):
        mail.outbox.clear()
        self._crear()
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Factura.objects.get().estado, 'PRELIQUIDACION')

    def test_el_numero_y_la_fecha_de_la_factura_se_pueden_corregir(self):
        self._crear()
        factura = Factura.objects.get()
        self.assertEqual(factura.codigo, 'PL-0001')
        self.assertEqual(factura.fecha_emision, timezone.localdate())

        url = reverse('gestion:editar_factura', args=[factura.pk])
        # El formulario los trae puestos.
        formulario = self.client.get(url)
        self.assertContains(formulario, 'name="numero"')
        self.assertContains(formulario, 'value="1"')
        self.assertContains(formulario, f'value="{timezone.localdate():%Y-%m-%d}"')

        emision = timezone.localdate() - datetime.timedelta(days=20)
        self.client.post(url, {'cliente': self.cli.pk, 'ordenes': [self.una.pk],
                               f'precio_{self.una.pk}': '500.000', 'numero': '150',
                               'fecha_emision': emision.isoformat(),
                               'correo_facturacion': 'facturacion@cliente.co'})
        factura.refresh_from_db()
        self.assertEqual((factura.numero, factura.codigo), (150, 'PL-0150'))
        self.assertEqual(factura.fecha_emision, emision)
        # La fecha nueva manda en el PDF y en los listados; creada_en no se toca.
        from .views import _html_factura, _lineas_con_detalle
        self.assertIn(f'{emision:%d-%m-%Y}', _html_factura(factura, _lineas_con_detalle(factura), factura.total))
        self.assertContains(self.client.get(reverse('gestion:lista_facturas')), f'{emision:%d/%m/%Y}')
        # localtime: `creada_en` se guarda en UTC y comparar su .date() con la
        # fecha local hacía fallar la prueba sola después de las 7 p.m.
        self.assertEqual(timezone.localtime(factura.creada_en).date(), timezone.localdate(),
                         "queda el registro de cuándo se creó")

    def test_no_se_puede_repetir_el_numero_de_otra_factura(self):
        self._crear(ordenes=[self.una])
        primera = Factura.objects.get()
        self._crear(ordenes=[self.otra])
        segunda = Factura.objects.exclude(pk=primera.pk).get()
        self.assertEqual((primera.numero, segunda.numero), (1, 2))

        respuesta = self.client.post(reverse('gestion:editar_factura', args=[segunda.pk]), {
            'cliente': self.cli.pk, 'ordenes': [self.otra.pk],
            f'precio_{self.otra.pk}': '500.000', 'numero': '1',
            'correo_facturacion': 'facturacion@cliente.co'})
        self.assertContains(respuesta, 'PL-0001 ya lo tiene otra factura')
        segunda.refresh_from_db()
        self.assertEqual(segunda.numero, 2)
        # Dejarle SU mismo número no se toma como repetido.
        self.client.post(reverse('gestion:editar_factura', args=[segunda.pk]), {
            'cliente': self.cli.pk, 'ordenes': [self.otra.pk],
            f'precio_{self.otra.pk}': '600.000', 'numero': '2',
            'correo_facturacion': 'facturacion@cliente.co'})
        segunda.refresh_from_db()
        self.assertEqual((segunda.numero, segunda.total), (2, Decimal('600000')))

    def test_un_numero_invalido_no_rompe_nada(self):
        self._crear()
        factura = Factura.objects.get()
        respuesta = self.client.post(reverse('gestion:editar_factura', args=[factura.pk]), {
            'cliente': self.cli.pk, 'ordenes': [self.una.pk],
            f'precio_{self.una.pk}': '500.000', 'numero': 'abc',
            'correo_facturacion': 'facturacion@cliente.co'})
        self.assertContains(respuesta, 'entero positivo')
        factura.refresh_from_db()
        self.assertEqual(factura.numero, 1)

    def test_al_crear_se_propone_el_siguiente_numero_y_la_fecha_de_hoy(self):
        self._crear()
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        self.assertEqual(respuesta.context['datos']['numero'], 2)
        self.assertEqual(respuesta.context['datos']['fecha_emision'], timezone.localdate())

    def test_la_vista_previa_usa_el_numero_y_la_fecha_que_se_estan_escribiendo(self):
        emision = timezone.localdate() - datetime.timedelta(days=5)
        html = self.client.post(reverse('gestion:previa_factura'), {
            'cliente': self.cli.pk, 'ordenes': [self.una.pk],
            f'precio_{self.una.pk}': '500.000', 'numero': '77',
            'fecha_emision': emision.isoformat()}, HTTP_X_REQUESTED_WITH='fetch').content.decode()
        self.assertIn('PL-0077', html)
        self.assertIn(f'{emision:%d-%m-%Y}', html)

    def test_cada_orden_dice_si_trae_tiquete_y_acta_para_el_popup(self):
        self.una.bascula_adjunto.save('tiquete.pdf', SimpleUploadedFile('t.pdf', b'%PDF'), save=True)
        recorrido = self.una.recorridos.get()
        Manifiesto.objects.create(recorrido=recorrido, estado_firma='FIRMADO')
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        contenido = respuesta.content.decode()
        self.assertContains(respuesta, 'elegir cuáles')
        # Las actas se VEN desde el popup antes de mandarlas: cada orden trae el enlace.
        self.assertContains(respuesta, 'id="fe-abrir-actas"')
        self.assertContains(respuesta, 'ver cuáles')
        acta_url = reverse('gestion:acta_pdf', args=[recorrido.pk]) + '?ver=1'
        self.assertIn(f'data-acta="1"\n                                data-acta-url="{acta_url}"', contenido)
        self.assertIn('data-acta="0"\n                                data-acta-url=""', contenido,
                      "la otra no tiene acta firmada")
        vista = self.client.get(acta_url)
        self.assertEqual(vista.status_code, 200)
        self.assertTrue(vista['Content-Disposition'].startswith('inline'), "?ver=1 la muestra, no la descarga")
        self.assertTrue(self.client.get(reverse('gestion:acta_pdf', args=[recorrido.pk]))
                        ['Content-Disposition'].startswith('attachment'))
        # Cada orden dice si trae tiquete: con eso el popup se arma sin ir al servidor.
        filas = {f['orden'].pk: f for f in respuesta.context['filas']}
        self.assertTrue(filas[self.una.pk]['bascula'])
        self.assertIsNone(filas[self.otra.pk]['bascula'])
        self.assertIn('data-bascula="1"', contenido)
        self.assertIn('data-bascula="0"', contenido)
        self.assertNotIn('new bootstrap.', contenido)

    def test_el_detalle_y_el_pdf(self):
        self._crear()
        factura = Factura.objects.get()
        respuesta = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(respuesta, 'PL-0001')
        self.assertContains(respuesta, '1.000.000')
        self.assertContains(respuesta, '12 m³')
        self.assertContains(respuesta, 'Sede Norte')
        self.assertContains(respuesta, 'Canecas (3) · Sondeo red aguas negras (20 m)')
        # Nov-2026: la FEV se sube al final; desde aquí se le envía al cliente su enlace.
        self.assertContains(respuesta, 'Se sube cuando la comercial la deje lista para facturar')
        self.assertContains(respuesta, 'name="submit_enviar_cliente"')
        self.assertContains(respuesta, f'Preliquidación {factura.codigo}</b> en PDF')
        self.assertNotContains(respuesta, 'Copiar al cliente')
        pdf = self.client.get(reverse('gestion:factura_pdf', args=[factura.pk]))
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        self.assertIn('attachment', pdf['Content-Disposition'])
        # La vista previa se ve en la página antes de enviar; el botón nace apagado.
        previa = self.client.get(reverse('gestion:factura_pdf', args=[factura.pk]) + '?ver=1')
        self.assertIn('inline', previa['Content-Disposition'])
        # Va dentro de un <iframe> de la propia página: con el DENY que Django
        # pone por defecto el navegador no la pinta y el marco sale en error.
        self.assertEqual(previa['X-Frame-Options'], 'SAMEORIGIN')
        self.assertEqual(pdf['X-Frame-Options'], 'DENY', "la descarga no se enmarca")
        self.assertContains(respuesta, 'Vista previa de la factura')
        self.assertContains(respuesta, '?ver=1')

    def test_el_pdf_no_se_desborda_de_la_pagina_y_no_lista_los_servicios(self):
        """
        El precio salía CORTADO («$850.00»): los anchos de las columnas suman
        100% y el padding de cada celda se sumaba encima, así que la tabla se
        pasaba del margen y la última columna caía fuera de la hoja.
        """
        from weasyprint import HTML
        from .views import _html_factura, _lineas_con_detalle
        self._crear(ordenes=[self.una], **{f'precio_{self.una.pk}': '1.250.000',
                                           f'observaciones_{self.una.pk}': 'Nota de la orden'})
        factura = Factura.objects.get()
        html = _html_factura(factura, _lineas_con_detalle(factura), factura.total)

        # El PDF ya no lista los servicios (decisión del usuario, sep-2026),
        # pero sí las observaciones de cada orden.
        self.assertNotIn('Servicios:', html)
        self.assertNotIn('Canecas', html)
        self.assertIn('Nota de la orden', html)
        self.assertIn('$1.250.000', html)

        pagina = HTML(string=html).render().pages[0]
        caja = getattr(pagina, '_page_box', None)
        if caja is None:      # API interna: si cambia, no se rompe la batería
            self.skipTest('esta versión de WeasyPrint no expone las cajas de la página')

        def borde_derecho(c):
            try:
                propio = c.position_x + c.margin_width()
            except Exception:
                propio = 0
            return max([propio] + [borde_derecho(h) for h in (getattr(c, 'children', None) or [])])

        self.assertLessEqual(round(borde_derecho(caja), 1), round(pagina.width, 1),
                             "algo se sale de la hoja: la última columna saldría cortada")

    def test_registrar_la_factura_electronica_y_adjuntar_otros(self):
        self._crear()
        factura = Factura.objects.get()
        url = reverse('gestion:detalle_factura', args=[factura.pk])
        self.client.post(url, {'submit_electronica': '1', 'numero_externo': '1245',
                               'xml': SimpleUploadedFile('f.xml', b'<Invoice/>', 'application/xml'),
                               'pdf_oficial': SimpleUploadedFile('f.pdf', b'%PDF-1.4 x', 'application/pdf')})
        factura.refresh_from_db()
        self.assertEqual(factura.numero_externo, 'SMS-1245')
        self.assertTrue(factura.xml and factura.pdf_oficial)
        self.client.post(url, {'submit_adjunto': '1', 'nombre': 'Remisión 45',
                               'archivo': SimpleUploadedFile('rem.pdf', b'%PDF-1.4 r', 'application/pdf')})
        adjunto = factura.adjuntos.get()
        self.assertEqual(adjunto.nombre, 'Remisión 45')
        self.assertContains(self.client.get(url), 'Remisión 45')
        self.client.post(url, {'submit_quitar_adjunto': '1', 'adjunto': adjunto.pk})
        self.assertFalse(factura.adjuntos.exists())

    def test_eliminar_libera_las_ordenes(self):
        self._crear()
        factura = Factura.objects.get()
        self.client.post(reverse('gestion:detalle_factura', args=[factura.pk]), {'submit_eliminar': '1'})
        self.assertFalse(Factura.objects.exists())
        self.assertFalse(LineaFactura.objects.exists())
        respuesta = self.client.get(reverse('gestion:crear_factura') + f'?cliente={self.cli.pk}')
        self.assertEqual({f['orden'].pk for f in respuesta.context['filas']}, {self.una.pk, self.otra.pk})

    def test_la_lista_busca_por_numero_cliente_o_electronica(self):
        self._crear()
        factura = Factura.objects.get()
        factura.numero_externo = 'FE-77'; factura.save()
        url = reverse('gestion:lista_facturas')
        # Ya no se busca por orden de compra: ese campo se quitó (sep-2026).
        for q in ('PL-0001', '1', 'Transportes', 'FE-77'):
            with self.subTest(q=q):
                self.assertEqual([f.pk for f in self.client.get(url + f'?q={q}').context['facturas']], [factura.pk])
        self.assertEqual(list(self.client.get(url + '?q=nada').context['facturas']), [])


# ============================================================
#  PAGOS
# ============================================================
class PagosTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.orden = OrdenServicio.objects.create(
            cliente=self.cliente(), asesor=self.asesor, direccion_servicio='x',
            descripcion='y', valor_servicio=Decimal('1000.00'))

    def test_un_pago_de_cero_o_negativo_no_se_registra(self):
        for monto in ('0', '-50'):
            with self.subTest(monto=monto):
                form = PagoForm({'fecha_pago': timezone.now().strftime('%Y-%m-%d %H:%M'),
                                 'monto': monto, 'metodo_pago': 'EFECTIVO', 'notas': ''})
                self.assertFalse(form.is_valid())
                self.assertIn('monto', form.errors)

    def test_un_abono_deja_la_orden_abonada_y_el_total_la_marca_pagada(self):
        Pago.objects.create(orden=self.orden, monto=Decimal('400.00'))
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_pago, 'ABONADO')

        Pago.objects.create(orden=self.orden, monto=Decimal('600.00'))
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_pago, 'PAGADO')

    def test_borrar_el_pago_devuelve_la_orden_a_pendiente(self):
        pago = Pago.objects.create(orden=self.orden, monto=Decimal('400.00'))
        pago.delete()
        self.orden.refresh_from_db()
        self.assertEqual(self.orden.estado_pago, 'PENDIENTE')


# ============================================================
#  "QUÉ FALTA" DE CADA ORDEN (guía de seguimiento)
# ============================================================
class PendientesDeLaOrdenTests(BaseCRM):

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)

    def etiquetas(self, orden=None):
        orden = orden or OrdenServicio.objects.get(pk=self.orden.pk)
        return [p['etiqueta'] for p in _pendientes_orden(orden)]

    def test_una_orden_recien_creada_lo_pide_todo_en_orden_natural(self):
        self.assertEqual(self.etiquetas(), [
            'Datos del acta', 'Firma del cliente', 'Encuesta de cierre',
            'Conciliar cantidad'])

    def test_los_soportes_solo_se_piden_si_el_servicio_los_exige(self):
        self.orden.bascula = 'PESAN'
        self.orden.registro_fotografico = 'SI'
        self.orden.save()
        etiquetas = self.etiquetas()
        self.assertIn('Tiquete de báscula', etiquetas)
        self.assertIn('Fotos del servicio', etiquetas)

        self.orden.bascula = 'NO_PESAN'
        self.orden.registro_fotografico = 'NO'
        self.orden.save()
        etiquetas = self.etiquetas()
        self.assertNotIn('Tiquete de báscula', etiquetas)
        self.assertNotIn('Fotos del servicio', etiquetas)

    def test_cuenta_las_fotos_que_le_faltan_al_ayudante(self):
        ayudante = self.persona('ayu', 'Ayudantes')
        cuadrilla = self.programacion.cuadrillas.get()
        cuadrilla.ayudante = ayudante
        cuadrilla.ayudante_novedad = 'INICIA_CLIENTE,TERMINA_CLIENTE'
        cuadrilla.save()
        self.assertIn('Fotos del ayudante (2)', self.etiquetas())

        FotoAyudante.objects.create(cuadrilla=cuadrilla, slot=1,
                                    novedad='INICIA_CLIENTE', archivo=imagen())
        self.assertIn('Fotos del ayudante (1)', self.etiquetas())

    def test_cuando_no_falta_nada_la_lista_queda_vacia(self):
        Manifiesto.objects.create(
            recorrido=self.recorrido, estado_firma='FIRMADO',
            tiempo_inicio_operativo=datetime.time(7, 0))
        EncuestaConductor.objects.create(
            recorrido=self.recorrido, presento_fatiga='NO',
            realizo_pausas_activas='SI', molestias_fisicas='NO',
            tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo='NO')
        self.orden.conciliar_transporte('10 m³')
        self.assertEqual(self.etiquetas(), [])


# ============================================================
#  EXPERIENCIA DEL CONDUCTOR
# ============================================================
class ExperienciaDelConductorTests(BaseCRM):
    """Ve lo mínimo para prestar el servicio, y solo lo suyo."""

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.entrar(self.conductor)

    def test_su_orden_no_le_muestra_quien_es_el_cliente(self):
        respuesta = self.client.get(
            reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]))
        contenido = respuesta.content.decode()
        self.assertEqual(respuesta.status_code, 200)
        self.assertNotIn(self.cli.nombre, contenido)
        self.assertNotIn(self.cli.identificacion, contenido)

    def test_no_puede_abrir_la_orden_de_otro_conductor(self):
        otro = self.persona('conductor2', 'Conductores')
        self.entrar(otro)
        self.assertEqual(self.client.get(reverse(
            'gestion:detalle_orden_conductor', args=[self.orden.pk])).status_code, 404)

    def test_su_orden_es_una_lista_de_chequeo_con_avance(self):
        respuesta = self.client.get(
            reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]))
        tareas = respuesta.context['tareas']
        progreso = respuesta.context['progreso']
        titulos = ' '.join(t['titulo'] for t in tareas)
        self.assertIn('Llena los datos del servicio', titulos)
        self.assertEqual(progreso['hechas'], 0)
        self.assertGreaterEqual(progreso['total'], 3)
        self.assertIn('los datos del servicio', progreso['faltan'])

    def test_la_encuesta_de_cierre_espera_la_firma_del_cliente(self):
        respuesta = self.client.get(
            reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]))
        encuesta = [t for t in respuesta.context['tareas']
                    if 'encuesta' in t['titulo'].lower()][0]
        self.assertFalse(encuesta['habilitada'], "va con candado hasta que firmen")

        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO')
        respuesta = self.client.get(
            reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]))
        encuesta = [t for t in respuesta.context['tareas']
                    if 'encuesta' in t['titulo'].lower()][0]
        self.assertTrue(encuesta['habilitada'])

    def test_mi_jornada_trae_solo_lo_suyo_de_hoy(self):
        """
        «Mis recorridos» se fundió aquí (oct-2026) y después se quitó el
        historial: el conductor no ve días anteriores ni los que vienen.
        """
        hoy = timezone.localdate()
        otro_conductor = self.persona('conductor2', 'Conductores')
        Recorrido.objects.create(orden=self.orden, vehiculo=self.vehiculo('AJE111'),
                                 conductor=otro_conductor, fecha_recorrido=hoy)
        viejo = Recorrido.objects.create(orden=self.orden, vehiculo=self.vehiculo('OLD111'),
                                         conductor=self.conductor, fecha_recorrido=hoy - datetime.timedelta(days=3))
        cerrado = Recorrido.objects.create(orden=self.orden, vehiculo=self.vehiculo('OLD222'), estado='COMPLETADO',
                                           conductor=self.conductor, fecha_recorrido=hoy - datetime.timedelta(days=5))
        manana = Recorrido.objects.create(orden=self.orden, vehiculo=self.vehiculo('NEW111'),
                                          conductor=self.conductor, fecha_recorrido=hoy + datetime.timedelta(days=1))
        respuesta = self.client.get(reverse('gestion:dashboard_conductor'))
        pks = lambda clave: [t['recorrido'].pk for t in respuesta.context[clave]]
        self.assertEqual(pks('tarjetas_hoy'), [self.recorrido.pk])
        self.assertNotIn('tarjetas_atrasadas', respuesta.context)
        self.assertNotIn('proximos', respuesta.context)
        self.assertNotContains(respuesta, 'Te quedó pendiente')
        self.assertNotContains(respuesta, 'Próximos días')
        self.assertNotContains(respuesta, 'OLD111')
        self.assertNotContains(respuesta, 'NEW111')
        self.assertNotContains(respuesta, 'Historial')
        # Ni por la URL: una orden solo de otros días no existe para él, y el
        # acta de un recorrido viejo (o de mañana) tampoco se le abre.
        otra = OrdenServicio.objects.create(cliente=self.cli, asesor=self.asesor,
                                            direccion_servicio='Cll 9', descripcion='vieja')
        Recorrido.objects.create(orden=otra, vehiculo=self.vehiculo('OLD333'), conductor=self.conductor,
                                 fecha_recorrido=hoy - datetime.timedelta(days=2))
        self.assertEqual(self.client.get(reverse('gestion:detalle_orden_conductor', args=[otra.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:firmar_manifiesto_step', args=[viejo.pk, 'paso3'])).status_code, 302)
        self.assertEqual(self.client.get(reverse('gestion:firmar_manifiesto_step', args=[manana.pk, 'paso3'])).status_code, 302)
        self.assertEqual(self.client.get(reverse('gestion:firmar_manifiesto_step', args=[self.recorrido.pk, 'paso3'])).status_code, 200)
        del cerrado
        # Cada tarjeta dice qué falta, con las mismas tareas de la orden, y cómo llegar.
        tarjeta = respuesta.context['tarjetas_hoy'][0]
        self.assertIn('los datos del servicio', tarjeta['faltan'])
        self.assertIn('la firma del cliente', tarjeta['faltan'])
        self.assertContains(respuesta, 'https://www.google.com/maps/search/?api=1&amp;query=')
        self.assertContains(respuesta, 'Abrir servicio')
        self.assertRedirects(self.client.get(reverse('gestion:mis_recorridos')),
                             reverse('gestion:dashboard_conductor'))

    def test_el_servicio_de_noche_se_termina_al_otro_dia(self):
        """
        Nov-2026: un servicio que empieza a las 23:00 y acaba a las 4:00 lleva
        la fecha de ayer. El conductor lo sigue viendo y trabajando (QR, hoja,
        estado de la firma, encuesta de cierre) hasta que lo cierra.
        """
        ayer = timezone.localdate() - datetime.timedelta(days=1)
        nocturna = OrdenServicio.objects.create(cliente=self.cli, asesor=self.asesor,
                                                direccion_servicio='Cll 23 de noche', descripcion='nocturna')
        rec = Recorrido.objects.create(orden=nocturna, vehiculo=self.vehiculo('NOC111'),
                                       conductor=self.conductor, fecha_recorrido=ayer)
        respuesta = self.client.get(reverse('gestion:dashboard_conductor'))
        self.assertEqual([t['recorrido'].pk for t in respuesta.context['tarjetas_ayer']], [rec.pk])
        self.assertEqual([t['recorrido'].pk for t in respuesta.context['tarjetas_hoy']], [self.recorrido.pk])
        self.assertContains(respuesta, 'De ayer, sin cerrar')
        self.assertContains(respuesta, 'Cll 23 de noche')
        self.assertEqual(self.client.get(
            reverse('gestion:detalle_orden_conductor', args=[nocturna.pk])).status_code, 200)
        self.assertEqual(self.client.get(
            reverse('gestion:firmar_manifiesto_step', args=[rec.pk, 'paso3'])).status_code, 200)
        # El QR para el cliente y el sondeo que le avisa cuando firma.
        self.assertEqual(self.client.get(reverse('gestion:manifiesto_qr', args=[rec.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('gestion:manifiesto_estado', args=[rec.pk])).status_code, 200)
        # Firmada el acta, la encuesta de cierre se le abre; al cerrar, el
        # servicio de ayer sale de su jornada.
        Manifiesto.objects.filter(recorrido=rec).update(estado_firma='FIRMADO')
        self.assertEqual(self.client.get(reverse('gestion:encuesta_conductor', args=[rec.pk])).status_code, 200)
        Recorrido.objects.filter(pk=rec.pk).update(estado='COMPLETADO')
        respuesta = self.client.get(reverse('gestion:dashboard_conductor'))
        self.assertEqual(respuesta.context['tarjetas_ayer'], [])
        self.assertNotContains(respuesta, 'De ayer, sin cerrar')
        self.assertEqual(self.client.get(
            reverse('gestion:detalle_orden_conductor', args=[nocturna.pk])).status_code, 404)

    def test_el_tiquete_de_bascula_ya_no_es_tarea_del_conductor(self):
        """Oct-2026: lo sube la oficina desde Básculas; el conductor ni lo ve ni lo puede subir."""
        self.orden.bascula = 'PESAN'
        self.orden.save()
        url = reverse('gestion:detalle_orden_conductor', args=[self.orden.pk])
        respuesta = self.client.get(url)
        self.assertNotIn('el tiquete de báscula', [t['titulo_corto'] for t in respuesta.context['tareas']])
        self.assertNotContains(respuesta, 'name="bascula_adjunto"')
        respuesta = self.client.post(url, {'submit_bascula': '1', 'bascula_adjunto': imagen('tiquete.png')}, follow=True)
        self.assertContains(respuesta, 'El tiquete de báscula lo sube la oficina.')
        self.orden.refresh_from_db()
        self.assertFalse(self.orden.bascula_adjunto, "aunque lo mande a mano, no se guarda")
        # En «Mi jornada» tampoco aparece como algo que le falte.
        tarjeta = self.client.get(reverse('gestion:dashboard_conductor')).context['tarjetas_hoy'][0]
        self.assertNotIn('el tiquete de báscula', tarjeta['faltan'])

    def test_sin_sedes_marcadas_las_fotos_son_generales_del_servicio(self):
        """Orden sin sedes de registro (o de antes de oct-2026): una sola tarea de fotos."""
        self.orden.registro_fotografico = 'SI'
        self.orden.save()
        url = reverse('gestion:detalle_orden_conductor', args=[self.orden.pk])
        tareas = [t for t in self.client.get(url).context['tareas'] if t['formulario'] == 'fotos']
        self.assertEqual([t['titulo'] for t in tareas], ['Sube las fotos del servicio'])
        self.assertEqual(tareas[0]['punto'], '')
        self.client.post(url, {'submit_fotos': '1', 'fotos': [imagen('f1.png'), imagen('f2.png')]})
        fotos = list(self.orden.fotos_registro.all())
        self.assertEqual(len(fotos), 2)
        self.assertEqual({f.punto_id for f in fotos}, {None})
        self.assertEqual({f.subido_por for f in fotos}, {self.conductor})
        self.assertEqual(self.orden.documentos.count(), 0, "ya no se guardan como documentos sueltos")
        self.assertTrue(self.orden.fotos_completas())

    def test_no_se_cargan_soportes_que_el_servicio_no_pidio(self):
        self.client.post(
            reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]),
            {'submit_bascula': '1', 'bascula_adjunto': imagen('tiquete.png')})
        self.orden.refresh_from_db()
        self.assertFalse(self.orden.bascula_adjunto)


# ============================================================
#  ACCESO DEL AYUDANTE POR TOKEN (sin usuario ni contraseña)
# ============================================================
class AccesoDelAyudanteTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.ayudante2 = self.persona('ayudante2', 'Ayudantes', 'Iván', 'Mora')
        self.cli = self.cliente()
        sitio, _ = SitioInicio.objects.get_or_create(nombre='Bodega')
        self.programacion = Programacion.objects.create(
            cliente=self.cli, fecha=timezone.localdate(), sitio_inicio=sitio,
            hora_ingreso_bodega=datetime.time(5, 30),
            nombre_contacto_recibe='Contacto secreto')
        self.cuadrilla = ProgramacionCuadrilla.objects.create(
            programacion=self.programacion, conductor=self.conductor,
            vehiculo=self.vehiculo(), ayudante=self.ayudante,
            ayudante2=self.ayudante2,
            ayudante_novedad='INICIA_CLIENTE,RETORNA_BODEGA',
            ayudante2_novedad='TERMINA_CLIENTE')
        self.url = reverse('gestion:acceso_ayudante',
                           args=[self.cuadrilla.token_ayudante])

    def test_entra_sin_iniciar_sesion_y_solo_ve_su_hora_y_su_lugar(self):
        respuesta = self.client.get(self.url)
        contenido = respuesta.content.decode()
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('Bodega', contenido)
        self.assertNotIn(self.cli.nombre, contenido)
        self.assertNotIn('Contacto secreto', contenido)
        self.assertNotIn('Carlos Pérez', contenido, "no ve al conductor")

    def test_cada_ayudante_entra_con_su_propio_enlace(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.context['ayudante'], self.ayudante)
        self.assertEqual(respuesta.context['slot'], 1)

        respuesta = self.client.get(reverse(
            'gestion:acceso_ayudante', args=[self.cuadrilla.token_ayudante2]))
        self.assertEqual(respuesta.context['ayudante'], self.ayudante2)
        self.assertEqual(respuesta.context['slot'], 2)

    def test_solo_le_piden_las_fotos_de_sus_novedades(self):
        contexto = self.client.get(self.url).context
        self.assertEqual([f['codigo'] for f in contexto['fotos_pedidas']],
                         ['INICIA_CLIENTE'])

    def test_sube_la_foto_de_una_novedad_que_le_pidieron(self):
        self.client.post(self.url, {'novedad': 'INICIA_CLIENTE',
                                    'fotos': [imagen('llegada.png')]})
        foto = FotoAyudante.objects.get()
        self.assertEqual(foto.slot, 1)
        self.assertEqual(foto.novedad, 'INICIA_CLIENTE')
        self.assertEqual(foto.persona, self.ayudante)

    def test_no_puede_subir_fotos_de_novedades_que_no_son_suyas(self):
        self.client.post(self.url, {'novedad': 'TERMINA_CLIENTE',
                                    'fotos': [imagen('otra.png')]})
        self.assertFalse(FotoAyudante.objects.exists())

    def test_sin_archivo_no_se_registra_nada(self):
        self.client.post(self.url, {'novedad': 'INICIA_CLIENTE'})
        self.assertFalse(FotoAyudante.objects.exists())

    def test_el_enlace_vence_pasados_los_dias_de_vigencia(self):
        vencida = ProgramacionCuadrilla.DIAS_VIGENCIA_ACCESO + 1
        self.programacion.fecha = timezone.localdate() - datetime.timedelta(days=vencida)
        self.programacion.save()
        self.cuadrilla.refresh_from_db()
        self.assertFalse(self.cuadrilla.acceso_vigente)

        self.client.post(self.url, {'novedad': 'INICIA_CLIENTE',
                                    'fotos': [imagen('tarde.png')]})
        self.assertFalse(FotoAyudante.objects.exists())
        # Consultar sí puede, aunque haya vencido.
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_si_le_quitan_el_ayudante_el_enlace_deja_de_servir(self):
        self.cuadrilla.ayudante = None
        self.cuadrilla.save()
        self.assertEqual(self.client.get(self.url).status_code, 404)


# ============================================================
#  CENTRO DE CORREOS
# ============================================================
class CentroDeCorreosTests(BaseCRM):
    """Resolución de adjuntos, envío, historial y fallos del servidor."""

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.cli = self.cliente(email='cliente@correo.co')
        self.entrar(self.asesor)

    def test_resuelve_los_documentos_de_cada_familia(self):
        conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        ss = self.con_ss(conductor)
        camion = self.vehiculo(archivo_soat=archivo('soat.pdf'))
        dispositor = Dispositor.objects.create(nombre='Gestor Ambiental S.A.')
        doc_dispositor = DocumentoDispositor.objects.create(
            dispositor=dispositor, tipo='RUT', archivo=archivo())
        interno = DocumentoInterno.objects.create(
            tipo='OTRO', descripcion='Política de calidad', archivo=archivo())
        self.cli.doc_rut = archivo('rut.pdf')
        self.cli.save()
        ambiental = DocumentoAmbientalCliente.objects.create(
            cliente=self.cli, archivo=archivo(), descripcion='Caracterización')
        del_cliente = DocumentoCorreoCliente.objects.create(
            cliente=self.cli, archivo=archivo(), descripcion='Anexo del contrato')

        casos = {
            f'personal:{ss.pk}': 'Carlos Pérez',
            f'vehiculo:{camion.pk}:soat': 'SOAT',
            f'proveedor:{doc_dispositor.pk}': 'Gestor Ambiental S.A.',
            f'solmed:{interno.pk}': 'Política de calidad',
            f'cliente_fijo:{self.cli.pk}:rut': 'RUT',
            f'cliente_amb:{ambiental.pk}': 'Caracterización',
            f'cliente_correo:{del_cliente.pk}': 'Anexo del contrato',
        }
        for token, esperado in casos.items():
            with self.subTest(token=token):
                resuelto = _resolver_adjunto_correo(token)
                self.assertIsNotNone(resuelto, f"{token} debería resolver")
                self.assertIn(esperado, resuelto['linea'])

    def test_la_seguridad_social_se_adjunta_diciendo_hasta_cuando_vale(self):
        conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        ss = self.con_ss(conductor, dias=10)
        resuelto = _resolver_adjunto_correo(f'personal:{ss.pk}')
        self.assertIn('vigente hasta', resuelto['linea'])

    def test_los_tokens_inventados_o_de_documentos_borrados_no_resuelven(self):
        for token in ('', 'basura', 'personal:999999', 'personal:abc',
                      'vehiculo:1:pasaporte', 'solmed:0'):
            with self.subTest(token=token):
                self.assertIsNone(_resolver_adjunto_correo(token))

    def test_el_envio_manda_el_correo_con_sus_adjuntos_y_lo_registra(self):
        conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        ss = self.con_ss(conductor)
        mail.outbox.clear()

        respuesta = self.client.post(reverse('gestion:crear_envio_correo'), {
            'cliente': self.cli.pk, 'destinatarios': ['cliente@correo.co'],
            'asunto': 'Documentación del servicio', 'mensaje': 'Buen día',
            'responder_a': 'respuestas@solmed.co',
            'adjuntos': [f'personal:{ss.pk}'],
        })

        registro = EnvioCorreo.objects.get()
        self.assertRedirects(respuesta, reverse('gestion:detalle_envio_correo',
                                                args=[registro.pk]))
        self.assertEqual(registro.estado, 'ENVIADO')
        self.assertEqual(registro.cliente, self.cli)
        self.assertEqual(registro.enviado_por, self.asesor)
        self.assertEqual(registro.adjuntos, [f'personal:{ss.pk}'])
        self.assertEqual(len(registro.adjuntos_detalle), 1)

        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, ['cliente@correo.co'])
        self.assertEqual(correo.reply_to, ['respuestas@solmed.co'])
        self.assertEqual(len(correo.attachments), 1)

    def test_el_historial_conserva_lo_enviado_aunque_el_documento_cambie(self):
        conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        ss = self.con_ss(conductor)
        self.client.post(reverse('gestion:crear_envio_correo'), {
            'destinatarios': ['cliente@correo.co'], 'asunto': 'Docs',
            'mensaje': '', 'responder_a': '', 'adjuntos': [f'personal:{ss.pk}'],
        })
        detalle = EnvioCorreo.objects.get().adjuntos_detalle
        ss.delete()
        self.assertEqual(EnvioCorreo.objects.get().adjuntos_detalle, detalle)

    def test_un_destinatario_invalido_frena_el_envio(self):
        mail.outbox.clear()
        respuesta = self.client.post(reverse('gestion:crear_envio_correo'), {
            'destinatarios': ['esto no es un correo'], 'asunto': 'Docs',
            'mensaje': '', 'responder_a': '', 'adjuntos': [],
        })
        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.context['errores'])
        self.assertFalse(EnvioCorreo.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_sin_asunto_no_se_envia(self):
        self.client.post(reverse('gestion:crear_envio_correo'), {
            'destinatarios': ['cliente@correo.co'], 'asunto': '  ',
            'mensaje': '', 'responder_a': '', 'adjuntos': [],
        })
        self.assertFalse(EnvioCorreo.objects.exists())

    def test_un_adjunto_que_ya_no_existe_frena_el_envio(self):
        self.client.post(reverse('gestion:crear_envio_correo'), {
            'destinatarios': ['cliente@correo.co'], 'asunto': 'Docs',
            'mensaje': '', 'responder_a': '', 'adjuntos': ['personal:999999'],
        })
        self.assertFalse(EnvioCorreo.objects.exists())

    def test_si_el_servidor_de_correo_rechaza_el_envio_queda_como_fallido(self):
        from unittest.mock import MagicMock
        mensaje = MagicMock()
        mensaje.send.side_effect = Exception('SMTP caído')
        with patch('gestion.views._armar_correo_envio', return_value=mensaje):
            self.client.post(reverse('gestion:crear_envio_correo'), {
                'destinatarios': ['cliente@correo.co'], 'asunto': 'Docs',
                'mensaje': '', 'responder_a': '', 'adjuntos': [],
            })
        registro = EnvioCorreo.objects.get()
        self.assertEqual(registro.estado, 'FALLIDO')
        self.assertIn('SMTP caído', registro.error)

    def test_reenviar_un_envio_precarga_sus_datos(self):
        registro = EnvioCorreo.objects.create(
            cliente=self.cli, destinatarios='cliente@correo.co', asunto='Original',
            mensaje='Texto', adjuntos=[], enviado_por=self.asesor)
        respuesta = self.client.get(reverse('gestion:crear_envio_correo'),
                                    {'copiar': registro.pk})
        self.assertEqual(respuesta.context['datos']['asunto'], 'Original')
        self.assertEqual(respuesta.context['datos']['destinatarios'],
                         'cliente@correo.co')

    def test_el_buscador_no_lista_el_catalogo_entero(self):
        """Regla del rediseño: los documentos salen bajo demanda, no de una."""
        for i in range(12):
            self.con_ss(self.persona(f'p{i}', 'Conductores'))
        respuesta = self.client.get(reverse('gestion:buscar_docs_correo'), {'q': 'p'})
        datos = respuesta.json()
        for fuente in datos.get('fuentes', datos if isinstance(datos, list) else []):
            if isinstance(fuente, dict) and 'items' in fuente:
                self.assertLessEqual(len(fuente['items']), 6)


# ============================================================
#  DOCUMENTACIÓN INTERNA DE SOLMED
# ============================================================
class DocumentacionSolmedTests(BaseCRM):
    """
    Una sola versión vigente por documento: cargar otro REEMPLAZA al anterior.
    La pantalla es el índice del expediente: dice cuánto está cargado y qué falta.
    """

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        con_toda_la_documentacion(self.asesor)
        self.entrar(self.asesor)
        self.url = reverse('gestion:documentacion')

    def test_cargar_el_mismo_tipo_reemplaza_al_anterior(self):
        viejo = DocumentoInterno.objects.create(tipo='RIT', archivo=archivo('viejo.pdf'))
        self.client.post(self.url, {'tipo': 'RIT', 'archivo': archivo('nuevo.pdf'),
                                    'fecha': '', 'entidad': '', 'descripcion': ''})
        self.assertEqual(DocumentoInterno.objects.filter(tipo='RIT').count(), 1)
        self.assertFalse(DocumentoInterno.objects.filter(pk=viejo.pk).exists())

    def test_la_pantalla_dice_cuantos_documentos_tiene_el_expediente(self):
        DocumentoInterno.objects.create(tipo='RIT', archivo=archivo('rit.pdf'))
        contexto = self.client.get(self.url).context
        resumen = contexto['resumen']
        self.assertEqual(resumen['completos'], 1)
        self.assertEqual(resumen['total'], len(contexto['secciones']))
        self.assertFalse(resumen['vacio'])
        faltantes = [s['label'] for s in resumen['faltan']]
        self.assertIn('RUT completo', faltantes)
        self.assertNotIn('RIT', faltantes)

    def test_con_el_expediente_vacio_invita_a_empezar_en_vez_de_listar_todo(self):
        contexto = self.client.get(self.url).context
        self.assertTrue(contexto['resumen']['vacio'])
        self.assertContains(self.client.get(self.url),
                            'Todavía no hay ningún documento cargado')

    def test_solo_nombra_unos_pocos_faltantes(self):
        """Con muchos sin cargar, enumerarlos repetiría la lista de abajo."""
        contexto = self.client.get(self.url).context
        resumen = contexto['resumen']
        self.assertLessEqual(len(resumen['faltan_nombrados']), 4)
        self.assertEqual(len(resumen['faltan_nombrados']) + resumen['faltan_resto'],
                         len(resumen['faltan']))

    def test_cada_documento_muestra_su_tipo_y_desde_cuando_esta(self):
        DocumentoInterno.objects.create(tipo='RIT', archivo=archivo('rit.pdf'))
        seccion = [s for s in self.client.get(self.url).context['secciones']
                   if s['tipo'] == 'RIT'][0]
        documento = seccion['docs'][0]
        self.assertEqual(documento.extension, 'PDF')
        self.assertEqual(documento.antiguedad, 'cargado hoy')
        self.assertTrue(seccion['completo'])

    def test_la_certificacion_bancaria_se_reemplaza_por_banco_no_entre_cuentas(self):
        self.client.post(self.url, {
            'tipo': 'CERTIFICACION_BANCARIA', 'archivo': archivo('banco1.pdf'),
            'fecha': '', 'entidad': 'Bancolombia', 'descripcion': ''})
        self.client.post(self.url, {
            'tipo': 'CERTIFICACION_BANCARIA', 'archivo': archivo('banco2.pdf'),
            'fecha': '', 'entidad': 'Occidente', 'descripcion': ''})
        self.assertEqual(DocumentoInterno.objects.count(), 2,
                         "una cuenta no pisa a la otra")

        self.client.post(self.url, {
            'tipo': 'CERTIFICACION_BANCARIA', 'archivo': archivo('banco3.pdf'),
            'fecha': '', 'entidad': 'bancolombia', 'descripcion': ''})
        self.assertEqual(DocumentoInterno.objects.count(), 2,
                         "el mismo banco (sin importar mayúsculas) sí reemplaza")

    def test_la_documentacion_adicional_se_reemplaza_por_su_nombre(self):
        self.client.post(self.url, {
            'tipo': 'OTRO', 'archivo': archivo('a.pdf'), 'fecha': '',
            'entidad': '', 'descripcion': 'Política de calidad'})
        self.client.post(self.url, {
            'tipo': 'OTRO', 'archivo': archivo('b.pdf'), 'fecha': '',
            'entidad': '', 'descripcion': 'Matriz de riesgos'})
        self.assertEqual(DocumentoInterno.objects.count(), 2)

        self.client.post(self.url, {
            'tipo': 'OTRO', 'archivo': archivo('c.pdf'), 'fecha': '',
            'entidad': '', 'descripcion': 'política de calidad'})
        self.assertEqual(DocumentoInterno.objects.count(), 2)

    def test_la_documentacion_adicional_exige_nombre(self):
        self.client.post(self.url, {
            'tipo': 'OTRO', 'archivo': archivo('a.pdf'), 'fecha': '',
            'entidad': '', 'descripcion': '   '})
        self.assertFalse(DocumentoInterno.objects.exists())

    def test_el_rut_y_la_camara_exigen_fecha(self):
        for tipo in ('RUT', 'CAMARA_COMERCIO'):
            with self.subTest(tipo=tipo):
                self.client.post(self.url, {
                    'tipo': tipo, 'archivo': archivo('x.pdf'), 'fecha': '',
                    'entidad': '', 'descripcion': ''})
                self.assertFalse(DocumentoInterno.objects.filter(tipo=tipo).exists())

    def test_la_certificacion_bancaria_exige_el_banco(self):
        self.client.post(self.url, {
            'tipo': 'CERTIFICACION_BANCARIA', 'archivo': archivo('x.pdf'),
            'fecha': '', 'entidad': '', 'descripcion': ''})
        self.assertFalse(DocumentoInterno.objects.exists())


# ============================================================
#  PROVEEDORES (dispositores y proveedores generales)
# ============================================================
class ProveedoresTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.admin = self.persona('admin', 'Administradores')
        self.entrar(self.asesor)

    def test_el_panel_solo_maneja_los_proveedores_externos(self):
        externo = Dispositor.objects.create(nombre='Gestor Ambiental S.A.')
        interno = Dispositor.objects.create(
            nombre=Dispositor.DEJAR_CARRO_CARGADO, tipo='INTERNO')
        con_todos_los_proveedores(self.asesor)

        self.assertEqual(self.client.get(reverse(
            'gestion:ficha_dispositor', args=[externo.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse(
            'gestion:ficha_dispositor', args=[interno.pk])).status_code, 404,
            "los destinos internos son cosa del admin de Django")

        listado = self.client.get(reverse('gestion:lista_dispositores')).context
        self.assertNotIn(interno, listado['dispositores'])

    def test_el_expediente_del_dispositor_admite_varios_ambientales(self):
        dispositor = Dispositor.objects.create(nombre='Gestor Ambiental S.A.')
        for i in range(2):
            DocumentoDispositor.objects.create(
                dispositor=dispositor, tipo='DOC_AMBIENTAL', archivo=archivo())
        con_todos_los_proveedores(self.asesor)
        respuesta = self.client.get(reverse('gestion:ficha_dispositor',
                                            args=[dispositor.pk]))
        ambientales = [s for s in respuesta.context['secciones']
                       if s['tipo'] == 'DOC_AMBIENTAL'][0]
        self.assertEqual(len(ambientales['docs']), 2)

    def test_un_proveedor_general_se_crea_con_sus_contactos(self):
        self.client.post(reverse('gestion:crear_proveedor'), {
            'nit': '900123456-7', 'razon_social': 'Repuestos del Sur S.A.S.',
            'nombre_comercial': 'Repuestos Sur', 'direccion': 'Cra 1',
            'banco': '', 'tipo_cuenta': 'AHORROS', 'numero_cuenta': '123456',
            'activo': 'on',
            'contactos-TOTAL_FORMS': '3', 'contactos-INITIAL_FORMS': '0',
            'contactos-MIN_NUM_FORMS': '0', 'contactos-MAX_NUM_FORMS': '3',
            'contactos-0-nombre': 'Sandra', 'contactos-0-area': 'Cartera',
            'contactos-0-correo': 'sandra@sur.co', 'contactos-0-celular': '3001234567',
            'contactos-1-nombre': '', 'contactos-1-area': '',
            'contactos-1-correo': '', 'contactos-1-celular': '',
            'contactos-2-nombre': '', 'contactos-2-area': '',
            'contactos-2-correo': '', 'contactos-2-celular': '',
        })
        proveedor = Proveedor.objects.get()
        self.assertEqual(str(proveedor), 'Repuestos Sur')
        self.assertEqual([c.nombre for c in proveedor.contactos.all()], ['Sandra'])

    def test_una_fila_de_contacto_con_datos_pero_sin_nombre_no_pasa(self):
        from .forms import ContactoProveedorForm
        form = ContactoProveedorForm({'nombre': '', 'area': 'Cartera',
                                      'correo': 'x@y.co', 'celular': ''})
        self.assertFalse(form.is_valid())
        self.assertIn('nombre', form.errors)

    def test_vaciar_la_fila_de_un_contacto_lo_quita(self):
        proveedor = Proveedor.objects.create(nit='900', razon_social='Sur S.A.S.')
        contacto = proveedor.contactos.create(nombre='Sandra', area='Cartera')
        self.client.post(reverse('gestion:actualizar_proveedor', args=[proveedor.pk]), {
            'nit': '900', 'razon_social': 'Sur S.A.S.', 'nombre_comercial': '',
            'direccion': '', 'banco': '', 'tipo_cuenta': '', 'numero_cuenta': '',
            'activo': 'on',
            'contactos-TOTAL_FORMS': '3', 'contactos-INITIAL_FORMS': '1',
            'contactos-MIN_NUM_FORMS': '0', 'contactos-MAX_NUM_FORMS': '3',
            'contactos-0-id': contacto.pk, 'contactos-0-proveedor': proveedor.pk,
            'contactos-0-nombre': '', 'contactos-0-area': '',
            'contactos-0-correo': '', 'contactos-0-celular': '',
            'contactos-1-nombre': '', 'contactos-1-area': '',
            'contactos-1-correo': '', 'contactos-1-celular': '',
            'contactos-2-nombre': '', 'contactos-2-area': '',
            'contactos-2-correo': '', 'contactos-2-celular': '',
        })
        self.assertFalse(proveedor.contactos.exists())

    def test_eliminar_un_proveedor_es_de_administradores_y_borra_su_expediente(self):
        proveedor = Proveedor.objects.create(nit='900', razon_social='Sur S.A.S.')
        proveedor.contactos.create(nombre='Sandra')
        proveedor.documentos.create(nombre='RUT', archivo=archivo())

        self.assertEqual(self.client.post(reverse(
            'gestion:eliminar_proveedor', args=[proveedor.pk])).status_code, 403)

        self.entrar(self.admin)
        self.client.post(reverse('gestion:eliminar_proveedor', args=[proveedor.pk]))
        self.assertFalse(Proveedor.objects.exists())
        self.assertEqual(proveedor.contactos.model.objects.count(), 0)
        self.assertEqual(proveedor.documentos.model.objects.count(), 0)


# ============================================================
#  VEHÍCULOS: PAPELES, VEREDICTO Y MANTENIMIENTO
# ============================================================
class VehiculosTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.camion = self.vehiculo()
        con_todos_los_vehiculos(self.asesor)
        self.entrar(self.asesor)

    def test_los_documentos_avisan_veinte_dias_antes_y_marcan_los_vencidos(self):
        hoy = timezone.localdate()
        self.camion.fecha_vencimiento_soat = hoy + datetime.timedelta(days=10)
        self.camion.fecha_vencimiento_tecnomecanica = hoy - datetime.timedelta(days=2)
        self.camion.save()

        alertas = {a['documento']: a for a in self.camion.documentos_por_vencer()}
        self.assertFalse(alertas['SOAT']['vencido'])
        self.assertTrue(alertas['Tecnomecánica']['vencido'])
        self.assertTrue(self.camion.tiene_alerta_documentos)

    def test_un_documento_lejano_no_alerta(self):
        self.camion.fecha_vencimiento_soat = (
            timezone.localdate() + datetime.timedelta(days=90))
        self.camion.save()
        self.assertFalse(self.camion.tiene_alerta_documentos)

    def test_el_veredicto_frena_por_documento_vencido_o_fuera_de_servicio(self):
        self.camion.fecha_vencimiento_soat = (
            timezone.localdate() - datetime.timedelta(days=1))
        self.camion.save()
        self.assertEqual(_puede_programarse(self.camion)['nivel'], 'alto')

        otro = self.vehiculo('TAL999', estado='MANTENIMIENTO')
        self.assertEqual(_puede_programarse(otro)['nivel'], 'alto')

    def test_el_veredicto_solo_advierte_por_vencimiento_cercano(self):
        self.camion.fecha_vencimiento_soat = (
            timezone.localdate() + datetime.timedelta(days=5))
        self.camion.save()
        veredicto = _puede_programarse(self.camion)
        self.assertEqual(veredicto['nivel'], 'aviso')
        self.assertIn('vence en', ' '.join(veredicto['motivos']))

    def test_el_camion_ya_no_lleva_estado_de_carga(self):
        """El pendiente de disposición es de la orden (sep-2026), no del camión."""
        self.assertFalse(hasattr(Vehiculo, 'cargado'))
        self.assertFalse(hasattr(Vehiculo, 'cargas_pendientes'))
        with self.assertRaises(Exception):
            reverse('gestion:marcar_carga_vehiculo', args=[self.camion.pk])

    def test_un_camion_al_dia_esta_listo_para_programar(self):
        hoy = timezone.localdate()
        self.camion.fecha_vencimiento_soat = hoy + datetime.timedelta(days=200)
        self.camion.fecha_vencimiento_tecnomecanica = hoy + datetime.timedelta(days=200)
        self.camion.save()
        self.assertEqual(_puede_programarse(self.camion)['nivel'], 'ok')

    def test_se_registra_el_cambio_de_filtros_y_aceites(self):
        self.client.post(reverse('gestion:registrar_filtro_aceite', args=[self.camion.pk]), {
            'tipo': 'ACEITE_MOTOR', 'fecha_cambio': timezone.localdate().isoformat(),
            'cantidad': '5', 'unidad': 'GALONES', 'kilometraje': '120000',
            'referencia': 'Mobil Delvac 15W-40', 'observaciones': '',
        })
        registro = self.camion.filtros_aceites.get()
        self.assertTrue(registro.es_aceite)
        self.assertEqual(registro.dias_desde_cambio, 0)

    def test_una_cantidad_de_cero_no_es_un_cambio(self):
        from .forms import FiltroAceiteForm
        form = FiltroAceiteForm({
            'tipo': 'FILTRO_AIRE', 'fecha_cambio': timezone.localdate().isoformat(),
            'cantidad': '0', 'unidad': 'UNIDADES', 'kilometraje': '',
            'referencia': '', 'observaciones': ''})
        self.assertFalse(form.is_valid())
        self.assertIn('cantidad', form.errors)

    def test_un_vehiculo_con_recorridos_no_se_puede_borrar_desde_la_app(self):
        admin = self.persona('admin', 'Administradores')
        orden = OrdenServicio.objects.create(
            cliente=self.cliente(), asesor=self.asesor,
            direccion_servicio='x', descripcion='y')
        Recorrido.objects.create(orden=orden, vehiculo=self.camion,
                                 fecha_recorrido=timezone.localdate())
        self.entrar(admin)
        self.client.post(reverse('gestion:eliminar_vehiculo', args=[self.camion.pk]))
        self.assertTrue(Vehiculo.objects.filter(pk=self.camion.pk).exists())


# ============================================================
#  EXPEDIENTE DEL CLIENTE
# ============================================================
class FichaClienteTests(BaseCRM):

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.url = reverse('gestion:ficha_cliente', args=[self.cli.pk])
        self.entrar(self.asesor)

    def test_reune_los_indicadores_del_historico(self):
        Manifiesto.objects.create(
            recorrido=self.recorrido, estado_firma='FIRMADO',
            eval_atencion=4, eval_amabilidad=4, eval_puntualidad=3)
        contexto = self.client.get(self.url).context
        indicadores = contexto['indicadores']
        self.assertEqual(indicadores['total_ordenes'], 1)
        self.assertEqual(indicadores['actas_firmadas'], 1)
        self.assertEqual(indicadores['por_conciliar'], 1)
        self.assertIsNotNone(indicadores['satisfaccion'])
        etiquetas = [a['etiqueta'] for a in contexto['aspectos']]
        self.assertIn('Atención', etiquetas)

    def test_las_graficas_traen_doce_meses_aunque_esten_en_cero(self):
        graficas = self.client.get(self.url).context['graficas']
        self.assertEqual(len(graficas['meses']['etiquetas']), 12)
        self.assertEqual(len(graficas['meses']['datos']), 12)

    def test_lista_y_filtra_las_ordenes_del_cliente(self):
        otro = self.cliente('Cliente ajeno', identificacion='800-77')
        OrdenServicio.objects.create(
            cliente=otro, asesor=self.asesor, direccion_servicio='x', descripcion='y')

        ordenes = self.client.get(self.url).context['ordenes']
        self.assertEqual([o.pk for o in ordenes], [self.orden.pk])

        vacio = self.client.get(self.url, {'conciliacion': 'CONCILIADA'}).context['ordenes']
        self.assertEqual(list(vacio), [])

    def test_el_expediente_del_cliente_es_de_gestion(self):
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(self.url).status_code, 403)


# ============================================================
#  CATÁLOGOS ADMINISTRABLES (báscula, sitio de inicio, residuo)
# ============================================================
class CatalogosTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.entrar(self.asesor)

    def test_se_crean_desde_el_popup_y_no_se_duplican(self):
        respuesta = self.client.post(reverse('gestion:crear_bascula'),
                                     {'nombre': 'Báscula Centro', 'direccion': 'Cra 1'})
        self.assertTrue(respuesta.json()['ok'])

        # El mismo nombre (con otras mayúsculas) reutiliza el registro.
        self.client.post(reverse('gestion:crear_bascula'),
                         {'nombre': 'báscula centro', 'direccion': ''})
        self.assertEqual(Bascula.objects.filter(nombre__iexact='báscula centro').count(), 1)

    def test_sin_nombre_no_se_crea(self):
        respuesta = self.client.post(reverse('gestion:crear_tipo_residuo'), {'nombre': '  '})
        self.assertEqual(respuesta.status_code, 400)
        self.assertFalse(TipoResiduo.objects.filter(nombre='  ').exists())

    def test_un_catalogo_sin_uso_se_borra_de_verdad(self):
        sitio = SitioInicio.objects.create(nombre='Taller de pruebas')
        respuesta = self.client.post(
            reverse('gestion:eliminar_sitio_inicio', args=[sitio.pk]))
        self.assertTrue(respuesta.json()['eliminada'])
        self.assertFalse(SitioInicio.objects.filter(pk=sitio.pk).exists())

    def test_uno_ya_usado_se_oculta_en_vez_de_borrarse(self):
        sitio = SitioInicio.objects.create(nombre='Bodega usada')
        Programacion.objects.create(cliente=self.cliente(),
                                    fecha=timezone.localdate(), sitio_inicio=sitio)
        respuesta = self.client.post(
            reverse('gestion:eliminar_sitio_inicio', args=[sitio.pk]))
        sitio.refresh_from_db()
        self.assertFalse(respuesta.json()['eliminada'])
        self.assertFalse(sitio.activo, "se oculta, el histórico queda intacto")

    def test_un_residuo_ya_usado_tambien_se_oculta(self):
        residuo = TipoResiduo.objects.create(nombre='Lodos de prueba')
        Programacion.objects.create(cliente=self.cliente(),
                                    fecha=timezone.localdate(),
                                    transporte_tipo='Lodos de prueba')
        self.client.post(reverse('gestion:eliminar_tipo_residuo', args=[residuo.pk]))
        residuo.refresh_from_db()
        self.assertFalse(residuo.activo)

    def test_los_catalogos_son_de_gestion(self):
        conductor = self.persona('conductor', 'Conductores')
        self.entrar(conductor)
        self.assertEqual(self.client.post(
            reverse('gestion:crear_bascula'), {'nombre': 'X'}).status_code, 403)


# ============================================================
#  DOCUMENTOS PDF (se generan al descargar, no se guardan)
# ============================================================
class DocumentosPDFTests(BaseCRM):

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.entrar(self.asesor)

    def test_el_acta_no_guarda_su_pdf_en_la_base(self):
        campos = {f.name for f in Manifiesto._meta.get_fields()}
        self.assertNotIn('pdf_generado', campos)
        self.assertNotIn('pdf_generado',
                         {f.name for f in EncuestaConductor._meta.get_fields()})

    def test_el_acta_se_descarga_en_pdf_con_los_datos_vigentes(self):
        Manifiesto.objects.create(
            recorrido=self.recorrido, estado_firma='FIRMADO',
            tiempo_inicio_operativo=datetime.time(7, 0),
            nombre_responsable_cliente='María del cliente')
        respuesta = self.client.get(reverse('gestion:acta_pdf', args=[self.recorrido.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        self.assertIn('attachment', respuesta['Content-Disposition'])
        self.assertTrue(respuesta.content.startswith(b'%PDF'))

    def test_sin_acta_no_hay_pdf(self):
        self.assertEqual(self.client.get(reverse(
            'gestion:acta_pdf', args=[self.recorrido.pk])).status_code, 404)

    def test_la_encuesta_de_cierre_se_descarga_en_pdf(self):
        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO')
        EncuestaConductor.objects.create(
            recorrido=self.recorrido, presento_fatiga='SI',
            realizo_pausas_activas='NO', molestias_fisicas='NO',
            tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo='NO')
        respuesta = self.client.get(reverse('gestion:encuesta_conductor_pdf',
                                            args=[self.recorrido.pk]))
        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.content.startswith(b'%PDF'))


# ============================================================
#  LISTADOS: FILTROS Y PAGINACIÓN
# ============================================================
class ListadosTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor', 'Conductores')
        self.con_ss(self.conductor)
        self.cli = self.cliente()
        self.otro = self.cliente('Aseo Total S.A.', identificacion='800-55')
        self.entrar(self.asesor)

    def _orden(self, cliente):
        return OrdenServicio.objects.create(
            cliente=cliente, asesor=self.asesor, direccion_servicio='x', descripcion='y')

    def test_la_lista_de_ordenes_busca_por_cliente_y_por_numero(self):
        mia = self._orden(self.cli)
        ajena = self._orden(self.otro)

        ordenes = self.client.get(reverse('gestion:lista_ordenes'),
                                  {'q': 'Aseo'}).context['ordenes']
        self.assertEqual([o.pk for o in ordenes], [ajena.pk])

        ordenes = self.client.get(reverse('gestion:lista_ordenes'),
                                  {'q': str(mia.pk)}).context['ordenes']
        self.assertEqual([o.pk for o in ordenes], [mia.pk])

    def test_la_lista_de_ordenes_no_ofrece_crear_nada(self):
        """
        Es una pantalla de seguimiento: se persiguen órdenes, no se crean.
        Programar vive en su propia sección; la orden histórica, en su URL.
        """
        respuesta = self.client.get(reverse('gestion:lista_ordenes'))
        self.assertNotContains(respuesta, reverse('gestion:crear_programacion'))
        self.assertNotContains(respuesta, reverse('gestion:orden_historica'))

    def test_programar_y_la_orden_historica_siguen_existiendo(self):
        """Se quitaron los botones de la lista de órdenes, no las pantallas."""
        for nombre in ('gestion:crear_programacion', 'gestion:orden_historica'):
            with self.subTest(pantalla=nombre):
                self.assertEqual(self.client.get(reverse(nombre)).status_code, 200)

    def test_desde_programacion_se_llega_a_las_dos_formas_de_crear(self):
        """
        Al quitarlas de la lista de órdenes, la programación queda como la
        puerta: la orden histórica se quedaría sin ningún acceso en la
        interfaz si no estuviera aquí.
        """
        respuesta = self.client.get(reverse('gestion:lista_programaciones'))
        self.assertContains(respuesta, reverse('gestion:crear_programacion'))
        self.assertContains(respuesta, reverse('gestion:orden_historica'))

    def test_la_lista_de_ordenes_filtra_por_estado_pago_y_conciliacion(self):
        pendiente = self._orden(self.cli)
        conciliada = self._orden(self.cli)
        conciliada.estado_conciliacion = 'CONCILIADA'
        conciliada.save()

        ordenes = self.client.get(reverse('gestion:lista_ordenes'),
                                  {'conciliacion': 'CONCILIADA'}).context['ordenes']
        self.assertEqual([o.pk for o in ordenes], [conciliada.pk])

        ordenes = self.client.get(reverse('gestion:lista_ordenes'),
                                  {'pago': 'PAGADO'}).context['ordenes']
        self.assertEqual(list(ordenes), [])

    def test_la_lista_muestra_la_fecha_del_servicio_no_la_de_creacion(self):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor,
            fecha=timezone.localdate() + datetime.timedelta(days=5))
        orden = programacion.convertir_en_orden(self.asesor)
        listada = self.client.get(reverse('gestion:lista_ordenes')).context['ordenes'][0]
        self.assertEqual(listada.fecha_servicio,
                         timezone.localdate() + datetime.timedelta(days=5))

    def test_los_listados_paginan_de_a_veinte(self):
        for _ in range(21):
            self._orden(self.cli)
        contexto = self.client.get(reverse('gestion:lista_ordenes')).context
        self.assertTrue(contexto['is_paginated'])
        self.assertEqual(len(contexto['ordenes']), 20)
        self.assertTrue(contexto['pagina_rango'])

    def test_los_listados_conservan_el_filtro_al_cambiar_de_pagina(self):
        for _ in range(21):
            self._orden(self.otro)
        contexto = self.client.get(reverse('gestion:lista_ordenes'),
                                   {'q': 'Aseo', 'page': 2}).context
        self.assertEqual(contexto['current_estado'], '')
        self.assertEqual(len(contexto['ordenes']), 1)


# ============================================================
#  PANTALLAS QUE NO PUEDEN ROMPERSE (humo)
# ============================================================
class PantallasPrincipalesTests(BaseCRM):
    """Las vistas con más consultas: que rendericen con y sin datos."""

    def setUp(self):
        self.admin = self.persona('admin', 'Administradores')

    def test_el_tablero_carga_con_la_base_vacia(self):
        self.entrar(self.admin)
        self.assertEqual(self.client.get(reverse('gestion:dashboard')).status_code, 200)

    def test_el_tablero_carga_con_un_servicio_completo(self):
        datos = self.servicio_completo()
        Manifiesto.objects.create(recorrido=datos['recorrido'], estado_firma='FIRMADO')
        EncuestaConductor.objects.create(
            recorrido=datos['recorrido'], presento_fatiga='SI',
            realizo_pausas_activas='NO', molestias_fisicas='NO',
            tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo='SI',
            tipo_incidente='FALLA_MECANICA', descripcion_incidente='Varada')
        self.entrar(self.admin)
        self.assertEqual(self.client.get(reverse('gestion:dashboard')).status_code, 200)

    def test_las_pantallas_de_gestion_abren(self):
        datos = self.servicio_completo()
        self.entrar(self.admin)
        pantallas = [
            ('gestion:lista_ordenes', []),
            ('gestion:detalle_orden', [datos['orden'].pk]),
            ('gestion:lista_programaciones', []),
            ('gestion:crear_programacion', []),
            ('gestion:lista_clientes', []),
            ('gestion:crear_cliente', []),
            ('gestion:lista_vehiculos', []),
            ('gestion:detalle_vehiculo', [datos['camion'].pk]),
            ('gestion:lista_personal', []),
            ('gestion:ficha_persona', [datos['conductor'].pk]),
            ('gestion:historial_seguridad_social', [datos['conductor'].pk]),
            ('gestion:documentacion', []),
            ('gestion:lista_dispositores', []),
            ('gestion:lista_proveedores', []),
            ('gestion:centro_correos', []),
            ('gestion:crear_envio_correo', []),
            ('gestion:calendario', []),
            ('gestion:gerencia', []),
            ('gestion:orden_historica', []),
            ('gestion:actualizar_orden', [datos['orden'].pk]),
        ]
        for nombre, args in pantallas:
            with self.subTest(pantalla=nombre):
                self.assertEqual(
                    self.client.get(reverse(nombre, args=args)).status_code, 200)

    def test_las_etiquetas_de_los_campos_obligatorios_estan_asociadas(self):
        """
        El asterisco rojo lo pone `marcarObligatorios()` en el navegador
        resolviendo `campo.labels`, que depende de la asociación for/id. Un
        campo obligatorio con la etiqueta suelta (un div, o un label sin `for`)
        se quedaría sin marcar y sin poder pincharse.
        """
        from html.parser import HTMLParser

        class Extractor(HTMLParser):
            def __init__(self):
                super().__init__()
                self.etiquetados = set()
                self.requeridos = []

            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if tag == 'label' and a.get('for'):
                    self.etiquetados.add(a['for'])
                elif tag in ('input', 'select', 'textarea') and 'required' in a:
                    if a.get('type') not in ('radio', 'checkbox') and a.get('id'):
                        self.requeridos.append(a['id'])

        self.entrar(self.admin)      # ya existe en setUp
        self.cliente()
        self.vehiculo()
        pantallas = [
            reverse('gestion:crear_persona'),
            reverse('gestion:crear_programacion'),
            reverse('gestion:crear_cliente'),
            reverse('gestion:crear_vehiculo'),
            reverse('gestion:crear_proveedor'),
            reverse('planes:plan_dia'),
        ]
        for url in pantallas:
            with self.subTest(pantalla=url):
                extractor = Extractor()
                extractor.feed(self.client.get(url).content.decode())
                self.assertTrue(extractor.requeridos, "la pantalla no tiene obligatorios")
                huerfanos = [i for i in extractor.requeridos
                             if i not in extractor.etiquetados]
                self.assertEqual(huerfanos, [],
                                 "campos obligatorios sin etiqueta asociada")

    def test_un_anio_mal_escrito_en_el_rango_no_tumba_la_pantalla(self):
        """27-nov-2026, producción: «desde=0001-10-01» daba error 500 en Gastos."""
        from .gerencia import PISO_PERIODO
        self.entrar(self.admin)
        rango = {'periodo': 'personalizado', 'desde': '0001-10-01', 'hasta': '2026-10-31'}
        for nombre in ('gastos', 'utilidad', 'gerencia'):
            with self.subTest(pantalla=nombre):
                respuesta = self.client.get(reverse(f'gestion:{nombre}'), rango)
                self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(self.client.get(reverse('gestion:gastos'), rango).context['desde'], PISO_PERIODO)
        # El ícono de la pestaña redirige al estático, aunque su dirección lleve «%».
        with patch('config.urls.static_url', return_value='https://s3/x.ico?X-Sig=a%2Fb%3D'):
            respuesta = self.client.get('/favicon.ico')
        self.assertEqual(respuesta.status_code, 302)
        self.assertEqual(respuesta['Location'], 'https://s3/x.ico?X-Sig=a%2Fb%3D')

    def test_la_gerencia_responde_en_cada_periodo(self):
        self.servicio_completo()
        self.entrar(self.admin)
        for periodo in ('mes', 'trimestre', 'anio', '12m', 'personalizado', 'cualquiercosa'):
            with self.subTest(periodo=periodo):
                respuesta = self.client.get(reverse('gestion:gerencia'),
                                            {'periodo': periodo, 'desde': '2026-01-01', 'hasta': 'mal'})
                self.assertEqual(respuesta.status_code, 200)


# ============================================================
#  PLANTILLAS: ERRORES QUE DJANGO NO AVISA
# ============================================================
class PlantillasTests(TestCase):
    """
    Dos trampas que ya se colaron en producción: los comentarios `{# #}` de
    varias líneas (se imprimen tal cual en la página) y el CSS/JS que asume
    que los widgets múltiples de Django son `ul/li` (desde Django 4 son
    `div > label > input`, así que falla en silencio).
    """

    @staticmethod
    def plantillas():
        from django.conf import settings
        rutas = []
        for app in ('gestion', 'planes'):
            patron = os.path.join(settings.BASE_DIR, app, 'templates', '**', '*.html')
            rutas.extend(glob.glob(patron, recursive=True))
        return rutas

    def test_hay_plantillas_que_revisar(self):
        self.assertGreater(len(self.plantillas()), 20)

    def test_ningun_comentario_de_plantilla_queda_abierto_en_su_linea(self):
        rotos = []
        for ruta in self.plantillas():
            with open(ruta, encoding='utf-8') as f:
                for numero, linea in enumerate(f, 1):
                    if '{#' in linea and '#}' not in linea.split('{#', 1)[1]:
                        rotos.append(f"{os.path.basename(ruta)}:{numero}")
        self.assertEqual(rotos, [], "esos comentarios se verán como texto en la página")

    def test_la_consola_marca_sola_los_campos_obligatorios(self):
        """El marcado vive en la base: no hay que tocar cada plantilla."""
        base = open(os.path.join('gestion', 'templates', 'gestion', 'base.html'),
                    encoding='utf-8').read()
        self.assertIn('marcarObligatorios', base)
        self.assertIn('.obligatorio{', base)
        # No debe asteriscar cada opción de un grupo de radios/casillas.
        self.assertIn(':not([type=radio]):not([type=checkbox])', base)

    def test_ningun_bloque_de_contenido_usa_el_objeto_bootstrap(self):
        """
        `base.html` carga el bundle de Bootstrap DESPUÉS del bloque de
        contenido, así que nombrar `bootstrap` ahí revienta con "bootstrap is
        not defined". Ya pasó dos veces (el globo de la lista de órdenes y el
        popup del plan). Si hace falta el objeto, va en {% block scripts %};
        casi siempre basta con data-bs-toggle y escuchar su evento.
        """
        # Solo el OBJETO: sus clases van en mayúscula (bootstrap.Modal), así
        # que no se confunde con las URLs del CDN (bootstrap.min.css).
        uso = re.compile(r'\bbootstrap\.[A-Z]')
        culpables = []
        for ruta in self.plantillas():
            contenido = open(ruta, encoding='utf-8').read()
            encontrado = uso.search(contenido)
            if encontrado is None:
                continue
            bloque = contenido.find('{% block scripts %}')
            if bloque == -1 or encontrado.start() < bloque:
                culpables.append(os.path.basename(ruta))
        self.assertEqual(culpables, [],
                         "usan el objeto bootstrap antes de que exista")

    def test_ningun_javascript_asume_que_los_widgets_son_listas(self):
        sospechosos = []
        patrones = (re.compile(r"closest\(\s*['\"]li['\"]"),
                    re.compile(r"querySelectorAll\(\s*['\"][^'\"]*\bli\b"))
        for ruta in self.plantillas():
            contenido = open(ruta, encoding='utf-8').read()
            if any(p.search(contenido) for p in patrones):
                sospechosos.append(os.path.basename(ruta))
        self.assertEqual(sospechosos, [],
                         "los RadioSelect/CheckboxSelectMultiple son div>label>input")


# ============================================================
#  DIAGNÓSTICO DEL CORREO
# ============================================================
class ActasEnElCentroDeCorreosTests(BaseCRM):
    """
    Al elegir el cliente en el redactor aparece el apartado de sus actas de
    servicio FIRMADAS, filtrable por fecha, para adjuntarlas al correo. El PDF
    no vive en el storage: se genera al enviar, con los datos vigentes.
    """

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.entrar(self.asesor)
        self.acta = Manifiesto.objects.create(
            recorrido=self.recorrido, estado_firma='FIRMADO')

    def _otra_orden(self, fecha, cliente=None, firmada=True):
        nueva = BaseCRM.programacion(
            cliente=cliente or self.cli, conductor=self.conductor,
            vehiculo=self.camion, fecha=fecha)
        orden = nueva.convertir_en_orden(self.asesor)
        recorrido = orden.recorridos.first()
        acta = Manifiesto.objects.create(
            recorrido=recorrido,
            estado_firma='FIRMADO' if firmada else 'PENDIENTE_FIRMA')
        return orden, acta

    def buscar(self, **filtros):
        filtros.setdefault('cliente', self.cli.pk)
        respuesta = self.client.get(reverse('gestion:actas_firmadas_correo'),
                                    filtros)
        return respuesta.json()

    def test_el_token_del_acta_resuelve_con_orden_cliente_y_fecha(self):
        resuelto = _resolver_adjunto_correo(f'acta:{self.acta.pk}')
        self.assertIsNotNone(resuelto)
        self.assertIn(str(self.orden.numero_orden), resuelto['nombre'])
        self.assertIn(self.cli.nombre, resuelto['nombre'])
        self.assertIn('firmada', resuelto['linea'])

    def test_un_acta_sin_firmar_no_se_adjunta(self):
        self.acta.estado_firma = 'PENDIENTE_FIRMA'
        self.acta.save(update_fields=['estado_firma'])
        self.assertIsNone(_resolver_adjunto_correo(f'acta:{self.acta.pk}'))

    def test_el_apartado_lista_solo_las_firmadas_del_cliente(self):
        self._otra_orden(timezone.localdate(), firmada=False)
        ajeno = self.cliente(nombre='Otro SAS', identificacion='901')
        self._otra_orden(timezone.localdate(), cliente=ajeno)

        datos = self.buscar()
        self.assertEqual([i['token'] for i in datos['items']],
                         [f'acta:{self.acta.pk}'])
        self.assertIn(f"#{self.orden.numero_orden}", datos['items'][0]['label'])

    def test_el_apartado_filtra_por_rango_de_fechas(self):
        hoy = timezone.localdate()
        vieja_fecha = hoy - datetime.timedelta(days=40)
        _vieja, acta_vieja = self._otra_orden(vieja_fecha)

        # Solo lo viejo.
        datos = self.buscar(hasta=(hoy - datetime.timedelta(days=30)).isoformat())
        self.assertEqual([i['token'] for i in datos['items']],
                         [f'acta:{acta_vieja.pk}'])
        # Solo lo reciente.
        datos = self.buscar(desde=(hoy - datetime.timedelta(days=5)).isoformat())
        self.assertEqual([i['token'] for i in datos['items']],
                         [f'acta:{self.acta.pk}'])
        # Una fecha rota no revienta: se ignora.
        datos = self.buscar(desde='no-es-fecha')
        self.assertEqual(len(datos['items']), 2)

    def test_el_peso_del_acta_se_estima_sin_generar_el_pdf(self):
        from gestion.views import PESO_ESTIMADO_ACTA, _peso_adjunto
        resuelto = _resolver_adjunto_correo(f'acta:{self.acta.pk}')
        self.assertEqual(_peso_adjunto(resuelto), PESO_ESTIMADO_ACTA)

    def test_el_correo_sale_con_el_pdf_del_acta_recien_generado(self):
        mail.outbox.clear()
        self.client.post(reverse('gestion:crear_envio_correo'), {
            'cliente': self.cli.pk, 'destinatarios': ['cliente@correo.co'],
            'asunto': 'Acta del servicio', 'mensaje': '',
            'adjuntos': [f'acta:{self.acta.pk}'],
        })
        registro = EnvioCorreo.objects.get()
        self.assertEqual(registro.estado, 'ENVIADO')
        nombre, contenido, tipo = mail.outbox[0].attachments[0]
        self.assertIn('Acta de servicio', nombre)
        self.assertEqual(tipo, 'application/pdf')
        self.assertTrue(contenido.startswith(b'%PDF'),
                        "el adjunto debe ser el PDF real, generado al enviar")


class DiagnosticoDeCorreoTests(BaseCRM):
    """
    El comando que dice por qué no salen los correos. No debe reventar ni
    filtrar la contraseña, y tiene que reconocer una configuración incompleta.
    """

    def correr(self, **opciones):
        from io import StringIO
        from django.core.management import call_command
        salida = StringIO()
        call_command('diagnosticar_correo', stdout=salida, stderr=salida, **opciones)
        return salida.getvalue()

    def test_avisa_cuando_la_app_no_esta_configurada_para_enviar(self):
        """En las pruebas el backend es de memoria: debe decirlo, no fallar."""
        salida = self.correr()
        self.assertIn('NO está configurada para enviar por SMTP', salida)
        self.assertIn('EMAIL_HOST', salida)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='mail.ejemplo.com', EMAIL_HOST_USER='x@y.co',
                       EMAIL_HOST_PASSWORD='')
    def test_señala_la_contraseña_vacia(self):
        salida = self.correr()
        self.assertIn('VACÍA', salida)
        self.assertIn('.env', salida)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='mail.ejemplo.com', EMAIL_HOST_USER='x@y.co',
                       EMAIL_HOST_PASSWORD='secreto-que-no-debe-salir')
    def test_nunca_imprime_la_contraseña(self):
        # El DNS se finge: las pruebas no salen a internet (y sin esto tardan
        # lo que tarde el resolutor en rendirse).
        with patch('socket.getaddrinfo', side_effect=socket.gaierror('sin DNS')):
            salida = self.correr()
        self.assertNotIn('secreto-que-no-debe-salir', salida)
        self.assertIn('caracteres', salida, "solo dice cuántos caracteres tiene")

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='servidor.que.no.existe.solmed',
                       EMAIL_HOST_USER='x@y.co', EMAIL_HOST_PASSWORD='clave')
    def test_un_servidor_que_no_resuelve_se_reporta_como_dns(self):
        with patch('socket.getaddrinfo', side_effect=socket.gaierror('sin DNS')):
            salida = self.correr()
        self.assertIn('No resuelve', salida)
        self.assertIn('DNS', salida)

    def _con_red(self, alcanzables):
        """
        Finge la red: `alcanzables` son los hosts que sí contestan. Sirve para
        recrear los tres escenarios que se ven igual desde la aplicación —un
        «time out»— pero que se arreglan de forma distinta.
        """
        def conectar(destino, timeout=None, **kwargs):
            if destino[0] in alcanzables:
                return MagicMock()
            raise socket.timeout('agotado')
        return patch('socket.create_connection', side_effect=conectar)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='mail.ejemplo.com', EMAIL_PORT=465,
                       EMAIL_HOST_USER='x@y.co', EMAIL_HOST_PASSWORD='clave')
    def test_si_no_sale_ni_a_internet_lo_dice_primero(self):
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.2.3.4', 0))]), \
                self._con_red(set()):
            salida = self.correr()
        self.assertIn('time out', salida)
        self.assertIn('no está sacando tráfico a internet', salida)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='mail.ejemplo.com', EMAIL_PORT=465,
                       EMAIL_HOST_USER='x@y.co', EMAIL_HOST_PASSWORD='clave')
    def test_si_ningun_puerto_de_correo_sale_señala_el_bloqueo_de_salida(self):
        """Hay internet, pero ni siquiera se alcanza otro servidor de correo."""
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.2.3.4', 0))]), \
                self._con_red({'google.com'}):
            salida = self.correr()
        self.assertIn('SALIDA', salida, "debe señalar el grupo de seguridad")

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='mail.ejemplo.com', EMAIL_PORT=465,
                       EMAIL_HOST_USER='x@y.co', EMAIL_HOST_PASSWORD='clave')
    def test_si_otro_correo_si_sale_el_problema_es_el_destino(self):
        """La EC2 puede abrir puertos de correo: el que no contesta es el destino."""
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.2.3.4', 0))]), \
                self._con_red({'google.com', 'smtp.gmail.com'}):
            salida = self.correr()
        self.assertIn('el bloqueo no es de la EC2', salida)
        self.assertIn('DNS', salida)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='mail.ejemplo.com', EMAIL_PORT=465,
                       EMAIL_HOST_USER='x@y.co', EMAIL_HOST_PASSWORD='clave')
    def test_si_atiende_en_otro_puerto_dice_como_cambiarlo(self):
        def conectar(destino, timeout=None, **kwargs):
            if destino[1] == 587:
                return MagicMock()
            raise socket.timeout('agotado')
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.2.3.4', 0))]), \
                patch('socket.create_connection', side_effect=conectar):
            salida = self.correr()
        self.assertIn('EMAIL_PORT=587', salida)
        self.assertIn('EMAIL_USE_TLS=True', salida)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                   EMAIL_HOST='mail.ejemplo.com', EMAIL_PORT=465,
                   EMAIL_HOST_USER='x@y.co', EMAIL_HOST_PASSWORD='clave')
class DiagnosticoDeRedDelCorreoTests(BaseCRM):
    """
    `--red` responde la pregunta que el «time out» esconde: ¿el servidor no
    alcanza el correo, o lo está buscando en la dirección equivocada? Las dos
    se ven idénticas desde la aplicación y se arreglan de forma muy distinta,
    así que cada escenario tiene que llevar a su remedio y no al del vecino.
    """
    RUTA = 'gestion.management.commands.diagnosticar_correo.Command._pedir'

    def correr(self, aqui, publicas, alcanzables, mi_ip='3.3.3.3'):
        from io import StringIO
        from django.core.management import call_command

        def pedir(_self, url, cabeceras=None):
            if 'checkip' in url:
                return f"{mi_ip}\n"
            return json.dumps({'Answer': [{'type': 1, 'data': ip} for ip in publicas]})

        def conectar(destino, timeout=None, **kwargs):
            if destino[0] in alcanzables:
                return MagicMock()
            raise socket.timeout('agotado')

        salida = StringIO()
        with patch(self.RUTA, autospec=True, side_effect=pedir), \
                patch('socket.getaddrinfo',
                      return_value=[(2, 1, 6, '', (ip, 0)) for ip in aqui]), \
                patch('socket.create_connection', side_effect=conectar):
            call_command('diagnosticar_correo', '--red', stdout=salida, stderr=salida)
        return salida.getvalue()

    def test_si_resuelve_a_una_ip_muerta_manda_a_corregir_la_resolucion(self):
        """El caso real de ago-2026: el servidor apunta a IPs que no atienden."""
        salida = self.correr(aqui=['9.9.9.9'], publicas=['4.4.4.4'],
                             alcanzables={'4.4.4.4', 'google.com'})
        self.assertIn('No coinciden', salida)
        self.assertIn('/etc/hosts', salida)
        self.assertIn('4.4.4.4  mail.ejemplo.com', salida,
                      "el remedio debe traer la IP que sí contesta, no la muerta")
        self.assertNotIn('habilitar esta IP', salida,
                         "no es bloqueo del hosting: no debe mandar a pedir permisos")

    def test_si_ninguna_ip_responde_pero_hay_internet_apunta_al_hosting(self):
        salida = self.correr(aqui=['4.4.4.4'], publicas=['4.4.4.4'],
                             alcanzables={'google.com'}, mi_ip='54.1.2.3')
        self.assertIn('habilitar esta IP', salida)
        self.assertIn('54.1.2.3', salida, "sin la IP pública el hosting no puede ayudar")
        self.assertNotIn('/etc/hosts', salida)

    def test_sin_internet_no_culpa_al_correo(self):
        salida = self.correr(aqui=['4.4.4.4'], publicas=['4.4.4.4'], alcanzables=set())
        self.assertIn('no está saliendo a internet', salida)
        self.assertNotIn('habilitar esta IP', salida)

    def test_cuando_la_red_esta_bien_manda_a_revisar_las_credenciales(self):
        salida = self.correr(aqui=['4.4.4.4'], publicas=['4.4.4.4'],
                             alcanzables={'4.4.4.4', 'google.com'})
        self.assertIn('La red está bien', salida)
        self.assertIn('credenciales', salida)

    def test_no_revienta_si_no_se_puede_consultar_el_dns_publico(self):
        """Un diagnóstico que se cae en el servidor no diagnostica nada."""
        from io import StringIO
        from django.core.management import call_command
        salida = StringIO()
        with patch(self.RUTA, autospec=True, return_value=None), \
                patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('4.4.4.4', 0))]), \
                patch('socket.create_connection', side_effect=socket.timeout('agotado')):
            call_command('diagnosticar_correo', '--red', stdout=salida, stderr=salida)
        self.assertIn('no se pudo consultar', salida.getvalue())

    def test_no_imprime_la_contraseña(self):
        with override_settings(EMAIL_HOST_PASSWORD='secreto-que-no-debe-salir'):
            salida = self.correr(aqui=['4.4.4.4'], publicas=['4.4.4.4'],
                                 alcanzables={'4.4.4.4', 'google.com'})
        self.assertNotIn('secreto-que-no-debe-salir', salida)


# ============================================================
#  CONFIGURACIÓN Y PUERTAS DE ENTRADA
# ============================================================
class ConfiguracionYAccesoTests(BaseCRM):

    # Páginas que a propósito se abren SIN iniciar sesión.
    PUBLICAS = {
        'gestion:encuesta_publica',       # el cliente firma con su token
        'gestion:acceso_ayudante',        # el ayudante entra con su token
    }

    def test_ninguna_pantalla_nueva_queda_abierta_sin_querer(self):
        """
        Barrido: toda URL de la app sin parámetros debe exigir sesión, salvo la
        lista blanca de arriba. Si alguien agrega una vista sin su mixin, esta
        prueba lo detecta.
        """
        from gestion.urls import urlpatterns
        abiertas = []
        for patron in urlpatterns:
            nombre = f"gestion:{patron.name}"
            if patron.pattern.regex.groups:      # necesita argumentos: se omite
                continue
            if nombre in self.PUBLICAS:
                continue
            respuesta = self.client.get(reverse(nombre))
            if respuesta.status_code == 200:
                abiertas.append(nombre)
        self.assertEqual(abiertas, [])

    def test_el_modulo_de_demostracion_ya_no_existe(self):
        """Se eliminó (ago-2026): abría pantallas del sistema sin iniciar sesión."""
        from django.urls import NoReverseMatch
        for nombre in ('gestion:demo_orden_conductor', 'gestion:demo_conductor_datos',
                       'gestion:demo_conductor_cierre', 'gestion:demo_conductor_qr',
                       'gestion:demo_conductor_encuesta', 'gestion:demo_encuesta_cliente',
                       'gestion:demo_conductor_reiniciar'):
            with self.subTest(url=nombre):
                with self.assertRaises(NoReverseMatch):
                    reverse(nombre)
        for ruta in ('/app/demo/orden-conductor/', '/app/demo/encuesta-cliente/'):
            with self.subTest(ruta=ruta):
                self.assertEqual(self.client.get(ruta).status_code, 404)

    def test_los_roles_del_sistema_se_crean_solos(self):
        esperados = {'Administradores', 'Asesores', 'Conductores', 'Ayudantes',
                     'Planificadores', 'Talento Humano', 'Director Técnico',
                     'SISO', 'Soldador - Armador', 'Auxiliares Administrativas',
                     'Administrativo'}
        existentes = set(Group.objects.values_list('name', flat=True))
        self.assertTrue(esperados.issubset(existentes))

    def test_los_numeros_de_orden_no_llevan_separador_de_miles(self):
        from django.conf import settings
        self.assertFalse(settings.USE_THOUSAND_SEPARATOR,
                         "con separador el número de orden se pinta '#22.207'")

    def test_la_zona_horaria_es_la_de_bogota(self):
        from django.conf import settings
        self.assertEqual(settings.TIME_ZONE, 'America/Bogota')
        self.assertEqual(settings.LANGUAGE_CODE, 'es-co')

    def test_las_fechas_del_dia_se_calculan_en_hora_local(self):
        """
        `timezone.now().date()` daba el día en UTC: de noche adelantaba la fecha
        en Bogotá y le escondía al conductor los recorridos de hoy.
        """
        fuente = open(os.path.join('gestion', 'views.py'), encoding='utf-8').read()
        self.assertNotIn('timezone.now().date()', fuente)

    def test_una_cuenta_inactiva_no_puede_entrar(self):
        ayudante = self.persona('ayudante', 'Ayudantes')
        ayudante.is_active = False
        ayudante.save()
        self.assertFalse(self.client.login(username=ayudante.username, password=CLAVE))


# ============================================================
#  EXPEDIENTE DE LA ORDEN: GESTIÓN COMPLETA LO QUE FALTA
# ============================================================
class FotosAyudantesTests(BaseCRM):
    """
    Las fotos de los ayudantes se ven sin abrir cada orden (oct-2026, pedido
    de la clienta): en la hoja de vida de cada ayudante y en la pantalla
    general «Fotos de ayudantes». Solo gestión: Talento Humano no las ve.
    """

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.segundo = self.persona('segundo', 'Ayudantes', 'Pedro', 'Mora')
        self.cuadrilla = self.programacion.cuadrillas.get()
        self.cuadrilla.ayudante = self.ayudante
        self.cuadrilla.ayudante2 = self.segundo
        self.cuadrilla.ayudante_novedad = 'INICIA_CLIENTE'
        self.cuadrilla.save()
        self.foto = FotoAyudante.objects.create(
            cuadrilla=self.cuadrilla, slot=1, novedad='INICIA_CLIENTE', archivo=imagen('llegada.png'))
        self.foto2 = FotoAyudante.objects.create(
            cuadrilla=self.cuadrilla, slot=2, novedad='TERMINA_CLIENTE', archivo=imagen('salida.png'))
        self.galeria = reverse('gestion:fotos_ayudantes')
        self.entrar(self.asesor)

    def ficha(self, persona, consulta=''):
        return self.client.get(reverse('gestion:ficha_persona', args=[persona.pk]) + consulta)

    def test_la_hoja_de_vida_muestra_las_fotos_que_subio_esa_persona(self):
        respuesta = self.ficha(self.ayudante)
        self.assertContains(respuesta, 'Fotos de la operación')
        self.assertContains(respuesta, f'Orden #{self.orden.numero_orden}')
        self.assertContains(respuesta, 'Inicia turno donde el cliente')
        self.assertNotContains(respuesta, 'Termina turno donde el cliente', msg_prefix="la del segundo ayudante no")
        self.assertContains(respuesta, self.foto.archivo.url)
        self.assertEqual(respuesta.context['fotos']['n'], 1)
        # El segundo ayudante ve la suya, atribuida por su puesto en la cuadrilla.
        respuesta = self.ficha(self.segundo)
        self.assertContains(respuesta, 'Termina turno donde el cliente')
        self.assertNotContains(respuesta, 'Inicia turno donde el cliente')

    def test_sin_fotos_la_hoja_de_vida_no_muestra_la_seccion(self):
        otro = self.persona('otro', 'Ayudantes', 'Nadie', 'Sube')
        respuesta = self.ficha(otro)
        self.assertNotContains(respuesta, 'Fotos de la operación')
        self.assertIsNone(respuesta.context['fotos'])

    def test_la_hoja_de_vida_va_por_meses(self):
        hoy = timezone.localdate()
        respuesta = self.ficha(self.ayudante)
        self.assertEqual(respuesta.context['fotos']['mes'], hoy.strftime('%Y-%m'), "arranca en el último mes con fotos")
        otro_mes = (hoy.replace(day=1) - datetime.timedelta(days=1)).strftime('%Y-%m')
        respuesta = self.ficha(self.ayudante, f'?mes={otro_mes}')
        self.assertEqual(respuesta.context['fotos']['n'], 0)
        self.assertContains(respuesta, 'No subió fotos este mes')
        respuesta = self.ficha(self.ayudante, '?mes=basura')
        self.assertEqual(respuesta.context['fotos']['n'], 1)

    def test_talento_humano_no_ve_las_fotos_en_la_hoja_de_vida(self):
        th = self.persona('th', 'Talento Humano', 'Tere', 'Humana')
        self.entrar(th)
        respuesta = self.ficha(self.ayudante)
        self.assertEqual(respuesta.status_code, 200)
        self.assertNotContains(respuesta, 'Fotos de la operación')
        self.assertNotContains(respuesta, 'Fotos de ayudantes', msg_prefix="ni el menú")

    def test_la_pantalla_general_es_de_gestion(self):
        self.assertEqual(self.client.get(self.galeria).status_code, 200)
        self.assertContains(self.client.get(self.galeria), 'Fotos de ayudantes')
        for persona in (self.conductor, self.persona('th2', 'Talento Humano', 'Tere', 'Humana')):
            self.entrar(persona)
            self.assertEqual(self.client.get(self.galeria).status_code, 403)

    def test_la_pantalla_general_lista_por_dia_con_persona_orden_y_novedad(self):
        respuesta = self.client.get(self.galeria)
        contenido = respuesta.content.decode()
        self.assertEqual(respuesta.context['n_fotos'], 2)
        self.assertEqual(len(respuesta.context['dias']), 1)
        self.assertIn('Luis Gómez', contenido)
        self.assertIn('Pedro Mora', contenido)
        self.assertIn(f'Orden #{self.orden.numero_orden}', contenido)
        self.assertIn('Inicia turno donde el cliente', contenido)
        self.assertIn('Termina turno donde el cliente', contenido)
        self.assertIn(self.cuadrilla.vehiculo.placa, contenido)
        self.assertIn(self.foto.archivo.url, contenido)

    def test_los_filtros_de_la_pantalla_general(self):
        def n(consulta):
            return self.client.get(self.galeria + consulta).context['n_fotos']

        self.assertEqual(n(f'?persona={self.ayudante.pk}'), 1)
        self.assertEqual(n(f'?persona={self.segundo.pk}'), 1)
        self.assertEqual(n(f'?persona={self.conductor.pk}'), 0)
        self.assertEqual(n('?novedad=TERMINA_CLIENTE'), 1)
        self.assertEqual(n('?novedad=INVENTADA'), 2, "una novedad desconocida no filtra")
        self.assertEqual(n('?cliente=Transportes'), 2)
        self.assertEqual(n('?cliente=nadie'), 0)
        manana = timezone.localdate() + datetime.timedelta(days=1)
        self.assertEqual(n(f'?desde={manana.isoformat()}'), 0)
        hace_mucho = timezone.localdate() - datetime.timedelta(days=400)
        self.assertEqual(n(f'?hasta={hace_mucho.isoformat()}'), 0)
        respuesta = self.client.get(self.galeria + f'?desde={manana.isoformat()}')
        self.assertContains(respuesta, 'Ningún ayudante subió fotos')

    def test_el_menu_de_gestion_lleva_a_la_pantalla(self):
        self.assertContains(self.client.get(reverse('gestion:lista_ordenes')), self.galeria)


class ExpedienteDeLaOrdenTests(BaseCRM):
    """El asesor puede cerrar el servicio aunque el conductor o el ayudante no puedan."""

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.cuadrilla = self.programacion.cuadrillas.get()
        self.cuadrilla.ayudante = self.ayudante
        self.cuadrilla.ayudante_novedad = 'INICIA_CLIENTE'
        self.cuadrilla.save()
        self.recorrido.ayudante = self.ayudante
        self.recorrido.save()
        self.url = reverse('gestion:detalle_orden', args=[self.orden.pk])
        self.entrar(self.asesor)

    def test_el_asesor_sube_el_tiquete_de_bascula_que_falta(self):
        self.orden.bascula = 'PESAN'
        self.orden.save()
        self.client.post(self.url, {'submit_bascula': '1',
                                    'bascula_adjunto': imagen('tiquete.png')})
        self.orden.refresh_from_db()
        self.assertTrue(self.orden.bascula_adjunto.name)

    def test_el_asesor_sube_las_fotos_pendientes_del_ayudante(self):
        self.client.post(self.url, {
            'submit_foto_ayudante': '1', 'cuadrilla': self.cuadrilla.pk,
            'slot': '1', 'novedad': 'INICIA_CLIENTE',
            'fotos_ayudante': [imagen('llegada.png')]})
        foto = FotoAyudante.objects.get()
        self.assertEqual(foto.persona, self.ayudante)

    def test_no_se_cargan_fotos_de_novedades_que_nadie_pidio(self):
        self.client.post(self.url, {
            'submit_foto_ayudante': '1', 'cuadrilla': self.cuadrilla.pk,
            'slot': '1', 'novedad': 'TERMINA_CLIENTE',
            'fotos_ayudante': [imagen('otra.png')]})
        self.assertFalse(FotoAyudante.objects.exists())

    def test_el_asesor_quita_la_foto_del_ayudante_y_vuelve_a_quedar_pendiente(self):
        foto = FotoAyudante.objects.create(cuadrilla=self.cuadrilla, slot=1, novedad='INICIA_CLIENTE',
                                           archivo=imagen('llegada.png'))
        ruta = foto.archivo.name
        pagina = self.client.get(self.url)
        self.assertContains(pagina, 'name="submit_quitar_foto_ayudante"')
        self.assertNotContains(pagina, 'name="submit_foto_ayudante"')
        respuesta = self.client.post(self.url, {'submit_quitar_foto_ayudante': '1', 'foto': foto.pk},
                                     follow=True)
        self.assertContains(respuesta, 'Foto del ayudante quitada (Inicia turno donde el cliente).')
        self.assertFalse(FotoAyudante.objects.exists())
        self.assertFalse(foto.archivo.storage.exists(ruta))
        # La novedad vuelve a pedirse: se puede cargar otra.
        self.assertContains(respuesta, 'name="submit_foto_ayudante"')

    def test_no_se_quita_la_foto_de_un_ayudante_de_otra_orden(self):
        conductor = self.persona('conductor9', 'Conductores', 'Beto', 'Cruz')
        self.con_ss(conductor)
        otra = type(self).programacion(  # self.programacion es la del escenario
            cliente=self.cliente(nombre='Otro cliente', identificacion='900999-9'),
            conductor=conductor, vehiculo=self.vehiculo(placa='ZZZ999'),
            ayudante=self.persona('ayu9', 'Ayudantes', 'Cris', 'Mora'))
        otra.convertir_en_orden(self.asesor)
        ajena = FotoAyudante.objects.create(cuadrilla=otra.cuadrillas.get(), slot=1,
                                            novedad='INICIA_CLIENTE', archivo=imagen('x.png'))
        respuesta = self.client.post(self.url, {'submit_quitar_foto_ayudante': '1', 'foto': ajena.pk},
                                     follow=True)
        self.assertContains(respuesta, 'Esa foto no es de esta orden.')
        self.assertTrue(FotoAyudante.objects.filter(pk=ajena.pk).exists())

    def test_el_conductor_no_quita_la_foto_del_ayudante(self):
        foto = FotoAyudante.objects.create(cuadrilla=self.cuadrilla, slot=1, novedad='INICIA_CLIENTE',
                                           archivo=imagen('llegada.png'))
        self.entrar(self.conductor)
        respuesta = self.client.post(self.url, {'submit_quitar_foto_ayudante': '1', 'foto': foto.pk})
        self.assertEqual(respuesta.status_code, 403)
        self.assertTrue(FotoAyudante.objects.filter(pk=foto.pk).exists())

    def test_el_asesor_sube_las_fotos_aunque_el_enlace_del_ayudante_ya_vencio(self):
        vencida = ProgramacionCuadrilla.DIAS_VIGENCIA_ACCESO + 5
        self.programacion.fecha = timezone.localdate() - datetime.timedelta(days=vencida)
        self.programacion.save()
        self.client.post(self.url, {
            'submit_foto_ayudante': '1', 'cuadrilla': self.cuadrilla.pk,
            'slot': '1', 'novedad': 'INICIA_CLIENTE',
            'fotos_ayudante': [imagen('tarde.png')]})
        self.assertTrue(FotoAyudante.objects.exists())

    def test_reenviar_el_correo_al_conductor_del_recorrido(self):
        mail.outbox.clear()
        self.client.post(self.url, {'submit_reenviar_conductor': '1',
                                    'recorrido': self.recorrido.pk})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.conductor.email])

    def test_el_correo_se_le_manda_al_conductor_nuevo_si_lo_cambiaron(self):
        nuevo = self.persona('conductor2', 'Conductores', 'Diana', 'Lopez')
        self.recorrido.conductor = nuevo
        self.recorrido.save()
        mail.outbox.clear()
        self.client.post(self.url, {'submit_reenviar_conductor': '1',
                                    'recorrido': self.recorrido.pk})
        self.assertEqual(mail.outbox[0].to, [nuevo.email])

    def test_sin_correo_registrado_no_se_reenvia_nada(self):
        self.conductor.email = ''
        self.conductor.save()
        mail.outbox.clear()
        self.client.post(self.url, {'submit_reenviar_conductor': '1',
                                    'recorrido': self.recorrido.pk})
        self.assertEqual(len(mail.outbox), 0)

    def test_reenviar_al_ayudante_le_manda_su_enlace_con_token(self):
        mail.outbox.clear()
        self.client.post(self.url, {'submit_reenviar_ayudante': '1',
                                    'cuadrilla': self.cuadrilla.pk, 'slot': '1'})
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        cuerpo = correo.body + ' '.join(str(a) for a, _ in correo.alternatives)
        self.assertEqual(correo.to, [self.ayudante.email])
        self.assertIn(str(self.cuadrilla.token_ayudante), cuerpo)
        self.assertNotIn(self.cli.nombre, cuerpo, "al ayudante no le llega el cliente")

    def test_el_expediente_muestra_el_correo_de_cada_ayudante_con_su_boton(self):
        """El mismo aviso del conductor, ahora también por cada ayudante."""
        segundo = self.persona('ayudante2', 'Ayudantes', 'Iván', 'Mora')
        self.cuadrilla.ayudante2 = segundo
        self.cuadrilla.save()
        respuesta = self.client.get(self.url)
        contenido = respuesta.content.decode()
        self.assertIn(self.ayudante.email, contenido)
        self.assertIn(segundo.email, contenido)
        self.assertEqual(contenido.count('Reenviar correo al ayudante'), 2)

    def test_reenviar_al_ayudante_sirve_aunque_no_tenga_fotos_pendientes(self):
        """Antes el botón solo existía mientras faltaran fotos."""
        self.cuadrilla.ayudante_novedad = ''   # sin novedades: nada de fotos
        self.cuadrilla.save()
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, 'Reenviar correo al ayudante')

        mail.outbox.clear()
        self.client.post(self.url, {'submit_reenviar_ayudante': '1',
                                    'cuadrilla': self.cuadrilla.pk, 'slot': '1'})
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        cuerpo = correo.body + ' '.join(str(a) for a, _ in correo.alternatives)
        self.assertEqual(correo.to, [self.ayudante.email])
        self.assertIn(str(self.cuadrilla.token_ayudante), cuerpo)

    def test_un_ayudante_sin_correo_ofrece_registrarselo(self):
        self.ayudante.email = ''
        self.ayudante.save()
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, 'no tiene correo registrado')
        self.assertContains(
            respuesta,
            reverse('gestion:editar_cuenta_persona', args=[self.ayudante.pk]))

    def test_sin_ayudantes_no_salen_filas_de_aviso_de_ayudante(self):
        self.cuadrilla.ayudante = None
        self.cuadrilla.save()
        self.recorrido.ayudante = None
        self.recorrido.save()
        self.assertNotContains(self.client.get(self.url),
                               'Reenviar correo al ayudante')

    def test_se_adjuntan_documentos_a_la_orden(self):
        self.client.post(self.url, {'submit_documento': '1',
                                    'archivo': archivo('anexo.pdf'),
                                    'descripcion': 'Anexo del servicio'})
        self.assertEqual(self.orden.documentos.count(), 1)

    def test_el_expediente_muestra_el_acta_y_sus_pendientes(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context['orden'], self.orden)


# ============================================================
#  PUERTAS QUE DEBEN SEGUIR CERRADAS
# ============================================================
class PuertasCerradasTests(BaseCRM):
    """Decisiones del negocio que se pierden fácil al tocar el código."""

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)

    def test_no_existe_una_via_para_crear_ordenes_a_mano(self):
        from django.urls import NoReverseMatch
        for nombre in ('gestion:crear_orden', 'gestion:nueva_orden',
                       'gestion:agregar_recorrido'):
            with self.subTest(url=nombre):
                with self.assertRaises(NoReverseMatch):
                    reverse(nombre)

    def test_el_expediente_de_la_orden_no_agrega_recorridos(self):
        self.entrar(self.asesor)
        antes = Recorrido.objects.count()
        self.client.post(reverse('gestion:detalle_orden', args=[self.orden.pk]), {
            'submit_recorrido': '1', 'vehiculo': self.camion.pk,
            'conductor': self.conductor.pk,
            'fecha_recorrido': timezone.localdate().isoformat(),
        })
        self.assertEqual(Recorrido.objects.count(), antes)

    def test_un_doble_envio_del_asistente_no_duplica_el_acta(self):
        self.entrar(self.conductor)
        url = reverse('gestion:firmar_manifiesto_step',
                      args=[self.recorrido.pk, 'paso3'])
        datos = {'tiempo_inicio_operativo': '07:00', 'tiempo_final_operativo': '11:00',
                 'hora_salida_solmed': '', 'hora_llegada_empresa': '',
                 'hora_llegada_disposicion': '', 'hora_llegada_solmed': '',
                 'tiempo_llegada_disposicion': '', 'tiempo_salida_disposicion': ''}
        self.client.post(url, datos)
        self.client.post(url, datos)
        self.assertEqual(Manifiesto.objects.filter(recorrido=self.recorrido).count(), 1)

    def test_un_paso_inventado_del_asistente_no_hace_nada(self):
        self.entrar(self.conductor)
        respuesta = self.client.get(reverse('gestion:firmar_manifiesto_step',
                                            args=[self.recorrido.pk, 'paso9']))
        self.assertEqual(respuesta.status_code, 302)
        self.assertFalse(Manifiesto.objects.exists())

    def test_un_cliente_con_ordenes_no_se_puede_eliminar(self):
        admin = self.persona('admin', 'Administradores')
        self.entrar(admin)
        self.client.post(reverse('gestion:eliminar_cliente', args=[self.cli.pk]))
        self.assertTrue(Cliente.objects.filter(pk=self.cli.pk).exists())

    def test_un_cliente_sin_movimientos_si_se_elimina(self):
        admin = self.persona('admin', 'Administradores')
        nuevo = self.cliente('Cliente sin uso', identificacion='800-31')
        self.entrar(admin)
        self.client.post(reverse('gestion:eliminar_cliente', args=[nuevo.pk]))
        self.assertFalse(Cliente.objects.filter(pk=nuevo.pk).exists())

    def test_una_persona_que_ya_prestó_servicios_no_se_elimina(self):
        admin = self.persona('admin', 'Administradores')
        self.entrar(admin)
        self.client.post(reverse('gestion:eliminar_persona', args=[self.conductor.pk]))
        self.assertTrue(User.objects.filter(pk=self.conductor.pk).exists())

    def test_nadie_elimina_su_propia_cuenta_ni_la_de_un_superadministrador(self):
        admin = self.persona('admin', 'Administradores')
        root = self.persona('root', superusuario=True)
        self.entrar(admin)
        self.client.post(reverse('gestion:eliminar_persona', args=[admin.pk]))
        self.client.post(reverse('gestion:eliminar_persona', args=[root.pk]))
        self.assertTrue(User.objects.filter(pk=admin.pk).exists())
        self.assertTrue(User.objects.filter(pk=root.pk).exists())


# ============================================================
#  HISTORIAL DE SEGURIDAD SOCIAL
# ============================================================
class HistorialSeguridadSocialTests(BaseCRM):

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.entrar(self.asesor)
        self.url = reverse('gestion:historial_seguridad_social',
                           args=[self.conductor.pk])

    def test_lista_todas_las_cargas_con_su_estado(self):
        hoy = timezone.localdate()
        DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=hoy - datetime.timedelta(days=40))
        DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=hoy + datetime.timedelta(days=20))
        DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='CEDULA', archivo=archivo())

        contexto = self.client.get(self.url).context
        self.assertEqual(contexto['total'], 2, "solo la seguridad social")
        self.assertTrue(contexto['al_dia'])
        self.assertEqual(sum(1 for r in contexto['registros'] if r['vigente']), 1)

    def test_sin_ninguna_vigente_avisa_que_no_esta_al_dia(self):
        DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() - datetime.timedelta(days=1))
        self.assertFalse(self.client.get(self.url).context['al_dia'])

    def test_borrar_una_carga_devuelve_al_historial(self):
        con_todos_los_documentos(self.asesor)
        documento = DocumentoPersonal.objects.create(
            usuario=self.conductor, tipo='SEGURIDAD_SOCIAL', archivo=archivo(),
            fecha_vencimiento=timezone.localdate() + datetime.timedelta(days=10))
        respuesta = self.client.post(
            reverse('gestion:eliminar_documento_personal', args=[documento.pk]),
            {'origen': 'seguridad_social'})
        self.assertRedirects(respuesta, self.url)
        self.assertFalse(DocumentoPersonal.objects.filter(pk=documento.pk).exists())


# ============================================================
#  EL TABLERO: SOLO ADMINISTRADORES (decisión del usuario, ago-2026)
# ============================================================
class TableroSoloAdministradoresTests(BaseCRM):
    """
    El tablero resume TODO el negocio (cobranza, top de clientes, agenda con
    clientes y placas). Lo ven el superusuario y el rol 'Administradores', y
    NADIE más: da igual el método, la URL escrita a mano o el rol que se tenga.
    """

    # Todos los roles del sistema que NO deben ver el tablero.
    ROLES_SIN_ACCESO = [
        'Asesores', 'Planificadores', 'Conductores', 'Talento Humano',
        'Director Técnico', 'SISO', 'Soldador - Armador',
        'Auxiliares Administrativas', 'Administrativo', 'Ayudantes',
    ]

    def setUp(self):
        self.url = reverse('gestion:dashboard')

    def test_el_superusuario_y_el_administrador_si_entran(self):
        for username, rol, superusuario in (('root', None, True),
                                            ('admin', 'Administradores', False)):
            with self.subTest(usuario=username):
                self.entrar(self.persona(username, rol, superusuario=superusuario))
                self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_ningun_otro_rol_entra_ni_escribiendo_la_url(self):
        for i, rol in enumerate(self.ROLES_SIN_ACCESO):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'usuario{i}', rol))
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self.client.get('/app/').status_code, 403)

    def test_un_usuario_sin_rol_tampoco_entra(self):
        self.entrar(self.persona('suelto'))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_tener_varios_roles_no_abre_la_puerta(self):
        persona = self.persona('asesor_plani', 'Asesores')
        persona.groups.add(self.grupo('Planificadores'), self.grupo('Talento Humano'))
        self.entrar(persona)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_sin_iniciar_sesion_va_al_login_y_no_ve_nada(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn('/login/', respuesta.url)
        self.assertNotContains(self.client.get(self.url, follow=True),
                               'Cobranza', status_code=200)

    def test_el_bloqueo_no_depende_del_metodo(self):
        self.entrar(self.persona('asesor', 'Asesores'))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {}).status_code, 403)
        self.assertEqual(self.client.head(self.url).status_code, 403)
        self.assertEqual(self.client.options(self.url).status_code, 403)

    def test_al_iniciar_sesion_nadie_mas_aterriza_en_el_tablero(self):
        destinos = {
            'Asesores': reverse('gestion:lista_ordenes'),
            'Planificadores': reverse('gestion:planificacion'),
            'Conductores': reverse('gestion:dashboard_conductor'),
            'Talento Humano': reverse('gestion:lista_personal'),
            'SISO': reverse('gestion:pesv'),
            'Director Técnico': reverse('gestion:sin_acceso'),
        }
        for i, (rol, destino) in enumerate(destinos.items()):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'aterriza{i}', rol))
                # Ni por la raíz del sitio ni por el redirector del login.
                for entrada in ('/', reverse('gestion:dashboard_redirect')):
                    respuesta = self.client.get(entrada, follow=True)
                    recorrido = [url for url, _codigo in respuesta.redirect_chain]
                    self.assertEqual(recorrido[-1], destino)
                    self.assertNotIn(self.url, recorrido)

    def test_el_administrador_si_aterriza_en_el_tablero(self):
        self.entrar(self.persona('admin', 'Administradores'))
        respuesta = self.client.get('/', follow=True)
        self.assertEqual(respuesta.redirect_chain[-1][0], self.url)
        self.assertEqual(respuesta.status_code, 200)

    def test_el_menu_solo_le_ofrece_el_tablero_al_administrador(self):
        self.entrar(self.persona('admin', 'Administradores'))
        self.assertContains(self.client.get(self.url), 'Tablero')

        self.entrar(self.persona('asesor', 'Asesores'))
        self.assertNotContains(self.client.get(reverse('gestion:lista_ordenes')),
                               'Tablero')

    def test_las_cifras_del_tablero_no_se_filtran_por_otra_pantalla(self):
        """Ninguna otra vista publica la plantilla del tablero."""
        fuente = open(os.path.join('gestion', 'views.py'), encoding='utf-8').read()
        self.assertEqual(fuente.count("'gestion/dashboard.html'"), 1)


# ============================================================
#  CLIENTES, ÓRDENES, PROGRAMACIÓN Y VEHÍCULOS: SOLO GESTIÓN
#  (decisión del usuario, ago-2026)
# ============================================================
class HistoricoDelClienteTests(BaseCRM):
    """
    La pantalla "ver histórico" del expediente del cliente: todas sus órdenes
    de un año, con la regleta que filtra por mes. Solo gestión la ve (eso lo
    barre SoloGestionVeLaOperacionTests, que la incluye en sus pantallas).
    """

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.entrar(self.asesor)

    def _orden_en(self, fecha, cliente=None):
        # OJO: servicio_completo() puso la clave 'programacion' en self, así
        # que el helper se llama por la CLASE (el tropiezo ya documentado).
        nueva = BaseCRM.programacion(
            cliente=cliente or self.cli, conductor=self.conductor,
            vehiculo=self.camion, fecha=fecha)
        return nueva.convertir_en_orden(self.asesor)

    def url(self, cliente=None, **filtros):
        base = reverse('gestion:historico_cliente', args=[(cliente or self.cli).pk])
        return base, filtros

    def test_muestra_el_anio_actual_con_todas_sus_ordenes(self):
        base, _ = self.url()
        contexto = self.client.get(base).context
        self.assertEqual(contexto['anio'], timezone.localdate().year)
        self.assertEqual(len(contexto['ordenes']), 1)

    def test_filtra_por_mes(self):
        hoy = timezone.localdate()
        otro_mes = (hoy.replace(day=1) - datetime.timedelta(days=1))  # mes pasado
        vieja = self._orden_en(otro_mes)
        base, _ = self.url()
        contexto = self.client.get(base, {'anio': otro_mes.year,
                                          'mes': otro_mes.month}).context
        ordenes = [o.pk for o in contexto['ordenes']]
        self.assertIn(vieja.pk, ordenes)
        if otro_mes.year == hoy.year:
            self.assertNotIn(self.orden.pk, ordenes,
                             "la del mes actual no sale al filtrar otro mes")

    def test_la_regleta_cuenta_las_ordenes_de_cada_mes(self):
        hoy = timezone.localdate()
        self._orden_en(hoy)          # segunda orden del mes actual
        base, _ = self.url()
        contexto = self.client.get(base).context
        del_mes = [m for m in contexto['meses'] if m['numero'] == hoy.month][0]
        self.assertEqual(del_mes['total'], 2)
        self.assertEqual(contexto['total_anio'],
                         sum(m['total'] for m in contexto['meses']))

    def test_no_mezcla_ordenes_de_otro_cliente(self):
        ajeno = self.cliente(nombre='Otro SAS', identificacion='901')
        ajena = self._orden_en(timezone.localdate(), cliente=ajeno)
        base, _ = self.url()
        contexto = self.client.get(base).context
        self.assertNotIn(ajena.pk, [o.pk for o in contexto['ordenes']])

    def test_un_mes_invalido_no_revienta(self):
        base, _ = self.url()
        for malo in ('99', 'abc', '0'):
            with self.subTest(mes=malo):
                respuesta = self.client.get(base, {'mes': malo})
                self.assertEqual(respuesta.status_code, 200)

    def test_el_expediente_enlaza_al_historico(self):
        respuesta = self.client.get(
            reverse('gestion:ficha_cliente', args=[self.cli.pk]))
        self.assertIn(reverse('gestion:historico_cliente', args=[self.cli.pk]),
                      respuesta.content.decode())


class SoloGestionVeLaOperacionTests(BaseCRM):
    """
    La información del negocio —quién es el cliente, qué se le prestó, con qué
    camión y cuándo— es de superusuario, Administradores y Asesores. Ningún
    otro rol la ve, ni escribiendo la URL. Excepciones deliberadas: el
    CONDUCTOR ve SU servicio (sin datos del cliente) y el PLANIFICADOR conserva
    su tablero de planificación.
    """

    def setUp(self):
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.admin = self.persona('admin', 'Administradores')
        self.root = self.persona('root', superusuario=True)
        self.planificador = self.persona('plani', 'Planificadores')
        self.talento = self.persona('talento', 'Talento Humano')
        self.siso = self.persona('siso', 'SISO')
        Manifiesto.objects.create(recorrido=self.recorrido,
                                  tiempo_inicio_operativo=datetime.time(7, 0))
        con_todos_los_vehiculos(self.asesor)

    def pantallas(self):
        """Todo lo que expone clientes, órdenes, programación o vehículos."""
        return {
            'clientes': reverse('gestion:lista_clientes'),
            'cliente nuevo': reverse('gestion:crear_cliente'),
            'expediente del cliente': reverse('gestion:ficha_cliente', args=[self.cli.pk]),
            'histórico del cliente': reverse('gestion:historico_cliente', args=[self.cli.pk]),
            'órdenes': reverse('gestion:lista_ordenes'),
            'expediente de la orden': reverse('gestion:detalle_orden', args=[self.orden.pk]),
            'editar la orden': reverse('gestion:actualizar_orden', args=[self.orden.pk]),
            'editar el recorrido': reverse('gestion:editar_recorrido', args=[self.recorrido.pk]),
            'acta en formato': reverse('gestion:acta_formato', args=[self.recorrido.pk]),
            'acta en PDF': reverse('gestion:acta_pdf', args=[self.recorrido.pk]),
            'programaciones': reverse('gestion:lista_programaciones'),
            'programación nueva': reverse('gestion:crear_programacion'),
            'vehículos': reverse('gestion:lista_vehiculos'),
            'expediente del vehículo': reverse('gestion:detalle_vehiculo', args=[self.camion.pk]),
            'vehículo nuevo': reverse('gestion:crear_vehiculo'),
            'calendario': reverse('gestion:calendario'),
        }

    def test_gestion_si_ve_todo(self):
        for usuario in (self.root, self.admin, self.asesor):
            self.entrar(usuario)
            for nombre, url in self.pantallas().items():
                with self.subTest(usuario=usuario.username, pantalla=nombre):
                    self.assertEqual(self.client.get(url).status_code, 200)

    def test_ningun_otro_rol_la_ve_ni_escribiendo_la_url(self):
        for usuario in (self.planificador, self.talento, self.siso, self.conductor):
            self.entrar(usuario)
            for nombre, url in self.pantallas().items():
                with self.subTest(usuario=usuario.username, pantalla=nombre):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_sin_iniciar_sesion_nada_de_esto_se_abre(self):
        for nombre, url in self.pantallas().items():
            with self.subTest(pantalla=nombre):
                respuesta = self.client.get(url)
                self.assertEqual(respuesta.status_code, 302)
                self.assertIn('/login/', respuesta.url)

    def test_tampoco_pueden_modificar_nada_por_post(self):
        acciones = {
            reverse('gestion:eliminar_recorrido', args=[self.recorrido.pk]): {},
            reverse('gestion:actualizar_orden', args=[self.orden.pk]): {},
            reverse('gestion:crear_programacion'): {},
            reverse('gestion:crear_vehiculo'): {'placa': 'COL999', 'marca': 'X',
                                                'modelo': '2020', 'capacidad': '1',
                                                'estado': 'OPERATIVO'},
        }
        for usuario in (self.planificador, self.siso, self.conductor, self.talento):
            self.entrar(usuario)
            for url, datos in acciones.items():
                with self.subTest(usuario=usuario.username, url=url):
                    self.assertEqual(self.client.post(url, datos).status_code, 403)
        self.assertFalse(Vehiculo.objects.filter(placa='COL999').exists())
        self.assertTrue(Recorrido.objects.filter(pk=self.recorrido.pk).exists())

    def test_el_pdf_de_la_encuesta_de_cierre_tampoco_se_reparte(self):
        """Lleva el número de orden y el nombre del cliente."""
        EncuestaConductor.objects.create(
            recorrido=self.recorrido, presento_fatiga='NO',
            realizo_pausas_activas='SI', molestias_fisicas='NO',
            tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo='NO')
        url = reverse('gestion:encuesta_conductor_pdf', args=[self.recorrido.pk])

        # La SISO sí lo baja desde su carpeta del PESV (oct-2026); el conductor
        # ya no (solo ve sus respuestas en pantalla).
        for usuario in (self.root, self.admin, self.asesor, self.siso):
            with self.subTest(usuario=usuario.username):
                self.entrar(usuario)
                self.assertEqual(self.client.get(url).status_code, 200)

        for usuario in (self.planificador, self.talento, self.conductor,
                        self.persona('conductor9', 'Conductores')):
            with self.subTest(usuario=usuario.username):
                self.entrar(usuario)
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_el_planificador_conserva_su_tablero_de_planificacion(self):
        """Excepción acordada: el rol existe para repartir camiones y conductores."""
        self.entrar(self.planificador)
        respuesta = self.client.get(reverse('gestion:planificacion'))
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn(self.recorrido, respuesta.context['recorridos_del_dia'])

    def test_el_conductor_conserva_su_propio_servicio(self):
        self.entrar(self.conductor)
        for url in (reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]),
                    reverse('gestion:dashboard_conductor'),
                    reverse('gestion:firmar_manifiesto_step',
                            args=[self.recorrido.pk, 'paso3']),
                    reverse('gestion:manifiesto_qr', args=[self.recorrido.pk])):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_el_calendario_solo_reparte_eventos_a_quien_debe(self):
        url = reverse('gestion:feed_calendario')

        self.entrar(self.asesor)
        self.assertEqual(len(self.client.get(url).json()), 1)

        # El conductor ya no tiene calendario (oct-2026).
        for usuario in (self.planificador, self.siso, self.talento, self.conductor):
            with self.subTest(usuario=usuario.username):
                self.entrar(usuario)
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_el_menu_no_le_ofrece_al_planificador_lo_que_no_puede_abrir(self):
        self.entrar(self.planificador)
        contenido = self.client.get(reverse('gestion:planificacion')).content.decode()
        # Se comprueban los ENLACES del menú (las palabras sueltas también
        # aparecen en el contenido de la propia página de planificación).
        for seccion in ('lista_ordenes', 'lista_clientes', 'lista_vehiculos',
                        'lista_programaciones', 'centro_correos', 'calendario',
                        'dashboard'):
            with self.subTest(seccion=seccion):
                self.assertNotIn(f'href="{reverse("gestion:" + seccion)}"', contenido)
        # El enlace de Planificación está OCULTO del menú por ahora (pedido
        # del usuario, 08-sep-2026); la pantalla sigue viva para el rol.
        self.assertNotIn(f'href="{reverse("gestion:planificacion")}"', contenido)


# ============================================================
#  CUENTAS SIN MÓDULOS ASIGNADOS
# ============================================================
class CuentasSinModulosTests(BaseCRM):
    """
    Director Técnico, SISO y Soldador existen por su expediente: entran y no
    ven nada más. Auxiliares Administrativas y Administrativo SALIERON de
    aquí en sep-2026: la clienta les dedicó las básculas, así que ahora
    aterrizan en esa pantalla (ver BasculasTests).
    """

    # La SISO salió de aquí en oct-2026: su casa es la carpeta del PESV.
    CARGOS = ['Director Técnico', 'Soldador - Armador']

    def test_al_entrar_aterrizan_en_su_pantalla_y_no_en_un_error(self):
        for i, cargo in enumerate(self.CARGOS):
            with self.subTest(cargo=cargo):
                self.entrar(self.persona(f'cargo{i}', cargo, nombre='Pedro'))
                respuesta = self.client.get('/', follow=True)
                self.assertEqual(respuesta.redirect_chain[-1][0],
                                 reverse('gestion:sin_acceso'))
                self.assertEqual(respuesta.status_code, 200)
                self.assertContains(respuesta, 'expediente')

    def test_los_dos_cargos_de_oficina_ya_no_caen_aqui_sino_en_basculas(self):
        """Estrenaron módulo: su casa es la cola de tiquetes, no «sin acceso»."""
        for i, cargo in enumerate(('Auxiliares Administrativas', 'Administrativo')):
            with self.subTest(cargo=cargo):
                self.entrar(self.persona(f'oficina{i}', cargo, nombre='Luz'))
                respuesta = self.client.get('/', follow=True)
                self.assertEqual(respuesta.redirect_chain[-1][0], reverse('gestion:basculas'))
                self.assertEqual(self.client.get(reverse('gestion:sin_acceso')).status_code, 200,
                                 "la pantalla sigue existiendo, solo que ya no es su casa")

    def test_su_pantalla_no_muestra_ni_un_dato_de_la_operacion(self):
        datos = self.servicio_completo()
        self.entrar(self.persona('siso', 'SISO'))
        contenido = self.client.get(reverse('gestion:sin_acceso')).content.decode()
        self.assertNotIn(datos['cli'].nombre, contenido)
        self.assertNotIn(str(datos['orden'].numero_orden), contenido)
        self.assertNotIn(datos['camion'].placa, contenido)
        # Tampoco el menú lateral con secciones que no puede abrir.
        self.assertNotIn('Órdenes de servicio', contenido)

    def test_la_pantalla_exige_haber_iniciado_sesion(self):
        respuesta = self.client.get(reverse('gestion:sin_acceso'))
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn('/login/', respuesta.url)


# ============================================================
#  CENTRO DE CONTROL DEL EMPLEADO
# ============================================================
class CentroControlPersonaTests(BaseCRM):
    """
    La pantalla que reúne, mes a mes, todo lo que el sistema le tiene
    registrado a una persona: sus servicios, las actividades que le repartió
    el plan de trabajo y sus novedades.
    """

    # Ningún rol fuera de la administración puede abrirla: trae novedades de
    # recursos humanos, que ya son de acceso restringido en el plan.
    ROLES_SIN_ACCESO = [
        'Asesores', 'Planificadores', 'Conductores', 'Talento Humano',
        'Director Técnico', 'SISO', 'Soldador - Armador',
        'Auxiliares Administrativas', 'Administrativo', 'Ayudantes',
    ]

    def setUp(self):
        from planes.models import Asignacion, Novedad, PlanDia
        self.Asignacion, self.Novedad, self.PlanDia = Asignacion, Novedad, PlanDia
        self.hoy = timezone.localdate()
        self.datos = self.servicio_completo()
        self.conductor = self.datos['conductor']
        self.url = reverse('gestion:centro_control_persona',
                           args=[self.conductor.pk])
        self.admin = self.persona('jefe', 'Administradores')

    def _mes(self, fecha=None):
        fecha = fecha or self.hoy
        return {'anio': fecha.year, 'mes': fecha.month}

    # ---------- acceso ----------

    def test_el_administrador_y_el_superusuario_entran(self):
        for username, rol, superusuario in (('root2', None, True),
                                            ('admin2', 'Administradores', False)):
            with self.subTest(usuario=username):
                self.entrar(self.persona(username, rol, superusuario=superusuario))
                self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_ningun_otro_rol_entra_ni_escribiendo_la_url(self):
        for i, rol in enumerate(self.ROLES_SIN_ACCESO):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'otro{i}', rol))
                self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_sin_iniciar_sesion_va_al_login(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn('/login/', respuesta.url)

    def test_el_boton_solo_sale_en_la_ficha_del_administrador(self):
        ficha = reverse('gestion:ficha_persona', args=[self.conductor.pk])
        self.entrar(self.admin)
        self.assertContains(self.client.get(ficha), self.url)
        # Talento Humano administra el expediente, pero no ve el centro.
        self.entrar(self.persona('th', 'Talento Humano'))
        self.assertNotContains(self.client.get(ficha), self.url)

    # ---------- contenido del mes ----------

    def test_muestra_los_servicios_del_mes_con_su_orden_y_su_placa(self):
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        self.assertContains(respuesta, f"#{self.datos['orden'].numero_orden}")
        self.assertContains(respuesta, self.datos['camion'].placa)
        self.assertContains(respuesta, 'Conductor')
        self.assertEqual(respuesta.context['n_servicios'], 1)

    def test_el_ayudante_ve_los_servicios_en_que_acompano(self):
        ayudante = self.persona('ayu', 'Ayudantes')
        recorrido = self.datos['recorrido']
        recorrido.ayudante = ayudante
        recorrido.save()
        self.entrar(self.admin)
        respuesta = self.client.get(
            reverse('gestion:centro_control_persona', args=[ayudante.pk]),
            self._mes())
        self.assertEqual(respuesta.context['n_servicios'], 1)
        self.assertEqual(respuesta.context['servicios'][0]['como'], 'Ayudante')

    def test_otro_mes_no_trae_los_servicios_del_mes_en_curso(self):
        self.entrar(self.admin)
        otro = self.hoy.replace(day=1) - datetime.timedelta(days=1)
        respuesta = self.client.get(self.url, {'anio': otro.year, 'mes': otro.month})
        self.assertEqual(respuesta.context['n_servicios'], 0)
        self.assertNotContains(respuesta, f"#{self.datos['orden'].numero_orden}")

    def test_muestra_las_actividades_que_le_asigno_el_plan(self):
        plan = self.PlanDia.objects.create(fecha=self.hoy)
        asignacion = self.Asignacion.objects.create(
            plan=plan, persona=self.conductor, tipo='LAVADA')
        asignacion.vehiculos.add(self.datos['camion'])
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        self.assertEqual(respuesta.context['n_actividades'], 1)
        self.assertContains(respuesta, 'Lavada de vehículo')

    def test_una_novedad_de_varios_dias_cuenta_solo_los_del_mes(self):
        # Vacaciones que arrancan el mes pasado y terminan el día 3 de este.
        primero = self.hoy.replace(day=1)
        self.Novedad.objects.create(
            persona=self.conductor, tipo='VACACIONES',
            fecha_inicio=primero - datetime.timedelta(days=5),
            fecha_fin=primero + datetime.timedelta(days=2))
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        self.assertEqual(respuesta.context['dias_con_novedad'], 3)
        self.assertEqual(respuesta.context['novedades'][0]['dias_en_rango'], 3)
        self.assertContains(respuesta, 'Vacaciones')

    def test_la_tabla_de_novedades_muestra_la_duracion(self):
        """Oct-2026: como servicios y actividades, las novedades llevan su duración."""
        primero = self.hoy.replace(day=1)
        self.Novedad.objects.create(
            persona=self.conductor, tipo='PERMISO_PERSONAL', fecha_inicio=primero,
            hora=datetime.time(8, 0), hora_fin=datetime.time(10, 30))
        self.Novedad.objects.create(
            persona=self.conductor, tipo='VACACIONES', fecha_inicio=primero,
            fecha_fin=primero + datetime.timedelta(days=1),
            hora=datetime.time(7, 0), hora_fin=datetime.time(15, 0))
        self.Novedad.objects.create(
            persona=self.conductor, tipo='INCAPACIDAD_EPS', fecha_inicio=primero)
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        duraciones = {f['novedad'].tipo: f['duracion'] for f in respuesta.context['novedades']}
        self.assertEqual(duraciones['PERMISO_PERSONAL'], '2 h 30 min')
        self.assertEqual(duraciones['VACACIONES'], '8 h por día', "varios días: la duración es por día")
        self.assertEqual(duraciones['INCAPACIDAD_EPS'], '', "sin las dos horas no hay duración")
        self.assertContains(respuesta, '<th>Duración</th><th>Detalle</th>', html=False)
        self.assertContains(respuesta, '2 h 30 min')

    def test_una_novedad_de_un_solo_dia_fuera_del_mes_no_entra(self):
        self.Novedad.objects.create(
            persona=self.conductor, tipo='PERMISO_PERSONAL',
            fecha_inicio=self.hoy.replace(day=1) - datetime.timedelta(days=3))
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        self.assertEqual(respuesta.context['dias_con_novedad'], 0)

    def test_no_mezcla_lo_de_otra_persona(self):
        otro = self.persona('otro_conductor', 'Conductores')
        plan = self.PlanDia.objects.create(fecha=self.hoy)
        self.Asignacion.objects.create(plan=plan, persona=otro, tipo='TRASTEO')
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        self.assertEqual(respuesta.context['n_actividades'], 0)
        self.assertEqual(respuesta.context['n_servicios'], 1)

    # ---------- resumen y regleta ----------

    def test_los_dias_sin_registro_solo_cuentan_lo_transcurrido(self):
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, self._mes())
        # El mes en curso llega hasta hoy; el día del servicio no es libre.
        self.assertEqual(respuesta.context['dias_transcurridos'], self.hoy.day)
        self.assertEqual(respuesta.context['dias_sin_registro'], self.hoy.day - 1)

    def test_la_regleta_cuenta_los_movimientos_de_cada_mes(self):
        plan = self.PlanDia.objects.create(fecha=self.hoy)
        self.Asignacion.objects.create(plan=plan, persona=self.conductor,
                                       tipo='TRASTEO')
        self.entrar(self.admin)
        meses = self.client.get(self.url, self._mes()).context['meses']
        actual = meses[self.hoy.month - 1]
        self.assertTrue(actual['activo'])
        self.assertEqual(actual['total'], 2, "un servicio y una actividad")
        self.assertEqual(sum(m['total'] for m in meses), 2)

    def test_todo_el_ano_reune_los_meses(self):
        self.entrar(self.admin)
        respuesta = self.client.get(self.url, {'anio': self.hoy.year, 'mes': 'todo'})
        self.assertIsNone(respuesta.context['mes'])
        self.assertEqual(respuesta.context['inicio'],
                         datetime.date(self.hoy.year, 1, 1))
        self.assertEqual(respuesta.context['n_servicios'], 1)

    def test_sin_pedir_nada_abre_en_el_mes_en_curso(self):
        self.entrar(self.admin)
        contexto = self.client.get(self.url).context
        self.assertEqual(contexto['mes'], self.hoy.month)
        self.assertEqual(contexto['anio'], self.hoy.year)

    def test_un_mes_disparatado_no_revienta(self):
        self.entrar(self.admin)
        for pedido in ({'mes': '99'}, {'mes': 'abc'}, {'anio': 'ayer'},
                       {'anio': '2026', 'mes': '0'}):
            with self.subTest(pedido=pedido):
                self.assertEqual(self.client.get(self.url, pedido).status_code, 200)

    def test_una_persona_sin_nada_lo_dice_sin_romperse(self):
        nadie = self.persona('recien', 'Ayudantes')
        self.entrar(self.admin)
        respuesta = self.client.get(
            reverse('gestion:centro_control_persona', args=[nadie.pk]), self._mes())
        self.assertTrue(respuesta.context['sin_nada'])
        self.assertContains(respuesta, 'No hay nada registrado')

    def test_una_orden_cancelada_no_cuenta_como_servicio(self):
        orden = self.datos['orden']
        orden.estado_orden = 'CANCELADA'
        orden.save()
        self.entrar(self.admin)
        self.assertEqual(
            self.client.get(self.url, self._mes()).context['n_servicios'], 0)


class CentroControlPeriodoTests(BaseCRM):
    """El periodo del centro de control: el mes de la regleta o un rango propio."""

    def setUp(self):
        self.hoy = timezone.localdate()
        self.datos = self.servicio_completo()
        self.conductor = self.datos['conductor']
        self.url = reverse('gestion:centro_control_persona',
                           args=[self.conductor.pk])
        self.entrar(self.persona('jefa', 'Administradores'))

    def test_un_rango_propio_manda_sobre_el_mes(self):
        respuesta = self.client.get(self.url, {
            'desde': self.hoy.strftime('%Y-%m-%d'),
            'hasta': self.hoy.strftime('%Y-%m-%d'),
        })
        contexto = respuesta.context
        self.assertTrue(contexto['a_medida'])
        self.assertIsNone(contexto['mes'], "el rango apaga el mes de la regleta")
        self.assertEqual(contexto['inicio'], self.hoy)
        self.assertEqual(contexto['fin'], self.hoy)
        self.assertEqual(contexto['n_servicios'], 1)

    def test_un_rango_que_deja_fuera_el_servicio_no_lo_trae(self):
        ayer = self.hoy - datetime.timedelta(days=1)
        contexto = self.client.get(self.url, {
            'desde': (ayer - datetime.timedelta(days=6)).strftime('%Y-%m-%d'),
            'hasta': ayer.strftime('%Y-%m-%d'),
        }).context
        self.assertEqual(contexto['n_servicios'], 0)
        self.assertEqual(contexto['dias_transcurridos'], 7)

    def test_un_rango_al_reves_o_incompleto_vuelve_al_mes(self):
        for pedido in ({'desde': '2026-08-31', 'hasta': '2026-08-01'},
                       {'desde': '2026-08-01'},
                       {'hasta': 'no-es-fecha'}):
            with self.subTest(pedido=pedido):
                contexto = self.client.get(self.url, pedido).context
                self.assertFalse(contexto['a_medida'])
                self.assertEqual(contexto['mes'], self.hoy.month)

    def test_el_rango_cuenta_solo_los_dias_de_la_novedad_que_caen_dentro(self):
        from planes.models import Novedad
        Novedad.objects.create(
            persona=self.conductor, tipo='VACACIONES',
            fecha_inicio=self.hoy - datetime.timedelta(days=10),
            fecha_fin=self.hoy + datetime.timedelta(days=10))
        contexto = self.client.get(self.url, {
            'desde': (self.hoy - datetime.timedelta(days=2)).strftime('%Y-%m-%d'),
            'hasta': self.hoy.strftime('%Y-%m-%d'),
        }).context
        self.assertEqual(contexto['dias_con_novedad'], 3)
        self.assertEqual(contexto['novedades'][0]['dias_en_rango'], 3)

    def test_el_mapa_marca_cada_dia_con_lo_que_hubo(self):
        contexto = self.client.get(self.url, {
            'desde': self.hoy.strftime('%Y-%m-%d'),
            'hasta': self.hoy.strftime('%Y-%m-%d'),
        }).context
        dias = contexto['mapa'][0]['dias']
        self.assertEqual(dias[self.hoy.day - 1]['estado'], 'servicio')
        # Los días que el periodo no cubre quedan en blanco, no en "libre".
        otro = 0 if self.hoy.day != 1 else 2
        self.assertEqual(dias[otro]['estado'], 'fuera')

    def test_las_descargas_conservan_el_periodo_de_la_pantalla(self):
        respuesta = self.client.get(self.url, {'anio': 2026, 'mes': 8})
        pdf = reverse('gestion:centro_control_pdf', args=[self.conductor.pk])
        self.assertContains(respuesta, f"{pdf}?anio=2026&amp;mes=8")


class CentroControlDescargasTests(BaseCRM):
    """El informe del periodo en PDF y en Excel, con el mismo acceso cerrado."""

    def setUp(self):
        self.datos = self.servicio_completo()
        self.conductor = self.datos['conductor']
        self.pdf = reverse('gestion:centro_control_pdf', args=[self.conductor.pk])
        self.excel = reverse('gestion:centro_control_excel', args=[self.conductor.pk])
        self.admin = self.persona('jefe', 'Administradores')

    def test_solo_los_administradores_descargan(self):
        for url in (self.pdf, self.excel):
            for rol in ('Asesores', 'Talento Humano', 'Conductores'):
                with self.subTest(url=url, rol=rol):
                    self.entrar(self.persona(f'{rol[:4]}{url[-5]}', rol))
                    self.assertEqual(self.client.get(url).status_code, 403)
            self.client.logout()
            self.assertIn('/login/', self.client.get(url).url)

    def test_el_pdf_sale_con_su_nombre_de_archivo(self):
        self.entrar(self.admin)
        respuesta = self.client.get(self.pdf, {'anio': timezone.localdate().year,
                                               'mes': timezone.localdate().month})
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta['Content-Type'], 'application/pdf')
        self.assertTrue(respuesta.content.startswith(b'%PDF'))
        self.assertIn('centro-de-control-carlos-perez',
                      respuesta['Content-Disposition'])

    def test_el_excel_trae_una_hoja_por_bloque_y_las_filas_del_periodo(self):
        from openpyxl import load_workbook
        from planes.models import Asignacion, PlanDia
        plan = PlanDia.objects.create(fecha=timezone.localdate())
        Asignacion.objects.create(plan=plan, persona=self.conductor, tipo='LAVADA')
        self.entrar(self.admin)
        respuesta = self.client.get(self.excel)
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('spreadsheetml', respuesta['Content-Type'])
        self.assertIn('.xlsx', respuesta['Content-Disposition'])

        libro = load_workbook(io.BytesIO(respuesta.content))
        self.assertEqual(libro.sheetnames,
                         ['Resumen', 'Servicios', 'Actividades', 'Novedades'])
        servicios = libro['Servicios']
        self.assertEqual(servicios.max_row, 2, "cabecera + un servicio")
        # La fecha va como fecha de verdad, para poder ordenar y filtrar.
        self.assertEqual(servicios['A2'].value.date(), timezone.localdate())
        self.assertEqual(servicios['B2'].value, self.datos['orden'].numero_orden)
        self.assertEqual(libro['Actividades'].max_row, 2)
        self.assertEqual(libro['Novedades']['A2'].value, 'Sin registros en el periodo.')

    def test_el_excel_respeta_el_rango_pedido(self):
        from openpyxl import load_workbook
        self.entrar(self.admin)
        ayer = timezone.localdate() - datetime.timedelta(days=1)
        respuesta = self.client.get(self.excel, {
            'desde': (ayer - datetime.timedelta(days=3)).strftime('%Y-%m-%d'),
            'hasta': ayer.strftime('%Y-%m-%d')})
        libro = load_workbook(io.BytesIO(respuesta.content))
        self.assertEqual(libro['Servicios']['A2'].value,
                         'Sin registros en el periodo.')


class CentroControlHorasTrabajadasTests(BaseCRM):
    """
    Las horas en las tablas del centro de control y la estadística de horas
    trabajadas (pedido de la clienta, oct-2026): cuentan los servicios con
    las dos horas del acta y las actividades con inicio y final; un tramo que
    se cruza con otro se cuenta una sola vez.
    """

    def setUp(self):
        from planes.models import Asignacion, Novedad, PlanDia
        self.Asignacion, self.Novedad, self.PlanDia = Asignacion, Novedad, PlanDia
        self.datos = self.servicio_completo()
        self.conductor = self.datos['conductor']
        self.recorrido = self.datos['recorrido']
        self.dia = self.recorrido.fecha_recorrido
        self.url = reverse('gestion:centro_control_persona', args=[self.conductor.pk])
        self.entrar(self.persona('jefe', 'Administradores'))

    def acta(self, salida, llegada):
        return Manifiesto.objects.create(
            recorrido=self.recorrido, hora_salida_solmed=salida,
            hora_llegada_solmed=llegada)

    def actividad(self, hora=None, hora_fin=None, tipo='APOYO_SERVICIO'):
        plan, _ = self.PlanDia.objects.get_or_create(fecha=self.dia)
        return self.Asignacion.objects.create(
            plan=plan, persona=self.conductor, tipo=tipo, hora=hora, hora_fin=hora_fin,
            suma_horas=True)

    def horas(self, **params):
        params = params or {'anio': self.dia.year, 'mes': self.dia.month}
        return self.client.get(self.url, params)

    def test_el_servicio_muestra_sus_horas_y_su_duracion(self):
        self.acta(datetime.time(7, 0), datetime.time(15, 30))
        respuesta = self.horas()
        self.assertEqual(respuesta.context['servicios'][0]['duracion'], '8 h 30 min')
        self.assertEqual(respuesta.context['horas']['total'], '8 h 30 min')
        self.assertContains(respuesta, '07:00–15:30')
        self.assertContains(respuesta, 'Horas trabajadas')

    def test_la_actividad_muestra_su_rango_y_suma_sus_horas(self):
        self.actividad(datetime.time(8, 0), datetime.time(10, 0))
        respuesta = self.horas()
        self.assertContains(respuesta, '08:00–10:00')
        self.assertEqual(respuesta.context['horas']['actividades'], '2 h')
        self.assertEqual(respuesta.context['horas']['total'], '2 h')

    def test_un_tramo_que_se_cruza_con_otro_se_cuenta_una_vez(self):
        self.acta(datetime.time(7, 0), datetime.time(15, 30))
        self.actividad(datetime.time(14, 0), datetime.time(16, 0))
        respuesta = self.horas()
        horas = respuesta.context['horas']
        self.assertEqual(horas['servicios'], '8 h 30 min')
        # Nov-2026: el desglose cuadra con el total; la actividad aporta solo
        # lo que el servicio no cubría (15:30 a 16:00).
        self.assertEqual(horas['actividades'], '30 min')
        self.assertEqual(horas['total'], '9 h', "07:00 a 16:00, sin contar dos veces")
        self.assertEqual(horas['dias'], 1)
        # Y la actividad lo dice, para que nadie la descuente a mano.
        self.assertEqual(respuesta.context['asignaciones'][0].cruce,
                         'Se cruza 1 h 30 min con otro registro: cuenta una sola vez')
        self.assertContains(respuesta, 'Se cruza 1 h 30 min con otro registro')

    def descuento(self, actividad, minutos, motivo):
        from planes.models import DescuentoHoras
        return DescuentoHoras.objects.create(asignacion=actividad, minutos=minutos, motivo=motivo)

    def test_descontar_a_mano_un_cruce_no_resta_dos_veces(self):
        """
        Caso real (William, 23-oct-2026): un registro de 07:58 a 14:48 dentro
        de un servicio de 04:16 a 14:51, descontado entero por «DOBLE TIEMPO».
        El cruce ya no contaba: el descuento no puede quitarlo otra vez.
        """
        self.acta(datetime.time(4, 16), datetime.time(14, 51))
        self.recorrido.descuento_conductor_min = 60
        self.recorrido.descuento_conductor_motivo = 'Almuerzo'
        self.recorrido.save()
        doble = self.actividad(datetime.time(7, 58), datetime.time(14, 48))
        self.descuento(doble, 410, 'DOBLE TIEMPO')
        horas = self.horas().context['horas']
        self.assertEqual(horas['total'], '9 h 35 min', "10 h 35 min menos el almuerzo; antes daba 2 h 45 min")
        self.assertEqual((horas['servicios'], horas['actividades']), ('9 h 35 min', '0 h'))
        self.assertEqual(sum(horas['por_dia'].values()), horas['minutos'])

    def test_el_descuento_solo_resta_lo_que_su_registro_aporto(self):
        """Actividad de 12:00 a 15:00 con almuerzo, pisada una hora por el servicio de 08:00 a 13:00."""
        self.acta(datetime.time(8, 0), datetime.time(13, 0))
        actividad = self.actividad(datetime.time(12, 0), datetime.time(15, 0))
        self.descuento(actividad, 60, 'Almuerzo')
        horas = self.horas().context['horas']
        self.assertEqual(horas['total'], '6 h', "08:00 a 15:00 menos el almuerzo")
        self.assertEqual((horas['servicios'], horas['actividades']), ('5 h', '1 h'))
        # Un descuento más grande que el aporte no se come horas de otro registro.
        self.descuento(actividad, 120, 'Pausa')
        horas = self.horas().context['horas']
        self.assertEqual((horas['total'], horas['servicios'], horas['actividades']), ('5 h', '5 h', '0 h'))

    def test_un_solo_almuerzo_por_dia(self):
        """
        Caso real (William, 07-oct-2026): disposición de 07:01 a 13:07, bodega
        de 13:08 a 14:49 con almuerzo y servicio de 14:50 a 23:42 con otro
        almuerzo. El día lleva UN almuerzo: 16 h 39 min menos 1 h.
        """
        from planes.models import DescuentoHoras
        self.actividad(datetime.time(7, 1), datetime.time(13, 7), tipo='DISPOSICION_FINAL')
        bodega = self.Novedad.objects.create(
            persona=self.conductor, tipo='TRABAJO_BODEGA', suma_horas=True, fecha_inicio=self.dia,
            hora=datetime.time(13, 8), hora_fin=datetime.time(14, 49))
        DescuentoHoras.objects.create(novedad=bodega, minutos=60, motivo='ALMUERZO')
        self.acta(datetime.time(14, 50), datetime.time(23, 42))
        self.recorrido.descuento_conductor_min = 60
        self.recorrido.descuento_conductor_motivo = 'Hora de almuerzo'
        self.recorrido.save()
        respuesta = self.horas()
        horas = respuesta.context['horas']
        self.assertEqual(horas['total'], '15 h 39 min', "antes restaba dos almuerzos: 14 h 39 min")
        self.assertEqual((horas['actividades'], horas['interno'], horas['servicios']),
                         ('6 h 06 min', '41 min', '8 h 52 min'))
        self.assertEqual(respuesta.context['servicios'][0]['cruce'],
                         'El almuerzo de ese día ya se descontó en otro registro: aquí no se resta')
        self.assertContains(respuesta, 'ya se descontó en otro registro')
        # Otro descuento que no es almuerzo sí resta.
        self.recorrido.descuento_conductor_motivo = 'Pausa en el taller'
        self.recorrido.save()
        self.assertEqual(self.horas().context['horas']['total'], '14 h 39 min')

    def test_un_permiso_con_horas_le_quita_ese_tiempo_al_trabajo(self):
        """
        Caso real (William, 22-oct-2026): mantenimiento de 07:26 a 17:25 con
        almuerzo y permiso al banco de 13:08 a 16:38. El permiso no se
        trabajó: 9 h 59 min − 3 h 30 min − 1 h.
        """
        from planes.models import DescuentoHoras
        taller = self.actividad(datetime.time(7, 26), datetime.time(17, 25))
        self.descuento(taller, 60, 'ALMUERZO')
        permiso = self.Novedad.objects.create(
            persona=self.conductor, tipo='PERMISO_PERSONAL', fecha_inicio=self.dia,
            hora=datetime.time(13, 8), hora_fin=datetime.time(16, 38))
        respuesta = self.horas()
        horas = respuesta.context['horas']
        self.assertEqual(horas['total'], '5 h 29 min', "antes contaba 8 h 59 min")
        self.assertEqual(sum(horas['por_dia'].values()), horas['minutos'])
        self.assertEqual(respuesta.context['asignaciones'][0].cruce,
                         'Se cruza 3 h 30 min con «Permiso personal»: ese tiempo no cuenta')
        # Como lo registró la oficina (el permiso con su descuento «BANCO») da lo mismo.
        DescuentoHoras.objects.create(novedad=permiso, minutos=210, motivo='BANCO')
        self.assertEqual(self.horas().context['horas']['total'], '5 h 29 min')
        # Un permiso por fuera del trabajo no quita nada.
        permiso.hora, permiso.hora_fin = datetime.time(18, 0), datetime.time(19, 0)
        permiso.save()
        self.assertEqual(self.horas().context['horas']['total'], '8 h 59 min')

    def test_el_desglose_siempre_suma_el_total(self):
        self.acta(datetime.time(7, 42), datetime.time(14, 47))
        self.actividad(datetime.time(11, 42), datetime.time(12, 16))      # dentro del servicio
        self.actividad(datetime.time(15, 0), datetime.time(16, 0))
        self.Novedad.objects.create(
            persona=self.conductor, tipo='TRABAJO_BODEGA', suma_horas=True, fecha_inicio=self.dia,
            hora=datetime.time(15, 30), hora_fin=datetime.time(17, 0))
        horas = self.horas().context['horas']
        self.assertEqual((horas['servicios'], horas['actividades'], horas['interno']),
                         ('7 h 05 min', '1 h', '1 h'))
        self.assertEqual(horas['total'], '9 h 05 min')

    def test_un_cruce_de_un_minuto_no_se_anuncia(self):
        self.acta(datetime.time(7, 0), datetime.time(13, 9))
        self.actividad(datetime.time(13, 8), datetime.time(15, 0))
        respuesta = self.horas()
        self.assertEqual(respuesta.context['horas']['total'], '8 h')
        self.assertNotContains(respuesta, 'Se cruza')

    def test_lo_que_no_tiene_las_dos_horas_no_se_cuenta_pero_se_avisa(self):
        # Servicio sin acta y actividad con solo la hora de inicio.
        self.actividad(datetime.time(8, 0))
        respuesta = self.horas()
        horas = respuesta.context['horas']
        self.assertEqual(horas['minutos'], 0)
        self.assertEqual(horas['sin_hora'], 2)
        self.assertContains(respuesta, '2 registros sin las dos horas no se cuentan')

    def test_un_servicio_que_pasa_la_medianoche(self):
        self.acta(datetime.time(22, 0), datetime.time(2, 0))
        self.assertEqual(self.horas().context['horas']['total'], '4 h')

    def test_el_ano_completo_reparte_las_horas_por_mes(self):
        self.acta(datetime.time(7, 0), datetime.time(9, 0))
        horas = self.horas(anio=self.dia.year, mes='todo').context['horas']
        self.assertEqual(len(horas['por_mes']), 12)
        del_mes = horas['por_mes'][self.dia.month - 1]
        self.assertEqual((del_mes['texto'], del_mes['porcentaje']), ('2 h', 100))
        # Un solo mes no lleva desglose.
        self.assertEqual(self.horas().context['horas']['por_mes'], [])

    def test_el_trabajo_interno_suma_sus_horas_cada_dia_de_su_rango(self):
        # Trabajo en bodega de 07:00 a 15:00 durante tres días ya pasados.
        self.Novedad.objects.create(
            persona=self.conductor, tipo='TRABAJO_BODEGA', suma_horas=True,
            fecha_inicio=self.dia - datetime.timedelta(days=2), fecha_fin=self.dia,
            hora=datetime.time(7, 0), hora_fin=datetime.time(15, 0))
        horas = self.horas(desde=(self.dia - datetime.timedelta(days=2)).isoformat(),
                           hasta=self.dia.isoformat()).context['horas']
        self.assertEqual(horas['interno'], '24 h')
        self.assertEqual(horas['dias'], 3)

    def test_las_demas_novedades_no_son_horas_trabajadas(self):
        self.Novedad.objects.create(
            persona=self.conductor, tipo='PERMISO_PERSONAL', fecha_inicio=self.dia,
            hora=datetime.time(10, 0), hora_fin=datetime.time(12, 0))
        horas = self.horas().context['horas']
        self.assertEqual((horas['minutos'], horas['sin_hora']), (0, 1),
                         "solo el servicio sin acta queda por fuera")

    def test_una_actividad_sin_la_casilla_no_suma_sus_horas(self):
        """Oct-2026: igual que las novedades, manda la casilla «Sumar estas horas…»."""
        plan, _ = self.PlanDia.objects.get_or_create(fecha=self.dia)
        self.Asignacion.objects.create(
            plan=plan, persona=self.conductor, tipo='LAVADA',
            hora=datetime.time(8, 0), hora_fin=datetime.time(10, 0))
        respuesta = self.horas()
        horas = respuesta.context['horas']
        self.assertEqual(horas['actividades'], '0 h')
        self.assertEqual(horas['sin_hora'], 1, "solo el servicio sin acta; la actividad no entra")
        # En la tabla sigue con su duración, solo que no se liquida.
        self.assertEqual(respuesta.context['asignaciones'][0].duracion, '2 h')

    def test_sin_la_casilla_ni_el_trabajo_en_bodega_suma_horas(self):
        """Oct-2026: manda la casilla «Sumar estas horas…», no el tipo."""
        self.Novedad.objects.create(
            persona=self.conductor, tipo='TRABAJO_BODEGA', fecha_inicio=self.dia,
            hora=datetime.time(7, 0), hora_fin=datetime.time(15, 0))
        self.Novedad.objects.create(
            persona=self.conductor, tipo='CALAMIDAD', fecha_inicio=self.dia,
            suma_horas=True, hora=datetime.time(16, 0), hora_fin=datetime.time(18, 0))
        horas = self.horas().context['horas']
        self.assertEqual(horas['interno'], '2 h', "solo la marcada, sea del tipo que sea")

    def test_lo_agendado_para_despues_de_hoy_no_cuenta(self):
        manana = timezone.localdate() + datetime.timedelta(days=1)
        plan = self.PlanDia.objects.create(fecha=manana)
        self.Asignacion.objects.create(
            plan=plan, persona=self.conductor, tipo='LAVADA', suma_horas=True,
            hora=datetime.time(8, 0), hora_fin=datetime.time(10, 0))
        self.Novedad.objects.create(
            persona=self.conductor, tipo='TRABAJO_OFICINA', fecha_inicio=manana,
            suma_horas=True, hora=datetime.time(8, 0), hora_fin=datetime.time(12, 0))
        horas = self.horas(anio=manana.year, mes='todo').context['horas']
        self.assertEqual(horas['actividades'], '0 h')
        self.assertEqual(horas['interno'], '0 h')

    def test_el_ayudante_suma_las_horas_que_le_anoto_la_oficina(self):
        ayudante = self.persona('ayu', 'Ayudantes', 'Luis', 'Gómez')
        self.recorrido.ayudante = ayudante
        self.recorrido.save()
        self.acta(datetime.time(6, 0), datetime.time(15, 0))
        url = reverse('gestion:centro_control_persona', args=[ayudante.pk])
        params = {'anio': self.dia.year, 'mes': self.dia.month}
        # Sin sus horas no hereda las del acta: sale «Sin horas» y no suma.
        respuesta = self.client.get(url, params)
        self.assertEqual(respuesta.context['servicios'][0]['horas'], 'Sin horas')
        self.assertEqual(respuesta.context['servicios'][0]['duracion'], '')
        self.assertEqual(respuesta.context['horas']['total'], '0 h')
        self.assertEqual(respuesta.context['horas']['sin_hora'], 1)
        self.assertContains(respuesta, 'Sin horas')
        self.recorrido.hora_inicio_ayudante = datetime.time(7, 0)
        self.recorrido.hora_fin_ayudante = datetime.time(11, 30)
        self.recorrido.save()
        respuesta = self.client.get(url, params)
        self.assertEqual(respuesta.context['servicios'][0]['horas'], '07:00–11:30')
        self.assertEqual(respuesta.context['horas']['total'], '4 h 30 min')
        # Al conductor no lo tocan: sigue con las del acta.
        self.assertEqual(self.horas().context['horas']['total'], '9 h')

    def test_el_descuento_de_horas_resta_en_la_liquidacion(self):
        """Servicio de 07:00 a 13:00 con 1 h de almuerzo: se liquidan 5 h."""
        self.acta(datetime.time(7, 0), datetime.time(13, 0))
        self.recorrido.descuento_conductor_min = 60
        self.recorrido.descuento_conductor_motivo = 'Almuerzo'
        self.recorrido.save()
        respuesta = self.horas()
        servicio = respuesta.context['servicios'][0]
        self.assertEqual(servicio['duracion'], '5 h')
        self.assertEqual(servicio['descuento'], '−1 h · Almuerzo')
        horas = respuesta.context['horas']
        self.assertEqual((horas['total'], horas['servicios']), ('5 h', '5 h'))
        self.assertContains(respuesta, '−1 h · Almuerzo')
        # El año completo también lo resta del mes.
        anual = self.horas(anio=self.dia.year, mes='todo').context['horas']
        self.assertEqual(anual['por_mes'][self.dia.month - 1]['texto'], '5 h')

    def test_el_descuento_es_de_cada_persona_y_nunca_deja_horas_negativas(self):
        ayudante = self.persona('ayu', 'Ayudantes', 'Luis', 'Gómez')
        self.recorrido.ayudante = ayudante
        self.recorrido.hora_inicio_ayudante = datetime.time(7, 0)
        self.recorrido.hora_fin_ayudante = datetime.time(8, 0)
        self.recorrido.descuento_ayudante_min = 180
        self.recorrido.descuento_ayudante_motivo = 'Exceso'
        self.recorrido.save()
        self.acta(datetime.time(7, 0), datetime.time(13, 0))
        params = {'anio': self.dia.year, 'mes': self.dia.month}
        url = reverse('gestion:centro_control_persona', args=[ayudante.pk])
        horas = self.client.get(url, params).context['horas']
        self.assertEqual(horas['total'], '0 h', "no baja de cero")
        # El descuento del ayudante no toca al conductor.
        self.assertEqual(self.horas().context['horas']['total'], '6 h')

    def test_el_pdf_y_el_excel_llevan_el_descuento(self):
        from openpyxl import load_workbook
        self.acta(datetime.time(7, 0), datetime.time(13, 0))
        self.recorrido.descuento_conductor_min = 60
        self.recorrido.descuento_conductor_motivo = 'Almuerzo'
        self.recorrido.save()
        params = {'anio': self.dia.year, 'mes': self.dia.month}
        xlsx = self.client.get(
            reverse('gestion:centro_control_excel', args=[self.conductor.pk]), params)
        hoja = load_workbook(io.BytesIO(xlsx.content))['Servicios']
        cabecera = [c.value for c in hoja[1]]
        fila = [c.value for c in hoja[2]]
        self.assertEqual(fila[cabecera.index('Duración')], '5 h')
        self.assertEqual(fila[cabecera.index('Descuento')], '−1 h · Almuerzo')

    def test_la_novedad_muestra_su_rango_de_horas(self):
        self.Novedad.objects.create(
            persona=self.conductor, tipo='PERMISO_PERSONAL', fecha_inicio=self.dia,
            hora=datetime.time(10, 0), hora_fin=datetime.time(12, 0))
        self.assertContains(self.horas(), '10:00–12:00')

    def test_un_anio_mal_escrito_no_pide_dos_mil_anios(self):
        """27-nov-2026, producción: «desde=0026-10-01» colgaba el PDF y se comía la memoria."""
        from django.test import RequestFactory
        from .gerencia import PISO_PERIODO
        from .views import _periodo_centro
        hoy = timezone.localdate()
        pedido = RequestFactory().get('/', {'desde': '0026-10-01', 'hasta': '9026-11-27'})
        _, _, inicio, fin, a_medida = _periodo_centro(pedido)
        self.assertTrue(a_medida)
        self.assertEqual(inicio, PISO_PERIODO)
        self.assertEqual(fin, datetime.date(hoy.year + 1, 12, 31))
        # Un rango normal no se toca.
        pedido = RequestFactory().get('/', {'desde': '2026-10-01', 'hasta': '2026-10-31'})
        self.assertEqual(_periodo_centro(pedido)[2:4],
                         (datetime.date(2026, 10, 1), datetime.date(2026, 10, 31)))

    def test_el_pdf_y_el_excel_llevan_las_horas(self):
        from openpyxl import load_workbook
        self.acta(datetime.time(7, 0), datetime.time(15, 30))
        self.actividad(datetime.time(16, 0), datetime.time(17, 0))
        params = {'anio': self.dia.year, 'mes': self.dia.month}
        pdf = self.client.get(
            reverse('gestion:centro_control_pdf', args=[self.conductor.pk]), params)
        self.assertEqual(pdf.status_code, 200)
        excel = self.client.get(
            reverse('gestion:centro_control_excel', args=[self.conductor.pk]), params)
        libro = load_workbook(io.BytesIO(excel.content))
        resumen = {f[0]: f[1] for f in libro['Resumen'].iter_rows(values_only=True)}
        self.assertEqual(resumen['Horas trabajadas'], '9 h 30 min')
        self.assertEqual(libro['Servicios']['G2'].value, '8 h 30 min')
        self.assertEqual(libro['Actividades']['F2'].value, '16:00–17:00')
        self.assertEqual(libro['Actividades']['G2'].value, '1 h')

    # --- Recargos (dic-2026): diurnas, nocturnas, domingos y festivos ---

    def servicio_el(self, fecha, salida, llegada, descuento=0, motivo=''):
        self.recorrido.fecha_recorrido = fecha
        self.recorrido.descuento_conductor_min = descuento
        self.recorrido.descuento_conductor_motivo = motivo
        self.recorrido.save()
        self.dia = fecha
        self.acta(salida, llegada)
        return self.horas().context['horas']['recargos']

    @staticmethod
    def tabla(recargos):
        return {f['tipo']: (f['diurnas_min'], f['nocturnas_min']) for f in recargos['filas']}

    def test_las_horas_despues_de_las_7_pm_son_nocturnas(self):
        r = self.servicio_el(datetime.date(2026, 12, 7), datetime.time(17, 0), datetime.time(23, 30))
        self.assertEqual(self.tabla(r)['ordinarias'], (120, 270))
        self.assertEqual(r['nocturnas'], '4 h 30 min')
        self.assertEqual((r['recargo_nocturno'], r['recargo_dominical']), (35, 90))
        respuesta = self.horas()
        self.assertContains(respuesta, 'Nocturnas')
        self.assertContains(respuesta, 'de 7:00 p. m. a 6:00 a. m.')

    def test_el_sabado_que_pasa_la_medianoche_trabaja_en_domingo(self):
        r = self.servicio_el(datetime.date(2026, 12, 12), datetime.time(22, 0), datetime.time(2, 0))
        tabla = self.tabla(r)
        self.assertEqual(tabla['ordinarias'], (0, 120))
        self.assertEqual(tabla['domingos'], (0, 120))
        self.assertEqual(r['dominicales'], '2 h')

    def test_el_festivo_de_colombia_se_separa(self):
        # 8 de diciembre, Inmaculada Concepción (martes en 2026).
        r = self.servicio_el(datetime.date(2026, 12, 8), datetime.time(8, 0), datetime.time(12, 0))
        self.assertEqual(self.tabla(r)['festivos'], (240, 0))
        self.assertEqual(self.tabla(r)['ordinarias'], (0, 0))

    def test_el_almuerzo_se_resta_de_las_diurnas_y_el_reparto_cuadra(self):
        r = self.servicio_el(datetime.date(2026, 12, 7), datetime.time(5, 0), datetime.time(14, 0),
                             descuento=60, motivo='Almuerzo')
        self.assertEqual(self.tabla(r)['ordinarias'], (420, 60))
        horas = self.horas().context['horas']
        self.assertEqual(horas['total'], '8 h')
        self.assertEqual(sum(a + b for a, b in self.tabla(r).values()), horas['minutos'])

    def test_antes_de_la_ley_2466_la_noche_empezaba_a_las_9_pm(self):
        from gestion.festivos import recargo_dominical, repartir_minutos
        cuentas = {}
        martes = datetime.date(2025, 11, 4)     # el lunes 3 fue festivo (Todos los Santos)
        repartir_minutos(martes, 19 * 60, 22 * 60, cuentas)
        self.assertEqual(cuentas, {('ordinarias', 'diurnas'): 120, ('ordinarias', 'nocturnas'): 60})
        self.assertEqual(recargo_dominical(martes), 80)
        self.assertEqual(recargo_dominical(datetime.date(2027, 7, 1)), 100)

    def test_el_pdf_y_el_excel_llevan_los_recargos(self):
        from openpyxl import load_workbook
        self.servicio_el(datetime.date(2026, 12, 13), datetime.time(18, 0), datetime.time(21, 0))
        params = {'anio': 2026, 'mes': 12}
        pdf = self.client.get(reverse('gestion:centro_control_pdf', args=[self.conductor.pk]), params)
        self.assertEqual(pdf.status_code, 200)
        excel = self.client.get(reverse('gestion:centro_control_excel', args=[self.conductor.pk]), params)
        resumen = {f[0]: f[1] for f in load_workbook(io.BytesIO(excel.content))['Resumen'].iter_rows(values_only=True)}
        self.assertEqual(resumen['Horas domingos · diurnas'], '1 h')
        self.assertEqual(resumen['Horas domingos · nocturnas'], '2 h')
        self.assertEqual(resumen['Total horas nocturnas'], '2 h')
        self.assertEqual(resumen['Total horas dominicales y festivas'], '3 h')


# ============================================================
#  OBSERVACIONES PARA EL AYUDANTE
# ============================================================
class ObservacionesAyudanteTests(BaseCRM):
    """
    El espacio para mandarle observaciones adicionales a UN ayudante (pedido
    de la clienta, sep-2026): reemplaza la llamada telefónica. Se escribe al
    programar o desde el expediente de la orden, le llega en su correo y la
    ve en su enlace personal.
    """

    def setUp(self):
        self.datos = self.servicio_completo()
        self.orden = self.datos['orden']
        self.cuadrilla = self.datos['programacion'].cuadrillas.first()
        self.ayudante = self.persona('ayu1', 'Ayudantes', 'Luis', 'Gómez',
                                     correo='ayu1@solmed.co')
        self.ayudante2 = self.persona('ayu2', 'Ayudantes', 'Ana', 'Díaz',
                                      correo='ayu2@solmed.co')
        self.cuadrilla.ayudante = self.ayudante
        self.cuadrilla.ayudante2 = self.ayudante2
        self.cuadrilla.save()
        recorrido = self.datos['recorrido']
        recorrido.ayudante = self.ayudante
        recorrido.ayudante2 = self.ayudante2
        recorrido.save()
        self.url = reverse('gestion:detalle_orden', args=[self.orden.pk])
        self.entrar(self.datos['asesor'])

    def _guardar(self, slot, texto):
        return self.client.post(self.url, {
            'submit_observacion_ayudante': '1',
            'cuadrilla': self.cuadrilla.pk, 'slot': slot,
            'observacion': texto,
        }, follow=True)

    # ---------- guardar y avisar ----------

    def test_guardar_desde_el_expediente_avisa_por_correo_con_el_texto(self):
        respuesta = self._guardar(1, 'Lleva las botas de caña alta.')
        self.assertEqual(respuesta.status_code, 200)
        self.cuadrilla.refresh_from_db()
        self.assertEqual(self.cuadrilla.ayudante_observacion,
                         'Lleva las botas de caña alta.')
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, ['ayu1@solmed.co'])
        self.assertIn('Lleva las botas de caña alta.', correo.body)
        self.assertIn('Lleva las botas de caña alta.', correo.alternatives[0][0])

    def test_cada_ayudante_tiene_la_suya(self):
        self._guardar(1, 'Tú vas en el camión.')
        self._guardar(2, 'Tú llegas directo al cliente.')
        self.cuadrilla.refresh_from_db()
        self.assertEqual(self.cuadrilla.ayudante_observacion, 'Tú vas en el camión.')
        self.assertEqual(self.cuadrilla.ayudante2_observacion,
                         'Tú llegas directo al cliente.')
        # A cada uno le llegó la suya, y solo la suya.
        por_destino = {m.to[0]: m.body for m in mail.outbox}
        self.assertIn('Tú vas en el camión.', por_destino['ayu1@solmed.co'])
        self.assertNotIn('directo al cliente', por_destino['ayu1@solmed.co'])
        self.assertIn('directo al cliente', por_destino['ayu2@solmed.co'])

    def test_vaciarla_la_quita_y_no_manda_correo(self):
        self._guardar(1, 'Algo')
        mail.outbox.clear()
        self._guardar(1, '   ')
        self.cuadrilla.refresh_from_db()
        self.assertEqual(self.cuadrilla.ayudante_observacion, '')
        self.assertEqual(len(mail.outbox), 0)

    def test_sin_correo_registrado_se_guarda_igual_y_avisa(self):
        self.ayudante.email = ''
        self.ayudante.save()
        respuesta = self._guardar(1, 'Nos vemos en la bodega.')
        self.cuadrilla.refresh_from_db()
        self.assertEqual(self.cuadrilla.ayudante_observacion, 'Nos vemos en la bodega.')
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(respuesta, 'no tiene correo registrado')

    def test_un_fallo_del_correo_no_pierde_la_observacion(self):
        with patch('django.core.mail.EmailMultiAlternatives.send',
                   side_effect=OSError('sin red')):
            respuesta = self._guardar(1, 'Importante: casco nuevo.')
        self.cuadrilla.refresh_from_db()
        self.assertEqual(self.cuadrilla.ayudante_observacion, 'Importante: casco nuevo.')
        self.assertContains(respuesta, 'quedaron guardadas')

    def test_un_ayudante_de_otra_orden_no_se_puede_tocar(self):
        otros = self.servicio_completo_otro()
        respuesta = self.client.post(self.url, {
            'submit_observacion_ayudante': '1',
            'cuadrilla': otros.pk, 'slot': 1, 'observacion': 'colada',
        }, follow=True)
        self.assertContains(respuesta, 'no corresponde a esta orden')
        otros.refresh_from_db()
        self.assertEqual(otros.ayudante_observacion, '')

    def servicio_completo_otro(self):
        """Otra orden con su propia cuadrilla y ayudante."""
        conductor = self.persona('conductor9', 'Conductores', 'Beto', 'Cruz')
        self.con_ss(conductor)
        ayudante = self.persona('ayu9', 'Ayudantes', 'Cris', 'Mora',
                                correo='ayu9@solmed.co')
        programacion = self.programacion(
            cliente=self.cliente(nombre='Otro cliente', identificacion='900999-9'),
            conductor=conductor, vehiculo=self.vehiculo(placa='ZZZ999'),
            ayudante=ayudante)
        programacion.convertir_en_orden(self.datos['asesor'])
        return programacion.cuadrillas.first()

    # ---------- dónde se ve ----------

    def test_el_cuadro_sale_en_el_expediente_con_lo_ya_escrito(self):
        self.cuadrilla.poner_observacion(1, 'Ya escrito antes')
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, 'name="submit_observacion_ayudante"')
        self.assertContains(respuesta, 'Ya escrito antes')
        self.assertContains(respuesta, 'Observaciones para Luis')

    def test_el_ayudante_la_ve_en_su_enlace(self):
        self.cuadrilla.poner_observacion(1, 'Llega 20 minutos antes.')
        self.client.logout()
        url = reverse('gestion:acceso_ayudante',
                      args=[self.cuadrilla.token_de(1)])
        respuesta = self.client.get(url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Llega 20 minutos antes.')
        self.assertContains(respuesta, 'Observaciones para ti')

    def test_al_otro_ayudante_no_le_sale_la_ajena(self):
        self.cuadrilla.poner_observacion(1, 'Secreto del primero')
        self.client.logout()
        url = reverse('gestion:acceso_ayudante',
                      args=[self.cuadrilla.token_de(2)])
        self.assertNotContains(self.client.get(url), 'Secreto del primero')

    def test_el_formulario_de_programacion_trae_los_dos_campos(self):
        respuesta = self.client.get(reverse('gestion:crear_programacion'))
        # El formulario de la cuadrilla va con prefijo en la página.
        self.assertContains(respuesta, 'name="cuadrilla-ayudante_observacion"')
        self.assertContains(respuesta, 'name="cuadrilla-ayudante2_observacion"')


# ============================================================
#  CARGAR LAS ÓRDENES VIEJAS (regla nueva de disposición)
# ============================================================
#  TRAZABILIDAD DE DISPOSICIONES
# ============================================================
#  CUADRAR LOS PENDIENTES CON LA FOTO DE LA OFICINA
# ============================================================
#  CONDUCTOR - AYUDANTE (híbrido sin acceso a la plataforma)
# ============================================================
class ConductorAyudanteTests(BaseCRM):
    """
    El rol híbrido (sep-2026): no tiene usuario ni contraseña —como los
    ayudantes— y cabe en cualquiera de los dos puestos de la cuadrilla. De
    ayudante funciona igual que un ayudante (enlace con token). De conductor
    recibe por correo el servicio completo y el enlace PÚBLICO con el que el
    cliente firma el acta; el acta la completa el asesor desde el expediente.
    """
    ROL = 'Conductor - Ayudante'

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.cli = self.cliente()
        self.camion = self.vehiculo()
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.hibrido = self.persona('hibrido', self.ROL, 'Mario', 'Rueda')
        self.con_ss(self.hibrido)
        # Con registro fotográfico «Sí» hay que marcar al menos un punto (oct-2026).
        self.punto = PuntoRegistro.objects.create(cliente=self.cli, nombre='Pozo séptico')
        self.entrar(self.asesor)

    def datos(self, **extra):
        datos = {
            'puntos_registro': [self.punto.pk],
            'fecha': timezone.localdate().isoformat(), 'cliente': self.cli.pk,
            'hora_ingreso_bodega': '06:00', 'sitio_inicio': '', 'hora_servicio': '08:00',
            'sede_cliente': '', 'tercero': '', 'direccion': 'Calle 100 # 20-30',
            'observaciones_servicio': 'Succión de pozo', 'paleada': '',
            'bascula': '', 'bascula_sitio': '', 'registro_fotografico': 'SI',
            'responsable_sg': '', 'requiere_disposicion_final': 'NO',
            'dispositor_final': '', 'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk,
            'trasiego_vehiculo': '', 'nombre_contacto_recibe': 'Quien recibe',
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': '', 'cuadrilla-ayudante2': '',
        }
        datos.update(extra)
        return datos

    def crear(self, **extra):
        mail.outbox.clear()
        respuesta = self.client.post(reverse('gestion:crear_programacion'), self.datos(**extra))
        self.assertEqual(respuesta.status_code, 302,
                         getattr(respuesta, 'context', None) and
                         str(respuesta.context.get('cuadrilla_form') and
                             respuesta.context['cuadrilla_form'].errors))
        return OrdenServicio.objects.get()

    @staticmethod
    def cuerpo(correo):
        return correo.body + ' '.join(str(a) for a, _ in correo.alternatives)

    def url_firma(self, orden):
        from .models import Manifiesto
        manifiesto = Manifiesto.objects.get(recorrido__orden=orden)
        return reverse('gestion:encuesta_publica', kwargs={'token': manifiesto.token_publico})

    # ---------- el rol ----------

    def test_el_rol_existe_y_se_registra_sin_usuario_ni_contrasena(self):
        self.assertTrue(Group.objects.filter(name=self.ROL).exists(),
                        "lo crea la app al migrar, como los demás roles")
        self.client.post(reverse('gestion:crear_persona'), {
            'first_name': 'Pedro', 'last_name': 'Mora', 'email': 'pedro@correo.co',
            'grupo': self.grupo(self.ROL).pk, 'numero_documento': '1010101010',
        })
        pedro = User.objects.get(first_name='Pedro', last_name='Mora')
        self.assertFalse(pedro.is_active)
        self.assertFalse(pedro.has_usable_password())
        self.assertTrue(pedro.groups.filter(name=self.ROL).exists())

    def test_la_ficha_lo_muestra_sin_acceso(self):
        respuesta = self.client.get(reverse('gestion:ficha_persona', args=[self.hibrido.pk]))
        self.assertContains(respuesta, 'Sin acceso al sistema')
        self.assertContains(respuesta, 'le llega')

    def test_talento_humano_puede_darle_el_rol(self):
        talento = self.persona('talento', 'Talento Humano')
        self.assertIn(self.ROL, set(roles_asignables(talento).values_list('name', flat=True)))

    def test_el_expediente_le_exige_cedula_y_licencia_y_le_ofrece_cursos(self):
        from .views import _documentos_aplicables_por_rol, _documentos_requeridos_por_rol
        self.assertEqual(_documentos_requeridos_por_rol([self.ROL]),
                         {'SEGURIDAD_SOCIAL', 'CEDULA', 'LICENCIA'})
        aplicables = {tipo for tipo, _ in _documentos_aplicables_por_rol([self.ROL])}
        self.assertIn('LICENCIA', aplicables)
        self.assertIn('CURSO_ALTURAS', aplicables)
        self.assertIn('CURSO_CONFINADOS', aplicables)

    # ---------- la cuadrilla ----------

    def test_cabe_en_los_dos_puestos_de_la_cuadrilla(self):
        ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        form = ProgramacionCuadrillaForm()
        conductores = set(form.fields['conductor'].queryset)
        ayudantes = set(form.fields['ayudante'].queryset)
        segundos = set(form.fields['ayudante2'].queryset)
        self.assertIn(self.hibrido, conductores)
        self.assertIn(self.hibrido, ayudantes)
        self.assertIn(self.hibrido, segundos)
        # Los de siempre siguen en su puesto y solo en su puesto.
        self.assertIn(self.conductor, conductores)
        self.assertNotIn(self.conductor, ayudantes)
        self.assertIn(ayudante, ayudantes)
        self.assertNotIn(ayudante, conductores)

    def test_la_planificacion_lo_ofrece_como_conductor_disponible(self):
        planificador = self.persona('plani', 'Planificadores')
        self.entrar(planificador)
        respuesta = self.client.get(reverse('gestion:planificacion'))
        self.assertContains(respuesta, 'Mario')

    def test_retirado_ya_no_se_ofrece_en_ningun_puesto(self):
        self.hibrido.perfil.retirado = True
        self.hibrido.perfil.save()
        form = ProgramacionCuadrillaForm()
        self.assertNotIn(self.hibrido, set(form.fields['conductor'].queryset))
        self.assertNotIn(self.hibrido, set(form.fields['ayudante'].queryset))

    # ---------- de conductor: el correo trae el enlace de firma ----------

    def test_como_conductor_recibe_el_enlace_de_firma_y_no_el_de_la_plataforma(self):
        orden = self.crear(**{'cuadrilla-conductor': self.hibrido.pk})
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, [self.hibrido.email])
        cuerpo = self.cuerpo(correo)

        self.assertIn(self.url_firma(orden), cuerpo)
        self.assertNotIn(
            reverse('gestion:detalle_orden_conductor', kwargs={'pk': orden.pk}), cuerpo,
            "el enlace a la plataforma no le sirve: no tiene usuario")
        self.assertIn('No necesitas entrar a la plataforma', cuerpo)
        self.assertIn('Firma del cliente', cuerpo)

    def test_el_acta_nace_pendiente_de_firma_con_lo_que_definio_el_asesor(self):
        from .models import Manifiesto
        orden = self.crear(**{'cuadrilla-conductor': self.hibrido.pk})
        manifiesto = Manifiesto.objects.get(recorrido__orden=orden)
        self.assertEqual(manifiesto.estado_firma, 'PENDIENTE_FIRMA')
        self.assertEqual(manifiesto.nombre_responsable_empresa,
                         orden.recorridos.get().responsable_empresa)

    def test_el_correo_trae_el_servicio_completo_sin_el_cliente(self):
        """Sin plataforma no ve la hoja del conductor: el checklist va en el correo."""
        orden = self.crear(**{'cuadrilla-conductor': self.hibrido.pk})
        cuerpo = self.cuerpo(mail.outbox[0])
        self.assertIn('Calle 100 # 20-30', cuerpo)
        self.assertIn('Succión de pozo', cuerpo)
        self.assertIn('Registro fotográfico', cuerpo)
        self.assertIn('SUBIR FOTOS', cuerpo)
        self.assertIn('Paleada', cuerpo)
        self.assertNotIn(self.cli.nombre, cuerpo, "decisión de gerencia: sin datos del cliente")
        self.assertNotIn(self.cli.nombre, mail.outbox[0].subject)

    def test_el_conductor_de_siempre_sigue_recibiendo_el_enlace_a_la_plataforma(self):
        from .models import Manifiesto
        orden = self.crear()
        cuerpo = self.cuerpo(mail.outbox[0])
        self.assertIn(reverse('gestion:detalle_orden_conductor', kwargs={'pk': orden.pk}), cuerpo)
        self.assertNotIn('No necesitas entrar a la plataforma', cuerpo)
        self.assertNotIn('Paleada', cuerpo, "el checklist lo ve en su hoja, no en el correo")
        self.assertFalse(Manifiesto.objects.exists(),
                         "al conductor normal el correo no le crea el acta")

    def test_reenviar_desde_el_expediente_manda_el_mismo_enlace_de_firma(self):
        from .models import Manifiesto
        orden = self.crear(**{'cuadrilla-conductor': self.hibrido.pk})
        url_firma = self.url_firma(orden)
        mail.outbox.clear()
        self.client.post(reverse('gestion:detalle_orden', args=[orden.pk]), {
            'submit_reenviar_conductor': '1', 'recorrido': orden.recorridos.get().pk})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.hibrido.email])
        self.assertIn(url_firma, self.cuerpo(mail.outbox[0]))
        self.assertEqual(Manifiesto.objects.count(), 1, "no se duplica el acta")

    def test_sin_orden_no_hay_enlace_de_firma_y_se_avisa(self):
        from django.test import RequestFactory
        from .views import _correo_conductor
        programacion = self.programacion(
            cliente=self.cli, conductor=self.hibrido, vehiculo=self.camion)
        mail.outbox.clear()
        enviado, aviso = _correo_conductor(
            RequestFactory().get('/'), programacion.cuadrillas.get())
        self.assertFalse(enviado)
        self.assertIn('enlace de firma', aviso)
        self.assertEqual(len(mail.outbox), 0)

    def test_el_qr_del_expediente_muestra_el_mismo_enlace_que_el_correo(self):
        from .models import Manifiesto
        orden = self.crear(**{'cuadrilla-conductor': self.hibrido.pk})
        respuesta = self.client.get(
            reverse('gestion:manifiesto_qr', args=[orden.recorridos.get().pk]))
        self.assertContains(respuesta, self.url_firma(orden))
        self.assertEqual(Manifiesto.objects.count(), 1,
                         "el QR reutiliza el acta que creó el correo")

    # ---------- de ayudante: igual que un ayudante ----------

    def test_como_ayudante_funciona_igual_que_un_ayudante(self):
        self.crear(**{'cuadrilla-ayudante': self.hibrido.pk})
        self.assertEqual(len(mail.outbox), 2, "conductor y ayudante")
        correo = next(c for c in mail.outbox if c.to == [self.hibrido.email])
        cuadrilla = Programacion.objects.get().cuadrillas.get()
        cuerpo = self.cuerpo(correo)
        self.assertIn(reverse('gestion:acceso_ayudante', args=[cuadrilla.token_ayudante]), cuerpo)
        self.assertNotIn('No necesitas entrar a la plataforma', cuerpo)
        self.assertNotIn(self.cli.nombre, cuerpo)
        # Su enlace de ayudante abre sin login.
        self.client.logout()
        respuesta = self.client.get(
            reverse('gestion:acceso_ayudante', args=[cuadrilla.token_ayudante]))
        self.assertEqual(respuesta.status_code, 200)

    # ---------- el plan de trabajo ----------

    def test_el_plan_de_trabajo_lo_lista_con_su_cargo(self):
        admin = self.persona('admin', superusuario=True)
        self.entrar(admin)
        respuesta = self.client.get(reverse('planes:plan_dia'))
        self.assertContains(respuesta, self.ROL)
        self.assertContains(respuesta, 'Mario')

    def test_la_ficha_del_plan_le_pide_la_licencia(self):
        admin = self.persona('admin', superusuario=True)
        self.entrar(admin)
        respuesta = self.client.get(reverse('planes:ficha_persona', args=[self.hibrido.pk]))
        self.assertContains(respuesta, 'Licencia de conducción')


# ============================================================
#  REGISTRAR LA DISPOSICIÓN DESDE EL PANEL


# ============================================================
#  DISPOSICIÓN DEL RESIDUO: EL ESTADO VIVE EN LA ORDEN
# ============================================================
class BaseDisposicion(BaseCRM):
    """Escenario común: gestión, un conductor con SS, un cliente y un gestor."""

    def setUp(self):
        self.admin = self.persona('admin', superusuario=True)
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.ayudante = self.persona('ayudante', 'Ayudantes', 'Luis', 'Gómez')
        self.con_ss(self.conductor)
        self.cli = self.cliente()
        self.gestor = Dispositor.objects.get_or_create(
            nombre='ENERGY ORGANIC SAS', defaults={'tipo': 'PROVEEDOR'})[0]
        self.panel = reverse('gestion:trazabilidad_disposiciones')

    def _orden(self, placa='WGY347', pendiente=True, fecha=None, respuesta=None):
        """Una orden convertida: NO → sin disponer; SÍ → dispuesta con el gestor."""
        camion = Vehiculo.objects.filter(placa=placa).first() or self.vehiculo(placa)
        if respuesta is None:
            respuesta = 'NO' if pendiente else 'SI'
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=camion,
            fecha=fecha or timezone.localdate(),
            requiere_disposicion_final=respuesta,
            dispositor_final=self.gestor if respuesta == 'SI' else None)
        return programacion.convertir_en_orden(self.asesor)

    def registrar_desde_panel(self, ordenes, personas=None, **extra):
        datos = {
            'submit_disposicion': '1', 'fecha': timezone.localdate().isoformat(),
            'ordenes': [o.pk for o in ordenes],
            'personas': [p.pk for p in (personas if personas is not None
                                        else [self.conductor, self.ayudante])],
            'dispositor': self.gestor.pk, 'detalle': 'Viaje de la mañana',
        }
        datos.update(extra)
        return self.client.post(self.panel, datos, follow=True)

    @staticmethod
    def estado(orden):
        orden.refresh_from_db()
        return orden.estado_disposicion

    @staticmethod
    def asignaciones():
        from planes.models import Asignacion
        return list(Asignacion.objects.filter(tipo='DISPOSICION_FINAL').order_by('pk'))


class DisposicionDeLaOrdenTests(BaseDisposicion):
    """El corazón del cambio (sep-2026): el camión no lleva estado; la orden sí."""

    def test_con_si_la_orden_queda_dispuesta_al_convertir(self):
        orden = self._orden(pendiente=False)
        self.assertEqual(orden.estado_disposicion, 'DISPUESTA')
        registro = orden.disposicion_vigente
        self.assertEqual(registro.via, 'CONVERTIR')
        self.assertEqual(registro.dispositor, self.gestor)
        self.assertEqual(registro.fecha, orden.programacion_origen.fecha)
        self.assertEqual(registro.registrado_por, self.asesor)
        self.assertIn(self.gestor.nombre, registro.nota)

    def test_con_no_queda_sin_disponer_y_el_destino_es_solo_una_nota(self):
        destino = Dispositor.objects.get_or_create(
            nombre=Dispositor.DEJAR_CARRO_CARGADO, defaults={'tipo': 'INTERNO'})[0]
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.vehiculo('WGY347'),
            requiere_disposicion_final='NO', dispositor_final=destino)
        orden = programacion.convertir_en_orden(self.asesor)
        self.assertEqual(orden.estado_disposicion, 'PENDIENTE')
        self.assertTrue(orden.sin_disponer)
        self.assertFalse(orden.disposiciones.exists(), "sin registro hasta que alguien disponga")
        self.assertFalse(hasattr(Vehiculo, 'cargado'), "el camión no lleva estado")

    def test_sin_respuesta_no_aplica(self):
        orden = self._orden(respuesta='')
        self.assertEqual(orden.estado_disposicion, 'NO_APLICA')
        self.entrar(self.admin)
        self.assertNotContains(self.client.get(self.panel), f'#{orden.numero_orden}')

    def test_registrar_y_deshacer_conservan_el_historial(self):
        orden = self._orden()
        hoy = timezone.localdate()
        registro = orden.registrar_disposicion(
            via='PLAN', fecha=hoy, usuario=self.admin, dispositor=self.gestor, nota='viaje')
        self.assertEqual(self.estado(orden), 'DISPUESTA')
        self.assertEqual(orden.disposicion_vigente, registro)

        orden.deshacer_disposicion(usuario=self.admin, nota='no se hizo')
        self.assertEqual(self.estado(orden), 'PENDIENTE')
        registro.refresh_from_db()
        self.assertTrue(registro.deshecha)
        self.assertEqual(registro.deshecha_por, self.admin)
        self.assertEqual(registro.deshecha_nota, 'no se hizo')
        self.assertIsNotNone(registro.deshecha_en)
        self.assertIsNone(orden.disposicion_vigente)

        orden.registrar_disposicion(via='MANUAL', fecha=hoy, usuario=self.admin, nota='ahora sí')
        self.assertEqual(orden.disposiciones.count(), 2, "el historial no se borra")
        self.assertEqual(orden.disposiciones.filter(deshecha=False).count(), 1)

    def test_la_lista_de_ordenes_filtra_las_sin_disponer(self):
        pendiente = self._orden()
        dispuesta = self._orden(placa='OBB178', pendiente=False)
        self.entrar(self.asesor)
        respuesta = self.client.get(reverse('gestion:lista_ordenes') + '?disposicion=SIN_DISPONER')
        self.assertContains(respuesta, f'#{pendiente.numero_orden}')
        self.assertNotContains(respuesta, f'#{dispuesta.numero_orden}')

    def test_el_tablero_cuenta_las_sin_disponer_y_alerta(self):
        self._orden()
        self._orden(placa='OBB178', pendiente=False)
        self.entrar(self.admin)
        respuesta = self.client.get(reverse('gestion:dashboard'))
        self.assertEqual(respuesta.context['ordenes_sin_disponer'], 1)
        self.assertContains(respuesta, '1 orden sin disponer')
        self.assertNotContains(respuesta, 'Cargados sin disposición')

    def test_el_expediente_muestra_el_estado(self):
        pendiente = self._orden()
        dispuesta = self._orden(placa='OBB178', pendiente=False)
        self.entrar(self.asesor)
        respuesta = self.client.get(reverse('gestion:detalle_orden', args=[pendiente.pk]))
        self.assertContains(respuesta, 'Sin disponer')
        respuesta = self.client.get(reverse('gestion:detalle_orden', args=[dispuesta.pk]))
        self.assertContains(respuesta, 'Dispuesta')
        self.assertContains(respuesta, self.gestor.nombre)
        self.assertContains(respuesta, 'Al convertir la orden')

    def test_el_camion_no_muestra_carga_en_su_lista_ni_en_su_expediente(self):
        orden = self._orden()
        camion = orden.recorridos.get().vehiculo
        con_todos_los_vehiculos(self.asesor)
        self.entrar(self.asesor)
        self.assertNotContains(self.client.get(reverse('gestion:lista_vehiculos')), 'CARGADO')
        respuesta = self.client.get(reverse('gestion:detalle_vehiculo', args=[camion.pk]))
        self.assertNotContains(respuesta, 'Carga de residuo')
        self.assertNotContains(respuesta, 'Marcar como cargado')

    def programar_con_no(self, destino):
        self.entrar(self.asesor)
        return self.client.post(reverse('gestion:crear_programacion'), {
            'fecha': timezone.localdate().isoformat(), 'cliente': self.cli.pk,
            'hora_ingreso_bodega': '06:00', 'sitio_inicio': '', 'hora_servicio': '08:00',
            'sede_cliente': '', 'tercero': '', 'direccion': 'Calle 100 # 20-30',
            'observaciones_servicio': 'Succión', 'paleada': '', 'bascula': '',
            'bascula_sitio': '', 'registro_fotografico': '', 'responsable_sg': '',
            'requiere_disposicion_final': 'NO', 'dispositor_final': '',
            'destino_sin_disposicion': Dispositor.objects.get(nombre=destino).pk,
            'trasiego_vehiculo': '', 'nombre_contacto_recibe': 'Quien recibe',
            'cuadrilla-conductor': self.conductor.pk,
            'cuadrilla-vehiculo': self.vehiculo('WGY347').pk,
            'cuadrilla-ayudante': '', 'cuadrilla-ayudante2': '',
        }, follow=True)

    def test_al_programar_con_no_se_avisa_que_la_orden_queda_sin_disponer(self):
        respuesta = self.programar_con_no(Dispositor.DEJAR_CARRO_CARGADO)
        self.assertContains(respuesta, 'queda SIN DISPONER')
        self.assertEqual(OrdenServicio.objects.get().estado_disposicion, 'PENDIENTE')

    def test_no_hay_disposicion_no_deja_la_orden_pendiente(self):
        """Oct-2026: NO + «NO HAY DISPOSICIÓN» = no hay nada que disponer."""
        respuesta = self.programar_con_no(Dispositor.SIN_DISPOSICION)
        self.assertNotContains(respuesta, 'queda SIN DISPONER')
        self.assertContains(respuesta, 'no queda pendiente en Disposiciones')
        orden = OrdenServicio.objects.get()
        self.assertEqual(orden.estado_disposicion, 'NO_APLICA')
        self.entrar(self.admin)
        panel = self.client.get(self.panel)
        self.assertNotIn(orden.pk, [f['orden'].pk for f in panel.context['pendientes']])

    def test_corregir_la_orden_a_no_hay_disposicion_la_saca_del_pendiente_y_viceversa(self):
        self.programar_con_no(Dispositor.DEJAR_CARRO_CARGADO)
        orden = OrdenServicio.objects.get()
        programacion = orden.programacion_origen
        self.assertEqual(orden.estado_disposicion, 'PENDIENTE')
        from .views import _sincronizar_orden_desde_programacion
        programacion.dispositor_final = Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION)
        programacion.save()
        avisos = _sincronizar_orden_desde_programacion(programacion, orden)
        self.assertEqual(self.estado(orden), 'NO_APLICA')
        self.assertTrue(any('salió del apartado' in a for a in avisos))
        programacion.dispositor_final = Dispositor.objects.get(nombre=Dispositor.DEJAR_CARRO_CARGADO)
        programacion.save()
        _sincronizar_orden_desde_programacion(programacion, orden)
        self.assertEqual(self.estado(orden), 'PENDIENTE')


class CorreccionManualDisposicionTests(BaseDisposicion):
    """Los administradores corrigen el estado desde el expediente, con nota."""

    def setUp(self):
        super().setUp()
        self.entrar(self.admin)

    def url(self, orden):
        return reverse('gestion:detalle_orden', args=[orden.pk])

    def test_marcar_dispuesta_a_mano_deja_registro_manual(self):
        orden = self._orden()
        ayer = timezone.localdate() - datetime.timedelta(days=1)
        respuesta = self.client.post(self.url(orden), {
            'submit_marcar_dispuesta': '1', 'fecha': ayer.isoformat(),
            'dispositor': self.gestor.pk, 'nota': 'se dispuso y no quedó registrado'},
            follow=True)
        self.assertContains(respuesta, 'queda DISPUESTA')
        self.assertEqual(self.estado(orden), 'DISPUESTA')
        registro = orden.disposicion_vigente
        self.assertEqual(registro.via, 'MANUAL')
        self.assertEqual(registro.fecha, ayer)
        self.assertEqual(registro.dispositor, self.gestor)
        self.assertEqual(registro.registrado_por, self.admin)
        self.assertIn('se dispuso y no quedó registrado', registro.nota)

    def test_sin_nota_no_se_corrige_nada(self):
        orden = self._orden()
        respuesta = self.client.post(self.url(orden), {
            'submit_marcar_dispuesta': '1', 'fecha': timezone.localdate().isoformat(),
            'nota': '  '}, follow=True)
        self.assertContains(respuesta, 'Escribe por qué')
        self.assertEqual(self.estado(orden), 'PENDIENTE')

    def test_la_fecha_futura_se_rechaza(self):
        orden = self._orden()
        manana = timezone.localdate() + datetime.timedelta(days=1)
        respuesta = self.client.post(self.url(orden), {
            'submit_marcar_dispuesta': '1', 'fecha': manana.isoformat(), 'nota': 'x'},
            follow=True)
        self.assertContains(respuesta, 'no puede ser futuro')
        self.assertEqual(self.estado(orden), 'PENDIENTE')

    def test_marcar_sin_disponer_deshace_el_registro_con_la_razon(self):
        orden = self._orden(pendiente=False)
        registro = orden.disposicion_vigente
        respuesta = self.client.post(self.url(orden), {
            'submit_marcar_sin_disponer': '1', 'nota': 'el viaje no se hizo'}, follow=True)
        self.assertContains(respuesta, 'queda SIN DISPONER')
        self.assertEqual(self.estado(orden), 'PENDIENTE')
        registro.refresh_from_db()
        self.assertTrue(registro.deshecha)
        self.assertEqual(registro.deshecha_por, self.admin)
        self.assertIn('el viaje no se hizo', registro.deshecha_nota)
        # El historial queda a la vista en el expediente.
        self.assertContains(self.client.get(self.url(orden)), 'deshecha')

    def test_solo_los_administradores_ven_y_usan_la_correccion(self):
        orden = self._orden()
        self.assertContains(self.client.get(self.url(orden)), 'Corregir a mano')
        self.entrar(self.asesor)
        self.assertNotContains(self.client.get(self.url(orden)), 'Corregir a mano')
        respuesta = self.client.post(self.url(orden), {
            'submit_marcar_dispuesta': '1', 'fecha': timezone.localdate().isoformat(),
            'nota': 'intento'})
        self.assertEqual(respuesta.status_code, 403)
        self.assertEqual(self.estado(orden), 'PENDIENTE')


class TrazabilidadDisposicionesTests(BaseDisposicion):
    """El panel: una fila por orden con su estado real, solo administradores."""

    def setUp(self):
        super().setUp()
        self.entrar(self.admin)

    def test_solo_administradores(self):
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(self.panel).status_code, 403)
        self.assertEqual(self.client.get(reverse('gestion:trazabilidad_disposiciones_excel')).status_code, 403)

    def test_solo_las_pendientes_en_orden_consecutivo_y_sin_paginas(self):
        hace_9 = timezone.localdate() - datetime.timedelta(days=9)
        b = self._orden(placa='OBB178', fecha=hace_9)
        dispuesta = self._orden(placa='WNO623', pendiente=False)
        self._orden(placa='OBC727', respuesta='')          # NO_APLICA: no sale
        d = self._orden()
        respuesta = self.client.get(self.panel)
        contenido = respuesta.content.decode()
        self.assertEqual(respuesta.context['n_pendientes'], 2)
        self.assertEqual([f['orden'].pk for f in respuesta.context['filas']], [b.pk, d.pk],
                         "solo las sin disponer, por número")
        self.assertIn('9 días', contenido)
        self.assertIn('OBB178', contenido)
        self.assertNotIn(f'#{dispuesta.numero_orden}', contenido, "lo dispuesto no sale aquí")
        self.assertNotIn('Dispuesta', contenido)
        self.assertNotIn('submit_deshacer', contenido)
        self.assertNotIn('page=', contenido)
        self.assertNotIn('Mostrando', contenido, "sin paginación")

    def test_todas_las_pendientes_salen_en_una_sola_pagina(self):
        for i in range(34):
            self._orden(placa=f'P{i:05d}')
        respuesta = self.client.get(self.panel)
        self.assertEqual(len(respuesta.context['filas']), 34)
        self.assertContains(respuesta, '34 órdenes sin disponer')
        self.assertNotContains(respuesta, 'page=')

    def test_los_filtros(self):
        """Filtran la tabla; los contadores y el popup no dependen del filtro."""
        una = self._orden()
        otra = self._orden(placa='OBB178')

        def filas(consulta):
            respuesta = self.client.get(self.panel + consulta)
            self.assertEqual(respuesta.context['n_pendientes'], 2)
            self.assertEqual(len(respuesta.context['pendientes']), 2)
            return [f['orden'].pk for f in respuesta.context['filas']]

        self.assertEqual(filas('?placa=OBB'), [otra.pk])
        self.assertEqual(filas(f'?q={una.numero_orden}'), [una.pk])
        self.assertEqual(filas('?q=Transportes'), [una.pk, otra.pk])
        self.assertEqual(filas('?q=nadie'), [])

    def test_lo_dispuesto_desde_el_panel_sale_de_la_lista_y_queda_en_el_expediente(self):
        orden = self._orden()
        self.registrar_desde_panel([orden])
        self.assertNotContains(self.client.get(self.panel), f'#{orden.numero_orden}')
        expediente = self.client.get(reverse('gestion:detalle_orden', args=[orden.pk]))
        self.assertContains(expediente, 'Dispuesta')
        self.assertContains(expediente, 'Plan de trabajo')
        self.assertContains(expediente, 'Carlos Pérez, Luis Gómez')

    def test_el_excel_sale_con_el_filtro(self):
        self._orden()
        respuesta = self.client.get(reverse('gestion:trazabilidad_disposiciones_excel') + '?placa=WGY')
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('spreadsheet', respuesta['Content-Type'])


class HistorialDisposicionesTests(BaseDisposicion):
    """
    El historial (oct-2026): todo lo ya dispuesto, de lo más reciente a lo más
    viejo, solo para administradores, con corrección sin borrar nada.
    """

    def setUp(self):
        super().setUp()
        self.entrar(self.admin)
        self.historial = reverse('gestion:historial_disposiciones')

    def corregir(self, registro, **datos):
        base = {'registro': registro.pk, 'nota': 'quedó mal'}
        base.update(datos)
        return self.client.post(self.historial, base, follow=True)

    def test_solo_administradores_y_superusuario(self):
        self.assertEqual(self.client.get(self.historial).status_code, 200)
        for persona in (self.asesor, self.conductor):
            self.entrar(persona)
            self.assertEqual(self.client.get(self.historial).status_code, 403)
            respuesta = self.client.post(self.historial, {'registro': 1, 'nota': 'x', 'submit_deshacer': '1'})
            self.assertEqual(respuesta.status_code, 403)

    def test_lista_lo_dispuesto_de_lo_mas_reciente_a_lo_mas_viejo(self):
        hace_5 = timezone.localdate() - datetime.timedelta(days=5)
        vieja = self._orden(placa='OBB178', pendiente=False, fecha=hace_5)
        vieja.disposiciones.update(fecha=hace_5)
        reciente = self._orden(placa='WNO623')
        self.registrar_desde_panel([reciente])
        pendiente = self._orden(placa='OBC727')

        respuesta = self.client.get(self.historial)
        filas = respuesta.context['filas']
        self.assertEqual([f['orden'].pk for f in filas], [reciente.pk, vieja.pk])
        contenido = respuesta.content.decode()
        self.assertNotIn(f'#{pendiente.numero_orden}', contenido, "lo que se debe no es historial")
        self.assertIn('Carlos Pérez, Luis Gómez', contenido, "quiénes hicieron el viaje")
        self.assertIn('Plan de trabajo', contenido)
        self.assertIn('Al convertir la orden', contenido)
        self.assertIn('ENERGY ORGANIC SAS', contenido)
        self.assertIn('WNO623', contenido)
        self.assertEqual(respuesta.context['n_vigentes'], 2)
        self.assertEqual(respuesta.context['n_pendientes'], 1)

    def test_los_filtros(self):
        hace_5 = timezone.localdate() - datetime.timedelta(days=5)
        una = self._orden(pendiente=False)
        otra = self._orden(placa='OBB178', pendiente=False, fecha=hace_5)
        otra.disposiciones.update(fecha=hace_5, dispositor=None)
        deshecha = self._orden(placa='OBC727', pendiente=False)
        deshecha.deshacer_disposicion(usuario=self.admin, nota='no se hizo')

        def pks(consulta):
            return [f['orden'].pk for f in self.client.get(self.historial + consulta).context['filas']]

        self.assertEqual(pks(''), [una.pk, otra.pk], "por defecto solo las vigentes")
        self.assertEqual(pks('?estado=deshechas'), [deshecha.pk])
        self.assertEqual(pks('?estado=todas'), [deshecha.pk, una.pk, otra.pk],
                         "mismo día: la registrada de último va primero")
        self.assertEqual(pks(f'?q={otra.numero_orden}'), [otra.pk])
        self.assertEqual(pks('?q=Transportes'), [una.pk, otra.pk])
        self.assertEqual(pks(f'?gestor={self.gestor.pk}'), [una.pk])
        self.assertEqual(pks('?via=CONVERTIR'), [una.pk, otra.pk])
        self.assertEqual(pks('?via=PLAN'), [])
        self.assertEqual(pks(f'?desde={timezone.localdate().isoformat()}'), [una.pk])
        self.assertEqual(pks(f'?hasta={hace_5.isoformat()}'), [otra.pk])
        self.assertEqual(pks('?desde=basura&estado=cualquiera'), [una.pk, otra.pk],
                         "un filtro malformado no rompe ni filtra")

    def test_corregir_dia_y_gestor_deja_el_viejo_deshecho_y_crea_el_corregido(self):
        orden = self._orden()
        self.registrar_desde_panel([orden])
        viejo = orden.disposicion_vigente
        asignacion = self.asignaciones()[0]
        ayer = timezone.localdate() - datetime.timedelta(days=1)
        otro_gestor = Dispositor.objects.create(nombre='RELLENO SUR', tipo='PROVEEDOR')

        respuesta = self.corregir(viejo, submit_corregir='1', fecha=ayer.isoformat(),
                                  dispositor=otro_gestor.pk, nota='el viaje fue ayer')
        self.assertContains(respuesta, 'corregida')
        self.assertEqual(self.estado(orden), 'DISPUESTA')
        viejo.refresh_from_db()
        self.assertTrue(viejo.deshecha, "no se borra: queda deshecho con la razón")
        self.assertEqual(viejo.deshecha_por, self.admin)
        self.assertIn('el viaje fue ayer', viejo.deshecha_nota)
        nuevo = orden.disposicion_vigente
        self.assertNotEqual(nuevo.pk, viejo.pk)
        self.assertEqual(nuevo.via, 'MANUAL')
        self.assertEqual(nuevo.fecha, ayer)
        self.assertEqual(nuevo.dispositor, otro_gestor)
        self.assertEqual(nuevo.registrado_por, self.admin)
        self.assertIn('el viaje fue ayer', nuevo.nota)
        # El corregido sigue atado a la actividad del plan: quitarla lo deshace.
        self.assertIn(nuevo, asignacion.disposiciones.all())
        self.assertEqual(nuevo.personas, ['Carlos Pérez', 'Luis Gómez'])
        asignacion.deshacer_disposicion()
        self.assertEqual(self.estado(orden), 'PENDIENTE')

    def test_corregir_sin_cambios_no_toca_nada(self):
        orden = self._orden(pendiente=False)
        registro = orden.disposicion_vigente
        respuesta = self.corregir(registro, submit_corregir='1', fecha=registro.fecha.isoformat(),
                                  dispositor=self.gestor.pk)
        self.assertContains(respuesta, 'no se cambió nada')
        self.assertEqual(orden.disposiciones.count(), 1)
        self.assertFalse(orden.disposicion_vigente.deshecha)

    def test_sin_nota_o_con_fecha_futura_no_se_corrige(self):
        orden = self._orden(pendiente=False)
        registro = orden.disposicion_vigente
        manana = timezone.localdate() + datetime.timedelta(days=1)
        respuesta = self.corregir(registro, submit_corregir='1', fecha=manana.isoformat(), nota=' ')
        self.assertContains(respuesta, 'Escribe por qué')
        respuesta = self.corregir(registro, submit_corregir='1', fecha=manana.isoformat())
        self.assertContains(respuesta, 'no puede ser futuro')
        respuesta = self.corregir(registro, submit_corregir='1', fecha='')
        self.assertContains(respuesta, 'Elige el día')
        self.assertEqual(orden.disposiciones.count(), 1)
        self.assertEqual(orden.disposicion_vigente.pk, registro.pk)

    def test_marcar_sin_disponer_desde_el_historial(self):
        orden = self._orden(pendiente=False)
        registro = orden.disposicion_vigente
        respuesta = self.corregir(registro, submit_deshacer='1', nota='el viaje no se hizo')
        self.assertContains(respuesta, 'queda SIN DISPONER')
        self.assertEqual(self.estado(orden), 'PENDIENTE')
        registro.refresh_from_db()
        self.assertTrue(registro.deshecha)
        self.assertIn('el viaje no se hizo', registro.deshecha_nota)
        # Vuelve a salir en el panel de lo que se debe y en el historial como deshecha.
        self.assertContains(self.client.get(self.panel), f'#{orden.numero_orden}')
        self.assertContains(self.client.get(self.historial + '?estado=deshechas'), 'Deshecha')
        self.assertContains(self.client.get(self.historial + '?estado=deshechas'), 'data-modo="restaurar"')

    def test_restaurar_una_deshecha_vuelve_a_disponer_la_orden(self):
        orden = self._orden(pendiente=False)
        registro = orden.disposicion_vigente
        orden.deshacer_disposicion(usuario=self.admin, nota='error')
        respuesta = self.corregir(registro, submit_restaurar='1', nota='se deshizo por error')
        self.assertContains(respuesta, 'vuelve a quedar DISPUESTA')
        self.assertEqual(self.estado(orden), 'DISPUESTA')
        nuevo = orden.disposicion_vigente
        self.assertNotEqual(nuevo.pk, registro.pk)
        self.assertEqual(nuevo.fecha, registro.fecha)
        self.assertEqual(nuevo.dispositor, registro.dispositor)
        self.assertEqual(nuevo.via, 'MANUAL')
        self.assertIn('se deshizo por error', nuevo.nota)

    def test_una_deshecha_no_se_restaura_si_la_orden_ya_tiene_otra_vigente(self):
        orden = self._orden(pendiente=False)
        vieja = orden.disposicion_vigente
        orden.deshacer_disposicion(usuario=self.admin, nota='error')
        orden.registrar_disposicion(via='MANUAL', fecha=timezone.localdate(), usuario=self.admin)
        respuesta = self.client.get(self.historial + '?estado=deshechas')
        self.assertNotContains(respuesta, 'data-modo="restaurar"')
        respuesta = self.corregir(vieja, submit_restaurar='1')
        self.assertContains(respuesta, 'ya tiene otra disposición')
        self.assertEqual(orden.disposiciones.filter(deshecha=False).count(), 1)

    def test_las_disposiciones_sin_usuario_registrador_tambien_salen(self):
        """Las migradas no tienen quién las registró ni quién las deshizo."""
        orden = self._orden(pendiente=False)
        orden.disposiciones.update(registrado_por=None)
        orden.deshacer_disposicion(usuario=None, nota='migrada')
        respuesta = self.client.get(self.historial + '?estado=todas')
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'migrada')

    def test_el_panel_enlaza_al_historial(self):
        self.assertContains(self.client.get(self.panel), self.historial)


class RegistrarDisposicionDesdePanelTests(BaseDisposicion):
    """
    El panel registra la disposición con un popup por pasos: se marcan las
    ÓRDENES sin disponer y se dice quién hizo el viaje, qué día y a cuál
    gestor. Es la misma actividad del plan de trabajo, así que lo registrado
    aquí aparece allá y viceversa; deshacer quita el viaje entero.
    """

    def setUp(self):
        super().setUp()
        self.entrar(self.admin)

    def test_la_disposicion_guarda_su_hora_de_inicio_y_la_final_opcional(self):
        una = self._orden()
        self.registrar_desde_panel([una], personas=[self.conductor], **{
            f'hora_{self.conductor.pk}': '07:30', f'hora_fin_{self.conductor.pk}': '11:00'})
        asignacion = self.asignaciones()[0]
        self.assertEqual(asignacion.hora, datetime.time(7, 30))
        self.assertEqual(asignacion.hora_fin, datetime.time(11, 0))
        self.assertEqual(asignacion.horario, '07:30–11:00')
        self.assertEqual(self.estado(una), 'DISPUESTA')

    def test_cada_persona_lleva_sus_propios_tiempos_y_descuentos(self):
        """Oct-2026: el paso «Tiempos» pide horas, casilla y descuentos de cada uno."""
        una = self._orden()
        c, a = self.conductor.pk, self.ayudante.pk
        self.registrar_desde_panel([una], **{
            f'hora_{c}': '06:00', f'hora_fin_{c}': '14:00', f'suma_horas_{c}': '1',
            f'des_horas_{c}': ['1', '0'], f'des_minutos_{c}': ['0', '15'],
            f'des_motivo_{c}': ['Almuerzo', 'Pausa'],
            f'hora_{a}': '07:00', f'hora_fin_{a}': '12:00'})
        por_persona = {x.persona_id: x for x in self.asignaciones()}
        del_conductor, del_ayudante = por_persona[c], por_persona[a]
        self.assertEqual((del_conductor.horario, del_conductor.suma_horas), ('06:00–14:00', True))
        self.assertEqual([(d.minutos, d.motivo) for d in del_conductor.descuentos.all()],
                         [(60, 'Almuerzo'), (15, 'Pausa')])
        self.assertEqual((del_ayudante.horario, del_ayudante.suma_horas), ('07:00–12:00', False))
        self.assertFalse(del_ayudante.descuentos.exists())
        self.assertEqual(self.estado(una), 'DISPUESTA')
        # El centro de control liquida a cada uno lo suyo.
        hoy = timezone.localdate()
        horas = self.client.get(reverse('gestion:centro_control_persona', args=[c]),
                                {'desde': hoy.isoformat(), 'hasta': hoy.isoformat()}).context['horas']
        self.assertEqual(horas['actividades'], '6 h 45 min')
        horas = self.client.get(reverse('gestion:centro_control_persona', args=[a]),
                                {'desde': hoy.isoformat(), 'hasta': hoy.isoformat()}).context['horas']
        self.assertEqual(horas['actividades'], '0 h', "sin la casilla no suma")

    def test_los_tiempos_de_una_persona_se_validan_con_su_nombre(self):
        una = self._orden()
        c = self.conductor.pk
        nombre = self.conductor.get_full_name() or self.conductor.username
        casos = [
            ({f'suma_horas_{c}': '1', f'hora_{c}': '07:00'}, 'escribe la hora de inicio y la final'),
            ({f'hora_{c}': '07:00', f'hora_fin_{c}': '08:00', f'suma_horas_{c}': '1',
              f'des_horas_{c}': ['2'], f'des_minutos_{c}': ['0'], f'des_motivo_{c}': ['Almuerzo']},
             'son más que el tiempo entre las dos horas'),
            ({f'hora_{c}': '07:00', f'hora_fin_{c}': '08:00',
              f'des_horas_{c}': ['0'], f'des_minutos_{c}': ['30'], f'des_motivo_{c}': ['Almuerzo']},
             'Para descontar horas, marca'),
        ]
        for extra, mensaje in casos:
            with self.subTest(mensaje=mensaje):
                respuesta = self.registrar_desde_panel([una], **extra)
                self.assertContains(respuesta, f'{nombre}: ')
                self.assertContains(respuesta, mensaje)
                self.assertEqual(self.asignaciones(), [])
                self.assertEqual(self.estado(una), 'PENDIENTE')

    def test_el_vehiculo_del_viaje_se_elige_y_queda_en_el_plan(self):
        """Oct-2026: el paso «Viaje» pide el vehículo; si no se elige, quedan las placas de las órdenes."""
        una = self._orden(placa='WGY347')
        otra = self._orden(placa='OBC727')
        pantalla = self.client.get(self.panel)
        self.assertContains(pantalla, 'name="vehiculo"')
        self.assertContains(pantalla, 'Vehículo del viaje')
        viaje = self.vehiculo('VCP886')
        self.registrar_desde_panel([una, otra], vehiculo=viaje.pk)
        asignacion = self.asignaciones()[0]
        self.assertEqual([v.placa for v in asignacion.vehiculos.all()], ['VCP886'])
        self.assertEqual(self.estado(una), 'DISPUESTA')
        self.assertEqual(self.estado(otra), 'DISPUESTA')
        # Sin elegir: las placas de las órdenes, como siempre.
        tercera = self._orden(placa='WGY347')
        self.registrar_desde_panel([tercera])
        self.assertEqual([v.placa for v in self.asignaciones()[-1].vehiculos.all()], ['WGY347'])
        # Un vehículo inexistente no registra nada.
        cuarta = self._orden(placa='WGY347')
        respuesta = self.registrar_desde_panel([cuarta], vehiculo=999999)
        self.assertContains(respuesta, 'ya no existe')
        self.assertEqual(self.estado(cuarta), 'PENDIENTE')

    def test_la_hora_final_sola_o_anterior_no_registra_la_disposicion(self):
        una = self._orden()
        c = self.conductor.pk
        for hora, hora_fin in (('', '11:00'), ('11:00', '07:30')):
            with self.subTest(hora=hora, hora_fin=hora_fin):
                self.registrar_desde_panel([una], **{f'hora_{c}': hora, f'hora_fin_{c}': hora_fin})
                self.assertEqual(self.asignaciones(), [])
                self.assertEqual(self.estado(una), 'PENDIENTE')

    def test_el_popup_pide_la_hora_final(self):
        # Paso «Tiempos»: la plantilla de la tarjeta de cada persona.
        self._orden()
        pantalla = self.client.get(self.panel)
        self.assertContains(pantalla, 'name="hora_fin___ID__"')
        self.assertContains(pantalla, 'name="suma_horas___ID__"')
        self.assertContains(pantalla, 'name="des_motivo___ID__"')
        self.assertContains(pantalla, '<span class="n">4</span>Confirmar', html=False)

    def test_el_popup_ofrece_solo_las_pendientes_y_los_datos_del_viaje(self):
        pendiente = self._orden()
        self._orden(placa='OBB178', pendiente=False)
        respuesta = self.client.get(self.panel)
        contenido = respuesta.content.decode()
        self.assertEqual(contenido.count('name="ordenes" value='), 1, "la dispuesta no lleva casilla")
        self.assertIn(f'name="ordenes" value="{pendiente.pk}"', contenido)
        self.assertContains(respuesta, 'Registrar disposición')
        self.assertContains(respuesta, 'Carlos Pérez')
        self.assertContains(respuesta, 'Luis Gómez')
        self.assertContains(respuesta, self.gestor.nombre)
        self.assertContains(respuesta, f'value="{timezone.localdate():%Y-%m-%d}"')
        # Los cuatro pasos (oct-2026: se sumó «Tiempos») y la estructura que el CSS/JS esperan (label>input).
        self.assertEqual(contenido.count('class="dz-paso-tab"'), 4)
        self.assertIn('aria-current="step"', contenido)
        self.assertRegex(contenido, r'<label class="dz-orden"[^>]*>\s*<input type="checkbox"[^>]*name="ordenes"')
        self.assertRegex(contenido, r'<label><input type="checkbox" name="personas" value="\d+" data-nombre="Carlos Pérez"[^>]*>')
        self.assertNotIn("closest('li')", contenido)
        self.assertNotIn('bootstrap.Modal', contenido)

    def test_las_pendientes_van_en_orden_consecutivo_con_su_placa(self):
        # La segunda orden tiene el servicio MÁS viejo: aun así va después,
        # porque el orden es por número (pedido del usuario).
        primera = self._orden()
        segunda = self._orden(placa='OBB178', fecha=timezone.localdate() - datetime.timedelta(days=9))
        contenido = self.client.get(self.panel).content.decode()
        self.assertLess(contenido.index(f'#{primera.numero_orden}</span>'),
                        contenido.index(f'#{segunda.numero_orden}</span>'))
        self.assertIn('OBB178', contenido)
        self.assertIn('Marcar las visibles', contenido)

    def test_sin_pendientes_no_hay_popup(self):
        self._orden(pendiente=False)
        pantalla = self.client.get(self.panel)
        self.assertNotContains(pantalla, 'id="dz-modal"')
        self.assertNotContains(pantalla, 'data-bs-target="#dz-modal"')

    def test_registrar_crea_la_actividad_en_el_plan_de_ese_dia_y_dispone_las_ordenes(self):
        from planes.models import PlanDia
        una = self._orden()
        otra = self._orden(placa='OBB178')
        ayer = timezone.localdate() - datetime.timedelta(days=1)

        respuesta = self.registrar_desde_panel([una, otra], fecha=ayer.isoformat())

        self.assertContains(respuesta, f'plan del {ayer:%d/%m/%Y}')
        creadas = self.asignaciones()
        self.assertEqual([a.persona for a in creadas], [self.conductor, self.ayudante])
        self.assertTrue(all(a.plan.fecha == ayer for a in creadas))
        self.assertEqual(PlanDia.objects.get().fecha, ayer)
        self.assertEqual({v.placa for v in creadas[0].vehiculos.all()}, {'WGY347', 'OBB178'})
        for orden in (una, otra):
            self.assertEqual(self.estado(orden), 'DISPUESTA')
            registro = orden.disposicion_vigente
            self.assertEqual(registro.via, 'PLAN')
            self.assertEqual(registro.fecha, ayer)
            self.assertEqual(registro.dispositor, self.gestor)
            self.assertEqual(registro.personas, ['Carlos Pérez', 'Luis Gómez'])
        self.assertEqual(set(creadas[0].disposiciones.all()), set(creadas[1].disposiciones.all()))

    def test_lo_registrado_aqui_se_ve_en_el_plan(self):
        orden = self._orden()
        ayer = timezone.localdate() - datetime.timedelta(days=1)
        self.registrar_desde_panel([orden], fecha=ayer.isoformat())
        plan = self.client.get(f"{reverse('planes:plan_dia')}?fecha={ayer.isoformat()}")
        self.assertContains(plan, 'Disposición final')
        self.assertContains(plan, f'#{orden.numero_orden}')

    def test_sin_personas_no_escribe_y_avisa(self):
        orden = self._orden()
        respuesta = self.registrar_desde_panel([orden], personas=[])
        self.assertContains(respuesta, 'Marca al menos una persona')
        self.assertEqual(self.asignaciones(), [])
        self.assertEqual(self.estado(orden), 'PENDIENTE')

    def test_una_orden_ya_dispuesta_no_se_dispone_dos_veces(self):
        orden = self._orden()
        self.registrar_desde_panel([orden])
        respuesta = self.registrar_desde_panel([orden])
        self.assertContains(respuesta, 'Marca cuál orden')
        self.assertEqual(len(self.asignaciones()), 2, "solo el primer viaje")
        self.assertEqual(orden.disposiciones.count(), 1)

    def test_el_dia_del_viaje_no_puede_ser_futuro(self):
        orden = self._orden()
        manana = timezone.localdate() + datetime.timedelta(days=1)
        respuesta = self.registrar_desde_panel([orden], fecha=manana.isoformat())
        self.assertContains(respuesta, 'no puede ser futuro')
        self.assertEqual(self.estado(orden), 'PENDIENTE')

    def test_avisa_por_correo_solo_si_se_marca(self):
        una = self._orden()
        otra = self._orden(placa='OBB178')
        mail.outbox.clear()
        self.registrar_desde_panel([una])
        self.assertEqual(len(mail.outbox), 0)
        self.registrar_desde_panel([otra], notificar='1')
        self.assertEqual(sorted(c.to[0] for c in mail.outbox),
                         sorted([self.conductor.email, self.ayudante.email]))

    def test_lo_registrado_aqui_se_deshace_desde_el_plan(self):
        orden = self._orden()
        self.registrar_desde_panel([orden])
        self.assertNotContains(self.client.get(self.panel), f'#{orden.numero_orden}')
        asignacion = self.asignaciones()[0]
        self.client.post(reverse('planes:eliminar_asignacion', args=[asignacion.pk]),
                         {'fecha': timezone.localdate().isoformat()})
        self.assertEqual(self.estado(orden), 'DISPUESTA', "quitar a uno deja al otro encargado")
        self.assertEqual(len(self.asignaciones()), 1)
        otra = self.asignaciones()[0]
        self.client.post(reverse('planes:eliminar_asignacion', args=[otra.pk]),
                         {'fecha': timezone.localdate().isoformat()})
        self.assertEqual(self.estado(orden), 'PENDIENTE')
        self.assertTrue(orden.disposiciones.get().deshecha, "el historial queda")
        self.assertContains(self.client.get(self.panel), f'#{orden.numero_orden}')

    def test_el_panel_ya_no_deshace_por_post(self):
        orden = self._orden()
        self.registrar_desde_panel([orden])
        asignacion = self.asignaciones()[0]
        respuesta = self.client.post(self.panel, {
            'submit_deshacer': '1', 'asignacion': asignacion.pk}, follow=True)
        self.assertContains(respuesta, 'No se reconoció la acción')
        self.assertEqual(self.estado(orden), 'DISPUESTA')

    def test_solo_administradores_registran(self):
        orden = self._orden()
        self.entrar(self.asesor)
        respuesta = self.client.post(self.panel, {
            'submit_disposicion': '1', 'fecha': timezone.localdate().isoformat(),
            'ordenes': [orden.pk], 'personas': [self.conductor.pk]})
        self.assertEqual(respuesta.status_code, 403)
        self.assertEqual(self.asignaciones(), [])
        self.assertEqual(self.estado(orden), 'PENDIENTE')


class CuadrarPendientesTests(BaseDisposicion):
    """
    El comando que deja las órdenes sin disponer EXACTAMENTE como la foto de
    la oficina (hasta la #22279): las que faltan vuelven a pendientes, las que
    sobran quedan dispuestas por «reporte», lo posterior no se toca.
    """

    def correr(self, *argumentos, foto=None, tope=None):
        from io import StringIO
        from django.core.management import call_command
        from .management.commands import cuadrar_pendientes
        salida = StringIO()
        tope = tope if tope is not None else cuadrar_pendientes.TOPE
        with patch.dict(cuadrar_pendientes.FOTO, foto or {}, clear=True), \
                patch.object(cuadrar_pendientes, 'TOPE', tope):
            call_command('cuadrar_pendientes', *argumentos, stdout=salida)
        return salida.getvalue()

    @staticmethod
    def fila(orden, placa='WGY347', cliente=None):
        recorrido = orden.recorridos.first()
        return (cliente or orden.cliente.nombre,
                recorrido.fecha_recorrido.strftime('%d/%m/%Y'), 'WILLIAM', 'JULIO', placa)

    def test_la_vista_previa_dice_que_falta_y_que_sobra_sin_escribir(self):
        sobra = self._orden()                                       # pendiente, no en la foto
        falta = self._orden(placa='OBB178', pendiente=False)         # en la foto, dispuesta
        salida = self.correr(foto={falta.numero_orden: self.fila(falta, 'OBB178')})
        self.assertIn('FALTAN', salida)
        self.assertIn(f"+ #{falta.numero_orden}", salida)
        self.assertIn('SOBRAN', salida)
        self.assertIn(f"− #{sobra.numero_orden}", salida)
        self.assertIn('Vista previa', salida)
        self.assertEqual(self.estado(sobra), 'PENDIENTE')
        self.assertEqual(self.estado(falta), 'DISPUESTA')

    def test_confirmar_cuadra_y_deja_el_historial(self):
        sobra = self._orden()
        falta = self._orden(placa='OBB178', pendiente=False)
        registro = falta.disposicion_vigente
        salida = self.correr('--confirmar', foto={falta.numero_orden: self.fila(falta, 'OBB178')})
        self.assertIn('y solo esas, quedaron sin disponer', salida)
        self.assertEqual(self.estado(falta), 'PENDIENTE')
        registro.refresh_from_db()
        self.assertTrue(registro.deshecha)
        self.assertIn('foto de la oficina', registro.deshecha_nota)
        self.assertEqual(self.estado(sobra), 'DISPUESTA')
        self.assertEqual(sobra.disposicion_vigente.via, 'REPORTE')
        self.assertEqual(sobra.disposicion_vigente.fecha, datetime.date(2026, 9, 14))

    def test_no_toca_lo_pendiente_posterior_a_la_foto(self):
        vieja = self._orden()
        nueva = self._orden(placa='OBB178')
        salida = self.correr('--confirmar', foto={}, tope=vieja.numero_orden)
        self.assertIn('POSTERIORES A LA FOTO', salida)
        self.assertEqual(self.estado(vieja), 'DISPUESTA')
        self.assertEqual(self.estado(nueva), 'PENDIENTE', "residuo vivo: intacto")
        self.assertIn('posterior(es) a la foto, intactas', salida)

    def test_es_idempotente(self):
        orden = self._orden()
        foto = {orden.numero_orden: self.fila(orden)}
        self.assertIn('ya está como la foto', self.correr('--confirmar', foto=foto))

    def test_avisa_las_diferencias_sin_escribirlas(self):
        orden = self._orden()
        salida = self.correr(foto={orden.numero_orden: self.fila(orden, 'OTR999', 'OTRO CLIENTE')})
        self.assertIn('Diferencias con la foto', salida)
        self.assertIn('OTR999', salida)
        self.assertIn('OTRO CLIENTE', salida)
        self.assertEqual(orden.recorridos.get().vehiculo.placa, 'WGY347')

    def test_la_foto_real_tiene_48_ordenes_hasta_la_22300(self):
        from .management.commands import cuadrar_pendientes as cmd
        self.assertEqual(len(cmd.FOTO), 48)
        self.assertEqual((min(cmd.FOTO), max(cmd.FOTO), cmd.TOPE), (22204, 22300, 22300))
        self.assertEqual(cmd.FECHA_FOTO, datetime.date(2026, 9, 14))
        self.assertIn(22281, cmd.FOTO)
        self.assertNotIn(22295, cmd.FOTO)

    def test_una_dispuesta_al_convertir_que_la_foto_reclama_vuelve_a_pendiente(self):
        """El caso real del 14-sep: 22281/22296/22297 salían dispuestas al convertir."""
        orden = self._orden(pendiente=False)
        registro = orden.disposicion_vigente
        self.correr('--confirmar', foto={orden.numero_orden: self.fila(orden, '')})
        self.assertEqual(self.estado(orden), 'PENDIENTE')
        registro.refresh_from_db()
        self.assertEqual((registro.via, registro.deshecha), ('CONVERTIR', True))
        self.assertIn('foto de la oficina', registro.deshecha_nota)

    def test_avisa_si_una_orden_de_la_foto_no_existe(self):
        salida = self.correr(foto={99999: ('X', '01/09/2026', 'A', 'B', 'XXX111')})
        self.assertIn('#99999 no existe', salida)


class AnularFirmaActaTests(BaseCRM):
    """
    Oct-2026: a veces se le envía a un cliente el enlace de OTRA orden y firma
    la que no es. Gestión o la asesora anula la firma y la encuesta con doble
    confirmación (motivo + número de orden); queda el rastro y el enlace
    viejo deja de servir.
    """

    def setUp(self):
        self.__dict__.update(self.servicio_completo())
        from django.core.files.base import ContentFile
        self.acta = Manifiesto.objects.create(
            recorrido=self.recorrido, estado_firma='FIRMADO', nombre_responsable_cliente='Pepe Equivocado',
            eval_atencion=5, eval_amabilidad=4, tiempo_inicio_operativo=datetime.time(7, 0))
        self.acta.firma_cliente.save('firma.png', ContentFile(png_bytes()), save=True)
        self.token_viejo = self.acta.token_publico
        self.url = reverse('gestion:anular_firma_acta', args=[self.recorrido.pk])
        self.entrar(self.asesor)

    def anular(self, **datos):
        base = {'motivo': 'Se le envió el enlace a otro cliente', 'confirmacion': str(self.orden.numero_orden)}
        base.update(datos)
        return self.client.post(self.url, base, follow=True)

    def test_anula_la_firma_y_la_encuesta_y_deja_el_rastro(self):
        from gestion.models import AnulacionFirmaActa
        respuesta = self.anular()
        self.assertContains(respuesta, 'Se anuló la firma y la encuesta')
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')
        self.assertEqual((self.acta.eval_atencion, self.acta.eval_amabilidad), (None, None))
        self.assertEqual(self.acta.nombre_responsable_cliente, '')
        self.assertFalse(self.acta.firma_cliente)
        self.assertNotEqual(self.acta.token_publico, self.token_viejo)
        self.assertEqual(self.acta.tiempo_inicio_operativo, datetime.time(7, 0), "los datos del servicio no se tocan")
        registro = AnulacionFirmaActa.objects.get()
        self.assertEqual((registro.anulada_por, registro.firmante), (self.asesor, 'Pepe Equivocado'))
        self.assertEqual(registro.encuesta['eval_atencion'], 5)
        self.assertTrue(registro.firma)
        # El enlace que se envió por error ya no sirve; el nuevo sí abre la encuesta.
        self.client.logout()
        self.assertEqual(self.client.get(reverse('gestion:encuesta_publica', args=[self.token_viejo])).status_code, 404)
        nuevo = self.client.get(reverse('gestion:encuesta_publica', args=[self.acta.token_publico]))
        self.assertEqual(nuevo.status_code, 200)
        self.assertNotIn('ya_firmado', nuevo.context or {})
        # El expediente muestra el rastro.
        self.entrar(self.asesor)
        detalle = self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk]))
        self.assertContains(detalle, 'Firmas anuladas de esta acta')
        self.assertContains(detalle, 'Pepe Equivocado')

    def test_doble_confirmacion_motivo_y_numero_de_orden(self):
        for datos, mensaje in (({'motivo': '  '}, 'escribe el motivo'),
                               ({'confirmacion': '999'}, 'no coincide'),
                               ({'confirmacion': ''}, 'no coincide')):
            with self.subTest(datos=datos):
                self.assertContains(self.anular(**datos), mensaje)
                self.acta.refresh_from_db()
                self.assertEqual(self.acta.estado_firma, 'FIRMADO')
        # Con «#» delante también vale.
        self.anular(confirmacion=f'#{self.orden.numero_orden}')
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'PENDIENTE_FIRMA')

    def test_el_boton_sale_solo_con_el_acta_firmada(self):
        detalle = self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk]))
        self.assertContains(detalle, 'Anular firma y encuesta')
        self.assertContains(detalle, self.url)
        self.anular()
        detalle = self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk]))
        self.assertNotContains(detalle, f'data-url="{self.url}"')
        # Sin firma no hay nada que anular.
        self.assertContains(self.anular(), 'no hay firma que anular')

    def test_el_expediente_abre_con_un_servicio_que_aun_no_tiene_acta(self):
        """Nov-2026, error en producción: la vista previa del acta no está guardada."""
        otra = BaseCRM.programacion(cliente=self.cli, conductor=self.conductor,
                                 vehiculo=self.camion).convertir_en_orden(self.asesor)
        self.assertFalse(Manifiesto.objects.filter(recorrido__orden=otra).exists())
        self.assertEqual(self.client.get(reverse('gestion:detalle_orden', args=[otra.pk])).status_code, 200)

    def test_el_conductor_no(self):
        self.entrar(self.conductor)
        respuesta = self.client.post(self.url, {'motivo': 'x', 'confirmacion': str(self.orden.numero_orden)})
        self.assertNotEqual(respuesta.status_code, 200)
        self.acta.refresh_from_db()
        self.assertEqual(self.acta.estado_firma, 'FIRMADO')


class TiempoLaboradoTests(BaseCRM):
    """
    Oct-2026: en el tablero, el tiempo laborado de cada persona en el mes —de
    lunes a sábado y en domingos y festivos— con «jornada alta» para quien
    pasa en promedio la jornada máxima semanal legal.
    """

    def setUp(self):
        self.admin = self.persona('jefe', 'Administradores', 'Marta', 'Gil')
        self.conductor = self.persona('cond', 'Conductores', 'Carlos', 'Pérez')
        self.ayudante = self.persona('ayu', 'Ayudantes', 'Luis', 'Gómez')
        User.objects.filter(pk=self.ayudante.pk).update(is_active=False)
        self.entrar(self.admin)
        self.url = reverse('gestion:tiempo_laborado')
        from planes.models import Asignacion, PlanDia
        self.Asignacion, self.PlanDia = Asignacion, PlanDia

    def trabajo(self, persona, dia, desde, hasta):
        plan, _ = self.PlanDia.objects.get_or_create(fecha=dia)
        return self.Asignacion.objects.create(
            plan=plan, persona=persona, tipo='LAVADA', suma_horas=True,
            hora=datetime.time(desde), hora_fin=datetime.time(hasta))

    def fila(self, respuesta, persona):
        return next(f for f in respuesta.context['tl']['filas'] if f['nombre'] == persona.get_full_name())

    def test_los_festivos_de_colombia(self):
        from gestion.festivos import es_festivo, es_fin_de_semana_o_festivo
        for dia in ('2026-01-12', '2026-04-02', '2026-04-03', '2026-06-15', '2026-08-17', '2026-11-16', '2026-12-08'):
            self.assertTrue(es_festivo(datetime.date.fromisoformat(dia)), dia)
        self.assertFalse(es_festivo(datetime.date(2026, 1, 6)), "Reyes se corrió al lunes 12")
        self.assertTrue(es_fin_de_semana_o_festivo(datetime.date(2026, 8, 8)), "sábado")
        self.assertFalse(es_fin_de_semana_o_festivo(datetime.date(2026, 8, 10)), "lunes normal")

    def test_la_jornada_maxima_baja_por_etapas(self):
        from gestion.festivos import jornada_maxima_semanal, es_dominical
        self.assertEqual(jornada_maxima_semanal(datetime.date(2025, 7, 14)), 46)
        self.assertEqual(jornada_maxima_semanal(datetime.date(2025, 7, 15)), 44)
        self.assertEqual(jornada_maxima_semanal(datetime.date(2026, 10, 1)), 42)
        self.assertTrue(es_dominical(datetime.date(2026, 8, 9)), "domingo")
        self.assertTrue(es_dominical(datetime.date(2026, 8, 17)), "festivo")
        self.assertFalse(es_dominical(datetime.date(2026, 8, 8)), "sábado no es dominical")

    def test_separa_lunes_a_sabado_de_domingos_y_festivos(self):
        self.trabajo(self.conductor, datetime.date(2026, 8, 8), 7, 15)    # sábado: 8 h
        self.trabajo(self.conductor, datetime.date(2026, 8, 9), 8, 12)    # domingo: 4 h
        self.trabajo(self.conductor, datetime.date(2026, 8, 17), 8, 11)   # festivo: 3 h
        self.trabajo(self.ayudante, datetime.date(2026, 8, 10), 6, 8)     # lunes: 2 h
        respuesta = self.client.get(self.url, {'mes': '2026-08', 'grupo': 'conductores'})
        c = self.fila(respuesta, self.conductor)
        self.assertEqual((c['semanal_txt'], c['dominical_txt'], c['total_txt']), ('8 h', '7 h', '15 h'))
        self.assertEqual([f['nombre'] for f in respuesta.context['tl']['filas']], ['Carlos Pérez'])
        # Los ayudantes (cuenta inactiva a propósito) sí salen en su pestaña.
        a = self.fila(self.client.get(self.url, {'mes': '2026-08', 'grupo': 'ayudantes'}), self.ayudante)
        self.assertEqual(a['semanal_txt'], '2 h')
        todos = self.client.get(self.url, {'mes': '2026-08', 'grupo': 'todos'})
        self.assertEqual(len(todos.context['tl']['filas']), 2)
        self.assertContains(todos, 'Domingos y festivos')
        # Las alturas van con PUNTO decimal: «66,7%» (coma, por el idioma) no es CSS
        # válido y las barras se quedaban sin subir (pasó en oct-2026).
        html = todos.content.decode()
        self.assertRegex(html, r'height:\d+(\.\d+)?%')
        self.assertNotRegex(html, r'(height|bottom):\d+,\d+%')

    def test_marca_la_jornada_alta(self):
        # Agosto de 2026 completo (31 días): 42 h por semana = ~186 h; 12 h diarias de lunes a sábado lo pasan.
        dia = datetime.date(2026, 8, 1)
        while dia.month == 8:
            if dia.weekday() < 6:
                self.trabajo(self.conductor, dia, 6, 18)
            dia += datetime.timedelta(days=1)
        self.trabajo(self.ayudante, datetime.date(2026, 8, 3), 8, 12)
        respuesta = self.client.get(self.url, {'mes': '2026-08', 'grupo': 'todos'})
        self.assertTrue(self.fila(respuesta, self.conductor)['alta'])
        self.assertFalse(self.fila(respuesta, self.ayudante)['alta'])
        self.assertEqual(respuesta.context['tl']['maxima'], 42)
        self.assertContains(respuesta, 'Jornada alta')

    def test_un_mes_que_no_empieza_y_un_mes_sin_horas(self):
        futuro = timezone.localdate().replace(day=1) + datetime.timedelta(days=62)
        respuesta = self.client.get(self.url, {'mes': f'{futuro.year}-{futuro.month:02d}'})
        self.assertTrue(respuesta.context['tl']['futuro'])
        respuesta = self.client.get(self.url, {'mes': '2025-02'})
        self.assertEqual(respuesta.context['tl']['filas'], [])
        self.assertContains(respuesta, 'Nadie tiene horas trabajadas')

    def test_esta_en_el_tablero_y_solo_lo_ve_gestion(self):
        self.assertContains(self.client.get(reverse('gestion:dashboard')), self.url)
        self.entrar(self.persona('asesora', 'Asesores'))
        self.assertNotEqual(self.client.get(self.url).status_code, 200)


class AgendarDisposicionTests(BaseDisposicion):
    """
    Oct-2026: desde el panel también se AGENDA un viaje de disposición. Las
    órdenes siguen pendientes (y no entran a otro viaje) hasta que la oficina
    confirma que se hizo; el conductor lo ve en su portal ese día y hace el
    preoperacional; el ayudante recibe sus novedades, fotos y su enlace.
    """

    def setUp(self):
        super().setUp()
        self.entrar(self.admin)
        self.manana = timezone.localdate() + datetime.timedelta(days=1)
        self.camion = Vehiculo.objects.get(placa='WGY347')
        self.camion.tipo = 'HINO'
        self.camion.save()

    def agendar(self, ordenes, personas=None, fecha=None, **extra):
        datos = {'cuando': 'futura', 'fecha': (fecha or self.manana).isoformat(),
                 'vehiculo': self.camion.pk, 'hora': '06:30'}
        datos.update(extra)
        return self.registrar_desde_panel(ordenes, personas, **datos)

    @staticmethod
    def viaje():
        from planes.models import ViajeDisposicion
        return ViajeDisposicion.objects.get()

    def test_agendar_no_dispone_y_deja_el_viaje_en_el_plan_de_ese_dia(self):
        from planes.models import ViajeDisposicion
        una = self._orden()
        mail.outbox.clear()
        a = self.ayudante.pk
        respuesta = self.agendar([una], **{
            f'nov_{a}': ['INICIA_BODEGA', 'TERMINA_CLIENTE', 'APOYA_DISPOSICION'],
            f'obs_{a}': 'Lleva guantes'})
        self.assertContains(respuesta, 'Disposición agendada')
        viaje = self.viaje()
        self.assertEqual((viaje.estado, viaje.fecha, viaje.hora, viaje.vehiculo),
                         ('AGENDADA', self.manana, datetime.time(6, 30), self.camion))
        self.assertEqual(self.estado(una), 'PENDIENTE', "agendar no dispone")
        asignaciones = self.asignaciones()
        self.assertEqual(len(asignaciones), 2)
        for x in asignaciones:
            self.assertEqual((x.plan.fecha, x.viaje, x.hora, x.suma_horas),
                             (self.manana, viaje, datetime.time(6, 30), False))
            self.assertFalse(x.disposiciones.exists())
            self.assertEqual(x.ordenes_dispuestas, [una.pk], "el plan muestra las órdenes del viaje")
        # El ayudante, con sus novedades (el vehículo de apoyo es el del viaje).
        ayudante = viaje.ayudantes.get()
        self.assertEqual(ayudante.persona, self.ayudante)
        self.assertEqual(ayudante.codigos(), ['INICIA_BODEGA', 'TERMINA_CLIENTE', 'APOYA_DISPOSICION'])
        self.assertEqual(ayudante.apoya_vehiculo, self.camion)
        self.assertEqual([f['codigo'] for f in ayudante.fotos_pedidas()], ['TERMINA_CLIENTE'])
        # Correos: al conductor (su portal) y al ayudante (su enlace).
        por_correo = {m.to[0]: m for m in mail.outbox}
        self.assertIn('Disposición final', por_correo[self.conductor.email].subject)
        self.assertIn('preoperacional', por_correo[self.conductor.email].body)
        cuerpo = por_correo[self.ayudante.email].body
        self.assertIn(str(ayudante.token), cuerpo)
        self.assertIn('Termina turno donde el cliente', cuerpo)
        self.assertIn('Lleva guantes', cuerpo)
        # La orden agendada no se puede meter en otro viaje.
        self.registrar_desde_panel([una])
        self.assertEqual(ViajeDisposicion.objects.count(), 1)
        self.assertEqual(len(self.asignaciones()), 2)
        self.assertEqual(self.estado(una), 'PENDIENTE')
        panel = self.client.get(self.panel)
        self.assertContains(panel, 'Disposiciones agendadas')
        self.assertContains(panel, 'Agendada ')
        self.assertNotContains(panel, f'name="ordenes" value="{una.pk}"')

    def test_agendar_pide_un_dia_que_no_haya_pasado_y_el_vehiculo(self):
        una = self._orden()
        ayer = timezone.localdate() - datetime.timedelta(days=1)
        respuesta = self.agendar([una], fecha=ayer)
        self.assertContains(respuesta, 'Para agendar, el día del viaje es hoy o uno que viene')
        respuesta = self.agendar([una], vehiculo='')
        self.assertContains(respuesta, 'elige el vehículo del viaje')
        self.assertEqual(self.asignaciones(), [])
        # Hoy sí se puede agendar (para más tarde).
        self.agendar([una], fecha=timezone.localdate())
        self.assertEqual(self.viaje().fecha, timezone.localdate())

    def test_el_ayudante_ve_su_viaje_y_sube_las_fotos_con_su_enlace(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        una = self._orden()
        self.agendar([una], **{f'nov_{self.ayudante.pk}': ['INICIA_CLIENTE']})
        ayudante = self.viaje().ayudantes.get()
        self.client.logout()
        url = reverse('gestion:acceso_ayudante_viaje', args=[ayudante.token])
        pagina = self.client.get(url)
        self.assertContains(pagina, 'Disposición del')
        self.assertContains(pagina, 'Inicia turno donde el cliente')
        foto = SimpleUploadedFile('f.jpg', self.imagen_jpg() if hasattr(self, 'imagen_jpg') else b'\xff\xd8\xff',
                                  content_type='image/jpeg')
        self.client.post(url, {'novedad': 'INICIA_CLIENTE', 'fotos': foto})
        self.assertEqual(ayudante.fotos.count(), 1)
        # Una novedad que no le pidieron no se acepta.
        otra = SimpleUploadedFile('g.jpg', b'\xff\xd8\xff', content_type='image/jpeg')
        self.client.post(url, {'novedad': 'TERMINA_CLIENTE', 'fotos': otra})
        self.assertEqual(ayudante.fotos.count(), 1)

    def test_el_conductor_lo_ve_ese_dia_en_su_portal_y_hace_el_preoperacional(self):
        una = self._orden()
        self.agendar([una], fecha=timezone.localdate())
        viaje = self.viaje()
        self.entrar(self.conductor)
        portal = self.client.get(reverse('gestion:dashboard_conductor'))
        self.assertEqual(len(portal.context['viajes_hoy']), 1)
        self.assertContains(portal, 'Disposición final')
        detalle = self.client.get(reverse('gestion:viaje_conductor', args=[viaje.pk]))
        self.assertContains(detalle, f'#{una.numero_orden}')
        self.assertContains(detalle, 'Hacer el preoperacional')
        url = reverse('gestion:preoperacional_viaje', args=[viaje.pk])
        self.assertContains(self.client.get(url), self.camion.placa)
        datos = {f'item_{n}': 'B' for n in range(1, 10)}
        datos['dictamen'] = 'APTO'
        respuesta = self.client.post(url, datos)
        self.assertRedirects(respuesta, reverse('gestion:viaje_conductor', args=[viaje.pk]))
        viaje.refresh_from_db()
        pre = viaje.preoperacional
        self.assertEqual((pre.recorrido, pre.diligenciado_por, pre.vehiculo), (None, self.conductor, self.camion))
        self.assertEqual(pre.referencia, 'Disposición final')
        # Queda en la carpeta del PESV y tiene su PDF.
        self.entrar(self.admin)
        hoy = timezone.localdate()
        carpeta = self.client.get(reverse('gestion:pesv'), {'desde': hoy.isoformat(), 'hasta': hoy.isoformat()})
        self.assertIn(pre, carpeta.context['preoperacionales'])
        pdf = self.client.get(reverse('gestion:preoperacional_viaje_pdf', args=[viaje.pk]))
        self.assertEqual(pdf.status_code, 200)

    def test_el_conductor_no_lo_abre_antes_del_dia_ni_si_no_es_suyo(self):
        una = self._orden()
        self.agendar([una])
        viaje = self.viaje()
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(reverse('gestion:dashboard_conductor')).context['viajes_hoy'], [])
        self.assertRedirects(self.client.get(reverse('gestion:viaje_conductor', args=[viaje.pk])),
                             reverse('gestion:dashboard_conductor'))
        otro = self.persona('otro', 'Conductores')
        self.entrar(otro)
        self.client.get(reverse('gestion:preoperacional_viaje', args=[viaje.pk]))
        self.assertEqual(self.client.post(reverse('gestion:preoperacional_viaje', args=[viaje.pk]),
                                          {'dictamen': 'APTO'}).status_code, 302)
        viaje.refresh_from_db()
        self.assertFalse(hasattr(viaje, 'preoperacional'))

    def test_confirmar_con_los_tiempos_reales_dispone_las_ordenes(self):
        una = self._orden()
        self.agendar([una], fecha=timezone.localdate())
        viaje = self.viaje()
        c, a = self.conductor.pk, self.ayudante.pk
        respuesta = self.client.post(self.panel, {
            'submit_confirmar_viaje': '1', 'viaje': viaje.pk,
            f'hora_{c}': '06:00', f'hora_fin_{c}': '12:00', f'suma_horas_{c}': '1',
            f'des_horas_{c}': ['0'], f'des_minutos_{c}': ['30'], f'des_motivo_{c}': ['Almuerzo'],
            f'hora_{a}': '06:00', f'hora_fin_{a}': '11:00', f'suma_horas_{a}': '1'}, follow=True)
        self.assertContains(respuesta, 'confirmada')
        viaje.refresh_from_db()
        self.assertEqual(viaje.estado, 'REALIZADA')
        self.assertEqual(self.estado(una), 'DISPUESTA')
        por_persona = {x.persona_id: x for x in self.asignaciones()}
        self.assertEqual((por_persona[c].horario, por_persona[c].suma_horas), ('06:00–12:00', True))
        self.assertEqual([(d.minutos, d.motivo) for d in por_persona[c].descuentos.all()], [(30, 'Almuerzo')])
        self.assertTrue(por_persona[a].disposiciones.exists(), "comparten el registro de la disposición")
        hoy = timezone.localdate()
        horas = self.client.get(reverse('gestion:centro_control_persona', args=[c]),
                                {'desde': hoy.isoformat(), 'hasta': hoy.isoformat()}).context['horas']
        self.assertEqual(horas['actividades'], '5 h 30 min')
        self.assertNotContains(self.client.get(self.panel), 'Disposiciones agendadas')

    def test_no_se_confirma_antes_del_dia_ni_con_tiempos_malos(self):
        una = self._orden()
        self.agendar([una])
        viaje = self.viaje()
        respuesta = self.client.post(self.panel, {'submit_confirmar_viaje': '1', 'viaje': viaje.pk}, follow=True)
        self.assertContains(respuesta, 'se confirma desde ese día')
        viaje.fecha = timezone.localdate()
        viaje.save()
        c = self.conductor.pk
        respuesta = self.client.post(self.panel, {
            'submit_confirmar_viaje': '1', 'viaje': viaje.pk,
            f'hora_{c}': '06:00', f'hora_fin_{c}': '07:00', f'suma_horas_{c}': '1',
            f'des_horas_{c}': ['2'], f'des_minutos_{c}': ['0'], f'des_motivo_{c}': ['Almuerzo']}, follow=True)
        self.assertContains(respuesta, 'son más que el tiempo entre las dos horas')
        viaje.refresh_from_db()
        self.assertEqual(viaje.estado, 'AGENDADA')
        self.assertEqual(self.estado(una), 'PENDIENTE')

    def test_cancelar_lo_saca_del_plan_y_deja_las_ordenes_libres(self):
        una = self._orden()
        self.agendar([una])
        viaje = self.viaje()
        respuesta = self.client.post(self.panel, {'submit_cancelar_viaje': '1', 'viaje': viaje.pk}, follow=True)
        self.assertContains(respuesta, 'Se canceló la disposición')
        viaje.refresh_from_db()
        self.assertEqual(viaje.estado, 'CANCELADA')
        self.assertEqual(self.asignaciones(), [])
        self.assertEqual(self.estado(una), 'PENDIENTE')
        # El enlace del ayudante avisa que se canceló.
        ayudante = viaje.ayudantes.get()
        self.client.logout()
        pagina = self.client.get(reverse('gestion:acceso_ayudante_viaje', args=[ayudante.token]))
        self.assertContains(pagina, 'se canceló')
        # Y la orden ya se puede registrar en otro viaje.
        self.entrar(self.admin)
        self.registrar_desde_panel([una])
        self.assertEqual(self.estado(una), 'DISPUESTA')

    def test_quitar_a_todos_del_plan_cancela_el_viaje(self):
        una = self._orden()
        self.agendar([una])
        viaje = self.viaje()
        por_persona = {x.persona_id: x for x in self.asignaciones()}
        # Primero el ayudante: deja de ir, el viaje sigue con el conductor.
        self.client.post(reverse('planes:eliminar_asignacion', args=[por_persona[self.ayudante.pk].pk]))
        viaje.refresh_from_db()
        self.assertEqual(viaje.estado, 'AGENDADA')
        self.assertFalse(viaje.ayudantes.exists(), "el ayudante quitado deja de ir")
        # Sin nadie, se cancela.
        self.client.post(reverse('planes:eliminar_asignacion', args=[por_persona[self.conductor.pk].pk]))
        viaje.refresh_from_db()
        self.assertEqual(viaje.estado, 'CANCELADA')
        self.assertEqual(self.estado(una), 'PENDIENTE')

    def test_la_lista_de_agendadas_y_marcarlas_realizadas_desde_ahi(self):
        """Oct-2026: un apartado con todas las agendadas en una tabla."""
        una, otra = self._orden(), self._orden()
        self.agendar([una], fecha=timezone.localdate())
        self.agendar([otra])
        lista = reverse('gestion:disposiciones_agendadas')
        self.assertContains(self.client.get(self.panel), lista)
        pantalla = self.client.get(lista)
        self.assertEqual(len(pantalla.context['viajes']), 2)
        self.assertContains(pantalla, 'Marcar realizada')
        self.assertContains(pantalla, 'Se confirma desde el')
        self.assertContains(pantalla, 'id="dz-confirmar"')
        hoy_viaje = next(v for v in pantalla.context['viajes'] if v.fecha == timezone.localdate())
        c = self.conductor.pk
        respuesta = self.client.post(self.panel, {
            'submit_confirmar_viaje': '1', 'viaje': hoy_viaje.pk, 'volver': lista,
            f'hora_{c}': '06:00', f'hora_fin_{c}': '09:00', f'suma_horas_{c}': '1'})
        self.assertRedirects(respuesta, lista)
        self.assertEqual(self.estado(una), 'DISPUESTA')
        pantalla = self.client.get(lista)
        self.assertEqual(len(pantalla.context['viajes']), 1)
        conteos = {p['clave']: p['n'] for p in pantalla.context['pestanas']}
        self.assertEqual(conteos, {'pendientes': 1, 'realizadas': 1, 'canceladas': 0})
        realizadas = self.client.get(lista, {'ver': 'realizadas'})
        self.assertEqual([v.pk for v in realizadas.context['viajes']], [hoy_viaje.pk])
        self.assertContains(realizadas, 'Realizada el')

    def test_la_agendada_de_un_dia_que_ya_paso_dice_que_falta_confirmar(self):
        una = self._orden()
        self.agendar([una], fecha=timezone.localdate())
        viaje = self.viaje()
        viaje.fecha = timezone.localdate() - datetime.timedelta(days=2)
        viaje.save()
        pantalla = self.client.get(reverse('gestion:disposiciones_agendadas'))
        self.assertTrue(pantalla.context['viajes'][0].atrasada)
        self.assertContains(pantalla, 'Falta confirmar')
        self.entrar(self.conductor)
        self.assertNotEqual(self.client.get(reverse('gestion:disposiciones_agendadas')).status_code, 200)

    def test_el_popup_ofrece_agendar_y_muestra_el_rol_de_cada_persona(self):
        self._orden()
        pantalla = self.client.get(self.panel)
        self.assertContains(pantalla, 'name="cuando" value="futura"')
        self.assertContains(pantalla, f'data-rol="conductor" data-cargo="Conductores">Carlos Pérez', html=False)
        self.assertContains(pantalla, f'data-rol="ayudante" data-cargo="Ayudantes">Luis Gómez', html=False)
        self.assertContains(pantalla, 'name="nov___ID__" value="INICIA_CLIENTE"')
        self.assertContains(pantalla, '<span class="cargo-mini">Conductores</span>', html=False)


class DiagnosticarDisposicionesTests(BaseDisposicion):
    """El comando que solo lee: qué se debe, qué se hizo y qué no cuadra."""

    def correr(self, *argumentos):
        from io import StringIO
        from django.core.management import call_command
        salida = StringIO()
        call_command('diagnosticar_disposiciones', *argumentos, stdout=salida)
        return salida.getvalue()

    def test_lista_pendientes_y_dispuestas(self):
        pendiente = self._orden(fecha=timezone.localdate() - datetime.timedelta(days=3))
        dispuesta = self._orden(placa='OBB178', pendiente=False)
        salida = self.correr()
        self.assertIn('SIN DISPONER: 1', salida)
        self.assertIn(f"#{pendiente.numero_orden}", salida)
        self.assertIn('3 días', salida)
        self.assertIn('DISPUESTAS: 1', salida)
        self.assertIn(f"#{dispuesta.numero_orden}", salida)
        self.assertIn('Al convertir la orden', salida)
        self.assertIn('Todo cuadra', salida)

    def test_senala_lo_que_no_cuadra(self):
        rara = self._orden(pendiente=False)
        rara.disposiciones.update(deshecha=True)      # dispuesta sin registro vigente
        salida = self.correr()
        self.assertIn(f"#{rara.numero_orden} está DISPUESTA pero no tiene registro vigente", salida)


# ============================================================
#  LA MIGRACIÓN QUE TRASLADA EL HISTORIAL DEL CAMIÓN A LA ORDEN
# ============================================================
class MigracionDisposicionesTests(TransactionTestCase):
    """
    Ensaya gestion/0069 con historial viejo de verdad: cargas pendientes,
    descargas del plan, disposiciones al convertir y dobles registros. Es lo
    que va a correr en producción, así que se prueba con datos.
    """
    antes = [('gestion', '0067_programacioncuadrilla_ayudante2_observacion_and_more'),
             ('planes', '0004_enlazar_descargas_previas')]
    despues = [('gestion', '0070_retirar_la_carga_del_camion'),
               ('planes', '0006_retirar_descargas_del_camion')]

    def test_el_historial_del_camion_pasa_a_la_orden(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.antes)
        viejo = ejecutor.loader.project_state(self.antes).apps

        User = viejo.get_model('auth', 'User')
        Cliente = viejo.get_model('gestion', 'Cliente')
        Vehiculo = viejo.get_model('gestion', 'Vehiculo')
        Orden = viejo.get_model('gestion', 'OrdenServicio')
        Dispositor = viejo.get_model('gestion', 'Dispositor')
        Movimiento = viejo.get_model('gestion', 'MovimientoCargaVehiculo')
        PlanDia = viejo.get_model('planes', 'PlanDia')
        Asignacion = viejo.get_model('planes', 'Asignacion')

        asesor = User.objects.create(username='asesor')
        carlos = User.objects.create(username='carlos', first_name='Carlos', last_name='Pérez')
        cliente = Cliente.objects.create(nombre='Crepes', identificacion='900')
        camion = Vehiculo.objects.create(placa='WGY347', marca='K', modelo='2019', capacidad='10')
        gestor = Dispositor.objects.create(nombre='ENERGY', tipo='PROVEEDOR')
        def orden(n):
            return Orden.objects.create(numero_orden=n, cliente=cliente, asesor=asesor)
        pendiente, del_plan, al_convertir, compensada = orden(22204), orden(22214), orden(22206), orden(22239)

        # 22204: carga sin saldar → sigue pendiente.
        Movimiento.objects.create(vehiculo=camion, accion='CARGA', nota='quedó cargado', orden=pendiente)
        # 22214: carga saldada por una descarga del plan (dos personas).
        carga = Movimiento.objects.create(vehiculo=camion, accion='CARGA', nota='quedó cargado', orden=del_plan)
        descarga = Movimiento.objects.create(vehiculo=camion, accion='DESCARGA', orden=del_plan,
                                             dispositor=gestor, nota='Plan del 27/08/2026: dispuesto por Carlos')
        carga.descarga = descarga; carga.save()
        plan = PlanDia.objects.create(fecha=datetime.date(2026, 8, 27))
        for persona in (carlos, asesor):
            a = Asignacion.objects.create(plan=plan, persona=persona, tipo='DISPOSICION_FINAL')
            a.descargas.add(descarga)
        # 22206: dispuesta al convertir (solo descarga).
        Movimiento.objects.create(vehiculo=camion, accion='DESCARGA', orden=al_convertir,
                                  dispositor=gestor, nota='se dispuso con ENERGY')
        # 22239: saldada y luego revivida (doble registro) → pendiente, con historial.
        c1 = Movimiento.objects.create(vehiculo=camion, accion='CARGA', nota='c1', orden=compensada)
        d1 = Movimiento.objects.create(vehiculo=camion, accion='DESCARGA', orden=compensada, nota='reporte solmed')
        c1.descarga = d1; c1.save()
        Movimiento.objects.create(vehiculo=camion, accion='CARGA', nota='revivida', orden=compensada)
        # Carga manual sin orden: no tiene a dónde ir.
        Movimiento.objects.create(vehiculo=camion, accion='CARGA', nota='Carga manual: x')

        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.despues)
        nuevo = ejecutor.loader.project_state(self.despues).apps
        Orden = nuevo.get_model('gestion', 'OrdenServicio')
        Disposicion = nuevo.get_model('gestion', 'DisposicionOrden')
        Asignacion = nuevo.get_model('planes', 'Asignacion')

        estados = dict(Orden.objects.values_list('numero_orden', 'estado_disposicion'))
        self.assertEqual(estados, {22204: 'PENDIENTE', 22214: 'DISPUESTA',
                                   22206: 'DISPUESTA', 22239: 'PENDIENTE'})
        self.assertFalse(Disposicion.objects.filter(orden_id=22204).exists())

        r = Disposicion.objects.get(orden_id=22214)
        self.assertEqual((r.via, r.deshecha, r.dispositor_id), ('PLAN', False, gestor.pk))
        self.assertEqual(r.fecha, timezone.localtime(descarga.fecha).date())
        self.assertEqual(Asignacion.objects.filter(disposiciones=r).count(), 2)

        r = Disposicion.objects.get(orden_id=22206)
        self.assertEqual((r.via, r.deshecha), ('CONVERTIR', False))

        r = Disposicion.objects.get(orden_id=22239)
        self.assertEqual((r.via, r.deshecha), ('REPORTE', True), "el registro queda, marcado como deshecho")
        self.assertIn('Migración', r.deshecha_nota)


class DisposicionesFinalesTests(BaseCRM):
    """
    Gestor documental de certificados de disposición final (oct-2026): una
    carpeta por cliente, archivos con fecha, filtros. No toca las órdenes.
    Entran gestión, asesores y los dos cargos de oficina; borrar, solo gestión.
    """

    def setUp(self):
        self.admin = self.persona('admin', superusuario=True)
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.auxiliar = self.persona('auxi', 'Auxiliares Administrativas', 'Luz', 'Mora')
        self.cli = self.cliente('Clínica del Sur SAS', identificacion='800111222')
        self.otro = self.cliente('Mecánicos Asociados SAS', identificacion='891102723')
        self.vacio = self.cliente('Hotel Andino', identificacion='900555666')
        self.url = reverse('gestion:disposiciones_finales')

    def _carpeta(self, cliente):
        return reverse('gestion:carpeta_disposicion', args=[cliente.pk])

    def _subir(self, cliente=None, fecha='2026-09-15', archivos=None, nombre='', desde_carpetas=False):
        archivos = archivos if archivos is not None else [SimpleUploadedFile('cert.pdf', b'%PDF-1.4 cert')]
        datos = {'fecha': fecha, 'nombre': nombre, 'archivos': archivos}
        if desde_carpetas:
            datos['cliente'] = cliente.pk if cliente else ''
            return self.client.post(self.url, datos, follow=True)
        return self.client.post(self._carpeta(cliente), datos, follow=True)

    def _cert(self, cliente, fecha, nombre='', archivo_nombre='cert.pdf'):
        return CertificadoDisposicion.objects.create(
            cliente=cliente, fecha=fecha, nombre=nombre,
            archivo=SimpleUploadedFile(archivo_nombre, b'%PDF-1.4 x'))

    def test_los_certificados_del_cliente_se_adjuntan_desde_el_centro_de_correos(self):
        """Nov-2026: el redactor los lista al elegir el cliente, como las actas firmadas."""
        from .views import _resolver_adjunto_correo
        viejo = self._cert(self.cli, datetime.date(2026, 3, 1), nombre='Certificado marzo')
        nuevo = self._cert(self.cli, datetime.date(2026, 9, 15), nombre='Certificado septiembre')
        self._cert(self.vacio, datetime.date(2026, 9, 15), nombre='De otro cliente')
        url = reverse('gestion:certificados_correo')
        self.entrar(self.admin)
        datos = self.client.get(url, {'cliente': self.cli.pk}).json()
        self.assertTrue(datos['permitido'])
        self.assertEqual([i['token'] for i in datos['items']],
                         [f'certificado:{nuevo.pk}', f'certificado:{viejo.pk}'], "los más recientes primero")
        self.assertEqual(datos['items'][0]['label'], 'Certificado septiembre')
        self.assertEqual(datos['items'][0]['detalle'], '15/09/2026')
        # Por fecha del certificado.
        datos = self.client.get(url, {'cliente': self.cli.pk, 'hasta': '2026-06-30'}).json()
        self.assertEqual([i['token'] for i in datos['items']], [f'certificado:{viejo.pk}'])
        self.assertEqual(self.client.get(url).json()['items'], [])
        # El token es el mismo con el que ya se envían desde su carpeta.
        self.assertIsNotNone(_resolver_adjunto_correo(datos['items'][0]['token']))
        # El redactor trae el apartado.
        self.assertContains(self.client.get(reverse('gestion:crear_envio_correo')), 'id="card-certs"')

    def test_quien_entra_y_quien_no(self):
        for persona in (self.admin, self.asesor, self.auxiliar,
                        self.persona('admvo', 'Administrativo', 'Juan', 'Gil')):
            with self.subTest(quien=persona.username):
                self.entrar(persona)
                self.assertEqual(self.client.get(self.url).status_code, 200)
                self.assertEqual(self.client.get(self._carpeta(self.cli)).status_code, 200)
        for rol in ('Conductores', 'Ayudantes', 'Talento Humano', 'SISO', 'Planificadores'):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'x{rol[:4].lower()}', rol))
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self.client.get(self._carpeta(self.cli)).status_code, 403)
                self.assertEqual(self._subir(self.cli).status_code, 403)
        self.assertFalse(CertificadoDisposicion.objects.exists())
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302, "sin sesión, al login")

    def test_el_enlace_sale_en_la_barra_solo_a_quien_entra(self):
        for persona, ve in ((self.admin, True), (self.asesor, True), (self.auxiliar, True),
                            (self.persona('th', 'Talento Humano'), False)):
            with self.subTest(quien=persona.username):
                self.entrar(persona)
                inicio = self.client.get(reverse('gestion:dashboard_redirect'), follow=True)
                (self.assertContains if ve else self.assertNotContains)(inicio, f'href="{self.url}"')
                (self.assertContains if ve else self.assertNotContains)(inicio, 'Certificados de disposición')
        self.assertEqual(self.url, '/app/certificados-disposicion/')

    def test_una_carpeta_por_cliente_con_su_cuenta_y_su_ultimo(self):
        self._cert(self.cli, datetime.date(2026, 8, 3))
        self._cert(self.cli, datetime.date(2026, 9, 20))
        self._cert(self.otro, datetime.date(2026, 7, 1))
        self.entrar(self.asesor)
        respuesta = self.client.get(self.url)
        carpetas = respuesta.context['carpetas']
        self.assertEqual([c.pk for c in carpetas][:2], [self.cli.pk, self.otro.pk],
                         "las que tienen certificados primero, la más reciente arriba")
        self.assertIn(self.vacio.pk, [c.pk for c in carpetas], "las vacías también se ven")
        self.assertEqual({c.pk: c.n for c in carpetas}[self.cli.pk], 2)
        self.assertContains(respuesta, 'data-n="2 certificados"')
        self.assertContains(respuesta, 'data-n="0 certificados"')
        self.assertContains(respuesta, 'datetime="2026-09-20"')
        self.assertContains(respuesta, f'href="{self._carpeta(self.cli)}"')
        # Solo con certificados, y búsqueda por nombre o NIT.
        con = self.client.get(self.url + '?ver=con').context['carpetas']
        self.assertEqual({c.pk for c in con}, {self.cli.pk, self.otro.pk})
        self.assertEqual([c.pk for c in self.client.get(self.url + '?q=891102').context['carpetas']], [self.otro.pk])
        # Con fechas, la cuenta es solo de ese rango.
        rango = self.client.get(self.url + '?ver=con&desde=2026-09-01&hasta=2026-09-30').context['carpetas']
        self.assertEqual([(c.pk, c.n) for c in rango], [(self.cli.pk, 1)])

    def test_subir_varios_archivos_a_la_carpeta_con_la_misma_fecha(self):
        self.entrar(self.auxiliar)
        respuesta = self._subir(self.cli, fecha='2026-10-02', nombre='se ignora con varios', archivos=[
            SimpleUploadedFile('energy_sep.pdf', b'%PDF-1.4 a'),
            SimpleUploadedFile('foto_certificado.jpg', b'\xff\xd8\xff jpg')])
        self.assertContains(respuesta, 'Se guardaron 2 certificados en la carpeta de Clínica del Sur SAS')
        certificados = list(self.cli.certificados_disposicion.order_by('pk'))
        self.assertEqual([c.fecha for c in certificados], [datetime.date(2026, 10, 2)] * 2)
        self.assertEqual([c.titulo for c in certificados], ['energy_sep.pdf', 'foto_certificado.jpg'])
        self.assertEqual({c.subido_por for c in certificados}, {self.auxiliar})
        self.assertTrue(certificados[0].es_pdf and not certificados[1].es_pdf)
        # Con un solo archivo, el nombre escrito sí vale.
        self._subir(self.cli, nombre='Certificado ENERGY octubre')
        self.assertTrue(self.cli.certificados_disposicion.filter(nombre='Certificado ENERGY octubre').exists())
        # La carpeta los muestra agrupados por mes.
        carpeta = self.client.get(self._carpeta(self.cli))
        self.assertEqual([m['mes'] for m in carpeta.context['meses']],
                         [datetime.date(2026, 10, 1), datetime.date(2026, 9, 1)])
        self.assertContains(carpeta, 'Octubre 2026')
        self.assertContains(carpeta, 'energy_sep.pdf')
        self.assertContains(carpeta, 'Subido por Luz Mora')

    def test_subir_desde_las_carpetas_eligiendo_el_cliente(self):
        self.entrar(self.asesor)
        respuesta = self._subir(self.otro, desde_carpetas=True)
        self.assertEqual(respuesta.redirect_chain[-1][0], self._carpeta(self.otro), "termina dentro de su carpeta")
        self.assertEqual(self.otro.certificados_disposicion.count(), 1)
        respuesta = self._subir(None, desde_carpetas=True)
        self.assertContains(respuesta, 'Elige el cliente de la carpeta.')
        self.assertEqual(CertificadoDisposicion.objects.count(), 1)
        # El popup ofrece todos los clientes, también los que aún no tienen carpeta llena.
        self.assertContains(self.client.get(self.url), f'<option value="{self.vacio.pk}">Hotel Andino')

    def test_lo_que_no_se_puede_subir(self):
        self.entrar(self.asesor)
        casos = [
            ({'fecha': ''}, 'Escribe la fecha del certificado.'),
            ({'fecha': '2026-13-45'}, 'Escribe la fecha del certificado.'),
            ({'archivos': []}, 'Elige al menos un archivo.'),
            ({'archivos': [SimpleUploadedFile('virus.exe', b'MZ')]}, 'solo PDF o imagen'),
            ({'archivos': [SimpleUploadedFile('ok.pdf', b'%PDF'), SimpleUploadedFile('notas.docx', b'PK')]},
             '«notas.docx» no se puede subir'),
        ]
        for extra, mensaje in casos:
            with self.subTest(mensaje=mensaje):
                self.assertContains(self._subir(self.cli, **extra), mensaje)
        self.assertFalse(CertificadoDisposicion.objects.exists(), "o todos, o ninguno")
        import gestion.views as vistas
        with patch.object(vistas, 'TOPE_CERTIFICADO_MB', 0):
            self.assertContains(self._subir(self.cli), 'pesa más de 0 MB')
        self.assertFalse(CertificadoDisposicion.objects.exists())

    def test_filtros_dentro_de_la_carpeta(self):
        self._cert(self.cli, datetime.date(2025, 12, 10), nombre='Certificado APS diciembre')
        self._cert(self.cli, datetime.date(2026, 3, 5), nombre='Certificado ENERGY marzo')
        self._cert(self.cli, datetime.date(2026, 9, 1), archivo_nombre='veolia_sep.pdf')
        self._cert(self.otro, datetime.date(2026, 9, 2), nombre='De otro cliente')
        self.entrar(self.asesor)
        def titulos(consulta=''):
            r = self.client.get(self._carpeta(self.cli) + consulta)
            return [c.titulo for m in r.context['meses'] for c in m['certificados']]
        self.assertEqual(titulos(), ['veolia_sep.pdf', 'Certificado ENERGY marzo', 'Certificado APS diciembre'])
        self.assertEqual(titulos('?q=energy'), ['Certificado ENERGY marzo'])
        self.assertEqual(titulos('?q=veolia'), ['veolia_sep.pdf'], "también busca en el nombre del archivo")
        self.assertEqual(titulos('?anio=2025'), ['Certificado APS diciembre'])
        self.assertEqual(titulos('?desde=2026-01-01&hasta=2026-06-30'), ['Certificado ENERGY marzo'])
        self.assertEqual(titulos('?desde=no-es-fecha'), titulos(), "una fecha mala no filtra ni revienta")
        r = self.client.get(self._carpeta(self.cli) + '?q=nada')
        self.assertContains(r, 'Ningún certificado con ese filtro.')
        self.assertEqual(r.context['anios'], [2026, 2025])
        self.assertContains(self.client.get(self._carpeta(self.vacio)), 'Esta carpeta está vacía.')

    def test_quitar_un_certificado_solo_gestion(self):
        cert = self._cert(self.cli, datetime.date(2026, 9, 1), nombre='Para quitar')
        url = reverse('gestion:eliminar_certificado_disposicion', args=[cert.pk])
        self.entrar(self.asesor)
        self.assertNotContains(self.client.get(self._carpeta(self.cli)), url)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(CertificadoDisposicion.objects.filter(pk=cert.pk).exists())
        self.entrar(self.admin)
        self.assertContains(self.client.get(self._carpeta(self.cli)), url)
        self.assertEqual(self.client.get(url).status_code, 405, "solo POST")
        respuesta = self.client.post(url, follow=True)
        self.assertContains(respuesta, 'Se quitó «Para quitar» de la carpeta.')
        self.assertFalse(CertificadoDisposicion.objects.exists())

    def test_un_cliente_con_certificados_no_se_puede_borrar_por_debajo(self):
        """PROTECT: los certificados no se pierden en silencio al borrar el cliente."""
        from django.db.models import ProtectedError
        self._cert(self.cli, datetime.date(2026, 9, 1))
        with self.assertRaises(ProtectedError):
            self.cli.delete()


class EnvioDeCertificadosTests(BaseCRM):
    """
    Enviar certificados de disposición por correo (oct-2026, pedido de la
    clienta): un correo POR CLIENTE, solo con sus certificados, al correo que
    se escriba (se sugiere el general). Solo administradores y asesores.
    """

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.auxiliar = self.persona('auxi', 'Auxiliares Administrativas', 'Luz', 'Mora')
        self.pollos = self.cliente('Pollos Savicol SAS', identificacion='800111', email='jorge@pollos.co')
        self.olimpica = self.cliente('Olímpica SAS', identificacion='800222', email='')
        self.sin_certs = self.cliente('Hotel Andino SAS', identificacion='800333')
        self.p1 = self._cert(self.pollos, 'Certificado_Jun_2026.pdf', datetime.date(2026, 6, 30))
        self.p2 = self._cert(self.pollos, 'Certificado_May_2026.pdf', datetime.date(2026, 5, 31))
        self.o1 = self._cert(self.olimpica, 'Olimpica_Sep.pdf', datetime.date(2026, 9, 15))
        self.url = reverse('gestion:enviar_certificados')
        self.datos = reverse('gestion:datos_envio_certificados')

    def _cert(self, cliente, nombre, fecha):
        return CertificadoDisposicion.objects.create(
            cliente=cliente, fecha=fecha, archivo=SimpleUploadedFile(nombre, b'%PDF-1.4 ' + nombre.encode()))

    def _post(self, **extra):
        datos = {'cliente': [self.pollos.pk, self.olimpica.pk],
                 f'destinatarios_{self.pollos.pk}': 'jorge@pollos.co',
                 f'certificados_{self.pollos.pk}': [self.p1.pk, self.p2.pk],
                 f'destinatarios_{self.olimpica.pk}': 'ambiental@olimpica.co, otro@olimpica.co',
                 f'certificados_{self.olimpica.pk}': [self.o1.pk],
                 'asunto': 'Certificados de disposición final - {cliente}',
                 'mensaje': 'Buen día, adjuntamos sus certificados.',
                 'responder_a': '', 'volver': reverse('gestion:disposiciones_finales')}
        datos.update(extra)
        return self.client.post(self.url, datos, follow=True)

    def test_solo_gestion_y_asesores_envian(self):
        self.entrar(self.auxiliar)
        self.assertEqual(self.client.post(self.url, {}).status_code, 403)
        self.assertEqual(self.client.get(self.datos + '?q=pollos').status_code, 403)
        pagina = self.client.get(reverse('gestion:disposiciones_finales'))
        self.assertNotContains(pagina, 'Enviar por correo', msg_prefix="los auxiliares suben y consultan, no envían")
        self.assertNotContains(pagina, 'id="ec-modal"')
        self.entrar(self.asesor)
        self.assertContains(self.client.get(reverse('gestion:disposiciones_finales')), 'Enviar por correo')
        carpeta = self.client.get(reverse('gestion:carpeta_disposicion', args=[self.pollos.pk]))
        self.assertContains(carpeta, f'data-cliente="{self.pollos.pk}"', msg_prefix="desde su carpeta, ya viene elegido")

    def test_el_popup_trae_los_clientes_bajo_demanda(self):
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(self.datos + '?q=p').json()['clientes'], [], "mínimo 2 letras")
        clientes = self.client.get(self.datos + '?q=SAS').json()['clientes']
        self.assertEqual({c['pk'] for c in clientes}, {self.pollos.pk, self.olimpica.pk},
                         "solo los que tienen certificados")
        cliente = self.client.get(self.datos + f'?cliente={self.pollos.pk}').json()['cliente']
        self.assertEqual(cliente['correo'], 'jorge@pollos.co', "se sugiere el correo general")
        self.assertEqual([c['pk'] for c in cliente['certificados']], [self.p1.pk, self.p2.pk])

    def test_sale_un_correo_por_cliente_solo_con_sus_certificados(self):
        self.entrar(self.asesor)
        respuesta = self._post()
        self.assertContains(respuesta, 'Se enviaron 2 correos')
        self.assertEqual(len(mail.outbox), 2)
        por_asunto = {m.subject: m for m in mail.outbox}
        pollos = por_asunto['Certificados de disposición final - Pollos Savicol SAS']
        olimpica = por_asunto['Certificados de disposición final - Olímpica SAS']
        self.assertEqual(pollos.to, ['jorge@pollos.co'])
        self.assertEqual(olimpica.to, ['ambiental@olimpica.co', 'otro@olimpica.co'], "el correo se escribe a mano")
        self.assertEqual(len(pollos.attachments), 2)
        self.assertEqual(len(olimpica.attachments), 1)
        self.assertTrue(all('Pollos' in a[0] for a in pollos.attachments))
        self.assertIn('Olimpica_Sep', olimpica.attachments[0][0])
        # Quedan en el historial del Centro de correos, uno por cliente.
        registros = EnvioCorreo.objects.order_by('cliente__nombre')
        self.assertEqual([r.cliente for r in registros], [self.olimpica, self.pollos])
        self.assertEqual(registros[1].adjuntos, [f'certificado:{self.p1.pk}', f'certificado:{self.p2.pk}'])
        self.assertEqual({r.enviado_por for r in registros}, {self.asesor})

    def test_si_algo_no_sirve_no_sale_ningun_correo(self):
        self.entrar(self.asesor)
        casos = [
            ({f'certificados_{self.pollos.pk}': [self.p1.pk, self.o1.pk],
              f'certificados_{self.olimpica.pk}': []}, 'Marca al menos un certificado de Olímpica SAS.'),
            ({f'destinatarios_{self.olimpica.pk}': ''}, 'Escribe al menos un correo para Olímpica SAS.'),
            ({f'destinatarios_{self.pollos.pk}': 'no-es-correo'}, '«no-es-correo» (Pollos Savicol SAS) no es un correo válido.'),
            ({'asunto': ''}, 'Escribe el asunto del correo.'),
            ({'cliente': []}, 'Elige al menos un cliente.'),
        ]
        for extra, error in casos:
            with self.subTest(error=error):
                respuesta = self._post(**extra)
                self.assertContains(respuesta, error)
                self.assertContains(respuesta, 'No se envió ningún correo.')
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(EnvioCorreo.objects.exists())

    def test_un_certificado_de_otro_cliente_no_se_cuela(self):
        self.entrar(self.asesor)
        self._post(**{'cliente': [self.pollos.pk], f'certificados_{self.pollos.pk}': [self.p1.pk, self.o1.pk]})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(mail.outbox[0].attachments), 1, "el de Olímpica se ignora")
        self.assertEqual(EnvioCorreo.objects.get().adjuntos, [f'certificado:{self.p1.pk}'])

    def test_si_el_servidor_rechaza_queda_registrado_como_fallido(self):
        self.entrar(self.asesor)
        with patch('django.core.mail.EmailMultiAlternatives.send', side_effect=OSError('SMTP caído')):
            respuesta = self._post(**{'cliente': [self.pollos.pk]})
        self.assertContains(respuesta, 'rechazó el envío a Pollos Savicol SAS')
        registro = EnvioCorreo.objects.get()
        self.assertEqual(registro.estado, 'FALLIDO')
        self.assertIn('SMTP caído', registro.error)

    def test_el_centro_de_correos_puede_reenviarlos(self):
        from .views import _resolver_adjunto_correo
        r = _resolver_adjunto_correo(f'certificado:{self.p1.pk}')
        self.assertEqual(r['nombre'], 'Certificado_Jun_2026 - Pollos Savicol SAS.pdf')
        self.assertIn('Certificado de disposición final', r['linea'])
        self.assertIsNone(_resolver_adjunto_correo('certificado:999999'))


class RegistroFotograficoPorPuntoTests(BaseCRM):
    """
    Registro fotográfico POR PUNTO (oct-2026, pedido de Santiago): los puntos
    se crean desde la programación y quedan guardados en el cliente para sus
    próximas programaciones; se anclan a la orden; al conductor le sale una
    tarea por cada uno y cada foto va al suyo; el expediente las agrupa.
    """

    def setUp(self):
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.conductor = self.persona('conductor', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.camion = self.vehiculo()
        self.cli = self.cliente()
        self.norte = Sede.objects.create(cliente=self.cli, nombre='Sede Norte', direccion='Cll 170 # 8-20')
        self.trampa = PuntoRegistro.objects.create(cliente=self.cli, nombre='Trampa de grasa cocina')
        self.cuarto = PuntoRegistro.objects.create(cliente=self.cli, nombre='Cuarto de residuos')
        self.otro = self.cliente('Otro cliente', identificacion='800999')
        self.ajeno = PuntoRegistro.objects.create(cliente=self.otro, nombre='Punto ajeno')
        self.entrar(self.asesor)

    def datos(self, **extra):
        datos = {
            'fecha': timezone.localdate().isoformat(), 'cliente': self.cli.pk,
            'hora_ingreso_bodega': '06:00', 'sitio_inicio': '', 'hora_servicio': '08:00',
            'sede_cliente': self.norte.pk, 'tercero': '', 'direccion': 'Cll 170 # 8-20',
            'observaciones_servicio': 'Succión', 'paleada': '',
            'bascula': '', 'bascula_sitio': '', 'registro_fotografico': 'SI',
            'responsable_sg': '', 'requiere_disposicion_final': 'NO',
            'dispositor_final': '', 'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk,
            'trasiego_vehiculo': '', 'nombre_contacto_recibe': '',
            'cuadrilla-conductor': self.conductor.pk, 'cuadrilla-vehiculo': self.camion.pk,
            'cuadrilla-ayudante': '', 'cuadrilla-ayudante2': '',
        }
        datos.update(extra)
        return datos

    def _orden_con(self, *puntos):
        self.client.post(reverse('gestion:crear_programacion'), self.datos(puntos_registro=[p.pk for p in puntos]))
        return OrdenServicio.objects.order_by('-pk').first()

    def test_el_punto_se_crea_desde_la_programacion_y_queda_en_el_cliente(self):
        url = reverse('gestion:crear_punto_registro')
        r = self.client.post(url, {'cliente': self.cli.pk, 'nombre': '  Tanque   de lodos '}).json()
        self.assertTrue(r['ok'])
        punto = PuntoRegistro.objects.get(pk=r['id'])
        self.assertEqual((punto.cliente, punto.nombre, punto.activo), (self.cli, 'Tanque de lodos', True))
        # El mismo nombre (sin importar mayúsculas) no se duplica.
        r2 = self.client.post(url, {'cliente': self.cli.pk, 'nombre': 'tanque de lodos'}).json()
        self.assertEqual(r2['id'], punto.pk)
        self.assertEqual(PuntoRegistro.objects.filter(cliente=self.cli).count(), 3)
        # Sin cliente o sin nombre, no.
        self.assertFalse(self.client.post(url, {'cliente': '', 'nombre': 'X'}).json()['ok'])
        self.assertFalse(self.client.post(url, {'cliente': self.cli.pk, 'nombre': '  '}).json()['ok'])
        # Vuelve a aparecer en la siguiente programación de ESE cliente, y no en la de otro.
        pagina = self.client.get(reverse('gestion:crear_programacion'))
        puntos = pagina.context['puntos_por_cliente']
        self.assertEqual([p['nombre'] for p in puntos[str(self.cli.pk)]],
                         ['Cuarto de residuos', 'Tanque de lodos', 'Trampa de grasa cocina'])
        self.assertEqual([p['nombre'] for p in puntos[str(self.otro.pk)]], ['Punto ajeno'])
        self.assertContains(pagina, 'id="puntos-cliente-data"')

    def test_quitar_un_punto_lo_oculta_sin_tocar_las_ordenes(self):
        orden = self._orden_con(self.trampa)
        r = self.client.post(reverse('gestion:quitar_punto_registro', args=[self.trampa.pk])).json()
        self.assertTrue(r['ok'])
        self.trampa.refresh_from_db()
        self.assertFalse(self.trampa.activo)
        self.assertNotIn('Trampa de grasa cocina',
                         [p['nombre'] for p in self.client.get(reverse('gestion:crear_programacion'))
                          .context['puntos_por_cliente'][str(self.cli.pk)]])
        self.assertEqual(list(orden.puntos_registro.all()), [self.trampa], "la orden lo conserva")
        # Crearlo de nuevo lo vuelve a mostrar.
        self.client.post(reverse('gestion:crear_punto_registro'), {'cliente': self.cli.pk, 'nombre': 'Trampa de grasa cocina'})
        self.trampa.refresh_from_db()
        self.assertTrue(self.trampa.activo)

    def test_solo_gestion_y_asesores_crean_puntos(self):
        self.entrar(self.conductor)
        self.assertEqual(self.client.post(reverse('gestion:crear_punto_registro'),
                                          {'cliente': self.cli.pk, 'nombre': 'X'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('gestion:quitar_punto_registro', args=[self.trampa.pk])).status_code, 403)

    def test_con_si_hay_que_marcar_un_punto_y_de_este_cliente(self):
        respuesta = self.client.post(reverse('gestion:crear_programacion'), self.datos())
        self.assertContains(respuesta, 'Marca o crea al menos un punto donde se toma el registro fotográfico.')
        self.assertFalse(OrdenServicio.objects.exists())
        # Un punto de OTRO cliente no se acepta.
        respuesta = self.client.post(reverse('gestion:crear_programacion'),
                                     self.datos(puntos_registro=[self.ajeno.pk]))
        self.assertIn('puntos_registro', respuesta.context['form'].errors)
        self.assertFalse(OrdenServicio.objects.exists())

    def test_los_puntos_marcados_quedan_anclados_a_la_orden(self):
        orden = self._orden_con(self.trampa, self.cuarto)
        self.assertEqual(set(orden.puntos_registro.all()), {self.trampa, self.cuarto})
        self.assertEqual([p['nombre'] for p in orden.puntos_marcados()],
                         ['Cuarto de residuos', 'Trampa de grasa cocina'])
        _, derecha = orden.programacion_origen.resumen_checklist()
        self.assertEqual(dict(derecha)['REGISTRO FOTOGRÁFICO'],
                         'SÍ — SUBIR FOTOS EN: Cuarto de residuos, Trampa de grasa cocina')
        self.entrar(self.conductor)
        self.assertContains(self.client.get(reverse('gestion:detalle_orden_conductor', args=[orden.pk])),
                            'En: Cuarto de residuos, Trampa de grasa cocina')

    def test_con_no_lo_marcado_se_descarta(self):
        self.client.post(reverse('gestion:crear_programacion'),
                         self.datos(registro_fotografico='NO', puntos_registro=[self.trampa.pk]))
        orden = OrdenServicio.objects.get()
        self.assertEqual(orden.puntos_registro.count(), 0)
        self.assertTrue(orden.fotos_completas(), "sin registro no falta nada")

    def test_al_conductor_le_sale_una_tarea_por_punto_y_cada_foto_va_al_suyo(self):
        orden = self._orden_con(self.trampa, self.cuarto)
        self.entrar(self.conductor)
        url = reverse('gestion:detalle_orden_conductor', args=[orden.pk])
        respuesta = self.client.get(url)
        tareas = [t for t in respuesta.context['tareas'] if t['formulario'] == 'fotos']
        self.assertEqual([t['titulo'] for t in tareas],
                         ['Sube las fotos de Cuarto de residuos', 'Sube las fotos de Trampa de grasa cocina'])
        self.assertContains(respuesta, f'name="punto" value="punto:{self.trampa.pk}"')
        self.client.post(url, {'submit_fotos': '1', 'punto': f'punto:{self.trampa.pk}',
                               'fotos': [imagen('t1.png'), imagen('t2.png')]})
        self.assertEqual(orden.fotos_registro.filter(punto=self.trampa).count(), 2)
        self.assertFalse(orden.fotos_completas())
        tarjeta = self.client.get(reverse('gestion:dashboard_conductor')).context['tarjetas_hoy'][0]
        self.assertIn('las fotos de Cuarto de residuos', tarjeta['faltan'])
        self.assertNotIn('las fotos de Trampa de grasa cocina', tarjeta['faltan'])
        self.client.post(url, {'submit_fotos': '1', 'punto': f'punto:{self.cuarto.pk}', 'fotos': [imagen('c1.png')]})
        self.assertTrue(OrdenServicio.objects.get(pk=orden.pk).fotos_completas())

    def test_no_se_sube_sin_punto_ni_a_un_punto_que_no_es_de_la_orden(self):
        orden = self._orden_con(self.trampa)
        self.entrar(self.conductor)
        url = reverse('gestion:detalle_orden_conductor', args=[orden.pk])
        respuesta = self.client.post(url, {'submit_fotos': '1', 'fotos': [imagen('x.png')]}, follow=True)
        self.assertContains(respuesta, 'Indica a cuál punto corresponden las fotos.')
        for clave in (f'punto:{self.cuarto.pk}', f'punto:{self.ajeno.pk}', 'punto:999999', 'sede:1'):
            with self.subTest(clave=clave):
                self.client.post(url, {'submit_fotos': '1', 'punto': clave, 'fotos': [imagen('x.png')]})
        self.assertFalse(orden.fotos_registro.exists())

    def test_el_expediente_muestra_las_fotos_de_cada_punto_por_separado(self):
        orden = self._orden_con(self.trampa, self.cuarto)
        FotoRegistro.objects.create(orden=orden, punto=self.trampa, archivo=imagen('t1.png'), subido_por=self.conductor)
        url = reverse('gestion:detalle_orden', args=[orden.pk])
        respuesta = self.client.get(url)
        self.assertEqual([(g['nombre'], g['hecho'], len(g['fotos'])) for g in respuesta.context['fotos_por_punto']],
                         [('Cuarto de residuos', False, 0), ('Trampa de grasa cocina', True, 1)])
        self.assertFalse(respuesta.context['soportes_ok'])
        self.assertContains(respuesta, 'Registro fotográfico · Trampa de grasa cocina')
        self.assertContains(respuesta, f'name="punto" value="punto:{self.cuarto.pk}"')
        lista = self.client.get(reverse('gestion:lista_ordenes'))
        pendientes = [p['etiqueta'] for p in [o for o in lista.context['ordenes'] if o.pk == orden.pk][0].pendientes]
        self.assertIn('Fotos de Cuarto de residuos', pendientes)
        self.assertNotIn('Fotos de Trampa de grasa cocina', pendientes)
        self.client.post(url, {'submit_fotos': '1', 'punto': f'punto:{self.cuarto.pk}', 'fotos': [imagen('c1.png')]})
        self.assertTrue(self.client.get(url).context['soportes_ok'])

    def test_una_foto_de_un_punto_que_se_desmarco_no_se_pierde(self):
        orden = self._orden_con(self.trampa, self.cuarto)
        FotoRegistro.objects.create(orden=orden, punto=self.cuarto, archivo=imagen('c1.png'))
        orden.puntos_registro.set([self.trampa])
        self.assertEqual([(g['nombre'], g['suelto'], len(g['fotos'])) for g in orden.fotos_por_punto()],
                         [('Trampa de grasa cocina', False, 0), ('Sin punto', True, 1)])
        self.assertFalse(orden.fotos_completas())

    def test_editar_la_orden_cambia_los_puntos_anclados(self):
        orden = self._orden_con(self.trampa)
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]),
                         self.datos(puntos_registro=[self.cuarto.pk]))
        orden.refresh_from_db()
        self.assertEqual(list(orden.puntos_registro.all()), [self.cuarto])
        self.assertEqual(list(orden.programacion_origen.puntos_registro.all()), [self.cuarto])


class EditarSoportesDesdeElExpedienteTests(BaseCRM):
    """
    Oct-2026: desde el expediente, administradores y asesores quitan fotos del
    registro fotográfico y el tiquete de báscula que ya subió el equipo, y
    añaden o reemplazan. El conductor no.
    """
    # Mismo escenario que el registro por punto (sin repetir sus pruebas).
    datos = RegistroFotograficoPorPuntoTests.datos
    _orden_con = RegistroFotograficoPorPuntoTests._orden_con

    def setUp(self):
        RegistroFotograficoPorPuntoTests.setUp(self)
        self.orden = self._orden_con(self.trampa)
        self.url = reverse('gestion:detalle_orden', args=[self.orden.pk])

    def test_el_asesor_quita_una_foto_y_se_borra_el_archivo(self):
        foto = FotoRegistro.objects.create(orden=self.orden, punto=self.trampa, archivo=imagen('t1.png'),
                                           subido_por=self.conductor)
        otra = FotoRegistro.objects.create(orden=self.orden, punto=self.trampa, archivo=imagen('t2.png'))
        ruta = foto.archivo.name
        self.assertTrue(self.orden.fotos_completas())
        pagina = self.client.get(self.url)
        self.assertContains(pagina, f'name="foto" value="{foto.pk}"')
        respuesta = self.client.post(self.url, {'submit_quitar_foto': '1', 'foto': foto.pk}, follow=True)
        self.assertContains(respuesta, 'Foto de Trampa de grasa cocina quitada del registro fotográfico.')
        self.assertEqual(list(self.orden.fotos_registro.all()), [otra])
        self.assertFalse(foto.archivo.storage.exists(ruta))
        # Sin fotos, el punto vuelve a quedar pendiente.
        self.client.post(self.url, {'submit_quitar_foto': '1', 'foto': otra.pk})
        self.assertFalse(OrdenServicio.objects.get(pk=self.orden.pk).fotos_completas())

    def test_no_se_quita_una_foto_de_otra_orden(self):
        otra_orden = self._orden_con(self.cuarto)
        ajena = FotoRegistro.objects.create(orden=otra_orden, punto=self.cuarto, archivo=imagen('c.png'))
        respuesta = self.client.post(self.url, {'submit_quitar_foto': '1', 'foto': ajena.pk}, follow=True)
        self.assertContains(respuesta, 'Esa foto no es de esta orden.')
        self.assertTrue(FotoRegistro.objects.filter(pk=ajena.pk).exists())

    def test_tambien_se_quitan_las_fotos_sin_punto(self):
        suelta = FotoRegistro.objects.create(orden=self.orden, archivo=imagen('s.png'))
        self.assertContains(self.client.get(self.url), f'name="foto" value="{suelta.pk}"')
        self.client.post(self.url, {'submit_quitar_foto': '1', 'foto': suelta.pk})
        self.assertFalse(FotoRegistro.objects.filter(pk=suelta.pk).exists())

    def test_el_tiquete_de_bascula_se_cambia_y_se_quita(self):
        OrdenServicio.objects.filter(pk=self.orden.pk).update(bascula='PESAN')
        self.client.post(self.url, {'submit_bascula': '1', 'bascula_adjunto': imagen('tiquete1.png')})
        self.orden.refresh_from_db()
        primero = self.orden.bascula_adjunto.name
        pagina = self.client.get(self.url)
        self.assertContains(pagina, 'Cambiar el tiquete')
        self.assertContains(pagina, 'name="submit_quitar_bascula"')
        respuesta = self.client.post(self.url, {'submit_bascula': '1', 'bascula_adjunto': imagen('tiquete2.png')},
                                     follow=True)
        self.assertContains(respuesta, 'Soporte de báscula reemplazado.')
        self.orden.refresh_from_db()
        self.assertNotEqual(self.orden.bascula_adjunto.name, primero)
        ruta = self.orden.bascula_adjunto.name
        respuesta = self.client.post(self.url, {'submit_quitar_bascula': '1'}, follow=True)
        self.assertContains(respuesta, 'Tiquete de báscula quitado')
        self.orden.refresh_from_db()
        self.assertFalse(self.orden.bascula_adjunto)
        self.assertFalse(self.orden.bascula_adjunto.storage.exists(ruta))
        self.assertFalse(respuesta.context['soportes_ok'])
        self.assertContains(respuesta, 'Cargar tiquete')

    def test_el_conductor_no_quita_nada(self):
        foto = FotoRegistro.objects.create(orden=self.orden, punto=self.trampa, archivo=imagen('t1.png'))
        self.entrar(self.conductor)
        self.assertEqual(self.client.post(self.url, {'submit_quitar_foto': '1', 'foto': foto.pk}).status_code, 403)
        # Ni desde su propia vista del servicio.
        self.client.post(reverse('gestion:detalle_orden_conductor', args=[self.orden.pk]),
                         {'submit_quitar_foto': '1', 'foto': foto.pk})
        self.assertTrue(FotoRegistro.objects.filter(pk=foto.pk).exists())
        self.assertNotContains(self.client.get(reverse('gestion:detalle_orden_conductor', args=[self.orden.pk])),
                               'submit_quitar_foto')


class MigracionFotosPorSedeTests(TransactionTestCase):
    """
    Ensaya gestion/0086-0087 con fotos de antes: el adjunto único de la orden
    y los documentos «Registro fotográfico (...)» pasan a FotoRegistro como
    fotos generales, sin tocar los demás documentos de la orden.
    """
    antes = [('gestion', '0085_datos_del_conductor_en_el_acta')]
    despues = [('gestion', '0087_quita_el_adjunto_unico_del_registro')]

    def tearDown(self):
        # Deja la base en la última migración: las pruebas que vengan después la necesitan.
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(ejecutor.loader.graph.leaf_nodes())

    def test_las_fotos_viejas_pasan_a_la_tabla_nueva(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.antes)
        viejo = ejecutor.loader.project_state(self.antes).apps
        User = viejo.get_model('auth', 'User')
        Cliente = viejo.get_model('gestion', 'Cliente')
        Orden = viejo.get_model('gestion', 'OrdenServicio')
        Documento = viejo.get_model('gestion', 'DocumentoOrden')
        asesor = User.objects.create(username='asesor')
        cliente = Cliente.objects.create(nombre='Crepes', identificacion='900')
        con_fotos = Orden.objects.create(numero_orden=22204, cliente=cliente, asesor=asesor,
                                         registro_fotografico='SI',
                                         registro_fotografico_adjunto='ordenes_documentos/primera.png')
        Orden.objects.create(numero_orden=22205, cliente=cliente, asesor=asesor)
        Documento.objects.create(orden=con_fotos, archivo='ordenes_documentos/segunda.png',
                                 descripcion='Registro fotográfico (Carlos Pérez)')
        Documento.objects.create(orden=con_fotos, archivo='ordenes_documentos/acta.pdf',
                                 descripcion='Acta física')

        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.despues)
        nuevo = ejecutor.loader.project_state(self.despues).apps
        Foto = nuevo.get_model('gestion', 'FotoRegistro')
        Documento = nuevo.get_model('gestion', 'DocumentoOrden')
        Orden = nuevo.get_model('gestion', 'OrdenServicio')

        fotos = list(Foto.objects.filter(orden_id=22204).order_by('subido_en', 'pk'))
        self.assertEqual([f.archivo.name for f in fotos],
                         ['ordenes_documentos/primera.png', 'ordenes_documentos/segunda.png'])
        self.assertEqual(fotos[1].nota, 'Registro fotográfico (Carlos Pérez)', "quién la subió no se pierde")
        self.assertTrue(all(f.sede_id is None and f.tercero_id is None for f in fotos), "son fotos generales")
        self.assertFalse(Foto.objects.filter(orden_id=22205).exists())
        self.assertEqual([d.descripcion for d in Documento.objects.filter(orden_id=22204)], ['Acta física'],
                         "el documento copiado se quita; el acta se queda")
        self.assertFalse(any(f.name == 'registro_fotografico_adjunto' for f in Orden._meta.get_fields()))


class DemoConductorTests(BaseCRM):
    """El comando que arma una orden de prueba para capacitar conductores (oct-2026)."""

    def _correr(self, *args):
        from io import StringIO
        from django.core.management import call_command
        salida = StringIO()
        call_command('crear_demo_conductor', *args, stdout=salida)
        return salida.getvalue()

    def test_crea_el_conductor_con_su_orden_de_hoy_y_las_fotos_por_sede(self):
        self.persona('admin', superusuario=True)
        salida = self._correr()
        conductor = User.objects.get(username='demo_conductor')
        self.assertTrue(conductor.groups.filter(name='Conductores').exists())
        self.assertTrue(conductor.check_password('Demo.2026'))
        self.assertTrue(DocumentoPersonal.objects.filter(usuario=conductor, tipo='SEGURIDAD_SOCIAL').exists())
        orden = OrdenServicio.objects.get()
        recorrido = orden.recorridos.get()
        self.assertEqual((recorrido.conductor, recorrido.fecha_recorrido), (conductor, timezone.localdate()))
        self.assertEqual([p['nombre'] for p in orden.puntos_marcados()], ['Cuarto de residuos', 'Trampa de grasa cocina'])
        self.assertIn(f'#{orden.numero_orden}', salida)
        self.assertIn('demo_conductor', salida)
        # Lo ve en su jornada, con sus tareas.
        self.client.force_login(conductor)
        tarjetas = self.client.get(reverse('gestion:dashboard_conductor')).context['tarjetas_hoy']
        self.assertEqual([t['orden'].pk for t in tarjetas], [orden.pk])
        self.assertIn('las fotos de Trampa de grasa cocina', tarjetas[0]['faltan'])
        # Correrlo otra vez no duplica nada; --nueva sí crea otra orden.
        self._correr()
        self.assertEqual((OrdenServicio.objects.count(), Vehiculo.objects.filter(placa='DEMO001').count()), (1, 1))
        self._correr('--nueva')
        self.assertEqual(OrdenServicio.objects.count(), 2)

    def test_borrar_limpia_toda_la_demo(self):
        self.persona('admin', superusuario=True)
        self._correr()
        salida = self._correr('--borrar')
        self.assertIn('Demo borrada', salida)
        self.assertFalse(OrdenServicio.objects.exists())
        self.assertFalse(Programacion.objects.exists())
        self.assertFalse(User.objects.filter(username='demo_conductor').exists())
        self.assertFalse(Vehiculo.objects.filter(placa='DEMO001').exists())
        self.assertFalse(Cliente.objects.filter(nombre='Cliente de prueba (demo)').exists())
        self.assertTrue(User.objects.filter(username='admin').exists(), "lo demás no se toca")


class MigracionSedesAPuntosTests(TransactionTestCase):
    """
    Ensaya gestion/0088-0089: lo marcado por sede o tercero (y las fotos
    ancladas a ellos) pasa a PUNTOS del cliente con el mismo nombre.
    """
    antes = [('gestion', '0087_quita_el_adjunto_unico_del_registro')]
    despues = [('gestion', '0089_quita_las_sedes_del_registro')]

    def tearDown(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(ejecutor.loader.graph.leaf_nodes())

    def test_las_sedes_marcadas_y_sus_fotos_pasan_a_puntos(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.antes)
        viejo = ejecutor.loader.project_state(self.antes).apps
        User = viejo.get_model('auth', 'User')
        Cliente = viejo.get_model('gestion', 'Cliente')
        Sede = viejo.get_model('gestion', 'Sede')
        Tercero = viejo.get_model('gestion', 'Tercero')
        Orden = viejo.get_model('gestion', 'OrdenServicio')
        Foto = viejo.get_model('gestion', 'FotoRegistro')
        asesor = User.objects.create(username='asesor')
        cliente = Cliente.objects.create(nombre='Crepes', identificacion='900')
        norte = Sede.objects.create(cliente=cliente, nombre='Sede Norte')
        bodega = Tercero.objects.create(cliente=cliente, nombre='Bodega')
        orden = Orden.objects.create(numero_orden=22204, cliente=cliente, asesor=asesor, registro_fotografico='SI')
        orden.sedes_registro.add(norte)
        orden.terceros_registro.add(bodega)
        Foto.objects.create(orden=orden, sede=norte, archivo='ordenes_documentos/n.png')
        Foto.objects.create(orden=orden, archivo='ordenes_documentos/general.png')

        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.despues)
        nuevo = ejecutor.loader.project_state(self.despues).apps
        Punto = nuevo.get_model('gestion', 'PuntoRegistro')
        Orden = nuevo.get_model('gestion', 'OrdenServicio')
        Foto = nuevo.get_model('gestion', 'FotoRegistro')
        self.assertEqual(sorted(Punto.objects.filter(cliente_id=cliente.pk).values_list('nombre', flat=True)),
                         ['Bodega', 'Sede Norte'])
        self.assertEqual(sorted(Orden.objects.get(pk=22204).puntos_registro.values_list('nombre', flat=True)),
                         ['Bodega', 'Sede Norte'])
        foto = Foto.objects.get(archivo='ordenes_documentos/n.png')
        self.assertEqual(foto.punto.nombre, 'Sede Norte')
        self.assertIsNone(Foto.objects.get(archivo='ordenes_documentos/general.png').punto_id)



# ============================================================
#  PREOPERACIONAL DEL VEHÍCULO Y CARPETA DEL PESV (oct-2026)
# ============================================================
class PreoperacionalTests(BaseCRM):
    """
    El conductor revisa el vehículo ANTES de salir con la lista de chequeo
    del tipo de su vehículo; el sistema pone el vehículo y el conductor.
    Un hallazgo no frena el servicio: queda con alerta y avisa a gestión.
    """

    def setUp(self):
        self.__dict__.update(self.servicio_completo())
        # Un Hino: 9 ítems (el 6 es la batería).
        self.camion.tipo = 'HINO'
        self.camion.save()
        self.admin = self.persona('admin', 'Administradores', 'Marta', 'Gil',
                                  correo='gestion@solmed.co')
        self.siso = self.persona('siso', 'SISO', 'Sara', 'Luna', correo='siso@solmed.co')
        self.url = reverse('gestion:preoperacional', args=[self.recorrido.pk])
        self.url_pdf = reverse('gestion:preoperacional_pdf', args=[self.recorrido.pk])
        self.url_orden = reverse('gestion:detalle_orden_conductor', args=[self.orden.pk])

    def respuestas(self, **cambios):
        datos = {f'item_{n}': 'B' for n in range(1, 10)}
        datos['dictamen'] = 'APTO'
        datos.update(cambios)
        return datos

    def tarea_preoperacional(self):
        tareas = self.client.get(self.url_orden).context['tareas']
        return next(t for t in tareas if t['titulo_corto'] == 'el preoperacional')

    def test_es_la_primera_tarea_del_conductor(self):
        self.entrar(self.conductor)
        tareas = self.client.get(self.url_orden).context['tareas']
        self.assertEqual(tareas[0]['titulo_corto'], 'el preoperacional')
        self.assertFalse(tareas[0]['hecha'])
        self.assertTrue(tareas[0]['habilitada'])
        self.assertEqual(tareas[0]['url'], self.url)

    def test_sin_tipo_de_vehiculo_no_hay_lista_y_la_tarea_queda_bloqueada(self):
        self.camion.tipo = ''
        self.camion.save()
        self.entrar(self.conductor)
        tarea = self.tarea_preoperacional()
        self.assertFalse(tarea['habilitada'])
        self.assertIn('no tiene tipo registrado', tarea['detalle'])
        respuesta = self.client.get(self.url)
        self.assertRedirects(respuesta, self.url_orden)
        self.assertEqual(self.client.post(self.url, self.respuestas()).status_code, 302)
        self.assertFalse(Preoperacional.objects.exists())

    def test_el_conductor_llena_la_lista_de_su_tipo_de_vehiculo(self):
        self.entrar(self.conductor)
        pantalla = self.client.get(self.url)
        self.assertContains(pantalla, 'Camión Hino')
        self.assertContains(pantalla, 'Batería (bornes limpios y soporte ajustado).')
        self.assertContains(pantalla, self.camion.placa)
        self.assertContains(pantalla, 'Carlos Pérez')
        self.assertNotContains(pantalla, 'name="item_10"')

        respuesta = self.client.post(self.url, self.respuestas(item_3='NA'))
        self.assertRedirects(respuesta, self.url_orden)
        pre = self.recorrido.preoperacional
        self.assertEqual(pre.tipo_vehiculo, 'HINO')
        self.assertTrue(pre.apto)
        self.assertEqual(pre.diligenciado_por, self.conductor)
        self.assertEqual(pre.items.count(), 9)
        self.assertEqual(pre.items.get(numero=3).estado, 'NA')
        self.assertEqual(pre.items.get(numero=6).texto, 'Batería (bornes limpios y soporte ajustado).')
        self.assertEqual(pre.items.get(numero=6).seccion, 'Mecánica, frenos y rodamiento')
        self.assertFalse(pre.tiene_hallazgos)
        self.assertEqual(len(mail.outbox), 0, "sin hallazgos no se avisa a nadie")
        tarea = self.tarea_preoperacional()
        self.assertTrue(tarea['hecha'])
        # Sin PDF para el conductor: vuelve a entrar a ver sus respuestas.
        self.assertNotIn('pdf', tarea)
        self.assertEqual(tarea['boton'], 'Ver tus respuestas')
        self.assertEqual(tarea['url'], self.url)
        self.assertContains(self.client.get(self.url), 'ya está registrado')

    def test_faltar_una_respuesta_no_deja_guardar(self):
        self.entrar(self.conductor)
        datos = self.respuestas()
        del datos['item_5']
        respuesta = self.client.post(self.url, datos)
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(Preoperacional.objects.exists())

    def test_un_item_malo_exige_observaciones_y_avisa_a_gestion(self):
        self.entrar(self.conductor)
        respuesta = self.client.post(self.url, self.respuestas(item_6='M'))
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Cuenta qué encontraste')
        self.assertFalse(Preoperacional.objects.exists())

        respuesta = self.client.post(self.url, self.respuestas(
            item_6='M', observaciones='Borne flojo, chispea al arrancar.'))
        self.assertRedirects(respuesta, self.url_orden)
        pre = self.recorrido.preoperacional
        self.assertTrue(pre.apto)
        self.assertTrue(pre.tiene_hallazgos)
        self.assertEqual([i.numero for i in pre.items_malos], [6])
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(set(correo.to),
                         {'gestion@solmed.co', 'siso@solmed.co', self.asesor.email})
        self.assertIn(self.camion.placa, correo.subject)
        self.assertIn('Batería', correo.body)
        self.assertIn('Borne flojo', correo.body)
        self.assertIn(self.url_pdf, correo.body)

    def test_no_apto_queda_registrado_con_alerta_y_avisa(self):
        self.entrar(self.conductor)
        self.client.post(self.url, self.respuestas(
            dictamen='NO_APTO', observaciones='Frenos sin presión.'))
        pre = self.recorrido.preoperacional
        self.assertFalse(pre.apto)
        self.assertTrue(pre.tiene_hallazgos)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('No apto para operar', mail.outbox[0].body)
        # El servicio sigue su curso: el conductor ve la orden con la alerta.
        tarea = self.tarea_preoperacional()
        self.assertTrue(tarea['hecha'])
        self.assertIn('hallazgos', tarea['detalle'])

    def test_las_fotos_de_los_hallazgos_se_guardan_y_salen_en_el_pdf(self):
        self.entrar(self.conductor)
        datos = self.respuestas(item_2='M', observaciones='Platón fisurado.')
        datos['fotos'] = [imagen('fisura1.png'), imagen('fisura2.png')]
        self.client.post(self.url, datos)
        pre = self.recorrido.preoperacional
        self.assertEqual(pre.fotos.count(), 2)
        self.entrar(self.siso)  # el PDF ya no lo baja el conductor (oct-2026)
        pdf = self.client.get(self.url_pdf)
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_corregirlo_reescribe_la_lista_y_conserva_las_fotos(self):
        self.entrar(self.conductor)
        datos = self.respuestas()
        datos['fotos'] = [imagen()]
        self.client.post(self.url, datos)
        self.client.post(self.url, self.respuestas(item_1='NA', item_9='M',
                                                   observaciones='Extintor vencido.'))
        pre = self.recorrido.preoperacional
        self.assertEqual(pre.items.count(), 9)
        self.assertEqual(pre.items.get(numero=1).estado, 'NA')
        self.assertEqual(pre.items.get(numero=9).estado, 'M')
        self.assertEqual(pre.fotos.count(), 1)
        self.assertEqual(Preoperacional.objects.count(), 1)
        # Al volver, la hoja trae lo guardado.
        pantalla = self.client.get(self.url)
        self.assertContains(pantalla, 'ya está registrado')
        self.assertContains(pantalla, 'Extintor vencido.')

    def test_el_pdf_lo_bajan_gestion_y_la_siso_pero_no_el_conductor(self):
        self.entrar(self.conductor)
        self.client.post(self.url, self.respuestas())
        for quien in (self.asesor, self.admin, self.siso):
            with self.subTest(quien=quien.username):
                self.entrar(quien)
                self.assertEqual(self.client.get(self.url_pdf).status_code, 200)
        # El conductor no descarga el PDF (oct-2026): ni el suyo ni el de otro.
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(self.url_pdf).status_code, 403)
        otro = self.persona('otro', 'Conductores')
        self.entrar(otro)
        self.assertEqual(self.client.get(self.url_pdf).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.entrar(self.persona('talento', 'Talento Humano'))
        self.assertEqual(self.client.get(self.url_pdf).status_code, 403)

    def test_la_siso_tambien_baja_el_pdf_de_la_encuesta_de_cierre(self):
        EncuestaConductor.objects.create(
            recorrido=self.recorrido, presento_fatiga='NO', realizo_pausas_activas='SI',
            molestias_fisicas='NO', tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo='NO')
        self.entrar(self.siso)
        url = reverse('gestion:encuesta_conductor_pdf', args=[self.recorrido.pk])
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_el_expediente_de_la_orden_muestra_el_preoperacional(self):
        self.entrar(self.asesor)
        url = reverse('gestion:detalle_orden', args=[self.orden.pk])
        self.assertContains(self.client.get(url), 'Pendiente')
        Preoperacional.objects.create(recorrido=self.recorrido, tipo_vehiculo='HINO',
                                      dictamen='NO_APTO', observaciones='x')
        pantalla = self.client.get(url)
        self.assertContains(pantalla, 'Con hallazgos')
        self.assertContains(pantalla, self.url_pdf)
        # El asesor también puede corregirlo.
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_el_vehiculo_lleva_su_tipo_en_la_ficha_y_la_lista(self):
        con_todos_los_vehiculos(self.asesor)
        self.entrar(self.asesor)
        self.assertContains(self.client.get(reverse('gestion:lista_vehiculos')), 'Camión Hino')
        self.camion.tipo = ''
        self.camion.save()
        self.assertContains(self.client.get(reverse('gestion:lista_vehiculos')), 'Sin tipo')
        pantalla = self.client.get(reverse('gestion:actualizar_vehiculo', args=[self.camion.pk]))
        self.assertContains(pantalla, 'name="tipo"')
        self.assertContains(pantalla, 'Vactor')


class CarpetaPESVTests(BaseCRM):
    """
    La carpeta «Plan Estratégico de Seguridad Vial»: la SISO (y gestión)
    ven los preoperacionales y las encuestas de cierre de CUALQUIER mes,
    con su resumen, y los bajan en Excel. El tablero solo muestra el mes.
    """

    def setUp(self):
        self.__dict__.update(self.servicio_completo())
        self.camion.tipo = 'VOLQUETA'
        self.camion.save()
        self.siso = self.persona('siso', 'SISO', 'Sara', 'Luna')
        self.admin = self.persona('admin', 'Administradores')
        self.url = reverse('gestion:pesv')
        self.hoy = timezone.localdate()
        # Un segundo servicio hace tres meses, con otro camión y otro conductor.
        self.otro_conductor = self.persona('cond2', 'Conductores', 'Luis', 'Mora')
        self.otro_camion = self.vehiculo('XYZ789', tipo='CAMIONETA')
        hace_tres_meses = (self.hoy.replace(day=15) - datetime.timedelta(days=80))
        self.viejo = Recorrido.objects.create(
            orden=self.orden, vehiculo=self.otro_camion, conductor=self.otro_conductor,
            fecha_recorrido=hace_tres_meses)

    def preoperacional(self, recorrido, dictamen='APTO', malos=()):
        pre = Preoperacional.objects.create(
            recorrido=recorrido, tipo_vehiculo=recorrido.vehiculo.tipo, dictamen=dictamen,
            observaciones='obs' if (malos or dictamen != 'APTO') else '')
        for n, item in enumerate(items_de(recorrido.vehiculo.tipo), start=1):
            ItemPreoperacional.objects.create(
                preoperacional=pre, numero=n, seccion=item['seccion'],
                texto=item['texto'], estado='M' if n in malos else 'B')
        return pre

    def encuesta(self, recorrido, riesgo='NO'):
        return EncuestaConductor.objects.create(
            recorrido=recorrido, presento_fatiga='NO', realizo_pausas_activas='SI',
            molestias_fisicas='NO', tiempos_adecuados='SI', cabina_optima='SI',
            zonas_seguras_descanso='SI', condicion_riesgo=riesgo,
            tipo_incidente='INCIDENTE_MENOR' if riesgo == 'SI' else '')

    def test_quien_entra(self):
        for quien in (self.siso, self.admin):
            with self.subTest(quien=quien.username):
                self.entrar(quien)
                self.assertEqual(self.client.get(self.url).status_code, 200)
                self.assertEqual(self.client.get(reverse('gestion:pesv_excel')).status_code, 200)
        for rol in ('Asesores', 'Conductores', 'Talento Humano', 'Planificadores',
                    'Auxiliares Administrativas'):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'x{rol[:4].lower()}', rol))
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self.client.get(reverse('gestion:pesv_excel')).status_code, 403)

    def test_la_siso_aterriza_en_la_carpeta_y_la_ve_en_el_menu(self):
        self.entrar(self.siso)
        respuesta = self.client.get(reverse('gestion:dashboard_redirect'), follow=True)
        self.assertEqual(respuesta.redirect_chain[-1][0], self.url)
        self.assertContains(respuesta, 'Seguridad vial (PESV)')
        self.entrar(self.asesor)
        self.assertNotContains(self.client.get(reverse('gestion:lista_ordenes')),
                               'Seguridad vial (PESV)')

    def test_la_carpeta_muestra_el_mes_pedido_con_su_resumen(self):
        self.preoperacional(self.recorrido, malos=(6, 7))
        self.preoperacional(self.viejo, dictamen='NO_APTO')
        self.encuesta(self.recorrido, riesgo='SI')
        self.encuesta(self.viejo)
        self.entrar(self.siso)

        este_mes = self.client.get(self.url, {'anio': self.hoy.year, 'mes': self.hoy.month})
        r = este_mes.context['resumen']
        self.assertEqual((r['preoperacionales'], r['no_aptos'], r['items_malos'],
                          r['encuestas'], r['casi_accidentes']), (1, 0, 2, 1, 1))
        self.assertEqual([p.recorrido for p in este_mes.context['preoperacionales']],
                         [self.recorrido])
        self.assertContains(este_mes, 'Frenos de aire, purga de tanques y freno de ahogo.')
        self.assertContains(este_mes, reverse('gestion:preoperacional_pdf', args=[self.recorrido.pk]))
        # Las encuestas van en su pestaña: la de preoperacionales no las carga.
        self.assertEqual(este_mes.context['encuestas'], [])
        encuestas = self.client.get(self.url, {'anio': self.hoy.year, 'mes': self.hoy.month, 'pestana': 'enc'})
        self.assertEqual([e.recorrido for e in encuestas.context['encuestas']], [self.recorrido])
        self.assertEqual(encuestas.context['preoperacionales'], [])
        self.assertContains(encuestas, reverse('gestion:encuesta_conductor_pdf', args=[self.recorrido.pk]))
        # El otro servicio no está (la placa sí sale, en el desplegable del filtro).
        self.assertNotContains(este_mes, reverse('gestion:preoperacional_pdf', args=[self.viejo.pk]))

        viejo = self.client.get(self.url, {'anio': self.viejo.fecha_recorrido.year,
                                           'mes': self.viejo.fecha_recorrido.month})
        self.assertEqual(viejo.context['resumen']['no_aptos'], 1)
        self.assertContains(viejo, 'XYZ789')

        todo = self.client.get(self.url, {'anio': self.hoy.year, 'mes': 'todo'})
        self.assertEqual(todo.context['resumen']['preoperacionales'],
                         2 if self.viejo.fecha_recorrido.year == self.hoy.year else 1)

    def test_se_filtra_por_vehiculo_conductor_y_solo_hallazgos(self):
        self.preoperacional(self.recorrido)
        self.viejo.fecha_recorrido = self.hoy
        self.viejo.save()
        self.preoperacional(self.viejo, malos=(1,))
        self.entrar(self.admin)
        params = {'anio': self.hoy.year, 'mes': self.hoy.month}
        self.assertEqual(len(self.client.get(self.url, params).context['preoperacionales']), 2)
        por_camion = self.client.get(self.url, {**params, 'vehiculo': self.otro_camion.pk})
        self.assertEqual([p.recorrido for p in por_camion.context['preoperacionales']], [self.viejo])
        por_conductor = self.client.get(self.url, {**params, 'conductor': self.conductor.pk})
        self.assertEqual([p.recorrido for p in por_conductor.context['preoperacionales']],
                         [self.recorrido])
        hallazgos = self.client.get(self.url, {**params, 'ver': 'hallazgos'})
        self.assertEqual([p.recorrido for p in hallazgos.context['preoperacionales']], [self.viejo])
        # El resumen sigue siendo del periodo completo.
        self.assertEqual(hallazgos.context['resumen']['preoperacionales'], 2)

    def test_los_servicios_pasados_sin_preoperacional_se_reclaman(self):
        self.entrar(self.siso)
        periodo = {'anio': self.viejo.fecha_recorrido.year, 'mes': self.viejo.fecha_recorrido.month,
                   'pestana': 'sin'}
        respuesta = self.client.get(self.url, periodo)
        self.assertEqual(respuesta.context['sin_preoperacional'], [self.viejo])
        self.assertEqual(respuesta.context['resumen']['sin_preoperacional'], 1)
        self.assertContains(respuesta, 'Sin preoperacional')
        self.preoperacional(self.viejo)
        respuesta = self.client.get(self.url, periodo)
        self.assertEqual(respuesta.context['sin_preoperacional'], [])

    def test_desde_la_carpeta_se_completa_un_preoperacional_aunque_el_servicio_este_cerrado(self):
        self.viejo.estado = 'COMPLETADO'
        self.viejo.save()
        url = reverse('gestion:preoperacional', args=[self.viejo.pk])
        periodo = {'anio': self.viejo.fecha_recorrido.year, 'mes': self.viejo.fecha_recorrido.month,
                   'pestana': 'sin'}
        for quien in (self.siso, self.admin, self.persona('root', superusuario=True)):
            with self.subTest(quien=quien.username):
                Preoperacional.objects.all().delete()
                self.entrar(quien)
                carpeta = self.client.get(self.url, periodo)
                self.assertContains(carpeta, url + '?volver=pesv')
                self.assertEqual(self.client.get(url + '?volver=pesv').status_code, 200)
                datos = {f'item_{n}': 'B' for n in range(1, 9)}
                datos['dictamen'] = 'APTO'
                respuesta = self.client.post(url + '?volver=pesv', datos)
                self.assertRedirects(respuesta, self.url)
                # No por self.viejo.preoperacional: el OneToOne queda cacheado en la instancia.
                pre = Preoperacional.objects.get(recorrido=self.viejo)
                self.assertEqual(pre.diligenciado_por, quien)
                self.assertEqual(pre.items.count(), 8)
                self.assertEqual(self.client.get(self.url, periodo).context['sin_preoperacional'], [])
        # El PDF dice quién lo registró y la SISO lo baja.
        self.entrar(self.siso)
        pdf = self.client.get(reverse('gestion:preoperacional_pdf', args=[self.viejo.pk]))
        self.assertEqual(pdf.status_code, 200)
        # Sin tipo en el vehículo no hay botón: primero se le pone el tipo.
        Preoperacional.objects.all().delete()
        self.otro_camion.tipo = ''
        self.otro_camion.save()
        carpeta = self.client.get(self.url, periodo)
        self.assertNotContains(carpeta, url + '?volver=pesv')
        self.assertContains(carpeta, 'Ponle el tipo al vehículo primero')

    def test_las_pestanas_y_la_paginacion(self):
        """Oct-2026: la carpeta no trae todo de golpe: una pestaña a la vez, de a 25."""
        from .views import PESV_POR_PAGINA
        orden = self.orden
        for i in range(PESV_POR_PAGINA + 3):
            rec = Recorrido.objects.create(orden=orden, vehiculo=self.camion, conductor=self.conductor,
                                           fecha_recorrido=self.hoy)
            self.preoperacional(rec, malos=(1,) if i == 0 else ())
        self.entrar(self.siso)
        params = {'anio': self.hoy.year, 'mes': self.hoy.month}
        primera = self.client.get(self.url, params)
        self.assertEqual(primera.context['pestana'], 'pre')
        self.assertEqual(len(primera.context['preoperacionales']), PESV_POR_PAGINA)
        self.assertEqual(primera.context['page_obj'].paginator.count, PESV_POR_PAGINA + 3)
        self.assertEqual(primera.context['resumen']['preoperacionales'], PESV_POR_PAGINA + 3)
        self.assertEqual([p['total'] for p in primera.context['pestanas']], [PESV_POR_PAGINA + 3, 0, 1])
        self.assertContains(primera, 'Encuestas de cierre')
        segunda = self.client.get(self.url, {**params, 'page': 2})
        self.assertEqual(len(segunda.context['preoperacionales']), 3)
        # Las pestañas conservan el filtro y vuelven a la página 1.
        enlace = [p['url'] for p in segunda.context['pestanas'] if p['clave'] == 'enc'][0]
        self.assertIn('pestana=enc', enlace)
        self.assertIn(f'mes={self.hoy.month}', enlace)
        self.assertNotIn('page=', enlace)
        # «Solo lo que exige atención» cuenta solo esas en la pestaña.
        hallazgos = self.client.get(self.url, {**params, 'ver': 'hallazgos'})
        self.assertEqual(hallazgos.context['page_obj'].paginator.count, 1)
        self.assertEqual(hallazgos.context['pestanas'][0]['total'], 1)
        # Una pestaña inventada cae en la de preoperacionales.
        self.assertEqual(self.client.get(self.url, {**params, 'pestana': 'x'}).context['pestana'], 'pre')

    def test_el_excel_trae_el_resumen_y_las_hojas(self):
        from openpyxl import load_workbook
        self.preoperacional(self.recorrido, dictamen='NO_APTO', malos=(7,))
        self.encuesta(self.recorrido)
        self.entrar(self.siso)
        excel = self.client.get(reverse('gestion:pesv_excel'),
                                {'anio': self.hoy.year, 'mes': self.hoy.month})
        self.assertEqual(excel.status_code, 200)
        libro = load_workbook(io.BytesIO(excel.content))
        self.assertEqual(libro.sheetnames, ['Resumen', 'Preoperacionales', 'Ítems malos',
                                            'Encuestas de cierre', 'Sin preoperacional'])
        resumen = {f[0]: f[1] for f in libro['Resumen'].iter_rows(values_only=True)}
        self.assertEqual(resumen['Preoperacionales'], 1)
        self.assertEqual(resumen['Vehículos no aptos'], 1)
        self.assertEqual(resumen['Ítems en mal estado'], 1)
        self.assertEqual(resumen['Encuestas de cierre'], 1)
        fila = list(libro['Preoperacionales'].iter_rows(min_row=2, values_only=True))[0]
        self.assertEqual(fila[3], self.camion.placa)
        self.assertEqual(fila[6], 'No apto para operar')
        self.assertEqual(fila[7], 1)
        self.assertEqual(libro['Ítems malos']['G2'].value,
                         'Frenos de aire, purga de tanques y freno de ahogo.')

    def test_el_tablero_resume_los_preoperacionales_del_mes_y_enlaza_la_carpeta(self):
        self.preoperacional(self.recorrido, dictamen='NO_APTO')
        self.entrar(self.admin)
        tablero = self.client.get(reverse('gestion:dashboard'))
        self.assertEqual(tablero.context['pesv']['preoperacionales_mes'], 1)
        self.assertEqual(tablero.context['pesv']['no_aptos_mes'], 1)
        self.assertContains(tablero, self.url)



# ============================================================
#  VISITAS TÉCNICAS (oct-2026): formato GC-F-01 v03
# ============================================================
class VisitasTecnicasTests(BaseCRM):
    """
    La oficina programa la visita (sección 1) y el ejecutivo la llena en
    campo (2 a 6, fotos y firmas) hasta marcarla realizada. Queda con su PDF.
    """

    def setUp(self):
        from .models import VisitaTecnica
        self.VisitaTecnica = VisitaTecnica
        self.cli = self.cliente()
        self.asesor = self.persona('asesor', 'Asesores', 'Ana', 'Ruiz')
        self.admin = self.persona('admin', 'Administradores', 'Marta', 'Gil')
        self.entrar(self.asesor)
        self.hoy = timezone.localdate()

    def datos_programacion(self, **cambios):
        datos = {
            'fecha_solicitud': self.hoy.isoformat(), 'fecha_programada': self.hoy.isoformat(),
            'hora_inicio': '09:30', 'ejecutivo': self.asesor.pk, 'cliente_acepta': 'SI',
            'medio_confirmacion': 'WHATSAPP', 'medio_otro': '', 'cliente': '',
            'empresa': 'Lácteos del Valle', 'nit': '901111222', 'actividad_economica': 'Alimentos',
            'contacto': 'Pedro Pinto', 'cargo_contacto': 'Jefe de planta', 'telefonos': '3001234567',
            'email': 'pedro@lacteos.co', 'direccion': 'Km 3 vía Cali', 'sede_planta': 'Planta 1',
            'persona_recibe': 'Pedro Pinto', 'cargo_recibe': 'Jefe de planta', 'telefono_recibe': '3001234567',
            'observaciones_ingreso': 'Llevar casco.',
        }
        datos.update(cambios)
        return datos

    def programar(self, **cambios):
        respuesta = self.client.post(reverse('gestion:crear_visita'), self.datos_programacion(**cambios))
        if respuesta.status_code != 302:
            contexto = respuesta.context
            detalle = (contexto['form'].errors if contexto and 'form' in contexto
                       else respuesta.content.decode()[:800])
            self.fail(f'La visita no se guardo ({respuesta.status_code}): {detalle}')
        return self.VisitaTecnica.objects.latest('numero')

    def publico(self):
        """Un navegador sin sesión: el cliente, que entra solo con su enlace."""
        return self.client_class()

    def aprobar(self, visita, nombre='Pedro Pinto', cargo='Jefe de planta'):
        """El cliente aprueba la solicitud desde su enlace; deja el buzón limpio."""
        respuesta = self.publico().post(reverse('gestion:aprobar_visita', args=[visita.token_aprobacion]),
                                        {'accion': 'aprobar', 'nombre': nombre, 'cargo': cargo})
        self.assertEqual(respuesta.status_code, 200)
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')
        mail.outbox.clear()
        return visita

    def firmar(self, visita, nombre='Pedro Pinto', cargo='Jefe de planta', firma=None):
        """El cliente firma desde su enlace (el token de firma nace si no existe)."""
        token = visita.asegurar_token_firma()
        respuesta = self.publico().post(reverse('gestion:firmar_visita', args=[token]),
                                        {'nombre': nombre, 'cargo': cargo, 'signature_data': firma or firma_data_uri()})
        visita.refresh_from_db()
        return respuesta

    def datos_campo(self, n_servicios=1, **cambios):
        datos = {
            'srv-TOTAL_FORMS': str(n_servicios), 'srv-INITIAL_FORMS': '0',
            'srv-MIN_NUM_FORMS': '0', 'srv-MAX_NUM_FORMS': '1000',
            'altura_ingreso': '4.2', 'ancho_ingreso': '3.5', 'restricciones_ingreso': 'Portón estrecho',
            'distancia_area': '60', 'ubicacion_tanque': 'Patio trasero, 3x2 m', 'profundidad_succion': '2.5',
            'distancia_mangueras': '40', 'disp_agua': 'SI', 'disp_energia': 'NO', 'espacio_maniobra': 'CONFIRMAR',
            'permisos_induccion': 'SI', 'espacios_confinados': 'NO', 'equipos': ['VACTOR', 'OTRO'],
            'equipo_otro': 'Grúa', 'personal_epp': 'Arnés y línea de vida.',
            'ev_planos': 'on', 'alcance_preliminar': 'Succión de trampa de grasa.',
            'actividades_necesarias': 'Lavado posterior.', 'info_confirmar_cliente': 'Volumen real.',
            'pendientes_ejecutivo': 'Cotizar', 'requerimientos_operaciones': 'Permiso de alturas.',
            'fecha_cotizacion': (self.hoy + datetime.timedelta(days=3)).isoformat(),
            'fecha_seguimiento': '', 'recomendaciones': 'Programar en la mañana.', 'notas_adicionales': '',
            'ejecutivo_realizo': 'Ana Ruiz', 'representante_cliente': '', 'cargo_representante': '',
            'val_constancia': 'on', 'fecha_cierre': '', 'entrega_operaciones_nombre': '',
            'entrega_operaciones_cargo': '', 'fecha_entrega_operaciones': '',
        }
        for i in range(n_servicios):
            datos.update({
                f'srv-{i}-id': '', f'srv-{i}-area_proceso': f'Área {i + 1}', f'srv-{i}-servicio_requerido': 'Succión',
                f'srv-{i}-residuo': 'Lodo de trampa de grasa', f'srv-{i}-caracteristicas': 'Viscoso',
                f'srv-{i}-cantidad_estimada': '5 m³', f'srv-{i}-frecuencia': 'Mensual',
                f'srv-{i}-caracterizacion': 'Conocida', f'srv-{i}-destino': 'Disposición',
                f'srv-{i}-condiciones_especiales': 'Olores',
            })
        datos.update(cambios)
        return datos

    def test_quien_entra_y_el_menu(self):
        url = reverse('gestion:lista_visitas')
        for quien in (self.asesor, self.admin):
            with self.subTest(quien=quien.username):
                self.entrar(quien)
                respuesta = self.client.get(url)
                self.assertEqual(respuesta.status_code, 200)
                self.assertContains(respuesta, 'Visitas técnicas')
        for rol in ('Conductores', 'Talento Humano', 'SISO', 'Planificadores'):
            with self.subTest(rol=rol):
                self.entrar(self.persona(f'x{rol[:4].lower()}', rol))
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.get(reverse('gestion:crear_visita')).status_code, 403)

    def test_se_programa_una_visita_a_un_prospecto_con_su_consecutivo(self):
        visita = self.programar()
        self.assertEqual(visita.codigo, 'VT-0001')
        self.assertEqual(visita.creada_por, self.asesor)
        self.assertIsNone(visita.cliente)
        self.assertEqual(visita.empresa, 'Lácteos del Valle')
        self.assertEqual(visita.hora_inicio, datetime.time(9, 30))
        self.assertEqual(self.programar(empresa='Otra S.A.S.').codigo, 'VT-0002')
        # Medio «Otro» exige decir cuál; sin empresa ni cliente no se programa.
        respuesta = self.client.post(reverse('gestion:crear_visita'),
                                     self.datos_programacion(medio_confirmacion='OTRO'))
        self.assertContains(respuesta, 'Di cuál fue el medio')
        respuesta = self.client.post(reverse('gestion:crear_visita'), self.datos_programacion(empresa=''))
        self.assertContains(respuesta, 'Escribe la empresa o elige un cliente')
        self.assertEqual(self.VisitaTecnica.objects.count(), 2)

    def test_un_cliente_registrado_llena_lo_que_falte_de_su_ficha(self):
        visita = self.programar(cliente=self.cli.pk, empresa='', nit='', direccion='', email='')
        self.assertEqual(visita.cliente, self.cli)
        self.assertEqual(visita.empresa, self.cli.nombre)
        self.assertEqual(visita.nit, self.cli.identificacion)
        self.assertEqual(visita.direccion, self.cli.direccion)
        self.assertEqual(visita.email, self.cli.email)
        detalle = self.client.get(reverse('gestion:detalle_visita', args=[visita.pk]))
        self.assertContains(detalle, 'Ficha del cliente')
        self.assertContains(detalle, 'VT-0001')
        # El desplegable agrupa «No cliente» (prospecto) y «Ya es cliente», con
        # los datos de cada uno para llenar la hoja al elegirlo.
        hoja = self.client.get(reverse('gestion:editar_visita', args=[visita.pk]))
        self.assertContains(hoja, '<optgroup label="No cliente">')
        self.assertContains(hoja, '<optgroup label="Ya es cliente">')
        self.assertContains(hoja, f'data-nit="{self.cli.identificacion}"')
        self.assertContains(hoja, f'value="{self.cli.pk}" selected')

    def test_la_lista_filtra_por_estado_ejecutivo_y_busca(self):
        a = self.programar()
        b = self.aprobar(self.programar(empresa='Curtiembres Norte', ejecutivo=self.admin.pk))
        url = reverse('gestion:lista_visitas')
        def codigos(**params):
            return [v.codigo for v in self.client.get(url, params).context['visitas']]
        self.assertEqual(set(codigos()), {a.codigo, b.codigo})
        self.assertEqual(codigos(estado='CONFIRMADA'), [b.codigo])
        self.assertEqual(codigos(ejecutivo=self.admin.pk), [b.codigo])
        self.assertEqual(codigos(q='VT-0001'), [a.codigo])
        self.assertEqual(codigos(q='curtiembres'), [b.codigo])
        self.assertEqual(codigos(estado='loquesea'), codigos())
        self.assertContains(self.client.get(url), 'Prospecto')

    def test_en_campo_se_guarda_por_partes_y_se_cierra_con_la_firma_del_cliente(self):
        visita = self.programar()
        url = reverse('gestion:campo_visita', args=[visita.pk])
        # Sin la aprobación del cliente no hay hoja de campo.
        self.assertRedirects(self.client.get(url), reverse('gestion:detalle_visita', args=[visita.pk]))
        self.aprobar(visita)
        pantalla = self.client.get(url)
        self.assertContains(pantalla, 'Información técnica del servicio')
        self.assertContains(pantalla, 'value="Ana Ruiz"', msg_prefix="el ejecutivo viene puesto")
        self.assertContains(pantalla, 'value="Pedro Pinto"', msg_prefix="quien recibe viene puesto")

        # Guardar y seguir después: no cierra la visita.
        datos = self.datos_campo(n_servicios=2, seguir='1')
        datos['fotos'] = [imagen('acceso.png')]
        respuesta = self.client.post(url, datos)
        self.assertRedirects(respuesta, url)
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')
        self.assertEqual(visita.servicios.count(), 2)
        self.assertEqual(visita.servicios.first().area_proceso, 'Área 1')
        self.assertEqual(visita.equipos_requeridos, 'VACTOR,OTRO')
        self.assertEqual(visita.equipos_lista(), ['Vactor', 'Otro: Grúa'])
        self.assertEqual(visita.disp_agua, 'SI')
        self.assertTrue(visita.ev_planos)
        self.assertFalse(visita.ev_fotos_accesos)
        self.assertEqual(visita.fotos.count(), 1)
        self.assertEqual(visita.fecha_cotizacion, self.hoy + datetime.timedelta(days=3))

        # «Guardar y pasar a la firma del cliente»: guarda y lleva al QR. La
        # visita sigue aprobada (abierta) hasta que el cliente firme.
        ids = [s.pk for s in visita.servicios.all()]
        base = self.datos_campo(n_servicios=2, **{'srv-INITIAL_FORMS': '2', 'srv-0-id': ids[0], 'srv-1-id': ids[1]})
        respuesta = self.client.post(url, {**base, 'a_firma': '1', 'firma_ejecutivo_data': firma_data_uri(),
                                           'srv-1-DELETE': 'on'})
        self.assertRedirects(respuesta, reverse('gestion:firma_visita', args=[visita.pk]))
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')
        self.assertTrue(visita.firma_ejecutivo)
        self.assertEqual(visita.servicios.count(), 1, "la segunda fila se quitó")

        # La pantalla del QR crea el token de firma: OTRO, distinto del de aprobación.
        qr = self.client.get(reverse('gestion:firma_visita', args=[visita.pk]))
        self.assertEqual(qr.status_code, 200)
        visita.refresh_from_db()
        self.assertIsNotNone(visita.token_firma)
        self.assertNotEqual(visita.token_firma, visita.token_aprobacion)
        url_firma = reverse('gestion:firmar_visita', args=[visita.token_firma])
        self.assertContains(qr, url_firma)
        self.assertContains(qr, 'Esperando la firma del cliente')
        self.assertEqual(self.client.get(reverse('gestion:estado_firma_visita', args=[visita.pk])).json(),
                         {'firmada': False})

        # El cliente, sin usuario, ve el resumen de lo levantado y firma.
        publico = self.publico()
        pagina = publico.get(url_firma)
        self.assertEqual(pagina.status_code, 200)
        self.assertContains(pagina, 'Lácteos del Valle')
        self.assertContains(pagina, 'Succión de trampa de grasa.')
        self.assertContains(pagina, 'Área 1')
        sin_firma = publico.post(url_firma, {'nombre': 'Pedro Pinto'})
        self.assertContains(sin_firma, 'Falta la firma')
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')

        respuesta = self.firmar(visita)
        self.assertContains(respuesta, 'Gracias por su tiempo')
        self.assertEqual(visita.estado, 'REALIZADA')
        self.assertIsNotNone(visita.realizada_en)
        self.assertIsNotNone(visita.firmada_en)
        self.assertEqual(visita.fecha_cierre, self.hoy)
        self.assertEqual(visita.representante_cliente, 'Pedro Pinto')
        self.assertEqual(visita.cargo_representante, 'Jefe de planta')
        self.assertTrue(visita.firma_cliente)
        self.assertTrue(visita.val_constancia)
        self.assertFalse(visita.abierta)
        # La oficina se entera, y el enlace de firma queda gastado.
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('firmó la visita', mail.outbox[0].subject)
        self.assertIn(self.asesor.email, mail.outbox[0].to)
        self.assertContains(publico.get(url_firma), 'ya fue firmada')
        self.assertEqual(self.client.get(reverse('gestion:estado_firma_visita', args=[visita.pk])).json(),
                         {'firmada': True})

        detalle = self.client.get(reverse('gestion:detalle_visita', args=[visita.pk]))
        self.assertContains(detalle, 'Realizada')
        self.assertContains(detalle, 'Otro: Grúa')
        self.assertContains(detalle, 'Corregir lo levantado')
        self.assertContains(detalle, 'Firmada en línea')
        pdf = self.client.get(reverse('gestion:visita_pdf', args=[visita.pk]))
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b'%PDF'))

    def test_una_firma_que_no_es_png_no_se_guarda(self):
        visita = self.aprobar(self.programar())
        respuesta = self.firmar(visita, firma='data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=')
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Falta la firma')
        self.assertFalse(visita.firma_cliente)
        self.assertEqual(visita.estado, 'CONFIRMADA')

    def test_el_estado_se_cambia_desde_el_detalle_menos_a_realizada(self):
        visita = self.programar()
        token = visita.token_aprobacion
        mail.outbox.clear()
        url = reverse('gestion:estado_visita', args=[visita.pk])
        # La oficina puede darla por aprobada a mano (el cliente aceptó por teléfono).
        self.client.post(url, {'estado': 'CONFIRMADA'})
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')
        self.assertIn('oficina', visita.aprobada_por)
        self.assertEqual(visita.cliente_acepta, 'SI')
        self.client.post(url, {'estado': 'REALIZADA'})
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA', "«Realizada» la pone la firma del cliente")
        # Reprogramar borra la aprobación, renueva el enlace y reenvía la solicitud.
        self.client.post(url, {'estado': 'REPROGRAMADA'})
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'REPROGRAMADA')
        self.assertIsNone(visita.aprobada_en)
        self.assertEqual(visita.aprobada_por, '')
        self.assertNotEqual(visita.token_aprobacion, token)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(str(visita.token_aprobacion), mail.outbox[0].body)
        self.assertEqual(self.publico().get(reverse('gestion:aprobar_visita', args=[token])).status_code, 404)
        self.client.post(url, {'estado': 'CANCELADA'})
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CANCELADA')
        self.assertNotContains(self.client.get(reverse('gestion:lista_visitas')), 'En campo')
        self.assertContains(self.publico().get(reverse('gestion:aprobar_visita', args=[visita.token_aprobacion])),
                            'fue cancelada')

    def test_al_solicitar_la_visita_el_cliente_recibe_el_correo_con_su_enlace(self):
        visita = self.programar()
        self.assertEqual(visita.estado, 'PROGRAMADA')
        self.assertIsNotNone(visita.solicitud_enviada_en)
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, ['pedro@lacteos.co'])
        self.assertIn('Solicitud de visita técnica VT-0001', correo.subject)
        url = reverse('gestion:aprobar_visita', args=[visita.token_aprobacion])
        self.assertIn(url, correo.body)
        self.assertIn('Hora de ingreso: 9:30', correo.body)
        html = correo.alternatives[0][0]
        self.assertIn(url, html)
        self.assertIn('Ver y aprobar la visita', html)
        # El detalle muestra la aprobación pendiente, el enlace, y deja reenviar.
        detalle = self.client.get(reverse('gestion:detalle_visita', args=[visita.pk]))
        self.assertContains(detalle, 'Pendiente de aprobación')
        self.assertContains(detalle, 'Reenviar la solicitud')
        self.assertContains(detalle, url)
        self.client.post(reverse('gestion:reenviar_solicitud_visita', args=[visita.pk]))
        self.assertEqual(len(mail.outbox), 2)
        # Sin correo del cliente no se manda nada y se avisa.
        mail.outbox.clear()
        otra = self.programar(email='', empresa='Sin Correo S.A.')
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(otra.solicitud_enviada_en)
        self.assertContains(self.client.get(reverse('gestion:detalle_visita', args=[otra.pk])), 'no tiene correo')

    def test_la_hora_de_ingreso_es_obligatoria(self):
        respuesta = self.client.post(reverse('gestion:crear_visita'), self.datos_programacion(hora_inicio=''))
        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.context['form'].errors['hora_inicio'])
        self.assertEqual(self.VisitaTecnica.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_el_cliente_aprueba_desde_su_enlace_y_el_enlace_se_gasta(self):
        visita = self.programar()
        mail.outbox.clear()
        publico = self.publico()
        url = reverse('gestion:aprobar_visita', args=[visita.token_aprobacion])
        pagina = publico.get(url)
        self.assertEqual(pagina.status_code, 200)
        for texto in ('Lácteos del Valle', '9:30', 'Km 3 vía Cali', 'Ana Ruiz', 'Llevar casco.', 'Aprobar la visita'):
            self.assertContains(pagina, texto)
        # Sin nombre no se aprueba.
        respuesta = publico.post(url, {'accion': 'aprobar', 'nombre': ''})
        self.assertContains(respuesta, 'Escribe tu nombre')
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'PROGRAMADA')
        respuesta = publico.post(url, {'accion': 'aprobar', 'nombre': 'Luisa Mora', 'cargo': 'Gerente'})
        self.assertContains(respuesta, 'quedó aprobada')
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')
        self.assertTrue(visita.aprobada)
        self.assertEqual(visita.aprobada_por, 'Luisa Mora')
        self.assertEqual(visita.cargo_aprobo, 'Gerente')
        self.assertIsNotNone(visita.aprobada_en)
        self.assertEqual(visita.cliente_acepta, 'SI')
        self.assertEqual(visita.medio_confirmacion, 'CORREO')
        # La oficina se entera.
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('aprobó la visita VT-0001', mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, [self.asesor.email])
        # El enlace ya no sirve para nada más, y un token inventado no abre nada.
        self.assertContains(publico.get(url), 'ya fue aprobada')
        publico.post(url, {'accion': 'cambio', 'comentario': 'tarde'})
        visita.refresh_from_db()
        self.assertEqual(visita.comentario_cliente, '')
        self.assertEqual(publico.get(reverse('gestion:aprobar_visita', args=[uuid.uuid4()])).status_code, 404)
        # Ahora sí: la lista ofrece «En campo» y el detalle muestra quién aprobó.
        self.assertContains(self.client.get(reverse('gestion:lista_visitas')), 'En campo')
        detalle = self.client.get(reverse('gestion:detalle_visita', args=[visita.pk]))
        self.assertContains(detalle, 'Luisa Mora')
        self.assertContains(detalle, 'Firma del cliente')

    def test_el_cliente_pide_otra_fecha_y_la_oficina_se_entera(self):
        visita = self.programar()
        mail.outbox.clear()
        publico = self.publico()
        url = reverse('gestion:aprobar_visita', args=[visita.token_aprobacion])
        respuesta = publico.post(url, {'accion': 'cambio', 'nombre': 'Pedro Pinto', 'comentario': ''})
        self.assertContains(respuesta, 'qué fecha u hora te sirve')
        respuesta = publico.post(url, {'accion': 'cambio', 'nombre': 'Pedro Pinto',
                                       'comentario': 'Mejor el viernes en la tarde.'})
        self.assertContains(respuesta, 'Recibimos su comentario')
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'PROGRAMADA', "sigue pendiente: la oficina reprograma")
        self.assertEqual(visita.comentario_cliente, 'Mejor el viernes en la tarde.')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('pide otra fecha', mail.outbox[0].subject)
        self.assertIn('Mejor el viernes en la tarde.', mail.outbox[0].body)
        self.assertContains(self.client.get(reverse('gestion:detalle_visita', args=[visita.pk])),
                            'Mejor el viernes en la tarde.')
        # El enlace sigue vivo: puede aprobar después.
        self.assertContains(publico.get(url), 'Aprobar la visita')

    def test_cambiar_la_fecha_o_la_hora_pide_la_aprobacion_de_nuevo(self):
        visita = self.aprobar(self.programar())
        token = visita.token_aprobacion
        url = reverse('gestion:editar_visita', args=[visita.pk])
        # Corregir otra cosa no toca la aprobación ni manda correos.
        self.client.post(url, self.datos_programacion(sede_planta='Planta 2'))
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'CONFIRMADA')
        self.assertEqual(visita.token_aprobacion, token)
        self.assertEqual(len(mail.outbox), 0)
        # Cambiar la hora de ingreso sí: reprogramada, enlace nuevo, correo nuevo.
        self.client.post(url, self.datos_programacion(hora_inicio='14:00'))
        visita.refresh_from_db()
        self.assertEqual(visita.estado, 'REPROGRAMADA')
        self.assertTrue(visita.pendiente_aprobacion)
        self.assertIsNone(visita.aprobada_en)
        self.assertEqual(visita.aprobada_por, '')
        self.assertNotEqual(visita.token_aprobacion, token)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Nueva fecha', mail.outbox[0].alternatives[0][0])
        self.assertIn('2:00', mail.outbox[0].body)
        # Mientras tanto no se trabaja en campo, y el enlace viejo murió.
        self.assertRedirects(self.client.get(reverse('gestion:campo_visita', args=[visita.pk])),
                             reverse('gestion:detalle_visita', args=[visita.pk]))
        self.assertEqual(self.publico().get(reverse('gestion:aprobar_visita', args=[token])).status_code, 404)
        self.aprobar(visita)
        self.assertEqual(self.client.get(reverse('gestion:campo_visita', args=[visita.pk])).status_code, 200)

    def test_el_enlace_de_firma_se_manda_al_correo_y_es_distinto_del_de_aprobacion(self):
        visita = self.aprobar(self.programar())
        url_qr = reverse('gestion:firma_visita', args=[visita.pk])
        self.client.get(url_qr)
        visita.refresh_from_db()
        self.assertNotEqual(visita.token_firma, visita.token_aprobacion)
        # El token de aprobación NO firma, y el de firma NO aprueba.
        self.assertEqual(self.publico().get(reverse('gestion:firmar_visita', args=[visita.token_aprobacion])).status_code, 404)
        self.assertEqual(self.publico().get(reverse('gestion:aprobar_visita', args=[visita.token_firma])).status_code, 404)
        respuesta = self.client.post(url_qr)
        self.assertRedirects(respuesta, url_qr)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['pedro@lacteos.co'])
        self.assertIn(reverse('gestion:firmar_visita', args=[visita.token_firma]), mail.outbox[0].body)
        self.assertIn('Firma de la visita técnica', mail.outbox[0].subject)
        # Las páginas públicas no exigen sesión; la del QR sí.
        anonimo = self.publico()
        self.assertEqual(anonimo.get(url_qr).status_code, 302)
        self.assertEqual(anonimo.get(reverse('gestion:firmar_visita', args=[visita.token_firma])).status_code, 200)

    def test_sin_aprobacion_no_hay_firma_ni_campo(self):
        visita = self.programar()
        self.assertRedirects(self.client.get(reverse('gestion:firma_visita', args=[visita.pk])),
                             reverse('gestion:detalle_visita', args=[visita.pk]))
        self.assertNotContains(self.client.get(reverse('gestion:lista_visitas')), 'En campo')
        self.assertContains(self.client.get(reverse('gestion:detalle_visita', args=[visita.pk])),
                            'cuando el cliente apruebe')

    def test_las_fotos_se_quitan_desde_la_hoja_de_campo(self):
        visita = self.aprobar(self.programar())
        url = reverse('gestion:campo_visita', args=[visita.pk])
        datos = self.datos_campo(seguir='1')
        datos['fotos'] = [imagen('a.png'), imagen('b.png')]
        self.client.post(url, datos)
        foto = visita.fotos.first()
        self.assertEqual(visita.fotos.count(), 2)
        respuesta = self.client.post(reverse('gestion:eliminar_foto_visita', args=[visita.pk, foto.pk]),
                                     {'volver': url})
        self.assertRedirects(respuesta, url)
        self.assertEqual(visita.fotos.count(), 1)


class FotosServiciosTests(BaseCRM):
    """
    «Fotos de servicios» (oct-2026, pedido de Santiago): el registro
    fotográfico de todas las órdenes en una sola pantalla, por día y orden,
    como «Fotos de ayudantes». Solo gestión y asesores.
    """

    def setUp(self):
        from .models import FotoRegistro, PuntoRegistro
        datos = self.servicio_completo()
        self.__dict__.update(datos)
        self.punto = PuntoRegistro.objects.create(cliente=self.orden.cliente, nombre='Trampa de grasa cocina')
        self.foto = FotoRegistro.objects.create(orden=self.orden, punto=self.punto,
                                                archivo=imagen('trampa.png'), subido_por=self.conductor)
        self.general = FotoRegistro.objects.create(orden=self.orden, archivo=archivo('soporte.pdf'),
                                                   subido_por=self.asesor)
        self.galeria = reverse('gestion:fotos_servicios')
        self.entrar(self.asesor)

    def test_es_de_gestion_y_esta_en_el_menu(self):
        respuesta = self.client.get(self.galeria)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, f'href="{self.galeria}"')
        # Las dos pantallas de fotos van dentro de una sola entrada «Fotos»
        # que se despliega; en una de ellas, el grupo ya viene abierto.
        self.assertContains(respuesta, 'id="menuFotos"')
        self.assertContains(respuesta, 'nav-sub collapse show')
        self.assertContains(respuesta, f'href="{reverse("gestion:fotos_ayudantes")}"')
        afuera = self.client.get(reverse('gestion:lista_visitas'))
        self.assertContains(afuera, 'id="menuFotos"')
        self.assertNotContains(afuera, 'nav-sub collapse show')
        for persona in (self.conductor, self.persona('th', 'Talento Humano', 'Tere', 'Humana'),
                        self.persona('siso', 'SISO', 'Sara', 'Luna')):
            with self.subTest(persona=persona.username):
                self.entrar(persona)
                self.assertEqual(self.client.get(self.galeria).status_code, 403)

    def test_lista_por_dia_y_orden_con_cliente_placa_punto_y_quien_subio(self):
        respuesta = self.client.get(self.galeria)
        contenido = respuesta.content.decode()
        self.assertEqual(respuesta.context['n_fotos'], 2)
        self.assertEqual(respuesta.context['n_ordenes'], 1)
        dia = respuesta.context['dias'][0]
        self.assertEqual(dia['fecha'], self.programacion.fecha, "el día es el de la programación")
        self.assertIn(f'Orden #{self.orden.numero_orden}', contenido)
        self.assertIn(self.orden.cliente.nombre, contenido)
        self.assertIn(self.recorrido.vehiculo.placa, contenido)
        self.assertIn('Trampa de grasa cocina', contenido)
        self.assertIn(self.foto.archivo.url, contenido)
        self.assertIn(self.general.archivo.url, contenido)
        self.assertIn('bi-file-earmark', contenido, "lo que no es imagen sale como archivo")

    def test_los_filtros(self):
        def n(consulta):
            return self.client.get(self.galeria + consulta).context['n_fotos']

        self.assertEqual(n(f'?persona={self.conductor.pk}'), 1)
        self.assertEqual(n(f'?persona={self.asesor.pk}'), 1)
        self.assertEqual(n('?persona=basura'), 2)
        self.assertEqual(n('?punto=trampa'), 1)
        self.assertEqual(n(f'?orden={self.orden.numero_orden}'), 2)
        self.assertEqual(n(f'?orden=%23{self.orden.numero_orden}'), 2, "acepta el número con #")
        self.assertEqual(n('?orden=999999'), 0)
        self.assertEqual(n('?cliente=nadie'), 0)
        self.assertEqual(n(f'?cliente={self.orden.cliente.nombre[:5]}'), 2)
        manana = self.programacion.fecha + datetime.timedelta(days=1)
        self.assertEqual(n(f'?desde={manana.isoformat()}'), 0)
        self.assertEqual(n(f'?hasta={self.programacion.fecha.isoformat()}'), 2)

    def test_una_foto_vieja_sin_quien_la_subio_no_rompe_la_pantalla(self):
        """En producción explotaba: «Failed lookup for key [username] in None» (oct-2026)."""
        from .models import FotoRegistro
        vieja = FotoRegistro.objects.create(orden=self.orden, archivo=imagen('vieja.png'))
        respuesta = self.client.get(self.galeria)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context['n_fotos'], 3)
        self.assertContains(respuesta, vieja.archivo.url)
        self.assertContains(respuesta, 'Subió')

    def test_sin_fotos_lo_dice(self):
        from .models import FotoRegistro
        FotoRegistro.objects.all().delete()
        self.assertContains(self.client.get(self.galeria), 'No se subieron fotos de servicios')


# ============================================================
#  CARTERA DE CLIENTES POR ASESORA (oct-2026)
# ============================================================
class CarteraDeClientesTests(BaseCRM):
    """
    Cada cliente tiene su(s) asesora(s) comercial(es) (pestaña «Asesora
    comercial» de la ficha). La asesora solo ve y gestiona lo de SUS clientes;
    lo no asignado lo ven solo los administradores; los demás roles no cambian.
    """
    CARTERA_AUTOMATICA = False

    def setUp(self):
        datos = self.servicio_completo()          # cli + asesor (Ana) + orden + recorrido
        self.__dict__.update(datos)
        self.cli.asesoras.add(self.asesor)
        self.otra = self.persona('otra', 'Asesores', 'Luisa', 'Mora')
        self.admin = self.persona('admin', 'Administradores', 'Marta', 'Gil')
        self.auxiliar = self.persona('aux', 'Auxiliares Administrativas', 'Rosa', 'Paz')
        # Un cliente SIN asesora (solo administradores) con su propia orden...
        self.ajeno = self.cliente('Curtiembres Norte', identificacion='800111222-3')
        # (self.programacion es la del escenario: el ayudante se llama por la clase)
        prog = BaseCRM.programacion(cliente=self.ajeno, conductor=self.conductor,
                                 vehiculo=self.vehiculo('AJE123'), bascula='PESAN')
        self.orden_ajena = prog.convertir_en_orden(self.admin)
        self.recorrido_ajeno = self.orden_ajena.recorridos.first()
        # ...y uno de la OTRA asesora.
        self.de_otra = self.cliente('Lácteos del Valle', identificacion='901222333-4')
        self.de_otra.asesoras.add(self.otra)
        self.entrar(self.asesor)

    def test_la_asesora_solo_ve_sus_clientes(self):
        lista = self.client.get(reverse('gestion:lista_clientes'))
        self.assertContains(lista, self.cli.nombre)
        self.assertNotContains(lista, 'Curtiembres Norte')
        self.assertNotContains(lista, 'Lácteos del Valle')
        for nombre in ('ficha_cliente', 'actualizar_cliente', 'historico_cliente'):
            with self.subTest(pantalla=nombre):
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=[self.cli.pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=[self.ajeno.pk])).status_code, 404)
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=[self.de_otra.pk])).status_code, 404)
        # El administrador ve los tres, y a quién está asignado cada uno.
        self.entrar(self.admin)
        lista = self.client.get(reverse('gestion:lista_clientes'))
        for texto in (self.cli.nombre, 'Curtiembres Norte', 'Lácteos del Valle', 'Sin asignar', 'Luisa Mora'):
            self.assertContains(lista, texto)
        self.assertEqual(self.client.get(reverse('gestion:ficha_cliente', args=[self.ajeno.pk])).status_code, 200)

    def test_las_ordenes_las_actas_y_las_programaciones_siguen_la_cartera(self):
        ordenes = self.client.get(reverse('gestion:lista_ordenes'))
        self.assertIn(self.orden, ordenes.context['ordenes'])
        self.assertNotIn(self.orden_ajena, ordenes.context['ordenes'])
        for nombre, args, esperado in (
                ('detalle_orden', [self.orden_ajena.pk], 404),
                ('actualizar_orden', [self.orden_ajena.pk], 404),
                # Registrar pagos es de la facturación: solo administradores (oct-2026).
                ('registrar_pago', [self.orden_ajena.pk], 403),
                ('acta_pdf', [self.recorrido_ajeno.pk], 404),
                ('acta_formato', [self.recorrido_ajeno.pk], 404),
                ('editar_recorrido', [self.recorrido_ajeno.pk], 404),
                ('firmar_manifiesto_step', [self.recorrido_ajeno.pk, 'paso3'], 302),
                ('manifiesto_qr', [self.recorrido_ajeno.pk], 302),
                ('manifiesto_estado', [self.recorrido_ajeno.pk], 403),
                ('preoperacional', [self.recorrido_ajeno.pk], 302),
                ('encuesta_conductor_pdf', [self.recorrido_ajeno.pk], 403),
                ('detalle_orden', [self.orden.pk], 200),
                ('acta_formato', [self.recorrido.pk], 200),
                ('firmar_manifiesto_step', [self.recorrido.pk, 'paso3'], 200)):
            with self.subTest(pantalla=nombre):
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=args)).status_code, esperado)
        self.assertEqual(self.client.post(reverse('gestion:conciliar_orden', args=[self.orden_ajena.pk]),
                                          {'transporte_cantidad': '3'}).status_code, 404)
        self.assertNotContains(self.client.get(reverse('gestion:conciliaciones')), 'Curtiembres Norte')
        programaciones = self.client.get(reverse('gestion:lista_programaciones'))
        self.assertNotContains(programaciones, 'Curtiembres Norte')
        self.assertEqual(self.client.post(reverse('gestion:convertir_programacion',
                                                  args=[self.orden_ajena.programacion_origen.pk])).status_code, 404)
        # El administrador sí.
        self.entrar(self.admin)
        self.assertEqual(self.client.get(reverse('gestion:detalle_orden', args=[self.orden_ajena.pk])).status_code, 200)

    def test_los_formularios_solo_ofrecen_sus_clientes(self):
        form = self.client.get(reverse('gestion:crear_programacion')).context['form']
        self.assertEqual(list(form.fields['cliente'].queryset), [self.cli])
        contexto = self.client.get(reverse('gestion:crear_programacion')).context
        self.assertEqual(set(contexto['direcciones_clientes']), {str(self.cli.pk)})
        form = self.client.get(reverse('gestion:orden_historica')).context['form']
        self.assertEqual(list(form.fields['cliente'].queryset), [self.cli])
        pantalla = self.client.get(reverse('gestion:crear_visita'))
        self.assertEqual(list(pantalla.context['form'].fields['cliente'].queryset), [self.cli])
        self.assertNotContains(pantalla, 'Curtiembres Norte')
        correo = self.client.get(reverse('gestion:crear_envio_correo'))
        self.assertEqual([c.pk for c in correo.context['clientes']], [self.cli.pk])
        # Un cliente ajeno colado en el POST no pasa la validación.
        self.assertEqual(self.client.post(reverse('gestion:crear_punto_registro'),
                                          {'cliente': self.ajeno.pk, 'nombre': 'Trampa'}).status_code, 400)
        # El administrador ve todos los clientes en los mismos desplegables.
        self.entrar(self.admin)
        form = self.client.get(reverse('gestion:crear_programacion')).context['form']
        self.assertEqual(form.fields['cliente'].queryset.count(), 3)

    def datos_cliente(self, **cambios):
        datos = {'nombre': 'Nuevo Cliente S.A.S.', 'identificacion': '900999888-7',
                 'sede-TOTAL_FORMS': '0', 'sede-INITIAL_FORMS': '0', 'sede-MIN_NUM_FORMS': '0', 'sede-MAX_NUM_FORMS': '1000',
                 'tercero-TOTAL_FORMS': '0', 'tercero-INITIAL_FORMS': '0', 'tercero-MIN_NUM_FORMS': '0', 'tercero-MAX_NUM_FORMS': '1000',
                 'doccorreo-TOTAL_FORMS': '0', 'doccorreo-INITIAL_FORMS': '0', 'doccorreo-MIN_NUM_FORMS': '0', 'doccorreo-MAX_NUM_FORMS': '1000'}
        datos.update(cambios)
        return datos

    def test_el_cliente_que_crea_la_asesora_queda_en_su_cartera_y_solo_el_administrador_asigna(self):
        pantalla = self.client.get(reverse('gestion:crear_cliente'))
        self.assertNotContains(pantalla, 'name="asesoras"', msg_prefix="la asesora no asigna")
        self.assertContains(pantalla, 'quedará en <strong>tu cartera</strong>')
        # Aunque mande el campo, se ignora: queda ella.
        respuesta = self.client.post(reverse('gestion:crear_cliente'), self.datos_cliente(asesoras=[self.otra.pk]))
        self.assertEqual(respuesta.status_code, 302)
        nuevo = Cliente.objects.get(nombre='Nuevo Cliente S.A.S.')
        self.assertEqual(list(nuevo.asesoras.all()), [self.asesor])
        self.assertContains(self.client.get(reverse('gestion:lista_clientes')), 'Nuevo Cliente S.A.S.')
        # Editarlo tampoco toca la asignación.
        self.client.post(reverse('gestion:actualizar_cliente', args=[nuevo.pk]),
                         self.datos_cliente(ciudad='Cali', asesoras=[self.otra.pk]))
        nuevo.refresh_from_db()
        self.assertEqual(nuevo.ciudad, 'Cali')
        self.assertEqual(list(nuevo.asesoras.all()), [self.asesor])

        # El administrador sí ve la pestaña con las asesoras y reasigna.
        self.entrar(self.admin)
        pantalla = self.client.get(reverse('gestion:actualizar_cliente', args=[nuevo.pk]))
        self.assertContains(pantalla, 'name="asesoras"')
        self.assertContains(pantalla, 'Luisa Mora')
        self.assertContains(pantalla, 'Asesora comercial')
        self.client.post(reverse('gestion:actualizar_cliente', args=[nuevo.pk]),
                         self.datos_cliente(ciudad='Cali', asesoras=[self.otra.pk]))
        nuevo.refresh_from_db()
        self.assertEqual(list(nuevo.asesoras.all()), [self.otra])
        # Sin ninguna asesora, el administrador recibe el aviso.
        respuesta = self.client.post(reverse('gestion:actualizar_cliente', args=[nuevo.pk]),
                                     self.datos_cliente(ciudad='Cali'), follow=True)
        self.assertContains(respuesta, 'no tiene asesora comercial asignada')
        self.assertEqual(nuevo.asesoras.count(), 0)
        # Y Ana, que lo creó, ya no lo ve.
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(reverse('gestion:ficha_cliente', args=[nuevo.pk])).status_code, 404)

    def test_visitas_correos_fotos_calendario_basculas_y_certificados(self):
        from .models import CertificadoDisposicion, EnvioCorreo, FotoRegistro, VisitaTecnica
        hoy = timezone.localdate()
        base = dict(fecha_programada=hoy, hora_inicio=datetime.time(9, 0), creada_por=self.admin)
        mia = VisitaTecnica.objects.create(cliente=self.cli, empresa=self.cli.nombre, ejecutivo=self.otra, **base)
        ajena = VisitaTecnica.objects.create(cliente=self.ajeno, empresa='Curtiembres Norte', ejecutivo=self.asesor, **base)
        prospecto_mio = VisitaTecnica.objects.create(empresa='Prospecto Mío', ejecutivo=self.asesor, **base)
        prospecto_otra = VisitaTecnica.objects.create(empresa='Prospecto Ajeno', ejecutivo=self.otra, **base)
        lista = self.client.get(reverse('gestion:lista_visitas'))
        self.assertEqual({v.pk for v in lista.context['visitas']}, {mia.pk, prospecto_mio.pk},
                         "sus clientes y sus prospectos; la del cliente ajeno no, aunque ella sea la ejecutiva")
        self.assertEqual(self.client.get(reverse('gestion:detalle_visita', args=[ajena.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:detalle_visita', args=[prospecto_otra.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:detalle_visita', args=[mia.pk])).status_code, 200)

        EnvioCorreo.objects.create(cliente=self.cli, destinatarios='a@b.co', asunto='Mío', enviado_por=self.otra)
        EnvioCorreo.objects.create(cliente=self.ajeno, destinatarios='a@b.co', asunto='Ajeno', enviado_por=self.asesor)
        EnvioCorreo.objects.create(destinatarios='a@b.co', asunto='Sin cliente mío', enviado_por=self.asesor)
        EnvioCorreo.objects.create(destinatarios='a@b.co', asunto='Sin cliente de otra', enviado_por=self.otra)
        correos = self.client.get(reverse('gestion:centro_correos'))
        self.assertEqual(sorted(e.asunto for e in correos.context['envios']), ['Mío', 'Sin cliente mío'])
        self.assertEqual(correos.context['kpi']['total'], 2)

        FotoRegistro.objects.create(orden=self.orden, archivo=imagen('mia.png'), subido_por=self.conductor)
        FotoRegistro.objects.create(orden=self.orden_ajena, archivo=imagen('ajena.png'), subido_por=self.conductor)
        self.assertEqual(self.client.get(reverse('gestion:fotos_servicios')).context['n_fotos'], 1)

        eventos = self.client.get(reverse('gestion:feed_calendario')).json()
        self.assertEqual(len(eventos), 1, "solo el servicio de su cliente")

        # Básculas: la asesora solo ve la cola de sus clientes; la auxiliar, toda.
        self.assertNotContains(self.client.get(reverse('gestion:basculas')), 'Curtiembres Norte')
        self.assertEqual(self.client.post(reverse('gestion:subir_bascula', args=[self.orden_ajena.pk]),
                                          {'bascula_adjunto': imagen('t.png')}).status_code, 404)
        # Certificados: la carpeta del cliente ajeno no le existe; a la auxiliar sí.
        CertificadoDisposicion.objects.create(cliente=self.ajeno, fecha=hoy, archivo=archivo('c.pdf'))
        self.assertEqual(self.client.get(reverse('gestion:carpeta_disposicion', args=[self.ajeno.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse('gestion:disposiciones_finales')), 'Curtiembres Norte')
        self.entrar(self.auxiliar)
        self.assertContains(self.client.get(reverse('gestion:basculas')), 'Curtiembres Norte')
        self.assertEqual(self.client.get(reverse('gestion:carpeta_disposicion', args=[self.ajeno.pk])).status_code, 200)

    def test_el_conductor_y_los_demas_roles_no_cambian(self):
        # El conductor trabaja su servicio del cliente sin asesora igual que siempre.
        self.entrar(self.conductor)
        jornada = self.client.get(reverse('gestion:dashboard_conductor'))
        self.assertEqual({t['orden'].pk for t in jornada.context['tarjetas_hoy']}, {self.orden.pk, self.orden_ajena.pk})
        self.assertEqual(self.client.get(reverse('gestion:detalle_orden_conductor', args=[self.orden_ajena.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('gestion:firmar_manifiesto_step',
                                                 args=[self.recorrido_ajeno.pk, 'paso3'])).status_code, 200)
        # La otra asesora ve lo suyo y nada más.
        self.entrar(self.otra)
        lista = self.client.get(reverse('gestion:lista_clientes'))
        self.assertContains(lista, 'Lácteos del Valle')
        self.assertNotContains(lista, self.cli.nombre)
        self.assertEqual(self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk])).status_code, 404)


# ============================================================
#  ACCESOS POR PERSONA DEL ASESOR (nov-2026)
# ============================================================
    def test_los_modulos_de_administradores_abiertos_a_la_asesora_siguen_la_cartera(self):
        """
        Nov-2026 (pedido de Santiago): la cartera no es solo la lista de
        clientes. Si con «Gestionar accesos» se le abre a la asesora la
        facturación, el tablero, los reportes o las disposiciones, ahí también
        le sale SOLO lo de sus clientes.
        """
        from .accesos import TODAS
        from .models import AccesosAsesor, DisposicionOrden, Factura
        AccesosAsesor.objects.update_or_create(usuario=self.asesor, defaults={'claves': sorted(TODAS)})
        con_todos_los_vehiculos(self.asesor)
        mia = Factura.objects.create(cliente=self.cli)
        ajena = Factura.objects.create(cliente=self.ajeno)
        for recorrido in (self.recorrido, self.recorrido_ajeno):
            recorrido.estado = 'COMPLETADO'
            recorrido.save(update_fields=['estado'])
        for orden in (self.orden, self.orden_ajena):
            orden.estado_disposicion = 'PENDIENTE'
            orden.save(update_fields=['estado_disposicion'])
        DisposicionOrden.objects.create(orden=self.orden_ajena, fecha=timezone.localdate(),
                                        via='MANUAL', registrado_por=self.admin)

        # ---- Facturación: la lista, los contadores, el detalle, el PDF y el Excel.
        lista = self.client.get(reverse('gestion:lista_facturas'))
        self.assertEqual(lista.status_code, 200)
        self.assertIn(mia, lista.context['object_list'])
        self.assertNotIn(ajena, lista.context['object_list'])
        self.assertEqual(lista.context['n_total'], 1)
        for nombre in ('detalle_factura', 'editar_factura', 'factura_pdf', 'factura_excel'):
            with self.subTest(pantalla=nombre):
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=[mia.pk])).status_code, 200)
                self.assertEqual(self.client.get(reverse(f'gestion:{nombre}', args=[ajena.pk])).status_code, 404)
        # Por preliquidar: solo sus órdenes; y el formulario solo ofrece sus clientes.
        pendientes = self.client.get(reverse('gestion:ordenes_por_preliquidar'))
        self.assertContains(pendientes, f'#{self.orden.numero_orden}')
        self.assertNotContains(pendientes, 'Curtiembres Norte')
        nueva = self.client.get(reverse('gestion:crear_factura'))
        self.assertEqual([c.pk for c in nueva.context['clientes']], [self.cli.pk])
        # Un cliente ajeno colado por la URL no se toma: queda sin cliente elegido.
        colado = self.client.get(reverse('gestion:crear_factura'), {'cliente': self.ajeno.pk})
        self.assertIsNone(colado.context['cliente'])

        # ---- Tablero: las cifras de clientes son solo las suyas.
        tablero = self.client.get(reverse('gestion:dashboard'))
        self.assertEqual(tablero.status_code, 200)
        self.assertEqual(tablero.context['ordenes_total'], 1)
        self.assertEqual(tablero.context['servicios_completados_total'], 1)
        self.assertEqual(tablero.context['ordenes_sin_disponer'], 1)
        self.assertNotContains(tablero, 'Curtiembres Norte')

        # ---- Gerencia (nov-2026, reemplazó a Reportes): solo administradores,
        # ni con todas las casillas se le abre a una asesora.
        self.assertEqual(self.client.get(reverse('gestion:gerencia')).status_code, 403)

        # ---- Disposiciones: el panel, el historial y sus contadores.
        panel = self.client.get(reverse('gestion:trazabilidad_disposiciones'))
        self.assertEqual(panel.status_code, 200)
        self.assertEqual([f['orden'] for f in panel.context['filas']], [self.orden])
        historial = self.client.get(reverse('gestion:historial_disposiciones'))
        self.assertEqual(historial.status_code, 200)
        self.assertEqual(historial.context['filas'], [])
        self.assertEqual(historial.context['n_vigentes'], 0)
        self.assertEqual(historial.context['n_pendientes'], 1)
        self.assertEqual(self.client.get(reverse('gestion:disposiciones_agendadas')).status_code, 200)

        # ---- El vehículo del cliente ajeno: sin historial para ella.
        ajeno_vehiculo = self.recorrido_ajeno.vehiculo
        ficha = self.client.get(reverse('gestion:detalle_vehiculo', args=[ajeno_vehiculo.pk]))
        self.assertEqual(ficha.status_code, 200)
        self.assertEqual(ficha.context['total_servicios_realizados'], 0)

        # ---- El administrador sigue viendo todo.
        self.entrar(self.admin)
        self.assertEqual(self.client.get(reverse('gestion:lista_facturas')).context['n_total'], 2)
        self.assertEqual(self.client.get(reverse('gestion:detalle_factura', args=[ajena.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('gestion:dashboard')).context['ordenes_total'], 2)
        self.assertEqual(len(self.client.get(reverse('gestion:trazabilidad_disposiciones')).context['filas']), 2)
        self.assertEqual(self.client.get(reverse('gestion:historial_disposiciones')).context['n_vigentes'], 1)
        self.assertEqual(self.client.get(reverse('gestion:detalle_vehiculo', args=[ajeno_vehiculo.pk]))
                         .context['total_servicios_realizados'], 1)


class CotizacionesTests(BaseCRM):
    """
    Cotizaciones (nov-2026, pedido de Santiago): consecutivo automático que
    pone el sistema, archivo obligatorio, y a quién se cotiza de dos formas:
    un cliente activo o un nombre escrito a mano que NO crea cliente. La
    asesora ve las de su cartera y las que registró sin cliente; eliminar es
    de administradores salvo casilla.
    """
    CARTERA_AUTOMATICA = False

    def setUp(self):
        self.__dict__.update(self.servicio_completo())
        self.cli.asesoras.add(self.asesor)
        self.otra = self.persona('otra', 'Asesores', 'Luisa', 'Mora')
        self.admin = self.persona('admin', 'Administradores', 'Marta', 'Gil')
        self.ajeno = self.cliente('Curtiembres Norte', identificacion='800111222-3')
        self.ajeno.asesoras.add(self.otra)
        self.entrar(self.asesor)

    @staticmethod
    def pdf(nombre='cotizacion.pdf'):
        return SimpleUploadedFile(nombre, b'%PDF-1.4 cotizacion de prueba', content_type='application/pdf')

    def datos(self, **cambios):
        datos = {'fecha': timezone.localdate().isoformat(), 'asunto': 'Succión de lodos',
                 'tipo': 'cliente', 'cliente': self.cli.pk, 'nombre_manual': ''}
        datos.update(cambios)
        return datos

    def registrar(self, **cambios):
        datos = self.datos(**cambios)
        if 'archivo' not in datos:
            datos['archivo'] = self.pdf()
        return self.client.post(reverse('gestion:crear_cotizacion'), datos)

    def test_el_consecutivo_lo_pone_el_sistema_y_no_se_repite(self):
        from .models import Cotizacion
        self.assertRedirects(self.registrar(), reverse('gestion:lista_cotizaciones'))
        self.assertRedirects(self.registrar(asunto='Transporte de residuos'), reverse('gestion:lista_cotizaciones'))
        primera, segunda = Cotizacion.objects.order_by('numero')
        self.assertEqual((primera.numero, segunda.numero), (1, 2))
        self.assertEqual(primera.codigo, 'COT-0001')
        self.assertEqual(primera.registrada_por, self.asesor)
        self.assertEqual(primera.cliente, self.cli)
        self.assertTrue(primera.archivo.name.startswith('cotizaciones/'))
        # Si se borra la última, el número no se reutiliza en la práctica
        # (máximo + 1): al borrar la segunda y crear otra, sale la 2 de nuevo
        # solo porque ya no existe; nunca choca con una viva.
        segunda.delete()
        self.registrar(asunto='Otra')
        self.assertEqual(Cotizacion.objects.order_by('-numero').first().numero, 2)
        lista = self.client.get(reverse('gestion:lista_cotizaciones'))
        self.assertContains(lista, 'COT-0001')
        self.assertContains(lista, 'COT-0002')
        self.assertContains(lista, self.cli.nombre)

    def test_sin_cliente_se_escribe_el_nombre_y_no_se_crea_cliente(self):
        from .models import Cotizacion
        clientes_antes = Cliente.objects.count()
        respuesta = self.registrar(tipo='otro', cliente='', nombre_manual='Ferretería La 30')
        self.assertRedirects(respuesta, reverse('gestion:lista_cotizaciones'))
        cotizacion = Cotizacion.objects.get()
        self.assertIsNone(cotizacion.cliente)
        self.assertEqual(cotizacion.nombre_manual, 'Ferretería La 30')
        self.assertEqual(cotizacion.destinatario, 'Ferretería La 30')
        self.assertEqual(Cliente.objects.count(), clientes_antes)
        lista = self.client.get(reverse('gestion:lista_cotizaciones'))
        self.assertContains(lista, 'Ferretería La 30')
        self.assertContains(lista, 'No es cliente')
        # Con «No es cliente» marcado, un cliente colado en el POST se ignora.
        self.registrar(tipo='otro', cliente=self.cli.pk, nombre_manual='Panadería Sol')
        self.assertIsNone(Cotizacion.objects.get(nombre_manual='Panadería Sol').cliente)
        # Y con «Cliente activo», el nombre a mano se descarta.
        self.registrar(tipo='cliente', cliente=self.cli.pk, nombre_manual='Sobra')
        self.assertEqual(Cotizacion.objects.get(cliente=self.cli).nombre_manual, '')

    def test_el_formulario_exige_lo_que_corresponde(self):
        from .models import Cotizacion
        # Cliente activo sin cliente elegido.
        respuesta = self.registrar(tipo='cliente', cliente='')
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Elige el cliente')
        # No es cliente sin nombre.
        respuesta = self.registrar(tipo='otro', cliente='', nombre_manual='  ')
        self.assertContains(respuesta, 'Escribe a quién se le cotiza')
        # Sin archivo al registrar.
        respuesta = self.client.post(reverse('gestion:crear_cotizacion'), self.datos())
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Archivo de la cotización')
        self.assertEqual(Cotizacion.objects.count(), 0)
        # El desplegable solo ofrece los clientes de su cartera.
        form = self.client.get(reverse('gestion:crear_cotizacion')).context['form']
        self.assertEqual(list(form.fields['cliente'].queryset), [self.cli])
        # Al editar, el archivo es opcional y se conserva.
        self.registrar()
        cotizacion = Cotizacion.objects.get()
        archivo = cotizacion.archivo.name
        respuesta = self.client.post(reverse('gestion:editar_cotizacion', args=[cotizacion.pk]),
                                     self.datos(asunto='Asunto corregido'))
        self.assertRedirects(respuesta, reverse('gestion:lista_cotizaciones'))
        cotizacion.refresh_from_db()
        self.assertEqual((cotizacion.asunto, cotizacion.archivo.name, cotizacion.numero),
                         ('Asunto corregido', archivo, 1))

    def test_la_asesora_ve_su_cartera_y_lo_suyo_sin_cliente(self):
        from .models import Cotizacion
        mia = Cotizacion.objects.create(cliente=self.cli, asunto='Mía', archivo=self.pdf(), registrada_por=self.asesor)
        manual_mia = Cotizacion.objects.create(nombre_manual='Taller Pérez', asunto='Manual mía',
                                               archivo=self.pdf(), registrada_por=self.asesor)
        ajena = Cotizacion.objects.create(cliente=self.ajeno, asunto='Ajena', archivo=self.pdf(), registrada_por=self.otra)
        manual_ajena = Cotizacion.objects.create(nombre_manual='Lavadero Sur', asunto='Manual ajena',
                                                 archivo=self.pdf(), registrada_por=self.otra)
        lista = self.client.get(reverse('gestion:lista_cotizaciones'))
        self.assertEqual(set(lista.context['cotizaciones']), {mia, manual_mia})
        self.assertNotContains(lista, 'Curtiembres Norte')
        self.assertNotContains(lista, 'Lavadero Sur')
        for cotizacion in (ajena, manual_ajena):
            self.assertEqual(self.client.get(reverse('gestion:editar_cotizacion', args=[cotizacion.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:editar_cotizacion', args=[mia.pk])).status_code, 200)
        # Buscar por consecutivo.
        self.assertEqual(list(self.client.get(reverse('gestion:lista_cotizaciones'), {'q': mia.codigo})
                              .context['cotizaciones']), [mia])
        # El administrador ve las cuatro.
        self.entrar(self.admin)
        self.assertEqual(len(self.client.get(reverse('gestion:lista_cotizaciones')).context['cotizaciones']), 4)

    def test_accesos_menu_y_eliminar(self):
        from .accesos import BASE
        from .models import AccesosAsesor, Cotizacion
        cotizacion = Cotizacion.objects.create(cliente=self.cli, asunto='Mía', archivo=self.pdf(), registrada_por=self.asesor)
        # Con lo de siempre: ve, registra, pero no elimina.
        menu = self.client.get(reverse('gestion:lista_ordenes'))
        self.assertContains(menu, 'Cotizaciones')
        self.assertEqual(self.client.get(reverse('gestion:lista_cotizaciones')).status_code, 200)
        self.assertEqual(self.client.post(reverse('gestion:eliminar_cotizacion', args=[cotizacion.pk])).status_code, 403)
        self.assertNotContains(self.client.get(reverse('gestion:lista_cotizaciones')), 'eliminar_cotizacion')
        # Sin la casilla «ver»: ni pantalla ni menú.
        AccesosAsesor.objects.create(usuario=self.asesor,
                                     claves=sorted(BASE - {'cotizaciones.ver', 'cotizaciones.editar'}))
        self.assertEqual(self.client.get(reverse('gestion:lista_cotizaciones')).status_code, 403)
        self.assertEqual(self.client.get(reverse('gestion:crear_cotizacion')).status_code, 403)
        self.assertNotContains(self.client.get(reverse('gestion:lista_ordenes')), 'Cotizaciones')
        # Con la casilla «eliminar» abierta, sí borra (y el archivo se va con ella).
        AccesosAsesor.objects.filter(usuario=self.asesor).update(claves=sorted(BASE | {'cotizaciones.eliminar'}))
        self.assertRedirects(self.client.post(reverse('gestion:eliminar_cotizacion', args=[cotizacion.pk])),
                             reverse('gestion:lista_cotizaciones'))
        self.assertFalse(Cotizacion.objects.exists())
        # El administrador elimina siempre; la casilla sale en «Gestionar accesos».
        self.entrar(self.admin)
        self.assertContains(self.client.get(reverse('gestion:accesos_persona', args=[self.asesor.pk])), 'Cotizaciones')
        # El conductor no entra.
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(reverse('gestion:lista_cotizaciones')).status_code, 403)


class ProcesoFacturacionTests(BaseCRM):
    """
    El proceso de facturación SIMPLE (15-nov-2026, Santiago): la COMERCIAL
    arma la preliquidación y se la envía al CLIENTE por un enlace único; el
    cliente la aprueba o la devuelve con observaciones; aprobada, la
    comercial escribe las instrucciones y la deja «Lista para facturar»; la
    ADMINISTRADORA factura en su software contable y sube la FEV y el XML.
    """

    def setUp(self):
        self.__dict__.update(self.servicio_completo())   # cli, asesor (Ana: la comercial), orden
        self.admin = self.persona('nancy', 'Administradores', 'Nancy', 'Sandoval', correo='nancy@solmed.co')
        self.jefe = self.persona('jefe', superusuario=True, correo='jefe@solmed.co')
        self.entrar(self.asesor)

    def datos(self, **extra):
        datos = {'cliente': self.cli.pk, 'ordenes': [self.orden.pk], f'precio_{self.orden.pk}': '500.000',
                 'descripcion': 'Transporte de residuos', 'correo_facturacion': 'facturacion@cliente.co',
                 'copiar_a_comercial': '1', 'correos_copia': 'compras@cliente.co'}
        datos.update(extra)
        return datos

    def enviada(self, **extra):
        """Una preliquidación ya enviada al cliente; devuelve (factura, revisión)."""
        from .models import RevisionCliente
        mail.outbox.clear()
        self.client.post(reverse('gestion:crear_factura'), self.datos(submit_enviar_cliente='1', **extra))
        factura = Factura.objects.get(principal__isnull=True)
        return factura, RevisionCliente.objects.get(factura=factura, vigente=True)

    def test_guardar_y_enviar_al_cliente_crea_el_enlace_y_manda_el_correo(self):
        factura, revision = self.enviada(copiar_excel='1', copiar_actas='1')
        self.assertEqual(factura.estado, 'ESPERANDO_CLIENTE')
        self.assertEqual(factura.creada_por, self.asesor)
        self.assertEqual(revision.enviada_a, 'facturacion@cliente.co')
        self.assertEqual(revision.enviada_por, self.asesor)
        self.assertEqual(revision.documentos, ['actas', 'excel'])
        enlace = reverse('gestion:revision_cliente', args=[revision.token])
        correo = mail.outbox[0]
        self.assertEqual(correo.to, ['facturacion@cliente.co'])
        self.assertEqual(sorted(correo.cc), [self.asesor.email, 'compras@cliente.co'])
        self.assertIn(f'Preliquidación {factura.codigo} para su aprobación', correo.subject)
        self.assertIn(enlace, correo.body)
        self.assertIn(enlace, correo.alternatives[0][0])
        self.assertEqual([a[0] for a in correo.attachments], [f'Preliquidacion_{factura.codigo}.pdf'])
        self.assertEqual([e.titulo for e in factura.eventos.all()],
                         ['Preliquidación registrada', 'Enviada al cliente para su aprobación'])
        registro = EnvioCorreo.objects.get()
        self.assertIn('copia: ', registro.destinatarios)
        # En el expediente: el enlace, a quién fue y el botón de anular.
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, 'Esperando al cliente')
        self.assertContains(detalle, enlace)
        self.assertContains(detalle, 'name="submit_volver"')
        self.assertNotContains(detalle, 'name="submit_realizada"')

    def test_el_enlace_del_cliente_se_puede_copiar_desde_el_expediente(self):
        """Nov-2026: el enlace queda a mano para copiarlo, también después de que el cliente responde."""
        factura, revision = self.enviada()
        url = reverse('gestion:detalle_factura', args=[factura.pk])
        enlace = reverse('gestion:revision_cliente', args=[revision.token])
        detalle = self.client.get(url)
        self.assertContains(detalle, 'Copiar enlace')
        self.assertContains(detalle, f'data-copiar="http://testserver{enlace}"')
        self.assertContains(detalle, f'data-copiar="{enlace}"', msg_prefix="y en el historial de envíos")
        self.client.logout()
        self.client.post(enlace, {'accion': 'aprobar', 'nombre': 'Luis'})
        self.entrar(self.asesor)
        self.assertContains(self.client.get(url), f'data-copiar="{enlace}"', msg_prefix="aprobada, sigue a mano")
        # Un enlace reemplazado ya no se ofrece.
        self.client.post(url, {'submit_volver': '1'})
        self.assertNotContains(self.client.get(url), f'data-copiar="{enlace}"')

    def test_el_cliente_ve_la_preliquidacion_y_sus_documentos_sin_usuario(self):
        from .aprobacion import documentos_para_el_cliente
        Manifiesto.objects.create(recorrido=self.recorrido, estado_firma='FIRMADO')
        self.orden.bascula_adjunto.save('t.pdf', SimpleUploadedFile('t.pdf', b'%PDF-1.4 t'), save=True)
        factura, revision = self.enviada(
            copiar_orden_compra='1', copiar_actas='1', copiar_basculas='1', copiar_excel='1', copiar_otros='1',
            archivo_orden_compra=SimpleUploadedFile('oc.pdf', b'%PDF-1.4 oc'),
            otros_archivos=[SimpleUploadedFile('remision.pdf', b'%PDF-1.4 rem')])
        self.client.logout()
        url = reverse('gestion:revision_cliente', args=[revision.token])
        pagina = self.client.get(url)
        self.assertEqual(pagina.status_code, 200)
        self.assertContains(pagina, factura.codigo)
        self.assertContains(pagina, self.cli.nombre)
        self.assertContains(pagina, '500.000')
        self.assertContains(pagina, 'Aprobar la preliquidación')
        self.assertContains(pagina, 'Pedir correcciones')
        for etiqueta in ('Orden de compra', 'Órdenes de servicio', 'Básculas', 'Preliquidación en Excel', 'Otros'):
            self.assertContains(pagina, etiqueta)
        self.assertNotContains(pagina, 'Transporte de residuos', msg_prefix="la descripción es interna")
        # Cada archivo se abre por el enlace, sin usuario; lo que no va en el enlace es 404.
        claves = [c for g in documentos_para_el_cliente(factura) for _n, c in g['archivos']]
        self.assertEqual(claves, ['orden_compra', f'acta_{self.recorrido.pk}', f'bascula_{self.orden.pk}',
                                  'excel', f'otro_{factura.adjuntos.get().pk}'])
        pdf = self.client.get(reverse('gestion:revision_archivo', args=[revision.token, 'pdf']))
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        self.assertTrue(pdf['Content-Disposition'].startswith('inline'))
        oc = self.client.get(reverse('gestion:revision_archivo', args=[revision.token, 'orden_compra']) + '?descargar=1')
        self.assertEqual(b''.join(oc.streaming_content), b'%PDF-1.4 oc')
        self.assertIn('attachment; filename="Orden_compra_', oc['Content-Disposition'])
        acta = self.client.get(reverse('gestion:revision_archivo', args=[revision.token, f'acta_{self.recorrido.pk}']))
        self.assertTrue(acta.content.startswith(b'%PDF'))
        excel = self.client.get(reverse('gestion:revision_archivo', args=[revision.token, 'excel']))
        self.assertTrue(excel.content.startswith(b'PK'))
        self.assertEqual(self.client.get(reverse('gestion:revision_archivo', args=[revision.token, 'orden_pedido'])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:revision_archivo', args=[revision.token, 'otro_999'])).status_code, 404)
        import uuid
        self.assertEqual(self.client.get(reverse('gestion:revision_cliente', args=[uuid.uuid4()])).status_code, 404)

    def test_el_cliente_aprueba_y_la_comercial_la_deja_lista_para_facturar(self):
        factura, revision = self.enviada()
        self.client.logout()
        url = reverse('gestion:revision_cliente', args=[revision.token])
        # Sin nombre no aprueba.
        respuesta = self.client.post(url, {'accion': 'aprobar', 'nombre': ''})
        self.assertContains(respuesta, 'Escriba su nombre')
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'ESPERANDO_CLIENTE')
        # Aprueba: queda quién y cuándo, la comercial se entera y el enlace queda en solo lectura.
        mail.outbox.clear()
        respuesta = self.client.post(url, {'accion': 'aprobar', 'nombre': 'Luis Mora', 'cargo': 'Contador'})
        self.assertContains(respuesta, 'Quedó aprobada')
        self.assertNotContains(respuesta, 'name="accion"')
        factura.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(factura.estado, 'APROBADA')
        self.assertEqual((factura.cliente_nombre, factura.cliente_cargo), ('Luis Mora', 'Contador'))
        self.assertEqual(revision.respuesta, 'APROBADA')
        self.assertFalse(revision.abierta)
        self.assertEqual(mail.outbox[0].to, [self.asesor.email])
        self.assertIn('Aprobada por el cliente', mail.outbox[0].subject)
        self.assertEqual(factura.eventos.last().titulo, 'Aprobada por el cliente · Luis Mora (Contador)')
        # Volver a abrir el enlace: ya respondido, no deja responder otra vez.
        self.client.post(url, {'accion': 'devolver', 'nombre': 'Otro', 'observaciones': 'tarde'})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'APROBADA')
        self.assertContains(self.client.get(url), 'ya fue aprobada')

        # La comercial: ya no edita el contenido, escribe las instrucciones y la pasa.
        self.entrar(self.asesor)
        detalle_url = reverse('gestion:detalle_factura', args=[factura.pk])
        self.assertRedirects(self.client.get(reverse('gestion:editar_factura', args=[factura.pk])), detalle_url)
        detalle = self.client.get(detalle_url)
        self.assertContains(detalle, 'Aprobada por Luis Mora (Contador)')
        self.assertContains(detalle, 'name="submit_lista"')
        respuesta = self.client.post(detalle_url, {'submit_lista': '1', 'concepto_facturacion': ''}, follow=True)
        self.assertContains(respuesta, 'Escribe las instrucciones para facturar')
        mail.outbox.clear()
        self.client.post(detalle_url, {'submit_lista': '1', 'concepto_facturacion': 'Citar la OC-1187'})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'LISTA')
        self.assertEqual(factura.concepto_facturacion, 'Citar la OC-1187')
        self.assertEqual(factura.pasada_a_facturacion_por, self.asesor)
        self.assertEqual(sorted(mail.outbox[0].to), ['jefe@solmed.co', 'nancy@solmed.co'])
        self.assertIn('Lista para facturar', mail.outbox[0].subject)
        self.assertIn('Citar la OC-1187', mail.outbox[0].body)
        # Desde entonces la comercial no la toca.
        self.assertRedirects(self.client.get(reverse('gestion:editar_factura', args=[factura.pk])), detalle_url)
        self.client.post(detalle_url, {'submit_realizada': '1', 'numero_externo': '77'})
        factura.refresh_from_db()
        self.assertIsNone(factura.fe_realizada_en)
        lista = self.client.get(reverse('gestion:lista_facturas'), {'ver': 'listas'})
        self.assertEqual([f.pk for f in lista.context['facturas']], [factura.pk])

        # La administradora factura: sube la FEV y el XML, y termina el proceso.
        self.entrar(self.admin)
        mail.outbox.clear()
        self.client.post(detalle_url, {'submit_realizada': '1', 'numero_externo': '1245',
                                       'pdf_oficial': SimpleUploadedFile('fe.pdf', b'%PDF-1.4 fe', 'application/pdf'),
                                       'xml': SimpleUploadedFile('fe.xml', b'<xml/>', 'application/xml')})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'FACTURADA')
        self.assertEqual(factura.numero_externo, 'SMS-1245')
        self.assertEqual(factura.fe_realizada_por, self.admin)
        self.assertEqual(mail.outbox[0].to, [self.asesor.email])
        self.assertIn('Facturada', mail.outbox[0].subject)
        self.assertEqual([e.titulo for e in factura.eventos.all()], [
            'Preliquidación registrada', 'Enviada al cliente para su aprobación',
            'Aprobada por el cliente · Luis Mora (Contador)', 'Lista para facturar', 'Facturada · SMS-1245'])
        self.assertContains(self.client.get(detalle_url), 'Proceso terminado')
        lista = self.client.get(reverse('gestion:lista_facturas'), {'ver': 'facturadas'})
        self.assertEqual(lista.context['n_estado'], {'FACTURADA': 1, 'EN_PRELIQUIDACION': 0})

    def test_guardar_desde_el_formulario_conserva_las_copias_del_envio(self):
        """23-nov-2026: el formulario ya no trae el popup de envío; guardar no borra a quién va en copia."""
        factura, _ = self.enviada()
        self.assertEqual((factura.copiar_a_comercial, factura.correos_copia), (True, 'compras@cliente.co'))
        datos = self.datos(submit_guardar='1')
        del datos['copiar_a_comercial'], datos['correos_copia']
        self.client.post(reverse('gestion:editar_factura', args=[factura.pk]), datos)
        factura.refresh_from_db()
        self.assertEqual((factura.copiar_a_comercial, factura.correos_copia), (True, 'compras@cliente.co'))
        self.assertNotContains(self.client.get(reverse('gestion:editar_factura', args=[factura.pk])),
                               'Guardar y enviar al cliente')

    def lista_para_facturar(self):
        factura, _ = self.enviada()
        Factura.objects.filter(pk=factura.pk).update(estado='LISTA')
        self.entrar(self.admin)
        return factura, reverse('gestion:detalle_factura', args=[factura.pk])

    def subir_fe(self, **extra):
        datos = {'submit_realizada': '1', 'numero_externo': '1245',
                 'pdf_oficial': SimpleUploadedFile('fe.pdf', b'%PDF-1.4 fe', 'application/pdf'),
                 'xml': SimpleUploadedFile('fe.xml', b'<xml/>', 'application/xml')}
        datos.update(extra)
        return datos

    def test_al_facturar_se_le_envia_al_cliente_la_fev_y_el_xml(self):
        """23-nov-2026 (Santiago): al subir la FEV, la opción de enviarle al cliente sus datos, con los correos ahí."""
        factura, url = self.lista_para_facturar()
        detalle = self.client.get(url)
        self.assertContains(detalle, 'name="enviar_fe" value="1" id="fe-enviar" checked')
        self.assertContains(detalle, 'name="fe_correos" id="fe-correos" class="form-control form-control-sm" value="facturacion@cliente.co"')
        self.assertContains(detalle, 'value="%s, compras@cliente.co"' % self.asesor.email, msg_prefix="las copias del envío")
        mail.outbox.clear()
        self.client.post(url, self.subir_fe(enviar_fe='1', fe_correos='facturacion@cliente.co, conta@cliente.co',
                                            fe_copias='compras@cliente.co'))
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'FACTURADA')
        al_cliente = [m for m in mail.outbox if 'conta@cliente.co' in m.to]
        self.assertEqual(len(al_cliente), 1)
        correo = al_cliente[0]
        self.assertEqual(correo.to, ['facturacion@cliente.co', 'conta@cliente.co'])
        self.assertEqual(correo.cc, ['compras@cliente.co'])
        self.assertEqual(correo.subject, 'Factura electrónica SMS-1245 — SOLMED SAS')
        self.assertEqual([a[0] for a in correo.attachments], ['Factura_SMS-1245.pdf', 'Factura_SMS-1245.xml'])
        self.assertEqual(correo.attachments[0][1], b'%PDF-1.4 fe')
        self.assertEqual(factura.correo_facturacion, 'facturacion@cliente.co, conta@cliente.co')
        self.assertEqual(factura.eventos.last().titulo, 'Factura electrónica enviada al cliente')
        envio = EnvioCorreo.objects.get(asunto__startswith='Factura electrónica')
        self.assertEqual(envio.adjuntos, [f'factura:{factura.pk}'], "fuera del Centro de correos de quien no factura")
        # Ya facturada: queda el registro y el botón para reenviarla.
        detalle = self.client.get(url)
        self.assertContains(detalle, 'Enviar de nuevo al cliente')
        mail.outbox.clear()
        self.client.post(url, {'submit_enviar_fe': '1', 'fe_correos': 'otra@cliente.co', 'fe_copias': ''})
        self.assertEqual([m.to for m in mail.outbox], [['otra@cliente.co']])

    def test_sin_la_casilla_no_se_le_envia_y_un_correo_malo_no_la_marca(self):
        factura, url = self.lista_para_facturar()
        # Correo mal escrito: no se marca ni se envía nada.
        mail.outbox.clear()
        respuesta = self.client.post(url, self.subir_fe(enviar_fe='1', fe_correos='no-es-correo'), follow=True)
        self.assertContains(respuesta, 'no es un correo válido')
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'LISTA')
        self.assertEqual(mail.outbox, [])
        # Sin la casilla: se marca y al cliente no le llega nada.
        self.client.post(url, self.subir_fe(fe_correos='facturacion@cliente.co'))
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'FACTURADA')
        self.assertFalse([m for m in mail.outbox if 'facturacion@cliente.co' in m.to])
        self.assertContains(self.client.get(url), 'Aún no se le ha enviado')
        # La comercial no se la envía.
        self.entrar(self.asesor)
        mail.outbox.clear()
        self.client.post(url, {'submit_enviar_fe': '1', 'fe_correos': 'facturacion@cliente.co'})
        self.assertEqual(mail.outbox, [])

    def test_el_cliente_devuelve_con_observaciones_y_el_reenvio_trae_enlace_nuevo(self):
        from .models import RevisionCliente
        factura, revision = self.enviada()
        self.client.logout()
        url = reverse('gestion:revision_cliente', args=[revision.token])
        respuesta = self.client.post(url, {'accion': 'devolver', 'nombre': 'Luis Mora', 'observaciones': ''})
        self.assertContains(respuesta, 'qué hay que corregir')
        mail.outbox.clear()
        respuesta = self.client.post(url, {'accion': 'devolver', 'nombre': 'Luis Mora',
                                           'observaciones': 'El valor de la orden debe ser 450.000'})
        self.assertContains(respuesta, 'Recibimos sus observaciones')
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'DEVUELTA')
        self.assertEqual(factura.observaciones_cliente, 'El valor de la orden debe ser 450.000')
        self.assertIn('El valor de la orden debe ser 450.000', mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, [self.asesor.email])
        # La comercial la ve devuelta, con las observaciones, y puede editarla.
        self.entrar(self.asesor)
        detalle = self.client.get(reverse('gestion:detalle_factura', args=[factura.pk]))
        self.assertContains(detalle, 'Devuelta por Luis Mora')
        self.assertContains(detalle, 'El valor de la orden debe ser 450.000')
        editar = self.client.get(reverse('gestion:editar_factura', args=[factura.pk]))
        self.assertEqual(editar.status_code, 200)
        self.assertContains(editar, 'El cliente devolvió')
        lista = self.client.get(reverse('gestion:lista_facturas'))
        self.assertEqual(lista.context['n_estado']['EN_PRELIQUIDACION'], 1)
        # Corrige y reenvía: enlace nuevo, el viejo dice que hay una versión más reciente.
        mail.outbox.clear()
        self.client.post(reverse('gestion:editar_factura', args=[factura.pk]),
                         self.datos(submit_enviar_cliente='1', **{f'precio_{self.orden.pk}': '450.000'}))
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'ESPERANDO_CLIENTE')
        self.assertEqual(RevisionCliente.objects.filter(factura=factura).count(), 2)
        nueva = RevisionCliente.objects.get(factura=factura, vigente=True)
        self.assertNotEqual(nueva.token, revision.token)
        self.assertIn(str(nueva.token), mail.outbox[0].body)
        self.client.logout()
        self.assertContains(self.client.get(url), 'ya no está vigente')
        self.assertEqual(self.client.get(reverse('gestion:revision_archivo', args=[revision.token, 'pdf'])).status_code, 404)
        self.assertContains(self.client.get(reverse('gestion:revision_cliente', args=[nueva.token])), '450.000')

    def test_editar_mientras_el_cliente_revisa_anula_el_enlace(self):
        factura, revision = self.enviada()
        self.client.post(reverse('gestion:editar_factura', args=[factura.pk]), self.datos(descripcion='Otra'))
        factura.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(factura.estado, 'PRELIQUIDACION')
        self.assertFalse(revision.vigente)
        self.assertEqual(factura.eventos.last().titulo, 'De vuelta en preliquidación')
        # Desde el expediente también se anula a propósito, y se reenvía desde ahí.
        self.client.post(reverse('gestion:editar_factura', args=[factura.pk]), self.datos(submit_enviar_cliente='1'))
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'ESPERANDO_CLIENTE')
        url = reverse('gestion:detalle_factura', args=[factura.pk])
        self.client.post(url, {'submit_volver': '1'})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'PRELIQUIDACION')
        detalle = self.client.get(url)
        self.assertContains(detalle, 'Enviar de nuevo al cliente')
        self.assertContains(detalle, 'value="facturacion@cliente.co"')
        mail.outbox.clear()
        respuesta = self.client.post(url, {'submit_enviar_cliente': '1', 'correo_facturacion': 'no es correo'}, follow=True)
        self.assertContains(respuesta, 'no es un correo válido')
        self.assertEqual(len(mail.outbox), 0)
        self.client.post(url, {'submit_enviar_cliente': '1', 'correo_facturacion': 'otro@cliente.co, pagos@cliente.co',
                               'copiar_a_comercial': '1'})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'ESPERANDO_CLIENTE')
        self.assertEqual(factura.correo_facturacion, 'otro@cliente.co, pagos@cliente.co')
        self.assertEqual(mail.outbox[0].to, ['otro@cliente.co', 'pagos@cliente.co'])
        self.assertEqual(mail.outbox[0].cc, [self.asesor.email])

    def test_la_administradora_devuelve_a_la_comercial_desde_lista_con_nota(self):
        factura, revision = self.enviada()
        self.client.logout()
        self.client.post(reverse('gestion:revision_cliente', args=[revision.token]),
                         {'accion': 'aprobar', 'nombre': 'Luis Mora'})
        self.entrar(self.asesor)
        url = reverse('gestion:detalle_factura', args=[factura.pk])
        self.client.post(url, {'submit_lista': '1', 'concepto_facturacion': 'Facturar todo'})
        self.entrar(self.admin)
        respuesta = self.client.post(url, {'submit_devolver': '1', 'nota': ''}, follow=True)
        self.assertContains(respuesta, 'escribe qué hay que completar')
        mail.outbox.clear()
        self.client.post(url, {'submit_devolver': '1', 'nota': 'Falta a quién va dirigida'})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'APROBADA', "vuelve a la comercial sin perder la aprobación del cliente")
        self.assertIn('Falta a quién va dirigida', mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, [self.asesor.email])
        self.assertEqual(factura.eventos.last().titulo, 'Devuelta a la comercial')
        # La comercial puede, si hace falta, volverla a preliquidación (pierde la aprobación).
        self.entrar(self.asesor)
        self.client.post(url, {'submit_volver': '1'})
        factura.refresh_from_db()
        self.assertEqual(factura.estado, 'PRELIQUIDACION')
        self.assertEqual(self.client.get(reverse('gestion:editar_factura', args=[factura.pk])).status_code, 200)

    def test_un_pdf_aparte_acompana_al_global_en_el_enlace_y_en_las_etapas(self):
        datos = self.datos(submit_enviar_cliente='1', **{
            f'concepto_desc_{self.orden.pk}': ['Transporte adicional'],
            f'concepto_precio_{self.orden.pk}': ['150.000'],
            f'concepto_aparte_{self.orden.pk}': ['1'],
            f'concepto_aparte_pk_{self.orden.pk}': ['']})
        mail.outbox.clear()
        self.client.post(reverse('gestion:crear_factura'), datos)
        principal = Factura.objects.get(principal__isnull=True)
        aparte = Factura.objects.get(principal=principal)
        self.assertEqual((principal.estado, aparte.estado), ('ESPERANDO_CLIENTE', 'ESPERANDO_CLIENTE'))
        self.assertEqual([a[0] for a in mail.outbox[0].attachments],
                         [f'Preliquidacion_{principal.codigo}.pdf', f'Preliquidacion_{aparte.codigo}.pdf'])
        revision = principal.revisiones.get()
        self.client.logout()
        pagina = self.client.get(reverse('gestion:revision_cliente', args=[revision.token]))
        self.assertContains(pagina, f'Preliquidación aparte {aparte.codigo}')
        self.assertEqual(self.client.get(reverse('gestion:revision_archivo', args=[revision.token, f'aparte_{aparte.pk}']))
                         .status_code, 200)
        self.client.post(reverse('gestion:revision_cliente', args=[revision.token]), {'accion': 'aprobar', 'nombre': 'Luis'})
        aparte.refresh_from_db()
        self.assertEqual(aparte.estado, 'APROBADA')
        self.assertFalse(aparte.revisiones.exists(), "el enlace es del global")

    def test_los_informes_y_las_fotos_del_servicio_van_en_el_enlace(self):
        from .models import FotoRegistro
        FotoRegistro.objects.create(orden=self.orden, archivo=SimpleUploadedFile('p1.jpg', b'JPG1', 'image/jpeg'))
        factura, revision = self.enviada(
            copiar_informes='1', copiar_fotos='1',
            informes_archivos=SimpleUploadedFile('informe.pdf', b'%PDF-1.4 inf', 'application/pdf'))
        self.assertEqual([(a.tipo, a.nombre) for a in factura.adjuntos.all()], [('INFORME', 'informe.pdf')])
        self.client.logout()
        pagina = self.client.get(reverse('gestion:revision_cliente', args=[revision.token]))
        self.assertContains(pagina, 'informe.pdf')
        self.assertContains(pagina, f'Foto del servicio · orden #{self.orden.numero_orden}')
        foto = FotoRegistro.objects.get()
        respuesta = self.client.get(reverse('gestion:revision_archivo', args=[revision.token, f'foto_{foto.pk}']))
        self.assertEqual(b''.join(respuesta.streaming_content), b'JPG1')

    def test_la_migracion_traslada_las_etapas_viejas(self):
        import importlib
        from django.apps import apps as registro_apps
        migracion = importlib.import_module('gestion.migrations.0112_proceso_de_facturacion_simple')
        viejas = {}
        for i, viejo in enumerate(['POR_FACTURAR', 'PROCEDER', 'PENDIENTE_CLIENTE', 'EMITIDA', 'ENVIADA'], 1):
            viejas[viejo] = Factura.objects.create(cliente=self.cli, numero=100 + i)
            Factura.objects.filter(pk=viejas[viejo].pk).update(estado=viejo)
        migracion.trasladar_etapas(registro_apps, None)
        estados = {viejo: Factura.objects.get(pk=f.pk).estado for viejo, f in viejas.items()}
        self.assertEqual(estados, {'POR_FACTURAR': 'LISTA', 'PROCEDER': 'LISTA', 'PENDIENTE_CLIENTE': 'PRELIQUIDACION',
                                   'EMITIDA': 'FACTURADA', 'ENVIADA': 'FACTURADA'})


class TableroGerenciaTests(BaseCRM):
    """
    El tablero de gerencia (nov-2026): lo preliquidado por periodo, con lo que
    ya tiene factura electrónica y lo enviado; por vehículo (repartido entre
    las placas de la orden), por cliente, por asesora, el proceso, el personal
    y las correlaciones. Solo administradores. Reemplaza a «Reportes».
    """

    def setUp(self):
        from .models import ConceptoFactura
        self.__dict__.update(self.servicio_completo())
        self.admin = self.persona('jefa', 'Administradores', 'Nancy', 'Sandoval')
        self.recorrido.estado = 'COMPLETADO'
        self.recorrido.save(update_fields=['estado'])
        hoy = timezone.localdate()
        # Una preliquidación de 900.000 con factura electrónica y enviada, y otra de 300.000 sin ella.
        self.f1 = Factura.objects.create(cliente=self.cli, fecha_emision=hoy, estado='FACTURADA',
                                         fe_realizada_en=timezone.now())
        LineaFactura.objects.create(factura=self.f1, orden=self.orden, precio=Decimal('900000'))
        otra = BaseCRM.programacion(cliente=self.cli, conductor=self.conductor,
                                    vehiculo=self.vehiculo('OBB178')).convertir_en_orden(self.asesor)
        self.f2 = Factura.objects.create(cliente=self.cli, fecha_emision=hoy)
        linea = LineaFactura.objects.create(factura=self.f2, orden=otra, precio=Decimal('200000'))
        ConceptoFactura.objects.create(linea=linea, descripcion='Viaje adicional', precio=Decimal('100000'))
        self.entrar(self.admin)

    def gerencia(self, **params):
        return self.client.get(reverse('gestion:gerencia'), params or {'periodo': 'mes'})

    def test_las_cifras_cuadran_con_facturacion(self):
        respuesta = self.gerencia()
        self.assertEqual(respuesta.status_code, 200)
        d = respuesta.context['d']
        k = d['kpis']
        self.assertEqual(k['preliquidado'], 1200000)
        self.assertEqual(k['fev'], 900000)
        self.assertEqual(k['lista'], 0)
        self.assertEqual(round(k['fev_pct']), 75)
        self.assertEqual(k['servicios'], 1)
        self.assertEqual(k['ticket'], 1200000)
        vehiculos = {v['nombre']: v for v in d['vehiculos']}
        self.assertEqual(vehiculos[self.camion.placa]['valor'], 900000)
        self.assertEqual(vehiculos['OBB178']['valor'], 300000, "global + concepto adicional")
        self.assertEqual([(c['nombre'], c['valor'], round(c['participacion'])) for c in d['clientes']],
                         [(self.cli.nombre, 1200000, 100)])
        proceso = {e['clave']: e for e in d['proceso']}
        self.assertEqual((proceso['FACTURADA']['n'], proceso['FACTURADA']['valor']), (1, 900000))
        self.assertEqual(proceso['PRELIQUIDACION']['valor'], 300000)
        self.assertContains(respuesta, 'Tablero de gerencia')
        self.assertContains(respuesta, '$1.200.000')
        self.assertContains(respuesta, 'id="gerencia-datos"')

    def test_una_orden_con_dos_vehiculos_reparte_su_valor(self):
        Recorrido.objects.create(orden=self.orden, vehiculo=self.vehiculo('WGY347'),
                                 conductor=self.conductor, fecha_recorrido=timezone.localdate())
        vehiculos = {v['nombre']: v['valor'] for v in self.gerencia().context['d']['vehiculos']}
        self.assertEqual(vehiculos[self.camion.placa], 450000)
        self.assertEqual(vehiculos['WGY347'], 450000)

    def test_lo_de_otro_periodo_no_cuenta_y_se_compara(self):
        from .gerencia import periodo_anterior
        hoy = timezone.localdate()
        self.f2.fecha_emision = hoy.replace(year=hoy.year - 1)
        self.f2.save(update_fields=['fecha_emision'])
        k = self.gerencia(periodo='anio').context['d']['kpis']
        self.assertEqual(k['preliquidado'], 900000)
        self.assertEqual(k['preliquidado_delta'], 200.0, "900 mil contra 300 mil del mismo tramo del año pasado")
        self.assertEqual(periodo_anterior(datetime.date(2026, 1, 1), datetime.date(2026, 11, 4), 'anio'),
                         (datetime.date(2025, 1, 1), datetime.date(2025, 11, 4)))
        self.assertEqual(periodo_anterior(datetime.date(2026, 11, 1), datetime.date(2026, 11, 4), 'mes'),
                         (datetime.date(2026, 10, 1), datetime.date(2026, 10, 4)))

    def test_el_personal_muestra_servicios_e_ingresos(self):
        self.conductor.perfil.fecha_ingreso = timezone.localdate()
        self.conductor.perfil.save(update_fields=['fecha_ingreso'])
        personal = self.gerencia().context['d']['personal']
        fila = next(p for p in personal['filas'] if p['nombre'] == 'Carlos Pérez')
        self.assertEqual(fila['servicios'], 1)
        self.assertEqual(fila['valor'], 1200000, "participó en las dos órdenes: no se reparte")
        self.assertEqual([p['nombre'] for p in personal['ingresos']], ['Carlos Pérez'])

    def test_lo_que_dicen_los_numeros_y_los_clientes_mes_a_mes(self):
        """V2 (4-nov-2026): sin correlaciones; frases de negocio y la matriz cliente × mes."""
        respuesta = self.gerencia()
        d = respuesta.context['d']
        textos = [l['texto'] for l in d['lecturas']]
        self.assertTrue(any(self.cli.nombre in t and '100%' in t for t in textos), textos)
        self.assertTrue(any('$300.000 preliquidado aún no tiene factura electrónica' in t for t in textos), textos)
        self.assertTrue(any(self.camion.placa in t and '$900.000' in t for t in textos), textos)
        fila = d['clientes_mes']['filas'][0]
        self.assertEqual((fila['nombre'], fila['total']), (self.cli.nombre, 1200000))
        self.assertEqual(len(fila['valores']), 12)
        self.assertEqual(fila['valores'][-1], 1200000, "el mes actual es la última columna")
        self.assertTrue(d['meses'][-1]['en_periodo'])
        self.assertNotIn('correlaciones', d)
        self.assertContains(respuesta, 'Lo que dicen los números')
        self.assertContains(respuesta, 'Clientes mes a mes')
        # Vive dentro del sistema: con la sidebar.
        self.assertContains(respuesta, 'class="sidebar')
        self.assertContains(respuesta, 'llevamos $1.200.000 preliquidados en 1 servicio')

    def test_el_ingreso_va_por_la_fecha_del_servicio_y_en_cualquier_etapa(self):
        """
        Nov-2026: el ingreso es lo que valen los servicios PRESTADOS en el mes
        o el periodo, según su precio en una preliquidación de cualquier etapa,
        aunque la preliquidación se haya emitido en otro mes.
        """
        hoy = timezone.localdate()
        # La preliquidación de 300.000 se emitió el año pasado, pero su servicio es de hoy: es ingreso de hoy.
        self.f2.fecha_emision = hoy.replace(year=hoy.year - 1)
        self.f2.save(update_fields=['fecha_emision'])
        # Una orden de hoy que nadie ha preliquidado: sin precio, se cuenta aparte.
        BaseCRM.programacion(cliente=self.cli, conductor=self.conductor,
                             vehiculo=self.vehiculo('OBC727')).convertir_en_orden(self.asesor)
        respuesta = self.gerencia()
        ingresos = respuesta.context['d']['ingresos']
        self.assertEqual(ingresos['mes']['valor'], 1200000, "las dos órdenes de hoy, sin importar la etapa ni la emisión")
        self.assertEqual((ingresos['mes']['con_precio'], ingresos['mes']['sin_precio']), (2, 1))
        self.assertEqual(ingresos['periodo']['valor'], 1200000)
        self.assertEqual(ingresos['periodo']['por_servicio'], 600000)
        self.assertEqual(respuesta.context['d']['kpis']['preliquidado'], 900000,
                         "lo preliquidado sí va por la fecha de emisión")
        self.assertContains(respuesta, 'Ingreso del mes')
        self.assertContains(respuesta, '1 más aún sin preliquidar')

    def test_el_informe_pdf_lleva_el_periodo_elegido(self):
        """Nov-2026: el informe ejecutivo en PDF, con el diseño del acta y el mismo periodo del tablero."""
        url = reverse('gestion:gerencia_pdf')
        for params in ({'periodo': 'mes'}, {'periodo': 'anio'},
                       {'periodo': 'personalizado', 'desde': '2026-01-01', 'hasta': '2026-03-31'}):
            with self.subTest(params=params):
                respuesta = self.client.get(url, params)
                self.assertEqual(respuesta.status_code, 200)
                self.assertEqual(respuesta['Content-Type'], 'application/pdf')
                self.assertTrue(respuesta.content.startswith(b'%PDF'))
        respuesta = self.client.get(url, {'periodo': 'personalizado', 'desde': '2026-01-01', 'hasta': '2026-03-31'})
        self.assertIn('informe_gerencia_2026-01-01_a_2026-03-31.pdf', respuesta['Content-Disposition'])
        # El HTML del que sale el PDF trae las cifras del tablero.
        from .gerencia import tablero_gerencia, _matriz_pdf, _svg_meses
        hoy = timezone.localdate()
        d = tablero_gerencia(hoy.replace(day=1), hoy, 'mes')
        self.assertIn('<svg', _svg_meses(d['meses']))
        self.assertEqual(_matriz_pdf(d['clientes_mes'])['filas'][0]['celdas'][-1]['txt'], '$1,2 M')
        # El tablero ofrece la descarga con el mismo periodo.
        self.assertContains(self.gerencia(periodo='trimestre'), url + '?periodo=trimestre')
        # Solo administradores.
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_solo_administradores_y_la_url_vieja_lleva_aqui(self):
        from .accesos import TODAS
        from .models import AccesosAsesor
        self.assertRedirects(self.client.get('/app/reportes/'), reverse('gestion:gerencia'))
        self.assertContains(self.client.get(reverse('gestion:dashboard')), reverse('gestion:gerencia'))
        self.assertNotIn('reportes.ver', TODAS, "ya no hay casilla para Reportes")
        AccesosAsesor.objects.create(usuario=self.asesor, claves=sorted(TODAS))
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(reverse('gestion:gerencia')).status_code, 403)
        self.assertNotContains(self.client.get(reverse('gestion:lista_ordenes')), reverse('gestion:gerencia'))
        self.entrar(self.conductor)
        self.assertNotEqual(self.client.get(reverse('gestion:gerencia')).status_code, 200)



class GastosTests(BaseCRM):
    """
    Gastos (nov-2026, Santiago): facturas de compra con los campos del reporte
    de facturas recibidas, cargadas a un vehículo o a una categoría propia, y
    la utilidad por vehículo (ingreso de sus servicios − sus gastos). Las
    categorías no se reparten. Solo administradores, con casilla «Gastos».
    """

    def setUp(self):
        from .models import CategoriaGasto
        self.__dict__.update(self.servicio_completo())
        self.admin = self.persona('jefa', 'Administradores', 'Nancy', 'Sandoval')
        self.admin_cat = CategoriaGasto.objects.create(nombre='Administrativo')
        # El servicio de hoy vale 1.000.000 en una preliquidación.
        f = Factura.objects.create(cliente=self.cli)
        LineaFactura.objects.create(factura=f, orden=self.orden, precio=Decimal('1000000'))
        self.entrar(self.admin)

    COLUMNAS = ['tipo', 'folio', 'prefijo', 'fecha', 'nit', 'nombre', 'total', 'costos', 'placa', 'detalle']

    def lote(self, filas, **extra):
        """POST de la tabla: `filas` son listas en el orden de las columnas del Excel de la clienta."""
        datos = {f'c_{c}': [f[i] if i < len(f) else '' for f in filas] for i, c in enumerate(self.COLUMNAS)}
        datos.update(extra)
        return self.client.post(reverse('gestion:crear_gasto'), datos)

    def test_registrar_en_lote_como_el_excel_de_la_clienta(self):
        """Las filas de la imagen de la clienta, tal como se copian de su Excel."""
        from .models import CategoriaGasto, Gasto
        CategoriaGasto.objects.create(nombre='Operacional')
        pagina = self.client.get(reverse('gestion:crear_gasto'))
        for titulo in ('Tipo de documento', 'Folio', 'Prefijo', 'Fecha emisión', 'NIT emisor', 'Nombre emisor',
                       'Total', 'Centro de costos', 'Placas', 'Detalle'):
            self.assertContains(pagina, titulo)
        r = self.lote([
            ['Factura electrónica', '393001', 'PZVP', '03-08-2026', '900534356', 'WORLD OFFICE COLOMBIA SAS',
             '$ 148.750', 'ADMINISTRATIVO', self.camion.placa, 'LLANTAS'],
            ['Factura electrónica', '324307', '184B', '03-08-2026', '900480569', 'JERONIMO MARTINS COLOMBIA S.A.S.',
             '$ 13.600', 'ADMINISTRATIVO', '', 'VIDRIO'],
            ['Factura electrónica', '605297', 'FVE', '03-08-2026', '800066365', 'INVERSIONES RENGIFO ROJAS SAS',
             '$ 64.716', 'OPERACIONAL', '', 'PUERTA'],
            ['', '', '', '', '', '', '', '', '', ''],     # fila vacía: se ignora
        ])
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual(Gasto.objects.count(), 3)
        g = Gasto.objects.get(folio='393001')
        self.assertEqual((g.prefijo, g.fecha_emision, g.total, g.nota), ('PZVP', datetime.date(2026, 8, 3), Decimal('148750'), 'LLANTAS'))
        self.assertEqual((g.vehiculo, g.categoria), (self.camion, self.admin_cat), "placa y categoría juntas")
        self.assertEqual(Gasto.objects.get(folio='605297').categoria.nombre, 'Operacional')
        # Volver a pegar lo mismo: se pregunta como repetido; desmarcado no se duplica.
        repetida = [['Factura electrónica', '393001', 'PZVP', '03-08-2026', '900534356', 'WORLD OFFICE',
                     '148750', 'Administrativo', '', '']]
        r = self.lote(repetida)
        self.assertContains(r, 'Estos documentos parecen repetidos')
        r = self.lote(repetida, pasos_confirmados='1')
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual(Gasto.objects.count(), 3)

    def test_eliminar_lotes_pide_las_fechas_muestra_todo_y_luego_elimina(self):
        """Nov-2026: deshacer un mes mal cargado en un apartado propio, por pasos."""
        from .models import Gasto

        def gasto(fecha, folio, total='1000', tipo='FACTURA'):
            return Gasto.objects.create(tipo_documento=tipo, folio=folio, fecha_emision=fecha, nit_emisor='900',
                                        nombre_emisor='ACME', total=Decimal(total), categoria=self.admin_cat)
        gasto(datetime.date(2026, 8, 31), 'AGO')
        gasto(datetime.date(2026, 9, 1), 'S1')
        gasto(datetime.date(2026, 9, 15), 'S2')
        gasto(datetime.date(2026, 9, 30), 'S3', '400', 'NOTA_CREDITO')
        gasto(datetime.date(2026, 10, 1), 'OCT')
        url = reverse('gestion:eliminar_gastos_lote')
        rango = {'desde': '2026-09-01', 'hasta': '2026-09-30'}
        # La lista del registro NO tiene borrado masivo; lleva al apartado.
        lista = self.client.get(reverse('gestion:gastos'), dict(rango, periodo='personalizado'))
        self.assertNotContains(lista, 'Eliminar estos')
        self.assertContains(lista, 'Eliminar lotes')
        # Paso 1: sin fechas no lista ni ofrece eliminar.
        pagina = self.client.get(url)
        self.assertFalse(pagina.context['buscado'])
        self.assertNotContains(pagina, 'id="el-boton"')
        # Paso 2: con las fechas salen TODOS los del rango, y el total con signo.
        pagina = self.client.get(url, rango)
        self.assertEqual([g.folio for g in pagina.context['gastos']], ['S1', 'S2', 'S3'])
        self.assertEqual(pagina.context['total'], Decimal('1600'))
        self.assertContains(pagina, 'Eliminar 3 gastos')
        # Paso 3: sin escribir la cantidad, o con una cuenta que ya no es, no se borra nada.
        self.client.post(url, dict(rango, n='3'))
        self.client.post(url, dict(rango, n='3', confirma='33'))
        self.client.post(url, dict(rango, n='2', confirma='2'))
        self.client.post(url, {'desde': 'x', 'hasta': '2026-09-30', 'n': '3', 'confirma': '3'})
        self.assertEqual(Gasto.objects.count(), 5)
        r = self.client.post(url, dict(rango, n='3', confirma='3'), follow=True)
        self.assertContains(r, 'Se eliminaron 3 gastos del 01/09/2026 al 30/09/2026')
        self.assertEqual(set(Gasto.objects.values_list('folio', flat=True)), {'AGO', 'OCT'})
        # Sin la casilla de eliminar, ni entra ni borra.
        self.entrar(self.persona('otra', 'Asesores', 'Ana', 'Ruiz'))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {'desde': '2026-01-01', 'hasta': '2026-12-31',
                                                'n': '2', 'confirma': '2'}).status_code, 403)
        self.assertEqual(Gasto.objects.count(), 2)

    def test_el_lote_aguanta_las_500_filas_que_permite_la_tabla(self):
        """Nov-2026: la clienta pegó 400 gastos y Django devolvió 400 (tope de 1000 campos por formulario)."""
        from .gastos import COLUMNAS_LOTE, MAX_FILAS
        from .models import Gasto
        r = self.lote([['Factura', str(n), 'LT', '03-08-2026', '900534356', 'PROVEEDOR', '10000',
                        'ADMINISTRATIVO', '', ''] for n in range(1, MAX_FILAS + 1)],
                      crear_categoria=['X'] * 20)
        self.assertNotEqual(r.status_code, 400)
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual(Gasto.objects.count(), MAX_FILAS)
        from django.conf import settings
        self.assertGreater(settings.DATA_UPLOAD_MAX_NUMBER_FIELDS, MAX_FILAS * len(COLUMNAS_LOTE))

    def test_el_tope_sale_de_la_cuenta_y_si_se_pasa_no_guarda_nada(self):
        """La tabla no deja pasar del tope; si igual llegan más filas, avisa y no guarda (antes descartaba en silencio)."""
        from django.conf import settings
        from .gastos import COLUMNAS_LOTE, MAX_FILAS, RESERVA_CAMPOS
        from .models import Gasto
        self.assertEqual(MAX_FILAS, (settings.DATA_UPLOAD_MAX_NUMBER_FIELDS - RESERVA_CAMPOS) // len(COLUMNAS_LOTE))
        pagina = self.client.get(reverse('gestion:crear_gasto'))
        self.assertContains(pagina, f'var MAX = {MAX_FILAS};')
        self.assertContains(pagina, f'Caben <b>{MAX_FILAS} filas</b> por vez')
        r = self.lote([['Factura', str(n), 'TP', '03-08-2026', '900534356', 'PROVEEDOR', '10000',
                        'ADMINISTRATIVO', '', ''] for n in range(1, MAX_FILAS + 4)])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, f'Llegaron {MAX_FILAS + 3} filas y caben {MAX_FILAS} por vez')
        self.assertEqual(Gasto.objects.count(), 0)

    def test_un_tipo_de_documento_nuevo_se_crea_al_confirmar_el_popup(self):
        """Nov-2026: la clienta pega de varias fuentes; un tipo que no existe se confirma en el popup y se crea."""
        from .models import Gasto, TipoDocumentoGasto
        pos = 'Documento equivalente electrónico del tiquete de máquina registradora con sistema POS'
        filas = [[pos, '77', 'POS', '03-08-2026', '800100200', 'PEAJE', '12.500', 'ADMINISTRATIVO', '', ''],
                 [pos.upper(), '78', 'POS', '03-08-2026', '800100200', 'PEAJE', '12.500', 'ADMINISTRATIVO', '', ''],
                 ['Factura electrónica', '9', 'FE', '03-08-2026', '900534356', 'X', '1000', 'ADMINISTRATIVO', '', '']]
        r = self.lote(filas)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'id="gl-pasos"')
        self.assertContains(r, 'Se crearán estos tipos de documento')
        self.assertContains(r, f'name="crear_tipo" value="{pos}" form="gl-form" checked')
        self.assertEqual(Gasto.objects.count(), 0, "el primer intento solo pregunta")
        # Guardar desde el popup: se crea UNA vez y se guardan las tres.
        r = self.lote(filas, crear_tipo=[pos], pasos_confirmados='1')
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual(list(TipoDocumentoGasto.objects.values_list('nombre', flat=True)), [pos])
        self.assertEqual(Gasto.objects.filter(tipo_documento=pos).count(), 2)
        self.assertEqual(Gasto.objects.get(folio='9').tipo_documento, 'FACTURA')
        # La próxima vez ya existe: entra sin preguntar, y se ve en la lista y al editar.
        r = self.lote([[pos.lower(), '79', 'POS', '03-08-2026', '800100200', 'PEAJE', '1000', 'ADMINISTRATIVO', '', '']])
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual(Gasto.objects.get(folio='79').tipo_documento, pos)
        self.assertContains(self.client.get(reverse('gestion:gastos')), 'tiquete de máquina registradora')
        g = Gasto.objects.get(folio='79')
        self.assertEqual(g.tipo_nombre, pos)
        self.assertEqual(g.valor, g.total, "suma como cualquier factura")

    def test_el_popup_va_por_pasos_categorias_tipos_y_placas(self):
        from .models import CategoriaGasto, Gasto
        filas = [['Application response', '5', '', '03-08-2026', '9001', 'X', '1000', 'TUNJA', 'OFICINA', ''],
                 ['Factura', '6', '', '03-08-2026', '9001', 'X', '1000', 'ADMINISTRATIVO', self.camion.placa, '']]
        r = self.lote(filas)
        pagina = r.content.decode()
        orden = [pagina.index(t) for t in ('Se crearán estos centros de costos', 'Se crearán estos tipos de documento',
                                            'Estas placas no son vehículos de la empresa')]
        self.assertEqual(orden, sorted(orden), "categorías → tipos → placas")
        self.assertContains(r, 'Paso <span id="gp-n">1</span> de 3')
        self.assertEqual(Gasto.objects.count(), 0)
        r = self.lote(filas, crear_categoria=['TUNJA'], crear_tipo=['Application response'],
                      placa_texto_ok=['OFICINA'], pasos_confirmados='1')
        self.assertRedirects(r, reverse('gestion:gastos'))
        g = Gasto.objects.get(folio='5')
        self.assertEqual((g.vehiculo, g.placa_texto, g.categoria.nombre), (None, 'OFICINA', 'Tunja'),
                         "la placa que no es de la empresa solo informa")
        self.assertEqual(Gasto.objects.get(folio='6').vehiculo, self.camion, "la de la empresa se carga como siempre")
        self.assertContains(self.client.get(reverse('gestion:gastos')), 'Placa: OFICINA')

    def test_centros_de_costos_se_crean_y_se_eliminan_si_no_tienen_gastos(self):
        """Nov-2026: la pestaña «Centros de costos»; solo se elimina el que no tiene gastos."""
        from .models import CategoriaGasto, Gasto
        url = reverse('gestion:categorias_gasto')
        self.assertContains(self.client.get(reverse('gestion:gastos')), 'Centros de costos')
        self.client.post(url, {'crear': '1', 'nombre': 'Junio'})
        junio = CategoriaGasto.objects.get(nombre='Junio')
        pagina = self.client.get(url)
        self.assertContains(pagina, 'Nuevo centro de costos')
        self.assertContains(pagina, f'aria-label="Eliminar Junio"')
        Gasto.objects.create(folio='1', fecha_emision=timezone.localdate(), nit_emisor='1',
                             nombre_emisor='X', total=Decimal('1000'), categoria=self.admin_cat)
        pagina = self.client.get(url)
        self.assertContains(pagina, 'title="Tiene 1 gasto asignado"')
        self.assertNotContains(pagina, 'Para qué es')
        # Editar solo cambia el nombre.
        self.client.post(url, {'guardar': '1', 'categoria': junio.pk, 'nombre': 'Julio'})
        junio.refresh_from_db()
        self.assertEqual(junio.nombre, 'Julio')
        r = self.client.post(url, {'eliminar': '1', 'categoria': self.admin_cat.pk, 'nombre': 'Administrativo'}, follow=True)
        self.assertContains(r, 'no se puede eliminar')
        self.assertTrue(CategoriaGasto.objects.filter(pk=self.admin_cat.pk).exists(), "con gastos no se borra")
        r = self.client.post(url, {'eliminar': '1', 'categoria': junio.pk, 'nombre': 'Julio'}, follow=True)
        self.assertContains(r, 'Centro de costos «Julio» eliminado.')
        self.assertFalse(CategoriaGasto.objects.filter(pk=junio.pk).exists())

    def test_placa_que_no_es_de_la_empresa_sin_costos_pide_la_categoria(self):
        r = self.lote([['Factura', '5', '', '03-08-2026', '9001', 'X', '1000', '', 'XYZ999', '']])
        self.assertContains(r, '«XYZ999» no es un vehículo de la empresa: escribe el centro de costos.')
        self.assertNotContains(r, 'id="gl-pasos"')

    def test_lo_que_se_desmarca_en_el_popup_queda_para_corregir(self):
        from .models import Gasto
        filas = [['Factura', '5', '', '03-08-2026', '9001', 'X', '1000', 'ADMINISTRATIVO', 'OBC72', '']]
        r = self.lote(filas)
        self.assertContains(r, '¿Es OBC727?')
        r = self.lote(filas, pasos_confirmados='1')          # la desmarcó
        self.assertContains(r, 'No se confirmó guardar «OBC72» como texto: corrige la placa.')
        self.assertEqual(Gasto.objects.count(), 0)

    def test_el_mismo_folio_y_prefijo_del_mismo_proveedor_se_puede_repetir(self):
        """Nov-2026 (Santiago): los repetidos no bloquean; se avisan al final del popup y se guardan si quedan marcados."""
        from .models import Gasto
        Gasto.objects.create(folio='100', prefijo='FE', fecha_emision=datetime.date(2026, 8, 1), nit_emisor='9001',
                             nombre_emisor='PROVEEDOR', total=Decimal('1000'), categoria=self.admin_cat)
        filas = [['Factura', '100', 'FE', '03-08-2026', '9001', 'PROVEEDOR', '2000', 'ADMINISTRATIVO', '', ''],
                 ['Factura', '200', 'FE', '03-08-2026', '9001', 'PROVEEDOR', '3000', 'ADMINISTRATIVO', '', ''],
                 ['Factura', '200', 'FE', '03-08-2026', '9001', 'PROVEEDOR', '3000', 'ADMINISTRATIVO', '', '']]
        r = self.lote(filas)
        self.assertContains(r, 'Estos documentos parecen repetidos')
        self.assertContains(r, 'name="repetido_ok" value="1" form="gl-form" checked')
        self.assertContains(r, 'name="repetido_ok" value="3" form="gl-form" checked')
        self.assertNotContains(r, 'name="repetido_ok" value="2"', msg_prefix="la primera vez que aparece no es repetida")
        self.assertContains(r, 'Ya registrado el')
        self.assertEqual(Gasto.objects.count(), 1)
        # Deja marcada la 1 y desmarca la 3: se guardan la 1 y la 2.
        r = self.lote(filas, repetido_ok=['1'], pasos_confirmados='1')
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual(Gasto.objects.filter(folio='100').count(), 2)
        self.assertEqual(Gasto.objects.filter(folio='200').count(), 1)
        # Editar uno repetido ya no da error: avisa.
        g = Gasto.objects.filter(folio='100').last()
        r = self.client.post(reverse('gestion:editar_gasto', args=[g.pk]), {
            'tipo_documento': 'FACTURA', 'folio': '100', 'prefijo': 'FE', 'fecha_emision': '2026-08-03',
            'nit_emisor': '9001', 'nombre_emisor': 'PROVEEDOR', 'total_texto': '2.000',
            'categoria': self.admin_cat.pk, 'vehiculo': '', 'placa_texto': '', 'nota': ''}, follow=True)
        self.assertContains(r, 'Ojo: hay otro gasto con el mismo documento FE-100')

    def test_sin_folio_nit_proveedor_o_fecha_se_guarda_incompleto(self):
        """Nov-2026: a veces aún no se tiene el dato; se guarda y queda marcado para completarlo."""
        from .models import Gasto
        r = self.lote([['Factura', '', 'FE', '', '#VALUE!', '', '50.000', 'ADMINISTRATIVO', '', 'Peaje'],
                       ['Factura', '8', 'FE', '03-08-2026', '9001', 'COMPLETO SAS', '1000', 'ADMINISTRATIVO', '', '']])
        self.assertEqual(r.status_code, 302)
        self.assertContains(self.client.get(r.url), '1 quedó incompleto')
        g = Gasto.objects.get(nota='Peaje')
        self.assertEqual((g.folio, g.nit_emisor, g.nombre_emisor, g.fecha_emision), ('', '', '', None))
        self.assertEqual(g.faltantes, ['folio', 'NIT', 'proveedor', 'fecha'])
        self.assertEqual(Gasto.objects.get(folio='8').faltantes, [])
        lista = self.client.get(reverse('gestion:gastos'), follow=True)
        self.assertContains(lista, '1 gasto incompleto')
        # El filtro muestra los incompletos aunque no tengan fecha (no caen en ningún periodo).
        solo = self.client.get(reverse('gestion:gastos'), {'incompletos': '1'})
        self.assertContains(solo, 'Le falta: folio, NIT, proveedor, fecha')
        self.assertContains(solo, 'Sin fecha')
        self.assertNotContains(solo, 'NIT 9001', msg_prefix='en la tabla solo van los incompletos')
        # Se completa con «Editar» y deja de estar incompleto.
        r = self.client.post(reverse('gestion:editar_gasto', args=[g.pk]), {
            'tipo_documento': 'FACTURA', 'folio': '55', 'prefijo': 'FE', 'fecha_emision': '2026-08-05',
            'nit_emisor': '9002', 'nombre_emisor': 'PEAJES SA', 'total_texto': '50.000',
            'categoria': self.admin_cat.pk, 'vehiculo': '', 'placa_texto': '', 'nota': 'Peaje'})
        self.assertRedirects(r, reverse('gestion:gastos'))
        g.refresh_from_db()
        self.assertEqual(g.faltantes, [])
        self.assertFalse(Gasto.objects.filter(Gasto.q_incompletos()).exists())

    def test_lo_mal_escrito_sigue_siendo_error(self):
        r = self.lote([['Factura', '1', '', 'el martes', '9001', 'X', '1000', 'ADMINISTRATIVO', '', '']])
        self.assertContains(r, 'Fecha no válida')
        r = self.lote([['Factura', '1', '', '03-08-2026', '9001', 'X', '', 'ADMINISTRATIVO', '', '']])
        self.assertContains(r, 'Total no válido', msg_prefix="el total sigue siendo obligatorio")

    def test_los_montos_con_signo_y_separadores_se_guardan_bien(self):
        """Como los deja el campo de dinero («$ 1.248.750», «$ 120.039,44») o como los pega Excel en inglés."""
        from .models import Gasto
        r = self.lote([['Factura', str(n), '', '03-08-2026', '1', 'X', monto, 'ADMINISTRATIVO', '', '']
                       for n, monto in enumerate(['$ 1.248.750', '$ 120.039,44', '$148,750.00', '13600'], 1)])
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertEqual([g.total for g in Gasto.objects.order_by('folio')],
                         [Decimal('1248750'), Decimal('120039.44'), Decimal('148750'), Decimal('13600')])
        self.assertContains(self.client.get(reverse('gestion:crear_gasto')), 'Dinero.enVivo')

    def test_la_tabla_marca_lo_que_no_cuadra_y_no_guarda_a_medias(self):
        from .models import CategoriaGasto, Gasto
        r = self.lote([
            ['Factura electrónica', '1', 'A', '03-08-2026', '800066365', 'PROVEEDOR', '$ 1.000', 'ADMINISTRATIVO', 'OBC', ''],
            ['Factura electrónica', '2', 'A', 'mal', '#VALUE!', 'PROVEEDOR', 'abc', 'TUNJA', '', ''],
            ['Factura electrónica', '27930', 'FEV', '03-08-2026', '900282578', 'FERRESOLES E U', '$ 251.006', '', '', ''],
        ])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Gasto.objects.count(), 0, "con una fila mala no se guarda ninguna")
        # Con errores no sale el popup: lo que solo hay que confirmar queda en ámbar con su explicación.
        self.assertContains(r, '«OBC» no es un vehículo de la empresa: se guarda solo como texto. ¿Es OBC727?')
        self.assertNotContains(r, 'id="gl-pasos"')
        self.assertContains(r, 'Fecha no válida')
        self.assertContains(r, 'Sin NIT (en el Excel puede venir como #VALUE!): se guarda incompleto.')
        self.assertContains(r, 'Total no válido')
        self.assertContains(r, 'Escribe el centro de costos, la placa o las dos')
        self.assertContains(r, 'El centro de costos «TUNJA» es nuevo: se crea al guardar.')
        self.assertContains(r, 'value="OBC"', msg_prefix="lo pegado se conserva para corregir")
        # Corregidas, y con «crear TUNJA» marcado, se guardan todas.
        r = self.lote([
            ['Factura electrónica', '1', 'A', '03-08-2026', '800066365', 'PROVEEDOR', '$ 1.000', 'ADMINISTRATIVO', self.camion.placa, ''],
            ['Nota de crédito electrónica', '2', 'A', '04/08/2026', '800066365', 'PROVEEDOR', '500', 'TUNJA', '', ''],
        ], crear_categoria=['TUNJA'])
        self.assertRedirects(r, reverse('gestion:gastos'))
        self.assertTrue(CategoriaGasto.objects.filter(nombre__iexact='tunja').exists())
        self.assertEqual(Gasto.objects.get(folio='2').tipo_documento, 'NOTA_CREDITO')
        # Repetido dentro de la misma tabla: error.
        r = self.lote([['Factura', '9', '', '05-08-2026', '1', 'X', '100', 'ADMINISTRATIVO', '', ''],
                       ['Factura', '9', '', '05-08-2026', '1', 'X', '100', 'ADMINISTRATIVO', '', '']])
        self.assertContains(r, 'Estos documentos parecen repetidos')
        self.assertContains(r, 'Igual a la fila 1.')

    def test_corregir_un_gasto_suelto(self):
        from .models import Gasto
        g = Gasto.objects.create(folio='1', fecha_emision=datetime.date(2026, 8, 3), nit_emisor='1',
                                 nombre_emisor='X', total=Decimal('1000'), categoria=self.admin_cat)
        url = reverse('gestion:editar_gasto', args=[g.pk])
        self.assertContains(self.client.get(url), 'Corregir el gasto')
        r = self.client.post(url, {'tipo_documento': 'FACTURA', 'folio': '1', 'prefijo': '', 'fecha_emision': '2026-08-03',
                                   'nit_emisor': '1', 'nombre_emisor': 'X', 'total_texto': '2.500',
                                   'categoria': self.admin_cat.pk, 'vehiculo': self.camion.pk, 'nota': 'Llantas'})
        self.assertRedirects(r, reverse('gestion:gastos'))
        g.refresh_from_db()
        self.assertEqual((g.total, g.vehiculo, g.nota), (Decimal('2500'), self.camion, 'Llantas'))
        r = self.client.post(url, {'tipo_documento': 'FACTURA', 'folio': '1', 'fecha_emision': '2026-08-03',
                                   'nit_emisor': '1', 'nombre_emisor': 'X', 'total_texto': '2500'})
        self.assertContains(r, 'Escoge el centro de costos, la placa o las dos')

    def test_la_utilidad_por_vehiculo_y_de_la_empresa(self):
        from .models import Gasto
        hoy = timezone.localdate()
        Gasto.objects.create(folio='1', fecha_emision=hoy, nit_emisor='1', nombre_emisor='Llantas',
                             total=Decimal('300000'), vehiculo=self.camion)
        Gasto.objects.create(folio='2', fecha_emision=hoy, nit_emisor='1', nombre_emisor='Llantas',
                             tipo_documento='NOTA_CREDITO', total=Decimal('50000'), vehiculo=self.camion)
        Gasto.objects.create(folio='3', fecha_emision=hoy, nit_emisor='2', nombre_emisor='Software',
                             total=Decimal('200000'), categoria=self.admin_cat)
        # Con placa y categoría a la vez: resta al vehículo (nov-2026).
        Gasto.objects.create(folio='4', fecha_emision=hoy, nit_emisor='3', nombre_emisor='Llantas',
                             total=Decimal('100000'), categoria=self.admin_cat, vehiculo=self.camion)
        r = self.client.get(reverse('gestion:utilidad'), {'periodo': 'mes'})
        u = r.context['u']
        v = next(x for x in u['vehiculos'] if x['placa'] == self.camion.placa)
        self.assertEqual((v['ingreso'], v['gasto'], v['utilidad']), (1000000, 350000, 650000),
                         "la nota crédito resta y el gasto con placa y categoría va al vehículo")
        self.assertEqual(round(v['margen']), 65)
        self.assertEqual(u['gasto_categorias'], 200000, "lo administrativo sin placa va aparte")
        self.assertEqual(u['utilidad'], 450000)
        self.assertContains(r, 'la empresa deja $450.000 de utilidad')
        self.assertEqual(len(r.context['meses']), 12)
        self.assertEqual(r.context['meses'][-1]['utilidad'], 450000)

    def test_solo_administradores_y_se_abre_con_la_casilla(self):
        from .accesos import BASE, TODAS
        from .models import AccesosAsesor, Gasto
        g = Gasto.objects.create(folio='1', fecha_emision=timezone.localdate(), nit_emisor='1',
                                 nombre_emisor='X', total=Decimal('1000'), vehiculo=self.camion)
        urls = [reverse('gestion:gastos'), reverse('gestion:crear_gasto'), reverse('gestion:utilidad'),
                reverse('gestion:categorias_gasto'), reverse('gestion:editar_gasto', args=[g.pk])]
        self.assertIn('gastos.ver', TODAS)
        self.assertNotIn('gastos.ver', BASE, "de base, solo administradores")
        self.assertContains(self.client.get(reverse('gestion:dashboard')), reverse('gestion:gastos'))
        self.entrar(self.asesor)
        for url in urls:
            with self.subTest(url=url, quien='asesora sin casilla'):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(reverse('gestion:lista_ordenes')), reverse('gestion:gastos'))
        # Con «ver» entra a mirar, pero no registra ni borra.
        AccesosAsesor.objects.create(usuario=self.asesor, claves=sorted(BASE | {'gastos.ver'}))
        self.assertEqual(self.client.get(reverse('gestion:gastos')).status_code, 200)
        self.assertEqual(self.client.get(reverse('gestion:crear_gasto')).status_code, 403)
        self.assertEqual(self.client.post(reverse('gestion:eliminar_gasto', args=[g.pk])).status_code, 403)
        self.assertContains(self.client.get(reverse('gestion:lista_ordenes')), reverse('gestion:gastos'))
        # La casilla sale en «Gestionar accesos».
        self.entrar(self.admin)
        self.assertContains(self.client.get(reverse('gestion:accesos_persona', args=[self.asesor.pk])), 'Gastos')
        # Otros roles, no.
        self.entrar(self.conductor)
        self.assertNotEqual(self.client.get(reverse('gestion:gastos')).status_code, 200)


class DocumentacionPorDocumentoTests(BaseCRM):
    """
    Nov-2026 (pedido de Santiago): en «Gestionar accesos», un popup marca qué
    documentos de SOLMED puede abrir cada asesora: los del expediente y cada
    documentación adicional, con la lista siempre al día. Lo no marcado se ve
    en la lista, pero no se abre, ni se reemplaza, ni se borra, ni se adjunta.
    """

    def setUp(self):
        from .accesos import BASE
        self.admin = self.persona('admin', 'Administradores')
        self.asesor = self.persona('asesor', 'Asesores')
        self.base = set(BASE)
        self.rut = DocumentoInterno.objects.create(tipo='RUT', archivo=archivo('rut.pdf'))
        self.estados = DocumentoInterno.objects.create(tipo='ESTADOS_FINANCIEROS', archivo=archivo('ef.pdf'))
        self.poliza = DocumentoInterno.objects.create(tipo='OTRO', descripcion='Póliza RC', archivo=archivo('poliza.pdf'))

    def accesos(self, *claves):
        from .models import AccesosAsesor
        AccesosAsesor.objects.update_or_create(usuario=self.asesor,
                                               defaults={'claves': sorted(self.base | set(claves))})

    def test_el_popup_ofrece_el_expediente_y_las_adicionales_de_hoy(self):
        from .accesos import TIPOS_DOCUMENTACION
        self.assertEqual([t for t, _ in TIPOS_DOCUMENTACION],
                         [t for t, _ in DocumentoInterno.TIPO_CHOICES if t != 'OTRO'],
                         "el popup debe ofrecer los mismos tipos del modelo")
        self.entrar(self.admin)
        url = reverse('gestion:accesos_persona', args=[self.asesor.pk])
        pagina = self.client.get(url)
        for _tipo, nombre in TIPOS_DOCUMENTACION:
            self.assertContains(pagina, nombre)
        self.assertContains(pagina, 'value="documentacion.adicional_poliza-rc"')
        self.assertContains(pagina, 'Documentación que puede abrir')
        self.assertEqual(pagina.context['n_docs'], 11)
        # Se actualiza solo: lo que se sube aparece y lo que se elimina se va.
        DocumentoInterno.objects.create(tipo='OTRO', descripcion='Habilitación ambiental', archivo=archivo('h.pdf'))
        self.poliza.delete()
        pagina = self.client.get(url)
        self.assertContains(pagina, 'value="documentacion.adicional_habilitacion-ambiental"')
        self.assertNotContains(pagina, 'adicional_poliza-rc')
        # Guardar: los documentos se conservan solo con el módulo abierto.
        self.client.post(url, {'claves': ['documentacion.ver', 'documentacion.doc_RUT',
                                          'documentacion.adicional_habilitacion-ambiental']})
        from .models import AccesosAsesor
        claves = AccesosAsesor.objects.get(usuario=self.asesor).claves
        self.assertIn('documentacion.doc_RUT', claves)
        self.assertIn('documentacion.adicional_habilitacion-ambiental', claves)
        self.client.post(url, {'claves': ['documentacion.doc_RUT']})
        self.assertNotIn('documentacion.doc_RUT', AccesosAsesor.objects.get(usuario=self.asesor).claves)

    def test_al_desplegar_la_asesora_no_abre_ninguno(self):
        """Decisión de Santiago: sin nada marcado hasta que un administrador lo marque."""
        self.entrar(self.asesor)
        r = self.client.get(reverse('gestion:documentacion'))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, self.rut.archivo.url)
        self.assertNotContains(r, self.poliza.archivo.url)
        self.assertContains(r, 'Póliza RC', msg_prefix="ve que existe")
        self.assertContains(r, 'Sin permiso')

    def test_solo_abre_lo_marcado_y_el_administrador_todo(self):
        self.accesos('documentacion.doc_RUT', 'documentacion.adicional_poliza-rc')
        self.entrar(self.asesor)
        r = self.client.get(reverse('gestion:documentacion'))
        self.assertContains(r, self.rut.archivo.url)
        self.assertContains(r, self.poliza.archivo.url)
        self.assertNotContains(r, self.estados.archivo.url)
        self.entrar(self.admin)
        r = self.client.get(reverse('gestion:documentacion'))
        for d in (self.rut, self.estados, self.poliza):
            self.assertContains(r, d.archivo.url)

    def test_lo_no_marcado_no_se_reemplaza_ni_se_borra(self):
        self.accesos('documentacion.doc_RUT')
        self.entrar(self.asesor)
        url = reverse('gestion:documentacion')
        self.client.post(url, {'tipo': 'ESTADOS_FINANCIEROS', 'archivo': archivo('otro.pdf'),
                               'fecha': '', 'entidad': '', 'descripcion': ''})
        self.assertTrue(DocumentoInterno.objects.filter(pk=self.estados.pk).exists(), "no lo reemplazó")
        self.client.post(reverse('gestion:eliminar_documento_interno', args=[self.estados.pk]))
        self.assertTrue(DocumentoInterno.objects.filter(pk=self.estados.pk).exists(), "no lo borró")
        self.client.post(reverse('gestion:eliminar_documento_interno', args=[self.rut.pk]))
        self.assertFalse(DocumentoInterno.objects.filter(pk=self.rut.pk).exists(), "lo marcado sí")

    def test_la_adicional_nueva_nace_oculta_salvo_para_quien_la_sube(self):
        from .accesos import puede_ver_documento_interno
        otra = self.persona('otra', 'Asesores')
        self.entrar(self.asesor)
        self.client.post(reverse('gestion:documentacion'), {
            'tipo': 'OTRO', 'archivo': archivo('nueva.pdf'), 'fecha': '', 'entidad': '',
            'descripcion': 'Plan de contingencia'})
        nueva = DocumentoInterno.objects.get(descripcion='Plan de contingencia')
        self.assertTrue(puede_ver_documento_interno(self.asesor, nueva), "quien la sube la conserva")
        self.assertFalse(puede_ver_documento_interno(otra, nueva), "las demás, hasta que se la marquen")
        # Reemplazarla por el mismo nombre conserva la marca.
        self.client.post(reverse('gestion:documentacion'), {
            'tipo': 'OTRO', 'archivo': archivo('nueva2.pdf'), 'fecha': '', 'entidad': '',
            'descripcion': 'Plan de contingencia'})
        nueva = DocumentoInterno.objects.get(descripcion='Plan de contingencia')
        self.asesor = type(self.asesor).objects.get(pk=self.asesor.pk)
        self.assertTrue(puede_ver_documento_interno(self.asesor, nueva))

    def test_al_eliminar_una_adicional_se_desmarca_de_todos(self):
        from .models import AccesosAsesor
        self.accesos('documentacion.adicional_poliza-rc')
        self.entrar(self.admin)
        self.client.post(reverse('gestion:eliminar_documento_interno', args=[self.poliza.pk]))
        self.assertNotIn('documentacion.adicional_poliza-rc', AccesosAsesor.objects.get(usuario=self.asesor).claves)

    def test_en_correos_solo_adjunta_lo_marcado(self):
        from .views import _catalogo_docs_solmed, _resolver_adjunto_correo
        self.accesos('documentacion.doc_RUT')
        tokens = {d['token'] for d in _catalogo_docs_solmed(self.asesor)}
        self.assertEqual(tokens, {f'solmed:{self.rut.pk}'})
        self.assertIsNone(_resolver_adjunto_correo(f'solmed:{self.estados.pk}', self.asesor))
        self.assertIsNotNone(_resolver_adjunto_correo(f'solmed:{self.rut.pk}', self.asesor))
        self.assertIsNotNone(_resolver_adjunto_correo(f'solmed:{self.estados.pk}', self.admin))


class ProveedoresPorAsesorTests(BaseCRM):
    """
    Nov-2026 (pedido de Santiago): en «Gestionar accesos», un popup marca qué
    proveedores de disposición final ve cada asesora y, de cada uno, qué tipos
    de documento abre. Solo recorta el módulo; en la operación se escoge
    cualquiera. Lo nuevo nace oculto, salvo para quien lo crea.
    """

    def setUp(self):
        from .accesos import BASE
        from .models import Dispositor, DocumentoDispositor
        self.Dispositor, self.Doc = Dispositor, DocumentoDispositor
        self.admin = self.persona('admin', 'Administradores')
        self.asesor = self.persona('asesor', 'Asesores')
        self.base = set(BASE)
        self.ecoplanta = Dispositor.objects.create(nombre='Ecoplanta SAS', tipo='PROVEEDOR')
        self.biogas = Dispositor.objects.create(nombre='Biogás del Norte', tipo='PROVEEDOR')
        self.rut = DocumentoDispositor.objects.create(dispositor=self.ecoplanta, tipo='RUT', archivo=archivo('rut.pdf'))
        self.licencia = DocumentoDispositor.objects.create(dispositor=self.ecoplanta, tipo='DOC_AMBIENTAL',
                                                           archivo=archivo('licencia.pdf'))

    def accesos(self, *claves):
        from .models import AccesosAsesor
        AccesosAsesor.objects.update_or_create(usuario=self.asesor,
                                               defaults={'claves': sorted(self.base | set(claves))})

    def test_solo_ve_los_proveedores_marcados(self):
        self.accesos('proveedores.p%d' % self.ecoplanta.pk)
        self.entrar(self.asesor)
        lista = self.client.get(reverse('gestion:lista_dispositores'))
        self.assertContains(lista, 'Ecoplanta SAS')
        self.assertNotContains(lista, 'Biogás del Norte')
        self.assertEqual(self.client.get(reverse('gestion:ficha_dispositor', args=[self.biogas.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:actualizar_dispositor', args=[self.biogas.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:ficha_dispositor', args=[self.ecoplanta.pk])).status_code, 200)
        # El administrador, todos.
        self.entrar(self.admin)
        lista = self.client.get(reverse('gestion:lista_dispositores'))
        self.assertContains(lista, 'Biogás del Norte')

    def test_de_cada_proveedor_abre_solo_los_documentos_marcados(self):
        e = self.ecoplanta.pk
        self.accesos(f'proveedores.p{e}', f'proveedores.p{e}_DOC_AMBIENTAL')
        self.entrar(self.asesor)
        ficha = self.client.get(reverse('gestion:ficha_dispositor', args=[e]))
        self.assertContains(ficha, self.licencia.archivo.url)
        self.assertNotContains(ficha, self.rut.archivo.url)
        self.assertContains(ficha, 'Sin permiso para abrirlo')
        # Ni lo reemplaza ni lo borra.
        self.client.post(reverse('gestion:ficha_dispositor', args=[e]), {'tipo': 'RUT', 'archivo': archivo('otro.pdf')})
        self.assertEqual(self.Doc.objects.filter(dispositor=self.ecoplanta, tipo='RUT').count(), 1)
        self.client.post(reverse('gestion:eliminar_documento_dispositor', args=[self.rut.pk]))
        self.assertTrue(self.Doc.objects.filter(pk=self.rut.pk).exists())
        self.client.post(reverse('gestion:eliminar_documento_dispositor', args=[self.licencia.pk]))
        self.assertFalse(self.Doc.objects.filter(pk=self.licencia.pk).exists(), "lo marcado sí")

    def test_sin_el_proveedor_sus_documentos_no_valen(self):
        from .accesos import normalizar
        e = self.ecoplanta.pk
        self.assertNotIn(f'proveedores.p{e}_RUT', normalizar({'proveedores.ver', f'proveedores.p{e}_RUT'}))
        self.assertEqual(normalizar({f'proveedores.p{e}', f'proveedores.p{e}_RUT'}), set(),
                         "sin el módulo, ningún proveedor")

    def test_el_proveedor_nuevo_nace_oculto_salvo_para_quien_lo_crea(self):
        from .accesos import puede_ver_documento_proveedor, puede_ver_proveedor
        otra = self.persona('otra', 'Asesores')
        self.entrar(self.asesor)
        self.client.post(reverse('gestion:crear_dispositor'), {'nombre': 'Planta Nueva', 'descripcion': '', 'activo': 'on'})
        nuevo = self.Dispositor.objects.get(nombre='Planta Nueva')
        self.asesor = type(self.asesor).objects.get(pk=self.asesor.pk)
        self.assertTrue(puede_ver_proveedor(self.asesor, nuevo.pk))
        self.assertTrue(puede_ver_documento_proveedor(self.asesor, nuevo.pk, 'RUT'))
        self.assertFalse(puede_ver_proveedor(otra, nuevo.pk))

    def test_en_correos_solo_adjunta_lo_marcado(self):
        from .views import _resolver_adjunto_correo
        e = self.ecoplanta.pk
        self.accesos(f'proveedores.p{e}', f'proveedores.p{e}_RUT')
        self.assertIsNotNone(_resolver_adjunto_correo(f'proveedor:{self.rut.pk}', self.asesor))
        self.assertIsNone(_resolver_adjunto_correo(f'proveedor:{self.licencia.pk}', self.asesor))
        self.assertIsNotNone(_resolver_adjunto_correo(f'proveedor:{self.licencia.pk}', self.admin))

    def test_el_popup_lista_los_proveedores_de_hoy_y_guarda(self):
        self.entrar(self.admin)
        url = reverse('gestion:accesos_persona', args=[self.asesor.pk])
        pagina = self.client.get(url)
        self.assertContains(pagina, 'Proveedores de disposición final que puede ver')
        self.assertContains(pagina, f'value="proveedores.p{self.biogas.pk}"')
        self.assertContains(pagina, f'value="proveedores.p{self.ecoplanta.pk}_DOC_AMBIENTAL"')
        nuevo = self.Dispositor.objects.create(nombre='Recién llegado', tipo='PROVEEDOR')
        self.assertContains(self.client.get(url), f'value="proveedores.p{nuevo.pk}"', msg_prefix="se actualiza solo")
        e = self.ecoplanta.pk
        self.client.post(url, {'claves': ['proveedores.ver', f'proveedores.p{e}', f'proveedores.p{e}_RUT',
                                          f'proveedores.p{self.biogas.pk}_RUT']})
        from .models import AccesosAsesor
        claves = AccesosAsesor.objects.get(usuario=self.asesor).claves
        self.assertIn(f'proveedores.p{e}_RUT', claves)
        self.assertNotIn(f'proveedores.p{self.biogas.pk}_RUT', claves, "sin marcar el proveedor no vale")

    def test_la_migracion_le_marca_todo_a_quien_ya_los_veia(self):
        import importlib
        from django.apps import apps as registro_apps
        from .models import AccesosAsesor
        migracion = importlib.import_module('gestion.migrations.0106_proveedores_por_asesor')
        sin_modulo = self.persona('sin', 'Asesores')
        AccesosAsesor.objects.create(usuario=sin_modulo, claves=['ordenes.ver'])
        migracion.marcar_todo(registro_apps, None)
        claves = set(AccesosAsesor.objects.get(usuario=self.asesor).claves)
        self.assertTrue({f'proveedores.p{self.ecoplanta.pk}', f'proveedores.p{self.biogas.pk}_DOC_AMBIENTAL'} <= claves,
                        "la que tenía lo de siempre conserva todos")
        self.assertEqual(AccesosAsesor.objects.get(usuario=sin_modulo).claves, ['ordenes.ver'])


class VehiculosPorAsesorTests(BaseCRM):
    """
    Nov-2026 (pedido de Santiago, igual que los proveedores): en «Gestionar
    accesos», un popup marca qué vehículos ve cada asesora y, de cada uno, qué
    papeles abre. Solo recorta el módulo Vehículos; en la operación se usa
    cualquiera. Uno nuevo nace oculto, salvo para quien lo crea.
    """

    def setUp(self):
        from .accesos import BASE
        self.admin = self.persona('admin', 'Administradores')
        self.asesor = self.persona('asesor', 'Asesores')
        self.base = set(BASE)
        self.uno = Vehiculo.objects.create(placa='ZZZ101', marca='Chevrolet', modelo='NHR', capacidad='3 toneladas')
        self.dos = Vehiculo.objects.create(placa='ZZZ202', marca='Hino', modelo='300', capacidad='3 toneladas')
        for campo in ('archivo_soat', 'archivo_tecnomecanica', 'archivo_tarjeta'):
            getattr(self.uno, campo).save(f'{campo}.pdf', archivo(f'{campo}.pdf'), save=False)
        self.uno.save()

    def accesos(self, *claves):
        from .models import AccesosAsesor
        AccesosAsesor.objects.update_or_create(usuario=self.asesor,
                                               defaults={'claves': sorted(self.base | set(claves))})

    def test_solo_ve_los_vehiculos_marcados(self):
        self.accesos(f'vehiculos.v{self.uno.pk}')
        self.entrar(self.asesor)
        lista = self.client.get(reverse('gestion:lista_vehiculos'))
        self.assertContains(lista, 'ZZZ101')
        self.assertNotContains(lista, 'ZZZ202')
        for nombre in ('gestion:detalle_vehiculo', 'gestion:actualizar_vehiculo'):
            self.assertEqual(self.client.get(reverse(nombre, args=[self.dos.pk])).status_code, 404)
            self.assertEqual(self.client.get(reverse(nombre, args=[self.uno.pk])).status_code, 200)
        self.entrar(self.admin)
        self.assertContains(self.client.get(reverse('gestion:lista_vehiculos')), 'ZZZ202')

    def test_de_cada_vehiculo_abre_solo_los_papeles_marcados(self):
        u = self.uno.pk
        self.accesos(f'vehiculos.v{u}', f'vehiculos.v{u}_SOAT')
        self.entrar(self.asesor)
        hoja = self.client.get(reverse('gestion:detalle_vehiculo', args=[u]))
        self.assertContains(hoja, self.uno.archivo_soat.url)
        self.assertNotContains(hoja, self.uno.archivo_tarjeta.url)
        self.assertContains(hoja, 'Sin permiso')
        # Al editar, el papel no marcado ni se ve ni se reemplaza.
        form = self.client.get(reverse('gestion:actualizar_vehiculo', args=[u])).context['form']
        self.assertIn('archivo_soat', form.fields)
        self.assertNotIn('archivo_tarjeta', form.fields)
        self.assertNotIn('archivo_tecnomecanica', form.fields)

    def test_el_vehiculo_nuevo_nace_oculto_salvo_para_quien_lo_crea(self):
        from .accesos import puede_ver_documento_vehiculo, puede_ver_vehiculo
        from .forms import VehiculoForm
        otra = self.persona('otra', 'Asesores')
        self.entrar(self.asesor)
        datos = {'placa': 'ZZZ303', 'marca': 'Isuzu', 'modelo': 'NPR', 'capacidad': '2 toneladas',
                 'estado': 'OPERATIVO'}
        for nombre, campo in VehiculoForm().fields.items():
            if nombre not in datos and campo.required and getattr(campo, 'choices', None):
                datos[nombre] = [v for v, _ in campo.choices if v][0]
        self.client.post(reverse('gestion:crear_vehiculo'), datos)
        nuevo = Vehiculo.objects.get(placa='ZZZ303')
        self.asesor = type(self.asesor).objects.get(pk=self.asesor.pk)
        self.assertTrue(puede_ver_vehiculo(self.asesor, nuevo.pk))
        self.assertTrue(puede_ver_documento_vehiculo(self.asesor, nuevo.pk, 'SOAT'))
        self.assertFalse(puede_ver_vehiculo(otra, nuevo.pk))

    def test_en_correos_solo_adjunta_lo_marcado(self):
        from .views import _resolver_adjunto_correo
        u = self.uno.pk
        self.accesos(f'vehiculos.v{u}', f'vehiculos.v{u}_SOAT')
        self.assertIsNotNone(_resolver_adjunto_correo(f'vehiculo:{u}:soat', self.asesor))
        self.assertIsNone(_resolver_adjunto_correo(f'vehiculo:{u}:tarjeta', self.asesor))
        self.assertIsNotNone(_resolver_adjunto_correo(f'vehiculo:{u}:tarjeta', self.admin))

    def test_el_popup_lista_la_flota_de_hoy_y_guarda(self):
        self.entrar(self.admin)
        url = reverse('gestion:accesos_persona', args=[self.asesor.pk])
        pagina = self.client.get(url)
        self.assertContains(pagina, 'Vehículos que puede ver')
        self.assertContains(pagina, f'value="vehiculos.v{self.dos.pk}"')
        self.assertContains(pagina, f'value="vehiculos.v{self.uno.pk}_TARJETA"')
        u = self.uno.pk
        self.client.post(url, {'claves': ['vehiculos.ver', f'vehiculos.v{u}', f'vehiculos.v{u}_SOAT',
                                          f'vehiculos.v{self.dos.pk}_SOAT']})
        from .models import AccesosAsesor
        claves = AccesosAsesor.objects.get(usuario=self.asesor).claves
        self.assertIn(f'vehiculos.v{u}_SOAT', claves)
        self.assertNotIn(f'vehiculos.v{self.dos.pk}_SOAT', claves, "sin marcar el vehículo no vale")

    def test_la_migracion_le_marca_todo_a_quien_ya_los_veia(self):
        import importlib
        from django.apps import apps as registro_apps
        from .models import AccesosAsesor
        migracion = importlib.import_module('gestion.migrations.0107_vehiculos_por_asesor')
        migracion.marcar_todo(registro_apps, None)
        claves = set(AccesosAsesor.objects.get(usuario=self.asesor).claves)
        self.assertTrue({f'vehiculos.v{self.uno.pk}', f'vehiculos.v{self.dos.pk}_TARJETA'} <= claves)


class ServiciosRealizadosExcelTests(BaseCRM):
    """
    Nov-2026 (pedido de la clienta): desde la lista de Órdenes, un Excel con
    los servicios ya prestados: orden, cliente, fecha, placa, residuo,
    cantidad conciliada, dispositor y la fecha de la disposición solo si se
    hizo otro día. Solo administradores; respeta los filtros de la lista.
    """

    def setUp(self):
        from .models import Dispositor
        self.admin = self.persona('admin', 'Administradores')
        self.asesor = self.persona('asesor', 'Asesores')
        self.conductor = self.persona('conductor1', 'Conductores', 'Carlos', 'Pérez')
        self.con_ss(self.conductor)
        self.cli = self.cliente()
        self.gestor = Dispositor.objects.create(nombre='Gestor Ambiental S.A.')
        self.hoy = timezone.localdate()

    def prestado(self, dias_atras, residuo='Lodos', cantidad='', placa='WHB123'):
        programacion = self.programacion(
            cliente=self.cli, conductor=self.conductor, vehiculo=self.vehiculo(placa),
            fecha=self.hoy - datetime.timedelta(days=dias_atras),
            transporte_tipo=residuo, transporte_cantidad=cantidad)
        orden = programacion.convertir_en_orden(self.asesor)
        orden.recorridos.update(estado='COMPLETADO',
                                fecha_recorrido=self.hoy - datetime.timedelta(days=dias_atras))
        return orden

    def filas(self, **filtros):
        from openpyxl import load_workbook
        self.entrar(self.admin)
        r = self.client.get(reverse('gestion:servicios_realizados_excel'), filtros)
        self.assertEqual(r.status_code, 200)
        self.assertIn('servicios-realizados-', r['Content-Disposition'])
        hoja = load_workbook(io.BytesIO(r.content)).active
        return [list(f) for f in hoja.iter_rows(values_only=True)]

    def test_las_columnas_y_los_datos_de_cada_servicio(self):
        orden = self.prestado(5, residuo='Lodos de trampa de grasa', cantidad='3,5')
        orden.registrar_disposicion('MANUAL', self.hoy - datetime.timedelta(days=3),
                                    dispositor=self.gestor)
        filas = self.filas()
        self.assertEqual(filas[0][:7], ['# Orden', 'Cliente', 'Fecha del servicio', 'Placa',
                                        'Nombre del residuo', 'Conciliación cantidad', 'Dispositor'])
        self.assertTrue(filas[0][7].startswith('Fecha de la disposición'))
        fila = filas[1]
        self.assertEqual(fila[0], orden.numero_orden)
        self.assertEqual(fila[1], self.cli.nombre)
        self.assertEqual(fila[2].date(), self.hoy - datetime.timedelta(days=5))
        self.assertEqual(fila[3], 'WHB123')
        self.assertEqual(fila[4], 'Lodos de trampa de grasa')
        self.assertEqual(fila[5], 3.5)
        self.assertEqual(fila[6], 'Gestor Ambiental S.A.')
        self.assertEqual(fila[7].date(), self.hoy - datetime.timedelta(days=3))

    def test_la_fecha_de_disposicion_va_vacia_si_fue_el_mismo_dia(self):
        orden = self.prestado(2)
        orden.registrar_disposicion('MANUAL', self.hoy - datetime.timedelta(days=2),
                                    dispositor=self.gestor)
        fila = self.filas()[1]
        self.assertEqual(fila[6], 'Gestor Ambiental S.A.')
        self.assertIsNone(fila[7])

    def test_sin_conciliar_ni_disponer_salen_las_celdas_vacias(self):
        self.prestado(2, cantidad='')
        fila = self.filas()[1]
        self.assertIn(fila[5], (None, ''))
        self.assertIn(fila[6], (None, ''))
        self.assertIsNone(fila[7])

    def test_dos_camiones_en_la_misma_orden_salen_juntos(self):
        from .models import Recorrido
        orden = self.prestado(2)
        Recorrido.objects.create(orden=orden, vehiculo=self.vehiculo('ZZZ999'),
                                 conductor=self.conductor, estado='COMPLETADO',
                                 fecha_recorrido=self.hoy - datetime.timedelta(days=2))
        filas = self.filas()
        self.assertEqual(len(filas), 2, "una sola fila por orden")
        self.assertEqual(filas[1][3], 'WHB123, ZZZ999')

    def test_solo_servicios_prestados(self):
        prestada = self.prestado(4)
        sin_prestar = self.prestado(1)
        sin_prestar.recorridos.update(estado='PROGRAMADO')
        cancelada = self.prestado(3)
        type(cancelada).objects.filter(pk=cancelada.pk).update(estado_orden='CANCELADA')
        numeros = [f[0] for f in self.filas()[1:]]
        self.assertEqual(numeros, [prestada.numero_orden])

    def test_respeta_los_filtros_de_la_lista(self):
        vieja = self.prestado(40)
        nueva = self.prestado(2)
        desde = (self.hoy - datetime.timedelta(days=10)).isoformat()
        self.assertEqual([f[0] for f in self.filas(desde=desde)[1:]], [nueva.numero_orden])
        self.assertEqual([f[0] for f in self.filas(q=str(vieja.numero_orden))[1:]],
                         [vieja.numero_orden])
        type(vieja).objects.filter(pk=vieja.pk).update(estado_disposicion='PENDIENTE')
        self.assertEqual([f[0] for f in self.filas(disposicion='SIN_DISPONER')[1:]],
                         [vieja.numero_orden])

    def test_solo_administradores(self):
        from .models import AccesosAsesor
        from .accesos import TODAS
        self.prestado(2)
        AccesosAsesor.objects.update_or_create(usuario=self.asesor, defaults={'claves': sorted(TODAS)})
        self.entrar(self.asesor)
        url = reverse('gestion:servicios_realizados_excel')
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.assertNotContains(self.client.get(reverse('gestion:lista_ordenes')), url)
        self.entrar(self.admin)
        lista = self.client.get(reverse('gestion:lista_ordenes'), {'q': 'Norte'})
        self.assertContains(lista, url + '?q=Norte')


class AccesosDeAsesorTests(BaseCRM):
    """
    «Gestionar accesos» (nov-2026, pedido de Santiago): un administrador marca
    con casillas lo que cada ASESOR puede hacer (gestion/accesos.py). Sin
    registro, el asesor tiene lo de siempre; se le puede recortar y también
    abrir módulos de administradores. A los demás roles no les cambia nada.
    """

    def setUp(self):
        self.__dict__.update(self.servicio_completo())
        self.admin = self.persona('admin', 'Administradores')
        self.talento = self.persona('talento', 'Talento Humano')

    def accesos(self, claves, persona=None):
        from .models import AccesosAsesor
        AccesosAsesor.objects.update_or_create(
            usuario=persona or self.asesor, defaults={'claves': sorted(claves)})

    def estado(self, nombre_url, *args):
        return self.client.get(reverse(nombre_url, args=args)).status_code

    def test_sin_registro_el_asesor_tiene_lo_de_siempre(self):
        from .accesos import BASE, TODAS, accesos_de
        self.assertEqual(accesos_de(self.asesor), BASE)
        self.assertEqual(accesos_de(self.admin), TODAS)
        self.assertEqual(accesos_de(self.conductor), frozenset())
        self.entrar(self.asesor)
        self.assertEqual(self.estado('gestion:lista_ordenes'), 200)
        self.assertEqual(self.estado('gestion:detalle_orden', self.orden.pk), 200)
        self.assertEqual(self.estado('gestion:lista_personal'), 200)
        # Lo de administradores sigue cerrado hasta que se abra.
        self.assertEqual(self.estado('planes:plan_dia'), 403)
        self.assertEqual(self.estado('gestion:dashboard'), 403)
        # Nov-2026: la comercial ve y preliquida de base; facturar sigue cerrado.
        self.assertEqual(self.estado('gestion:lista_facturas'), 200)
        self.assertEqual(self.estado('gestion:crear_factura'), 200)
        self.assertEqual(self.estado('gestion:registrar_pago', self.orden.pk), 403)
        menu = self.client.get(reverse('gestion:lista_ordenes'))
        self.assertContains(menu, 'Órdenes de servicio')
        self.assertNotContains(menu, 'Plan de trabajo')
        self.assertContains(menu, 'Facturación')

    def test_quitar_ver_cierra_la_pantalla_el_menu_y_cambia_su_casa(self):
        from .accesos import BASE
        self.accesos(BASE - {'ordenes.ver', 'ordenes.editar', 'ordenes.conciliar', 'ordenes.anular_firma'})
        self.entrar(self.asesor)
        self.assertEqual(self.estado('gestion:lista_ordenes'), 403)
        self.assertEqual(self.estado('gestion:detalle_orden', self.orden.pk), 403)
        self.assertEqual(self.estado('gestion:acta_pdf', self.recorrido.pk), 403)
        self.assertEqual(self.estado('gestion:conciliaciones'), 403)
        self.assertEqual(self.estado('gestion:feed_calendario'), 200)
        menu = self.client.get(reverse('gestion:lista_programaciones'))
        self.assertNotContains(menu, 'Órdenes de servicio')
        self.assertContains(menu, 'Programación')
        # Su casa ya no son las órdenes: la primera pantalla que sí puede abrir.
        self.assertRedirects(self.client.get(reverse('gestion:dashboard_redirect')),
                             reverse('gestion:lista_programaciones'))
        # Sin NINGÚN acceso, aterriza en «sin acceso», no en un 403.
        self.accesos([])
        self.assertRedirects(self.client.get(reverse('gestion:dashboard_redirect')),
                             reverse('gestion:sin_acceso'))

    def test_solo_ver_sin_editar(self):
        from .accesos import BASE
        self.accesos(BASE - {'ordenes.editar', 'ordenes.anular_firma', 'clientes.editar'})
        self.entrar(self.asesor)
        expediente = self.client.get(reverse('gestion:detalle_orden', args=[self.orden.pk]))
        self.assertEqual(expediente.status_code, 200)
        self.assertNotContains(expediente, 'Editar orden / recorrido')
        self.assertEqual(self.estado('gestion:actualizar_orden', self.orden.pk), 403)
        # El POST del expediente (soportes, fotos) exige editar.
        self.assertEqual(self.client.post(reverse('gestion:detalle_orden', args=[self.orden.pk]), {}).status_code, 403)
        # El acta: ver el QR sí; llenarla no.
        self.assertEqual(self.estado('gestion:manifiesto_qr', self.recorrido.pk), 200)
        self.assertEqual(self.client.get(reverse('gestion:firmar_manifiesto', args=[self.recorrido.pk])).status_code, 302)
        lista = self.client.get(reverse('gestion:lista_clientes'))
        self.assertEqual(lista.status_code, 200)
        self.assertNotContains(lista, 'Añadir Nuevo Cliente')
        self.assertEqual(self.estado('gestion:crear_cliente'), 403)

    def test_abrirle_un_modulo_de_administradores(self):
        from .accesos import BASE
        self.accesos((BASE - {'facturacion.preliquidar'}) | {'plan.ver', 'facturacion.ver', 'disposiciones.ver'})
        self.entrar(self.asesor)
        self.assertEqual(self.estado('planes:plan_dia'), 200)
        self.assertEqual(self.estado('planes:historial'), 200)
        self.assertEqual(self.estado('gestion:lista_facturas'), 200)
        self.assertEqual(self.estado('gestion:trazabilidad_disposiciones'), 200)
        self.assertEqual(self.estado('gestion:dashboard'), 403)
        menu = self.client.get(reverse('gestion:lista_ordenes'))
        self.assertContains(menu, 'Plan de trabajo')
        self.assertContains(menu, 'Facturación')
        self.assertNotContains(menu, 'Tablero')
        # Ver no es editar: el POST del plan se bloquea y sus controles no salen.
        plan = self.client.get(reverse('planes:plan_dia'))
        self.assertNotContains(plan, 'submit_asignacion')
        self.assertEqual(self.client.post(reverse('planes:plan_dia'), {}).status_code, 403)
        self.assertEqual(self.estado('gestion:crear_factura'), 403)
        self.accesos(BASE | {'plan.ver', 'plan.editar'})
        self.assertNotEqual(self.client.post(reverse('planes:plan_dia'),
                                             {'fecha': timezone.localdate().isoformat()}).status_code, 403)
        self.assertContains(self.client.get(reverse('planes:plan_dia')), 'submit_asignacion')

    def test_proveedores_y_fotos_se_abren_por_separado(self):
        """
        Nov-2026: en «Gestionar accesos», los dos tipos de proveedor y las dos
        pantallas de fotos tienen casillas aparte; el menú muestra solo lo marcado.
        """
        from .accesos import BASE
        self.assertTrue({'proveedores.ver', 'otros_proveedores.ver', 'fotos.ver', 'fotos_servicios.ver'} <= BASE,
                        "de base, la asesora sigue viendo todo como antes")
        # Solo disposición final y solo fotos de ayudantes.
        self.accesos(BASE - {'otros_proveedores.ver', 'otros_proveedores.editar', 'fotos_servicios.ver'})
        self.entrar(self.asesor)
        self.assertEqual(self.estado('gestion:lista_dispositores'), 200)
        self.assertEqual(self.estado('gestion:lista_proveedores'), 403)
        self.assertEqual(self.estado('gestion:crear_proveedor'), 403)
        self.assertEqual(self.estado('gestion:fotos_ayudantes'), 200)
        self.assertEqual(self.estado('gestion:fotos_servicios'), 403)
        menu = self.client.get(reverse('gestion:lista_ordenes')).content.decode()
        self.assertIn(f'href="{reverse("gestion:lista_dispositores")}"', menu)
        self.assertNotIn(f'href="{reverse("gestion:lista_proveedores")}"', menu)
        self.assertIn(f'href="{reverse("gestion:fotos_ayudantes")}"', menu)
        self.assertNotIn(f'href="{reverse("gestion:fotos_servicios")}"', menu)
        # Al revés: solo otros proveedores y solo fotos de servicios.
        self.accesos(BASE - {'proveedores.ver', 'proveedores.editar', 'fotos.ver'})
        self.assertEqual(self.estado('gestion:lista_dispositores'), 403)
        self.assertEqual(self.estado('gestion:lista_proveedores'), 200)
        self.assertEqual(self.estado('gestion:fotos_ayudantes'), 403)
        self.assertEqual(self.estado('gestion:fotos_servicios'), 200)
        menu = self.client.get(reverse('gestion:lista_ordenes')).content.decode()
        self.assertNotIn(f'href="{reverse("gestion:lista_dispositores")}"', menu)
        self.assertIn(f'href="{reverse("gestion:lista_proveedores")}"', menu)
        # Ver sin editar: entra a la lista de otros proveedores pero no crea.
        self.accesos(BASE - {'otros_proveedores.editar'})
        self.assertEqual(self.estado('gestion:lista_proveedores'), 200)
        self.assertEqual(self.estado('gestion:crear_proveedor'), 403)
        self.assertNotContains(self.client.get(reverse('gestion:lista_proveedores')), reverse('gestion:crear_proveedor'))
        # Las casillas nuevas salen en «Gestionar accesos».
        self.entrar(self.admin)
        pagina = self.client.get(reverse('gestion:accesos_persona', args=[self.asesor.pk]))
        for texto in ('Proveedores de disposición final', 'Otros proveedores', 'Fotos de ayudantes', 'Fotos de servicios'):
            self.assertContains(pagina, texto)

    def test_la_migracion_le_marca_la_parte_nueva_a_quien_ya_tenia_el_acceso(self):
        import importlib
        from django.apps import apps as registro
        from .models import AccesosAsesor
        migracion = importlib.import_module('gestion.migrations.0105_accesos_separados')
        self.accesos({'proveedores.ver', 'proveedores.editar', 'fotos.ver', 'ordenes.ver'})
        migracion.separar(registro, None)
        claves = set(AccesosAsesor.objects.get(usuario=self.asesor).claves)
        self.assertTrue({'otros_proveedores.ver', 'otros_proveedores.editar', 'fotos_servicios.ver'} <= claves)
        self.assertNotIn('otros_proveedores.eliminar', claves, "no gana lo que no tenía")

    def test_los_documentos_del_personal_se_abren_por_tipo(self):
        """
        Nov-2026: «Ver los documentos» con sus tipos en un popup. Sin la casilla
        (de base nadie la tiene), la asesora ve el estado pero no abre el archivo.
        """
        from .accesos import BASE, TIPOS_DOCUMENTO_PERSONAL, normalizar, puede_ver_documento
        self.assertEqual([t for t, _ in TIPOS_DOCUMENTO_PERSONAL], [t for t, _ in DocumentoPersonal.TIPO_CHOICES],
                         "el popup debe ofrecer los mismos tipos del modelo")
        self.assertNotIn('personal.documentos', BASE, "al desplegar, ninguna asesora tiene tipos marcados")
        # Sin «Ver los documentos», los tipos sueltos no valen.
        self.assertNotIn('personal.documento_CEDULA', normalizar({'personal.ver', 'personal.documento_CEDULA'}))
        persona = self.conductor
        cedula = DocumentoPersonal.objects.create(usuario=persona, tipo='CEDULA', archivo=archivo('cedula.pdf'))
        ss = self.con_ss(persona)
        url_ficha = reverse('gestion:ficha_persona', args=[persona.pk])
        # De base: ve que están cargados, pero no los abre.
        self.entrar(self.asesor)
        ficha = self.client.get(url_ficha)
        self.assertEqual(ficha.status_code, 200)
        self.assertContains(ficha, 'Cargado')
        self.assertNotContains(ficha, cedula.archivo.url)
        self.assertNotContains(ficha, ss.archivo.url)
        self.assertContains(ficha, 'Sin permiso para abrirlo')
        self.assertNotContains(self.client.get(reverse('gestion:historial_seguridad_social', args=[persona.pk])), ss.archivo.url)
        # Ni subir ni borrar un tipo que no puede abrir, aunque tenga «Crear y editar».
        self.client.post(reverse('gestion:eliminar_documento_personal', args=[cedula.pk]))
        self.assertTrue(DocumentoPersonal.objects.filter(pk=cedula.pk).exists())
        self.client.post(url_ficha, {'tipo': 'LICENCIA', 'archivo': archivo('licencia.pdf')})
        self.assertFalse(DocumentoPersonal.objects.filter(usuario=persona, tipo='LICENCIA').exists())
        # Con la cédula marcada: abre la cédula y no la seguridad social.
        self.accesos(BASE | {'personal.documentos', 'personal.documento_CEDULA'})
        self.assertTrue(puede_ver_documento(self.asesor, 'CEDULA'))
        self.assertFalse(puede_ver_documento(self.asesor, 'SEGURIDAD_SOCIAL'))
        ficha = self.client.get(url_ficha)
        self.assertContains(ficha, cedula.archivo.url)
        self.assertNotContains(ficha, ss.archivo.url)
        # Administradores y Talento Humano, como siempre.
        for quien in (self.admin, self.talento):
            with self.subTest(quien=quien.username):
                self.entrar(quien)
                ficha = self.client.get(url_ficha)
                self.assertContains(ficha, cedula.archivo.url)
                self.assertContains(ficha, ss.archivo.url)
        # «Gestionar accesos» trae la casilla y el popup con los siete tipos.
        self.entrar(self.admin)
        pagina = self.client.get(reverse('gestion:accesos_persona', args=[self.asesor.pk]))
        self.assertContains(pagina, 'Ver los documentos')
        self.assertContains(pagina, 'id="ga-tipos"')
        self.assertContains(pagina, '1 de 7')
        for _tipo, nombre in TIPOS_DOCUMENTO_PERSONAL:
            self.assertContains(pagina, nombre)
        # Guardar: los tipos se conservan solo con la casilla madre.
        self.client.post(reverse('gestion:accesos_persona', args=[self.asesor.pk]),
                         {'claves': ['personal.ver', 'personal.documento_ARL']})
        from .models import AccesosAsesor
        self.assertNotIn('personal.documento_ARL', AccesosAsesor.objects.get(usuario=self.asesor).claves)

    def test_gestionar_accesos_es_solo_de_administradores_y_solo_sobre_asesores(self):
        url = reverse('gestion:accesos_persona', args=[self.asesor.pk])
        self.entrar(self.asesor)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.entrar(self.talento)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.entrar(self.admin)
        pagina = self.client.get(url)
        self.assertEqual(pagina.status_code, 200)
        self.assertContains(pagina, 'Gestionar accesos')
        self.assertContains(pagina, 'value="ordenes.ver" checked')
        self.assertContains(pagina, 'value="plan.ver" ')
        self.assertNotContains(pagina, 'value="plan.ver" checked')
        # Sobre un conductor o un administrador no aplica: vuelve a la ficha con aviso.
        for persona in (self.conductor, self.admin):
            respuesta = self.client.get(reverse('gestion:accesos_persona', args=[persona.pk]), follow=True)
            self.assertRedirects(respuesta, reverse('gestion:ficha_persona', args=[persona.pk]))
            self.assertContains(respuesta, 'solo para el rol Asesores')
        # El botón solo sale en la ficha de un asesor, y solo al administrador.
        self.assertContains(self.client.get(reverse('gestion:ficha_persona', args=[self.asesor.pk])), 'Gestionar accesos')
        self.assertNotContains(self.client.get(reverse('gestion:ficha_persona', args=[self.conductor.pk])), 'Gestionar accesos')
        self.entrar(self.asesor)
        self.assertNotContains(self.client.get(reverse('gestion:ficha_persona', args=[self.asesor.pk])), 'Gestionar accesos')

    def test_guardar_completa_el_ver_y_deja_rastro(self):
        from .models import AccesosAsesor
        self.entrar(self.admin)
        url = reverse('gestion:accesos_persona', args=[self.asesor.pk])
        respuesta = self.client.post(url, {'claves': ['clientes.editar', 'ordenes.ver', 'no.existe']}, follow=True)
        self.assertRedirects(respuesta, reverse('gestion:ficha_persona', args=[self.asesor.pk]))
        registro = AccesosAsesor.objects.get(usuario=self.asesor)
        self.assertEqual(registro.claves, ['clientes.editar', 'clientes.ver', 'ordenes.ver'])
        self.assertEqual(registro.actualizado_por, self.admin)
        self.assertContains(respuesta, 'personalizados')
        self.entrar(self.asesor)
        self.assertEqual(self.estado('gestion:lista_clientes'), 200)
        self.assertEqual(self.estado('gestion:lista_personal'), 403)
        self.assertEqual(self.estado('gestion:lista_programaciones'), 403)

    def test_a_los_administradores_y_a_los_demas_roles_no_les_cambia_nada(self):
        from .accesos import TODAS, accesos_de
        # Un administrador que además esté en Asesores con casillas: hace todo igual.
        self.admin.groups.add(Group.objects.get(name='Asesores'))
        self.accesos([], persona=self.admin)
        self.assertEqual(accesos_de(self.admin), TODAS)
        self.entrar(self.admin)
        for nombre in ('gestion:lista_ordenes', 'planes:plan_dia', 'gestion:lista_facturas', 'gestion:dashboard'):
            with self.subTest(url=nombre):
                self.assertEqual(self.estado(nombre), 200)
        # Talento Humano sigue con su módulo y nada más.
        self.entrar(self.talento)
        self.assertEqual(self.estado('gestion:lista_personal'), 200)
        self.assertContains(self.client.get(reverse('gestion:lista_personal')), 'Nueva persona')
        self.assertEqual(self.estado('gestion:crear_persona'), 200)
        self.assertEqual(self.estado('gestion:lista_ordenes'), 403)
        # El conductor, igual que siempre.
        self.entrar(self.conductor)
        self.assertEqual(self.estado('gestion:dashboard_conductor'), 200)
        self.assertEqual(self.estado('gestion:lista_ordenes'), 403)

    def test_la_cartera_sigue_aplicando_aunque_tenga_la_casilla(self):
        from .accesos import BASE
        self.accesos(BASE)
        ajeno = self.cliente('Lácteos del Valle', identificacion='800111222-3')
        ajeno.asesoras.remove(self.asesor)
        self.entrar(self.asesor)
        self.assertEqual(self.estado('gestion:ficha_cliente', ajeno.pk), 404)
        self.assertEqual(self.estado('gestion:ficha_cliente', self.cli.pk), 200)


# ============================================================
#  Talento humano › Reglamento interno
# ============================================================

class ReglamentoInternoTests(BaseCRM):
    """
    Nov-2026 (Santiago): el Reglamento Interno de Trabajo para leer dentro del
    sistema y la planilla con la fecha en que firmó cada trabajador. Dic-2026:
    la firma se recoge con el dedo y al trabajador le llega su copia. Lo ve
    quien entra a Personal.
    """

    def setUp(self):
        self.admin = self.persona('jefa', 'Administradores', 'Nancy', 'Sandoval')
        self.talento = self.persona('talento', 'Talento Humano')
        self.conductor = self.persona('chofer', 'Conductores')
        self.url = reverse('gestion:reglamento_interno')

    def test_el_reglamento_se_lee_completo_con_su_indice(self):
        self.entrar(self.talento)
        pagina = self.client.get(self.url)
        self.assertEqual(pagina.status_code, 200)
        for trozo in ('Talento humano', 'Reglamento interno',        # el menú lateral
                      'id="preambulo"', 'id="cap-1"', 'id="cap-30"', 'id="art-1"', 'id="art-100"',
                      'Capítulo XXX', 'Publicación, derogatoria y vigencia', 'GUSTAVO ADOLFO ALARCÓN GARZÓN'):
            self.assertContains(pagina, trozo)
        # El documento original se descarga desde el sistema.
        pdf = self.client.get(reverse('gestion:reglamento_interno_pdf'))
        self.assertEqual((pdf.status_code, pdf['Content-Type']), (200, 'application/pdf'))
        b''.join(pdf.streaming_content)

    def test_la_planilla_trae_la_fecha_de_cada_trabajador_y_la_firma_vacia(self):
        from .models import FirmaReglamento
        self.assertEqual(FirmaReglamento.objects.count(), 23)
        self.assertEqual(FirmaReglamento.objects.filter(fecha_firma__isnull=False).count(), 22)
        self.assertFalse(FirmaReglamento.objects.exclude(firma='').exclude(firma__isnull=True).exists())
        anuar = FirmaReglamento.objects.get(nombre__startswith='Anuar')
        self.assertEqual((anuar.rol, anuar.fecha_firma), ('Ayudantes', datetime.date(2026, 10, 4)))
        self.entrar(self.admin)
        pagina = self.client.get(self.url, {'ver': 'firmas'})
        self.assertEqual(pagina.context['resumen'], {'total': 23, 'firmaron': 22, 'pendientes': 1, 'pct': 96, 'con_firma': 0})
        self.assertContains(pagina, '04/10/2026')
        self.assertContains(pagina, 'Jose Leonidas Hoyos Martinez')
        self.assertContains(pagina, 'Incapacitado: aún no lo firma')
        # En cada fila sin firma, el botón verde que abre la hoja para firmar.
        self.assertContains(pagina, 'Registrar firma</a>', count=23)
        self.assertContains(pagina, reverse('gestion:firmar_reglamento', args=[anuar.pk]))
        self.assertNotContains(pagina, 'alt="Firma de')

    def test_poner_la_fecha_al_que_faltaba(self):
        from .models import FirmaReglamento
        jose = FirmaReglamento.objects.get(fecha_firma__isnull=True)
        self.entrar(self.talento)
        manana = timezone.localdate() + datetime.timedelta(days=1)
        self.client.post(self.url, {'firma': jose.pk, 'fecha': manana.isoformat()})
        jose.refresh_from_db()
        self.assertIsNone(jose.fecha_firma, "una fecha futura no se acepta")
        hoy = timezone.localdate()
        r = self.client.post(self.url, {'firma': jose.pk, 'fecha': hoy.isoformat()}, follow=True)
        jose.refresh_from_db()
        self.assertEqual((jose.fecha_firma, jose.nota), (hoy, ''))
        self.assertEqual(r.context['resumen']['firmaron'], 23)
        # Borrar la fecha lo deja pendiente otra vez.
        self.client.post(self.url, {'firma': jose.pk, 'fecha': ''})
        jose.refresh_from_db()
        self.assertIsNone(jose.fecha_firma)

    def test_firma_con_el_dedo_y_le_llega_su_copia_con_solo_su_firma(self):
        from django.core import mail
        from pypdf import PdfReader
        from .models import FirmaReglamento
        from .reglamento import PDF
        anuar = FirmaReglamento.objects.get(nombre__startswith='Anuar')
        jose = FirmaReglamento.objects.get(fecha_firma__isnull=True)
        url = reverse('gestion:firmar_reglamento', args=[anuar.pk])
        self.entrar(self.admin)
        hoja = self.client.get(url)
        self.assertContains(hoja, 'Firma con el dedo')
        self.assertContains(hoja, 'declaro que recibí, leí y conozco')
        # Sin firma o con un correo malo no se guarda nada.
        self.assertEqual(self.client.post(url, {'correo': 'anuar@ejemplo.com', 'signature_data': 'basura'}).status_code, 400)
        self.assertEqual(self.client.post(url, {'correo': 'no-es-correo', 'signature_data': firma_data_uri()}).status_code, 400)
        anuar.refresh_from_db()
        self.assertFalse(anuar.firma)
        self.assertEqual(len(mail.outbox), 0)

        r = self.client.post(url, {'correo': 'anuar@ejemplo.com', 'signature_data': firma_data_uri()}, follow=True)
        anuar.refresh_from_db()
        self.assertTrue(anuar.firma)
        self.assertEqual(anuar.fecha_firma, datetime.date(2026, 10, 4), "la fecha de la planilla en papel se conserva")
        self.assertEqual((anuar.firma_registrada_por, anuar.correo), (self.admin, 'anuar@ejemplo.com'))
        self.assertIsNotNone(anuar.copia_enviada_en)
        self.assertContains(r, 'su copia se envió a anuar@ejemplo.com')
        self.assertContains(r, 'alt="Firma de Anuar')
        self.assertEqual(r.context['resumen']['con_firma'], 1)
        # Le llega al correo SU copia: el reglamento completo + una hoja con su firma.
        self.assertEqual(len(mail.outbox), 1)
        correo = mail.outbox[0]
        self.assertEqual(correo.to, ['anuar@ejemplo.com'])
        nombre, contenido, tipo = correo.attachments[0]
        self.assertEqual(tipo, 'application/pdf')
        self.assertIn('Anuar David Ruiz Velasquez', nombre)
        copia = PdfReader(io.BytesIO(contenido))
        self.assertEqual(len(copia.pages), len(PdfReader(PDF).pages) + 1)
        ultima = copia.pages[-1].extract_text()
        self.assertIn('Anuar David Ruiz Velasquez', ultima)
        self.assertNotIn('Jose Leonidas', ultima)
        self.assertEqual(len(copia.pages[-1].images), 1 + 1, "el logo y una sola firma")

        # Una segunda firma no pisa la primera.
        self.client.post(url, {'correo': 'otro@ejemplo.com', 'signature_data': firma_data_uri()})
        anuar.refresh_from_db()
        self.assertEqual(anuar.correo, 'anuar@ejemplo.com')
        # Reenviar a un correo corregido.
        self.client.post(url, {'accion': 'reenviar', 'correo': 'anuar.ruiz@ejemplo.com'})
        self.assertEqual(mail.outbox[-1].to, ['anuar.ruiz@ejemplo.com'])
        # La copia también se ve desde la planilla.
        pdf = self.client.get(reverse('gestion:copia_reglamento_firmado', args=[anuar.pk]))
        self.assertEqual((pdf.status_code, pdf['Content-Type']), (200, 'application/pdf'))
        self.assertEqual(self.client.get(reverse('gestion:copia_reglamento_firmado', args=[jose.pk])).status_code, 404)

        # Quien no tenía fecha firma hoy; sin correo, queda la firma y no se envía nada.
        enviados = len(mail.outbox)
        self.client.post(reverse('gestion:firmar_reglamento', args=[jose.pk]), {'correo': '', 'signature_data': firma_data_uri()})
        jose.refresh_from_db()
        self.assertEqual((bool(jose.firma), jose.fecha_firma, jose.nota), (True, timezone.localdate(), ''))
        self.assertEqual(len(mail.outbox), enviados)

    def test_quien_no_entra_a_personal_no_lo_ve(self):
        self.entrar(self.conductor)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(reverse('gestion:reglamento_interno_pdf')).status_code, 403)
        from .models import FirmaReglamento
        jose = FirmaReglamento.objects.get(fecha_firma__isnull=True)
        self.assertEqual(self.client.post(self.url, {'firma': jose.pk, 'fecha': '2026-11-01'}).status_code, 403)
        firmar = reverse('gestion:firmar_reglamento', args=[jose.pk])
        self.assertEqual(self.client.get(firmar).status_code, 403)
        self.assertEqual(self.client.post(firmar, {'signature_data': firma_data_uri()}).status_code, 403)



@medios_temporales
class ProgramacionEspecialTests(BaseCRM):
    """
    Programación especial (dic-2026, pedido de Santiago): el servicio lo presta
    un CONTRATISTA. Es la misma programación y genera la misma orden (con su
    acta, su firma y su facturación); solo cambia que en vez de «Personal y
    vehículo» se elige el contratista, que en el acta sale como funcionario.
    """

    def setUp(self):
        from .models import Contratista
        self.admin = self.persona('jefa', 'Administradores', 'Nancy', 'Sandoval')
        self.cli = self.cliente()
        self.contratista = Contratista.objects.create(razon_social='Fumigaciones Andinas', nit='901555')
        self.entrar(self.admin)

    def datos(self, **extra):
        datos = {
            'fecha': '2026-12-05', 'cliente': self.cli.pk,
            'hora_ingreso_bodega': '', 'sitio_inicio': '', 'hora_servicio': '',
            'sede_cliente': '', 'tercero': '', 'direccion': 'Calle 80 # 1-2',
            'observaciones_servicio': 'Fumigación de la bodega', 'paleada': '', 'bascula': '',
            'bascula_sitio': '', 'registro_fotografico': '', 'responsable_sg': '',
            'requiere_disposicion_final': 'NO', 'dispositor_final': '',
            'destino_sin_disposicion': Dispositor.objects.get(nombre=Dispositor.SIN_DISPOSICION).pk,
            'trasiego_vehiculo': '', 'nombre_contacto_recibe': '',
            'contratista': self.contratista.pk,
        }
        datos.update(extra)
        return datos

    def crear(self, **extra):
        return self.client.post(reverse('gestion:crear_especial'), self.datos(**extra))

    def test_genera_la_orden_de_siempre_con_un_recorrido_del_contratista(self):
        respuesta = self.crear()
        orden = OrdenServicio.objects.get()
        self.assertRedirects(respuesta, reverse('gestion:detalle_orden', args=[orden.pk]),
                             fetch_redirect_response=False)
        programacion = orden.programacion_origen
        self.assertTrue(programacion.es_especial)
        self.assertFalse(programacion.cuadrillas.exists())
        recorrido = orden.recorridos.get()
        self.assertIsNone(recorrido.vehiculo)
        self.assertIsNone(recorrido.conductor)
        self.assertEqual(recorrido.contratista, self.contratista)
        self.assertEqual(str(recorrido.fecha_recorrido), '2026-12-05')
        self.assertEqual(recorrido.responsable_empresa, 'Fumigaciones Andinas')
        # Igual que una normal: sin cantidad de transporte queda por conciliar.
        self.assertEqual(orden.estado_conciliacion, 'PENDIENTE')

    def test_sin_contratista_no_se_guarda(self):
        respuesta = self.crear(contratista='')
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(OrdenServicio.objects.exists())

    def test_la_programacion_normal_sigue_pidiendo_personal_y_no_ofrece_contratista(self):
        form = self.client.get(reverse('gestion:crear_programacion')).context['form']
        self.assertNotIn('contratista', form.fields)
        especial = self.client.get(reverse('gestion:crear_especial'))
        self.assertIn('contratista', especial.context['form'].fields)
        self.assertIsNone(especial.context.get('cuadrilla_form'))
        self.assertContains(especial, 'Contratista que presta el servicio')
        self.assertNotContains(especial, 'Personal y vehículo del servicio')

    def test_las_pestanas_no_las_mezclan(self):
        self.crear()
        normales = self.client.get(reverse('gestion:lista_programaciones'))
        self.assertEqual(len(normales.context['programaciones']), 0)
        especiales = self.client.get(reverse('gestion:lista_programaciones'), {'tipo': 'especial'})
        self.assertEqual(len(especiales.context['programaciones']), 1)
        self.assertContains(especiales, 'Fumigaciones Andinas')
        self.assertContains(normales, reverse('gestion:crear_especial'))

    def test_el_expediente_y_el_acta_muestran_al_contratista_como_funcionario(self):
        self.crear()
        orden = OrdenServicio.objects.get()
        recorrido = orden.recorridos.get()
        expediente = self.client.get(reverse('gestion:detalle_orden', args=[orden.pk]))
        self.assertEqual(expediente.status_code, 200)
        self.assertContains(expediente, 'Fumigaciones Andinas')
        acta = self.client.get(reverse('gestion:acta_formato', args=[recorrido.pk]))
        self.assertContains(acta, 'Funcionario:')
        self.assertContains(acta, 'Fumigaciones Andinas')
        self.assertNotContains(acta, 'Placa:')
        # El PDF que recibe el cliente: funcionario, sin vehículo y sin decir «contratista».
        from django.template.loader import get_template
        manifiesto = Manifiesto.objects.create(recorrido=recorrido,
                                               nombre_responsable_empresa=recorrido.responsable_empresa)
        pdf = get_template('gestion/manifiesto_pdf.html').render({
            'manifiesto': manifiesto, 'recorrido': recorrido, 'orden': orden,
            'logo_b64': '', 'firma_cliente_b64': None})
        self.assertIn('Funcionario:', pdf)
        self.assertIn('Fumigaciones Andinas', pdf)
        self.assertNotIn('Placa:', pdf)
        self.assertNotIn('contratista', pdf.lower())
        self.assertEqual(self.client.get(reverse('gestion:feed_calendario')).status_code, 200)

    def test_editar_la_orden_usa_el_mismo_formulario_y_cambia_el_recorrido(self):
        from .models import Contratista
        self.crear()
        orden = OrdenServicio.objects.get()
        otro = Contratista.objects.create(razon_social='Redes y Tanques')
        edicion = self.client.get(reverse('gestion:actualizar_orden', args=[orden.pk]))
        self.assertTrue(edicion.context['especial'])
        self.client.post(reverse('gestion:actualizar_orden', args=[orden.pk]),
                         self.datos(contratista=otro.pk, fecha='2026-12-07'))
        recorrido = orden.recorridos.get()
        self.assertEqual(recorrido.contratista, otro)
        self.assertEqual(str(recorrido.fecha_recorrido), '2026-12-07')

    def test_la_firma_del_cliente_cierra_el_servicio(self):
        from .views import _pendientes_orden
        self.crear()
        orden = OrdenServicio.objects.get()
        recorrido = orden.recorridos.get()
        acta = Manifiesto.objects.create(recorrido=recorrido, tiempo_inicio_operativo=datetime.time(7, 0),
                                         nombre_responsable_empresa=recorrido.responsable_empresa)
        self.assertNotIn('Encuesta de cierre', [p['etiqueta'] for p in _pendientes_orden(orden)])
        datos = {campo: '4' for campo in Manifiesto.CAMPOS_ENCUESTA}
        datos.update(nombre_responsable_cliente='María del cliente', signature_data=firma_data_uri())
        self.client.logout()
        self.client.post(reverse('gestion:encuesta_publica', args=[acta.token_publico]), datos)
        acta.refresh_from_db()
        orden.refresh_from_db()
        self.assertEqual(acta.estado_firma, 'FIRMADO')
        self.assertEqual(orden.recorridos.get().estado, 'COMPLETADO')
        self.assertEqual(orden.estado_orden, 'FINALIZADA')
        acta.anular_firma(self.admin, 'Se envió al cliente equivocado')
        orden.refresh_from_db()
        self.assertEqual(orden.estado_orden, 'EN_EJECUCION')

    def test_se_preliquida_igual_que_una_normal(self):
        from .views import _ordenes_para_facturar
        self.crear(transporte_cantidad='3')
        filas, _, _ = _ordenes_para_facturar(self.cli)
        self.assertEqual(len(filas), 1)
        self.assertEqual(filas[0]['placa'], '')
        self.assertEqual(filas[0]['peso'], '3')
        self.assertEqual(filas[0]['servicio'], datetime.date(2026, 12, 5))
        self.assertEqual(self.client.get(reverse('gestion:ordenes_por_preliquidar')).status_code, 200)

    def test_un_contratista_con_ordenes_no_se_elimina(self):
        self.crear()
        self.client.post(reverse('gestion:eliminar_contratista', args=[self.contratista.pk]))
        self.assertTrue(type(self.contratista).objects.filter(pk=self.contratista.pk).exists())
        self.assertEqual(self.client.get(reverse('gestion:lista_contratistas')).status_code, 200)


# ============================================================
#  NOVEDAD DE LA ORDEN
# ============================================================
class NovedadDeLaOrdenTests(BaseCRM):
    """
    «Registrar novedad» en el expediente (dic-2026, pedido de la clienta):
    cambia el vehículo, el conductor o los ayudantes de una orden ya
    programada, le avisa por correo a quien entra, a quien sale (con sus
    instrucciones) y a quien sigue, y deja el rastro en la orden.
    """

    def setUp(self):
        from .models import NovedadOrden
        self.NovedadOrden = NovedadOrden
        self.conductor = self.persona('cond_a', 'Conductores', 'Carlos', 'Pérez')
        self.otro_conductor = self.persona('cond_b', 'Conductores', 'Pedro', 'Gómez')
        self.ayudante = self.persona('ayu_a', 'Ayudantes', 'Luis', 'Mora')
        self.otro_ayudante = self.persona('ayu_b', 'Ayudantes', 'Mario', 'Rey')
        for p in (self.conductor, self.otro_conductor, self.ayudante, self.otro_ayudante):
            self.con_ss(p)
        self.camion = self.vehiculo()
        self.otro_camion = self.vehiculo(placa='ZZZ999')
        self.asesor = self.persona('asesor1', 'Asesores', 'Ana', 'Ruiz')
        self.prog = self.programacion(conductor=self.conductor, vehiculo=self.camion,
                                      ayudante=self.ayudante)
        self.orden = self.prog.convertir_en_orden(self.asesor)
        self.recorrido = self.orden.recorridos.first()
        self.cuadrilla = self.prog.cuadrillas.first()
        self.url = reverse('gestion:registrar_novedad_orden', args=[self.orden.pk])
        self.expediente = reverse('gestion:detalle_orden', args=[self.orden.pk])
        self.entrar(self.persona('jefe', 'Administradores'))
        mail.outbox.clear()

    def datos(self, **cambios):
        datos = {'vehiculo': self.camion.pk, 'conductor': self.conductor.pk,
                 'ayudante': self.ayudante.pk, 'ayudante2': '',
                 'motivo': 'El camión entró a taller', 'instrucciones_entran': ''}
        datos.update(cambios)
        return datos

    def correos_de(self, persona):
        return [m for m in mail.outbox if m.to == [persona.email]]

    def test_el_boton_sale_en_el_expediente_y_abre_el_formulario(self):
        self.assertContains(self.client.get(self.expediente), self.url)
        pantalla = self.client.get(self.url)
        self.assertContains(pantalla, 'Registrar novedad')
        self.assertContains(pantalla, f'name="instrucciones_sale_{self.conductor.pk}"')

    def test_cambiar_el_conductor_avisa_al_que_entra_al_que_sale_y_al_que_sigue(self):
        token_viejo = self.cuadrilla.token_ayudante
        respuesta = self.client.post(self.url, self.datos(**{
            'conductor': self.otro_conductor.pk,
            'instrucciones_entran': 'Recoge las llaves en portería',
            f'instrucciones_sale_{self.conductor.pk}': 'Preséntate en bodega a las 7:00'}))
        self.assertRedirects(respuesta, self.expediente)
        self.recorrido.refresh_from_db()
        self.cuadrilla.refresh_from_db()
        self.assertEqual(self.recorrido.conductor, self.otro_conductor)
        self.assertEqual(self.cuadrilla.conductor, self.otro_conductor)
        self.assertEqual(self.cuadrilla.token_ayudante, token_viejo, "el ayudante no cambió: su enlace sigue")

        (entra,) = self.correos_de(self.otro_conductor)
        self.assertIn('ahora vas en el servicio', entra.subject)
        self.assertIn('El camión entró a taller', entra.body)
        self.assertIn('Recoge las llaves en portería', entra.body)
        (sale,) = self.correos_de(self.conductor)
        self.assertIn('Ya no vas en el servicio', sale.subject)
        self.assertIn('Preséntate en bodega a las 7:00', sale.body)
        (sigue,) = self.correos_de(self.ayudante)
        self.assertIn('Cambio en tu servicio', sigue.subject)
        self.assertIn('Conductor: Carlos Pérez -> Pedro Gómez', sigue.body)

        novedad = self.NovedadOrden.objects.get(orden=self.orden)
        self.assertEqual(novedad.cambios, [{'que': 'Conductor', 'antes': 'Carlos Pérez', 'ahora': 'Pedro Gómez'}])
        self.assertEqual({(a['nombre'], a['papel'], a['enviado']) for a in novedad.avisos},
                         {('Pedro Gómez', 'entra', True), ('Carlos Pérez', 'sale', True),
                          ('Luis Mora', 'sigue', True)})
        pantalla = self.client.get(self.expediente)
        self.assertContains(pantalla, 'Novedades de la orden')
        self.assertContains(pantalla, 'Preséntate en bodega a las 7:00')

    def test_cambiar_el_ayudante_le_mata_el_enlace_al_que_sale(self):
        token_viejo = self.cuadrilla.token_ayudante
        self.cuadrilla.poner_observacion(1, 'Solo para Luis')
        self.recorrido.hora_inicio_ayudante = datetime.time(7, 0)
        self.recorrido.save()
        self.client.post(self.url, self.datos(ayudante=self.otro_ayudante.pk))
        self.cuadrilla.refresh_from_db()
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.ayudante, self.otro_ayudante)
        self.assertNotEqual(self.cuadrilla.token_ayudante, token_viejo)
        self.assertEqual(self.cuadrilla.ayudante_observacion, '')
        self.assertIsNone(self.recorrido.hora_inicio_ayudante, "esas horas eran del que salió")
        self.client.logout()
        self.assertEqual(self.client.get(
            reverse('gestion:acceso_ayudante', args=[token_viejo])).status_code, 404)
        (entra,) = self.correos_de(self.otro_ayudante)
        self.assertIn(str(self.cuadrilla.token_ayudante), entra.body)

    def test_quitar_al_ayudante_deja_al_conductor_solo(self):
        self.client.post(self.url, self.datos(ayudante=''))
        self.cuadrilla.refresh_from_db()
        self.recorrido.refresh_from_db()
        self.assertIsNone(self.recorrido.ayudante)
        self.assertTrue(self.cuadrilla.conductor_solo)
        self.assertEqual(len(self.correos_de(self.ayudante)), 1)

    def test_cambiar_el_vehiculo_archiva_el_preoperacional_y_pide_uno_nuevo(self):
        Preoperacional.objects.create(recorrido=self.recorrido, tipo_vehiculo='HINO',
                                      dictamen='NO_APTO', observaciones='Fuga de aceite',
                                      diligenciado_por=self.conductor)
        self.client.post(self.url, self.datos(vehiculo=self.otro_camion.pk))
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.vehiculo, self.otro_camion)
        self.assertFalse(Preoperacional.objects.filter(recorrido=self.recorrido).exists())
        novedad = self.NovedadOrden.objects.get(orden=self.orden)
        self.assertTrue(novedad.preoperacional_anterior)
        self.assertEqual(novedad.cambios[0], {'que': 'Vehículo', 'antes': 'WHB123', 'ahora': 'ZZZ999'})
        # Los dos siguen: a los dos se les cuenta el cambio de vehículo.
        self.assertEqual(len(mail.outbox), 2)

    def test_sin_cambios_o_sin_motivo_no_se_registra(self):
        respuesta = self.client.post(self.url, self.datos())
        self.assertContains(respuesta, 'No cambiaste nada')
        respuesta = self.client.post(self.url, self.datos(conductor=self.otro_conductor.pk, motivo=''))
        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(self.NovedadOrden.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_el_que_entra_necesita_su_seguridad_social(self):
        sin_ss = self.persona('cond_c', 'Conductores', 'Saúl', 'Díaz')
        respuesta = self.client.post(self.url, self.datos(conductor=sin_ss.pk))
        self.assertContains(respuesta, 'no tiene seguridad social')
        self.recorrido.refresh_from_db()
        self.assertEqual(self.recorrido.conductor, self.conductor)

    def test_sin_correo_el_cambio_queda_y_se_avisa_en_pantalla(self):
        self.otro_conductor.email = ''
        self.otro_conductor.save()
        respuesta = self.client.post(self.url, self.datos(conductor=self.otro_conductor.pk), follow=True)
        self.assertContains(respuesta, 'no tiene correo registrado')
        novedad = self.NovedadOrden.objects.get(orden=self.orden)
        self.assertIn(('Pedro Gómez', False), {(a['nombre'], a['enviado']) for a in novedad.avisos})

    def test_con_el_acta_firmada_o_la_orden_cerrada_no_hay_novedad(self):
        self.orden.estado_orden = 'FINALIZADA'
        self.orden.save()
        self.assertNotContains(self.client.get(self.expediente), self.url)
        respuesta = self.client.post(self.url, self.datos(conductor=self.otro_conductor.pk), follow=True)
        self.assertContains(respuesta, 'No se puede registrar una novedad')
        self.assertFalse(self.NovedadOrden.objects.exists())


# ============================================================
#  PERMISOS, NOVEDADES Y SOPORTES DEL PERSONAL
# ============================================================
@medios_temporales
class PermisosDelPersonalTests(BaseCRM):
    """
    Módulo de permisos (dic-2026, pedido de la clienta): el trabajador pide o
    reporta con su usuario o con su enlace personal; aprueban Talento Humano
    y Administradores; la SISO solo ve los accidentes; los avisos van a los
    correos fijos de Ajustes.
    """

    def setUp(self):
        from .models import AjustesPermisos, EnlacePermisos, SolicitudPermiso
        self.Solicitud, self.Enlace = SolicitudPermiso, EnlacePermisos
        ajustes = AjustesPermisos.actuales()
        ajustes.correos_nomina = 'nomina@solmed.co, jefe@solmed.co'
        ajustes.correos_siso = 'siso@solmed.co'
        ajustes.correos_comercial = 'comercial@solmed.co'
        ajustes.save()
        self.conductor = self.persona('cond_p', 'Conductores', 'Carlos', 'Mendoza')
        self.ayudante = self.persona('ayu_p', 'Ayudantes', 'Luis', 'Mora')
        self.ayudante.set_unusable_password()
        self.ayudante.save()
        self.talento = self.persona('th_p', 'Talento Humano', 'Tere', 'Humana')
        self.siso = self.persona('siso_p', 'SISO', 'Sara', 'Soto')
        self.hoy = timezone.localdate()
        mail.outbox.clear()

    def datos(self, **cambios):
        dentro = self.hoy + datetime.timedelta(days=5)
        datos = {'modalidad': 'PROGRAMADO', 'tipo': 'CITA_MEDICA',
                 'fecha_inicio': dentro.isoformat(), 'fecha_fin': dentro.isoformat(),
                 'hora_inicio': '09:00', 'hora_fin': '13:00',
                 'observaciones': 'Control con el especialista', 'acepta': 'on'}
        datos.update(cambios)
        return datos

    def urgencia(self, **cambios):
        return self.datos(modalidad='URGENCIA', tipo='URGENCIA_MEDICA',
                          fecha_inicio=self.hoy.isoformat(), fecha_fin=self.hoy.isoformat(), **cambios)

    def crear(self, persona=None, **datos):
        """Crea la solicitud como la propia persona (con su usuario) y devuelve el objeto."""
        self.entrar(persona or self.conductor)
        respuesta = self.client.post(reverse('gestion:mi_permiso_nuevo'), datos or self.datos())
        self.assertEqual(respuesta.status_code, 302, respuesta.content.decode()[:3000])
        self.client.logout()
        return self.Solicitud.objects.latest('id')

    def para(self, correo):
        return [m for m in mail.outbox if correo in m.to]

    # ---------- el trabajador ----------

    def test_un_permiso_programado_queda_pendiente_y_avisa_a_nomina(self):
        s = self.crear()
        self.assertEqual((s.estado, s.persona, s.duracion), ('PENDIENTE', self.conductor, '4 horas'))
        (aviso,) = self.para('nomina@solmed.co')
        self.assertEqual(aviso.to, ['nomina@solmed.co', 'jefe@solmed.co'])
        self.assertIn('Carlos Mendoza', aviso.subject)
        self.assertEqual(self.para('siso@solmed.co'), [])
        self.assertEqual(self.para('comercial@solmed.co'), [])

    def test_el_permiso_programado_exige_la_antelacion(self):
        self.entrar(self.conductor)
        manana = (self.hoy + datetime.timedelta(days=1)).isoformat()
        respuesta = self.client.post(reverse('gestion:mi_permiso_nuevo'),
                                     self.datos(fecha_inicio=manana, fecha_fin=manana))
        self.assertContains(respuesta, 'al menos 3 días', status_code=400)
        self.assertFalse(self.Solicitud.objects.exists())

    def test_el_tipo_debe_ser_del_camino_elegido_y_las_horas_van_en_pareja(self):
        self.entrar(self.conductor)
        url = reverse('gestion:mi_permiso_nuevo')
        self.assertContains(self.client.post(url, self.datos(tipo='LUTO')),
                            'no corresponde', status_code=400)
        self.assertContains(self.client.post(url, self.datos(hora_fin='')),
                            'las dos horas', status_code=400)
        self.assertContains(self.client.post(url, self.datos(acepta='')),
                            'aceptas las políticas', status_code=400)

    def test_la_urgencia_se_reporta_sin_aprobacion_y_con_su_soporte(self):
        s = self.crear(**self.urgencia(soporte_despues=archivo('constancia_eps.pdf')))
        self.assertEqual(s.estado, 'REPORTADO')
        self.assertEqual([x.momento for x in s.soportes.all()], ['DESPUES'])
        self.assertEqual(len(self.para('nomina@solmed.co')), 1)

    def test_el_accidente_avisa_a_siso_y_pide_el_relato(self):
        self.entrar(self.conductor)
        respuesta = self.client.post(reverse('gestion:mi_permiso_nuevo'), self.datos(
            modalidad='ACCIDENTE', tipo='ACCIDENTE_LABORAL', observaciones='',
            fecha_inicio=self.hoy.isoformat(), fecha_fin=self.hoy.isoformat()))
        self.assertContains(respuesta, 'Cuenta qué pasó', status_code=400)
        self.client.logout()
        s = self.crear(modalidad='ACCIDENTE', tipo='ACCIDENTE_LABORAL', acepta='on',
                       observaciones='Resbalón en la escalera. Testigo: Laura Gómez',
                       fecha_inicio=self.hoy.isoformat(), fecha_fin=self.hoy.isoformat())
        self.assertEqual(s.estado, 'REPORTADO')
        (alerta,) = self.para('siso@solmed.co')
        self.assertIn('Accidente laboral', alerta.subject)
        self.assertIn('FURAT', alerta.body)

    def test_si_tenia_servicio_programado_se_avisa_a_comercial(self):
        self.con_ss(self.conductor)
        self.programacion(conductor=self.conductor, fecha=self.hoy)
        self.crear(**self.urgencia())
        (aviso,) = self.para('comercial@solmed.co')
        self.assertIn('Transportes del Norte', aviso.body)
        self.assertIn('va de conductor', aviso.body)

    def test_sin_correos_configurados_el_caso_queda_y_la_bandeja_lo_advierte(self):
        from .models import AjustesPermisos
        AjustesPermisos.objects.update(correos_nomina='', correos_siso='', correos_comercial='')
        s = self.crear()
        self.assertEqual(mail.outbox, [])
        self.assertTrue(s.eventos.filter(interno=True, texto__contains='no hay correos').exists())
        self.entrar(self.talento)
        self.assertContains(self.client.get(reverse('gestion:permisos')), 'Faltan correos para los avisos')

    def test_cada_quien_ve_solo_lo_suyo(self):
        s = self.crear(**self.urgencia(soporte_despues=archivo()))
        otro = self.persona('cond_q', 'Conductores', 'Pedro', 'Gómez')
        self.entrar(otro)
        self.assertEqual(self.client.get(reverse('gestion:mi_permiso', args=[s.pk])).status_code, 404)
        self.assertEqual(self.client.get(
            reverse('gestion:mi_soporte', args=[s.soportes.first().pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse('gestion:mis_permisos')), 'Urgencia médica')
        self.assertEqual(self.client.get(reverse('gestion:permisos')).status_code, 403)
        self.entrar(self.conductor)
        caso = self.client.get(reverse('gestion:mi_permiso', args=[s.pk]))
        self.assertContains(caso, 'Reporte inmediato de urgencia')
        self.assertNotContains(caso, 'nomina@solmed.co', msg_prefix="los avisos internos no son del trabajador")
        self.assertEqual(self.client.get(
            reverse('gestion:mi_soporte', args=[s.soportes.first().pk])).status_code, 200)

    # ---------- el enlace personal ----------

    def test_quien_no_tiene_usuario_pide_con_su_enlace_personal(self):
        enlace = self.Enlace.objects.create(usuario=self.ayudante)
        lista = reverse('gestion:enlace_mis_permisos', args=[enlace.token])
        self.assertContains(self.client.get(lista), 'Luis Mora')
        respuesta = self.client.post(
            reverse('gestion:enlace_mi_permiso_nuevo', args=[enlace.token]), self.urgencia())
        s = self.Solicitud.objects.get()
        self.assertRedirects(respuesta, reverse('gestion:enlace_mi_permiso', args=[enlace.token, s.pk]))
        self.assertEqual((s.persona, s.registrada_por), (self.ayudante, None))
        # Sube el soporte después, desde el mismo enlace.
        self.client.post(reverse('gestion:enlace_mi_permiso', args=[enlace.token, s.pk]),
                         {'accion': 'soporte', 'archivo': imagen('evidencia.png')})
        self.assertEqual(s.soportes.count(), 1)
        self.assertEqual(self.client.get(reverse(
            'gestion:enlace_mi_soporte', args=[enlace.token, s.soportes.first().pk])).status_code, 200)

    def test_un_enlace_ajeno_cambiado_o_de_un_retirado_no_abre_nada(self):
        s = self.crear(**self.urgencia())
        enlace = self.Enlace.objects.create(usuario=self.ayudante)
        self.assertEqual(self.client.get(
            reverse('gestion:enlace_mi_permiso', args=[enlace.token, s.pk])).status_code, 404)
        self.assertEqual(self.client.get(
            reverse('gestion:enlace_mis_permisos', args=[uuid.uuid4()])).status_code, 404)
        PerfilPersona.objects.filter(usuario=self.ayudante).update(retirado=True)
        self.assertEqual(self.client.get(
            reverse('gestion:enlace_mis_permisos', args=[enlace.token])).status_code, 404)

    def test_sin_sesion_y_sin_enlace_se_pide_iniciar_sesion(self):
        respuesta = self.client.get(reverse('gestion:mis_permisos'))
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn('login', respuesta.url)

    # ---------- quien aprueba ----------

    def test_talento_humano_aprueba_y_luego_valida_el_soporte(self):
        s = self.crear()
        mail.outbox.clear()
        self.entrar(self.talento)
        detalle = reverse('gestion:permiso_detalle', args=[s.pk])
        self.assertContains(self.client.get(reverse('gestion:permisos')), 'Carlos Mendoza')
        self.assertContains(self.client.post(detalle, {'accion': 'aprobar'}, follow=True),
                            'Elige si es remunerado')
        self.client.post(detalle, {'accion': 'aprobar', 'clasificacion': 'REMUNERADO', 'nota': 'Trae la constancia'})
        s.refresh_from_db()
        self.assertEqual((s.estado, s.clasificacion, s.decidida_por), ('APROBADO', 'REMUNERADO', self.talento))
        (correo,) = self.para(self.conductor.email)
        self.assertIn('aprobado', correo.subject)
        self.assertIn(reverse('gestion:mi_permiso', args=[s.pk]), correo.body)
        # Sin soporte de después no se puede validar.
        self.assertContains(self.client.post(detalle, {'accion': 'cerrar', 'clasificacion': 'REMUNERADO'},
                                             follow=True), 'no hay soporte de después')
        self.client.logout()
        self.entrar(self.conductor)
        self.client.post(reverse('gestion:mi_permiso', args=[s.pk]),
                         {'accion': 'soporte', 'archivo': archivo('constancia.pdf')})
        self.client.logout()
        self.entrar(self.talento)
        self.client.post(detalle, {'accion': 'cerrar', 'clasificacion': 'REMUNERADO'})
        s.refresh_from_db()
        self.assertEqual((s.estado, s.sin_soporte_valido), ('CERRADO', False))
        self.assertEqual(self.client.get(
            reverse('gestion:permiso_soporte', args=[s.soportes.first().pk])).status_code, 200)

    def test_negar_exige_motivo_y_le_llega_al_trabajador(self):
        s = self.crear()
        mail.outbox.clear()
        self.entrar(self.talento)
        detalle = reverse('gestion:permiso_detalle', args=[s.pk])
        self.client.post(detalle, {'accion': 'negar', 'nota': ''})
        s.refresh_from_db()
        self.assertEqual(s.estado, 'PENDIENTE')
        self.client.post(detalle, {'accion': 'negar', 'nota': 'Ese día hay tres servicios'})
        s.refresh_from_db()
        self.assertEqual(s.estado, 'NEGADO')
        self.assertIn('Ese día hay tres servicios', self.para(self.conductor.email)[0].body)

    def test_la_aclaracion_va_y_vuelve(self):
        s = self.crear()
        self.entrar(self.talento)
        self.client.post(reverse('gestion:permiso_detalle', args=[s.pk]),
                         {'accion': 'aclarar', 'nota': '¿A qué hora es la cita?'})
        s.refresh_from_db()
        self.assertEqual(s.estado, 'ACLARACION')
        self.client.logout()
        mail.outbox.clear()
        self.entrar(self.conductor)
        caso = reverse('gestion:mi_permiso', args=[s.pk])
        self.assertContains(self.client.get(caso), '¿A qué hora es la cita?')
        self.client.post(caso, {'accion': 'responder', 'respuesta': 'A las 9:30 en la clínica'})
        s.refresh_from_db()
        self.assertEqual(s.estado, 'PENDIENTE')
        self.assertIn('A las 9:30 en la clínica', self.para('nomina@solmed.co')[0].body)

    def test_cerrar_sin_soporte_pasa_a_nomina_como_no_remunerado(self):
        s = self.crear(**self.urgencia())
        self.entrar(self.talento)
        self.client.post(reverse('gestion:permiso_detalle', args=[s.pk]), {'accion': 'cerrar_sin_soporte'})
        s.refresh_from_db()
        self.assertEqual((s.estado, s.sin_soporte_valido, s.clasificacion), ('CERRADO', True, 'NO_REMUNERADO'))

    def test_ajustar_fechas_deja_las_anteriores_en_el_historial(self):
        s = self.crear(**self.urgencia())
        self.entrar(self.talento)
        hasta = self.hoy + datetime.timedelta(days=1)
        self.client.post(reverse('gestion:permiso_detalle', args=[s.pk]), {
            'accion': 'fechas', 'fecha_inicio': self.hoy.isoformat(), 'fecha_fin': hasta.isoformat(),
            'hora_inicio': '', 'hora_fin': '', 'nota': 'La EPS dio 2 días'})
        s.refresh_from_db()
        self.assertEqual((s.fecha_fin, s.duracion), (hasta, '2 días'))
        evento = s.eventos.filter(texto__startswith='Tiempo ajustado').get()
        self.assertIn('(4 horas)', evento.texto)
        self.assertIn('(2 días)', evento.texto)
        self.assertIn('La EPS dio 2 días', evento.texto)

    def test_la_siso_solo_ve_accidentes_y_gestiona_el_furat(self):
        permiso = self.crear()
        accidente = self.crear(modalidad='ACCIDENTE', tipo='ACCIDENTE_LABORAL', acepta='on',
                               observaciones='Golpe en el tobillo',
                               fecha_inicio=self.hoy.isoformat(), fecha_fin=self.hoy.isoformat())
        mail.outbox.clear()
        self.entrar(self.siso)
        bandeja = self.client.get(reverse('gestion:permisos'))
        self.assertContains(bandeja, 'Accidente laboral')
        self.assertNotContains(bandeja, 'Cita médica')
        self.assertEqual(self.client.get(
            reverse('gestion:permiso_detalle', args=[permiso.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('gestion:permisos_ajustes')).status_code, 403)
        detalle = reverse('gestion:permiso_detalle', args=[accidente.pk])
        self.client.post(detalle, {'accion': 'cerrar_sin_soporte'})
        accidente.refresh_from_db()
        self.assertEqual(accidente.estado, 'REPORTADO', "la SISO no cierra casos")
        self.client.post(detalle, {'accion': 'siso', 'furat_radicado': 'FURAT-2026-008492',
                                   'indicaciones': 'Ve a la clínica de la ARL con tu cédula', 'enviar': '1'})
        accidente.refresh_from_db()
        self.assertEqual(accidente.furat_radicado, 'FURAT-2026-008492')
        self.assertIsNotNone(accidente.indicaciones_enviadas_en)
        (correo,) = self.para(self.conductor.email)
        self.assertIn('Ve a la clínica de la ARL', correo.body)
        self.assertIn('FURAT-2026-008492', correo.body)

    def test_la_oficina_registra_a_nombre_de_alguien_sin_antelacion(self):
        self.entrar(self.talento)
        respuesta = self.client.post(reverse('gestion:permiso_registrar'), self.datos(
            persona=self.ayudante.pk, acepta='',
            fecha_inicio=self.hoy.isoformat(), fecha_fin=self.hoy.isoformat()))
        s = self.Solicitud.objects.get()
        self.assertRedirects(respuesta, reverse('gestion:permiso_detalle', args=[s.pk]))
        self.assertEqual((s.persona, s.registrada_por, s.estado), (self.ayudante, self.talento, 'PENDIENTE'))
        # Al aprobarlo, a quien no tiene usuario le llega su enlace personal.
        mail.outbox.clear()
        self.client.post(reverse('gestion:permiso_detalle', args=[s.pk]),
                         {'accion': 'aprobar', 'clasificacion': 'NO_REMUNERADO'})
        enlace = self.Enlace.objects.get(usuario=self.ayudante)
        self.assertIn(str(enlace.token), self.para(self.ayudante.email)[0].body)

    def test_un_archivo_que_no_es_soporte_se_rechaza(self):
        s = self.crear(**self.urgencia())
        self.entrar(self.conductor)
        respuesta = self.client.post(reverse('gestion:mi_permiso', args=[s.pk]), {
            'accion': 'soporte', 'archivo': SimpleUploadedFile('virus.exe', b'MZ')}, follow=True)
        self.assertContains(respuesta, 'debe ser PDF, JPG o PNG')
        self.assertEqual(s.soportes.count(), 0)

    # ---------- ajustes y enlaces ----------

    def test_ajustes_guarda_correos_validos_y_envia_los_enlaces(self):
        self.entrar(self.talento)
        url = reverse('gestion:permisos_ajustes')
        malo = self.client.post(url, {'accion': 'guardar', 'correos_nomina': 'esto no es un correo',
                                      'correos_siso': '', 'correos_comercial': '', 'dias_antelacion': '5'})
        self.assertContains(malo, 'no es un correo válido', status_code=400)
        self.client.post(url, {'accion': 'guardar', 'correos_nomina': 'a@solmed.co; b@solmed.co',
                               'correos_siso': '', 'correos_comercial': '', 'dias_antelacion': '5'})
        from .models import AjustesPermisos
        ajustes = AjustesPermisos.actuales()
        self.assertEqual((ajustes.lista('nomina'), ajustes.dias_antelacion), (['a@solmed.co', 'b@solmed.co'], 5))

        mail.outbox.clear()
        self.client.post(url, {'accion': 'enviar_todos'})
        enlace = self.Enlace.objects.get(usuario=self.ayudante)
        (correo,) = mail.outbox
        self.assertEqual(correo.to, [self.ayudante.email])
        self.assertIn(str(enlace.token), correo.body)
        self.assertFalse(self.Enlace.objects.filter(usuario=self.conductor).exists(),
                         "quien tiene usuario entra por el menú")
        # Cambiar el enlace mata el anterior.
        self.client.post(url, {'accion': 'cambiar', 'persona': self.ayudante.pk})
        self.client.logout()
        self.assertEqual(self.client.get(
            reverse('gestion:enlace_mis_permisos', args=[enlace.token])).status_code, 404)

    def test_el_menu_ofrece_mis_permisos_a_todos_y_la_bandeja_a_quien_aprueba(self):
        self.crear()
        self.entrar(self.conductor)
        pagina = self.client.get(reverse('gestion:mis_permisos'))
        self.assertContains(pagina, reverse('gestion:mi_permiso_nuevo'))
        self.assertNotContains(pagina, reverse('gestion:permisos'))
        self.entrar(self.talento)
        self.assertContains(self.client.get(reverse('gestion:mis_permisos')), reverse('gestion:permisos'))
