# gestion/admin.py
from django.contrib import admin
from .models import Banco, Bascula, Cliente, ConceptoFactura, ContactoProveedor, AdjuntoFactura, DisposicionOrden, EnvioCorreo, Factura, LineaFactura, MedidaACPM, NovedadOperacional, Dispositor, DocumentoCorreoCliente, DocumentoDispositor, DocumentoInterno, DocumentoOrden, DocumentoPersonal, DocumentoProveedor, EncuestaConductor, FiltroAceite, FotoPreoperacional, ItemPreoperacional, Preoperacional, Manifiesto, PerfilPersona, Programacion, ProgramacionCuadrilla, Proveedor, Sede, SitioInicio, Tercero, TipoResiduo, Vehiculo, OrdenServicio


@admin.register(DocumentoInterno)
class DocumentoInternoAdmin(admin.ModelAdmin):
    list_display = ('tipo', 'entidad', 'fecha', 'fecha_subida')
    list_filter = ('tipo',)
    search_fields = ('entidad', 'descripcion')


class SedeInline(admin.TabularInline):
    model = Sede
    extra = 0


class TerceroInline(admin.TabularInline):
    model = Tercero
    extra = 0


class DocumentoCorreoClienteInline(admin.TabularInline):
    model = DocumentoCorreoCliente
    extra = 0


@admin.register(Cliente)
class ClienteAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'identificacion', 'telefono', 'email')
    search_fields = ('nombre', 'identificacion')
    inlines = [SedeInline, TerceroInline, DocumentoCorreoClienteInline]

class FiltroAceiteInline(admin.TabularInline):
    model = FiltroAceite
    extra = 0


@admin.register(Vehiculo)
class VehiculoAdmin(admin.ModelAdmin):
    list_display = ('placa', 'marca', 'modelo', 'capacidad', 'estado', 'tipo')
    list_filter = ('estado', 'tipo', 'marca')
    search_fields = ('placa', 'marca', 'modelo')
    inlines = [FiltroAceiteInline]

@admin.register(OrdenServicio)
class OrdenServicioAdmin(admin.ModelAdmin):
    """
    Eliminar una orden aquí borra EN CASCADA todo lo asociado: recorridos,
    manifiestos, encuestas de conductor, documentos, pagos y la programación que
    la originó. La página de confirmación de Django lista todo antes de borrar.
    """
    list_display = ('numero_orden', 'cliente', 'display_vehiculos', 'estado_orden', 'estado_pago', 'estado_conciliacion')
    list_filter = ('estado_orden', 'estado_pago', 'estado_conciliacion', 'cliente')
    search_fields = ('numero_orden', 'cliente__nombre')

    def get_queryset(self, request):
        # Precargamos los vehículos de los recorridos para no consultar por fila.
        return super().get_queryset(request).prefetch_related('recorridos__vehiculo')

    @admin.display(description='Vehículos Asignados')
    def display_vehiculos(self, obj):
        # Los vehículos ya no cuelgan de la orden, sino de cada recorrido.
        placas = sorted({
            recorrido.vehiculo.placa
            for recorrido in obj.recorridos.all() if recorrido.vehiculo_id
        })
        return ", ".join(placas) or "—"
class DocumentoOrdenAdmin(admin.ModelAdmin):
    list_display = ('orden', 'archivo', 'descripcion', 'fecha_subida')



class NovedadOperacionalInline(admin.TabularInline):
    """Novedades operacionales que reportó el conductor en su hoja."""
    model = NovedadOperacional
    extra = 0


class MedidaACPMInline(admin.TabularInline):
    """Control de ACPM de la hoja del conductor."""
    model = MedidaACPM
    extra = 0


@admin.register(Manifiesto)
class ManifiestoAdmin(admin.ModelAdmin):
    inlines = [NovedadOperacionalInline, MedidaACPMInline]
    list_display = (
        'id', 
        'recorrido', 
        'fecha_creacion', 
        'tiempo_inicio_operativo', 
        'hora_salida_solmed'
    )
    list_filter = ('recorrido__fecha_recorrido',)
    search_fields = ('recorrido__orden__cliente__nombre',)


class DocumentoDispositorInline(admin.TabularInline):
    model = DocumentoDispositor
    extra = 0


