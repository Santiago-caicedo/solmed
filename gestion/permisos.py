"""
Talento humano › Permisos, novedades y soportes (dic-2026, pedido de la clienta).

Todo permiso del personal se pide y se sigue desde aquí, en vez de por
llamadas y WhatsApp. Tres caminos:

- PERMISO PROGRAMADO (cita médica, escolar, citación, personal): se pide con
  los días de antelación de los ajustes y espera que lo aprueben o lo nieguen.
- URGENCIA / CALAMIDAD / LUTO: se reporta de inmediato, sin aprobación previa,
  y queda sujeto al soporte que la persona sube después.
- ACCIDENTE LABORAL: reporte inmediato; la SISO anota el radicado del FURAT y
  le manda las indicaciones al trabajador.

Decisiones de Santiago (17-dic-2026):
- Quien tiene usuario lo hace desde «Mis permisos». Quien no (ayudantes,
  «Conductor - Ayudante») usa un ENLACE PERSONAL sin contraseña que la oficina
  le manda al correo; además la oficina puede registrar a nombre de cualquiera.
- Aprueban Talento Humano y Administradores. La SISO solo ve los accidentes.
- Es un módulo APARTE del plan de trabajo: aprobar un permiso no crea la
  novedad del plan ni toca las horas trabajadas.
- Los avisos van a correos fijos (jefe/nómina, SISO, comercial) que se
  escriben en «Ajustes», no a los roles.

Los soportes son documentos de salud: no se enlazan directo al archivo, se
sirven por una vista que revisa quién los pide.
"""
import datetime
import logging
import mimetypes
import os

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.views import View

from . import views as v
from .models import (AjustesPermisos, EnlacePermisos, ProgramacionCuadrilla, Recorrido,
                     SolicitudPermiso, SoportePermiso)

logger = logging.getLogger(__name__)
User = get_user_model()

GRUPO_SISO = 'SISO'
AREAS = {'nomina': 'jefe directo / nómina', 'siso': 'área SISO', 'comercial': 'área comercial'}


# ---------- quién puede qué ----------

def aprueba(user):
    """Aprueban y gestionan: administradores y Talento Humano."""
    return v.es_administrador(user) or v.es_talento_humano(user)


def es_siso(user):
    return user.is_authenticated and user.groups.filter(name=GRUPO_SISO).exists()


def puede_ver(user, solicitud):
    return aprueba(user) or (es_siso(user) and solicitud.es_accidente)


class PermisosMixin(v.AccesoMixin):
    """La bandeja: quienes aprueban y la SISO (que solo ve los accidentes)."""
    def por_rol(self, user):
        return aprueba(user) or es_siso(user)


class ApruebaMixin(v.AccesoMixin):
    def por_rol(self, user):
        return aprueba(user)


def _nombre(persona):
    return persona.get_full_name() or persona.username


def personal_activo():
    return (User.objects.filter(is_active=True, is_superuser=False)
            .exclude(perfil__retirado=True).order_by('first_name', 'last_name', 'username'))


# ---------- archivos ----------

def validar_soporte(archivo):
    """Devuelve el texto del error, o '' si el archivo sirve."""
    if os.path.splitext(archivo.name)[1].lower() not in SoportePermiso.EXTENSIONES:
        return "El soporte debe ser PDF, JPG o PNG."
    if archivo.size > SoportePermiso.PESO_MAXIMO:
        return "El soporte pesa más de 5 MB. Súbelo más liviano."
    return ''


def guardar_soporte(solicitud, archivo, momento, autor):
    return SoportePermiso.objects.create(
        solicitud=solicitud, momento=momento, archivo=archivo,
        nombre=os.path.basename(archivo.name)[:160], subido_por=autor[:160])


# ---------- servicios que la persona tenía programados ----------

def servicios_programados(persona, desde, hasta):
    """Lo que la persona tiene programado en esas fechas, para que comercial reasigne."""
    en_cuadrilla = Q(conductor=persona) | Q(ayudante=persona) | Q(ayudante2=persona)
    lineas = []
    recorridos = (Recorrido.objects.filter(en_cuadrilla, fecha_recorrido__range=(desde, hasta))
                  .exclude(orden__estado_orden__in=('CANCELADA', 'FINALIZADA'))
                  .select_related('orden__cliente').order_by('fecha_recorrido'))
    for r in recorridos:
        puesto = 'conductor' if r.conductor_id == persona.pk else 'ayudante'
        lineas.append(f"{r.fecha_recorrido:%d/%m/%Y} · Orden #{r.orden.numero_orden} · "
                      f"{r.orden.cliente.nombre} (va de {puesto})")
    cuadrillas = (ProgramacionCuadrilla.objects
                  .filter(en_cuadrilla, programacion__fecha__range=(desde, hasta),
                          programacion__estado__in=('BORRADOR', 'CONFIRMADA'))
                  .select_related('programacion__cliente').order_by('programacion__fecha'))
    for c in cuadrillas:
        puesto = 'conductor' if c.conductor_id == persona.pk else 'ayudante'
        lineas.append(f"{c.programacion.fecha:%d/%m/%Y} · Programación de "
                      f"{c.programacion.cliente.nombre} (va de {puesto})")
    return lineas


# ---------- correos ----------

