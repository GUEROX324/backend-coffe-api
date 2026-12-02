from datetime import timedelta
from decimal import Decimal
from django.db import IntegrityError
from django.db.models import Q, F, Sum, Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from backend_coffee_api.models import Ingrediente, LoteInventario, MovimientoInventario
from backend_coffee_api.permissions import EsAdministrador, EsAdministradorOColaborador
from backend_coffee_api.serializers import LoteInventarioSerializer, MovimientoInventarioSerializer, RegistrarEntradaInventarioSerializer, RegistrarMovimientoInventarioSerializer, FiltroLotesInventarioSerializer, FiltroMovimientosInventarioSerializer
from backend_coffee_api.services.inventario import registrar_entrada, registrar_movimiento, ErrorInventario
from backend_coffee_api.serializers import incorporar_disponibilidad_existencia
from django.shortcuts import get_object_or_404
from rest_framework.pagination import PageNumberPagination
from backend_coffee_api.models import ReservaInventario, DetalleReservaInventario
from backend_coffee_api.permissions import EsAdministrador
from backend_coffee_api.services.reservas import ESTADOS_RESERVA_ACTIVA
from backend_coffee_api.serializers import incorporar_disponibilidad_existencia, ReservaInventarioSerializer, ReservaInventarioDetalleSerializer, DetalleReservaInventarioSerializer, FiltroReservasInventarioSerializer
from django.shortcuts import get_object_or_404
from rest_framework.parsers import JSONParser
from backend_coffee_api.models import Pedido, ReasignacionReservaInventario
from backend_coffee_api.serializers import SolicitarReasignacionSerializer, ReasignacionReservaInventarioSerializer
from backend_coffee_api.services.reasignaciones import ErrorReasignacion, reasignar_lotes_vencidos
from backend_coffee_api.views.pedidos import ListadoOperacionesPedidoView, responder_operacion_pedido, responder_conflicto_operacion

CERO = Decimal('0.000')


# =====================================================
# CONSULTAR EXISTENCIAS POR INGREDIENTE
# =====================================================

class ExistenciasInventarioView(APIView):

    permission_classes = [EsAdministradorOColaborador]

    def get(self, request):

        ingredientes = Ingrediente.objects.all().order_by(
            'nombre',
            'id'
        )

        resultado = []

        for ingrediente in ingredientes:

            datos = {
                'id': ingrediente.id,
                'nombre': ingrediente.nombre,
                'unidad': ingrediente.unidad,
                'activo': ingrediente.activo,

                'stock_minimo': format(
                    ingrediente.stock_minimo,
                    '.3f'
                )
            }

            datos = incorporar_disponibilidad_existencia(
                datos,
                ingrediente
            )

            resultado.append(datos)

        return Response(resultado)

# =====================================================
# CONSULTAR LOTES DE INVENTARIO
# =====================================================

class LotesInventarioView(APIView):

    permission_classes = [EsAdministradorOColaborador]

    def get(self, request):

        serializer = FiltroLotesInventarioSerializer(
            data=request.query_params
        )

        serializer.is_valid(raise_exception=True)

        filtros = serializer.validated_data
        hoy = timezone.localdate()

        lotes = LoteInventario.objects.select_related(
            'ingrediente'
        )

        if 'ingrediente' in filtros:

            lotes = lotes.filter(
                ingrediente_id=filtros['ingrediente']
            )

        estado = filtros.get('estado')

        if estado == 'vigente':

            lotes = lotes.filter(
                Q(fecha_caducidad__isnull=True)
                | Q(fecha_caducidad__gt=hoy),
                existencia__gt=CERO
            )

        elif estado == 'vencido':

            lotes = lotes.filter(
                fecha_caducidad__lte=hoy,
                existencia__gt=CERO
            )

        elif estado == 'por_vencer':

            lotes = lotes.filter(
                fecha_caducidad__gt=hoy,
                fecha_caducidad__lte=hoy + timedelta(days=7),
                existencia__gt=CERO
            )

        elif estado == 'agotado':

            lotes = lotes.filter(
                existencia=CERO
            )

        lotes = lotes.order_by(
            F('fecha_caducidad').asc(nulls_last=True),
            'fecha_recepcion',
            'id'
        )

        paginador = PageNumberPagination()

        pagina = paginador.paginate_queryset(
            lotes,
            request,
            view=self
        )

        return paginador.get_paginated_response(
            LoteInventarioSerializer(
                pagina,
                many=True
            ).data
        )


