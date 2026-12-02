from decimal import Decimal
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from backend_coffee_api.models import Producto, Pedido, DetallePedido, Preparacion, TurnoCaja, VentaCaja, VarianteProducto, RecetaDetalle, ExtraPermitido, DetallePedidoExtra
from backend_coffee_api.serializers import CrearPedidoSerializer, PedidoSerializer
from backend_coffee_api.permissions import EsColaborador, EsAdministradorOColaborador
from backend_coffee_api.services.recetas import crear_snapshot_receta, ErrorReceta
from backend_coffee_api.services.reservas import ErrorReserva, reservar_inventario_pedido, confirmar_reserva
from rest_framework.generics import ListAPIView
from rest_framework.parsers import JSONParser
from backend_coffee_api.permissions import EsAdministrador
from backend_coffee_api.models import SolicitudCancelacionPedido
from backend_coffee_api.serializers import SolicitarCancelacionSerializer, ResolverCancelacionSerializer, SolicitudCancelacionPedidoSerializer, FiltroOperacionesPedidoSerializer
from backend_coffee_api.services.cancelaciones import ErrorCancelacion, solicitar_cancelacion_total, solicitar_cancelacion_parcial, resolver_cancelacion_total, resolver_cancelacion_parcial


class PedidosView(APIView):

    def get_permissions(self):
        if self.request.method == 'POST':
            return [EsColaborador()]

        return [EsAdministradorOColaborador()]

    # =====================================================
    # CONSULTAR PEDIDOS
    # =====================================================

    def get(self, request):
        pedidos = Pedido.objects.select_related(
            'cajero'
        ).prefetch_related(
            'detalles__extras'
        ).order_by('-fecha', '-id')

        if not request.user.groups.filter(name='admin').exists():
            pedidos = pedidos.filter(cajero=request.user)

        estado = request.query_params.get('estado')
        metodo_pago = request.query_params.get('metodo_pago')

        if estado:
            if estado not in Pedido.Estado.values:
                return Response(
                    {'message': 'Estado de pedido no válido.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            pedidos = pedidos.filter(estado=estado)

        if metodo_pago:
            if metodo_pago not in Pedido.MetodoPago.values:
                return Response(
                    {'message': 'Método de pago no válido.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            pedidos = pedidos.filter(metodo_pago=metodo_pago)

        paginador = PageNumberPagination()
        pagina = paginador.paginate_queryset(
            pedidos,
            request,
            view=self
        )

        return paginador.get_paginated_response(
            PedidoSerializer(pagina, many=True).data
        )

    # =====================================================
    # VALIDAR VARIANTE DEL PRODUCTO
    # =====================================================

    def obtener_variante(self, producto, variante_id):

        if variante_id is None:
            return None

        variante = VarianteProducto.objects.select_for_update().filter(
            id=variante_id,
            producto=producto,
            activo=True
        ).first()

        if variante is None:
            raise ValidationError({
                'message': (
                    f'La variante seleccionada no está disponible '
                    f'o no pertenece al producto {producto.nombre}.'
                )
            })

        return variante

    # =====================================================
    # VALIDAR EXTRAS DEL PRODUCTO
    # =====================================================

    def obtener_extras(self, producto, extras_seleccionados):

        permisos = ExtraPermitido.objects.select_for_update().select_related(
            'extra'
        ).filter(
            producto=producto,
            activo=True
        ).order_by('id')

        permisos = {
            permiso.extra_id: permiso
            for permiso in permisos
        }

        seleccionados = {
            item['extra']: item['cantidad']
            for item in extras_seleccionados
        }

        extras_calculados = []
        total_extras = Decimal('0.00')

        # Validar los extras obligatorios.

        for permiso in permisos.values():

            if permiso.obligatorio:

                if not permiso.extra.activo:
                    raise ValidationError({
                        'message': (
                            f'El extra obligatorio {permiso.extra.nombre} '
                            f'no está disponible.'
                        )
                    })

                if permiso.extra_id not in seleccionados:
                    raise ValidationError({
                        'message': (
                            f'Debes seleccionar el extra obligatorio '
                            f'{permiso.extra.nombre} para {producto.nombre}.'
                        )
                    })

        # Validar los extras seleccionados.

        for item in extras_seleccionados:

            permiso = permisos.get(item['extra'])

            if permiso is None:
                raise ValidationError({
                    'message': (
                        f'Uno de los extras seleccionados no está '
                        f'permitido para {producto.nombre}.'
                    )
                })

            extra = permiso.extra

            if not extra.activo:
                raise ValidationError({
                    'message': (
                        f'El extra {extra.nombre} no está disponible.'
                    )
                })

            cantidad = item['cantidad']

            if cantidad > permiso.cantidad_maxima:
                raise ValidationError({
                    'message': (
                        f'El extra {extra.nombre} permite un máximo '
                        f'de {permiso.cantidad_maxima} unidades por producto.'
                    )
                })

            total_extras += extra.precio * cantidad

            extras_calculados.append({
                'extra': extra,
                'nombre_extra': extra.nombre,
                'precio_unitario': extra.precio,
                'cantidad': cantidad
            })

        return extras_calculados, total_extras

    # =====================================================
    # OBTENER INSTANTÁNEA DE LA RECETA
    # =====================================================

    def obtener_receta_snapshot(
        self,
        producto,
        variante,
        extras_calculados
    ):

        try:

            return crear_snapshot_receta(
                producto=producto,
                variante=variante,
                extras=extras_calculados,
                exigir_completa=True,
                bloquear=True
            )

        except ErrorReceta as error:

            raise ValidationError({
                'message': str(error)
            }) from error
        
    # =====================================================
    # CALCULAR DETALLE DEL PEDIDO
    # =====================================================

    def calcular_detalle(self, producto, item):

        if not producto.disponible or not producto.categoria.activo:
            raise ValidationError({
                'message': (
                    f'El producto {producto.nombre} no está disponible.'
                )
            })

        variante = self.obtener_variante(
            producto,
            item.get('variante')
        )

        extras_calculados, total_extras = self.obtener_extras(
            producto,
            item.get('extras', [])
        )

        precio_base = (
            variante.precio
            if variante is not None
            else producto.precio
        )

        precio_unitario = precio_base + total_extras

        if precio_unitario > Decimal('99999999.99'):
            raise ValidationError({
                'message': 'El precio unitario supera el importe permitido.'
            })

        cantidad = item['cantidad']
        subtotal = precio_unitario * cantidad

        receta_snapshot = self.obtener_receta_snapshot(
            producto,
            variante,
            extras_calculados
        )

        return {
            'producto': producto,
            'variante': variante,
            'nombre_producto': producto.nombre,
            'nombre_variante': (
                variante.nombre
                if variante is not None
                else ''
            ),
            'precio_base': precio_base,
            'precio_unitario': precio_unitario,
            'cantidad': cantidad,
            'subtotal': subtotal,
            'extras': extras_calculados,
            'receta_snapshot': receta_snapshot
        }

    # =====================================================
    # REGISTRAR PEDIDO
    # =====================================================

    def post(self, request):

        serializer = CrearPedidoSerializer(
            data=request.data,
            context={'permitir_personalizacion': True}
        )

        serializer.is_valid(raise_exception=True)
        datos = serializer.validated_data

        with transaction.atomic():

            # =============================================
            # VALIDAR CAJA
            # =============================================

            turno = TurnoCaja.objects.select_for_update().filter(
                estado=TurnoCaja.Estado.ABIERTA
            ).first()

            if turno is None:
                return Response(
                    {
                        'message': (
                            'Debes abrir la caja antes de registrar pedidos.'
                        )
                    },
                    status=status.HTTP_409_CONFLICT
                )

            if turno.colaborador_id != request.user.id:
                return Response(
                    {
                        'message': (
                            'Solo el colaborador responsable del turno '
                            'puede registrar ventas.'
                        )
                    },
                    status=status.HTTP_403_FORBIDDEN
                )

            # =============================================
            # CONSULTAR PRODUCTOS
            # =============================================

            ids = {
                detalle['producto']
                for detalle in datos['detalles']
            }

            productos = Producto.objects.select_for_update().select_related(
                'categoria'
            ).filter(
                id__in=ids
            ).order_by('id')

            productos = {
                producto.id: producto
                for producto in productos
            }

            if set(productos) != ids:
                return Response(
                    {'message': 'Uno o más productos no existen.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # =============================================
            # CALCULAR PEDIDO
            # =============================================

            total = Decimal('0.00')
            detalles_calculados = []

            for item in datos['detalles']:

                producto = productos[item['producto']]

                detalle = self.calcular_detalle(
                    producto,
                    item
                )

                total += detalle['subtotal']
                detalles_calculados.append(detalle)

            if total <= Decimal('0.00'):
                return Response(
                    {
                        'message': (
                            'El total del pedido debe ser mayor que cero.'
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            if total > Decimal('9999999999.99'):
                return Response(
                    {'message': 'El total supera el importe permitido.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # =============================================
            # VALIDAR PAGO
            # =============================================

            metodo_pago = datos['metodo_pago']
            efectivo_recibido = None
            cambio = Decimal('0.00')

            if metodo_pago == Pedido.MetodoPago.EFECTIVO:

                efectivo_recibido = datos['efectivo_recibido']

                if efectivo_recibido < total:
                    return Response(
                        {'message': 'El efectivo recibido es insuficiente.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                cambio = efectivo_recibido - total

            
            # =============================================
            # CREAR PEDIDO
            # =============================================

            pedido = Pedido.objects.create(
                cajero=request.user,
                total=total,
                metodo_pago=metodo_pago,
                pago_confirmado=False,
                requiere_reserva_inventario=True,
                efectivo_recibido=efectivo_recibido,
                cambio=cambio,
                estado=Pedido.Estado.PENDIENTE
            )

            # =============================================
            # GUARDAR DETALLES Y PERSONALIZACIONES
            # =============================================

            for item in detalles_calculados:

                detalle = DetallePedido.objects.create(
                    pedido=pedido,
                    producto=item['producto'],
                    variante=item['variante'],
                    nombre_producto=item['nombre_producto'],
                    nombre_variante=item['nombre_variante'],
                    precio_base=item['precio_base'],
                    precio_unitario=item['precio_unitario'],
                    cantidad=item['cantidad'],
                    subtotal=item['subtotal'],
                    receta_snapshot=item['receta_snapshot']
                )

                # Guardar extras seleccionados.

                DetallePedidoExtra.objects.bulk_create([
                    DetallePedidoExtra(
                        detalle=detalle,
                        extra=extra['extra'],
                        nombre_extra=extra['nombre_extra'],
                        precio_unitario=extra['precio_unitario'],
                        cantidad=extra['cantidad']
                    )
                    for extra in item['extras']
                ])

                # Generar una preparación por unidad.

                Preparacion.objects.bulk_create([
                    Preparacion(
                        detalle=detalle,
                        numero_unidad=numero
                    )
                    for numero in range(
                        1,
                        item['cantidad'] + 1
                    )
                ])


                        # =============================================
            # RESERVAR INVENTARIO
            # =============================================

            try:

                reserva, creada = reservar_inventario_pedido(
                    pedido.pk
                )

                if not creada:

                    raise ErrorReserva(
                        'No fue posible crear la reserva del pedido.'
                    )

            except ErrorReserva as error:

                raise ValidationError({
                    'message': str(error)
                }) from error

            # =============================================
            # CONFIRMAR PAGO Y RESERVA
            # =============================================

            pedido.pago_confirmado = True

            pedido.save(
                update_fields=[
                    'pago_confirmado',
                    'update'
                ]
            )

            try:

                reserva, confirmada = confirmar_reserva(
                    pedido.pk
                )

                if not confirmada:

                    raise ErrorReserva(
                        'No fue posible confirmar la reserva.'
                    )

            except ErrorReserva as error:

                raise ValidationError({
                    'message': str(error)
                }) from error
            
            # =============================================
            # ASOCIAR VENTA CON CAJA
            # =============================================

            VentaCaja.objects.create(
                turno=turno,
                pedido=pedido
            )

            respuesta = PedidoSerializer(pedido).data

        return Response(
            {
                'message': 'Pedido registrado correctamente.',
                'pedido': respuesta
            },
            status=status.HTTP_201_CREATED
        )


# =====================================================
# CONSULTAR DETALLE DE PEDIDO
# =====================================================

class PedidoDetalleView(APIView):

    permission_classes = [EsAdministradorOColaborador]

    def get(self, request, id):

        pedidos = Pedido.objects.select_related(
            'cajero'
        ).prefetch_related(
            'detalles__extras'
        )

        if not request.user.groups.filter(name='admin').exists():
            pedidos = pedidos.filter(cajero=request.user)

        pedido = get_object_or_404(pedidos, pk=id)

        return Response({
            'pedido': PedidoSerializer(pedido).data
        })



# =====================================================
# RESPUESTAS Y CONSULTAS DE OPERACIONES
# =====================================================

def responder_operacion_pedido(
    registro,
    modificada,
    serializer_class,
    creacion=False
):

    return Response(
        {
            'message': (
                'Operación realizada correctamente.'
                if modificada
                else 'La operación ya había sido realizada.'
            ),
            'modificada': modificada,
            'registro': serializer_class(registro).data
        },
        status=(
            status.HTTP_201_CREATED
            if creacion and modificada
            else status.HTTP_200_OK
        )
    )


def responder_conflicto_operacion(error):

    return Response(
        {'message': str(error)},
        status=status.HTTP_409_CONFLICT
    )


class OperacionesPedidoPagination(PageNumberPagination):

    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class ListadoOperacionesPedidoView(ListAPIView):

    pagination_class = OperacionesPedidoPagination

    campo_pedido = 'pedido_id'
    estados = ()

    def obtener_registros(self):
        raise NotImplementedError

    def get_queryset(self):

        serializer = FiltroOperacionesPedidoSerializer(
            data=self.request.query_params,
            context={'estados': self.estados}
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        registros = self.obtener_registros()

        if 'pedido' in datos:

            registros = registros.filter(
                **{self.campo_pedido: datos['pedido']}
            )

        if 'estado' in datos:

            registros = registros.filter(
                estado=datos['estado']
            )

        return registros.order_by('-pk')


# =====================================================
# CONSULTAR CANCELACIONES
# =====================================================

class CancelacionesPedidoView(ListadoOperacionesPedidoView):

    permission_classes = [EsAdministradorOColaborador]

    serializer_class = SolicitudCancelacionPedidoSerializer

    estados = SolicitudCancelacionPedido.Estado.values

    def obtener_registros(self):

        registros = SolicitudCancelacionPedido.objects.select_related(
            'solicitante',
            'administrador'
        )

        if not self.request.user.groups.filter(
            name='admin'
        ).exists():

            registros = registros.filter(
                solicitante_id=self.request.user.pk
            )

        return registros


# =====================================================
# SOLICITAR CANCELACION TOTAL O PARCIAL
# =====================================================

class SolicitarCancelacionPedidoView(APIView):

    permission_classes = [EsColaborador]

    parser_classes = [JSONParser]

    def post(self, request, pedido_id):

        pedido = get_object_or_404(
            Pedido,
            pk=pedido_id,
            cajero_id=request.user.pk
        )

        serializer = SolicitarCancelacionSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            if datos['tipo'] == 'total':

                solicitud, creada = solicitar_cancelacion_total(
                    pedido_id=pedido.pk,
                    usuario=request.user,
                    motivo=datos['motivo']
                )

            else:

                solicitud, creada = solicitar_cancelacion_parcial(
                    pedido_id=pedido.pk,
                    usuario=request.user,
                    motivo=datos['motivo'],
                    preparaciones=datos['preparaciones']
                )

        except ErrorCancelacion as error:

            return responder_conflicto_operacion(error)

        return responder_operacion_pedido(
            solicitud,
            creada,
            SolicitudCancelacionPedidoSerializer,
            creacion=True
        )


# =====================================================
# RESOLVER CANCELACION
# =====================================================

class ResolverCancelacionPedidoView(APIView):

    permission_classes = [EsAdministrador]

    parser_classes = [JSONParser]

    def post(self, request, solicitud_id):

        solicitud = get_object_or_404(
            SolicitudCancelacionPedido,
            pk=solicitud_id
        )

        serializer = ResolverCancelacionSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        resolver = (
            resolver_cancelacion_parcial
            if solicitud.preparaciones_objetivo
            else resolver_cancelacion_total
        )

        try:

            solicitud, modificada = resolver(
                solicitud_id=solicitud.pk,
                administrador=request.user,
                aprobar=datos['aprobar'],
                motivo_resolucion=datos['motivo_resolucion'],
                destinos=datos['destinos']
            )

        except ErrorCancelacion as error:

            return responder_conflicto_operacion(error)

        return responder_operacion_pedido(
            solicitud,
            modificada,
            SolicitudCancelacionPedidoSerializer
        )
