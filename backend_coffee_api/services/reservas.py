from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.db.models import F, Sum, DecimalField, ExpressionWrapper
from django.utils import timezone
from backend_coffee_api.models import Ingrediente, LoteInventario, ReservaInventario, DetalleReservaInventario, Pedido, DetallePedido
from backend_coffee_api.services.recetas import calcular_consumo_detalle, ErrorReceta

CERO = Decimal('0.000')

PRECISION = Decimal('0.001')

CANTIDAD_MAXIMA = Decimal('999999999.999')


ESTADOS_RESERVA_ACTIVA = (
    ReservaInventario.Estado.PENDIENTE,
    ReservaInventario.Estado.EN_REVISION,
    ReservaInventario.Estado.CONFIRMADA
)


class ErrorReserva(ValueError):

    pass


# =====================================================
# VALIDACIONES
# =====================================================

def validar_ingrediente_id(ingrediente_id):

    if (
        isinstance(ingrediente_id, bool)
        or not isinstance(ingrediente_id, int)
        or ingrediente_id <= 0
    ):

        raise ErrorReserva(
            'El identificador del ingrediente no es valido.'
        )

    return ingrediente_id


def validar_cantidad_reserva(cantidad, unidad):

    if isinstance(cantidad, bool):

        raise ErrorReserva(
            'La cantidad solicitada no es valida.'
        )

    try:

        cantidad = Decimal(str(cantidad))

    except (InvalidOperation, ValueError, TypeError):

        raise ErrorReserva(
            'La cantidad solicitada no es valida.'
        )

    if not cantidad.is_finite():

        raise ErrorReserva(
            'La cantidad solicitada debe ser finita.'
        )

    if cantidad <= CERO:

        raise ErrorReserva(
            'La cantidad solicitada debe ser mayor que cero.'
        )

    if cantidad > CANTIDAD_MAXIMA:

        raise ErrorReserva(
            'La cantidad solicitada supera el limite permitido.'
        )

    cantidad_normalizada = cantidad.quantize(PRECISION)

    if cantidad != cantidad_normalizada:

        raise ErrorReserva(
            'La cantidad admite un maximo de tres decimales.'
        )

    if (
        unidad == 'pza'
        and cantidad != cantidad.to_integral_value()
    ):

        raise ErrorReserva(
            'Los ingredientes por pieza requieren cantidades enteras.'
        )

    return cantidad_normalizada


# =====================================================
# CONSULTAR CANTIDADES RESERVADAS POR LOTE
# =====================================================

def consultar_reservas_por_lote(ingrediente_id):

    cantidad_pendiente = ExpressionWrapper(
        F('cantidad')
        - F('cantidad_consumida')
        - F('cantidad_liberada')
        - F('cantidad_reasignada'),
        output_field=DecimalField(
            max_digits=24,
            decimal_places=3
        )
    )

    reservas = (
        DetalleReservaInventario.objects.filter(
            lote__ingrediente_id=ingrediente_id
        )
        .order_by()
        .values('lote_id')
        .annotate(
            total_reservado=Sum(cantidad_pendiente)
        )
    )

    return {
        registro['lote_id']: registro['total_reservado']
        for registro in reservas
    }


# =====================================================
# CONSULTAR DISPONIBILIDAD
# =====================================================