@admin.register(Dispositor)
class DispositorAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'tipo', 'descripcion', 'activo')
    list_filter = ('tipo', 'activo')
    search_fields = ('nombre', 'descripcion')
    inlines = [DocumentoDispositorInline]


@admin.register(Banco)
class BancoAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'activo')
    list_editable = ('activo',)
    search_fields = ('nombre',)


class ContactoProveedorInline(admin.TabularInline):
    model = ContactoProveedor
    extra = 0
    max_num = ContactoProveedor.MAX_CONTACTOS


class DocumentoProveedorInline(admin.TabularInline):
    model = DocumentoProveedor
    extra = 0


@admin.register(Proveedor)
class ProveedorAdmin(admin.ModelAdmin):
    list_display = ('razon_social', 'nombre_comercial', 'nit', 'banco', 'activo')
    list_filter = ('activo', 'banco')
    search_fields = ('razon_social', 'nombre_comercial', 'nit')
    inlines = [ContactoProveedorInline, DocumentoProveedorInline]


class ProgramacionCuadrillaInline(admin.TabularInline):
    model = ProgramacionCuadrilla
    extra = 0
    autocomplete_fields = ('vehiculo',)


@admin.register(Programacion)
class ProgramacionAdmin(admin.ModelAdmin):
    """
    Eliminar una programación aquí borra también su ORDEN generada y todo lo que
    cuelga de ella (recorridos, manifiestos, encuestas, documentos y pagos): se
    limpia por completo, como si nunca se hubiera creado.
    """
    list_display = ('id', 'cliente', 'fecha', 'hora_servicio', 'estado', 'orden')
    list_filter = ('estado', 'fecha')
    search_fields = ('cliente__nombre', 'cuadrillas__vehiculo__placa')
    autocomplete_fields = ('cliente',)
    inlines = [ProgramacionCuadrillaInline]

    def _borrar_con_orden(self, programacion):
        """
        Borra la programación y su orden asociada. Al borrar la orden, la
        programación cae por CASCADE (Programacion.orden), así que basta con
        borrar la orden cuando existe.
        """
        if programacion.orden_id:
            programacion.orden.delete()   # cascada: recorridos, pagos, ... y la programación
        else:
            programacion.delete()

    def delete_model(self, request, obj):
        self._borrar_con_orden(obj)

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            self._borrar_con_orden(obj)


@admin.register(DocumentoPersonal)
class DocumentoPersonalAdmin(admin.ModelAdmin):
    list_display = ('usuario', 'tipo', 'periodo', 'fecha_vencimiento', 'fecha_subida')
    list_filter = ('tipo',)
    search_fields = ('usuario__username', 'usuario__first_name', 'usuario__last_name')


@admin.register(PerfilPersona)
class PerfilPersonaAdmin(admin.ModelAdmin):
    list_display = ('usuario', 'numero_documento', 'telefono', 'cargo')
    search_fields = ('usuario__username', 'usuario__first_name', 'usuario__last_name', 'numero_documento')


@admin.register(EncuestaConductor)
class EncuestaConductorAdmin(admin.ModelAdmin):
    list_display = (
        'recorrido', 'fecha_diligenciamiento', 'presento_fatiga',
        'realizo_pausas_activas', 'molestias_fisicas', 'condicion_riesgo',
    )
    list_filter = (
        'presento_fatiga', 'realizo_pausas_activas', 'molestias_fisicas',
        'tiempos_adecuados', 'cabina_optima', 'zonas_seguras_descanso',
        'condicion_riesgo',
    )
    search_fields = ('recorrido__orden__cliente__nombre',)

@admin.register(SitioInicio)
class SitioInicioAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'activo')
    list_filter = ('activo',)
    search_fields = ('nombre',)


@admin.register(TipoResiduo)
class TipoResiduoAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'activo')
    list_filter = ('activo',)
    search_fields = ('nombre',)


@admin.register(Bascula)
class BasculaAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'direccion', 'activo')
    list_filter = ('activo',)
    search_fields = ('nombre', 'direccion')


@admin.register(EnvioCorreo)
class EnvioCorreoAdmin(admin.ModelAdmin):
    list_display = ('fecha', 'cliente', 'destinatarios', 'asunto', 'estado', 'enviado_por')
    list_filter = ('estado',)
    search_fields = ('destinatarios', 'asunto', 'cliente__nombre')
    date_hierarchy = 'fecha'


