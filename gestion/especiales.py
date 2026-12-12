"""
Contratistas (dic-2026, pedido de Santiago): quienes prestan un servicio a un
cliente de SOLMED en la PROGRAMACIÓN ESPECIAL.

La programación especial es la misma programación de siempre (mismo
formulario, misma orden, misma acta y misma facturación); solo cambia que en
lugar de «Personal y vehículo» se elige el contratista, que en el acta sale
como «Funcionario». Aquí vive la lista de contratistas, con su alta y edición
(va en el menú Proveedores).
"""
from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import ListView

from .models import Contratista
from .views import AdministradorRequiredMixin, AsesorRequiredMixin, PaginadoMixin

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
        return (Contratista.objects.annotate(n_ordenes=Count('recorridos'))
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
        if contratista.programaciones.exists() or contratista.recorridos.exists():
            messages.error(request, f"«{contratista}» ya tiene órdenes de servicio: no se puede "
                                    "eliminar. Edítalo y desmárcalo como activo para que ya no salga.")
        else:
            nombre = str(contratista)
            contratista.delete()
            messages.success(request, f"Contratista «{nombre}» eliminado.")
        return redirect('gestion:lista_contratistas')