def consultar_disponibilidad_ingrediente(ingrediente_id):

    ingrediente_id = validar_ingrediente_id(
        ingrediente_id
    )

    ingrediente = Ingrediente.objects.filter(
        pk=ingrediente_id
    ).first()

    if ingrediente is None:

        raise ErrorReserva(
            'El ingrediente solicitado no existe.'
        )

    hoy = timezone.localdate()

    lotes = list(
        LoteInventario.objects.filter(
            ingrediente_id=ingrediente_id
        ).order_by(
            F('fecha_caducidad').asc(nulls_last=True),
            'fecha_recepcion',
            'id'
        )
    )

    reservas_por_lote = consultar_reservas_por_lote(
        ingrediente_id
    )

    existencia_fisica = CERO

    existencia_vencida = CERO

    existencia_vigente = CERO

    existencia_reservada = CERO

    existencia_reservada_vigente = CERO

    existencia_reservada_vencida = CERO

    existencia_disponible = CERO

    resultado_lotes = []

    for lote in lotes:

        existencia = lote.existencia

        reservado = reservas_por_lote.get(
            lote.pk,
            CERO
        )

        if reservado < CERO or reservado > existencia:

            raise ErrorReserva(
                f'Inconsistencia de reservas en el lote {lote.codigo}.'
            )

        vencido = (
            lote.fecha_caducidad is not None
            and lote.fecha_caducidad <= hoy
        )

        existencia_fisica += existencia

        existencia_reservada += reservado

        disponible = CERO

        if vencido:

            existencia_vencida += existencia

            existencia_reservada_vencida += reservado

        else:

            existencia_vigente += existencia

            existencia_reservada_vigente += reservado

            if ingrediente.activo:

                disponible = existencia - reservado

                existencia_disponible += disponible

        resultado_lotes.append(
            {
                'lote_id': lote.pk,
                'codigo': lote.codigo,
                'ingrediente_id': ingrediente.pk,
                'unidad': ingrediente.unidad,
                'fecha_recepcion': lote.fecha_recepcion,
                'fecha_caducidad': lote.fecha_caducidad,
                'vencido': vencido,
                'existencia_fisica': existencia,
                'existencia_reservada': reservado,
                'existencia_disponible': disponible
            }
        )

    return {
        'ingrediente_id': ingrediente.pk,
        'nombre': ingrediente.nombre,
        'unidad': ingrediente.unidad,
        'activo': ingrediente.activo,
        'existencia_fisica': existencia_fisica,
        'existencia_vencida': existencia_vencida,
        'existencia_vigente': existencia_vigente,
        'existencia_reservada': existencia_reservada,
        'existencia_reservada_vigente': existencia_reservada_vigente,
        'existencia_reservada_vencida': existencia_reservada_vencida,
        'existencia_disponible': existencia_disponible,
        'lotes': resultado_lotes
    }


# =====================================================
# PLANIFICAR ASIGNACION FEFO
# =====================================================

def planificar_asignacion_fefo(ingrediente_id, cantidad):

    disponibilidad = consultar_disponibilidad_ingrediente(
        ingrediente_id
    )

    if not disponibilidad['activo']:

        raise ErrorReserva(
            f"El ingrediente {disponibilidad['nombre']} esta desactivado."
        )

    cantidad = validar_cantidad_reserva(
        cantidad,
        disponibilidad['unidad']
    )

    disponible = disponibilidad[
        'existencia_disponible'
    ]

    if cantidad > disponible:

        faltante = cantidad - disponible

        raise ErrorReserva(
            f"Existencias insuficientes de {disponibilidad['nombre']}. "
            f"Solicitado: {cantidad:.3f} {disponibilidad['unidad']}. "
            f"Disponible: {disponible:.3f} {disponibilidad['unidad']}. "
            f"Faltante: {faltante:.3f} {disponibilidad['unidad']}."
        )

    pendiente = cantidad

    asignaciones = []

    for lote in disponibilidad['lotes']:

        if pendiente == CERO:

            break

        disponible_lote = lote[
            'existencia_disponible'
        ]

        if disponible_lote <= CERO:

            continue

        cantidad_asignada = min(
            pendiente,
            disponible_lote
        )

        asignaciones.append(
            {
                'ingrediente_id': disponibilidad['ingrediente_id'],
                'lote_id': lote['lote_id'],
                'codigo_lote': lote['codigo'],
                'unidad': disponibilidad['unidad'],
                'cantidad': cantidad_asignada,
                'fecha_caducidad': lote['fecha_caducidad']
            }
        )

        pendiente -= cantidad_asignada

    if pendiente != CERO:

        raise ErrorReserva(
            'No fue posible completar la asignacion de lotes.'
        )

    return {
        'ingrediente_id': disponibilidad['ingrediente_id'],
        'nombre': disponibilidad['nombre'],
        'unidad': disponibilidad['unidad'],
        'cantidad_solicitada': cantidad,
        'cantidad_asignada': cantidad - pendiente,
        'existencia_disponible': disponible,
        'existencia_disponible_resultante': disponible - cantidad,
        'asignaciones': asignaciones
    }

# =====================================================
# REQUERIMIENTOS DE INVENTARIO POR PEDIDO
# =====================================================

