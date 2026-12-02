from decimal import Decimal
from collections import defaultdict

from django.db import transaction
from django.utils import timezone

from backend_coffee_api.models import Pedido, DetallePedido, Preparacion, Ingrediente, LoteInventario, MovimientoInventario, ReservaInventario

from backend_coffee_api.services.recetas import ErrorReceta, calcular_consumo_detalle

from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo, validar_cantidad_reserva, cerrar_reserva

from backend_coffee_api.services.inventario import ErrorInventario, validar_existencia, obtener_cantidad_comprometida_lote


CERO = Decimal('0.000')


class ErrorConsumo(ValueError):

    pass


# =====================================================
# OBTENER REQUERIMIENTOS POR PREPARACION
# =====================================================

def obtener_requerimientos_preparacion(detalle):

    try:

        requerimientos = calcular_consumo_detalle(
            detalle.receta_snapshot,
            1
        )

        resultado = {}

        for requerimiento in requerimientos:

            ingrediente_id = requerimiento['ingrediente_id']

            unidad = requerimiento['unidad']

            cantidad = validar_cantidad_reserva(
                requerimiento['cantidad_total'],
                unidad
            )

            if ingrediente_id in resultado:

                raise ErrorConsumo(
                    'La receta contiene ingredientes duplicados.'
                )

            resultado[ingrediente_id] = {
                'unidad': unidad,
                'cantidad': cantidad
            }

        if not resultado:

            raise ErrorConsumo(
                'La preparación no tiene ingredientes configurados.'
            )

        return resultado

    except (ErrorReceta, ErrorReserva) as error:

        raise ErrorConsumo(
            str(error)
        ) from error


# =====================================================
# VALIDAR ASIGNACIONES Y CONSUMOS PREVIOS
# =====================================================

def validar_asignaciones_consumo(
    detalle,
    asignaciones,
    requerimientos
):

    cantidades_asignadas = defaultdict(
        lambda: CERO
    )

    consumos_registrados = defaultdict(
        lambda: CERO
    )

    asignaciones_por_lote = {}

    for asignacion in asignaciones:

        lote = asignacion.lote

        ingrediente_id = lote.ingrediente_id

        requerimiento = requerimientos.get(
            ingrediente_id
        )

        if requerimiento is None:

            raise ErrorConsumo(
                'La reserva contiene un ingrediente ajeno a la receta.'
            )

        if asignacion.unidad != requerimiento['unidad']:

            raise ErrorConsumo(
                'La unidad de la reserva no coincide con la receta.'
            )

        if asignacion.cantidad_pendiente < CERO:

            raise ErrorConsumo(
                'La reserva contiene cantidades pendientes inconsistentes.'
            )

        cantidades_asignadas[ingrediente_id] += (
            asignacion.cantidad_neta
        )

        asignaciones_por_lote[lote.pk] = asignacion

    for ingrediente_id, requerimiento in requerimientos.items():

        cantidad_esperada = (
            requerimiento['cantidad']
            * detalle.cantidad
        )

        if cantidades_asignadas[ingrediente_id] != cantidad_esperada:

            raise ErrorConsumo(
                'Las cantidades reservadas no coinciden con la receta histórica.'
            )

    movimientos = list(
        MovimientoInventario.objects.filter(
            preparacion__detalle_id=detalle.pk
        ).order_by('pk')
    )

    for movimiento in movimientos:

        if movimiento.tipo != MovimientoInventario.Tipo.CONSUMO:

            raise ErrorConsumo(
                'Se encontró un movimiento incompatible con una preparación.'
            )

        if movimiento.lote_id not in asignaciones_por_lote:

            raise ErrorConsumo(
                'Existe un consumo asociado a un lote no reservado.'
            )

        if movimiento.cantidad >= CERO:

            raise ErrorConsumo(
                'El movimiento de consumo contiene una cantidad inválida.'
            )

        consumos_registrados[movimiento.lote_id] += (
            -movimiento.cantidad
        )

    for asignacion in asignaciones:

        if asignacion.cantidad_consumida != consumos_registrados[
            asignacion.lote_id
        ]:

            raise ErrorConsumo(
                'La cantidad consumida no coincide con los movimientos registrados.'
            )

    return movimientos


# =====================================================
# VALIDAR CONSUMO ANTERIOR DE LA PREPARACION
# =====================================================

def verificar_consumo_existente(
    movimientos,
    asignaciones,
    requerimientos
):

    ingredientes_por_lote = {
        asignacion.lote_id: asignacion.lote.ingrediente_id
        for asignacion in asignaciones
    }

    cantidades = defaultdict(
        lambda: CERO
    )

    for movimiento in movimientos:

        ingrediente_id = ingredientes_por_lote.get(
            movimiento.lote_id
        )

        if ingrediente_id is None:

            raise ErrorConsumo(
                'El consumo anterior contiene un lote no autorizado.'
            )

        cantidades[ingrediente_id] += (
            -movimiento.cantidad
        )

    esperadas = {
        ingrediente_id: requerimiento['cantidad']
        for ingrediente_id, requerimiento in requerimientos.items()
    }

    if dict(cantidades) != esperadas:

        raise ErrorConsumo(
            'El consumo anterior de la preparación está incompleto o es inconsistente.'
        )


