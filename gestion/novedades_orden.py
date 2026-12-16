"""
Novedad de la orden (dic-2026, pedido de la clienta): después de programada,
a una orden le puede cambiar el vehículo, el conductor o los ayudantes. Se
registra desde el expediente con «Registrar novedad»: el cambio queda en la
orden, su programación y su recorrido, se le avisa por correo a quien entra,
a quien sale (con sus nuevas instrucciones) y a quien sigue, y queda el
rastro en el historial de la orden.

No confundir con la «Novedad» del plan de trabajo (permisos, vacaciones).
"""
import types
import uuid

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.files.base import ContentFile
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.views import View

from .cartera import solo_cartera
from .forms import ProgramacionCuadrillaForm
from .models import Manifiesto, NovedadOrden, OrdenServicio, Preoperacional
from . import views as v

# Los tres puestos del servicio: (campo de la cuadrilla y del recorrido, nombre, slot del ayudante).
PUESTOS = [('conductor', 'Conductor', None), ('ayudante', 'Ayudante', 1), ('ayudante2', 'Segundo ayudante', 2)]


def _nombre(persona):
    return (persona.get_full_name() or persona.username) if persona else 'Nadie'


def puede_registrar_novedad(orden):
    """(se puede, por qué no): solo mientras el servicio no se haya cerrado."""
    programacion = getattr(orden, 'programacion_origen', None)
    if programacion is None or orden.pk < OrdenServicio.NUMERO_INICIAL:
        return False, "Esta orden no tiene programación."
    if programacion.es_especial:
        return False, "La orden la presta un contratista: no lleva personal ni vehículo de SOLMED."
    if orden.estado_orden in ('FINALIZADA', 'CANCELADA'):
        return False, f"La orden ya está {orden.get_estado_orden_display().lower()}."
    recorrido = orden.recorridos.first()
    if recorrido is None or programacion.cuadrillas.first() is None:
        return False, "La orden no tiene recorrido con personal asignado."
    if Manifiesto.objects.filter(recorrido=recorrido).exclude(firma_cliente='').exclude(
            firma_cliente__isnull=True).exists():
        return False, "El cliente ya firmó el acta de este servicio."
    return True, ''


