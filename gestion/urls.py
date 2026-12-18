# gestion/urls.py
from django.urls import path
from django.views.generic import RedirectView

from . import (aprobacion, cotizaciones, especiales, gastos, gerencia, novedades_orden, permisos,
               reglamento, views, visitas)

app_name = 'gestion'

urlpatterns = [
    # La nueva URL del dashboard será la raíz
    path('', views.DashboardView.as_view(), name='dashboard'),
    
    # Las URLs de las órdenes ahora tendrán un prefijo
    path('ordenes/', views.ListaOrdenesView.as_view(), name='lista_ordenes'),
    path('ordenes/servicios-realizados.xlsx', views.ServiciosRealizadosExcelView.as_view(),
         name='servicios_realizados_excel'),
    path('ordenes/historica/', views.OrdenHistoricaView.as_view(), name='orden_historica'),
    # Las órdenes NO se crean a mano: siempre nacen de una programación
    # (por eso no hay ruta 'ordenes/nueva/'). Aquí solo se ven y se editan.
    path('ordenes/<int:pk>/', views.OrdenServicioDetailView.as_view(), name='detalle_orden'),
    path('ordenes/<int:pk>/editar/', views.ActualizarOrdenView.as_view(), name='actualizar_orden'),
    path('ordenes/<int:pk>/numero/', views.CambiarNumeroOrdenView.as_view(), name='cambiar_numero_orden'),
    path('recorrido/<int:pk>/editar/', views.EditarRecorridoView.as_view(), name='editar_recorrido'),
    path('recorrido/<int:pk>/eliminar/', views.EliminarRecorridoView.as_view(), name='eliminar_recorrido'),
    path('recorrido/<int:pk>/formato/', views.ActaFormatoView.as_view(), name='acta_formato'),
    path('recorrido/<int:pk>/acta-pdf/', views.ActaPDFView.as_view(), name='acta_pdf'),
    path('recorrido/<int:pk>/firmar/', views.GenerarManifiestoView.as_view(), name='firmar_manifiesto'),
    path('recorrido/<int:pk>/firmar/<str:step>/', views.GenerarManifiestoView.as_view(), name='firmar_manifiesto_step'),

    # --- Encuesta + firma del cliente vía QR ---
    path('recorrido/<int:pk>/qr/', views.ManifiestoQRView.as_view(), name='manifiesto_qr'),
    path('api/manifiesto/<int:pk>/estado/', views.manifiesto_estado_json, name='manifiesto_estado'),

    # --- Encuesta de cierre del conductor (PESV + ambiental) ---
    path('recorrido/<int:pk>/encuesta-conductor/', views.EncuestaConductorView.as_view(), name='encuesta_conductor'),
    path('recorrido/<int:pk>/encuesta-pdf/', views.EncuestaConductorPDFView.as_view(), name='encuesta_conductor_pdf'),
    # --- Preoperacional del vehículo (PESV): lo llena el conductor antes de salir ---
    path('recorrido/<int:pk>/preoperacional/', views.PreoperacionalView.as_view(), name='preoperacional'),
    # Anular la firma y la encuesta del cliente (se le envió el enlace equivocado, oct-2026).
    path('recorrido/<int:pk>/anular-firma/', views.AnularFirmaActaView.as_view(), name='anular_firma_acta'),
    path('recorrido/<int:pk>/preoperacional-pdf/', views.PreoperacionalPDFView.as_view(), name='preoperacional_pdf'),
    # --- Viajes de disposición agendados (oct-2026): preoperacional, portal del conductor y enlace del ayudante ---
    path('disposicion/<int:pk>/preoperacional/', views.PreoperacionalViajeView.as_view(), name='preoperacional_viaje'),
    path('disposicion/<int:pk>/preoperacional-pdf/', views.PreoperacionalViajePDFView.as_view(), name='preoperacional_viaje_pdf'),
    path('conductor/disposicion/<int:pk>/', views.ViajeConductorView.as_view(), name='viaje_conductor'),
    path('ayudante/disposicion/<uuid:token>/', views.AccesoAyudanteViajeView.as_view(), name='acceso_ayudante_viaje'),
    # --- Visitas técnicas (formato GC-F-01 v03): la oficina programa, el ejecutivo llena en campo ---
    # Cotizaciones (nov-2026): consecutivo automático, archivo, cliente o nombre a mano.
    path('cotizaciones/', cotizaciones.ListaCotizacionesView.as_view(), name='lista_cotizaciones'),
    path('cotizaciones/nueva/', cotizaciones.CrearCotizacionView.as_view(), name='crear_cotizacion'),
    path('cotizaciones/<int:pk>/editar/', cotizaciones.EditarCotizacionView.as_view(), name='editar_cotizacion'),
    path('cotizaciones/<int:pk>/eliminar/', cotizaciones.EliminarCotizacionView.as_view(), name='eliminar_cotizacion'),
    path('visitas/', visitas.ListaVisitasView.as_view(), name='lista_visitas'),
    path('visitas/nueva/', visitas.ProgramarVisitaView.as_view(), name='crear_visita'),
    path('visitas/<int:pk>/', visitas.DetalleVisitaView.as_view(), name='detalle_visita'),
    path('visitas/<int:pk>/programacion/', visitas.ProgramarVisitaView.as_view(), name='editar_visita'),
    path('visitas/<int:pk>/campo/', visitas.CampoVisitaView.as_view(), name='campo_visita'),
    path('visitas/<int:pk>/estado/', visitas.CambiarEstadoVisitaView.as_view(), name='estado_visita'),
    path('visitas/<int:pk>/fotos/<int:foto_pk>/eliminar/', visitas.EliminarFotoVisitaView.as_view(), name='eliminar_foto_visita'),
    path('visitas/<int:pk>/pdf/', visitas.VisitaPDFView.as_view(), name='visita_pdf'),
    path('visitas/<int:pk>/reenviar-solicitud/', visitas.ReenviarSolicitudVisitaView.as_view(), name='reenviar_solicitud_visita'),
    path('visitas/<int:pk>/firma/', visitas.FirmaVisitaView.as_view(), name='firma_visita'),
    path('visitas/<int:pk>/firma/estado.json', visitas.EstadoFirmaVisitaView.as_view(), name='estado_firma_visita'),
    # Las páginas del CLIENTE (sin usuario): aprobar la solicitud y firmar la
    # visita, cada una con su propio token de un solo uso.
    path('visita/aprobar/<uuid:token>/', visitas.AprobarVisitaPublicaView.as_view(), name='aprobar_visita'),
    path('visita/firmar/<uuid:token>/', visitas.FirmarVisitaPublicaView.as_view(), name='firmar_visita'),
    # --- Carpeta del PESV: preoperacionales y encuestas de cierre, mes a mes (SISO y gestión) ---
    path('pesv/', views.CarpetaPESVView.as_view(), name='pesv'),
    path('pesv/excel/', views.CarpetaPESVExcelView.as_view(), name='pesv_excel'),
    # Página pública (sin login) que abre el cliente al escanear el QR.
    path('manifiesto-cliente/<uuid:token>/', views.EncuestaPublicaView.as_view(), name='encuesta_publica'),

    # --- Acceso del ayudante por token (sin usuario ni contraseña) ---
    # Ve su servicio y sube las fotos que le exigen sus novedades.
    path('ayudante/<uuid:token>/', views.AccesoAyudanteView.as_view(), name='acceso_ayudante'),

    # Aquí añadiremos las URLs para Clientes y Vehículos más adelante

    path('vehiculos/', views.ListaVehiculosView.as_view(), name='lista_vehiculos'),
    path('vehiculos/<int:pk>/', views.VehiculoDetailView.as_view(), name='detalle_vehiculo'),
    path('vehiculos/nuevo/', views.CrearVehiculoView.as_view(), name='crear_vehiculo'),
    path('vehiculos/<int:pk>/editar/', views.ActualizarVehiculoView.as_view(), name='actualizar_vehiculo'),
    path('vehiculos/<int:pk>/eliminar/', views.EliminarVehiculoView.as_view(), name='eliminar_vehiculo'),
    # --- Filtros y aceites (mantenimiento del vehículo) ---
    path('vehiculos/<int:pk>/filtros-aceites/', views.RegistrarFiltroAceiteView.as_view(), name='registrar_filtro_aceite'),
    path('filtro-aceite/<int:pk>/eliminar/', views.EliminarFiltroAceiteView.as_view(), name='eliminar_filtro_aceite'),

    # --- AÑADIR ESTAS LÍNEAS PARA CLIENTES ---
    path('clientes/', views.ListaClientesView.as_view(), name='lista_clientes'),
    path('clientes/nuevo/', views.CrearClienteView.as_view(), name='crear_cliente'),
    path('clientes/<int:pk>/', views.FichaClienteView.as_view(), name='ficha_cliente'),
    path('clientes/<int:pk>/editar/', views.ActualizarClienteView.as_view(), name='actualizar_cliente'),
    path('clientes/<int:pk>/historico/', views.HistoricoClienteView.as_view(), name='historico_cliente'),
    # Borrado de registros nuevos (sin uso). Solo administradores.
    path('clientes/<int:pk>/eliminar/', views.EliminarClienteView.as_view(), name='eliminar_cliente'),

    path('usuarios/', views.ListaUsuariosView.as_view(), name='lista_usuarios'),
    path('usuarios/nuevo/', views.CrearUsuarioView.as_view(), name='crear_usuario'),
    path('usuarios/<int:pk>/editar/', views.ActualizarUsuarioView.as_view(), name='actualizar_usuario'),

    path('api/calendario/', views.feed_calendario, name='feed_calendario'),
    path('calendario/', views.CalendarioView.as_view(), name='calendario'),

    # Tablero de gerencia (nov-2026): reemplaza a «Reportes». La URL vieja lleva aquí.
    # Gastos (nov-2026): facturas de compra cargadas a un vehículo o a una categoría, y la utilidad.
    path('gastos/', gastos.GastosView.as_view(), name='gastos'),
    path('gastos/nuevo/', gastos.GastosLoteView.as_view(), name='crear_gasto'),   # en lote (nov-2026)
    path('gastos/<int:pk>/editar/', gastos.GastoFormView.as_view(), name='editar_gasto'),
    path('gastos/<int:pk>/eliminar/', gastos.EliminarGastoView.as_view(), name='eliminar_gasto'),
    path('gastos/eliminar-lote/', gastos.EliminarGastosLoteView.as_view(), name='eliminar_gastos_lote'),
    path('gastos/categorias/', gastos.CategoriasGastoView.as_view(), name='categorias_gasto'),
    path('gastos/utilidad/', gastos.UtilidadView.as_view(), name='utilidad'),
    path('gerencia/', gerencia.GerenciaView.as_view(), name='gerencia'),
    path('gerencia/informe.pdf', gerencia.GerenciaPDFView.as_view(), name='gerencia_pdf'),
    path('reportes/', RedirectView.as_view(pattern_name='gestion:gerencia', permanent=False), name='reportes'),

    # --- Documentación interna de SOLMED ---
    path('documentacion/', views.DocumentacionSolmedView.as_view(), name='documentacion'),
    path('documentacion/<int:pk>/eliminar/', views.EliminarDocumentoInternoView.as_view(), name='eliminar_documento_interno'),

    # --- Proveedores de disposición final (Dispositor) y su expediente ---
    # Otros proveedores (bienes y servicios), con contactos, banco y expediente.
    # Van ANTES que 'proveedores/<int:pk>/' solo por orden de lectura: el
    # segmento 'generales' no choca con el <int:pk> de los dispositores.
    path('proveedores/generales/', views.ListaProveedoresView.as_view(), name='lista_proveedores'),
    # Contratistas que prestan servicios por SOLMED (programación especial).
    path('proveedores/contratistas/', especiales.ListaContratistasView.as_view(), name='lista_contratistas'),
    path('proveedores/contratistas/nuevo/', especiales.CrearContratistaView.as_view(), name='crear_contratista'),
    path('proveedores/contratistas/<int:pk>/editar/', especiales.ActualizarContratistaView.as_view(), name='actualizar_contratista'),
    path('proveedores/contratistas/<int:pk>/eliminar/', especiales.EliminarContratistaView.as_view(), name='eliminar_contratista'),
    path('proveedores/generales/nuevo/', views.CrearProveedorView.as_view(), name='crear_proveedor'),
    path('proveedores/generales/<int:pk>/', views.FichaProveedorView.as_view(), name='ficha_proveedor'),
    path('proveedores/generales/<int:pk>/editar/', views.ActualizarProveedorView.as_view(), name='actualizar_proveedor'),
    path('proveedores/generales/<int:pk>/eliminar/', views.EliminarProveedorView.as_view(), name='eliminar_proveedor'),
    path('documento-proveedor/<int:pk>/eliminar/', views.EliminarDocumentoProveedorView.as_view(), name='eliminar_documento_proveedor'),

    path('proveedores/', views.ListaDispositoresView.as_view(), name='lista_dispositores'),
    path('proveedores/nuevo/', views.CrearDispositorView.as_view(), name='crear_dispositor'),
    path('proveedores/<int:pk>/', views.FichaDispositorView.as_view(), name='ficha_dispositor'),
    path('proveedores/<int:pk>/editar/', views.ActualizarDispositorView.as_view(), name='actualizar_dispositor'),
    path('proveedores/<int:pk>/eliminar/', views.EliminarDispositorView.as_view(), name='eliminar_dispositor'),
    path('documento-dispositor/<int:pk>/eliminar/', views.EliminarDocumentoDispositorView.as_view(), name='eliminar_documento_dispositor'),

    path('dashboard-conductor/', views.DashboardConductorView.as_view(), name='dashboard_conductor'),
    path('dashboard/redirect/', views.dashboard_redirect_view, name='dashboard_redirect'),
    # Cuentas que existen solo por su expediente: entran, pero no operan.
    path('sin-acceso/', views.SinAccesoView.as_view(), name='sin_acceso'),
    path('mis-recorridos/', views.MisRecorridosView.as_view(), name='mis_recorridos'),
    path('conductor/orden/<int:pk>/', views.OrdenConductorDetailView.as_view(), name='detalle_orden_conductor'),
    path('planificacion/', views.PlanificacionView.as_view(), name='planificacion'),

    path('ordenes/<int:orden_pk>/registrar-pago/', views.RegistrarPagoView.as_view(), name='registrar_pago'),
    # Conciliación de "Transporte - Cantidad" (el asesor la hace durante el mes).
    path('ordenes/<int:pk>/conciliar/', views.ConciliarOrdenView.as_view(), name='conciliar_orden'),
    path('ordenes/conciliaciones/', views.ConciliacionesView.as_view(), name='conciliaciones'),
    # Básculas: módulo propio para subir los tiquetes de pesaje (sep-2026).
    path('basculas/', views.BasculasView.as_view(), name='basculas'),
    path('basculas/<int:pk>/', views.SubirBasculaView.as_view(), name='subir_bascula'),
    # Certificados de disposición: gestor documental, una carpeta por cliente (oct-2026).
    path('certificados-disposicion/', views.DisposicionesFinalesView.as_view(), name='disposiciones_finales'),
    path('certificados-disposicion/<int:pk>/', views.CarpetaDisposicionView.as_view(), name='carpeta_disposicion'),
    path('certificados-disposicion/enviar/', views.EnviarCertificadosView.as_view(), name='enviar_certificados'),
    path('certificados-disposicion/enviar/datos/', views.DatosEnvioCertificadosView.as_view(), name='datos_envio_certificados'),
    path('certificados-disposicion/certificado/<int:pk>/eliminar/', views.EliminarCertificadoDisposicionView.as_view(),
         name='eliminar_certificado_disposicion'),
    # Facturación interna (solo administradores).
    path('facturacion/', views.ListaFacturasView.as_view(), name='lista_facturas'),
    path('facturacion/por-preliquidar/', views.OrdenesPorPreliquidarView.as_view(), name='ordenes_por_preliquidar'),
    path('facturacion/nueva/', views.FacturaFormView.as_view(), name='crear_factura'),
    path('facturacion/previa/', views.FacturaPreviaView.as_view(), name='previa_factura'),
    path('facturacion/<int:pk>/', views.DetalleFacturaView.as_view(), name='detalle_factura'),
    path('facturacion/<int:pk>/editar/', views.FacturaFormView.as_view(), name='editar_factura'),
    path('facturacion/<int:pk>/pdf/', views.FacturaPDFView.as_view(), name='factura_pdf'),
    path('facturacion/<int:pk>/excel/', views.FacturaExcelView.as_view(), name='factura_excel'),
    # El enlace del cliente para aprobar la preliquidación (nov-2026), sin usuario.
    path('facturacion/revision/<uuid:token>/', aprobacion.RevisionClienteView.as_view(), name='revision_cliente'),
    path('facturacion/revision/<uuid:token>/<str:clave>/', aprobacion.RevisionArchivoView.as_view(),
         name='revision_archivo'),

    # --- Módulo de Programación (paso previo a la orden) ---
    path('programaciones/', views.ListaProgramacionesView.as_view(), name='lista_programaciones'),
    path('programaciones/nueva/', views.CrearProgramacionView.as_view(), name='crear_programacion'),
    # Programación especial (dic-2026): el servicio lo presta un contratista.
    path('programaciones/especial/nueva/', views.CrearProgramacionEspecialView.as_view(), name='crear_especial'),
    # Tablero: el tiempo laborado de cada persona en el mes, semanal vs. dominical (oct-2026).
    path('tablero/tiempo-laborado/', views.TiempoLaboradoView.as_view(), name='tiempo_laborado'),
    path('programaciones/<int:pk>/editar/', views.ActualizarProgramacionView.as_view(), name='actualizar_programacion'),
    path('programaciones/<int:pk>/convertir/', views.ConvertirProgramacionView.as_view(), name='convertir_programacion'),
    path('programaciones/<int:pk>/cancelar/', views.CancelarProgramacionView.as_view(), name='cancelar_programacion'),
    # Catálogos que se administran desde los popups de la programación
    # (crear/eliminar por AJAX, sin salir del formulario).
    path('basculas/crear/', views.CrearBasculaView.as_view(), name='crear_bascula'),
    # Puntos de registro fotográfico del cliente, creados desde la programación (oct-2026).
    path('puntos-registro/crear/', views.CrearPuntoRegistroView.as_view(), name='crear_punto_registro'),
    path('puntos-registro/<int:pk>/quitar/', views.QuitarPuntoRegistroView.as_view(), name='quitar_punto_registro'),
    path('bascula/<int:pk>/eliminar/', views.EliminarBasculaView.as_view(), name='eliminar_bascula'),
    path('sitios-inicio/crear/', views.CrearSitioInicioView.as_view(), name='crear_sitio_inicio'),
    path('sitio-inicio/<int:pk>/eliminar/', views.EliminarSitioInicioView.as_view(), name='eliminar_sitio_inicio'),
    path('residuos/crear/', views.CrearTipoResiduoView.as_view(), name='crear_tipo_residuo'),
    path('residuo/<int:pk>/eliminar/', views.EliminarTipoResiduoView.as_view(), name='eliminar_tipo_residuo'),

    # --- Centro de correos (envío de documentación sin depender de la programación) ---
    path('correos/', views.ListaEnviosCorreoView.as_view(), name='centro_correos'),
    path('correos/nuevo/', views.CrearEnvioCorreoView.as_view(), name='crear_envio_correo'),
    path('correos/buscar/', views.BuscarDocsCorreoView.as_view(), name='buscar_docs_correo'),
    path('correos/peso/', views.PesoAdjuntosCorreoView.as_view(), name='peso_adjuntos_correo'),
    path('correos/actas/', views.ActasFirmadasCorreoView.as_view(), name='actas_firmadas_correo'),
    path('correos/certificados/', views.CertificadosCorreoView.as_view(), name='certificados_correo'),
    path('correos/<int:pk>/', views.DetalleEnvioCorreoView.as_view(), name='detalle_envio_correo'),

    # --- Módulo Personal (personas: cuenta + datos + expediente) ---
    path('disposiciones/', views.TrazabilidadDisposicionesView.as_view(), name='trazabilidad_disposiciones'),
    path('disposiciones/excel/', views.TrazabilidadDisposicionesExcelView.as_view(), name='trazabilidad_disposiciones_excel'),
    # Historial: todo lo ya dispuesto, para revisarlo y corregirlo (solo administradores, oct-2026).
    path('disposiciones/historial/', views.HistorialDisposicionesView.as_view(), name='historial_disposiciones'),
    # Las agendadas en una tabla, para confirmarlas con los tiempos de cada uno (oct-2026).
    path('disposiciones/agendadas/', views.DisposicionesAgendadasView.as_view(), name='disposiciones_agendadas'),
    # Talento humano › Reglamento interno (nov-2026)
    path('talento-humano/reglamento/', reglamento.ReglamentoInternoView.as_view(), name='reglamento_interno'),
    path('talento-humano/reglamento/pdf/', reglamento.ReglamentoInternoPDFView.as_view(), name='reglamento_interno_pdf'),
    path('talento-humano/reglamento/firmar/<int:pk>/', reglamento.FirmarReglamentoView.as_view(), name='firmar_reglamento'),
    path('talento-humano/reglamento/copia/<int:pk>/', reglamento.CopiaFirmadaReglamentoView.as_view(), name='copia_reglamento_firmado'),
    path('personal/', views.ListaPersonalView.as_view(), name='lista_personal'),
    path('personal/nueva/', views.CrearPersonaView.as_view(), name='crear_persona'),
    path('personal/<int:pk>/', views.FichaPersonaView.as_view(), name='ficha_persona'),
    # Las fotos de todos los ayudantes por día, sin abrir cada orden (oct-2026).
    path('fotos-ayudantes/', views.FotosAyudantesView.as_view(), name='fotos_ayudantes'),
    path('fotos-servicios/', views.FotosServiciosView.as_view(), name='fotos_servicios'),
    path('personal/<int:pk>/centro/', views.CentroControlPersonaView.as_view(), name='centro_control_persona'),
    path('personal/<int:pk>/centro/pdf/', views.CentroControlPDFView.as_view(), name='centro_control_pdf'),
    path('personal/<int:pk>/centro/excel/', views.CentroControlExcelView.as_view(), name='centro_control_excel'),
    path('personal/<int:pk>/cuenta/', views.EditarCuentaPersonaView.as_view(), name='editar_cuenta_persona'),
    path('personal/<int:pk>/seguridad-social/', views.HistorialSeguridadSocialView.as_view(), name='historial_seguridad_social'),
    path('personal/<int:pk>/password/', views.CambiarPasswordPersonaView.as_view(), name='cambiar_password_persona'),
    path('personal/<int:pk>/estado/', views.CambiarEstadoPersonaView.as_view(), name='cambiar_estado_persona'),
    path('personal/<int:pk>/fecha-retiro/', views.CambiarFechaRetiroView.as_view(), name='cambiar_fecha_retiro'),
    # Las casillas de lo que un ASESOR puede hacer (nov-2026, ver gestion/accesos.py).
    path('personal/<int:pk>/accesos/', views.GestionarAccesosView.as_view(), name='accesos_persona'),
    path('personal/<int:pk>/eliminar/', views.EliminarPersonaView.as_view(), name='eliminar_persona'),
    # Novedad de la orden (dic-2026): cambio de vehículo, conductor o ayudantes con aviso al personal.
    path('ordenes/<int:pk>/novedad/', novedades_orden.RegistrarNovedadOrdenView.as_view(), name='registrar_novedad_orden'),

    # Permisos, novedades y soportes del personal (dic-2026).
    path('talento-humano/permisos/', permisos.BandejaPermisosView.as_view(), name='permisos'),
    path('talento-humano/permisos/registrar/', permisos.RegistrarPermisoView.as_view(), name='permiso_registrar'),
    path('talento-humano/permisos/ajustes/', permisos.AjustesPermisosView.as_view(), name='permisos_ajustes'),
    path('talento-humano/permisos/soporte/<int:pk>/', permisos.SoportePermisoView.as_view(), name='permiso_soporte'),
    path('talento-humano/permisos/<int:pk>/', permisos.DetallePermisoView.as_view(), name='permiso_detalle'),
    # Lo que ve cada trabajador con su usuario...
    path('mis-permisos/', permisos.MisPermisosView.as_view(), name='mis_permisos'),
    path('mis-permisos/nueva/', permisos.NuevoPermisoView.as_view(), name='mi_permiso_nuevo'),
    path('mis-permisos/soporte/<int:pk>/', permisos.MiSoporteView.as_view(), name='mi_soporte'),
    path('mis-permisos/<int:pk>/', permisos.MiPermisoView.as_view(), name='mi_permiso'),
    # ...y lo mismo con el enlace personal, sin contraseña.
    path('permisos/enlace/<uuid:token>/', permisos.MisPermisosView.as_view(), name='enlace_mis_permisos'),
    path('permisos/enlace/<uuid:token>/nueva/', permisos.NuevoPermisoView.as_view(), name='enlace_mi_permiso_nuevo'),
    path('permisos/enlace/<uuid:token>/soporte/<int:pk>/', permisos.MiSoporteView.as_view(), name='enlace_mi_soporte'),
    path('permisos/enlace/<uuid:token>/<int:pk>/', permisos.MiPermisoView.as_view(), name='enlace_mi_permiso'),
    path('documento-personal/<int:pk>/eliminar/', views.EliminarDocumentoPersonalView.as_view(), name='eliminar_documento_personal'),
    path('documento-personal/<int:pk>/vigencia/', views.ActualizarVigenciaDocumentoView.as_view(), name='vigencia_documento_personal'),

]