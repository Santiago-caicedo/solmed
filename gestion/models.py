# gestion/models.py
import datetime
import os
import uuid
from django.db import models, transaction
from django.conf import settings # Para relacionar con el usuario/asesor
from decimal import Decimal

from django.db.models import Max, Sum
from django.utils import timezone
from .preoperacional import DICTAMEN_CHOICES, ESTADO_ITEM_CHOICES, TIPOS_VEHICULO


class Cliente(models.Model):
    # --- Campos existentes ---
    nombre = models.CharField(max_length=200, help_text="Razón Social de la empresa cliente")
    sigla = models.CharField(max_length=100, blank=True, verbose_name="Sigla")
    identificacion = models.CharField(max_length=50, help_text="NIT o Cédula (puede repetirse entre sedes del mismo cliente, ej. D1 Ibagué y D1 Manizales)")
    direccion = models.CharField(max_length=255, blank=True)
    
    # --- Nuevos campos ---
    ciudad = models.CharField(max_length=100, blank=True)
    telefono_fijo = models.CharField(max_length=20, blank=True, verbose_name="Teléfono Fijo")
    telefono_celular = models.CharField(max_length=20, blank=True, verbose_name="Teléfono Celular")
    persona_contacto = models.CharField(max_length=200, blank=True, verbose_name="Persona de Contacto")
    cargo_contacto = models.CharField(max_length=200, blank=True, verbose_name="Cargo del Contacto")
    
    # --- Campos existentes re-contextualizados ---
    email = models.EmailField(blank=True, help_text="Correo electrónico del contacto")
    telefono = models.CharField(max_length=20, blank=True, help_text="Teléfono del contacto")

    # --- Contacto Comercial ---
    comercial_nombre = models.CharField(max_length=200, blank=True, verbose_name="Comercial - Nombre")
    comercial_telefono = models.CharField(max_length=20, blank=True, verbose_name="Comercial - Teléfono")
    comercial_cargo = models.CharField(max_length=200, blank=True, verbose_name="Comercial - Cargo")
    comercial_correo = models.EmailField(blank=True, verbose_name="Comercial - Correo")

    # --- Contacto Contabilidad y Facturación Electrónica ---
    contab_nombre = models.CharField(max_length=200, blank=True, verbose_name="Contabilidad - Nombre")
    contab_telefono = models.CharField(max_length=20, blank=True, verbose_name="Contabilidad - Teléfono")
    contab_cargo = models.CharField(max_length=200, blank=True, verbose_name="Contabilidad - Cargo")
    contab_correo = models.EmailField(blank=True, verbose_name="Contabilidad - Correo")
    contab_correo_facturacion = models.EmailField(blank=True, verbose_name="Correo de Facturación Electrónica")
    contab_domicilio_fiscal = models.CharField(max_length=255, blank=True, verbose_name="Domicilio Fiscal")

    # --- Contacto Ambiental ---
    ambiental_nombre = models.CharField(max_length=200, blank=True, verbose_name="Ambiental - Nombre")
    ambiental_telefono = models.CharField(max_length=20, blank=True, verbose_name="Ambiental - Teléfono")
    ambiental_cargo = models.CharField(max_length=200, blank=True, verbose_name="Ambiental - Cargo")
    ambiental_correo = models.EmailField(blank=True, verbose_name="Ambiental - Correo")

    # --- Contacto SST ---
    sst_nombre = models.CharField(max_length=200, blank=True, verbose_name="SST - Nombre")
    sst_telefono = models.CharField(max_length=20, blank=True, verbose_name="SST - Teléfono")
    sst_cargo = models.CharField(max_length=200, blank=True, verbose_name="SST - Cargo")
    sst_correo = models.EmailField(blank=True, verbose_name="SST - Correo")

    # --- Documentos a adjuntar (archivos fijos) ---
    doc_rut = models.FileField(upload_to='clientes_documentos/', blank=True, null=True, verbose_name="RUT actualizado")
    doc_camara_comercio = models.FileField(upload_to='clientes_documentos/', blank=True, null=True, verbose_name="Cámara de Comercio")
    doc_cedula_rep_legal = models.FileField(upload_to='clientes_documentos/', blank=True, null=True, verbose_name="Cédula del Representante Legal")

    # --- Cartera (oct-2026): la(s) asesora(s) comercial(es) de SOLMED que
    # atienden a este cliente. Solo ellas lo ven y gestionan (ver cartera.py);
    # sin ninguna, lo ven únicamente los administradores. Lo asigna gestión.
    asesoras = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name='cartera',
        verbose_name="Asesoras comerciales")

    def __str__(self):
        return self.nombre


class DocumentoAmbientalCliente(models.Model):
    """
    Documentos ambientales del cliente (carga múltiple): Documento Ambiental,
    Caracterización, Análisis Químico, Declaración de Residuo, Soporte de
    Conocimiento del Residuo, etc. Se pueden adjuntar varios por cliente.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name='documentos_ambientales')
    archivo = models.FileField(upload_to='clientes_documentos/ambientales/')
    descripcion = models.CharField(max_length=255, blank=True)
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_subida']

    def __str__(self):
        return self.archivo.name.split('/')[-1]


class DocumentoCorreoCliente(models.Model):
    """
    Documentos del cliente que se adjuntan AUTOMÁTICAMENTE al correo que se envía
    al generar cada orden de ese cliente (junto con la seguridad social del
    personal). Carga múltiple, igual que los documentos ambientales.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name='documentos_correo')
    archivo = models.FileField(upload_to='clientes_documentos/correo/')
    descripcion = models.CharField(max_length=255, blank=True)
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_subida']
        verbose_name = "Documento del cliente para el correo"
        verbose_name_plural = "Documentos del cliente para el correo"

    def __str__(self):
        return self.descripcion or self.archivo.name.split('/')[-1]


class DocumentoInterno(models.Model):
    """
    Documentación INTERNA de SOLMED (la propia empresa), a la mano para las áreas:
    RUT, cámara de comercio, cédulas de representantes, estados financieros,
    certificaciones bancarias, RIT, certificados de Contraloría y Procuraduría,
    más la documentación ADICIONAL con nombre libre (tipo OTRO).

    De cada documento hay UNO solo vigente: cargar otro del mismo tipo lo
    REEMPLAZA (no se acumulan). La certificación bancaria reemplaza por
    cuenta/banco (`entidad`) y la adicional por su nombre (`descripcion`).
    Algunos llevan fecha (RUT, cámara).
    """
    TIPO_CHOICES = [
        ('RUT', 'RUT completo'),
        ('RUT_PRIMERA_PAGINA', 'RUT primera página'),
        ('CAMARA_COMERCIO', 'Cámara de Comercio'),
        ('CEDULA_REP_LEGAL', 'Cédula del representante legal'),
        ('CEDULA_REP_SUPLENTE', 'Cédula del representante legal suplente'),
        ('ESTADOS_FINANCIEROS', 'Estados financieros'),
        ('CERTIFICACION_BANCARIA', 'Certificación bancaria'),
        ('RIT', 'RIT'),
        ('CERT_CONTRALORIA', 'Certificado de la Contraloría'),
        ('CERT_PROCURADURIA', 'Certificado de la Procuraduría'),
        ('OTRO', 'Documentación adicional'),
    ]
    # Tipos que llevan fecha del documento (para que las áreas la conozcan).
    TIPOS_CON_FECHA = ('RUT', 'RUT_PRIMERA_PAGINA', 'CAMARA_COMERCIO')
    # Tipo que admite varios (una certificación por cuenta/banco).
    TIPO_MULTIPLE = 'CERTIFICACION_BANCARIA'
    # Documentación adicional: nombre libre en `descripcion`; una por nombre.
    TIPO_ADICIONAL = 'OTRO'
    # Cuentas/bancos sugeridos para la certificación bancaria.
    ENTIDADES_BANCARIAS = [
        'Bancolombia', 'Occidente', 'Nequi Gustavo', 'Cuenta de ahorros Bancolombia',
    ]

    tipo = models.CharField(max_length=30, choices=TIPO_CHOICES)
    archivo = models.FileField(upload_to='solmed_documentos/')
    fecha = models.DateField(null=True, blank=True, verbose_name="Fecha del documento")
    entidad = models.CharField(
        max_length=150, blank=True,
        help_text="Para certificación bancaria: banco / cuenta."
    )
    descripcion = models.CharField(max_length=255, blank=True)
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['tipo', '-fecha_subida']
        verbose_name = "Documento interno de SOLMED"
        verbose_name_plural = "Documentos internos de SOLMED"

    def __str__(self):
        if self.tipo == self.TIPO_ADICIONAL and self.descripcion:
            return self.descripcion
        return f"{self.get_tipo_display()}{' - ' + self.entidad if self.entidad else ''}"

    @property
    def nombre_visible(self):
        """Cómo se nombra en las listas y en los correos."""
        return str(self)


class Sede(models.Model):
    """
    Sede (sucursal / punto) de un cliente. Un cliente puede tener varias
    (ej. D1 Centro, D1 Norte). Al programar un servicio, si el cliente tiene
    sedes se elige a cuál corresponde, y su dirección se arrastra a la orden.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name='sedes')
    nombre = models.CharField(max_length=150, help_text="Ej: Sede Centro, Bodega Norte…")
    direccion = models.CharField(max_length=255, blank=True)
    ciudad = models.CharField(max_length=100, blank=True)
    telefono = models.CharField(max_length=30, blank=True)
    persona_contacto = models.CharField(max_length=200, blank=True, verbose_name="Persona de contacto")
    activa = models.BooleanField(
        default=True,
        help_text="Desmárcala para ocultarla de los desplegables sin borrar el histórico."
    )

    class Meta:
        ordering = ['nombre']
        verbose_name = "Sede"
        verbose_name_plural = "Sedes"

    def __str__(self):
        return f"{self.nombre} ({self.cliente.nombre})"


class Tercero(models.Model):
    """
    Tercero de un cliente: algunos clientes no manejan sedes sino terceros,
    puntos donde se recoge el servicio (con su propio nombre, dirección y
    contacto). Se registran desde la ficha del cliente, igual que las sedes,
    y al programar un servicio se puede elegir el tercero para arrastrar su
    dirección y contacto a la orden.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name='terceros')
    nombre = models.CharField(max_length=200, help_text="Nombre o razón social del tercero")
    direccion = models.CharField(max_length=255, blank=True)
    ciudad = models.CharField(max_length=100, blank=True)
    telefono = models.CharField(max_length=30, blank=True)
    persona_contacto = models.CharField(max_length=200, blank=True, verbose_name="Persona de contacto")
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para ocultarlo de los desplegables sin borrar el histórico."
    )

    class Meta:
        ordering = ['nombre']
        verbose_name = "Tercero"
        verbose_name_plural = "Terceros"

    def __str__(self):
        return f"{self.nombre} ({self.cliente.nombre})"


class Vehiculo(models.Model):
    ESTADO_CHOICES = [
        ('OPERATIVO', 'Operativo'),
        ('MANTENIMIENTO', 'En mantenimiento'),
        ('STAND_BY', 'Stand by (reparación mayor)'),
    ]

    # Días de antelación con los que se empieza a avisar de un documento por vencer.
    DIAS_ALERTA_VENCIMIENTO = 20

    placa = models.CharField(max_length=10, unique=True, help_text="Placa del vehículo")
    marca = models.CharField(max_length=50)
    modelo = models.CharField(max_length=50)
    capacidad = models.CharField(max_length=100, help_text="Ej: '3 toneladas', '20 m³'")
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='OPERATIVO')
    # El TIPO decide qué lista de chequeo llena el conductor en el
    # preoperacional (oct-2026, pedido de la SISO; ver preoperacional.py).
    # Sin tipo, el conductor no puede hacer la revisión: la oficina lo pone.
    tipo = models.CharField(
        max_length=20, choices=TIPOS_VEHICULO, blank=True, default='',
        verbose_name="Tipo de vehículo")

    # --- Documentos legales ---
    # Tarjeta de propiedad: solo se adjunta el PDF (no tiene vencimiento ni alerta).
    archivo_tarjeta = models.FileField(
        upload_to='vehiculos_documentos/', blank=True, null=True,
        verbose_name="PDF Tarjeta de Propiedad"
    )
    # SOAT: fecha de vencimiento (con alerta) + PDF adjunto.
    fecha_vencimiento_soat = models.DateField(
        null=True, blank=True, verbose_name="Vencimiento SOAT"
    )
    archivo_soat = models.FileField(
        upload_to='vehiculos_documentos/', blank=True, null=True,
        verbose_name="PDF SOAT"
    )
    # Tecnomecánica: fecha de vencimiento (con alerta) + PDF adjunto.
    fecha_vencimiento_tecnomecanica = models.DateField(
        null=True, blank=True, verbose_name="Vencimiento Tecnomecánica"
    )
    archivo_tecnomecanica = models.FileField(
        upload_to='vehiculos_documentos/', blank=True, null=True,
        verbose_name="PDF Tecnomecánica"
    )

    def __str__(self):
        return f"{self.marca} {self.modelo} ({self.placa})"

    def documentos_por_vencer(self, dias=None):
        """
        Devuelve los documentos vencidos o próximos a vencer (dentro de `dias`,
        por defecto DIAS_ALERTA_VENCIMIENTO). Se recalcula en cada llamada usando
        la fecha de hoy, por lo que el conteo de días se actualiza solo cada día.
        """
        if dias is None:
            dias = self.DIAS_ALERTA_VENCIMIENTO
        hoy = timezone.localdate()
        documentos = [
            ("SOAT", self.fecha_vencimiento_soat),
            ("Tecnomecánica", self.fecha_vencimiento_tecnomecanica),
        ]
        alertas = []
        for nombre, fecha in documentos:
            if not fecha:
                continue
            dias_restantes = (fecha - hoy).days
            if dias_restantes <= dias:
                alertas.append({
                    'documento': nombre,
                    'fecha': fecha,
                    'dias_restantes': dias_restantes,
                    'dias_abs': abs(dias_restantes),
                    'vencido': dias_restantes < 0,
                })
        return alertas

    @property
    def tiene_alerta_documentos(self):
        return bool(self.documentos_por_vencer())


class FiltroAceite(models.Model):
    """
    Registro de FILTROS y ACEITES del vehículo. Cada cambio se anota con su
    fecha, la cantidad (galones/litros de aceite aplicados o unidades de filtro
    instaladas), el kilometraje y la referencia. El "último cambio" de cada tipo
    es el registro más reciente; los anteriores quedan como historial de
    mantenimiento del vehículo.
    """
    TIPO_CHOICES = [
        ('ACEITE_MOTOR', 'Aceite de motor'),
        ('ACEITE_CAJA', 'Aceite de caja'),
        ('ACEITE_CORONA', 'Aceite de corona / diferencial'),
        ('ACEITE_HIDRAULICO', 'Aceite hidráulico'),
        ('FILTRO_ACEITE', 'Filtro de aceite'),
        ('FILTRO_AIRE', 'Filtro de aire'),
        ('FILTRO_COMBUSTIBLE', 'Filtro de combustible'),
        ('FILTRO_SEPARADOR', 'Filtro separador de agua'),
        ('OTRO', 'Otro (indicar en la referencia)'),
    ]
    UNIDAD_CHOICES = [
        ('UNIDADES', 'unidad(es)'),
        ('GALONES', 'galón(es)'),
        ('LITROS', 'litro(s)'),
        ('CUARTOS', 'cuarto(s)'),
    ]
    # Tipos que son aceite (para preseleccionar la unidad en el formulario).
    TIPOS_ACEITE = ('ACEITE_MOTOR', 'ACEITE_CAJA', 'ACEITE_CORONA', 'ACEITE_HIDRAULICO')

    vehiculo = models.ForeignKey(Vehiculo, on_delete=models.CASCADE, related_name='filtros_aceites')
    tipo = models.CharField(max_length=30, choices=TIPO_CHOICES)
    fecha_cambio = models.DateField(verbose_name="Fecha del cambio")
    cantidad = models.DecimalField(
        max_digits=8, decimal_places=2,
        verbose_name="Cantidad",
        help_text="Galones/litros de aceite aplicados o número de filtros instalados."
    )
    unidad = models.CharField(max_length=10, choices=UNIDAD_CHOICES, default='UNIDADES')
    kilometraje = models.PositiveIntegerField(
        null=True, blank=True, verbose_name="Kilometraje en el cambio (opcional)"
    )
    referencia = models.CharField(
        max_length=150, blank=True, verbose_name="Referencia / marca",
        help_text="Ej: Mobil Delvac 15W-40, filtro FL-820S…"
    )
    observaciones = models.CharField(max_length=255, blank=True)
    fecha_registro = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_cambio', '-id']
        verbose_name = "Cambio de filtro / aceite"
        verbose_name_plural = "Filtros y aceites del vehículo"

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.vehiculo.placa} ({self.fecha_cambio:%d/%m/%Y})"

    @property
    def es_aceite(self):
        return self.tipo in self.TIPOS_ACEITE

    @property
    def dias_desde_cambio(self):
        return (timezone.localdate() - self.fecha_cambio).days


def _puntos_registro(puntos):
    """
    Los puntos donde se exige registro fotográfico, como los usan el
    formulario, el conductor y el expediente, cada uno con su clave
    ('punto:<id>'), en orden alfabético.
    """
    return [{'clave': f'punto:{p.pk}', 'nombre': p.nombre, 'direccion': '', 'punto': p}
            for p in sorted(puntos, key=lambda p: p.nombre.lower())]


class OrdenServicio(models.Model):
    # --- NUEVOS ESTADOS AUTOMÁTICOS PARA LA ORDEN ---
    ESTADO_ORDEN_CHOICES = [
        ('PROGRAMADA', 'Programada'),
        ('EN_EJECUCION', 'En Ejecución'),
        ('FINALIZADA', 'Finalizada'),
        ('CANCELADA', 'Cancelada'),
    ]
    
    # Los estados de pago no cambian
    ESTADO_PAGO_CHOICES = [
        ('PENDIENTE', 'Pendiente'),
        ('PAGADO', 'Pagado'),
        ('ABONADO', 'Abonado'),
    ]

    # --- Conciliación de "Transporte - Cantidad" ---
    # Ese campo de las instrucciones del servicio por lo general NO se llena al
    # crear la programación: el asesor lo concilia DESPUÉS de prestar el
    # servicio, durante el mes calendario. Si la orden se genera con el campo
    # vacío queda PENDIENTE (con alerta y estadística) hasta que el asesor la
    # concilie desde el expediente de la orden. NO_APLICA = órdenes creadas a
    # mano (sin programación, no tienen instrucciones del servicio).
    CONCILIACION_CHOICES = [
        ('NO_APLICA', 'No aplica'),
        ('PENDIENTE', 'Pendiente de conciliación'),
        ('CONCILIADA', 'Conciliada'),
    ]

    # El residuo pendiente es DE LA ORDEN (decisión del usuario, sep-2026): el
    # camión no lleva estado. Con SÍ al convertir queda DISPUESTA (con su
    # gestor); con NO queda PENDIENTE hasta que alguien registre la
    # disposición desde el plan de trabajo o el panel; NO_APLICA es para las
    # históricas y las viejas que no respondieron la pregunta.
    DISPOSICION_CHOICES = [
        ('NO_APLICA', 'No aplica'),
        ('PENDIENTE', 'Sin disponer'),
        ('DISPUESTA', 'Dispuesta'),
    ]

    SI_NO_CHOICES = [('SI', 'Sí'), ('NO', 'No')]
    BASCULA_CHOICES = [
        ('PESAN', 'Sí'),
        ('NO_PESAN', 'No'),
        ('PESO_CLIENTE', 'Báscula del cliente'),
    ]

    # --- Relaciones Principales ---
    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT, related_name='ordenes')
    asesor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='ordenes_creadas')

    # --- CAMPOS ELIMINADOS ---
    # El vehículo y la fecha ahora pertenecen a los "Recorridos" individuales.
    # vehiculo_asignado = models.ManyToManyField(...) -> ELIMINADO
    # fecha_servicio = models.DateField(...) -> ELIMINADO

    

    # El consecutivo de las órdenes arranca en este número (pedido del usuario:
    # empatar con el consecutivo que la empresa ya llevaba). Las órdenes nuevas
    # toman max(última + 1, este valor); ver save().
    NUMERO_INICIAL = 22207

    # --- Detalles Generales de la Orden ---
    numero_orden = models.AutoField(primary_key=True)
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    direccion_servicio = models.CharField(max_length=255, help_text="Dirección principal del servicio o contrato")
    descripcion = models.TextField(help_text="Descripción general del acuerdo o contrato")
    valor_servicio = models.DecimalField(max_digits=10, decimal_places=2, default=0.00, help_text="Costo total del acuerdo")

    # --- Datos operativos (antes en la programación) ---
    bascula = models.CharField(max_length=20, choices=BASCULA_CHOICES, blank=True, verbose_name="Báscula")
    bascula_adjunto = models.FileField(upload_to='ordenes_documentos/', null=True, blank=True, verbose_name="Adjunto báscula")
    registro_fotografico = models.CharField(max_length=2, choices=SI_NO_CHOICES, blank=True, verbose_name="Registro fotográfico")
    # Dónde se toman las fotos (oct-2026, pedido de Santiago): los PUNTOS del
    # cliente que el asesor marcó (o creó) al programar. Al conductor le sale
    # una tarea por cada uno y cada foto queda anclada al suyo (ver
    # FotoRegistro). Sin ninguno marcado, las fotos son generales del servicio.
    puntos_registro = models.ManyToManyField(
        'PuntoRegistro', blank=True, related_name='ordenes',
        verbose_name="Puntos con registro fotográfico")

    # --- Campos de Seguimiento ---
    estado_orden = models.CharField(max_length=20, choices=ESTADO_ORDEN_CHOICES, default='PROGRAMADA')
    estado_pago = models.CharField(max_length=20, choices=ESTADO_PAGO_CHOICES, default='PENDIENTE')
    estado_conciliacion = models.CharField(
        max_length=20, choices=CONCILIACION_CHOICES, default='NO_APLICA',
        verbose_name="Conciliación (Transporte - Cantidad)"
    )
    fecha_conciliacion = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de conciliación")
    estado_disposicion = models.CharField(
        max_length=12, choices=DISPOSICION_CHOICES, default='NO_APLICA',
        verbose_name="Disposición del residuo",
    )

    # ---------- disposición del residuo ----------

    @property
    def sin_disponer(self):
        return self.estado_disposicion == 'PENDIENTE'

    @property
    def disposicion_vigente(self):
        """El registro de disposición que hoy vale (None si está sin disponer)."""
        return (self.disposiciones.filter(deshecha=False)
                .select_related('dispositor', 'registrado_por').order_by('-fecha', '-pk').first())

    def registrar_disposicion(self, via, fecha, usuario=None, dispositor=None, nota=''):
        """
        Deja la orden DISPUESTA con su registro: cuándo, dónde, por cuál vía y
        quién lo registró. Es la única forma de disponer una orden.
        """
        registro = self.disposiciones.create(
            via=via, fecha=fecha, dispositor=dispositor, nota=(nota or '')[:255],
            registrado_por=usuario,
        )
        self.estado_disposicion = 'DISPUESTA'
        self.save(update_fields=['estado_disposicion'])
        return registro

    def deshacer_disposicion(self, usuario=None, nota=''):
        """
        La orden vuelve a quedar SIN DISPONER. El historial no se borra: los
        registros vigentes quedan marcados como deshechos, con quién y por qué.
        """
        ahora = timezone.now()
        for registro in self.disposiciones.filter(deshecha=False):
            registro.deshecha = True
            registro.deshecha_por = usuario
            registro.deshecha_en = ahora
            registro.deshecha_nota = (nota or '')[:255]
            registro.save(update_fields=['deshecha', 'deshecha_por', 'deshecha_en', 'deshecha_nota'])
        self.estado_disposicion = 'PENDIENTE'
        self.save(update_fields=['estado_disposicion'])

    def save(self, *args, **kwargs):
        # Numeración explícita: la siguiente orden es max(última + 1,
        # NUMERO_INICIAL). Así el consecutivo arranca en 22207 sin depender de
        # la secuencia de la base de datos (funciona igual en Postgres y en
        # sqlite, y también si se crean órdenes desde el admin).
        if self.numero_orden is None:
            from django.db.models import Max
            ultimo = OrdenServicio.objects.aggregate(m=Max('numero_orden'))['m'] or 0
            self.numero_orden = max(ultimo + 1, self.NUMERO_INICIAL)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Orden #{self.numero_orden} - {self.cliente.nombre}"

    @property
    def pendiente_conciliacion(self):
        return self.estado_conciliacion == 'PENDIENTE'

    def conciliar_transporte(self, cantidad):
        """
        Registra la conciliación de "Transporte - Cantidad" (la hace el asesor
        durante el mes, después de prestado el servicio): guarda la cantidad en
        la programación de origen y marca la orden como CONCILIADA.

        DECISIÓN PROVISIONAL (pendiente de confirmar en la empresa): si el acta
        ya fue diligenciada o firmada, el valor TAMBIÉN se actualiza en ella
        (el PDF firmado ya generado no se regenera). Si el acta aún no se ha
        cerrado, el valor llega solo al copiarse las instrucciones al cerrarla.
        """
        cantidad = (cantidad or '').strip()
        programacion = getattr(self, 'programacion_origen', None)
        if programacion is not None:
            programacion.transporte_cantidad = cantidad
            programacion.save(update_fields=['transporte_cantidad'])
        for recorrido in self.recorridos.all():
            try:
                manifiesto = recorrido.manifiesto
            except Manifiesto.DoesNotExist:
                continue
            manifiesto.transporte_cantidad = cantidad
            manifiesto.save(update_fields=['transporte_cantidad'])
        self.estado_conciliacion = 'CONCILIADA'
        self.fecha_conciliacion = timezone.now()
        self.save(update_fields=['estado_conciliacion', 'fecha_conciliacion'])

    @property
    def sede_nombre(self):
        """
        Dónde se prestó: el tercero o la sede elegidos al programar ('' si no
        se eligió ninguno). Lo usan la preliquidación y los formatos propios
        de cliente (ver gestion/formatos.py).
        """
        programacion = getattr(self, 'programacion_origen', None)
        if programacion is None:
            return ''
        if programacion.tercero_id:
            return programacion.tercero.nombre
        if programacion.sede_cliente_id:
            return programacion.sede_cliente.nombre
        return ''

    @property
    def requiere_bascula(self):
        """
        Se planeó pesar (en báscula propia o del cliente), así que hay que
        adjuntar el soporte. Con 'No' o sin definir, el adjunto no aplica.
        """
        return self.bascula in ('PESAN', 'PESO_CLIENTE')

    @property
    def requiere_registro_fotografico(self):
        return self.registro_fotografico == 'SI'

    def puntos_marcados(self):
        """Los sitios donde se exige foto (ver _puntos_registro); [] si no aplica o no se marcó ninguno."""
        if not self.requiere_registro_fotografico:
            return []
        # .all() y orden en Python: así sirve el prefetch de la lista de órdenes.
        return _puntos_registro(self.puntos_registro.all())

    def fotos_por_punto(self):
        """
        Las fotos del registro agrupadas por sitio: un grupo por cada sede o
        tercero exigido (con `hecho` si ya tiene alguna). Sin sitios marcados,
        un solo grupo general (clave ''). Las fotos que no cuadran con ningún
        punto vigente (p. ej. se desmarcó el punto después) se muestran aparte,
        marcadas `suelto`: no se pierden, pero tampoco cuentan como exigidas.
        """
        fotos = list(self.fotos_registro.all())
        puntos = self.puntos_marcados()
        if not puntos:
            return [{'clave': '', 'nombre': '', 'direccion': '', 'punto': None,
                     'fotos': fotos, 'hecho': bool(fotos), 'suelto': False}]
        grupos = []
        for punto in puntos:
            suyas = [f for f in fotos if f.clave == punto['clave']]
            grupos.append({**punto, 'fotos': suyas, 'hecho': bool(suyas), 'suelto': False})
        claves = {p['clave'] for p in puntos}
        sueltas = [f for f in fotos if f.clave not in claves]
        if sueltas:
            grupos.append({'clave': '', 'nombre': 'Sin punto', 'direccion': '', 'punto': None,
                           'fotos': sueltas, 'hecho': True, 'suelto': True})
        return grupos

    def fotos_completas(self):
        """¿Cada punto exigido tiene al menos una foto? (True si la orden no pide fotos)."""
        if not self.requiere_registro_fotografico:
            return True
        return all(g['hecho'] for g in self.fotos_por_punto() if not g['suelto'])

    