def obtener_requerimientos_pedido(detalles):

    if not detalles:

        raise ErrorReserva(
            'El pedido no contiene productos.'
        )

    requerimientos = []

    for detalle in detalles:

        if not detalle.receta_snapshot:

            raise ErrorReserva(
                f'El detalle {detalle.pk} no tiene una receta historica.'
            )

        try:

            consumos = calcular_consumo_detalle(
                detalle.receta_snapshot,
                detalle.cantidad
            )

        except ErrorReceta as error:

            raise ErrorReserva(
                f'Receta invalida en el detalle {detalle.pk}: {error}'
            ) from error

        if not consumos:

            raise ErrorReserva(
                f'El detalle {detalle.pk} no tiene ingredientes configurados.'
            )

        ingredientes_registrados = set()

        for consumo in consumos:

            ingrediente_id = validar_ingrediente_id(
                consumo['ingrediente_id']
            )

            unidad = consumo['unidad']

            cantidad = validar_cantidad_reserva(
                consumo['cantidad_total'],
                unidad
            )

            if ingrediente_id in ingredientes_registrados:

                raise ErrorReserva(
                    f'Ingrediente duplicado en la receta del detalle {detalle.pk}.'
                )

            ingredientes_registrados.add(
                ingrediente_id
            )

            requerimientos.append(
                {
                    'detalle_pedido_id': detalle.pk,
                    'ingrediente_id': ingrediente_id,
                    'unidad': unidad,
                    'cantidad': cantidad
                }
            )

    return requerimientos


# =====================================================
# VALIDAR UNA RESERVA EXISTENTE
# =====================================================

def comprobar_reserva_existente(
    reserva,
    requerimientos
):

    if reserva.estado != ReservaInventario.Estado.PENDIENTE:

        raise ErrorReserva(
            f'El pedido ya tiene una reserva en estado {reserva.estado}.'
        )

    if reserva.plazo_agotado:

        raise ErrorReserva(
            'El plazo de la reserva ha terminado. '
            'Debe verificarse el resultado del pago.'
        )

    cantidades_esperadas = {}

    for requerimiento in requerimientos:

        clave = (
            requerimiento['detalle_pedido_id'],
            requerimiento['ingrediente_id'],
            requerimiento['unidad']
        )

        cantidades_esperadas[clave] = (
            requerimiento['cantidad']
        )

    asignaciones = list(
        DetalleReservaInventario.objects.select_for_update()
        .filter(
            reserva_id=reserva.pk
        )
        .order_by('pk')
    )

    if not asignaciones:

        raise ErrorReserva(
            'La reserva existente no contiene asignaciones.'
        )

    lotes = dict(
        LoteInventario.objects.filter(
            pk__in=[
                asignacion.lote_id
                for asignacion in asignaciones
            ]
        ).values_list(
            'pk',
            'ingrediente_id'
        )
    )

    cantidades_registradas = {}

    for asignacion in asignaciones:

        if (
            asignacion.cantidad_consumida != CERO
            or asignacion.cantidad_liberada != CERO
            or asignacion.cantidad_reasignada != CERO
        ):

            raise ErrorReserva(
                'La reserva pendiente contiene movimientos inconsistentes.'
            )

        if asignacion.lote_id not in lotes:

            raise ErrorReserva(
                'No fue posible verificar los lotes de la reserva existente.'
            )

        clave = (
            asignacion.detalle_pedido_id,
            lotes[asignacion.lote_id],
            asignacion.unidad
        )

        cantidades_registradas[clave] = (
            cantidades_registradas.get(
                clave,
                CERO
            )
            + asignacion.cantidad
        )

    if cantidades_registradas != cantidades_esperadas:

        raise ErrorReserva(
            'El contenido del pedido cambio despues de reservar inventario.'
        )

    return reserva, False


# =====================================================
# BLOQUEAR INGREDIENTES DEL PEDIDO
# =====================================================

