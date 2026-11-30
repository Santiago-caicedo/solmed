"""
Talento humano › Reglamento interno (nov-2026, Santiago).

El Reglamento Interno de Trabajo de SOLMED (versión de junio de 2026) para
leerlo dentro del sistema, con su índice por capítulos, y la planilla de
firmas: cada trabajador con la fecha en que lo firmó. La firma en sí queda
vacía de momento; solo se registra la fecha.

El texto vive en dos parciales GENERADOS desde el .doc de la empresa
(`partials/_reglamento_texto.html` y `_reglamento_indice.html`); el PDF del
documento original está en `gestion/documentos/` y se descarga por una vista,
sin depender de publicar los estáticos.

Lo ven quienes entran a Personal (gestión y el rol Talento Humano); las
fechas las cambia quien puede editar Personal.
"""
import datetime
import os

from django.contrib import messages
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from .models import FirmaReglamento
from .views import PersonalRequiredMixin

VERSION = 'Junio de 2026'
VIGENTE_DESDE = datetime.date(2026, 6, 25)
PDF = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'documentos',
                   'reglamento_interno_trabajo_2026-06.pdf')
NOMBRE_PDF = 'Reglamento Interno de Trabajo - SOLMED SAS - junio 2026.pdf'


def _resumen():
    firmas = list(FirmaReglamento.objects.select_related('persona').order_by('nombre'))
    firmaron = sum(1 for f in firmas if f.fecha_firma)
    return firmas, {'total': len(firmas), 'firmaron': firmaron, 'pendientes': len(firmas) - firmaron,
                    'pct': round(firmaron * 100 / len(firmas)) if firmas else 0}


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


class ReglamentoInternoPDFView(PersonalRequiredMixin, View):
    """El documento original, tal como lo emitió la empresa."""
    acceso = 'personal.ver'

    def get(self, request):
        if not os.path.exists(PDF):
            raise Http404
        return FileResponse(open(PDF, 'rb'), content_type='application/pdf',
                            as_attachment=request.GET.get('descargar') == '1', filename=NOMBRE_PDF)