def _enviar(destinos, ctx):
    """Correo de marca. Devuelve True si salió; si falla queda en el log y el caso sigue."""
    lineas = [ctx.get('saludo', 'Hola,'), '', ctx['mensaje'], '']
    lineas += [f"{etiqueta}: {valor}" for etiqueta, valor in ctx.get('filas', [])]
    if ctx.get('bloque'):
        lineas += ['', (ctx.get('bloque_titulo') or 'Nota').upper() + ':', ctx['bloque']]
    if ctx.get('boton_url'):
        lineas += ['', f"{ctx.get('boton_texto', 'Abrir')}: {ctx['boton_url']}"]
    lineas += ['', 'Correo automático de la plataforma SOLMED SAS.']
    try:
        mensaje = EmailMultiAlternatives(
            subject=ctx['asunto'], body='\n'.join(lineas),
            from_email=settings.DEFAULT_FROM_EMAIL, to=list(destinos), reply_to=v._reply_to())
        mensaje.attach_alternative(get_template('gestion/correo_permiso.html').render(ctx), 'text/html')
        mensaje.send(fail_silently=False)
    except Exception:  # noqa: BLE001 — el caso ya quedó guardado; el aviso se anota como no enviado.
        logger.exception('No salió el correo de permisos «%s»', ctx.get('asunto'))
        return False
    return True


def _filas(solicitud):
    filas = [('Persona', solicitud.persona_nombre),
             ('Tipo', solicitud.get_tipo_display()),
             ('Fecha', solicitud.cuando),
             ('Duración', solicitud.duracion)]
    if solicitud.observaciones:
        filas.append(('Detalle', solicitud.observaciones))
    return filas


def url_del_trabajador(solicitud, request):
    """Dónde ve su caso: con su usuario si tiene contraseña; si no, con su enlace personal."""
    persona = solicitud.persona
    if persona.has_usable_password():
        ruta = reverse('gestion:mi_permiso', args=[solicitud.pk])
    else:
        enlace, _ = EnlacePermisos.objects.get_or_create(usuario=persona)
        ruta = reverse('gestion:enlace_mi_permiso', args=[enlace.token, solicitud.pk])
    return request.build_absolute_uri(ruta)


def avisar_area(solicitud, request, area, titulo, mensaje, bloque='', bloque_titulo=''):
    """Aviso a los correos fijos de un área. Deja en el historial si salió o por qué no."""
    destinos = AjustesPermisos.actuales().lista(area)
    if not destinos:
        solicitud.anotar(f"No se avisó a {AREAS[area]}: no hay correos configurados en Ajustes.", interno=True)
        return False
    salio = _enviar(destinos, {
        'asunto': f"SOLMED - {titulo}: {solicitud.persona_nombre}",
        'encabezado': 'Permisos y novedades', 'titulo': titulo, 'saludo': 'Hola,',
        'mensaje': mensaje, 'filas': _filas(solicitud),
        'bloque': bloque, 'bloque_titulo': bloque_titulo, 'alerta': solicitud.modalidad != 'PROGRAMADO',
        'boton_url': request.build_absolute_uri(reverse('gestion:permiso_detalle', args=[solicitud.pk])),
        'boton_texto': 'Abrir el caso'})
    solicitud.anotar(f"Aviso enviado a {AREAS[area]} ({', '.join(destinos)})." if salio
                     else f"El aviso a {AREAS[area]} no salió: falló el correo.", interno=True)
    return salio


def avisar_trabajador(solicitud, request, titulo, mensaje, bloque='', bloque_titulo=''):
    """Correo al trabajador con el enlace a su caso. Devuelve (salió, aviso para la pantalla)."""
    persona = solicitud.persona
    correo = (persona.email or '').strip()
    if not correo:
        solicitud.anotar(f"No se avisó a {solicitud.persona_nombre}: no tiene correo registrado.", interno=True)
        return False, f"{solicitud.persona_nombre} no tiene correo registrado: avísale por otro medio."
    salio = _enviar([correo], {
        'asunto': f"SOLMED - {titulo}",
        'encabezado': 'Permisos y novedades', 'titulo': titulo,
        'saludo': f"Hola, {(persona.first_name or _nombre(persona)).split(' ')[0]}:",
        'mensaje': mensaje, 'filas': _filas(solicitud)[1:],
        'bloque': bloque, 'bloque_titulo': bloque_titulo,
        'boton_url': url_del_trabajador(solicitud, request), 'boton_texto': 'Ver mi solicitud'})
    solicitud.anotar(f"Aviso enviado a {solicitud.persona_nombre} ({correo})." if salio
                     else f"El aviso a {solicitud.persona_nombre} no salió: falló el correo.", interno=True)
    return salio, None if salio else f"El correo a {solicitud.persona_nombre} no salió. Avísale por otro medio."