# =====================================================
# PLANIFICAR CONSUMO SOBRE LOTES RESERVADOS
# =====================================================

def planificar_consumo_preparacion(
    asignaciones,
    requerimientos
):

    hoy = timezone.localdate()

    plan = []

    asignaciones_ordenadas = sorted(
        asignaciones,
        key=lambda asignacion: (
            asignacion.lote.fecha_caducidad is None,
            asignacion.lote.fecha_caducidad or hoy,
            asignacion.lote.fecha_recepcion,
            asignacion.lote_id
        )
    )

    for ingrediente_id, requerimiento in requerimientos.items():

        pendiente = requerimiento['cantidad']

        for asignacion in asignaciones_ordenadas:

            lote = asignacion.lote

            if lote.ingrediente_id != ingrediente_id:

                continue

            if asignacion.cantidad_pendiente <= CERO:

                continue

            if pendiente == CERO:

                break

            ingrediente = lote.ingrediente

            if not ingrediente.activo:

                raise ErrorConsumo(
                    f'El ingrediente {ingrediente.nombre} está desactivado.'
                )

            if ingrediente.unidad != asignacion.unidad:

                raise ErrorConsumo(
                    f'La unidad del ingrediente {ingrediente.nombre} ha cambiado.'
                )

            if (
                lote.fecha_caducidad is not None
                and lote.fecha_caducidad <= hoy
            ):

                raise ErrorConsumo(
                    f'El lote {lote.codigo} está vencido. '
                    'Se requiere revisión del administrador.'
                )

            cantidad = min(
                pendiente,
                asignacion.cantidad_pendiente
            )

            plan.append({
                'asignacion': asignacion,
                'cantidad': cantidad
            })

            pendiente -= cantidad

        if pendiente > CERO:

            raise ErrorConsumo(
                f'La reserva no tiene mercancía suficiente '
                f'para el ingrediente {ingrediente_id}.'
            )

    return plan


# =====================================================
# REGISTRAR MOVIMIENTO DE CONSUMO
# =====================================================

def registrar_consumo_lote(
    asignacion,
    preparacion,
    usuario,
    cantidad
):

    lote = asignacion.lote

    if cantidad <= CERO:

        raise ErrorConsumo(
            'La cantidad de consumo debe ser mayor que cero.'
        )

    if cantidad > asignacion.cantidad_pendiente:

        raise ErrorConsumo(
            'El consumo supera la cantidad pendiente de la asignación.'
        )

    try:

        comprometido = obtener_cantidad_comprometida_lote(
            lote.pk
        )

        existencia_anterior = lote.existencia

        existencia_posterior = (
            existencia_anterior-cantidad
        )

        validar_existencia(
            existencia_posterior,
            lote.ingrediente
        )

        if comprometido > existencia_anterior:

            raise ErrorConsumo(
                f'El lote {lote.codigo} presenta existencias inconsistentes.'
            )

        comprometido_resultante = (
            comprometido-cantidad
        )

        if comprometido_resultante < CERO:

            raise ErrorConsumo(
                'El consumo supera la mercancía comprometida.'
            )

        if existencia_posterior < comprometido_resultante:

            raise ErrorConsumo(
                'El consumo afecta mercancía reservada para otros pedidos.'
            )

        movimiento = MovimientoInventario.objects.create(
            lote=lote,
            usuario=usuario,
            preparacion=preparacion,
            tipo=MovimientoInventario.Tipo.CONSUMO,
            cantidad=-cantidad,
            existencia_anterior=existencia_anterior,
            existencia_posterior=existencia_posterior,
            motivo=f'Consumo de preparación #{preparacion.pk}'
        )

        lote.existencia = existencia_posterior

        lote.save(
            update_fields=[
                'existencia',
                'update'
            ]
        )

        asignacion.cantidad_consumida += cantidad

        asignacion.save(
            update_fields=[
                'cantidad_consumida',
                'update'
            ]
        )

        return movimiento

    except ErrorInventario as error:

        raise ErrorConsumo(
            str(error)
        ) from error


# =====================================================
# CONSUMIR INVENTARIO POR PREPARACION
# =====================================================

