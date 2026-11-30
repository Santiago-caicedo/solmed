"""
Talento humano › Reglamento interno (nov-2026, Santiago).

El Reglamento Interno de Trabajo de SOLMED (versión de junio de 2026) para
leerlo dentro del sistema, con su índice por capítulos, y la planilla de
firmas: cada trabajador con la fecha en que lo firmó.

Dic-2026: la firma se recoge aquí mismo. La administradora pulsa «Registrar
firma», le pasa el celular al trabajador y este firma con el dedo (como en
las actas de servicio). Al correo del trabajador le llega SU copia: el PDF
del reglamento con una hoja final que lleva solo su firma, nunca la de sus
compañeros. La copia no se guarda: se arma al momento desde el PDF original
y la firma de esa persona.

El texto vive en dos parciales GENERADOS desde el .doc de la empresa
(`partials/_reglamento_texto.html` y `_reglamento_indice.html`); el PDF del
documento original está en `gestion/documentos/` y se descarga por una vista,
sin depender de publicar los estáticos.

Lo ven quienes entran a Personal (gestión y el rol Talento Humano); las
fechas y las firmas las registra quien puede editar Personal.
"""
import base64
import datetime
import io
import logging
import os

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views import View

from .models import FirmaReglamento
from .views import PersonalRequiredMixin, _decodificar_firma_png

logger = logging.getLogger(__name__)

VERSION = 'Junio de 2026'
VIGENTE_DESDE = datetime.date(2026, 6, 25)
PDF = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'documentos',
                   'reglamento_interno_trabajo_2026-06.pdf')
NOMBRE_PDF = 'Reglamento Interno de Trabajo - SOLMED SAS - junio 2026.pdf'
# Lo que el trabajador declara al firmar. Sale igual en la pantalla de firma y en su copia.
DECLARACION = ("declaro que recibí, leí y conozco el Reglamento Interno de Trabajo de SOLMED S.A.S. "
               "(versión de junio de 2026), y me comprometo a cumplirlo.")


def _resumen():
    firmas = list(FirmaReglamento.objects.select_related('persona').order_by('nombre'))
    firmaron = sum(1 for f in firmas if f.fecha_firma)
    return firmas, {'total': len(firmas), 'firmaron': firmaron, 'pendientes': len(firmas) - firmaron,
                    'pct': round(firmaron * 100 / len(firmas)) if firmas else 0,
                    'con_firma': sum(1 for f in firmas if f.firma)}


def _correo_sugerido(firma):
    return firma.correo or (firma.persona.email if firma.persona_id else '')


def pdf_firmado(firma):
    """El reglamento original + una hoja final con la firma de ESTA persona. Devuelve los bytes."""
    from pypdf import PdfReader, PdfWriter
    from weasyprint import HTML

    with firma.firma.open('rb') as fh:
        firma_b64 = 'data:image/png;base64,' + base64.b64encode(fh.read()).decode()
    logo = os.path.join(settings.BASE_DIR, 'static', 'images', 'logo-solmed.png')
    logo_b64 = ''
    if os.path.exists(logo):
        with open(logo, 'rb') as fh:
            logo_b64 = 'data:image/png;base64,' + base64.b64encode(fh.read()).decode()
    registrada = timezone.localtime(firma.firma_registrada_en) if firma.firma_registrada_en else None
    por = firma.firma_registrada_por
    hoja = render_to_string('gestion/reglamento_constancia_pdf.html', {
        'f': firma, 'firma_b64': firma_b64, 'logo_b64': logo_b64, 'declaracion': DECLARACION,
        'version': VERSION, 'registrada': registrada,
        'registrada_por': (por.get_full_name() or por.username) if por else '',
    })
    escritor = PdfWriter()
    escritor.append(PdfReader(PDF))
    escritor.append(PdfReader(io.BytesIO(HTML(string=hoja).write_pdf())))
    escritor.add_metadata({'/Title': f'Reglamento Interno de Trabajo - firmado por {firma.nombre}'})
    salida = io.BytesIO()
    escritor.write(salida)
    return salida.getvalue()


