"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.urls import path
from django.conf import settings
from django.conf.urls.static import static
from backend_coffee_api.views import instalacion
from backend_coffee_api.views import auth
from backend_coffee_api.views import usuarios
from backend_coffee_api.views import categorias
from backend_coffee_api.views import productos
from backend_coffee_api.views import menu
from backend_coffee_api.views import caja
from backend_coffee_api.views import pedidos
from backend_coffee_api.views import cocina
from backend_coffee_api.views import entregas
from backend_coffee_api.views import stats
from backend_coffee_api.views import personalizacion
from backend_coffee_api.views import inventario
from backend_coffee_api.views import compras
from backend_coffee_api.views.pedidos import CancelacionesPedidoView, SolicitarCancelacionPedidoView, ResolverCancelacionPedidoView
from backend_coffee_api.views.inventario import ReasignacionesInventarioView, ReasignarInventarioPedidoView
from backend_coffee_api.views.cocina import IncidenciasPreparacionView, ReportarIncidenciaPreparacionView, ResolverIncidenciaPreparacionView, RepeticionesPreparacionView, ActualizarRepeticionPreparacionView, ReportarIncidenciaRepeticionView

urlpatterns = [
    # Configuración inicial
    path('api/instalacion/estado/', instalacion.EstadoInstalacionView.as_view()),
    path('api/instalacion/admin/', instalacion.RegistrarAdminInicialView.as_view()),

    # Autenticación
    path('api/token/', auth.CustomAuthToken.as_view()),
    path('api/usuario/', auth.UsuarioActual.as_view()),
    path('api/logout/', auth.Logout.as_view()),

    # Administración del personal
    path('api/usuarios/', usuarios.UsuariosView.as_view()),
    path('api/usuarios/<int:id>/', usuarios.UsuarioDetalleView.as_view()),

    # Categorías
    path('api/categorias/', categorias.CategoriasView.as_view()),
    path('api/categorias/<int:id>/', categorias.CategoriaDetalleView.as_view()),

    # Productos
    path('api/productos/', productos.ProductosView.as_view()),
    path('api/productos/<int:id>/', productos.ProductoDetalleView.as_view()),

    # Menú público
    path('api/menu/', menu.MenuPublicoView.as_view()),


    # Caja
    path('api/caja/abrir/', caja.AbrirCajaView.as_view()),
    path('api/caja/turno/', caja.TurnoActivoView.as_view()),
    path('api/caja/resumen/', caja.CajaResumenView.as_view()),
    path('api/caja/movimientos/', caja.MovimientosCajaView.as_view()),
    path('api/caja/cerrar/', caja.CerrarCajaView.as_view()),
    path('api/caja/historial/', caja.HistorialCajaView.as_view()),


    # Pedidos
    path('api/pedidos/', pedidos.PedidosView.as_view()),
    path('api/pedidos/<int:id>/', pedidos.PedidoDetalleView.as_view()),

    # Cocina
    path('api/cocina/pedidos/', cocina.PedidosCocinaView.as_view()),
    path('api/cocina/pedidos/<int:id>/', cocina.PedidoCocinaDetalleView.as_view()),
    path('api/cocina/preparaciones/<int:id>/', cocina.ActualizarPreparacionView.as_view()),
    
    # Entregas
    path('api/entregas/pendientes/', entregas.PedidosListosView.as_view()),
    path('api/entregas/', entregas.EntregasView.as_view()),
    path('api/entregas/<int:id>/', entregas.EntregaDetalleView.as_view()),


    # Reportes y estadísticas
    path('api/stats/resumen/', stats.StatsResumenView.as_view()),
    path('api/stats/ventas/', stats.StatsVentasView.as_view()),
    path('api/stats/productos/', stats.StatsProductosView.as_view()),
    path('api/stats/pedidos/', stats.StatsPedidosView.as_view()),
    path('api/stats/caja/', stats.StatsCajaView.as_view()),
    path('api/caja/historial/<int:turno_id>/',caja.DetalleHistorialCajaView.as_view(),name='detalle-historial-caja'),

    # VARIANTES
    path('api/variantes/', personalizacion.VariantesView.as_view()),
    path('api/variantes/<int:id>/', personalizacion.VarianteDetalleView.as_view()),

    # INGREDIENTES
    path('api/ingredientes/', personalizacion.IngredientesView.as_view()),
    path('api/ingredientes/<int:id>/', personalizacion.IngredienteDetalleView.as_view()),

    # RECETAS
    path('api/recetas/', personalizacion.RecetasView.as_view()),
    path('api/recetas/<int:id>/', personalizacion.RecetaDetalleView.as_view()),

    # EXTRAS
    path('api/extras/<int:id>/', personalizacion.ExtraDetalleView.as_view()),
    path('api/extras/', personalizacion.ExtrasView.as_view()),

    # EXTRAS PERMITIDOS
    path('api/extras-permitidos/', personalizacion.ExtrasPermitidosView.as_view()),
    path('api/extras-permitidos/<int:id>/', personalizacion.ExtraPermitidoDetalleView.as_view()),


        # =====================================================
    # INVENTARIO
    # =====================================================

    path('api/inventario/existencias/', inventario.ExistenciasInventarioView.as_view()),

    path('api/inventario/lotes/', inventario.LotesInventarioView.as_view()),

    path('api/inventario/lotes/<int:id>/', inventario.LoteInventarioDetalleView.as_view()),

    path('api/inventario/entradas/', inventario.EntradasInventarioView.as_view()),

    path('api/inventario/movimientos/', inventario.MovimientosInventarioView.as_view()),

    path('api/inventario/alertas/', inventario.AlertasInventarioView.as_view()),

    path('api/inventario/reservas/',inventario.ReservasInventarioView.as_view()),

    path('api/inventario/reservas/<int:id>/',inventario.ReservaInventarioDetalleView.as_view()),
    # =====================================================
    # RECETAS DE PRODUCTOS BÁSICOS
    # =====================================================

    path('api/recetas-productos/', personalizacion.RecetasProductoView.as_view()),

    path('api/recetas-productos/<int:id>/', personalizacion.RecetaProductoDetalleView.as_view()),

    # =====================================================
    # RECETAS DE EXTRAS
    # =====================================================

    path('api/recetas-extras/', personalizacion.RecetasExtraView.as_view()),

    path('api/recetas-extras/<int:id>/', personalizacion.RecetaExtraDetalleView.as_view()),

        # =====================================================
    # PROVEEDORES
    # =====================================================

    path('api/proveedores/', compras.ProveedoresView.as_view()),

    path('api/proveedores/<int:id>/', compras.ProveedorDetalleView.as_view()),

    # =====================================================
    # ÓRDENES DE COMPRA
    # =====================================================

    path('api/compras/ordenes/', compras.OrdenesCompraView.as_view()),

    path('api/compras/ordenes/<int:id>/', compras.OrdenCompraDetalleView.as_view()),

    path(
        'api/compras/ordenes/<int:id>/enviar/',
        compras.OrdenCompraAccionView.as_view(),
        {'accion': 'enviar'}
    ),

    path(
        'api/compras/ordenes/<int:id>/confirmar/',
        compras.OrdenCompraAccionView.as_view(),
        {'accion': 'confirmar'}
    ),

    path(
        'api/compras/ordenes/<int:id>/cancelar/',
        compras.OrdenCompraAccionView.as_view(),
        {'accion': 'cancelar'}
    ),

    # =====================================================
    # RECEPCIONES DE MERCANCÍA
    # =====================================================

    path('api/compras/recepciones/', compras.RecepcionesMercanciaView.as_view()),

    path('api/compras/recepciones/<int:id>/', compras.RecepcionMercanciaDetalleView.as_view()),


        # CANCELACIONES
    path('api/pedidos/cancelaciones/', CancelacionesPedidoView.as_view()),
    path('api/pedidos/<int:pedido_id>/cancelaciones/', SolicitarCancelacionPedidoView.as_view()),
    path('api/pedidos/cancelaciones/<int:solicitud_id>/resolver/', ResolverCancelacionPedidoView.as_view()),

    # REASIGNACIONES
    path('api/inventario/reasignaciones/', ReasignacionesInventarioView.as_view()),
    path('api/pedidos/<int:pedido_id>/reasignaciones/', ReasignarInventarioPedidoView.as_view()),

    # INCIDENCIAS
    path('api/cocina/incidencias/', IncidenciasPreparacionView.as_view()),
    path('api/cocina/preparaciones/<int:preparacion_id>/incidencias/', ReportarIncidenciaPreparacionView.as_view()),
    path('api/cocina/incidencias/<int:incidencia_id>/resolver/', ResolverIncidenciaPreparacionView.as_view()),

    # REPETICIONES
    path('api/cocina/repeticiones/', RepeticionesPreparacionView.as_view()),
    path('api/cocina/repeticiones/<int:repeticion_id>/', ActualizarRepeticionPreparacionView.as_view()),
    path('api/cocina/repeticiones/<int:repeticion_id>/incidencias/', ReportarIncidenciaRepeticionView.as_view()),

]
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