class DocumentoOrden(models.Model):
    orden = models.ForeignKey(OrdenServicio, on_delete=models.CASCADE, related_name='documentos')
    archivo = models.FileField(upload_to='ordenes_documentos/')
    descripcion = models.CharField(max_length=255, blank=True)
    fecha_subida = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        # Devuelve solo el nombre del archivo, no la ruta completa
        return self.archivo.name.split('/')[-1]


class PuntoRegistro(models.Model):
    """
    Un punto donde se toma registro fotográfico en los servicios de un cliente
    (oct-2026, pedido de Santiago): «Trampa de grasa cocina», «Cuarto de
    residuos»… Se crea desde la programación y queda guardado en el cliente:
    vuelve a aparecer para marcarlo en sus siguientes programaciones. Quitarlo
    lo oculta (`activo`), sin tocar las órdenes que ya lo usaron.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE, related_name='puntos_registro')
    nombre = models.CharField(max_length=150)
    activo = models.BooleanField(default=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = "Punto de registro fotográfico"
        verbose_name_plural = "Puntos de registro fotográfico"

    def __str__(self):
        return f"{self.nombre} ({self.cliente})"


class FotoRegistro(models.Model):
    """
    Una foto del registro fotográfico del servicio (oct-2026). Queda anclada al
    PUNTO donde se tomó, cuando la orden exige fotos por punto; sin punto es una
    foto general del servicio (las de antes de este cambio, o las de órdenes
    sin puntos marcados). Antes la primera foto iba en
    `OrdenServicio.registro_fotografico_adjunto` y el resto en DocumentoOrden.
    """
    orden = models.ForeignKey(OrdenServicio, on_delete=models.CASCADE, related_name='fotos_registro')
    punto = models.ForeignKey(PuntoRegistro, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='fotos')
    archivo = models.FileField(upload_to='ordenes_documentos/')
    subido_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name='+')
    # Lo que decía la foto antes de este cambio (quién la cargó): no se pierde.
    nota = models.CharField(max_length=255, blank=True)
    subido_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['subido_en', 'pk']
        verbose_name = "Foto del registro fotográfico"
        verbose_name_plural = "Fotos del registro fotográfico"

    def __str__(self):
        return f"Foto de la orden #{self.orden_id}" + (f" ({self.punto.nombre})" if self.punto_id else '')

    @property
    def clave(self):
        return f'punto:{self.punto_id}' if self.punto_id else ''





def _recalcular_estado_orden(orden):
    """
    Ajusta el estado de la orden según sus recorridos: FINALIZADA si todos están
    completados, EN_EJECUCION si hay alguno, PROGRAMADA si no queda ninguno.
    Se usa al guardar y al eliminar un recorrido. No toca órdenes CANCELADAS.
    """
    if orden is None or orden.estado_orden == 'CANCELADA':
        return
    recorridos = orden.recorridos.all()
    total = recorridos.count()
    completados = recorridos.filter(estado='COMPLETADO').count()
    if total == 0:
        orden.estado_orden = 'PROGRAMADA'
    elif completados == total:
        orden.estado_orden = 'FINALIZADA'
    else:
        orden.estado_orden = 'EN_EJECUCION'
    orden.save(update_fields=['estado_orden'])


class Recorrido(models.Model):
    ESTADO_CHOICES = [
        ('PROGRAMADO', 'Programado'),
        ('EN_CURSO', 'En Curso'),
        ('COMPLETADO', 'Completado'),
    ]
    # Cada recorrido pertenece a una orden de servicio
    orden = models.ForeignKey(OrdenServicio, on_delete=models.CASCADE, related_name='recorridos')
    # Sin vehículo solo cuando el servicio lo presta un CONTRATISTA
    # (programación especial, dic-2026): entonces va `contratista` y no hay
    # conductor ni ayudantes.
    vehiculo = models.ForeignKey(Vehiculo, on_delete=models.PROTECT, related_name='recorridos',
                                 null=True, blank=True)
    contratista = models.ForeignKey(
        'Contratista', on_delete=models.PROTECT, null=True, blank=True,
        related_name='recorridos')

    conductor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='recorridos',
        null=True, blank=True
    )

    # Ayudante del conductor (rol 'Ayudantes'). Opcional.
    ayudante = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='recorridos_como_ayudante',
        null=True, blank=True
    )
    # Segundo ayudante (opcional).
    ayudante2 = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='recorridos_como_ayudante2',
        null=True, blank=True
    )
    # Las horas de cada ayudante (oct-2026, base de la nómina): las llena la
    # oficina en la hoja del servicio, debajo de los tiempos del acta, y son
    # sus horas trabajadas en Personal. NO van en el acta ni en su PDF.
    hora_inicio_ayudante = models.TimeField(null=True, blank=True)
    hora_fin_ayudante = models.TimeField(null=True, blank=True)
    hora_inicio_ayudante2 = models.TimeField(null=True, blank=True)
    hora_fin_ayudante2 = models.TimeField(null=True, blank=True)
    # Descuento de horas (oct-2026): tiempo que la oficina le resta a cada
    # persona del servicio (p. ej. 1 h de almuerzo) y por qué. Se descuenta
    # en la liquidación de horas del centro de control; el acta no lo ve.
    descuento_conductor_min = models.PositiveSmallIntegerField(null=True, blank=True)
    descuento_conductor_motivo = models.CharField(max_length=120, blank=True, default='')
    descuento_ayudante_min = models.PositiveSmallIntegerField(null=True, blank=True)
    descuento_ayudante_motivo = models.CharField(max_length=120, blank=True, default='')
    descuento_ayudante2_min = models.PositiveSmallIntegerField(null=True, blank=True)
    descuento_ayudante2_motivo = models.CharField(max_length=120, blank=True, default='')

    fecha_recorrido = models.DateField()
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='PROGRAMADO')
    descripcion = models.CharField(max_length=255, blank=True, help_text="Descripción específica de este recorrido si es necesaria")

    def __str__(self):
        return f"Recorrido del {self.fecha_recorrido} para Orden #{self.orden.numero_orden}"

    @property
    def placa(self):
        """La placa del vehículo; '' en el de un contratista (no lleva vehículo)."""
        return self.vehiculo.placa if self.vehiculo_id else ''

    @property
    def responsable_empresa(self):
        """
        Nombre del RESPONSABLE SOLMED del acta: es el conductor asignado. El
        conductor no lo escribe; se copia al manifiesto al cerrarlo. En el
        servicio de un contratista es el contratista (sale como funcionario).
        """
        if self.conductor is None:
            return self.contratista.razon_social if self.contratista_id else ''
        return self.conductor.get_full_name() or self.conductor.username

    @property
    def auxiliares(self):
        """
        Nombres de los AUXILIARES del acta: son los ayudantes que asignó el
        asesor en la programación. El conductor no los escribe ni los edita;
        se copian al manifiesto al cerrarlo. Devuelve (auxiliar1, auxiliar2).
        """
        def nombre(persona):
            if persona is None:
                return ''
            return persona.get_full_name() or persona.username
        return nombre(self.ayudante), nombre(self.ayudante2)

    def horas_de_ayudante(self, persona):
        """(inicio, fin) que la oficina le anotó a ese ayudante; (None, None) si no."""
        if persona is None:
            return None, None
        if self.ayudante_id == persona.pk:
            return self.hora_inicio_ayudante, self.hora_fin_ayudante
        if self.ayudante2_id == persona.pk:
            return self.hora_inicio_ayudante2, self.hora_fin_ayudante2
        return None, None

    def descuento_de(self, persona):
        """(minutos, motivo) que la oficina le descontó a esa persona; (0, '') si no."""
        if persona is None:
            return 0, ''
        for clave, id_persona in (('conductor', self.conductor_id),
                                  ('ayudante', self.ayudante_id),
                                  ('ayudante2', self.ayudante2_id)):
            if id_persona == persona.pk:
                return (getattr(self, f'descuento_{clave}_min') or 0,
                        getattr(self, f'descuento_{clave}_motivo'))
        return 0, ''

    @property
    def va_sin_ayudante(self):
        """
        El servicio se programó a propósito SIN ayudante (el asesor lo marcó
        en la cuadrilla). Distinto de que falte asignarlo: por eso se muestra.
        """
        if self.ayudante_id or self.ayudante2_id:
            return False
        programacion = getattr(self.orden, 'programacion_origen', None)
        if programacion is None:
            return False
        cuadrilla = programacion.cuadrillas.filter(vehiculo=self.vehiculo_id).first()
        return bool(cuadrilla and cuadrilla.conductor_solo)

    @property
    def personas_asignadas(self):
        """Lista [(persona, es_conductor)] del personal del recorrido, para plantillas."""
        personas = []
        if self.conductor:
            personas.append((self.conductor, True))
        if self.ayudante:
            personas.append((self.ayudante, False))
        if self.ayudante2:
            personas.append((self.ayudante2, False))
        return personas

    def save(self, *args, **kwargs):
        # Guardamos el recorrido primero
        super().save(*args, **kwargs)
        # Recalculamos el estado de la orden padre según sus recorridos.
        _recalcular_estado_orden(self.orden)



class Manifiesto(models.Model):
    # ============================================================
    #  NOTA DE NOMENCLATURA (importante):
    #  En el CÓDIGO/BACK se llama "Manifiesto" (modelo, vistas, URLs,
    #  related_name recorrido.manifiesto, plantillas manifiesto_*).
    #  En la INTERFAZ/FRONT se muestra como "ACTA DE SERVICIO".
    #  Es la ejecución de la orden: el conductor registra lo realizado
    #  (succión/sondeo/lavado/tiempos/km) y el cliente firma su conformidad.
    #  NO renombrar el modelo/URLs; solo cambia el texto visible.
    # ============================================================
    # --- Estado del ciclo de firma ---
    # PENDIENTE_FIRMA: el conductor ya cargó los datos operativos (paso1-4) y se generó el QR;
    #                  falta que el funcionario del cliente complete la encuesta y firme.
    # FIRMADO:         el cliente ya firmó. El token público deja de ser utilizable.
    ESTADO_FIRMA_CHOICES = [
        ('PENDIENTE_FIRMA', 'Pendiente firma cliente'),
        ('FIRMADO', 'Firmado'),
    ]

    # Relación uno a uno con el recorrido. Cada viaje tiene un único manifiesto.
    recorrido = models.OneToOneField(Recorrido, on_delete=models.CASCADE, related_name='manifiesto')

    # Token aleatorio para el enlace público (QR) que abre el cliente sin iniciar sesión.
    token_publico = models.UUIDField(default=uuid.uuid4, editable=False, null=True, unique=True)
    estado_firma = models.CharField(max_length=20, choices=ESTADO_FIRMA_CHOICES, default='PENDIENTE_FIRMA')

    # --- Cabecera ---
    auxiliar1 = models.CharField(max_length=100, blank=True, verbose_name="Auxiliar 1")
    auxiliar2 = models.CharField(max_length=100, blank=True, verbose_name="Auxiliar 2")

    # --- Sección: Succión y Transporte ---
    succ_canecas = models.BooleanField(default=False, verbose_name="Canecas")
    succ_canecas_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Canecas")
    succ_pozos_inspeccion = models.BooleanField(default=False, verbose_name="Pozos de inspección")
    succ_pozos_inspeccion_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Pozos")
    succ_pozos_septicos = models.BooleanField(default=False, verbose_name="Pozos Sépticos")
    succ_pozos_septicos_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Sépticos")
    succ_tanques = models.BooleanField(default=False, verbose_name="Tanques")
    succ_tanques_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Tanques")
    succ_trampas_grasa = models.BooleanField(default=False, verbose_name="Trampas de Grasa")
    succ_trampas_grasa_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Trampas")
    succ_otros = models.CharField(max_length=100, blank=True, verbose_name="Otros (Succión)")
    succ_otros_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Otros")

    # --- Sección: Sondeo ---
    sond_red_aguas_lluvias = models.BooleanField(default=False, verbose_name="Red de agua lluvias")
    sond_red_aguas_lluvias_cant = models.CharField(max_length=50, blank=True, verbose_name="H/ML (Lluvias)") 
    sond_red_aguas_negras = models.BooleanField(default=False, verbose_name="Red de aguas negras")
    sond_red_aguas_negras_cant = models.CharField(max_length=50, blank=True, verbose_name="H/ML (Negras)") 
    sond_red_acueducto = models.BooleanField(default=False, verbose_name="Red Acueducto")
    sond_red_acueducto_cant = models.CharField(max_length=50, blank=True, verbose_name="H/ML (Acueducto)") 
    sond_correctivo = models.BooleanField(default=False, verbose_name="Sondeo Correctivo")
    sond_correctivo_cant = models.CharField(max_length=50, blank=True, verbose_name="Valor (Correctivo)") 
    sond_preventivo = models.BooleanField(default=False, verbose_name="Sondeo Preventivo")
    sond_preventivo_cant = models.CharField(max_length=50, blank=True, verbose_name="Valor (Preventivo)") 
    sond_diametro = models.CharField(max_length=50, blank=True, verbose_name="Diámetro")

    # --- Sección: Lavado ---
    lavado_concepto = models.CharField(max_length=100, blank=True, verbose_name="Concepto de Lavado")
    lavado_cantidad = models.CharField(max_length=50, blank=True, verbose_name="Cantidad (Lavado)")
    lavado_correctivo = models.CharField(max_length=100, blank=True, verbose_name="Lavado Correctivo")
    lavado_preventivo = models.CharField(max_length=100, blank=True, verbose_name="Lavado Preventivo")

    # --- Sección: Transporte ---
    transporte_tipo = models.CharField(max_length=100, blank=True, verbose_name="Tipo de Transporte")
    transporte_cantidad = models.CharField(max_length=50, blank=True, verbose_name="Cantidad (Transporte)")
    
    # --- Tiempos y Medidores ---
    tiempo_inicio_operativo = models.TimeField(null=True, blank=True, verbose_name="H. Inicio Operativo")
    tiempo_final_operativo = models.TimeField(null=True, blank=True, verbose_name="H. Final Operativo")
    tiempo_llegada_disposicion = models.TimeField(null=True, blank=True, verbose_name="H. Llegada sitio Disposición") 
    tiempo_salida_disposicion = models.TimeField(null=True, blank=True, verbose_name="H. Salida sitio Disposición") 
    # Bloque "Tiempos de recorrido": eran los kilómetros del tablero y ahora
    # son las horas de cada punto de la ruta.
    hora_salida_solmed = models.TimeField(null=True, blank=True, verbose_name="H. Salida SolMed")
    hora_llegada_empresa = models.TimeField(null=True, blank=True, verbose_name="H. Llegada Empresa")
    hora_llegada_disposicion = models.TimeField(null=True, blank=True, verbose_name="H. Llegada Sitio Disposición")
    hora_llegada_solmed = models.TimeField(null=True, blank=True, verbose_name="H. Llegada SolMed")
    
    # --- Evaluación de Satisfacción ---
    SATISFACCION_CHOICES = [(1, 'Deficiente'), (2, 'Regular'), (3, 'Bueno'), (4, 'Excelente')]
    eval_atencion = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_amabilidad = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_solucion_inquietudes = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_asesoria = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_puntualidad = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_calidad_servicio = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_oportunidad = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_cumplimiento_condiciones = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_solucion_problemas = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_volveria_contratar = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)
    eval_nos_recomendaria = models.IntegerField(choices=SATISFACCION_CHOICES, null=True, blank=True)

    # --- Cierre y Firma ---
    observaciones = models.TextField(blank=True)
    # Cuándo se guardaron los datos del servicio desde la hoja (oct-2026). Es la
    # señal de que el conductor ya hizo su parte: los tiempos dejaron de ser
    # suyos (ahora los llena el asesor) y lo demás que llena es opcional.
    datos_conductor_en = models.DateTimeField(null=True, blank=True, editable=False)
    
    # Datos del responsable de la EMPRESA (el que firma en la app)
    nombre_responsable_cliente = models.CharField(max_length=200, blank=True, verbose_name="Nombre Responsable Cliente")
    firma_cliente = models.ImageField(upload_to='firmas_manifiestos/', blank=True, null=True)

    # Datos del responsable de SOLMED (se llena en el Paso 4)
    nombre_responsable_empresa = models.CharField(max_length=200, blank=True, verbose_name="Nombre Responsable Solmed")
    
    # --- PDF Generado ---
    fecha_creacion = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Manifiesto del Recorrido #{self.recorrido.id}"

    # Campos de la encuesta de satisfacción que llena el cliente al firmar.
    CAMPOS_ENCUESTA = (
        'eval_atencion', 'eval_amabilidad', 'eval_solucion_inquietudes', 'eval_asesoria',
        'eval_puntualidad', 'eval_calidad_servicio', 'eval_oportunidad',
        'eval_cumplimiento_condiciones', 'eval_solucion_problemas',
        'eval_volveria_contratar', 'eval_nos_recomendaria',
    )

    def anular_firma(self, usuario, motivo):
        """
        Deshace la firma y la encuesta del cliente (oct-2026): a veces se le
        envía al cliente el enlace de OTRA orden y firma la que no es. Guarda
        un registro (AnulacionFirmaActa) con quién había firmado, su firma y
        sus respuestas; limpia el acta, la deja PENDIENTE DE FIRMA y le da un
        token NUEVO, así el enlace que se envió por error ya no sirve. Los
        datos del servicio (tiempos, novedades) no se tocan.
        """
        from django.core.files.base import ContentFile
        registro = AnulacionFirmaActa(
            manifiesto=self, anulada_por=usuario, motivo=motivo.strip(),
            firmante=self.nombre_responsable_cliente,
            encuesta={c: getattr(self, c) for c in self.CAMPOS_ENCUESTA})
        if self.firma_cliente:
            try:
                with self.firma_cliente.open('rb') as fh:
                    registro.firma.save(f'firma_anulada_{self.recorrido_id}.png',
                                        ContentFile(fh.read()), save=False)
            except (OSError, ValueError):
                pass    # sin el archivo, el registro queda igual con el nombre y la encuesta
        registro.save()
        if self.firma_cliente:
            self.firma_cliente.delete(save=False)
        for campo in self.CAMPOS_ENCUESTA:
            setattr(self, campo, None)
        self.nombre_responsable_cliente = ''
        self.firma_cliente = None
        self.estado_firma = 'PENDIENTE_FIRMA'
        self.token_publico = uuid.uuid4()
        self.save()
        # El de un contratista se había cerrado con la firma: vuelve a quedar abierto.
        recorrido = self.recorrido
        if recorrido.contratista_id and recorrido.estado == 'COMPLETADO':
            recorrido.estado = 'PROGRAMADO'
            recorrido.save()
        return registro


class AnulacionFirmaActa(models.Model):
    """
    Registro de una firma y encuesta del cliente que se ANULÓ (oct-2026):
    quién la anuló, cuándo, por qué, y lo que había quedado (quién firmó, su
    firma y sus respuestas), por si toca revisarlo después.
    """
    manifiesto = models.ForeignKey(Manifiesto, on_delete=models.CASCADE, related_name='anulaciones')
    anulada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                    related_name='firmas_anuladas')
    anulada_en = models.DateTimeField(auto_now_add=True)
    motivo = models.TextField()
    firmante = models.CharField(max_length=200, blank=True, verbose_name="Quién había firmado")
    firma = models.ImageField(upload_to='firmas_anuladas/', blank=True, null=True)
    encuesta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-anulada_en']
        verbose_name = "Firma de acta anulada"
        verbose_name_plural = "Firmas de actas anuladas"

    def __str__(self):
        return f"Firma anulada · acta del recorrido #{self.manifiesto.recorrido_id}"
    


class Pago(models.Model):
    METODO_CHOICES = [
        ('TRANSFERENCIA', 'Transferencia'),
        ('EFECTIVO', 'Efectivo'),
        ('CONSIGNACION', 'Consignación'),
        ('OTRO', 'Otro'),
    ]

    # Cada pago está ligado a una Orden de Servicio. En CASCADE: eliminar la orden
    # desde el admin también borra sus pagos (limpieza total de una orden mal creada).
    orden = models.ForeignKey(OrdenServicio, on_delete=models.CASCADE, related_name='pagos')
    
    fecha_pago = models.DateTimeField(default=timezone.now, verbose_name="Fecha y Hora del Pago")
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    metodo_pago = models.CharField(max_length=50, choices=METODO_CHOICES, default='TRANSFERENCIA')
    notas = models.TextField(blank=True, help_text="Notas adicionales, número de referencia, etc.")
    
    class Meta:
        ordering = ['-fecha_pago']

    def __str__(self):
        return f"Pago de {self.monto} para Orden #{self.orden.pk}"

    # --- LÓGICA DE AUTOMATIZACIÓN ---
    def _actualizar_estado_orden(self):
        """
        Esta función se llama cada vez que se guarda o borra un pago.
        Calcula el total pagado y actualiza el estado de la orden padre.
        """
        orden = self.orden
        # Sumamos todos los pagos registrados para esta orden
        total_pagado = orden.pagos.aggregate(total=Sum('monto'))['total'] or 0.00
        
        if total_pagado >= orden.valor_servicio:
            orden.estado_pago = 'PAGADO'
        elif total_pagado > 0:
            orden.estado_pago = 'ABONADO'
        else:
            orden.estado_pago = 'PENDIENTE'
        
        orden.save()

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs) # Guarda el pago
        self._actualizar_estado_orden() # Actualiza la orden

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs) # Borra el pago
        self._actualizar_estado_orden() # Actualiza la orden


class Dispositor(models.Model):
    """
    Gestor / planta o celda de seguridad autorizada para la disposición final de
    residuos. Es parametrizable desde el admin para alimentar el desplegable de
    'Dispositor final' de la encuesta del conductor (trazabilidad de la cuna a la tumba).
    """
    # PROVEEDOR: gestor externo (disposición final REAL — el camión queda vacío).
    # INTERNO:   el contenido NO se dispone: queda en un camión (dejar cargado /
    #            trasiego a placa) o en los tanques de SOLMED. Es carga PENDIENTE.
    TIPO_CHOICES = [
        ('PROVEEDOR', 'Proveedor externo (disposición final)'),
        ('INTERNO', 'Destino interno (sin disposición)'),
    ]

    nombre = models.CharField(max_length=200, verbose_name="Nombre del gestor / dispositor")
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES, default='PROVEEDOR')
    descripcion = models.CharField(
        max_length=255, blank=True,
        help_text="Tipo de planta o celda, licencia ambiental, ciudad, etc."
    )
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para ocultarlo de los formularios sin borrar el histórico."
    )

    class Meta:
        verbose_name = "Dispositor final autorizado"
        verbose_name_plural = "Dispositores finales autorizados"
        ordering = ['nombre']

    # Nombres exactos de los destinos internos (sembrados por migración) que
    # tienen comportamiento especial al convertir la programación en orden.
    DEJAR_CARRO_CARGADO = 'DEJAR CARRO CARGADO'
    TRASIEGO_PLACA = 'TRASIEGO A ------ PLACA'
    TANQUES = ('TRASIEGO TANQUE AUXILIAR', 'TRASIEGO TANQUE SUBTERRANEO')
    # El servicio no deja contenido que disponer (p. ej. sondeo o lavado): con
    # «¿Se realizará disposición final? NO» y este destino, la orden NO queda
    # sin disponer ni aparece en Disposiciones; queda «No aplica» (decisión de
    # Santiago, oct-2026). Los demás destinos con NO sí dejan la orden pendiente.
    SIN_DISPOSICION = 'NO HAY DISPOSICIÓN'

    def __str__(self):
        return self.nombre


class DocumentoDispositor(models.Model):
    """
    Documento del expediente de un proveedor de disposición final (Dispositor):
    RUT, cámara de comercio, cédula del representante legal, certificación
    bancaria y documentos ambientales. Los ambientales admiten varios; en los
    demás, el más reciente cargado es el que rige (los anteriores quedan de
    soporte histórico).
    """
    TIPO_CHOICES = [
        ('RUT', 'RUT'),
        ('CAMARA_COMERCIO', 'Cámara de Comercio'),
        ('CEDULA_REP_LEGAL', 'Cédula del representante legal'),
        ('CERTIFICACION_BANCARIA', 'Certificación bancaria'),
        ('DOC_AMBIENTAL', 'Documento ambiental'),
    ]
    # Tipos que admiten varios documentos a la vez (los demás muestran el más reciente).
    TIPOS_MULTIPLES = ('DOC_AMBIENTAL',)

    dispositor = models.ForeignKey(Dispositor, on_delete=models.CASCADE, related_name='documentos')
    tipo = models.CharField(max_length=30, choices=TIPO_CHOICES)
    archivo = models.FileField(upload_to='dispositores_documentos/')
    descripcion = models.CharField(max_length=255, blank=True)
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['tipo', '-fecha_subida']
        verbose_name = "Documento del proveedor (dispositor)"
        verbose_name_plural = "Documentos de los proveedores (dispositores)"

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.dispositor.nombre}"


class Banco(models.Model):
    """
    Catálogo de bancos (y billeteras como Nequi o Daviplata) para los datos de
    pago de los proveedores. Se siembra por migración y se amplía desde el admin.
    """
    nombre = models.CharField(max_length=100, unique=True)
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para ocultarlo del desplegable sin borrar el histórico."
    )

    class Meta:
        ordering = ['nombre']
        verbose_name = "Banco"
        verbose_name_plural = "Bancos"

    def __str__(self):
        return self.nombre


class Proveedor(models.Model):
    """
    Proveedor general de bienes y servicios (compras, mantenimiento, insumos...).
    Es DISTINTO del proveedor de disposición final (Dispositor): este no participa
    en la operación de residuos; lleva sus datos de facturación, contactos, datos
    bancarios para pagos y un expediente de documentos con nombre libre.
    """
    TIPO_CUENTA_CHOICES = [
        ('AHORROS', 'Ahorros'),
        ('CORRIENTE', 'Corriente'),
        ('NEQUI', 'Nequi'),
        ('DAVIPLATA', 'Daviplata'),
        ('OTRA', 'Otra'),
    ]

    nit = models.CharField(max_length=30, verbose_name="NIT")
    razon_social = models.CharField(max_length=200, verbose_name="Razón social")
    nombre_comercial = models.CharField(max_length=200, blank=True, verbose_name="Nombre comercial")
    direccion = models.CharField(max_length=255, blank=True, verbose_name="Dirección")

    # Datos de pago
    banco = models.ForeignKey(
        Banco, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='proveedores'
    )
    tipo_cuenta = models.CharField(
        max_length=10, choices=TIPO_CUENTA_CHOICES, blank=True,
        verbose_name="Tipo de cuenta"
    )
    numero_cuenta = models.CharField(max_length=50, blank=True, verbose_name="No. de cuenta")

    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para archivarlo sin borrar su expediente."
    )

    class Meta:
        ordering = ['razon_social']
        verbose_name = "Proveedor general"
        verbose_name_plural = "Proveedores generales"

    def __str__(self):
        return self.nombre_comercial or self.razon_social


class ContactoProveedor(models.Model):
    """
    Contacto de un proveedor general (hasta MAX_CONTACTOS por proveedor, con
    nombre propio): a quién llamar o escribir, de qué área, correo y celular.
    """
    MAX_CONTACTOS = 3

    proveedor = models.ForeignKey(Proveedor, on_delete=models.CASCADE, related_name='contactos')
    # Todos opcionales a nivel de modelo: el formulario exige el nombre cuando
    # la fila trae algún dato, y una fila vaciada equivale a quitar el contacto.
    nombre = models.CharField(max_length=120, blank=True)
    area = models.CharField(max_length=120, blank=True, verbose_name="Área")
    correo = models.EmailField(blank=True)
    celular = models.CharField(max_length=30, blank=True)

    class Meta:
        ordering = ['id']
        verbose_name = "Contacto del proveedor"
        verbose_name_plural = "Contactos del proveedor"

    def __str__(self):
        return f"{self.nombre} ({self.proveedor})"


class DocumentoProveedor(models.Model):
    """
    Documento del expediente de un proveedor general. Sin tipos fijos: cada
    documento se carga con un nombre libre (RUT, cámara, certificación, etc.).
    """
    proveedor = models.ForeignKey(Proveedor, on_delete=models.CASCADE, related_name='documentos')
    nombre = models.CharField(max_length=150, verbose_name="Nombre del documento")
    archivo = models.FileField(upload_to='proveedores_documentos/')
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_subida']
        verbose_name = "Documento del proveedor general"
        verbose_name_plural = "Documentos de los proveedores generales"

    def __str__(self):
        return f"{self.nombre} - {self.proveedor}"


class EncuestaConductor(models.Model):
    """
    Encuesta de cierre que llena EL CONDUCTOR una vez firmada el acta por el
    cliente. Son siete preguntas de Sí/No sobre seguridad vial y su propia
    salud: evidencia de cumplimiento del PESV (Plan Estratégico de Seguridad
    Vial) de SOLMED SAS. Diligenciarla marca el recorrido como COMPLETADO
    (es obligatoria).

    La última pregunta (condición de riesgo o casi-accidente) abre el tipo de
    evento y su descripción para poder investigarlo.
    """
    SI_NO_CHOICES = [('SI', 'Sí'), ('NO', 'No')]

    TIPO_INCIDENTE_CHOICES = [
        ('FALLA_MECANICA', 'Falla mecánica (Varada)'),
        ('INCIDENTE_MENOR', 'Incidente menor (Roce o golpe simple)'),
        ('SINIESTRO_TERCEROS', 'Siniestro vial con terceros'),
    ]

    # Preguntas en las que responder "SÍ" es la señal de alerta (las demás se
    # alertan al responder "NO"). Se usa para los indicadores del tablero.
    PREGUNTAS_ALERTA_SI = ('presento_fatiga', 'molestias_fisicas', 'condicion_riesgo')

    recorrido = models.OneToOneField(
        Recorrido, on_delete=models.CASCADE, related_name='encuesta_conductor'
    )

    # --- 1. Fatiga ---
    presento_fatiga = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿Presentó síntomas de fatiga, cansancio o microsueños durante el desarrollo de la ruta?"
    )

    # --- 2. Pausas activas ---
    realizo_pausas_activas = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿Realizó las pausas activas recomendadas durante el trayecto "
                     "(al menos 05-10 minutos por cada 2 horas de conducción)?"
    )

    # --- 3. Molestias físicas ---
    molestias_fisicas = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿Ha experimentado molestias físicas (lumbalgia, dolor de cuello o piernas) "
                     "durante o al finalizar el recorrido?"
    )

    # --- 4. Tiempos de la ruta ---
    tiempos_adecuados = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿Considera que los tiempos asignados para la ruta son adecuados y realistas "
                     "sin necesidad de exceder los límites de velocidad?"
    )

    # --- 5. Condiciones de la cabina ---
    cabina_optima = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿El asiento, cinturón de seguridad y controles de la cabina se encuentran "
                     "en condiciones óptimas de confort y funcionamiento?"
    )

    # --- 6. Zonas de descanso ---
    zonas_seguras_descanso = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿Dispuso de zonas seguras y autorizadas para realizar sus paradas de descanso "
                     "o alimentación durante la ruta?"
    )

    # --- 7. Condición de riesgo / casi-accidente (con detalle si es SÍ) ---
    condicion_riesgo = models.CharField(
        max_length=2, choices=SI_NO_CHOICES,
        verbose_name="¿Estuvo involucrado o presenció alguna condición de riesgo o casi-accidente "
                     "durante el turno?"
    )
    tipo_incidente = models.CharField(
        max_length=20, choices=TIPO_INCIDENTE_CHOICES, blank=True,
        verbose_name="Tipo de evento"
    )
    descripcion_incidente = models.TextField(
        blank=True, verbose_name="Descripción de lo ocurrido"
    )

    # --- PDF generado (evidencia documental independiente) ---
    fecha_diligenciamiento = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Encuesta de cierre del conductor"
        verbose_name_plural = "Encuestas de cierre del conductor"

    # Las siete preguntas, en el orden del formato.
    CAMPOS_PREGUNTAS = (
        'presento_fatiga', 'realizo_pausas_activas', 'molestias_fisicas',
        'tiempos_adecuados', 'cabina_optima', 'zonas_seguras_descanso',
        'condicion_riesgo',
    )

    def __str__(self):
        return f"Encuesta de cierre - Recorrido #{self.recorrido_id}"

    def respuestas(self):
        """
        Las siete preguntas con su respuesta, para el PDF y las vistas:
        [{'numero', 'pregunta', 'respuesta', 'alerta'}]. `alerta` marca la
        respuesta que exige atención (según PREGUNTAS_ALERTA_SI).
        """
        items = []
        for i, campo in enumerate(self.CAMPOS_PREGUNTAS, start=1):
            valor = getattr(self, campo)
            esperado_si = campo in self.PREGUNTAS_ALERTA_SI
            items.append({
                'numero': i,
                'pregunta': self._meta.get_field(campo).verbose_name,
                'respuesta': dict(self.SI_NO_CHOICES).get(valor, '—'),
                'alerta': (valor == 'SI') if esperado_si else (valor == 'NO'),
            })
        return items

    @property
    def tiene_alertas(self):
        """True si alguna respuesta exige atención (para avisos y estadística)."""
        return any(item['alerta'] for item in self.respuestas())

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Diligenciar la encuesta de cierre marca el recorrido como COMPLETADO,
        # lo que a su vez actualiza el estado de la orden padre (lógica de Recorrido.save).
        recorrido = self.recorrido
        if recorrido.estado != 'COMPLETADO':
            recorrido.estado = 'COMPLETADO'
            recorrido.save()


class Preoperacional(models.Model):
    """
    Inspección PREOPERACIONAL del vehículo (oct-2026, pedido de la SISO):
    la llena el conductor antes de salir a cada servicio, con la lista de
    chequeo del TIPO de su vehículo (ver preoperacional.py). El vehículo y el
    conductor salen del recorrido; el conductor no los escribe.

    Es evidencia del PESV junto con la encuesta de cierre: las dos viven en
    la carpeta «Plan Estratégico de Seguridad Vial» para que la SISO lleve la
    trazabilidad mes a mes. Un dictamen «No apto» o un ítem malo no frena el
    servicio: queda registrado con alerta y se le avisa a gestión por correo.
    """
    # Es de UN servicio (recorrido) o de UN viaje de disposición agendado
    # (oct-2026): uno de los dos, nunca ambos.
    recorrido = models.OneToOneField(
        Recorrido, on_delete=models.CASCADE, related_name='preoperacional',
        null=True, blank=True)
    viaje = models.OneToOneField(
        'planes.ViajeDisposicion', on_delete=models.CASCADE, related_name='preoperacional',
        null=True, blank=True)
    # Copia del tipo del vehículo al momento de la revisión: si la oficina
    # lo cambia después, el registro sigue diciendo qué lista se llenó.
    tipo_vehiculo = models.CharField(max_length=20, choices=TIPOS_VEHICULO)
    dictamen = models.CharField(
        max_length=10, choices=DICTAMEN_CHOICES, verbose_name="Dictamen final")
    observaciones = models.TextField(
        blank=True, verbose_name="Observaciones / detalles de hallazgos")
    diligenciado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='preoperacionales_diligenciados')
    fecha_diligenciamiento = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Preoperacional"
        verbose_name_plural = "Preoperacionales"

    def __str__(self):
        if self.viaje_id:
            return f"Preoperacional - Disposición #{self.viaje_id}"
        return f"Preoperacional - Recorrido #{self.recorrido_id}"

    # ---- Lo mismo, venga de un servicio o de un viaje de disposición ----
    @property
    def fecha_servicio(self):
        return self.viaje.fecha if self.viaje_id else self.recorrido.fecha_recorrido

    @property
    def vehiculo(self):
        return self.viaje.vehiculo if self.viaje_id else self.recorrido.vehiculo

    @property
    def conductor(self):
        """El conductor del servicio; en un viaje, quien lo diligenció."""
        return self.diligenciado_por if self.viaje_id else self.recorrido.conductor

    @property
    def orden(self):
        """La orden del servicio (None en un viaje de disposición)."""
        return None if self.viaje_id else self.recorrido.orden

    @property
    def referencia(self):
        """«Orden #22208» o «Disposición final» (pantallas, PDF y Excel)."""
        return "Disposición final" if self.viaje_id else f"Orden #{self.recorrido.orden.numero_orden}"

    @property
    def cliente_texto(self):
        if self.viaje_id:
            return f"Órdenes {self.viaje.numeros_ordenes()}"
        return self.recorrido.orden.cliente.nombre

    @property
    def apto(self):
        return self.dictamen == 'APTO'

    @property
    def items_malos(self):
        """Los ítems marcados como malos / deficientes."""
        return [i for i in self.items.all() if i.estado == 'M']

    @property
    def tiene_hallazgos(self):
        """True si no está apto o algún ítem salió malo (para avisos y la carpeta)."""
        return not self.apto or bool(self.items_malos)

    def secciones(self):
        """Los ítems agrupados por sección, en orden, para la pantalla y el PDF."""
        grupos = []
        for item in self.items.all():
            if not grupos or grupos[-1]['nombre'] != item.seccion:
                grupos.append({'nombre': item.seccion, 'items': []})
            grupos[-1]['items'].append(item)
        return grupos