@admin.register(DisposicionOrden)
class DisposicionOrdenAdmin(admin.ModelAdmin):
    list_display = ('fecha', 'orden', 'via', 'dispositor', 'registrado_por', 'deshecha')
    list_filter = ('via', 'deshecha')
    search_fields = ('orden__numero_orden', 'nota')
    date_hierarchy = 'fecha'
    raw_id_fields = ('orden',)


class ConceptoFacturaInline(admin.TabularInline):
    model = ConceptoFactura
    extra = 0


class SoloAdministradoresAdmin(admin.ModelAdmin):
    """
    La facturación es solo de administradores, también en este panel
    (oct-2026): una cuenta «staff» que no sea administradora no la ve.
    """
    @staticmethod
    def _es_admin(request):
        u = request.user
        return u.is_active and (u.is_superuser or u.groups.filter(name='Administradores').exists())

    def has_module_permission(self, request):
        return self._es_admin(request) and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._es_admin(request) and super().has_view_permission(request, obj)

    def has_add_permission(self, request, *args):
        return self._es_admin(request) and super().has_add_permission(request, *args)

    def has_change_permission(self, request, obj=None):
        return self._es_admin(request) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._es_admin(request) and super().has_delete_permission(request, obj)


@admin.register(LineaFactura)
class LineaFacturaAdmin(SoloAdministradoresAdmin):
    """La orden dentro de una preliquidación, con sus conceptos adicionales."""
    list_display = ('factura', 'orden', 'lleva_global', 'precio')
    list_filter = ('lleva_global',)
    search_fields = ('factura__numero', 'orden__numero_orden')
    inlines = [ConceptoFacturaInline]


class LineaFacturaInline(admin.TabularInline):
    model = LineaFactura
    extra = 0
    raw_id_fields = ('orden',)


class AdjuntoFacturaInline(admin.TabularInline):
    model = AdjuntoFactura
    extra = 0


@admin.register(Factura)
class FacturaAdmin(SoloAdministradoresAdmin):
    list_display = ('codigo', 'cliente', 'numero_externo', 'estado', 'creada_en', 'creada_por')
    list_filter = ('estado',)
    search_fields = ('numero', 'numero_externo', 'cliente__nombre', 'corte_facturacion')
    inlines = [LineaFacturaInline, AdjuntoFacturaInline]



class ItemPreoperacionalInline(admin.TabularInline):
    model = ItemPreoperacional
    extra = 0
    readonly_fields = ('numero', 'seccion', 'texto')


class FotoPreoperacionalInline(admin.TabularInline):
    model = FotoPreoperacional
    extra = 0


@admin.register(Preoperacional)
class PreoperacionalAdmin(admin.ModelAdmin):
    list_display = ('recorrido', 'tipo_vehiculo', 'dictamen', 'diligenciado_por', 'fecha_diligenciamiento')
    list_filter = ('dictamen', 'tipo_vehiculo')
    search_fields = ('recorrido__orden__numero_orden', 'recorrido__vehiculo__placa')
    inlines = [ItemPreoperacionalInline, FotoPreoperacionalInline]


from .models import ServicioVisita, VisitaTecnica  # noqa: E402


class ServicioVisitaInline(admin.TabularInline):
    model = ServicioVisita
    extra = 0


@admin.register(VisitaTecnica)
class VisitaTecnicaAdmin(admin.ModelAdmin):
    list_display = ('codigo', 'empresa', 'fecha_programada', 'ejecutivo', 'estado')
    list_filter = ('estado',)
    search_fields = ('empresa', 'nit', 'contacto', 'numero')
    inlines = [ServicioVisitaInline]


from .models import Contratista, ProgramacionEspecial  # noqa: E402


@admin.register(Contratista)
class ContratistaAdmin(admin.ModelAdmin):
    list_display = ('razon_social', 'nit', 'telefono', 'activo')
    list_filter = ('activo',)
    search_fields = ('razon_social', 'nit')


@admin.register(ProgramacionEspecial)
class ProgramacionEspecialAdmin(admin.ModelAdmin):
    list_display = ('orden', 'contratista', 'fecha', 'valor_contratista')
    list_filter = ('contratista',)
    raw_id_fields = ('orden',)