def _nombre_copia(firma):
    return f'Reglamento Interno de Trabajo - SOLMED SAS - firmado por {firma.nombre}.pdf'


def enviar_copia(firma):
    """Manda al trabajador su copia firmada. True si salió; si falla, queda en el log y se avisa en pantalla."""
    if not firma.correo or not firma.firma:
        return False
    primer = firma.nombre.split()[0] if firma.nombre else ''
    cuerpo = '\n'.join([
        f'Hola, {primer}:',
        '',
        'Adjunto va tu copia del Reglamento Interno de Trabajo de SOLMED S.A.S. '
        f'(versión de {VERSION.lower()}), con tu firma en la última página.',
        '',
        'Guárdala para consultarla cuando la necesites.',
        '',
        'Este correo lo envía el sistema de gestión SOLMED SAS.',
    ])
    try:
        correo = EmailMessage(subject='Tu copia firmada del Reglamento Interno de Trabajo · SOLMED',
                              body=cuerpo, from_email=settings.DEFAULT_FROM_EMAIL, to=[firma.correo])
        correo.attach(_nombre_copia(firma), pdf_firmado(firma), 'application/pdf')
        correo.send(fail_silently=False)
    except Exception:  # noqa: BLE001 — la firma ya quedó; el correo se puede reenviar.
        logger.exception('No se pudo enviar la copia del reglamento a %s', firma.correo)
        return False
    firma.copia_enviada_en = timezone.now()
    firma.save(update_fields=['copia_enviada_en'])
    return True


class ReglamentoInternoView(PersonalRequiredMixin, View):
    """El reglamento para leer (`?ver=texto`, por defecto) y la planilla de firmas (`?ver=firmas`)."""
    acceso = 'personal.ver'
    acceso_escribir = 'personal.editar'
    template_name = 'gestion/reglamento_interno.html'

    def get(self, request):
        ver = 'firmas' if request.GET.get('ver') == 'firmas' else 'texto'
        firmas, resumen = _resumen()
        return render(request, self.template_name, {
            'ver': ver, 'firmas': firmas, 'resumen': resumen,
            'pendientes': [f for f in firmas if not f.fecha_firma],
            'version': VERSION, 'vigente_desde': VIGENTE_DESDE,
        })

    def post(self, request):
        """Poner, corregir o quitar la fecha de firma de un trabajador."""
        firma = get_object_or_404(FirmaReglamento, pk=request.POST.get('firma'))
        crudo = (request.POST.get('fecha') or '').strip()
        volver = reverse('gestion:reglamento_interno') + '?ver=firmas'
        if not crudo:
            firma.fecha_firma = None
            firma.save(update_fields=['fecha_firma'])
            messages.success(request, f"{firma.nombre} quedó sin fecha de firma.")
            return redirect(volver)
        try:
            fecha = datetime.date.fromisoformat(crudo)
        except ValueError:
            messages.error(request, "Esa fecha no es válida.")
            return redirect(volver)
        if fecha < VIGENTE_DESDE - datetime.timedelta(days=60) or fecha > timezone.localdate():
            messages.error(request, "Revisa la fecha: no puede ser futura ni muy anterior al reglamento.")
            return redirect(volver)
        firma.fecha_firma = fecha
        firma.nota = ''
        firma.save(update_fields=['fecha_firma', 'nota'])
        messages.success(request, f"{firma.nombre} firmó el {fecha:%d/%m/%Y}.")
        return redirect(volver)


