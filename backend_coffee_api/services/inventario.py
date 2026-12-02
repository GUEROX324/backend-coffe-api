from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from backend_coffee_api.models import Ingrediente, LoteInventario, MovimientoInventario
from backend_coffee_api.services.recetas import convertir_cantidad, ErrorReceta, CANTIDAD_MAXIMA
from backend_coffee_api.models import DetalleReservaInventario

# =====================================================
# CONFIGURACIÓN DEL INVENTARIO
# =====================================================

CERO = Decimal('0.000')


class ErrorInventario(ValueError):
    pass


# =====================================================
# NORMALIZAR CANTIDADES
# =====================================================

def normalizar_cantidad(cantidad, unidad, ingrediente):

    try:
        return convertir_cantidad(
            cantidad,
            unidad or ingrediente.unidad,
            ingrediente.unidad
        )

    except ErrorReceta as error:
        raise ErrorInventario(str(error)) from error


# =====================================================
# VALIDAR MOTIVO
# =====================================================

def validar_motivo(motivo):

    motivo = motivo.strip()

    if not motivo:
        raise ErrorInventario(
            'Debes proporcionar el motivo del movimiento.'
        )

    if len(motivo) > 255:
        raise ErrorInventario(
            'El motivo supera la longitud permitida.'
        )

    return motivo


# =====================================================
# VALIDAR EXISTENCIA RESULTANTE
# =====================================================

def validar_existencia(existencia, ingrediente):

    if existencia < CERO:
        raise ErrorInventario(
            f'Existencias insuficientes de {ingrediente.nombre}.'
        )

    if existencia > CANTIDAD_MAXIMA:
        raise ErrorInventario(
            'La existencia supera el límite permitido.'
        )

    if ingrediente.unidad == 'pza':
        if existencia != existencia.to_integral_value():
            raise ErrorInventario(
                'Las existencias en piezas deben ser enteras.'
            )


# =====================================================
# REGISTRAR MOVIMIENTO INTERNO
# =====================================================

def aplicar_movimiento(lote, usuario, tipo, cantidad, motivo):

    existencia_anterior = lote.existencia
    existencia_posterior = existencia_anterior + cantidad

    validar_existencia(
        existencia_posterior,
        lote.ingrediente
    )

    if (
        tipo in (
            MovimientoInventario.Tipo.MERMA,
            MovimientoInventario.Tipo.AJUSTE
        )
        and existencia_posterior < existencia_anterior
    ):

        validar_existencia_no_comprometida(
            lote,
            existencia_posterior
        )

    movimiento = MovimientoInventario.objects.create(
        lote=lote,
        usuario=usuario,
        tipo=tipo,
        cantidad=cantidad,
        existencia_anterior=existencia_anterior,
        existencia_posterior=existencia_posterior,
        motivo=motivo
    )

    lote.existencia = existencia_posterior

    lote.save(
        update_fields=['existencia', 'update']
    )

    return movimiento

# =====================================================
# REGISTRAR ENTRADA DE UN NUEVO LOTE
# =====================================================

@transaction.atomic
def registrar_entrada(
    usuario,
    ingrediente_id,
    codigo,
    cantidad,
    motivo,
    unidad=None,
    fecha_recepcion=None,
    fecha_caducidad=None
):

    ingrediente = Ingrediente.objects.select_for_update().get(
        pk=ingrediente_id
    )

    if not ingrediente.activo:
        raise ErrorInventario(
            'No puedes registrar entradas de un ingrediente desactivado.'
        )

    codigo = codigo.strip()

    if not codigo or len(codigo) > 100:
        raise ErrorInventario(
            'El código del lote no es válido.'
        )

    motivo = validar_motivo(motivo)

    hoy = timezone.localdate()
    fecha_recepcion = fecha_recepcion or hoy

    if fecha_recepcion > hoy:
        raise ErrorInventario(
            'La fecha de recepción no puede ser futura.'
        )

    if fecha_caducidad is not None:

        if fecha_caducidad < fecha_recepcion:
            raise ErrorInventario(
                'La caducidad no puede ser anterior a la recepción.'
            )

        if fecha_caducidad <= hoy:
            raise ErrorInventario(
                'No puedes registrar una entrada de mercancía vencida.'
            )

    cantidad = normalizar_cantidad(
        cantidad,
        unidad,
        ingrediente
    )

    if LoteInventario.objects.filter(
        ingrediente=ingrediente,
        codigo=codigo
    ).exists():

        raise ErrorInventario(
            'Ya existe un lote con ese código para el ingrediente.'
        )

    lote = LoteInventario.objects.create(
        ingrediente=ingrediente,
        codigo=codigo,
        existencia=CERO,
        fecha_recepcion=fecha_recepcion,
        fecha_caducidad=fecha_caducidad
    )

    movimiento = aplicar_movimiento(
        lote=lote,
        usuario=usuario,
        tipo=MovimientoInventario.Tipo.ENTRADA,
        cantidad=cantidad,
        motivo=motivo
    )

    return lote, movimiento


