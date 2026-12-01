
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

                    estados = list(
                        Preparacion.objects.filter(
                            detalle__pedido_id=pedido.pk,
                            cancelada=False
                        ).values_list(
                            'estado',
                            flat=True
                        )
                    )

                    if not estados:

                        raise ErrorConsumo(
                            'El pedido no tiene preparaciones registradas.'
                        )

                    if all(
                        estado == Preparacion.Estado.LISTO
                        for estado in estados
                    ):

                        nuevo_estado = Pedido.Estado.LISTO

                    elif all(
                        estado == Preparacion.Estado.PENDIENTE
                        for estado in estados
                    ):

                        nuevo_estado = Pedido.Estado.PENDIENTE

                    else:

                        nuevo_estado = Pedido.Estado.PREPARACION

                    if pedido.estado != nuevo_estado:

                        pedido.estado = nuevo_estado

                        pedido.save(
                            update_fields=[
                                'estado',
                                'update'
                            ]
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