class FirmarReglamentoView(PersonalRequiredMixin, View):
    """
    La hoja para firmar con el dedo, pensada para el celular de la administradora.
    Si la persona ya firmó, la misma pantalla muestra su firma y deja reenviar la copia
    (por ejemplo, a un correo corregido).
    """
    acceso = 'personal.editar'
    acceso_escribir = 'personal.editar'
    template_name = 'gestion/reglamento_firmar.html'

    def _pintar(self, request, firma, correo, error=''):
        return render(request, self.template_name, {
            'f': firma, 'correo': correo, 'error': error, 'declaracion': DECLARACION,
            'version': VERSION, 'fecha': firma.fecha_firma or timezone.localdate(),
        }, status=400 if error else 200)

    def get(self, request, pk):
        firma = get_object_or_404(FirmaReglamento.objects.select_related('persona'), pk=pk)
        return self._pintar(request, firma, _correo_sugerido(firma))

    def post(self, request, pk):
        firma = get_object_or_404(FirmaReglamento.objects.select_related('persona'), pk=pk)
        correo = (request.POST.get('correo') or '').strip()
        volver = reverse('gestion:reglamento_interno') + '?ver=firmas'
        if correo:
            try:
                validate_email(correo)
            except ValidationError:
                return self._pintar(request, firma, correo, 'Ese correo no es válido. Revísalo o déjalo vacío.')

        if request.POST.get('accion') == 'reenviar':
            if not firma.firma:
                return redirect(reverse('gestion:firmar_reglamento', args=[firma.pk]))
            if not correo:
                return self._pintar(request, firma, correo, 'Escribe el correo al que se envía la copia.')
            firma.correo = correo
            firma.save(update_fields=['correo'])
            if enviar_copia(firma):
                messages.success(request, f"Copia firmada enviada a {correo}.")
            else:
                messages.error(request, f"No se pudo enviar la copia a {correo}. Intenta de nuevo en un momento.")
            return redirect(volver)

        if firma.firma:
            messages.info(request, f"{firma.nombre} ya había firmado.")
            return redirect(volver)
        crudo = _decodificar_firma_png(request.POST.get('signature_data'))
        if crudo is None:
            return self._pintar(request, firma, correo, 'Falta la firma: que la persona firme en el recuadro.')
        firma.firma.save(f'reglamento_{firma.pk}.png', ContentFile(crudo), save=False)
        firma.firma_registrada_en = timezone.now()
        firma.firma_registrada_por = request.user
        firma.correo = correo
        if not firma.fecha_firma:
            # Quien no tenía fecha en la planilla de papel firma hoy.
            firma.fecha_firma = timezone.localdate()
            firma.nota = ''
        firma.save()
        if not correo:
            messages.warning(request, f"Quedó la firma de {firma.nombre}. No se envió copia porque no hay correo: "
                                      "puedes enviarla después desde su firma.")
        elif enviar_copia(firma):
            messages.success(request, f"Quedó la firma de {firma.nombre} y su copia se envió a {correo}.")
        else:
            messages.warning(request, f"Quedó la firma de {firma.nombre}, pero el correo a {correo} no salió. "
                                      "Puedes reenviarlo desde su firma.")
        return redirect(volver)


class CopiaFirmadaReglamentoView(PersonalRequiredMixin, View):
    """La copia personal de un trabajador (el reglamento + su hoja de firma), para verla o descargarla."""
    acceso = 'personal.ver'

    def get(self, request, pk):
        firma = get_object_or_404(FirmaReglamento, pk=pk)
        if not firma.firma:
            raise Http404
        respuesta = HttpResponse(pdf_firmado(firma), content_type='application/pdf')
        respuesta['Content-Disposition'] = content_disposition_header(
            request.GET.get('descargar') == '1', _nombre_copia(firma))
        return respuesta


class ReglamentoInternoPDFView(PersonalRequiredMixin, View):
    """El documento original, tal como lo emitió la empresa."""
    acceso = 'personal.ver'

    def get(self, request):
        if not os.path.exists(PDF):
            raise Http404
        return FileResponse(open(PDF, 'rb'), content_type='application/pdf',
                            as_attachment=request.GET.get('descargar') == '1', filename=NOMBRE_PDF)