# =====================================================
# REGISTRAR MOVIMIENTO DE UN LOTE EXISTENTE
# =====================================================

@transaction.atomic
def registrar_movimiento(
    usuario,
    lote_id,
    tipo,
    cantidad,
    motivo,
    unidad=None
):

    if tipo not in (
        MovimientoInventario.Tipo.ENTRADA,
        MovimientoInventario.Tipo.MERMA,
        MovimientoInventario.Tipo.AJUSTE
    ):

        raise ErrorInventario(
            'El tipo de movimiento no está permitido.'
        )

    # Primero identificamos el ingrediente del lote.

    ingrediente_id = LoteInventario.objects.values_list(
        'ingrediente_id',
        flat=True
    ).get(pk=lote_id)

    # Bloquear siempre ingrediente y después lote.

    ingrediente = Ingrediente.objects.select_for_update().get(
        pk=ingrediente_id
    )

    lote = LoteInventario.objects.select_for_update().get(
        pk=lote_id,
        ingrediente=ingrediente
    )

    motivo = validar_motivo(motivo)

    if not cantidad.is_finite() or cantidad == CERO:
        raise ErrorInventario(
            'La cantidad del movimiento no puede ser cero.'
        )

    if tipo in (
        MovimientoInventario.Tipo.ENTRADA,
        MovimientoInventario.Tipo.MERMA
    ) and cantidad < CERO:

        raise ErrorInventario(
            'Las entradas y mermas deben recibir una cantidad positiva.'
        )

    cantidad_normalizada = normalizar_cantidad(
        abs(cantidad),
        unidad,
        ingrediente
    )

    # Las mermas siempre descuentan existencias.

    if tipo == MovimientoInventario.Tipo.MERMA:

        cantidad_normalizada = -cantidad_normalizada

    elif (
        tipo == MovimientoInventario.Tipo.AJUSTE
        and cantidad < CERO
    ):

        cantidad_normalizada = -cantidad_normalizada

    # No permitir aumentar existencias vencidas o inactivas.

    if cantidad_normalizada > CERO:

        if not ingrediente.activo:
            raise ErrorInventario(
                'El ingrediente está desactivado.'
            )

        if lote.vencido:
            raise ErrorInventario(
                'No puedes incrementar las existencias de un lote vencido.'
            )

    movimiento = aplicar_movimiento(
        lote=lote,
        usuario=usuario,
        tipo=tipo,
        cantidad=cantidad_normalizada,
        motivo=motivo
    )

    return lote, movimiento

# =====================================================
# PROTECCION DE EXISTENCIAS RESERVADAS
# =====================================================

def obtener_cantidad_comprometida_lote(lote_id):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorInventario(
            'La consulta de reservas requiere una transaccion activa.'
        )

    asignaciones = (
        DetalleReservaInventario.objects.select_for_update()
        .filter(lote_id=lote_id)
        .order_by('pk')
        .values_list(
            'cantidad',
            'cantidad_consumida',
            'cantidad_liberada',
            'cantidad_reasignada'
        )
    )

    comprometido = Decimal('0.000')

    for cantidad, consumida, liberada, reasignada in asignaciones:

        pendiente = (
            cantidad
            - consumida
            - liberada
            - reasignada
        )

        if pendiente < Decimal('0.000'):

            raise ErrorInventario(
                'Se encontro una reserva con cantidades inconsistentes.'
            )

        comprometido += pendiente

    return comprometido

def validar_existencia_no_comprometida(
    lote,
    existencia_posterior
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorInventario(
            'La validacion de reservas requiere una transaccion activa.'
        )

    comprometido = obtener_cantidad_comprometida_lote(
        lote.pk
    )

    if comprometido > lote.existencia:

        raise ErrorInventario(
            f'Inconsistencia de inventario en el lote {lote.codigo}. '
            'La cantidad reservada supera la existencia fisica.'
        )

    if existencia_posterior < comprometido:

        disponible = lote.existencia-comprometido

        solicitado = lote.existencia-existencia_posterior

        faltante = comprometido-existencia_posterior

        raise ErrorInventario(
            f'El movimiento afecta mercancía reservada '
            f'del lote {lote.codigo}. '
            f'Existencia física: {lote.existencia:.3f}. '
            f'Cantidad reservada: {comprometido:.3f}. '
            f'Cantidad libre: {disponible:.3f}. '
            f'Retiro solicitado: {solicitado:.3f}. '
            f'Cantidad comprometida afectada: {faltante:.3f}.'
        )

    return comprometido