import calendar
import json
import re
import io
import mimetypes
import os
import unicodedata
from django.conf import settings
from django.core.mail import EmailMessage
from django.http import Http404, HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.contrib.messages.views import SuccessMessageMixin
from django.contrib.auth.models import User, Group
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render, redirect
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.template.loader import get_template
from django.urls import reverse, reverse_lazy
from django.core.files.base import ContentFile
from django.core.paginator import Paginator
from django.views import View
from io import BytesIO
import qrcode
from weasyprint import HTML
from django.db import IntegrityError, transaction
from django.db.models import Avg, F, Min, Q, Sum, Count
import base64
import datetime
from django.db.models.functions import Coalesce, ExtractYear, TruncMonth
from decimal import Decimal 
from django.views.generic import ListView, CreateView, UpdateView, TemplateView, DetailView, FormView
from django.utils import timezone
from django.db.models import Sum
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q
from .roles import CONDUCTOR_AYUDANTE, GRUPOS_AYUDANTE, GRUPOS_BASCULA, GRUPOS_CONDUCTOR, GRUPOS_DISPOSICION_FINAL, GRUPOS_PESV, es_de
from .formatos import formato_de as _formato_de_cliente, pide_detalle_d1
from . import aprobacion
from .models import ADJUNTOS_FACTURA, CURSOS_EXIGIBLES, DocumentoPersonal, EncuestaConductor, FotoAyudante, FotoPreoperacional, ItemPreoperacional, Manifiesto, OrdenServicio, Pago, PerfilPersona, Preoperacional, Programacion, ProgramacionCuadrilla, Recorrido, Sede, cursos_faltantes_ayudante, _recalcular_estado_orden
from .preoperacional import nombre_tipo
from .cartera import clientes_de, puede_ver_cliente, solo_cartera, tiene_cartera
from .accesos import (autoriza, casa_de_asesor, es_asesor, puede_ver_documento,
                      puede_ver_documento_interno, puede_ver_documento_proveedor,
                      puede_ver_proveedor, proveedores_visibles, tiene_acceso,
                      puede_ver_documento_vehiculo, vehiculos_visibles)
from django.http import JsonResponse
from django.contrib.auth.forms import SetPasswordForm
from .renumeracion import reubicar_orden
# El plan de trabajo alimenta el centro de control del empleado. planes
# importa gestion.models (no gestion.views), así que no hay círculo.
from planes.models import Asignacion, Novedad
from .forms import ManifiestoHojaConductorForm
from .forms import DocumentoCorreoFormSet, DocumentoOrdenForm, DocumentoPersonalForm, EncuestaConductorForm, FiltroAceiteForm, PreoperacionalForm, ManifiestoPaso2Form, ManifiestoPaso3Form, ManifiestoPaso4Form, ManifiestoPaso5Form, OrdenHistoricaForm, OrdenServicioForm, PagoForm, PerfilPersonaForm, PersonaSinAccesoForm, ProgramacionForm, ProgramacionCuadrillaForm, RecorridoForm, SedeFormSet, TerceroFormSet, VehiculoForm, ClienteForm, CrearUsuarioForm, ActualizarUsuarioForm
from .models import AdjuntoFactura, Bascula, ConceptoFactura, DisposicionOrden, EnvioCorreo, EventoFactura, Factura, FotoRegistro, LineaFactura, NovedadOperacional, OrdenServicio, SitioInicio, TipoResiduo, Vehiculo, Cliente, DocumentoAmbientalCliente, DocumentoCorreoCliente, DocumentoOrden, FiltroAceite, Tercero


def rango_de_paginas(page_obj, a_los_lados=2):
    """
    Números de página a dibujar alrededor de la actual, con elipsis donde la
    lista se recorta. Devuelve [{'numero': n, 'elipsis': bool}] (vacío si no hay
    paginación). Lo consume `partials/_paginacion.html`.
    """
    if page_obj is None:
        return []
    rango = []
    for p in page_obj.paginator.get_elided_page_range(
            page_obj.number, on_each_side=a_los_lados, on_ends=1):
        # get_elided_page_range devuelve enteros y, donde recorta, la elipsis.
        rango.append({'numero': p, 'elipsis': not isinstance(p, int)})
    return rango


class PaginadoMixin:
    """
    Paginación uniforme de los listados: fija el tamaño de página y expone el
    rango de páginas que dibuja `partials/_paginacion.html`. Los filtros de la
    URL se conservan al cambiar de página (lo hace el tag `querystring`).
    """
    paginate_by = 20
    paginas_a_los_lados = 2

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['pagina_rango'] = rango_de_paginas(
            context.get('page_obj'), self.paginas_a_los_lados
        )
        return context


# --- NUEVO MIXIN DE SEGURIDAD PARA PLANIFICADORES ---
def es_administrador(user):
    """
    Administrador de la plataforma: el superusuario y el rol 'Administradores'.
    Hacen exactamente lo mismo DENTRO de la app; la diferencia es que el rol
    Administradores no entra al admin de Django (eso exige is_staff).
    """
    return user.is_authenticated and (
        user.is_superuser or user.groups.filter(name='Administradores').exists()
    )


class AccesoMixin(LoginRequiredMixin, UserPassesTestMixin):
    """
    Base de los mixins de rol (nov-2026, accesos por persona del asesor; ver
    gestion/accesos.py). Cada mixin dice en `por_rol()` lo que decidía de
    siempre. Una vista puede declarar `acceso = 'ordenes.ver'` (y
    `acceso_escribir = 'ordenes.editar'` para POST): a un ASESOR se le exige
    esa casilla en vez de decidir por rol; a los administradores y a los demás
    roles no les cambia nada. Una vista sin `acceso` se decide por rol, como
    antes.
    """
    acceso = None
    acceso_escribir = None

    def por_rol(self, user):
        raise NotImplementedError

    def test_func(self):
        request = self.request
        return autoriza(request.user, self.por_rol(request.user),
                        self.acceso, self.acceso_escribir,
                        escribe=request.method not in ('GET', 'HEAD', 'OPTIONS'))


class PlanificadorRequiredMixin(AccesoMixin):
    def por_rol(self, user):
        return es_administrador(user) or user.groups.filter(name='Planificadores').exists()


# --- NUEVO MIXIN DE SEGURIDAD PARA ASESORES Y ADMINS ---
class AsesorRequiredMixin(AccesoMixin):
    """
    Restringe el acceso a administradores (superusuario o rol Administradores)
    y a miembros del grupo 'Asesores' (según sus casillas si la vista declara
    `acceso`).
    """
    def por_rol(self, user):
        return es_administrador(user) or user.groups.filter(name='Asesores').exists()


# --- MIXIN QUE BLOQUEA A LOS CONDUCTORES ---
def es_talento_humano(user):
    """Rol de Talento Humano: solo el módulo de Personal."""
    return user.is_authenticated and user.groups.filter(name='Talento Humano').exists()


class PersonalRequiredMixin(AccesoMixin):
    """
    Módulo de Personal: lo trabajan gestión (administradores y asesores) y el
    rol Talento Humano, que NO ve nada más del sistema.
    """
    def por_rol(self, user):
        return (es_administrador(user)
                or user.groups.filter(name='Asesores').exists()
                or es_talento_humano(user))


class BasculaRequiredMixin(AccesoMixin):
    """
    La pantalla de básculas: gestión y los cargos de oficina a los que la
    clienta les dedicó el trabajo de subir los tiquetes (ver GRUPOS_BASCULA).
    """
    def por_rol(self, user):
        return (es_administrador(user)
                or user.groups.filter(name__in=GRUPOS_BASCULA).exists())


class DisposicionFinalRequiredMixin(AccesoMixin):
    """El gestor de disposiciones finales: gestión y GRUPOS_DISPOSICION_FINAL."""
    def por_rol(self, user):
        return (es_administrador(user)
                or user.groups.filter(name__in=GRUPOS_DISPOSICION_FINAL).exists())


def _puede_ver_pesv(user):
    """La carpeta del PESV: gestión y la SISO (GRUPOS_PESV)."""
    return es_administrador(user) or user.groups.filter(name__in=GRUPOS_PESV).exists()


class PESVRequiredMixin(AccesoMixin):
    def por_rol(self, user):
        return _puede_ver_pesv(user)


class AdministradorRequiredMixin(AccesoMixin):
    """
    Solo administradores… salvo que la vista declare `acceso`: entonces un
    asesor con esa casilla marcada también entra (es como se le AMPLÍA un
    módulo de administradores, decisión de Santiago, nov-2026).
    """
    def por_rol(self, user):
        return es_administrador(user)


SuperuserRequiredMixin = AdministradorRequiredMixin


# Nombres cortos de los meses para las series de 12 meses del tablero.
MESES_CORTOS = ['Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun',
                'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic']

# Cómo se nombra, en el tablero y en la carpeta del PESV, la respuesta de
# cada pregunta de la encuesta de cierre que exige atención.
ETIQUETAS_PESV = {
    'presento_fatiga': 'Reportó fatiga o microsueños',
    'realizo_pausas_activas': 'No hizo las pausas activas',
    'molestias_fisicas': 'Reportó molestias físicas',
    'tiempos_adecuados': 'Tiempos de ruta no realistas',
    'cabina_optima': 'Cabina en mal estado',
    'zonas_seguras_descanso': 'Sin zonas seguras de descanso',
    'condicion_riesgo': 'Condición de riesgo o casi-accidente',
}


# --- Vista Principal (Dashboard) ---
# Se protege con LoginRequiredMixin para que sea la página de inicio después del login.
def _tiempo_laborado(anio, mes, grupo):
    """
    El tiempo laborado de cada persona en el mes (oct-2026, gráfico del
    tablero): las horas de lunes a sábado y las de domingos y festivos (lo
    dominical), de la MISMA fuente del centro de control (servicios,
    actividades y novedades que suman, con sus descuentos). Marca «jornada
    alta» a quien, en promedio semanal, pasa la jornada máxima legal de esa
    fecha (Ley 2101). Solo cuenta lo que ya pasó (hasta hoy).
    """
    from .festivos import es_dominical, jornada_maxima_semanal
    inicio = datetime.date(anio, mes, 1)
    fin = datetime.date(anio, mes, calendar.monthrange(anio, mes)[1])
    hoy = timezone.localdate()
    corte = min(fin, hoy)
    cargos = (CARGOS_ESTADISTICA['conductores'] + CARGOS_ESTADISTICA['ayudantes']
              if grupo == 'todos' else CARGOS_ESTADISTICA[grupo])
    # Sin filtrar por is_active: los ayudantes no entran al sistema (cuenta
    # inactiva a propósito); el que ya no trabaja está retirado.
    personas = (User.objects.filter(groups__name__in=cargos, is_superuser=False)
                .exclude(perfil__retirado=True).distinct())
    dias = (corte - inicio).days + 1 if corte >= inicio else 0
    semanas = dias / 7 if dias else 0
    maxima = jornada_maxima_semanal(corte if dias else inicio)
    filas = []
    for p in personas:
        por_dia = _datos_centro_control(p, inicio, fin)['horas']['por_dia']
        dominical = sum(m for d, m in por_dia.items() if es_dominical(d))
        semanal = sum(m for d, m in por_dia.items() if not es_dominical(d))
        total = semanal + dominical
        promedio = round(total / semanas) if semanas else 0
        filas.append({
            'nombre': p.get_full_name() or p.username,
            'semanal': semanal, 'dominical': dominical, 'total': total,
            'semanal_h': round(semanal / 60), 'dominical_h': round(dominical / 60),
            'semanal_txt': _texto_horas(semanal), 'dominical_txt': _texto_horas(dominical),
            'total_txt': _texto_horas(total), 'promedio_txt': _texto_horas(promedio),
            'alta': bool(semanas) and promedio > maxima * 60,
        })
    filas = [f for f in filas if f['total']]
    filas.sort(key=lambda f: (-f['total'], f['nombre'].lower()))
    # El eje: de 10 en 10 horas hasta pasar la barra más alta.
    tope_h = max([f['semanal_h'] for f in filas] + [f['dominical_h'] for f in filas] + [0])
    tope = max(10, -(-tope_h // 10) * 10)
    for f in filas:
        f['pct_semanal'] = round(f['semanal'] / 60 * 100 / tope, 1)
        f['pct_dominical'] = round(f['dominical'] / 60 * 100 / tope, 1)
    return {
        'filas': filas,
        'marcas': [{'h': h, 'pct': round(h * 100 / tope, 1)} for h in range(tope, -1, -10)],
        'mes_nombre': f"{HistoricoClienteView.MESES[mes - 1]} de {anio}",
        'mes_valor': f"{anio}-{mes:02d}",
        'grupo': grupo,
        'maxima': maxima,
        'dias': dias,
        'futuro': dias == 0,
        'n_altas': sum(1 for f in filas if f['alta']),
    }


class TiempoLaboradoView(AdministradorRequiredMixin, View):
    """El gráfico de tiempo laborado del tablero (fragmento: cambia de mes y de grupo sin recargar)."""
    acceso = 'tablero.ver'
    def get(self, request):
        hoy = timezone.localdate()
        try:
            anio, mes = (int(x) for x in (request.GET.get('mes') or '').split('-'))
            datetime.date(anio, mes, 1)
        except ValueError:
            anio, mes = hoy.year, hoy.month
        grupo = request.GET.get('grupo')
        if grupo not in ('conductores', 'ayudantes', 'todos'):
            grupo = 'conductores'
        return render(request, 'gestion/partials/_tiempo_laborado.html',
                      {'tl': _tiempo_laborado(anio, mes, grupo)})


class DashboardView(AdministradorRequiredMixin, TemplateView):
    """
    Parte de operaciones: estadísticas clave de todo lo mapeado en el sistema
    (servicios, órdenes, actas, flota, personal, proveedores, PESV, cobranza y
    conciliación) más el centro de alertas accionable.

    ACCESO: ÚNICAMENTE el superusuario y el rol 'Administradores' (decisión del
    usuario, ago-2026). Aquí se resume TODO el negocio —cobranza, top de
    clientes, agenda con clientes y placas—, así que no lo ve nadie más: ni
    asesores, ni planificadores, ni los cargos sin módulo. El mixin lo bloquea
    en `dispatch`, así que da igual el método (GET, POST, HEAD) o que se
    escriba la URL a mano: quien no es administrador recibe 403 y quien no ha
    iniciado sesión va al login. A cada rol se le manda a SU pantalla desde
    `dashboard_redirect_view`, que es donde aterrizan al entrar.
    """
    acceso = 'tablero.ver'
    template_name = 'gestion/dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        hoy = timezone.localdate()
        inicio_mes = hoy.replace(day=1)
        context['hoy'] = hoy

        # ================= HOY (agenda operativa) =================
        # Cartera (nov-2026): a una asesora con el tablero abierto, las cifras
        # de clientes (servicios, órdenes, actas, cobranza) son solo las suyas.
        # Lo que no es de clientes (PESV, flota, personal, proveedores) es de
        # toda la empresa.
        usuario = self.request.user
        ordenes_visibles = solo_cartera(OrdenServicio.objects.all(), usuario)
        recorridos_visibles = solo_cartera(Recorrido.objects.all(), usuario, 'orden__cliente')
        recorridos_hoy = (
            recorridos_visibles.filter(fecha_recorrido=hoy)
            .exclude(orden__estado_orden='CANCELADA')
            .select_related('orden__cliente', 'vehiculo', 'conductor')
            .order_by('orden__fecha_creacion')
        )
        context['servicios_hoy'] = recorridos_hoy
        context['servicios_hoy_total'] = recorridos_hoy.count()
        vehiculos_en_ruta_hoy = (
            recorridos_hoy.exclude(vehiculo=None).values('vehiculo').distinct().count()
        )
        context['vehiculos_en_ruta_hoy'] = vehiculos_en_ruta_hoy

        # ================= ÓRDENES =================
        conteo_estados = dict(
            ordenes_visibles.values_list('estado_orden')
            .annotate(c=Count('numero_orden'))
        )
        colores_estado = {
            'PROGRAMADA': 'neutro', 'EN_EJECUCION': 'acero',
            'FINALIZADA': 'verde', 'CANCELADA': 'gris',
        }
        ordenes_por_estado = [{
            'codigo': codigo, 'label': label,
            'total': conteo_estados.get(codigo, 0),
            'tono': colores_estado.get(codigo, 'neutro'),
        } for codigo, label in OrdenServicio.ESTADO_ORDEN_CHOICES]
        context['ordenes_por_estado'] = ordenes_por_estado
        context['ordenes_estado_max'] = max([e['total'] for e in ordenes_por_estado] + [1])
        context['ordenes_total'] = sum(e['total'] for e in ordenes_por_estado)
        context['ordenes_activas'] = conteo_estados.get('EN_EJECUCION', 0)

        # ================= SERVICIOS (recorridos completados) =================
        completados = recorridos_visibles.filter(estado='COMPLETADO')
        context['servicios_completados_mes'] = completados.filter(
            fecha_recorrido__gte=inicio_mes, fecha_recorrido__lte=hoy
        ).count()
        context['servicios_completados_total'] = completados.count()

        # Actividad de los últimos 12 meses (incluye meses en cero).
        anio, mes = hoy.year, hoy.month
        claves_meses = []
        for _ in range(12):
            claves_meses.append((anio, mes))
            mes -= 1
            if mes == 0:
                mes, anio = 12, anio - 1
        claves_meses.reverse()
        desde = datetime.date(claves_meses[0][0], claves_meses[0][1], 1)
        conteo_meses = {
            (m.year, m.month): c for m, c in
            completados.filter(fecha_recorrido__gte=desde)
            .annotate(mes=TruncMonth('fecha_recorrido'))
            .values('mes').annotate(c=Count('id')).values_list('mes', 'c')
        }
        servicios_por_mes = [{
            'label': MESES_CORTOS[m - 1],
            'anio': a,
            'total': conteo_meses.get((a, m), 0),
            'actual': (a, m) == (hoy.year, hoy.month),
        } for a, m in claves_meses]
        context['servicios_por_mes'] = servicios_por_mes
        context['servicios_mes_max'] = max([x['total'] for x in servicios_por_mes] + [1])

        # Top clientes por servicios completados en el año.
        top_clientes = list(
            completados.filter(fecha_recorrido__year=hoy.year)
            .values('orden__cliente__nombre', 'orden__cliente_id')
            .annotate(total=Count('id')).order_by('-total')[:5]
        )
        context['top_clientes'] = top_clientes
        context['top_clientes_max'] = max([c['total'] for c in top_clientes] + [1])

        # ================= ACTAS DE SERVICIO =================
        actas_visibles = solo_cartera(Manifiesto.objects.all(), usuario, 'recorrido__orden__cliente')
        context['actas_firmadas'] = actas_visibles.filter(estado_firma='FIRMADO').count()
        context['actas_por_firmar'] = actas_visibles.filter(estado_firma='PENDIENTE_FIRMA').count()

        # ================= PESV (encuestas de cierre del conductor) =================
        # Una fila por pregunta: cuántas respuestas exigen atención este mes.
        # En fatiga, molestias y condición de riesgo la alerta es responder SÍ;
        # en las demás (pausas activas, tiempos, cabina, zonas de descanso), NO.
        encuestas_mes = EncuestaConductor.objects.filter(fecha_diligenciamiento__date__gte=inicio_mes)
        total_encuestas = encuestas_mes.count()
        etiquetas_pesv = ETIQUETAS_PESV
        pesv_preguntas = []
        for campo in EncuestaConductor.CAMPOS_PREGUNTAS:
            respuesta_alerta = 'SI' if campo in EncuestaConductor.PREGUNTAS_ALERTA_SI else 'NO'
            pesv_preguntas.append({
                'label': etiquetas_pesv[campo],
                'total': encuestas_mes.filter(**{campo: respuesta_alerta}).count(),
            })
        # Los preoperacionales del mes (oct-2026); el detalle y los meses
        # anteriores viven en la carpeta del PESV.
        preoperacionales_mes = list(
            Preoperacional.objects.filter(fecha_diligenciamiento__date__gte=inicio_mes)
            .prefetch_related('items'))
        context['pesv'] = {
            'encuestas_mes': total_encuestas,
            'preguntas': pesv_preguntas,
            'hallazgos': sum(p['total'] for p in pesv_preguntas),
            'casi_accidentes': encuestas_mes.filter(condicion_riesgo='SI').count(),
            'preoperacionales_mes': len(preoperacionales_mes),
            'no_aptos_mes': sum(1 for p in preoperacionales_mes if not p.apto),
            'pre_con_hallazgos_mes': sum(1 for p in preoperacionales_mes if p.tiene_hallazgos),
        }

        # ================= FLOTA =================
        vehiculos = list(Vehiculo.objects.all())
        operativos = [v for v in vehiculos if v.estado == 'OPERATIVO']
        flota = {
            'total': len(vehiculos),
            'operativos': len(operativos),
            'en_ruta_hoy': vehiculos_en_ruta_hoy,
            'disponibles': max(len(operativos) - vehiculos_en_ruta_hoy, 0),
            'mantenimiento': sum(1 for v in vehiculos if v.estado == 'MANTENIMIENTO'),
            'stand_by': sum(1 for v in vehiculos if v.estado == 'STAND_BY'),
        }
        context['flota'] = flota
        # Órdenes cuyo residuo sigue sin disponer: la tarjeta lleva a la lista
        # filtrada; se disponen desde el plan de trabajo o el panel.
        context['ordenes_sin_disponer'] = ordenes_visibles.filter(
            estado_disposicion='PENDIENTE').count()
        context['vehiculos_con_alerta'] = [v for v in vehiculos if v.tiene_alerta_documentos]

        # ================= PERSONAL =================
        docs_personal = _estado_documentos_personal()
        personal_ss_ok = sum(1 for d in docs_personal.values() if d['ss_al_dia'])
        context['personal'] = {
            'con_requisitos': len(docs_personal),
            'ss_al_dia': personal_ss_ok,
            'ss_pendiente': len(docs_personal) - personal_ss_ok,
            # El híbrido cuenta en los dos: puede ir en cualquiera de los puestos.
            'conductores': User.objects.filter(groups__name__in=GRUPOS_CONDUCTOR)
                                       .exclude(perfil__retirado=True).distinct().count(),
            'ayudantes': User.objects.filter(groups__name__in=GRUPOS_AYUDANTE)
                                     .exclude(perfil__retirado=True).distinct().count(),
        }
        personal_con_faltantes = [d for d in docs_personal.values() if d['faltan']]

        # ================= PROVEEDORES (dispositores) =================
        tipos_doc_proveedor = [t for t, _ in DocumentoDispositor.TIPO_CHOICES]
        proveedores = list(proveedores_visibles(
            self.request.user,
            Dispositor.objects.filter(tipo='PROVEEDOR', activo=True)
            .prefetch_related('documentos')
        ))
        proveedores_incompletos = [
            p for p in proveedores
            if {d.tipo for d in p.documentos.all()} < set(tipos_doc_proveedor)
        ]
        context['proveedores'] = {
            'activos': len(proveedores),
            'incompletos': len(proveedores_incompletos),
        }

        # ================= COBRANZA Y CONCILIACIÓN =================
        context['cobranza_pendiente'] = ordenes_visibles.filter(
            estado_pago='PENDIENTE'
        ).aggregate(total=Sum('valor_servicio'))['total'] or 0
        context['cobranza_prioritaria'] = (
            ordenes_visibles.filter(estado_orden='FINALIZADA', estado_pago='PENDIENTE')
            .select_related('cliente').order_by('fecha_creacion')[:6]
        )
        pendientes_conciliacion = (
            ordenes_visibles.filter(estado_conciliacion='PENDIENTE')
            .exclude(estado_orden='CANCELADA')
            .select_related('cliente').order_by('fecha_creacion')
        )
        context['pendientes_conciliacion_count'] = pendientes_conciliacion.count()

        # ================= CENTRO DE ALERTAS (cola accionable) =================
        # nivel 'err' = requiere acción ya; 'warn' = atender pronto.
        alertas = []
        if context['ordenes_sin_disponer']:
            n = context['ordenes_sin_disponer']
            alertas.append({
                'nivel': 'err', 'icono': 'bi-recycle',
                'texto': f"{n} orden{'es' if n != 1 else ''} sin disponer",
                'detalle': 'El residuo sigue pendiente; se registra desde el plan o el panel de disposiciones.',
                'url': reverse('gestion:trazabilidad_disposiciones'),
            })
        for v in context['vehiculos_con_alerta']:
            for d in v.documentos_por_vencer():
                vencido = d['vencido']
                alertas.append({
                    'nivel': 'err' if vencido else 'warn',
                    'icono': 'bi-file-earmark-x' if vencido else 'bi-clock-history',
                    'texto': (f"{v.placa}: {d['documento']} "
                              + (f"vencido hace {d['dias_abs']} día(s)" if vencido
                                 else f"vence en {d['dias_restantes']} día(s)")),
                    'detalle': d['fecha'].strftime('%d/%m/%Y'),
                    'url': reverse('gestion:actualizar_vehiculo', args=[v.pk]),
                })
        for info in personal_con_faltantes:
            sin_ss = not info['ss_al_dia']
            alertas.append({
                'nivel': 'err' if sin_ss else 'warn',
                'icono': 'bi-person-x' if sin_ss else 'bi-person-exclamation',
                'texto': f"{info['nombre']}: falta {', '.join(info['faltan']).lower()}",
                'detalle': '',
                'url': info['url'],
            })
        n = context['pendientes_conciliacion_count']
        if n:
            # Se nombran las primeras órdenes para saber CUÁLES son de un vistazo;
            # el enlace lleva al listado filtrado con todas.
            numeros = list(pendientes_conciliacion.values_list('numero_orden', flat=True)[:5])
            detalle = 'Orden' + ('es ' if len(numeros) > 1 else ' ')
            detalle += ', '.join(f'#{numero}' for numero in numeros)
            if n > len(numeros):
                detalle += f' y {n - len(numeros)} más'
            alertas.append({
                'nivel': 'warn', 'icono': 'bi-calculator',
                'texto': (f"{n} orden pendiente de conciliación (Transporte - Cantidad)" if n == 1
                          else f"{n} órdenes pendientes de conciliación (Transporte - Cantidad)"),
                'detalle': detalle,
                'url': reverse('gestion:lista_ordenes') + '?conciliacion=PENDIENTE',
            })
        n = context['actas_por_firmar']
        if n:
            alertas.append({
                'nivel': 'warn', 'icono': 'bi-pen',
                'texto': (f"{n} acta diligenciada espera la firma del cliente" if n == 1
                          else f"{n} actas diligenciadas esperan la firma del cliente"),
                'detalle': '',
                'url': reverse('gestion:lista_ordenes') + '?estado=EN_EJECUCION',
            })
        n = len(proveedores_incompletos)
        if n:
            alertas.append({
                'nivel': 'warn', 'icono': 'bi-recycle',
                'texto': (f"{n} proveedor con el expediente incompleto" if n == 1
                          else f"{n} proveedores con el expediente incompleto"),
                'detalle': ', '.join(p.nombre for p in proveedores_incompletos[:4]),
                'url': reverse('gestion:lista_dispositores'),
            })
        alertas.sort(key=lambda a: 0 if a['nivel'] == 'err' else 1)
        context['alertas'] = alertas[:14]
        context['alertas_criticas'] = sum(1 for a in alertas if a['nivel'] == 'err')
        context['alertas_restantes'] = max(len(alertas) - 14, 0)
        context['alertas_total'] = len(alertas)

        return context


# --- Vistas para Órdenes de Servicio ---
# Todas las vistas de gestión se protegen con LoginRequiredMixin.
# Se usa 'form_class' para conectar la vista con el formulario personalizado.
def _pendientes_orden(orden):
    """
    Qué le falta a la orden para quedar cerrada, en el orden natural en que
    ocurre: los datos del conductor, sus soportes, las fotos del ayudante, la
    firma del cliente, la encuesta de cierre y la conciliación. Se usa en la
    lista de órdenes como guía de lo que hay que perseguir.
    """
    faltan = []
    recorridos = list(orden.recorridos.all())
    actas = [getattr(r, 'manifiesto', None) for r in recorridos]
    actas = [a for a in actas if a is not None]

    if not actas or not any(_acta_lista_para_firmar(a) for a in actas):
        faltan.append({'etiqueta': 'Datos del acta', 'icono': 'bi-pencil-square'})
    elif not any(_acta_tiene_tiempos(a) for a in actas):
        # El conductor ya no los llena (oct-2026): quedan para el asesor.
        faltan.append({'etiqueta': 'Tiempos del acta', 'icono': 'bi-clock'})

    if orden.requiere_bascula and not orden.bascula_adjunto:
        faltan.append({'etiqueta': 'Tiquete de báscula', 'icono': 'bi-speedometer2'})
    if orden.requiere_registro_fotografico:
        # Una por cada punto que siga sin fotos (oct-2026).
        for grupo in orden.fotos_por_punto():
            if not grupo['suelto'] and not grupo['hecho']:
                faltan.append({'etiqueta': (f"Fotos de {grupo['nombre']}" if grupo['nombre']
                                            else 'Fotos del servicio'), 'icono': 'bi-camera'})

    # Fotos que le pidieron al ayudante y todavía no ha subido.
    programacion = getattr(orden, 'programacion_origen', None)
    if programacion is not None:
        pendientes_ayudante = 0
        for cuadrilla in programacion.cuadrillas.all():
            for slot in (1, 2):
                if cuadrilla.ayudante_de(slot) is None:
                    continue
                subidas = {f.novedad for f in cuadrilla.fotos_ayudantes.all()
                           if f.slot == slot}
                pendientes_ayudante += sum(
                    1 for pedida in cuadrilla.fotos_pedidas(slot)
                    if pedida['codigo'] not in subidas)
        if pendientes_ayudante:
            faltan.append({
                'etiqueta': f"Fotos del ayudante ({pendientes_ayudante})",
                'icono': 'bi-person-square',
            })

    if not actas or any(a.estado_firma != 'FIRMADO' for a in actas):
        faltan.append({'etiqueta': 'Firma del cliente', 'icono': 'bi-vector-pen'})

    # (El de un contratista no lleva encuesta de cierre: no hay conductor.)
    if any(getattr(r, 'encuesta_conductor', None) is None and not r.contratista_id
           for r in recorridos):
        faltan.append({'etiqueta': 'Encuesta de cierre', 'icono': 'bi-clipboard-check'})

    if orden.estado_conciliacion == 'PENDIENTE':
        faltan.append({'etiqueta': 'Conciliar cantidad', 'icono': 'bi-calculator'})

    return faltan


def _filtrar_ordenes(queryset, get):
    """
    Los filtros de la lista de Órdenes, compartidos con su Excel de servicios
    realizados (nov-2026): lo que se ve filtrado es lo que se descarga. El
    queryset debe traer anotada `fecha_servicio` (el primer recorrido).
    """
    from django.utils.dateparse import parse_date
    query = (get.get('q') or '').strip()
    if query:
        queryset = queryset.filter(
            Q(numero_orden__icontains=query) |
            Q(cliente__nombre__icontains=query)
        )
    if get.get('estado'):
        queryset = queryset.filter(estado_orden=get.get('estado'))
    if get.get('pago'):
        queryset = queryset.filter(estado_pago=get.get('pago'))
    # Conciliación de "Transporte - Cantidad".
    if get.get('conciliacion'):
        queryset = queryset.filter(estado_conciliacion=get.get('conciliacion'))
    # Órdenes SIN DISPONER: su residuo sigue pendiente. Es a donde navega
    # la tarjeta del tablero; se disponen desde el plan o el panel.
    if get.get('disposicion') == 'SIN_DISPONER':
        queryset = queryset.filter(estado_disposicion='PENDIENTE')
    # Rango por la fecha en que se PRESTÓ el servicio (nov-2026).
    desde = parse_date((get.get('desde') or '').strip())
    hasta = parse_date((get.get('hasta') or '').strip())
    if desde:
        queryset = queryset.filter(fecha_servicio__gte=desde)
    if hasta:
        queryset = queryset.filter(fecha_servicio__lte=hasta)
    return queryset


def _filas_servicios_realizados(get):
    """
    Una fila por orden YA PRESTADA (finalizada o con un recorrido completado;
    nunca canceladas), de la más vieja a la más nueva, con los filtros de la
    lista de Órdenes. Pedido de la clienta (nov-2026): orden, cliente, fecha
    del servicio, placa, residuo, cantidad conciliada, dispositor y fecha de
    la disposición, esta última SOLO si se hizo otro día que el servicio.
    """
    from django.db.models import Prefetch
    ordenes = (OrdenServicio.objects
               .annotate(fecha_servicio=Min('recorridos__fecha_recorrido'))
               .filter(Q(estado_orden='FINALIZADA') | Q(recorridos__estado='COMPLETADO'))
               .exclude(estado_orden='CANCELADA')
               .select_related('cliente', 'programacion_origen')
               .prefetch_related(
                   'recorridos__vehiculo', 'recorridos__manifiesto',
                   Prefetch('disposiciones',
                            queryset=DisposicionOrden.objects.filter(deshecha=False)
                            .select_related('dispositor').order_by('-fecha', '-pk'),
                            to_attr='disposiciones_vigentes'))
               .distinct())
    ordenes = _filtrar_ordenes(ordenes, get).order_by('fecha_servicio', 'numero_orden')

    filas = []
    for orden in ordenes:
        recorridos = list(orden.recorridos.all())
        actas = [getattr(r, 'manifiesto', None) for r in recorridos]
        actas = [a for a in actas if a is not None]
        programacion = getattr(orden, 'programacion_origen', None)
        # El residuo y la cantidad viven en la programación; las órdenes
        # históricas (sin programación) los traen en el acta.
        residuo = (programacion.transporte_tipo if programacion else '') or next(
            (a.transporte_tipo for a in actas if a.transporte_tipo), '')
        cantidad = (programacion.transporte_cantidad if programacion else '') or next(
            (a.transporte_cantidad for a in actas if a.transporte_cantidad), '')
        disposicion = orden.disposiciones_vigentes[0] if orden.disposiciones_vigentes else None
        fecha_disposicion = None
        if disposicion and disposicion.fecha != orden.fecha_servicio:
            fecha_disposicion = disposicion.fecha
        filas.append({
            'orden': orden.numero_orden,
            'cliente': orden.cliente.nombre,
            'fecha_servicio': orden.fecha_servicio,
            'placa': ', '.join(sorted({r.vehiculo.placa for r in recorridos if r.vehiculo_id})),
            'residuo': residuo,
            'cantidad': _cantidad_excel(cantidad),
            'dispositor': disposicion.dispositor.nombre if disposicion and disposicion.dispositor else '',
            'fecha_disposicion': fecha_disposicion,
        })
    return filas


def _cantidad_excel(texto):
    """La cantidad conciliada como número si se puede (para sumarla en Excel); si no, el texto tal cual."""
    from decimal import Decimal, InvalidOperation
    texto = (texto or '').strip()
    if not texto:
        return ''
    limpio = texto.replace(' ', '')
    if ',' in limpio and '.' in limpio:
        # El último separador es el decimal.
        if limpio.rfind(',') > limpio.rfind('.'):
            limpio = limpio.replace('.', '').replace(',', '.')
        else:
            limpio = limpio.replace(',', '')
    else:
        limpio = limpio.replace(',', '.')
    try:
        return Decimal(limpio)
    except InvalidOperation:
        return texto


class ServiciosRealizadosExcelView(AdministradorRequiredMixin, View):
    """
    Excel de los servicios realizados (pedido de la clienta, nov-2026), con
    los filtros puestos en la lista de Órdenes. SOLO administradores
    (decisión de Santiago): no declara `acceso`, así que a una asesora no se
    le puede ampliar.
    """

    def get(self, request):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        filas = _filas_servicios_realizados(request.GET)
        libro = Workbook()
        hoja = libro.active
        hoja.title = 'Servicios realizados'
        hoja.sheet_view.showGridLines = False

        cabeceras = ['# Orden', 'Cliente', 'Fecha del servicio', 'Placa',
                     'Nombre del residuo', 'Conciliación cantidad', 'Dispositor',
                     'Fecha de la disposición\n(cuando se hace otro día)']
        hoja.append(cabeceras)
        for celda in hoja[1]:
            celda.font = Font(bold=True, color='FFFFFF', size=10)
            celda.fill = PatternFill('solid', fgColor='2C4D9E')
            celda.alignment = Alignment(horizontal='center', vertical='center',
                                        wrap_text=True)
        hoja.row_dimensions[1].height = 32
        for f in filas:
            hoja.append([f['orden'], f['cliente'], f['fecha_servicio'], f['placa'],
                         f['residuo'], f['cantidad'], f['dispositor'],
                         f['fecha_disposicion']])
        borde = Side(style='thin', color='D6DDEA')
        for n, fila in enumerate(hoja.iter_rows(min_row=2), start=2):
            for celda in fila:
                celda.border = Border(bottom=borde, left=borde, right=borde)
                celda.alignment = Alignment(vertical='center', wrap_text=True)
                if n % 2 == 0:
                    celda.fill = PatternFill('solid', fgColor='F5F8FC')
                if celda.column in (3, 8):
                    celda.number_format = 'DD/MM/YYYY'
                    celda.alignment = Alignment(horizontal='center', vertical='center')
                elif celda.column in (1, 4):
                    celda.alignment = Alignment(horizontal='center', vertical='center',
                                                wrap_text=True)
        for i, ancho in enumerate([10, 38, 14, 14, 32, 14, 30, 22], start=1):
            hoja.column_dimensions[get_column_letter(i)].width = ancho
        hoja.freeze_panes = 'A2'
        hoja.auto_filter.ref = f"A1:H{len(filas) + 1}"

        flujo = BytesIO()
        libro.save(flujo)
        respuesta = HttpResponse(
            flujo.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        hoy = timezone.localdate()
        respuesta['Content-Disposition'] = (
            f'attachment; filename="servicios-realizados-{hoy:%Y-%m-%d}.xlsx"')
        return respuesta


class ListaOrdenesView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'ordenes.ver'
    model = OrdenServicio
    template_name = 'gestion/lista_ordenes.html'
    context_object_name = 'ordenes'
    # De la orden más alta a la más baja (el número es el consecutivo).
    ordering = ['-numero_orden']

    def get_queryset(self):
        # La fecha que se lista es la de REALIZACIÓN del servicio (la del
        # recorrido), no la de creación de la orden en el sistema.
        queryset = super().get_queryset().annotate(
            fecha_servicio=Min('recorridos__fecha_recorrido')
        ).select_related('cliente').prefetch_related(
            'recorridos__manifiesto', 'recorridos__encuesta_conductor',
            # «Qué falta» mira las fotos por sede sin una consulta por orden.
            'fotos_registro', 'puntos_registro',
            'programacion_origen__cuadrillas__fotos_ayudantes')
        # Cartera (oct-2026): la asesora solo ve las órdenes de sus clientes.
        queryset = solo_cartera(queryset, self.request.user)
        return _filtrar_ordenes(queryset, self.request.GET)

    # --- MÉTODO NUEVO PARA PASAR DATOS EXTRAS A LA PLANTILLA ---
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Pasamos las opciones de los modelos para construir los dropdowns
        context['estado_choices'] = OrdenServicio.ESTADO_ORDEN_CHOICES
        context['pago_choices'] = OrdenServicio.ESTADO_PAGO_CHOICES
        context['conciliacion_choices'] = OrdenServicio.CONCILIACION_CHOICES

        # Pasamos los valores actuales de los filtros para que se mantengan seleccionados
        context['current_estado'] = self.request.GET.get('estado', '')
        context['current_pago'] = self.request.GET.get('pago', '')
        context['current_conciliacion'] = self.request.GET.get('conciliacion', '')
        context['current_disposicion'] = self.request.GET.get('disposicion', '')
        context['current_desde'] = self.request.GET.get('desde', '')
        context['current_hasta'] = self.request.GET.get('hasta', '')
        # Lo que le falta a cada orden de ESTA página, como guía de seguimiento.
        # Se cuelga del propio objeto: en la plantilla no hay forma de buscar
        # en un diccionario por clave.
        for orden in context.get('ordenes', []):
            orden.pendientes = _pendientes_orden(orden)
            actas = [getattr(r, 'manifiesto', None) for r in orden.recorridos.all()]
            actas = [a for a in actas if a is not None]
            orden.acta_firmada = bool(actas) and all(
                a.estado_firma == 'FIRMADO' for a in actas)
            # Contenido del globo que se ve al pasar el cursor por la alerta.
            orden.pendientes_texto = '<br>'.join(
                f"· {p['etiqueta']}" for p in orden.pendientes)
        return context

# Las órdenes NO se crean a mano (se eliminó CrearOrdenView): siempre nacen de
# una programación, que valida personal/documentos y dispara los correos.
# ÚNICA excepción: las órdenes HISTÓRICAS (anteriores al consecutivo 22207),
# actas que ya se llenaron en físico y solo se archivan con su escaneo.
class OrdenHistoricaView(AsesorRequiredMixin, FormView):
    """
    Registra una orden anterior al arranque del sistema: número real del acta
    física, cliente, vehículo, fecha y el PDF/foto del acta. Queda finalizada
    y por fuera de conciliación y cobros; no dispara correos ni validaciones
    de personal.
    """
    acceso = 'ordenes.ver'
    template_name = 'gestion/orden_historica_form.html'
    form_class = OrdenHistoricaForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['usuario'] = self.request.user   # cartera: solo sus clientes
        return kwargs

    def form_valid(self, form):
        datos = form.cleaned_data
        with transaction.atomic():
            orden = OrdenServicio(
                numero_orden=datos['numero_orden'],
                cliente=datos['cliente'],
                asesor=self.request.user,
                direccion_servicio=datos.get('direccion_servicio') or '',
                descripcion=(datos['descripcion'] or
                             'Orden histórica: acta diligenciada en físico.'),
                estado_orden='FINALIZADA',
                estado_pago='PAGADO',
                estado_conciliacion='NO_APLICA',
                # Los datos operativos del acta física, si los trae: la orden
                # histórica guarda lo mismo que una normal.
                bascula=datos.get('bascula') or '',
                bascula_adjunto=datos.get('bascula_adjunto'),
                registro_fotografico=datos.get('registro_fotografico') or '',
            )
            orden.save()
            if datos.get('registro_fotografico_adjunto'):
                # Una orden histórica no tiene puntos marcados: es una foto general.
                FotoRegistro.objects.create(orden=orden, archivo=datos['registro_fotografico_adjunto'],
                                            subido_por=self.request.user, nota='Acta física')
            Recorrido.objects.create(
                orden=orden, vehiculo=datos['vehiculo'],
                conductor=datos.get('conductor'),
                ayudante=datos.get('ayudante'),
                ayudante2=datos.get('ayudante2'),
                fecha_recorrido=datos['fecha_servicio'], estado='COMPLETADO')
            DocumentoOrden.objects.create(
                orden=orden, archivo=datos['acta'],
                descripcion='Acta de servicio diligenciada en físico')
        messages.success(
            self.request,
            f"Orden histórica #{orden.numero_orden} registrada con su acta.")
        return redirect('gestion:detalle_orden', pk=orden.pk)


class CambiarNumeroOrdenView(AdministradorRequiredMixin, View):
    """
    Solo administradores: cambia el número (consecutivo) de una orden y la
    coloca en su sitio, corriendo un puesto las que estorben para que la
    numeración no quede con huecos ni repetidos.
    """
    acceso = 'ordenes.numero'
    def post(self, request, pk):
        orden = get_object_or_404(OrdenServicio, pk=pk)
        crudo = (request.POST.get('numero_orden') or '').strip()
        if not crudo.isdigit() or int(crudo) <= 0:
            messages.error(request, "Escribe un número de orden válido.")
            return redirect('gestion:detalle_orden', pk=orden.pk)

        nuevo = int(crudo)
        if nuevo == orden.numero_orden:
            messages.info(request, "La orden ya tiene ese número.")
            return redirect('gestion:detalle_orden', pk=orden.pk)

        movimientos = reubicar_orden(orden.numero_orden, nuevo)
        corridas = len(movimientos) - 1
        aviso = f"La orden #{orden.numero_orden} ahora es la #{nuevo}."
        if corridas:
            aviso += (f" Se corrieron {corridas} orden(es) un puesto para "
                      f"hacerle sitio.")
        messages.success(request, aviso)
        return redirect('gestion:detalle_orden', pk=nuevo)


def _sincronizar_orden_desde_programacion(programacion, orden):
    """
    Refleja en la orden y en su recorrido lo que se acaba de corregir en la
    programación, para que las dos no digan cosas distintas del mismo servicio.
    Devuelve los avisos que hay que darle al asesor.
    """
    avisos = []
    orden.cliente = programacion.cliente
    orden.direccion_servicio = programacion.direccion_del_servicio()
    orden.bascula = programacion.bascula
    orden.registro_fotografico = programacion.registro_fotografico
    campos = ['cliente', 'direccion_servicio', 'bascula', 'registro_fotografico']

    # Una orden HISTÓRICA nace en NO_APLICA porque no tenía programación. Al
    # editarla se le crea una, así que ya puede conciliarse como cualquier
    # otra: entra a la cola con la misma regla que al convertir (con cantidad
    # escrita, ya conciliada; sin ella, pendiente). Las demás órdenes no se
    # tocan: su estado lo maneja «Conciliar» (pedido del usuario, sep-2026).
    if orden.estado_conciliacion == 'NO_APLICA':
        cantidad = (programacion.transporte_cantidad or '').strip()
        orden.estado_conciliacion = 'CONCILIADA' if cantidad else 'PENDIENTE'
        campos.append('estado_conciliacion')
        if cantidad:
            orden.fecha_conciliacion = timezone.now()
            campos.append('fecha_conciliacion')
        avisos.append(
            "Esta orden histórica ya quedó conciliada con la cantidad de transporte."
            if cantidad else
            "Esta orden histórica entra a la cola de conciliación: ponle la "
            "cantidad de transporte cuando hagas el corte del mes."
        )
    # «NO HAY DISPOSICIÓN» (oct-2026): si al corregir la orden se marca que no
    # deja contenido, sale del pendiente; si se le cambia a otro destino con
    # NO, vuelve a quedar sin disponer. Solo mientras no tenga una disposición
    # registrada, y nunca en las históricas (nacieron fuera de este control).
    if not orden.disposiciones.filter(deshecha=False).exists():
        if orden.estado_disposicion == 'PENDIENTE' and programacion.sin_contenido_que_disponer:
            orden.estado_disposicion = 'NO_APLICA'
            campos.append('estado_disposicion')
            avisos.append("Con «NO HAY DISPOSICIÓN» la orden ya no queda sin disponer: "
                          "salió del apartado de Disposiciones.")
        elif (orden.estado_disposicion == 'NO_APLICA'
              and orden.pk >= OrdenServicio.NUMERO_INICIAL
              and programacion.requiere_disposicion_final == 'NO'
              and not programacion.sin_contenido_que_disponer):
            orden.estado_disposicion = 'PENDIENTE'
            campos.append('estado_disposicion')
            avisos.append(f"La orden #{orden.numero_orden} queda SIN DISPONER: regístrala "
                          "desde el plan de trabajo o el panel de disposiciones.")
    orden.save(update_fields=campos)
    # Los puntos con registro fotográfico también se reflejan.
    orden.puntos_registro.set(programacion.puntos_registro.all())

    # La cantidad de transporte corregida aquí también llega al acta que ya
    # existe, igual que al conciliar (caso real, dic-2026, orden 22414: se
    # concilió con 19660, se corrigió a 15660 editando la orden y el PDF del
    # acta siguió diciendo 19660). Con el campo vacío el acta no se toca.
    cantidad = (programacion.transporte_cantidad or '').strip()
    if cantidad:
        cambiadas = (Manifiesto.objects.filter(recorrido__orden=orden)
                     .exclude(transporte_cantidad=cantidad)
                     .update(transporte_cantidad=cantidad))
        if cambiadas:
            avisos.append(f"La cantidad de transporte ({cantidad}) también quedó en el acta de servicio.")

    recorrido = orden.recorridos.first()
    if programacion.es_especial and recorrido is not None:
        # La especial: su único recorrido va a nombre del contratista.
        recorrido.contratista = programacion.contratista
        recorrido.fecha_recorrido = programacion.fecha
        recorrido.save(update_fields=['contratista', 'fecha_recorrido'])
        return avisos
    cuadrilla = programacion.cuadrillas.first()
    if cuadrilla is None or recorrido is None:
        return avisos

    if recorrido.vehiculo_id != cuadrilla.vehiculo_id and recorrido.vehiculo_id:
        avisos.append(
            f"Cambiaste el vehículo del servicio: revisa el estado de carga de "
            f"{recorrido.vehiculo.placa} y de "
            f"{cuadrilla.vehiculo.placa if cuadrilla.vehiculo else 'el nuevo'} "
            f"en su expediente."
        )
    if recorrido.conductor_id != cuadrilla.conductor_id:
        avisos.append(
            "Cambiaste el conductor: usa «Reenviar correo al conductor» en la "
            "orden para avisarle al nuevo."
        )

    recorrido.vehiculo = cuadrilla.vehiculo
    recorrido.conductor = cuadrilla.conductor
    recorrido.ayudante = cuadrilla.ayudante
    recorrido.ayudante2 = cuadrilla.ayudante2
    recorrido.fecha_recorrido = programacion.fecha
    recorrido.save()
    return avisos


class ActualizarOrdenView(AsesorRequiredMixin, View):
    """
    Corrige una orden con el MISMO formulario de la programación, ya lleno:
    una vez generada la orden, la programación queda de solo lectura y este es
    el único sitio donde se arregla lo que quedó mal (horas, sitio de inicio,
    checklist, cursos, disposición final, cuadrilla...). Al guardar, la orden y
    su recorrido se actualizan con lo corregido.

    Una orden HISTÓRICA no nació de una programación, pero se edita con el
    MISMO formulario (decisión del usuario, ago-2026): al abrirla se arma su
    programación —sembrada con lo que la orden ya sabe— y al guardar queda
    enlazada como la de cualquier orden. En históricas no se valida SS ni
    cursos (el servicio ya pasó, y pudo atenderlo personal hoy retirado).
    """
    acceso = 'ordenes.editar'
    template_name = 'gestion/form_programacion.html'

    @staticmethod
    def _es_historica(orden):
        return orden.pk < OrdenServicio.NUMERO_INICIAL

    def _programacion(self, orden):
        """La programación de la orden; para una histórica, una SIN GUARDAR
        sembrada con los datos que la orden ya tiene."""
        programacion = getattr(orden, 'programacion_origen', None)
        if programacion is not None:
            return programacion
        if not self._es_historica(orden):
            return None
        recorrido = orden.recorridos.first()
        return Programacion(
            cliente=orden.cliente,
            fecha=(recorrido.fecha_recorrido if recorrido
                   else timezone.localdate()),
            direccion=orden.direccion_servicio,
            bascula=orden.bascula,
            registro_fotografico=orden.registro_fotografico,
            estado='CONVERTIDA',
        )

    def _cuadrilla(self, orden, programacion):
        """La cuadrilla a editar; para una histórica sin programación guardada,
        una SIN GUARDAR sembrada desde el recorrido."""
        if programacion.pk:
            return programacion.cuadrillas.first()
        recorrido = orden.recorridos.first()
        if recorrido is None:
            return None
        return ProgramacionCuadrilla(
            conductor=recorrido.conductor, vehiculo=recorrido.vehiculo,
            ayudante=recorrido.ayudante, ayudante2=recorrido.ayudante2)

    def _contexto(self, orden, programacion, form=None, cuadrilla_form=None):
        especial = programacion.es_especial
        contexto = {
            'form': form or ProgramacionForm(instance=programacion, usuario=self.request.user,
                                             especial=especial),
            'cuadrilla_form': None if especial else (cuadrilla_form or ProgramacionCuadrillaForm(
                prefix='cuadrilla', instance=self._cuadrilla(orden, programacion),
                historica=self._es_historica(orden))),
            'especial': especial,
            'object': programacion,
            # La plantilla se comparte con la programación: esta bandera cambia
            # los textos y el botón de volver.
            'desde_orden': orden,
        }
        _contexto_programacion(contexto, self.request.user)
        return contexto

    def get(self, request, pk):
        orden = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), request.user), pk=pk)
        programacion = self._programacion(orden)
        if programacion is None:
            return render(request, 'gestion/form_orden.html', {
                'form': OrdenServicioForm(instance=orden, usuario=request.user), 'object': orden})
        return render(request, self.template_name,
                      self._contexto(orden, programacion))

    def post(self, request, pk):
        orden = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), request.user), pk=pk)
        programacion = self._programacion(orden)
        historica = self._es_historica(orden)

        if programacion is None:
            form = OrdenServicioForm(request.POST, instance=orden, usuario=request.user)
            if form.is_valid():
                form.save()
                messages.success(request, "Orden actualizada.")
                return redirect('gestion:detalle_orden', pk=orden.pk)
            return render(request, 'gestion/form_orden.html',
                          {'form': form, 'object': orden})

        especial = programacion.es_especial
        form = ProgramacionForm(request.POST, instance=programacion, usuario=request.user,
                                especial=especial)
        cuadrilla_form = None if especial else ProgramacionCuadrillaForm(
            request.POST, prefix='cuadrilla',
            instance=self._cuadrilla(orden, programacion),
            historica=historica)
        if not (form.is_valid() and (cuadrilla_form is None or cuadrilla_form.is_valid())):
            return render(request, self.template_name,
                          self._contexto(orden, programacion, form, cuadrilla_form))

        # Las mismas exigencias que al programar: sin SS vigente ni los cursos
        # requeridos, no se guarda. En una HISTÓRICA no aplican: el servicio ya
        # pasó y se registra lo que dice el acta física. La especial no lleva
        # personal de SOLMED.
        if not historica and not especial:
            cursos_ok = _validar_cursos_cuadrilla(form, cuadrilla_form)
            ss_ok = _validar_ss_cuadrilla(form, cuadrilla_form)
            if not (cursos_ok and ss_ok):
                messages.error(
                    request,
                    "No se guardó: revisa la documentación del personal asignado "
                    "(seguridad social vigente y cursos exigidos)."
                )
                return render(request, self.template_name,
                              self._contexto(orden, programacion, form, cuadrilla_form))

        with transaction.atomic():
            programacion = form.save(commit=False)
            # Para la histórica: queda enlazada y convertida, como cualquiera.
            programacion.estado = 'CONVERTIDA'
            programacion.orden = orden
            if programacion.creado_por_id is None:
                programacion.creado_por = request.user
            programacion.save()
            form.save_m2m()   # los puntos con registro fotográfico
            if cuadrilla_form is not None:
                cuadrilla = cuadrilla_form.save(commit=False)
                cuadrilla.programacion = programacion
                cuadrilla.save()
            avisos = _sincronizar_orden_desde_programacion(programacion, orden)

        messages.success(
            request, f"Orden #{orden.numero_orden} actualizada.")
        for aviso in avisos:
            messages.warning(request, aviso)
        return redirect('gestion:detalle_orden', pk=orden.pk)

def _contactos_cliente(cliente):
    """Los contactos del cliente por área, saltando los que están vacíos."""
    areas = [
        ('Principal', 'persona_contacto', 'cargo_contacto', 'email', 'telefono'),
        ('Comercial', 'comercial_nombre', 'comercial_cargo', 'comercial_correo', 'comercial_telefono'),
        ('Contabilidad', 'contab_nombre', 'contab_cargo', 'contab_correo', 'contab_telefono'),
        ('Ambiental', 'ambiental_nombre', 'ambiental_cargo', 'ambiental_correo', 'ambiental_telefono'),
        ('SST', 'sst_nombre', 'sst_cargo', 'sst_correo', 'sst_telefono'),
    ]
    contactos = []
    for etiqueta, campo_nombre, campo_cargo, campo_correo, campo_tel in areas:
        nombre = (getattr(cliente, campo_nombre, '') or '').strip()
        correo = (getattr(cliente, campo_correo, '') or '').strip()
        telefono = (getattr(cliente, campo_tel, '') or '').strip()
        if not (nombre or correo or telefono):
            continue
        contactos.append({
            'etiqueta': etiqueta,
            'nombre': nombre or '—',
            'cargo': (getattr(cliente, campo_cargo, '') or '').strip(),
            'correo': correo,
            'telefono': telefono,
        })
    return contactos


class FichaClienteView(AsesorRequiredMixin, PaginadoMixin, ListView):
    """
    Expediente del cliente: su centro de control. Reúne los indicadores del
    histórico (servicios, satisfacción, conciliación), las gráficas, la lista
    paginada y filtrable de TODAS sus órdenes, y sus datos de contacto, sedes,
    terceros y documentos.
    """
    acceso = 'clientes.ver'
    model = OrdenServicio
    template_name = 'gestion/ficha_cliente.html'
    context_object_name = 'ordenes'
    paginate_by = 15

    # Los once aspectos de la encuesta de satisfacción del acta, en el orden
    # en que se le preguntan al cliente.
    ASPECTOS = [
        ('eval_atencion', 'Atención'),
        ('eval_amabilidad', 'Amabilidad'),
        ('eval_solucion_inquietudes', 'Solución de inquietudes'),
        ('eval_asesoria', 'Asesoría'),
        ('eval_puntualidad', 'Puntualidad'),
        ('eval_calidad_servicio', 'Calidad del servicio'),
        ('eval_oportunidad', 'Oportunidad'),
        ('eval_cumplimiento_condiciones', 'Cumplimiento de condiciones'),
        ('eval_solucion_problemas', 'Solución de problemas'),
        ('eval_volveria_contratar', 'Volvería a contratar'),
        ('eval_nos_recomendaria', 'Nos recomendaría'),
    ]

    def get_cliente(self):
        if not hasattr(self, '_cliente'):
            self._cliente = get_object_or_404(clientes_de(self.request.user), pk=self.kwargs['pk'])
        return self._cliente

    def _ordenes_del_cliente(self):
        """Todas las órdenes del cliente, con la fecha del servicio anotada."""
        return (OrdenServicio.objects
                .filter(cliente=self.get_cliente())
                .annotate(fecha_servicio=Min('recorridos__fecha_recorrido')))

    def get_queryset(self):
        qs = self._ordenes_del_cliente().prefetch_related(
            'recorridos__vehiculo', 'recorridos__manifiesto')
        pedido = self.request.GET
        if pedido.get('estado'):
            qs = qs.filter(estado_orden=pedido['estado'])
        if pedido.get('conciliacion'):
            qs = qs.filter(estado_conciliacion=pedido['conciliacion'])
        if pedido.get('anio'):
            qs = qs.filter(recorridos__fecha_recorrido__year=pedido['anio'])
        texto = (pedido.get('q') or '').strip()
        if texto:
            qs = qs.filter(
                Q(numero_orden__icontains=texto) |
                Q(direccion_servicio__icontains=texto))
        # Sin huecos ni repetidos al paginar: la más reciente primero.
        return qs.order_by('-numero_orden').distinct()

    def _indicadores(self, ordenes):
        """Las cifras de la cabecera, sobre TODO el histórico (sin filtros)."""
        hoy = timezone.localdate()
        recorridos = Recorrido.objects.filter(orden__cliente=self.get_cliente())
        firmadas = Manifiesto.objects.filter(
            recorrido__orden__cliente=self.get_cliente(), estado_firma='FIRMADO')

        promedios = firmadas.aggregate(
            **{campo: Avg(campo) for campo, _ in self.ASPECTOS})
        valores = [v for v in promedios.values() if v is not None]
        satisfaccion = sum(valores) / len(valores) if valores else None

        ultimo = recorridos.order_by('-fecha_recorrido').first()
        return {
            'total_ordenes': ordenes.count(),
            'ordenes_anio': ordenes.filter(
                recorridos__fecha_recorrido__year=hoy.year).distinct().count(),
            'ultimo_servicio': ultimo.fecha_recorrido if ultimo else None,
            'satisfaccion': satisfaccion,
            'actas_firmadas': firmadas.count(),
            'por_conciliar': ordenes.filter(estado_conciliacion='PENDIENTE').count(),
            'por_firmar': Manifiesto.objects.filter(
                recorrido__orden__cliente=self.get_cliente(),
                estado_firma='PENDIENTE_FIRMA').count(),
        }, promedios

    def _servicios_por_mes(self):
        """Los últimos 12 meses de servicios (incluidos los meses en cero)."""
        hoy = timezone.localdate()
        primero = (hoy.replace(day=1) - datetime.timedelta(days=334)).replace(day=1)
        filas = (Recorrido.objects
                 .filter(orden__cliente=self.get_cliente(),
                         fecha_recorrido__gte=primero)
                 .annotate(mes=TruncMonth('fecha_recorrido'))
                 .values('mes').annotate(n=Count('id')).order_by('mes'))
        conteo = {f['mes'].strftime('%Y-%m'): f['n'] for f in filas if f['mes']}

        MESES = ['ene', 'feb', 'mar', 'abr', 'may', 'jun',
                 'jul', 'ago', 'sep', 'oct', 'nov', 'dic']
        etiquetas, datos = [], []
        cursor = primero
        for _ in range(12):
            etiquetas.append(f"{MESES[cursor.month - 1]} {cursor.year % 100:02d}")
            datos.append(conteo.get(cursor.strftime('%Y-%m'), 0))
            # Primer día del mes siguiente.
            cursor = (cursor.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        return etiquetas, datos

    def _servicios_por_lugar(self):
        """Dónde se le presta el servicio: sede, tercero o dirección."""
        conteo = {}
        for orden in (OrdenServicio.objects
                      .filter(cliente=self.get_cliente())
                      .select_related('programacion_origen__sede_cliente',
                                      'programacion_origen__tercero')):
            programacion = getattr(orden, 'programacion_origen', None)
            if programacion is not None and programacion.sede_cliente_id:
                lugar = programacion.sede_cliente.nombre
            elif programacion is not None and programacion.tercero_id:
                lugar = f"{programacion.tercero.nombre} (tercero)"
            else:
                lugar = orden.direccion_servicio or 'Sin lugar registrado'
            conteo[lugar] = conteo.get(lugar, 0) + 1
        # Los ocho lugares más frecuentes; el resto se agrupa.
        ordenado = sorted(conteo.items(), key=lambda par: -par[1])
        principales, resto = ordenado[:8], ordenado[8:]
        if resto:
            principales.append(('Otros lugares', sum(n for _l, n in resto)))
        return [l for l, _n in principales], [n for _l, n in principales]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cliente = self.get_cliente()
        todas = self._ordenes_del_cliente()
        indicadores, promedios = self._indicadores(todas)

        etiquetas_mes, datos_mes = self._servicios_por_mes()
        lugares, datos_lugar = self._servicios_por_lugar()
        aspectos = [
            {'etiqueta': etiqueta, 'valor': round(promedios[campo], 2)}
            for campo, etiqueta in self.ASPECTOS if promedios.get(campo) is not None
        ]

        anios = sorted(
            {f['anio'] for f in Recorrido.objects
             .filter(orden__cliente=cliente)
             .annotate(anio=ExtractYear('fecha_recorrido'))
             .values('anio') if f['anio']},
            reverse=True)

        context.update({
            'cliente': cliente,
            'indicadores': indicadores,
            'aspectos': aspectos,
            'anios': anios,
            'estado_choices': OrdenServicio.ESTADO_ORDEN_CHOICES,
            'conciliacion_choices': OrdenServicio.CONCILIACION_CHOICES,
            'filtros': {
                'q': self.request.GET.get('q', ''),
                'estado': self.request.GET.get('estado', ''),
                'conciliacion': self.request.GET.get('conciliacion', ''),
                'anio': self.request.GET.get('anio', ''),
            },
            'hay_filtros': any(self.request.GET.get(c) for c in
                               ('q', 'estado', 'conciliacion', 'anio')),
            # Series para las gráficas (las publica {{ graficas|json_script }}).
            'graficas': ({
                'meses': {'etiquetas': etiquetas_mes, 'datos': datos_mes},
                'lugares': {'etiquetas': lugares, 'datos': datos_lugar},
                'aspectos': {
                    'etiquetas': [a['etiqueta'] for a in aspectos],
                    'datos': [a['valor'] for a in aspectos],
                },
            }),
            'contactos': _contactos_cliente(cliente),
            'sedes': cliente.sedes.all(),
            'terceros': cliente.terceros.all(),
            'documentos_ambientales': cliente.documentos_ambientales.all(),
            'correos_enviados': _sin_facturacion(EnvioCorreo.objects.filter(
                cliente=cliente), self.request.user).order_by('-fecha')[:5],
        })
        return context


# --- Vistas para Vehículos ---
class HistoricoClienteView(AsesorRequiredMixin, PaginadoMixin, ListView):
    """
    El histórico completo de órdenes de UN cliente, pensado para revisarlo por
    MES: se elige año y mes, y una regleta muestra cuántos servicios tuvo cada
    mes del año elegido para saltar directo. Mismo acceso que la ficha del
    cliente (solo gestión: administradores, asesores y superusuario).
    """
    acceso = 'clientes.ver'
    model = OrdenServicio
    template_name = 'gestion/historico_cliente.html'
    context_object_name = 'ordenes'
    paginate_by = 25

    MESES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio',
             'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']

    def get_cliente(self):
        if not hasattr(self, '_cliente'):
            self._cliente = get_object_or_404(clientes_de(self.request.user), pk=self.kwargs['pk'])
        return self._cliente

    def _anio_mes(self):
        """El (año, mes) pedidos, saneados; mes None = todo el año."""
        pedido = self.request.GET
        try:
            anio = int(pedido.get('anio', ''))
        except ValueError:
            anio = timezone.localdate().year
        try:
            mes = int(pedido.get('mes', ''))
        except ValueError:
            mes = None
        return anio, (mes if mes and 1 <= mes <= 12 else None)

    def get_queryset(self):
        anio, mes = self._anio_mes()
        qs = (OrdenServicio.objects
              .filter(cliente=self.get_cliente(),
                      recorridos__fecha_recorrido__year=anio)
              .annotate(fecha_servicio=Min('recorridos__fecha_recorrido'))
              .prefetch_related('recorridos__vehiculo', 'recorridos__manifiesto'))
        if mes:
            qs = qs.filter(recorridos__fecha_recorrido__month=mes)
        return qs.order_by('-numero_orden').distinct()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cliente = self.get_cliente()
        anio, mes = self._anio_mes()

        # Los años con servicio, para el selector (si no hay ninguno, el actual).
        anios = sorted(
            {f['anio'] for f in Recorrido.objects.filter(orden__cliente=cliente)
             .annotate(anio=ExtractYear('fecha_recorrido')).values('anio')
             if f['anio']}, reverse=True) or [anio]

        # La regleta: cuántos servicios tuvo cada mes del año elegido. Cuenta
        # ÓRDENES (no recorridos) para que cuadre con la tabla de abajo.
        filas = (OrdenServicio.objects
                 .filter(cliente=cliente, recorridos__fecha_recorrido__year=anio)
                 .annotate(mes_servicio=Min('recorridos__fecha_recorrido__month'))
                 .values_list('numero_orden', 'mes_servicio'))
        conteo = {}
        for _numero, mes_servicio in filas:
            if mes_servicio:
                conteo[mes_servicio] = conteo.get(mes_servicio, 0) + 1
        meses = [{'numero': i + 1, 'nombre': nombre,
                  'total': conteo.get(i + 1, 0), 'activo': (i + 1) == mes}
                 for i, nombre in enumerate(self.MESES)]

        context.update({
            'cliente': cliente,
            'anio': anio, 'mes': mes,
            'mes_nombre': self.MESES[mes - 1] if mes else None,
            'anios': anios,
            'meses': meses,
            'total_anio': sum(m['total'] for m in meses),
        })
        return context


class ListaVehiculosView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'vehiculos.ver'
    model = Vehiculo
    template_name = 'gestion/lista_vehiculos.html'
    context_object_name = 'vehiculos'
    # Orden estable: sin él la paginación puede repetir o saltarse filas.
    ordering = ['placa']

    def get_queryset(self):
        # Nov-2026: el asesor ve solo los vehículos que tiene marcados.
        return vehiculos_visibles(self.request.user, super().get_queryset())

class CrearVehiculoView(AsesorRequiredMixin, CreateView):
    acceso = 'vehiculos.editar'
    model = Vehiculo
    form_class = VehiculoForm
    template_name = 'gestion/form_vehiculo.html'
    success_url = reverse_lazy('gestion:lista_vehiculos')

    def form_valid(self, form):
        respuesta = super().form_valid(form)
        # Nov-2026: nace oculto para las asesoras, salvo para quien lo crea.
        from .accesos import claves_de_un_vehiculo
        _marcar_para_quien_lo_crea(self.request.user, self.object.pk, claves_de_un_vehiculo(self.object.pk))
        return respuesta

class ActualizarVehiculoView(AsesorRequiredMixin, UpdateView):
    acceso = 'vehiculos.editar'
    model = Vehiculo
    form_class = VehiculoForm
    template_name = 'gestion/form_vehiculo.html'
    success_url = reverse_lazy('gestion:lista_vehiculos')

    def get_queryset(self):
        return vehiculos_visibles(self.request.user, super().get_queryset())

    def get_form(self, form_class=None):
        # Nov-2026: el documento que no tiene marcado no lo puede reemplazar.
        from .accesos import TIPOS_DOCUMENTO_VEHICULO
        form = super().get_form(form_class)
        for tipo, _nombre, campo in TIPOS_DOCUMENTO_VEHICULO:
            if not puede_ver_documento_vehiculo(self.request.user, self.object.pk, tipo):
                form.fields.pop(campo, None)
        return form

# --- Vistas para Clientes ---
class ListaClientesView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'clientes.ver'
    model = Cliente
    template_name = 'gestion/lista_clientes.html'
    context_object_name = 'clientes'
    ordering = ['nombre']

    def get_queryset(self):
        """Busca por razón social, sigla, NIT, ciudad o persona de contacto."""
        # Cartera (oct-2026): la asesora solo ve sus clientes.
        queryset = solo_cartera(super().get_queryset(), self.request.user, 'pk').prefetch_related('asesoras')
        q = self.request.GET.get('q', '').strip()
        if q:
            queryset = queryset.filter(
                Q(nombre__icontains=q) | Q(sigla__icontains=q)
                | Q(identificacion__icontains=q) | Q(ciudad__icontains=q)
                | Q(persona_contacto__icontains=q)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['q'] = self.request.GET.get('q', '')
        return context


class ClienteFormMixin:
    """
    Maneja, además del cliente:
      - Las SEDES y los TERCEROS del cliente (formsets inline).
      - La carga MÚLTIPLE de documentos ambientales ('documentos_ambientales') y
        la eliminación de los marcados ('eliminar_doc_ambiental').
    """
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['usuario'] = self.request.user   # decide si puede asignar asesoras
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'sede_formset' not in context:
            if self.request.method == 'POST':
                context['sede_formset'] = SedeFormSet(
                    self.request.POST, instance=self.object, prefix='sede'
                )
            else:
                context['sede_formset'] = SedeFormSet(instance=self.object, prefix='sede')
        if 'tercero_formset' not in context:
            if self.request.method == 'POST':
                context['tercero_formset'] = TerceroFormSet(
                    self.request.POST, instance=self.object, prefix='tercero'
                )
            else:
                context['tercero_formset'] = TerceroFormSet(instance=self.object, prefix='tercero')
        if 'doc_correo_formset' not in context:
            if self.request.method == 'POST':
                context['doc_correo_formset'] = DocumentoCorreoFormSet(
                    self.request.POST, self.request.FILES, instance=self.object, prefix='doccorreo'
                )
            else:
                context['doc_correo_formset'] = DocumentoCorreoFormSet(instance=self.object, prefix='doccorreo')
        return context

    def form_valid(self, form):
        # El cliente aún sin guardar, para enlazar los formsets.
        self.object = form.save(commit=False)
        sede_formset = SedeFormSet(self.request.POST, instance=self.object, prefix='sede')
        tercero_formset = TerceroFormSet(self.request.POST, instance=self.object, prefix='tercero')
        doc_correo_formset = DocumentoCorreoFormSet(
            self.request.POST, self.request.FILES, instance=self.object, prefix='doccorreo'
        )
        # Cliente + sedes + terceros + documentos se validan juntos: si algo falla, no se guarda nada.
        if not (sede_formset.is_valid() and tercero_formset.is_valid() and doc_correo_formset.is_valid()):
            return self.render_to_response(self.get_context_data(
                form=form, sede_formset=sede_formset, tercero_formset=tercero_formset,
                doc_correo_formset=doc_correo_formset
            ))
        self.object.save()
        form.save_m2m()   # las asesoras (el campo solo lo tiene un administrador)
        # Cartera (oct-2026): el cliente que crea una asesora queda en su
        # cartera, si no, se le perdería de vista al guardarlo.
        if tiene_cartera(self.request.user):
            self.object.asesoras.add(self.request.user)
        elif not self.object.asesoras.exists():
            messages.warning(
                self.request,
                "Este cliente no tiene asesora comercial asignada: ninguna asesora lo "
                "verá hasta que se le asigne una en la pestaña «Asesora comercial».")
        for fs in (sede_formset, tercero_formset, doc_correo_formset):
            fs.instance = self.object
            fs.save()

        # Documentos ambientales (carga múltiple + eliminación de los marcados).
        ids_eliminar = self.request.POST.getlist('eliminar_doc_ambiental')
        if ids_eliminar:
            self.object.documentos_ambientales.filter(pk__in=ids_eliminar).delete()
        for archivo in self.request.FILES.getlist('documentos_ambientales'):
            DocumentoAmbientalCliente.objects.create(cliente=self.object, archivo=archivo)

        messages.success(self.request, "Cliente guardado.")
        return HttpResponseRedirect(self.get_success_url())


class CrearClienteView(ClienteFormMixin, AsesorRequiredMixin, CreateView):
    acceso = 'clientes.editar'
    model = Cliente
    form_class = ClienteForm
    template_name = 'gestion/form_cliente.html'
    success_url = reverse_lazy('gestion:lista_clientes')

class ActualizarClienteView(ClienteFormMixin, AsesorRequiredMixin, UpdateView):
    acceso = 'clientes.editar'
    model = Cliente
    form_class = ClienteForm
    template_name = 'gestion/form_cliente.html'
    success_url = reverse_lazy('gestion:lista_clientes')

    def get_queryset(self):
        return clientes_de(self.request.user)   # cartera: un cliente ajeno no existe


def _placa_partes(placa):
    """
    La placa como va impresa: las letras y los números separados. En la placa
    colombiana van con un punto en medio; si no se puede separar, se devuelve
    entera.
    """
    texto = (placa or '').strip().upper()
    coincide = re.match(r'^([A-Z]+)[\s\-·]*([0-9A-Z]+)$', texto)
    if coincide:
        return coincide.group(1), coincide.group(2)
    return texto, ''


def _documentos_vehiculo(vehiculo):
    """Los papeles del camión con su vigencia, para el semáforo del expediente."""
    hoy = timezone.localdate()
    filas = []
    for nombre, fecha, archivo in (
        ('SOAT', vehiculo.fecha_vencimiento_soat, vehiculo.archivo_soat),
        ('Tecnomecánica', vehiculo.fecha_vencimiento_tecnomecanica,
         vehiculo.archivo_tecnomecanica),
    ):
        tipo = 'SOAT' if nombre == 'SOAT' else 'TECNOMECANICA'
        if fecha is None:
            nivel, titular, detalle = 'vacio', 'Sin fecha', 'Regístrala al editar'
        else:
            dias = (fecha - hoy).days
            if dias < 0:
                nivel = 'alto'
                titular = 'Vencido'
                detalle = f"hace {abs(dias)} día{'s' if abs(dias) != 1 else ''}"
            elif dias <= Vehiculo.DIAS_ALERTA_VENCIMIENTO:
                nivel = 'aviso'
                titular = f"{dias} día{'s' if dias != 1 else ''}"
                detalle = 'para vencerse'
            else:
                nivel = 'ok'
                titular = 'Vigente'
                detalle = f"{dias} días por delante"
        filas.append({
            'nombre': nombre, 'nivel': nivel, 'titular': titular,
            'detalle': detalle, 'fecha': fecha, 'archivo': archivo, 'tipo': tipo,
        })
    filas.append({
        'nombre': 'Tarjeta de propiedad',
        'nivel': 'ok' if vehiculo.archivo_tarjeta else 'vacio',
        'titular': 'Adjunta' if vehiculo.archivo_tarjeta else 'Sin adjuntar',
        'detalle': 'No vence' if vehiculo.archivo_tarjeta else 'Súbela al editar',
        'fecha': None, 'archivo': vehiculo.archivo_tarjeta, 'tipo': 'TARJETA',
    })
    return filas


def _puede_programarse(vehiculo):
    """
    La pregunta que trae al asesor a esta pantalla: ¿mando este camión hoy?
    Devuelve el veredicto y los motivos concretos, sin inventar política:
    lo vencido o fuera de servicio frena; lo que está por vencer o la carga
    pendiente solo advierten.
    """
    frenos, avisos = [], []
    if vehiculo.estado != 'OPERATIVO':
        frenos.append(f"Está marcado como {vehiculo.get_estado_display().lower()}.")
    for alerta in vehiculo.documentos_por_vencer():
        dias = alerta['dias_abs']
        plural = 's' if dias != 1 else ''
        if alerta['vencido']:
            frenos.append(
                f"El {alerta['documento']} venció hace {dias} día{plural} "
                f"({alerta['fecha']:%d/%m/%Y}).")
        else:
            avisos.append(
                f"El {alerta['documento']} vence en {dias} día{plural} "
                f"({alerta['fecha']:%d/%m/%Y}).")
    if frenos:
        return {'nivel': 'alto', 'titulo': 'No debería salir',
                'motivos': frenos + avisos}
    if avisos:
        return {'nivel': 'aviso', 'titulo': 'Revísalo antes de programarlo',
                'motivos': avisos}
    # En verde el motivo no repite el título: dice QUÉ se revisó.
    return {'nivel': 'ok', 'titulo': 'Listo para programar',
            'motivos': ['SOAT y tecnomecánica vigentes.']}


class VehiculoDetailView(AsesorRequiredMixin, DetailView):
    acceso = 'vehiculos.ver'
    model = Vehiculo
    template_name = 'gestion/vehiculo_detail.html'
    context_object_name = 'vehiculo'

    def get_queryset(self):
        return vehiculos_visibles(self.request.user, super().get_queryset())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        vehiculo = self.get_object()

        # --- Lógica de Agenda Diaria (ya es correcta) ---
        fecha_str = self.request.GET.get('fecha')
        if fecha_str:
            fecha_seleccionada = datetime.datetime.strptime(fecha_str, '%Y-%m-%d').date()
        else:
            fecha_seleccionada = timezone.localdate()
        
        context['fecha_seleccionada'] = fecha_seleccionada
        # Cartera (nov-2026): la asesora solo ve en el vehículo los servicios
        # de sus clientes; a los demás roles no les cambia nada.
        recorridos = solo_cartera(Recorrido.objects.all(), self.request.user, 'orden__cliente')
        context['programacion_del_dia'] = recorridos.filter(
            vehiculo=vehiculo,
            fecha_recorrido=fecha_seleccionada
        ).order_by('orden__fecha_creacion')

        # --- LÓGICA CORREGIDA PARA HISTORIAL Y MÉTRICAS ---
        # Ahora el historial se basa en los recorridos completados, no en las órdenes.
        historial_recorridos = recorridos.filter(vehiculo=vehiculo, estado='COMPLETADO').order_by('-fecha_recorrido')
        context['historial_recorridos'] = historial_recorridos
        
        context['total_servicios_realizados'] = historial_recorridos.count()
        # El veredicto de la cabecera y el semáforo de papeles.
        context['veredicto'] = _puede_programarse(vehiculo)
        context['documentos'] = _documentos_vehiculo(vehiculo)
        # Nov-2026: el papel que no tiene marcado se ve (vigencia), pero no se abre.
        for fila in context['documentos']:
            fila['puede_abrir'] = puede_ver_documento_vehiculo(self.request.user, vehiculo.pk, fila['tipo'])
        context['placa_letras'], context['placa_numeros'] = _placa_partes(vehiculo.placa)
        # Los "ingresos generados" se quitaron: salían de valor_servicio, que no
        # se llena en ninguna parte, así que la tarjeta siempre mostraba $0.

        # --- Filtros y aceites (mantenimiento) ---
        registros = list(vehiculo.filtros_aceites.all())   # ya ordenados: más reciente primero
        # Último cambio por tipo (el primero que aparece de cada tipo).
        resumen, vistos = [], set()
        for r in registros:
            if r.tipo not in vistos:
                vistos.add(r.tipo)
                resumen.append(r)
        context['filtros_registros'] = registros
        context['filtros_resumen'] = resumen
        context['form_filtro_aceite'] = FiltroAceiteForm(
            initial={'fecha_cambio': timezone.localdate()})
        # El registro lo gestionan asesores (con «vehiculos.editar») y
        # administradores; el resto solo consulta.
        context['puede_gestionar_filtros'] = autoriza(
            self.request.user,
            es_administrador(self.request.user) or es_asesor(self.request.user),
            'vehiculos.editar')
        return context



class RegistrarFiltroAceiteView(AsesorRequiredMixin, View):
    """Registra un cambio de filtro o aceite en el expediente del vehículo (solo POST)."""
    acceso = 'vehiculos.editar'
    def post(self, request, pk):
        vehiculo = get_object_or_404(vehiculos_visibles(request.user, Vehiculo.objects.all()), pk=pk)
        form = FiltroAceiteForm(request.POST)
        if form.is_valid():
            registro = form.save(commit=False)
            registro.vehiculo = vehiculo
            registro.save()
            messages.success(
                request,
                f"{registro.get_tipo_display()} registrado "
                f"({registro.cantidad.normalize()} {registro.get_unidad_display()})."
            )
        else:
            errores = "; ".join(
                f"{form.fields[c].label or c}: {e[0]}" for c, e in form.errors.items()
            )
            messages.error(request, f"No se pudo registrar el cambio. {errores}")
        return redirect('gestion:detalle_vehiculo', pk=pk)


class EliminarFiltroAceiteView(AsesorRequiredMixin, View):
    """Elimina un registro de filtro/aceite del expediente del vehículo (solo POST)."""
    acceso = 'vehiculos.editar'
    def post(self, request, pk):
        registro = get_object_or_404(
            FiltroAceite, pk=pk, vehiculo__in=vehiculos_visibles(request.user, Vehiculo.objects.all()))
        vehiculo_pk = registro.vehiculo_id
        registro.delete()
        messages.success(request, "Registro eliminado del historial de filtros y aceites.")
        return redirect('gestion:detalle_vehiculo', pk=vehiculo_pk)


# --- HELPERS COMPARTIDOS PARA EL MANIFIESTO ---

def _puede_gestionar_manifiesto(user, recorrido, acceso='ordenes.editar'):
    """
    Quién llena el acta y los demás pasos del servicio: gestión (admins y
    asesores) siempre; el conductor asignado solo si el recorrido es de su
    jornada: de HOY, o de ayer si sigue sin cerrar (nov-2026: un servicio de
    noche termina de madrugada; ver `_es_de_la_jornada`). Los de otros días
    no los ve ni los toca (oct-2026).
    Al asesor se le exige además su casilla (`acceso`, nov-2026): editar
    para llenar el acta; solo ver para consultar el QR y su estado.
    """
    return (
        es_administrador(user)
        # Cartera (oct-2026): la asesora, solo si el cliente es suyo.
        or (es_asesor(user) and tiene_acceso(user, acceso)
            and puede_ver_cliente(user, recorrido.orden.cliente_id))
        or (recorrido.conductor_id == user.id and _es_de_la_jornada(recorrido))
    )


def _decodificar_firma_png(signature_data):
    """
    Valida y decodifica la firma del cliente. Este dato llega por el endpoint
    PÚBLICO de la encuesta, así que no se puede confiar en él: el pad de firma
    del frontend siempre manda un PNG (`canvas.toDataURL('image/png')`), y se
    rechaza cualquier otra cosa para no guardar contenido arbitrario (SVG con
    scripts, ejecutables, blobs enormes) con una extensión que elija el cliente.
    Devuelve los bytes del PNG ya validados, o None si la firma no es válida.
    """
    PREFIJO = 'data:image/png;base64,'
    if not isinstance(signature_data, str) or not signature_data.startswith(PREFIJO):
        return None
    try:
        # binascii.Error hereda de ValueError, así que un base64 corrupto cae aquí.
        crudo = base64.b64decode(signature_data[len(PREFIJO):], validate=True)
    except ValueError:
        return None
    # No vacío, con tope de tamaño, y con la firma de bytes real de un PNG.
    if not crudo or len(crudo) > 2 * 1024 * 1024:
        return None
    if not crudo.startswith(b'\x89PNG\r\n\x1a\n'):
        return None
    return crudo


def _guardar_firma_cliente(manifiesto, firma_bytes, pk):
    """Guarda la firma del cliente (bytes PNG ya validados) en el manifiesto."""
    signature_file = ContentFile(firma_bytes, name=f'firma_cliente_{pk}.png')
    manifiesto.firma_cliente.save(signature_file.name, signature_file, save=True)


def _pdf_manifiesto(manifiesto, request=None):
    """
    Renderiza el acta (manifiesto) a PDF y devuelve los bytes. NO se guarda en
    el storage: se genera al momento de descargarla, así siempre sale con los
    datos vigentes (si gestión corrige algo después de la firma —decisión del
    usuario—, el PDF se regenera al día en la próxima descarga).
    """
    recorrido = manifiesto.recorrido
    template = get_template('gestion/manifiesto_pdf.html')

    # 1. Logo a base64
    logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
    with open(logo_path, "rb") as image_file:
        logo_b64 = "data:image/png;base64," + base64.b64encode(image_file.read()).decode('utf-8')

    # 2. Firma a base64
    firma_cliente_b64 = None
    if manifiesto.firma_cliente:
        # .open() funciona tanto con el storage local como con S3 (a diferencia de .path).
        with manifiesto.firma_cliente.open("rb") as image_file:
            firma_cliente_b64 = "data:image/png;base64," + base64.b64encode(image_file.read()).decode('utf-8')

    context = {
        'manifiesto': manifiesto, 'recorrido': recorrido, 'orden': recorrido.orden,
        'logo_b64': logo_b64, 'firma_cliente_b64': firma_cliente_b64,
    }
    html_string = template.render(context)
    html = HTML(string=html_string,
                base_url=request.build_absolute_uri() if request else None)
    return html.write_pdf()


class ActaPDFView(AsesorRequiredMixin, View):
    """
    Descarga el PDF del acta de servicio, generado al momento con los datos
    vigentes. Solo gestión: el conductor no accede al acta como documento.
    """
    acceso = 'ordenes.ver'
    def get(self, request, pk):
        recorrido = get_object_or_404(solo_cartera(Recorrido.objects.all(), request.user, 'orden__cliente'), pk=pk)
        manifiesto = getattr(recorrido, 'manifiesto', None)
        if manifiesto is None:
            raise Http404("Este recorrido aún no tiene acta de servicio.")
        respuesta = HttpResponse(
            _pdf_manifiesto(manifiesto, request),
            content_type='application/pdf')
        # Con ?ver=1 se muestra en la pestaña (vista previa desde el popup de
        # envío de la factura); sin él se descarga, como siempre.
        modo = 'inline' if request.GET.get('ver') else 'attachment'
        respuesta['Content-Disposition'] = (
            f'{modo}; filename="acta_servicio_recorrido_{recorrido.pk}.pdf"')
        return respuesta


def _pdf_encuesta_conductor(encuesta, request):
    """
    Renderiza la encuesta de cierre a PDF y devuelve los bytes. NO se guarda
    en el storage: la base de datos es la fuente de verdad y el documento se
    genera al momento de descargarlo (siempre con el diseño vigente).
    """
    recorrido = encuesta.recorrido
    template = get_template('gestion/encuesta_conductor_pdf.html')

    logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
    with open(logo_path, "rb") as image_file:
        logo_b64 = "data:image/png;base64," + base64.b64encode(image_file.read()).decode('utf-8')

    context = {
        'encuesta': encuesta,
        'recorrido': recorrido,
        'orden': recorrido.orden,
        'logo_b64': logo_b64,
        # Números de las preguntas cuya respuesta exige atención (veredicto).
        'preguntas_alerta': [
            str(r['numero']) for r in encuesta.respuestas() if r['alerta']],
    }
    html_string = template.render(context)
    html = HTML(string=html_string, base_url=request.build_absolute_uri())
    return html.write_pdf()


class EncuestaConductorPDFView(LoginRequiredMixin, View):
    """
    Descarga el PDF de la encuesta de cierre de un recorrido, generado al
    momento. Lo bajan GESTIÓN (superusuario, Administradores, Asesores) y la
    SISO. El conductor no: él solo ve sus respuestas en pantalla (oct-2026).
    """
    def get(self, request, pk):
        recorrido = _recorrido_para_pdf_pesv(request, pk)
        encuesta = getattr(recorrido, 'encuesta_conductor', None)
        if encuesta is None:
            raise Http404("Este recorrido aún no tiene encuesta de cierre.")
        respuesta = HttpResponse(
            _pdf_encuesta_conductor(encuesta, request),
            content_type='application/pdf')
        respuesta['Content-Disposition'] = (
            f'attachment; filename="encuesta_cierre_recorrido_{recorrido.pk}.pdf"')
        return respuesta


def _recorrido_para_pdf_pesv(request, pk):
    """
    El recorrido cuyo documento del PESV (encuesta o preoperacional) se va a
    descargar, o el error que toca: lo bajan gestión (admins y asesores) y la
    SISO desde su carpeta. El CONDUCTOR no: él solo ve sus respuestas en
    pantalla (decisión de Santiago, oct-2026). A todos los demás, 403.
    """
    from django.core.exceptions import PermissionDenied
    recorrido = get_object_or_404(Recorrido, pk=pk)
    user = request.user
    if not (es_administrador(user)
            or (es_asesor(user) and tiene_acceso(user, 'ordenes.ver')
                and puede_ver_cliente(user, recorrido.orden.cliente_id))
            or _puede_ver_pesv(user)):
        raise PermissionDenied
    return recorrido


# ============================================================
#  PREOPERACIONAL DEL VEHÍCULO (PESV, oct-2026)
# ============================================================

def _pdf_preoperacional(preoperacional, request):
    """
    El preoperacional como PDF, generado al momento (no se guarda): el
    diseño es el de la encuesta de cierre, que es su documento hermano del
    PESV. Las fotos van embebidas para que el PDF no dependa del storage.
    """
    recorrido = preoperacional.recorrido     # None en un viaje de disposición
    template = get_template('gestion/preoperacional_pdf.html')

    logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
    with open(logo_path, "rb") as image_file:
        logo_b64 = "data:image/png;base64," + base64.b64encode(image_file.read()).decode('utf-8')

    fotos = []
    for foto in preoperacional.fotos.all():
        try:
            with foto.archivo.open('rb') as fh:
                contenido = fh.read()
        except (OSError, ValueError):
            continue
        tipo = mimetypes.guess_type(foto.archivo.name)[0] or 'image/jpeg'
        fotos.append(f"data:{tipo};base64," + base64.b64encode(contenido).decode('utf-8'))

    html_string = template.render({
        'pre': preoperacional,
        'recorrido': recorrido,
        'orden': preoperacional.orden,
        'logo_b64': logo_b64,
        'fotos': fotos,
        'secciones': preoperacional.secciones(),
        'malos': preoperacional.items_malos,
    })
    html = HTML(string=html_string, base_url=request.build_absolute_uri())
    return html.write_pdf()


def _avisar_hallazgo_preoperacional(request, preoperacional):
    """
    Un preoperacional «No apto» o con ítems malos no frena el servicio
    (decisión de Santiago, oct-2026): queda con alerta y se le avisa por
    correo a gestión (administradores), a la SISO y al asesor de la orden.
    Si el correo falla, el conductor no se entera: su registro ya quedó.
    """
    # Sirve para un servicio y para un viaje de disposición (oct-2026): el
    # viaje no tiene asesor ni cliente; avisa a gestión y a la SISO.
    orden = preoperacional.orden
    vehiculo = preoperacional.vehiculo
    filtro = Q(groups__name='Administradores') | Q(groups__name__in=GRUPOS_PESV)
    if orden is not None:
        filtro |= Q(pk=orden.asesor_id)
    personas = User.objects.filter(filtro, is_active=True).distinct()
    destinatarios = sorted({p.email for p in personas if p.email})
    if not destinatarios:
        return
    conductor = preoperacional.conductor
    quien = (conductor.get_full_name() or conductor.username) if conductor else '—'
    if orden is not None:
        para = f"la orden #{orden.numero_orden} ({orden.cliente.nombre})"
        url_pdf = reverse('gestion:preoperacional_pdf', kwargs={'pk': preoperacional.recorrido_id})
    else:
        para = f"la disposición final de las órdenes {preoperacional.viaje.numeros_ordenes()}"
        url_pdf = reverse('gestion:preoperacional_viaje_pdf', kwargs={'pk': preoperacional.viaje_id})
    lineas = [
        f"El preoperacional del vehículo {vehiculo.placa} para {para} del "
        f"{preoperacional.fecha_servicio:%d/%m/%Y} tiene hallazgos.",
        "",
        f"Conductor: {quien}",
        f"Dictamen: {preoperacional.get_dictamen_display()}",
    ]
    malos = preoperacional.items_malos
    if malos:
        lineas += ["", "Ítems en mal estado:"]
        lineas += [f"- {i.numero}. {i.texto}" for i in malos]
    if preoperacional.observaciones:
        lineas += ["", "Observaciones del conductor:", preoperacional.observaciones]
    lineas += [
        "",
        "PDF del preoperacional: " + request.build_absolute_uri(url_pdf),
        "",
        "Este aviso lo envía el sistema de gestión SOLMED SAS.",
    ]
    EmailMessage(
        subject=(f"Preoperacional con hallazgos · {vehiculo.placa} · "
                 f"{preoperacional.referencia}"),
        body="\n".join(lineas), from_email=settings.DEFAULT_FROM_EMAIL,
        to=destinatarios,
    ).send(fail_silently=True)


class PreoperacionalView(LoginRequiredMixin, View):
    """
    El preoperacional que llena EL CONDUCTOR antes de salir a un servicio:
    la lista de chequeo del tipo de su vehículo, el dictamen y las fotos de
    los hallazgos. El vehículo y el conductor los pone el sistema. Entran el
    conductor del recorrido, los asesores y gestión (pueden corregirlo), y
    la SISO desde su carpeta, para completar los que quedaron sin hacer
    aunque el servicio ya esté cerrado (oct-2026). El PDF dice quién lo
    registró. Sin tipo en el vehículo no hay lista que llenar: se le dice
    al conductor que lo pida a la oficina.
    """
    template_name = 'gestion/preoperacional.html'

    # ---- Ganchos: el viaje de disposición (PreoperacionalViajeView) los cambia ----
    def _objeto(self, pk):
        return get_object_or_404(Recorrido, pk=pk)

    def _permitido(self, user, recorrido):
        return _puede_gestionar_manifiesto(user, recorrido) or _puede_ver_pesv(user)

    @staticmethod
    def _vehiculo(recorrido):
        return recorrido.vehiculo

    @staticmethod
    def _clave(recorrido):
        """A qué se cuelga el preoperacional (update_or_create)."""
        return {'recorrido': recorrido}

    def _datos(self, request, recorrido):
        """Lo que la pantalla muestra arriba (lo pone el sistema)."""
        return {
            'referencia': f"Orden #{recorrido.orden.numero_orden}",
            'fecha': recorrido.fecha_recorrido,
            'vehiculo': recorrido.vehiculo,
            'conductor': recorrido.conductor,
            'cliente_etiqueta': 'Cliente',
            'cliente': recorrido.orden.cliente.nombre,
            'es_suyo': recorrido.conductor_id == request.user.id,
        }

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            objeto = self._objeto(kwargs.get('pk'))
            if not self._permitido(request.user, objeto):
                messages.error(request, "No tienes permiso para llenar este preoperacional.")
                return redirect('gestion:dashboard_redirect')
            if not self._vehiculo(objeto).tipo and not hasattr(objeto, 'preoperacional'):
                messages.error(
                    request,
                    f"El vehículo {self._vehiculo(objeto).placa} no tiene tipo registrado: "
                    "la oficina debe ponerlo en su ficha para poder hacer el preoperacional.")
                return redirect(self._volver(request, objeto))
        return super().dispatch(request, *args, **kwargs)

    @staticmethod
    def _volver(request, recorrido):
        """
        De vuelta: el conductor a su pantalla, gestión al expediente de la
        orden y quien vino de la carpeta del PESV (?volver=pesv, o la SISO,
        que no entra al expediente) a la carpeta.
        """
        if recorrido.conductor_id == request.user.id:
            return reverse('gestion:detalle_orden_conductor', kwargs={'pk': recorrido.orden_id})
        if (request.GET.get('volver') == 'pesv'
                or not _puede_gestionar_manifiesto(request.user, recorrido)):
            return reverse('gestion:pesv')
        return reverse('gestion:detalle_orden', kwargs={'pk': recorrido.orden_id})

    def _tipo_de(self, recorrido):
        """La lista que se llena: la ya guardada manda sobre la ficha del vehículo."""
        existente = getattr(recorrido, 'preoperacional', None)
        return existente.tipo_vehiculo if existente else self._vehiculo(recorrido).tipo

    def _contexto(self, request, recorrido, form):
        existente = getattr(recorrido, 'preoperacional', None)
        return {
            'datos': self._datos(request, recorrido),
            'form': form,
            'tipo_nombre': nombre_tipo(self._tipo_de(recorrido)),
            'ya_diligenciado': existente is not None,
            'fotos': existente.fotos.all() if existente else [],
            'url_volver': self._volver(request, recorrido),
        }

    def get(self, request, pk):
        recorrido = self._objeto(pk)
        existente = getattr(recorrido, 'preoperacional', None)
        initial = {}
        if existente:
            initial = {'dictamen': existente.dictamen,
                       'observaciones': existente.observaciones,
                       **{f'item_{i.numero}': i.estado for i in existente.items.all()}}
        form = PreoperacionalForm(self._tipo_de(recorrido), initial=initial)
        return render(request, self.template_name, self._contexto(request, recorrido, form))

    def post(self, request, pk):
        recorrido = self._objeto(pk)
        tipo = self._tipo_de(recorrido)
        form = PreoperacionalForm(tipo, request.POST)
        if not form.is_valid():
            messages.error(request, "Revisa el preoperacional: faltan respuestas.")
            return render(request, self.template_name, self._contexto(request, recorrido, form))

        with transaction.atomic():
            pre, creado = Preoperacional.objects.update_or_create(
                **self._clave(recorrido),
                defaults={'tipo_vehiculo': tipo,
                          'dictamen': form.cleaned_data['dictamen'],
                          'observaciones': form.cleaned_data['observaciones'].strip(),
                          'diligenciado_por': request.user})
            # Corregirlo reescribe la lista completa: es un solo formulario.
            pre.items.all().delete()
            ItemPreoperacional.objects.bulk_create([
                ItemPreoperacional(preoperacional=pre, numero=item['numero'],
                                   seccion=item['seccion'], texto=item['texto'],
                                   estado=estado)
                for item, estado in form.respuestas()])
            for foto in request.FILES.getlist('fotos'):
                FotoPreoperacional.objects.create(preoperacional=pre, archivo=foto)

        if pre.tiene_hallazgos:
            _avisar_hallazgo_preoperacional(request, pre)
            messages.warning(
                request,
                "Preoperacional registrado con hallazgos: la oficina ya fue avisada."
                if creado else "Preoperacional corregido. La oficina fue avisada de los hallazgos.")
        else:
            messages.success(request, "Preoperacional registrado: vehículo apto para operar."
                             if creado else "Preoperacional corregido.")
        return redirect(self._volver(request, recorrido))


class PreoperacionalPDFView(LoginRequiredMixin, View):
    """El PDF del preoperacional: gestión y la SISO (el conductor no, oct-2026)."""
    def get(self, request, pk):
        recorrido = _recorrido_para_pdf_pesv(request, pk)
        pre = getattr(recorrido, 'preoperacional', None)
        if pre is None:
            raise Http404("Este recorrido aún no tiene preoperacional.")
        respuesta = HttpResponse(_pdf_preoperacional(pre, request),
                                 content_type='application/pdf')
        respuesta['Content-Disposition'] = (
            f'attachment; filename="preoperacional_recorrido_{recorrido.pk}.pdf"')
        return respuesta


def _es_conductor_del_viaje(user, viaje):
    """¿Va en ese viaje de disposición y es conductor? (lo ve en su portal)."""
    return (user.groups.filter(name='Conductores').exists()
            and viaje.asignaciones.filter(persona=user).exists())


class PreoperacionalViajeView(PreoperacionalView):
    """
    El preoperacional de un VIAJE DE DISPOSICIÓN agendado (oct-2026): el
    mismo de un servicio, con el vehículo del viaje. Lo llena el conductor
    del viaje desde su portal; gestión y la SISO pueden corregirlo.
    """
    def _objeto(self, pk):
        from planes.models import ViajeDisposicion
        return get_object_or_404(
            ViajeDisposicion.objects.select_related('vehiculo'), pk=pk)

    def _permitido(self, user, viaje):
        return (_es_conductor_del_viaje(user, viaje) or es_administrador(user)
                or _puede_ver_pesv(user))

    @staticmethod
    def _vehiculo(viaje):
        return viaje.vehiculo

    @staticmethod
    def _clave(viaje):
        return {'viaje': viaje}

    def _datos(self, request, viaje):
        existente = getattr(viaje, 'preoperacional', None)
        es_suyo = _es_conductor_del_viaje(request.user, viaje)
        return {
            'referencia': 'Disposición final',
            'fecha': viaje.fecha,
            'vehiculo': viaje.vehiculo,
            'conductor': (existente.diligenciado_por if existente
                          else request.user if es_suyo else None),
            'cliente_etiqueta': 'Órdenes',
            'cliente': viaje.numeros_ordenes(),
            'es_suyo': es_suyo,
        }

    @staticmethod
    def _volver(request, viaje):
        if _es_conductor_del_viaje(request.user, viaje):
            return reverse('gestion:viaje_conductor', kwargs={'pk': viaje.pk})
        if request.GET.get('volver') == 'pesv' or not es_administrador(request.user):
            return reverse('gestion:pesv')
        return reverse('gestion:trazabilidad_disposiciones')


class PreoperacionalViajePDFView(LoginRequiredMixin, View):
    """El PDF del preoperacional de un viaje de disposición: gestión y la SISO."""
    def get(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from planes.models import ViajeDisposicion
        if not (es_administrador(request.user) or _puede_ver_pesv(request.user)):
            raise PermissionDenied
        viaje = get_object_or_404(ViajeDisposicion, pk=pk)
        pre = getattr(viaje, 'preoperacional', None)
        if pre is None:
            raise Http404("Este viaje aún no tiene preoperacional.")
        respuesta = HttpResponse(_pdf_preoperacional(pre, request),
                                 content_type='application/pdf')
        respuesta['Content-Disposition'] = (
            f'attachment; filename="preoperacional_disposicion_{viaje.pk}.pdf"')
        return respuesta


def _qr_data_uri(url):
    """Genera un PNG de código QR para la URL dada y lo devuelve como data-URI base64."""
    qr_img = qrcode.make(url)
    buffer = BytesIO()
    qr_img.save(buffer, format='PNG')
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode('utf-8')


def _programacion_de(recorrido):
    """Programación que originó la orden del recorrido, o None (órdenes manuales)."""
    orden = recorrido.orden
    if orden is None:
        return None
    return getattr(orden, 'programacion_origen', None)


def _instrucciones_servicio_de(recorrido):
    """Primera parte del acta definida por el asesor en la programación (o {})."""
    programacion = _programacion_de(recorrido)
    return programacion.instrucciones_acta() if programacion else {}


def _resumen_instrucciones_de(recorrido):
    """Resumen legible de las instrucciones del asesor para mostrárselo fijo al conductor."""
    programacion = _programacion_de(recorrido)
    return programacion.resumen_instrucciones() if programacion else []


def _acta_para_vista(recorrido):
    """
    Acta a mostrar en formato documento. Si el conductor ya la diligenció,
    devuelve el Manifiesto real; si no, uno SIN GUARDAR con las instrucciones
    del asesor (para previsualizar "hasta donde va"). Devuelve (acta, estado):
      - 'FIRMADA'    : el cliente ya firmó.
      - 'DILIGENCIADA': el conductor la llenó, falta firma del cliente.
      - 'PENDIENTE'  : solo hay instrucciones del asesor.
    """
    try:
        manifiesto = recorrido.manifiesto
    except Manifiesto.DoesNotExist:
        # OJO: NO pasar recorrido=recorrido; enlazar el recorrido a este Manifiesto
        # sin guardar contaminaría la caché inversa recorrido.manifiesto y haría
        # creer a las plantillas que el acta ya existe. El recorrido viaja aparte
        # en el contexto de la plantilla.
        datos = _instrucciones_servicio_de(recorrido)
        auxiliar1, auxiliar2 = recorrido.auxiliares
        return Manifiesto(
            auxiliar1=auxiliar1, auxiliar2=auxiliar2,
            nombre_responsable_empresa=recorrido.responsable_empresa, **datos
        ), 'PENDIENTE'
    estado = 'FIRMADA' if manifiesto.estado_firma == 'FIRMADO' else 'DILIGENCIADA'
    return manifiesto, estado


def _actas_formato(recorridos):
    """[{recorrido, acta, estado}] para embeber el acta (formato documento) en la orden."""
    resultado = []
    for recorrido in recorridos:
        acta, estado = _acta_para_vista(recorrido)
        resultado.append({'recorrido': recorrido, 'acta': acta, 'estado': estado})
    return resultado


class ActaFormatoView(AsesorRequiredMixin, View):
    """
    Vista del acta (Orden de Servicio) en el MISMO formato del PDF final, pero en
    la plataforma y pre-llenada "hasta donde va": las instrucciones del asesor
    (definidas en la programación) más lo que el conductor haya diligenciado.
    Solo para gestión (asesor/superusuario): el CONDUCTOR NO accede al acta como
    documento ni la descarga; él solo la diligencia (asistente) y muestra el QR.
    """
    acceso = 'ordenes.ver'
    template_name = 'gestion/acta_formato.html'

    def get(self, request, pk):
        recorrido = get_object_or_404(solo_cartera(Recorrido.objects.all(), request.user, 'orden__cliente'), pk=pk)
        acta, estado = _acta_para_vista(recorrido)
        return render(request, self.template_name, {
            'recorrido': recorrido, 'orden': recorrido.orden,
            'manifiesto': acta, 'estado_acta': estado,
        })


# Ícono de cada novedad operacional (para las tarjetas táctiles de la hoja).
NOVEDAD_ICONOS = {
    'HOROMETRO': 'bi-speedometer',
    'MONTALLANTAS': 'bi-tools',
    'STANDBY': 'bi-pause-circle',
    'VARADA': 'bi-cone-striped',
    'TANQUEO_EXTERNO': 'bi-fuel-pump',
    'CAMBIO_CONDUCTOR': 'bi-people',
    'COMPRA_REPUESTO': 'bi-bag',
    'DEMORA_DISPOSITOR': 'bi-hourglass-split',
    'DEMORA_CLIENTE': 'bi-hourglass',
    'RETEN_POLICIA': 'bi-shield-check',
    'INMOVILIZACION': 'bi-sign-stop',
    'APOYO': 'bi-life-preserver',
}


def _formularios_novedades(manifiesto, data=None):
    """
    Las 12 filas de NOVEDADES OPERACIONALES del formato, con lo ya guardado.
    Devuelve [(tipo, etiqueta, icono, form)] en el orden de la hoja.
    """
    from .forms import NovedadOperacionalForm
    guardadas = {}
    if manifiesto is not None:
        guardadas = {n.tipo: n for n in manifiesto.novedades_operacionales.all()}
    filas = []
    for tipo, etiqueta in NovedadOperacional.TIPO_CHOICES:
        n = guardadas.get(tipo)
        inicial = {
            'marcada': n is not None,
            'observacion': n.observacion if n else '',
            'hora_inicio': n.hora_inicio if n else None,
            'hora_final': n.hora_final if n else None,
        }
        filas.append((tipo, etiqueta, NOVEDAD_ICONOS.get(tipo, 'bi-flag'),
                      NovedadOperacionalForm(data, prefix=f'nov-{tipo}', initial=inicial)))
    return filas


def _formularios_horas_ayudantes(recorrido, data=None):
    """
    Una fila por ayudante asignado al recorrido, con sus horas ya guardadas:
    [(persona, campo_inicio, campo_fin, form)]. Sin ayudantes, lista vacía.
    """
    from .forms import HorasAyudanteForm
    filas = []
    for n, persona in ((1, recorrido.ayudante), (2, recorrido.ayudante2)):
        if persona is None:
            continue
        sufijo = '' if n == 1 else '2'
        campos = (f'hora_inicio_ayudante{sufijo}', f'hora_fin_ayudante{sufijo}')
        filas.append((persona, *campos, HorasAyudanteForm(
            data, prefix=f'ayu{n}',
            initial={'hora_inicio': getattr(recorrido, campos[0]),
                     'hora_fin': getattr(recorrido, campos[1])})))
    return filas


def _guardar_horas_ayudantes(recorrido, filas):
    """Escribe en el recorrido las horas de cada ayudante (no en el acta)."""
    campos = []
    for _persona, campo_inicio, campo_fin, form in filas:
        setattr(recorrido, campo_inicio, form.cleaned_data['hora_inicio'])
        setattr(recorrido, campo_fin, form.cleaned_data['hora_fin'])
        campos += [campo_inicio, campo_fin]
    if campos:
        recorrido.save(update_fields=campos)


def _formularios_descuentos(recorrido, data=None):
    """
    Una fila de descuento de horas por cada persona del servicio (conductor y
    ayudantes): [(rol, persona, clave, form)]. Se guarda en el recorrido.
    """
    from .forms import DescuentoHorasForm
    filas = []
    for rol, persona, clave in (('Conductor', recorrido.conductor, 'conductor'),
                                ('Ayudante', recorrido.ayudante, 'ayudante'),
                                ('Ayudante', recorrido.ayudante2, 'ayudante2')):
        if persona is None:
            continue
        minutos = getattr(recorrido, f'descuento_{clave}_min') or 0
        filas.append((rol, persona, clave, DescuentoHorasForm(
            data, prefix=f'des-{clave}',
            initial={'descontar': minutos > 0,
                     'horas': minutos // 60, 'minutos': minutos % 60,
                     'motivo': getattr(recorrido, f'descuento_{clave}_motivo')})))
    return filas


def _descuentos_caben(datos_acta, filas_ayudantes, filas_descuentos):
    """
    El descuento no puede pasar del tiempo que esa persona trabajó en el
    servicio (ni descontarse sin sus dos horas): pone el error en la fila y
    devuelve False. Las horas son las que trae la MISMA hoja: las del acta para
    el conductor (como el centro de control) y las suyas para cada ayudante.
    """
    trabajado = {'conductor': _minutos_entre(
        datos_acta.get('hora_salida_solmed') or datos_acta.get('tiempo_inicio_operativo'),
        datos_acta.get('hora_llegada_solmed') or datos_acta.get('tiempo_final_operativo'))}
    for _persona, campo_inicio, _cf, f in filas_ayudantes:
        clave = 'ayudante2' if campo_inicio.endswith('2') else 'ayudante'
        trabajado[clave] = _minutos_entre(f.cleaned_data['hora_inicio'], f.cleaned_data['hora_fin'])
    ok = True
    for _rol, _persona, clave, form in filas_descuentos:
        descuento = form.total_minutos
        if not descuento:
            continue
        minutos = trabajado.get(clave)
        if minutos is None:
            form.add_error('horas', "Para descontar, anota primero la hora de inicio y la final.")
            ok = False
        elif descuento > minutos:
            form.add_error('horas', f"El descuento ({_texto_horas(descuento)}) es mayor que "
                                    f"el tiempo trabajado ({_texto_horas(minutos)}).")
            ok = False
    return ok


def _guardar_descuentos(recorrido, filas):
    """Escribe en el recorrido el descuento de cada persona (no en el acta)."""
    campos = []
    for _rol, _persona, clave, form in filas:
        setattr(recorrido, f'descuento_{clave}_min', form.total_minutos)
        setattr(recorrido, f'descuento_{clave}_motivo', form.cleaned_data['motivo'].strip())
        campos += [f'descuento_{clave}_min', f'descuento_{clave}_motivo']
    if campos:
        recorrido.save(update_fields=campos)


def _guardar_novedades(manifiesto, filas_novedades, con_horas=True):
    """
    Escribe lo marcado en la hoja: las novedades sin datos se borran (el
    conductor pudo desmarcarlas). Sin `con_horas` (la hoja del conductor,
    oct-2026) las horas de cada novedad no se tocan: las llena el asesor.
    El control de ACPM ya no lo llena nadie (oct-2026): lo guardado antes
    se conserva en el modelo, pero la hoja no lo pide.
    """
    for tipo, _etiqueta, _icono, form in filas_novedades:
        if form.tiene_datos():
            datos = {'observacion': form.cleaned_data['observacion']}
            if con_horas:
                datos.update(hora_inicio=form.cleaned_data['hora_inicio'],
                             hora_final=form.cleaned_data['hora_final'])
            NovedadOperacional.objects.update_or_create(
                manifiesto=manifiesto, tipo=tipo, defaults=datos)
        else:
            NovedadOperacional.objects.filter(manifiesto=manifiesto, tipo=tipo).delete()


def _llena_tiempos(user):
    """
    Los tiempos del acta (y las horas de las novedades) los llena gestión, no
    el conductor (oct-2026, pedido de Santiago): a él se le quitaron de la hoja.
    """
    return es_administrador(user) or (es_asesor(user) and tiene_acceso(user, 'ordenes.editar'))


# ============================================================
#  NOTA DE NOMENCLATURA: en el back se llama "Manifiesto" (modelo, estas
#  vistas y URLs manifiesto_*); en el front se muestra como "ACTA DE SERVICIO".
#  Es la ejecución de la orden que firma el cliente. Ver Manifiesto en models.py.
# ============================================================
class GenerarManifiestoView(LoginRequiredMixin, View):
    """
    Wizard que llena EL CONDUCTOR: solo los datos operativos (paso3 y paso4).
    La primera parte del acta (Succión/Sondeo/Lavado/Transporte) NO la llena el
    conductor: son las instrucciones que definió el asesor en la programación y se
    copian al acta al cerrarla. Al terminar se persiste el manifiesto (acta de
    servicio) y se redirige al QR; la encuesta de satisfacción y la firma las
    completa el cliente en su propio dispositivo (EncuestaPublicaView).
    """
    # El asistente son DOS pasos. Los que faltan no los llena el conductor:
    #  - Las instrucciones (Succión/Sondeo/Lavado/Transporte) las define el
    #    asesor en la programación y se copian al acta al cerrarla (ver post()).
    #  - El paso de repaso de la orden se quitó: el conductor ya viene de la
    #    orden y el checklist del asesor sale en la propia hoja (paso3).
    FORMS = [
        ("paso3", ManifiestoPaso3Form), ("paso4", ManifiestoPaso4Form),
    ]
    TEMPLATES = {
        "paso3": 'gestion/manifiesto_wizard/paso3.html',
        "paso4": 'gestion/manifiesto_wizard/paso4.html',
    }

    # El CONDUCTOR llena todo en una sola hoja, sin tiempos (oct-2026).
    FORMS_CONDUCTOR = [("paso3", ManifiestoHojaConductorForm)]

    def pasos(self):
        return self.FORMS if _llena_tiempos(self.request.user) else self.FORMS_CONDUCTOR

    def get_form_step(self, step_name):
        for name, form_class in self.pasos():
            if name == step_name:
                return form_class
        return None

    def dispatch(self, request, *args, **kwargs):
        # Control de propiedad: evita que un usuario llene el manifiesto de otro recorrido.
        if request.user.is_authenticated:
            recorrido = get_object_or_404(Recorrido, pk=kwargs.get('pk'))
            if not _puede_gestionar_manifiesto(request.user, recorrido):
                messages.error(request, "No tienes permiso para llenar esta acta de servicio.")
                return redirect('gestion:dashboard_redirect')
            # Firmada por el cliente, el CONDUCTOR ya no la toca (ni desde una
            # pestaña que quedó abierta). Gestión sí puede corregir datos
            # pendientes; el estado de la firma no se altera en ningún caso.
            manifiesto = Manifiesto.objects.filter(recorrido=recorrido).first()
            if (manifiesto is not None and manifiesto.estado_firma == 'FIRMADO'
                    and request.user.groups.filter(name='Conductores').exists()):
                messages.info(
                    request,
                    "El cliente ya firmó el acta de este servicio: quedó "
                    "cerrada. Si hay que corregir algo, avísale a la oficina."
                )
                return redirect('gestion:detalle_orden_conductor', pk=recorrido.orden_id)
            # El conductor ya no tiene paso 2: todo va en su hoja.
            if kwargs.get('step', 'paso3') != 'paso3' and not _llena_tiempos(request.user):
                return redirect('gestion:firmar_manifiesto_step', pk=recorrido.pk, step='paso3')
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, pk, step='paso3'):
        recorrido = get_object_or_404(Recorrido, pk=pk)
        manifiesto_data = request.session.get(f'manifiesto_data_{pk}', {})
        try:
            manifiesto_instance = recorrido.manifiesto
        except Manifiesto.DoesNotExist:
            manifiesto_instance = None

        FormClass = self.get_form_step(step)
        template_path = self.TEMPLATES.get(step)
        if not FormClass or not template_path:
            messages.error(request, "Paso de formulario inválido.")
            return redirect('gestion:detalle_orden', pk=recorrido.orden.pk)

        form = FormClass(initial=manifiesto_data, instance=manifiesto_instance)

        auxiliar1, auxiliar2 = recorrido.auxiliares
        contexto = {
            'responsable_empresa': recorrido.responsable_empresa,
            'recorrido': recorrido, 'form': form, 'current_step': step, 'pk': pk,
            'manifiesto_instance': manifiesto_instance,
            'instrucciones_resumen': _resumen_instrucciones_de(recorrido),
            'auxiliar1': auxiliar1, 'auxiliar2': auxiliar2,
        }
        if step == 'paso3':
            contexto.update(self._contexto_hoja(recorrido, manifiesto_instance))
        return render(request, template_path, contexto)

    def _contexto_hoja(self, recorrido, manifiesto, data=None):
        """Bloques del formato que acompañan a los tiempos."""
        programacion = _programacion_de(recorrido)
        izquierda, derecha = (programacion.resumen_checklist() if programacion
                              else ([], []))
        llena_tiempos = _llena_tiempos(self.request.user)
        return {
            'checklist_izq': izquierda,
            'checklist_der': derecha,
            'llena_tiempos': llena_tiempos,
            'filas_novedades': _formularios_novedades(manifiesto, data),
            # Las horas de los ayudantes son de la oficina, como los tiempos.
            'filas_ayudantes': (_formularios_horas_ayudantes(recorrido, data)
                                if llena_tiempos else []),
            # Lo que se le descuenta a cada uno (almuerzo, etc.), también de la oficina.
            'filas_descuentos': (_formularios_descuentos(recorrido, data)
                                 if llena_tiempos else []),
        }

    def post(self, request, pk, step='paso3'):
        recorrido = get_object_or_404(Recorrido, pk=pk)
        manifiesto_data = request.session.get(f'manifiesto_data_{pk}', {})
        try:
            manifiesto_instance = recorrido.manifiesto
        except Manifiesto.DoesNotExist:
            manifiesto_instance = None

        FormClass = self.get_form_step(step)
        if FormClass is None:
            messages.error(request, "Paso de formulario inválido.")
            return redirect('gestion:detalle_orden', pk=recorrido.orden.pk)

        form = FormClass(request.POST, instance=manifiesto_instance)
        # El paso de tiempos trae además las novedades operacionales y las
        # horas de los ayudantes.
        extra = {}
        if step == 'paso3':
            extra = self._contexto_hoja(recorrido, manifiesto_instance, request.POST)
        subformularios_ok = all([
            *(f.is_valid() for _t, _e, _i, f in extra.get('filas_novedades', [])),
            *(f.is_valid() for _p, _ci, _cf, f in extra.get('filas_ayudantes', [])),
            *(f.is_valid() for _r, _p, _c, f in extra.get('filas_descuentos', [])),
        ])
        if subformularios_ok and extra.get('filas_descuentos') and form.is_valid():
            subformularios_ok = _descuentos_caben(
                form.cleaned_data, extra['filas_ayudantes'], extra['filas_descuentos'])

        if not form.is_valid() or not subformularios_ok:
            messages.error(request, "Por favor, corrija los errores en el formulario.")
            return render(request, self.TEMPLATES[step], {
                'recorrido': recorrido, 'form': form, 'current_step': step, 'pk': pk,
                'instrucciones_resumen': _resumen_instrucciones_de(recorrido),
                **extra,
            })

        if step == 'paso3':
            # Las novedades cuelgan del acta: se persiste el acta ya mismo y
            # se guardan de una vez.
            # Los pasos siguientes actualizan esta misma acta.
            if manifiesto_instance is None:
                auxiliar1, auxiliar2 = recorrido.auxiliares
                # get_or_create evita el IntegrityError (el acta es OneToOne) si
                # se creó entre medias por un doble envío o por el QR del asesor.
                manifiesto_instance, _ = Manifiesto.objects.get_or_create(
                    recorrido=recorrido,
                    defaults=dict(
                        **_instrucciones_servicio_de(recorrido),
                        auxiliar1=auxiliar1, auxiliar2=auxiliar2,
                        nombre_responsable_empresa=recorrido.responsable_empresa,
                        estado_firma='PENDIENTE_FIRMA',
                    ),
                )
            # Los tiempos y kilómetros se escriben ya sobre esa acta (no solo
            # en la sesión): así lo guardado coincide con lo que se ve al volver.
            for campo, valor in form.cleaned_data.items():
                setattr(manifiesto_instance, campo, valor)
            manifiesto_instance.save()
            _guardar_novedades(manifiesto_instance, extra['filas_novedades'],
                               con_horas=extra['llena_tiempos'])
            _guardar_horas_ayudantes(recorrido, extra['filas_ayudantes'])
            _guardar_descuentos(recorrido, extra['filas_descuentos'])

        # Acumulamos los datos del paso en la sesión (serializando tipos no JSON).
        cleaned_data = form.cleaned_data
        for key, value in cleaned_data.items():
            if isinstance(value, (datetime.time, Decimal)):
                cleaned_data[key] = str(value)
        manifiesto_data.update(cleaned_data)
        request.session[f'manifiesto_data_{pk}'] = manifiesto_data

        pasos = self.pasos()
        current_index = [name for name, _ in pasos].index(step)
        if current_index + 1 < len(pasos):
            next_step_name = pasos[current_index + 1][0]
            return redirect('gestion:firmar_manifiesto_step', pk=pk, step=next_step_name)

        # --- Último paso del conductor: persistir el manifiesto y pasar al QR ---
        # La primera parte del acta (Succión/Sondeo/Lavado/Transporte) no la llena
        # el conductor: la definió el asesor en la programación. Se copia aquí.
        instrucciones = _instrucciones_servicio_de(recorrido)
        # Los auxiliares son los ayudantes que asignó el asesor: se copian del
        # recorrido, el conductor no los edita.
        auxiliar1, auxiliar2 = recorrido.auxiliares
        # OJO: el estado de la firma NO va en los defaults. Antes se forzaba a
        # PENDIENTE_FIRMA y eso "desfirmaba" un acta que el cliente acababa de
        # firmar (pestaña del conductor abierta mientras el cliente firmaba),
        # reviviendo el enlace público. Un acta nueva ya nace pendiente por el
        # default del modelo; una firmada, firmada se queda.
        Manifiesto.objects.update_or_create(
            recorrido=recorrido,
            defaults={
                **instrucciones, **manifiesto_data,
                'auxiliar1': auxiliar1, 'auxiliar2': auxiliar2,
                # El responsable SOLMED es el conductor: tampoco lo escribe él.
                'nombre_responsable_empresa': recorrido.responsable_empresa,
                # La señal de que la hoja ya se guardó (ver _acta_lista_para_firmar).
                'datos_conductor_en': timezone.now(),
            },
        )
        if f'manifiesto_data_{pk}' in request.session:
            del request.session[f'manifiesto_data_{pk}']
        # De vuelta a la orden: las tareas son independientes y el QR del
        # cliente es otra tarea de la lista (puede ir antes o después).
        messages.success(request, "Datos del servicio guardados.")
        if recorrido.conductor_id == request.user.id:
            return redirect('gestion:detalle_orden_conductor', pk=recorrido.orden_id)
        return redirect('gestion:detalle_orden', pk=recorrido.orden_id)


def _acta_tiene_tiempos(manifiesto):
    """¿Ya tiene los tiempos? Desde oct-2026 los llena el asesor, no el conductor."""
    campos = ('tiempo_inicio_operativo', 'tiempo_final_operativo',
              'hora_salida_solmed', 'hora_llegada_solmed')
    return any(getattr(manifiesto, campo, None) not in (None, '') for campo in campos)


def _acta_lista_para_firmar(manifiesto):
    """
    ¿Ya se guardó la hoja del servicio? Desde oct-2026 lo dice la marca
    `datos_conductor_en` (los tiempos ya no son del conductor y lo demás que
    llena es opcional); las actas de antes cuentan si tienen tiempos. Sirve
    para advertirlo, no para bloquear.
    """
    return (getattr(manifiesto, 'datos_conductor_en', None) is not None
            or _acta_tiene_tiempos(manifiesto))


def _acta_para_firmar(recorrido):
    """
    El acta del recorrido, creada si aún no existe con lo que definió el asesor
    en la programación: así el enlace de firma se puede compartir aunque nadie
    haya llenado todavía la hoja del conductor. Lo que se llene después se
    actualiza sobre la misma acta. get_or_create en vez de try/create: si el
    conductor guarda el paso final a la vez que el asesor abre el QR, ambos
    podrían crear el acta y saltar el IntegrityError del OneToOne.
    """
    auxiliar1, auxiliar2 = recorrido.auxiliares
    manifiesto, _ = Manifiesto.objects.get_or_create(
        recorrido=recorrido,
        defaults=dict(
            **_instrucciones_servicio_de(recorrido),
            auxiliar1=auxiliar1, auxiliar2=auxiliar2,
            nombre_responsable_empresa=recorrido.responsable_empresa,
            estado_firma='PENDIENTE_FIRMA',
        ),
    )
    return manifiesto


def _url_firma_cliente(request, manifiesto):
    """El enlace público con el que el cliente califica y firma el acta."""
    return request.build_absolute_uri(
        reverse('gestion:encuesta_publica', kwargs={'token': manifiesto.token_publico}))


class ManifiestoQRView(LoginRequiredMixin, View):
    """
    QR y enlace público para que el cliente responda la encuesta y firme.
    Lo usa el conductor al cerrar el acta y también el asesor desde el
    expediente de la orden (para enviárselo al cliente por su cuenta).

    Si el acta todavía no existe, se crea aquí con lo que definió el asesor en
    la programación: así el enlace se puede generar y compartir aunque el
    conductor no haya llegado al último paso. Lo que él llena después se
    actualiza sobre la misma acta.
    """
    template_name = 'gestion/manifiesto_wizard/qr.html'

    def get(self, request, pk):
        recorrido = get_object_or_404(Recorrido, pk=pk)
        if not _puede_gestionar_manifiesto(request.user, recorrido, 'ordenes.ver'):
            messages.error(request, "No tienes permiso para ver esta acta de servicio.")
            return redirect('gestion:dashboard_redirect')

        manifiesto = _acta_para_firmar(recorrido)
        url_publica = _url_firma_cliente(request, manifiesto)
        return render(request, self.template_name, {
            'recorrido': recorrido,
            'manifiesto': manifiesto,
            'url_publica': url_publica,
            'qr_b64': _qr_data_uri(url_publica),
            'acta_diligenciada': _acta_lista_para_firmar(manifiesto),
            'faltan_tiempos': not _acta_tiene_tiempos(manifiesto),
            'url_hoja': reverse('gestion:firmar_manifiesto_step',
                                kwargs={'pk': recorrido.pk, 'step': 'paso3'}),
            # El conductor cierra su flujo aquí; el asesor vuelve a la orden.
            'es_asesor_viendo': recorrido.conductor_id != request.user.id,
        })


@login_required
def manifiesto_estado_json(request, pk):
    """Endpoint de polling para que la pantalla del QR detecte cuándo firma el cliente."""
    recorrido = get_object_or_404(Recorrido, pk=pk)
    # Solo el conductor asignado, un asesor o un superusuario (mismo criterio
    # del asistente del acta): sin esto, cualquier usuario podía sondear el
    # estado y el PDF de actas ajenas.
    if not _puede_gestionar_manifiesto(request.user, recorrido, 'ordenes.ver'):
        return JsonResponse({'error': 'Sin permiso para consultar esta acta.'}, status=403)
    try:
        manifiesto = recorrido.manifiesto
    except Manifiesto.DoesNotExist:
        return JsonResponse({'firmado': False, 'pdf_url': None})

    try:
        recorrido.encuesta_conductor
        encuesta_pendiente = False
    except EncuestaConductor.DoesNotExist:
        encuesta_pendiente = True
    return JsonResponse({
        'firmado': manifiesto.estado_firma == 'FIRMADO',
        'encuesta_pendiente': encuesta_pendiente,
        'encuesta_url': reverse('gestion:encuesta_conductor', kwargs={'pk': pk}),
    })


class EncuestaConductorView(LoginRequiredMixin, View):
    """
    Encuesta de cierre (PESV + gestión ambiental) que llena EL CONDUCTOR tras
    firmarse el manifiesto del cliente. Diligenciarla marca el recorrido como
    COMPLETADO. Solo el conductor asignado, un Asesor o un superusuario acceden.
    """
    template_name = 'gestion/encuesta_conductor.html'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            recorrido = get_object_or_404(Recorrido, pk=kwargs.get('pk'))
            if not _puede_gestionar_manifiesto(request.user, recorrido):
                messages.error(request, "No tienes permiso para llenar esta encuesta.")
                return redirect('gestion:dashboard_redirect')
            # La encuesta de cierre va DESPUÉS de que el cliente firma el acta:
            # diligenciarla marca el recorrido como COMPLETADO. Sin acta firmada
            # no se puede cerrar el servicio por aquí; la UI ya lo esconde, esto
            # lo blinda contra entrar por la URL directa (evita completar un
            # servicio sin la firma del cliente). Si ya se diligenció, se deja
            # editar (en ese caso el acta ya estaba firmada).
            manifiesto = Manifiesto.objects.filter(recorrido=recorrido).first()
            ya_diligenciada = EncuestaConductor.objects.filter(recorrido=recorrido).exists()
            firmada = manifiesto is not None and manifiesto.estado_firma == 'FIRMADO'
            if not firmada and not ya_diligenciada:
                messages.error(
                    request,
                    "El cliente aún no ha firmado el acta de este servicio: no se "
                    "puede registrar la encuesta de cierre todavía."
                )
                return redirect('gestion:dashboard_redirect')
        return super().dispatch(request, *args, **kwargs)

    def _get_instancia(self, recorrido):
        try:
            return recorrido.encuesta_conductor
        except EncuestaConductor.DoesNotExist:
            return None

    def get(self, request, pk):
        recorrido = get_object_or_404(Recorrido, pk=pk)
        instancia = self._get_instancia(recorrido)
        return render(request, self.template_name, {
            'recorrido': recorrido,
            'form': EncuestaConductorForm(instance=instancia),
            'ya_diligenciada': instancia is not None,
        })

    def post(self, request, pk):
        recorrido = get_object_or_404(Recorrido, pk=pk)
        instancia = self._get_instancia(recorrido)
        form = EncuestaConductorForm(request.POST, instance=instancia)
        if form.is_valid():
            encuesta = form.save(commit=False)
            encuesta.recorrido = recorrido
            encuesta.save()  # marca el recorrido como COMPLETADO
            messages.success(
                request,
                "Encuesta de cierre registrada. El recorrido fue marcado como completado."
            )
            return redirect('gestion:dashboard_redirect')
        messages.error(request, "Por favor, corrige los errores en la encuesta.")
        return render(request, self.template_name, {
            'recorrido': recorrido,
            'form': form,
            'ya_diligenciada': instancia is not None,
        })


class AnularFirmaActaView(AsesorRequiredMixin, View):
    """
    Anula la firma y la encuesta del cliente de un acta (oct-2026, pedido de
    Santiago): pasa cuando se le envía a un cliente el enlace de otra orden.
    Doble confirmación: el motivo es obligatorio y hay que escribir el número
    de la orden. Gestión y las asesoras (solo en su cartera). Solo POST.
    """
    acceso = 'ordenes.anular_firma'
    def post(self, request, pk):
        recorrido = get_object_or_404(
            solo_cartera(Recorrido.objects.select_related('orden'), request.user, 'orden__cliente'), pk=pk)
        volver = redirect('gestion:detalle_orden', pk=recorrido.orden_id)
        manifiesto = Manifiesto.objects.filter(recorrido=recorrido).first()
        if manifiesto is None or manifiesto.estado_firma != 'FIRMADO':
            messages.error(request, "Esa acta no está firmada: no hay firma que anular.")
            return volver
        motivo = (request.POST.get('motivo') or '').strip()
        confirmacion = (request.POST.get('confirmacion') or '').strip().lstrip('#')
        if not motivo:
            messages.error(request, "Para anular la firma, escribe el motivo.")
            return volver
        if confirmacion != str(recorrido.orden.numero_orden):
            messages.error(request, "No se anuló: el número de orden escrito no coincide.")
            return volver
        with transaction.atomic():
            firmante = manifiesto.nombre_responsable_cliente
            manifiesto.anular_firma(request.user, motivo)
        messages.warning(
            request,
            f"Se anuló la firma y la encuesta del acta ({recorrido.placa or recorrido.responsable_empresa}) que había "
            f"firmado {firmante or 'el cliente'}. El enlace anterior ya no sirve: envíale al "
            f"cliente correcto el NUEVO desde «QR y enlace del cliente».")
        return volver


class EncuestaPublicaView(View):
    """
    Página PÚBLICA (sin login) que abre el cliente al escanear el QR.
    Contiene la encuesta de satisfacción (paso5) + la firma de conformidad.
    Es de un solo uso: una vez FIRMADO, el token deja de ser utilizable.
    """
    template_name = 'gestion/manifiesto_wizard/encuesta_publica.html'
    template_gracias = 'gestion/manifiesto_wizard/encuesta_gracias.html'

    def get(self, request, token):
        manifiesto = get_object_or_404(Manifiesto, token_publico=token)
        if manifiesto.estado_firma == 'FIRMADO':
            return render(request, self.template_gracias, {
                'manifiesto': manifiesto, 'ya_firmado': True,
            })
        return render(request, self.template_name, {
            'manifiesto': manifiesto,
            'recorrido': manifiesto.recorrido,
            'orden': manifiesto.recorrido.orden,
            'form': ManifiestoPaso5Form(instance=manifiesto),
        })

    def post(self, request, token):
        manifiesto = get_object_or_404(Manifiesto, token_publico=token)
        if manifiesto.estado_firma == 'FIRMADO':
            return render(request, self.template_gracias, {
                'manifiesto': manifiesto, 'ya_firmado': True,
            })

        form = ManifiestoPaso5Form(request.POST, instance=manifiesto)
        signature_data = request.POST.get('signature_data')
        nombre_responsable_cliente = request.POST.get('nombre_responsable_cliente')
        # Se valida la firma ANTES de tocar el acta: si no es un PNG legítimo,
        # el acta no se marca como firmada y el cliente puede reintentar.
        firma_bytes = _decodificar_firma_png(signature_data)

        if form.is_valid() and firma_bytes and nombre_responsable_cliente:
            # Todo o nada: si la imagen de la firma no se puede guardar, el
            # acta NO queda marcada como firmada (y el cliente puede volver a
            # intentarlo). El PDF ya no se genera aquí: sale al momento de
            # descargarlo, siempre con los datos vigentes.
            with transaction.atomic():
                manifiesto = form.save(commit=False)
                manifiesto.nombre_responsable_cliente = nombre_responsable_cliente
                manifiesto.estado_firma = 'FIRMADO'
                manifiesto.save()
                _guardar_firma_cliente(manifiesto, firma_bytes, manifiesto.recorrido.pk)
                # El de un contratista no tiene conductor que haga la encuesta
                # de cierre: la firma del cliente es la que lo cierra.
                recorrido = manifiesto.recorrido
                if recorrido.contratista_id and recorrido.estado != 'COMPLETADO':
                    recorrido.estado = 'COMPLETADO'
                    recorrido.save()

            return render(request, self.template_gracias, {
                'manifiesto': manifiesto, 'ya_firmado': False,
            })

        if not firma_bytes or not nombre_responsable_cliente:
            messages.error(request, 'Falta la firma o el nombre de quien recibe.')
        else:
            messages.error(request, 'Por favor, corrija los errores en la encuesta.')
        return render(request, self.template_name, {
            'manifiesto': manifiesto,
            'recorrido': manifiesto.recorrido,
            'orden': manifiesto.recorrido.orden,
            'form': form,
        })



# ============================================================
#  BORRADO DE REGISTROS "NUEVOS" (sin uso todavía)
#  Solo administradores. No se hardcodea qué relaciones bloquean: se intenta
#  borrar y, si la base lo protege (ProtectedError), se explica qué lo impide.
#  Así sigue siendo correcto aunque mañana se agreguen relaciones.
# ============================================================

def _resumen_protegido(error):
    """'2 órdenes de servicio, 1 programación' a partir de un ProtectedError."""
    from collections import Counter
    conteo = Counter(
        obj._meta.verbose_name for obj in getattr(error, 'protected_objects', [])
    )
    if not conteo:
        return "tiene registros asociados"
    partes = []
    for nombre, n in conteo.most_common(4):
        partes.append(f"{n} {nombre}{'' if n == 1 else 's'}")
    return ", ".join(partes)


def _eliminar_si_no_tiene_uso(request, objeto, etiqueta, destino):
    """
    Borra el objeto si nada lo referencia; si está en uso, no borra nada y
    explica por qué. Devuelve la redirección correspondiente.
    """
    from django.db.models import ProtectedError
    nombre = str(objeto)
    try:
        with transaction.atomic():
            objeto.delete()
    except ProtectedError as e:
        messages.error(
            request,
            f"No se puede eliminar {etiqueta} «{nombre}»: ya está en uso "
            f"({_resumen_protegido(e)}). Solo se pueden eliminar registros nuevos, "
            f"sin movimientos."
        )
    else:
        messages.success(request, f"{etiqueta.capitalize()} «{nombre}» eliminado.")
    return redirect(destino)


# --- Mixin para las vistas de administración de la plataforma ---
# Superusuario y rol 'Administradores' (usuarios, reportes). El nombre viejo
# SuperuserRequiredMixin se conserva como alias por compatibilidad.
class EliminarClienteView(AdministradorRequiredMixin, View):
    """Elimina un cliente que aún no tiene órdenes ni programaciones (solo POST)."""
    acceso = 'clientes.eliminar'
    def post(self, request, pk):
        cliente = get_object_or_404(Cliente, pk=pk)
        return _eliminar_si_no_tiene_uso(request, cliente, 'el cliente', 'gestion:lista_clientes')


class EliminarVehiculoView(AdministradorRequiredMixin, View):
    """Elimina un vehículo que aún no se ha usado en recorridos ni cuadrillas."""
    acceso = 'vehiculos.eliminar'
    def post(self, request, pk):
        vehiculo = get_object_or_404(vehiculos_visibles(request.user, Vehiculo.objects.all()), pk=pk)
        return _eliminar_si_no_tiene_uso(request, vehiculo, 'el vehículo', 'gestion:lista_vehiculos')


class EliminarDispositorView(AdministradorRequiredMixin, View):
    """Elimina un proveedor de disposición que aún no se ha usado."""
    acceso = 'proveedores.eliminar'
    def post(self, request, pk):
        dispositor = get_object_or_404(
            proveedores_visibles(request.user, Dispositor.objects.filter(tipo='PROVEEDOR')), pk=pk)
        return _eliminar_si_no_tiene_uso(
            request, dispositor, 'el proveedor', 'gestion:lista_dispositores')


class EliminarPersonaView(AdministradorRequiredMixin, View):
    """
    Elimina a una persona que todavía no ha participado en ningún servicio
    (ni como conductor, ayudante, asesor o creador de programaciones). Con su
    expediente y perfil, que son datos suyos. No se puede eliminar a un
    superusuario ni a uno mismo.
    """
    acceso = 'personal.eliminar'
    def post(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        if persona.is_superuser:
            messages.error(request, "No se puede eliminar la cuenta de un superadministrador.")
            return redirect('gestion:ficha_persona', pk=pk)
        if persona.pk == request.user.pk:
            messages.error(request, "No puedes eliminar tu propia cuenta.")
            return redirect('gestion:ficha_persona', pk=pk)
        return _eliminar_si_no_tiene_uso(request, persona, 'la persona', 'gestion:lista_personal')

# --- Vistas para Administración de Usuarios ---

class ListaUsuariosView(SuperuserRequiredMixin, PaginadoMixin, ListView):
    model = User
    template_name = 'gestion/lista_usuarios.html'
    context_object_name = 'usuarios'
    ordering = ['first_name', 'username']

class CrearUsuarioView(SuperuserRequiredMixin, SuccessMessageMixin, CreateView):
    model = User
    form_class = CrearUsuarioForm
    template_name = 'gestion/form_usuario.html'
    success_url = reverse_lazy('gestion:lista_usuarios')
    success_message = "¡Usuario creado exitosamente!"

    def form_valid(self, form):
        # El formulario UserCreationForm se encarga de guardar el usuario y hashear la contraseña
        response = super().form_valid(form)
        
        # Asignamos el usuario al grupo seleccionado
        grupo = form.cleaned_data['grupo']
        self.object.groups.add(grupo)
        
        return response

class ActualizarUsuarioView(AdministradorRequiredMixin, SuccessMessageMixin, UpdateView):
    model = User
    form_class = ActualizarUsuarioForm
    template_name = 'gestion/form_usuario.html'
    success_url = reverse_lazy('gestion:lista_usuarios')
    success_message = "¡Usuario actualizado exitosamente!"

    def dispatch(self, request, *args, **kwargs):
        # Solo un superusuario edita a otro superusuario (ver _protege_superusuario).
        if request.user.is_authenticated and not request.user.is_superuser:
            persona = self.get_object()
            if persona.is_superuser:
                messages.error(
                    request,
                    "Solo un superadministrador puede modificar la cuenta de otro superadministrador."
                )
                return redirect('gestion:lista_usuarios')
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        # Guardamos el usuario
        response = super().form_valid(form)
        
        # Actualizamos la pertenencia al grupo
        grupo = form.cleaned_data['grupo']
        self.object.groups.clear() # Limpiamos los grupos anteriores
        self.object.groups.add(grupo) # Añadimos el nuevo grupo

        return response




def _cargar_soporte_orden(request, orden):
    """
    Guarda el soporte que venga en el POST (tiquete de báscula o fotos del
    registro fotográfico). Lo usan el conductor desde su vista y el asesor
    desde el expediente, para que gestión pueda completar lo que falte.
    Devuelve True si el POST era de un soporte (haya salido bien o mal).
    """
    if 'submit_bascula' in request.POST and orden.requiere_bascula:
        archivo = request.FILES.get('bascula_adjunto')
        if archivo:
            tenia = bool(orden.bascula_adjunto)
            orden.bascula_adjunto = archivo
            orden.save(update_fields=['bascula_adjunto'])
            messages.success(request, f"Soporte de báscula {'reemplazado' if tenia else 'cargado'}.")
        else:
            messages.error(request, "Selecciona la foto o el archivo del tiquete de báscula.")
        return True

    if 'submit_fotos' in request.POST and orden.requiere_registro_fotografico:
        fotos = request.FILES.getlist('fotos')
        # Con puntos marcados, cada foto se guarda en el suyo (`punto` =
        # 'punto:<id>'); sin puntos, es una foto general.
        puntos = {p['clave']: p for p in orden.puntos_marcados()}
        clave = (request.POST.get('punto') or '').strip()
        if puntos and clave not in puntos:
            messages.error(request, "Indica a cuál punto corresponden las fotos.")
            return True
        punto = puntos.get(clave)
        if fotos:
            for foto in fotos:
                FotoRegistro.objects.create(
                    orden=orden, archivo=foto, subido_por=request.user,
                    punto=punto['punto'] if punto else None)
            n = len(fotos)
            messages.success(
                request,
                f"{n} foto{'s' if n != 1 else ''}{f' de {punto[chr(110)+chr(111)+chr(109)+chr(98)+chr(114)+chr(101)]}' if punto else ''} "
                f"del registro fotográfico cargada{'s' if n != 1 else ''}."
            )
        else:
            messages.error(request, "Selecciona al menos una foto del servicio.")
        return True
    return False


class OrdenServicioDetailView(AsesorRequiredMixin, DetailView):
    acceso = 'ordenes.ver'
    acceso_escribir = 'ordenes.editar'
    model = OrdenServicio
    template_name = 'gestion/ordenservicio_detail.html'
    context_object_name = 'orden'

    def get_queryset(self):
        # Precargamos personal y sus documentos (se usan varias veces en la plantilla).
        # Cartera (oct-2026): a la asesora, una orden ajena no le existe (404).
        return solo_cartera(super().get_queryset(), self.request.user).prefetch_related(
            'recorridos__vehiculo',
            'recorridos__conductor__documentos_personales',
            'recorridos__ayudante__documentos_personales',
            'recorridos__ayudante2__documentos_personales',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Formulario para subir documentos (los recorridos vienen de la
        # programación: aquí no se añaden).
        context['form_documento'] = DocumentoOrdenForm()
        # Novedades de la orden (dic-2026): cambios de vehículo o personal.
        from .novedades_orden import puede_registrar_novedad
        context['puede_novedad'] = puede_registrar_novedad(self.object)[0]
        context['novedades_orden'] = self.object.novedades_orden.select_related('registrada_por')
        # Disposición del residuo: el estado vive en la orden. Los
        # administradores pueden corregirlo a mano desde aquí.
        context['disposicion'] = self.object.disposicion_vigente
        context['historial_disposicion'] = list(
            self.object.disposiciones.select_related('dispositor', 'registrado_por', 'deshecha_por')[:8])
        context['gestores'] = Dispositor.objects.filter(activo=True, tipo='PROVEEDOR').order_by('nombre')
        context['hoy'] = timezone.localdate()
        # Vehículos operativos con documentos vencidos/por vencer (aviso al asignar).
        context['vehiculos_con_alerta'] = [
            v for v in Vehiculo.objects.filter(estado='OPERATIVO') if v.tiene_alerta_documentos
        ]

        # Personal (conductores/ayudantes) de esta orden con documentos vencidos o
        # por vencer, para avisar en el expediente. Se recorre una sola vez.
        personal_con_alerta = []
        vistos = set()
        for recorrido in self.object.recorridos.all():
            for persona in (recorrido.conductor, recorrido.ayudante, recorrido.ayudante2):
                if persona and persona.pk not in vistos:
                    vistos.add(persona.pk)
                    docs_alerta = [d for d in persona.documentos_personales.all() if d.tiene_alerta]
                    if docs_alerta:
                        personal_con_alerta.append({'persona': persona, 'documentos': docs_alerta})
        context['personal_con_alerta'] = personal_con_alerta
        # Novedades operacionales y control de ACPM que reportó el conductor:
        # es control interno (no va en el acta que firma el cliente), así que se
        # consulta desde aquí.
        hojas = []
        for recorrido in self.object.recorridos.all().order_by('fecha_recorrido'):
            manifiesto = getattr(recorrido, 'manifiesto', None)
            if manifiesto is None:
                continue
            novedades = list(manifiesto.novedades_operacionales.all())
            medidas = list(manifiesto.medidas_acpm.all())
            if novedades or medidas:
                hojas.append({'recorrido': recorrido, 'novedades': novedades,
                              'medidas': medidas})
        context['hojas_conductor'] = hojas


        # Acta(s) en formato documento (igual al PDF) para la pestaña de la orden.
        context['actas_formato'] = _actas_formato(
            self.object.recorridos.all().order_by('fecha_recorrido'))
        # Las fotos del registro, agrupadas por punto (oct-2026).
        context['fotos_por_punto'] = (self.object.fotos_por_punto()
                                      if self.object.requiere_registro_fotografico else [])
        # Otros adjuntos de la orden (p. ej. el acta física de una orden
        # histórica); las fotos de registro ya se muestran como soportes.
        context['documentos_orden'] = self.object.documentos.all()
        # Evidencias que subieron los ayudantes desde su enlace, agrupadas por
        # persona (la programación de origen es la que las tiene).
        programacion = getattr(self.object, 'programacion_origen', None)
        evidencias = []
        if programacion is not None:
            for cuadrilla in programacion.cuadrillas.prefetch_related('fotos_ayudantes'):
                for slot in (1, 2):
                    persona = cuadrilla.ayudante_de(slot)
                    fotos = [f for f in cuadrilla.fotos_ayudantes.all() if f.slot == slot]
                    pedidas = cuadrilla.fotos_pedidas(slot)
                    if persona is None or not (fotos or pedidas):
                        continue
                    subidas = {f.novedad for f in fotos}
                    pendientes = [p for p in pedidas if p['codigo'] not in subidas]
                    evidencias.append({
                        'persona': persona,
                        'cuadrilla': cuadrilla,
                        'slot': slot,
                        'fotos': fotos,
                        'pendientes': pendientes,
                        'faltan': [p['etiqueta'] for p in pendientes],
                    })
        context['evidencias_ayudantes'] = evidencias

        # A qué correo le llega el enlace a CADA ayudante, con su botón de
        # reenviar — el mismo aviso que ya tenía el conductor. Va en la tarjeta
        # del recorrido, así que existe aunque al ayudante no le falten fotos
        # (antes el reenvío solo aparecía en Evidencias mientras faltaran).
        # El destinatario es el ayudante de la CUADRILLA: su token vive ahí.
        if programacion is not None:
            cuadrillas = list(programacion.cuadrillas.all())
            for recorrido in self.object.recorridos.all():
                cuadrilla = next(
                    (c for c in cuadrillas if c.vehiculo_id == recorrido.vehiculo_id),
                    cuadrillas[0] if cuadrillas else None)
                avisos = []
                if cuadrilla is not None:
                    for slot in (1, 2):
                        persona = cuadrilla.ayudante_de(slot)
                        if persona is not None:
                            avisos.append({
                                'persona': persona, 'cuadrilla': cuadrilla,
                                'slot': slot,
                                'observacion': cuadrilla.observacion_de(slot),
                            })
                # Se cuelga del objeto: la plantilla itera estas mismas
                # instancias (vienen del prefetch de la orden).
                recorrido.avisos_ayudantes = avisos
        # ¿Los soportes exigidos (báscula / fotos) ya están completos?
        orden = self.object
        context['soportes_ok'] = (
            (not orden.requiere_bascula or bool(orden.bascula_adjunto))
            and orden.fotos_completas()
        )
        return context

    def post(self, request, *args, **kwargs):
        orden = self.get_object()

        # Quitar una foto del registro fotográfico o el tiquete de báscula que
        # ya subió el equipo (oct-2026): solo desde el expediente, que es de
        # administradores y asesores. El archivo se borra del almacenamiento.
        if 'submit_quitar_foto' in request.POST:
            foto = orden.fotos_registro.select_related('punto').filter(
                pk=request.POST.get('foto') or 0).first()
            if foto is None:
                messages.error(request, "Esa foto no es de esta orden.")
            else:
                donde = f" de {foto.punto.nombre}" if foto.punto else ""
                foto.archivo.delete(save=False)
                foto.delete()
                messages.success(request, f"Foto{donde} quitada del registro fotográfico.")
            return redirect('gestion:detalle_orden', pk=orden.pk)
        # Igual con las evidencias de los ayudantes: la novedad vuelve a quedar
        # pendiente y se carga de nuevo (aquí o desde su enlace si sigue vigente).
        if 'submit_quitar_foto_ayudante' in request.POST:
            programacion = getattr(orden, 'programacion_origen', None)
            foto = (FotoAyudante.objects.filter(
                cuadrilla__programacion=programacion,
                pk=request.POST.get('foto') or 0).first() if programacion else None)
            if foto is None:
                messages.error(request, "Esa foto no es de esta orden.")
            else:
                etiqueta = foto.get_novedad_display_label()
                foto.archivo.delete(save=False)
                foto.delete()
                messages.success(request, f"Foto del ayudante quitada ({etiqueta}).")
            return redirect('gestion:detalle_orden', pk=orden.pk)
        if 'submit_quitar_bascula' in request.POST:
            if orden.bascula_adjunto:
                orden.bascula_adjunto.delete(save=False)
                orden.save(update_fields=['bascula_adjunto'])
                messages.success(request, "Tiquete de báscula quitado: la orden vuelve a tenerlo pendiente.")
            else:
                messages.error(request, "La orden no tiene tiquete de báscula.")
            return redirect('gestion:detalle_orden', pk=orden.pk)

        # Soportes (báscula / fotos): el asesor puede completarlos si el
        # conductor no lo ha hecho, añadir más fotos o cambiar el tiquete.
        if _cargar_soporte_orden(request, orden):
            return redirect('gestion:detalle_orden', pk=orden.pk)

        # Corrección a mano del estado de disposición (SOLO administradores,
        # decisión del usuario, sep-2026): para lo que no pasó por el plan.
        if 'submit_marcar_sin_disponer' in request.POST or 'submit_marcar_dispuesta' in request.POST:
            # Administradores, o un asesor con «disposiciones.editar» (nov-2026).
            if not tiene_acceso(request.user, 'disposiciones.editar'):
                return HttpResponseForbidden("Solo los administradores corrigen la disposición.")
            nota = (request.POST.get('nota') or '').strip()
            if not nota:
                messages.error(request, "Escribe por qué se corrige: es la trazabilidad del residuo.")
                return redirect('gestion:detalle_orden', pk=orden.pk)
            if 'submit_marcar_sin_disponer' in request.POST:
                orden.deshacer_disposicion(usuario=request.user, nota=f"Corregida a mano: {nota}")
                messages.warning(request, f"La orden #{orden.numero_orden} queda SIN DISPONER.")
                return redirect('gestion:detalle_orden', pk=orden.pk)
            from django.utils.dateparse import parse_date
            fecha = parse_date((request.POST.get('fecha') or '').strip()) or timezone.localdate()
            if fecha > timezone.localdate():
                messages.error(request, "El día de la disposición no puede ser futuro.")
                return redirect('gestion:detalle_orden', pk=orden.pk)
            gestor = Dispositor.objects.filter(pk=request.POST.get('dispositor') or None,
                                               tipo='PROVEEDOR').first()
            orden.registrar_disposicion(
                via='MANUAL', fecha=fecha, usuario=request.user, dispositor=gestor,
                nota=f"Corregida a mano: {nota}")
            messages.success(request, f"La orden #{orden.numero_orden} queda DISPUESTA "
                                      f"({fecha:%d/%m/%Y}).")
            return redirect('gestion:detalle_orden', pk=orden.pk)

        # Fotos de los AYUDANTES: si alguno no subió las suyas por su enlace,
        # gestión las carga aquí (sirve aunque el enlace ya haya vencido).
        if 'submit_foto_ayudante' in request.POST:
            programacion = getattr(orden, 'programacion_origen', None)
            cuadrilla = (programacion.cuadrillas.filter(
                pk=request.POST.get('cuadrilla')).first() if programacion else None)
            slot = request.POST.get('slot')
            novedad = request.POST.get('novedad', '')
            fotos = request.FILES.getlist('fotos_ayudante')
            slot = int(slot) if slot in ('1', '2') else None
            codigos = ({f['codigo'] for f in cuadrilla.fotos_pedidas(slot)}
                       if cuadrilla and slot else set())
            if not cuadrilla or slot is None or cuadrilla.ayudante_de(slot) is None:
                messages.error(request, "Ese ayudante no corresponde a esta orden.")
            elif novedad not in codigos:
                messages.error(request, "Esa foto no corresponde al turno del ayudante.")
            elif not fotos:
                messages.error(request, "Selecciona la foto del ayudante antes de enviarla.")
            else:
                for foto in fotos:
                    FotoAyudante.objects.create(
                        cuadrilla=cuadrilla, slot=slot, novedad=novedad, archivo=foto)
                nombre = cuadrilla.ayudante_de(slot)
                messages.success(
                    request,
                    f"{len(fotos)} foto{'s' if len(fotos) != 1 else ''} cargada"
                    f"{'s' if len(fotos) != 1 else ''} por gestión para "
                    f"{nombre.get_full_name() or nombre.username}."
                )
            return redirect('gestion:detalle_orden', pk=orden.pk)

        # Reenviar al conductor su correo con el enlace a la orden.
        if 'submit_reenviar_conductor' in request.POST:
            recorrido = orden.recorridos.filter(
                pk=request.POST.get('recorrido')).select_related('conductor').first()
            cuadrilla = None
            programacion = getattr(orden, 'programacion_origen', None)
            if programacion is not None and recorrido is not None:
                # La cuadrilla aporta los datos del servicio; el destinatario
                # es el conductor del RECORRIDO (puede haber cambiado después).
                cuadrilla = programacion.cuadrillas.filter(
                    vehiculo=recorrido.vehiculo_id).first() or programacion.cuadrillas.first()
            if recorrido is None or cuadrilla is None:
                messages.error(request, "Ese recorrido no corresponde a esta orden.")
            elif recorrido.conductor_id is None:
                messages.error(request, "El recorrido no tiene conductor asignado.")
            else:
                try:
                    enviado, aviso = _correo_conductor(
                        request, cuadrilla, conductor=recorrido.conductor)
                except Exception as e:
                    messages.warning(request, f"No se pudo reenviar el correo ({e}).")
                else:
                    if enviado:
                        messages.success(
                            request,
                            f"Correo reenviado a "
                            f"{recorrido.conductor.get_full_name() or recorrido.conductor.username} "
                            f"({recorrido.conductor.email})."
                        )
                    if aviso:
                        messages.warning(request, aviso)
            return redirect('gestion:detalle_orden', pk=orden.pk)

        # Observaciones para UN ayudante: se guardan y se le avisan en el mismo
        # clic (es lo que reemplaza la llamada telefónica). Sin correo, la
        # observación queda guardada igual: la verá en su enlace personal.
        if 'submit_observacion_ayudante' in request.POST:
            programacion = getattr(orden, 'programacion_origen', None)
            cuadrilla = (programacion.cuadrillas.filter(
                pk=request.POST.get('cuadrilla')).first() if programacion else None)
            slot = request.POST.get('slot')
            slot = int(slot) if slot in ('1', '2') else None
            if not cuadrilla or slot is None or cuadrilla.ayudante_de(slot) is None:
                messages.error(request, "Ese ayudante no corresponde a esta orden.")
                return redirect('gestion:detalle_orden', pk=orden.pk)

            ayudante = cuadrilla.ayudante_de(slot)
            nombre = ayudante.get_full_name() or ayudante.username
            texto = (request.POST.get('observacion') or '').strip()
            cuadrilla.poner_observacion(slot, texto)
            if not texto:
                messages.success(request, f"Se quitaron las observaciones de {nombre}.")
                return redirect('gestion:detalle_orden', pk=orden.pk)

            messages.success(request, f"Observaciones guardadas para {nombre}.")
            try:
                enviado, aviso = _correo_ayudante(request, cuadrilla, slot)
            except Exception as e:
                messages.warning(
                    request,
                    f"No se le pudo avisar por correo ({e}); las observaciones "
                    f"quedaron guardadas y las verá en su enlace.")
            else:
                if enviado:
                    messages.success(
                        request,
                        f"Se le avisó a {nombre} ({ayudante.email}) con las "
                        f"observaciones incluidas.")
                    if not cuadrilla.acceso_vigente:
                        messages.warning(
                            request,
                            "Ojo: su enlace ya venció, así que solo podrá leerlas "
                            "en el correo.")
                else:
                    messages.warning(request, aviso)
            return redirect('gestion:detalle_orden', pk=orden.pk)

        # Reenviar al ayudante su correo con el enlace (token) para subir fotos.
        if 'submit_reenviar_ayudante' in request.POST:
            programacion = getattr(orden, 'programacion_origen', None)
            cuadrilla = (programacion.cuadrillas.filter(
                pk=request.POST.get('cuadrilla')).first() if programacion else None)
            slot = request.POST.get('slot')
            slot = int(slot) if slot in ('1', '2') else None
            if not cuadrilla or slot is None or cuadrilla.ayudante_de(slot) is None:
                messages.error(request, "Ese ayudante no corresponde a esta orden.")
            else:
                try:
                    enviado, aviso = _correo_ayudante(request, cuadrilla, slot)
                except Exception as e:
                    messages.warning(request, f"No se pudo reenviar el correo ({e}).")
                else:
                    if enviado:
                        ayudante = cuadrilla.ayudante_de(slot)
                        messages.success(
                            request,
                            f"Correo reenviado a "
                            f"{ayudante.get_full_name() or ayudante.username} "
                            f"({ayudante.email}) con el enlace de su servicio."
                        )
                        if not cuadrilla.acceso_vigente:
                            messages.warning(
                                request,
                                "Ojo: su enlace ya venció "
                                f"(era válido hasta el {cuadrilla.fecha_limite_acceso:%d/%m/%Y}), "
                                "así que podrá ver el servicio pero no subir fotos. "
                                "Puedes cargarlas tú desde esta página."
                            )
                    if aviso:
                        messages.warning(request, aviso)
            return redirect('gestion:detalle_orden', pk=orden.pk)

        if 'submit_documento' in request.POST:
            form = DocumentoOrdenForm(request.POST, request.FILES)
            if form.is_valid():
                documento = form.save(commit=False)
                documento.orden = orden
                documento.save()
                messages.success(request, 'Documento adjuntado exitosamente.')
            else:
                messages.error(request, 'Error al adjuntar el documento.')

        return redirect('gestion:detalle_orden', pk=orden.pk)


class EditarRecorridoView(AsesorRequiredMixin, UpdateView):
    """
    Corrige un recorrido que quedó mal (fecha, vehículo, conductor, ayudante).
    Es la forma de arreglar una orden sin borrarla.
    """
    acceso = 'ordenes.editar'
    model = Recorrido
    form_class = RecorridoForm
    template_name = 'gestion/form_recorrido.html'

    def get_queryset(self):
        return solo_cartera(super().get_queryset(), self.request.user, 'orden__cliente')

    def form_valid(self, form):
        form.save()   # Recorrido.save recalcula el estado de la orden
        messages.success(self.request, "Recorrido actualizado.")
        return redirect('gestion:detalle_orden', pk=self.object.orden_id)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['orden'] = self.object.orden
        return context


class EliminarRecorridoView(AsesorRequiredMixin, View):
    """
    Quita un recorrido de la orden (solo POST). Al borrarlo caen su manifiesto y
    su encuesta (CASCADE) y se recalcula el estado de la orden. La orden completa
    solo se elimina desde el admin de Django.
    """
    acceso = 'ordenes.editar'
    def post(self, request, pk):
        recorrido = get_object_or_404(solo_cartera(Recorrido.objects.all(), request.user, 'orden__cliente'), pk=pk)
        orden = recorrido.orden
        # Con el acta firmada por el cliente, quitar el recorrido arrastraría
        # la firma y la encuesta en cascada: evidencia que no se recupera.
        manifiesto = Manifiesto.objects.filter(recorrido=recorrido).first()
        if manifiesto is not None and manifiesto.estado_firma == 'FIRMADO':
            messages.error(
                request,
                "Este recorrido tiene el acta FIRMADA por el cliente: quitarlo "
                "borraría la firma y la encuesta. Si de verdad hay que "
                "eliminarlo, es desde el admin de Django."
            )
            return redirect('gestion:detalle_orden', pk=orden.pk)
        # Como los recorridos ya no se pueden añadir, quitar el último dejaría
        # la orden vacía y sin forma de arreglarla desde la app.
        if orden.recorridos.count() <= 1:
            messages.error(
                request,
                "No puedes quitar el único recorrido de la orden: quedaría vacía y "
                "los recorridos ya no se añaden a mano. Corrígelo con «Editar "
                "recorrido», o cancela la orden."
            )
            return redirect('gestion:detalle_orden', pk=orden.pk)
        recorrido.delete()
        _recalcular_estado_orden(orden)
        messages.success(request, "Recorrido eliminado de la orden.")
        return redirect('gestion:detalle_orden', pk=orden.pk)


@login_required
def feed_calendario(request):
    """
    Eventos del calendario. La agenda es SOLO de gestión: ningún otro rol
    recibe nada (las órdenes, los clientes y las placas son información de
    gestión — decisión del usuario, ago-2026). El conductor tampoco: se le
    quitó el calendario junto con el historial (oct-2026), su casa es «Mi
    jornada» con lo de hoy.
    """
    user = request.user
    es_gestion = autoriza(user, es_administrador(user) or es_asesor(user), 'calendario.ver')
    if not es_gestion:
        return JsonResponse({'error': 'Sin acceso al calendario.'}, status=403)

    # Cartera (oct-2026): la asesora, solo los servicios de sus clientes.
    recorridos = solo_cartera(Recorrido.objects.all(), user, 'orden__cliente')

    recorridos = recorridos.exclude(
        orden__estado_orden='CANCELADA'
    ).select_related('vehiculo', 'orden', 'contratista')
    
    eventos = []
    colores_vehiculos = {}
    colores_disponibles = ['#007bff', '#28a745', '#dc3545', '#ffc107', '#17a2b8', '#6610f2']

    for recorrido in recorridos:
        # El de un contratista no tiene vehículo: va con su nombre (y su color).
        vehiculo_id = recorrido.vehiculo_id
        if vehiculo_id not in colores_vehiculos:
            colores_vehiculos[vehiculo_id] = colores_disponibles[len(colores_vehiculos) % len(colores_disponibles)]

        evento = {
            'title': f'Orden #{recorrido.orden.numero_orden} - {recorrido.placa or recorrido.responsable_empresa}',
            'start': recorrido.fecha_recorrido.strftime("%Y-%m-%d"),
            'url': reverse('gestion:detalle_orden', args=[recorrido.orden.pk]),
            'color': colores_vehiculos[vehiculo_id],
        }
        eventos.append(evento)
    
    return JsonResponse(eventos, safe=False)


class CalendarioView(AsesorRequiredMixin, TemplateView):
    """
    Agenda de servicios. Muestra órdenes y placas, así que la ve solo gestión
    (superusuario, Administradores, Asesores). El conductor ya no (oct-2026).
    """
    acceso = 'calendario.ver'
    template_name = 'gestion/calendario.html'



# --- REPORTES: reemplazado por el tablero de gerencia (gestion/gerencia.py, nov-2026) ---


# --- Mixin de Seguridad para Conductores ---
class ConductorRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.groups.filter(name='Conductores').exists()

# --- NUEVA VISTA: DASHBOARD DEL CONDUCTOR ---
class DashboardConductorView(ConductorRequiredMixin, TemplateView):
    template_name = 'gestion/dashboard_conductor.html'

    def get_context_data(self, **kwargs):
        """
        La casa del conductor (oct-2026, rediseño «muy sencillo»): SOLO los
        servicios de hoy, en tarjetas grandes. Ni los de días anteriores ni los
        que vienen (decisión de Santiago, oct-2026: el conductor no ve su
        historial). Reemplaza también a «Mis recorridos», que repetía lo mismo.
        """
        context = super().get_context_data(**kwargs)
        hoy = timezone.localdate()
        context['hoy'] = hoy
        tarjetas = [
            _tarjeta_conductor(r) for r in
            _recorridos_del_conductor_hoy(self.request.user)
            .select_related('orden', 'orden__cliente', 'orden__programacion_origen',
                            'vehiculo', 'manifiesto', 'encuesta_conductor')
            .order_by('orden__fecha_creacion')]
        context['tarjetas_hoy'] = [t for t in tarjetas if t['recorrido'].fecha_recorrido == hoy]
        # Lo de ayer que sigue sin cerrar (nov-2026): el servicio de noche que
        # terminó de madrugada. Va primero, para que lo cierre.
        context['tarjetas_ayer'] = [t for t in tarjetas if t['recorrido'].fecha_recorrido != hoy]
        # Los viajes de disposición agendados de hoy (oct-2026): su tarjeta
        # aparte, con el preoperacional como tarea.
        from planes.models import ViajeDisposicion
        viajes = (ViajeDisposicion.objects
                  .filter(fecha=hoy, estado__in=('AGENDADA', 'REALIZADA'),
                          asignaciones__persona=self.request.user)
                  .select_related('vehiculo', 'dispositor', 'preoperacional')
                  .prefetch_related('ordenes').distinct())
        context['viajes_hoy'] = [{'viaje': v, 'pre': getattr(v, 'preoperacional', None)}
                                 for v in viajes]
        context['total_hoy'] = len(context['tarjetas_hoy']) + len(context['viajes_hoy'])
        return context
    

class SinAccesoView(LoginRequiredMixin, TemplateView):
    """
    Casa de las cuentas que existen solo por su expediente (Director Técnico,
    SISO, Soldador - Armador): entran, pero no tienen ningún módulo asignado.
    No muestra ningún dato de la operación. Auxiliares Administrativas y
    Administrativo salieron de aquí en sep-2026: ahora trabajan las básculas.
    """
    template_name = 'gestion/sin_acceso.html'


@login_required
def dashboard_redirect_view(request):
    """
    La casa de cada rol al iniciar sesión. El TABLERO es solo del
    administrador (ver DashboardView): a los demás se les manda a la pantalla
    donde de verdad trabajan, para que nadie aterrice en un 403.
    """
    user = request.user
    if es_administrador(user):
        return redirect('gestion:dashboard')
    if user.groups.filter(name='Conductores').exists():
        return redirect('gestion:dashboard_conductor')
    if es_talento_humano(user):
        # Su casa es el listado de personal: no ve nada más del sistema.
        return redirect('gestion:lista_personal')
    if es_asesor(user):
        # El asesor vive en las órdenes (su lista de seguimiento); si se las
        # quitaron, en la primera pantalla que sí pueda abrir (accesos.CASAS).
        return redirect(casa_de_asesor(user) or 'gestion:sin_acceso')
    if user.groups.filter(name='Planificadores').exists():
        return redirect('gestion:planificacion')
    if user.groups.filter(name__in=GRUPOS_BASCULA).exists():
        # Su único módulo: la cola de tiquetes de báscula.
        return redirect('gestion:basculas')
    if user.groups.filter(name__in=GRUPOS_PESV).exists():
        # La SISO vive en la carpeta del PESV (oct-2026).
        return redirect('gestion:pesv')
    # Cargos sin módulo propio (Director Técnico, Soldador...): su
    # cuenta existe por el expediente, no para operar el CRM.
    return redirect('gestion:sin_acceso')
    


# --- VISTA PRINCIPAL PARA CONDUCTORES ---
class MisRecorridosView(ConductorRequiredMixin, View):
    """
    «Mis recorridos» repetía lo de «Mi jornada»: desde oct-2026 todo vive allí
    (hoy, pendientes y próximos). La dirección se conserva por si alguien la
    tiene guardada.
    """
    def get(self, request, *args, **kwargs):
        return redirect('gestion:dashboard_conductor')


# --- HISTORIAL DEL CONDUCTOR ---
def _es_de_la_jornada(recorrido):
    """
    ¿El conductor todavía trabaja este recorrido? Los de HOY, y los de ayer
    que sigan sin cerrar (nov-2026): un servicio que empieza a las 23:00 y
    acaba a las 4:00 lleva la fecha del día en que empezó, y el conductor
    tiene que poder sacar el QR, guardar la hoja y cerrar al terminar. Al
    cerrarlo (COMPLETADO) el de ayer sale de su jornada.
    """
    hoy = timezone.localdate()
    return (recorrido.fecha_recorrido == hoy
            or (recorrido.fecha_recorrido == hoy - datetime.timedelta(days=1)
                and recorrido.estado != 'COMPLETADO'))


def _recorridos_del_conductor_hoy(user):
    """
    Lo único que el conductor ve y trabaja: sus recorridos de HOY y los de
    ayer que no cerró (la misma regla de `_es_de_la_jornada`). El historial
    de órdenes no es suyo (decisión de Santiago, oct-2026).
    """
    hoy = timezone.localdate()
    return Recorrido.objects.filter(conductor=user).filter(
        Q(fecha_recorrido=hoy)
        | (Q(fecha_recorrido=hoy - datetime.timedelta(days=1)) & ~Q(estado='COMPLETADO')))


def _tarjeta_conductor(recorrido, con_tareas=True):
    """
    Lo que muestra cada servicio en «Mi jornada»: a dónde va, qué le falta en
    palabras (las mismas tareas de la orden) y el enlace para llegar en el mapa.
    """
    from urllib.parse import quote
    orden = recorrido.orden
    programacion = getattr(orden, 'programacion_origen', None)
    tarjeta = {
        'recorrido': recorrido,
        'orden': orden,
        'hora': programacion.hora_servicio if programacion else None,
        'mapa': ('https://www.google.com/maps/search/?api=1&query=' + quote(orden.direccion_servicio)
                 if orden.direccion_servicio else ''),
        'faltan': [],
    }
    if con_tareas:
        acta, estado = _acta_para_vista(recorrido)
        grupos = orden.fotos_por_punto() if orden.requiere_registro_fotografico else []
        tareas = _tareas_servicio_conductor(
            orden, [{'recorrido': recorrido, 'acta': acta, 'estado': estado}], grupos)
        tarjeta['faltan'] = [t['titulo_corto'] for t in tareas if not t['hecha']]
    tarjeta['cerrado'] = recorrido.estado == 'COMPLETADO' or (con_tareas and not tarjeta['faltan'])
    return tarjeta


# --- VISTA DE ORDEN PARA EL CONDUCTOR ---
def _tareas_servicio_conductor(orden, actas_formato, grupos_fotos):
    """
    Las tareas del conductor para cerrar el servicio, en lenguaje simple y
    en el orden natural del día. Todas se pueden hacer cuando él quiera;
    solo la encuesta de cierre espera a la firma del cliente (firmarla
    marca el recorrido COMPLETADO, no puede ir antes).
    """
    varios = len(actas_formato) > 1
    tareas = []

    def fecha_de(item):
        # Con un solo recorrido no hace falta repetir la fecha en cada tarea.
        return (' · ' + item['recorrido'].fecha_recorrido.strftime('%d/%m/%Y')
                if varios else '')

    # El preoperacional va primero: es la revisión del vehículo ANTES de
    # salir (oct-2026, pedido de la SISO). Sin tipo en el vehículo no hay
    # lista que llenar: la tarea se lo dice al conductor y queda bloqueada.
    for item in actas_formato:
        rec = item['recorrido']
        if rec.vehiculo_id is None:
            continue    # el de un contratista: no hay vehículo que revisar
        pre = getattr(rec, 'preoperacional', None)
        placa = rec.vehiculo.placa
        con_tipo = bool(rec.vehiculo.tipo) or pre is not None
        if pre is not None:
            detalle = ('Registrado: vehículo apto para operar.' if pre.apto else
                       'Registrado con hallazgos: la oficina ya fue avisada.')
        elif con_tipo:
            detalle = f'Revisa el {placa} punto por punto antes de salir.'
        else:
            detalle = (f'El vehículo {placa} no tiene tipo registrado: pídele a la '
                       'oficina que lo ponga para poder hacer la revisión.')
        tareas.append({
            'titulo': 'Haz el preoperacional del vehículo' + fecha_de(item),
            'titulo_corto': 'el preoperacional',
            'detalle': detalle,
            'icono': 'bi-clipboard2-check-fill',
            'hecha': pre is not None,
            'habilitada': con_tipo,
            'url': (reverse('gestion:preoperacional', kwargs={'pk': rec.pk})
                    if con_tipo else None),
            # Hecho, vuelve a entrar a VER sus respuestas (sin PDF: el
            # conductor no descarga documentos, oct-2026).
            'boton': 'Ver tus respuestas' if pre is not None else 'Revisar',
            'formulario': None,
        })

    for item in actas_formato:
        rec, estado = item['recorrido'], item['estado']
        # Hecha cuando se GUARDÓ la hoja: abrir el QR crea el acta, pero eso no
        # es haber llenado los datos (oct-2026).
        guardada = estado == 'FIRMADA' or (estado == 'DILIGENCIADA'
                                           and _acta_lista_para_firmar(item['acta']))
        tareas.append({
            'titulo': 'Llena los datos del servicio' + fecha_de(item),
            'titulo_corto': 'los datos del servicio',
            'detalle': ('Datos guardados y firmados.' if estado == 'FIRMADA' else
                        'Datos guardados. Puedes corregirlos hasta que el cliente firme.'
                        if guardada else
                        'Novedades del día y observaciones.'),
            'icono': 'bi-pen-fill',
            'hecha': guardada,
            'habilitada': True,
            'url': (None if estado == 'FIRMADA' else
                    reverse('gestion:firmar_manifiesto_step',
                            kwargs={'pk': rec.pk, 'step': 'paso3'})),
            'boton': 'Corregir' if guardada else 'Llenar',
            'formulario': None,
        })

    # El tiquete de báscula ya no es tarea del conductor (oct-2026, pedido de
    # Santiago): lo sube la oficina desde el módulo de Básculas.

    # Una tarea por cada punto donde se exigen fotos (oct-2026); sin puntos
    # marcados, una sola tarea general. `grupos_fotos` viene de
    # orden.fotos_por_punto().
    for grupo in grupos_fotos:
        if grupo['suelto']:
            continue
        nombre, con_fotos = grupo['nombre'], grupo['hecho']
        tareas.append({
            'titulo': f'Sube las fotos de {nombre}' if nombre else 'Sube las fotos del servicio',
            'titulo_corto': f'las fotos de {nombre}' if nombre else 'las fotos del servicio',
            'detalle': ('Fotos cargadas. Puedes añadir más si hace falta.' if con_fotos else
                        f'El registro fotográfico del trabajo en {nombre}'
                        + (f' ({grupo["direccion"]})' if grupo['direccion'] else '') + '.' if nombre else
                        'El registro fotográfico del trabajo realizado.'),
            'icono': 'bi-camera-fill',
            'hecha': con_fotos,
            'habilitada': True,
            'url': None,
            'boton': '',
            'formulario': 'fotos',
            'punto': grupo['clave'],
            'direccion': grupo['direccion'],
            'fotos': grupo['fotos'],
        })

    for item in actas_formato:
        rec, estado = item['recorrido'], item['estado']
        tareas.append({
            'titulo': 'Pídele la firma al cliente' + fecha_de(item),
            'titulo_corto': 'la firma del cliente',
            'detalle': ('El cliente ya respondió su encuesta y firmó.'
                        if estado == 'FIRMADA' else
                        'Muéstrale el QR: él responde su encuesta y firma desde su celular.'),
            'icono': 'bi-qr-code',
            'hecha': estado == 'FIRMADA',
            'habilitada': True,
            'url': (None if estado == 'FIRMADA' else
                    reverse('gestion:manifiesto_qr', kwargs={'pk': rec.pk})),
            'boton': 'Mostrar QR',
            'formulario': None,
        })

    for item in actas_formato:
        rec, estado = item['recorrido'], item['estado']
        con_encuesta = bool(getattr(rec, 'encuesta_conductor', None))
        tareas.append({
            'titulo': 'Responde tu encuesta de cierre' + fecha_de(item),
            'titulo_corto': 'tu encuesta de cierre',
            'detalle': ('¡Listo! Con esto el servicio quedó completado.'
                        if con_encuesta else
                        'Siete preguntas rápidas sobre tu jornada.'
                        if estado == 'FIRMADA' else
                        'Se habilita cuando el cliente firme.'),
            'icono': 'bi-clipboard-check',
            'hecha': con_encuesta,
            'habilitada': estado == 'FIRMADA',
            # Ya respondida, vuelve a entrar a VER sus respuestas (sin PDF:
            # el conductor no descarga documentos, oct-2026).
            'url': (reverse('gestion:encuesta_conductor', kwargs={'pk': rec.pk})
                    if estado == 'FIRMADA' else None),
            'boton': 'Ver tus respuestas' if con_encuesta else 'Responder',
            'formulario': None,
        })
    return tareas


class OrdenConductorDetailView(ConductorRequiredMixin, DetailView):
    """
    Ficha de la orden pensada para el conductor. Solo deja ver órdenes en las
    que tiene algún recorrido asignado (cualquier otra devuelve 404) y no expone
    datos financieros ni de gestión. Es de solo lectura salvo los SOPORTES del
    servicio: si la programación marcó báscula o registro fotográfico, el
    conductor carga aquí la foto del tiquete y las fotos del servicio.
    """
    model = OrdenServicio
    template_name = 'gestion/orden_conductor_detail.html'
    context_object_name = 'orden'

    def get_queryset(self):
        # Solo las órdenes propias del conductor, y solo las de HOY: las de
        # otros días no existen para él (oct-2026).
        return OrdenServicio.objects.filter(
            recorridos__in=_recorridos_del_conductor_hoy(self.request.user)
        ).distinct()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Solo los recorridos de hoy de esta orden asignados a este conductor.
        mis_recorridos = (_recorridos_del_conductor_hoy(self.request.user)
                          .filter(orden=self.object)
                          .select_related('vehiculo').order_by('-fecha_recorrido'))
        context['mis_recorridos'] = mis_recorridos
        # Acta(s) en formato documento (igual al PDF) para la pestaña del conductor.
        context['actas_formato'] = _actas_formato(mis_recorridos)
        # Las fotos del registro, por punto (oct-2026).
        context['fotos_registro'] = (self.object.fotos_por_punto()
                                     if self.object.requiere_registro_fotografico else [])
        # La lista de tareas del servicio y su avance (la pantalla del
        # conductor es una lista de chequeo, no un trámite).
        context['tareas'] = self._tareas_servicio(
            self.object, context['actas_formato'], context['fotos_registro'])
        hechas = sum(1 for t in context['tareas'] if t['hecha'])
        total = len(context['tareas'])
        context['progreso'] = {
            'hechas': hechas, 'total': total,
            'pct': int(hechas * 100 / total) if total else 0,
            'faltan': [t['titulo_corto'] for t in context['tareas'] if not t['hecha']],
        }
        from urllib.parse import quote
        direccion = self.object.direccion_servicio
        context['mapa'] = ('https://www.google.com/maps/search/?api=1&query=' + quote(direccion)
                           if direccion else '')
        return context

    def _tareas_servicio(self, orden, actas_formato, fotos_registro):
        return _tareas_servicio_conductor(orden, actas_formato, fotos_registro)


    def post(self, request, *args, **kwargs):
        """Carga de soportes: las fotos del registro fotográfico."""
        self.object = self.get_object()   # 404 si la orden no es suya
        if 'submit_bascula' in request.POST:
            # El tiquete lo sube la oficina desde Básculas (oct-2026).
            messages.error(request, "El tiquete de báscula lo sube la oficina.")
            return redirect('gestion:detalle_orden_conductor', pk=self.object.pk)
        if not _cargar_soporte_orden(request, self.object):
            messages.error(request, "Esta orden no tiene ese soporte habilitado.")
        return redirect('gestion:detalle_orden_conductor', pk=self.object.pk)


# --- NUEVA VISTA: TABLERO DE PLANIFICACIÓN ---
class PlanificacionView(PlanificadorRequiredMixin, TemplateView):
    template_name = 'gestion/planificacion.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # 1. Obtener la fecha (igual que en el expediente del vehículo)
        fecha_str = self.request.GET.get('fecha')
        fecha_seleccionada = timezone.localdate()
        if fecha_str:
            try:
                fecha_seleccionada = datetime.datetime.strptime(fecha_str, '%Y-%m-%d').date()
            except ValueError:
                pass # Mantener la fecha de hoy si el formato es incorrecto
        
        context['fecha_seleccionada'] = fecha_seleccionada

        # 2. Obtener los recorridos del día
        recorridos_del_dia = (solo_cartera(Recorrido.objects.all(), self.request.user, 'orden__cliente')
                              .filter(fecha_recorrido=fecha_seleccionada)
                              .select_related('vehiculo', 'conductor', 'orden__cliente'))
        context['recorridos_del_dia'] = recorridos_del_dia

        # 3. Identificar recursos OCUPADOS
        vehiculos_ocupados_ids = [r.vehiculo.id for r in recorridos_del_dia if r.vehiculo]
        conductores_ocupados_ids = [r.conductor.id for r in recorridos_del_dia if r.conductor]

        # 4. Obtener recursos DISPONIBLES (conductores activos, sin retirados)
        conductores = (User.objects.filter(groups__name__in=GRUPOS_CONDUCTOR)
                       .exclude(perfil__retirado=True).distinct())

        context['vehiculos_disponibles'] = Vehiculo.objects.filter(estado='OPERATIVO').exclude(id__in=vehiculos_ocupados_ids)
        context['conductores_disponibles'] = conductores.exclude(id__in=conductores_ocupados_ids)

        return context

    def post(self, request, *args, **kwargs):
        # Esta lógica maneja la re-asignación
        recorrido_id = request.POST.get('recorrido_id')
        nuevo_vehiculo_id = request.POST.get('vehiculo')
        nuevo_conductor_id = request.POST.get('conductor')

        try:
            recorrido = Recorrido.objects.get(id=recorrido_id)
            if nuevo_vehiculo_id:
                recorrido.vehiculo_id = nuevo_vehiculo_id
            if nuevo_conductor_id:
                recorrido.conductor_id = nuevo_conductor_id
            recorrido.save()
            messages.success(request, f"Recorrido #{recorrido.id} re-asignado exitosamente.")
        except Recorrido.DoesNotExist:
            messages.error(request, "El recorrido que intentas modificar no existe.")
            
        # Redirige a la misma página de planificación con la fecha seleccionada
        fecha = request.POST.get('fecha', timezone.localdate().isoformat())
        return redirect(f"{reverse('gestion:planificacion')}?fecha={fecha}")



class RegistrarPagoView(AdministradorRequiredMixin, CreateView):
    acceso = 'facturacion.facturar'
    # Los pagos son de la facturación: quien factura (la administradora).
    model = Pago
    form_class = PagoForm
    template_name = 'gestion/registrar_pago.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Obtenemos la orden desde la URL y la pasamos a la plantilla
        context['orden'] = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), self.request.user), pk=self.kwargs['orden_pk'])
        return context

    def form_valid(self, form):
        # Asignamos la orden al pago antes de guardarlo
        orden = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), self.request.user), pk=self.kwargs['orden_pk'])
        form.instance.orden = orden
        messages.success(self.request, "Pago registrado exitosamente.")
        return super().form_valid(form)

    def get_success_url(self):
        # Después de registrar el pago, volvemos al expediente de la orden
        return reverse('gestion:detalle_orden', kwargs={'pk': self.kwargs['orden_pk']})


class ConciliarOrdenView(AsesorRequiredMixin, View):
    """
    Concilia la "Transporte - Cantidad" de una orden (solo POST): el asesor la
    diligencia durante el mes, después de prestado el servicio. Guarda la
    cantidad en la programación de origen (y en el acta si ya existe — decisión
    provisional, ver OrdenServicio.conciliar_transporte) y limpia el estado
    PENDIENTE de la orden.
    """
    acceso = 'ordenes.conciliar'
    def post(self, request, pk):
        orden = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), request.user), pk=pk)
        # Desde la página de Conciliaciones cada fila se guarda sola: por
        # fetch (respuesta JSON, sin recargar) o, sin JavaScript, volviendo a
        # esa misma página. Desde el expediente se vuelve al expediente.
        por_fetch = request.headers.get('X-Requested-With') == 'fetch'
        volver = ('gestion:conciliaciones' if request.POST.get('volver') == 'conciliaciones'
                  else None)

        def responder(ok, texto, estado=200):
            if por_fetch:
                return JsonResponse({
                    'ok': ok, 'mensaje': texto, 'numero': orden.numero_orden,
                    'cantidad': orden.programacion_origen.transporte_cantidad
                    if ok and getattr(orden, 'programacion_origen', None) else '',
                }, status=estado)
            (messages.success if ok else messages.error)(request, texto)
            if volver:
                return redirect(volver)
            return redirect('gestion:detalle_orden', pk=pk)

        if orden.estado_conciliacion == 'NO_APLICA':
            return responder(False, "Esta orden no maneja conciliación (se creó sin programación).", 400)
        cantidad = request.POST.get('transporte_cantidad', '').strip()
        if not cantidad:
            return responder(False, "Escribe la cantidad de transporte para conciliar la orden.", 400)

        orden.conciliar_transporte(cantidad)
        return responder(True, f"Orden #{orden.numero_orden} conciliada: Transporte - Cantidad = {cantidad}.")


class ConciliacionesView(AsesorRequiredMixin, View):
    """
    La cola de conciliación de «Transporte - Cantidad»: todas las órdenes
    pendientes, en orden consecutivo y sin páginas, con el dato capturable en
    la misma fila (pedido del usuario, sep-2026: antes tocaba entrar a cada
    expediente). Cada fila se guarda sola por ConciliarOrdenView.

    Mismo acceso que conciliar desde el expediente: gestión.
    """
    acceso = 'ordenes.conciliar'
    template_name = 'gestion/conciliaciones.html'

    def get(self, request):
        from django.db.models import Min
        ordenes = (solo_cartera(OrdenServicio.objects.all(), request.user)
                   .filter(estado_conciliacion='PENDIENTE')
                   .exclude(estado_orden='CANCELADA')
                   .select_related('cliente', 'programacion_origen')
                   .prefetch_related('recorridos__vehiculo')
                   .annotate(servicio=Min('recorridos__fecha_recorrido'))
                   .order_by('numero_orden'))
        filas = []
        for orden in ordenes:
            programacion = getattr(orden, 'programacion_origen', None)
            filas.append({
                'orden': orden,
                'servicio': orden.servicio,
                'placa': ', '.join(sorted({r.vehiculo.placa for r in orden.recorridos.all()
                                           if r.vehiculo_id})),
                'descripcion': (programacion.observaciones_servicio if programacion else '')
                               or orden.descripcion or '',
            })
        hoy = timezone.localdate()
        conciliadas_hoy = solo_cartera(OrdenServicio.objects.all(), request.user).filter(
            estado_conciliacion='CONCILIADA', fecha_conciliacion__date=hoy).count()
        return render(request, self.template_name, {
            'filas': filas,
            'n_pendientes': len(filas),
            'conciliadas_hoy': conciliadas_hoy,
        })


# ============================================================
#  MÓDULO DE BÁSCULAS
#  La cola de tiquetes de pesaje: una fila por orden que se planeó
#  pesar, con el archivo capturable ahí mismo. Pedido de la clienta
#  (sep-2026) para dedicarle una persona a este trabajo.
# ============================================================

class BasculasView(BasculaRequiredMixin, View):
    """
    Todas las órdenes que se planearon pesar, marcando cuáles ya tienen su
    tiquete y cuáles no (así lo pidió la clienta). Las que FALTAN salen
    primero: la primera página es la cola de trabajo. El tiquete se sube en
    la misma fila, sin entrar al expediente.
    """
    acceso = 'basculas.ver'
    acceso_escribir = 'basculas.subir'
    template_name = 'gestion/basculas.html'
    por_pagina = 25

    def get(self, request):
        from django.db.models import Case, IntegerField, Min, Q, Value, When

        estado = request.GET.get('estado') or 'todas'
        q = (request.GET.get('q') or '').strip()
        ordenes = (solo_cartera(OrdenServicio.objects.all(), request.user)
                   .filter(bascula__in=('PESAN', 'PESO_CLIENTE'))
                   .exclude(estado_orden='CANCELADA')
                   .select_related('cliente', 'programacion_origen__sede_cliente',
                                   'programacion_origen__tercero')
                   .prefetch_related('recorridos__vehiculo')
                   .annotate(servicio=Min('recorridos__fecha_recorrido'),
                             # 0 = le falta el tiquete: esas van arriba.
                             tiene=Case(When(Q(bascula_adjunto='') | Q(bascula_adjunto__isnull=True),
                                             then=Value(0)),
                                        default=Value(1), output_field=IntegerField())))
        if estado == 'pendientes':
            ordenes = ordenes.filter(tiene=0)
        elif estado == 'cargadas':
            ordenes = ordenes.filter(tiene=1)
        if q:
            filtro = Q(cliente__nombre__icontains=q) | Q(recorridos__vehiculo__placa__icontains=q)
            if q.lstrip('#').isdigit():
                filtro |= Q(numero_orden=int(q.lstrip('#')))
            ordenes = ordenes.filter(filtro).distinct()
        ordenes = ordenes.order_by('tiene', '-numero_orden')

        pagina = Paginator(ordenes, self.por_pagina).get_page(request.GET.get('page'))
        filas = []
        for orden in pagina.object_list:
            datos = _lugar_y_servicios(orden)
            filas.append({
                'orden': orden,
                'servicio': orden.servicio,
                'placa': ', '.join(sorted({r.vehiculo.placa for r in orden.recorridos.all()
                                           if r.vehiculo_id})),
                'sede': datos['sede'],
                'direccion': datos['direccion'],
                'pesa_el_cliente': orden.bascula == 'PESO_CLIENTE',
                'archivo': orden.bascula_adjunto or None,
                'nombre': (os.path.basename(orden.bascula_adjunto.name)
                           if orden.bascula_adjunto else ''),
            })
        # Los totales son de TODAS, no de la página: son el avance del trabajo.
        todas = (solo_cartera(OrdenServicio.objects.all(), request.user)
                 .filter(bascula__in=('PESAN', 'PESO_CLIENTE'))
                 .exclude(estado_orden='CANCELADA'))
        n_total = todas.count()
        n_faltan = todas.filter(Q(bascula_adjunto='') | Q(bascula_adjunto__isnull=True)).count()
        return render(request, self.template_name, {
            'filas': filas,
            'page_obj': pagina,
            'pagina_rango': rango_de_paginas(pagina, 2),
            'estado': estado,
            'q': q,
            'n_total': n_total,
            'n_faltan': n_faltan,
            'n_cargadas': n_total - n_faltan,
        })


class SubirBasculaView(BasculaRequiredMixin, View):
    """
    Guarda el tiquete de UNA orden desde la cola de básculas. Si ya tenía uno,
    lo reemplaza (la clienta pidió poder corregir); no se puede dejar la orden
    sin tiquete desde aquí.
    """
    acceso = 'basculas.subir'
    def post(self, request, pk):
        orden = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), request.user), pk=pk)
        volver = f"{reverse('gestion:basculas')}?{request.POST.get('filtros', '')}#fila-{orden.pk}"
        if not orden.requiere_bascula:
            messages.error(request, f"La orden #{orden.numero_orden} no se planeó con pesaje.")
            return redirect(volver)
        archivo = request.FILES.get('bascula_adjunto')
        if not archivo:
            messages.error(request, "Elige la foto o el archivo del tiquete de báscula.")
            return redirect(volver)
        tenia = bool(orden.bascula_adjunto)
        orden.bascula_adjunto = archivo
        orden.save(update_fields=['bascula_adjunto'])
        messages.success(request, f"Tiquete de la orden #{orden.numero_orden} "
                                  f"{'reemplazado' if tenia else 'cargado'}.")
        return redirect(volver)


# ============================================================
#  MÓDULO DE PROGRAMACIÓN (paso PREVIO a la Orden de Servicio)
#  Lo gestionan los Asesores (y superusuarios). Al confirmar una
#  programación se genera automáticamente la orden + primer recorrido.
# ============================================================

# Documentos estándar del expediente (también define el orden de presentación).
DOCUMENTOS_ESTANDAR = [
    ('CEDULA', 'Cédula de ciudadanía'),
    ('SEGURIDAD_SOCIAL', 'Seguridad social vigente'),
    ('ARL', 'Afiliación a ARL (personal nuevo)'),
    ('LICENCIA', 'Licencia de conducción'),
    ('CURSO_ALTURAS', 'Certificado curso de alturas'),
    ('CURSO_CONFINADOS', 'Certificado espacios confinados'),
]

# Cómo se nombra cada requisito cuando FALTA. La cobertura se cumple con
# cualquiera de los dos documentos, así que al reclamarla se dicen ambos.
FALTANTE_ETIQUETA = {'SEGURIDAD_SOCIAL': 'Seguridad social o ARL vigente'}


def _documentos_requeridos_por_rol(nombres_grupos):
    """
    Tipos de documento OBLIGATORIOS en el expediente según el/los rol(es).
    La seguridad social se exige a CUALQUIER persona con rol asignado (todos los
    cargos la cargan). Los conductores llevan además cédula y licencia; los
    ayudantes, cédula. Los cursos de alturas y espacios confinados no son
    obligatorios: cada programación decide si los exige (ver Programacion.exige_curso_*).
    """
    requeridos = set()
    if nombres_grupos:
        # Toda persona con un rol debe mantener su seguridad social vigente.
        requeridos.add('SEGURIDAD_SOCIAL')
    # El híbrido «Conductor - Ayudante» lleva lo del conductor: como puede
    # manejar, la licencia se le exige siempre (decisión del usuario, sep-2026).
    if es_de(nombres_grupos, GRUPOS_CONDUCTOR):
        requeridos |= {'CEDULA', 'LICENCIA'}
    if es_de(nombres_grupos, GRUPOS_AYUDANTE):
        requeridos |= {'CEDULA'}
    return requeridos


# Roles cuyas personas NO acceden a la plataforma: se registran solo para su
# expediente y para poder asignarlas a las cuadrillas. No tienen usuario ni
# contraseña utilizables (ver PersonaSinAccesoForm). El «Conductor - Ayudante»
# tampoco entra: cuando va de conductor, el servicio y el enlace de firma del
# cliente le llegan al correo (ver _correo_conductor).
GRUPOS_SIN_ACCESO = {'Ayudantes', CONDUCTOR_AYUDANTE}

# Documentos que llevan fecha de vigencia (se puede fijar/editar con el botón
# "Vigencia" del expediente). La seguridad social ahora se controla por vigencia
# manual (ya no por el mes calendario).
TIPOS_CON_VIGENCIA = {'SEGURIDAD_SOCIAL', 'ARL', 'LICENCIA', 'CURSO_ALTURAS', 'CURSO_CONFINADOS'}


def _grupo_es_sin_acceso(grupo):
    """True si el rol seleccionado no debe tener acceso al sistema."""
    return grupo is not None and grupo.name in GRUPOS_SIN_ACCESO


def _persona_sin_acceso(persona):
    """True si la persona está registrada sin acceso a la plataforma."""
    return bool(set(persona.groups.values_list('name', flat=True)) & GRUPOS_SIN_ACCESO)


def _grupo_de_post(request):
    """Grupo (rol) enviado en el POST del formulario de persona, si es válido."""
    return Group.objects.filter(pk=request.POST.get('grupo')).first()


def _ids_grupos_sin_acceso():
    """IDs de los roles sin acceso, para que el formulario reaccione en vivo."""
    return list(Group.objects.filter(name__in=GRUPOS_SIN_ACCESO).values_list('id', flat=True))


def _documentos_aplicables_por_rol(nombres_grupos):
    """
    Casillas del expediente que se muestran para ese rol (en el orden estándar).
    Los cursos solo aparecen en ayudantes y la licencia solo en conductores;
    la cédula está siempre disponible aunque no sea obligatoria.
    """
    aplicables = _documentos_requeridos_por_rol(nombres_grupos) | {'CEDULA'}
    if es_de(nombres_grupos, GRUPOS_AYUDANTE):
        # Opcionales en el expediente, pero exigibles desde una programación.
        aplicables |= {'CURSO_ALTURAS', 'CURSO_CONFINADOS'}
    return [(tipo, label) for tipo, label in DOCUMENTOS_ESTANDAR if tipo in aplicables]


def _cobertura_vigente(docs):
    """
    El documento que acredita a la persona cubierta HOY: su seguridad social o,
    en su defecto, su afiliación a la ARL (al que acaba de ingresar todavía no
    se le puede cargar la planilla del mes — pedido de la clienta, ago-2026).
    Devuelve el de mayor vigencia entre los que no han vencido, o None.
    La vigencia se fija a mano al cargarlo; no depende del mes calendario.
    `docs` es la lista de sus documentos (ya cargada).
    """
    candidatas = [
        d for d in docs
        if d.tipo in DocumentoPersonal.TIPOS_COBERTURA and d.vigente
    ]
    if not candidatas:
        return None
    return max(candidatas, key=lambda d: d.fecha_vencimiento)


# Nombre anterior, cuando la cobertura era solo la seguridad social.
_ss_vigente = _cobertura_vigente


def _estado_documentos_personal():
    """
    Por cada persona con requisitos documentales, los documentos REQUERIDOS que
    le faltan y el enlace a su ficha. Se pasa a la plantilla de programación
    (JSON) para avisar en vivo cuando se asigna a alguien sin la documentación
    al día.
      - Toda persona con rol: seguridad social vigente.
      - Conductores: además cédula y licencia.
      - Ayudantes:   además cédula (los cursos se exigen desde cada programación).
    """
    tipo_label = dict(DocumentoPersonal.TIPO_CHOICES)
    mes_actual = timezone.localdate().strftime('%Y-%m')
    # Cualquier persona ACTIVA con rol asignado (los retirados no se asignan).
    usuarios = (
        User.objects.filter(groups__isnull=False)
        .exclude(perfil__retirado=True)
        .distinct()
        .prefetch_related('groups', 'documentos_personales')
    )
    data = {}
    for u in usuarios:
        nombres = set(u.groups.values_list('name', flat=True))
        requeridos = _documentos_requeridos_por_rol(nombres)
        docs = list(u.documentos_personales.all())
        subidos = {d.tipo for d in docs}
        faltan = []
        # Seguridad social: al día = existe una con vigencia y sin vencer (la
        # vigencia se pone a mano al cargarla; ya no depende del mes calendario).
        ss_doc = _ss_vigente(docs)
        for tipo, _label in DOCUMENTOS_ESTANDAR:   # orden estable de presentación
            if tipo not in requeridos:
                continue
            if tipo == 'SEGURIDAD_SOCIAL':
                if ss_doc is None:
                    faltan.append(FALTANTE_ETIQUETA['SEGURIDAD_SOCIAL'])
            elif tipo not in subidos:
                faltan.append(tipo_label[tipo])
        # Cursos vigentes (no obligatorios en el expediente, pero exigibles
        # desde la programación): sirven para avisar en vivo al asignar.
        cursos = {
            tipo: any(d.tipo == tipo and not d.vencido for d in docs)
            for tipo, _etiqueta in CURSOS_EXIGIBLES
        }
        data[u.id] = {
            'nombre': u.get_full_name() or u.username,
            'faltan': faltan,
            'cursos': cursos,
            'es_ayudante': es_de(nombres, GRUPOS_AYUDANTE),
            'url': reverse('gestion:ficha_persona', args=[u.id]),
            'ss_al_dia': ss_doc is not None,
            'ss_vence': ss_doc.fecha_vencimiento.strftime('%d/%m/%Y') if ss_doc else '',
            'ss_url': ss_doc.archivo.url if ss_doc else '',
        }
    return data


def _validar_cursos_cuadrilla(form, cuadrilla_form):
    """
    Si la programación exige cursos, comprueba que el ayudante asignado los tenga
    vigentes. Marca el error en el campo 'ayudante' de la cuadrilla.
    Devuelve True si cumple.
    """
    exige_alturas = form.cleaned_data.get('exige_curso_alturas') == 'SI'
    exige_confinados = form.cleaned_data.get('exige_curso_confinados') == 'SI'
    if not (exige_alturas or exige_confinados):
        return True
    todo_ok = True
    for campo in ('ayudante', 'ayudante2'):
        ayudante = cuadrilla_form.cleaned_data.get(campo)
        motivos = cursos_faltantes_ayudante(ayudante, exige_alturas, exige_confinados)
        if not motivos:
            continue
        todo_ok = False
        nombre = ayudante.get_full_name() or ayudante.username
        cuadrilla_form.add_error(
            campo,
            f"{nombre} {' y '.join(motivos)}. Este servicio exige esos cursos: "
            f"carga el soporte en su expediente o asigna otro ayudante."
        )
    return todo_ok


def _tiene_ss_vigente(persona):
    """
    True si la persona está cubierta: seguridad social o afiliación a ARL con
    vigencia sin vencer. Es lo que se exige para poder programarla.
    """
    if persona is None:
        return True
    return persona.documentos_personales.filter(
        tipo__in=DocumentoPersonal.TIPOS_COBERTURA,
        fecha_vencimiento__gte=timezone.localdate(),
    ).exists()


# ============================================================
#  ADJUNTOS DEL CENTRO DE CORREOS (tokens de EnvioCorreo.adjuntos)
#  Un solo resolutor: cada token nombra un documento que vive en el sistema
#  (personal, vehículo, proveedor, SOLMED o cliente) y se resuelve a
#  (archivo, nombre, línea) para armar el correo. Sin contexto: desde el
#  centro se puede adjuntar cualquier documento, exista o no programación.
# ============================================================

# Etiquetas de los documentos de la placa y del cliente (subcampos fijos).
DOCS_VEHICULO = {
    'soat': ('archivo_soat', 'SOAT'),
    'tecno': ('archivo_tecnomecanica', 'Tecnomecánica'),
    'tarjeta': ('archivo_tarjeta', 'Tarjeta de propiedad'),
}
# La casilla de «Gestionar accesos» de cada papel del vehículo (nov-2026).
TIPO_DOC_VEHICULO = {'soat': 'SOAT', 'tecno': 'TECNOMECANICA', 'tarjeta': 'TARJETA'}
DOCS_CLIENTE_FIJOS = {
    'rut': ('doc_rut', 'RUT'),
    'camara': ('doc_camara_comercio', 'Cámara de Comercio'),
    'cedula': ('doc_cedula_rep_legal', 'Cédula del representante legal'),
}


def _lista_correos(texto):
    """Parte un texto de correos separados por coma o punto y coma."""
    return [c.strip() for c in str(texto or '').replace(';', ',').split(',') if c.strip()]


def _reply_to():
    """
    Direcciones a las que se dirige la RESPUESTA de los correos que NO se
    redactan a mano (notificaciones al personal): el valor global del .env.
    Lista vacía = el correo responde a la cuenta del sistema, como antes.
    """
    return list(getattr(settings, 'EMAIL_REPLY_TO', []) or [])


def _resolver_adjunto_correo(token, user=None):
    """
    Resuelve un token a {'archivo', 'nombre', 'linea'} si el documento existe.
    Devuelve None si el token no existe o su archivo fue eliminado: el envío
    avisa en vez de mandar un correo incompleto.
    """
    partes = str(token).split(':')
    tipo = partes[0] if partes else ''

    def _nombre(base, etiqueta):
        ext = os.path.splitext(base)[1] or '.pdf'
        return f"{etiqueta}{ext}".replace('/', '-')

    if tipo == 'personal' and len(partes) == 2 and partes[1].isdigit():
        doc = (DocumentoPersonal.objects.select_related('usuario')
               .filter(pk=partes[1]).first())
        if not doc or not doc.archivo:
            return None
        persona = doc.usuario.get_full_name() or doc.usuario.username
        etiqueta = (doc.descripcion if doc.tipo == 'OTRO' and doc.descripcion
                    else doc.get_tipo_display())
        if doc.tipo == 'SEGURIDAD_SOCIAL' and doc.fecha_vencimiento:
            etiqueta += f" (vigente hasta {doc.fecha_vencimiento.strftime('%d/%m/%Y')})"
        return {'archivo': doc.archivo,
                'nombre': _nombre(doc.archivo.name, f"{etiqueta} - {persona}"),
                'linea': f"- {persona}: {etiqueta}"}

    if tipo == 'vehiculo' and len(partes) == 3 and partes[2] in DOCS_VEHICULO:
        vehiculo = Vehiculo.objects.filter(pk=partes[1]).first() if partes[1].isdigit() else None
        campo, etiqueta = DOCS_VEHICULO[partes[2]]
        archivo = getattr(vehiculo, campo, None) if vehiculo else None
        if not archivo:
            return None
        # Nov-2026: el asesor solo adjunta los papeles que tiene marcados.
        if user is not None and not puede_ver_documento_vehiculo(user, vehiculo.pk, TIPO_DOC_VEHICULO[partes[2]]):
            return None
        return {'archivo': archivo,
                'nombre': _nombre(archivo.name, f"{etiqueta} - {vehiculo.placa}"),
                'linea': f"- Vehículo {vehiculo.placa}: {etiqueta}"}

    if tipo == 'proveedor' and len(partes) == 2 and partes[1].isdigit():
        doc = (DocumentoDispositor.objects.select_related('dispositor')
               .filter(pk=partes[1]).first())
        if not doc or not doc.archivo:
            return None
        # Nov-2026: el asesor solo adjunta los documentos que tiene marcados.
        if (user is not None and doc.dispositor.tipo == 'PROVEEDOR'
                and not puede_ver_documento_proveedor(user, doc.dispositor_id, doc.tipo)):
            return None
        return {'archivo': doc.archivo,
                'nombre': _nombre(doc.archivo.name,
                                  f"{doc.get_tipo_display()} - {doc.dispositor.nombre}"),
                'linea': f"- Proveedor {doc.dispositor.nombre}: {doc.get_tipo_display()}"}

    if tipo == 'solmed' and len(partes) == 2 and partes[1].isdigit():
        from .models import DocumentoInterno
        doc = DocumentoInterno.objects.filter(pk=partes[1]).first()
        if not doc or not doc.archivo:
            return None
        # Nov-2026: el asesor solo adjunta lo que tiene marcado en Documentación.
        if user is not None and not puede_ver_documento_interno(user, doc):
            return None
        if doc.tipo == DocumentoInterno.TIPO_ADICIONAL and doc.descripcion:
            etiqueta = doc.descripcion
        else:
            etiqueta = doc.get_tipo_display() + (f" {doc.entidad}" if doc.entidad else '')
        return {'archivo': doc.archivo,
                'nombre': _nombre(doc.archivo.name, f"{etiqueta} - SOLMED"),
                'linea': f"- SOLMED: {etiqueta}"}

    if tipo == 'cliente_fijo' and len(partes) == 3 and partes[2] in DOCS_CLIENTE_FIJOS:
        cliente = Cliente.objects.filter(pk=partes[1]).first() if partes[1].isdigit() else None
        campo, etiqueta = DOCS_CLIENTE_FIJOS[partes[2]]
        archivo = getattr(cliente, campo, None) if cliente else None
        if not archivo:
            return None
        return {'archivo': archivo,
                'nombre': _nombre(archivo.name, f"{etiqueta} - {cliente.nombre}"),
                'linea': f"- Cliente {cliente.nombre}: {etiqueta}"}

    if tipo == 'cliente_amb' and len(partes) == 2 and partes[1].isdigit():
        doc = (DocumentoAmbientalCliente.objects.select_related('cliente')
               .filter(pk=partes[1]).first())
        if not doc or not doc.archivo:
            return None
        etiqueta = doc.descripcion or os.path.basename(doc.archivo.name)
        return {'archivo': doc.archivo,
                'nombre': _nombre(doc.archivo.name, f"{etiqueta} - {doc.cliente.nombre}"),
                'linea': f"- Cliente {doc.cliente.nombre}: {etiqueta} (ambiental)"}

    if tipo == 'acta' and len(partes) == 2 and partes[1].isdigit():
        # El acta firmada de una orden. No vive en el storage: se genera al
        # MOMENTO DE ENVIAR (clave 'manifiesto'), igual que al descargarla,
        # para que salga con los datos vigentes. Solo actas FIRMADAS: es lo
        # que se le manda al cliente como constancia del servicio.
        acta = (Manifiesto.objects
                .select_related('recorrido__orden__cliente')
                .filter(pk=partes[1], estado_firma='FIRMADO').first())
        if not acta:
            return None
        orden = acta.recorrido.orden
        fecha = acta.recorrido.fecha_recorrido
        return {'manifiesto': acta,
                'nombre': f"Acta de servicio {orden.numero_orden} - "
                          f"{orden.cliente.nombre}.pdf".replace('/', '-'),
                'linea': (f"- Acta de servicio firmada de la orden "
                          f"#{orden.numero_orden} ({fecha:%d/%m/%Y})")}

    if tipo == 'certificado' and len(partes) == 2 and partes[1].isdigit():
        # Certificado de disposición final (oct-2026): se manda desde su gestor
        # documental y queda aquí, en el historial, para poder reenviarlo.
        from .models import CertificadoDisposicion
        cert = (CertificadoDisposicion.objects.select_related('cliente')
                .filter(pk=partes[1]).first())
        if not cert or not cert.archivo:
            return None
        return {'archivo': cert.archivo,
                'nombre': _nombre(cert.archivo.name, f"{os.path.splitext(cert.titulo)[0]} - {cert.cliente.nombre}"),
                'linea': (f"- Certificado de disposición final: {cert.titulo} "
                          f"({cert.fecha:%d/%m/%Y})")}

    if tipo == 'cliente_correo' and len(partes) == 2 and partes[1].isdigit():
        doc = (DocumentoCorreoCliente.objects.select_related('cliente')
               .filter(pk=partes[1]).first())
        if not doc or not doc.archivo:
            return None
        etiqueta = doc.descripcion or os.path.basename(doc.archivo.name)
        return {'archivo': doc.archivo,
                'nombre': _nombre(doc.archivo.name, f"{etiqueta} - {doc.cliente.nombre}"),
                'linea': f"- Cliente {doc.cliente.nombre}: {etiqueta}"}

    return None


def _validar_ss_cuadrilla(form, cuadrilla_form):
    """
    La seguridad social vigente del personal asignado (conductor y ayudante) debe
    estar cargada: es lo que se enviará al cliente. Marca el error en su campo.
    Devuelve True si ambos la tienen vigente.
    """
    todo_ok = True
    for campo in ('conductor', 'ayudante', 'ayudante2'):
        persona = cuadrilla_form.cleaned_data.get(campo)
        if persona is None or _tiene_ss_vigente(persona):
            continue
        todo_ok = False
        nombre = persona.get_full_name() or persona.username
        cuadrilla_form.add_error(
            campo,
            f"{nombre} no tiene seguridad social ni afiliación a ARL vigente. "
            f"Se enviará al cliente, así que debe estar al día: cárgala con su "
            f"vigencia en el expediente (al personal nuevo le basta la ARL)."
        )
    return todo_ok


def _direcciones_clientes(usuario=None):
    """
    Mapa {id_cliente: dirección registrada} para autocompletar la dirección de
    la programación al elegir el cliente en el formulario. Solo la cartera.
    """
    return {
        str(pk): direccion or ''
        for pk, direccion in clientes_de(usuario).values_list('pk', 'direccion')
    }


def _sedes_por_cliente(usuario=None):
    """
    Mapa {id_cliente: [{id, nombre, direccion}, ...]} de las sedes activas, para
    poblar en vivo el desplegable de sede al elegir el cliente en la programación.
    """
    data = {}
    sedes = solo_cartera(Sede.objects.filter(activa=True), usuario).values(
        'id', 'cliente_id', 'nombre', 'direccion'
    ).order_by('nombre')
    for s in sedes:
        data.setdefault(str(s['cliente_id']), []).append({
            'id': s['id'], 'nombre': s['nombre'], 'direccion': s['direccion'] or '',
        })
    return data


def _puntos_por_cliente(usuario=None):
    """
    Mapa {id_cliente: [{id, nombre}, ...]} de los puntos de registro
    fotográfico activos de cada cliente, para la programación (oct-2026).
    """
    from .models import PuntoRegistro
    data = {}
    for p in solo_cartera(PuntoRegistro.objects.filter(activo=True), usuario).values('id', 'cliente_id', 'nombre').order_by('nombre'):
        data.setdefault(str(p['cliente_id']), []).append({'id': p['id'], 'nombre': p['nombre']})
    return data


class CrearPuntoRegistroView(AsesorRequiredMixin, View):
    """
    Crea un punto de registro fotográfico del cliente desde la programación
    (oct-2026). Queda guardado en el cliente para sus próximas programaciones.
    Si ya existe uno con ese nombre (aunque esté oculto), se reutiliza.
    """
    acceso = 'programacion.editar'
    def post(self, request):
        from .models import PuntoRegistro
        nombre = ' '.join((request.POST.get('nombre') or '').split())[:150]
        cliente = clientes_de(request.user).filter(pk=request.POST.get('cliente') or 0).first()
        if cliente is None:
            return JsonResponse({'ok': False, 'error': 'Elige primero el cliente.'}, status=400)
        if not nombre:
            return JsonResponse({'ok': False, 'error': 'Escribe el nombre del punto.'}, status=400)
        punto = PuntoRegistro.objects.filter(cliente=cliente, nombre__iexact=nombre).first()
        if punto is None:
            punto = PuntoRegistro.objects.create(cliente=cliente, nombre=nombre)
        elif not punto.activo:
            punto.activo = True
            punto.save(update_fields=['activo'])
        return JsonResponse({'ok': True, 'id': punto.pk, 'nombre': punto.nombre})


class QuitarPuntoRegistroView(AsesorRequiredMixin, View):
    """
    Quita un punto de la lista del cliente: lo OCULTA (no se borra), así las
    órdenes que ya lo usaron conservan sus fotos agrupadas por él.
    """
    acceso = 'programacion.editar'
    def post(self, request, pk):
        from .models import PuntoRegistro
        punto = get_object_or_404(solo_cartera(PuntoRegistro.objects.all(), request.user), pk=pk)
        punto.activo = False
        punto.save(update_fields=['activo'])
        return JsonResponse({'ok': True, 'id': punto.pk})


def _terceros_por_cliente(usuario=None):
    """
    Mapa {id_cliente: [{id, nombre, direccion, contacto, telefono}, ...]} de los
    terceros activos, para poblar en vivo el desplegable de tercero al elegir el
    cliente en la programación (y arrastrar su dirección y contacto).
    """
    data = {}
    terceros = solo_cartera(Tercero.objects.filter(activo=True), usuario).values(
        'id', 'cliente_id', 'nombre', 'direccion', 'persona_contacto', 'telefono'
    ).order_by('nombre')
    for t in terceros:
        data.setdefault(str(t['cliente_id']), []).append({
            'id': t['id'], 'nombre': t['nombre'], 'direccion': t['direccion'] or '',
            'contacto': t['persona_contacto'] or '', 'telefono': t['telefono'] or '',
        })
    return data


def _catalogo_docs_solmed(user=None):
    """[{token, label}] de la documentación interna de SOLMED (la que `user` puede abrir)."""
    from .models import DocumentoInterno
    def etiqueta(d):
        # La documentación adicional se nombra por su nombre libre.
        if d.tipo == DocumentoInterno.TIPO_ADICIONAL and d.descripcion:
            base = d.descripcion
        else:
            base = d.get_tipo_display() + (f" — {d.entidad}" if d.entidad else '')
        return base + (f" ({d.fecha.strftime('%d/%m/%Y')})" if d.fecha else '')
    return [{'token': f'solmed:{d.pk}', 'label': etiqueta(d)}
            for d in DocumentoInterno.objects.all()
            if user is None or puede_ver_documento_interno(user, d)]


def _docs_de_persona(usuario, docs=None):
    """[{token, label}] del expediente de una persona, con su SS vigente primero."""
    tipo_label = dict(DocumentoPersonal.TIPO_CHOICES)
    if docs is None:
        docs = list(usuario.documentos_personales.all())
    out = []
    ss = _cobertura_vigente(docs)
    if ss is not None:
        out.append({
            'token': f'personal:{ss.pk}',
            'label': f"{tipo_label[ss.tipo]} (vigente hasta "
                     f"{ss.fecha_vencimiento.strftime('%d/%m/%Y')})",
        })
    for d in docs:
        if ss is not None and d.pk == ss.pk:
            continue
        etiqueta = (d.descripcion if d.tipo == 'OTRO' and d.descripcion
                    else tipo_label[d.tipo])
        out.append({'token': f'personal:{d.pk}',
                    'label': etiqueta + (' (vencido)' if d.vencido else '')})
    return out


def _docs_de_vehiculo(v, user=None):
    """[{token, label}] de los documentos presentes de una placa (los que `user` puede abrir)."""
    out = []
    for sub, (campo, etiqueta) in DOCS_VEHICULO.items():
        if not getattr(v, campo):
            continue
        if user is not None and not puede_ver_documento_vehiculo(user, v.pk, TIPO_DOC_VEHICULO[sub]):
            continue
        vence = (v.fecha_vencimiento_soat if sub == 'soat'
                 else v.fecha_vencimiento_tecnomecanica if sub == 'tecno' else None)
        out.append({
            'token': f'vehiculo:{v.pk}:{sub}',
            'label': etiqueta + (f" (vence {vence.strftime('%d/%m/%Y')})" if vence else ''),
        })
    return out


def _docs_de_cliente(c):
    """[{token, label}] de un cliente: fijos + de cada correo + ambientales."""
    out = [{'token': f'cliente_fijo:{c.pk}:{sub}', 'label': etiqueta}
           for sub, (campo, etiqueta) in DOCS_CLIENTE_FIJOS.items()
           if getattr(c, campo)]
    for doc in c.documentos_correo.all():
        out.append({'token': f'cliente_correo:{doc.pk}',
                    'label': doc.descripcion or os.path.basename(doc.archivo.name)})
    for doc in c.documentos_ambientales.all():
        out.append({'token': f'cliente_amb:{doc.pk}',
                    'label': (doc.descripcion or os.path.basename(doc.archivo.name))
                             + ' (ambiental)'})
    return out


# ============================================================
#  CENTRO DE CORREOS
#  Envío de documentación por correo SIN depender de la programación: hay
#  clientes que piden la información varios días antes del servicio. El asesor
#  arma el correo (destinatarios, asunto, mensaje y cualquier documento del
#  sistema) y todo queda registrado en un historial consultable.
# ============================================================

# Peso máximo práctico de los adjuntos de UN correo. Los servidores de correo
# suelen aceptar mensajes de hasta ~25 MB, y los adjuntos viajan en base64
# (~33% más pesados): 18 MB de archivos reales ≈ 24 MB de mensaje. Pasarse casi
# garantiza el rechazo (también en el buzón del destinatario, p. ej. Gmail).
PESO_MAX_ADJUNTOS = 18 * 1024 * 1024
# Desde aquí el medidor del redactor pasa a ámbar: "se está llenando".
PESO_AVISO_ADJUNTOS = 15 * 1024 * 1024


# Peso típico de un acta generada (logo + firma en base64). Se usa para el
# medidor del redactor: generar el PDF real en cada medición sería carísimo;
# el tope duro se valida al enviar, ya con los bytes verdaderos.
PESO_ESTIMADO_ACTA = 400 * 1024


def _peso_adjunto(resuelto):
    """Bytes del archivo de un token resuelto (0 si el storage no lo informa)."""
    if 'manifiesto' in resuelto:
        return PESO_ESTIMADO_ACTA
    try:
        return resuelto['archivo'].size
    except Exception:
        return 0


# Texto con el que se abre el mensaje si el asesor no escribe nada.
MENSAJE_ENVIO_POR_DEFECTO = (
    "Buen día,\n\n"
    "Adjuntamos la documentación solicitada para la prestación del servicio."
)


def _armar_correo_envio(destinatarios, asunto, mensaje, resueltos, cliente,
                        responder_a=None):
    """
    Construye el correo (texto plano + versión HTML de marca) con los adjuntos
    ya resueltos. Devuelve el EmailMultiAlternatives listo para .send().
    """
    from django.core.mail import EmailMultiAlternatives
    from django.template.loader import render_to_string

    lineas = [r['linea'] for r in resueltos]
    cuerpo = (mensaje or MENSAJE_ENVIO_POR_DEFECTO)
    if lineas:
        cuerpo += "\n\nDocumentos adjuntos:\n" + "\n".join(lineas)
    cuerpo += "\n\nCordialmente,\nSOLMED SAS"

    html = render_to_string('gestion/correo_envio.html', {
        'mensaje': mensaje or MENSAJE_ENVIO_POR_DEFECTO,
        'adjuntos': [l[2:] if l.startswith('- ') else l for l in lineas],
        'cliente': cliente,
    })
    correo = EmailMultiAlternatives(
        subject=asunto, body=cuerpo,
        from_email=settings.DEFAULT_FROM_EMAIL, to=destinatarios,
        reply_to=_lista_correos(responder_a),
    )
    correo.attach_alternative(html, 'text/html')
    for r in resueltos:
        if 'manifiesto' in r:
            # El acta no vive en el storage: se genera aquí, recién horneada.
            contenido = _pdf_manifiesto(r['manifiesto'])
        else:
            with r['archivo'].open('rb') as fh:
                contenido = fh.read()
        tipo = mimetypes.guess_type(r['nombre'])[0] or 'application/octet-stream'
        correo.attach(r['nombre'], contenido, tipo)
    return correo


class BuscarDocsCorreoView(AsesorRequiredMixin, View):
    """
    Buscador del redactor del Centro de correos. El catálogo documental NO se
    manda entero al navegador (con cientos de personas sería impagable): se
    consulta aquí y solo viajan las entidades pedidas, cada una con sus
    documentos listos para marcar.

      ?q=<texto>        busca en todas las fuentes (mínimo 2 letras, 6 por fuente)
      ?fuente=<clave>   explora UNA categoría: sin q lista todas sus entidades,
                        con q filtra dentro de ella; pagina con ?desde=<n>
      ?cliente=<id>     trae SOLO ese cliente (para fijarlo al elegirlo arriba)

    Devuelve {'grupos': [{fuente, icono, items: [{clave, nombre, detalle,
    docs: [{token, label}]}]}], 'mas': {fuente: cuántos quedaron por fuera},
    'siguiente': desde para la página que sigue (solo al explorar una fuente)}.
    """
    acceso = 'correos.enviar'
    LIMITE = 6            # búsqueda global: resultados por fuente
    LIMITE_EXPLORAR = 20  # exploración de una categoría: tamaño de página

    # --- Una consulta por fuente: (queryset filtrado, armador de item) ---

    def _personal(self, q):
        qs = (User.objects.filter(groups__isnull=False, is_superuser=False)
              .exclude(perfil__retirado=True).distinct()
              .prefetch_related('groups', 'documentos_personales')
              .order_by('first_name', 'last_name'))
        if q:
            qs = qs.filter(Q(first_name__icontains=q) | Q(last_name__icontains=q)
                           | Q(username__icontains=q)
                           | Q(perfil__numero_documento__icontains=q))
        return qs, lambda u: {
            'clave': f'personal-{u.pk}',
            'nombre': u.get_full_name() or u.username,
            'detalle': ', '.join(u.groups.values_list('name', flat=True)),
            'docs': _docs_de_persona(u),
        }

    def _vehiculos(self, q):
        user = self.request.user
        qs = vehiculos_visibles(user, Vehiculo.objects.order_by('placa'))
        if q:
            qs = qs.filter(Q(placa__icontains=q) | Q(marca__icontains=q)
                           | Q(modelo__icontains=q))
        return qs, lambda v: {
            'clave': f'vehiculo-{v.pk}', 'nombre': v.placa,
            'detalle': f"{v.marca} {v.modelo}".strip(),
            'docs': _docs_de_vehiculo(v, user),
        }

    def _proveedores(self, q):
        from .models import Dispositor
        user = self.request.user
        qs = Dispositor.objects.prefetch_related('documentos').order_by('nombre')
        # Nov-2026: de los de disposición final, solo los marcados (los internos, todos).
        visibles = proveedores_visibles(user, Dispositor.objects.filter(tipo='PROVEEDOR'))
        qs = qs.filter(Q(tipo='INTERNO') | Q(pk__in=visibles.values('pk')))
        if q:
            qs = qs.filter(nombre__icontains=q)
        return qs, lambda d: {
            'clave': f'proveedor-{d.pk}', 'nombre': d.nombre,
            'detalle': d.get_tipo_display(),
            'docs': [{'token': f'proveedor:{doc.pk}',
                      'label': doc.get_tipo_display()
                               + (f" — {doc.descripcion}" if doc.descripcion else '')}
                     for doc in d.documentos.all()
                     if d.tipo != 'PROVEEDOR' or puede_ver_documento_proveedor(user, d.pk, doc.tipo)],
        }

    def _clientes(self, q):
        qs = (clientes_de(self.request.user)
              .prefetch_related('documentos_correo', 'documentos_ambientales')
              .order_by('nombre'))
        if q:
            qs = qs.filter(Q(nombre__icontains=q) | Q(sigla__icontains=q)
                           | Q(identificacion__icontains=q))
        return qs, lambda c: {
            'clave': f'cliente-{c.pk}', 'nombre': c.nombre,
            'detalle': c.identificacion, 'docs': _docs_de_cliente(c),
        }

    # clave de la fuente -> (título, ícono, consulta). El orden es el de pintado.
    @property
    def fuentes(self):
        return {
            'personal':    ('Personal', 'person-badge', self._personal),
            'vehiculos':   ('Vehículos', 'truck', self._vehiculos),
            'proveedores': ('Proveedores', 'recycle', self._proveedores),
            'clientes':    ('Clientes', 'buildings', self._clientes),
        }

    def get(self, request):
        q = request.GET.get('q', '').strip()
        fuente = request.GET.get('fuente', '').strip()
        cliente_id = request.GET.get('cliente', '').strip()
        try:
            desde = max(0, int(request.GET.get('desde', 0)))
        except ValueError:
            desde = 0
        grupos, mas = [], {}

        # --- Un cliente puntual (al elegirlo en "Datos del correo") ---
        if cliente_id.isdigit():
            c = (clientes_de(request.user).filter(pk=cliente_id)
                 .prefetch_related('documentos_correo', 'documentos_ambientales').first())
            if c is not None:
                _titulo, _icono, consulta = self.fuentes['clientes']
                grupos.append({'fuente': _titulo, 'icono': _icono,
                               'items': [consulta('')[1](c)]})
            return JsonResponse({'grupos': grupos, 'mas': mas})

        # --- SOLMED: una sola "entidad" con la documentación de la empresa ---
        if fuente == 'solmed':
            docs = _catalogo_docs_solmed(request.user)
            if q:
                docs = [d for d in docs if q.lower() in d['label'].lower()]
            grupos.append({'fuente': 'SOLMED', 'icono': 'building', 'items': [{
                'clave': 'solmed', 'nombre': 'SOLMED SAS',
                'detalle': 'Documentación de la empresa', 'docs': docs,
            }]})
            return JsonResponse({'grupos': grupos, 'mas': mas})

        # --- Explorar UNA categoría: lista completa paginada (con o sin q) ---
        if fuente in self.fuentes:
            titulo, icono, consulta = self.fuentes[fuente]
            qs, item = consulta(q)
            total = qs.count()
            pagina = [item(e) for e in qs[desde:desde + self.LIMITE_EXPLORAR]]
            grupos.append({'fuente': titulo, 'icono': icono, 'items': pagina})
            faltan = total - desde - len(pagina)
            if faltan > 0:
                mas[titulo] = faltan
            return JsonResponse({'grupos': grupos, 'mas': mas,
                                 'siguiente': desde + len(pagina)})

        # --- Búsqueda global: todas las fuentes, poquitos por fuente ---
        if len(q) < 2:
            return JsonResponse({'grupos': grupos, 'mas': mas})
        for titulo, icono, consulta in self.fuentes.values():
            qs, item = consulta(q)
            total = qs.count()
            items = [item(e) for e in qs[:self.LIMITE]]
            if items:
                grupos.append({'fuente': titulo, 'icono': icono, 'items': items})
            if total > self.LIMITE:
                mas[titulo] = total - self.LIMITE
        return JsonResponse({'grupos': grupos, 'mas': mas})


class ActasFirmadasCorreoView(AsesorRequiredMixin, View):
    """
    Las actas de servicio FIRMADAS de un cliente, para adjuntarlas en el
    Centro de correos: al elegir el cliente en el redactor aparece este
    apartado, filtrable por rango de fechas (la fecha del servicio).

      ?cliente=<id>            obligatorio
      ?desde=aaaa-mm-dd        opcional
      ?hasta=aaaa-mm-dd        opcional

    Devuelve {'items': [{token, label, detalle}], 'mas': cuántas quedaron
    por fuera} — las más recientes primero, tope de 60.
    """
    acceso = 'correos.enviar'
    LIMITE = 60

    def get(self, request):
        cliente_id = request.GET.get('cliente', '').strip()
        if not cliente_id.isdigit():
            return JsonResponse({'items': [], 'mas': 0})

        def fecha(nombre):
            try:
                return datetime.date.fromisoformat(request.GET.get(nombre, ''))
            except ValueError:
                return None

        qs = (solo_cartera(Manifiesto.objects.all(), request.user, 'recorrido__orden__cliente')
              .filter(estado_firma='FIRMADO',
                      recorrido__orden__cliente_id=cliente_id)
              .select_related('recorrido__orden', 'recorrido__vehiculo')
              .order_by('-recorrido__fecha_recorrido', '-pk'))
        desde, hasta = fecha('desde'), fecha('hasta')
        if desde:
            qs = qs.filter(recorrido__fecha_recorrido__gte=desde)
        if hasta:
            qs = qs.filter(recorrido__fecha_recorrido__lte=hasta)

        total = qs.count()
        items = []
        for acta in qs[:self.LIMITE]:
            recorrido = acta.recorrido
            items.append({
                'token': f'acta:{acta.pk}',
                'label': f"Acta de servicio #{recorrido.orden.numero_orden}",
                'detalle': ' · '.join(filter(None, [
                    f"{recorrido.fecha_recorrido:%d/%m/%Y}",
                    recorrido.vehiculo.placa if recorrido.vehiculo_id else '',
                ])),
            })
        return JsonResponse({'items': items, 'mas': max(total - self.LIMITE, 0)})


class CertificadosCorreoView(AsesorRequiredMixin, View):
    """
    Los certificados de disposición final de un cliente, para adjuntarlos en
    el Centro de correos (nov-2026): el mismo apartado de las actas firmadas,
    filtrable por la fecha del certificado. Salen de su gestor documental,
    así que la asesora los ve solo con su casilla «Certificados de
    disposición» y de los clientes de su cartera.

      ?cliente=<id>  obligatorio      ?desde / ?hasta=aaaa-mm-dd  opcionales

    Devuelve {'permitido', 'items': [{token, label, detalle}], 'mas'} — los
    más recientes primero, tope de 60. Sin la casilla, permitido=False y el
    apartado no aparece.
    """
    acceso = 'correos.enviar'
    LIMITE = 60

    def get(self, request):
        from .models import CertificadoDisposicion
        if not tiene_acceso(request.user, 'certificados.ver'):
            return JsonResponse({'permitido': False, 'items': [], 'mas': 0})
        cliente_id = request.GET.get('cliente', '').strip()
        if not cliente_id.isdigit():
            return JsonResponse({'permitido': True, 'items': [], 'mas': 0})

        def fecha(nombre):
            try:
                return datetime.date.fromisoformat(request.GET.get(nombre, ''))
            except ValueError:
                return None

        qs = (solo_cartera(CertificadoDisposicion.objects.all(), request.user)
              .filter(cliente_id=cliente_id).order_by('-fecha', '-pk'))
        desde, hasta = fecha('desde'), fecha('hasta')
        if desde:
            qs = qs.filter(fecha__gte=desde)
        if hasta:
            qs = qs.filter(fecha__lte=hasta)
        total = qs.count()
        items = [{'token': f'certificado:{c.pk}', 'label': c.titulo,
                  'detalle': f"{c.fecha:%d/%m/%Y}"}
                 for c in qs[:self.LIMITE] if c.archivo]
        return JsonResponse({'permitido': True, 'items': items,
                             'mas': max(total - self.LIMITE, 0)})


def _sin_facturacion(envios, user):
    """
    La FACTURACIÓN es solo de administradores, entera (decisión de Santiago,
    oct-2026): el correo con el que se envió una factura o una preliquidación
    (adjunto «factura:<pk>») no se le muestra a nadie más, ni en el Centro de
    correos ni en la ficha del cliente. A un asesor, solo con la casilla
    «facturacion.ver» (nov-2026).
    """
    if tiene_acceso(user, 'facturacion.ver'):
        return envios
    return envios.exclude(adjuntos__icontains='"factura:')


def _envios_correo_de(user):
    """
    Los envíos del Centro de correos al alcance de la persona. Cartera
    (oct-2026): la asesora ve los de sus clientes y los suyos sin cliente.
    Los de facturación, solo administradores (_sin_facturacion).
    """
    qs = _sin_facturacion(EnvioCorreo.objects.all(), user)
    if not tiene_cartera(user):
        return qs
    return qs.filter(Q(cliente__in=clientes_de(user)) | Q(cliente__isnull=True, enviado_por=user))


class ListaEnviosCorreoView(AsesorRequiredMixin, PaginadoMixin, ListView):
    """Historial del Centro de correos, con buscador, filtro y estadísticas."""
    acceso = 'correos.ver'
    model = EnvioCorreo
    template_name = 'gestion/centro_correos.html'
    context_object_name = 'envios'

    def get_queryset(self):
        qs = _envios_correo_de(self.request.user).select_related('cliente', 'enviado_por')
        q = self.request.GET.get('q', '').strip()
        estado = self.request.GET.get('estado', '')
        if q:
            qs = qs.filter(
                Q(destinatarios__icontains=q) | Q(asunto__icontains=q)
                | Q(cliente__nombre__icontains=q)
            )
        if estado in ('ENVIADO', 'FALLIDO'):
            qs = qs.filter(estado=estado)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        inicio_mes = timezone.localdate().replace(day=1)
        todos = _envios_correo_de(self.request.user)
        context['kpi'] = {
            'total': todos.count(),
            'mes': todos.filter(fecha__date__gte=inicio_mes).count(),
            'fallidos': todos.filter(estado='FALLIDO').count(),
            'ultimo': todos.first(),   # ordering = ['-fecha']
        }
        context['q'] = self.request.GET.get('q', '').strip()
        context['estado_sel'] = self.request.GET.get('estado', '')
        return context


class CrearEnvioCorreoView(AsesorRequiredMixin, View):
    """
    Redacción y envío de un correo de documentación. GET pinta el formulario
    (con ?copiar=<id> se precarga desde un envío anterior, para reenviar o
    usarlo de plantilla); POST valida, envía y registra el resultado.
    """
    acceso = 'correos.enviar'
    template_name = 'gestion/form_envio_correo.html'

    def _render(self, request, datos, seleccionados, errores=None):
        clientes = list(clientes_de(request.user).order_by('nombre'))
        # La canasta de adjuntos se arma en el servidor con etiqueta legible;
        # los tokens que ya no resuelven simplemente no vuelven a la canasta.
        seleccion = []
        for t in seleccionados:
            r = _resolver_adjunto_correo(t, request.user)
            if r is not None:
                linea = r['linea']
                seleccion.append({'token': t,
                                  'label': linea[2:] if linea.startswith('- ') else linea,
                                  'peso': _peso_adjunto(r)})
        # Una caja por destinatario (siempre al menos una vacía para escribir).
        destinatarios_lista = [d.strip() for d in datos['destinatarios'].split(',')
                               if d.strip()] or ['']
        return render(request, self.template_name, {
            # El catálogo documental NO viaja con la página: el buscador
            # (BuscarDocsCorreoView) lo consulta al escribir o al explorar
            # una categoría, incluida la documentación de SOLMED.
            'destinatarios_lista': destinatarios_lista,
            'reply_to_defecto': ', '.join(getattr(settings, 'EMAIL_REPLY_TO', []) or []),
            'clientes': clientes,
            'correos_clientes': {str(c.pk): c.email for c in clientes if c.email},
            'datos': datos,
            'seleccion': seleccion,
            'errores': errores or [],
        })

    def get(self, request):
        por_defecto = ', '.join(getattr(settings, 'EMAIL_REPLY_TO', []) or [])
        datos = {
            'cliente': '',
            'destinatarios': '',
            'asunto': 'SOLMED - Documentación del servicio',
            'mensaje': MENSAJE_ENVIO_POR_DEFECTO,
            'responder_a': por_defecto,
        }
        seleccionados = []
        base = _envios_correo_de(request.user).filter(pk=request.GET.get('copiar') or 0).first()
        if base is not None:
            datos = {
                'cliente': str(base.cliente_id or ''),
                'destinatarios': base.destinatarios,
                'asunto': base.asunto,
                'mensaje': base.mensaje or MENSAJE_ENVIO_POR_DEFECTO,
                'responder_a': base.responder_a or por_defecto,
            }
            seleccionados = base.adjuntos or []
        return self._render(request, datos, seleccionados)

    def post(self, request):
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email

        datos = {
            'cliente': request.POST.get('cliente', '').strip(),
            # Una caja por correo (name="destinatarios" repetido); las vacías
            # se ignoran. Se une con coma: todo lo demás sigue igual.
            'destinatarios': ', '.join(
                v.strip() for v in request.POST.getlist('destinatarios') if v.strip()),
            'asunto': request.POST.get('asunto', '').strip(),
            'mensaje': request.POST.get('mensaje', '').strip(),
            'responder_a': request.POST.get('responder_a', '').strip(),
        }
        tokens = request.POST.getlist('adjuntos')
        cliente = (clientes_de(request.user).filter(pk=datos['cliente']).first()
                   if datos['cliente'].isdigit() else None)

        # --- Validación ---
        errores = []
        correos = [c.strip() for c in datos['destinatarios'].replace(';', ',').split(',')
                   if c.strip()]
        if not correos:
            errores.append("Escribe al menos un correo destinatario.")
        for c in correos:
            try:
                validate_email(c)
            except ValidationError:
                errores.append(f"«{c}» no es un correo válido.")
        if len(', '.join(correos)) > 500:
            errores.append("Son demasiados destinatarios para un solo envío.")
        if not datos['asunto']:
            errores.append("Escribe el asunto del correo.")
        for c in _lista_correos(datos['responder_a']):
            try:
                validate_email(c)
            except ValidationError:
                errores.append(f"«{c}» no es un correo válido para las respuestas.")
        resueltos = []
        for t in tokens:
            r = _resolver_adjunto_correo(t, request.user)
            if r is None:
                errores.append("Uno de los documentos marcados ya no existe en el "
                               "sistema. Revisa la selección y vuelve a intentarlo.")
                break
            resueltos.append(r)
        # Con demasiado peso el servidor (o el buzón del cliente) lo va a
        # rechazar: mejor frenar aquí con una explicación que registrar un fallo.
        if not errores:
            peso_total = sum(_peso_adjunto(r) for r in resueltos)
            if peso_total > PESO_MAX_ADJUNTOS:
                errores.append(
                    f"Los documentos marcados pesan ≈ {peso_total / (1024 * 1024):.1f} MB "
                    f"y el correo casi seguro será rechazado (límite práctico: "
                    f"{PESO_MAX_ADJUNTOS // (1024 * 1024)} MB). Divide el envío en dos correos."
                )
        if errores:
            return self._render(request, datos, tokens, errores)

        # --- Envío y registro (el fallo del servidor también queda en el historial) ---
        registro = EnvioCorreo(
            cliente=cliente,
            destinatarios=', '.join(correos),
            asunto=datos['asunto'],
            mensaje=datos['mensaje'],
            adjuntos=tokens,
            adjuntos_detalle=[r['linea'][2:] if r['linea'].startswith('- ') else r['linea']
                              for r in resueltos],
            responder_a=datos['responder_a'],
            enviado_por=request.user,
        )
        try:
            _armar_correo_envio(correos, datos['asunto'], datos['mensaje'],
                                resueltos, cliente,
                                datos['responder_a']).send(fail_silently=False)
        except Exception as e:
            registro.estado = 'FALLIDO'
            registro.error = str(e)
            registro.save()
            messages.error(
                request,
                f"El servidor de correo rechazó el envío ({e}). Quedó registrado "
                "como fallido: corrígelo y reenvíalo desde el detalle."
            )
            return redirect('gestion:detalle_envio_correo', pk=registro.pk)

        registro.save()
        n = len(resueltos)
        messages.success(
            request,
            f"Correo enviado a {registro.destinatarios} con {n} "
            f"documento{'s' if n != 1 else ''} adjunto{'s' if n != 1 else ''}."
        )
        return redirect('gestion:detalle_envio_correo', pk=registro.pk)


class PesoAdjuntosCorreoView(AsesorRequiredMixin, View):
    """
    Peso en bytes de cada token pedido (?t=<token>&t=<token>…), para el medidor
    del redactor. Se consulta solo lo que está en la canasta (el JS lo cachea
    por token): así el buscador no paga el costo de preguntar tamaños al
    storage, que en producción (S3) es una petición por archivo.
    """
    acceso = 'correos.enviar'
    def get(self, request):
        pesos = {}
        for t in request.GET.getlist('t')[:80]:
            r = _resolver_adjunto_correo(t, request.user)
            if r is not None:
                pesos[t] = _peso_adjunto(r)
        return JsonResponse({'pesos': pesos,
                             'aviso': PESO_AVISO_ADJUNTOS, 'maximo': PESO_MAX_ADJUNTOS})


class DetalleEnvioCorreoView(AsesorRequiredMixin, DetailView):
    """Copia fiel de un envío del historial (lo que se mandó y a quién)."""
    acceso = 'correos.ver'
    model = EnvioCorreo
    template_name = 'gestion/detalle_envio_correo.html'
    context_object_name = 'envio'

    def get_queryset(self):
        return _envios_correo_de(self.request.user)


def _disposicion_meta():
    """IDs de los destinos internos especiales, para la lógica del formulario."""
    from .models import Dispositor
    nombres = {d.nombre: d.pk for d in Dispositor.objects.filter(tipo='INTERNO')}
    return {
        'dejar_cargado': nombres.get(Dispositor.DEJAR_CARRO_CARGADO),
        'trasiego_placa': nombres.get(Dispositor.TRASIEGO_PLACA),
        'sin_disposicion': nombres.get(Dispositor.SIN_DISPOSICION),
    }


def _avisar_carga_pendiente(request, programacion, orden):
    """
    Tras generar la orden: si el servicio quedó SIN disposición final, avisa
    que la orden queda sin disponer hasta que alguien registre el viaje.
    """
    if programacion.requiere_disposicion_final != 'NO':
        return
    if programacion.sin_contenido_que_disponer:
        messages.info(request, f"La orden #{orden.numero_orden} no deja contenido que disponer "
                               "(«NO HAY DISPOSICIÓN»): no queda pendiente en Disposiciones.")
        return
    destino = programacion.dispositor_final.nombre if programacion.dispositor_final_id else ''
    messages.warning(
        request,
        f"La orden #{orden.numero_orden} queda SIN DISPONER"
        + (f" (destino previsto: {destino.title()})" if destino else "")
        + ". Cuando se haga la disposición, regístrala desde el plan de trabajo "
        "o el panel de disposiciones."
    )


# Cargos que cuentan en el gráfico de tiempo laborado del tablero (oct-2026).
CARGOS_ESTADISTICA = {
    'conductores': ('Conductores',),
    'ayudantes': ('Ayudantes', 'Conductor - Ayudante'),
}


class ListaProgramacionesView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'programacion.ver'
    model = Programacion
    template_name = 'gestion/lista_programaciones.html'
    context_object_name = 'programaciones'

    def get_queryset(self):
        qs = solo_cartera(Programacion.objects.all(), self.request.user).select_related(
            'cliente', 'orden', 'contratista'
        ).prefetch_related('cuadrillas')
        # Pestañas (dic-2026): las normales y las especiales (contratista) no se mezclan.
        if self.request.GET.get('tipo') == 'especial':
            qs = qs.filter(contratista__isnull=False)
            contratista = self.request.GET.get('contratista') or ''
            if contratista.isdigit():
                qs = qs.filter(contratista_id=contratista)
        else:
            qs = qs.filter(contratista__isnull=True)
        estado_filtro = self.request.GET.get('estado')
        if estado_filtro:
            qs = qs.filter(estado=estado_filtro)
        # Por el número de su orden, de mayor a menor; si alguna quedara sin
        # orden, arriba (es la más pendiente). El pk desempata para paginar.
        return qs.order_by(F('orden_id').desc(nulls_first=True), '-pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['estado_choices'] = Programacion.ESTADO_CHOICES
        context['current_estado'] = self.request.GET.get('estado', '')
        context['tipo'] = 'especial' if self.request.GET.get('tipo') == 'especial' else ''
        return context


def _contexto_programacion(context, usuario=None):
    """
    Datos compartidos por el formulario de programación (JSON para el JS).
    Con `usuario`, los mapas de clientes se limitan a su cartera (oct-2026).
    """
    context['personal_docs'] = _estado_documentos_personal()
    context['direcciones_clientes'] = _direcciones_clientes(usuario)
    context['sedes_por_cliente'] = _sedes_por_cliente(usuario)
    context['puntos_por_cliente'] = _puntos_por_cliente(usuario)
    context['terceros_por_cliente'] = _terceros_por_cliente(usuario)
    context['disposicion_meta'] = _disposicion_meta()
    # Catálogos que se administran desde un popup del propio formulario
    # (agregar/eliminar sin salir de la programación). Solo los activos.
    context['basculas'] = [
        {'id': b.pk, 'nombre': b.nombre, 'direccion': b.direccion}
        for b in Bascula.objects.filter(activo=True)
    ]
    context['sitios_inicio'] = [
        {'id': s.pk, 'nombre': s.nombre}
        for s in SitioInicio.objects.filter(activo=True)
    ]
    context['tipos_residuo'] = [
        {'id': t.pk, 'nombre': t.nombre}
        for t in TipoResiduo.objects.filter(activo=True)
    ]

    # Instrucciones del servicio: pares (casilla, cantidad) para renderizar la
    # primera parte del acta (Succión y Sondeo) en dos columnas alineadas.
    form = context.get('form')
    if form is not None:
        context['instrucciones_succion'] = [
            (form['succ_canecas'], form['succ_canecas_cant']),
            (form['succ_pozos_inspeccion'], form['succ_pozos_inspeccion_cant']),
            (form['succ_pozos_septicos'], form['succ_pozos_septicos_cant']),
            (form['succ_tanques'], form['succ_tanques_cant']),
            (form['succ_trampas_grasa'], form['succ_trampas_grasa_cant']),
        ]
        context['instrucciones_sondeo'] = [
            (form['sond_red_aguas_lluvias'], form['sond_red_aguas_lluvias_cant']),
            (form['sond_red_aguas_negras'], form['sond_red_aguas_negras_cant']),
            (form['sond_red_acueducto'], form['sond_red_acueducto_cant']),
            (form['sond_correctivo'], form['sond_correctivo_cant']),
            (form['sond_preventivo'], form['sond_preventivo_cant']),
        ]
    return context


class CrearProgramacionView(AsesorRequiredMixin, CreateView):
    acceso = 'programacion.editar'
    model = Programacion
    form_class = ProgramacionForm
    template_name = 'gestion/form_programacion.html'
    success_url = reverse_lazy('gestion:lista_programaciones')

    # Programación ESPECIAL (dic-2026): la misma pantalla, pero el contratista
    # reemplaza a «Personal y vehículo» (ver CrearProgramacionEspecialView).
    especial = False

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['usuario'] = self.request.user   # cartera: solo sus clientes
        kwargs['especial'] = self.especial
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['especial'] = self.especial
        if 'cuadrilla_form' not in context and not self.especial:
            data = self.request.POST if self.request.method == 'POST' else None
            context['cuadrilla_form'] = ProgramacionCuadrillaForm(data, prefix='cuadrilla')
        _contexto_programacion(context, self.request.user)
        return context

    def form_valid(self, form):
        # Una programación = un vehículo = una orden. Una sola cuadrilla.
        # La especial no lleva cuadrilla: no hay personal de SOLMED que validar.
        cuadrilla_form = (None if self.especial
                          else ProgramacionCuadrillaForm(self.request.POST, prefix='cuadrilla'))
        if cuadrilla_form is not None and not cuadrilla_form.is_valid():
            return self.render_to_response(
                self.get_context_data(form=form, cuadrilla_form=cuadrilla_form))
        cursos_ok = cuadrilla_form is None or _validar_cursos_cuadrilla(form, cuadrilla_form)
        ss_ok = cuadrilla_form is None or _validar_ss_cuadrilla(form, cuadrilla_form)
        if not (cursos_ok and ss_ok):
            messages.error(
                self.request,
                "No se guardó: revisa la documentación del personal asignado "
                "(seguridad social vigente y cursos exigidos)."
            )
            return self.render_to_response(
                self.get_context_data(form=form, cuadrilla_form=cuadrilla_form))

        form.instance.creado_por = self.request.user

        # La programación, su cuadrilla y la orden nacen JUNTAS o no nace
        # ninguna: antes se guardaban por separado y un fallo al generar la
        # orden dejaba la programación colgada en borrador, invisible desde la
        # lista de órdenes y sin que el asesor se enterara.
        orden = None
        for intento in range(_INTENTOS_NUMERO_ORDEN):
            try:
                with transaction.atomic():
                    self.object = form.save()
                    if cuadrilla_form is not None:
                        cuadrilla = cuadrilla_form.save(commit=False)
                        cuadrilla.programacion = self.object
                        cuadrilla.save()
                    orden = self.object.convertir_en_orden(self.request.user)
                break
            except IntegrityError:
                # El número de orden se calcula como "el último + 1", así que
                # dos guardados a la vez (o un doble clic) pueden pedir el
                # mismo. Se descarta lo revertido y se reintenta: el segundo
                # cálculo ya ve el número que acaba de ocupar el otro.
                _olvidar_guardado(form.instance,
                                  *([cuadrilla_form.instance] if cuadrilla_form is not None else []))
                if intento == _INTENTOS_NUMERO_ORDEN - 1:
                    messages.error(
                        self.request,
                        "No se pudo guardar la programación porque otro usuario "
                        "estaba generando una orden al mismo tiempo. No se creó "
                        "nada: vuelve a intentarlo."
                    )
                    return self.render_to_response(self.get_context_data(
                        form=form, cuadrilla_form=cuadrilla_form))
            except ValueError as e:
                # Motivo de negocio (cursos vencidos, cuadrilla sin vehículo):
                # no se guarda nada y el asesor corrige sobre el formulario.
                messages.error(self.request, f"No se guardó la programación: {e}")
                return self.render_to_response(self.get_context_data(
                    form=form, cuadrilla_form=cuadrilla_form))

        messages.success(
            self.request,
            f"Programación creada y Orden #{orden.numero_orden} generada."
        )
        if self.especial:
            pass   # no hay conductor ni ayudantes a quienes avisar
        elif form.cleaned_data.get('sin_correos'):
            messages.info(
                self.request,
                "No se envió el aviso por correo al personal (lo marcaste al "
                "crear). Cuando quieras avisarles, usa los botones de reenviar "
                "en el expediente de la orden."
            )
        else:
            _avisar_correos_programacion(self.request, self.object)
        _avisar_carga_pendiente(self.request, self.object, orden)

        return HttpResponseRedirect(reverse('gestion:detalle_orden', kwargs={'pk': orden.pk}))


class CrearProgramacionEspecialView(CrearProgramacionView):
    """
    Programación ESPECIAL (dic-2026, pedido de Santiago): el servicio lo presta
    un contratista. Es el mismo formulario y genera la misma orden, con su acta
    y su facturación de siempre; solo que en vez de «Personal y vehículo» se
    elige el contratista, que en el acta sale como funcionario.
    """
    especial = True


class ActualizarProgramacionView(AsesorRequiredMixin, UpdateView):
    acceso = 'programacion.editar'
    model = Programacion
    form_class = ProgramacionForm
    template_name = 'gestion/form_programacion.html'
    success_url = reverse_lazy('gestion:lista_programaciones')

    def get_queryset(self):
        return solo_cartera(super().get_queryset(), self.request.user)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['usuario'] = self.request.user
        return kwargs

    def dispatch(self, request, *args, **kwargs):
        # Una programación ya convertida en orden es de solo lectura.
        self.object = self.get_object()
        if self.object.orden_id:
            messages.info(
                request,
                f"Esta programación ya generó la Orden #{self.object.orden.numero_orden}. "
                "Corrige lo que quedó mal desde la orden (datos y recorridos)."
            )
            return redirect('gestion:detalle_orden', pk=self.object.orden_id)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if 'cuadrilla_form' not in context:
            data = self.request.POST if self.request.method == 'POST' else None
            context['cuadrilla_form'] = ProgramacionCuadrillaForm(
                data, prefix='cuadrilla', instance=self.object.cuadrillas.first())
        _contexto_programacion(context, self.request.user)
        return context

    def form_valid(self, form):
        cuadrilla_form = ProgramacionCuadrillaForm(
            self.request.POST, prefix='cuadrilla', instance=self.object.cuadrillas.first())
        if not cuadrilla_form.is_valid():
            return self.render_to_response(
                self.get_context_data(form=form, cuadrilla_form=cuadrilla_form))
        cursos_ok = _validar_cursos_cuadrilla(form, cuadrilla_form)
        ss_ok = _validar_ss_cuadrilla(form, cuadrilla_form)
        if not (cursos_ok and ss_ok):
            messages.error(
                self.request,
                "No se guardó: revisa la documentación del personal asignado "
                "(seguridad social vigente y cursos exigidos)."
            )
            return self.render_to_response(
                self.get_context_data(form=form, cuadrilla_form=cuadrilla_form))
        self.object = form.save()
        cuadrilla = cuadrilla_form.save(commit=False)
        cuadrilla.programacion = self.object
        cuadrilla.save()
        messages.success(self.request, "Programación actualizada.")
        return HttpResponseRedirect(self.get_success_url())


# ============================================================
#  ACCESO DEL AYUDANTE POR TOKEN (sin usuario ni contraseña)
#  Al programarle un servicio se le envía por correo su hoja de ruta con un
#  enlace personal. Desde ahí ve lo que necesita y sube las fotos que le
#  exijan sus novedades (inicia/termina donde el cliente, parqueadero, punto
#  de encuentro). El enlace vence a los días de DIAS_VIGENCIA_ACCESO.
# ============================================================

def _datos_servicio_ayudante(cuadrilla, slot):
    """Todo lo que el ayudante necesita saber de su servicio, en un dict."""
    programacion = cuadrilla.programacion
    lugar = programacion.tercero or programacion.sede_cliente
    conductor = cuadrilla.conductor
    return {
        'ayudante': cuadrilla.ayudante_de(slot),
        'cuadrilla': cuadrilla,
        'programacion': programacion,
        'cliente': programacion.cliente,
        'lugar': lugar.nombre if lugar else '',
        'direccion': (
            (programacion.tercero.direccion if programacion.tercero_id else '')
            or (programacion.sede_cliente.direccion if programacion.sede_cliente_id else '')
            or programacion.direccion or programacion.cliente.direccion
        ),
        'contacto': programacion.nombre_contacto_recibe,
        'sitio_inicio': programacion.sitio_inicio.nombre if programacion.sitio_inicio_id else '',
        'conductor': (conductor.get_full_name() or conductor.username) if conductor else '',
        'placa': cuadrilla.vehiculo.placa if cuadrilla.vehiculo_id else '',
        'novedades': ProgramacionCuadrilla.novedades_display(
            cuadrilla.ayudante_novedad if slot == 1 else cuadrilla.ayudante2_novedad
        ),
        'fotos_pedidas': cuadrilla.fotos_pedidas(slot),
        # Lo que la oficina le quiere decir además (antes, una llamada).
        'observacion': cuadrilla.observacion_de(slot),
        'orden': programacion.orden,
        # Lo ÚNICO que se le muestra al ayudante (además de sus fotos): a qué
        # hora y a dónde llega. La hora de ingreso manda sobre la del servicio,
        # y el sitio de inicio sobre el lugar del cliente: es donde empieza él.
        'hora_ayudante': (programacion.hora_ingreso_bodega
                          or programacion.hora_servicio),
        # Dónde llega: el sitio de inicio manda; si no, la sede o el tercero; y
        # como último recurso la dirección del servicio. Nunca el nombre del
        # cliente: eso es a quién se le presta, no a dónde va él.
        'lugar_ayudante': (
            (programacion.sitio_inicio.nombre if programacion.sitio_inicio_id else '')
            or (lugar.nombre if lugar else '')
            or programacion.direccion
            or programacion.cliente.direccion
        ),
    }


def _lineas_correo_servicio(ctx):
    """Versión de TEXTO del correo de programación (respaldo del HTML)."""
    p = ctx['programacion']
    lineas = [
        f"Hola {ctx['nombre']},", "",
        f"Se te asignó {ctx.get('que') or 'un servicio'} para el {p.fecha.strftime('%d/%m/%Y')}.", "",
    ]
    if ctx.get('aviso_cambio'):
        lineas += [f"Es un cambio en la programación. Motivo: {ctx['aviso_cambio']}", ""]
    for etiqueta, valor in ctx['detalles']:
        lineas.append(f"{etiqueta}: {valor}")
    # El ayudante solo recibe su hora, su lugar y sus fotos.
    if ctx['rol'] != 'ayudante':
        if ctx['novedades']:
            lineas += ["", "Tu turno:"] + [f"- {n}" for n in ctx['novedades']]
        if p.observaciones_servicio:
            lineas += ["", "Observaciones del servicio:", p.observaciones_servicio]
    if ctx.get('observacion'):
        lineas += ["", "OBSERVACIONES PARA TI:", ctx['observacion']]
    if ctx.get('sin_plataforma'):
        lineas += ["", "No necesitas entrar a la plataforma: el acta la completa la "
                       "oficina. Al terminar el servicio abre el enlace de abajo en tu "
                       "celular y pásaselo al cliente para que califique y firme."]
    if ctx['fotos_pedidas']:
        lineas += ["", "Debes subir una foto de:"]
        lineas += [f"- {f['etiqueta']}" for f in ctx['fotos_pedidas']]
    lineas += ["", ctx['url_texto'] + ":", ctx['url'], ""]
    if ctx.get('fecha_limite'):
        lineas += [f"El enlace es personal y sirve hasta el "
                   f"{ctx['fecha_limite'].strftime('%d/%m/%Y')}.", ""]
    lineas += ["Cordialmente,", "SOLMED SAS"]
    return lineas


def _enviar_correo_servicio(ctx, correo):
    """Envía el correo de programación (texto + HTML de marca) a una persona."""
    from django.core.mail import EmailMultiAlternatives
    p = ctx['programacion']
    mensaje = EmailMultiAlternatives(
        subject=ctx.get('asunto') or f"SOLMED - Servicio del {p.fecha.strftime('%d/%m/%Y')}",
        body="\n".join(_lineas_correo_servicio(ctx)),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[correo],
        reply_to=_reply_to(),
    )
    mensaje.attach_alternative(
        get_template('gestion/correo_programacion.html').render(ctx), 'text/html')
    mensaje.send(fail_silently=False)


def _correo_ayudante(request, cuadrilla, slot, extra=None):
    """
    `extra` añade o cambia datos del correo (p. ej. el aviso de una novedad de la orden).
    Arma y envía el correo del ayudante del slot con su enlace personal (token).
    Sirve para el envío inicial de la programación y para reenviarlo después.
    Devuelve (enviado, aviso); aviso explica por qué no se pudo enviar.
    """
    ayudante = cuadrilla.ayudante_de(slot)
    nombre = ayudante.get_full_name() or ayudante.username
    correo = (ayudante.email or '').strip()
    if not correo:
        return False, f"El ayudante {nombre} no tiene correo registrado: no se le pudo avisar"

    datos = _datos_servicio_ayudante(cuadrilla, slot)
    # Al ayudante NO se le manda la operación completa: solo lo suyo.
    filas = []
    if datos['hora_ayudante']:
        filas.append(('Hora', datos['hora_ayudante'].strftime('%H:%M')))
    if datos['lugar_ayudante']:
        filas.append(('Lugar', datos['lugar_ayudante']))
    ctx = {
        'nombre': nombre,
        'primer_nombre': (ayudante.first_name or nombre).split(' ')[0],
        'programacion': cuadrilla.programacion,
        'rol': 'ayudante',
        'observacion': datos['observacion'],
        'detalles': filas,
        'novedades': datos['novedades'],
        'fotos_pedidas': datos['fotos_pedidas'],
        'url': request.build_absolute_uri(reverse(
            'gestion:acceso_ayudante', kwargs={'token': cuadrilla.token_de(slot)})),
        'url_texto': ('Entra aquí para verlo y subir las fotos '
                      '(no necesitas usuario ni contraseña)'
                      if datos['fotos_pedidas'] else
                      'Entra aquí para ver los detalles del servicio'),
        'url_boton': ('Ver mi servicio y subir fotos'
                      if datos['fotos_pedidas'] else 'Ver mi servicio'),
        'fecha_limite': cuadrilla.fecha_limite_acceso,
    }
    ctx.update(extra or {})
    _enviar_correo_servicio(ctx, correo)
    return True, None


def _correo_conductor(request, cuadrilla, conductor=None, extra=None):
    """
    Arma y envía el correo del conductor con el enlace a su servicio en la
    plataforma. `conductor` permite mandárselo a quien está de verdad en el
    recorrido (si lo cambiaron después de programar, la cuadrilla conserva al
    anterior). Devuelve (enviado, aviso).
    """
    conductor = conductor or cuadrilla.conductor
    if conductor is None:
        return False, "El recorrido no tiene conductor asignado: no hay a quién avisarle"
    nombre = conductor.get_full_name() or conductor.username
    correo = (conductor.email or '').strip()
    if not correo:
        return False, f"El conductor {nombre} no tiene correo registrado: no se le pudo avisar"

    programacion = cuadrilla.programacion
    datos = _datos_servicio_ayudante(cuadrilla, 1)

    # Un «Conductor - Ayudante» no entra a la plataforma: en vez del enlace a
    # su servicio recibe el enlace PÚBLICO con el que el cliente firma el acta
    # (el mismo del QR), y el acta la completa la oficina desde el expediente.
    sin_plataforma = _persona_sin_acceso(conductor)
    if sin_plataforma:
        recorrido = None
        if programacion.orden_id:
            recorrido = (programacion.orden.recorridos
                         .filter(vehiculo=cuadrilla.vehiculo_id).first()
                         or programacion.orden.recorridos.first())
        if recorrido is None:
            return False, (f"{nombre} no tiene usuario en la plataforma y la "
                           f"programación aún no tiene orden: no hay enlace de "
                           f"firma que mandarle")
        url = _url_firma_cliente(request, _acta_para_firmar(recorrido))
    elif programacion.orden_id:
        url = request.build_absolute_uri(reverse(
            'gestion:detalle_orden_conductor', kwargs={'pk': programacion.orden_id}))
    else:
        url = request.build_absolute_uri(reverse('gestion:dashboard_conductor'))

    # Sin el nombre del cliente ni el de su sede (decisión de gerencia: al
    # personal solo le llega lo necesario para prestar el servicio).
    filas = []
    if datos['direccion']:
        filas.append(('Dirección', datos['direccion']))
    if programacion.hora_ingreso_bodega:
        filas.append(('Hora de ingreso', programacion.hora_ingreso_bodega.strftime('%H:%M')))
    if datos['sitio_inicio']:
        filas.append(('Sitio de inicio', datos['sitio_inicio']))
    if programacion.hora_servicio:
        filas.append(('Hora del servicio', programacion.hora_servicio.strftime('%H:%M')))
    if datos['placa']:
        filas.append(('Vehículo', datos['placa']))
    if datos['contacto']:
        filas.append(('Contacto en el sitio', datos['contacto']))
    ayudantes = [p.get_full_name() or p.username
                 for p in (cuadrilla.ayudante, cuadrilla.ayudante2) if p]
    if ayudantes:
        filas.append(('Ayudante(s)', ', '.join(ayudantes)))
    if sin_plataforma:
        # Sin plataforma no ve la hoja del conductor: el checklist del asesor
        # (paleada, báscula, disposición, SISO, fotos, cursos) va en el correo.
        izquierda, derecha = programacion.resumen_checklist()
        filas += [(etiqueta.capitalize(), valor) for etiqueta, valor in izquierda + derecha]

    _enviar_correo_servicio(dict({
        'nombre': nombre,
        'primer_nombre': (conductor.first_name or nombre).split(' ')[0],
        'programacion': programacion,
        'rol': 'conductor',
        'sin_plataforma': sin_plataforma,
        'detalles': filas,
        'novedades': [],
        'fotos_pedidas': [],
        'url': url,
        'url_texto': ('Enlace para que el cliente califique y firme el acta al terminar'
                      if sin_plataforma else 'Entra a la plataforma para ver tu servicio'),
        'url_boton': 'Firma del cliente' if sin_plataforma else 'Ver mi servicio',
        'fecha_limite': None,
    }, **(extra or {})), correo)
    return True, None


def _enviar_correos_programacion(programacion, request):
    """
    Notifica por correo a TODO el personal de la programación: el conductor
    recibe su servicio con enlace a la plataforma, y cada ayudante su hoja de
    ruta con el enlace personal (token) para ver el servicio y subir fotos.
    Devuelve (enviados, avisos); un fallo de correo no debe tumbar la orden.
    """
    enviados, avisos = 0, []
    for cuadrilla in programacion.cuadrillas.select_related(
            'ayudante', 'ayudante2', 'conductor', 'vehiculo'):
        # Conductor (entra a la plataforma con su usuario) y ayudantes (enlace
        # personal con token). Cada uno arma su correo en su propio helper,
        # compartido con el botón de reenviar del expediente de la orden.
        destinatarios = [(_correo_conductor, (request, cuadrilla))] if cuadrilla.conductor else []
        destinatarios += [
            (_correo_ayudante, (request, cuadrilla, slot))
            for slot in (1, 2) if cuadrilla.ayudante_de(slot) is not None
        ]
        for enviar, argumentos in destinatarios:
            enviado, aviso = enviar(*argumentos)
            if enviado:
                enviados += 1
            if aviso:
                avisos.append(aviso)
    return enviados, avisos


def _avisar_correos_programacion(request, programacion):
    """Notifica al personal (conductor y ayudantes) e informa el resultado."""
    try:
        enviados, avisos = _enviar_correos_programacion(programacion, request)
    except Exception as e:
        messages.warning(request, f"No se pudo notificar al personal por correo ({e}).")
        return
    if enviados:
        messages.success(
            request,
            f"Programación enviada por correo a {enviados} "
            f"persona{'s' if enviados != 1 else ''} (conductor y ayudantes)."
        )
    for aviso in avisos:
        messages.warning(request, aviso)


class AccesoAyudanteView(View):
    """
    Página PÚBLICA (sin login) a la que entra el ayudante con su enlace: ve su
    servicio y sube las fotos que le exigen sus novedades. El token identifica
    al ayudante y la cuadrilla; vence pasados los días de vigencia.
    """
    template_name = 'gestion/acceso_ayudante.html'

    def _buscar(self, token):
        """Devuelve (cuadrilla, slot) según cuál token coincide."""
        cuadrilla = ProgramacionCuadrilla.objects.filter(token_ayudante=token).first()
        if cuadrilla is not None:
            return cuadrilla, 1
        cuadrilla = get_object_or_404(ProgramacionCuadrilla, token_ayudante2=token)
        return cuadrilla, 2

    def _contexto(self, cuadrilla, slot):
        datos = _datos_servicio_ayudante(cuadrilla, slot)
        fotos = cuadrilla.fotos_ayudantes.filter(slot=slot)
        por_novedad = {}
        for foto in fotos:
            por_novedad.setdefault(foto.novedad, []).append(foto)
        # Cada foto pedida con las que ya subió.
        pedidas = [{
            **pedida,
            'fotos': por_novedad.get(pedida['codigo'], []),
        } for pedida in datos['fotos_pedidas']]
        datos['fotos_pedidas'] = pedidas
        datos['pendientes'] = [p for p in pedidas if not p['fotos']]
        datos['vigente'] = cuadrilla.acceso_vigente
        datos['fecha_limite'] = cuadrilla.fecha_limite_acceso
        datos['slot'] = slot
        return datos

    def get(self, request, token):
        cuadrilla, slot = self._buscar(token)
        if cuadrilla.ayudante_de(slot) is None:
            raise Http404("Este enlace ya no corresponde a un ayudante asignado.")
        return render(request, self.template_name, self._contexto(cuadrilla, slot))

    def post(self, request, token):
        cuadrilla, slot = self._buscar(token)
        if cuadrilla.ayudante_de(slot) is None:
            raise Http404("Este enlace ya no corresponde a un ayudante asignado.")

        if not cuadrilla.acceso_vigente:
            messages.error(request, "Este enlace ya venció: habla con tu coordinador.")
            return redirect('gestion:acceso_ayudante', token=token)

        novedad = request.POST.get('novedad', '')
        codigos = {f['codigo'] for f in cuadrilla.fotos_pedidas(slot)}
        fotos = request.FILES.getlist('fotos')
        if novedad not in codigos:
            messages.error(request, "Esa foto no corresponde a tu turno.")
        elif not fotos:
            messages.error(request, "Selecciona o toma la foto antes de enviarla.")
        else:
            for foto in fotos:
                FotoAyudante.objects.create(
                    cuadrilla=cuadrilla, slot=slot, novedad=novedad, archivo=foto)
            messages.success(
                request,
                f"{len(fotos)} foto{'s' if len(fotos) != 1 else ''} enviada"
                f"{'s' if len(fotos) != 1 else ''}. ¡Gracias!"
            )
        return redirect('gestion:acceso_ayudante', token=token)


class CrearItemCatalogoView(AsesorRequiredMixin, View):
    """
    Crea un registro de un catálogo desde el popup de la programación
    (báscula, sitio de inicio, residuo). Responde JSON para que el JS
    sincronice el desplegable sin recargar.

    Si el nombre ya existe no se duplica: se reutiliza y, si estaba oculto,
    se vuelve a mostrar.
    """
    acceso = 'programacion.editar'
    modelo = None
    etiqueta = 'registro'          # cómo se nombra en los mensajes
    con_direccion = False          # solo las básculas tienen dirección

    def post(self, request):
        nombre = request.POST.get('nombre', '').strip()
        direccion = request.POST.get('direccion', '').strip()
        if not nombre:
            return JsonResponse(
                {'ok': False, 'error': f'El nombre {self.etiqueta} es obligatorio.'}, status=400)

        item = self.modelo.objects.filter(nombre__iexact=nombre).first()
        if item is None:
            datos = {'nombre': nombre}
            if self.con_direccion:
                datos['direccion'] = direccion
            item = self.modelo.objects.create(**datos)
        else:
            # Ya existía: se reactiva y, si mandaron dirección, se actualiza.
            item.activo = True
            if self.con_direccion and direccion:
                item.direccion = direccion
            item.save()
        return JsonResponse({'ok': True, 'id': item.pk, 'nombre': item.nombre,
                             'direccion': getattr(item, 'direccion', '')})


class EliminarItemCatalogoView(AsesorRequiredMixin, View):
    """
    Elimina un registro del catálogo desde el popup (POST, responde JSON). Si
    ya se usó en programaciones no se borra: se oculta del desplegable y el
    histórico queda intacto.
    """
    acceso = 'programacion.editar'
    modelo = None
    etiqueta = 'registro'
    articulo = 'Ese'               # concordancia del mensaje: Ese / Esa

    def esta_en_uso(self, item):
        """
        Uso que la base de datos no protege sola. Las básculas y los sitios de
        inicio son llaves foráneas con PROTECT (lo detecta ProtectedError); el
        residuo se guarda como texto, así que hay que preguntarlo aquí.
        """
        return False

    def post(self, request, pk):
        from django.db.models import ProtectedError
        item = get_object_or_404(self.modelo, pk=pk)
        oculto = {
            'ok': True, 'eliminada': False,
            'mensaje': f'{self.articulo} {self.etiqueta} ya se usó en '
                       f'programaciones: se ocultó del listado.',
        }
        if self.esta_en_uso(item):
            item.activo = False
            item.save(update_fields=['activo'])
            return JsonResponse(oculto)
        try:
            item.delete()
            return JsonResponse({'ok': True, 'eliminada': True})
        except ProtectedError:
            item.activo = False
            item.save(update_fields=['activo'])
            return JsonResponse(oculto)


class CrearBasculaView(CrearItemCatalogoView):
    modelo = Bascula
    etiqueta = 'de la báscula'
    con_direccion = True


class EliminarBasculaView(EliminarItemCatalogoView):
    modelo = Bascula
    etiqueta = 'báscula'
    articulo = 'Esa'


class CrearSitioInicioView(CrearItemCatalogoView):
    modelo = SitioInicio
    etiqueta = 'del sitio de inicio'


class EliminarSitioInicioView(EliminarItemCatalogoView):
    modelo = SitioInicio
    etiqueta = 'sitio de inicio'


class CrearTipoResiduoView(CrearItemCatalogoView):
    modelo = TipoResiduo
    etiqueta = 'del residuo'


class EliminarTipoResiduoView(EliminarItemCatalogoView):
    modelo = TipoResiduo
    etiqueta = 'residuo'

    def esta_en_uso(self, item):
        # `Programacion.transporte_tipo` guarda el NOMBRE como texto, no una FK.
        return Programacion.objects.filter(transporte_tipo__iexact=item.nombre).exists()


# Cuántas veces se reintenta si el número de orden choca con otro guardado
# simultáneo. El número sale de "el último + 1" sin bloqueo de base, así que
# la colisión es posible; al reintentar se recalcula sobre el ya ocupado.
_INTENTOS_NUMERO_ORDEN = 3


def _olvidar_guardado(*instancias):
    """
    Deja las instancias como recién creadas después de una transacción
    revertida: Django les dejó la clave primaria puesta y en el reintento
    haría un UPDATE de una fila que ya no existe.
    """
    for instancia in instancias:
        instancia.pk = None
        instancia._state.adding = True


class ConvertirProgramacionView(AsesorRequiredMixin, View):
    """Genera la Orden de Servicio + un recorrido por cuadrilla (solo POST)."""
    acceso = 'programacion.convertir'
    def post(self, request, pk):
        programacion = get_object_or_404(solo_cartera(Programacion.objects.all(), request.user), pk=pk)

        if programacion.orden_id:
            messages.info(request, "Esta programación ya tiene una orden generada.")
            return redirect('gestion:detalle_orden', pk=programacion.orden_id)
        if programacion.estado == 'CANCELADA':
            messages.error(request, "No puedes generar una orden desde una programación cancelada.")
            return redirect('gestion:lista_programaciones')

        orden = None
        for intento in range(_INTENTOS_NUMERO_ORDEN):
            try:
                orden = programacion.convertir_en_orden(request.user)
                break
            except IntegrityError:
                # Choque de número con otro guardado simultáneo: se reintenta.
                if intento == _INTENTOS_NUMERO_ORDEN - 1:
                    messages.error(
                        request,
                        "No se pudo generar la orden porque otro usuario estaba "
                        "generando una al mismo tiempo. No se creó nada: "
                        "vuelve a intentarlo."
                    )
                    return redirect('gestion:lista_programaciones')
            except ValueError as e:
                messages.error(request, str(e))
                return redirect('gestion:actualizar_programacion', pk=pk)

        messages.success(
            request,
            f"Orden #{orden.numero_orden} generada desde la programación "
            f"({orden.recorridos.count()} recorrido(s)). Completa el valor y los documentos que falten."
        )

        # La documentación al cliente se envía desde el Centro de correos; aquí
        # solo se notifica al personal (conductor y ayudantes).
        _avisar_correos_programacion(request, programacion)
        _avisar_carga_pendiente(request, programacion, orden)

        return redirect('gestion:detalle_orden', pk=orden.pk)


class CancelarProgramacionView(AsesorRequiredMixin, View):
    """Marca la programación como CANCELADA (solo POST). No aplica si ya generó orden."""
    acceso = 'programacion.convertir'
    def post(self, request, pk):
        programacion = get_object_or_404(solo_cartera(Programacion.objects.all(), request.user), pk=pk)
        if programacion.orden_id:
            messages.error(request, "No puedes cancelar una programación que ya generó una orden.")
        else:
            programacion.estado = 'CANCELADA'
            programacion.save()
            messages.success(request, "Programación cancelada.")
        return redirect('gestion:lista_programaciones')


# ============================================================
#  MÓDULO PERSONAL (personas de la plataforma)
#  Panel dedicado a las personas: cuenta (accesos), datos personales y
#  expediente documental, todo en una sola ficha. Gestionado por Asesores
#  y superusuarios.
# ============================================================

def _protege_superusuario(request, persona):
    """
    Impide que quien NO es superusuario modifique la cuenta de un superusuario
    (editarla, cambiarle la contraseña o retirarla). Sin esto, el rol
    Administradores podría apropiarse de una cuenta con acceso al admin de
    Django, que es justo lo que no debe poder hacer. Devuelve una redirección
    si hay que frenar, o None si puede seguir.
    """
    if persona.is_superuser and not request.user.is_superuser:
        messages.error(
            request,
            "Solo un superadministrador puede modificar la cuenta de otro superadministrador."
        )
        return redirect('gestion:ficha_persona', pk=persona.pk)
    return None


def _perfil_de(persona):
    """Devuelve (creándolo si no existe) el perfil de datos de la persona."""
    perfil, _ = PerfilPersona.objects.get_or_create(usuario=persona)
    return perfil


def _protege_gestion(request, persona):
    """
    Talento Humano no toca las cuentas de gestión (administradores, asesores,
    planificadores): podría degradarlas o quedarse con su acceso. Devuelve una
    redirección si hay que frenar, o None si puede seguir.
    """
    from .forms import ROLES_DE_GESTION
    if not es_talento_humano(request.user) or es_administrador(request.user):
        return None
    if persona.is_superuser or persona.groups.filter(name__in=ROLES_DE_GESTION).exists():
        messages.error(
            request,
            "Esa cuenta es de gestión: solo un administrador puede modificarla."
        )
        return redirect('gestion:ficha_persona', pk=persona.pk)
    return None


class ListaPersonalView(PersonalRequiredMixin, PaginadoMixin, ListView):
    acceso = 'personal.ver'
    model = User
    template_name = 'gestion/lista_personal.html'
    context_object_name = 'usuarios'

    def get_queryset(self):
        # Los superadministradores no son personal operativo: se gestionan en
        # Sistema > Usuarios, no aquí.
        qs = (
            User.objects.exclude(is_superuser=True)
            .select_related('perfil')
            .prefetch_related('groups', 'documentos_personales')
        )
        q = self.request.GET.get('q', '').strip()
        rol = self.request.GET.get('rol', '')
        estado = self.request.GET.get('estado', '')

        if q:
            qs = qs.filter(
                Q(first_name__icontains=q) | Q(last_name__icontains=q)
                | Q(username__icontains=q) | Q(perfil__numero_documento__icontains=q)
            )
        if rol:
            qs = qs.filter(groups__name=rol)
        if estado == 'retirado':
            qs = qs.filter(perfil__retirado=True)
        elif estado == 'activo':
            qs = qs.exclude(perfil__retirado=True)

        # Los retirados van al final (trazabilidad); dentro, por nombre.
        return qs.order_by('perfil__retirado', 'first_name', 'username').distinct()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Estado documental (faltantes) para conductores/ayudantes.
        docs = _estado_documentos_personal()
        for usuario in context['usuarios']:
            info = docs.get(usuario.id)
            usuario.doc_faltan = info['faltan'] if info else None
            usuario.tiene_requisitos = info is not None
            usuario.sin_acceso = _persona_sin_acceso(usuario)
            perfil = getattr(usuario, 'perfil', None)
            usuario.esta_retirado = bool(perfil and perfil.retirado)

        # Datos para la barra de filtros.
        context['roles'] = Group.objects.order_by('name')
        context['q'] = self.request.GET.get('q', '')
        context['rol_sel'] = self.request.GET.get('rol', '')
        context['estado_sel'] = self.request.GET.get('estado', '')
        return context


class CrearPersonaView(PersonalRequiredMixin, View):
    """
    Da de alta a una persona. El ROL se elige primero porque determina todo lo
    demás: los roles con acceso (conductores, asesores...) llevan usuario y
    contraseña; los ayudantes NO acceden al sistema, así que solo se registran
    sus datos y su expediente documental.
    """
    acceso = 'personal.editar'
    template_name = 'gestion/form_persona.html'

    def get(self, request):
        return render(request, self.template_name, {
            'form': CrearUsuarioForm(autor=request.user),
            'perfil_form': PerfilPersonaForm(),
            'crear': True,
            'grupos_sin_acceso_ids': json.dumps(_ids_grupos_sin_acceso()),
        })

    def post(self, request):
        grupo = _grupo_de_post(request)
        sin_acceso = _grupo_es_sin_acceso(grupo)
        # Los ayudantes no llevan usuario ni contraseña: se usa el formulario
        # reducido, que crea la cuenta inactiva y sin contraseña utilizable.
        FormClass = PersonaSinAccesoForm if sin_acceso else CrearUsuarioForm

        form = FormClass(request.POST, autor=request.user)
        perfil_form = PerfilPersonaForm(request.POST, request.FILES)
        if form.is_valid() and perfil_form.is_valid():
            usuario = form.save()
            usuario.groups.add(form.cleaned_data['grupo'])
            perfil = perfil_form.save(commit=False)
            perfil.usuario = usuario
            perfil.save()
            if sin_acceso:
                messages.success(
                    request,
                    "Ayudante registrado. No tiene acceso al sistema: solo se gestiona su expediente."
                )
            else:
                messages.success(request, "Persona creada correctamente.")
            return redirect('gestion:ficha_persona', pk=usuario.pk)
        return render(request, self.template_name, {
            'form': form, 'perfil_form': perfil_form, 'crear': True,
            'sin_acceso': sin_acceso,
            'grupos_sin_acceso_ids': json.dumps(_ids_grupos_sin_acceso()),
        })


class FichaPersonaView(PersonalRequiredMixin, View):
    """Ficha completa de la persona: accesos, datos personales y expediente."""
    acceso = 'personal.ver'
    acceso_escribir = 'personal.editar'
    template_name = 'gestion/ficha_persona.html'

    def _context(self, persona):
        mes_actual = timezone.localdate().strftime('%Y-%m')
        docs = list(persona.documentos_personales.all())
        por_tipo = {}
        for d in docs:
            por_tipo.setdefault(d.tipo, []).append(d)

        grupos = set(persona.groups.values_list('name', flat=True))
        requeridos = _documentos_requeridos_por_rol(grupos)

        # Cobertura vigente: seguridad social o, si no hay, afiliación a ARL.
        ss_vigente = _cobertura_vigente(docs)
        ss_todos = [d for d in docs if d.tipo in DocumentoPersonal.TIPOS_COBERTURA]
        # La más reciente cargada (para avisar cuál está vencida si no hay vigente).
        ss_ultima = max(
            ss_todos,
            key=lambda d: d.fecha_vencimiento or datetime.date.min,
            default=None,
        )

        # Una casilla por cada documento que aplica al rol, con su estado.
        # Los cursos solo aparecen en ayudantes; la licencia, solo en conductores.
        slots = []
        for tipo, label in _documentos_aplicables_por_rol(grupos):
            if tipo == 'SEGURIDAD_SOCIAL':
                # Cubierta = hay seguridad social O afiliación a ARL vigente.
                doc = ss_vigente
            else:
                lista = por_tipo.get(tipo, [])
                doc = lista[0] if lista else None   # el más reciente (orden -fecha_subida)
            slots.append({
                'tipo': tipo, 'label': label, 'doc': doc,
                'cargado': doc is not None,
                'requerido': tipo in requeridos,
                'es_ss': tipo in DocumentoPersonal.TIPOS_COBERTURA,
                'es_licencia': tipo == 'LICENCIA',
                'es_curso': tipo in ('CURSO_ALTURAS', 'CURSO_CONFINADOS'),
                'con_vigencia': tipo in TIPOS_CON_VIGENCIA,
            })

        otros = por_tipo.get('OTRO', [])
        faltan_requeridos = [
            FALTANTE_ETIQUETA.get(s['tipo'], s['label'])
            for s in slots if s['requerido'] and not s['cargado']
        ]

        perfil = _perfil_de(persona)
        return {
            'persona': persona,
            'perfil': perfil,
            'retirado': perfil.retirado,
            'fecha_retiro': perfil.fecha_retiro,
            'mes_actual': mes_actual,
            # Tiene requisitos documentales (conductores, ayudantes y asesores).
            'es_personal': bool(requeridos),
            # Todos los que la llevan deben mantener su seguridad social vigente.
            'exige_ss': 'SEGURIDAD_SOCIAL' in requeridos,
            'sin_acceso': _persona_sin_acceso(persona),
            'dias_alerta': DocumentoPersonal.DIAS_ALERTA_VENCIMIENTO,
            'ss_al_dia': ss_vigente is not None,
            # Con cuál documento está cubierta (seguridad social o ARL).
            'ss_vigente_doc': ss_vigente,
            'slots': slots,
            # Hay seguridad social cargada pero ninguna vigente (todas vencidas).
            'ss_vencida': ss_vigente is None and ss_ultima is not None,
            'ss_ultima': ss_ultima,
            'ss_total': len(ss_todos),
            'otros': otros,
            'faltan_requeridos': faltan_requeridos,
            # «Gestionar accesos» (nov-2026): administradores, sobre un asesor.
            'puede_gestionar_accesos': (es_administrador(self.request.user)
                                        and es_asesor(persona) and not es_administrador(persona)),
            'accesos_personalizados': hasattr(persona, 'accesos'),
        }

    def _fotos(self, request, persona):
        """
        Las fotos que esta persona subió como ayudante, por mes (oct-2026,
        pedido de la clienta: verlas desde la hoja de vida sin abrir cada
        orden). Solo para gestión: Talento Humano no ve la operación. Sin mes
        elegido se muestra el último mes con fotos.
        """
        if not autoriza(request.user,
                        es_administrador(request.user) or es_asesor(request.user),
                        'fotos.ver'):
            return None
        ultima = (FotoAyudante.objects
                  .filter(Q(slot=1, cuadrilla__ayudante=persona) | Q(slot=2, cuadrilla__ayudante2=persona))
                  .order_by('-cuadrilla__programacion__fecha')
                  .values_list('cuadrilla__programacion__fecha', flat=True).first())
        if ultima is None:
            return None
        mes = (request.GET.get('mes') or '').strip()
        try:
            anio, numero = (int(p) for p in mes.split('-'))
            inicio = datetime.date(anio, numero, 1)
        except (ValueError, TypeError):
            inicio = ultima.replace(day=1)
        fin = (inicio.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
        dias = _fotos_ayudantes(persona=persona, desde=inicio, hasta=fin, usuario=request.user)
        return {
            'mes': inicio.strftime('%Y-%m'),
            'inicio': inicio,
            'dias': dias,
            'n': sum(d['n'] for d in dias),
            'anterior': (inicio - datetime.timedelta(days=1)).strftime('%Y-%m'),
            'siguiente': (fin + datetime.timedelta(days=1)).strftime('%Y-%m'),
            'hay_siguiente': fin < timezone.localdate(),
        }

    def get(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        contexto = self._context(persona)
        contexto['fotos'] = self._fotos(request, persona)
        # Qué documentos puede ABRIR quien mira (nov-2026, casillas por tipo).
        for slot in contexto['slots']:
            slot['puede_ver'] = puede_ver_documento(request.user, slot['tipo'])
        contexto['puede_ver_otros'] = puede_ver_documento(request.user, 'OTRO')
        return render(request, self.template_name, contexto)

    def post(self, request, pk):
        # Carga de un documento al expediente (cada casilla envía su 'tipo').
        persona = get_object_or_404(User, pk=pk)
        frenar = _protege_superusuario(request, persona) or _protege_gestion(request, persona)
        if frenar is not None:
            return frenar
        if not puede_ver_documento(request.user, request.POST.get('tipo') or ''):
            messages.error(request, "No tienes permiso para los documentos de ese tipo.")
            return redirect('gestion:ficha_persona', pk=pk)
        form = DocumentoPersonalForm(request.POST, request.FILES)
        if form.is_valid():
            documento = form.save(commit=False)
            documento.usuario = persona
            documento.save()
            messages.success(request, "Documento cargado.")
        else:
            messages.error(request, "No se pudo cargar el documento (revisa el archivo).")
        return redirect('gestion:ficha_persona', pk=pk)


def _recorridos_de(persona):
    """
    Los recorridos en que participó la persona, conduciendo o de ayudante.
    Las órdenes canceladas no cuentan: no se prestó el servicio.
    """
    return (Recorrido.objects
            .filter(Q(conductor=persona) | Q(ayudante=persona) | Q(ayudante2=persona))
            .exclude(orden__estado_orden='CANCELADA'))


def _periodo_centro(request):
    """
    El periodo del centro de control, saneado: un RANGO a la medida
    (?desde=&hasta=) manda sobre el mes; si no, ?anio= y ?mes= (mes=todo, el
    año entero; sin nada, el mes en curso). Devuelve
    (anio, mes, inicio, fin, a_medida).
    """
    hoy = timezone.localdate()

    def _fecha(clave):
        try:
            return datetime.datetime.strptime(
                request.GET.get(clave, ''), '%Y-%m-%d').date()
        except ValueError:
            return None

    desde, hasta = _fecha('desde'), _fecha('hasta')
    if desde and hasta:
        # Un año mal escrito («0026-10-01», producción, 27-nov-2026) pedía
        # 2.000 años: el mapa día por día y el PDF salían gigantescos, la
        # página no respondía (504) y el servidor se quedaba sin memoria.
        # El rango se recorta a donde puede haber datos.
        from .gerencia import PISO_PERIODO
        desde = max(desde, PISO_PERIODO)
        hasta = min(hasta, datetime.date(hoy.year + 1, 12, 31))
    if desde and hasta and desde <= hasta:
        return desde.year, None, desde, hasta, True

    try:
        anio = int(request.GET.get('anio', ''))
    except ValueError:
        anio = hoy.year
    if not 1900 <= anio <= 2999:          # un año disparatado revienta date()
        anio = hoy.year
    crudo = request.GET.get('mes', '')
    if crudo == 'todo':
        mes = None
    else:
        try:
            mes = int(crudo)
        except ValueError:
            # Sin pedir nada se abre en el mes en curso; en otro año, el año entero.
            mes = hoy.month if anio == hoy.year else None
        if mes is not None and not 1 <= mes <= 12:
            mes = None
    if mes:
        inicio = datetime.date(anio, mes, 1)
        fin = datetime.date(anio, mes, calendar.monthrange(anio, mes)[1])
    else:
        inicio, fin = datetime.date(anio, 1, 1), datetime.date(anio, 12, 31)
    return anio, mes, inicio, fin, False


def _etiqueta_periodo(anio, mes, inicio, fin, a_medida):
    """Cómo se nombra el periodo en pantalla, en el PDF y en el Excel."""
    if a_medida:
        return f"Del {inicio:%d/%m/%Y} al {fin:%d/%m/%Y}"
    if mes:
        return f"{HistoricoClienteView.MESES[mes - 1]} de {anio}"
    return f"Año {anio}"


def _mapa_periodo(inicio, fin, dias_servicio, dias_actividad, dias_novedad, hoy):
    """
    El periodo día por día: una fila por mes y una casilla por día, alineadas
    por número de día. Cada casilla dice qué hubo ese día — servicio,
    actividad, novedad, nada— y los días que aún no llegan salen punteados.
    """
    filas, mes_actual = [], None
    for i in range((fin - inicio).days + 1):
        dia = inicio + datetime.timedelta(days=i)
        if mes_actual != (dia.year, dia.month):
            mes_actual = (dia.year, dia.month)
            filas.append({
                'nombre': f"{HistoricoClienteView.MESES[dia.month - 1]} {dia.year}",
                # Las casillas de los días que el periodo no cubre quedan vacías,
                # así el día 1 de cada mes cae siempre en la misma columna.
                'dias': [{'n': n, 'estado': 'fuera'} for n in range(1, 32)],
            })
        if dia in dias_servicio:
            estado = 'servicio'
        elif dia in dias_actividad:
            estado = 'actividad'
        elif dia in dias_novedad:
            estado = 'novedad'
        else:
            estado = 'libre' if dia <= hoy else 'futuro'
        filas[-1]['dias'][dia.day - 1]['estado'] = estado
    return filas


def _minutos_entre(inicio, fin):
    """
    Cuánto duró algo, en minutos, a partir de sus dos horas. Una llegada
    anterior a la salida es un servicio que pasó la medianoche. Sin alguna de
    las dos horas no hay duración (None): no se adivina.
    """
    if not (inicio and fin):
        return None
    desde = inicio.hour * 60 + inicio.minute
    hasta = fin.hour * 60 + fin.minute
    if hasta < desde:
        hasta += 24 * 60
    return hasta - desde


def _texto_horas(minutos):
    """7 h 30 min · 8 h · 15 min · 0 h; vacío si no hay duración."""
    if minutos is None:
        return ''
    horas, resto = divmod(minutos, 60)
    if not horas and resto:
        return f"{resto} min"
    return f"{horas} h {resto:02d} min" if resto else f"{horas} h"


def _descuentos_de(descuentos, minutos):
    """
    (minutos a descontar, texto) de los descuentos de una actividad o novedad
    del plan. Sin las dos horas no hay de dónde descontar (0, ''); nunca se
    descuenta más que la duración.
    """
    descuentos = list(descuentos)
    if minutos is None or not descuentos:
        return 0, ''
    total = min(sum(d.minutos for d in descuentos), minutos)
    texto = '; '.join(f"−{_texto_horas(d.minutos)} · {d.motivo}" for d in descuentos)
    return total, texto


# Un cruce de un par de minutos entre dos registros seguidos es redondeo de
# las horas, no un cruce: solo se anuncia de aquí para arriba.
CRUCE_MINIMO_MIN = 5


def _horas_trabajadas(inicio, fin, servicios, asignaciones, novedades, hoy):
    """
    La estadística de horas del periodo (base de la nómina). Cuentan los
    SERVICIOS con las dos horas en el acta (salida y llegada a SolMed, o
    inicio y final operativo) y las ACTIVIDADES y novedades del plan
    registradas con la casilla «Sumar estas horas al historial de horas
    trabajadas» (oct-2026); las novedades, una vez por cada día de su rango.
    Lo demás no es tiempo trabajado. Actividades y trabajo interno cuentan solo hasta hoy: lo
    agendado para mañana aún no se ha trabajado. Lo que no tiene las dos
    horas no se cuenta, pero se dice cuántos quedaron por fuera.

    El total UNE los tramos de cada día: si una actividad cae dentro de un
    servicio, esa hora se cuenta una sola vez.

    Reglas (nov-2026, caso real: dos órdenes que se pisaban y un descuento
    «DOBLE TIEMPO» puesto a mano restaban dos veces la misma hora):
    - Cada registro APORTA solo el tiempo que no estaba ya cubierto por otro
      anterior; el desglose (servicios, actividades, interno), el día y el
      mes suman esos aportes, así que siempre cuadran con el total.
    - Un descuento resta, como mucho, lo que su registro aportó: no puede
      quitar otra vez una hora que el cruce ya había quitado.
    - Un registro descontado por completo no cuenta ni sirve de puente.
    - Al registro que se cruza con otro se le anota («cruce») para que la
      oficina lo vea y no lo descuente a mano.

    Reglas (dic-2026, conciliación de octubre de William con el Excel de la
    empresa):
    - Un solo ALMUERZO por día: si dos registros del mismo día traen un
      descuento cuyo motivo dice «almuerzo», solo resta el primero (caso real,
      07-oct: bodega y servicio, cada uno con su hora de almuerzo).
    - Una AUSENCIA con horas (una novedad que no suma, como un permiso de
      13:08 a 16:38) le quita ese tiempo al trabajo con el que se cruza (caso
      real, 22-oct: un mantenimiento de 07:26 a 17:25 tapaba el permiso).
    Las dos cosas se anotan en el registro, junto al cruce.

    Recargos (dic-2026, pedido de la clienta): lo que cuenta se reparte en
    horas diurnas y nocturnas de lunes a sábado, domingos y festivos, minuto
    a minuto según el calendario de Colombia (festivos.py). Un descuento,
    como el almuerzo, sale primero de las horas diurnas de ese registro. El
    reparto siempre suma el total.
    """
    from .festivos import repartir_minutos, tipo_de_dia
    registros = []
    for s in servicios:
        registros.append({'fecha': s['recorrido'].fecha_recorrido, 'minutos': s['minutos'],
                          'desde': s['desde'], 'lista': 'servicios',
                          'descuento': s.get('descuento_min') or 0, 'origen': s,
                          'descuentos': ([(s['descuento_min'], s.get('descuento_motivo') or '')]
                                         if s.get('descuento_min') else [])})
    for a in asignaciones:
        if a.suma_horas and a.plan.fecha <= hoy:
            registros.append({'fecha': a.plan.fecha, 'minutos': a.minutos, 'desde': a.hora,
                              'lista': 'actividades',
                              'descuento': getattr(a, 'descuento_min', 0) or 0, 'origen': a,
                              'descuentos': [(d.minutos, d.motivo) for d in a.descuentos.all()]})
    ausencias = []      # (inicio, fin, nombre) en minutos desde el primer día del periodo
    for f in novedades:
        n = f['novedad']
        minutos = _minutos_entre(n.hora, n.hora_fin)
        for i in range(f['dias_en_rango']):
            dia = f['desde'] + datetime.timedelta(days=i)
            if dia > hoy:
                continue
            if n.es_trabajo:
                registros.append({'fecha': dia, 'minutos': minutos, 'desde': n.hora,
                                  'lista': 'interno',
                                  'descuento': f.get('descuento_min') or 0, 'origen': f,
                                  'descuentos': [(d.minutos, d.motivo) for d in n.descuentos.all()]})
            elif minutos:
                desde = (dia - inicio).days * 24 * 60 + n.hora.hour * 60 + n.hora.minute
                ausencias.append((desde, desde + minutos, n.get_tipo_display()))
    ausencias.sort()

    tramos, sin_hora = [], 0
    for r in registros:
        if r['minutos'] is None:
            sin_hora += 1
            continue
        r['descuento'] = min(r['descuento'], r['minutos'])
        if r['minutos'] and r['descuento'] >= r['minutos']:
            continue        # descontado por completo: no es tiempo trabajado
        r['ini'] = (r['fecha'] - inicio).days * 24 * 60 + r['desde'].hour * 60 + r['desde'].minute
        r['fin'] = r['ini'] + r['minutos']
        tramos.append(r)

    # Une los tramos que se pisan. Cada tramo unido cuenta en el día y el mes
    # en que empezó; cada registro aporta lo que no estaba ya cubierto y su
    # descuento sale de ese aporte.
    total = 0
    por_lista = {'servicios': 0, 'actividades': 0, 'interno': 0}
    por_dia, por_mes, dias = {}, {}, set()
    fin_tramo = fecha_tramo = None
    almorzo = set()     # días en que ya se descontó un almuerzo
    recargos = {}       # (tipo de día, 'diurnas'|'nocturnas') -> minutos
    for r in sorted(tramos, key=lambda r: (r['ini'], -r['fin'])):
        # El pedazo de tiempo que este registro trae de nuevo.
        tramo_nuevo = max(r['ini'], fin_tramo if fin_tramo is not None else r['ini'])
        if fin_tramo is None or r['ini'] > fin_tramo:
            tramo_nuevo = r['ini']
            fecha_tramo, fin_tramo = r['fecha'], r['fin']
            nuevo_desde = r['ini']
            aporte = r['minutos']
            dias.add(fecha_tramo)
            por_dia.setdefault(fecha_tramo, 0)
        else:
            nuevo_desde = max(fin_tramo, r['ini'])
            aporte = max(r['fin'] - fin_tramo, 0)
            fin_tramo = max(fin_tramo, r['fin'])
        notas = []
        cruzado = r['minutos'] - aporte
        if cruzado >= CRUCE_MINIMO_MIN:
            notas.append(f"Se cruza {_texto_horas(cruzado)} con otro registro: cuenta una sola vez")
        # Ausencias con horas: lo que este registro aportaba y cae dentro de
        # un permiso no se trabajó.
        cubierto = nuevo_desde
        for a_ini, a_fin, nombre in ausencias:
            ausente = min(a_fin, r['fin']) - max(a_ini, cubierto)
            if aporte and ausente > 0:
                aporte -= ausente
                cubierto = min(a_fin, r['fin'])
                notas.append(f"Se cruza {_texto_horas(ausente)} con «{nombre}»: ese tiempo no cuenta")
        # Un solo almuerzo por día.
        descuento, repetido = 0, False
        for minutos_d, motivo in r['descuentos']:
            if 'almuerzo' in (motivo or '').casefold():
                if r['fecha'] in almorzo:
                    repetido = True
                    continue
                if aporte:
                    almorzo.add(r['fecha'])
            descuento += minutos_d
        if repetido:
            notas.append("El almuerzo de ese día ya se descontó en otro registro: aquí no se resta")
        neto = aporte - min(descuento, aporte)
        total += neto
        _repartir_recargos(inicio, tramo_nuevo, r['fin'], ausencias, neto,
                           tipo_de_dia(r['fecha']), recargos, repartir_minutos)
        por_lista[r['lista']] += neto
        por_dia[fecha_tramo] += neto
        clave = (fecha_tramo.year, fecha_tramo.month)
        por_mes[clave] = por_mes.get(clave, 0) + neto
        if notas:
            texto = '. '.join(notas)
            if isinstance(r['origen'], dict):
                r['origen']['cruce'] = texto
            else:
                r['origen'].cruce = texto

    meses, maximo = [], max(por_mes.values(), default=0)
    if (inicio.year, inicio.month) != (fin.year, fin.month):
        actual = datetime.date(inicio.year, inicio.month, 1)
        while actual <= fin:
            minutos = por_mes.get((actual.year, actual.month), 0)
            meses.append({
                'nombre': f"{HistoricoClienteView.MESES[actual.month - 1]} {actual.year}",
                'minutos': minutos,
                'texto': _texto_horas(minutos),
                'porcentaje': round(minutos * 100 / maximo) if maximo else 0,
            })
            actual = (actual + datetime.timedelta(days=32)).replace(day=1)

    return {
        'minutos': total,
        'por_dia': por_dia,
        'total': _texto_horas(total),
        'servicios': _texto_horas(por_lista['servicios']),
        'actividades': _texto_horas(por_lista['actividades']),
        'interno': _texto_horas(por_lista['interno']),
        'dias': len(dias),
        'promedio_dia': _texto_horas(round(total / len(dias))) if dias else '',
        'sin_hora': sin_hora,
        'por_mes': meses,
        'recargos': _tabla_recargos(recargos, fin),
    }


def _repartir_recargos(inicio, desde, hasta, ausencias, neto, tipo, recargos, repartir_minutos):
    """
    Reparte los `neto` minutos que un registro aportó: el tramo [desde, hasta)
    sin las ausencias que lo pisan, y lo que sobre (el descuento) sale de las
    horas diurnas, primero las del tipo de día del registro.
    """
    pedazos = [(desde, hasta)] if hasta > desde else []
    for a_ini, a_fin, _ in ausencias:
        quedan = []
        for p_ini, p_fin in pedazos:
            if a_fin <= p_ini or a_ini >= p_fin:
                quedan.append((p_ini, p_fin))
                continue
            if p_ini < a_ini:
                quedan.append((p_ini, a_ini))
            if a_fin < p_fin:
                quedan.append((a_fin, p_fin))
        pedazos = quedan
    cuentas = {}
    for p_ini, p_fin in pedazos:
        repartir_minutos(inicio, p_ini, p_fin, cuentas)
    sobra = sum(cuentas.values()) - neto
    orden = [(tipo, 'diurnas')] + [(t, 'diurnas') for t in ('ordinarias', 'domingos', 'festivos') if t != tipo]
    orden += [(tipo, 'nocturnas')] + [(t, 'nocturnas') for t in ('ordinarias', 'domingos', 'festivos') if t != tipo]
    for clave in orden:
        if sobra <= 0:
            break
        quita = min(sobra, cuentas.get(clave, 0))
        if quita:
            cuentas[clave] -= quita
            sobra -= quita
    if sobra < 0:       # no debería pasar: lo que falte va a las diurnas del registro
        cuentas[(tipo, 'diurnas')] = cuentas.get((tipo, 'diurnas'), 0) - sobra
    for clave, minutos in cuentas.items():
        recargos[clave] = recargos.get(clave, 0) + minutos


def _tabla_recargos(recargos, fin):
    """Las horas por tipo de día y jornada, con los recargos de ley vigentes al cierre del periodo."""
    from .festivos import RECARGO_NOCTURNO, inicio_nocturno, recargo_dominical
    filas = []
    for tipo, nombre in (('ordinarias', 'Lunes a sábado'), ('domingos', 'Domingos'),
                         ('festivos', 'Festivos')):
        diurnas = recargos.get((tipo, 'diurnas'), 0)
        nocturnas = recargos.get((tipo, 'nocturnas'), 0)
        filas.append({'tipo': tipo, 'nombre': nombre,
                      'diurnas_min': diurnas, 'nocturnas_min': nocturnas,
                      'diurnas': _texto_horas(diurnas), 'nocturnas': _texto_horas(nocturnas),
                      'total': _texto_horas(diurnas + nocturnas)})
    nocturnas = sum(f['nocturnas_min'] for f in filas)
    diurnas = sum(f['diurnas_min'] for f in filas)
    dominicales = sum(f['diurnas_min'] + f['nocturnas_min'] for f in filas if f['tipo'] != 'ordinarias')
    hora = inicio_nocturno(fin)
    return {
        'filas': filas,
        'diurnas': _texto_horas(diurnas),
        'nocturnas': _texto_horas(nocturnas),
        'nocturnas_min': nocturnas,
        'dominicales': _texto_horas(dominicales),
        'dominicales_min': dominicales,
        'recargo_nocturno': RECARGO_NOCTURNO,
        'recargo_dominical': recargo_dominical(fin),
        'nocturno_desde': f"{hora - 12}:00 p. m.",
    }


def _datos_centro_control(persona, inicio, fin):
    """
    Todo lo que el sistema le tiene registrado a la persona entre dos fechas:
    los servicios en que participó, las actividades que le repartió el plan de
    trabajo, sus novedades y el resumen del periodo. Es la MISMA fuente de la
    pantalla, del PDF y del Excel, para que los tres digan lo mismo.
    """
    # planes.views importa los mixins de aquí: el import va adentro para no
    # cerrar el círculo al cargar el módulo.
    from planes.views import _horario_de

    recorridos = list(
        _recorridos_de(persona)
        .filter(fecha_recorrido__range=(inicio, fin))
        .select_related('vehiculo', 'orden', 'orden__cliente',
                        'orden__programacion_origen')
        .order_by('fecha_recorrido', 'id')
    )
    # El acta es OneToOne y puede no existir: se trae aparte en un query.
    actas = {a.recorrido_id: a for a in
             Manifiesto.objects.filter(recorrido__in=recorridos)}
    servicios = []
    for r in recorridos:
        acta = actas.get(r.pk)
        es_conductor = r.conductor_id == persona.pk
        # Al AYUDANTE la oficina le anota sus propias horas (oct-2026): solo
        # esas son las suyas. Sin ellas sale «Sin horas» y no suma: las del
        # acta son del servicio, no de él (pedido de Santiago, oct-2026).
        desde, hasta = (None, None) if es_conductor else r.horas_de_ayudante(persona)
        if desde:
            horas = (f"{desde:%H:%M}–{hasta:%H:%M}" if hasta
                     else f"desde {desde:%H:%M}")
        elif not es_conductor:
            horas = 'Sin horas'
        else:
            # Las mismas horas del acta que muestra _horario_de; la hora
            # programada no es tiempo trabajado y no da duración.
            desde = hasta = None
            if acta is not None:
                desde = acta.hora_salida_solmed or acta.tiempo_inicio_operativo
                hasta = acta.hora_llegada_solmed or acta.tiempo_final_operativo
            horas = _horario_de(r, acta)
        minutos = _minutos_entre(desde, hasta)
        # Descuento de horas (oct-2026): la duración que se liquida es la
        # neta; sin las dos horas no hay duración de la que descontar.
        descuento, motivo = r.descuento_de(persona)
        descuento = min(descuento, minutos) if minutos is not None else 0
        neto = minutos - descuento if minutos is not None else None
        servicios.append({
            'recorrido': r,
            'como': 'Conductor' if es_conductor else 'Ayudante',
            'horas': horas,
            'desde': desde,
            'minutos': minutos,
            'descuento_min': descuento,
            'descuento_motivo': motivo if descuento else '',
            'descuento': f"−{_texto_horas(descuento)} · {motivo}" if descuento else '',
            'duracion': _texto_horas(neto),
        })

    asignaciones = list(
        Asignacion.objects
        .filter(persona=persona, plan__fecha__range=(inicio, fin))
        .select_related('plan', 'orden', 'proveedor', 'dispositor',
                        'tipo_personalizado')
        .prefetch_related('vehiculos', 'descuentos')
        .order_by('plan__fecha', 'id')
    )
    for a in asignaciones:
        a.minutos = _minutos_entre(a.hora, a.hora_fin)
        # Descuentos del plan (oct-2026): la duración que se liquida es la neta.
        a.descuento_min, a.descuento = _descuentos_de(a.descuentos.all(), a.minutos)
        a.duracion = _texto_horas(a.minutos - a.descuento_min if a.minutos is not None else None)

    # Las novedades viven por RANGO (unas vacaciones se registran una vez):
    # entran las que TOCAN el periodo, contando solo sus días dentro de él.
    novedades, dias_novedad = [], set()
    for n in (Novedad.objects
              .filter(persona=persona)
              .filter(Q(fecha_inicio__lte=fin)
                      & (Q(fecha_fin__gte=inicio)
                         | Q(fecha_fin__isnull=True, fecha_inicio__gte=inicio)))
              .select_related('registrado_por', 'tipo_personalizado')
              .prefetch_related('descuentos')
              .order_by('fecha_inicio', 'id')):
        desde = max(n.fecha_inicio, inicio)
        hasta = min(n.fecha_fin or n.fecha_inicio, fin)
        cubiertos = (hasta - desde).days + 1 if hasta >= desde else 0
        for i in range(cubiertos):
            dias_novedad.add(desde + datetime.timedelta(days=i))
        # Duración (oct-2026): como en servicios y actividades. Las horas de
        # una novedad son de CADA día de su rango; si cubre varios días del
        # periodo se dice «por día».
        minutos = _minutos_entre(n.hora, n.hora_fin)
        # Descuentos del plan (oct-2026): de cada día, como las horas.
        descuento_min, descuento = _descuentos_de(n.descuentos.all(), minutos)
        duracion = _texto_horas(minutos - descuento_min if minutos is not None else None)
        if cubiertos > 1:
            duracion += ' por día' if duracion else ''
            descuento += ' por día' if descuento else ''
        novedades.append({'novedad': n, 'dias_en_rango': cubiertos,
                          'desde': desde, 'minutos': minutos, 'duracion': duracion,
                          'descuento_min': descuento_min, 'descuento': descuento})

    dias_servicio = {s['recorrido'].fecha_recorrido for s in servicios}
    dias_actividad = {a.plan.fecha for a in asignaciones}
    # Los días sin registro se cuentan solo sobre lo TRANSCURRIDO: el resto
    # del mes en curso todavía no es un día libre.
    hoy = timezone.localdate()
    ultimo = min(fin, hoy)
    transcurridos = (ultimo - inicio).days + 1 if ultimo >= inicio else 0
    ocupados = {d for d in (dias_servicio | dias_actividad | dias_novedad)
                if inicio <= d <= ultimo}

    return {
        'inicio': inicio, 'fin': fin,
        'servicios': servicios,
        'asignaciones': asignaciones,
        'novedades': novedades,
        'n_servicios': len(servicios),
        'dias_con_servicio': len(dias_servicio),
        'n_actividades': len(asignaciones),
        'dias_con_novedad': len(dias_novedad),
        'dias_transcurridos': transcurridos,
        'dias_sin_registro': max(transcurridos - len(ocupados), 0),
        'sin_nada': not (servicios or asignaciones or novedades),
        'horas': _horas_trabajadas(inicio, fin, servicios, asignaciones,
                                   novedades, hoy),
        'mapa': _mapa_periodo(inicio, fin, dias_servicio, dias_actividad,
                              dias_novedad, hoy),
    }


def _nombre_archivo_centro(persona, inicio, fin, extension):
    """centro-de-control-juan-perez-2026-08-01_2026-08-31.pdf"""
    crudo = (persona.get_full_name() or persona.username).lower()
    limpio = re.sub(r'[^a-z0-9]+', '-', unicodedata.normalize('NFKD', crudo)
                    .encode('ascii', 'ignore').decode()).strip('-')
    return f"centro-de-control-{limpio}-{inicio:%Y-%m-%d}_{fin:%Y-%m-%d}.{extension}"


class CentroControlPersonaView(AdministradorRequiredMixin, View):
    """
    Centro de control de UNA persona: en un mes, en un año o en el rango de
    fechas que se pida, los servicios en que participó, las actividades que le
    repartió el plan de trabajo y sus novedades, con el resumen del periodo,
    una regleta de 12 meses para saltar de mes y la descarga en PDF y Excel.

    SOLO administradores (decisión del usuario, ago-2026): reúne las novedades
    de recursos humanos —incapacidades, permisos, vacaciones— que ya son de
    acceso restringido en el plan de trabajo; abrirlo al resto del módulo de
    Personal las expondría por otra puerta.
    """
    acceso = 'personal.centro_control'
    template_name = 'gestion/centro_control_persona.html'
    # Los mismos nombres de mes que el histórico del cliente.
    MESES = HistoricoClienteView.MESES

    def _regleta(self, persona, anio, mes, a_medida):
        """Cuántos movimientos (servicios + actividades) tuvo cada mes del año."""
        conteo = {}
        fechas = [
            *_recorridos_de(persona).filter(fecha_recorrido__year=anio)
            .values_list('fecha_recorrido', flat=True),
            *Asignacion.objects.filter(persona=persona, plan__fecha__year=anio)
            .values_list('plan__fecha', flat=True),
        ]
        for f in fechas:
            conteo[f.month] = conteo.get(f.month, 0) + 1
        return [{'numero': i + 1, 'nombre': nombre, 'total': conteo.get(i + 1, 0),
                 'activo': (i + 1) == mes and not a_medida}
                for i, nombre in enumerate(self.MESES)]

    def _anios(self, persona, anio):
        """Los años en que la persona tiene algo registrado (para el selector)."""
        anios = {
            *_recorridos_de(persona).annotate(a=ExtractYear('fecha_recorrido'))
            .values_list('a', flat=True),
            *Asignacion.objects.filter(persona=persona)
            .annotate(a=ExtractYear('plan__fecha')).values_list('a', flat=True),
            *Novedad.objects.filter(persona=persona)
            .annotate(a=ExtractYear('fecha_inicio')).values_list('a', flat=True),
        }
        anios.discard(None)
        anios.add(anio)
        return sorted(anios, reverse=True)

    def get(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        anio, mes, inicio, fin, a_medida = _periodo_centro(request)
        perfil = _perfil_de(persona)
        contexto = _datos_centro_control(persona, inicio, fin)
        contexto.update({
            'persona': persona,
            'perfil': perfil,
            'retirado': perfil.retirado,
            'anio': anio, 'mes': mes,
            'mes_nombre': self.MESES[mes - 1] if mes else None,
            'a_medida': a_medida,
            'periodo': _etiqueta_periodo(anio, mes, inicio, fin, a_medida),
            'anios': self._anios(persona, anio),
            'meses': self._regleta(persona, anio, mes, a_medida),
        })
        return render(request, self.template_name, contexto)


class CentroControlPDFView(AdministradorRequiredMixin, View):
    """
    El informe del periodo en PDF, con el lenguaje visual del formato físico
    de SOLMED. Se genera al descargar (no se guarda): es un reporte interno
    derivado de datos, como el plan de trabajo y la encuesta de cierre.
    """
    acceso = 'personal.centro_control'
    def get(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        anio, mes, inicio, fin, a_medida = _periodo_centro(request)
        contexto = _datos_centro_control(persona, inicio, fin)

        logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
        with open(logo_path, 'rb') as imagen:
            logo_b64 = ('data:image/png;base64,'
                        + base64.b64encode(imagen.read()).decode('utf-8'))

        perfil = _perfil_de(persona)
        contexto.update({
            'persona': persona,
            'perfil': perfil,
            'roles': ', '.join(persona.groups.values_list('name', flat=True)),
            'periodo': _etiqueta_periodo(anio, mes, inicio, fin, a_medida),
            'logo_b64': logo_b64,
            'generado': timezone.localtime(),
            'generado_por': request.user.get_full_name() or request.user.username,
        })
        html = get_template('gestion/centro_control_pdf.html').render(contexto)
        respuesta = HttpResponse(
            HTML(string=html, base_url=request.build_absolute_uri()).write_pdf(),
            content_type='application/pdf')
        respuesta['Content-Disposition'] = (
            f'attachment; filename="{_nombre_archivo_centro(persona, inicio, fin, "pdf")}"')
        return respuesta


def _hoja_excel(libro, titulo, cabeceras, filas, anchos, fechas=()):
    """
    Una hoja de Excel con encabezados fijos, filtros, cebra y fechas de
    verdad: la usan el centro de control y la carpeta del PESV.
    """
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    hoja = libro.create_sheet(titulo)
    borde = Side(style='thin', color='D6DDEA')
    hoja.append(cabeceras)
    for celda in hoja[1]:
        celda.font = Font(bold=True, color='FFFFFF', size=10)
        celda.fill = PatternFill('solid', fgColor=CentroControlExcelView.AZUL)
        celda.alignment = Alignment(horizontal='center', vertical='center',
                                    wrap_text=True)
    hoja.row_dimensions[1].height = 26
    for fila in filas:
        hoja.append(fila)
    for i, ancho in enumerate(anchos, start=1):
        hoja.column_dimensions[get_column_letter(i)].width = ancho
    for n, fila in enumerate(hoja.iter_rows(min_row=2), start=2):
        for celda in fila:
            celda.border = Border(bottom=borde, left=borde, right=borde)
            celda.alignment = Alignment(vertical='center', wrap_text=True)
            if n % 2 == 0:                      # cebra: se lee mejor de corrido
                celda.fill = PatternFill('solid', fgColor='F5F8FC')
            # Las fechas van como FECHA de verdad, no como texto: así se
            # ordenan y se filtran por rango en el mismo Excel.
            if celda.column in fechas:
                celda.number_format = 'DD/MM/YYYY'
                celda.alignment = Alignment(horizontal='center', vertical='center')
    hoja.sheet_view.showGridLines = False
    hoja.freeze_panes = 'A2'
    if filas:
        hoja.auto_filter.ref = (
            f"A1:{get_column_letter(len(cabeceras))}{len(filas) + 1}")
    else:
        hoja['A2'] = 'Sin registros en el periodo.'
        hoja['A2'].font = Font(italic=True, color='7A8899')
    return hoja


class CentroControlExcelView(AdministradorRequiredMixin, View):
    """
    El mismo informe en Excel, una hoja por bloque (resumen, servicios,
    actividades y novedades) con encabezados fijos y filtros, para cruzarlo o
    seguir trabajándolo en la oficina.
    """
    acceso = 'personal.centro_control'
    # Azul del formato físico de SOLMED, para que el libro se vea de la casa.
    AZUL = '2C4D9E'
    AZUL_SUAVE = 'EDF1FA'

    def _hoja(self, libro, titulo, cabeceras, filas, anchos, fechas=()):
        return _hoja_excel(libro, titulo, cabeceras, filas, anchos, fechas)

    def get(self, request, pk):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        persona = get_object_or_404(User, pk=pk)
        anio, mes, inicio, fin, a_medida = _periodo_centro(request)
        datos = _datos_centro_control(persona, inicio, fin)
        periodo = _etiqueta_periodo(anio, mes, inicio, fin, a_medida)
        perfil = _perfil_de(persona)

        libro = Workbook()
        portada = libro.active
        portada.title = 'Resumen'
        portada.sheet_view.showGridLines = False
        portada.column_dimensions['A'].width = 34
        portada.column_dimensions['B'].width = 48
        portada['A1'] = 'CENTRO DE CONTROL DEL EMPLEADO'
        portada['A1'].font = Font(bold=True, size=14, color=self.AZUL)
        portada.merge_cells('A1:B1')
        renglones = [
            ('Persona', persona.get_full_name() or persona.username),
            ('Documento', perfil.numero_documento or '—'),
            ('Cargo', perfil.cargo or ', '.join(
                persona.groups.values_list('name', flat=True)) or '—'),
            ('Estado', 'Retirado' if perfil.retirado else 'Activo'),
            ('Periodo', periodo),
            ('Generado', timezone.localtime().strftime('%d/%m/%Y %H:%M')),
            ('Generado por', request.user.get_full_name() or request.user.username),
            ('', ''),
            ('Servicios', datos['n_servicios']),
            ('Días con servicio', datos['dias_con_servicio']),
            ('Actividades del plan', datos['n_actividades']),
            ('Días con novedad', datos['dias_con_novedad']),
            ('Días transcurridos', datos['dias_transcurridos']),
            ('Días sin registro', datos['dias_sin_registro']),
            ('', ''),
            ('Horas trabajadas', datos['horas']['total'] or '0 h'),
            ('Horas en servicios', datos['horas']['servicios'] or '0 h'),
            ('Horas en actividades', datos['horas']['actividades'] or '0 h'),
            ('Horas en trabajo interno', datos['horas']['interno'] or '0 h'),
            ('Días con horas', datos['horas']['dias']),
            ('Promedio por día', datos['horas']['promedio_dia'] or '—'),
            ('Registros sin hora completa', datos['horas']['sin_hora']),
            ('', ''),
            *[(f"Horas {f['nombre'].lower()} · {jornada}", f[jornada] or '0 h')
              for f in datos['horas']['recargos']['filas'] for jornada in ('diurnas', 'nocturnas')],
            ('Total horas nocturnas', datos['horas']['recargos']['nocturnas'] or '0 h'),
            ('Total horas dominicales y festivas', datos['horas']['recargos']['dominicales'] or '0 h'),
            ('Horario nocturno', f"{datos['horas']['recargos']['nocturno_desde']} a 6:00 a. m. "
                                 f"(recargo {datos['horas']['recargos']['recargo_nocturno']} %)"),
            ('Recargo dominical y festivo', f"{datos['horas']['recargos']['recargo_dominical']} %"),
            ('', ''),
            *[(f"Horas · {m['nombre']}", m['texto'] or '0 h')
              for m in datos['horas']['por_mes']],
        ]
        for etiqueta, valor in renglones:
            portada.append([etiqueta, valor])
        for fila in portada.iter_rows(min_row=2, max_col=1):
            for celda in fila:
                celda.font = Font(bold=True, color='51606E')
                celda.fill = PatternFill('solid', fgColor=self.AZUL_SUAVE)
                celda.alignment = Alignment(vertical='center')

        self._hoja(
            libro, 'Servicios',
            ['Fecha', 'N° Orden', 'Participó como', 'Vehículo', 'Cliente',
             'Horas', 'Duración', 'Descuento', 'Estado', 'Dirección'],
            [[s['recorrido'].fecha_recorrido,
              s['recorrido'].orden.numero_orden, s['como'],
              s['recorrido'].vehiculo.placa, s['recorrido'].orden.cliente.nombre,
              s['horas'] or '—', s['duracion'] or '—',
              '; '.join(filter(None, [s['descuento'], s.get('cruce')])) or '—',
              s['recorrido'].get_estado_display(),
              s['recorrido'].orden.direccion_servicio or '—']
             for s in datos['servicios']],
            [12, 11, 15, 12, 34, 16, 14, 26, 14, 34], fechas=(1,))

        self._hoja(
            libro, 'Actividades',
            ['Fecha', 'Actividad', 'Placa(s)', 'Orden', 'Proveedor / gestor',
             'Horas', 'Duración', 'Descuento', 'Descripción'],
            [[a.plan.fecha, a.get_tipo_display(),
              a.placas or '—',
              f"#{a.orden.numero_orden}" if a.orden else '—',
              str(a.proveedor or a.dispositor or '—'),
              a.horario or '—', a.duracion or '—',
              '; '.join(filter(None, [a.descuento, getattr(a, 'cruce', '')])) or '—',
              a.detalle or '—']
             for a in datos['asignaciones']],
            [12, 32, 16, 11, 30, 13, 14, 26, 40], fechas=(1,))

        self._hoja(
            libro, 'Novedades',
            ['Novedad', 'Desde', 'Hasta', 'Días en el periodo', 'Horas',
             'Duración', 'Descuento', 'Detalle', 'Registró'],
            [[f['novedad'].get_tipo_display(),
              f['novedad'].fecha_inicio,
              f['novedad'].fecha_fin or '—',
              f['dias_en_rango'],
              f['novedad'].horario or '—',
              f['duracion'] or '—',
              '; '.join(filter(None, [f['descuento'], f.get('cruce')])) or '—',
              f['novedad'].detalle or '—',
              (f['novedad'].registrado_por.get_full_name()
               or f['novedad'].registrado_por.username) if f['novedad'].registrado_por else '—']
             for f in datos['novedades']],
            [30, 12, 12, 18, 13, 16, 26, 40, 24], fechas=(2, 3))

        flujo = BytesIO()
        libro.save(flujo)
        respuesta = HttpResponse(
            flujo.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        respuesta['Content-Disposition'] = (
            f'attachment; filename="{_nombre_archivo_centro(persona, inicio, fin, "xlsx")}"')
        return respuesta


def _filas_trazabilidad(request):
    """
    Una fila por orden SIN DISPONER, en orden consecutivo (pedido del
    usuario, sep-2026: el panel es la lista de lo que se debe; lo dispuesto se
    consulta en el expediente de cada orden y en el plan). Devuelve
    (filas_filtradas, todas_las_filas, filtros): los contadores y el popup
    usan las completas, que no dependen del filtro puesto.
    """
    from planes.models import ViajeDisposicion
    # Cartera (nov-2026): la asesora solo debe lo de sus clientes.
    ordenes = (solo_cartera(OrdenServicio.objects.all(), request.user)
               .filter(estado_disposicion='PENDIENTE')
               .select_related('cliente').prefetch_related('recorridos__vehiculo')
               .order_by('numero_orden'))
    # Las que ya van en un viaje AGENDADO (oct-2026): siguen debiéndose, pero
    # no se pueden marcar en otro viaje.
    agendadas = {}
    for viaje in _viajes_visibles(request.user).filter(estado='AGENDADA').prefetch_related('ordenes'):
        for o in viaje.ordenes.all():
            agendadas[o.pk] = viaje
    hoy = timezone.localdate()
    filas = []
    for orden in ordenes:
        recorridos = list(orden.recorridos.all())
        servicio = min((r.fecha_recorrido for r in recorridos), default=None)
        # Desde cuándo se debe: el día del servicio (o el de creación).
        desde = servicio or timezone.localdate(orden.fecha_creacion)
        filas.append({
            'orden': orden, 'servicio': servicio,
            'placa': ', '.join(sorted({r.vehiculo.placa for r in recorridos if r.vehiculo_id})),
            'desde': desde, 'dias': (hoy - desde).days,
            'agendada': agendadas.get(orden.pk),
        })

    filtros = {
        'placa': (request.GET.get('placa') or '').strip(),
        'q': (request.GET.get('q') or '').strip(),
    }
    filtradas = filas
    if filtros['placa']:
        buscada = filtros['placa'].upper()
        filtradas = [f for f in filtradas if buscada in f['placa'].upper()]
    if filtros['q']:
        q = filtros['q'].upper()
        filtradas = [f for f in filtradas
                     if q in str(f['orden'].numero_orden)
                     or q in f['orden'].cliente.nombre.upper()]
    return filtradas, filas, filtros


def _viajes_visibles(user):
    """
    Los viajes de disposición al alcance de la persona. Cartera (nov-2026): a
    la asesora, los viajes en que va alguna orden de SUS clientes (un viaje
    puede llevar órdenes de varios clientes: se ve entero). A los demás, todos.
    """
    from planes.models import ViajeDisposicion
    if not tiene_cartera(user):
        return ViajeDisposicion.objects.all()
    return ViajeDisposicion.objects.filter(
        ordenes__cliente__in=clientes_de(user)).distinct()


def _personal_por_cargo():
    """
    El personal activo agrupado por cargo, en el orden del formato del plan:
    los chips de «¿quiénes hicieron el viaje?» del panel de disposiciones
    (mismo personal que ofrece el plan de trabajo).
    """
    from planes.views import ORDEN_CARGOS, _cargo_de, _personal_activo
    from planes.viajes import CARGOS_AYUDANTE, CARGOS_CONDUCTOR
    por_cargo = {}
    for persona in _personal_activo():
        cargo = _cargo_de(persona)
        por_cargo.setdefault(cargo, []).append({
            'pk': persona.pk,
            'nombre': persona.get_full_name() or persona.username,
            # Qué le toca en un viaje AGENDADO (oct-2026): lo dice su cargo.
            'rol': ('conductor' if cargo in CARGOS_CONDUCTOR
                    else 'ayudante' if cargo in CARGOS_AYUDANTE else 'otro'),
        })
    posicion = {cargo: i for i, cargo in enumerate(ORDEN_CARGOS)}
    return [
        {'cargo': cargo, 'personas': sorted(personas, key=lambda p: p['nombre'])}
        for cargo, personas in sorted(por_cargo.items(),
                                      key=lambda kv: posicion.get(kv[0], 99))
    ]


class TrazabilidadDisposicionesView(AdministradorRequiredMixin, View):
    """
    Panel de disposiciones: la lista COMPLETA de las órdenes sin disponer, en
    orden consecutivo y sin páginas (pedido del usuario, sep-2026). Lo ya
    dispuesto no sale aquí: se consulta en el expediente de cada orden (con
    su historial) y en el plan de trabajo.

    Desde aquí también se REGISTRA la disposición: se marcan las órdenes sin
    disponer y se dice quién hizo el viaje, qué día, a cuál gestor. Es LA
    MISMA actividad «Disposición final» del plan de trabajo —mismo
    formulario, mismo registro—, así que lo registrado aquí aparece en el
    plan de ese día. Revertir una disposición se hace quitando la actividad
    en el plan o con «Marcar como sin disponer» en el expediente de la orden.

    SOLO administradores (decisión del usuario, sep-2026): el «quién» sale
    del plan de trabajo, que ya es de acceso restringido.
    """
    acceso = 'disposiciones.ver'
    acceso_escribir = 'disposiciones.editar'
    template_name = 'gestion/trazabilidad_disposiciones.html'

    def _volver(self, request):
        """A dónde regresar tras escribir: la misma página con sus filtros."""
        from django.utils.http import url_has_allowed_host_and_scheme
        volver = request.POST.get('volver') or ''
        if volver and url_has_allowed_host_and_scheme(volver, allowed_hosts={request.get_host()}):
            return volver
        return reverse('gestion:trazabilidad_disposiciones')

    def post(self, request):
        from django.utils.dateparse import parse_date
        from planes.forms import AsignacionForm
        from planes.models import PlanDia
        from planes.views import _avisar_asignaciones
        volver = self._volver(request)

        if 'submit_disposicion' in request.POST and request.POST.get('cuando') == 'futura':
            return self._agendar(request, volver)
        if 'submit_confirmar_viaje' in request.POST:
            return self._confirmar(request, volver)
        if 'submit_cancelar_viaje' in request.POST:
            return self._cancelar(request, volver)

        if 'submit_disposicion' in request.POST:
            # La disposición es un hecho: se registra el día real del viaje
            # (hoy o antes), y cae en el plan de trabajo de ese día.
            fecha = parse_date((request.POST.get('fecha') or '').strip())
            if fecha is None:
                messages.error(request, "Elige el día del viaje de disposición.")
                return redirect(volver)
            if fecha > timezone.localdate():
                messages.error(request, "El día del viaje no puede ser futuro: aquí se "
                                        "registra una disposición ya hecha.")
                return redirect(volver)
            datos = request.POST.copy()
            datos['tipo'] = 'DISPOSICION_FINAL'
            form = AsignacionForm(
                datos,
                personas_ids=request.POST.getlist('personas'),
                ordenes_ids=request.POST.getlist('ordenes'),
                # El vehículo del viaje (opcional): si no se elige, quedan las
                # placas de las órdenes, como antes.
                vehiculo_viaje=request.POST.get('vehiculo'),
                # Paso «Tiempos»: horas, casilla de sumar y descuentos de cada uno.
                tiempos_por_persona=True,
            )
            if not form.is_valid():
                for lista in form.errors.values():
                    for error in lista:
                        messages.error(request, error)
                return redirect(volver)
            plan, _ = PlanDia.objects.get_or_create(
                fecha=fecha, defaults={'creado_por': request.user})
            creadas = form.crear(plan, request.user)
            ordenes = [o.numero_orden for o in form.ordenes]
            messages.success(
                request,
                f"Disposición registrada en el plan del {fecha:%d/%m/%Y}: "
                + ', '.join(f'#{n}' for n in ordenes)
                + f" a nombre de {', '.join(a.persona_nombre for a in creadas)}.")
            if form.cleaned_data.get('notificar'):
                _avisar_asignaciones(request, creadas)
            return redirect(volver)

        messages.error(request, "No se reconoció la acción enviada.")
        return redirect(volver)

    # ---------- Viajes AGENDADOS (oct-2026) ----------
    def _agendar(self, request, volver):
        """
        Agenda el viaje para hoy o un día que viene: las órdenes no se
        disponen todavía. Pide el vehículo (el conductor hace su
        preoperacional) y avisa por correo a todos.
        """
        from django.utils.dateparse import parse_date
        from planes.forms import AsignacionForm
        from planes.models import PlanDia
        from planes.viajes import agendar_viaje, leer_ayudantes
        fecha = parse_date((request.POST.get('fecha') or '').strip())
        if fecha is None:
            messages.error(request, "Elige el día del viaje de disposición.")
            return redirect(volver)
        if fecha < timezone.localdate():
            messages.error(request, "Para agendar, el día del viaje es hoy o uno que viene. "
                                    "Si ya se hizo, elige «Ya se hizo».")
            return redirect(volver)
        if not (request.POST.get('vehiculo') or '').isdigit():
            messages.error(request, "Para agendar, elige el vehículo del viaje: el conductor "
                                    "hace el preoperacional de ese vehículo.")
            return redirect(volver)
        datos = request.POST.copy()
        datos['tipo'] = 'DISPOSICION_FINAL'
        # Al agendar solo va la hora programada; las reales, al confirmar.
        datos['hora_fin'] = ''
        datos.pop('suma_horas', None)
        form = AsignacionForm(
            datos,
            personas_ids=request.POST.getlist('personas'),
            ordenes_ids=request.POST.getlist('ordenes'),
            vehiculo_viaje=request.POST.get('vehiculo'),
        )
        if not form.is_valid():
            for lista in form.errors.values():
                for error in lista:
                    messages.error(request, error)
            return redirect(volver)
        ayudantes = leer_ayudantes(request.POST, form.personas, form.vehiculos[0])
        with transaction.atomic():
            plan, _ = PlanDia.objects.get_or_create(
                fecha=fecha, defaults={'creado_por': request.user})
            viaje, creadas = agendar_viaje(form, plan, request.user,
                                           form.cleaned_data['hora'], ayudantes)
        messages.success(
            request,
            f"Disposición agendada para el {fecha:%d/%m/%Y}: {viaje.numeros_ordenes()} "
            f"con {', '.join(a.persona_nombre for a in creadas)}. Las órdenes siguen "
            f"pendientes hasta que confirmes que el viaje se hizo.")
        _avisar_viaje(request, viaje, creadas)
        return redirect(volver)

    def _viaje_agendado(self, request):
        from planes.models import ViajeDisposicion
        pk = request.POST.get('viaje') or ''
        return _viajes_visibles(request.user).filter(
            pk=pk if pk.isdigit() else None, estado='AGENDADA').first()

    def _confirmar(self, request, volver):
        """Se hizo: las horas reales de cada uno y las órdenes quedan dispuestas."""
        from planes.forms import leer_tiempos_por_persona
        from planes.viajes import confirmar_viaje
        viaje = self._viaje_agendado(request)
        if viaje is None:
            messages.error(request, "Ese viaje ya no está agendado: quizá ya se confirmó o se canceló.")
            return redirect(volver)
        if viaje.fecha > timezone.localdate():
            messages.error(request, f"El viaje es del {viaje.fecha:%d/%m/%Y}: se confirma "
                                    f"desde ese día, cuando ya se haya hecho.")
            return redirect(volver)
        errores = _ErroresSueltos(request.POST)
        tiempos = leer_tiempos_por_persona(errores, viaje.personas())
        if errores.lista:
            for error in errores.lista:
                messages.error(request, error)
            return redirect(volver)
        with transaction.atomic():
            ordenes = confirmar_viaje(viaje, tiempos, request.user)
        messages.success(
            request,
            f"Disposición del {viaje.fecha:%d/%m/%Y} confirmada: "
            + (', '.join(f'#{o.numero_orden}' for o in ordenes) + " quedan dispuestas."
               if ordenes else "sus órdenes ya estaban dispuestas."))
        return redirect(volver)

    def _cancelar(self, request, volver):
        """No se hizo: sale del plan y las órdenes siguen pendientes (y libres)."""
        from planes.viajes import cancelar_viaje
        viaje = self._viaje_agendado(request)
        if viaje is None:
            messages.error(request, "Ese viaje ya no está agendado.")
            return redirect(volver)
        cancelar_viaje(viaje, request.user)
        messages.warning(
            request,
            f"Se canceló la disposición del {viaje.fecha:%d/%m/%Y}: salió del plan y "
            f"{viaje.numeros_ordenes()} siguen pendientes.")
        return redirect(volver)

    @staticmethod
    def _agendadas(user):
        """Los viajes agendados, con lo que la oficina sigue: preoperacional y fotos."""
        return _info_viajes(_viajes_visibles(user).filter(estado='AGENDADA'))

    def get(self, request):
        from planes.forms import DESCUENTO_HORAS, DESCUENTO_MINUTOS
        from planes.models import AyudanteViaje
        filtradas, todas, filtros = _filas_trazabilidad(request)
        return render(request, self.template_name, {
            # Viajes agendados (oct-2026): se confirman o se cancelan desde aquí.
            'agendadas': self._agendadas(request.user),
            'hay_libres': any(not f['agendada'] for f in todas),
            'novedades_ayudante': AyudanteViaje.NOVEDAD_CHOICES,
            'novedades_con_foto': AyudanteViaje.NOVEDADES_CON_FOTO,
            'apoya_disposicion': AyudanteViaje.APOYA_DISPOSICION,
            'filas': filtradas,
            'filtros': filtros,
            'n_pendientes': len(todas),
            # La ficha y el popup llevan TODAS las que se deben, en orden.
            'pendientes': todas,
            'dias_mayor': max((f['dias'] for f in todas), default=0),
            # Para registrar desde aquí: el mismo personal y los mismos
            # gestores que ofrece el plan de trabajo.
            'personas_por_cargo': _personal_por_cargo() if todas else [],
            'gestores': Dispositor.objects.filter(activo=True, tipo='PROVEEDOR').order_by('nombre'),
            # El vehículo del viaje: todos (la disposición es un hecho pasado y
            # el camión pudo quedar fuera de servicio después).
            'vehiculos': Vehiculo.objects.order_by('placa').only('pk', 'placa', 'marca', 'estado'),
            'hoy': timezone.localdate(),
            # Los selectores de los descuentos del paso «Tiempos» (como en el plan).
            'descuento_horas': DESCUENTO_HORAS,
            'descuento_minutos': DESCUENTO_MINUTOS,
        })


def _info_viajes(viajes):
    """
    Los viajes de disposición con lo que la oficina sigue de cada uno: quién
    va y con qué rol (y en JSON para el popup de confirmar), el
    preoperacional del conductor y las fotos de los ayudantes. Lo usan el
    panel de Disposiciones y la lista de agendadas.
    """
    from planes.viajes import rol_en_viaje
    viajes = list(
        viajes.select_related('vehiculo', 'dispositor', 'preoperacional', 'cerrado_por')
        .prefetch_related('ordenes__cliente', 'asignaciones__persona__groups',
                          'ayudantes__fotos', 'ayudantes__persona'))
    hoy = timezone.localdate()
    for v in viajes:
        personas = [a.persona for a in sorted(v.asignaciones.all(), key=lambda a: a.pk)]
        v.personas_info = [{'id': p.pk, 'nombre': p.get_full_name() or p.username,
                            'rol': rol_en_viaje(p)} for p in personas]
        v.personas_json = json.dumps([{'id': p['id'], 'nombre': p['nombre']}
                                      for p in v.personas_info])
        v.pre = getattr(v, 'preoperacional', None)
        v.ayudantes_info = []
        for a in v.ayudantes.all():
            fotos = list(a.fotos.all())
            pedidas = a.fotos_pedidas()
            v.ayudantes_info.append({
                'nombre': a.persona_nombre,
                'novedades': a.novedades_display(),
                'pedidas': len(pedidas),
                'con_foto': len({f.novedad for f in fotos}),
                'fotos': fotos,
            })
        v.se_puede_confirmar = v.estado == 'AGENDADA' and v.fecha <= hoy
        # Agendada y su día ya pasó: falta confirmar si se hizo.
        v.atrasada = v.estado == 'AGENDADA' and v.fecha < hoy
    return viajes


class DisposicionesAgendadasView(AdministradorRequiredMixin, View):
    """
    Todas las disposiciones AGENDADAS en una tabla (oct-2026, pedido de
    Santiago): las que faltan por confirmar —primero las más viejas— y, en
    otras pestañas, las ya realizadas y las canceladas. Desde aquí se
    confirman (con los tiempos de cada persona) o se cancelan; el envío lo
    resuelve el panel de Disposiciones y vuelve aquí.
    """
    acceso = 'disposiciones.ver'
    acceso_escribir = 'disposiciones.editar'
    template_name = 'gestion/disposiciones_agendadas.html'
    PESTANAS = [('pendientes', 'Por confirmar', 'AGENDADA'),
                ('realizadas', 'Realizadas', 'REALIZADA'),
                ('canceladas', 'Canceladas', 'CANCELADA')]

    def get(self, request):
        from planes.forms import DESCUENTO_HORAS, DESCUENTO_MINUTOS
        from planes.models import ViajeDisposicion
        ver = request.GET.get('ver')
        estados = {clave: estado for clave, _, estado in self.PESTANAS}
        if ver not in estados:
            ver = 'pendientes'
        visibles = _viajes_visibles(request.user)
        conteos = dict(visibles.values_list('estado').annotate(n=Count('pk')))
        viajes = visibles.filter(estado=estados[ver])
        # Por confirmar: de la más vieja a la más nueva; lo cerrado, lo último primero.
        viajes = viajes.order_by('fecha', 'hora', 'pk') if ver == 'pendientes' \
            else viajes.order_by('-fecha', '-hora', '-pk')
        pagina = Paginator(viajes, 25).get_page(request.GET.get('page'))
        return render(request, self.template_name, {
            'ver': ver,
            'pestanas': [{'clave': clave, 'nombre': nombre, 'n': conteos.get(estado, 0)}
                         for clave, nombre, estado in self.PESTANAS],
            'viajes': _info_viajes(ViajeDisposicion.objects.filter(
                pk__in=[v.pk for v in pagina.object_list]).order_by(*viajes.query.order_by)),
            'page_obj': pagina,
            'pagina_rango': rango_de_paginas(pagina),
            'hoy': timezone.localdate(),
            'descuento_horas': DESCUENTO_HORAS,
            'descuento_minutos': DESCUENTO_MINUTOS,
        })


class _ErroresSueltos:
    """Junta errores como un formulario (add_error) para leer_tiempos_por_persona."""
    def __init__(self, data):
        self.data = data
        self.lista = []

    def add_error(self, _campo, error):
        self.lista.append(error)


def _filas_viaje(viaje):
    """Los datos del viaje que van en los correos (conductor) y su portal."""
    filas = []
    if viaje.hora:
        filas.append(('Hora', viaje.hora.strftime('%H:%M')))
    filas.append(('Vehículo', viaje.vehiculo.placa))
    if viaje.dispositor_id:
        filas.append(('Gestor', viaje.dispositor.nombre))
    filas.append(('Órdenes', viaje.numeros_ordenes()))
    if viaje.detalle:
        filas.append(('Nota', viaje.detalle))
    return filas


def _ctx_correo_viaje(viaje, persona, rol):
    nombre = persona.get_full_name() or persona.username
    return {
        'nombre': nombre,
        'primer_nombre': (persona.first_name or nombre).split(' ')[0],
        # El correo de programación lee `programacion.fecha` y sus observaciones.
        'programacion': viaje,
        'rol': rol,
        'que': 'un viaje de disposición',
        'encabezado': 'Viaje de disposición',
        'titulo_fecha': 'Disposición del',
        'asunto': f"SOLMED - Disposición final del {viaje.fecha:%d/%m/%Y}",
        'observacion': '',
        'novedades': [],
        'fotos_pedidas': [],
        'fecha_limite': None,
    }


def _correo_conductor_viaje(request, viaje, persona):
    """El conductor: los datos del viaje y que ese día lo abre en su portal."""
    correo = (persona.email or '').strip()
    nombre = persona.get_full_name() or persona.username
    if not correo:
        return False, f"El conductor {nombre} no tiene correo registrado: no se le pudo avisar"
    otros = [p.get_full_name() or p.username for p in viaje.personas() if p.pk != persona.pk]
    ctx = _ctx_correo_viaje(viaje, persona, 'conductor')
    ctx['detalles'] = _filas_viaje(viaje) + ([('Van contigo', ', '.join(otros))] if otros else [])
    ctx['url'] = request.build_absolute_uri(reverse('gestion:dashboard_conductor'))
    ctx['url_texto'] = ('Ese día lo verás en tu portal: antes de salir haz el '
                        'preoperacional del vehículo')
    ctx['url_boton'] = 'Abrir mi portal'
    _enviar_correo_servicio(ctx, correo)
    return True, None


def _correo_ayudante_viaje(request, ayudante):
    """El ayudante: su hora, sus fotos y su enlace personal (como en una orden)."""
    persona = ayudante.persona
    correo = (persona.email or '').strip()
    if not correo:
        return False, f"El ayudante {ayudante.persona_nombre} no tiene correo registrado: no se le pudo avisar"
    viaje = ayudante.viaje
    fotos = ayudante.fotos_pedidas()
    ctx = _ctx_correo_viaje(viaje, persona, 'ayudante')
    filas = []
    if viaje.hora:
        filas.append(('Hora', viaje.hora.strftime('%H:%M')))
    filas.append(('Vehículo', viaje.vehiculo.placa))
    ctx.update({
        'detalles': filas,
        'observacion': ayudante.observacion,
        'novedades': ayudante.novedades_display(),
        'fotos_pedidas': fotos,
        'url': request.build_absolute_uri(reverse(
            'gestion:acceso_ayudante_viaje', kwargs={'token': ayudante.token})),
        'url_texto': ('Entra aquí para verlo y subir las fotos '
                      '(no necesitas usuario ni contraseña)'
                      if fotos else 'Entra aquí para ver los detalles del viaje'),
        'url_boton': 'Ver mi viaje y subir fotos' if fotos else 'Ver mi viaje',
        'fecha_limite': ayudante.fecha_limite_acceso,
    })
    _enviar_correo_servicio(ctx, correo)
    return True, None


def _avisar_viaje(request, viaje, asignaciones):
    """
    El correo de cada persona del viaje agendado según su rol: el conductor
    (su portal y el preoperacional), el ayudante (su enlace y sus fotos) y
    los demás (el aviso de la actividad del plan). Un correo que falla no
    frena nada: el viaje ya quedó agendado.
    """
    from planes.views import _correo_asignacion
    from planes.viajes import rol_en_viaje
    ayudantes = {a.persona_id: a for a in viaje.ayudantes.select_related('persona', 'viaje')}
    avisados = []
    for asignacion in asignaciones:
        persona = asignacion.persona
        try:
            rol = rol_en_viaje(persona)
            if rol == 'conductor':
                enviado, aviso = _correo_conductor_viaje(request, viaje, persona)
            elif rol == 'ayudante' and persona.pk in ayudantes:
                enviado, aviso = _correo_ayudante_viaje(request, ayudantes[persona.pk])
            else:
                enviado, aviso = _correo_asignacion(asignacion)
        except Exception as e:
            messages.warning(request, f"No salió el correo de {asignacion.persona_nombre} ({e}); "
                                      f"el viaje quedó agendado igual.")
            continue
        if enviado:
            avisados.append(asignacion.persona_nombre)
        else:
            messages.warning(request, aviso)
    if avisados:
        messages.success(request, "Se avisó por correo a " + ", ".join(avisados) + ".")


class ViajeConductorView(ConductorRequiredMixin, View):
    """
    El viaje de disposición agendado, en el portal del CONDUCTOR (oct-2026):
    a dónde va, con qué vehículo, cuáles órdenes y con quién, y su única
    tarea: el preoperacional del vehículo. Como sus servicios, solo el día
    del viaje (el conductor solo ve lo de hoy).
    """
    template_name = 'gestion/viaje_conductor.html'

    def get(self, request, pk):
        from planes.models import ViajeDisposicion
        viaje = get_object_or_404(
            ViajeDisposicion.objects.select_related('vehiculo', 'dispositor'), pk=pk)
        if not viaje.asignaciones.filter(persona=request.user).exists():
            messages.error(request, "Ese viaje de disposición no es tuyo.")
            return redirect('gestion:dashboard_conductor')
        if viaje.fecha != timezone.localdate():
            messages.info(request, f"Ese viaje de disposición es del {viaje.fecha:%d/%m/%Y}: "
                                   f"ese día te aparece en tu jornada.")
            return redirect('gestion:dashboard_conductor')
        ordenes = []
        for o in viaje.ordenes.select_related('cliente').prefetch_related('recorridos__vehiculo').order_by('pk'):
            ordenes.append({'orden': o, 'placas': ', '.join(sorted(
                {r.vehiculo.placa for r in o.recorridos.all() if r.vehiculo_id}))})
        return render(request, self.template_name, {
            'viaje': viaje,
            'ordenes': ordenes,
            'companeros': [p.get_full_name() or p.username for p in viaje.personas()
                           if p.pk != request.user.pk],
            'pre': getattr(viaje, 'preoperacional', None),
        })


class AccesoAyudanteViajeView(View):
    """
    El enlace PÚBLICO (sin login) del ayudante de un viaje agendado: lo mismo
    que el de una orden (hora, observaciones y las fotos que le piden sus
    novedades), con el viaje en vez del servicio. Vence días después.
    """
    template_name = 'gestion/acceso_ayudante.html'

    def _ayudante(self, token):
        from planes.models import AyudanteViaje
        return get_object_or_404(
            AyudanteViaje.objects.select_related('viaje', 'viaje__vehiculo', 'viaje__dispositor',
                                                 'persona'), token=token)

    def get(self, request, token):
        ayudante = self._ayudante(token)
        viaje = ayudante.viaje
        por_novedad = {}
        for foto in ayudante.fotos.all():
            por_novedad.setdefault(foto.novedad, []).append(foto)
        pedidas = [{**p, 'fotos': por_novedad.get(p['codigo'], [])}
                   for p in ayudante.fotos_pedidas()]
        return render(request, self.template_name, {
            'ayudante': ayudante.persona,
            'programacion': viaje,
            'titulo_servicio': 'Disposición del',
            'cancelado': viaje.estado == 'CANCELADA',
            'hora_ayudante': viaje.hora,
            'lugar_ayudante': (viaje.dispositor.nombre if viaje.dispositor_id
                               else f"Vehículo {viaje.vehiculo.placa}"),
            'observacion': ayudante.observacion,
            'fotos_pedidas': pedidas,
            'pendientes': [p for p in pedidas if not p['fotos']],
            'vigente': ayudante.acceso_vigente,
            'fecha_limite': ayudante.fecha_limite_acceso,
        })

    def post(self, request, token):
        from planes.models import FotoAyudanteViaje
        ayudante = self._ayudante(token)
        if not ayudante.acceso_vigente:
            messages.error(request, "Este enlace ya no sirve: habla con tu coordinador.")
            return redirect('gestion:acceso_ayudante_viaje', token=token)
        novedad = request.POST.get('novedad', '')
        codigos = {f['codigo'] for f in ayudante.fotos_pedidas()}
        fotos = request.FILES.getlist('fotos')
        if novedad not in codigos:
            messages.error(request, "Esa foto no corresponde a tu viaje.")
        elif not fotos:
            messages.error(request, "Selecciona o toma la foto antes de enviarla.")
        else:
            for foto in fotos:
                FotoAyudanteViaje.objects.create(ayudante=ayudante, novedad=novedad, archivo=foto)
            messages.success(
                request,
                f"{len(fotos)} foto{'s' if len(fotos) != 1 else ''} enviada"
                f"{'s' if len(fotos) != 1 else ''}. ¡Gracias!")
        return redirect('gestion:acceso_ayudante_viaje', token=token)


class TrazabilidadDisposicionesExcelView(AdministradorRequiredMixin, View):
    """Las órdenes sin disponer en Excel, con el filtro puesto, para cruzarlas con la oficina."""
    acceso = 'disposiciones.ver'

    def get(self, request):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        filtradas, _, filtros = _filas_trazabilidad(request)
        libro = Workbook()
        hoja = libro.active
        hoja.title = 'Sin disponer'
        hoja.sheet_view.showGridLines = False

        cabeceras = ['Orden', 'Cliente', 'Fecha del servicio', 'Placa',
                     'Días sin disponer']
        hoja.append(cabeceras)
        for celda in hoja[1]:
            celda.font = Font(bold=True, color='FFFFFF', size=10)
            celda.fill = PatternFill('solid', fgColor='2C4D9E')
            celda.alignment = Alignment(horizontal='center', vertical='center',
                                        wrap_text=True)
        hoja.row_dimensions[1].height = 26
        for f in filtradas:
            hoja.append([
                f['orden'].numero_orden, f['orden'].cliente.nombre,
                f['servicio'], f['placa'], f['dias'],
            ])
        borde = Side(style='thin', color='D6DDEA')
        for n, fila in enumerate(hoja.iter_rows(min_row=2), start=2):
            for celda in fila:
                celda.border = Border(bottom=borde, left=borde, right=borde)
                celda.alignment = Alignment(vertical='center', wrap_text=True)
                if n % 2 == 0:
                    celda.fill = PatternFill('solid', fgColor='F5F8FC')
                if celda.column == 3:
                    celda.number_format = 'DD/MM/YYYY'
                    celda.alignment = Alignment(horizontal='center',
                                                vertical='center')
        for i, ancho in enumerate([9, 40, 16, 12, 16],
                                  start=1):
            hoja.column_dimensions[get_column_letter(i)].width = ancho
        hoja.freeze_panes = 'A2'
        if filtradas:
            hoja.auto_filter.ref = f"A1:L{len(filtradas) + 1}"

        flujo = BytesIO()
        libro.save(flujo)
        respuesta = HttpResponse(
            flujo.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        hoy = timezone.localdate()
        respuesta['Content-Disposition'] = (
            f'attachment; filename="disposiciones-{hoy:%Y-%m-%d}.xlsx"')
        return respuesta


def _filas_historial(request):
    """
    Una fila por REGISTRO de disposición (lo que ya se dispuso), de la más
    reciente a la más vieja: cuándo, de cuál orden, a qué gestor, por cuál vía,
    quiénes hicieron el viaje y quién lo registró. Las deshechas salen tachadas
    si se piden. Devuelve (filas, filtros).
    """
    from django.utils.dateparse import parse_date
    filtros = {
        'q': (request.GET.get('q') or '').strip(),
        'gestor': (request.GET.get('gestor') or '').strip(),
        'via': (request.GET.get('via') or '').strip(),
        'desde': (request.GET.get('desde') or '').strip(),
        'hasta': (request.GET.get('hasta') or '').strip(),
        # vigentes (lo que hoy cuenta), deshechas o todas.
        'estado': (request.GET.get('estado') or 'vigentes').strip(),
    }
    # Cartera (nov-2026): la asesora solo ve lo dispuesto de sus clientes.
    registros = (solo_cartera(DisposicionOrden.objects.all(), request.user, 'orden__cliente')
                 .select_related('orden__cliente', 'dispositor', 'registrado_por', 'deshecha_por')
                 .prefetch_related('asignaciones_plan__persona', 'orden__recorridos__vehiculo')
                 .order_by('-fecha', '-pk'))
    if filtros['estado'] not in ('vigentes', 'deshechas', 'todas'):
        filtros['estado'] = 'vigentes'
    if filtros['estado'] == 'vigentes':
        registros = registros.filter(deshecha=False)
    elif filtros['estado'] == 'deshechas':
        registros = registros.filter(deshecha=True)
    if filtros['q']:
        q = filtros['q']
        condicion = Q(orden__cliente__nombre__icontains=q)
        if q.isdigit():
            condicion |= Q(orden__numero_orden=int(q))
        registros = registros.filter(condicion)
    if filtros['gestor'].isdigit():
        registros = registros.filter(dispositor_id=int(filtros['gestor']))
    if filtros['via'] in dict(DisposicionOrden.VIA_CHOICES):
        registros = registros.filter(via=filtros['via'])
    else:
        filtros['via'] = ''
    desde = parse_date(filtros['desde'])
    hasta = parse_date(filtros['hasta'])
    if desde:
        registros = registros.filter(fecha__gte=desde)
    else:
        filtros['desde'] = ''
    if hasta:
        registros = registros.filter(fecha__lte=hasta)
    else:
        filtros['hasta'] = ''

    filas = []
    for registro in registros:
        recorridos = list(registro.orden.recorridos.all())
        filas.append({
            'registro': registro,
            'orden': registro.orden,
            'placa': ', '.join(sorted({r.vehiculo.placa for r in recorridos if r.vehiculo_id})),
            'personas': registro.personas,
            # Una deshecha solo se restaura si la orden sigue sin disponer: si
            # ya tiene otra disposición vigente, esa es la que vale.
            'restaurable': registro.deshecha and registro.orden.estado_disposicion == 'PENDIENTE',
        })
    return filas, filtros


class HistorialDisposicionesView(AdministradorRequiredMixin, View):
    """
    Historial de disposiciones (oct-2026, pedido de Santiago): todo lo que ya
    se dispuso, en una sola lista, para revisarlo y CORREGIR lo que quedó mal.
    Es el complemento del panel, que solo lista lo que se debe.

    Corregir nunca borra: cambiar el día o el gestor deja el registro viejo
    marcado como deshecho (con la razón) y crea uno nuevo «corregido a mano»,
    enlazado a la misma actividad del plan para que quitarla siga deshaciendo
    la disposición. Marcar sin disponer y restaurar una deshecha funcionan
    igual, siempre con nota: es la trazabilidad del residuo.

    SOLO administradores y superusuario (decisión de Santiago).
    """
    acceso = 'disposiciones.ver'
    acceso_escribir = 'disposiciones.editar'
    template_name = 'gestion/historial_disposiciones.html'

    def _volver(self, request):
        from django.utils.http import url_has_allowed_host_and_scheme
        volver = request.POST.get('volver') or ''
        if volver and url_has_allowed_host_and_scheme(volver, allowed_hosts={request.get_host()}):
            return volver
        return reverse('gestion:historial_disposiciones')

    @staticmethod
    def _enlazar_al_plan(viejo, nuevo):
        """El registro nuevo hereda la actividad del plan del que corrige."""
        for asignacion in viejo.asignaciones_plan.all():
            asignacion.disposiciones.add(nuevo)

    def post(self, request):
        from django.utils.dateparse import parse_date
        volver = self._volver(request)
        registro = get_object_or_404(
            solo_cartera(DisposicionOrden.objects.select_related('orden'), request.user, 'orden__cliente'),
            pk=request.POST.get('registro'))
        orden = registro.orden
        nota = (request.POST.get('nota') or '').strip()
        if not nota:
            messages.error(request, "Escribe por qué se corrige: es la trazabilidad del residuo.")
            return redirect(volver)
        quien = request.user

        if 'submit_corregir' in request.POST:
            if registro.deshecha:
                messages.error(request, "Esa disposición ya está deshecha: restáurala o registra otra.")
                return redirect(volver)
            fecha = parse_date((request.POST.get('fecha') or '').strip())
            if fecha is None:
                messages.error(request, "Elige el día de la disposición.")
                return redirect(volver)
            if fecha > timezone.localdate():
                messages.error(request, "El día de la disposición no puede ser futuro.")
                return redirect(volver)
            gestor = Dispositor.objects.filter(pk=request.POST.get('dispositor') or None,
                                               tipo='PROVEEDOR').first()
            if fecha == registro.fecha and gestor == registro.dispositor:
                messages.info(request, f"La disposición de la orden #{orden.numero_orden} "
                                       "ya tenía ese día y ese gestor: no se cambió nada.")
                return redirect(volver)
            registro.deshecha = True
            registro.deshecha_por = quien
            registro.deshecha_en = timezone.now()
            registro.deshecha_nota = f"Corregida desde el historial: {nota}"[:255]
            registro.save(update_fields=['deshecha', 'deshecha_por', 'deshecha_en', 'deshecha_nota'])
            nuevo = orden.registrar_disposicion(
                via='MANUAL', fecha=fecha, usuario=quien, dispositor=gestor,
                nota=f"Corregida desde el historial: {nota}")
            self._enlazar_al_plan(registro, nuevo)
            messages.success(request, f"Disposición de la orden #{orden.numero_orden} corregida: "
                                      f"{fecha:%d/%m/%Y}"
                                      + (f", {gestor.nombre}" if gestor else ", sin gestor") + ".")
            return redirect(volver)

        if 'submit_deshacer' in request.POST:
            if registro.deshecha:
                messages.error(request, "Esa disposición ya estaba deshecha.")
                return redirect(volver)
            orden.deshacer_disposicion(usuario=quien, nota=f"Corregida desde el historial: {nota}")
            messages.warning(request, f"La orden #{orden.numero_orden} queda SIN DISPONER.")
            return redirect(volver)

        if 'submit_restaurar' in request.POST:
            if not registro.deshecha:
                messages.error(request, "Esa disposición sigue vigente: no hay nada que restaurar.")
                return redirect(volver)
            if orden.estado_disposicion != 'PENDIENTE':
                messages.error(request, f"La orden #{orden.numero_orden} ya tiene otra disposición "
                                        "vigente: corrige esa en vez de restaurar la vieja.")
                return redirect(volver)
            nuevo = orden.registrar_disposicion(
                via='MANUAL', fecha=registro.fecha, usuario=quien, dispositor=registro.dispositor,
                nota=f"Restaurada desde el historial: {nota}")
            self._enlazar_al_plan(registro, nuevo)
            messages.success(request, f"La orden #{orden.numero_orden} vuelve a quedar DISPUESTA "
                                      f"({registro.fecha:%d/%m/%Y}).")
            return redirect(volver)

        messages.error(request, "No se reconoció la acción enviada.")
        return redirect(volver)

    def get(self, request):
        filas, filtros = _filas_historial(request)
        return render(request, self.template_name, {
            'filas': filas,
            'filtros': filtros,
            'n_vigentes': solo_cartera(DisposicionOrden.objects.filter(deshecha=False),
                                       request.user, 'orden__cliente').count(),
            'n_deshechas': solo_cartera(DisposicionOrden.objects.filter(deshecha=True),
                                        request.user, 'orden__cliente').count(),
            'n_pendientes': solo_cartera(OrdenServicio.objects.filter(estado_disposicion='PENDIENTE'),
                                         request.user).count(),
            'gestores': Dispositor.objects.filter(tipo='PROVEEDOR').order_by('nombre'),
            'vias': DisposicionOrden.VIA_CHOICES,
            'hoy': timezone.localdate(),
        })


def _fotos_ayudantes(persona=None, desde=None, hasta=None, cliente='', novedad='', usuario=None):
    """
    Las fotos que subieron los ayudantes, agrupadas por día del servicio (del
    más reciente al más viejo) y, dentro del día, por persona. Cada foto sabe
    de cuál orden, cliente y placa es, y qué novedad la exigía. Es la misma
    consulta para la hoja de vida (una persona) y para la pantalla general
    (todas), pedido de la clienta (oct-2026): antes tocaba abrir cada orden.
    """
    fotos = (FotoAyudante.objects
             .select_related('cuadrilla__programacion__cliente', 'cuadrilla__programacion__orden',
                             'cuadrilla__vehiculo', 'cuadrilla__ayudante', 'cuadrilla__ayudante2')
             .order_by('-cuadrilla__programacion__fecha', 'cuadrilla_id', 'slot', 'fecha_subida'))
    # Cartera (oct-2026): la asesora, solo lo de sus clientes.
    fotos = solo_cartera(fotos, usuario, 'cuadrilla__programacion__cliente')
    if persona is not None:
        fotos = fotos.filter(Q(slot=1, cuadrilla__ayudante=persona)
                             | Q(slot=2, cuadrilla__ayudante2=persona))
    if desde:
        fotos = fotos.filter(cuadrilla__programacion__fecha__gte=desde)
    if hasta:
        fotos = fotos.filter(cuadrilla__programacion__fecha__lte=hasta)
    if cliente:
        fotos = fotos.filter(cuadrilla__programacion__cliente__nombre__icontains=cliente)
    if novedad:
        fotos = fotos.filter(novedad=novedad)

    dias = []
    for foto in fotos:
        programacion = foto.cuadrilla.programacion
        fecha = programacion.fecha
        if not dias or dias[-1]['fecha'] != fecha:
            dias.append({'fecha': fecha, 'grupos': [], 'n': 0})
        dia = dias[-1]
        clave = (foto.cuadrilla_id, foto.slot)
        if not dia['grupos'] or dia['grupos'][-1]['clave'] != clave:
            dia['grupos'].append({
                'clave': clave,
                'persona': foto.persona,
                'persona_nombre': foto.persona_nombre,
                'orden': programacion.orden,
                'cliente': programacion.cliente,
                'placa': foto.cuadrilla.vehiculo.placa if foto.cuadrilla.vehiculo_id else '',
                'fotos': [],
            })
        dia['grupos'][-1]['fotos'].append(foto)
        dia['n'] += 1
    return dias


def _ayudantes_con_fotos():
    """Las personas que han subido alguna foto, para el desplegable de la pantalla general."""
    ids = set()
    for slot, campo in ((1, 'cuadrilla__ayudante_id'), (2, 'cuadrilla__ayudante2_id')):
        ids.update(FotoAyudante.objects.filter(slot=slot).values_list(campo, flat=True))
    ids.discard(None)
    return User.objects.filter(pk__in=ids).order_by('first_name', 'last_name', 'username')


class FotosAyudantesView(AsesorRequiredMixin, View):
    """
    Pantalla general «Fotos de ayudantes» (oct-2026, pedido de la clienta): lo
    que subieron todos los ayudantes, por día, sin abrir orden por orden. Se
    filtra por persona, fechas del servicio, cliente y novedad. Por defecto
    muestra los últimos 30 días. Gestión y asesores; Talento Humano no entra.
    """
    acceso = 'fotos.ver'
    template_name = 'gestion/fotos_ayudantes.html'

    def get(self, request):
        from django.utils.dateparse import parse_date
        hoy = timezone.localdate()
        filtros = {
            'persona': (request.GET.get('persona') or '').strip(),
            'desde': (request.GET.get('desde') or '').strip(),
            'hasta': (request.GET.get('hasta') or '').strip(),
            'cliente': (request.GET.get('cliente') or '').strip(),
            'novedad': (request.GET.get('novedad') or '').strip(),
        }
        # Sin fechas: los últimos 30 días. Con alguna puesta, se respeta tal cual.
        desde = parse_date(filtros['desde'])
        hasta = parse_date(filtros['hasta'])
        if desde is None and hasta is None and not filtros['persona'] and not filtros['cliente']:
            desde = hoy - datetime.timedelta(days=30)
        filtros['desde'] = desde.isoformat() if desde else ''
        filtros['hasta'] = hasta.isoformat() if hasta else ''
        persona = (User.objects.filter(pk=filtros['persona']).first()
                   if filtros['persona'].isdigit() else None)
        if persona is None:
            filtros['persona'] = ''
        novedades = dict(ProgramacionCuadrilla.NOVEDAD_CHOICES)
        if filtros['novedad'] not in novedades:
            filtros['novedad'] = ''
        dias = _fotos_ayudantes(persona=persona, desde=desde, hasta=hasta,
                                cliente=filtros['cliente'], novedad=filtros['novedad'],
                                usuario=request.user)
        return render(request, self.template_name, {
            'dias': dias,
            'n_fotos': sum(d['n'] for d in dias),
            'filtros': filtros,
            'ayudantes': _ayudantes_con_fotos(),
            'novedades': ProgramacionCuadrilla.NOVEDAD_CHOICES,
            'hoy': hoy,
        })


# ============================================================
#  FOTOS DE SERVICIOS (oct-2026, pedido de Santiago)
#  Como «Fotos de ayudantes», pero con el registro fotográfico de las
#  órdenes: todo lo que se subió de los servicios, por día, sin abrir
#  orden por orden.
# ============================================================

_EXT_IMAGEN = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.heic', '.heif')


def _fotos_servicios(desde=None, hasta=None, cliente='', orden='', persona=None, punto='', usuario=None):
    """
    Las fotos del registro fotográfico, agrupadas por día del servicio (del
    más reciente al más viejo) y, dentro del día, por orden. El día es el de
    la programación que originó la orden; si la orden es manual, el día en
    que se subió la foto. Cada grupo sabe su cliente y sus placas.
    """
    from django.db.models.functions import Coalesce, TruncDate
    fotos = (FotoRegistro.objects
             .select_related('orden__cliente', 'punto', 'subido_por')
             .annotate(dia=Coalesce('orden__programacion_origen__fecha', TruncDate('subido_en')))
             .order_by('-dia', '-orden_id', 'punto__nombre', 'subido_en', 'pk'))
    fotos = solo_cartera(fotos, usuario, 'orden__cliente')   # cartera (oct-2026)
    if desde:
        fotos = fotos.filter(dia__gte=desde)
    if hasta:
        fotos = fotos.filter(dia__lte=hasta)
    if cliente:
        fotos = fotos.filter(orden__cliente__nombre__icontains=cliente)
    if orden:
        fotos = fotos.filter(orden_id=orden)
    if persona is not None:
        fotos = fotos.filter(subido_por=persona)
    if punto:
        fotos = fotos.filter(punto__nombre__icontains=punto)

    fotos = list(fotos)
    # Las placas de cada orden, de una sola consulta.
    placas = {}
    for orden_id, placa in (Recorrido.objects.filter(orden_id__in={f.orden_id for f in fotos})
                            .order_by('fecha_recorrido', 'pk')
                            .values_list('orden_id', 'vehiculo__placa')):
        if placa and placa not in placas.setdefault(orden_id, []):
            placas[orden_id].append(placa)

    dias = []
    for foto in fotos:
        foto.es_imagen = foto.archivo.name.lower().endswith(_EXT_IMAGEN)
        # Quién la subió, ya en texto: las fotos viejas no lo tienen (None), y
        # la plantilla no puede pedirle `.username` a None en un filtro.
        quien = foto.subido_por
        foto.quien = (quien.get_full_name() or quien.username) if quien else ''
        if not dias or dias[-1]['fecha'] != foto.dia:
            dias.append({'fecha': foto.dia, 'grupos': [], 'n': 0})
        dia = dias[-1]
        if not dia['grupos'] or dia['grupos'][-1]['orden'].pk != foto.orden_id:
            dia['grupos'].append({'orden': foto.orden, 'cliente': foto.orden.cliente,
                                  'placas': placas.get(foto.orden_id, []), 'fotos': []})
        dia['grupos'][-1]['fotos'].append(foto)
        dia['n'] += 1
    return dias


class FotosServiciosView(AsesorRequiredMixin, View):
    """
    Pantalla general «Fotos de servicios» (oct-2026, pedido de Santiago): el
    registro fotográfico de todas las órdenes, por día, sin abrir orden por
    orden. Se filtra por fechas del servicio, cliente, número de orden, punto
    y quién subió la foto. Por defecto muestra los últimos 30 días. Gestión y
    asesores, igual que «Fotos de ayudantes».
    """
    acceso = 'fotos_servicios.ver'
    template_name = 'gestion/fotos_servicios.html'

    def get(self, request):
        from django.utils.dateparse import parse_date
        hoy = timezone.localdate()
        filtros = {
            'desde': (request.GET.get('desde') or '').strip(),
            'hasta': (request.GET.get('hasta') or '').strip(),
            'cliente': (request.GET.get('cliente') or '').strip(),
            'orden': (request.GET.get('orden') or '').strip().lstrip('#'),
            'persona': (request.GET.get('persona') or '').strip(),
            'punto': (request.GET.get('punto') or '').strip(),
        }
        if not filtros['orden'].isdigit():
            filtros['orden'] = ''
        desde = parse_date(filtros['desde'])
        hasta = parse_date(filtros['hasta'])
        # Sin fechas ni búsqueda puntual: los últimos 30 días.
        if (desde is None and hasta is None and not filtros['cliente']
                and not filtros['orden'] and not filtros['punto']):
            desde = hoy - datetime.timedelta(days=30)
        filtros['desde'] = desde.isoformat() if desde else ''
        filtros['hasta'] = hasta.isoformat() if hasta else ''
        persona = (User.objects.filter(pk=filtros['persona']).first()
                   if filtros['persona'].isdigit() else None)
        if persona is None:
            filtros['persona'] = ''
        dias = _fotos_servicios(desde=desde, hasta=hasta, cliente=filtros['cliente'],
                                orden=filtros['orden'], persona=persona, punto=filtros['punto'],
                                usuario=request.user)
        quienes = User.objects.filter(
            pk__in=FotoRegistro.objects.exclude(subido_por=None).values('subido_por')
        ).order_by('first_name', 'last_name', 'username')
        return render(request, self.template_name, {
            'dias': dias,
            'n_fotos': sum(d['n'] for d in dias),
            'n_ordenes': sum(len(d['grupos']) for d in dias),
            'filtros': filtros,
            'quienes': quienes,
            'hoy': hoy,
        })


class EditarCuentaPersonaView(PersonalRequiredMixin, View):
    """Edita la cuenta (usuario, nombre, correo, rol, estado) y el perfil de datos."""
    acceso = 'personal.editar'
    template_name = 'gestion/form_persona.html'

    def get(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        frenar = _protege_superusuario(request, persona) or _protege_gestion(request, persona)
        if frenar is not None:
            return frenar
        sin_acceso = _persona_sin_acceso(persona)
        FormClass = PersonaSinAccesoForm if sin_acceso else ActualizarUsuarioForm
        return render(request, self.template_name, {
            'form': FormClass(instance=persona, autor=request.user),
            'perfil_form': PerfilPersonaForm(instance=_perfil_de(persona)),
            'persona': persona,
            'crear': False,
            'sin_acceso': sin_acceso,
            'grupos_sin_acceso_ids': json.dumps(_ids_grupos_sin_acceso()),
        })

    def post(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        frenar = _protege_superusuario(request, persona) or _protege_gestion(request, persona)
        if frenar is not None:
            return frenar
        grupo = _grupo_de_post(request)
        sin_acceso = _grupo_es_sin_acceso(grupo)
        FormClass = PersonaSinAccesoForm if sin_acceso else ActualizarUsuarioForm

        datos = request.POST.copy()
        # Al pasar de un rol sin acceso a uno con acceso, el formulario mostrado
        # no traía usuario ni estado: se reutiliza el identificador existente y
        # se activa la cuenta (la contraseña se define aparte).
        daba_acceso_nuevo = not sin_acceso and _persona_sin_acceso(persona)
        if daba_acceso_nuevo:
            datos.setdefault('username', persona.username)
            datos['is_active'] = 'on'

        form = FormClass(datos, instance=persona, autor=request.user)
        perfil_form = PerfilPersonaForm(request.POST, request.FILES, instance=_perfil_de(persona))
        if form.is_valid() and perfil_form.is_valid():
            usuario = form.save()
            usuario.groups.clear()
            usuario.groups.add(form.cleaned_data['grupo'])
            perfil_form.save()
            messages.success(request, "Datos de la persona actualizados.")
            if daba_acceso_nuevo:
                messages.info(
                    request,
                    f"Esta persona ahora tiene acceso al sistema con el usuario "
                    f"«{usuario.username}». Asígnale una contraseña para que pueda entrar."
                )
            return redirect('gestion:ficha_persona', pk=usuario.pk)
        return render(request, self.template_name, {
            'form': form, 'perfil_form': perfil_form, 'persona': persona, 'crear': False,
            'sin_acceso': sin_acceso,
            'grupos_sin_acceso_ids': json.dumps(_ids_grupos_sin_acceso()),
        })


class CambiarPasswordPersonaView(PersonalRequiredMixin, View):
    """Cambia la contraseña de acceso de una persona (no aplica a los ayudantes)."""
    acceso = 'personal.editar'
    template_name = 'gestion/cambiar_password.html'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            persona = get_object_or_404(User, pk=kwargs.get('pk'))
            frenar = _protege_superusuario(request, persona) or _protege_gestion(request, persona)
            if frenar is not None:
                return frenar
            if _persona_sin_acceso(persona):
                messages.info(
                    request,
                    "Los ayudantes no acceden al sistema, así que no tienen contraseña. "
                    "Cambia su rol si necesitas darle acceso."
                )
                return redirect('gestion:ficha_persona', pk=persona.pk)
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        return render(request, self.template_name, {'form': self._form(persona), 'persona': persona})

    def post(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        form = self._form(persona, request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Contraseña actualizada.")
            return redirect('gestion:ficha_persona', pk=persona.pk)
        return render(request, self.template_name, {'form': form, 'persona': persona})

    def _form(self, persona, data=None):
        form = SetPasswordForm(persona, data)
        for field in form.fields.values():
            field.widget.attrs['class'] = 'form-control'
        return form


class HistorialSeguridadSocialView(PersonalRequiredMixin, View):
    """
    Historial completo de la seguridad social de una persona. Cada carga lleva su
    vigencia (fecha de vencimiento) puesta a mano: está vigente mientras no venza,
    y las vencidas quedan aquí como soporte histórico.
    """
    acceso = 'personal.ver'
    acceso_escribir = 'personal.editar'
    template_name = 'gestion/historial_seguridad_social.html'
    REGISTROS_POR_PAGINA = 12

    def _context(self, persona, pagina=None):
        documentos = list(
            persona.documentos_personales.filter(
                tipo__in=DocumentoPersonal.TIPOS_COBERTURA)
            .order_by('-fecha_vencimiento', '-fecha_subida')
        )
        # El resumen (al día / total) se calcula sobre TODO el historial; la
        # tabla muestra solo la página pedida.
        page_obj = Paginator(documentos, self.REGISTROS_POR_PAGINA).get_page(pagina)
        registros = [{
            'doc': documento,
            'vigente': documento.vigente,
        } for documento in page_obj.object_list]

        return {
            'persona': persona,
            'perfil': _perfil_de(persona),
            'registros': registros,
            'al_dia': any(d.vigente for d in documentos),
            'total': len(documentos),
            'dias_alerta': DocumentoPersonal.DIAS_ALERTA_VENCIMIENTO,
            'page_obj': page_obj,
            'pagina_rango': rango_de_paginas(page_obj),
        }

    def get(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        contexto = self._context(persona, request.GET.get('page'))
        # Casillas por tipo (nov-2026): la seguridad social y la ARL, cada una con la suya.
        contexto['puede_ver'] = {t: puede_ver_documento(request.user, t) for t in DocumentoPersonal.TIPOS_COBERTURA}
        return render(request, self.template_name, contexto)

    def post(self, request, pk):
        """Carga una seguridad social (con su vigencia) desde el historial."""
        persona = get_object_or_404(User, pk=pk)
        frenar = _protege_superusuario(request, persona) or _protege_gestion(request, persona)
        if frenar is not None:
            return frenar
        if not puede_ver_documento(request.user, request.POST.get('tipo') or 'SEGURIDAD_SOCIAL'):
            messages.error(request, "No tienes permiso para la seguridad social del personal.")
            return redirect('gestion:historial_seguridad_social', pk=pk)
        datos = request.POST.copy()
        # Desde el historial se carga la seguridad social; la ARL se sube desde
        # su propia casilla del expediente.
        datos.setdefault('tipo', 'SEGURIDAD_SOCIAL')
        if datos['tipo'] not in DocumentoPersonal.TIPOS_COBERTURA:
            datos['tipo'] = 'SEGURIDAD_SOCIAL'
        form = DocumentoPersonalForm(datos, request.FILES)
        if form.is_valid():
            documento = form.save(commit=False)
            documento.usuario = persona
            documento.save()
            messages.success(
                request,
                f"Seguridad social cargada (vigente hasta "
                f"{documento.fecha_vencimiento.strftime('%d/%m/%Y')})."
            )
        else:
            messages.error(request, "No se pudo cargar: revisa el archivo y la vigencia.")
        return redirect('gestion:historial_seguridad_social', pk=pk)


class ActualizarVigenciaDocumentoView(PersonalRequiredMixin, View):
    """
    Fija o edita la vigencia (fecha de vencimiento) de un documento del
    expediente desde el pop-up de la ficha. Solo POST.
    """
    acceso = 'personal.editar'
    def post(self, request, pk):
        documento = get_object_or_404(DocumentoPersonal, pk=pk)
        if not puede_ver_documento(request.user, documento.tipo):
            messages.error(request, "No tienes permiso para los documentos de ese tipo.")
            return redirect('gestion:ficha_persona', pk=documento.usuario_id)
        frenar = (_protege_superusuario(request, documento.usuario)
                  or _protege_gestion(request, documento.usuario))
        if frenar is not None:
            return frenar
        fecha = request.POST.get('fecha_vencimiento', '').strip()

        if not fecha:
            # Vaciar el campo = el documento queda sin vigencia registrada.
            documento.fecha_vencimiento = None
            documento.save(update_fields=['fecha_vencimiento'])
            messages.success(request, "Vigencia eliminada del documento.")
            return redirect('gestion:ficha_persona', pk=documento.usuario_id)

        try:
            documento.fecha_vencimiento = datetime.datetime.strptime(fecha, '%Y-%m-%d').date()
        except ValueError:
            messages.error(request, "La fecha de vigencia no es válida.")
            return redirect('gestion:ficha_persona', pk=documento.usuario_id)

        documento.save(update_fields=['fecha_vencimiento'])
        messages.success(
            request,
            f"Vigencia registrada: vence el {documento.fecha_vencimiento.strftime('%d/%m/%Y')}."
        )
        return redirect('gestion:ficha_persona', pk=documento.usuario_id)


def _fecha_retiro_del_post(request):
    """
    La fecha de retiro que mandó el formulario: (fecha, None) o (None, error).
    Hoy o un día pasado, nunca futuro (retirar quita el acceso desde ya). Sin
    fecha, la de hoy.
    """
    from django.utils.dateparse import parse_date
    hoy = timezone.localdate()
    crudo = (request.POST.get('fecha_retiro') or '').strip()
    try:
        fecha = parse_date(crudo) if crudo else hoy
    except ValueError:
        fecha = None
    if fecha is None:
        return None, "La fecha de retiro no es válida."
    if fecha > hoy:
        return None, ("La fecha de retiro no puede ser futura: retirar le quita "
                      "el acceso desde ya.")
    return fecha, None


class CambiarEstadoPersonaView(PersonalRequiredMixin, View):
    """
    Retira o reactiva a una persona (solo POST). Al retirar, deja de aparecer en
    las asignaciones (programación, recorridos, planificación) y se le bloquea el
    acceso; su ficha y expediente se conservan para trazabilidad. Al reactivar, se
    restaura el acceso salvo que sea un rol sin acceso (ayudante).

    La fecha de retiro la elige quien retira (oct-2026): puede ser hoy o un
    día pasado, nunca futuro (retirar bloquea el acceso desde ya). Sin fecha
    se toma la de hoy.
    """
    acceso = 'personal.editar'
    def post(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        frenar = _protege_superusuario(request, persona) or _protege_gestion(request, persona)
        if frenar is not None:
            return frenar
        perfil = _perfil_de(persona)
        if perfil.retirado:
            perfil.retirado = False
            perfil.fecha_retiro = None
            perfil.save(update_fields=['retirado', 'fecha_retiro'])
            if not _persona_sin_acceso(persona):
                persona.is_active = True
                persona.save(update_fields=['is_active'])
            messages.success(request, "Persona reactivada. Vuelve a estar disponible para asignaciones.")
        else:
            fecha, error = _fecha_retiro_del_post(request)
            if error:
                messages.error(request, error)
                return redirect('gestion:ficha_persona', pk=pk)
            perfil.retirado = True
            perfil.fecha_retiro = fecha
            perfil.save(update_fields=['retirado', 'fecha_retiro'])
            persona.is_active = False
            persona.save(update_fields=['is_active'])
            messages.success(
                request,
                "Persona marcada como retirada. Ya no aparece en las asignaciones; "
                "su expediente se conserva para trazabilidad."
            )
        return redirect('gestion:ficha_persona', pk=pk)


class CambiarFechaRetiroView(AdministradorRequiredMixin, View):
    """
    Corrige la fecha de retiro de alguien que YA está retirado, sin
    reactivarlo (solo POST). Solo administradores (pedido del usuario,
    oct-2026); mismas reglas de fecha que al retirar.
    """
    acceso = 'personal.centro_control'
    def post(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        frenar = _protege_superusuario(request, persona)
        if frenar is not None:
            return frenar
        perfil = _perfil_de(persona)
        if not perfil.retirado:
            messages.error(request, "Esta persona no está retirada.")
            return redirect('gestion:ficha_persona', pk=pk)
        fecha, error = _fecha_retiro_del_post(request)
        if error:
            messages.error(request, error)
        else:
            perfil.fecha_retiro = fecha
            perfil.save(update_fields=['fecha_retiro'])
            messages.success(request, f"Fecha de retiro cambiada al {fecha:%d/%m/%Y}.")
        return redirect('gestion:ficha_persona', pk=pk)


class GestionarAccesosView(AdministradorRequiredMixin, View):
    """
    «Gestionar accesos» de un ASESOR (nov-2026, pedido de Santiago): las
    casillas de lo que puede y no puede hacer, por módulo (gestion/accesos.py).
    Solo administradores y superadministradores; solo para personas del rol
    Asesores que no sean administradores (a los administradores las casillas
    no les aplican: lo hacen todo).
    """
    template_name = 'gestion/accesos_persona.html'

    def _persona(self, request, pk):
        persona = get_object_or_404(User, pk=pk)
        if es_administrador(persona) or not es_asesor(persona):
            messages.error(request, "Los accesos por casillas son solo para el rol Asesores. "
                                    "A los administradores no se les recorta nada.")
            return None
        return persona

    def get(self, request, pk):
        from .accesos import BASE, MODULOS
        from .models import AccesosAsesor
        persona = self._persona(request, pk)
        if persona is None:
            return redirect('gestion:ficha_persona', pk=pk)
        registro = AccesosAsesor.objects.filter(usuario=persona).select_related('actualizado_por').first()
        marcadas = set(registro.claves) if registro else BASE
        modulos = [{
            **m,
            'acciones': [{
                'sufijo': sufijo, 'clave': f"{m['clave']}.{sufijo}", 'nombre': nombre,
                'descripcion': descripcion, 'marcada': f"{m['clave']}.{sufijo}" in marcadas,
            } for sufijo, nombre, descripcion, _base in m['acciones']],
        } for m in MODULOS]
        from .accesos import TIPOS_DOCUMENTO_PERSONAL
        tipos_documento = [{'clave': f'personal.documento_{t}', 'nombre': n,
                            'marcada': f'personal.documento_{t}' in marcadas} for t, n in TIPOS_DOCUMENTO_PERSONAL]
        return render(request, self.template_name, {
            'persona': persona, 'registro': registro, 'modulos': modulos,
            'base_json': json.dumps(sorted(BASE)),
            'tipos_documento': tipos_documento,
            'n_tipos_marcados': sum(1 for t in tipos_documento if t['marcada']),
            **self._documentacion(marcadas),
            **self._proveedores(marcadas),
            **self._vehiculos(marcadas),
        })

    @staticmethod
    def _vehiculos(marcadas):
        """Las casillas del popup de vehículos (nov-2026): la flota de HOY y sus tres papeles."""
        from .accesos import TIPOS_DOCUMENTO_VEHICULO, clave_vehiculo
        vehs = []
        for v in Vehiculo.objects.order_by('placa'):
            docs = [{'clave': clave_vehiculo(v.pk, t), 'nombre': n, 'cargado': bool(getattr(v, campo)),
                     'marcada': clave_vehiculo(v.pk, t) in marcadas} for t, n, campo in TIPOS_DOCUMENTO_VEHICULO]
            vehs.append({'pk': v.pk, 'clave': clave_vehiculo(v.pk), 'placa': v.placa,
                         'detalle': f"{v.marca} {v.modelo}".strip(), 'estado': '' if v.estado == 'OPERATIVO' else v.get_estado_display(),
                         'marcada': clave_vehiculo(v.pk) in marcadas, 'docs': docs})
        return {'vehs': vehs, 'n_vehs_marcados': sum(1 for x in vehs if x['marcada'])}

    @staticmethod
    def _proveedores(marcadas):
        """
        Las casillas del popup de proveedores de disposición final (nov-2026):
        cada proveedor que exista HOY y, de cada uno, sus tipos de documento,
        con lo que tiene cargado.
        """
        from .accesos import TIPOS_DOCUMENTO_PROVEEDOR, clave_proveedor
        provs = []
        for d in Dispositor.objects.filter(tipo='PROVEEDOR').prefetch_related('documentos').order_by('-activo', 'nombre'):
            cargados = {doc.tipo for doc in d.documentos.all()}
            docs = [{'clave': clave_proveedor(d.pk, t), 'nombre': n, 'cargado': t in cargados,
                     'marcada': clave_proveedor(d.pk, t) in marcadas} for t, n in TIPOS_DOCUMENTO_PROVEEDOR]
            provs.append({'pk': d.pk, 'clave': clave_proveedor(d.pk), 'nombre': d.nombre, 'activo': d.activo,
                          'marcada': clave_proveedor(d.pk) in marcadas, 'docs': docs,
                          'n_docs_marcados': sum(1 for x in docs if x['marcada']), 'n_cargados': len(cargados)})
        return {'provs': provs, 'n_provs_marcados': sum(1 for x in provs if x['marcada'])}

    @staticmethod
    def _documentacion(marcadas):
        """
        Las casillas del popup de Documentación (nov-2026): el expediente fijo
        y cada documentación adicional que esté cargada HOY (se lee de la base
        en cada visita: lo que se sube aparece, lo que se elimina se va).
        """
        from .accesos import TIPOS_DOCUMENTACION, clave_documento_interno
        from .models import DocumentoInterno
        docs = list(DocumentoInterno.objects.order_by('-fecha_subida'))
        por_tipo = {}
        for d in docs:
            por_tipo.setdefault(d.tipo, []).append(d)
        fijos = []
        for tipo, nombre in TIPOS_DOCUMENTACION:
            cargados = por_tipo.get(tipo, [])
            if tipo == DocumentoInterno.TIPO_MULTIPLE:
                estado = (f"{len(cargados)} cuenta{'s' if len(cargados) != 1 else ''}" if cargados
                          else 'Sin cargar')
            else:
                estado = f"Cargado el {cargados[0].fecha_subida:%d/%m/%Y}" if cargados else 'Sin cargar'
            clave = f'documentacion.doc_{tipo}'
            fijos.append({'clave': clave, 'nombre': nombre, 'estado': estado,
                          'cargado': bool(cargados), 'marcada': clave in marcadas})
        adicionales, vistas = [], set()
        for d in sorted(por_tipo.get(DocumentoInterno.TIPO_ADICIONAL, []), key=lambda d: d.descripcion.lower()):
            clave = clave_documento_interno(d)
            if clave in vistas:
                continue
            vistas.add(clave)
            adicionales.append({'clave': clave, 'nombre': d.descripcion or 'Sin nombre',
                                'estado': f"Cargado el {d.fecha_subida:%d/%m/%Y}", 'cargado': True,
                                'marcada': clave in marcadas})
        return {'docs_fijos': fijos, 'docs_adicionales': adicionales,
                'n_docs': len(fijos) + len(adicionales),
                'n_docs_marcados': sum(1 for x in fijos + adicionales if x['marcada'])}

    def post(self, request, pk):
        from .accesos import normalizar
        from .models import AccesosAsesor
        persona = self._persona(request, pk)
        if persona is None:
            return redirect('gestion:ficha_persona', pk=pk)
        claves = sorted(normalizar(request.POST.getlist('claves')))
        AccesosAsesor.objects.update_or_create(
            usuario=persona, defaults={'claves': claves, 'actualizado_por': request.user})
        messages.success(request, f"Accesos de {persona.get_full_name() or persona.username} guardados: "
                                  f"{len(claves)} marcados.")
        return redirect('gestion:ficha_persona', pk=persona.pk)


class EliminarDocumentoPersonalView(PersonalRequiredMixin, View):
    """Elimina un documento del expediente (solo POST)."""
    acceso = 'personal.editar'
    def post(self, request, pk):
        documento = get_object_or_404(DocumentoPersonal, pk=pk)
        frenar = (_protege_superusuario(request, documento.usuario)
                  or _protege_gestion(request, documento.usuario))
        if frenar is not None:
            return frenar
        if not puede_ver_documento(request.user, documento.tipo):
            messages.error(request, "No tienes permiso para los documentos de ese tipo.")
            return redirect('gestion:ficha_persona', pk=documento.usuario_id)
        usuario_pk = documento.usuario_id
        # Al borrar desde el historial de seguridad social se vuelve allí.
        volver_a_historial = request.POST.get('origen') == 'seguridad_social'
        documento.delete()
        messages.success(request, "Documento eliminado del expediente.")
        if volver_a_historial:
            return redirect('gestion:historial_seguridad_social', pk=usuario_pk)
        return redirect('gestion:ficha_persona', pk=usuario_pk)

# ============================================================
#  DOCUMENTACIÓN INTERNA DE SOLMED
#  Panel con los documentos de la propia empresa (RUT, cámara, certificaciones,
#  etc.), a la mano para las áreas. Gestionado por asesores y superusuarios.
# ============================================================
class DocumentacionSolmedView(AsesorRequiredMixin, View):
    acceso = 'documentacion.ver'
    acceso_escribir = 'documentacion.editar'
    template_name = 'gestion/documentacion.html'

    @staticmethod
    def _detalle(documento):
        """Lo que la fila del índice muestra de cada archivo, sin tocar el storage."""
        # OJO: nada de consultar el TAMAÑO. En S3 cada `.size` es una petición
        # de red, y esta pantalla lista todo el expediente de una.
        nombre = os.path.basename(documento.archivo.name or '')
        extension = os.path.splitext(nombre)[1].lstrip('.').upper()
        dias = (timezone.localdate() - documento.fecha_subida.date()).days
        if dias <= 0:
            antiguedad = 'cargado hoy'
        elif dias == 1:
            antiguedad = 'cargado ayer'
        elif dias < 31:
            antiguedad = f'cargado hace {dias} días'
        elif dias < 365:
            meses = dias // 30
            antiguedad = f'cargado hace {meses} mes{"es" if meses != 1 else ""}'
        else:
            anios = dias // 365
            antiguedad = f'cargado hace {anios} año{"s" if anios != 1 else ""}'
        documento.extension = extension or 'archivo'
        documento.antiguedad = antiguedad
        return documento

    def _context(self, request):
        from .accesos import clave_documento_interno
        from .models import DocumentoInterno
        docs = [self._detalle(d) for d in DocumentoInterno.objects.all()]
        # Nov-2026: lo que el asesor no tiene marcado se ve, pero no se abre.
        for d in docs:
            d.puede_abrir = puede_ver_documento_interno(request.user, d)
        por_tipo = {}
        for d in docs:
            por_tipo.setdefault(d.tipo, []).append(d)
        # Una fila del índice por tipo fijo, en el orden de las opciones del
        # modelo. La documentación ADICIONAL (nombre libre) va en su propio
        # bloque, porque no forma parte del expediente obligatorio.
        secciones = []
        for tipo, label in DocumentoInterno.TIPO_CHOICES:
            if tipo == DocumentoInterno.TIPO_ADICIONAL:
                continue
            cargados = por_tipo.get(tipo, [])
            secciones.append({
                'tipo': tipo,
                'label': label,
                'docs': cargados,
                'con_fecha': tipo in DocumentoInterno.TIPOS_CON_FECHA,
                'es_bancaria': tipo == DocumentoInterno.TIPO_MULTIPLE,
                'multiple': tipo == DocumentoInterno.TIPO_MULTIPLE,
                'completo': bool(cargados),
                'puede_abrir': puede_ver_documento_interno(
                    request.user, DocumentoInterno(tipo=tipo)),
            })
        adicionales = sorted(por_tipo.get(DocumentoInterno.TIPO_ADICIONAL, []),
                             key=lambda d: d.descripcion.lower())

        # Estado del expediente: la pregunta que trae a esta pantalla es
        # "¿qué papel de la empresa me falta?". Se nombran los que faltan, pero
        # solo mientras sean pocos: con el expediente vacío, enumerarlos todos
        # repetiría la lista de abajo en vez de decir por dónde empezar.
        faltan = [s for s in secciones if not s['completo']]
        MAX_NOMBRADOS = 4
        return {
            'secciones': secciones,
            'adicionales': adicionales,
            'entidades_bancarias': DocumentoInterno.ENTIDADES_BANCARIAS,
            'resumen': {
                'total': len(secciones),
                'completos': len(secciones) - len(faltan),
                'faltan': faltan,
                'faltan_nombrados': faltan[:MAX_NOMBRADOS],
                'faltan_resto': max(len(faltan) - MAX_NOMBRADOS, 0),
                'vacio': not any(s['completo'] for s in secciones),
            },
        }

    def get(self, request):
        return render(request, self.template_name, self._context(request))

    def post(self, request):
        from .forms import DocumentoInternoForm
        from .models import DocumentoInterno
        form = DocumentoInternoForm(request.POST, request.FILES)
        if not form.is_valid():
            errores = "; ".join(
                f"{form.fields.get(c).label or c}: {e[0]}" for c, e in form.errors.items()
            )
            messages.error(request, f"No se pudo cargar el documento. {errores}")
            return redirect('gestion:documentacion')

        # De cada documento hay UNO vigente: el nuevo REEMPLAZA al anterior.
        # La certificación bancaria reemplaza por cuenta/banco y la
        # documentación adicional por su nombre; el resto, por el tipo.
        nuevo = form.save(commit=False)
        # Nov-2026: un documento que el asesor no puede abrir tampoco lo
        # reemplaza. Una adicional NUEVA sí la puede subir, y queda marcada
        # para quien la subió (si no, la perdería de vista al instante).
        from .accesos import clave_documento_interno, es_asesor as _es_asesor, es_administrador as _es_admin
        clave = clave_documento_interno(nuevo)
        nueva_adicional = (nuevo.tipo == DocumentoInterno.TIPO_ADICIONAL and not any(
            clave_documento_interno(d) == clave
            for d in DocumentoInterno.objects.filter(tipo=DocumentoInterno.TIPO_ADICIONAL)))
        if not nueva_adicional and not puede_ver_documento_interno(request.user, nuevo):
            messages.error(request, "No tienes permiso para ese documento: pídele a un administrador que te lo marque.")
            return redirect('gestion:documentacion')
        if nueva_adicional and _es_asesor(request.user) and not _es_admin(request.user):
            from .accesos import BASE, normalizar
            from .models import AccesosAsesor
            registro = AccesosAsesor.objects.filter(usuario=request.user).first()
            claves = set(registro.claves) if registro else set(BASE)
            claves.add(clave)
            AccesosAsesor.objects.update_or_create(usuario=request.user,
                                                   defaults={'claves': sorted(normalizar(claves))})
        if nuevo.tipo == DocumentoInterno.TIPO_MULTIPLE:
            anteriores = DocumentoInterno.objects.filter(
                tipo=nuevo.tipo, entidad__iexact=(nuevo.entidad or '').strip())
        elif nuevo.tipo == DocumentoInterno.TIPO_ADICIONAL:
            anteriores = DocumentoInterno.objects.filter(
                tipo=nuevo.tipo, descripcion__iexact=(nuevo.descripcion or '').strip())
        else:
            anteriores = DocumentoInterno.objects.filter(tipo=nuevo.tipo)
        reemplazados = anteriores.count()
        anteriores.delete()
        nuevo.save()
        messages.success(
            request,
            "Documento cargado: reemplazó al que estaba." if reemplazados
            else "Documento cargado."
        )
        return redirect('gestion:documentacion')


class EliminarDocumentoInternoView(AsesorRequiredMixin, View):
    """Elimina un documento interno de SOLMED (solo POST)."""
    acceso = 'documentacion.editar'
    def post(self, request, pk):
        from .models import DocumentoInterno
        from .accesos import clave_documento_interno, es_clave_adicional
        from .models import AccesosAsesor
        documento = get_object_or_404(DocumentoInterno, pk=pk)
        if not puede_ver_documento_interno(request.user, documento):
            messages.error(request, "No tienes permiso para ese documento.")
            return redirect('gestion:documentacion')
        clave = clave_documento_interno(documento)
        documento.delete()
        # Una adicional eliminada se desmarca de todos: si mañana se sube otra
        # con el mismo nombre, nace oculta como cualquier adicional nueva.
        quedan = any(clave_documento_interno(d) == clave
                     for d in DocumentoInterno.objects.filter(tipo=DocumentoInterno.TIPO_ADICIONAL))
        if es_clave_adicional(clave) and not quedan:
            for registro in AccesosAsesor.objects.all():
                if clave not in (registro.claves or []):
                    continue
                registro.claves = [c for c in registro.claves if c != clave]
                registro.save(update_fields=['claves'])
        messages.success(request, "Documento eliminado.")
        return redirect('gestion:documentacion')


# ============================================================
#  PROVEEDORES DE DISPOSICIÓN FINAL (Dispositor, tipo PROVEEDOR)
#  Panel propio para darlos de alta y llevar el expediente documental de
#  cada uno (RUT, cámara, cédula del representante, certificación bancaria
#  y documentos ambientales). Los destinos INTERNOS (trasiegos, dejar
#  cargado) se siembran por migración y siguen siendo cosa del admin.
#  Gestionado por asesores y superusuarios.
# ============================================================
from .models import Dispositor, DocumentoDispositor
from .forms import DispositorForm, DocumentoDispositorForm


class ListaDispositoresView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'proveedores.ver'
    model = Dispositor
    template_name = 'gestion/lista_dispositores.html'
    context_object_name = 'dispositores'

    def get_queryset(self):
        # Solo los proveedores externos; los inactivos van al final. Nov-2026:
        # el asesor ve solo los que tiene marcados en «Gestionar accesos».
        return proveedores_visibles(self.request.user, (
            Dispositor.objects.filter(tipo='PROVEEDOR')
            .prefetch_related('documentos')
            .order_by('-activo', 'nombre')
        ))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Documentos únicos que le faltan a cada proveedor (para el aviso del listado).
        tipos = [t for t, _ in DocumentoDispositor.TIPO_CHOICES]
        etiquetas = dict(DocumentoDispositor.TIPO_CHOICES)
        for d in context['dispositores']:
            cargados = {doc.tipo for doc in d.documentos.all()}
            d.docs_faltan = [etiquetas[t] for t in tipos if t not in cargados]
            d.docs_cargados = len(cargados)
            d.docs_total = len(tipos)
        return context


def _marcar_para_quien_lo_crea(user, pk, claves_nuevas=None):
    """
    Nov-2026: un proveedor nuevo nace oculto para las asesoras, salvo para la
    que lo crea (si no, lo perdería de vista al instante): a ella se le marca
    con todos sus documentos.
    """
    from .accesos import BASE, claves_de_un_proveedor, es_administrador, normalizar
    from .models import AccesosAsesor
    if es_administrador(user) or not es_asesor(user):
        return
    registro = AccesosAsesor.objects.filter(usuario=user).first()
    claves = set(registro.claves) if registro else set(BASE)
    claves |= claves_nuevas if claves_nuevas is not None else claves_de_un_proveedor(pk)
    AccesosAsesor.objects.update_or_create(usuario=user, defaults={'claves': sorted(normalizar(claves))})
    user._accesos = None


class CrearDispositorView(AsesorRequiredMixin, CreateView):
    acceso = 'proveedores.editar'
    model = Dispositor
    form_class = DispositorForm
    template_name = 'gestion/form_dispositor.html'

    def form_valid(self, form):
        # El panel solo crea proveedores externos.
        form.instance.tipo = 'PROVEEDOR'
        self.object = form.save()
        _marcar_para_quien_lo_crea(self.request.user, self.object.pk)
        messages.success(
            self.request,
            "Proveedor creado. Ahora puedes cargar los documentos de su expediente."
        )
        return HttpResponseRedirect(reverse('gestion:ficha_dispositor', kwargs={'pk': self.object.pk}))


class ActualizarDispositorView(AsesorRequiredMixin, UpdateView):
    acceso = 'proveedores.editar'
    model = Dispositor
    form_class = DispositorForm
    template_name = 'gestion/form_dispositor.html'
    queryset = Dispositor.objects.filter(tipo='PROVEEDOR')

    def get_queryset(self):
        return proveedores_visibles(self.request.user, super().get_queryset())

    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, "Proveedor actualizado.")
        return HttpResponseRedirect(reverse('gestion:ficha_dispositor', kwargs={'pk': self.object.pk}))


class FichaDispositorView(AsesorRequiredMixin, View):
    """
    Expediente documental del proveedor: una tarjeta por tipo de documento
    (RUT, cámara, cédula del representante, certificación bancaria) y los
    documentos ambientales, que admiten varios.
    """
    acceso = 'proveedores.ver'
    template_name = 'gestion/ficha_dispositor.html'

    def _context(self, dispositor, user):
        docs = list(dispositor.documentos.all())
        por_tipo = {}
        for d in docs:
            por_tipo.setdefault(d.tipo, []).append(d)
        secciones = []
        for tipo, label in DocumentoDispositor.TIPO_CHOICES:
            multiple = tipo in DocumentoDispositor.TIPOS_MULTIPLES
            secciones.append({
                'tipo': tipo,
                'label': label,
                # Título de la tarjeta: en plural cuando admite varios.
                'titulo': 'Documentos ambientales' if tipo == 'DOC_AMBIENTAL' else label,
                'docs': por_tipo.get(tipo, []),
                'multiple': multiple,
                # Nov-2026: lo que no tiene marcado lo ve cargado, pero no lo abre.
                'puede_abrir': puede_ver_documento_proveedor(user, dispositor.pk, tipo),
            })
        faltan = [s['label'] for s in secciones if not s['docs']]
        return {
            'dispositor': dispositor,
            'secciones': secciones,
            'faltan': faltan,
        }

    def _dispositor(self, request, pk):
        return get_object_or_404(proveedores_visibles(request.user, Dispositor.objects.filter(tipo='PROVEEDOR')), pk=pk)

    def get(self, request, pk):
        dispositor = self._dispositor(request, pk)
        return render(request, self.template_name, self._context(dispositor, request.user))

    def post(self, request, pk):
        # Carga de un documento al expediente (cada tarjeta envía su 'tipo').
        dispositor = self._dispositor(request, pk)
        if not puede_ver_documento_proveedor(request.user, dispositor.pk, request.POST.get('tipo') or ''):
            messages.error(request, "No tienes permiso para los documentos de ese tipo de este proveedor.")
            return redirect('gestion:ficha_dispositor', pk=pk)
        form = DocumentoDispositorForm(request.POST, request.FILES)
        if form.is_valid():
            documento = form.save(commit=False)
            documento.dispositor = dispositor
            documento.save()
            messages.success(request, "Documento cargado al expediente.")
        else:
            messages.error(request, "No se pudo cargar el documento (revisa el archivo).")
        return redirect('gestion:ficha_dispositor', pk=pk)


class EliminarDocumentoDispositorView(AsesorRequiredMixin, View):
    """Elimina un documento del expediente del proveedor (solo POST)."""
    acceso = 'proveedores.editar'
    def post(self, request, pk):
        documento = get_object_or_404(DocumentoDispositor, pk=pk)
        dispositor_pk = documento.dispositor_id
        if not puede_ver_documento_proveedor(request.user, dispositor_pk, documento.tipo):
            messages.error(request, "No tienes permiso para ese documento.")
            return redirect('gestion:lista_dispositores')
        documento.delete()
        messages.success(request, "Documento eliminado del expediente.")
        return redirect('gestion:ficha_dispositor', pk=dispositor_pk)


# ============================================================================
# OTROS PROVEEDORES (bienes y servicios)
# Distintos de los dispositores: no participan en la operación de residuos.
# Llevan datos de facturación, hasta 3 contactos, datos bancarios para pagos
# y un expediente de documentos con nombre libre.
# ============================================================================
from .models import DocumentoProveedor, Proveedor
from .forms import ContactoProveedorFormSet, DocumentoProveedorForm, ProveedorForm


class ListaProveedoresView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'otros_proveedores.ver'
    model = Proveedor
    template_name = 'gestion/lista_proveedores.html'
    context_object_name = 'proveedores'

    def get_queryset(self):
        # Los inactivos (archivados) van al final, igual que en dispositores.
        return (
            Proveedor.objects
            .select_related('banco')
            .prefetch_related('contactos', 'documentos')
            .order_by('-activo', 'razon_social')
        )


class _FormularioProveedorMixin:
    """Alta y edición comparten plantilla y el manejo del formset de contactos."""
    template_name = 'gestion/form_proveedor.html'

    def _render(self, request, form, formset):
        return render(request, self.template_name, {'form': form, 'formset': formset})


class CrearProveedorView(AsesorRequiredMixin, _FormularioProveedorMixin, View):
    acceso = 'otros_proveedores.editar'
    def get(self, request):
        return self._render(request, ProveedorForm(), ContactoProveedorFormSet())

    def post(self, request):
        form = ProveedorForm(request.POST)
        if not form.is_valid():
            return self._render(request, form, ContactoProveedorFormSet(request.POST))
        proveedor = form.save(commit=False)
        formset = ContactoProveedorFormSet(request.POST, instance=proveedor)
        if not formset.is_valid():
            return self._render(request, form, formset)
        proveedor.save()
        formset.save()
        messages.success(
            request,
            "Proveedor creado. Ahora puedes cargar los documentos de su expediente."
        )
        return redirect('gestion:ficha_proveedor', pk=proveedor.pk)


class ActualizarProveedorView(AsesorRequiredMixin, _FormularioProveedorMixin, View):
    acceso = 'otros_proveedores.editar'
    def get(self, request, pk):
        proveedor = get_object_or_404(Proveedor, pk=pk)
        return self._render(request, ProveedorForm(instance=proveedor),
                            ContactoProveedorFormSet(instance=proveedor))

    def post(self, request, pk):
        proveedor = get_object_or_404(Proveedor, pk=pk)
        form = ProveedorForm(request.POST, instance=proveedor)
        formset = ContactoProveedorFormSet(request.POST, instance=proveedor)
        if not (form.is_valid() and formset.is_valid()):
            return self._render(request, form, formset)
        form.save()
        formset.save()
        messages.success(request, "Proveedor actualizado.")
        return redirect('gestion:ficha_proveedor', pk=proveedor.pk)


class FichaProveedorView(AsesorRequiredMixin, View):
    """
    Ficha del proveedor general: datos de facturación, contactos, datos
    bancarios y su expediente (documentos con nombre libre).
    """
    acceso = 'otros_proveedores.ver'
    template_name = 'gestion/ficha_proveedor.html'

    def _context(self, proveedor, form=None):
        return {
            'proveedor': proveedor,
            'contactos': proveedor.contactos.all(),
            'documentos': proveedor.documentos.all(),
            'doc_form': form or DocumentoProveedorForm(),
        }

    def get(self, request, pk):
        proveedor = get_object_or_404(Proveedor, pk=pk)
        return render(request, self.template_name, self._context(proveedor))

    def post(self, request, pk):
        # Carga de un documento al expediente.
        proveedor = get_object_or_404(Proveedor, pk=pk)
        form = DocumentoProveedorForm(request.POST, request.FILES)
        if form.is_valid():
            documento = form.save(commit=False)
            documento.proveedor = proveedor
            documento.save()
            messages.success(request, "Documento cargado al expediente.")
            return redirect('gestion:ficha_proveedor', pk=pk)
        messages.error(request, "No se pudo cargar el documento: ponle nombre y adjunta el archivo.")
        return render(request, self.template_name, self._context(proveedor, form))


class EliminarProveedorView(AdministradorRequiredMixin, View):
    """
    Elimina un proveedor general (solo POST). Sus contactos y documentos se
    van con él; como nada más lo referencia, se puede borrar siempre.
    """
    acceso = 'otros_proveedores.eliminar'
    def post(self, request, pk):
        proveedor = get_object_or_404(Proveedor, pk=pk)
        nombre = str(proveedor)
        proveedor.delete()
        messages.success(request, f"Proveedor «{nombre}» eliminado con su expediente.")
        return redirect('gestion:lista_proveedores')


class EliminarDocumentoProveedorView(AsesorRequiredMixin, View):
    """Elimina un documento del expediente del proveedor general (solo POST)."""
    acceso = 'otros_proveedores.editar'
    def post(self, request, pk):
        documento = get_object_or_404(DocumentoProveedor, pk=pk)
        proveedor_pk = documento.proveedor_id
        documento.delete()
        messages.success(request, "Documento eliminado del expediente.")
        return redirect('gestion:ficha_proveedor', pk=proveedor_pk)


# ============================================================
#  FACTURACIÓN (interna): la factura se arma con las órdenes del cliente y
#  el PDF se transcribe al software de facturación electrónica. Solo
#  administradores (decisión del usuario, sep-2026).
# ============================================================

# Cuántas órdenes ya facturadas se ofrecen para un cobro adicional: las más recientes.
TOPE_YA_FACTURADAS = 100


def _ordenes_facturables(cliente, factura=None):
    """Las órdenes por facturar del cliente (ver `_ordenes_para_facturar`)."""
    return _ordenes_para_facturar(cliente, factura)[0]


def _ordenes_para_facturar(cliente, factura=None):
    """
    Las órdenes del cliente que pueden ir en la preliquidación (sin las
    canceladas), cada una con lo que le falta —acta firmada, conciliación—
    para avisarlo, no para frenar. Devuelve (por_facturar, ya_facturadas,
    recortadas).

    El GLOBAL de una orden se factura una sola vez: si ya está en otra
    preliquidación, la orden no va en `por_facturar`. Al editar, las que ya
    están en ESTA vienen con su precio, sus conceptos (los de aquí y los que
    salieron en PDF aparte, marcados) y `en_esta`.

    `ya_facturadas` (nov-2026) son las que ya tienen su global en OTRA
    preliquidación: van en su propia pestaña, para el caso puntual de
    hacerles un cobro adicional. Las más recientes primero y máximo
    TOPE_YA_FACTURADAS (más las que ya están en esta); `recortadas` dice si
    quedaron por fuera.
    """
    from django.db.models import Min
    qs = (OrdenServicio.objects.filter(cliente=cliente)
          .exclude(estado_orden='CANCELADA')
          .select_related('programacion_origen__sede_cliente', 'programacion_origen__tercero')
          .prefetch_related('recorridos__vehiculo', 'recorridos__manifiesto',
                            'lineas_factura__factura', 'lineas_factura__conceptos')
          .annotate(servicio=Min('recorridos__fecha_recorrido'))
          .order_by('numero_orden'))
    # Los conceptos que salieron en PDF aparte, por orden: vuelven al
    # formulario del global con su casilla marcada y su número.
    apartes_por_orden = {}
    if factura is not None:
        for hijo in factura.apartes.prefetch_related('lineas__conceptos').order_by('numero'):
            for l in hijo.lineas.all():
                for c in l.conceptos.all():
                    apartes_por_orden.setdefault(l.orden_id, []).append(
                        {'descripcion': c.descripcion, 'precio': c.precio, 'aparte': True,
                         'aparte_pk': hijo.pk, 'codigo': hijo.codigo})
    candidatas = []
    for orden in qs:
        lineas = list(orden.lineas_factura.all())
        linea = next((l for l in lineas if factura is not None and l.factura_id == factura.pk), None)
        en_otras = [l for l in lineas
                    if l.lleva_global and (factura is None or l.factura_id != factura.pk)]
        # Su global ya está en otra preliquidación (o aquí va como cobro adicional).
        ya = (any(not l.cobro_adicional for l in en_otras)
              or (linea is not None and linea.cobro_adicional))
        candidatas.append((orden, linea, ya, en_otras))
    libres = [c[0].pk for c in candidatas if c[2] and c[1] is None]
    fuera = set(libres[:-TOPE_YA_FACTURADAS])     # vienen por número: sobran las más viejas
    filas, ya_facturadas = [], []
    for orden, linea, ya, en_otras in candidatas:
        if orden.pk in fuera:
            continue
        recorridos = list(orden.recorridos.all())
        con_acta = [r for r in recorridos
                    if getattr(r, 'manifiesto', None) is not None
                    and r.manifiesto.estado_firma == 'FIRMADO']
        firmada = bool(con_acta)
        programacion = getattr(orden, 'programacion_origen', None)
        peso = (programacion.transporte_cantidad if programacion else '') or ''
        (ya_facturadas if ya else filas).append({
            'orden': orden,
            'ya_facturada': ya,
            'facturada_en': [l.factura.codigo for l in en_otras],
            'servicio': orden.servicio,
            'placa': ', '.join(sorted({r.vehiculo.placa for r in recorridos if r.vehiculo_id})),
            **_lugar_y_servicios(orden),
            # El tiquete de báscula del servicio, para poder enviárselo al cliente.
            'bascula': orden.bascula_adjunto or None,
            'bascula_nombre': (os.path.basename(orden.bascula_adjunto.name)
                               if orden.bascula_adjunto else ''),
            'peso': peso,
            'sin_peso': orden.estado_conciliacion == 'PENDIENTE' or not peso,
            'sin_acta': not firmada,
            # Para verla desde el popup de envío antes de mandarla.
            'acta_url': (reverse('gestion:acta_pdf', args=[con_acta[0].pk]) + '?ver=1'
                         if firmada else ''),
            'precio': _precio_sugerido(linea),
            'observaciones': linea.observaciones if linea is not None else '',
            'en_esta': linea is not None,
            # El desglose de D1 solo se pide en las sedes con formato propio.
            'detalle_d1': pide_detalle_d1(cliente, orden.sede_nombre),
            'd1': ({campo: getattr(linea, campo) for campo in CAMPOS_D1}
                   if linea is not None else {campo: None for campo in CAMPOS_D1}),
            'conceptos': ([{'descripcion': c.descripcion, 'precio': c.precio, 'aparte': False,
                            'aparte_pk': '', 'codigo': ''} for c in linea.conceptos.all()]
                          if linea is not None else []) + apartes_por_orden.get(orden.pk, []),
        })
    ya_facturadas.reverse()      # las más recientes primero
    return filas, ya_facturadas, bool(fuera)


def _precio_sugerido(linea):
    """
    El precio con que vuelve una orden al formulario. Si quedó en cero pero
    tiene los datos de D1 llenos (entre el 24-sep y el 05-oct-2026 el sistema
    no pedía precio en Ibagué y Sibaté), se sugiere lo que suman.
    """
    if linea is None:
        return None
    if not linea.precio and linea.suma_desglose:
        return linea.suma_desglose
    return linea.precio


# Los seis datos del formato de D1, en el orden en que se piden y se muestran.
CAMPOS_D1 = ('peso_organicos', 'unitario_organicos', 'peso_peligrosos',
             'unitario_peligrosos', 'flete', 'destruccion')


def _sedes_de_las_filas(filas):
    """
    Las sedes distintas de esas órdenes, con cuántas hay en cada una, para
    poder filtrar la tabla al armar la preliquidación (sep-2026). Las que no
    traen sede ni tercero van juntas bajo «Sin sede».
    """
    cuenta = {}
    for f in filas:
        nombre = f['sede'] or 'Sin sede'
        cuenta[nombre] = cuenta.get(nombre, 0) + 1
    # Alfabéticas, y «Sin sede» de última.
    return [{'nombre': nombre, 'n': cuenta[nombre]}
            for nombre in sorted(cuenta, key=lambda x: (x == 'Sin sede', x.lower()))]


def _conceptos_del_post(request, numero):
    """
    Los conceptos adicionales de la orden #numero tal como vienen del
    formulario: pares descripción/precio, en el orden escrito. Las filas
    vacías se ignoran; las incompletas se reclaman.
    """
    from decimal import InvalidOperation
    descripciones = request.POST.getlist(f'concepto_desc_{numero}')
    precios = request.POST.getlist(f'concepto_precio_{numero}')
    apartes = request.POST.getlist(f'concepto_aparte_{numero}')
    aparte_pks = request.POST.getlist(f'concepto_aparte_pk_{numero}')
    conceptos, errores = [], []
    for i, descripcion in enumerate(descripciones):
        descripcion = descripcion.strip()[:255]
        crudo = (precios[i] if i < len(precios) else '').strip()
        crudo = crudo.replace('$', '').replace('.', '').replace(',', '.')
        aparte = (apartes[i] if i < len(apartes) else '') == '1'
        aparte_pk = (aparte_pks[i] if i < len(aparte_pks) else '').strip()
        if not descripcion and not crudo:
            continue
        try:
            precio = Decimal(crudo) if crudo else None
        except InvalidOperation:
            precio = None
        if not descripcion or precio is None or precio < 0:
            errores.append(f"El concepto adicional {i + 1} de la orden #{numero} "
                           f"necesita descripción y precio.")
            continue
        conceptos.append({'descripcion': descripcion, 'precio': precio, 'aparte': aparte,
                          'aparte_pk': int(aparte_pk) if aparte_pk.isdigit() else None})
    return conceptos, errores


def _sincronizar_aparte(factura, linea_principal, concepto, hijo, usuario):
    """
    El PDF aparte de un concepto: una preliquidación hija de `factura`, con
    la misma orden sin global y solo ese concepto. Si `hijo` viene, se
    actualiza (conserva su número); si no, nace con el siguiente número.
    """
    if hijo is None:
        hijo = Factura(principal=factura, cliente=factura.cliente, creada_por=usuario)
    for campo in ('fecha_emision', 'correo_facturacion', 'corte_facturacion') + COPIAR_FACTURA:
        setattr(hijo, campo, getattr(factura, campo))
    hijo.save()
    linea, _ = LineaFactura.objects.update_or_create(
        factura=hijo, orden=linea_principal.orden,
        defaults={'lleva_global': False, 'precio': Decimal('0'), 'observaciones': '',
                  'copiar_bascula': linea_principal.copiar_bascula})
    hijo.lineas.exclude(pk=linea.pk).delete()
    linea.conceptos.all().delete()
    ConceptoFactura.objects.create(linea=linea, descripcion=concepto['descripcion'],
                                   precio=concepto['precio'])
    return hijo


def _lugar_y_servicios(orden):
    """
    Dónde se prestó la orden (el tercero o la sede elegidos al programar; si
    no, la dirección del servicio) y qué servicios se instruyeron, tal como
    los resume la programación («Canecas (3)», «Sondeo red aguas negras (20 m)»).
    Es lo que la factura muestra por cada orden.
    """
    programacion = getattr(orden, 'programacion_origen', None)
    sede, direccion = orden.sede_nombre, orden.direccion_servicio or ''
    if programacion is not None:
        if programacion.tercero_id:
            direccion = programacion.tercero.direccion or direccion
        elif programacion.sede_cliente_id:
            direccion = programacion.sede_cliente.direccion or direccion
    return {
        'sede': sede,
        'direccion': direccion,
        'servicios': programacion.resumen_instrucciones() if programacion is not None else [],
    }


def _sin_prefijo_sms(texto):
    """«SMS-1245» → «1245» (también «SMS 1245» o «sms1245»); lo demás, tal cual."""
    texto = (texto or '').strip()
    if texto[:3].upper() == 'SMS':
        return texto[3:].lstrip('- ').strip()
    return texto


def _numero_sms(texto):
    """
    El número de la factura electrónica lleva su propio SMS (sep-2026): se
    guarda como «SMS-<lo escrito>», quitando antes un SMS que ya venga escrito
    para no doblarlo. Vacío se queda vacío.
    """
    resto = _sin_prefijo_sms(texto)[:45]
    return f"SMS-{resto}" if resto else ''


def _correos_de_facturacion(request, errores):
    """
    Los correos de facturación que vengan del formulario: un campo por correo,
    y cada campo admite además varios pegados con coma. Salen limpios, sin
    repetidos y en el orden escrito; los que no sean un correo se reclaman en
    `errores` en vez de guardarse.
    """
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    crudos = []
    for valor in request.POST.getlist('correo_facturacion'):
        crudos += _lista_correos(valor)
    vistos, buenos = set(), []
    for correo in crudos:
        if correo.lower() in vistos:
            continue
        try:
            validate_email(correo)
        except ValidationError:
            errores.append(f"«{correo}» no parece un correo: revísalo o quítalo.")
            continue
        vistos.add(correo.lower())
        buenos.append(correo)
    return buenos


def _correo_facturacion_de(cliente):
    """El correo al que se factura: el de facturación electrónica, si no el de contabilidad, si no el general."""
    return (cliente.contab_correo_facturacion or cliente.contab_correo or cliente.email or '').strip()


# ============================================================
#  EL PROCESO DE FACTURACIÓN (nov-2026; simplificado el 15-nov)
#  La comercial arma la preliquidación y se la envía al cliente por un
#  enlace único; el cliente la aprueba o la devuelve; aprobada, la comercial
#  deja las instrucciones y la pasa a «Lista para facturar»; la
#  administradora factura en su software contable y sube la FEV y el XML.
#  Los pasos viven en gestion/aprobacion.py; cada uno se anota en
#  EventoFactura y se avisa por correo a quien sigue.
# ============================================================

def _nombre_de(usuario):
    return (usuario.get_full_name() or usuario.username) if usuario else 'el sistema'


def _registrar_evento(factura, titulo, por, estado='', nota=''):
    return EventoFactura.objects.create(factura=factura, estado=estado, titulo=titulo,
                                        por=por, nota=nota)


def _correo_proceso(request, factura, destinatarios, asunto, lineas):
    """Un aviso del proceso con el enlace al expediente. Si falla, no frena nada."""
    destinatarios = sorted({d for d in destinatarios if d})
    if not destinatarios:
        return
    cuerpo = list(lineas) + [
        "",
        "Expediente: " + request.build_absolute_uri(reverse('gestion:detalle_factura', args=[factura.pk])),
        "",
        "Este aviso lo envía el sistema de gestión SOLMED SAS.",
    ]
    EmailMessage(subject=asunto, body="\n".join(cuerpo), from_email=settings.DEFAULT_FROM_EMAIL,
                 to=destinatarios, reply_to=_reply_to()).send(fail_silently=True)


def _correos_administradoras(excepto=None):
    personas = (User.objects.filter(Q(groups__name='Administradores') | Q(is_superuser=True), is_active=True)
                .distinct())
    return [p.email for p in personas if p.email and p != excepto]


def _resumen_para_correo(factura):
    ordenes = ', '.join(f"#{l.orden.numero_orden}" for l in factura.lineas.select_related('orden'))
    return [f"Cliente: {factura.cliente.nombre} (NIT {factura.cliente.identificacion})",
            f"Órdenes: {ordenes or '—'}",
            f"Total: ${factura.total:,.0f}".replace(',', '.')]




def _copias_de(factura):
    """A quién más va el correo al cliente: la comercial (si se marcó) y los contactos escritos."""
    copias = []
    comercial = factura.comercial
    if factura.copiar_a_comercial and comercial is not None and comercial.email:
        copias.append(comercial.email)
    copias += _lista_correos(factura.correos_copia)
    return list(dict.fromkeys(copias))


def _correos_validos(texto, errores, etiqueta):
    """Correos separados por coma, limpios; los mal escritos se reclaman en `errores`."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    buenos = []
    for c in _lista_correos(texto):
        try:
            validate_email(c)
        except ValidationError:
            errores.append(f"«{c}» no es un correo válido ({etiqueta}).")
            continue
        if c not in buenos:
            buenos.append(c)
    return buenos


class ListaFacturasView(AdministradorRequiredMixin, PaginadoMixin, ListView):
    """
    Las facturas internas, la más reciente arriba, con buscador por número o
    cliente y el filtro «ver» (oct-2026): las pendientes por emitir (sin
    factura electrónica), las ya emitidas o las enviadas al cliente.
    """
    acceso = 'facturacion.ver'
    model = Factura
    template_name = 'gestion/lista_facturas.html'
    context_object_name = 'facturas'
    # Cómo se filtra cada vista y cómo se nombra en los chips.
    VISTAS = {
        'todas': ('Todas', Q()),
        # Las etapas del proceso (nov-2026).
        'preliquidaciones': ('En preliquidación', Q(estado__in=('PRELIQUIDACION', 'DEVUELTA'))),
        'devueltas': ('Devueltas por el cliente', Q(estado='DEVUELTA')),
        'esperando': ('Esperando al cliente', Q(estado='ESPERANDO_CLIENTE')),
        'aprobadas': ('Aprobadas por el cliente', Q(estado='APROBADA')),
        'listas': ('Listas para facturar', Q(estado='LISTA')),
        'facturadas': ('Facturadas', Q(estado='FACTURADA')),
        'por_emitir': ('Pendientes por emitir', Q(fe_realizada_en__isnull=True)),
        'emitidas': ('Con factura electrónica', Q(fe_realizada_en__isnull=False)),
    }

    def _ver(self):
        ver = self.request.GET.get('ver', 'todas')
        return ver if ver in self.VISTAS else 'todas'

    def get_queryset(self):
        # Cartera (nov-2026): a la asesora, solo las facturas de sus clientes.
        qs = (solo_cartera(Factura.objects.all(), self.request.user)
              .select_related('cliente', 'fe_realizada_por', 'principal')
              .prefetch_related('lineas').filter(self.VISTAS[self._ver()][1]))
        q = self.request.GET.get('q', '').strip()
        if q:
            numero = q.upper().replace(f'{Factura.PREFIJO}-', '').replace('SMS-', '').replace('F-', '').lstrip('0')
            filtro = Q(cliente__nombre__icontains=q) | Q(numero_externo__icontains=q)
            if numero.isdigit():
                filtro |= Q(numero=int(numero))
            qs = qs.filter(filtro)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['q'] = self.request.GET.get('q', '').strip()
        context['ver'] = self._ver()
        context['vistas'] = [(clave, nombre) for clave, (nombre, _f) in self.VISTAS.items()]
        facturas = solo_cartera(Factura.objects.all(), self.request.user)
        context['n_total'] = facturas.count()
        # Cuántas ya tienen hecha la factura electrónica (marcada como realizada).
        context['n_electronica'] = facturas.filter(fe_realizada_en__isnull=False).count()
        context['n_sin_electronica'] = context['n_total'] - context['n_electronica']
        # Cuántas hay en cada etapa del proceso (nov-2026).
        context['n_estado'] = dict(facturas.values_list('estado').annotate(n=Count('pk')))
        # «En preliquidación» junta las devueltas por el cliente: siguen en manos de la comercial.
        context['n_estado']['EN_PRELIQUIDACION'] = (context['n_estado'].get('PRELIQUIDACION', 0)
                                                    + context['n_estado'].get('DEVUELTA', 0))
        context['etapas'] = Factura.ETAPAS
        # La alerta de arriba: cuántas órdenes faltan por preliquidar (oct-2026).
        pendientes = _ordenes_por_preliquidar(self.request.user)
        resumen = pendientes.aggregate(n=Count('pk', distinct=True), mas_vieja=Min('servicio'))
        context['por_preliquidar'] = {
            'n': resumen['n'],
            'clientes': pendientes.values('cliente').distinct().count(),
            'mas_vieja': resumen['mas_vieja'],
        }
        return context


def _ordenes_por_preliquidar(user=None):
    """
    Las órdenes que faltan por preliquidar (oct-2026, criterio de Santiago):
    TODAS las no canceladas, de todo el historial, cuyo global aún no está en
    ninguna preliquidación. Es el mismo criterio con que el formulario las
    ofrece (_ordenes_facturables), así que la alerta y la tabla cuadran con él.
    `servicio` es la fecha del primer recorrido. Con `user`, solo las de su
    cartera (nov-2026).
    """
    ordenes = OrdenServicio.objects.all()
    if user is not None:
        ordenes = solo_cartera(ordenes, user)
    return (ordenes
            .exclude(estado_orden='CANCELADA')
            # Un cobro adicional (nov-2026) no es el global de la orden.
            .exclude(pk__in=LineaFactura.objects.filter(lleva_global=True, cobro_adicional=False)
                     .values('orden_id'))
            .annotate(servicio=Min('recorridos__fecha_recorrido')))


class OrdenesPorPreliquidarView(AdministradorRequiredMixin, View):
    """
    La tabla de las órdenes por preliquidar, la que más lleva esperando
    arriba. Filtros: cliente, fechas del servicio, acta y buscar (orden,
    placa o sede). Cada fila abre el formulario con esa orden ya marcada; con
    un cliente filtrado, un botón las marca todas.
    """
    acceso = 'facturacion.preliquidar'
    template_name = 'gestion/ordenes_por_preliquidar.html'
    por_pagina = 50

    def get(self, request):
        from django.db.models import F
        from django.utils.dateparse import parse_date

        def fecha(campo):
            try:
                return parse_date((request.GET.get(campo) or '').strip())
            except ValueError:
                return None

        cliente_pk = request.GET.get('cliente') or ''
        cliente = clientes_de(request.user).filter(pk=cliente_pk).first() if cliente_pk.isdigit() else None
        desde, hasta = fecha('desde'), fecha('hasta')
        acta = request.GET.get('acta') or ''
        q = (request.GET.get('q') or '').strip()

        todas = _ordenes_por_preliquidar(request.user)
        ordenes = todas.annotate(
            firmadas=Count('recorridos__manifiesto', distinct=True,
                           filter=Q(recorridos__manifiesto__estado_firma='FIRMADO')))
        if cliente:
            ordenes = ordenes.filter(cliente=cliente)
        if desde:
            ordenes = ordenes.filter(servicio__gte=desde)
        if hasta:
            ordenes = ordenes.filter(servicio__lte=hasta)
        if acta == 'firmada':
            ordenes = ordenes.filter(firmadas__gt=0)
        elif acta == 'sin_firmar':
            ordenes = ordenes.filter(firmadas=0)
        if q:
            filtro = (Q(recorridos__vehiculo__placa__icontains=q)
                      | Q(programacion_origen__sede_cliente__nombre__icontains=q)
                      | Q(programacion_origen__tercero__nombre__icontains=q))
            if q.lstrip('#').isdigit():
                filtro |= Q(numero_orden=int(q.lstrip('#')))
            ordenes = ordenes.filter(filtro).distinct()
        ordenes = (ordenes
                   .select_related('cliente', 'programacion_origen__sede_cliente',
                                   'programacion_origen__tercero')
                   .prefetch_related('recorridos__vehiculo')
                   .order_by(F('servicio').asc(nulls_last=True), 'numero_orden'))

        pagina = Paginator(ordenes, self.por_pagina).get_page(request.GET.get('page'))
        hoy = timezone.localdate()
        filas = []
        for orden in pagina.object_list:
            programacion = getattr(orden, 'programacion_origen', None)
            peso = (programacion.transporte_cantidad if programacion else '') or ''
            dias = (hoy - orden.servicio).days if orden.servicio else None
            filas.append({
                'orden': orden,
                'sede': orden.sede_nombre,
                'placa': ', '.join(sorted({r.vehiculo.placa for r in orden.recorridos.all()
                                           if r.vehiculo_id})),
                'peso': peso,
                'sin_peso': orden.estado_conciliacion == 'PENDIENTE' or not peso,
                'firmada': orden.firmadas > 0,
                'dias': dias,
                # Cuánto lleva esperando: así se ve qué urge (umbrales de lectura, no reglas).
                'espera': ('' if dias is None or dias <= 15 else 'media' if dias <= 30 else 'larga'),
            })
        # El selector de clientes ofrece solo los que deben algo, con su cuenta.
        clientes = (Cliente.objects.filter(pk__in=todas.values('cliente'))
                    .annotate(n=Count('ordenes', distinct=True,
                                      filter=Q(ordenes__in=todas.values('pk'))))
                    .order_by('nombre'))
        filtrado = bool(cliente or desde or hasta or acta or q)
        resumen = todas.aggregate(n=Count('pk', distinct=True), mas_vieja=Min('servicio'))
        return render(request, self.template_name, {
            'filas': filas,
            'page_obj': pagina,
            'pagina_rango': rango_de_paginas(pagina, 2),
            'clientes': clientes,
            'cliente': cliente,
            'desde': desde, 'hasta': hasta, 'acta': acta, 'q': q, 'filtrado': filtrado,
            'n_total': resumen['n'],
            'n_clientes': clientes.count(),
            'mas_vieja': resumen['mas_vieja'],
            'n_filtradas': pagina.paginator.count,
            # Con un cliente filtrado se pueden marcar todas sus órdenes de una vez.
            'ids_del_cliente': (list(ordenes.values_list('pk', flat=True)) if cliente else []),
        })


class FacturaFormView(AdministradorRequiredMixin, View):
    """
    Crear o editar una factura: se elige el cliente, se marcan sus órdenes
    facturables con el precio de cada una (el peso viene de la conciliación),
    y se llenan descripción, orden de compra, correo y qué se le copia al
    cliente. Un solo formulario; sin cliente elegido solo se pide el cliente.
    """
    acceso = 'facturacion.preliquidar'
    template_name = 'gestion/form_factura.html'

    def _factura(self, pk):
        # Cartera (nov-2026): una factura de un cliente ajeno no existe para la asesora.
        return get_object_or_404(solo_cartera(Factura.objects.select_related('cliente'), self.request.user),
                                 pk=pk) if pk else None

    def _bloqueada(self, request, factura):
        """
        La comercial edita la preliquidación mientras es suya (en
        preliquidación, devuelta por el cliente o esperando al cliente).
        Aprobada por el cliente ya no: para corregirla se vuelve a
        preliquidación desde el expediente. Lista o facturada, la toca solo
        quien factura. Devuelve la respuesta de salida, o None si se puede editar.
        """
        if factura is None or factura.la_edita_la_comercial or tiene_acceso(request.user, 'facturacion.facturar'):
            return None
        if factura.estado == 'APROBADA':
            messages.warning(request, f"El cliente ya aprobó {factura.codigo}. Si hay que corregirla, en el "
                                      "expediente usa «Volver a preliquidación» (se pierde la aprobación) y "
                                      "luego edítala.")
        else:
            messages.warning(request, f"{factura.codigo} está «{factura.get_estado_display().lower()}»: ya no la "
                                      "edita la comercial. Si hay que corregir algo, pídele a la administradora "
                                      "que te la devuelva.")
        return redirect('gestion:detalle_factura', pk=factura.pk)

    def _render(self, request, factura, cliente, datos=None, errores=(), filas=None):
        datos = datos or {}
        if filas is None:
            filas = _ordenes_para_facturar(cliente, factura) if cliente else ([], [], False)
        filas, filas_ya, ya_recortadas = filas
        # El filtro por sede cuenta las por facturar; las sedes que solo tienen
        # órdenes ya facturadas se suman al final para poder filtrarlas también.
        sedes = _sedes_de_las_filas(filas)
        nombres = {s['nombre'] for s in sedes}
        sedes += [s for s in _sedes_de_las_filas(filas_ya) if s['nombre'] not in nombres]
        return render(request, self.template_name, {
            'factura': factura,
            'cliente': cliente,
            'clientes': clientes_de(request.user).order_by('nombre'),
            'prefijo': Factura.PREFIJO,
            'sedes': sedes,
            'filas': filas,
            # Las ya facturadas (nov-2026): su pestaña, para un cobro adicional.
            'filas_ya': filas_ya,
            'ya_recortadas': ya_recortadas,
            'tope_ya': TOPE_YA_FACTURADAS,
            'datos': datos,
            'errores': errores,
            'puede_facturar': tiene_acceso(request.user, 'facturacion.facturar'),
        })

    def get(self, request, pk=None):
        factura = self._factura(pk)
        if factura is not None and factura.es_aparte:
            messages.info(request, f"{factura.codigo} es un PDF aparte: se edita desde su global, "
                                   f"{factura.principal.codigo}.")
            return redirect('gestion:editar_factura', pk=factura.principal_id)
        bloqueo = self._bloqueada(request, factura)
        if bloqueo is not None:
            return bloqueo
        cliente = factura.cliente if factura else clientes_de(request.user).filter(pk=request.GET.get('cliente') or 0).first()
        datos = {}
        if factura:
            datos = {
                'numero': factura.numero, 'fecha_emision': factura.fecha_emision,
                'descripcion': factura.descripcion,
                'corte_facturacion': factura.corte_facturacion,
                'copiar_a_comercial': factura.copiar_a_comercial,
                'correos_copia': factura.correos_copia,
                'correo_facturacion': factura.correo_facturacion,
                'correos': _lista_correos(factura.correo_facturacion) or [''],
                'marcadas': {l.orden_id for l in factura.lineas.all()},
                # Las básculas se guardan al revés: se listan las EXCLUIDAS, así
                # una orden que se marque después entra sola.
                'basculas_excluidas': ','.join(
                    str(l.orden_id) for l in factura.lineas.all() if not l.copiar_bascula),
            }
            datos.update({c: getattr(factura, c) for c in COPIAR_FACTURA})
        elif cliente:
            from django.db.models import Max
            datos = {'correo_facturacion': _correo_facturacion_de(cliente),
                     'correos': _lista_correos(_correo_facturacion_de(cliente)) or [''],
                     'numero': (Factura.objects.aggregate(m=Max('numero'))['m'] or 0) + 1,
                     'fecha_emision': timezone.localdate(),
                     'copiar_a_comercial': True, 'correos_copia': '',
                     # Desde «Órdenes por preliquidar» llegan ya marcadas.
                     'marcadas': {int(x) for x in request.GET.getlist('orden') if x.isdigit()},
                     'basculas_excluidas': ''}
            datos.update({c: Factura._meta.get_field(c).default for c in COPIAR_FACTURA})
        return self._render(request, factura, cliente, datos)

    def post(self, request, pk=None):
        from decimal import Decimal, InvalidOperation
        factura = self._factura(pk)
        bloqueo = self._bloqueada(request, factura)
        if bloqueo is not None:
            return bloqueo
        cliente = factura.cliente if factura else clientes_de(request.user).filter(pk=request.POST.get('cliente') or 0).first()
        datos = {
            'numero': (request.POST.get('numero') or '').strip(),
            'fecha_emision': (request.POST.get('fecha_emision') or '').strip(),
            'descripcion': (request.POST.get('descripcion') or '').strip(),
            'corte_facturacion': (request.POST.get('corte_facturacion') or '').strip(),
            # Las copias del envío se eligen en el expediente al enviar (23-nov-2026:
            # el formulario ya no trae el popup); si no vienen, se conservan.
            'copiar_a_comercial': (bool(request.POST.get('copiar_a_comercial')) if 'correos_copia' in request.POST
                                   else (factura.copiar_a_comercial if factura else True)),
            'correos_copia': (request.POST.get('correos_copia') if 'correos_copia' in request.POST
                              else (factura.correos_copia if factura else '') or '').strip(),
            # Los correos se validan más abajo, con `errores` ya creado.
            'correos': [c.strip() for c in request.POST.getlist('correo_facturacion')] or [''],
            # Las de la pestaña «Ya facturadas» viajan en su propio campo: un
            # cobro adicional solo nace si se marcó allí, a propósito.
            'marcadas': {int(x) for x in request.POST.getlist('ordenes') + request.POST.getlist('ordenes_adicional')
                         if str(x).isdigit()},
            'basculas_excluidas': (request.POST.get('basculas_excluidas') or '').strip(),
        }
        adicionales = {int(x) for x in request.POST.getlist('ordenes_adicional') if str(x).isdigit()}
        datos.update({c: bool(request.POST.get(c)) for c in COPIAR_FACTURA})
        excluidas = {int(x) for x in datos['basculas_excluidas'].split(',') if x.strip().isdigit()}
        errores = []
        correos = _correos_de_facturacion(request, errores)
        datos['correo_facturacion'] = ', '.join(correos)
        datos['correos_copia'] = ', '.join(_correos_validos(datos['correos_copia'], errores, 'en copia'))
        if cliente is None:
            errores.append("Elige el cliente.")
            return self._render(request, factura, None, datos, errores)
        # «Guardar y enviar al cliente» (nov-2026): se guarda y sale el enlace.
        # Lista o facturada no se reenvía: ya no es de la comercial.
        enviar = 'submit_enviar_cliente' in request.POST and not (factura is not None and factura.en_facturacion)
        if enviar and not correos:
            errores.append("Para enviársela al cliente escribe su correo de facturación (paso 3).")

        # El número de la factura: se puede corregir a cualquiera que esté libre.
        # OJO con el nombre: más abajo `numero` es el de cada ORDEN.
        from django.db.models import Max
        from django.utils.dateparse import parse_date
        numero_factura = datos['numero'] or None      # vacío = el que ya tiene
        if numero_factura is not None:
            if not numero_factura.isdigit() or int(numero_factura) < 1:
                errores.append("El número de la factura tiene que ser un entero positivo.")
                numero_factura = None
            else:
                numero_factura = int(numero_factura)
                ocupada = Factura.objects.filter(numero=numero_factura)
                if factura is not None:
                    ocupada = ocupada.exclude(pk=factura.pk)
                if ocupada.exists():
                    errores.append(f"El número {Factura.PREFIJO}-{numero_factura:04d} ya lo tiene otra "
                                   f"factura: elige uno libre.")
                    numero_factura = None
        if numero_factura is None:
            numero_factura = (factura.numero if factura is not None
                              else (Factura.objects.aggregate(m=Max('numero'))['m'] or 0) + 1)

        fecha_emision = parse_date(datos['fecha_emision']) if datos['fecha_emision'] else None
        if datos['fecha_emision'] and fecha_emision is None:
            errores.append("La fecha de emisión no es una fecha válida.")
        if fecha_emision is None:
            fecha_emision = factura.fecha_emision if factura is not None else timezone.localdate()

        filas_todas = _ordenes_para_facturar(cliente, factura)
        facturables = {f['orden'].pk: f for f in filas_todas[0] + filas_todas[1]}
        desglose = _lleva_desglose(cliente, facturables, datos['marcadas'])
        lineas = []
        for numero in sorted(datos['marcadas']):
            fila = facturables.get(numero)
            if fila is None or (fila['ya_facturada'] and numero not in adicionales):
                errores.append(f"La orden #{numero} no es de este cliente o ya está facturada.")
                continue
            # El precio escrito es el valor de la orden en TODOS los formatos.
            crudo = (request.POST.get(f'precio_{numero}') or '').strip().replace('$', '').replace('.', '').replace(',', '.')
            try:
                precio = Decimal(crudo)
            except (InvalidOperation, ValueError):
                precio = None
            if precio is None or precio < 0:
                errores.append(f"Escribe el precio de la orden #{numero}.")
                continue
            conceptos, malos = _conceptos_del_post(request, numero)
            errores += malos
            observaciones = (request.POST.get(f'observaciones_{numero}') or '').strip()[:255]
            d1 = _detalle_d1_del_post(request, numero) if desglose else {}
            lineas.append({'numero': numero, 'precio': precio, 'd1': d1,
                           'adicional': fila['ya_facturada'],
                           'observaciones': observaciones, 'conceptos': conceptos})
            fila.update(precio=precio, observaciones=observaciones,
                        d1=d1 or fila['d1'], conceptos=[dict(c, codigo='') for c in conceptos])
        if not lineas and not errores:
            errores.append("Marca al menos una orden para facturar.")
        # Los PDFs aparte que ya existen y que este guardado dejaría por fuera
        # (se desmarcó la casilla o se quitó el concepto): solo si no han
        # avanzado. Con la electrónica realizada o ya enviados, no se tocan.
        hijos = {h.pk: h for h in factura.apartes.all()} if factura is not None else {}
        usados = {c['aparte_pk'] for l in lineas for c in l['conceptos']
                  if c['aparte'] and c['aparte_pk'] in hijos}
        sobran = [h for pk, h in hijos.items() if pk not in usados]
        for h in sobran:
            if h.fe_realizada_en is not None or h.estado == 'ENVIADA':
                errores.append(f"El PDF aparte {h.codigo} ya tiene la factura electrónica realizada "
                               f"o ya se envió: no se puede quitar ni volver a meter en el global.")
        if errores:
            return self._render(request, factura, cliente, datos, errores, filas=filas_todas)

        with transaction.atomic():
            creada = factura is None
            if factura is None:
                factura = Factura(cliente=cliente, creada_por=request.user)
            for campo in ('descripcion', 'corte_facturacion', 'correo_facturacion',
                          'copiar_a_comercial', 'correos_copia') + COPIAR_FACTURA:
                setattr(factura, campo, datos[campo])
            factura.numero = numero_factura
            factura.fecha_emision = fecha_emision
            # Los dos documentos del cliente se suben desde el computador (la FEV
            # y el XML los sube la administradora en el expediente, al final).
            for campo in ('archivo_orden_compra', 'archivo_orden_pedido'):
                if request.FILES.get(campo):
                    setattr(factura, campo, request.FILES[campo])
            factura.save()
            factura.lineas.exclude(orden_id__in=[l['numero'] for l in lineas]).delete()
            apartes = []
            for l in lineas:
                linea, _ = LineaFactura.objects.update_or_create(
                    factura=factura, orden_id=l['numero'],
                    defaults={'precio': l['precio'], 'lleva_global': True,
                              'cobro_adicional': l['adicional'],
                              'observaciones': l['observaciones'],
                              'copiar_bascula': l['numero'] not in excluidas,
                              **l['d1']})
                # Los conceptos viven solo en esta preliquidación: se reescriben
                # con lo que venga. Los marcados «PDF aparte» van a su propia
                # preliquidación hija, en el orden en que se escribieron.
                linea.conceptos.all().delete()
                for c in l['conceptos']:
                    if c['aparte']:
                        hijo = hijos.get(c['aparte_pk'])
                        if hijo is not None and not hijo.lineas.filter(orden_id=l['numero']).exists():
                            hijo = None      # era de otra orden: nace uno nuevo
                        apartes.append(_sincronizar_aparte(factura, linea, c, hijo, request.user))
                    else:
                        ConceptoFactura.objects.create(linea=linea, descripcion=c['descripcion'],
                                                       precio=c['precio'])
            for h in sobran:
                h.delete()
            # «Otros»: lo que no está en el sistema se sube aquí mismo.
            for archivo in request.FILES.getlist('otros_archivos'):
                AdjuntoFactura.objects.create(factura=factura, nombre=archivo.name[:150],
                                              archivo=archivo)
            # «Informes» (nov-2026): igual, pero van en su propio punto del envío.
            for archivo in request.FILES.getlist('informes_archivos'):
                AdjuntoFactura.objects.create(factura=factura, tipo='INFORME',
                                              nombre=archivo.name[:150], archivo=archivo)
            if creada:
                _registrar_evento(factura, 'Preliquidación registrada', request.user, 'PRELIQUIDACION')
            # Si el cliente tenía un enlace abierto, lo que vio ya no es lo que hay:
            # el enlace se anula y toca volver a enviársela.
            if factura.estado == 'ESPERANDO_CLIENTE':
                aprobacion.volver_a_preliquidacion(request, factura, 'Se editó la preliquidación: el enlace '
                                                                     'que tenía el cliente quedó sin efecto.')
        texto = (f"Preliquidación {factura.codigo} guardada con "
                 f"{len(lineas)} {'órdenes' if len(lineas) != 1 else 'orden'}")
        n_adicionales = sum(1 for l in lineas if l['adicional'])
        if n_adicionales:
            texto += (f" ({n_adicionales} con cobro adicional: "
                      f"{'ya estaban facturadas' if n_adicionales != 1 else 'ya estaba facturada'})")
        if apartes:
            texto += (f" y {len(apartes)} PDF{'s' if len(apartes) != 1 else ''} aparte "
                      f"({', '.join(h.codigo for h in apartes)})")
        # «Guardar y enviar al cliente»: sale el enlace con lo guardado.
        if enviar:
            messages.success(request, texto + ".")
            aprobacion.enviar_a_revision(request, factura, _lista_correos(factura.correo_facturacion),
                                         _copias_de(factura))
            return redirect('gestion:detalle_factura', pk=factura.pk)
        if factura.estado == 'PRELIQUIDACION' or factura.estado == 'DEVUELTA':
            texto += ". Revisa el PDF y, cuando esté bien, envíasela al cliente."
        messages.success(request, texto + ".")
        return redirect(reverse('gestion:detalle_factura', args=[factura.pk]) + '#revisar')


class DetalleFacturaView(AdministradorRequiredMixin, View):
    """
    El expediente de la factura: sus órdenes y el total, los datos, la
    factura electrónica (número, XML, PDF oficial), los otros adjuntos, qué
    se le copia al cliente, el envío y su historial de correos.
    """
    acceso = 'facturacion.ver'
    acceso_escribir = 'facturacion.preliquidar'
    template_name = 'gestion/detalle_factura.html'

    @staticmethod
    def _correos_fe(request, factura):
        """
        Los correos a los que va la factura electrónica (campos `fe_correos` y
        `fe_copias`). Si hay alguno mal escrito o ninguno, avisa y devuelve
        (None, None). Los de facturación quedan guardados en la factura.
        """
        errores = []
        correos = _correos_validos(request.POST.get('fe_correos'), errores, 'del cliente')
        copias = _correos_validos(request.POST.get('fe_copias'), errores, 'en copia')
        if not correos and not errores:
            errores.append("Escribe al menos un correo del cliente para enviarle la factura electrónica.")
        if errores:
            messages.error(request, ' '.join(errores))
            return None, None
        nuevo = ', '.join(correos)
        if nuevo != factura.correo_facturacion:
            factura.correo_facturacion = nuevo[:Factura._meta.get_field('correo_facturacion').max_length]
            factura.save(update_fields=['correo_facturacion'])
        return correos, copias

    def get(self, request, pk):
        factura = get_object_or_404(
            solo_cartera(Factura.objects.select_related('cliente', 'creada_por'), request.user), pk=pk)
        lineas = _lineas_con_detalle(factura)
        puede_facturar = tiene_acceso(request.user, 'facturacion.facturar')
        revision = factura.revision_vigente
        return render(request, self.template_name, {
            'factura': factura,
            'lineas': lineas,
            'actas': list(factura.actas_firmadas()),
            'adjuntos': list(factura.otros_adjuntos),
            'informes': list(factura.informes),
            # El proceso (nov-2026): etapas, rastro y qué puede hacer quien mira.
            'etapas': factura.etapas(),
            'eventos': list(factura.eventos.select_related('por')),
            'comercial': factura.comercial,
            'puede_facturar': puede_facturar,
            'puede_preliquidar': tiene_acceso(request.user, 'facturacion.preliquidar'),
            'puede_editar': puede_facturar or factura.la_edita_la_comercial,
            'copias': _copias_de(factura),
            # El enlace del cliente: el vigente, su dirección y el historial de envíos.
            'revision': revision,
            'enlace': (request.build_absolute_uri(reverse('gestion:revision_cliente', args=[revision.token]))
                       if revision else ''),
            'revisiones': list(factura.revisiones.select_related('enviada_por')),
            'documentos_cliente': aprobacion.documentos_para_el_cliente(factura),
            'correos_cliente': factura.correo_facturacion or _correo_facturacion_de(factura.cliente),
            'numero_externo_sin_prefijo': _sin_prefijo_sms(factura.numero_externo),
            # Enviarle la factura electrónica al cliente (23-nov-2026).
            'envio_fe': aprobacion.ultimo_envio_fe(factura),
            'copias_texto': ', '.join(_copias_de(factura)),
            'apartes': list(factura.apartes.order_by('numero').prefetch_related('lineas__conceptos')),
        })

    def post(self, request, pk):
        factura = get_object_or_404(solo_cartera(Factura.objects.select_related('cliente'), request.user), pk=pk)
        volver = redirect('gestion:detalle_factura', pk=pk)
        puede_facturar = tiene_acceso(request.user, 'facturacion.facturar')

        # ---- El proceso (nov-2026, simple) ----
        es_suya = factura.la_edita_la_comercial or factura.estado == 'APROBADA'
        if 'submit_enviar_cliente' in request.POST:
            # La comercial (o la administradora) le manda el enlace al cliente.
            if factura.en_facturacion or factura.es_aparte:
                messages.error(request, f"{factura.codigo} no se le envía al cliente desde aquí"
                                        + (": va con su global." if factura.es_aparte else ": ya está en facturación."))
                return volver
            errores = []
            correos = _correos_validos(request.POST.get('correo_facturacion'), errores, 'de facturación')
            factura.copiar_a_comercial = bool(request.POST.get('copiar_a_comercial'))
            factura.correos_copia = ', '.join(_correos_validos(request.POST.get('correos_copia'), errores, 'en copia'))
            if errores:
                messages.error(request, ' '.join(errores))
                return volver
            if correos:
                factura.correo_facturacion = ', '.join(correos)
            factura.save(update_fields=['copiar_a_comercial', 'correos_copia', 'correo_facturacion'])
            aprobacion.enviar_a_revision(request, factura, correos, _copias_de(factura))
            return volver

        if 'submit_volver' in request.POST:
            # Anular el enlace abierto, o descartar la aprobación, para corregir.
            if factura.estado not in ('ESPERANDO_CLIENTE', 'APROBADA') or factura.es_aparte:
                messages.error(request, f"{factura.codigo} no está esperando al cliente ni aprobada.")
                return volver
            motivo = (request.POST.get('motivo') or '').strip()
            aprobacion.volver_a_preliquidacion(
                request, factura, motivo or ('Se anuló el enlace del cliente para corregir la preliquidación.'
                                             if factura.estado == 'ESPERANDO_CLIENTE'
                                             else 'Se descartó la aprobación del cliente para corregir la preliquidación.'))
            messages.warning(request, f"{factura.codigo} volvió a preliquidación. Corrígela y vuelve a enviársela al cliente.")
            return volver

        if 'submit_instrucciones' in request.POST or 'submit_lista' in request.POST:
            # Aprobada por el cliente: la comercial deja las instrucciones y la pasa.
            instrucciones = (request.POST.get('concepto_facturacion') or '').strip()
            if 'submit_lista' in request.POST:
                if factura.estado != 'APROBADA' or factura.es_aparte:
                    messages.error(request, f"{factura.codigo} pasa a «Lista para facturar» solo cuando el cliente la aprobó.")
                    return volver
                if not instrucciones:
                    messages.error(request, "Escribe las instrucciones para facturar: es lo que la administradora "
                                            "necesita para hacer la factura electrónica.")
                    return volver
                aprobacion.pasar_a_lista(request, factura, instrucciones)
                return volver
            if factura.en_facturacion and not puede_facturar:
                messages.error(request, f"{factura.codigo} ya está en facturación: las instrucciones las corrige la administradora.")
                return volver
            factura.concepto_facturacion = instrucciones
            factura.save(update_fields=['concepto_facturacion'])
            messages.success(request, "Instrucciones guardadas.")
            return volver

        if 'submit_devolver' in request.POST:
            if not puede_facturar:
                messages.error(request, "Devolverla a la comercial lo hace la administradora.")
                return volver
            if factura.estado != 'LISTA':
                messages.error(request, f"{factura.codigo} no está lista para facturar.")
                return volver
            nota = (request.POST.get('nota') or '').strip()
            if not nota:
                messages.error(request, "Para devolvérsela a la comercial escribe qué hay que completar.")
                return volver
            aprobacion.devolver_a_comercial(request, factura, nota)
            return volver

        if 'submit_enviar_fe' in request.POST:
            # Enviarle (o reenviarle) al cliente la factura electrónica ya subida.
            if not puede_facturar:
                messages.error(request, "La factura electrónica se la envía al cliente la administradora.")
                return volver
            correos, copias = self._correos_fe(request, factura)
            if correos is None:
                return volver
            if aprobacion.enviar_factura_electronica(request, factura, correos, copias):
                messages.success(request, f"Factura electrónica {factura.numero_externo or factura.codigo} "
                                          f"enviada a {', '.join(correos)}.")
            return volver

        if 'submit_electronica' in request.POST or 'submit_realizada' in request.POST:
            if not puede_facturar:
                messages.error(request, "La factura electrónica la registra la administradora.")
                return volver
            marcar = 'submit_realizada' in request.POST
            # La casilla «Enviarle al cliente la FEV y el XML»: los correos se
            # revisan ANTES de marcarla, para no dejarla a medias.
            enviar = marcar and factura.fe_realizada_en is None and bool(request.POST.get('enviar_fe'))
            correos_fe = copias_fe = ()
            if enviar:
                correos_fe, copias_fe = self._correos_fe(request, factura)
                if correos_fe is None:
                    return volver
            if marcar and factura.estado not in ('LISTA', 'FACTURADA'):
                messages.error(request, f"{factura.codigo} todavía no está lista para facturar: la comercial "
                                        "tiene que pasarla cuando el cliente la apruebe.")
                return volver
            numero = _numero_sms(request.POST.get('numero_externo'))
            if request.FILES.get('xml'):
                factura.xml = request.FILES['xml']
            if request.FILES.get('pdf_oficial'):
                factura.pdf_oficial = request.FILES['pdf_oficial']
            if marcar and not numero:
                messages.error(request, "Pon el número SMS de la factura electrónica.")
                return volver
            if marcar and not factura.pdf_oficial:
                messages.error(request, "Sube la FEV (el PDF de la factura electrónica) para darla por facturada.")
                return volver
            factura.numero_externo = numero
            # Trazabilidad: quién dijo que ya está hecha, y cuándo. Se marca una vez.
            if marcar and factura.fe_realizada_en is None:
                factura.fe_realizada_por = request.user
                factura.fe_realizada_en = timezone.now()
                factura.estado = 'FACTURADA'
                factura.save()
                _registrar_evento(factura, f"Facturada · {numero}", request.user, 'FACTURADA',
                                  'Con FEV' + (' y XML' if factura.xml else ' (falta el XML)'))
                comercial = factura.comercial
                if comercial is not None and comercial != request.user and comercial.email:
                    _correo_proceso(request, factura, [comercial.email],
                                    f"{factura.codigo} · Facturada · {factura.cliente.nombre}",
                                    [f"{_nombre_de(request.user)} facturó la preliquidación {factura.codigo}: "
                                     f"factura electrónica {numero}.", ""] + _resumen_para_correo(factura))
                enviada = enviar and aprobacion.enviar_factura_electronica(request, factura, correos_fe, copias_fe)
                messages.success(request, f"{factura.codigo} facturada: {numero}"
                                          + (f", y enviada al cliente ({', '.join(correos_fe)})" if enviada else "")
                                          + ("" if factura.xml else ". Ojo: falta subir el XML") + ".")
                return volver
            messages.success(request, "Datos de la factura electrónica guardados.")
            factura.save()
            return volver

        if 'submit_subir' in request.POST:
            # Las marcas del expediente NO se guardan (son de cada envío): aquí
            # solo se suben los archivos que falten.
            campos = []
            for campo in ('archivo_orden_compra', 'archivo_orden_pedido'):
                archivo = request.FILES.get(campo)
                if archivo:
                    setattr(factura, campo, archivo)
                    campos.append(campo)
            if campos:
                factura.save(update_fields=campos)
            otros = request.FILES.getlist('otros_archivos')
            for archivo in otros:
                AdjuntoFactura.objects.create(factura=factura, nombre=archivo.name[:150],
                                              archivo=archivo)
            informes = request.FILES.getlist('informes_archivos')
            for archivo in informes:
                AdjuntoFactura.objects.create(factura=factura, tipo='INFORME',
                                              nombre=archivo.name[:150], archivo=archivo)
            n = len(campos) + len(otros) + len(informes)
            messages.success(request, f"{n} archivo(s) subido(s)." if n
                             else "No elegiste ningún archivo para subir.")
            return volver

        if 'submit_adjunto' in request.POST:
            archivo = request.FILES.get('archivo')
            if not archivo:
                messages.error(request, "Elige el archivo que quieres adjuntar.")
                return volver
            nombre = (request.POST.get('nombre') or '').strip() or archivo.name
            AdjuntoFactura.objects.create(factura=factura, nombre=nombre[:150], archivo=archivo)
            messages.success(request, f"Adjunto «{nombre}» agregado.")
            return volver

        if 'submit_quitar_adjunto' in request.POST:
            adjunto = factura.adjuntos.filter(pk=request.POST.get('adjunto') or 0).first()
            if adjunto is not None:
                adjunto.archivo.delete(save=False)
                adjunto.delete()
                messages.success(request, "Adjunto quitado.")
            return volver

        if 'submit_eliminar' in request.POST:
            # La comercial borra su preliquidación mientras es suya; después, quien factura.
            if not es_suya and not puede_facturar:
                messages.error(request, f"{factura.codigo} ya está en facturación: solo la administradora "
                                        "la elimina.")
                return volver
            if factura.es_aparte:
                messages.error(request, f"{factura.codigo} es un PDF aparte: se quita desde su global "
                                        f"{factura.principal.codigo}, desmarcando «facturar en PDF aparte».")
                return volver
            codigo, n = factura.codigo, factura.lineas.count()
            for adjunto in factura.adjuntos.all():
                adjunto.archivo.delete(save=False)
            n_apartes = factura.apartes.count()
            factura.delete()
            messages.warning(request, f"Factura {codigo} eliminada"
                                      + (f" con sus {n_apartes} PDF(s) aparte" if n_apartes else "")
                                      + f": sus {n} orden(es) vuelven a poder facturarse.")
            return redirect('gestion:lista_facturas')

        messages.error(request, "No se reconoció la acción enviada.")
        return volver



# Las casillas «qué ve el cliente» de la factura, una por adjunto de siempre.
COPIAR_FACTURA = tuple(f'copiar_{clave}' for clave, _ in ADJUNTOS_FACTURA)


def _nombre_archivo(campo):
    """El nombre del archivo subido, sin las carpetas."""
    return os.path.basename(campo.name) if campo else ''


def _lineas_con_detalle(factura):
    """Las líneas de la factura con placa, fecha, sede y servicios de cada orden."""
    lineas = list(factura.lineas
                  .select_related('orden__cliente', 'orden__programacion_origen__sede_cliente',
                                  'orden__programacion_origen__tercero')
                  .prefetch_related('orden__recorridos__vehiculo', 'conceptos'))
    for l in lineas:
        l.conceptos_lista = list(l.conceptos.all())
        recorridos = list(l.orden.recorridos.all())
        l.placa = ', '.join(sorted({r.vehiculo.placa for r in recorridos if r.vehiculo_id}))
        l.servicio = min((r.fecha_recorrido for r in recorridos), default=None)
        datos = _lugar_y_servicios(l.orden)
        l.sede, l.direccion, l.servicios = datos['sede'], datos['direccion'], datos['servicios']
    return lineas


def _lleva_desglose(cliente, facturables, marcadas):
    """
    ¿Las órdenes marcadas salen en la tabla de D1 (y se le guardan sus seis
    datos)? Solo si TODAS son de sus sedes con formato propio: es la misma
    regla de Factura.formato. Los seis datos se muestran, no se suman.
    """
    sedes = [facturables[n]['sede'] for n in marcadas if n in facturables]
    return _formato_de_cliente(cliente, sedes) == 'd1'


def _detalle_d1_del_post(request, numero):
    """Los seis datos del formato de D1 que vengan del formulario para esa orden."""
    from decimal import InvalidOperation
    valores = {}
    for campo in ('peso_organicos', 'unitario_organicos', 'peso_peligrosos',
                  'unitario_peligrosos', 'flete', 'destruccion'):
        crudo = (request.POST.get(f'{campo}_{numero}') or '').strip()
        crudo = crudo.replace('$', '').replace('.', '').replace(',', '.')
        try:
            valores[campo] = Decimal(crudo) if crudo else Decimal('0')
        except InvalidOperation:
            valores[campo] = Decimal('0')
    return valores


def _formato_de(factura, lineas):
    """
    El formato de preliquidación de esa factura: el propio del cliente si le
    toca y todas sus sedes aplican, o '' (el de siempre). Ver gestion/formatos.py.
    """
    return factura.formato([l.sede for l in lineas])


def _html_factura(factura, lineas, total, provisional=False):
    """El HTML del PDF interno (misma plantilla para el PDF y para la vista previa en vivo)."""
    template = get_template('gestion/factura_pdf.html')
    logo_path = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
    with open(logo_path, 'rb') as fh:
        logo_b64 = 'data:image/png;base64,' + base64.b64encode(fh.read()).decode('utf-8')
    return template.render({'factura': factura, 'lineas': lineas, 'logo_b64': logo_b64,
                            'total': total, 'hoy': timezone.localdate(),
                            'formato': _formato_de(factura, lineas),
                            'provisional': provisional})


def _pdf_factura(factura, request=None):
    """El PDF interno de la factura, generado al momento (no se guarda)."""
    html = _html_factura(factura, _lineas_con_detalle(factura), factura.total)
    return HTML(string=html, base_url=request.build_absolute_uri() if request else None).write_pdf()


class FacturaPreviaView(AdministradorRequiredMixin, View):
    """
    Vista previa EN VIVO del PDF mientras se arma la factura: recibe el
    formulario tal como va (sin guardar nada) y devuelve el HTML de la misma
    plantilla del PDF. El formulario la pide cada vez que algo cambia.
    """
    acceso = 'facturacion.preliquidar'
    def post(self, request):
        from decimal import Decimal, InvalidOperation
        from django.db.models import Max
        factura = solo_cartera(Factura.objects.all(), request.user).filter(pk=request.POST.get('factura') or 0).first()
        cliente = (factura.cliente if factura
                   else clientes_de(request.user).filter(pk=request.POST.get('cliente') or 0).first())
        if cliente is None:
            return HttpResponse('<p style="font-family:Helvetica,Arial;color:#51606E;padding:2rem;'
                                'text-align:center">Elige el cliente para ver la vista previa.</p>')
        from django.utils.dateparse import parse_date
        borrador = factura or Factura(cliente=cliente, creada_en=timezone.now())
        crudo = (request.POST.get('numero') or '').strip()
        if crudo.isdigit() and int(crudo) >= 1:
            borrador.numero = int(crudo)
        elif factura is None:
            borrador.numero = (Factura.objects.aggregate(m=Max('numero'))['m'] or 0) + 1
        fecha = parse_date((request.POST.get('fecha_emision') or '').strip())
        if fecha is not None:
            borrador.fecha_emision = fecha
        # Las observaciones internas quedan FUERA a propósito: no van al PDF.
        borrador.descripcion = (request.POST.get('descripcion') or '').strip()
        borrador.correo_facturacion = ', '.join(
            c for valor in request.POST.getlist('correo_facturacion')
            for c in _lista_correos(valor))
        borrador.observaciones_internas = ''
        borrador.numero_externo = factura.numero_externo if factura else ''

        marcadas = {int(x) for x in request.POST.getlist('ordenes') + request.POST.getlist('ordenes_adicional')
                    if str(x).isdigit()}
        por_facturar, ya_facturadas, _ = _ordenes_para_facturar(cliente, factura)
        facturables = {f['orden'].pk: f for f in por_facturar + ya_facturadas}
        # ¿La vista previa de UN PDF aparte? Viene la orden, cuál de sus
        # conceptos, y su posición entre los aparte (para el número provisional).
        aparte_orden = request.POST.get('aparte_orden')
        if aparte_orden:
            numero = int(aparte_orden) if aparte_orden.isdigit() else 0
            fila = facturables.get(numero)
            conceptos, _ = _conceptos_del_post(request, numero) if fila else ([], [])
            idx = int(request.POST.get('aparte_idx') or -1)
            if fila is None or not (0 <= idx < len(conceptos)):
                return HttpResponse('<p style="font-family:Helvetica,Arial;color:#51606E;padding:2rem;'
                                    'text-align:center">Este PDF aparte ya no existe.</p>')
            concepto = conceptos[idx]
            hijo = (Factura.objects.filter(pk=concepto['aparte_pk'], principal=factura).first()
                    if factura is not None and concepto['aparte_pk'] else None)
            aparte = Factura(cliente=cliente, principal=factura or borrador,
                             fecha_emision=borrador.fecha_emision,
                             correo_facturacion=borrador.correo_facturacion)
            n = int(request.POST.get('aparte_n') or 1)
            aparte.numero = hijo.numero if hijo is not None else (
                (Factura.objects.aggregate(m=Max('numero'))['m'] or 0) + n + (1 if factura is None else 0))
            linea = LineaFactura(orden=fila['orden'], precio=Decimal('0'), lleva_global=False)
            linea.placa, linea.servicio = fila['placa'], fila['servicio']
            linea.sede, linea.direccion, linea.servicios = fila['sede'], fila['direccion'], fila['servicios']
            linea.conceptos_lista = [ConceptoFactura(descripcion=concepto['descripcion'],
                                                     precio=concepto['precio'])]
            return HttpResponse(_html_factura(aparte, [linea], concepto['precio'],
                                              provisional=hijo is None))
        lineas, total = [], Decimal('0')
        desglose = _lleva_desglose(cliente, facturables, marcadas)
        for numero in sorted(marcadas):
            fila = facturables.get(numero)
            if fila is None:
                continue
            crudo = (request.POST.get(f'precio_{numero}') or '').strip()
            crudo = crudo.replace('$', '').replace('.', '').replace(',', '.')
            try:
                precio = Decimal(crudo) if crudo else Decimal('0')
            except InvalidOperation:
                precio = Decimal('0')
            linea = LineaFactura(orden=fila['orden'], precio=precio,
                                 observaciones=(request.POST.get(f'observaciones_{numero}') or '').strip()[:255])
            if desglose:
                for campo, valor in _detalle_d1_del_post(request, numero).items():
                    setattr(linea, campo, valor)
            linea.placa, linea.servicio = fila['placa'], fila['servicio']
            linea.sede, linea.direccion, linea.servicios = fila['sede'], fila['direccion'], fila['servicios']
            # Los marcados «PDF aparte» no van en este PDF: tienen el suyo.
            conceptos = [c for c in _conceptos_del_post(request, numero)[0] if not c['aparte']]
            linea.conceptos_lista = [ConceptoFactura(descripcion=c['descripcion'], precio=c['precio'])
                                     for c in conceptos]
            lineas.append(linea)
            total += precio + sum((c['precio'] for c in conceptos), Decimal('0'))
        return HttpResponse(_html_factura(borrador, lineas, total, provisional=factura is None))


class FacturaPDFView(AdministradorRequiredMixin, View):
    """El PDF interno: con ?ver=1 se muestra en la página (vista previa); sin él se descarga."""
    acceso = 'facturacion.ver'
    def get(self, request, pk):
        factura = get_object_or_404(solo_cartera(Factura.objects.all(), request.user), pk=pk)
        respuesta = HttpResponse(_pdf_factura(factura, request), content_type='application/pdf')
        ver = bool(request.GET.get('ver'))
        modo = 'inline' if ver else 'attachment'
        respuesta['Content-Disposition'] = f'{modo}; filename="factura_{factura.codigo}.pdf"'
        if ver:
            # La vista previa vive en un <iframe> de la misma página. Django
            # manda X-Frame-Options: DENY por defecto y el navegador se niega a
            # pintarla ahí (el PDF se genera bien, pero el marco sale en error).
            # Se permite SOLO el mismo origen, y solo en modo vista previa.
            respuesta['X-Frame-Options'] = 'SAMEORIGIN'
        return respuesta


def _excel_factura(factura):
    """
    La misma factura, en Excel, siguiendo el formato del PDF: logo, cabecera de
    SOLMED, número en rojo, secciones azules y las mismas columnas. Los precios
    van como NÚMERO (no como texto) para que la hoja sirva para cuadrar cuentas.
    """
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as ImagenExcel
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    AZUL, BANDA, ROJO, GRIS = '2C4D9E', 'EDF1FA', 'C00000', '444444'
    lineas = _lineas_con_detalle(factura)

    libro = Workbook()
    hoja = libro.active
    hoja.title = factura.codigo
    hoja.sheet_view.showGridLines = False
    hoja.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    hoja.page_setup.fitToWidth = 1
    hoja.page_setup.fitToHeight = 0

    azul = Side(style='thin', color=AZUL)
    marco = Border(left=azul, right=azul, top=azul, bottom=azul)

    def escribir(ref, valor, *, negrita=False, color='000000', tam=10, h='left',
                 formato=None, relleno=None, borde=False, ajuste=False, fusion=None):
        """Escribe una celda (o un rango fusionado) con el estilo de la factura."""
        if fusion:
            hoja.merge_cells(fusion)
        celda = hoja[ref]
        celda.value = valor
        celda.font = Font(name='Calibri', bold=negrita, color=color, size=tam)
        celda.alignment = Alignment(horizontal=h, vertical='center', wrap_text=ajuste)
        if formato:
            celda.number_format = formato
        # En un rango fusionado el relleno y el borde hay que ponerlos celda por
        # celda: si no, el color se corta y el marco sale roto.
        for fila in (hoja[fusion] if fusion else ((celda,),)):
            for c in fila:
                if relleno:
                    c.fill = PatternFill('solid', fgColor=relleno)
                if borde:
                    c.border = marco
        return celda

    formato = _formato_de(factura, lineas)
    # La última columna depende del formato: D1 llega hasta la M.
    fin_col = 'M' if formato == 'd1' else ('G' if formato == 'mecanicos' else 'F')

    def banda(fila, texto):
        escribir(f'A{fila}', texto, negrita=True, color=AZUL, tam=10, h='center',
                 relleno=BANDA, borde=True, fusion=f'A{fila}:{fin_col}{fila}')
        hoja.row_dimensions[fila].height = 18

    def etiqueta(ref, texto, fusion=None):
        escribir(ref, texto, negrita=True, color=AZUL, tam=9, borde=True,
                 ajuste=True, fusion=fusion)

    for columna, ancho in zip('ABCDEF', (14, 13, 44, 15, 14, 18)):
        hoja.column_dimensions[columna].width = ancho

    # ---------------- Cabecera (la misma del acta GO-F-04) ----------------
    hoja.merge_cells('A1:B5')
    logo = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
    if os.path.exists(logo):
        imagen = ImagenExcel(logo)
        imagen.width = imagen.height = 82
        hoja.add_image(imagen, 'A1')
    escribir('C1', 'SOLUCIONES MEDIOAMBIENTALES S.A.S.\nSOLMED S.A.S.\nNIT 830.514.597-2',
             negrita=True, color=AZUL, tam=10, h='center', ajuste=True, fusion='C1:C5')
    escribir('D1', 'PRELIQUIDACIÓN', negrita=True, color=AZUL, tam=9, h='center',
             relleno=BANDA, borde=True, fusion=f'D1:{fin_col}1')
    escribir('D2', factura.codigo, negrita=True, color=ROJO, tam=18, h='center',
             borde=True, fusion=f'D2:{fin_col}2')
    for i, (clave, valor) in enumerate((('Documento', 'Preliquidación interna'),
                                        ('Fecha', factura.fecha_emision),
                                        ('Electrónica', factura.numero_externo or '—')), start=3):
        etiqueta(f'D{i}', clave)
        celda = escribir(f'E{i}', valor, tam=9, borde=True, fusion=f'E{i}:{fin_col}{i}')
        if clave == 'Fecha':
            celda.number_format = 'DD/MM/YYYY'
    for fila in range(1, 6):
        hoja.row_dimensions[fila].height = 19
    hoja.row_dimensions[2].height = 26

    escribir('A6', 'Preliquidación interna para elaborar la factura electrónica · '
                   'No es una factura de venta',
             color=AZUL, tam=8, h='center', fusion=f'A6:{fin_col}6')
    hoja.row_dimensions[6].height = 16

    # ---------------- Cliente ----------------
    fila = 7
    banda(fila, 'CLIENTE')
    cliente = factura.cliente
    direccion = cliente.contab_domicilio_fiscal or ', '.join(
        x for x in (cliente.direccion, cliente.ciudad) if x)
    datos = (
        ('Empresa', cliente.nombre, 'NIT', cliente.identificacion),
        ('Dirección', direccion or '—', 'Teléfono', cliente.telefono or '—'),
        ('Correos de facturación', factura.correo_facturacion or '—', '', ''),
    )
    for k1, v1, k2, v2 in datos:
        fila += 1
        etiqueta(f'A{fila}', k1, fusion=f'A{fila}:B{fila}')
        if k2:
            escribir(f'C{fila}', v1, tam=9, borde=True, ajuste=True)
            etiqueta(f'D{fila}', k2)
            escribir(f'E{fila}', v2, tam=9, borde=True, ajuste=True, fusion=f'E{fila}:F{fila}')
        else:
            # Sin pareja a la derecha, el valor ocupa lo que queda de la fila.
            escribir(f'C{fila}', v1, tam=9, borde=True, ajuste=True, fusion=f'C{fila}:{fin_col}{fila}')
        hoja.row_dimensions[fila].height = 17

    # ---------------- Órdenes facturadas ----------------
    # Dos clientes piden su propia tabla (ver gestion/formatos.py); el resto
    # sigue con la de siempre.
    fila += 1
    banda(fila, 'ÓRDENES DE SERVICIO FACTURADAS')
    fila += 1
    if formato == 'd1':
        # 13 columnas: se ensancha la hoja y se escriben dos pisos de cabecera.
        for columna, ancho in zip('GHIJKLM', (12, 12, 12, 12, 12, 12, 14)):
            hoja.column_dimensions[columna].width = ancho
        grupos = (('E', 'G', 'Orgánicos'), ('H', 'J', 'Peligrosos'))
        for desde, hasta, titulo in grupos:
            escribir(f'{desde}{fila}', titulo, negrita=True, color=AZUL, tam=9, h='center',
                     relleno=BANDA, borde=True, fusion=f'{desde}{fila}:{hasta}{fila}')
        for columna, titulo in (('A', 'Sede'), ('B', 'OS'), ('C', 'Vehículo'), ('D', 'Fecha'),
                                ('K', 'Flete'), ('L', 'Destrucción'), ('M', 'Total general')):
            escribir(f'{columna}{fila}', titulo, negrita=True, color=AZUL, tam=9, h='center',
                     relleno=BANDA, borde=True, fusion=f'{columna}{fila}:{columna}{fila + 1}')
        fila += 1
        for columna, titulo in (('E', 'Peso'), ('F', 'V. unitario'), ('G', 'Total'),
                                ('H', 'Peso'), ('I', 'V. unitario'), ('J', 'Total')):
            escribir(f'{columna}{fila}', titulo, negrita=True, color=AZUL, tam=8, h='center',
                     relleno=BANDA, borde=True)
        hoja.row_dimensions[fila].height = 15
        for l in lineas:
            fila += 1
            escribir(f'A{fila}', l.sede or '—', tam=9, borde=True, ajuste=True)
            escribir(f'B{fila}', l.orden.numero_orden, negrita=True, tam=10, h='center',
                     formato='0', borde=True)
            escribir(f'C{fila}', l.placa or '—', tam=9, h='center', borde=True)
            celda = escribir(f'D{fila}', l.servicio, tam=9, h='center', borde=True)
            celda.number_format = 'DD/MM/YYYY'
            numeros = (('E', l.peso_organicos, '#,##0'), ('F', l.unitario_organicos, '"$"#,##0'),
                       ('G', l.total_organicos, '"$"#,##0'), ('H', l.peso_peligrosos, '#,##0'),
                       ('I', l.unitario_peligrosos, '"$"#,##0'), ('J', l.total_peligrosos, '"$"#,##0'),
                       ('K', l.flete, '"$"#,##0'), ('L', l.destruccion, '"$"#,##0'))
            for columna, valor, formato_numero in numeros:
                escribir(f'{columna}{fila}', valor, tam=9, h='right', formato=formato_numero, borde=True)
            escribir(f'M{fila}', l.precio, negrita=True, tam=10, h='right',
                     formato='"$"#,##0', borde=True)
            if l.observaciones:
                fila += 1
                escribir(f'A{fila}', '', borde=True)
                escribir(f'B{fila}', f'Observaciones: {l.observaciones}', tam=8, color=GRIS,
                         borde=True, ajuste=True, fusion=f'B{fila}:M{fila}')
    elif formato == 'mecanicos':
        titulos = (('A', 'Cliente', 'left'), ('B', 'Solicitud de servicio', 'center'),
                   ('C', 'Vehículo', 'center'), ('D', 'Remisión SOLMED', 'center'),
                   ('E', 'Fecha', 'center'), ('F', 'Descripción', 'left'), ('G', 'Total', 'right'))
        hoja.column_dimensions['F'].width = 34
        hoja.column_dimensions['G'].width = 16
        for columna, titulo, donde in titulos:
            escribir(f'{columna}{fila}', titulo, negrita=True, color=AZUL, tam=9,
                     h=donde, relleno=BANDA, borde=True, ajuste=True)
        hoja.row_dimensions[fila].height = 26
        for l in lineas:
            fila += 1
            # Siempre la empresa, no la sede (lo pidió Santiago, oct-2026).
            escribir(f'A{fila}', factura.cliente.nombre, tam=9, borde=True, ajuste=True)
            # Solicitud = las observaciones de la orden; remisión = nuestro número
            # de orden; descripción = la dirección de la sede (Santiago, oct-2026).
            escribir(f'B{fila}', l.observaciones or '—', tam=9, h='center', borde=True, ajuste=True)
            escribir(f'C{fila}', l.placa or '—', tam=9, h='center', borde=True)
            escribir(f'D{fila}', l.orden.numero_orden, negrita=True, tam=10, h='center',
                     formato='0', borde=True)
            celda = escribir(f'E{fila}', l.servicio, tam=9, h='center', borde=True)
            celda.number_format = 'DD/MM/YYYY'
            escribir(f'F{fila}', l.direccion or '—', tam=9, borde=True, ajuste=True)
            if l.lleva_global:
                escribir(f'G{fila}', l.precio, tam=10, h='right', formato='"$"#,##0', borde=True)
            else:
                escribir(f'G{fila}', '—', tam=10, h='right', borde=True)
            hoja.row_dimensions[fila].height = 26
            for c in l.conceptos_lista:
                fila += 1
                escribir(f'A{fila}', '', borde=True)
                escribir(f'B{fila}', f'Concepto adicional: {c.descripcion}', tam=9, borde=True,
                         ajuste=True, fusion=f'B{fila}:F{fila}')
                escribir(f'G{fila}', c.precio, tam=10, h='right', formato='"$"#,##0', borde=True)
    else:
        titulos = (('A', 'Orden', 'center'), ('B', 'Fecha', 'center'), ('C', 'Sede', 'left'),
                   ('D', 'Placa', 'center'), ('E', 'Peso', 'center'), ('F', 'Precio', 'right'))
        for columna, titulo, donde in titulos:
            escribir(f'{columna}{fila}', titulo, negrita=True, color=AZUL, tam=9,
                     h=donde, relleno=BANDA, borde=True)
        hoja.row_dimensions[fila].height = 17

        for l in lineas:
            fila += 1
            escribir(f'A{fila}', l.orden.numero_orden, negrita=True, tam=10, h='center',
                     formato='0', borde=True)
            celda = escribir(f'B{fila}', l.servicio, tam=9, h='center', borde=True)
            celda.number_format = 'DD/MM/YYYY'
            sede = l.sede or '—'
            escribir(f'C{fila}', f'{sede}\n{l.direccion}' if l.direccion else sede,
                     tam=9, borde=True, ajuste=True)
            escribir(f'D{fila}', l.placa or '—', tam=9, h='center', borde=True)
            escribir(f'E{fila}', l.peso or '—', tam=9, h='center', borde=True)
            if l.lleva_global:
                escribir(f'F{fila}', l.precio, tam=10, h='right', formato='"$"#,##0', borde=True)
            else:
                # Su global va en otra preliquidación: aquí la orden es referencia de sus conceptos.
                escribir(f'F{fila}', '—', tam=10, h='right', borde=True)
            hoja.row_dimensions[fila].height = 28 if l.direccion else 17
            if l.observaciones:
                fila += 1
                escribir(f'A{fila}', '', borde=True)
                escribir(f'B{fila}', f'Observaciones: {l.observaciones}', tam=8, color=GRIS,
                         borde=True, ajuste=True, fusion=f'B{fila}:F{fila}')
            for c in l.conceptos_lista:
                fila += 1
                escribir(f'A{fila}', '', borde=True)
                escribir(f'B{fila}', f'Concepto adicional: {c.descripcion}', tam=9, borde=True,
                         ajuste=True, fusion=f'B{fila}:E{fila}')
                escribir(f'F{fila}', c.precio, tam=10, h='right', formato='"$"#,##0', borde=True)
    if not lineas:
        fila += 1
        escribir(f'A{fila}', 'Esta factura no tiene órdenes.', tam=9, color=GRIS,
                 h='center', borde=True, fusion=f'A{fila}:{fin_col}{fila}')

    # ---------------- Total ----------------
    fila += 1
    cuantas = len(lineas)
    # El rótulo ocupa hasta dos columnas antes del final; el valor, las dos últimas.
    ultima, penultima = fin_col, chr(ord(fin_col) - 1)
    escribir(f'A{fila}', f"Total {cuantas} {'órdenes' if cuantas != 1 else 'orden'}",
             negrita=True, color=AZUL, tam=10, h='right', borde=True,
             fusion=f'A{fila}:{chr(ord(penultima) - 1)}{fila}')
    escribir(f'{penultima}{fila}', factura.total, negrita=True, tam=14, h='right',
             formato='"$"#,##0', borde=True, fusion=f'{penultima}{fila}:{ultima}{fila}')
    hoja.row_dimensions[fila].height = 24
    fila += 1
    escribir(f'A{fila}', 'Valores sin impuestos: los liquida el software de facturación electrónica.',
             color=AZUL, tam=8, h='right', borde=True, fusion=f'A{fila}:{ultima}{fila}')

    # (La descripción no va: es de la oficina, igual que en el PDF.)

    fila += 2
    escribir(f'A{fila}', f'SOLMED S.A.S. · Preliquidación interna {factura.codigo} · '
                         f'Generada el {timezone.localdate():%d-%m-%Y} por la plataforma SOLMED',
             negrita=True, color=AZUL, tam=8, h='center', fusion=f'A{fila}:{fin_col}{fila}')

    hoja.print_area = f'A1:{fin_col}{fila}'
    flujo = BytesIO()
    libro.save(flujo)
    return flujo.getvalue()


class FacturaExcelView(AdministradorRequiredMixin, View):
    """La factura en Excel, con el mismo formato del PDF."""
    acceso = 'facturacion.ver'
    def get(self, request, pk):
        factura = get_object_or_404(solo_cartera(Factura.objects.all(), request.user), pk=pk)
        respuesta = HttpResponse(
            _excel_factura(factura),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        respuesta['Content-Disposition'] = (
            f'attachment; filename="factura_{factura.codigo}.xlsx"')
        return respuesta



# ============================================================
#  DISPOSICIONES FINALES: gestor documental de los certificados de
#  disposición final, una carpeta por cliente (oct-2026). No se relacionan
#  con las órdenes: es un archivo con fecha (decisión de Santiago).
# ============================================================

from .models import CertificadoDisposicion

# Lo que se acepta: los gestores mandan PDF; a veces una foto del certificado.
EXTENSIONES_CERTIFICADO = ('.pdf', '.jpg', '.jpeg', '.png', '.webp')
TOPE_CERTIFICADO_MB = 20


def _rango_de_fechas(request):
    """«Desde» y «hasta» del GET como fechas (None si faltan o no son fechas)."""
    from django.utils.dateparse import parse_date

    def leer(campo):
        try:
            return parse_date((request.GET.get(campo) or '').strip())
        except ValueError:
            return None
    return leer('desde'), leer('hasta')


def _guardar_certificados(request, cliente):
    """
    Guarda los archivos del formulario como certificados de ese cliente, todos
    con la misma fecha. Devuelve cuántos guardó, o None si algo no sirve
    (el mensaje de error ya va puesto). O todos, o ninguno.
    """
    from django.utils.dateparse import parse_date
    try:
        fecha = parse_date((request.POST.get('fecha') or '').strip())
    except ValueError:
        fecha = None
    archivos = request.FILES.getlist('archivos')
    if fecha is None:
        messages.error(request, "Escribe la fecha del certificado.")
        return None
    if not archivos:
        messages.error(request, "Elige al menos un archivo.")
        return None
    for archivo in archivos:
        if os.path.splitext(archivo.name)[1].lower() not in EXTENSIONES_CERTIFICADO:
            messages.error(request, f"«{archivo.name}» no se puede subir: solo PDF o imagen (JPG, PNG, WEBP).")
            return None
        if archivo.size > TOPE_CERTIFICADO_MB * 1024 * 1024:
            messages.error(request, f"«{archivo.name}» pesa más de {TOPE_CERTIFICADO_MB} MB.")
            return None
    # El nombre escrito solo vale con un archivo; con varios, cada uno lleva el suyo.
    nombre = (request.POST.get('nombre') or '').strip()[:150] if len(archivos) == 1 else ''
    with transaction.atomic():
        for archivo in archivos:
            CertificadoDisposicion.objects.create(cliente=cliente, fecha=fecha, nombre=nombre,
                                                  archivo=archivo, subido_por=request.user)
    return len(archivos)


def _aviso_guardados(request, cliente, n):
    messages.success(request, f"{'Se guardó 1 certificado' if n == 1 else f'Se guardaron {n} certificados'} "
                              f"en la carpeta de {cliente.nombre}.")


class DisposicionesFinalesView(DisposicionFinalRequiredMixin, View):
    """
    Las carpetas: una por cliente, con cuántos certificados tiene y la fecha
    del último. Con «desde/hasta» las cifras se cuentan solo en ese rango.
    Desde aquí también se sube (eligiendo el cliente).
    """
    acceso = 'certificados.ver'
    acceso_escribir = 'certificados.gestionar'
    template_name = 'gestion/disposiciones_finales.html'

    def get(self, request):
        from django.db.models import Max
        q = (request.GET.get('q') or '').strip()
        ver = request.GET.get('ver') or 'todas'
        desde, hasta = _rango_de_fechas(request)

        en_rango = Q()
        if desde:
            en_rango &= Q(certificados_disposicion__fecha__gte=desde)
        if hasta:
            en_rango &= Q(certificados_disposicion__fecha__lte=hasta)
        clientes = clientes_de(request.user).annotate(
            n=Count('certificados_disposicion', filter=en_rango, distinct=True),
            ultima=Max('certificados_disposicion__fecha', filter=en_rango))
        if q:
            clientes = clientes.filter(Q(nombre__icontains=q) | Q(sigla__icontains=q)
                                       | Q(identificacion__icontains=q))
        if ver == 'con':
            clientes = clientes.filter(n__gt=0)
        # Las que tienen certificados primero (la más reciente arriba); luego el resto, por nombre.
        carpetas = sorted(clientes, key=lambda c: (c.n == 0, -(c.ultima.toordinal() if c.ultima else 0),
                                                   c.nombre.lower()))
        return render(request, self.template_name, {
            'carpetas': carpetas,
            'q': q, 'ver': ver, 'desde': desde, 'hasta': hasta,
            'n_certificados': solo_cartera(CertificadoDisposicion.objects.all(), request.user).count(),
            'n_con': clientes_de(request.user).filter(certificados_disposicion__isnull=False).distinct().count(),
            'clientes_todos': clientes_de(request.user).order_by('nombre').only('pk', 'nombre', 'identificacion'),
            'hoy': timezone.localdate(),
            **_contexto_envio_certificados(request),
        })

    def post(self, request):
        cliente = clientes_de(request.user).filter(pk=request.POST.get('cliente') or 0).first()
        if cliente is None:
            messages.error(request, "Elige el cliente de la carpeta.")
            return redirect('gestion:disposiciones_finales')
        n = _guardar_certificados(request, cliente)
        if n is None:
            return redirect('gestion:disposiciones_finales')
        _aviso_guardados(request, cliente, n)
        return redirect('gestion:carpeta_disposicion', pk=cliente.pk)


class CarpetaDisposicionView(DisposicionFinalRequiredMixin, View):
    """
    La carpeta de UN cliente: sus certificados, del más reciente al más viejo,
    agrupados por mes. Filtros: nombre, desde/hasta y el año (atajos).
    """
    acceso = 'certificados.ver'
    acceso_escribir = 'certificados.gestionar'
    template_name = 'gestion/carpeta_disposicion.html'

    def get(self, request, pk):
        cliente = get_object_or_404(clientes_de(request.user), pk=pk)
        q = (request.GET.get('q') or '').strip()
        anio = request.GET.get('anio') or ''
        desde, hasta = _rango_de_fechas(request)
        todos = cliente.certificados_disposicion.all()
        certificados = todos.select_related('subido_por')
        if q:
            certificados = certificados.filter(Q(nombre__icontains=q) | Q(archivo__icontains=q))
        if anio.isdigit():
            certificados = certificados.filter(fecha__year=int(anio))
        if desde:
            certificados = certificados.filter(fecha__gte=desde)
        if hasta:
            certificados = certificados.filter(fecha__lte=hasta)
        # Agrupados por mes, en el orden del modelo (más reciente primero).
        meses = []
        for c in certificados:
            mes = c.fecha.replace(day=1)
            if not meses or meses[-1]['mes'] != mes:
                meses.append({'mes': mes, 'certificados': []})
            meses[-1]['certificados'].append(c)
        filtrado = bool(q or anio or desde or hasta)
        return render(request, self.template_name, {
            'cliente': cliente,
            'meses': meses,
            'n_filtrados': sum(len(m['certificados']) for m in meses),
            'n_total': todos.count(),
            'anios': sorted({f.year for f in todos.values_list('fecha', flat=True)}, reverse=True),
            'q': q, 'anio': anio, 'desde': desde, 'hasta': hasta, 'filtrado': filtrado,
            'hoy': timezone.localdate(),
            **_contexto_envio_certificados(request, cliente),
        })

    def post(self, request, pk):
        cliente = get_object_or_404(clientes_de(request.user), pk=pk)
        n = _guardar_certificados(request, cliente)
        if n is not None:
            _aviso_guardados(request, cliente, n)
        return redirect('gestion:carpeta_disposicion', pk=cliente.pk)


class EliminarCertificadoDisposicionView(AdministradorRequiredMixin, View):
    """Quita un certificado de la carpeta (solo gestión, solo POST)."""
    acceso = 'certificados.eliminar'
    def post(self, request, pk):
        certificado = get_object_or_404(CertificadoDisposicion, pk=pk)
        cliente_pk, titulo = certificado.cliente_id, certificado.titulo
        certificado.delete()
        messages.success(request, f"Se quitó «{titulo}» de la carpeta.")
        return redirect('gestion:carpeta_disposicion', pk=cliente_pk)


# --- Enviar certificados por correo (oct-2026, pedido de la clienta) ---
# Un correo POR CLIENTE, solo con sus certificados, a sus correos (se sugiere
# el general y se puede cambiar a mano). Solo administradores y asesores, como
# el Centro de correos, en cuyo historial queda cada envío.

ASUNTO_CERTIFICADOS = "Certificados de disposición final - {cliente}"
MENSAJE_CERTIFICADOS = ("Buen día,\n\n"
                        "Adjuntamos los certificados de disposición final de sus residuos.")


def _contexto_envio_certificados(request, cliente=None):
    """Lo que necesita el popup de envío; con `cliente`, ese ya viene elegido."""
    return {
        'envio_asunto': ASUNTO_CERTIFICADOS,
        'envio_mensaje': MENSAJE_CERTIFICADOS,
        'envio_reply_to': ', '.join(getattr(settings, 'EMAIL_REPLY_TO', []) or []),
        'envio_cliente': cliente,
        'envio_volver': request.get_full_path(),
    }


class DatosEnvioCertificadosView(AsesorRequiredMixin, View):
    """
    Lo que pide el popup de envío, bajo demanda (nunca la lista entera):
      ?q=<texto>     clientes CON certificados que coinciden (máx. 8)
      ?cliente=<id>  ese cliente con su correo sugerido y sus certificados
    """
    acceso = 'certificados.gestionar'
    def get(self, request):
        cliente_pk = request.GET.get('cliente') or ''
        if cliente_pk.isdigit():
            cliente = get_object_or_404(clientes_de(request.user), pk=cliente_pk)
            return JsonResponse({'cliente': {
                'pk': cliente.pk, 'nombre': cliente.nombre,
                'nit': cliente.identificacion or '',
                'correo': cliente.email or '',
                'certificados': [
                    {'pk': c.pk, 'titulo': c.titulo, 'fecha': c.fecha.strftime('%d/%m/%Y'),
                     'mes': c.fecha.strftime('%Y-%m'), 'pdf': c.es_pdf}
                    for c in cliente.certificados_disposicion.all()],
            }})
        q = (request.GET.get('q') or '').strip()
        if len(q) < 2:
            return JsonResponse({'clientes': []})
        clientes = (clientes_de(request.user)
                    .filter(Q(nombre__icontains=q) | Q(sigla__icontains=q) | Q(identificacion__icontains=q))
                    .annotate(n=Count('certificados_disposicion'))
                    .filter(n__gt=0).order_by('nombre')[:8])
        return JsonResponse({'clientes': [
            {'pk': c.pk, 'nombre': c.nombre, 'nit': c.identificacion or '', 'n': c.n} for c in clientes]})


class EnviarCertificadosView(AsesorRequiredMixin, View):
    """
    Envía los certificados marcados: un correo por cliente. Primero se valida
    TODO (correos, que cada certificado sea de su cliente, el peso); si algo
    falla no sale ninguno. Cada envío queda en el historial del Centro de
    correos, también los que el servidor rechace.
    """
    acceso = 'certificados.gestionar'
    def post(self, request):
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email
        volver = request.POST.get('volver') or reverse('gestion:disposiciones_finales')
        if not volver.startswith('/'):
            volver = reverse('gestion:disposiciones_finales')
        asunto = (request.POST.get('asunto') or '').strip()[:200]
        mensaje = (request.POST.get('mensaje') or '').strip()
        responder_a = (request.POST.get('responder_a') or '').strip()
        errores, envios = [], []
        if not asunto:
            errores.append("Escribe el asunto del correo.")
        for c in _lista_correos(responder_a):
            try:
                validate_email(c)
            except ValidationError:
                errores.append(f"«{c}» no es un correo válido para las respuestas.")
        pks = [int(x) for x in request.POST.getlist('cliente') if str(x).isdigit()]
        if not pks:
            errores.append("Elige al menos un cliente.")
        for cliente in clientes_de(request.user).filter(pk__in=pks).order_by('nombre'):
            correos = _lista_correos(request.POST.get(f'destinatarios_{cliente.pk}'))
            if not correos:
                errores.append(f"Escribe al menos un correo para {cliente.nombre}.")
            for c in correos:
                try:
                    validate_email(c)
                except ValidationError:
                    errores.append(f"«{c}» ({cliente.nombre}) no es un correo válido.")
            ids = [int(x) for x in request.POST.getlist(f'certificados_{cliente.pk}') if str(x).isdigit()]
            # Solo los de ESTE cliente: nunca se cuela el certificado de otro.
            certificados = list(cliente.certificados_disposicion.filter(pk__in=ids))
            if not certificados:
                errores.append(f"Marca al menos un certificado de {cliente.nombre}.")
                continue
            resueltos = [_resolver_adjunto_correo(f'certificado:{c.pk}') for c in certificados]
            if any(r is None for r in resueltos):
                errores.append(f"Un certificado de {cliente.nombre} ya no tiene su archivo.")
                continue
            peso = sum(_peso_adjunto(r) for r in resueltos)
            if peso > PESO_MAX_ADJUNTOS:
                errores.append(
                    f"Los certificados de {cliente.nombre} pesan ≈ {peso / (1024 * 1024):.1f} MB "
                    f"(límite práctico: {PESO_MAX_ADJUNTOS // (1024 * 1024)} MB). Envíalos en dos partes.")
                continue
            envios.append((cliente, correos, certificados, resueltos))
        if errores:
            for e in errores:
                messages.error(request, e)
            messages.info(request, "No se envió ningún correo.")
            return redirect(volver)

        enviados, fallidos = [], []
        for cliente, correos, certificados, resueltos in envios:
            asunto_cliente = asunto.replace('{cliente}', cliente.nombre)[:200]
            registro = EnvioCorreo(
                cliente=cliente, destinatarios=', '.join(correos), asunto=asunto_cliente,
                mensaje=mensaje or MENSAJE_CERTIFICADOS,
                adjuntos=[f'certificado:{c.pk}' for c in certificados],
                adjuntos_detalle=[r['linea'][2:] for r in resueltos],
                responder_a=responder_a, enviado_por=request.user)
            try:
                _armar_correo_envio(correos, asunto_cliente, mensaje or MENSAJE_CERTIFICADOS,
                                    resueltos, cliente, responder_a).send(fail_silently=False)
            except Exception as e:
                registro.estado, registro.error = 'FALLIDO', str(e)
                fallidos.append(cliente.nombre)
            else:
                enviados.append(cliente.nombre)
            registro.save()
        if enviados:
            messages.success(request, (f"Se envió el correo a {enviados[0]}." if len(enviados) == 1 else
                                       f"Se enviaron {len(enviados)} correos: {', '.join(enviados)}."))
        if fallidos:
            messages.error(request, f"El servidor de correo rechazó el envío a {', '.join(fallidos)}. "
                                    f"Quedó registrado en el Centro de correos para reenviarlo.")
        return redirect(volver)


# ============================================================
#  CARPETA DEL PESV (oct-2026): preoperacionales y encuestas de cierre,
#  mes a mes, para que la SISO lleve la trazabilidad y tome decisiones.
#  El tablero solo muestra el mes en curso; aquí se ve cualquier periodo.
# ============================================================

def _entero_get(request, clave):
    try:
        return int(request.GET.get(clave) or 0)
    except ValueError:
        return 0


PESV_POR_PAGINA = 25
PESV_PESTANAS = (
    ('pre', 'Preoperacionales'),
    ('enc', 'Encuestas de cierre'),
    ('sin', 'Sin preoperacional'),
)


def _q_alerta_encuesta():
    """
    Las encuestas con alguna respuesta que exige atención, como consulta (la
    misma regla de EncuestaConductor.respuestas: «Sí» en fatiga, molestias y
    condición de riesgo; «No» en las demás).
    """
    q = Q()
    for campo in EncuestaConductor.CAMPOS_PREGUNTAS:
        q |= Q(**{campo: _respuesta_alerta(campo)})
    return q


def _respuesta_alerta(campo):
    return 'SI' if campo in EncuestaConductor.PREGUNTAS_ALERTA_SI else 'NO'


# Un preoperacional con hallazgos: no apto o con algún ítem en mal estado.
Q_HALLAZGO_PREOPERACIONAL = ~Q(dictamen='APTO') | Q(items__estado='M')


def _datos_pesv(request, completo=False):
    """
    Lo que la SISO revisa de un periodo: los preoperacionales y las encuestas
    de cierre de los servicios de esas fechas (por la FECHA DEL SERVICIO, no
    la del registro), con filtros por vehículo y conductor, el resumen del
    periodo, los ítems que más fallan y los servicios ya pasados que salieron
    SIN preoperacional. Es la misma fuente de la pantalla y del Excel.

    Rendimiento (oct-2026, pedido de Santiago): las cifras se calculan con
    conteos en la base, sin traer cada registro, y la pantalla solo carga la
    PÁGINA de la pestaña abierta (preoperacionales, encuestas o sin
    preoperacional), de a PESV_POR_PAGINA. Con `completo` (el Excel) se
    traen las tres listas enteras.
    """
    anio, mes, inicio, fin, a_medida = _periodo_centro(request)
    hoy = timezone.localdate()
    vehiculo_id = _entero_get(request, 'vehiculo')
    conductor_id = _entero_get(request, 'conductor')
    solo_hallazgos = request.GET.get('ver') == 'hallazgos'
    pestana = request.GET.get('pestana')
    if pestana not in dict(PESV_PESTANAS):
        pestana = 'pre'

    filtro = Q(recorrido__fecha_recorrido__range=(inicio, fin))
    if vehiculo_id:
        filtro &= Q(recorrido__vehiculo_id=vehiculo_id)
    if conductor_id:
        filtro &= Q(recorrido__conductor_id=conductor_id)
    # Los preoperacionales de los viajes de disposición agendados (oct-2026)
    # también son del PESV: su fecha y su vehículo salen del viaje, y su
    # conductor es quien lo diligenció.
    filtro_viaje = Q(viaje__fecha__range=(inicio, fin))
    if vehiculo_id:
        filtro_viaje &= Q(viaje__vehiculo_id=vehiculo_id)
    if conductor_id:
        filtro_viaje &= Q(diligenciado_por_id=conductor_id)
    relacionados = ('recorrido', 'recorrido__vehiculo', 'recorrido__conductor',
                    'recorrido__orden', 'recorrido__orden__cliente')
    pre_periodo = Preoperacional.objects.filter(filtro | filtro_viaje)
    enc_periodo = EncuestaConductor.objects.filter(filtro)

    # --- El resumen: del periodo completo, con conteos en la base ---
    malos = ItemPreoperacional.objects.filter(preoperacional__in=pre_periodo, estado='M')
    items_fallados = list(malos.values('texto').annotate(total=Count('pk'))
                          .order_by('-total', 'texto')[:8])
    q_alerta = _q_alerta_encuesta()
    conteos_preguntas = enc_periodo.aggregate(**{
        campo: Count('pk', filter=Q(**{campo: _respuesta_alerta(campo)}))
        for campo in EncuestaConductor.CAMPOS_PREGUNTAS})
    preguntas = [{'label': ETIQUETAS_PESV[campo], 'total': conteos_preguntas[campo]}
                 for campo in EncuestaConductor.CAMPOS_PREGUNTAS]

    # Servicios ya pasados (hasta hoy) con conductor y sin preoperacional:
    # lo que la SISO tiene que reclamar.
    filtro_rec = Q(fecha_recorrido__range=(inicio, min(fin, hoy)),
                   conductor__isnull=False, preoperacional__isnull=True)
    if vehiculo_id:
        filtro_rec &= Q(vehiculo_id=vehiculo_id)
    if conductor_id:
        filtro_rec &= Q(conductor_id=conductor_id)
    sin_qs = (Recorrido.objects.filter(filtro_rec)
              .select_related('vehiculo', 'conductor', 'orden', 'orden__cliente')
              .order_by('fecha_recorrido', 'id'))

    pre_conteos = pre_periodo.aggregate(
        total=Count('pk', distinct=True),
        no_aptos=Count('pk', filter=~Q(dictamen='APTO'), distinct=True),
        con_hallazgos=Count('pk', filter=Q_HALLAZGO_PREOPERACIONAL, distinct=True))
    enc_conteos = enc_periodo.aggregate(
        total=Count('pk'), con_alertas=Count('pk', filter=q_alerta),
        casi=Count('pk', filter=Q(condicion_riesgo='SI')))
    resumen = {
        'preoperacionales': pre_conteos['total'],
        'no_aptos': pre_conteos['no_aptos'],
        'pre_con_hallazgos': pre_conteos['con_hallazgos'],
        'items_malos': malos.count(),
        'encuestas': enc_conteos['total'],
        'enc_con_alertas': enc_conteos['con_alertas'],
        'casi_accidentes': enc_conteos['casi'],
        'hallazgos_encuestas': sum(p['total'] for p in preguntas),
        'sin_preoperacional': sin_qs.count(),
    }

    # --- Las listas: con «solo lo que exige atención», solo esas ---
    pre_qs, enc_qs = pre_periodo, enc_periodo
    if solo_hallazgos:
        pre_qs = pre_qs.filter(pk__in=pre_periodo.filter(Q_HALLAZGO_PREOPERACIONAL).values('pk'))
        enc_qs = enc_qs.filter(q_alerta)
    pre_qs = (pre_qs.select_related(*relacionados, 'diligenciado_por', 'viaje', 'viaje__vehiculo')
              .prefetch_related('items')
              .order_by(Coalesce('recorrido__fecha_recorrido', 'viaje__fecha'), 'recorrido_id', 'viaje_id'))
    enc_qs = enc_qs.select_related(*relacionados).order_by('recorrido__fecha_recorrido', 'recorrido_id')
    totales = {
        'pre': resumen['pre_con_hallazgos'] if solo_hallazgos else resumen['preoperacionales'],
        'enc': resumen['enc_con_alertas'] if solo_hallazgos else resumen['encuestas'],
        'sin': resumen['sin_preoperacional'],
    }

    pagina = None
    if completo:
        preoperacionales, encuestas, sin_preoperacional = list(pre_qs), list(enc_qs), list(sin_qs)
    else:
        lista = {'pre': pre_qs, 'enc': enc_qs, 'sin': sin_qs}[pestana]
        pagina = Paginator(lista, PESV_POR_PAGINA).get_page(request.GET.get('page'))
        objetos = list(pagina.object_list)
        preoperacionales = objetos if pestana == 'pre' else []
        encuestas = objetos if pestana == 'enc' else []
        sin_preoperacional = objetos if pestana == 'sin' else []

    # La regleta del año: cuántos registros (preoperacionales + encuestas)
    # hubo cada mes, para saltar de mes.
    conteo_meses = {}
    for modelo in (Preoperacional, EncuestaConductor):
        for fila in (modelo.objects.filter(recorrido__fecha_recorrido__year=anio)
                     .values('recorrido__fecha_recorrido__month').annotate(n=Count('pk'))):
            numero = fila['recorrido__fecha_recorrido__month']
            conteo_meses[numero] = conteo_meses.get(numero, 0) + fila['n']
    for fila in (Preoperacional.objects.filter(viaje__fecha__year=anio)
                 .values('viaje__fecha__month').annotate(n=Count('pk'))):
        numero = fila['viaje__fecha__month']
        conteo_meses[numero] = conteo_meses.get(numero, 0) + fila['n']
    meses = [{'numero': i + 1, 'nombre': nombre, 'total': conteo_meses.get(i + 1, 0),
              'activo': (i + 1) == mes and not a_medida}
             for i, nombre in enumerate(HistoricoClienteView.MESES)]
    anios = {hoy.year, anio}
    for modelo in (Preoperacional, EncuestaConductor):
        anios.update(modelo.objects.values_list('recorrido__fecha_recorrido__year', flat=True).distinct())
    # Los de los viajes de disposición (oct-2026) no tienen recorrido: su año es el del viaje.
    anios.update(Preoperacional.objects.filter(viaje__isnull=False)
                 .values_list('viaje__fecha__year', flat=True).distinct())
    anios.discard(None)

    # Los chips «Todo» / «Solo lo que exige atención» y las pestañas
    # conservan el resto del filtro (y vuelven a la página 1).
    def sin(*claves):
        params = request.GET.copy()
        for clave in claves:
            params.pop(clave, None)
        texto = params.urlencode()
        return '?' + (texto + '&' if texto else '')
    base = sin('ver', 'page')
    pestanas = [{'clave': clave, 'nombre': nombre, 'total': totales[clave],
                 'url': sin('pestana', 'page') + f'pestana={clave}', 'activa': clave == pestana}
                for clave, nombre in PESV_PESTANAS]

    return {
        'anio': anio, 'mes': mes, 'inicio': inicio, 'fin': fin, 'a_medida': a_medida,
        'periodo': _etiqueta_periodo(anio, mes, inicio, fin, a_medida),
        'meses': meses, 'anios': sorted(anios, reverse=True),
        'url_todo': base.rstrip('&?') or '?',
        'url_hallazgos': base + 'ver=hallazgos',
        'vehiculo_id': vehiculo_id, 'conductor_id': conductor_id,
        'solo_hallazgos': solo_hallazgos,
        'vehiculos': Vehiculo.objects.order_by('placa').only('pk', 'placa'),
        'conductores': (User.objects.filter(recorridos__isnull=False).distinct()
                        .order_by('first_name', 'last_name', 'username')),
        'pestana': pestana, 'pestanas': pestanas,
        'page_obj': pagina,
        'pagina_rango': rango_de_paginas(pagina) if pagina else [],
        'preoperacionales': preoperacionales,
        'encuestas': encuestas,
        'sin_preoperacional': sin_preoperacional,
        'items_fallados': items_fallados,
        'preguntas': preguntas,
        'resumen': resumen,
        'sin_nada': not (resumen['preoperacionales'] or resumen['encuestas']
                         or resumen['sin_preoperacional']),
    }


class CarpetaPESVView(PESVRequiredMixin, View):
    """
    La carpeta «Plan Estratégico de Seguridad Vial»: en un mes, en un año o
    en un rango de fechas, los preoperacionales y las encuestas de cierre con
    su PDF, el resumen del periodo, los ítems que más fallan y los servicios
    que salieron sin preoperacional. SISO y gestión (GRUPOS_PESV).
    """
    template_name = 'gestion/pesv.html'

    def get(self, request):
        return render(request, self.template_name, _datos_pesv(request))


class CarpetaPESVExcelView(PESVRequiredMixin, View):
    """La carpeta del periodo en Excel: resumen, preoperacionales, ítems malos y encuestas."""

    def get(self, request):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        datos = _datos_pesv(request, completo=True)
        libro = Workbook()
        portada = libro.active
        portada.title = 'Resumen'
        portada.sheet_view.showGridLines = False
        portada.column_dimensions['A'].width = 38
        portada.column_dimensions['B'].width = 40
        portada['A1'] = 'PLAN ESTRATÉGICO DE SEGURIDAD VIAL (PESV)'
        portada['A1'].font = Font(bold=True, size=14, color=CentroControlExcelView.AZUL)
        portada.merge_cells('A1:B1')
        r = datos['resumen']
        renglones = [
            ('Periodo', datos['periodo']),
            ('Generado', timezone.localtime().strftime('%d/%m/%Y %H:%M')),
            ('Generado por', request.user.get_full_name() or request.user.username),
            ('', ''),
            ('Preoperacionales', r['preoperacionales']),
            ('Vehículos no aptos', r['no_aptos']),
            ('Preoperacionales con hallazgos', r['pre_con_hallazgos']),
            ('Ítems en mal estado', r['items_malos']),
            ('Servicios sin preoperacional', r['sin_preoperacional']),
            ('', ''),
            ('Encuestas de cierre', r['encuestas']),
            ('Encuestas con respuestas que exigen atención', r['enc_con_alertas']),
            ('Condiciones de riesgo o casi-accidentes', r['casi_accidentes']),
            *[(f"Encuestas · {p['label']}", p['total']) for p in datos['preguntas']],
            ('', ''),
            *[(f"Ítem que falla · {i['texto']}", i['total']) for i in datos['items_fallados']],
        ]
        for etiqueta, valor in renglones:
            portada.append([etiqueta, valor])
        for fila in portada.iter_rows(min_row=2, max_col=1):
            for celda in fila:
                celda.font = Font(bold=True, color='51606E')
                celda.fill = PatternFill('solid', fgColor=CentroControlExcelView.AZUL_SUAVE)
                celda.alignment = Alignment(vertical='center', wrap_text=True)

        def nombre(persona):
            return (persona.get_full_name() or persona.username) if persona else '—'

        def registrado(momento):
            return timezone.localtime(momento).strftime('%d/%m/%Y %H:%M')

        _hoja_excel(
            libro, 'Preoperacionales',
            ['Fecha', 'N° Orden', 'Cliente', 'Placa', 'Tipo de vehículo', 'Conductor',
             'Dictamen', 'Ítems malos', 'Hallazgos', 'Observaciones', 'Registrado'],
            [[p.fecha_servicio, p.referencia,
              p.cliente_texto, p.vehiculo.placa,
              nombre_tipo(p.tipo_vehiculo), nombre(p.conductor),
              p.get_dictamen_display(), len(p.items_malos),
              '; '.join(f"{i.numero}. {i.texto}" for i in p.items_malos) or '—',
              p.observaciones or '—', registrado(p.fecha_diligenciamiento)]
             for p in datos['preoperacionales']],
            [12, 11, 30, 10, 24, 24, 18, 10, 50, 40, 16], fechas=(1,))

        _hoja_excel(
            libro, 'Ítems malos',
            ['Fecha', 'N° Orden', 'Placa', 'Conductor', 'N°', 'Sección', 'Ítem'],
            [[p.fecha_servicio, p.referencia,
              p.vehiculo.placa, nombre(p.conductor),
              i.numero, i.seccion, i.texto]
             for p in datos['preoperacionales'] for i in p.items_malos],
            [12, 11, 10, 24, 6, 34, 60], fechas=(1,))

        _hoja_excel(
            libro, 'Encuestas de cierre',
            ['Fecha', 'N° Orden', 'Cliente', 'Placa', 'Conductor',
             *[ETIQUETAS_PESV[c] for c in EncuestaConductor.CAMPOS_PREGUNTAS],
             'Tipo de evento', 'Descripción', 'Registrada'],
            [[e.recorrido.fecha_recorrido, e.recorrido.orden.numero_orden,
              e.recorrido.orden.cliente.nombre, e.recorrido.vehiculo.placa,
              nombre(e.recorrido.conductor),
              *['Sí' if resp['alerta'] else 'No' for resp in e.respuestas()],
              e.get_tipo_incidente_display() if e.tipo_incidente else '—',
              e.descripcion_incidente or '—', registrado(e.fecha_diligenciamiento)]
             for e in datos['encuestas']],
            [12, 11, 30, 10, 24, 16, 16, 16, 16, 16, 16, 16, 22, 40, 16], fechas=(1,))

        _hoja_excel(
            libro, 'Sin preoperacional',
            ['Fecha', 'N° Orden', 'Cliente', 'Placa', 'Conductor', 'Estado'],
            [[rec.fecha_recorrido, rec.orden.numero_orden, rec.orden.cliente.nombre,
              rec.vehiculo.placa, nombre(rec.conductor), rec.get_estado_display()]
             for rec in datos['sin_preoperacional']],
            [12, 11, 30, 10, 24, 14], fechas=(1,))

        salida = io.BytesIO()
        libro.save(salida)
        nombre_archivo = f"pesv-{datos['inicio']:%Y-%m-%d}_{datos['fin']:%Y-%m-%d}.xlsx"
        respuesta = HttpResponse(
            salida.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        respuesta['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'
        return respuesta