@transaction.atomic
def consumir_inventario_preparacion(
    preparacion_id,
    usuario
):

    if (
        isinstance(preparacion_id, bool)
        or not isinstance(preparacion_id, int)
        or preparacion_id <= 0
    ):

        raise ErrorConsumo(
            'El identificador de la preparación no es válido.'
        )

    if (
        usuario is None
        or usuario.pk is None
        or not usuario.is_active
    ):

        raise ErrorConsumo(
            'El usuario del consumo no es válido.'
        )

    # Obtener referencias iniciales sin bloquear
    # todavía la preparación.

    referencia = Preparacion.objects.filter(
        pk=preparacion_id
    ).values(
        'detalle_id',
        'detalle__pedido_id'
    ).first()

    if referencia is None:

        raise ErrorConsumo(
            'La preparación no existe.'
        )

    pedido_id = referencia['detalle__pedido_id']

    try:

        pedido, reserva, asignaciones = bloquear_reserva_ciclo(
            pedido_id
        )

    except ErrorReserva as error:

        raise ErrorConsumo(
            str(error)
        ) from error

    # Los bloqueos del pedido, ingredientes, lotes y
    # asignaciones ya fueron adquiridos por el servicio
    # de reservas. Ahora podemos bloquear la preparación.

    preparacion = Preparacion.objects.select_for_update().filter(
        pk=preparacion_id
    ).first()

    if (
        preparacion is None
        or preparacion.detalle_id != referencia['detalle_id']
    ):

        raise ErrorConsumo(
            'La preparación fue modificada durante el consumo.'
        )

    if preparacion.cancelada:

        raise ErrorConsumo(
            'La preparación está cancelada.'
        )

    detalle = DetallePedido.objects.get(
        pk=preparacion.detalle_id
    )

    if detalle.pedido_id != pedido.pk:

        raise ErrorConsumo(
            'La preparación no pertenece al pedido reservado.'
        )

    if (
        preparacion.numero_unidad < 1
        or preparacion.numero_unidad > detalle.cantidad
    ):

        raise ErrorConsumo(
            'El número de unidad de la preparación no es válido.'
        )

    if not pedido.pago_confirmado:

        raise ErrorConsumo(
            'El pedido no tiene un pago confirmado.'
        )

    asignaciones_detalle = [
        asignacion
        for asignacion in asignaciones
        if asignacion.detalle_pedido_id == detalle.pk
    ]

    if not asignaciones_detalle:

        raise ErrorConsumo(
            'El detalle del pedido no tiene inventario reservado.'
        )

    # Obtener los datos vigentes de los lotes e ingredientes
    # que ya fueron bloqueados durante el ciclo de reserva.

    lotes = LoteInventario.objects.filter(
        pk__in=[
            asignacion.lote_id
            for asignacion in asignaciones_detalle
        ]
    ).select_related('ingrediente').in_bulk()

    for asignacion in asignaciones_detalle:

        asignacion.lote = lotes[
            asignacion.lote_id
        ]

    requerimientos = obtener_requerimientos_preparacion(
        detalle
    )

    movimientos_detalle = validar_asignaciones_consumo(
        detalle,
        asignaciones_detalle,
        requerimientos
    )

    movimientos_existentes = [
        movimiento
        for movimiento in movimientos_detalle
        if movimiento.preparacion_id == preparacion.pk
    ]

    # =============================================
    # REINTENTO IDEMPOTENTE
    # =============================================

    if movimientos_existentes:

        if reserva.estado not in (
            ReservaInventario.Estado.CONFIRMADA,
            ReservaInventario.Estado.CERRADA
        ):

            raise ErrorConsumo(
                'El consumo anterior pertenece a una reserva inconsistente.'
            )

        verificar_consumo_existente(
            movimientos_existentes,
            asignaciones_detalle,
            requerimientos
        )

        return movimientos_existentes, False

    # =============================================
    # VALIDAR NUEVO CONSUMO
    # =============================================

    if reserva.estado != ReservaInventario.Estado.CONFIRMADA:

        raise ErrorConsumo(
            'La reserva no está confirmada.'
        )

    if pedido.estado not in (
        Pedido.Estado.PENDIENTE,
        Pedido.Estado.PREPARACION
    ):

        raise ErrorConsumo(
            'El estado del pedido no permite iniciar un consumo.'
        )

    if preparacion.estado != Preparacion.Estado.PENDIENTE:

        raise ErrorConsumo(
            'La preparación no está pendiente de inicio.'
        )

    # =============================================
    # CALCULAR CONSUMO COMPLETO
    # =============================================

    plan = planificar_consumo_preparacion(
        asignaciones_detalle,
        requerimientos
    )

    movimientos = []

    # =============================================
    # REALIZAR CONSUMO DEFINITIVO
    # =============================================

    for item in plan:

        movimiento = registrar_consumo_lote(
            asignacion=item['asignacion'],
            preparacion=preparacion,
            usuario=usuario,
            cantidad=item['cantidad']
        )

        movimientos.append(movimiento)

    # =============================================
    # CERRAR RESERVA CUANDO NO EXISTA PENDIENTE
    # =============================================

    if all(
        asignacion.cantidad_pendiente == CERO
        for asignacion in asignaciones
    ):

        try:

            cerrar_reserva(
                pedido.pk,
                'Consumo de inventario completado'
            )

        except ErrorReserva as error:

            raise ErrorConsumo(
                str(error)
            ) from error

    return movimientos, True