# =====================================================
# CONSULTAR DETALLE DE UN LOTE
# =====================================================

class LoteInventarioDetalleView(APIView):

    permission_classes = [EsAdministradorOColaborador]

    def get(self, request, id):

        lote = get_object_or_404(
            LoteInventario.objects.select_related('ingrediente'),
            pk=id
        )

        return Response({
            'lote': LoteInventarioSerializer(lote).data
        })


# =====================================================
# REGISTRAR NUEVA ENTRADA
# =====================================================

class EntradasInventarioView(APIView):

    permission_classes = [EsAdministrador]

    def post(self, request):

        serializer = RegistrarEntradaInventarioSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            lote, movimiento = registrar_entrada(
                usuario=request.user,
                ingrediente_id=datos['ingrediente'],
                codigo=datos['codigo'],
                cantidad=datos['cantidad'],
                motivo=datos['motivo'],
                unidad=datos.get('unidad'),
                fecha_recepcion=datos.get('fecha_recepcion'),
                fecha_caducidad=datos.get('fecha_caducidad')
            )

        except Ingrediente.DoesNotExist:

            return Response(
                {'message': 'El ingrediente no existe.'},
                status=status.HTTP_404_NOT_FOUND
            )

        except ErrorInventario as error:

            return Response(
                {'message': str(error)},
                status=status.HTTP_400_BAD_REQUEST
            )

        except IntegrityError:

            return Response(
                {'message': 'Conflicto de integridad del inventario.'},
                status=status.HTTP_409_CONFLICT
            )

        return Response(
            {
                'message': 'Entrada registrada correctamente.',
                'lote': LoteInventarioSerializer(lote).data,
                'movimiento': MovimientoInventarioSerializer(
                    movimiento
                ).data
            },
            status=status.HTTP_201_CREATED
        )


# =====================================================
# CONSULTAR Y REGISTRAR MOVIMIENTOS
# =====================================================

class MovimientosInventarioView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request):

        serializer = FiltroMovimientosInventarioSerializer(
            data=request.query_params
        )

        serializer.is_valid(raise_exception=True)

        filtros = serializer.validated_data

        movimientos = MovimientoInventario.objects.select_related(
            'lote__ingrediente',
            'usuario'
        ).order_by('-fecha', '-id')

        if 'ingrediente' in filtros:

            movimientos = movimientos.filter(
                lote__ingrediente_id=filtros['ingrediente']
            )

        if 'lote' in filtros:

            movimientos = movimientos.filter(
                lote_id=filtros['lote']
            )

        if 'tipo' in filtros:

            movimientos = movimientos.filter(
                tipo=filtros['tipo']
            )

        paginador = PageNumberPagination()

        pagina = paginador.paginate_queryset(
            movimientos,
            request,
            view=self
        )

        return paginador.get_paginated_response(
            MovimientoInventarioSerializer(
                pagina,
                many=True
            ).data
        )

    def post(self, request):

        serializer = RegistrarMovimientoInventarioSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            lote, movimiento = registrar_movimiento(
                usuario=request.user,
                lote_id=datos['lote'],
                tipo=datos['tipo'],
                cantidad=datos['cantidad'],
                motivo=datos['motivo'],
                unidad=datos.get('unidad')
            )

        except (
            LoteInventario.DoesNotExist,
            Ingrediente.DoesNotExist
        ):

            return Response(
                {'message': 'El lote o ingrediente no existe.'},
                status=status.HTTP_404_NOT_FOUND
            )

        except ErrorInventario as error:

            return Response(
                {'message': str(error)},
                status=status.HTTP_400_BAD_REQUEST
            )

        except IntegrityError:

            return Response(
                {'message': 'Conflicto de integridad del inventario.'},
                status=status.HTTP_409_CONFLICT
            )

        return Response(
            {
                'message': 'Movimiento registrado correctamente.',
                'lote': LoteInventarioSerializer(lote).data,
                'movimiento': MovimientoInventarioSerializer(
                    movimiento
                ).data
            },
            status=status.HTTP_201_CREATED
        )


