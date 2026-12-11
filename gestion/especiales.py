"""
Programación especial (dic-2026, pedido de Santiago): órdenes de servicio que
NO presta SOLMED sino un CONTRATISTA.

Se crean desde el botón «Programación especial» de la página de Programación,
aparte de las normales para no mezclarlas. Piden solo lo necesario: cliente,
sede, dirección, fecha, contratista, qué se hace, lo que se cobra, lo que se
le paga al contratista y los soportes. No llevan conductor, vehículo,
recorrido, acta, conciliación ni disposición.

Al guardarla se genera de una vez su OrdenServicio, con el MISMO consecutivo
de las normales: aparece en la lista de órdenes, en facturación (con lo
cobrado como precio sugerido) y en el ingreso del tablero de gerencia por la
fecha del servicio. Como no tiene recorrido que la cierre, se marca
«Realizada» a mano desde su ficha.

Aquí vive también la lista de contratistas, con sus pantallas de alta y
edición (va en el menú Proveedores).
"""
from django import forms
from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import ListView

from .cartera import clientes_de, solo_cartera
from .models import Contratista, DocumentoOrden, OrdenServicio, ProgramacionEspecial, Sede
from .views import AdministradorRequiredMixin, AsesorRequiredMixin, PaginadoMixin

# Tope por archivo para los soportes del contratista.
TAMANO_MAXIMO_ADJUNTO = 15 * 1024 * 1024


# ------------------------------------------------------------------
#  Contratistas
# ------------------------------------------------------------------

class ContratistaForm(forms.ModelForm):
    class Meta:
        model = Contratista
        fields = ['razon_social', 'nit', 'servicios', 'persona_contacto', 'telefono', 'correo', 'activo']
        widgets = {
            'razon_social': forms.TextInput(attrs={'class': 'form-control', 'autofocus': True}),
            'nit': forms.TextInput(attrs={'class': 'form-control'}),
            'servicios': forms.TextInput(attrs={'class': 'form-control',
                                                'placeholder': 'Ej: fumigación, lavado de tanques'}),
            'persona_contacto': forms.TextInput(attrs={'class': 'form-control'}),
            'telefono': forms.TextInput(attrs={'class': 'form-control'}),
            'correo': forms.EmailInput(attrs={'class': 'form-control'}),
            'activo': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }


def _volver_a(request, por_defecto):
    """El `next` de la URL si es de este sitio (p. ej. volver a la programación especial)."""
    siguiente = request.POST.get('next') or request.GET.get('next') or ''
    if siguiente and url_has_allowed_host_and_scheme(siguiente, {request.get_host()},
                                                     require_https=request.is_secure()):
        return siguiente
    return por_defecto


class ListaContratistasView(AsesorRequiredMixin, PaginadoMixin, ListView):
    acceso = 'otros_proveedores.ver'
    model = Contratista
    template_name = 'gestion/especiales/lista_contratistas.html'
    context_object_name = 'contratistas'

    def get_queryset(self):
        from django.db.models import Count
        return (Contratista.objects.annotate(n_ordenes=Count('programaciones'))
                .order_by('-activo', 'razon_social'))


class _FormularioContratista(AsesorRequiredMixin, View):
    acceso = 'otros_proveedores.editar'
    template_name = 'gestion/especiales/form_contratista.html'

    def _render(self, request, form):
        return render(request, self.template_name, {'form': form, 'next': _volver_a(request, '')})

    def _guardar(self, request, form, mensaje):
        if not form.is_valid():
            return self._render(request, form)
        contratista = form.save()
        messages.success(request, mensaje.format(contratista))
        destino = _volver_a(request, reverse('gestion:lista_contratistas'))
        # De vuelta a la programación especial, con el contratista ya elegido.
        if destino != reverse('gestion:lista_contratistas'):
            destino += ('&' if '?' in destino else '?') + f'contratista={contratista.pk}'
        return redirect(destino)


class CrearContratistaView(_FormularioContratista):
    def get(self, request):
        return self._render(request, ContratistaForm())

    def post(self, request):
        return self._guardar(request, ContratistaForm(request.POST), "Contratista «{}» creado.")