def bloquear_ingredientes_reserva(requerimientos):

    identificadores = sorted(
        {
            requerimiento['ingrediente_id']
            for requerimiento in requerimientos
        }
    )

    ingredientes = {
        ingrediente.pk: ingrediente
        for ingrediente in (
            Ingrediente.objects.select_for_update()
            .filter(
                pk__in=identificadores
            )
            .order_by('pk')
        )
    }

    for requerimiento in requerimientos:

        ingrediente_id = requerimiento[
            'ingrediente_id'
        ]

        ingrediente = ingredientes.get(
            ingrediente_id
        )

        if ingrediente is None:

            raise ErrorReserva(
                f'El ingrediente {ingrediente_id} no existe.'
            )

        if not ingrediente.activo:

            raise ErrorReserva(
                f'El ingrediente {ingrediente.nombre} esta desactivado.'
            )

        if ingrediente.unidad != requerimiento['unidad']:

            raise ErrorReserva(
                f'La unidad de {ingrediente.nombre} no coincide '
                'con la receta historica.'
            )

    return ingredientes


# =====================================================
# BLOQUEAR LOTES Y CALCULAR DISPONIBILIDAD
# =====================================================

def obtener_lotes_bloqueados(ingredientes):

    lotes = list(
        LoteInventario.objects.select_for_update()
        .filter(
            ingrediente_id__in=list(
                ingredientes.keys()
            )
        )
        .order_by('pk')
    )

    lotes_por_id = {
        lote.pk: lote
        for lote in lotes
    }

    cantidades_reservadas = {}

    asignaciones = (
        DetalleReservaInventario.objects.select_for_update()
        .filter(
            lote_id__in=list(
                lotes_por_id.keys()
            )
        )
        .order_by('pk')
    )

    for asignacion in asignaciones:

        pendiente = asignacion.cantidad_pendiente

        if pendiente < CERO:

            raise ErrorReserva(
                'Se encontro una asignacion de reserva inconsistente.'
            )

        cantidades_reservadas[asignacion.lote_id] = (
            cantidades_reservadas.get(
                asignacion.lote_id,
                CERO
            )
            + pendiente
        )

    hoy = timezone.localdate()

    lotes_por_ingrediente = {
        ingrediente_id: []
        for ingrediente_id in ingredientes
    }

    for lote in lotes:

        reservado = cantidades_reservadas.get(
            lote.pk,
            CERO
        )

        ingrediente = ingredientes[
            lote.ingrediente_id
        ]

        if reservado > lote.existencia:

            raise ErrorReserva(
                f'Inconsistencia de reservas en el lote {lote.codigo}.'
            )

        if ingrediente.unidad == 'pza':

            if (
                lote.existencia != lote.existencia.to_integral_value()
                or reservado != reservado.to_integral_value()
            ):

                raise ErrorReserva(
                    f'El lote {lote.codigo} contiene cantidades '
                    'fraccionarias de piezas.'
                )

        vencido = (
            lote.fecha_caducidad is not None
            and lote.fecha_caducidad <= hoy
        )

        if vencido:

            continue

        disponible = lote.existencia - reservado

        if disponible <= CERO:

            continue

        lotes_por_ingrediente[
            lote.ingrediente_id
        ].append(
            {
                'lote': lote,
                'disponible': disponible
            }
        )

    for registros in lotes_por_ingrediente.values():

        registros.sort(
            key=lambda registro: (
                registro['lote'].fecha_caducidad is None,
                registro['lote'].fecha_caducidad
                or registro['lote'].fecha_recepcion,
                registro['lote'].fecha_recepcion,
                registro['lote'].pk
            )
        )

    return lotes_por_ingrediente


# =====================================================
# PLANIFICAR TODOS LOS DETALLES DEL PEDIDO
# =====================================================