class ItemPreoperacional(models.Model):
    """
    Un ítem de la lista de chequeo con su respuesta. Guarda el texto que
    vio el conductor: si la SISO cambia la lista, el histórico no cambia.
    """
    preoperacional = models.ForeignKey(
        Preoperacional, on_delete=models.CASCADE, related_name='items')
    numero = models.PositiveSmallIntegerField()
    seccion = models.CharField(max_length=120)
    texto = models.CharField(max_length=255)
    estado = models.CharField(max_length=2, choices=ESTADO_ITEM_CHOICES)

    class Meta:
        ordering = ['numero']
        verbose_name = "Ítem del preoperacional"
        verbose_name_plural = "Ítems del preoperacional"

    def __str__(self):
        return f"{self.numero}. {self.texto} [{self.estado}]"


class FotoPreoperacional(models.Model):
    """Foto de evidencia de un hallazgo del preoperacional (puede haber varias)."""
    preoperacional = models.ForeignKey(
        Preoperacional, on_delete=models.CASCADE, related_name='fotos')
    archivo = models.ImageField(upload_to='preoperacionales/')
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['fecha_subida']
        verbose_name = "Foto del preoperacional"
        verbose_name_plural = "Fotos del preoperacional"

    def __str__(self):
        return f"Foto {self.pk} - Preoperacional #{self.preoperacional_id}"


class TipoResiduo(models.Model):
    """
    Catálogo de residuos para la "Caracterización del Residuo" de la
    programación (antes se llamaba Transporte). Alimenta el desplegable y se
    pueden crear nombres nuevos desde el mismo formulario, que quedan
    disponibles para las siguientes programaciones.

    Ojo: `Programacion.transporte_tipo` sigue guardando el NOMBRE como texto
    (no una FK), porque ese valor se copia tal cual al acta (Manifiesto), que
    también lo guarda como texto. Este modelo es el catálogo de sugerencias.
    """
    nombre = models.CharField(max_length=100, unique=True)
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para ocultarlo del desplegable sin borrar el histórico."
    )

    class Meta:
        ordering = ['nombre']
        verbose_name = "Residuo (caracterización)"
        verbose_name_plural = "Residuos (caracterización)"

    def __str__(self):
        return self.nombre


class Bascula(models.Model):
    """
    Báscula (empresa/lugar de pesaje) para la programación: cuando "¿Pesan en
    báscula?" es Sí, se elige en cuál. Catálogo administrable desde el popup
    del propio formulario (agregar/eliminar); si una báscula ya fue usada por
    programaciones, en vez de borrarse se desactiva (PROTECT).
    """
    nombre = models.CharField(max_length=150, unique=True, verbose_name="Empresa / lugar")
    direccion = models.CharField(max_length=255, blank=True)
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para ocultarla del desplegable sin borrar el histórico."
    )

    class Meta:
        ordering = ['nombre']
        verbose_name = "Báscula"
        verbose_name_plural = "Básculas"

    def __str__(self):
        return self.nombre


class SitioInicio(models.Model):
    """
    Sitio donde el personal inicia el turno / ingresa antes del servicio
    (bodega, sede del cliente, taller…). Catálogo del desplegable "Sitio de
    inicio" de la programación; se pueden crear nuevos desde el mismo
    formulario y quedan disponibles para las siguientes programaciones.
    """
    nombre = models.CharField(max_length=150, unique=True)
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para ocultarlo del desplegable sin borrar el histórico."
    )

    class Meta:
        ordering = ['nombre']
        verbose_name = "Sitio de inicio"
        verbose_name_plural = "Sitios de inicio"

    def __str__(self):
        return self.nombre


# Cursos que se le pueden EXIGIR al ayudante desde la programación. No son
# obligatorios en su expediente: cada programación decide si este servicio los
# requiere (ver Programacion.exige_curso_alturas / exige_curso_confinados).
CURSOS_EXIGIBLES = [
    ('CURSO_ALTURAS', 'curso de alturas'),
    ('CURSO_CONFINADOS', 'curso de espacios confinados'),
]