class ActualizarContratistaView(_FormularioContratista):
    def get(self, request, pk):
        return self._render(request, ContratistaForm(instance=get_object_or_404(Contratista, pk=pk)))

    def post(self, request, pk):
        form = ContratistaForm(request.POST, instance=get_object_or_404(Contratista, pk=pk))
        return self._guardar(request, form, "Contratista «{}» actualizado.")


class EliminarContratistaView(AdministradorRequiredMixin, View):
    """Solo si no tiene órdenes: con órdenes se desactiva, para no perder a quién se le pagó."""
    acceso = 'otros_proveedores.eliminar'

    def post(self, request, pk):
        contratista = get_object_or_404(Contratista, pk=pk)
        if contratista.programaciones.exists():
            messages.error(request, f"«{contratista}» ya tiene órdenes de servicio: no se puede "
                                    "eliminar. Edítalo y desmárcalo como activo para que ya no salga.")
        else:
            nombre = str(contratista)
            contratista.delete()
            messages.success(request, f"Contratista «{nombre}» eliminado.")
        return redirect('gestion:lista_contratistas')


# ------------------------------------------------------------------
#  Programación especial
# ------------------------------------------------------------------

class ProgramacionEspecialForm(forms.Form):
    cliente = forms.ModelChoiceField(
        queryset=None, label="Cliente",
        widget=forms.Select(attrs={'class': 'form-select'}))
    sede_cliente = forms.ModelChoiceField(
        queryset=Sede.objects.none(), required=False, label="Sede",
        widget=forms.Select(attrs={'class': 'form-select'}))
    direccion = forms.CharField(
        max_length=255, required=False, label="Dirección del servicio",
        help_text="Si la dejas vacía se usa la de la sede o la del cliente.",
        widget=forms.TextInput(attrs={'class': 'form-control'}))
    fecha = forms.DateField(
        label="Fecha del servicio",
        widget=forms.DateInput(attrs={'class': 'form-control', 'type': 'date'}, format='%Y-%m-%d'))
    contratista = forms.ModelChoiceField(
        queryset=None, label="Contratista que presta el servicio",
        widget=forms.Select(attrs={'class': 'form-select'}))
    descripcion = forms.CharField(
        label="Qué servicio se presta",
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 3,
                                     'placeholder': 'Ej: Fumigación de la bodega principal'}))
    valor_cliente = forms.DecimalField(
        max_digits=10, decimal_places=2, min_value=0, required=False,
        label="Lo que se le cobra al cliente",
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '1', 'min': '0'}))
    valor_contratista = forms.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False,
        label="Lo que se le paga al contratista",
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '1', 'min': '0'}))

    def __init__(self, *args, usuario=None, actual=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['cliente'].queryset = clientes_de(usuario).order_by('nombre')
        # El contratista de una orden que se edita sigue saliendo aunque ya esté inactivo.
        contratistas = Contratista.objects.filter(activo=True)
        if actual is not None:
            contratistas = contratistas | Contratista.objects.filter(pk=actual.contratista_id)
        self.fields['contratista'].queryset = contratistas.distinct().order_by('razon_social')
        self.fields['sede_cliente'].queryset = Sede.objects.all()

    def clean(self):
        datos = super().clean()
        cliente, sede = datos.get('cliente'), datos.get('sede_cliente')
        if sede is not None and cliente is not None and sede.cliente_id != cliente.pk:
            self.add_error('sede_cliente', "Esa sede no es de este cliente.")
        return datos


def _adjuntos_validos(request):
    """Los archivos subidos en «Soportes», o un error para mostrar."""
    archivos = request.FILES.getlist('adjuntos')
    grandes = [a.name for a in archivos if a.size > TAMANO_MAXIMO_ADJUNTO]
    if grandes:
        return archivos, f"Estos archivos pesan más de 15 MB: {', '.join(grandes)}."
    return archivos, None


def _guardar_adjuntos(orden, archivos):
    for archivo in archivos:
        DocumentoOrden.objects.create(orden=orden, archivo=archivo,
                                      descripcion='Soporte del contratista')


def _contexto_formulario(request, form, especial=None):
    from .views import _direcciones_clientes, _sedes_por_cliente
    return {
        'form': form,
        'especial': especial,
        'sedes_por_cliente': _sedes_por_cliente(request.user),
        'direcciones_clientes': _direcciones_clientes(request.user),
        'documentos': list(especial.orden.documentos.all()) if especial else [],
    }


def _direccion(datos):
    sede = datos.get('sede_cliente')
    return ((datos.get('direccion') or '').strip()
            or (sede.direccion if sede is not None else '')
            or datos['cliente'].direccion or 'Por definir')


class CrearProgramacionEspecialView(AsesorRequiredMixin, View):
    acceso = 'programacion.editar'
    template_name = 'gestion/especiales/form_especial.html'

    def get(self, request):
        inicial = {}
        if request.GET.get('contratista'):
            inicial['contratista'] = request.GET['contratista']
        form = ProgramacionEspecialForm(usuario=request.user, initial=inicial)
        return render(request, self.template_name, _contexto_formulario(request, form))

    def post(self, request):
        form = ProgramacionEspecialForm(request.POST, usuario=request.user)
        archivos, error = _adjuntos_validos(request)
        if error:
            form.add_error(None, error)
        if not form.is_valid():
            return render(request, self.template_name, _contexto_formulario(request, form))
        datos = form.cleaned_data
        with transaction.atomic():
            # Sin conciliación ni disposición: no hay cantidad de transporte
            # ni residuo que siga SOLMED (los dos quedan en NO_APLICA).
            orden = OrdenServicio.objects.create(
                cliente=datos['cliente'],
                asesor=request.user,
                direccion_servicio=_direccion(datos),
                descripcion=datos['descripcion'],
                valor_servicio=datos.get('valor_cliente') or 0,
                estado_conciliacion='NO_APLICA',
                estado_disposicion='NO_APLICA',
            )
            especial = ProgramacionEspecial.objects.create(
                orden=orden,
                contratista=datos['contratista'],
                fecha=datos['fecha'],
                sede_cliente=datos.get('sede_cliente'),
                valor_contratista=datos.get('valor_contratista'),
                creado_por=request.user,
            )
            _guardar_adjuntos(orden, archivos)
        messages.success(request, f"Orden de servicio #{orden.numero_orden} creada. "
                                  f"La presta {especial.contratista}.")
        return redirect('gestion:detalle_especial', pk=orden.pk)


def _especial_de(request, pk):
    """La programación especial de la orden `pk`, si la orden es de la cartera de quien entra."""
    ordenes = solo_cartera(OrdenServicio.objects.all(), request.user)
    orden = get_object_or_404(ordenes, pk=pk)
    return get_object_or_404(
        ProgramacionEspecial.objects.select_related('contratista', 'sede_cliente', 'orden__cliente',
                                                    'orden__asesor', 'creado_por'),
        orden=orden)


class EditarProgramacionEspecialView(AsesorRequiredMixin, View):
    acceso = 'ordenes.editar'
    template_name = 'gestion/especiales/form_especial.html'

    def get(self, request, pk):
        especial = _especial_de(request, pk)
        orden = especial.orden
        form = ProgramacionEspecialForm(usuario=request.user, actual=especial, initial={
            'cliente': orden.cliente_id,
            'sede_cliente': especial.sede_cliente_id,
            'direccion': orden.direccion_servicio,
            'fecha': especial.fecha,
            'contratista': especial.contratista_id,
            'descripcion': orden.descripcion,
            'valor_cliente': orden.valor_servicio or None,
            'valor_contratista': especial.valor_contratista,
        })
        return render(request, self.template_name, _contexto_formulario(request, form, especial))

    def post(self, request, pk):
        especial = _especial_de(request, pk)
        form = ProgramacionEspecialForm(request.POST, usuario=request.user, actual=especial)
        archivos, error = _adjuntos_validos(request)
        if error:
            form.add_error(None, error)
        if not form.is_valid():
            return render(request, self.template_name, _contexto_formulario(request, form, especial))
        datos = form.cleaned_data
        orden = especial.orden
        with transaction.atomic():
            orden.cliente = datos['cliente']
            orden.direccion_servicio = _direccion(datos)
            orden.descripcion = datos['descripcion']
            orden.valor_servicio = datos.get('valor_cliente') or 0
            orden.save(update_fields=['cliente', 'direccion_servicio', 'descripcion', 'valor_servicio'])
            especial.contratista = datos['contratista']
            especial.fecha = datos['fecha']
            especial.sede_cliente = datos.get('sede_cliente')
            especial.valor_contratista = datos.get('valor_contratista')
            especial.save()
            _guardar_adjuntos(orden, archivos)
        messages.success(request, f"Orden #{orden.numero_orden} actualizada.")
        return redirect('gestion:detalle_especial', pk=orden.pk)


class DetalleProgramacionEspecialView(AsesorRequiredMixin, View):
    """
    La ficha de una orden especial: sus datos, lo cobrado y lo pagado, sus
    soportes y el estado. Se llega aquí también desde «Ver orden» de la lista
    de órdenes (el expediente normal está hecho para recorridos y actas).
    """
    acceso = 'ordenes.ver'
    acceso_escribir = 'ordenes.editar'
    template_name = 'gestion/especiales/detalle_especial.html'

    def get(self, request, pk):
        especial = _especial_de(request, pk)
        orden = especial.orden
        lineas = list(orden.lineas_factura.select_related('factura'))
        return render(request, self.template_name, {
            'especial': especial,
            'orden': orden,
            'documentos': list(orden.documentos.order_by('-fecha_subida')),
            'preliquidaciones': sorted({l.factura.codigo for l in lineas}),
        })

    def post(self, request, pk):
        especial = _especial_de(request, pk)
        orden = especial.orden
        accion = request.POST.get('accion')
        if accion == 'adjuntar':
            archivos, error = _adjuntos_validos(request)
            if error or not archivos:
                messages.error(request, error or "Elige al menos un archivo.")
            else:
                _guardar_adjuntos(orden, archivos)
                messages.success(request, f"{len(archivos)} soporte(s) cargado(s).")
        elif accion == 'quitar_documento':
            documento = get_object_or_404(DocumentoOrden, pk=request.POST.get('documento'), orden=orden)
            documento.archivo.delete(save=False)
            documento.delete()
            messages.success(request, "Soporte eliminado.")
        elif accion in ('realizada', 'programada', 'cancelada'):
            # Sin recorrido nada la cierra solo: el estado se pone a mano.
            estado = {'realizada': 'FINALIZADA', 'programada': 'PROGRAMADA',
                      'cancelada': 'CANCELADA'}[accion]
            if estado == 'CANCELADA' and orden.lineas_factura.exists():
                messages.error(request, "Esta orden ya está en una preliquidación: sácala de "
                                        "allí antes de cancelarla.")
            else:
                orden.estado_orden = estado
                orden.save(update_fields=['estado_orden'])
                messages.success(request, {
                    'FINALIZADA': f"Orden #{orden.numero_orden} marcada como realizada.",
                    'PROGRAMADA': f"Orden #{orden.numero_orden} vuelve a quedar programada.",
                    'CANCELADA': f"Orden #{orden.numero_orden} cancelada.",
                }[estado])
        return redirect('gestion:detalle_especial', pk=orden.pk)


class ListaProgramacionesEspecialesView(AsesorRequiredMixin, PaginadoMixin, ListView):
    """La pestaña «Especiales» de Programación: solo las que presta un contratista."""
    acceso = 'programacion.ver'
    template_name = 'gestion/especiales/lista_especiales.html'
    context_object_name = 'especiales'

    def get_queryset(self):
        qs = solo_cartera(ProgramacionEspecial.objects.all(), self.request.user, campo='orden__cliente')
        qs = qs.select_related('orden__cliente', 'contratista', 'sede_cliente')
        estado = self.request.GET.get('estado')
        if estado:
            qs = qs.filter(orden__estado_orden=estado)
        contratista = self.request.GET.get('contratista')
        if contratista and contratista.isdigit():
            qs = qs.filter(contratista_id=contratista)
        return qs.order_by('-orden_id')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['estado_choices'] = [('PROGRAMADA', 'Programada'), ('FINALIZADA', 'Realizada'),
                                     ('CANCELADA', 'Cancelada')]
        context['current_estado'] = self.request.GET.get('estado', '')
        context['contratistas'] = Contratista.objects.order_by('razon_social')
        context['current_contratista'] = self.request.GET.get('contratista', '')
        return context