# =====================================================
# ALERTAS DE INVENTARIO
# =====================================================

class AlertasInventarioView(APIView):

    permission_classes = [EsAdministradorOColaborador]

    def get(self, request):

        hoy = timezone.localdate()
        ahora = timezone.now()

        limite_caducidad = hoy + timedelta(days=7)

        # =============================================
        # ALERTAS DE STOCK DISPONIBLE
        # =============================================

        ingredientes = Ingrediente.objects.filter(
            activo=True
        ).order_by(
            'nombre',
            'id'
        )

        stock_bajo = []

        for ingrediente in ingredientes:

            datos = incorporar_disponibilidad_existencia(
                {
                    'ingrediente': ingrediente.pk,
                    'nombre': ingrediente.nombre,
                    'unidad': ingrediente.unidad,
                    'stock_minimo': format(
                        ingrediente.stock_minimo,
                        '.3f'
                    )
                },
                ingrediente
            )

            if datos['stock_bajo']:

                datos['existencia'] = datos[
                    'existencia_disponible'
                ]

                stock_bajo.append(datos)

        # =============================================
        # ALERTAS DE CADUCIDAD
        # =============================================

        lotes = LoteInventario.objects.filter(
            existencia__gt=0
        ).select_related(
            'ingrediente'
        ).order_by(
            'fecha_caducidad',
            'fecha_recepcion',
            'pk'
        )

        lotes_vencidos = lotes.filter(
            fecha_caducidad__lte=hoy
        )

        lotes_por_vencer = lotes.filter(
            fecha_caducidad__gt=hoy,
            fecha_caducidad__lte=limite_caducidad
        )

        resultado = {
            'stock_bajo': stock_bajo,

            'lotes_vencidos': LoteInventarioSerializer(
                lotes_vencidos,
                many=True
            ).data,

            'lotes_por_vencer': LoteInventarioSerializer(
                lotes_por_vencer,
                many=True
            ).data
        }

        # =============================================
        # ALERTAS EXCLUSIVAS DEL ADMINISTRADOR
        # =============================================

        es_administrador = EsAdministrador().has_permission(
            request,
            self
        )

        if es_administrador:

            reservas_expiradas = (
                ReservaInventario.objects.filter(
                    estado__in=[
                        ReservaInventario.Estado.PENDIENTE,
                        ReservaInventario.Estado.EN_REVISION
                    ],
                    fecha_expiracion__lte=ahora
                )
                .order_by(
                    'fecha_expiracion',
                    'pk'
                )
            )

            asignaciones_pendientes = (
                DetalleReservaInventario.objects.filter(
                    reserva__estado__in=ESTADOS_RESERVA_ACTIVA,
                    cantidad__gt=(
                        F('cantidad_consumida')
                        + F('cantidad_liberada')
                        + F('cantidad_reasignada')
                    )
                )
                .select_related(
                    'reserva',
                    'lote__ingrediente'
                )
                .order_by('pk')
            )

            mercancia_vencida = asignaciones_pendientes.filter(
                lote__fecha_caducidad__lte=hoy
            )

            ingredientes_desactivados = (
                asignaciones_pendientes.filter(
                    lote__ingrediente__activo=False
                )
            )

            def representar_asignaciones(asignaciones):

                registros = []

                for asignacion in asignaciones:

                    datos = dict(
                        DetalleReservaInventarioSerializer(
                            asignacion
                        ).data
                    )

                    datos['reserva'] = asignacion.reserva_id

                    datos['pedido'] = asignacion.reserva.pedido_id

                    datos['estado_reserva'] = asignacion.reserva.estado

                    registros.append(datos)

                return registros

            resultado.update({
                'reservas_expiradas': ReservaInventarioSerializer(
                    reservas_expiradas,
                    many=True
                ).data,

                'mercancia_reservada_vencida': representar_asignaciones(
                    mercancia_vencida
                ),

                'ingredientes_reservados_desactivados': representar_asignaciones(
                    ingredientes_desactivados
                )
            })

        return Response(resultado)