def cursos_faltantes_ayudante(ayudante, exige_alturas=False, exige_confinados=False):
    """
    Devuelve los motivos por los que un ayudante NO cumple con los cursos que
    exige la programación. Un curso vencido cuenta igual que uno que falta.
    Si el documento no tiene vigencia registrada se considera vigente.
    Lista vacía = el ayudante cumple.
    """
    exigidos = []
    if exige_alturas:
        exigidos.append('CURSO_ALTURAS')
    if exige_confinados:
        exigidos.append('CURSO_CONFINADOS')
    if not exigidos or ayudante is None:
        return []

    etiquetas = dict(CURSOS_EXIGIBLES)
    documentos = ayudante.documentos_personales.filter(tipo__in=exigidos)
    por_tipo = {}
    for documento in documentos:
        por_tipo.setdefault(documento.tipo, []).append(documento)

    motivos = []
    for tipo in exigidos:
        copias = por_tipo.get(tipo, [])
        if not copias:
            motivos.append(f"no tiene cargado el {etiquetas[tipo]}")
            continue
        # Basta con que una copia esté vigente (sin fecha = sin control de vigencia).
        vigentes = [d for d in copias if not d.vencido]
        if not vigentes:
            ultimo = max(copias, key=lambda d: d.fecha_vencimiento)
            motivos.append(
                f"tiene el {etiquetas[tipo]} vencido "
                f"({ultimo.fecha_vencimiento.strftime('%d/%m/%Y')})"
            )
    return motivos


class Programacion(models.Model):
    """
    Programación anticipada: paso PREVIO a la Orden de Servicio.

    La persona que planea diligencia esto el día anterior (antes de mediodía) para
    organizar al personal. Reproduce el formato operativo de SOLMED: cabecera del
    servicio, checklist operativo (báscula, registro fotográfico, paleada, SG,
    cursos) y las cuadrillas (conductor + placa + ayudante) en el modelo hijo
    `ProgramacionCuadrilla`. Al confirmarla se genera la OrdenServicio y un
    Recorrido por cada cuadrilla con vehículo, y ambas quedan enlazadas.
    """
    ESTADO_CHOICES = [
        ('BORRADOR', 'Borrador'),
        ('CONFIRMADA', 'Confirmada'),
        ('CONVERTIDA', 'Convertida en orden'),
        ('CANCELADA', 'Cancelada'),
    ]
    SI_NO_CHOICES = [('SI', 'Sí'), ('NO', 'No')]
    PALEADA_CHOICES = [
        ('SAVICOL', 'Palea Savicol'),
        ('EMPOLLACOL', 'Palea Empollacol'),
        ('SOLO_PALEADA', 'Solo requiere paleada'),
        ('NO_REQUIERE', 'No requiere paleada'),
    ]

    # --- Cabecera del servicio ---
    fecha = models.DateField(verbose_name="Fecha del servicio")
    # Antes se llamaba "Hora ingreso a bodega", pero el turno no siempre inicia
    # en la bodega: la hora va aparte y el lugar se elige en `sitio_inicio`.
    # El nombre del campo se conserva por compatibilidad.
    hora_ingreso_bodega = models.TimeField(null=True, blank=True, verbose_name="Hora de ingreso")
    sitio_inicio = models.ForeignKey(
        SitioInicio, on_delete=models.PROTECT, null=True, blank=True,
        related_name='programaciones', verbose_name="Sitio de inicio"
    )
    hora_servicio = models.TimeField(null=True, blank=True, verbose_name="Hora del servicio")

    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT, related_name='programaciones')
    # Sede del cliente a la que corresponde el servicio (si el cliente tiene
    # sedes). Su dirección se arrastra a la orden. `sede` (texto) queda como
    # campo legado por compatibilidad; ya no se usa en el formulario.
    sede_cliente = models.ForeignKey(
        Sede, on_delete=models.PROTECT, null=True, blank=True,
        related_name='programaciones', verbose_name="Sede del cliente"
    )
    sede = models.CharField(max_length=150, blank=True)
    # Tercero del cliente donde se recoge el servicio (para los clientes que
    # manejan terceros en lugar de sedes). Su dirección y contacto se arrastran
    # a la orden. Excluyente con la sede: el servicio ocurre en un solo lugar.
    tercero = models.ForeignKey(
        Tercero, on_delete=models.PROTECT, null=True, blank=True,
        related_name='programaciones', verbose_name="Tercero del cliente"
    )
    # PROGRAMACIÓN ESPECIAL (dic-2026): el servicio lo presta un contratista.
    # Es una programación como cualquier otra, sin cuadrillas: al generar la
    # orden su recorrido va a nombre del contratista y sin vehículo.
    contratista = models.ForeignKey(
        'Contratista', on_delete=models.PROTECT, null=True, blank=True,
        related_name='programaciones', verbose_name="Contratista que presta el servicio"
    )
    direccion = models.CharField(
        max_length=255, blank=True,
        help_text="Se arrastra a la orden al convertir. Si se deja vacío se usa la dirección del cliente."
    )
    # HISTÓRICO: la documentación al cliente ya no se envía desde la
    # programación sino desde el Centro de correos (modelo EnvioCorreo). Estos
    # dos campos se conservan solo por las programaciones viejas.
    correo_seguridad_social = models.EmailField(
        blank=True, verbose_name="Correo del cliente (histórico)",
        help_text="Ya no se usa: los correos al cliente salen del Centro de correos."
    )
    adjuntos_correo = models.JSONField(
        default=list, blank=True,
        verbose_name="Documentos del correo (tokens, histórico)",
    )
    observaciones_servicio = models.TextField(
        blank=True, verbose_name="Observaciones detalladas del servicio a prestar"
    )

    # --- Checklist operativo (desplegables del formato) ---
    paleada = models.CharField(
        max_length=20, choices=PALEADA_CHOICES, blank=True,
        verbose_name="¿Se requiere paleada?"
    )

    # Se planean aquí y se arrastran a la orden al convertir (los adjuntos se
    # cargan luego en la orden, cuando ya se prestó el servicio).
    bascula = models.CharField(
        max_length=20, choices=OrdenServicio.BASCULA_CHOICES, blank=True,
        verbose_name="¿Pesan en báscula?"
    )
    # En cuál báscula se pesa (solo cuando la respuesta es Sí/'PESAN').
    bascula_sitio = models.ForeignKey(
        Bascula, on_delete=models.PROTECT, null=True, blank=True,
        related_name='programaciones', verbose_name="Báscula"
    )
    registro_fotografico = models.CharField(
        max_length=2, choices=SI_NO_CHOICES, blank=True,
        verbose_name="¿Requiere registro fotográfico?"
    )
    # Con «Sí», en cuáles puntos del cliente (oct-2026). Se copian a la orden
    # al generarla: ahí quedan anclados (ver OrdenServicio y PuntoRegistro).
    puntos_registro = models.ManyToManyField(
        'PuntoRegistro', blank=True, related_name='programaciones',
        verbose_name="Puntos con registro fotográfico")

    responsable_sg = models.CharField(
        max_length=2, choices=SI_NO_CHOICES, blank=True,
        verbose_name="¿Se requiere SGC?"
    )

    # --- Disposición final ---
    # Si se realizará disposición final, se indica con cuál proveedor/gestor
    # (modelo Dispositor, parametrizable desde el admin).
    requiere_disposicion_final = models.CharField(
        max_length=2, choices=SI_NO_CHOICES, blank=True,
        verbose_name="¿Se realizará disposición final?"
    )
    dispositor_final = models.ForeignKey(
        Dispositor, on_delete=models.PROTECT, null=True, blank=True,
        related_name='programaciones', verbose_name="Proveedor de disposición final"
    )
    # Cuando NO hay disposición y el destino es "TRASIEGO A ------ PLACA":
    # el camión al que se pasa el contenido (queda cargado).
    trasiego_vehiculo = models.ForeignKey(
        Vehiculo, on_delete=models.PROTECT, null=True, blank=True,
        related_name='trasiegos_recibidos', verbose_name="Placa a la que se trasiega"
    )

    # --- Cursos exigidos al ayudante para ESTE servicio ---
    # No son obligatorios en el expediente del ayudante: solo se validan cuando
    # la programación los marca en 'SI'. Si el ayudante asignado no los tiene
    # (o los tiene vencidos), no se deja guardar ni convertir en orden.
    exige_curso_alturas = models.CharField(
        max_length=2, choices=SI_NO_CHOICES, blank=True,
        verbose_name="El ayudante debe tener curso de alturas"
    )
    exige_curso_confinados = models.CharField(
        max_length=2, choices=SI_NO_CHOICES, blank=True,
        verbose_name="El ayudante debe tener curso de espacios confinados"
    )

    nombre_contacto_recibe = models.CharField(
        max_length=200, blank=True, verbose_name="Nombre / contacto de quien recibe el servicio"
    )

    # --- Instrucciones del servicio (primera parte del Acta de servicio) ---
    # Lo que ANTES llenaba el conductor en el acta (Succión y Transporte / Sondeo /
    # Lavado / Transporte) ahora lo define el asesor aquí. Al generar la orden y
    # cuando el conductor cierra el acta, estos valores se copian tal cual al
    # Manifiesto (ver `instrucciones_acta` y GenerarManifiestoView): el conductor
    # ya no los diligencia, solo los recibe fijos. Mismos nombres que en Manifiesto
    # para poder copiarlos campo a campo.
    # Succión y Transporte
    succ_canecas = models.BooleanField(default=False, verbose_name="Canecas")
    succ_canecas_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Canecas")
    succ_pozos_inspeccion = models.BooleanField(default=False, verbose_name="Pozos de inspección")
    succ_pozos_inspeccion_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Pozos")
    succ_pozos_septicos = models.BooleanField(default=False, verbose_name="Pozos Sépticos")
    succ_pozos_septicos_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Sépticos")
    succ_tanques = models.BooleanField(default=False, verbose_name="Tanques")
    succ_tanques_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Tanques")
    succ_trampas_grasa = models.BooleanField(default=False, verbose_name="Trampas de Grasa")
    succ_trampas_grasa_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Trampas")
    succ_otros = models.CharField(max_length=100, blank=True, verbose_name="Otros (Succión)")
    succ_otros_cant = models.CharField(max_length=20, blank=True, verbose_name="Ton/M³ Otros")
    # Sondeo
    sond_red_aguas_lluvias = models.BooleanField(default=False, verbose_name="Red de agua lluvias")
    sond_red_aguas_lluvias_cant = models.CharField(max_length=50, blank=True, verbose_name="H/ML (Lluvias)")
    sond_red_aguas_negras = models.BooleanField(default=False, verbose_name="Red de aguas negras")
    sond_red_aguas_negras_cant = models.CharField(max_length=50, blank=True, verbose_name="H/ML (Negras)")
    sond_red_acueducto = models.BooleanField(default=False, verbose_name="Red Acueducto")
    sond_red_acueducto_cant = models.CharField(max_length=50, blank=True, verbose_name="H/ML (Acueducto)")
    sond_correctivo = models.BooleanField(default=False, verbose_name="Sondeo Correctivo")
    sond_correctivo_cant = models.CharField(max_length=50, blank=True, verbose_name="Valor (Correctivo)")
    sond_preventivo = models.BooleanField(default=False, verbose_name="Sondeo Preventivo")
    sond_preventivo_cant = models.CharField(max_length=50, blank=True, verbose_name="Valor (Preventivo)")
    sond_diametro = models.CharField(max_length=50, blank=True, verbose_name="Diámetro")
    # Lavado
    lavado_concepto = models.CharField(max_length=100, blank=True, verbose_name="Concepto de Lavado")
    lavado_cantidad = models.CharField(max_length=50, blank=True, verbose_name="Cantidad (Lavado)")
    lavado_correctivo = models.CharField(max_length=100, blank=True, verbose_name="Lavado Correctivo")
    lavado_preventivo = models.CharField(max_length=100, blank=True, verbose_name="Lavado Preventivo")
    # Transporte
    transporte_tipo = models.CharField(max_length=100, blank=True, verbose_name="Tipo de Transporte")
    transporte_cantidad = models.CharField(max_length=50, blank=True, verbose_name="Cantidad (Transporte)")

    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='BORRADOR')

    # Orden generada al convertir la programación (queda enlazada). En CASCADE:
    # eliminar la orden desde el admin también borra la programación que la originó,
    # para poder limpiar por completo una que quedó mal.
    orden = models.OneToOneField(
        OrdenServicio, on_delete=models.CASCADE, null=True, blank=True,
        related_name='programacion_origen'
    )

    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='programaciones_creadas', null=True, blank=True
    )
    fecha_creacion = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_creacion']
        verbose_name = "Programación"
        verbose_name_plural = "Programaciones"

    # Campos de la "primera parte del acta" que el asesor define aquí y que se
    # copian al Manifiesto. Mismo orden agrupado que el formato físico.
    CAMPOS_INSTRUCCIONES_ACTA = (
        'succ_canecas', 'succ_canecas_cant',
        'succ_pozos_inspeccion', 'succ_pozos_inspeccion_cant',
        'succ_pozos_septicos', 'succ_pozos_septicos_cant',
        'succ_tanques', 'succ_tanques_cant',
        'succ_trampas_grasa', 'succ_trampas_grasa_cant',
        'succ_otros', 'succ_otros_cant',
        'sond_red_aguas_lluvias', 'sond_red_aguas_lluvias_cant',
        'sond_red_aguas_negras', 'sond_red_aguas_negras_cant',
        'sond_red_acueducto', 'sond_red_acueducto_cant',
        'sond_correctivo', 'sond_correctivo_cant',
        'sond_preventivo', 'sond_preventivo_cant',
        'sond_diametro',
        'lavado_concepto', 'lavado_cantidad', 'lavado_correctivo', 'lavado_preventivo',
        'transporte_tipo', 'transporte_cantidad',
    )

    @property
    def numero(self):
        """
        La programación se identifica con el número de SU orden (pedido del
        usuario: un solo consecutivo para ambas). Un borrador aún no tiene
        número: lo toma al generar la orden.
        """
        return self.orden_id

    def __str__(self):
        numero = f"#{self.orden_id}" if self.orden_id else f"(borrador {self.pk})"
        return f"Programación {numero} - {self.cliente.nombre} ({self.fecha})"

    def instrucciones_acta(self):
        """Valores de la primera parte del acta, listos para copiar al Manifiesto."""
        return {campo: getattr(self, campo) for campo in self.CAMPOS_INSTRUCCIONES_ACTA}

    def resumen_checklist(self):
        """
        El bloque superior de la hoja del conductor, tal como el formato:
        PALEADA / BÁSCULA / SE REALIZA DISPOSICIÓN a la izquierda y
        SE REQUIERE SISO / REGISTRO FOTOGRÁFICO / AYUDANTE CON CURSOS a la
        derecha. Devuelve (izquierda, derecha), cada una [(etiqueta, valor)].
        """
        def si_no(valor, texto_si='SÍ'):
            return texto_si if valor == 'SI' else 'NO'

        bascula = 'NO'
        if self.bascula == 'PESAN':
            # La foto del tiquete ya no la sube el conductor (oct-2026): la
            # sube la oficina desde Básculas.
            bascula = 'SÍ'
            if self.bascula_sitio_id:
                bascula += f' ({self.bascula_sitio.nombre})'
        elif self.bascula == 'PESO_CLIENTE':
            bascula = 'BÁSCULA DEL CLIENTE'

        if self.requiere_disposicion_final == 'SI':
            disposicion = (self.dispositor_final.nombre if self.dispositor_final_id
                           else 'SÍ')
        elif self.requiere_disposicion_final == 'NO':
            disposicion = (self.dispositor_final.nombre if self.dispositor_final_id
                           else 'NO')
        else:
            disposicion = '—'

        cursos = [etiqueta for campo, etiqueta in (
            ('exige_curso_alturas', 'Alturas'),
            ('exige_curso_confinados', 'Espacios confinados'),
        ) if getattr(self, campo) == 'SI']

        izquierda = [
            ('PALEADA', self.get_paleada_display() if self.paleada else 'NO'),
            ('BÁSCULA', bascula),
            ('SE REALIZA DISPOSICIÓN', disposicion),
        ]
        fotos = 'NO'
        if self.registro_fotografico == 'SI':
            fotos = 'SÍ — SUBIR FOTOS'
            sitios = [p['nombre'] for p in self.puntos_marcados()]
            if sitios:
                fotos += ' EN: ' + ', '.join(sitios)
        derecha = [
            ('SE REQUIERE SISO', si_no(self.responsable_sg)),
            ('REGISTRO FOTOGRÁFICO', fotos),
            ('AYUDANTE CON CURSOS', ', '.join(cursos) if cursos else 'NO'),
        ]
        return izquierda, derecha

    def puntos_marcados(self):
        """Los puntos marcados para el registro fotográfico (ver _puntos_registro)."""
        if self.registro_fotografico != 'SI' or not self.pk:
            return []
        return _puntos_registro(self.puntos_registro.all())

    def resumen_instrucciones(self):
        """
        Lista legible de lo que el asesor instruyó (para mostrárselo fijo al
        conductor). Solo incluye lo marcado o con texto; devuelve [] si no hay nada.
        """
        # (etiqueta, ¿está activo?, cantidad asociada)
        items = [
            ("Canecas", self.succ_canecas, self.succ_canecas_cant),
            ("Pozos de inspección", self.succ_pozos_inspeccion, self.succ_pozos_inspeccion_cant),
            ("Pozos sépticos", self.succ_pozos_septicos, self.succ_pozos_septicos_cant),
            ("Tanques", self.succ_tanques, self.succ_tanques_cant),
            ("Trampas de grasa", self.succ_trampas_grasa, self.succ_trampas_grasa_cant),
            (f"Otros: {self.succ_otros}" if self.succ_otros else "Otros", bool(self.succ_otros), self.succ_otros_cant),
            ("Sondeo red aguas lluvias", self.sond_red_aguas_lluvias, self.sond_red_aguas_lluvias_cant),
            ("Sondeo red aguas negras", self.sond_red_aguas_negras, self.sond_red_aguas_negras_cant),
            ("Sondeo red acueducto", self.sond_red_acueducto, self.sond_red_acueducto_cant),
            ("Sondeo correctivo", self.sond_correctivo, self.sond_correctivo_cant),
            ("Sondeo preventivo", self.sond_preventivo, self.sond_preventivo_cant),
            (f"Diámetro: {self.sond_diametro}" if self.sond_diametro else "Diámetro", bool(self.sond_diametro), ""),
            (f"Lavado: {self.lavado_concepto}" if self.lavado_concepto else "Lavado", bool(self.lavado_concepto), self.lavado_cantidad),
            (f"Lavado correctivo: {self.lavado_correctivo}", bool(self.lavado_correctivo), ""),
            (f"Lavado preventivo: {self.lavado_preventivo}", bool(self.lavado_preventivo), ""),
            (f"Residuo: {self.transporte_tipo}" if self.transporte_tipo else "Caracterización del residuo", bool(self.transporte_tipo), self.transporte_cantidad),
        ]
        resumen = []
        for etiqueta, activo, cantidad in items:
            if not activo:
                continue
            resumen.append(f"{etiqueta} ({cantidad})" if cantidad else etiqueta)
        return resumen

    @property
    def exige_alturas(self):
        return self.exige_curso_alturas == 'SI'

    @property
    def exige_confinados(self):
        return self.exige_curso_confinados == 'SI'

    def incumplimientos_cursos(self, solo_con_vehiculo=False):
        """
        Ayudantes asignados que no cumplen con los cursos exigidos por esta
        programación. Devuelve [(cuadrilla, [motivos]), ...]; vacío = todo en orden.
        Con `solo_con_vehiculo` se revisan únicamente las filas que generan recorrido.
        """
        if not (self.exige_alturas or self.exige_confinados):
            return []
        cuadrillas = self.cuadrillas.select_related('ayudante')
        if solo_con_vehiculo:
            cuadrillas = cuadrillas.filter(vehiculo__isnull=False)
        problemas = []
        for cuadrilla in cuadrillas:
            motivos = cursos_faltantes_ayudante(
                cuadrilla.ayudante, self.exige_alturas, self.exige_confinados
            )
            if motivos:
                problemas.append((cuadrilla, motivos))
        return problemas

    @property
    def puede_convertirse(self):
        """
        Se puede generar la orden si no tiene una, no está cancelada y hay al
        menos una cuadrilla con vehículo (o, en la especial, un contratista).
        """
        return (
            self.orden_id is None
            and self.estado in ('BORRADOR', 'CONFIRMADA')
            and (self.es_especial or self.cuadrillas.filter(vehiculo__isnull=False).exists())
        )

    @property
    def es_especial(self):
        """Programación especial: el servicio lo presta un contratista."""
        return self.contratista_id is not None

    def direccion_del_servicio(self):
        """
        A dónde va el equipo: la dirección del tercero elegido, si no la de la
        sede, si no la de la programación, si no la del cliente. La usan tanto
        la creación de la orden como su corrección posterior.
        """
        return (
            (self.tercero.direccion if self.tercero_id else '')
            or (self.sede_cliente.direccion if self.sede_cliente_id else '')
            or self.direccion or self.cliente.direccion or 'Por definir'
        )

    def convertir_en_orden(self, usuario):
        """
        Genera la OrdenServicio y un Recorrido por CADA cuadrilla con vehículo
        (misma fecha del servicio), enlaza ambas y marca la programación como
        CONVERTIDA. Idempotente: si ya tiene orden, la devuelve sin duplicar.
        """
        if self.orden_id:
            return self.orden

        cuadrillas = list(self.cuadrillas.filter(vehiculo__isnull=False))
        if not cuadrillas and not self.es_especial:
            raise ValueError("La programación no tiene ninguna cuadrilla con vehículo asignado.")

        # Los cursos exigidos se vuelven a comprobar aquí: la vigencia pudo
        # vencerse entre la creación de la programación y la generación de la orden.
        # (La especial no lleva personal de SOLMED: no hay cursos que revisar.)
        problemas = [] if self.es_especial else self.incumplimientos_cursos(solo_con_vehiculo=True)
        if problemas:
            detalle = "; ".join(
                f"{c.ayudante.get_full_name() or c.ayudante.username} {' y '.join(motivos)}"
                for c, motivos in problemas
            )
            raise ValueError(
                f"No se puede generar la orden: esta programación exige cursos y {detalle}."
            )

        direccion_servicio = self.direccion_del_servicio()

        # Si el servicio se recoge donde un tercero del cliente, sus datos
        # quedan registrados en la descripción de la orden.
        descripcion = self.observaciones_servicio or f'Orden generada desde la programación #{self.pk}'
        if self.tercero_id:
            t = self.tercero
            datos = ", ".join(filter(None, [
                t.direccion, t.ciudad,
                f"Tel: {t.telefono}" if t.telefono else '',
                f"Contacto: {t.persona_contacto}" if t.persona_contacto else '',
            ]))
            descripcion += f"\n\nServicio donde el tercero: {t.nombre}"
            if datos:
                descripcion += f" ({datos})"

        # Conciliación de "Transporte - Cantidad": si el asesor no la llenó al
        # programar (lo usual), la orden queda pendiente de conciliar.
        conciliacion = 'CONCILIADA' if (self.transporte_cantidad or '').strip() else 'PENDIENTE'

        with transaction.atomic():
            orden = OrdenServicio.objects.create(
                cliente=self.cliente,
                asesor=usuario,
                direccion_servicio=direccion_servicio,
                descripcion=descripcion,
                bascula=self.bascula,
                registro_fotografico=self.registro_fotografico,
                estado_conciliacion=conciliacion,
            )
            # Los puntos con registro fotográfico quedan ANCLADOS a la orden:
            # es ahí donde el conductor sube cada foto.
            orden.puntos_registro.set(self.puntos_registro.all())
            if self.es_especial:
                # Un solo recorrido, a nombre del contratista y sin vehículo:
                # así lleva su acta y su firma como cualquier otro servicio.
                Recorrido.objects.create(orden=orden, contratista=self.contratista,
                                         fecha_recorrido=self.fecha)
            for c in cuadrillas:
                Recorrido.objects.create(
                    orden=orden,
                    vehiculo=c.vehiculo,
                    conductor=c.conductor,
                    ayudante=c.ayudante,
                    ayudante2=c.ayudante2,
                    fecha_recorrido=self.fecha,
                )
            self.orden = orden
            self.estado = 'CONVERTIDA'
            self.save()
            # Deja el estado de disposición en la orden (dispuesta / sin disponer).
            self._registrar_disposicion_inicial(orden, usuario)
        return orden

    @property
    def sin_contenido_que_disponer(self):
        """NO + «NO HAY DISPOSICIÓN»: el servicio no deja nada que disponer."""
        return (self.requiere_disposicion_final == 'NO' and self.dispositor_final_id is not None
                and self.dispositor_final.nombre == Dispositor.SIN_DISPOSICION)

    def _registrar_disposicion_inicial(self, orden, usuario=None):
        """
        El pendiente de disposición es DE LA ORDEN (decisión del usuario,
        sep-2026; el camión no lleva estado):

          - Disposición SÍ (gestor): la orden queda DISPUESTA al convertir,
            con su gestor, y así queda registrado.
          - NO: la orden queda SIN DISPONER (dejar carro cargado, trasiego,
            tanques): ese destino es solo una nota de referencia. Disponerla
            se registra DESPUÉS desde el plan de trabajo o el panel, con su
            responsable.
          - NO + «NO HAY DISPOSICIÓN»: no hay nada que disponer (sondeo,
            lavado…): la orden queda en NO_APLICA y no entra a Disposiciones
            (decisión de Santiago, oct-2026).

        La pregunta es obligatoria en el formulario; si un dato viejo llega
        sin respuesta, la orden queda en NO_APLICA.
        """
        if self.requiere_disposicion_final == 'SI':
            gestor = self.dispositor_final if self.dispositor_final_id else None
            orden.registrar_disposicion(
                via='CONVERTIR', fecha=self.fecha, usuario=usuario, dispositor=gestor,
                nota=(f"Se dispuso con {gestor.nombre}" if gestor else "Disposición final"),
            )
        elif self.sin_contenido_que_disponer:
            orden.estado_disposicion = 'NO_APLICA'
            orden.save(update_fields=['estado_disposicion'])
        elif self.requiere_disposicion_final == 'NO':
            orden.estado_disposicion = 'PENDIENTE'
            orden.save(update_fields=['estado_disposicion'])