def planificar_reserva_pedido(
    requerimientos,
    ingredientes,
    lotes_por_ingrediente
):

    asignaciones = []

    for requerimiento in requerimientos:

        ingrediente_id = requerimiento[
            'ingrediente_id'
        ]

        ingrediente = ingredientes[
            ingrediente_id
        ]

        pendiente = requerimiento[
            'cantidad'
        ]

        lotes = lotes_por_ingrediente[
            ingrediente_id
        ]

        disponible_total = sum(
            (
                registro['disponible']
                for registro in lotes
            ),
            CERO
        )

        if disponible_total < pendiente:

            faltante = pendiente - disponible_total

            raise ErrorReserva(
                f'Existencias insuficientes de {ingrediente.nombre}. '
                f'Detalle del pedido: {requerimiento["detalle_pedido_id"]}. '
                f'Requerido: {pendiente:.3f} {ingrediente.unidad}. '
                f'Disponible: {disponible_total:.3f} {ingrediente.unidad}. '
                f'Faltante: {faltante:.3f} {ingrediente.unidad}.'
            )

        for registro in lotes:

            if pendiente == CERO:

                break

            if registro['disponible'] <= CERO:

                continue

            cantidad = min(
                pendiente,
                registro['disponible']
            )

            asignaciones.append(
                {
                    'detalle_pedido_id': requerimiento[
                        'detalle_pedido_id'
                    ],
                    'lote_id': registro['lote'].pk,
                    'unidad': ingrediente.unidad,
                    'cantidad': cantidad
                }
            )

            registro['disponible'] -= cantidad

            pendiente -= cantidad

        if pendiente != CERO:

            raise ErrorReserva(
                f'No fue posible completar la reserva de {ingrediente.nombre}.'
            )

    return asignaciones


# =====================================================
# CREAR RESERVA TRANSACCIONAL
# =====================================================

@transaction.atomic
def reservar_inventario_pedido(pedido_id):

    if (
        isinstance(pedido_id, bool)
        or not isinstance(pedido_id, int)
        or pedido_id <= 0
    ):

        raise ErrorReserva(
            'El identificador del pedido no es valido.'
        )

    pedido = (
        Pedido.objects.select_for_update()
        .filter(
            pk=pedido_id
        )
        .first()
    )

    if pedido is None:

        raise ErrorReserva(
            'El pedido solicitado no existe.'
        )

    if pedido.pago_confirmado:

        raise ErrorReserva(
            'No se puede iniciar una reserva para un pedido ya pagado.'
        )

    if pedido.estado != 'pendiente':

        raise ErrorReserva(
            'El pedido no se encuentra en un estado valido para reservar.'
        )

    detalles = list(
        DetallePedido.objects.select_for_update()
        .filter(
            pedido_id=pedido.pk
        )
        .order_by('pk')
    )

    requerimientos = obtener_requerimientos_pedido(
        detalles
    )

    reserva_existente = (
        ReservaInventario.objects.select_for_update()
        .filter(
            pedido_id=pedido.pk
        )
        .first()
    )

    if reserva_existente is not None:

        return comprobar_reserva_existente(
            reserva_existente,
            requerimientos
        )

    ingredientes = bloquear_ingredientes_reserva(
        requerimientos
    )

    lotes_por_ingrediente = obtener_lotes_bloqueados(
        ingredientes
    )

    asignaciones = planificar_reserva_pedido(
        requerimientos,
        ingredientes,
        lotes_por_ingrediente
    )

    if not asignaciones:

        raise ErrorReserva(
            'No se generaron asignaciones de inventario.'
        )

    inicio = timezone.now()

    reserva = ReservaInventario.objects.create(
        pedido=pedido,
        estado=ReservaInventario.Estado.PENDIENTE,
        fecha_inicio=inicio,
        fecha_expiracion=inicio+timedelta(
            minutes=10
        )
    )

    detalles_reserva = [
        DetalleReservaInventario(
            reserva=reserva,
            detalle_pedido_id=asignacion[
                'detalle_pedido_id'
            ],
            lote_id=asignacion['lote_id'],
            unidad=asignacion['unidad'],
            cantidad=asignacion['cantidad']
        )
        for asignacion in asignaciones
    ]

    DetalleReservaInventario.objects.bulk_create(
        detalles_reserva
    )

    return reserva, True


# =====================================================
# BLOQUEAR RESERVA Y SUS ASIGNACIONES
# =====================================================