class NovedadOrdenForm(ProgramacionCuadrillaForm):
    """El personal y el vehículo de la cuadrilla, más el porqué del cambio."""
    motivo = forms.CharField(
        label="Motivo de la novedad",
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2,
                                     'placeholder': 'Ej: el camión entró a taller'}))
    instrucciones_entran = forms.CharField(
        label="Instrucciones para quienes entran al servicio", required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 2,
                                     'placeholder': 'Opcional. Les llega en su correo.'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Las novedades del turno y las observaciones de cada ayudante no se tocan aquí.
        for campo in ('ayudante_novedad', 'ayudante2_novedad', 'apoya_disposicion_vehiculo',
                      'ayudante2_apoya_disposicion_vehiculo', 'ayudante_observacion',
                      'ayudante2_observacion', 'conductor_solo'):
            del self.fields[campo]

    def clean(self):
        cleaned = super().clean()
        personas = [cleaned.get(c) for c, _, _ in PUESTOS if cleaned.get(c)]
        if len(set(personas)) != len(personas):
            raise forms.ValidationError("Una misma persona no puede ir en dos puestos del servicio.")
        return cleaned

    def save(self, commit=True):
        # Sin el save del padre: ese reescribe las novedades del turno, que aquí no vienen.
        return forms.ModelForm.save(self, commit=commit)


def _correo_novedad(persona, ctx):
    """Correo de marca para quien sale del servicio o sigue en él. Devuelve (enviado, aviso)."""
    nombre = _nombre(persona)
    correo = (persona.email or '').strip()
    if not correo:
        return False, f"{nombre} no tiene correo registrado: no se le pudo avisar"
    ctx = dict(ctx, nombre=nombre, primer_nombre=(persona.first_name or nombre).split(' ')[0])
    lineas = [f"Hola {nombre},", "", ctx['mensaje'], "", f"Motivo: {ctx['motivo']}"]
    lineas += [f"{c['que']}: {c['antes']} -> {c['ahora']}" for c in ctx.get('cambios', [])]
    if ctx.get('instrucciones'):
        lineas += ["", "INSTRUCCIONES PARA TI:", ctx['instrucciones']]
    lineas += ["", "Cordialmente,", "SOLMED SAS"]
    mensaje = EmailMultiAlternatives(
        subject=ctx['asunto'], body="\n".join(lineas),
        from_email=settings.DEFAULT_FROM_EMAIL, to=[correo], reply_to=v._reply_to())
    mensaje.attach_alternative(
        get_template('gestion/correo_novedad_orden.html').render(ctx), 'text/html')
    mensaje.send(fail_silently=False)
    return True, None


class RegistrarNovedadOrdenView(v.AsesorRequiredMixin, View):
    acceso = 'ordenes.editar'
    template_name = 'gestion/form_novedad_orden.html'

    def _orden(self, request, pk):
        orden = get_object_or_404(solo_cartera(OrdenServicio.objects.all(), request.user), pk=pk)
        se_puede, razon = puede_registrar_novedad(orden)
        if not se_puede:
            messages.error(request, f"No se puede registrar una novedad: {razon}")
            return orden, None
        return orden, orden.programacion_origen.cuadrillas.select_related(
            'conductor', 'ayudante', 'ayudante2', 'vehiculo').first()

    def _render(self, request, orden, cuadrilla, form, actuales):
        return render(request, self.template_name, {
            'orden': orden, 'form': form, 'actuales': actuales,
            'instrucciones_sale': {str(p.pk): request.POST.get(f'instrucciones_sale_{p.pk}', '')
                                   for _, _, p in actuales if p},
        })

    @staticmethod
    def _actuales(cuadrilla):
        return [(campo, etiqueta, getattr(cuadrilla, campo)) for campo, etiqueta, _ in PUESTOS]

    def get(self, request, pk):
        orden, cuadrilla = self._orden(request, pk)
        if cuadrilla is None:
            return redirect('gestion:detalle_orden', pk=orden.pk)
        return self._render(request, orden, cuadrilla, NovedadOrdenForm(instance=cuadrilla),
                            self._actuales(cuadrilla))

    def post(self, request, pk):
        orden, cuadrilla = self._orden(request, pk)
        if cuadrilla is None:
            return redirect('gestion:detalle_orden', pk=orden.pk)
        programacion = orden.programacion_origen
        recorrido = orden.recorridos.first()

        # La foto de ANTES se toma ya: validar el formulario cambia la cuadrilla en memoria.
        actuales = self._actuales(cuadrilla)
        antes = {campo: persona for campo, _, persona in actuales}
        vehiculo_antes = cuadrilla.vehiculo

        form = NovedadOrdenForm(request.POST, instance=cuadrilla)
        if not form.is_valid():
            return self._render(request, orden, cuadrilla, form, actuales)
        ahora = {campo: form.cleaned_data.get(campo) for campo, _, _ in PUESTOS}
        vehiculo_ahora = form.cleaned_data['vehiculo']
        cambio_vehiculo = vehiculo_antes != vehiculo_ahora
        puestos_cambiados = [campo for campo, _, _ in PUESTOS if antes[campo] != ahora[campo]]
        if not (cambio_vehiculo or puestos_cambiados):
            form.add_error(None, "No cambiaste nada: la novedad es para cambiar el vehículo, "
                                 "el conductor o los ayudantes.")
            return self._render(request, orden, cuadrilla, form, actuales)

        # Las mismas exigencias que al programar: cursos y seguridad social.
        exigencias = types.SimpleNamespace(cleaned_data={
            'exige_curso_alturas': programacion.exige_curso_alturas,
            'exige_curso_confinados': programacion.exige_curso_confinados})
        cursos_ok = v._validar_cursos_cuadrilla(exigencias, form)
        ss_ok = v._validar_ss_cuadrilla(exigencias, form)
        if not (cursos_ok and ss_ok):
            messages.error(request, "No se guardó: revisa la documentación del personal asignado "
                                    "(seguridad social vigente y cursos exigidos).")
            return self._render(request, orden, cuadrilla, form, actuales)

        motivo = form.cleaned_data['motivo'].strip()
        instrucciones_entran = form.cleaned_data['instrucciones_entran'].strip()
        cambios = []
        if cambio_vehiculo:
            cambios.append({'que': 'Vehículo', 'antes': vehiculo_antes.placa if vehiculo_antes else 'Ninguno',
                            'ahora': vehiculo_ahora.placa})
        for campo, etiqueta, _ in PUESTOS:
            if campo in puestos_cambiados:
                cambios.append({'que': etiqueta, 'antes': _nombre(antes[campo]),
                                'ahora': _nombre(ahora[campo])})

        avisos_pantalla = []
        with transaction.atomic():
            cuadrilla = form.save(commit=False)
            # «Va solo» se sigue de lo que quedó: con ayudante ya no va solo.
            cuadrilla.conductor_solo = not (cuadrilla.ayudante_id or cuadrilla.ayudante2_id)
            for campo, _, slot in PUESTOS:
                if slot and campo in puestos_cambiados:
                    # El enlace personal del que estaba deja de servir, y lo que
                    # se le había escrito a él no es para el que llega.
                    setattr(cuadrilla, 'token_ayudante' if slot == 1 else 'token_ayudante2', uuid.uuid4())
                    setattr(cuadrilla, 'ayudante_observacion' if slot == 1 else 'ayudante2_observacion',
                            instrucciones_entran if ahora[campo] else '')
            cuadrilla.save()

            novedad = NovedadOrden(orden=orden, registrada_por=request.user, motivo=motivo,
                                   cambios=cambios, instrucciones_entran=instrucciones_entran)
            # El preoperacional es de ESE conductor con ESE vehículo: si cambia
            # alguno, se guarda en PDF con la novedad y el nuevo llena el suyo.
            pre = Preoperacional.objects.filter(recorrido=recorrido).first()
            if pre is not None and (cambio_vehiculo or 'conductor' in puestos_cambiados):
                try:
                    pdf = v._pdf_preoperacional(pre, request)
                except Exception as e:      # sin el PDF no se borra la evidencia
                    avisos_pantalla.append(f"No se pudo archivar el preoperacional anterior ({e}): "
                                           "sigue en la orden; revísalo.")
                else:
                    novedad.preoperacional_anterior.save(
                        f'preoperacional_orden_{orden.numero_orden}.pdf', ContentFile(pdf), save=False)
                    pre.delete()
                    avisos_pantalla.append("El preoperacional que ya estaba hecho quedó guardado en la "
                                           "novedad; el conductor debe llenar uno nuevo.")
            novedad.save()

            recorrido.vehiculo = cuadrilla.vehiculo
            for campo, _, slot in PUESTOS:
                setattr(recorrido, campo, getattr(cuadrilla, campo))
                if campo in puestos_cambiados:
                    # Las horas y el descuento anotados eran de quien estaba.
                    setattr(recorrido, f'descuento_{campo}_min', None)
                    setattr(recorrido, f'descuento_{campo}_motivo', '')
                    if slot:
                        setattr(recorrido, f'hora_inicio_{campo}', None)
                        setattr(recorrido, f'hora_fin_{campo}', None)
            recorrido.save()

        # ---- Avisos por correo (fuera de la transacción: un fallo no deshace el cambio) ----
        fecha = programacion.fecha.strftime('%d/%m/%Y')
        personas_ahora = {p.pk for p in ahora.values() if p}
        registro = []

        def anotar(persona, papel, enviar, instrucciones=''):
            try:
                enviado, aviso = enviar()
            except Exception as e:
                enviado, aviso = False, f"No se le pudo avisar por correo a {_nombre(persona)} ({e})"
            registro.append({'nombre': _nombre(persona), 'papel': papel, 'enviado': enviado,
                             'detalle': aviso or '', 'instrucciones': instrucciones})
            if aviso:
                avisos_pantalla.append(aviso)

        extra = {'asunto': f"SOLMED - Cambio: ahora vas en el servicio del {fecha}",
                 'aviso_cambio': motivo}
        for campo, etiqueta, slot in PUESTOS:
            entra, sale = ahora[campo], antes[campo]
            if campo in puestos_cambiados:
                if entra is not None:
                    if slot:
                        anotar(entra, 'entra', lambda s=slot: v._correo_ayudante(
                            request, cuadrilla, s, extra=extra), instrucciones_entran)
                    else:
                        anotar(entra, 'entra', lambda: v._correo_conductor(
                            request, cuadrilla, extra=dict(extra, observacion=instrucciones_entran)),
                            instrucciones_entran)
                if sale is not None and sale.pk not in personas_ahora:
                    instrucciones = (request.POST.get(f'instrucciones_sale_{sale.pk}') or '').strip()
                    anotar(sale, 'sale', lambda p=sale, i=instrucciones: _correo_novedad(p, {
                        'asunto': f"SOLMED - Ya no vas en el servicio del {fecha}",
                        'encabezado': 'Cambio en tu programación',
                        'titulo': f"Ya no vas en el servicio del {fecha}",
                        'mensaje': f"Hubo un cambio en la orden #{orden.numero_orden} del {fecha}: "
                                   f"ya no vas en ese servicio.",
                        'motivo': motivo, 'instrucciones': i, 'cambios': []}), instrucciones)
            elif entra is not None:
                # Sigue en su puesto: se le cuenta qué cambió a su alrededor.
                anotar(entra, 'sigue', lambda p=entra: _correo_novedad(p, {
                    'asunto': f"SOLMED - Cambio en tu servicio del {fecha}",
                    'encabezado': 'Cambio en tu servicio',
                    'titulo': f"Cambió tu servicio del {fecha}",
                    'mensaje': f"Sigues en la orden #{orden.numero_orden} del {fecha}, "
                               f"pero hubo estos cambios:",
                    'motivo': motivo, 'instrucciones': '', 'cambios': cambios}))
        novedad.avisos = registro
        novedad.save(update_fields=['avisos'])

        avisados = sum(1 for r in registro if r['enviado'])
        messages.success(request, f"Novedad registrada en la orden #{orden.numero_orden}. "
                                  f"Se le avisó por correo a {avisados} persona{'s' if avisados != 1 else ''}.")
        if cambio_vehiculo and vehiculo_antes:
            avisos_pantalla.append(f"Cambiaste el vehículo: revisa el estado de carga de "
                                   f"{vehiculo_antes.placa} y de {vehiculo_ahora.placa} en su expediente.")
        for aviso in avisos_pantalla:
            messages.warning(request, aviso)
        return redirect('gestion:detalle_orden', pk=orden.pk)