class ProgramacionCuadrilla(models.Model):
    """
    Una fila del bloque CONDUCTOR / PLACA / AYUDANTE del formato de programación.
    Cada cuadrilla con vehículo genera un Recorrido al convertir la programación.
    `ayudante_novedad` captura cómo cubre el turno el ayudante ese día (dónde lo
    inicia o lo termina, si retorna a bodega o si apoya una disposición).
    """
    # Agrupadas por momento del turno: cómo lo inicia, cómo lo termina y apoyos.
    NOVEDAD_CHOICES = [
        # Inicio del turno
        ('INICIA_CLIENTE', 'Inicia turno donde el cliente'),
        ('INICIA_BODEGA', 'Inicia en bodega'),
        ('INICIA_BODEGA_TARDE', 'Ingresa tarde a bodega (el conductor llegó tarde)'),
        ('INICIA_PARQUEADERO', 'Inicia en parqueadero'),
        ('PUNTO_ENCUENTRO', 'Punto de encuentro'),
        # Fin del turno
        ('TERMINA_CLIENTE', 'Termina turno donde el cliente'),
        ('TERMINA_DISPOSICION', 'Termina turno en el sitio de disposición'),
        ('TERMINA_INGRESO_BOGOTA', 'Termina ingreso a Bogotá'),
        ('RETORNA_BODEGA', 'Retorna a bodega'),
        # Apoyos
        ('APOYA_DISPOSICION', 'Apoya disposición de:'),
    ]
    # Novedad que requiere indicar de cuál vehículo se apoya la disposición.
    APOYA_DISPOSICION = 'APOYA_DISPOSICION'

    # Novedades que le exigen al ayudante subir una FOTO como evidencia. Las
    # sube desde un enlace con token que le llega por correo (no tiene usuario).
    NOVEDADES_CON_FOTO = (
        'INICIA_CLIENTE', 'TERMINA_CLIENTE', 'INICIA_PARQUEADERO', 'PUNTO_ENCUENTRO',
        # El ingreso tarde se sustenta con la foto de la hora de llegada: es la
        # evidencia de que la demora no fue del ayudante sino del conductor.
        'INICIA_BODEGA_TARDE',
    )
    # Días que el enlace del ayudante sigue sirviendo después del servicio.
    DIAS_VIGENCIA_ACCESO = 7

    programacion = models.ForeignKey(Programacion, on_delete=models.CASCADE, related_name='cuadrillas')
    conductor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='cuadrillas_como_conductor', null=True, blank=True
    )
    vehiculo = models.ForeignKey(
        Vehiculo, on_delete=models.PROTECT, related_name='cuadrillas',
        null=True, blank=True, verbose_name="Placa / vehículo"
    )
    # El servicio se presta SIN ayudante y así estaba previsto. Es distinto de
    # dejar el campo vacío: eso no dice si va solo o si falta asignarlo. Se
    # marca a propósito para que quede en el registro del servicio.
    conductor_solo = models.BooleanField(
        default=False, verbose_name="El conductor va solo (sin ayudante)"
    )
    ayudante = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='cuadrillas_como_ayudante', null=True, blank=True
    )
    ayudante2 = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='cuadrillas_como_ayudante2', null=True, blank=True,
        verbose_name="Segundo ayudante (opcional)"
    )

    # Observaciones adicionales para CADA ayudante (pedido de la clienta,
    # sep-2026): lo que antes tocaba decirle por teléfono. Le llega en su
    # correo y la ve en su enlace personal. Es por ayudante, como sus
    # novedades y sus fotos: a cada uno se le puede decir algo distinto.
    ayudante_observacion = models.TextField(
        blank=True, verbose_name="Observaciones para el ayudante",
        help_text="Se las verá en su correo y en su enlace personal.",
    )
    ayudante2_observacion = models.TextField(
        blank=True, verbose_name="Observaciones para el segundo ayudante",
        help_text="Se las verá en su correo y en su enlace personal.",
    )
    # Novedades del turno de cada ayudante. Son de selección MÚLTIPLE: se guardan
    # como códigos separados por coma (ej. "INICIA_CLIENTE,RETORNA_BODEGA").
    ayudante_novedad = models.CharField(
        max_length=200, blank=True, default='', verbose_name="Novedades del ayudante"
    )
    ayudante2_novedad = models.CharField(
        max_length=200, blank=True, default='', verbose_name="Novedades del segundo ayudante"
    )
    # Vehículo del que cada ayudante apoya la disposición (solo si marcó
    # "Apoya disposición de:" en sus novedades).
    apoya_disposicion_vehiculo = models.ForeignKey(
        Vehiculo, on_delete=models.PROTECT, null=True, blank=True,
        related_name='cuadrillas_apoyo_ayudante', verbose_name="Apoya disposición del vehículo"
    )
    ayudante2_apoya_disposicion_vehiculo = models.ForeignKey(
        Vehiculo, on_delete=models.PROTECT, null=True, blank=True,
        related_name='cuadrillas_apoyo_ayudante2', verbose_name="Apoya disposición del vehículo (2º ayudante)"
    )
    orden_fila = models.PositiveSmallIntegerField(default=0, help_text="Orden de la fila en el formato")

    # Enlace personal de cada ayudante (sin usuario ni contraseña) para ver su
    # servicio y subir las fotos que le exijan sus novedades. Uno por ayudante.
    token_ayudante = models.UUIDField(default=uuid.uuid4, editable=False, null=True, unique=True)
    token_ayudante2 = models.UUIDField(default=uuid.uuid4, editable=False, null=True, unique=True)

    @staticmethod
    def novedades_display(csv):
        """Etiquetas legibles de una lista de novedades guardada como CSV."""
        etiquetas = dict(ProgramacionCuadrilla.NOVEDAD_CHOICES)
        return [etiquetas.get(c, c) for c in csv.split(',') if c]

    # ---------- Acceso del ayudante por token ----------

    def ayudante_de(self, slot):
        """El ayudante 1 o 2 de la cuadrilla (None si no hay)."""
        return self.ayudante if slot == 1 else self.ayudante2

    def observacion_de(self, slot):
        """La observación escrita para ese ayudante (cadena vacía si no hay)."""
        return (self.ayudante_observacion if slot == 1
                else self.ayudante2_observacion) or ''

    def poner_observacion(self, slot, texto):
        """Guarda la observación de ese ayudante y dice el campo que tocó."""
        campo = 'ayudante_observacion' if slot == 1 else 'ayudante2_observacion'
        setattr(self, campo, (texto or '').strip())
        self.save(update_fields=[campo])
        return campo

    def novedades_de(self, slot):
        """Códigos de novedad marcados para ese ayudante."""
        csv = self.ayudante_novedad if slot == 1 else self.ayudante2_novedad
        return [c for c in (csv or '').split(',') if c]

    def token_de(self, slot):
        return self.token_ayudante if slot == 1 else self.token_ayudante2

    def fotos_pedidas(self, slot):
        """
        Novedades de ese ayudante que exigen foto: [{'codigo', 'etiqueta'}].
        Vacío si no le toca subir ninguna.
        """
        etiquetas = dict(self.NOVEDAD_CHOICES)
        return [
            {'codigo': codigo, 'etiqueta': etiquetas.get(codigo, codigo)}
            for codigo in self.novedades_de(slot)
            if codigo in self.NOVEDADES_CON_FOTO
        ]

    @property
    def fecha_limite_acceso(self):
        """Hasta cuándo sirve el enlace del ayudante."""
        return self.programacion.fecha + datetime.timedelta(days=self.DIAS_VIGENCIA_ACCESO)

    @property
    def acceso_vigente(self):
        return timezone.localdate() <= self.fecha_limite_acceso

    class Meta:
        ordering = ['orden_fila', 'id']
        verbose_name = "Cuadrilla de programación"
        verbose_name_plural = "Cuadrillas de programación"

    def __str__(self):
        placa = self.vehiculo.placa if self.vehiculo else 'sin placa'
        return f"Cuadrilla ({placa}) - {self.programacion}"


class FotoAyudante(models.Model):
    """
    Foto que sube el AYUDANTE como evidencia de una novedad de su turno (inicia
    donde el cliente, termina donde el cliente, inicia en parqueadero o punto de
    encuentro). La sube desde el enlace con token que le llega por correo, sin
    usuario ni contraseña. Puede haber varias por novedad.
    """
    cuadrilla = models.ForeignKey(
        ProgramacionCuadrilla, on_delete=models.CASCADE, related_name='fotos_ayudantes'
    )
    # 1 = ayudante, 2 = segundo ayudante de esa cuadrilla.
    slot = models.PositiveSmallIntegerField(
        choices=[(1, 'Ayudante'), (2, 'Segundo ayudante')]
    )
    novedad = models.CharField(max_length=30, help_text="Código de la novedad que la exige")
    archivo = models.ImageField(upload_to='fotos_ayudantes/')
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['fecha_subida']
        verbose_name = "Foto del ayudante"
        verbose_name_plural = "Fotos de los ayudantes"

    def __str__(self):
        return f"{self.get_novedad_display_label()} - {self.persona_nombre}"

    def get_novedad_display_label(self):
        return dict(ProgramacionCuadrilla.NOVEDAD_CHOICES).get(self.novedad, self.novedad)

    @property
    def persona(self):
        return self.cuadrilla.ayudante_de(self.slot)

    @property
    def persona_nombre(self):
        persona = self.persona
        if persona is None:
            return "—"
        return persona.get_full_name() or persona.username


class DocumentoPersonal(models.Model):
    """
    Documento del expediente de una persona (conductor o ayudante): cédula,
    seguridad social, licencia de conducción, cursos, etc. Los documentos que
    vencen (licencia, seguridad social) llevan fecha de vencimiento con alerta.
    La antelación es de 20 días, como en los vehículos, SALVO la seguridad
    social: se renueva cada mes, así que con 20 días viviría en alerta; se
    avisa solo cuando quedan 3 días.

    El expediente de una persona = todos sus DocumentoPersonal. En el expediente
    de la orden se muestran EN VIVO los documentos del conductor/ayudante de cada
    recorrido (enlace, no copia): actualizar un documento se refleja en todas las
    órdenes.
    """
    DIAS_ALERTA_VENCIMIENTO = 20
    # La seguridad social se renueva CADA MES: con la antelación general
    # estaría en alerta 20 de 30 días. Se avisa a los 3 días del vencimiento.
    DIAS_ALERTA_COBERTURA = 3
    # Nombre viejo, conservado por compatibilidad.
    DIAS_ALERTA_SEGURIDAD_SOCIAL = DIAS_ALERTA_COBERTURA

    # Documentos que acreditan la COBERTURA de la persona. Cualquiera de los
    # dos vigente la deja al día: al que acaba de ingresar todavía no se le
    # puede cargar la planilla del mes, pero sí su afiliación a la ARL, que es
    # lo que lo cubre desde el primer día (pedido de la clienta, ago-2026).
    TIPOS_COBERTURA = ('SEGURIDAD_SOCIAL', 'ARL')

    TIPO_CHOICES = [
        ('CEDULA', 'Cédula de ciudadanía'),
        ('SEGURIDAD_SOCIAL', 'Seguridad social (EPS/ARL/Pensión)'),
        ('ARL', 'Afiliación a ARL (personal nuevo)'),
        ('LICENCIA', 'Licencia de conducción'),
        ('CURSO_ALTURAS', 'Certificado curso de alturas'),
        ('CURSO_CONFINADOS', 'Certificado espacios confinados'),
        ('OTRO', 'Otro documento'),
    ]

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='documentos_personales'
    )
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    archivo = models.FileField(upload_to='personal_documentos/')
    descripcion = models.CharField(
        max_length=200, blank=True,
        help_text="Detalle del documento, sobre todo si el tipo es 'Otro'."
    )
    # Mes que cubre el documento (formato AAAA-MM). Solo aplica a la seguridad
    # social, que se carga cada mes: se considera "al día" si existe la del mes actual.
    periodo = models.CharField(
        max_length=7, blank=True, verbose_name="Mes que cubre (seguridad social)",
        help_text="Formato AAAA-MM. La seguridad social se carga cada mes."
    )
    fecha_vencimiento = models.DateField(
        null=True, blank=True, verbose_name="Fecha de vencimiento (si aplica)"
    )
    fecha_subida = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['tipo', '-fecha_subida']
        verbose_name = "Documento del personal"
        verbose_name_plural = "Documentos del personal"

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.usuario.get_full_name() or self.usuario.username}"

    @property
    def dias_restantes(self):
        if not self.fecha_vencimiento:
            return None
        return (self.fecha_vencimiento - timezone.localdate()).days

    @property
    def vencido(self):
        dias = self.dias_restantes
        return dias is not None and dias < 0

    @property
    def dias_alerta(self):
        """Antelación del aviso según el tipo (la SS mensual avisa a 3 días)."""
        if self.tipo in self.TIPOS_COBERTURA:
            return self.DIAS_ALERTA_COBERTURA
        return self.DIAS_ALERTA_VENCIMIENTO

    @property
    def por_vencer(self):
        dias = self.dias_restantes
        return dias is not None and 0 <= dias <= self.dias_alerta

    @property
    def vigente(self):
        """
        Tiene vigencia registrada (fecha de vencimiento) y aún no está vencido.
        Es la base para saber si la seguridad social está al día: ya NO depende
        del mes calendario, sino de la vigencia que se pone a mano al cargarla.
        """
        return self.fecha_vencimiento is not None and not self.vencido

    @property
    def tiene_alerta(self):
        return self.vencido or self.por_vencer


class PerfilPersona(models.Model):
    """
    Datos personales de una persona (extiende la cuenta de usuario). La ficha de
    la persona = cuenta (User) + este perfil + su expediente de documentos.
    """
    usuario = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='perfil'
    )
    numero_documento = models.CharField(max_length=30, blank=True, verbose_name="Número de documento (cédula)")
    telefono = models.CharField(max_length=30, blank=True, verbose_name="Teléfono")
    cargo = models.CharField(max_length=100, blank=True, verbose_name="Cargo")
    direccion = models.CharField(max_length=255, blank=True, verbose_name="Dirección")

    # Persona retirada (antiguo empleado). Se conserva para trazabilidad, pero ya
    # no se puede asignar en programaciones, recorridos ni planificación.
    retirado = models.BooleanField(default=False, verbose_name="Retirado")
    fecha_retiro = models.DateField(null=True, blank=True, verbose_name="Fecha de retiro")
    # La foto de la persona (sep-2026): se adjunta al crear o editar y sale en
    # su expediente. ImageField la valida como imagen real (Pillow).
    foto = models.ImageField(upload_to='personal/fotos/', null=True, blank=True,
                             verbose_name="Foto")
    # Sep-2026: cuándo entró a la empresa y a qué ARL está afiliada (el nombre
    # de la administradora; el documento de afiliación sigue en el expediente).
    fecha_ingreso = models.DateField(null=True, blank=True, verbose_name="Fecha de ingreso")
    arl = models.CharField(max_length=100, blank=True, verbose_name="ARL",
                           help_text="Administradora de riesgos laborales a la que está afiliada")

    class Meta:
        verbose_name = "Perfil de persona"
        verbose_name_plural = "Perfiles de personas"

    def __str__(self):
        return f"Perfil de {self.usuario.get_full_name() or self.usuario.username}"

class EnvioCorreo(models.Model):
    """
    Un correo de documentación enviado desde el Centro de correos. El envío ya
    no depende de la programación: hay clientes que piden la información varios
    días antes del servicio, cuando la programación todavía no existe.

    Se guarda una copia fiel de lo enviado (destinatarios, asunto, mensaje y la
    lista de adjuntos como texto) para que el historial no cambie aunque los
    documentos del sistema se reemplacen después. `adjuntos` conserva los
    tokens marcados para poder reutilizar el envío como plantilla.
    """
    ESTADO_CHOICES = [
        ('ENVIADO', 'Enviado'),
        ('FALLIDO', 'Fallido'),
    ]

    cliente = models.ForeignKey(
        Cliente, on_delete=models.PROTECT, null=True, blank=True,
        related_name='envios_correo', verbose_name="Cliente",
    )
    destinatarios = models.CharField(
        max_length=500, verbose_name="Destinatarios",
        help_text="Uno o varios correos separados por coma.",
    )
    asunto = models.CharField(max_length=200, verbose_name="Asunto")
    mensaje = models.TextField(blank=True, verbose_name="Mensaje")
    # A dónde se dirigieron las RESPUESTAS del cliente (encabezado Reply-To).
    # Vacío = a la cuenta del sistema / al valor global de settings.
    responder_a = models.CharField(
        max_length=500, blank=True, verbose_name="Responder a",
        help_text="Correo al que llegan las respuestas de quien lo recibe.",
    )
    # Tokens de los documentos adjuntados (mismo formato que usaba la
    # programación; la resolución vive en views._resolver_adjunto_correo).
    adjuntos = models.JSONField(default=list, blank=True)
    # Copia en texto de lo que efectivamente se adjuntó: [nombre, ...].
    adjuntos_detalle = models.JSONField(default=list, blank=True)
    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True,
        related_name='envios_correo', verbose_name="Enviado por",
    )
    fecha = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de envío")
    estado = models.CharField(max_length=10, choices=ESTADO_CHOICES, default='ENVIADO')
    # Detalle del fallo cuando el servidor de correo rechazó el envío.
    error = models.TextField(blank=True)

    class Meta:
        ordering = ['-fecha']
        verbose_name = "Envío de correo"
        verbose_name_plural = "Envíos de correo"

    def __str__(self):
        return f"{self.asunto} → {self.destinatarios} ({self.get_estado_display()})"

    @property
    def lista_destinatarios(self):
        return [d.strip() for d in self.destinatarios.split(',') if d.strip()]


class DisposicionOrden(models.Model):
    """
    Una disposición del residuo de una orden: cuándo salió, a cuál gestor, por
    cuál vía y quién lo registró. La orden queda DISPUESTA mientras tenga un
    registro vigente; deshacerlo (quitar la actividad del plan, corregir a
    mano) no lo borra, lo marca como deshecho con su razón.
    """
    VIA_CHOICES = [
        ('PLAN', 'Plan de trabajo'),
        ('CONVERTIR', 'Al convertir la orden'),
        ('REPORTE', 'Reporte de la oficina'),
        ('MANUAL', 'Corregida a mano'),
    ]

    orden = models.ForeignKey(
        'OrdenServicio', on_delete=models.CASCADE, related_name='disposiciones',
    )
    fecha = models.DateField(verbose_name="Día de la disposición")
    dispositor = models.ForeignKey(
        'Dispositor', on_delete=models.PROTECT, null=True, blank=True,
        related_name='disposiciones', verbose_name="Gestor de disposición",
    )
    via = models.CharField(max_length=10, choices=VIA_CHOICES)
    nota = models.CharField(max_length=255, blank=True)
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='disposiciones_registradas',
    )
    registrado_en = models.DateTimeField(auto_now_add=True)
    # Si se deshizo: quién, cuándo y por qué (la orden volvió a sin disponer).
    deshecha = models.BooleanField(default=False)
    deshecha_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='disposiciones_deshechas',
    )
    deshecha_en = models.DateTimeField(null=True, blank=True)
    deshecha_nota = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-fecha', '-pk']
        verbose_name = "Disposición de la orden"
        verbose_name_plural = "Disposiciones de las órdenes"

    def __str__(self):
        return f"Orden #{self.orden_id} dispuesta el {self.fecha:%d/%m/%Y} ({self.get_via_display()})"

    @property
    def personas(self):
        """Quiénes respondieron por ella, si vino del plan de trabajo."""
        return list(dict.fromkeys(a.persona_nombre for a in self.asignaciones_plan.all()))


# Lo que se le puede adjuntar al cliente, EN EL ORDEN que pidió la clienta
# (sep-2026). El envío adjunta en este mismo orden y las pantallas lo listan
# así: cambiar el orden aquí lo cambia en todas partes.
ADJUNTOS_FACTURA = (
    ('orden_compra', 'Orden de compra'),
    ('orden_pedido', 'Orden de pedido'),
    ('factura', 'Factura electrónica de venta'),
    ('xml', 'XML'),
    ('actas', 'Órdenes de servicio'),
    ('basculas', 'Básculas'),
    # Nov-2026 (bosquejo de la clienta): también la preliquidación en Excel,
    # los informes que suba la oficina y el registro fotográfico del servicio.
    ('excel', 'Preliquidación en Excel'),
    ('informes', 'Informes'),
    ('fotos', 'Fotos del servicio'),
    ('otros', 'Otros'),
)