def bloquear_reserva_ciclo(
    pedido_id,
    *,
    incluir_lotes_alternativos=False
):

    if (
        isinstance(pedido_id, bool)
        or not isinstance(pedido_id, int)
        or pedido_id <= 0
    ):

        raise ErrorReserva(
            'El identificador del pedido no es valido.'
        )

    pedido = (
        Pedido.objects.select_for_update()
        .filter(pk=pedido_id)
        .first()
    )

    if pedido is None:

        raise ErrorReserva(
            'El pedido solicitado no existe.'
        )

    detalles_pedido = set(
        DetallePedido.objects.select_for_update()
        .filter(pedido_id=pedido.pk)
        .order_by('pk')
        .values_list('pk', flat=True)
    )

    reserva = (
        ReservaInventario.objects.select_for_update()
        .filter(pedido_id=pedido.pk)
        .first()
    )

    if reserva is None:

        raise ErrorReserva(
            'El pedido no tiene una reserva de inventario.'
        )

    referencias = list(
        DetalleReservaInventario.objects.filter(
            reserva_id=reserva.pk
        ).values_list(
            'pk',
            'lote_id',
            'lote__ingrediente_id'
        )
    )

    if not referencias:

        raise ErrorReserva(
            'La reserva no contiene asignaciones.'
        )

    ingrediente_ids = sorted(
        {
            referencia[2]
            for referencia in referencias
        }
    )

    lote_ids = sorted(
        {
            referencia[1]
            for referencia in referencias
        }
    )

    ingredientes = {
        ingrediente.pk: ingrediente
        for ingrediente in (
            Ingrediente.objects.select_for_update()
            .filter(pk__in=ingrediente_ids)
            .order_by('pk')
        )
    }

    # =============================================
    # BLOQUEAR LOTES EN ORDEN DETERMINISTA
    # =============================================

    consulta_lotes = LoteInventario.objects.select_for_update()

    if incluir_lotes_alternativos:

        consulta_lotes = consulta_lotes.filter(
            ingrediente_id__in=ingrediente_ids
        )

    else:

        consulta_lotes = consulta_lotes.filter(
            pk__in=lote_ids
        )

    lotes = {
        lote.pk: lote
        for lote in consulta_lotes.order_by('pk')
    }

    # =============================================
    # BLOQUEAR ASIGNACIONES
    # =============================================

    consulta_asignaciones = (
        DetalleReservaInventario.objects.select_for_update()
    )

    if incluir_lotes_alternativos:

        asignaciones_bloqueadas = list(
            consulta_asignaciones.filter(
                lote_id__in=list(lotes.keys())
            ).order_by('pk')
        )

        asignaciones = [
            asignacion
            for asignacion in asignaciones_bloqueadas
            if asignacion.reserva_id == reserva.pk
        ]

    else:

        asignaciones = list(
            consulta_asignaciones.filter(
                reserva_id=reserva.pk
            ).order_by('pk')
        )

    referencias_actuales = {
        (
            asignacion.pk,
            asignacion.lote_id,
            lotes[asignacion.lote_id].ingrediente_id
        )
        for asignacion in asignaciones
        if asignacion.lote_id in lotes
    }

    if (
        referencias_actuales != set(referencias)
        or len(referencias_actuales) != len(asignaciones)
    ):

        raise ErrorReserva(
            'Las asignaciones de la reserva cambiaron durante la operacion.'
        )

    for asignacion in asignaciones:

        if asignacion.detalle_pedido_id not in detalles_pedido:

            raise ErrorReserva(
                'Una asignacion no pertenece al pedido de la reserva.'
            )

        lote = lotes[asignacion.lote_id]

        ingrediente = ingredientes.get(
            lote.ingrediente_id
        )

        if ingrediente is None:

            raise ErrorReserva(
                'No fue posible verificar el ingrediente reservado.'
            )

        if asignacion.unidad != ingrediente.unidad:

            raise ErrorReserva(
                'La unidad de una asignacion es inconsistente.'
            )

        if asignacion.cantidad_pendiente < CERO:

            raise ErrorReserva(
                'La reserva contiene cantidades pendientes invalidas.'
            )

        # Utilizar los objetos recuperados mediante
        # las consultas que adquirieron los bloqueos.

        lote.ingrediente = ingrediente

        asignacion.lote = lote

    if reserva.es_terminal:

        if any(
            asignacion.cantidad_pendiente != CERO
            for asignacion in asignaciones
        ):

            raise ErrorReserva(
                'La reserva terminal contiene cantidades pendientes.'
            )

    return pedido, reserva, asignaciones

# =====================================================
# VALIDAR MOTIVO DE CIERRE O LIBERACION
# =====================================================

