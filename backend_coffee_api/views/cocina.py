
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from backend_coffee_api.models import Pedido, DetallePedido, Preparacion
from backend_coffee_api.permissions import EsCocinero
from backend_coffee_api.serializers import PedidoCocinaSerializer, PreparacionSerializer, ActualizarPreparacionSerializer
from backend_coffee_api.models import ReservaInventario, MovimientoInventario
from backend_coffee_api.services.consumos import ErrorConsumo, consumir_inventario_preparacion
from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo
from backend_coffee_api.models import IncidenciaPreparacion
from backend_coffee_api.models import RepeticionPreparacion
from backend_coffee_api.services.repeticiones import actualizar_estado_operativo_pedido
from django.shortcuts import get_object_or_404
from rest_framework.parsers import JSONParser
from backend_coffee_api.permissions import EsAdministrador, EsCocinero
from backend_coffee_api.models import IncidenciaPreparacion, RepeticionPreparacion
from backend_coffee_api.serializers import ReportarIncidenciaSerializer, ResolverIncidenciaSerializer, IncidenciaPreparacionSerializer, RepeticionPreparacionSerializer, ActualizarPreparacionSerializer
from backend_coffee_api.services.incidencias import ErrorIncidencia, reportar_incidencia_preparacion, resolver_incidencia_continuar
from backend_coffee_api.services.repeticiones import ErrorRepeticion, autorizar_repeticion, iniciar_repeticion, finalizar_repeticion, reportar_incidencia_repeticion
from backend_coffee_api.views.pedidos import ListadoOperacionesPedidoView, responder_operacion_pedido, responder_conflicto_operacion


def obtener_pedidos_cocina():
    preparaciones = Preparacion.objects.select_related(
        'responsable'
    ).order_by('id')

    detalles = DetallePedido.objects.prefetch_related(
        'extras',
        Prefetch(
            'preparaciones',
            queryset=preparaciones
        )
    ).order_by('id')

    return Pedido.objects.filter(
        pago_confirmado=True,
        estado__in=[
            Pedido.Estado.PENDIENTE,
            Pedido.Estado.PREPARACION,
            Pedido.Estado.LISTO
        ]
    ).prefetch_related(
        Prefetch(
            'detalles',
            queryset=detalles
        )
    ).order_by('fecha', 'id')

class PedidosCocinaView(APIView):
    permission_classes = [EsCocinero]

    def get(self, request):
        pedidos = obtener_pedidos_cocina()
        estado = request.query_params.get('estado')

        if estado:
            estados_validos = [Pedido.Estado.PENDIENTE, Pedido.Estado.PREPARACION, Pedido.Estado.LISTO]

            if estado not in estados_validos:
                return Response({'message': 'Estado de pedido no válido.'}, status=status.HTTP_400_BAD_REQUEST)

            pedidos = pedidos.filter(estado=estado)

        paginador = PageNumberPagination()
        pagina = paginador.paginate_queryset(pedidos, request, view=self)

        return paginador.get_paginated_response(PedidoCocinaSerializer(pagina, many=True).data)


class PedidoCocinaDetalleView(APIView):
    permission_classes = [EsCocinero]

    def get(self, request, id):
        pedido = get_object_or_404(obtener_pedidos_cocina(), pk=id)

        return Response({
            'pedido': PedidoCocinaSerializer(pedido).data
        })