class Factura(models.Model):
    """
    Factura INTERNA (sep-2026): se arma aquí con las órdenes del cliente, su
    precio y el peso conciliado, y el PDF que genera el sistema se transcribe
    después al software de facturación electrónica. No es la factura legal:
    cuando esa exista se le registra su número y se le adjuntan su XML y su
    PDF oficial, para dejar el cruce entre las dos. Consecutivo propio.
    """
    # EL PROCESO (nov-2026, bosquejo de la clienta): la preliquidación la arma
    # la COMERCIAL (cliente, órdenes, datos, documentos y el concepto a
    # facturar) y la pasa a facturación; la ADMINISTRADORA la recibe, la deja
    # pendiente de aprobación del cliente o procede a facturar, hace la
    # factura electrónica (FEV + XML) y la envía con copia a la comercial y a
    # los contactos. Cada paso queda en EventoFactura. Las etapas van en
    # orden: (clave, nombre, quién la hace, qué sigue).
    # El proceso SIMPLE (15-nov-2026, Santiago: el anterior era «excesivamente
    # tedioso y confuso»). Cinco etapas: la comercial arma y envía; el cliente
    # aprueba por un enlace único (o devuelve con observaciones); la comercial
    # deja las instrucciones y la pasa a «Lista para facturar»; la
    # administradora factura en su software contable y sube la FEV y el XML.
    # «Devuelta por el cliente» no es una columna: es la preliquidación de
    # vuelta en manos de la comercial, con las observaciones del cliente.
    ETAPAS = [
        ('PRELIQUIDACION', 'Preliquidación', 'comercial',
         'La comercial arma la preliquidación (órdenes, precios, datos y los documentos para el cliente) '
         'y se la envía al cliente por un enlace único.'),
        ('ESPERANDO_CLIENTE', 'Esperando al cliente', 'cliente',
         'El cliente recibió el enlace: revisa la preliquidación y sus documentos, y la aprueba o la '
         'devuelve con observaciones.'),
        ('APROBADA', 'Aprobada por el cliente', 'comercial',
         'El cliente la aprobó. La comercial escribe las instrucciones para facturar y la pasa a '
         '«Lista para facturar».'),
        ('LISTA', 'Lista para facturar', 'administradora',
         'La comercial terminó. La administradora hace la factura electrónica en el software contable y '
         'sube aquí su número, la FEV y el XML.'),
        ('FACTURADA', 'Facturada', 'administradora',
         'Proceso terminado: la FEV y el XML quedan en el expediente.'),
    ]
    ESTADO_CHOICES = [(clave, nombre) for clave, nombre, _quien, _que in ETAPAS] + [
        ('DEVUELTA', 'Devuelta por el cliente'),
    ]
    # En cuáles la comercial todavía edita el contenido.
    ESTADOS_DE_LA_COMERCIAL = ('PRELIQUIDACION', 'DEVUELTA', 'ESPERANDO_CLIENTE')

    # El consecutivo interno. Se asigna solo (max + 1) y se puede corregir a
    # mano desde el formulario, a cualquier número que esté libre.
    # El prefijo lo pidió la clienta (23-sep-2026: «SMS»; antes era «F»).
    # 22-nov-2026: la preliquidación pasó a «PL»; «SMS» queda solo para el
    # número de la factura electrónica (`numero_externo`).
    PREFIJO = 'PL'
    numero = models.PositiveIntegerField(unique=True)
    # PDF APARTE (sep-2026, decisión de la clienta): un servicio adicional de
    # una orden que se cobra en su propia preliquidación —número, envío y
    # factura electrónica propios— pero que nace y se edita desde el
    # formulario del global de esa orden. `principal` es ese global.
    principal = models.ForeignKey(
        'self', on_delete=models.CASCADE, null=True, blank=True, related_name='apartes',
        verbose_name="Preliquidación principal")
    # La fecha que lleva la factura. Se separa de `creada_en` (cuándo se
    # registró en el sistema, auditoría) porque la oficina la ajusta.
    fecha_emision = models.DateField(default=timezone.localdate,
                                     verbose_name="Fecha de emisión")
    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT, related_name='facturas')
    descripcion = models.TextField(blank=True, verbose_name="Descripción")
    # Notas de trabajo de la oficina: NO salen en el PDF ni se le envían al
    # cliente; se ven solo dentro del sistema (decisión del usuario, sep-2026).
    observaciones_internas = models.TextField(
        blank=True, verbose_name="Observaciones internas",
        help_text="Solo para la oficina: no sale en el PDF ni se envía al cliente.")
    # Dato de trabajo de la oficina (sep-2026): NO sale en el PDF, ni en el
    # Excel, ni en el correo. Ocupó el sitio de la antigua «orden de compra»,
    # que se quitó: ese documento ahora se adjunta, no se teclea.
    corte_facturacion = models.CharField(
        max_length=100, blank=True, verbose_name="Corte de facturación",
        help_text="Solo para la oficina: no se le muestra ni se le envía al cliente.")
    # VARIOS correos, separados por coma (sep-2026: la oficina factura a más de
    # una dirección). Por eso no es EmailField: no cabría la lista.
    correo_facturacion = models.CharField(
        max_length=500, blank=True, verbose_name="Correos de facturación",
        help_text="Uno o varios, separados por coma.")
    # Lo que devuelve el software de facturación electrónica.
    numero_externo = models.CharField(
        max_length=50, blank=True, verbose_name="Número de la factura electrónica")
    xml = models.FileField(upload_to='facturas/xml/', blank=True, null=True,
                           verbose_name="Factura XML")
    pdf_oficial = models.FileField(upload_to='facturas/pdf/', blank=True, null=True,
                                   verbose_name="Factura electrónica (PDF)")
    # Documentos que manda el cliente y se le devuelven con la factura. El
    # sistema no los produce: se suben desde el computador (sep-2026).
    archivo_orden_compra = models.FileField(
        upload_to='facturas/orden_compra/', blank=True, null=True,
        verbose_name="Orden de compra (archivo)")
    archivo_orden_pedido = models.FileField(
        upload_to='facturas/orden_pedido/', blank=True, null=True,
        verbose_name="Orden de pedido (archivo)")
    # Qué se le copia al cliente al enviar, EN ESTE ORDEN (lo pidió la clienta
    # en sep-2026: orden de compra, orden de pedido, factura electrónica, XML,
    # órdenes de servicio, básculas y otros).
    copiar_orden_compra = models.BooleanField(default=False, verbose_name="Orden de compra")
    copiar_orden_pedido = models.BooleanField(default=False, verbose_name="Orden de pedido")
    copiar_factura = models.BooleanField(default=True, verbose_name="Factura electrónica de venta")
    copiar_xml = models.BooleanField(default=True, verbose_name="XML")
    copiar_actas = models.BooleanField(default=False, verbose_name="Órdenes de servicio")
    copiar_basculas = models.BooleanField(default=False, verbose_name="Básculas")
    copiar_otros = models.BooleanField(default=False, verbose_name="Otros")
    copiar_excel = models.BooleanField(default=False, verbose_name="Preliquidación en Excel")
    copiar_informes = models.BooleanField(default=False, verbose_name="Informes")
    copiar_fotos = models.BooleanField(default=False, verbose_name="Fotos del servicio")
    # A quién más se le copia el correo (nov-2026): a la comercial que armó la
    # preliquidación y a los contactos que se escriban (separados por coma).
    copiar_a_comercial = models.BooleanField(default=True, verbose_name="Copiar a la comercial")
    correos_copia = models.CharField(
        max_length=500, blank=True, verbose_name="Otros correos en copia",
        help_text="Contactos adicionales, separados por coma.")
    # La ORDEN DE FACTURACIÓN (nov-2026): lo que la comercial le describe a la
    # administradora —el concepto a facturar y sus detalles—. Es interno: no
    # sale en el PDF ni se le envía al cliente.
    concepto_facturacion = models.TextField(
        blank=True, verbose_name="Instrucciones para facturar",
        help_text="De la comercial para la administradora. No sale en el PDF ni al cliente.")
    pasada_a_facturacion_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='facturas_pasadas', verbose_name="Pasada a facturación por")
    pasada_a_facturacion_en = models.DateTimeField(null=True, blank=True,
                                                   verbose_name="Pasada a facturación el")
    # La respuesta del cliente por el enlace (nov-2026): quién, cuándo y qué dijo.
    cliente_respondio_en = models.DateTimeField(null=True, blank=True, verbose_name="El cliente respondió el")
    cliente_nombre = models.CharField(max_length=150, blank=True, verbose_name="Quién respondió por el cliente")
    cliente_cargo = models.CharField(max_length=100, blank=True, verbose_name="Su cargo")
    observaciones_cliente = models.TextField(blank=True, verbose_name="Observaciones del cliente")
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='PRELIQUIDACION')
    creada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='facturas_creadas')
    creada_en = models.DateTimeField(auto_now_add=True)
    enviada_en = models.DateTimeField(null=True, blank=True)
    # Trazabilidad entre las partes de la empresa (sep-2026): quién marcó que
    # la factura electrónica ya se hizo en el software externo, y cuándo. El
    # número de esa factura va en `numero_externo` (con su propio SMS).
    fe_realizada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='facturas_electronicas_realizadas',
        verbose_name="Factura electrónica realizada por")
    fe_realizada_en = models.DateTimeField(null=True, blank=True,
                                           verbose_name="Factura electrónica realizada el")

    class Meta:
        ordering = ['-numero']
        verbose_name = "Factura"
        verbose_name_plural = "Facturas"

    def __str__(self):
        return f"{self.codigo} — {self.cliente.nombre}"

    def save(self, *args, **kwargs):
        if self.numero is None:
            ultimo = Factura.objects.aggregate(m=Max('numero'))['m'] or 0
            self.numero = ultimo + 1
        super().save(*args, **kwargs)

    @property
    def es_aparte(self):
        return self.principal_id is not None

    @property
    def codigo(self):
        return f"{self.PREFIJO}-{self.numero:04d}"

    # ---- El proceso (nov-2026) ----
    @property
    def en_facturacion(self):
        """¿Ya salió de manos de la comercial? (lista para facturar o facturada)."""
        return self.estado in ('LISTA', 'FACTURADA')

    @property
    def la_edita_la_comercial(self):
        return self.estado in self.ESTADOS_DE_LA_COMERCIAL

    @property
    def devuelta(self):
        return self.estado == 'DEVUELTA'

    @property
    def revision_vigente(self):
        """El enlace que hoy vale para el cliente (None si no hay ninguno abierto)."""
        return self.revisiones.filter(vigente=True).order_by('-enviada_en').first()

    @property
    def ultima_revision(self):
        return self.revisiones.order_by('-enviada_en').first()

    @property
    def comercial(self):
        """La comercial del proceso: quien la pasó a facturación o, si no, quien la creó."""
        return self.pasada_a_facturacion_por or self.creada_por

    @property
    def etapa_actual(self):
        claves = [e[0] for e in self.ETAPAS]
        # Devuelta por el cliente = otra vez en preliquidación.
        return claves.index(self.estado) if self.estado in claves else 0

    def etapas(self):
        """Las etapas para pintar el proceso: cada una con si ya pasó, si es la actual o si falta."""
        actual = self.etapa_actual
        return [{'clave': clave, 'nombre': nombre, 'quien': quien, 'que_sigue': que,
                 'hecha': i < actual, 'actual': i == actual, 'pendiente': i > actual}
                for i, (clave, nombre, quien, que) in enumerate(self.ETAPAS)]

    @property
    def que_sigue(self):
        if self.devuelta:
            return ('El cliente pidió correcciones (abajo están sus observaciones). La comercial corrige la '
                    'preliquidación y se la vuelve a enviar: el enlace anterior ya no sirve.')
        return self.ETAPAS[self.etapa_actual][3]

    @property
    def otros_adjuntos(self):
        return self.adjuntos.filter(tipo='OTRO')

    @property
    def informes(self):
        return self.adjuntos.filter(tipo='INFORME')

    def formato(self, sedes=None):
        """
        El formato propio de cliente de esta preliquidación ('' = el de
        siempre), según las sedes de sus órdenes (ver gestion/formatos.py).
        Solo cambia CÓMO se presenta: el valor de cada orden es siempre el
        precio que se escribe (decisión de Santiago, oct-2026).
        """
        from .formatos import formato_de
        if sedes is None:
            sedes = [l.orden.sede_nombre for l in self.lineas.select_related(
                'orden__programacion_origen__sede_cliente', 'orden__programacion_origen__tercero')]
        clave = formato_de(self.cliente, sedes)
        # Un PDF aparte lleva solo su concepto: la tabla de D1 no le aplica.
        if clave == 'd1' and (self.principal_id is not None or self.principal is not None):
            return ''
        return clave

    @property
    def total(self):
        """Los globales de las órdenes más sus conceptos (en todos los formatos)."""
        return sum((l.subtotal for l in self.lineas.prefetch_related('conceptos')), Decimal('0'))

    def actas_firmadas(self):
        """Las actas firmadas de sus órdenes (lo que el formato llama O.T.S.)."""
        return (Manifiesto.objects
                .filter(recorrido__orden__lineas_factura__factura=self, estado_firma='FIRMADO')
                .select_related('recorrido__orden').order_by('recorrido__orden__numero_orden'))


class LineaFactura(models.Model):
    """
    Una orden DENTRO de una preliquidación. En la principal lleva su global
    (el precio que se escribe) más sus conceptos adicionales; en un PDF
    aparte (Factura.principal) va sin global, solo con el concepto que se
    marcó «facturar en PDF aparte» (sep-2026).

    El GLOBAL de una orden va en una sola preliquidación (restricción abajo).
    La excepción es el COBRO ADICIONAL (nov-2026): una orden ya facturada se
    vuelve a facturar en otra preliquidación, con su propio precio; la
    primera no cambia y las dos suman.
    """
    factura = models.ForeignKey(Factura, on_delete=models.CASCADE, related_name='lineas')
    orden = models.ForeignKey(
        'OrdenServicio', on_delete=models.PROTECT, related_name='lineas_factura')
    # False = «sin global aquí, solo conceptos»: el precio no cuenta.
    lleva_global = models.BooleanField(default=True, verbose_name="Lleva el global de la orden")
    # La orden ya estaba facturada en otra preliquidación y aquí se le cobra
    # algo más (nov-2026). Se marca a propósito desde la pestaña «Ya facturadas».
    cobro_adicional = models.BooleanField(default=False, verbose_name="Cobro adicional de una orden ya facturada")
    precio = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'))
    # Lo que haya que aclararle al cliente de ESA orden (sale bajo ella en el PDF).
    observaciones = models.CharField(max_length=255, blank=True,
                                     verbose_name="Observaciones adicionales")
    # --- Los seis datos que exige el formato de D1 (sep-2026) ---
    # Solo se llenan en las órdenes de ese cliente en sus sedes con formato
    # propio. Solo se muestran: el «Total general» es el `precio` escrito.
    peso_organicos = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'),
                                         verbose_name="Peso orgánicos")
    unitario_organicos = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'),
                                             verbose_name="Valor unitario orgánicos")
    peso_peligrosos = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'),
                                          verbose_name="Peso peligrosos")
    unitario_peligrosos = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'),
                                              verbose_name="Valor unitario peligrosos")
    flete = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'))
    destruccion = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'),
                                      verbose_name="Destrucción")

    # Cuáles tiquetes de báscula van: se eligen en el popup y quedan guardados.
    # Nace marcado: lo normal es mandarlos todos.
    copiar_bascula = models.BooleanField(default=True, verbose_name="Enviar su tiquete de báscula")

    class Meta:
        ordering = ['orden__numero_orden']
        constraints = [
            # Una orden aparece una sola vez por preliquidación…
            models.UniqueConstraint(fields=['factura', 'orden'], name='linea_unica_por_factura'),
            # …y su GLOBAL se factura una sola vez en total; los cobros
            # adicionales (nov-2026) son aparte y pueden ser varios.
            models.UniqueConstraint(fields=['orden'],
                                    condition=models.Q(lleva_global=True, cobro_adicional=False),
                                    name='global_de_la_orden_una_sola_vez'),
        ]

    def __str__(self):
        return f"{self.factura.codigo} · orden #{self.orden_id}"

    @property
    def total_organicos(self):
        return self.peso_organicos * self.unitario_organicos

    @property
    def total_peligrosos(self):
        return self.peso_peligrosos * self.unitario_peligrosos

    @property
    def suma_desglose(self):
        """
        Lo que suman los datos de D1. NO es el valor de la orden (ese es el
        precio que se escribe, oct-2026): solo sirve para rescatar las que se
        guardaron entre el 24-sep y el 05-oct con el precio en cero.
        """
        return self.total_organicos + self.total_peligrosos + self.flete + self.destruccion

    @property
    def subtotal(self):
        """Lo que esta orden aporta: su global (cuando va) más sus conceptos adicionales."""
        total = self.precio if self.lleva_global else Decimal('0')
        return total + sum((c.precio for c in self.conceptos.all()), Decimal('0'))

    @property
    def peso(self):
        """Transporte - Cantidad de la conciliación ('' si aún no se concilió)."""
        programacion = getattr(self.orden, 'programacion_origen', None)
        return (programacion.transporte_cantidad if programacion else '') or ''


class ConceptoFactura(models.Model):
    """
    Concepto adicional (sep-2026): un servicio de la orden que se cobra aparte
    del global. Nace al armar la preliquidación y vive solo en ella (se borra
    con ella): descripción y precio, nada más — decisión de Santiago.
    """
    linea = models.ForeignKey(LineaFactura, on_delete=models.CASCADE, related_name='conceptos')
    descripcion = models.CharField(max_length=255, verbose_name="Concepto")
    precio = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'))

    class Meta:
        ordering = ['pk']
        verbose_name = "Concepto adicional"
        verbose_name_plural = "Conceptos adicionales"

    def __str__(self):
        return f"{self.linea} · {self.descripcion}"


class AdjuntoFactura(models.Model):
    """
    «Adjuntar otros»: remisiones, cotizaciones, soportes… de una factura. Con
    `tipo` INFORME (nov-2026) son los informes que se le mandan al cliente
    en su propio punto del envío.
    """
    TIPO_CHOICES = [('OTRO', 'Otro'), ('INFORME', 'Informe')]
    factura = models.ForeignKey(Factura, on_delete=models.CASCADE, related_name='adjuntos')
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES, default='OTRO')
    nombre = models.CharField(max_length=150)
    archivo = models.FileField(upload_to='facturas/adjuntos/')
    subido_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['subido_en']

    def __str__(self):
        return self.nombre


class EventoFactura(models.Model):
    """
    El rastro del proceso de facturación (nov-2026): cada cambio de etapa,
    cada envío y cada devolución, con quién lo hizo, cuándo y su nota. Es lo
    que deja claro entre la comercial y la administradora en qué va cada
    preliquidación, para que nada se pierda.
    """
    factura = models.ForeignKey(Factura, on_delete=models.CASCADE, related_name='eventos')
    # La etapa que quedó (o '' si es un hecho que no cambia de etapa, como
    # enviar la preliquidación al cliente).
    estado = models.CharField(max_length=20, blank=True)
    titulo = models.CharField(max_length=150)
    nota = models.TextField(blank=True)
    por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                            blank=True, related_name='+')
    en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['en', 'pk']

    def __str__(self):
        return f"{self.factura.codigo}: {self.titulo}"


class RevisionCliente(models.Model):
    """
    Un envío de la preliquidación al cliente para que la apruebe (nov-2026):
    el enlace único, a quién fue, y qué respondió. Cada reenvío crea uno
    nuevo y deja el anterior sin vigencia (su enlace dice que hay una versión
    más reciente). `documentos` es la lista de claves de ADJUNTOS_FACTURA que
    iban en ese envío.
    """
    RESPUESTAS = [('APROBADA', 'Aprobada'), ('DEVUELTA', 'Devuelta con observaciones')]

    factura = models.ForeignKey(Factura, on_delete=models.CASCADE, related_name='revisiones')
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    enviada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                    blank=True, related_name='revisiones_enviadas')
    enviada_en = models.DateTimeField(auto_now_add=True)
    enviada_a = models.CharField(max_length=500, blank=True)
    documentos = models.JSONField(default=list, blank=True)
    vigente = models.BooleanField(default=True)
    respuesta = models.CharField(max_length=10, choices=RESPUESTAS, blank=True)
    respondida_en = models.DateTimeField(null=True, blank=True)
    nombre = models.CharField(max_length=150, blank=True)
    cargo = models.CharField(max_length=100, blank=True)
    observaciones = models.TextField(blank=True)

    class Meta:
        ordering = ['-enviada_en']
        verbose_name = "Revisión del cliente"
        verbose_name_plural = "Revisiones del cliente"

    def __str__(self):
        return f"{self.factura.codigo} → {self.enviada_a} ({self.get_respuesta_display() or 'sin respuesta'})"

    @property
    def abierta(self):
        return self.vigente and not self.respuesta


class NovedadOperacional(models.Model):
    """
    Fila del bloque NOVEDADES OPERACIONALES de la hoja del conductor: lo que
    pasó durante la jornada (varada, stand-by, tanqueo…). Solo se guardan las
    que el conductor marca, cada una con su observación y sus horas.
    """
    TIPO_CHOICES = [
        ('HOROMETRO', 'Horómetro'),
        ('MONTALLANTAS', 'Montallantas'),
        ('STANDBY', 'Stand by'),
        ('VARADA', 'Varada'),
        ('TANQUEO_EXTERNO', 'Tanqueo externo'),
        ('CAMBIO_CONDUCTOR', 'Cambio de conductor'),
        ('COMPRA_REPUESTO', 'Compra de repuesto'),
        ('DEMORA_DISPOSITOR', 'Demora en la recepción del dispositor'),
        ('DEMORA_CLIENTE', 'Demora en la atención del cliente'),
        ('RETEN_POLICIA', 'Retén de policía'),
        ('INMOVILIZACION', 'Inmovilización'),
        ('APOYO', 'Apoyo a…'),
    ]

    manifiesto = models.ForeignKey(
        Manifiesto, on_delete=models.CASCADE, related_name='novedades_operacionales'
    )
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    observacion = models.CharField(max_length=255, blank=True, verbose_name="Observaciones")
    hora_inicio = models.TimeField(null=True, blank=True, verbose_name="Hora inicio")
    hora_final = models.TimeField(null=True, blank=True, verbose_name="Hora final")

    class Meta:
        # Una fila por tipo y acta: el formulario las reescribe al guardar.
        unique_together = [('manifiesto', 'tipo')]
        ordering = ['tipo']
        verbose_name = "Novedad operacional"
        verbose_name_plural = "Novedades operacionales"

    def __str__(self):
        return f"{self.get_tipo_display()} — acta del recorrido {self.manifiesto.recorrido_id}"