def validar_motivo_reserva(motivo):

    if not isinstance(motivo, str):

        raise ErrorReserva(
            'El motivo de la operacion no es valido.'
        )

    motivo = motivo.strip()

    if not motivo:

        raise ErrorReserva(
            'Es necesario especificar el motivo de la operacion.'
        )

    if len(motivo) > 255:

        raise ErrorReserva(
            'El motivo no puede superar los 255 caracteres.'
        )

    return motivo


# =====================================================
# VALIDAR RESERVA SIN CONSUMOS NI LIBERACIONES
# =====================================================

def validar_reserva_sin_movimientos(asignaciones):

    for asignacion in asignaciones:

        if (
            asignacion.cantidad_consumida != CERO
            or asignacion.cantidad_liberada != CERO
            or asignacion.cantidad_reasignada != CERO
        ):

            raise ErrorReserva(
                'Una reserva sin confirmar contiene cantidades '
                'consumidas,liberadas o reasignadas.'
            )


# =====================================================
# CONSULTAR RESERVAS CON PLAZO AGOTADO
# =====================================================

def consultar_reservas_expiradas(limite=100):

    if (
        isinstance(limite, bool)
        or not isinstance(limite, int)
        or limite < 1
        or limite > 1000
    ):

        raise ErrorReserva(
            'El limite de consulta debe estar entre 1 y 1000.'
        )

    ahora = timezone.now()

    return list(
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
        .values_list(
            'pedido_id',
            flat=True
        )[:limite]
    )


# =====================================================
# MARCAR RESERVA EN REVISION
# =====================================================

@transaction.atomic
def marcar_reserva_en_revision(pedido_id):

    pedido, reserva, asignaciones = bloquear_reserva_ciclo(
        pedido_id
    )

    if pedido.pago_confirmado:

        raise ErrorReserva(
            'El pedido tiene un pago confirmado. '
            'Debe confirmarse su reserva.'
        )

    if reserva.estado not in (
        ReservaInventario.Estado.PENDIENTE,
        ReservaInventario.Estado.EN_REVISION
    ):

        raise ErrorReserva(
            f'No se puede revisar una reserva en estado {reserva.estado}.'
        )

    validar_reserva_sin_movimientos(
        asignaciones
    )

    if not reserva.plazo_agotado:

        raise ErrorReserva(
            'El plazo de la reserva todavia no ha terminado.'
        )

    if reserva.estado == ReservaInventario.Estado.EN_REVISION:

        return reserva, False

    reserva.estado = (
        ReservaInventario.Estado.EN_REVISION
    )

    reserva.save(
        update_fields=[
            'estado',
            'update'
        ]
    )

    return reserva, True


# =====================================================
# CONFIRMAR RESERVA
# =====================================================

@transaction.atomic
def confirmar_reserva(pedido_id):

    pedido, reserva, asignaciones = bloquear_reserva_ciclo(
        pedido_id
    )

    if not pedido.pago_confirmado:

        raise ErrorReserva(
            'No se puede confirmar la reserva sin un pago confirmado.'
        )

    if reserva.estado == ReservaInventario.Estado.CONFIRMADA:

        return reserva, False

    if reserva.estado not in (
        ReservaInventario.Estado.PENDIENTE,
        ReservaInventario.Estado.EN_REVISION
    ):

        raise ErrorReserva(
            f'No se puede confirmar una reserva en estado {reserva.estado}.'
        )

    validar_reserva_sin_movimientos(
        asignaciones
    )

    reserva.estado = (
        ReservaInventario.Estado.CONFIRMADA
    )

    reserva.fecha_confirmacion = timezone.now()

    reserva.save(
        update_fields=[
            'estado',
            'fecha_confirmacion',
            'update'
        ]
    )

    return reserva, True


# =====================================================
# LIBERAR RESERVA
# =====================================================