def avisar_solicitud_nueva(solicitud, request):
    """Enrutamiento de una solicitud recién creada: nómina siempre, SISO si es accidente, comercial si tenía servicio."""
    servicios = servicios_programados(solicitud.persona, solicitud.fecha_inicio, solicitud.fecha_fin)
    if solicitud.es_accidente:
        titulo = 'Accidente laboral reportado'
        mensaje = ('Se reportó un accidente laboral. No requiere aprobación previa: '
                   'queda sujeto al soporte posterior.')
    elif solicitud.modalidad == 'URGENCIA':
        titulo = 'Urgencia reportada'
        mensaje = ('Se reportó una urgencia. No requiere aprobación previa: '
                   'queda sujeta al soporte posterior.')
    else:
        titulo = 'Solicitud de permiso'
        mensaje = 'Hay una solicitud de permiso por aprobar o negar.'
    avisar_area(solicitud, request, 'nomina', titulo, mensaje)
    if solicitud.es_accidente:
        avisar_area(solicitud, request, 'siso', titulo,
                    'Se reportó un accidente laboral. Registra el FURAT (plazo legal ante la ARL: '
                    '2 días hábiles) y envíale las indicaciones al trabajador.')
    if solicitud.tenia_servicio or servicios:
        avisar_area(solicitud, request, 'comercial', 'Reasignar servicio programado',
                    f"{solicitud.persona_nombre} no va a estar disponible y tenía servicio programado. "
                    "Hay que reasignar el turno.",
                    bloque='\n'.join(servicios) or 'La persona marcó que tenía servicio, pero el sistema '
                                                   'no encontró ninguno a su nombre en esas fechas.',
                    bloque_titulo='Servicios a su nombre')


# ---------- el formulario de la solicitud ----------