class MedidaACPM(models.Model):
    """
    Fila del bloque CONTROL DE ACPM: la medida inicial del tanque y hasta dos
    tanqueadas, cada una con su foto de soporte (el medidor o la factura).
    """
    INICIAL = 'INICIAL'
    TIPO_CHOICES = [
        (INICIAL, 'Medida inicial'),
        ('TANQUEADA_1', 'Medida tanqueada 1'),
        ('TANQUEADA_2', 'Medida tanqueada 2'),
    ]

    manifiesto = models.ForeignKey(
        Manifiesto, on_delete=models.CASCADE, related_name='medidas_acpm'
    )
    tipo = models.CharField(max_length=15, choices=TIPO_CHOICES)
    medida = models.CharField(
        max_length=50, blank=True, verbose_name="Medida",
        help_text="Lo que marca el medidor o los galones tanqueados.",
    )
    foto = models.ImageField(upload_to='acpm_fotos/', null=True, blank=True)

    class Meta:
        unique_together = [('manifiesto', 'tipo')]
        ordering = ['tipo']
        verbose_name = "Medida de ACPM"
        verbose_name_plural = "Control de ACPM"

    def __str__(self):
        return f"{self.get_tipo_display()}: {self.medida or '—'}"


class CertificadoDisposicion(models.Model):
    """
    Gestor documental de DISPOSICIONES FINALES (oct-2026, pedido de Santiago):
    los certificados de disposición final que emiten los gestores, guardados
    en una carpeta por cliente con su fecha. A propósito NO se relacionan con
    las órdenes («ni lo relacionemos a las órdenes ni nada»): es un archivo.
    """
    cliente = models.ForeignKey(Cliente, on_delete=models.PROTECT,
                                related_name='certificados_disposicion')
    fecha = models.DateField(verbose_name="Fecha del certificado")
    # Opcional: si se deja vacío se muestra el nombre del archivo.
    nombre = models.CharField(max_length=150, blank=True)
    archivo = models.FileField(upload_to='disposiciones_finales/')
    subido_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name='+')
    subido_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha', '-subido_en']
        verbose_name = "Certificado de disposición final"
        verbose_name_plural = "Certificados de disposición final"

    def __str__(self):
        return f"{self.titulo} — {self.cliente}"

    @property
    def nombre_archivo(self):
        return os.path.basename(self.archivo.name) if self.archivo else ''

    @property
    def titulo(self):
        """Lo que se muestra: el nombre que se le puso o, si no, el del archivo."""
        return self.nombre or self.nombre_archivo

    @property
    def es_pdf(self):
        return self.nombre_archivo.lower().endswith('.pdf')


# ============================================================
#  VISITAS TÉCNICAS (oct-2026, pedido de la clienta): el formato GC-F-01
#  versión 03. La oficina programa la visita (sección 1) y el ejecutivo
#  comercial llena el resto en campo, desde el celular, con fotos y firmas.
#  La empresa puede ser un cliente registrado o un prospecto que aún no
#  existe en el sistema. La visita queda archivada con su PDF.
# ============================================================

class VisitaTecnica(models.Model):
    # El ciclo (oct-2026): se SOLICITA (programada) → el cliente la APRUEBA
    # desde el enlace de su correo (confirmada) → se levanta en campo → el
    # cliente la FIRMA desde otro enlace (realizada). Si cambia la fecha u
    # hora, vuelve a pendiente (reprogramada) hasta que apruebe de nuevo.
    ESTADO_CHOICES = [
        ('PROGRAMADA', 'Pendiente de aprobación'),
        ('CONFIRMADA', 'Aprobada por el cliente'),
        ('REPROGRAMADA', 'Reprogramada · pendiente de aprobación'),
        ('REALIZADA', 'Realizada'),
        ('CANCELADA', 'Cancelada'),
    ]
    SI_NO_CHOICES = [('SI', 'Sí'), ('NO', 'No')]
    SI_NO_CONFIRMAR_CHOICES = [('SI', 'Sí'), ('NO', 'No'), ('CONFIRMAR', 'Por confirmar')]
    MEDIO_CHOICES = [
        ('CORREO', 'Correo'), ('WHATSAPP', 'WhatsApp'), ('LLAMADA', 'Llamada'), ('OTRO', 'Otro'),
    ]
    EQUIPO_CHOICES = [
        ('MINIVACTOR', 'Minivactor'), ('VACTOR', 'Vactor'), ('SISTEMA_VACIO', 'Sistema de vacío'),
        ('VOLCO', 'Volco'), ('OTRO', 'Otro'),
    ]
    # Lo que el formato pide marcar en la sección 4 (evidencias y documentos).
    EVIDENCIAS = (
        ('ev_registro_autorizado', 'Registro fotográfico autorizado (puntos de intervención).'),
        ('ev_fotos_accesos', 'Fotografías de accesos, equipos, tanques, residuos y área de trabajo.'),
        ('ev_planos', 'Planos, fichas técnicas o información suministrada por el cliente.'),
        ('ev_caracterizaciones', 'Caracterizaciones o análisis existentes.'),
        ('ev_documentos_pendientes', 'Documentos pendientes por recibir.'),
        ('ev_no_verificables', 'Observaciones que no puedan verificarse en la visita.'),
    )
    # La sección 3: las medidas (texto libre con su unidad) y las
    # disponibilidades (Sí / No / Por confirmar).
    MEDIDAS = (
        ('altura_ingreso', 'Altura de ingreso (m)'),
        ('ancho_ingreso', 'Ancho de ingreso (m)'),
        ('restricciones_ingreso', 'Restricciones de ingreso'),
        ('distancia_area', 'Distancia al área de trabajo (m)'),
        ('ubicacion_tanque', 'Ubicación y dimensiones del tanque/pozo/trampa'),
        ('profundidad_succion', 'Profundidad del punto de succión (m)'),
        ('distancia_mangueras', 'Distancia de mangueras requerida (m)'),
    )
    DISPONIBILIDADES = (
        ('disp_agua', 'Disponibilidad de agua'),
        ('disp_energia', 'Disponibilidad de energía'),
        ('espacio_maniobra', 'Espacio para maniobrar y estacionar'),
        ('permisos_induccion', 'Permisos / inducción / documentación'),
        ('espacios_confinados', 'Espacios confinados / trabajo en alturas'),
    )
    # La sección 5: conclusiones y compromisos (texto por renglón del formato).
    CONCLUSIONES = (
        ('alcance_preliminar', 'Alcance preliminar del servicio solicitado'),
        ('actividades_necesarias', 'Actividades que se consideran necesarias'),
        ('info_confirmar_cliente', 'Información que debe confirmar el cliente'),
        ('pendientes_ejecutivo', 'Pendientes del ejecutivo comercial'),
        ('requerimientos_operaciones', 'Requerimientos que debe validar operaciones / SST'),
        ('recomendaciones', 'Recomendaciones y observaciones finales'),
    )
    # La sección 6: validación y entrega interna.
    VALIDACIONES = (
        ('val_constancia', 'Constancia de realización de la visita.'),
        ('val_entrega_operaciones', 'Entrega de información a operaciones.'),
        ('val_pendientes', 'Validación de pendientes antes de cotizar o programar.'),
    )
    PREFIJO = 'VT'

    numero = models.PositiveIntegerField(unique=True, verbose_name="Consecutivo")
    estado = models.CharField(max_length=15, choices=ESTADO_CHOICES, default='PROGRAMADA')
    creada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='visitas_creadas')
    creada_en = models.DateTimeField(auto_now_add=True)
    realizada_en = models.DateTimeField(null=True, blank=True)

    # --- 1. Programación de la visita (la oficina, antes de desplazarse) ---
    fecha_solicitud = models.DateField(default=timezone.localdate, verbose_name="Fecha de solicitud")
    fecha_programada = models.DateField(verbose_name="Fecha programada")
    hora_inicio = models.TimeField(null=True, blank=True, verbose_name="Hora de ingreso")
    ejecutivo = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='visitas_asignadas', verbose_name="Ejecutivo comercial responsable")
    cliente_acepta = models.CharField(
        max_length=2, choices=SI_NO_CHOICES, blank=True, verbose_name="¿El cliente acepta la visita técnica?")
    medio_confirmacion = models.CharField(
        max_length=10, choices=MEDIO_CHOICES, blank=True, verbose_name="Medio de confirmación")
    medio_otro = models.CharField(max_length=100, blank=True, verbose_name="Otro medio")
    # Si la empresa ya es cliente se enlaza; si es un prospecto, se escribe.
    cliente = models.ForeignKey(
        Cliente, on_delete=models.PROTECT, null=True, blank=True, related_name='visitas_tecnicas',
        verbose_name="Cliente registrado")
    empresa = models.CharField(max_length=200, verbose_name="Empresa")
    nit = models.CharField(max_length=50, blank=True, verbose_name="NIT")
    actividad_economica = models.CharField(max_length=200, blank=True, verbose_name="Actividad económica")
    contacto = models.CharField(max_length=200, blank=True, verbose_name="Contacto")
    cargo_contacto = models.CharField(max_length=150, blank=True, verbose_name="Cargo")
    telefonos = models.CharField(max_length=100, blank=True, verbose_name="Teléfono(s)")
    email = models.CharField(max_length=200, blank=True, verbose_name="E-mail")
    direccion = models.CharField(max_length=255, blank=True, verbose_name="Dirección de la visita (exacta)")
    sede_planta = models.CharField(max_length=150, blank=True, verbose_name="Sede / Planta")
    persona_recibe = models.CharField(max_length=200, blank=True, verbose_name="Persona que recibirá al ejecutivo")
    cargo_recibe = models.CharField(max_length=150, blank=True, verbose_name="Cargo")
    telefono_recibe = models.CharField(max_length=100, blank=True, verbose_name="Teléfono de contacto")
    observaciones_ingreso = models.TextField(
        blank=True, verbose_name="Observaciones / Restricciones para el ingreso")

    # --- 3. Condiciones de acceso y operación ---
    altura_ingreso = models.CharField(max_length=50, blank=True)
    ancho_ingreso = models.CharField(max_length=50, blank=True)
    restricciones_ingreso = models.CharField(max_length=255, blank=True)
    distancia_area = models.CharField(max_length=50, blank=True)
    ubicacion_tanque = models.CharField(max_length=255, blank=True)
    profundidad_succion = models.CharField(max_length=50, blank=True)
    distancia_mangueras = models.CharField(max_length=50, blank=True)
    disp_agua = models.CharField(max_length=10, choices=SI_NO_CONFIRMAR_CHOICES, blank=True)
    disp_energia = models.CharField(max_length=10, choices=SI_NO_CONFIRMAR_CHOICES, blank=True)
    espacio_maniobra = models.CharField(max_length=10, choices=SI_NO_CONFIRMAR_CHOICES, blank=True)
    permisos_induccion = models.CharField(max_length=10, choices=SI_NO_CONFIRMAR_CHOICES, blank=True)
    espacios_confinados = models.CharField(max_length=10, choices=SI_NO_CONFIRMAR_CHOICES, blank=True)
    # Varios equipos: se guardan sus códigos separados por coma.
    equipos_requeridos = models.CharField(max_length=100, blank=True, verbose_name="Equipos requeridos")
    equipo_otro = models.CharField(max_length=100, blank=True, verbose_name="Otro equipo")
    personal_epp = models.TextField(blank=True, verbose_name="Personal y EPP / controles especiales")

    # --- 4. Evidencias y documentos (las fotos van en FotoVisita) ---
    ev_registro_autorizado = models.BooleanField(default=False)
    ev_fotos_accesos = models.BooleanField(default=False)
    ev_planos = models.BooleanField(default=False)
    ev_caracterizaciones = models.BooleanField(default=False)
    ev_documentos_pendientes = models.BooleanField(default=False)
    ev_no_verificables = models.BooleanField(default=False)

    # --- 5. Conclusiones y compromisos ---
    alcance_preliminar = models.TextField(blank=True)
    actividades_necesarias = models.TextField(blank=True)
    info_confirmar_cliente = models.TextField(blank=True)
    pendientes_ejecutivo = models.TextField(blank=True)
    requerimientos_operaciones = models.TextField(blank=True)
    fecha_cotizacion = models.DateField(null=True, blank=True, verbose_name="Fecha comprometida para entregar cotización")
    fecha_seguimiento = models.DateField(null=True, blank=True, verbose_name="Fecha de seguimiento comercial")
    recomendaciones = models.TextField(blank=True)
    notas_adicionales = models.TextField(blank=True, verbose_name="Notas adicionales")

    # --- 6. Validación y entrega interna ---
    ejecutivo_realizo = models.CharField(max_length=200, blank=True, verbose_name="Nombre del ejecutivo que realizó la visita")
    representante_cliente = models.CharField(max_length=200, blank=True, verbose_name="Nombre del representante del cliente")
    cargo_representante = models.CharField(max_length=150, blank=True, verbose_name="Cargo del representante del cliente")
    val_constancia = models.BooleanField(default=False)
    val_entrega_operaciones = models.BooleanField(default=False)
    val_pendientes = models.BooleanField(default=False)
    fecha_cierre = models.DateField(null=True, blank=True, verbose_name="Fecha de cierre del registro")

    # --- Firmas ---
    firma_ejecutivo = models.ImageField(upload_to='visitas/firmas/', blank=True, null=True)
    firma_cliente = models.ImageField(upload_to='visitas/firmas/', blank=True, null=True)
    sello_cliente = models.ImageField(upload_to='visitas/sellos/', blank=True, null=True, verbose_name="Sello / logo del cliente")
    entrega_operaciones_nombre = models.CharField(max_length=200, blank=True, verbose_name="Entrega a operaciones · nombre")
    entrega_operaciones_cargo = models.CharField(max_length=150, blank=True, verbose_name="Entrega a operaciones · cargo")
    fecha_entrega_operaciones = models.DateField(null=True, blank=True, verbose_name="Entrega a operaciones · fecha")

    # --- Aprobación del cliente (oct-2026) ---
    # La solicitud le llega por correo con un enlace de un solo uso; al
    # aprobarla queda CONFIRMADA y ahí sí se trabaja en campo.
    token_aprobacion = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    solicitud_enviada_en = models.DateTimeField(null=True, blank=True)
    aprobada_en = models.DateTimeField(null=True, blank=True)
    aprobada_por = models.CharField(max_length=200, blank=True, verbose_name="Quién aprobó por el cliente")
    cargo_aprobo = models.CharField(max_length=150, blank=True)
    comentario_cliente = models.TextField(blank=True, verbose_name="Comentario del cliente a la solicitud")
    # --- Firma del cliente al cerrar: OTRO token, distinto del de aprobación ---
    # Nace solo cuando el ejecutivo termina en campo: el enlace de la solicitud
    # no sirve para firmar, ni el de la firma existe antes de la visita.
    token_firma = models.UUIDField(null=True, blank=True, editable=False, unique=True)
    firmada_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-fecha_programada', '-numero']
        verbose_name = "Visita técnica"
        verbose_name_plural = "Visitas técnicas"

    def __str__(self):
        return f"{self.codigo} · {self.empresa}"

    def save(self, *args, **kwargs):
        # Consecutivo propio: el siguiente al mayor que exista.
        if self.numero is None:
            ultimo = VisitaTecnica.objects.aggregate(m=Max('numero'))['m'] or 0
            self.numero = ultimo + 1
        super().save(*args, **kwargs)

    @property
    def codigo(self):
        return f"{self.PREFIJO}-{self.numero:04d}"

    @property
    def realizada(self):
        return self.estado == 'REALIZADA'

    @property
    def abierta(self):
        """Todavía no terminó: ni realizada ni cancelada."""
        return self.estado not in ('REALIZADA', 'CANCELADA')

    @property
    def aprobada(self):
        return self.estado == 'CONFIRMADA'

    @property
    def pendiente_aprobacion(self):
        return self.estado in ('PROGRAMADA', 'REPROGRAMADA')

    @property
    def en_campo_permitido(self):
        """Solo con la aprobación del cliente se levanta la visita (y se corrige después)."""
        return self.estado in ('CONFIRMADA', 'REALIZADA')

    def reiniciar_aprobacion(self):
        """Cambió la fecha u hora: la aprobación anterior ya no vale y el enlace se renueva."""
        self.token_aprobacion = uuid.uuid4()
        self.aprobada_en = None
        self.aprobada_por = ''
        self.cargo_aprobo = ''
        self.cliente_acepta = ''
        self.solicitud_enviada_en = None

    def asegurar_token_firma(self):
        """El token con el que el cliente firma; se crea la primera vez que se pide."""
        if not self.token_firma:
            self.token_firma = uuid.uuid4()
            self.save(update_fields=['token_firma'])
        return self.token_firma

    def equipos_lista(self):
        """Los equipos marcados, con nombre, para pantalla y PDF."""
        nombres = dict(self.EQUIPO_CHOICES)
        lista = [nombres[c] for c in self.equipos_requeridos.split(',') if c in nombres]
        if 'OTRO' in self.equipos_requeridos.split(',') and self.equipo_otro:
            lista[lista.index('Otro')] = f"Otro: {self.equipo_otro}"
        return lista

    def _filas(self, definicion):
        return [{'campo': campo, 'etiqueta': etiqueta, 'valor': getattr(self, campo)}
                for campo, etiqueta in definicion]

    def medidas(self):
        return self._filas(self.MEDIDAS)

    def disponibilidades(self):
        nombres = dict(self.SI_NO_CONFIRMAR_CHOICES)
        return [{**f, 'texto': nombres.get(f['valor'], '')} for f in self._filas(self.DISPONIBILIDADES)]

    def evidencias(self):
        return self._filas(self.EVIDENCIAS)

    def conclusiones(self):
        return self._filas(self.CONCLUSIONES)

    def validaciones(self):
        return self._filas(self.VALIDACIONES)

    def medio_texto(self):
        if self.medio_confirmacion == 'OTRO':
            return f"Otro: {self.medio_otro}" if self.medio_otro else 'Otro'
        return self.get_medio_confirmacion_display() if self.medio_confirmacion else ''


class ServicioVisita(models.Model):
    """Una fila de la sección 2 del formato: lo que operaciones debe saber del servicio."""
    visita = models.ForeignKey(VisitaTecnica, on_delete=models.CASCADE, related_name='servicios')
    area_proceso = models.CharField(max_length=150, blank=True, verbose_name="Área o proceso")
    servicio_requerido = models.CharField(max_length=200, blank=True, verbose_name="Servicio requerido")
    residuo = models.CharField(max_length=200, blank=True, verbose_name="Residuo (nombre y origen)")
    caracteristicas = models.CharField(max_length=200, blank=True, verbose_name="Características")
    cantidad_estimada = models.CharField(max_length=100, blank=True, verbose_name="Cantidad estimada")
    frecuencia = models.CharField(max_length=100, blank=True, verbose_name="Frecuencia")
    caracterizacion = models.CharField(max_length=150, blank=True, verbose_name="Caracterización")
    destino = models.CharField(max_length=150, blank=True, verbose_name="Destino")
    condiciones_especiales = models.CharField(max_length=200, blank=True, verbose_name="Condiciones especiales")

    class Meta:
        ordering = ['id']
        verbose_name = "Servicio de la visita"
        verbose_name_plural = "Servicios de la visita"

    def __str__(self):
        return f"{self.servicio_requerido or self.residuo or '—'} ({self.visita.codigo})"


class FotoVisita(models.Model):
    """Foto de la visita: accesos, equipos, tanques, residuos o área de trabajo."""
    visita = models.ForeignKey(VisitaTecnica, on_delete=models.CASCADE, related_name='fotos')
    archivo = models.ImageField(upload_to='visitas/fotos/')
    nota = models.CharField(max_length=255, blank=True, help_text="Qué área o equipo muestra")
    subida_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    subida_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['subida_en']
        verbose_name = "Foto de la visita"
        verbose_name_plural = "Fotos de la visita"

    def __str__(self):
        return f"Foto {self.pk} · {self.visita.codigo}"


class AccesosAsesor(models.Model):
    """
    Los accesos por persona de un ASESOR (nov-2026, ver gestion/accesos.py):
    las claves `modulo.accion` que un administrador le marcó en «Gestionar
    accesos». Sin registro, el asesor tiene lo de siempre (accesos.BASE). Solo
    se consulta para el rol Asesores; a los demás roles no les aplica.
    """
    usuario = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='accesos',
        verbose_name="Asesor")
    claves = models.JSONField(default=list, blank=True, verbose_name="Accesos marcados")
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', verbose_name="Último cambio por")
    actualizado_en = models.DateTimeField(auto_now=True, verbose_name="Último cambio")

    class Meta:
        verbose_name = "Accesos de asesor"
        verbose_name_plural = "Accesos de asesores"

    def __str__(self):
        return f"Accesos de {self.usuario.get_full_name() or self.usuario.username}"


class Cotizacion(models.Model):
    """
    Cotizaciones (nov-2026, pedido de Santiago; vistas en gestion/cotizaciones.py):
    el archivo de cada cotización con un CONSECUTIVO automático (COT-0001…)
    que pone el sistema al guardar y que no se repite ni se edita (si se
    borra una, su número no se vuelve a usar). A quién se cotiza se dice de
    DOS formas: un cliente activo del sistema (`cliente`) o, si todavía no es
    cliente, el nombre escrito a mano (`nombre_manual`); ese nombre NO crea
    un cliente. Siempre va uno de los dos, nunca los dos (lo cuida el form).
    """
    PREFIJO = 'COT'

    numero = models.PositiveIntegerField(unique=True, editable=False, verbose_name="Consecutivo")
    fecha = models.DateField(default=timezone.localdate, verbose_name="Fecha de la cotización")
    asunto = models.CharField(max_length=200, verbose_name="Asunto")
    cliente = models.ForeignKey(
        Cliente, on_delete=models.PROTECT, null=True, blank=True, related_name='cotizaciones',
        verbose_name="Cliente")
    nombre_manual = models.CharField(
        max_length=200, blank=True, verbose_name="A quién se cotiza (no es cliente)")
    archivo = models.FileField(upload_to='cotizaciones/', verbose_name="Archivo de la cotización")
    registrada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='cotizaciones_registradas', verbose_name="Registrada por")
    creada_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-numero']
        verbose_name = "Cotización"
        verbose_name_plural = "Cotizaciones"

    def __str__(self):
        return f"{self.codigo} · {self.destinatario}"

    @property
    def codigo(self):
        return f"{self.PREFIJO}-{self.numero:04d}" if self.numero else f"{self.PREFIJO}-?"

    @property
    def destinatario(self):
        """A quién se cotizó: el cliente, o el nombre escrito a mano."""
        return self.cliente.nombre if self.cliente_id else self.nombre_manual

    @property
    def nombre_archivo(self):
        return os.path.basename(self.archivo.name) if self.archivo else ''

    def save(self, *args, **kwargs):
        # El consecutivo lo calcula la app (máximo + 1), no la base. Si dos
        # personas guardan a la vez, la restricción `unique` frena a una y
        # se reintenta con el siguiente número.
        if self.numero is None:
            from django.db import IntegrityError
            for _ in range(5):
                self.numero = (Cotizacion.objects.aggregate(m=Max('numero'))['m'] or 0) + 1
                try:
                    with transaction.atomic():
                        return super().save(*args, **kwargs)
                except IntegrityError:
                    continue
            raise IntegrityError("No se pudo asignar el consecutivo de la cotización.")
        return super().save(*args, **kwargs)