# =====================================================
# PAGINACION DE RESERVAS
# =====================================================

class ReservasInventarioPagination(PageNumberPagination):

    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100

# =====================================================
# LISTADO ADMINISTRATIVO DE RESERVAS
# =====================================================

class ReservasInventarioView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request):

        filtros = FiltroReservasInventarioSerializer(
            data=dict(request.query_params.items())
        )

        filtros.is_valid(
            raise_exception=True
        )

        datos = filtros.validated_data

        reservas = ReservaInventario.objects.all()

        if 'pedido' in datos:

            reservas = reservas.filter(
                pedido_id=datos['pedido']
            )

        if 'estado' in datos:

            reservas = reservas.filter(
                estado=datos['estado']
            )

        if 'expirada' in datos:

            filtro_expiracion = Q(
                estado__in=[
                    ReservaInventario.Estado.PENDIENTE,
                    ReservaInventario.Estado.EN_REVISION
                ],
                fecha_expiracion__lte=timezone.now()
            )

            if datos['expirada']:

                reservas = reservas.filter(
                    filtro_expiracion
                )

            else:

                reservas = reservas.exclude(
                    filtro_expiracion
                )

        reservas = reservas.order_by(
            '-creation',
            '-pk'
        )

        paginador = ReservasInventarioPagination()

        pagina = paginador.paginate_queryset(
            reservas,
            request,
            view=self
        )

        serializer = ReservaInventarioSerializer(
            pagina,
            many=True
        )

        return paginador.get_paginated_response(
            serializer.data
        )

# =====================================================
# DETALLE ADMINISTRATIVO DE RESERVA
# =====================================================

class ReservaInventarioDetalleView(APIView):

    permission_classes = [EsAdministrador]

    def get(self, request, id):

        reservas = ReservaInventario.objects.prefetch_related(
            Prefetch(
                'detalles',
                queryset=(
                    DetalleReservaInventario.objects
                    .select_related('lote__ingrediente')
                    .order_by('pk')
                )
            )
        )

        reserva = get_object_or_404(
            reservas,
            pk=id
        )

        serializer = ReservaInventarioDetalleSerializer(
            reserva
        )

        return Response({
            'reserva': serializer.data
        })

# =====================================================
# CONSULTAR REASIGNACIONES DE INVENTARIO
# =====================================================

class ReasignacionesInventarioView(ListadoOperacionesPedidoView):

    permission_classes = [EsAdministrador]

    serializer_class = ReasignacionReservaInventarioSerializer

    campo_pedido = 'reserva__pedido_id'

    def obtener_registros(self):

        return ReasignacionReservaInventario.objects.select_related(
            'reserva',
            'administrador'
        ).prefetch_related(
            'detalles__origen',
            'detalles__destino'
        )


# =====================================================
# REASIGNAR MERCANCIA RESERVADA VENCIDA
# =====================================================

class ReasignarInventarioPedidoView(APIView):

    permission_classes = [EsAdministrador]

    parser_classes = [JSONParser]

    def post(self, request, pedido_id):

        pedido = get_object_or_404(
            Pedido,
            pk=pedido_id
        )

        serializer = SolicitarReasignacionSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            operacion, creada = reasignar_lotes_vencidos(
                pedido_id=pedido.pk,
                administrador=request.user,
                clave_operacion=datos['clave_operacion'],
                motivo=datos['motivo']
            )

        except ErrorReasignacion as error:

            return responder_conflicto_operacion(error)

        return responder_operacion_pedido(
            operacion,
            creada,
            ReasignacionReservaInventarioSerializer,
            creacion=True
        )