@transaction.atomic
def liberar_reserva(
    pedido_id,
    motivo,
    *,
    pago_descartado=False,
    cancelacion_autorizada=False
):

    motivo = validar_motivo_reserva(
        motivo
    )

    if (
        not isinstance(pago_descartado, bool)
        or not isinstance(cancelacion_autorizada, bool)
    ):

        raise ErrorReserva(
            'La confirmacion de liberacion no es valida.'
        )

    if pago_descartado == cancelacion_autorizada:

        raise ErrorReserva(
            'Debe especificarse una unica causa de liberacion: '
            'pago descartado o cancelacion autorizada.'
        )

    pedido, reserva, asignaciones = bloquear_reserva_ciclo(
        pedido_id
    )

    # -------------------------------------------------
    # RESERVAS SIN PAGO APROBADO
    # -------------------------------------------------

    if pago_descartado:

        if pedido.pago_confirmado:

            raise ErrorReserva(
                'No se puede descartar el pago de un pedido pagado.'
            )

        if reserva.estado == ReservaInventario.Estado.LIBERADA:

            if reserva.motivo_cierre != motivo:

                raise ErrorReserva(
                    'La reserva ya fue liberada por otro motivo.'
                )

            return reserva, False

        if reserva.estado not in (
            ReservaInventario.Estado.PENDIENTE,
            ReservaInventario.Estado.EN_REVISION
        ):

            raise ErrorReserva(
                f'No se puede liberar sin pago una reserva '
                f'en estado {reserva.estado}.'
            )

        validar_reserva_sin_movimientos(
            asignaciones
        )

        estado_final = (
            ReservaInventario.Estado.LIBERADA
        )

    # -------------------------------------------------
    # CANCELACIONES AUTORIZADAS DE PEDIDOS CONFIRMADOS
    # -------------------------------------------------

    else:

        if reserva.estado == ReservaInventario.Estado.CERRADA:

            if reserva.motivo_cierre != motivo:

                raise ErrorReserva(
                    'La reserva ya fue cerrada por otro motivo.'
                )

            return reserva, False

        if reserva.estado != ReservaInventario.Estado.CONFIRMADA:

            raise ErrorReserva(
                'La cancelacion de una reserva pagada requiere '
                'una reserva confirmada.'
            )

        estado_final = (
            ReservaInventario.Estado.CERRADA
        )

    # -------------------------------------------------
    # LIBERAR EXCLUSIVAMENTE LO QUE SIGUE COMPROMETIDO
    # -------------------------------------------------

    asignaciones_modificadas = []

    ahora = timezone.now()

    for asignacion in asignaciones:

        pendiente = asignacion.cantidad_pendiente

        if pendiente == CERO:

            continue

        asignacion.cantidad_liberada += pendiente

        asignacion.update = ahora

        asignaciones_modificadas.append(
            asignacion
        )

    if asignaciones_modificadas:

        DetalleReservaInventario.objects.bulk_update(
            asignaciones_modificadas,
            [
                'cantidad_liberada',
                'update'
            ]
        )

    if any(
        asignacion.cantidad_pendiente != CERO
        for asignacion in asignaciones
    ):

        raise ErrorReserva(
            'No fue posible liberar todas las cantidades pendientes.'
        )

    reserva.estado = estado_final

    reserva.fecha_cierre = ahora

    reserva.motivo_cierre = motivo

    reserva.save(
        update_fields=[
            'estado',
            'fecha_cierre',
            'motivo_cierre',
            'update'
        ]
    )

    return reserva, True


# =====================================================
# CERRAR RESERVA SIN CANTIDADES PENDIENTES
# =====================================================

@transaction.atomic
def cerrar_reserva(
    pedido_id,
    motivo='Reserva completada'
):

    motivo = validar_motivo_reserva(
        motivo
    )

    pedido, reserva, asignaciones = bloquear_reserva_ciclo(
        pedido_id
    )

    if reserva.estado == ReservaInventario.Estado.CERRADA:

        if reserva.motivo_cierre != motivo:

            raise ErrorReserva(
                'La reserva ya fue cerrada por otro motivo.'
            )

        return reserva, False

    if reserva.estado != ReservaInventario.Estado.CONFIRMADA:

        raise ErrorReserva(
            'Solo se puede cerrar una reserva confirmada.'
        )

    if any(
        asignacion.cantidad_pendiente != CERO
        for asignacion in asignaciones
    ):

        raise ErrorReserva(
            'La reserva todavia tiene cantidades pendientes.'
        )

    reserva.estado = (
        ReservaInventario.Estado.CERRADA
    )

    reserva.fecha_cierre = timezone.now()

    reserva.motivo_cierre = motivo

    reserva.save(
        update_fields=[
            'estado',
            'fecha_cierre',
            'motivo_cierre',
            'update'
        ]
    )

    return reserva, True