# ============================================================
#  GASTOS (nov-2026, pedido de Santiago; vistas en gestion/gastos.py)
#  Las facturas de compra de SOLMED, con los mismos campos del reporte de
#  facturas recibidas que lleva la oficina (Excel «FACTURAS AGOSTO»), y a qué
#  se carga cada una: un VEHÍCULO del sistema (para ver su utilidad real) o
#  una CATEGORÍA propia (Administrativo, Operacional, Talento humano…).
# ============================================================

class CategoriaGasto(models.Model):
    """
    Un centro de costo que no es un vehículo. Las crea la oficina libremente
    (decisión de Santiago, nov-2026): Administrativo, Operacional, Junio…
    Una archivada ya no se ofrece al registrar, pero sus gastos se conservan.
    """
    nombre = models.CharField(max_length=80, unique=True, verbose_name="Nombre")
    descripcion = models.CharField(max_length=255, blank=True, verbose_name="Para qué es")
    activa = models.BooleanField(default=True, verbose_name="Activa")
    creada_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = "Categoría de gasto"
        verbose_name_plural = "Categorías de gasto"

    def __str__(self):
        return self.nombre


class TipoDocumentoGasto(models.Model):
    """
    Un tipo de documento de compra que no es de los de siempre (nov-2026):
    la clienta pega filas de varias fuentes y a veces trae «Documento
    equivalente POS», «Application response»… Se crean al guardar la tabla en
    lote, confirmándolos. Sus gastos suman como cualquier factura.
    """
    nombre = models.CharField(max_length=120, unique=True, verbose_name="Nombre")
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = "Tipo de documento de gasto"
        verbose_name_plural = "Tipos de documento de gasto"

    def __str__(self):
        return self.nombre


class Gasto(models.Model):
    """
    Un documento de compra (factura, nota débito o nota crédito). Lleva su
    categoría (COSTOS) y/o la placa del vehículo (nov-2026, tabla de la
    clienta). Con placa resta a ese vehículo; sin placa, va a la categoría.
    `nota` es la columna DETALLE.
    Una NOTA CRÉDITO resta: `valor` la devuelve en negativo para las sumas.
    """
    TIPO_CHOICES = [
        ('FACTURA', 'Factura electrónica'),
        ('NOTA_DEBITO', 'Nota débito electrónica'),
        ('NOTA_CREDITO', 'Nota crédito electrónica'),
        ('SOPORTE', 'Documento soporte'),
        ('OTRO', 'Otro documento'),
    ]
    # Forma y medio de pago con los códigos de la DIAN, como vienen en el reporte.
    FORMA_PAGO_CHOICES = [('1', 'Contado'), ('2', 'Crédito')]
    MEDIO_PAGO_CHOICES = [
        ('10', 'Efectivo'),
        ('42', 'Consignación bancaria'),
        ('31', 'Transferencia débito'),
        ('46', 'Transferencia débito interbancaria'),
        ('47', 'Transferencia débito bancaria'),
        ('48', 'Tarjeta crédito'),
        ('49', 'Tarjeta débito'),
        ('1', 'Instrumento no definido'),
        ('ZZZ', 'Otro'),
    ]

    # Los de siempre van con su código (TIPO_CHOICES); los creados por la
    # oficina (TipoDocumentoGasto, nov-2026), con su nombre tal cual.
    tipo_documento = models.CharField(max_length=120, default='FACTURA',
                                      verbose_name="Tipo de documento")
    prefijo = models.CharField(max_length=20, blank=True, verbose_name="Prefijo")
    # Nov-2026: folio, NIT, proveedor y fecha pueden quedar vacíos (a veces aún
    # no se tienen); el gasto queda INCOMPLETO (`faltantes`) hasta completarlo.
    folio = models.CharField(max_length=30, blank=True, verbose_name="Folio")
    divisa = models.CharField(max_length=3, default='COP', verbose_name="Divisa")
    forma_pago = models.CharField(max_length=2, choices=FORMA_PAGO_CHOICES, default='1',
                                  verbose_name="Forma de pago")
    medio_pago = models.CharField(max_length=4, choices=MEDIO_PAGO_CHOICES, default='10',
                                  verbose_name="Medio de pago")
    fecha_emision = models.DateField(null=True, blank=True, verbose_name="Fecha de emisión")
    fecha_recepcion = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de recepción")
    nit_emisor = models.CharField(max_length=20, blank=True, verbose_name="NIT del proveedor")
    nombre_emisor = models.CharField(max_length=200, blank=True, verbose_name="Proveedor")
    total = models.DecimalField(max_digits=14, decimal_places=2, verbose_name="Total")
    # A qué se carga: un vehículo o una categoría (uno de los dos).
    vehiculo = models.ForeignKey('Vehiculo', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='gastos', verbose_name="Vehículo")
    categoria = models.ForeignKey(CategoriaGasto, on_delete=models.PROTECT, null=True, blank=True,
                                  related_name='gastos', verbose_name="Categoría")
    nota = models.CharField(max_length=255, blank=True, verbose_name="Nota")
    # Nov-2026: lo que vino en PLACAS cuando no es un vehículo de la empresa
    # (otra placa, «OFICINA»…). Solo informa: no carga el gasto a nada.
    placa_texto = models.CharField(max_length=60, blank=True, verbose_name="Placa (texto informativo)")
    archivo = models.FileField(upload_to='gastos/', blank=True, null=True, verbose_name="Archivo de la factura")
    registrado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                       blank=True, related_name='gastos_registrados')
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha_emision', '-pk']
        verbose_name = "Gasto"
        verbose_name_plural = "Gastos"
        # Nov-2026 (Santiago): el mismo folio y prefijo del mismo proveedor SÍ
        # se puede repetir. Ya no hay restricción: la tabla en lote avisa los
        # que parecen repetidos y la oficina decide si los guarda.

    def __str__(self):
        return f"{self.documento} · {self.nombre_emisor}"

    @property
    def documento(self):
        if not self.folio:
            return f"{self.prefijo}-sin folio" if self.prefijo else "Sin folio"
        return f"{self.prefijo}-{self.folio}" if self.prefijo else self.folio

    # Lo que puede quedar pendiente al registrar (nov-2026), con su nombre corto.
    CAMPOS_COMPLETAR = (('folio', 'folio'), ('nit_emisor', 'NIT'), ('nombre_emisor', 'proveedor'),
                        ('fecha_emision', 'fecha'))

    @classmethod
    def q_incompletos(cls):
        """Los gastos a los que les falta algo por completar."""
        return (models.Q(folio='') | models.Q(nit_emisor='') | models.Q(nombre_emisor='')
                | models.Q(fecha_emision__isnull=True))

    @property
    def faltantes(self):
        """Lo que le falta por completar, en palabras: ['folio', 'NIT']."""
        return [nombre for campo, nombre in self.CAMPOS_COMPLETAR if not getattr(self, campo)]

    @property
    def centro(self):
        """
        A qué se cargó, como se muestra: la placa y/o la categoría (nov-2026:
        un gasto puede traer las dos; si trae placa, resta a ese vehículo y la
        categoría queda como clasificación).
        """
        partes = [self.vehiculo.placa] if self.vehiculo_id else []
        if self.categoria_id:
            partes.append(self.categoria.nombre)
        return ' · '.join(partes) or 'Sin asignar'

    @property
    def tipo_nombre(self):
        """El tipo como se lee: el de siempre por su código o el creado por la oficina."""
        return dict(self.TIPO_CHOICES).get(self.tipo_documento, self.tipo_documento)

    @property
    def valor(self):
        """Lo que suma en la estadística: la nota crédito resta."""
        return -self.total if self.tipo_documento == 'NOTA_CREDITO' else self.total


class FirmaReglamento(models.Model):
    """
    La constancia de que un trabajador firmó el Reglamento Interno de Trabajo
    (nov-2026, Santiago; Talento humano › Reglamento interno). La planilla en
    papel dejó la FECHA; la firma (`firma`) se recoge después en el sistema,
    con el dedo, y el trabajador recibe su copia firmada por correo. El nombre y el rol se guardan como texto porque la
    planilla viene de la empresa y no todos tienen cuenta; `persona` enlaza
    con su ficha cuando el nombre coincide.
    """
    persona = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='firmas_reglamento', verbose_name="Persona")
    nombre = models.CharField(max_length=160, verbose_name="Nombre")
    rol = models.CharField(max_length=80, blank=True, verbose_name="Rol")
    fecha_firma = models.DateField(null=True, blank=True, verbose_name="Fecha de la firma")
    nota = models.CharField(max_length=200, blank=True, verbose_name="Nota",
                            help_text="Por qué no ha firmado, si aplica.")
    firma = models.ImageField(upload_to='reglamento/firmas/', null=True, blank=True, verbose_name="Firma")
    # Dic-2026: la firma se recoge con el dedo en el celular de la administradora
    # y al trabajador le llega al correo su copia del reglamento con SU firma.
    firma_registrada_en = models.DateTimeField(null=True, blank=True, verbose_name="Firma registrada el")
    firma_registrada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                             blank=True, related_name='+', verbose_name="Firma registrada por")
    correo = models.EmailField(blank=True, verbose_name="Correo de la copia")
    copia_enviada_en = models.DateTimeField(null=True, blank=True, verbose_name="Copia enviada el")
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['nombre']
        verbose_name = "Firma del reglamento interno"
        verbose_name_plural = "Firmas del reglamento interno"

    def __str__(self):
        return f"{self.nombre} · {self.fecha_firma or 'sin firmar'}"


# ============================================================
#  CONTRATISTAS (programación especial, dic-2026)
# ============================================================

class Contratista(models.Model):
    """
    Empresa o persona externa que presta un servicio a un cliente de SOLMED
    (pedido de Santiago, dic-2026). Se elige en la PROGRAMACIÓN ESPECIAL en
    lugar del personal y el vehículo; en el acta sale como «Funcionario»: el
    cliente no debe saber que el servicio lo hizo un contratista. Es una lista
    aparte de los proveedores generales y de los de disposición final.
    """
    razon_social = models.CharField(max_length=200, verbose_name="Nombre o razón social")
    nit = models.CharField(max_length=30, blank=True, verbose_name="NIT / cédula")
    servicios = models.CharField(
        max_length=255, blank=True, verbose_name="Qué servicios presta",
        help_text="Por ejemplo: fumigación, lavado de tanques, mantenimiento de redes.")
    persona_contacto = models.CharField(max_length=200, blank=True, verbose_name="Persona de contacto")
    telefono = models.CharField(max_length=30, blank=True, verbose_name="Teléfono")
    correo = models.EmailField(blank=True, verbose_name="Correo")
    activo = models.BooleanField(
        default=True,
        help_text="Desmárcalo para que ya no salga al programar, sin borrar sus órdenes.")

    class Meta:
        ordering = ['razon_social']
        verbose_name = "Contratista"
        verbose_name_plural = "Contratistas"

    def __str__(self):
        return self.razon_social


class NovedadOrden(models.Model):
    """
    Un cambio de vehículo, conductor o ayudantes hecho a una orden DESPUÉS de
    programada (dic-2026, pedido de la clienta), con su motivo, a quién se le
    avisó y qué instrucciones se le dieron. Es el rastro del cambio: no se
    edita ni se borra. (No es la «Novedad» del plan de trabajo.)
    """
    orden = models.ForeignKey(OrdenServicio, on_delete=models.CASCADE, related_name='novedades_orden')
    registrada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='novedades_orden_registradas')
    fecha = models.DateTimeField(auto_now_add=True)
    motivo = models.TextField()
    # [{'que': 'Conductor', 'antes': 'Juan', 'ahora': 'Pedro'}, ...]
    cambios = models.JSONField(default=list)
    # [{'nombre', 'papel': 'entra'|'sale'|'sigue', 'enviado', 'detalle', 'instrucciones'}, ...]
    avisos = models.JSONField(default=list, blank=True)
    instrucciones_entran = models.TextField(blank=True)
    # El preoperacional que ya había llenado el conductor anterior (o con el
    # vehículo anterior): se archiva aquí en PDF y el nuevo llena el suyo.
    preoperacional_anterior = models.FileField(upload_to='novedades_orden/', blank=True, null=True)

    class Meta:
        ordering = ['-fecha', '-id']
        verbose_name = "Novedad de la orden"
        verbose_name_plural = "Novedades de la orden"

    def __str__(self):
        return f"Novedad de la orden #{self.orden.numero_orden} ({self.fecha:%d/%m/%Y})"


# ============================================================
#  PERMISOS, NOVEDADES Y SOPORTES DEL PERSONAL (dic-2026)
# ============================================================
class AjustesPermisos(models.Model):
    """
    Una sola fila: a qué correos van los avisos del módulo de permisos
    (decisión de Santiago: correos fijos, no por rol) y con cuántos días de
    antelación se pide un permiso programado.
    """
    correos_nomina = models.TextField(
        blank=True, verbose_name="Correos de jefe directo / nómina",
        help_text="Reciben todas las solicitudes y reportes.")
    correos_siso = models.TextField(
        blank=True, verbose_name="Correos del área SISO",
        help_text="Reciben la alerta inmediata de los accidentes laborales.")
    correos_comercial = models.TextField(
        blank=True, verbose_name="Correos del área comercial",
        help_text="Reciben el aviso cuando la persona tenía un servicio programado.")
    dias_antelacion = models.PositiveSmallIntegerField(
        default=3, verbose_name="Días de antelación de un permiso programado")

    class Meta:
        verbose_name = "Ajustes de permisos"
        verbose_name_plural = "Ajustes de permisos"

    def __str__(self):
        return "Ajustes del módulo de permisos"

    @classmethod
    def actuales(cls):
        return cls.objects.order_by('pk').first() or cls.objects.create()

    @staticmethod
    def _lista(texto):
        import re
        return [c for c in re.split(r'[\s,;]+', texto or '') if c]

    def lista(self, area):
        """Los correos de un área ('nomina', 'siso', 'comercial'), ya separados."""
        return self._lista(getattr(self, f'correos_{area}'))


class EnlacePermisos(models.Model):
    """
    El enlace personal, sin contraseña, con el que una persona pide permisos
    y sigue sus solicitudes (los ayudantes y los «Conductor - Ayudante» no
    tienen usuario). Quien tenga el enlace actúa como esa persona: si se
    filtra, la oficina lo cambia y el anterior deja de servir.
    """
    usuario = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='enlace_permisos')
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    enviado_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Enlace personal de permisos"
        verbose_name_plural = "Enlaces personales de permisos"

    def __str__(self):
        return f"Enlace de permisos de {self.usuario.get_full_name() or self.usuario.username}"


class SolicitudPermiso(models.Model):
    """
    Un permiso pedido o una novedad reportada por una persona del equipo.
    Tres caminos: el permiso PROGRAMADO espera aprobación; la URGENCIA y el
    ACCIDENTE laboral se reportan de inmediato, sin aprobación previa, y
    quedan sujetos al soporte posterior. No toca el plan de trabajo ni las
    horas trabajadas (decisión de Santiago: módulos separados).
    """
    MODALIDAD_CHOICES = [
        ('PROGRAMADO', 'Permiso programado'),
        ('URGENCIA', 'Urgencia / calamidad / luto'),
        ('ACCIDENTE', 'Accidente laboral'),
    ]
    TIPO_CHOICES = [
        ('ACCIDENTE_LABORAL', 'Accidente laboral'),
        ('URGENCIA_MEDICA', 'Urgencia médica / EPS'),
        ('CITA_MEDICA', 'Cita médica'),
        ('ESCOLAR', 'Obligaciones escolares (acudiente)'),
        ('LUTO', 'Luto'),
        ('CALAMIDAD', 'Calamidad doméstica'),
        ('CITACION_JUDICIAL', 'Citación judicial / sufragio'),
        ('PERMISO_PERSONAL', 'Permiso personal'),
    ]
    # Qué tipos caben en cada camino.
    TIPOS_POR_MODALIDAD = {
        'PROGRAMADO': ('CITA_MEDICA', 'ESCOLAR', 'CITACION_JUDICIAL', 'PERMISO_PERSONAL'),
        'URGENCIA': ('URGENCIA_MEDICA', 'CALAMIDAD', 'LUTO'),
        'ACCIDENTE': ('ACCIDENTE_LABORAL',),
    }
    ESTADO_CHOICES = [
        ('PENDIENTE', 'Pendiente de aprobación'),
        ('REPORTADO', 'Reportado'),
        ('ACLARACION', 'Devuelto para aclarar'),
        ('APROBADO', 'Aprobado'),
        ('NEGADO', 'Negado'),
        ('CERRADO', 'Cerrado'),
    ]
    CLASIFICACION_CHOICES = [
        ('REMUNERADO', 'Remunerado'),
        ('NO_REMUNERADO', 'No remunerado'),
    ]
    # Lo que se le propone a quien aprueba; la decisión es suya.
    CLASIFICACION_SUGERIDA = {
        'ACCIDENTE_LABORAL': 'REMUNERADO', 'LUTO': 'REMUNERADO', 'CALAMIDAD': 'REMUNERADO',
        'CITACION_JUDICIAL': 'REMUNERADO', 'PERMISO_PERSONAL': 'NO_REMUNERADO',
    }
    ABIERTOS = ('PENDIENTE', 'REPORTADO', 'ACLARACION', 'APROBADO')

    persona = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='solicitudes_permiso')
    modalidad = models.CharField(max_length=12, choices=MODALIDAD_CHOICES)
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    fecha_inicio = models.DateField()
    fecha_fin = models.DateField()
    hora_inicio = models.TimeField(null=True, blank=True)
    hora_fin = models.TimeField(null=True, blank=True)
    observaciones = models.TextField(blank=True)
    # La casilla «estoy programado para un servicio»: avisa a comercial.
    tenia_servicio = models.BooleanField(default=False)
    estado = models.CharField(max_length=12, choices=ESTADO_CHOICES)
    # A qué estado vuelve cuando el trabajador responde una aclaración.
    estado_antes_aclaracion = models.CharField(max_length=12, blank=True)
    clasificacion = models.CharField(max_length=14, choices=CLASIFICACION_CHOICES, blank=True)
    # Se cerró sin soporte válido: nómina valida el descuento del dominical.
    sin_soporte_valido = models.BooleanField(default=False)
    nota_decision = models.TextField(blank=True)
    decidida_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='permisos_decididos')
    decidida_en = models.DateTimeField(null=True, blank=True)
    # Vacío = la registró la propia persona (con su usuario o con su enlace).
    registrada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='permisos_registrados')
    creada = models.DateTimeField(auto_now_add=True)

    # Gestión SISO del accidente laboral.
    furat_radicado = models.CharField(max_length=60, blank=True, verbose_name="N.º de radicado del FURAT")
    indicaciones_siso = models.TextField(blank=True, verbose_name="Indicaciones al trabajador")
    indicaciones_enviadas_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-creada', '-id']
        verbose_name = "Solicitud de permiso"
        verbose_name_plural = "Solicitudes de permiso"

    def __str__(self):
        return f"{self.get_tipo_display()} — {self.persona_nombre} ({self.fecha_inicio:%d/%m/%Y})"

    @property
    def persona_nombre(self):
        return self.persona.get_full_name() or self.persona.username

    @property
    def abierta(self):
        return self.estado in self.ABIERTOS

    @property
    def es_accidente(self):
        return self.modalidad == 'ACCIDENTE'

    @property
    def requiere_aprobacion(self):
        return self.modalidad == 'PROGRAMADO'

    @property
    def dias(self):
        return (self.fecha_fin - self.fecha_inicio).days + 1

    @property
    def duracion(self):
        """«4 horas», «1 h 30 min», «1 día» o «3 días», para leer de un vistazo."""
        if self.dias == 1 and self.hora_inicio and self.hora_fin:
            minutos = ((self.hora_fin.hour * 60 + self.hora_fin.minute)
                       - (self.hora_inicio.hour * 60 + self.hora_inicio.minute))
            if minutos > 0:
                horas, resto = divmod(minutos, 60)
                if not resto:
                    return f"{horas} hora{'s' if horas != 1 else ''}"
                return f"{horas} h {resto} min" if horas else f"{resto} min"
        return f"{self.dias} día{'s' if self.dias != 1 else ''}"

    @property
    def cuando(self):
        """«17/12/2026 · 09:00 a 13:00» o «17/12/2026 al 18/12/2026»."""
        if self.dias == 1:
            texto = f"{self.fecha_inicio:%d/%m/%Y}"
            if self.hora_inicio and self.hora_fin:
                texto += f" · {self.hora_inicio:%H:%M} a {self.hora_fin:%H:%M}"
            return texto
        return f"{self.fecha_inicio:%d/%m/%Y} al {self.fecha_fin:%d/%m/%Y}"

    @property
    def clasificacion_sugerida(self):
        return self.clasificacion or self.CLASIFICACION_SUGERIDA.get(self.tipo, '')

    def soportes_de(self, momento):
        return [s for s in self.soportes.all() if s.momento == momento]

    @property
    def soportes_antes(self):
        return self.soportes_de('ANTES')

    @property
    def soportes_despues(self):
        return self.soportes_de('DESPUES')

    def anotar(self, texto, usuario=None, autor='', interno=False):
        """Deja un paso en el historial del caso. `interno` = el trabajador no lo ve."""
        if not autor:
            autor = (usuario.get_full_name() or usuario.username) if usuario else 'Sistema'
        return EventoPermiso.objects.create(solicitud=self, usuario=usuario, autor=autor,
                                            texto=texto, interno=interno)


class SoportePermiso(models.Model):
    """Un archivo del caso: el soporte de ANTES (permiso programado) o el de DESPUÉS / foto de evidencia."""
    MOMENTO_CHOICES = [('ANTES', 'Soporte antes'), ('DESPUES', 'Soporte después / evidencia')]
    EXTENSIONES = ('.pdf', '.jpg', '.jpeg', '.png', '.webp')
    PESO_MAXIMO = 5 * 1024 * 1024

    solicitud = models.ForeignKey(SolicitudPermiso, on_delete=models.CASCADE, related_name='soportes')
    momento = models.CharField(max_length=8, choices=MOMENTO_CHOICES)
    archivo = models.FileField(upload_to='permisos/%Y/%m/')
    nombre = models.CharField(max_length=160)
    subido_por = models.CharField(max_length=160)
    subido_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['subido_en', 'id']
        verbose_name = "Soporte de permiso"
        verbose_name_plural = "Soportes de permisos"

    def __str__(self):
        return f"{self.nombre} ({self.get_momento_display()})"

    @property
    def es_imagen(self):
        return os.path.splitext(self.nombre)[1].lower() != '.pdf'


class EventoPermiso(models.Model):
    """Un paso del historial de una solicitud: quién hizo qué y cuándo. No se edita."""
    solicitud = models.ForeignKey(SolicitudPermiso, on_delete=models.CASCADE, related_name='eventos')
    fecha = models.DateTimeField(auto_now_add=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='eventos_permiso')
    autor = models.CharField(max_length=160)
    texto = models.TextField()
    # Los avisos a las áreas (con sus correos) son de la oficina: el
    # trabajador no los ve en su historial.
    interno = models.BooleanField(default=False)

    class Meta:
        ordering = ['fecha', 'id']
        verbose_name = "Evento de permiso"
        verbose_name_plural = "Eventos de permisos"

    def __str__(self):
        return f"{self.fecha:%d/%m/%Y %H:%M} · {self.texto[:60]}"