class SolicitudPermisoForm(forms.Form):
    persona = forms.ModelChoiceField(queryset=User.objects.none(), label='Persona')
    modalidad = forms.ChoiceField(choices=SolicitudPermiso.MODALIDAD_CHOICES)
    tipo = forms.ChoiceField(choices=SolicitudPermiso.TIPO_CHOICES, label='Tipo de novedad / permiso')
    fecha_inicio = forms.DateField(label='Fecha de inicio')
    fecha_fin = forms.DateField(label='Fecha de fin')
    hora_inicio = forms.TimeField(label='Hora de inicio', required=False)
    hora_fin = forms.TimeField(label='Hora de fin', required=False)
    observaciones = forms.CharField(label='Observaciones', required=False, max_length=2000,
                                    widget=forms.Textarea)
    tenia_servicio = forms.BooleanField(required=False)
    acepta = forms.BooleanField(required=False)
    soporte_antes = forms.FileField(required=False)
    soporte_despues = forms.FileField(required=False)

    def __init__(self, *args, por_oficina=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.por_oficina = por_oficina
        if por_oficina:
            self.fields['persona'].queryset = personal_activo()
            self.fields['persona'].label_from_instance = _nombre
        else:
            del self.fields['persona']

    def clean(self):
        datos = super().clean()
        modalidad, tipo = datos.get('modalidad'), datos.get('tipo')
        if modalidad and tipo and tipo not in SolicitudPermiso.TIPOS_POR_MODALIDAD[modalidad]:
            self.add_error('tipo', "Ese tipo no corresponde a lo que elegiste arriba.")
        inicio, fin = datos.get('fecha_inicio'), datos.get('fecha_fin')
        if inicio and fin and fin < inicio:
            self.add_error('fecha_fin', "La fecha de fin no puede ser anterior a la de inicio.")
        h1, h2 = datos.get('hora_inicio'), datos.get('hora_fin')
        if bool(h1) != bool(h2):
            self.add_error('hora_fin', "Escribe las dos horas, o deja las dos vacías si es el día completo.")
        elif h1 and h2 and inicio and inicio == fin and h2 <= h1:
            self.add_error('hora_fin', "La hora de fin debe ser posterior a la de inicio.")
        if modalidad == 'PROGRAMADO' and inicio and not self.por_oficina:
            dias = AjustesPermisos.actuales().dias_antelacion
            if inicio < timezone.localdate() + datetime.timedelta(days=dias):
                self.add_error('fecha_inicio', (
                    f"Un permiso programado se pide con al menos {dias} día{'s' if dias != 1 else ''} "
                    "de antelación. Si es una urgencia, repórtala como «Urgencia / calamidad / luto»."))
        if modalidad == 'ACCIDENTE' and not (datos.get('observaciones') or '').strip():
            self.add_error('observaciones', "Cuenta qué pasó, dónde y quién lo vio: la SISO lo necesita para el reporte.")
        if not self.por_oficina and not datos.get('acepta'):
            self.add_error('acepta', "Marca que aceptas las políticas de antelación y soportes.")
        for campo in ('soporte_antes', 'soporte_despues'):
            if datos.get(campo):
                error = validar_soporte(datos[campo])
                if error:
                    self.add_error(campo, error)
        return datos


def crear_solicitud(datos, persona, request, usuario=None):
    """Guarda la solicitud con sus soportes y dispara los avisos. `usuario` = quien la registra desde la oficina."""
    autor = _nombre(usuario) if usuario else _nombre(persona)
    with transaction.atomic():
        solicitud = SolicitudPermiso.objects.create(
            persona=persona, modalidad=datos['modalidad'], tipo=datos['tipo'],
            fecha_inicio=datos['fecha_inicio'], fecha_fin=datos['fecha_fin'],
            hora_inicio=datos.get('hora_inicio'), hora_fin=datos.get('hora_fin'),
            observaciones=(datos.get('observaciones') or '').strip(),
            tenia_servicio=bool(datos.get('tenia_servicio')),
            estado='PENDIENTE' if datos['modalidad'] == 'PROGRAMADO' else 'REPORTADO',
            registrada_por=usuario)
        for campo, momento in (('soporte_antes', 'ANTES'), ('soporte_despues', 'DESPUES')):
            if datos.get(campo):
                guardar_soporte(solicitud, datos[campo], momento, autor)
        que = {'PROGRAMADO': 'Solicitud de permiso creada',
               'URGENCIA': 'Reporte inmediato de urgencia creado',
               'ACCIDENTE': 'Reporte inmediato de accidente creado'}[solicitud.modalidad]
        por = f" por {autor}" + (f", a nombre de {_nombre(persona)}" if usuario else '')
        solicitud.anotar(que + por + '.', usuario=usuario, autor=autor)
    avisar_solicitud_nueva(solicitud, request)
    return solicitud


def _contexto_formulario(form):
    hoy = timezone.localdate()
    dias = AjustesPermisos.actuales().dias_antelacion
    return {
        'form': form,
        'modalidades': [
            ('PROGRAMADO', 'Permiso programado', 'Se pide con antelación y espera aprobación', 'bi-calendar-check'),
            ('URGENCIA', 'Urgencia, calamidad o luto', 'Se reporta de inmediato', 'bi-lightning-charge'),
            ('ACCIDENTE', 'Accidente laboral', 'Reporte inmediato a la SISO', 'bi-bandaid'),
        ],
        'tipos_por_modalidad': {m: [(t, dict(SolicitudPermiso.TIPO_CHOICES)[t]) for t in tipos]
                                for m, tipos in SolicitudPermiso.TIPOS_POR_MODALIDAD.items()},
        'dias_antelacion': dias,
        'hoy': hoy,
        # La primera fecha en que cabe un permiso programado pedido hoy.
        'primer_dia_programado': hoy + datetime.timedelta(days=dias),
    }


# ============================================================
#  LO QUE VE EL TRABAJADOR (con su usuario o con su enlace personal)
# ============================================================

class _Propio(View):
    """
    Base de las pantallas del trabajador. Sin `token` exige sesión y la
    persona es quien entró; con `token` (enlace personal) no hay sesión y la
    persona es la dueña del enlace.
    """
    def dispatch(self, request, *args, **kwargs):
        self.token = kwargs.pop('token', None)
        if self.token:
            enlace = get_object_or_404(EnlacePermisos.objects.select_related('usuario'),
                                       token=self.token, usuario__is_active=True)
            perfil = getattr(enlace.usuario, 'perfil', None)
            if perfil is not None and perfil.retirado:
                raise Http404
            self.persona = enlace.usuario
        elif not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        else:
            self.persona = request.user
        return super().dispatch(request, *args, **kwargs)

    def url(self, nombre, *args):
        if self.token:
            return reverse(f'gestion:enlace_{nombre}', args=[self.token, *args])
        return reverse(f'gestion:{nombre}', args=args)

    def autor(self):
        return _nombre(self.persona)

    def pintar(self, request, vista, contexto, status=200):
        contexto.update({
            'vista': vista, 'persona': self.persona, 'token': self.token,
            'plantilla_base': 'gestion/permisos_base_enlace.html' if self.token else 'gestion/base.html',
            'url_lista': self.url('mis_permisos'), 'url_nueva': self.url('mi_permiso_nuevo'),
        })
        return render(request, 'gestion/permisos_propios.html', contexto, status=status)

    def mia(self, pk):
        solicitud = get_object_or_404(
            SolicitudPermiso.objects.prefetch_related('soportes', 'eventos'), pk=pk, persona=self.persona)
        return solicitud


class MisPermisosView(_Propio):
    def get(self, request):
        solicitudes = list(SolicitudPermiso.objects.filter(persona=self.persona).prefetch_related('soportes'))
        for s in solicitudes:
            s.url = self.url('mi_permiso', s.pk)
        return self.pintar(request, 'lista', {
            'solicitudes': solicitudes,
            'abiertas': sum(1 for s in solicitudes if s.abierta)})


class NuevoPermisoView(_Propio):
    def get(self, request):
        hoy = timezone.localdate()
        form = SolicitudPermisoForm(initial={'fecha_inicio': hoy, 'fecha_fin': hoy})
        return self.pintar(request, 'nueva', _contexto_formulario(form))

    def post(self, request):
        form = SolicitudPermisoForm(request.POST, request.FILES)
        if not form.is_valid():
            return self.pintar(request, 'nueva', _contexto_formulario(form), status=400)
        solicitud = crear_solicitud(form.cleaned_data, self.persona, request)
        if solicitud.requiere_aprobacion:
            messages.success(request, "Tu solicitud quedó enviada. Te avisamos al correo cuando la revisen.")
        else:
            messages.success(request, "Tu reporte quedó enviado. Cuando puedas, sube aquí el soporte.")
        return redirect(self.url('mi_permiso', solicitud.pk))


class MiPermisoView(_Propio):
    def _pintar(self, request, solicitud, status=200):
        for s in solicitud.soportes.all():
            s.url = self.url('mi_soporte', s.pk)
        return self.pintar(request, 'caso', {
            's': solicitud, 'eventos': [e for e in solicitud.eventos.all() if not e.interno]},
            status=status)

    def get(self, request, pk):
        return self._pintar(request, self.mia(pk))

    def post(self, request, pk):
        solicitud = self.mia(pk)
        aqui = redirect(self.url('mi_permiso', solicitud.pk))
        if not solicitud.abierta:
            messages.error(request, "Este caso ya está cerrado: no admite cambios.")
            return aqui
        accion = request.POST.get('accion')
        archivo = request.FILES.get('archivo')
        if archivo:
            error = validar_soporte(archivo)
            if error:
                messages.error(request, error)
                return aqui

        if accion == 'soporte':
            if not archivo:
                messages.error(request, "Elige el archivo o la foto del soporte.")
                return aqui
            momento = 'ANTES' if solicitud.estado == 'PENDIENTE' else 'DESPUES'
            guardar_soporte(solicitud, archivo, momento, self.autor())
            solicitud.anotar(f"{self.autor()} subió un soporte ({archivo.name}).", autor=self.autor())
            avisar_area(solicitud, request, 'nomina', 'Soporte recibido',
                        f"{solicitud.persona_nombre} subió un soporte. Falta validarlo.")
            messages.success(request, "Tu soporte quedó cargado.")
        elif accion == 'responder' and solicitud.estado == 'ACLARACION':
            texto = (request.POST.get('respuesta') or '').strip()
            if not texto and not archivo:
                messages.error(request, "Escribe tu respuesta o adjunta el soporte que te pidieron.")
                return aqui
            if archivo:
                guardar_soporte(solicitud, archivo, 'DESPUES', self.autor())
            solicitud.estado = solicitud.estado_antes_aclaracion or (
                'PENDIENTE' if solicitud.requiere_aprobacion else 'REPORTADO')
            solicitud.estado_antes_aclaracion = ''
            solicitud.save(update_fields=['estado', 'estado_antes_aclaracion'])
            solicitud.anotar(f"{self.autor()} respondió la aclaración: {texto or '(adjuntó un soporte)'}",
                             autor=self.autor())
            avisar_area(solicitud, request, 'nomina', 'Aclaración respondida',
                        f"{solicitud.persona_nombre} respondió lo que se le pidió aclarar.",
                        bloque=texto, bloque_titulo='Su respuesta')
            messages.success(request, "Tu respuesta quedó enviada.")
        return aqui


class _ArchivoSoporte:
    @staticmethod
    def responder(soporte, descargar=False):
        tipo = mimetypes.guess_type(soporte.nombre)[0] or 'application/octet-stream'
        try:
            archivo = soporte.archivo.open('rb')
        except (FileNotFoundError, OSError) as error:
            raise Http404 from error
        return FileResponse(archivo, content_type=tipo, as_attachment=descargar, filename=soporte.nombre)


class MiSoporteView(_Propio):
    def get(self, request, pk):
        soporte = get_object_or_404(SoportePermiso, pk=pk, solicitud__persona=self.persona)
        return _ArchivoSoporte.responder(soporte)


# ============================================================
#  LA BANDEJA DE APROBACIONES (Talento Humano, Administradores, SISO)
# ============================================================

FILTROS = {
    'atender': ('Por atender', ('PENDIENTE', 'REPORTADO')),
    'espera': ('En espera del trabajador', ('ACLARACION', 'APROBADO')),
    'cerradas': ('Cerradas', ('CERRADO', 'NEGADO')),
    'todas': ('Todas', None),
}


def _visibles(user):
    qs = SolicitudPermiso.objects.select_related('persona', 'registrada_por')
    return qs if aprueba(user) else qs.filter(modalidad='ACCIDENTE')


def por_atender(user):
    """Cuántos casos esperan a la oficina (para el menú)."""
    return _visibles(user).filter(estado__in=FILTROS['atender'][1]).count()


class BandejaPermisosView(PermisosMixin, View):
    def get(self, request):
        ver = request.GET.get('ver') if request.GET.get('ver') in FILTROS else 'atender'
        q = (request.GET.get('q') or '').strip()
        base = _visibles(request.user)
        if q:
            base = base.filter(Q(persona__first_name__icontains=q) | Q(persona__last_name__icontains=q)
                               | Q(persona__username__icontains=q))
        conteo = {clave: (base.filter(estado__in=estados).count() if estados else base.count())
                  for clave, (_, estados) in FILTROS.items()}
        qs = base.filter(estado__in=FILTROS[ver][1]) if FILTROS[ver][1] else base
        pagina = Paginator(qs.prefetch_related('soportes'), 30).get_page(request.GET.get('page'))
        ajustes = AjustesPermisos.actuales()
        return render(request, 'gestion/permisos_bandeja.html', {
            'pagina': pagina, 'ver': ver, 'q': q,
            'filtros': [(clave, nombre, conteo[clave]) for clave, (nombre, _) in FILTROS.items()],
            'aprueba': aprueba(request.user),
            'sin_correos': [AREAS[a] for a in AREAS if not ajustes.lista(a)] if aprueba(request.user) else [],
        })


class DetallePermisoView(PermisosMixin, View):
    template_name = 'gestion/permisos_detalle.html'

    def _solicitud(self, request, pk):
        solicitud = get_object_or_404(
            SolicitudPermiso.objects.select_related('persona', 'decidida_por', 'registrada_por')
            .prefetch_related('soportes', 'eventos'), pk=pk)
        if not puede_ver(request.user, solicitud):
            raise Http404
        return solicitud

    def get(self, request, pk):
        solicitud = self._solicitud(request, pk)
        return render(request, self.template_name, {
            's': solicitud, 'aprueba': aprueba(request.user),
            'servicios': servicios_programados(solicitud.persona, solicitud.fecha_inicio, solicitud.fecha_fin)
            if solicitud.abierta else [],
            'clasificaciones': SolicitudPermiso.CLASIFICACION_CHOICES,
        })

    def post(self, request, pk):
        solicitud = self._solicitud(request, pk)
        aqui = redirect('gestion:permiso_detalle', pk=solicitud.pk)
        accion = request.POST.get('accion')
        nota = (request.POST.get('nota') or '').strip()
        quien = request.user
        # La SISO solo gestiona el accidente y adjunta archivos.
        if not aprueba(quien) and accion not in ('siso', 'soporte'):
            messages.error(request, "Eso lo decide Talento Humano o un administrador.")
            return aqui

        def decidir(estado, texto, campos=()):
            solicitud.estado = estado
            solicitud.nota_decision = nota
            solicitud.decidida_por = quien
            solicitud.decidida_en = timezone.now()
            solicitud.save(update_fields=['estado', 'nota_decision', 'decidida_por', 'decidida_en', *campos])
            solicitud.anotar(texto + (f" Nota: {nota}" if nota else ''), usuario=quien)

        def contar(resultado, hecho):
            """Mensaje en pantalla según si el correo al trabajador salió."""
            salio, aviso = resultado
            messages.success(request, hecho + (" Se le avisó por correo." if salio else ''))
            if aviso:
                messages.warning(request, aviso)

        def clasificar():
            valor = request.POST.get('clasificacion')
            if valor not in dict(SolicitudPermiso.CLASIFICACION_CHOICES):
                messages.error(request, "Elige si es remunerado o no remunerado.")
                return False
            solicitud.clasificacion = valor
            return True

        if accion == 'aprobar' and solicitud.estado == 'PENDIENTE':
            if not clasificar():
                return aqui
            decidir('APROBADO', f"Permiso aprobado ({solicitud.get_clasificacion_display().lower()}).",
                    ['clasificacion'])
            contar(avisar_trabajador(
                solicitud, request, 'Tu permiso fue aprobado',
                f"Tu permiso quedó aprobado como {solicitud.get_clasificacion_display().lower()}. "
                "Después de usarlo, sube el soporte para cerrar el caso.",
                bloque=nota, bloque_titulo='Nota de quien aprobó'), "Permiso aprobado.")

        elif accion == 'negar' and solicitud.estado == 'PENDIENTE':
            if not nota:
                messages.error(request, "Escribe por qué se niega: ese texto le llega al trabajador.")
                return aqui
            decidir('NEGADO', "Permiso negado.")
            contar(avisar_trabajador(solicitud, request, 'Tu permiso fue negado',
                                     'Tu solicitud de permiso no fue aprobada.',
                                     bloque=nota, bloque_titulo='Motivo'), "Permiso negado.")

        elif accion == 'aclarar' and solicitud.estado in ('PENDIENTE', 'REPORTADO', 'APROBADO'):
            if not nota:
                messages.error(request, "Escribe qué necesitas que aclare o corrija.")
                return aqui
            solicitud.estado_antes_aclaracion = solicitud.estado
            solicitud.estado = 'ACLARACION'
            solicitud.save(update_fields=['estado', 'estado_antes_aclaracion'])
            solicitud.anotar(f"Se devolvió para aclarar: {nota}", usuario=quien)
            contar(avisar_trabajador(solicitud, request, 'Necesitamos que aclares tu solicitud',
                                     'Tu caso se devolvió para que aclares o completes algo. '
                                     'Respóndelo desde el enlace.',
                                     bloque=nota, bloque_titulo='Qué debes aclarar'),
                   "Se le pidió la aclaración.")

        elif accion in ('cerrar', 'cerrar_sin_soporte') and solicitud.estado in ('REPORTADO', 'APROBADO'):
            sin_soporte = accion == 'cerrar_sin_soporte'
            if not sin_soporte and not solicitud.soportes_despues:
                messages.error(request, "Todavía no hay soporte de después para validar. "
                                        "Pídelo, o cierra el caso sin soporte.")
                return aqui
            if sin_soporte:
                solicitud.clasificacion = 'NO_REMUNERADO'
            elif not clasificar():
                return aqui
            solicitud.sin_soporte_valido = sin_soporte
            decidir('CERRADO',
                    "Caso cerrado sin soporte válido: pasa a nómina para validar el descuento del dominical."
                    if sin_soporte else
                    f"Soporte validado y caso cerrado ({solicitud.get_clasificacion_display().lower()}).",
                    ['clasificacion', 'sin_soporte_valido'])
            contar(avisar_trabajador(
                solicitud, request, 'Tu caso quedó cerrado',
                'Tu caso se cerró sin un soporte válido, así que pasa a nómina para validar el descuento.'
                if sin_soporte else 'Tu soporte fue validado y el caso quedó cerrado.',
                bloque=nota, bloque_titulo='Nota'), "Caso cerrado.")

        elif accion == 'fechas' and solicitud.estado != 'NEGADO':
            self._ajustar_fechas(request, solicitud, nota, contar)

        elif accion == 'soporte':
            archivo = request.FILES.get('archivo')
            error = validar_soporte(archivo) if archivo else "Elige el archivo del soporte."
            if error:
                messages.error(request, error)
                return aqui
            momento = 'ANTES' if request.POST.get('momento') == 'ANTES' else 'DESPUES'
            guardar_soporte(solicitud, archivo, momento, _nombre(quien))
            solicitud.anotar(f"Se adjuntó un soporte ({archivo.name}).", usuario=quien)
            messages.success(request, "Soporte adjuntado.")

        elif accion == 'siso' and solicitud.es_accidente:
            solicitud.furat_radicado = (request.POST.get('furat_radicado') or '').strip()[:60]
            solicitud.indicaciones_siso = (request.POST.get('indicaciones') or '').strip()
            campos = ['furat_radicado', 'indicaciones_siso']
            if request.POST.get('enviar'):
                if not solicitud.indicaciones_siso:
                    messages.error(request, "Escribe las indicaciones antes de enviarlas.")
                    return aqui
                solicitud.indicaciones_enviadas_en = timezone.now()
                campos.append('indicaciones_enviadas_en')
            solicitud.save(update_fields=campos)
            radicado = f" Radicado FURAT: {solicitud.furat_radicado}." if solicitud.furat_radicado else ''
            if request.POST.get('enviar'):
                solicitud.anotar(f"SISO envió las indicaciones al trabajador.{radicado}", usuario=quien)
                contar(avisar_trabajador(
                    solicitud, request, 'Indicaciones por tu accidente laboral',
                    'La SISO recibió tu reporte. Sigue estas indicaciones.' + radicado,
                    bloque=solicitud.indicaciones_siso, bloque_titulo='Indicaciones para ti'),
                    "Indicaciones enviadas.")
            else:
                solicitud.anotar(f"SISO actualizó la gestión del accidente.{radicado}", usuario=quien)
                messages.success(request, "Gestión SISO guardada.")
        else:
            messages.error(request, "Esa acción no aplica al estado actual del caso.")
        return aqui

    def _ajustar_fechas(self, request, solicitud, nota, contar):
        campos = {}
        try:
            campos['fecha_inicio'] = datetime.date.fromisoformat(request.POST.get('fecha_inicio') or '')
            campos['fecha_fin'] = datetime.date.fromisoformat(request.POST.get('fecha_fin') or '')
            for clave in ('hora_inicio', 'hora_fin'):
                crudo = (request.POST.get(clave) or '').strip()
                campos[clave] = datetime.time.fromisoformat(crudo) if crudo else None
        except ValueError:
            messages.error(request, "Revisa las fechas y las horas.")
            return
        if campos['fecha_fin'] < campos['fecha_inicio']:
            messages.error(request, "La fecha de fin no puede ser anterior a la de inicio.")
            return
        if bool(campos['hora_inicio']) != bool(campos['hora_fin']):
            messages.error(request, "Escribe las dos horas, o deja las dos vacías.")
            return
        if all(getattr(solicitud, clave) == valor for clave, valor in campos.items()):
            messages.info(request, "Las fechas quedaron igual: no cambiaste nada.")
            return
        antes = f"{solicitud.cuando} ({solicitud.duracion})"
        for clave, valor in campos.items():
            setattr(solicitud, clave, valor)
        solicitud.save(update_fields=list(campos))
        ahora = f"{solicitud.cuando} ({solicitud.duracion})"
        solicitud.anotar(f"Tiempo ajustado: de {antes} a {ahora}." + (f" Motivo: {nota}" if nota else ''),
                         usuario=request.user)
        contar(avisar_trabajador(solicitud, request, 'Se ajustaron las fechas de tu caso',
                                 f"Las fechas de tu caso cambiaron. Antes: {antes}.",
                                 bloque=nota, bloque_titulo='Motivo'), "Fechas ajustadas.")


class RegistrarPermisoView(ApruebaMixin, View):
    """La oficina registra la solicitud a nombre de alguien (quien avisó por teléfono, por ejemplo)."""
    template_name = 'gestion/permisos_registrar.html'

    def get(self, request):
        hoy = timezone.localdate()
        form = SolicitudPermisoForm(por_oficina=True, initial={
            'fecha_inicio': hoy, 'fecha_fin': hoy, 'persona': request.GET.get('persona')})
        return render(request, self.template_name, _contexto_formulario(form))

    def post(self, request):
        form = SolicitudPermisoForm(request.POST, request.FILES, por_oficina=True)
        if not form.is_valid():
            return render(request, self.template_name, _contexto_formulario(form), status=400)
        solicitud = crear_solicitud(form.cleaned_data, form.cleaned_data['persona'], request,
                                    usuario=request.user)
        messages.success(request, f"Quedó registrado a nombre de {solicitud.persona_nombre}.")
        return redirect('gestion:permiso_detalle', pk=solicitud.pk)


class SoportePermisoView(PermisosMixin, View):
    def get(self, request, pk):
        soporte = get_object_or_404(SoportePermiso.objects.select_related('solicitud'), pk=pk)
        if not puede_ver(request.user, soporte.solicitud):
            raise Http404
        return _ArchivoSoporte.responder(soporte, descargar=request.GET.get('descargar') == '1')


class AjustesPermisosView(ApruebaMixin, View):
    """Los correos de los avisos, los días de antelación y los enlaces personales del equipo."""
    template_name = 'gestion/permisos_ajustes.html'

    def _enlace(self, request, persona):
        enlace, _ = EnlacePermisos.objects.get_or_create(usuario=persona)
        return enlace, request.build_absolute_uri(reverse('gestion:enlace_mis_permisos', args=[enlace.token]))

    def _mandar_enlace(self, request, persona):
        correo = (persona.email or '').strip()
        if not correo:
            return False
        enlace, url = self._enlace(request, persona)
        salio = _enviar([correo], {
            'asunto': 'SOLMED - Tu enlace para pedir permisos',
            'encabezado': 'Permisos y novedades', 'titulo': 'Tu enlace personal de permisos',
            'saludo': f"Hola, {(persona.first_name or _nombre(persona)).split(' ')[0]}:",
            'mensaje': ('Desde ahora los permisos, las urgencias y los accidentes laborales se reportan '
                        'por la plataforma. Este enlace es solo tuyo y no pide contraseña: guárdalo y '
                        'no lo compartas.'),
            'filas': [], 'boton_url': url, 'boton_texto': 'Pedir un permiso o reportar una novedad'})
        if salio:
            enlace.enviado_en = timezone.now()
            enlace.save(update_fields=['enviado_en'])
        return salio

    def _pintar(self, request, ajustes, errores=None, status=200):
        enlaces = {e.usuario_id: e for e in EnlacePermisos.objects.all()}
        personas = []
        for p in personal_activo().prefetch_related('groups'):
            enlace = enlaces.get(p.pk)
            personas.append({
                'persona': p, 'nombre': _nombre(p), 'con_usuario': p.has_usable_password(),
                'cargo': ', '.join(g.name for g in p.groups.all()) or '—',
                'enlace': enlace,
                'url': request.build_absolute_uri(
                    reverse('gestion:enlace_mis_permisos', args=[enlace.token])) if enlace else '',
            })
        return render(request, self.template_name, {
            'ajustes': ajustes, 'errores': errores or {}, 'personas': personas,
            'sin_usuario': sum(1 for p in personas if not p['con_usuario']),
        }, status=status)

    def get(self, request):
        return self._pintar(request, AjustesPermisos.actuales())

    def post(self, request):
        ajustes = AjustesPermisos.actuales()
        accion = request.POST.get('accion')
        aqui = redirect('gestion:permisos_ajustes')
        if accion == 'guardar':
            errores = {}
            for area in AREAS:
                crudo = request.POST.get(f'correos_{area}') or ''
                setattr(ajustes, f'correos_{area}', crudo.strip())
                for correo in ajustes.lista(area):
                    try:
                        validate_email(correo)
                    except ValidationError:
                        errores[area] = f"«{correo}» no es un correo válido."
                        break
            try:
                ajustes.dias_antelacion = int(request.POST.get('dias_antelacion') or '')
                if not 0 <= ajustes.dias_antelacion <= 30:
                    raise ValueError
            except ValueError:
                errores['dias'] = "Escribe un número de días entre 0 y 30."
            if errores:
                return self._pintar(request, ajustes, errores, status=400)
            ajustes.save()
            messages.success(request, "Ajustes guardados.")
            return aqui

        if accion == 'enviar_todos':
            enviados, sin_correo = 0, []
            for p in personal_activo():
                if p.has_usable_password():
                    continue
                if self._mandar_enlace(request, p):
                    enviados += 1
                else:
                    sin_correo.append(_nombre(p))
            messages.success(request, f"Enlace enviado a {enviados} persona{'s' if enviados != 1 else ''}.")
            if sin_correo:
                messages.warning(request, "No se le pudo enviar a: " + ', '.join(sin_correo)
                                 + ". Copia su enlace y pásaselo por otro medio.")
            return aqui

        persona = get_object_or_404(personal_activo(), pk=request.POST.get('persona'))
        if accion == 'crear':
            self._enlace(request, persona)
            messages.success(request, f"Enlace de {_nombre(persona)} listo para copiar.")
        elif accion == 'enviar':
            if not (persona.email or '').strip():
                messages.error(request, f"{_nombre(persona)} no tiene correo registrado: copia el enlace "
                                        "y pásaselo por otro medio.")
            elif self._mandar_enlace(request, persona):
                messages.success(request, f"Enlace enviado a {persona.email}.")
            else:
                messages.error(request, f"El correo a {persona.email} no salió. Intenta de nuevo.")
        elif accion == 'cambiar':
            EnlacePermisos.objects.filter(usuario=persona).delete()
            self._enlace(request, persona)
            messages.success(request, f"{_nombre(persona)} tiene un enlace nuevo: el anterior ya no sirve. "
                                      "Envíaselo otra vez.")
        return aqui
