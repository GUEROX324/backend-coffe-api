from django.db import transaction
from backend_coffee_api.models import IncidenciaPreparacion
from backend_coffee_api.models import Pedido, DetallePedido, Preparacion, ReservaInventario
from backend_coffee_api.models import RepeticionPreparacion
from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo
from backend_coffee_api.services.repeticiones import ErrorRepeticion, obtener_estado_operativo_preparacion, validar_repeticion_para_entrega, validar_repeticiones_canceladas
from backend_coffee_api.services.consumos import ErrorConsumo, obtener_requerimientos_preparacion, validar_asignaciones_consumo, verificar_consumo_existente


class ErrorEntrega(ValueError):

    pass


def validar_preparaciones_entrega(pedido):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorEntrega(
            'La validación de entrega requiere una transacción.'
        )

    if not pedido.pago_confirmado:

        raise ErrorEntrega(
            'El pedido no tiene un pago confirmado.'
        )

    if pedido.estado != Pedido.Estado.LISTO:

        raise ErrorEntrega(
            'El pedido no está listo para entregarse.'
        )

    existe_reserva = ReservaInventario.objects.filter(
        pedido=pedido
    ).exists()

    controlar_inventario = (
        pedido.requiere_reserva_inventario
        or existe_reserva
    )

    asignaciones = []

    if controlar_inventario:

        if not existe_reserva:

            raise ErrorEntrega(
                'El pedido requiere una reserva de inventario.'
            )

        try:

            pedido, reserva, asignaciones = bloquear_reserva_ciclo(
                pedido.pk
            )

        except ErrorReserva as error:

            raise ErrorEntrega(
                str(error)
            ) from error

        if reserva.estado != ReservaInventario.Estado.CERRADA:

            raise ErrorEntrega(
                'La reserva de inventario no está cerrada.'
            )

        if not asignaciones:

            raise ErrorEntrega(
                'La reserva no tiene asignaciones registradas.'
            )

    detalles = list(
        DetallePedido.objects.filter(
            pedido=pedido
        ).order_by('pk')
    )

    preparaciones = list(
        Preparacion.objects.select_for_update()
        .filter(detalle__pedido=pedido)
        .order_by('pk')
    )

    if not detalles or not preparaciones:

        raise ErrorEntrega(
            'El pedido no tiene productos o preparaciones.'
        )

    activas = [
        preparacion
        for preparacion in preparaciones
        if not preparacion.cancelada
    ]

    if not activas:

        raise ErrorEntrega(
            'El pedido no tiene unidades activas para entregar.'
        )

    if IncidenciaPreparacion.objects.filter(
        preparacion_id__in=[
            preparacion.pk
            for preparacion in activas
        ],
        estado=IncidenciaPreparacion.Estado.PENDIENTE
    ).exists():

        raise ErrorEntrega(
            'El pedido tiene incidencias pendientes de resolución.'
        )


    if any(
        obtener_estado_operativo_preparacion(preparacion)
        != Preparacion.Estado.LISTO
        for preparacion in activas
    ):

        raise ErrorEntrega(
            'Todavía existen preparaciones o repeticiones activas pendientes de finalizar.'
        )

    try:

        for preparacion in preparaciones:

            if preparacion.cancelada:

                validar_repeticiones_canceladas(
                    preparacion,
                    controlar_inventario
                )

            else:

                validar_repeticion_para_entrega(
                    preparacion,
                    controlar_inventario
                )

    except (ErrorRepeticion, ErrorConsumo) as error:

        raise ErrorEntrega(
            str(error)
        ) from error

    for detalle in detalles:

        unidades = [
            preparacion
            for preparacion in preparaciones
            if preparacion.detalle_id == detalle.pk
        ]

        numeros = sorted(
            preparacion.numero_unidad
            for preparacion in unidades
        )

        if numeros != list(
            range(1, detalle.cantidad + 1)
        ):

            raise ErrorEntrega(
                'Las preparaciones no coinciden con la cantidad original.'
            )

        if not controlar_inventario:

            continue

        asignaciones_detalle = [
            asignacion
            for asignacion in asignaciones
            if asignacion.detalle_pedido_id == detalle.pk
        ]

        try:

            requerimientos = obtener_requerimientos_preparacion(
                detalle
            )

            movimientos = validar_asignaciones_consumo(
                detalle,
                asignaciones_detalle,
                requerimientos
            )

            for preparacion in unidades:

                movimientos_unidad = [
                    movimiento
                    for movimiento in movimientos
                    if movimiento.preparacion_id == preparacion.pk
                ]

                if (
                    preparacion.cancelada
                    and preparacion.estado == Preparacion.Estado.PENDIENTE
                ):

                    if movimientos_unidad:

                        raise ErrorEntrega(
                            'Una unidad cancelada sin iniciar presenta consumos.'
                        )

                    continue

                verificar_consumo_existente(
                    movimientos_unidad,
                    asignaciones_detalle,
                    requerimientos
                )

        except ErrorConsumo as error:

            raise ErrorEntrega(
                str(error)
            ) from error

    return activas