class ActualizarPreparacionView(APIView):
    permission_classes = [EsCocinero]

    def patch(self, request, *args, **kwargs):

        serializer = ActualizarPreparacionSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        accion = serializer.validated_data['accion']

        preparacion_id = kwargs.get(
            'id',
            kwargs.get(
                'pk',
                kwargs.get('preparacion_id')
            )
        )

        if preparacion_id is None:

            return Response(
                {
                    'message': 'Identificador de preparación no válido.'
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        try:

            with transaction.atomic():

                # =============================================
                # OBTENER REFERENCIA DEL PEDIDO
                # =============================================

                referencia = get_object_or_404(
                    Preparacion.objects.values(
                        'detalle_id',
                        'detalle__pedido_id'
                    ),
                    pk=preparacion_id
                )

                # =============================================
                # BLOQUEAR PRIMERO EL PEDIDO
                # =============================================

                pedido = get_object_or_404(
                    Pedido.objects.select_for_update(),
                    pk=referencia['detalle__pedido_id']
                )

                if not pedido.pago_confirmado:

                    return Response(
                        {
                            'message': 'El pedido no tiene un pago confirmado.'
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                if pedido.estado in (
                    Pedido.Estado.ENTREGADO,
                    Pedido.Estado.CANCELADO
                ):

                    return Response(
                        {
                            'message': 'El pedido ya no admite modificaciones.'
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                # =============================================
                # IDENTIFICAR PEDIDO HISTORICO O NUEVO
                # =============================================

                existe_reserva = (
                    ReservaInventario.objects.filter(
                        pedido=pedido
                    ).exists()
                )

                controlar_inventario = (
                    pedido.requiere_reserva_inventario
                    or existe_reserva
                )

                if controlar_inventario and not existe_reserva:

                    raise ErrorConsumo(
                        'El pedido requiere una reserva de inventario, '
                        'pero no tiene una registrada.'
                    )

                if controlar_inventario:

                    bloquear_reserva_ciclo(
                        pedido.pk
                    )

                # =============================================
                # BLOQUEAR PREPARACION INDIVIDUAL
                # =============================================

                preparacion = get_object_or_404(
                    Preparacion.objects.select_for_update(),
                    pk=preparacion_id,
                    detalle_id=referencia['detalle_id'],
                    detalle__pedido_id=pedido.pk
                )

                if preparacion.cancelada:

                    return Response(
                        {
                            'message': 'La preparación está cancelada.'
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                if IncidenciaPreparacion.objects.filter(
                    preparacion_id=preparacion.pk,
                    estado=IncidenciaPreparacion.Estado.PENDIENTE
                    ).exists():

                    return Response(
                        {
                            'message': 'La preparación tiene una incidencia pendiente de resolución.',
                            'code': 'incidencia_pendiente'
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                if RepeticionPreparacion.objects.filter(
                    incidencia_origen__preparacion_id=preparacion.pk
                    ).exists():

                    return Response(
                        {
                            'message': 'La unidad tiene una repetición autorizada. Debe utilizar el flujo de repeticiones.',
                            'code': 'repeticion_autorizada'
                        },
                        status=status.HTTP_409_CONFLICT
                    )

                # =============================================
                # VALIDAR RESPONSABLE
                # =============================================

                if (
                    preparacion.responsable_id is not None
                    and preparacion.responsable_id != request.user.pk
                ):

                    return Response(
                        {
                            'message': (
                                'Esta preparación pertenece a otro cocinero.'
                            )
                        },
                        status=status.HTTP_403_FORBIDDEN
                    )

                if not controlar_inventario:

                    if MovimientoInventario.objects.filter(
                        preparacion__detalle__pedido_id=pedido.pk
                    ).exists():

                        raise ErrorConsumo(
                            'El pedido presenta consumos sin una reserva asociada.'
                        )

                modificado = False

                # =============================================
                # INICIAR PREPARACION
                # =============================================

                if accion == 'iniciar':

                    if (
                        preparacion.estado
                        == Preparacion.Estado.PREPARACION
                    ):

                        # Solicitud repetida del mismo responsable.

                        if (
                            preparacion.responsable_id
                            != request.user.pk
                        ):

                            raise ErrorConsumo(
                                'La preparación no tiene un responsable válido.'
                            )

                        if controlar_inventario:

                            movimientos, creado = (
                                consumir_inventario_preparacion(
                                    preparacion.pk,
                                    request.user
                                )
                            )

                            if creado:

                                raise ErrorConsumo(
                                    'Se detectó un consumo previo inconsistente.'
                                )

                    elif (
                        preparacion.estado
                        == Preparacion.Estado.PENDIENTE
                    ):

                        if pedido.estado not in (
                            Pedido.Estado.PENDIENTE,
                            Pedido.Estado.PREPARACION
                        ):

                            raise ErrorConsumo(
                                'El estado del pedido no permite iniciar preparaciones.'
                            )

                        if controlar_inventario:

                            movimientos, creado = (
                                consumir_inventario_preparacion(
                                    preparacion.pk,
                                    request.user
                                )
                            )

                            if not creado:

                                raise ErrorConsumo(
                                    'La preparación tiene consumos anteriores, '
                                    'pero todavía figura como pendiente.'
                                )

                        preparacion.responsable = request.user

                        preparacion.estado = (
                            Preparacion.Estado.PREPARACION
                        )

                        preparacion.fecha_inicio = timezone.now()

                        preparacion.save(
                            update_fields=[
                                'responsable',
                                'estado',
                                'fecha_inicio'
                            ]
                        )

                        modificado = True

                    else:

                        return Response(
                            {
                                'message': 'La preparación ya fue finalizada.'
                            },
                            status=status.HTTP_409_CONFLICT
                        )

                # =============================================
                # FINALIZAR PREPARACION
                # =============================================

                elif accion == 'finalizar':

                    if (
                        preparacion.estado
                        == Preparacion.Estado.PENDIENTE
                    ):

                        return Response(
                            {
                                'message': (
                                    'Debes iniciar la preparación antes de finalizarla.'
                                )
                            },
                            status=status.HTTP_409_CONFLICT
                        )

                    if (
                        preparacion.responsable_id
                        != request.user.pk
                    ):

                        return Response(
                            {
                                'message': (
                                    'Solo el responsable puede finalizar la preparación.'
                                )
                            },
                            status=status.HTTP_403_FORBIDDEN
                        )

                    if controlar_inventario:

                        # Verificar el consumo anterior.
                        # No debe realizarse un nuevo descuento.

                        movimientos, creado = (
                            consumir_inventario_preparacion(
                                preparacion.pk,
                                request.user
                            )
                        )

                        if creado:

                            raise ErrorConsumo(
                                'La preparación presenta un consumo inconsistente.'
                            )

                    if (
                        preparacion.estado
                        == Preparacion.Estado.PREPARACION
                    ):

                        preparacion.estado = (
                            Preparacion.Estado.LISTO
                        )

                        preparacion.fecha_fin = timezone.now()

                        preparacion.save(
                            update_fields=[
                                'estado',
                                'fecha_fin'
                            ]
                        )

                        modificado = True

                    elif (
                        preparacion.estado
                        != Preparacion.Estado.LISTO
                    ):

                        raise ErrorConsumo(
                            'El estado de la preparación no es válido.'
                        )

                # =============================================
                # ACTUALIZAR ESTADO GENERAL DEL PEDIDO
                # =============================================

                if modificado:

                    actualizar_estado_operativo_pedido(
                        pedido
                    )

                # =============================================
                # RESPUESTA COMPATIBLE CON ANGULAR
                # =============================================

                return Response(
                    {
                        'message': (
                            'Preparación actualizada correctamente.'
                            if modificado
                            else 'La preparación ya fue actualizada.'
                        ),
                        'preparacion': PreparacionSerializer(
                            preparacion
                        ).data,
                        'pedido': PedidoCocinaSerializer(
                            pedido
                        ).data
                    },
                    status=status.HTTP_200_OK
                )

        except (ErrorConsumo, ErrorReserva) as error:

            return Response(
                {
                    'message': str(error),
                    'codigo': 'inventario_no_disponible'
                },
                status=status.HTTP_409_CONFLICT
            )
        serializer = ActualizarPreparacionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        accion = serializer.validated_data['accion']

        with transaction.atomic():
            pedido_id = Preparacion.objects.filter(pk=id).values_list('detalle__pedido_id', flat=True).first()
            if pedido_id is None:
                return Response({'message': 'La preparación no existe.'}, status=status.HTTP_404_NOT_FOUND)

            pedido = get_object_or_404(Pedido.objects.select_for_update(), pk=pedido_id)
            preparacion = get_object_or_404(
                Preparacion.objects.select_for_update().select_related('detalle', 'responsable'),
                pk=id,
                detalle__pedido_id=pedido.id
            )

            if not pedido.pago_confirmado or pedido.estado in [Pedido.Estado.CANCELADO, Pedido.Estado.ENTREGADO]:
                return Response({'message': 'Este pedido no permite modificar preparaciones.'}, status=status.HTTP_409_CONFLICT)

            if accion == 'iniciar':
                if preparacion.estado != Preparacion.Estado.PENDIENTE:
                    return Response({'message': 'Solo puedes iniciar una preparación pendiente.'}, status=status.HTTP_409_CONFLICT)

                preparacion.estado = Preparacion.Estado.PREPARACION
                preparacion.responsable = request.user
                preparacion.fecha_inicio = timezone.now()
                preparacion.save(update_fields=['estado', 'responsable', 'fecha_inicio'])

            elif accion == 'finalizar':
                if preparacion.estado != Preparacion.Estado.PREPARACION:
                    return Response({'message': 'Primero debes iniciar la preparación.'}, status=status.HTTP_409_CONFLICT)

                if preparacion.responsable_id != request.user.id:
                    return Response({'message': 'Esta preparación está asignada a otro cocinero.'}, status=status.HTTP_403_FORBIDDEN)

                preparacion.estado = Preparacion.Estado.LISTO
                preparacion.fecha_fin = timezone.now()
                preparacion.save(update_fields=['estado', 'fecha_fin'])

            preparaciones = Preparacion.objects.filter(detalle__pedido=pedido)
            total_unidades = preparaciones.count()
            unidades_listas = preparaciones.filter(estado=Preparacion.Estado.LISTO).count()
            unidades_iniciadas = preparaciones.exclude(estado=Preparacion.Estado.PENDIENTE).count()

            if total_unidades > 0 and unidades_listas == total_unidades:
                pedido.estado = Pedido.Estado.LISTO
            elif unidades_iniciadas > 0:
                pedido.estado = Pedido.Estado.PREPARACION
            else:
                pedido.estado = Pedido.Estado.PENDIENTE

            pedido.save(update_fields=['estado', 'update'])

        return Response({
            'message': 'Preparación actualizada correctamente.',
            'preparacion': PreparacionSerializer(preparacion).data,
            'pedido': {
                'id': pedido.id,
                'estado': pedido.estado,
                'total_unidades': total_unidades,
                'unidades_listas': unidades_listas
            }
        }, status=status.HTTP_200_OK)

# =====================================================
# CONSULTAR INCIDENCIAS
# =====================================================

class IncidenciasPreparacionView(ListadoOperacionesPedidoView):

    permission_classes = [EsAdministrador | EsCocinero]

    serializer_class = IncidenciaPreparacionSerializer

    campo_pedido = 'preparacion__detalle__pedido_id'

    estados = IncidenciaPreparacion.Estado.values

    def obtener_registros(self):

        registros = IncidenciaPreparacion.objects.select_related(
            'preparacion__detalle',
            'reportante',
            'administrador'
        )

        if not self.request.user.groups.filter(
            name='admin'
        ).exists():

            registros = registros.filter(
                reportante_id=self.request.user.pk
            )

        return registros


# =====================================================
# REPORTAR INCIDENCIA DE UNA PREPARACION ORIGINAL
# =====================================================

class ReportarIncidenciaPreparacionView(APIView):

    permission_classes = [EsCocinero]

    parser_classes = [JSONParser]

    def post(self, request, preparacion_id):

        preparacion = get_object_or_404(
            Preparacion,
            pk=preparacion_id,
            responsable_id=request.user.pk
        )

        serializer = ReportarIncidenciaSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            incidencia, creada = reportar_incidencia_preparacion(
                preparacion_id=preparacion.pk,
                usuario=request.user,
                clave_operacion=datos['clave_operacion'],
                tipo=datos['tipo'],
                descripcion=datos['descripcion']
            )

        except ErrorIncidencia as error:

            return responder_conflicto_operacion(error)

        return responder_operacion_pedido(
            incidencia,
            creada,
            IncidenciaPreparacionSerializer,
            creacion=True
        )


# =====================================================
# RESOLVER INCIDENCIA
# =====================================================

class ResolverIncidenciaPreparacionView(APIView):

    permission_classes = [EsAdministrador]

    parser_classes = [JSONParser]

    def post(self, request, incidencia_id):

        incidencia = get_object_or_404(
            IncidenciaPreparacion,
            pk=incidencia_id
        )

        serializer = ResolverIncidenciaSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        repeticion = None

        try:

            if datos['resolucion'] == 'continuar':

                incidencia, modificada = resolver_incidencia_continuar(
                    incidencia_id=incidencia.pk,
                    administrador=request.user,
                    motivo_resolucion=datos['motivo_resolucion'],
                    producto_apto=datos['producto_apto']
                )

            else:

                repeticion, modificada = autorizar_repeticion(
                    incidencia.pk,
                    request.user,
                    datos['motivo_resolucion'],
                    datos['destino_producto']
                )

                incidencia.refresh_from_db()

        except (ErrorIncidencia, ErrorRepeticion) as error:

            return responder_conflicto_operacion(error)

        respuesta = responder_operacion_pedido(
            incidencia,
            modificada,
            IncidenciaPreparacionSerializer
        )

        respuesta.data['repeticion'] = (
            RepeticionPreparacionSerializer(repeticion).data
            if repeticion is not None
            else None
        )

        return respuesta


# =====================================================
# CONSULTAR REPETICIONES
# =====================================================

class RepeticionesPreparacionView(ListadoOperacionesPedidoView):

    permission_classes = [EsAdministrador | EsCocinero]

    serializer_class = RepeticionPreparacionSerializer

    campo_pedido = 'incidencia_origen__preparacion__detalle__pedido_id'

    estados = RepeticionPreparacion.Estado.values

    def obtener_registros(self):

        registros = RepeticionPreparacion.objects.select_related(
            'incidencia_origen__preparacion__detalle',
            'responsable'
        )

        if not self.request.user.groups.filter(
            name='admin'
        ).exists():

            registros = registros.filter(
                incidencia_origen__preparacion__responsable_id=(
                    self.request.user.pk
                )
            )

        return registros


# =====================================================
# INICIAR O FINALIZAR REPETICION
# =====================================================

class ActualizarRepeticionPreparacionView(APIView):

    permission_classes = [EsCocinero]

    parser_classes = [JSONParser]

    def patch(self, request, repeticion_id):

        repeticion = get_object_or_404(
            RepeticionPreparacion,
            pk=repeticion_id,
            incidencia_origen__preparacion__responsable_id=request.user.pk
        )

        serializer = ActualizarPreparacionSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        accion = serializer.validated_data['accion']

        try:

            if accion == 'iniciar':

                repeticion, modificada = iniciar_repeticion(
                    repeticion.pk,
                    request.user
                )

            else:

                repeticion, modificada = finalizar_repeticion(
                    repeticion.pk,
                    request.user
                )

        except ErrorRepeticion as error:

            return responder_conflicto_operacion(error)

        return responder_operacion_pedido(
            repeticion,
            modificada,
            RepeticionPreparacionSerializer
        )


# =====================================================
# REPORTAR INCIDENCIA SOBRE UNA REPETICION
# =====================================================

class ReportarIncidenciaRepeticionView(APIView):

    permission_classes = [EsCocinero]

    parser_classes = [JSONParser]

    def post(self, request, repeticion_id):

        repeticion = get_object_or_404(
            RepeticionPreparacion,
            pk=repeticion_id,
            incidencia_origen__preparacion__responsable_id=request.user.pk
        )

        serializer = ReportarIncidenciaSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        datos = serializer.validated_data

        try:

            incidencia, creada = reportar_incidencia_repeticion(
                repeticion_id=repeticion.pk,
                usuario=request.user,
                clave_operacion=datos['clave_operacion'],
                tipo=datos['tipo'],
                descripcion=datos['descripcion']
            )

        except (ErrorIncidencia, ErrorRepeticion) as error:

            return responder_conflicto_operacion(error)

        return responder_operacion_pedido(
            incidencia,
            creada,
            IncidenciaPreparacionSerializer,
            creacion=True
        )