from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from backend_coffee_api.models import Pedido, Preparacion, ReservaInventario, DetalleReservaInventario, ReasignacionReservaInventario, DetalleReasignacionReserva
from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo, obtener_lotes_bloqueados, validar_cantidad_reserva
from backend_coffee_api.services.consumos import ErrorConsumo
from backend_coffee_api.services.cancelaciones import ErrorCancelacion, validar_preparaciones_cancelacion


CERO = Decimal('0.000')


class ErrorReasignacion(ValueError):

    pass


# =====================================================
# VALIDAR DATOS DE LA OPERACION
# =====================================================

def validar_datos_reasignacion(
    pedido_id,
    administrador,
    clave_operacion,
    motivo
):

    if (
        isinstance(pedido_id, bool)
        or not isinstance(pedido_id, int)
        or pedido_id <= 0
    ):

        raise ErrorReasignacion(
            'El identificador del pedido no es válido.'
        )

    if (
        administrador is None
        or administrador.pk is None
        or not administrador.is_active
        or not administrador.groups.filter(name='admin').exists()
    ):

        raise ErrorReasignacion(
            'Solo un administrador activo puede reasignar inventario.'
        )

    if not isinstance(clave_operacion, (str, UUID)):

        raise ErrorReasignacion(
            'Debe proporcionar una clave de operación UUID válida.'
        )

    try:

        clave_operacion = UUID(
            str(clave_operacion)
        )

    except (ValueError, TypeError, AttributeError) as error:

        raise ErrorReasignacion(
            'La clave de operación UUID no es válida.'
        ) from error

    if not isinstance(motivo, str):

        raise ErrorReasignacion(
            'El motivo debe ser un texto.'
        )

    motivo = motivo.strip()

    if not motivo or len(motivo) > 255:

        raise ErrorReasignacion(
            'El motivo debe contener entre 1 y 255 caracteres.'
        )

    return clave_operacion, motivo


# =====================================================
# VALIDAR ESTADO DEL PEDIDO Y RESERVA
# =====================================================

def validar_estado_reasignacion(pedido, reserva):

    if not pedido.pago_confirmado:

        raise ErrorReasignacion(
            'El pedido no tiene un pago confirmado.'
        )

    if pedido.estado not in (
        Pedido.Estado.PENDIENTE,
        Pedido.Estado.PREPARACION
    ):

        raise ErrorReasignacion(
            'El estado del pedido no permite reasignar inventario.'
        )

    if reserva.estado != ReservaInventario.Estado.CONFIRMADA:

        raise ErrorReasignacion(
            'Solo se pueden reasignar reservas confirmadas.'
        )

# =====================================================
# VALIDAR AUDITORIA Y CONTADORES HISTORICOS
# =====================================================

def validar_auditoria_reasignaciones(
    reserva,
    asignaciones
):

    asignaciones_por_id = {
        asignacion.pk: asignacion
        for asignacion in asignaciones
    }

    operaciones = {
        operacion.pk: operacion
        for operacion in (
            ReasignacionReservaInventario.objects.filter(
                reserva_id=reserva.pk
            ).order_by('pk')
        )
    }

    ids_asignaciones = list(
        asignaciones_por_id.keys()
    )

    traslados = list(
        DetalleReasignacionReserva.objects.filter(
            Q(
                reasignacion_id__in=list(operaciones.keys())
            )
            | Q(origen_id__in=ids_asignaciones)
            | Q(destino_id__in=ids_asignaciones)
        ).order_by('pk')
    )

    entradas = defaultdict(lambda: CERO)

    salidas = defaultdict(lambda: CERO)

    operaciones_utilizadas = set()

    for traslado in traslados:

        operacion = operaciones.get(
            traslado.reasignacion_id
        )

        origen = asignaciones_por_id.get(
            traslado.origen_id
        )

        destino = asignaciones_por_id.get(
            traslado.destino_id
        )

        if (
            operacion is None
            or origen is None
            or destino is None
        ):

            raise ErrorReasignacion(
                'La auditoría contiene traslados ajenos a la reserva.'
            )

        if (
            origen.reserva_id != reserva.pk
            or destino.reserva_id != reserva.pk
        ):

            raise ErrorReasignacion(
                'Los traslados deben pertenecer a la misma reserva.'
            )

        if origen.detalle_pedido_id != destino.detalle_pedido_id:

            raise ErrorReasignacion(
                'La auditoría contiene traslados entre detalles diferentes.'
            )

        if (
            origen.lote.ingrediente_id
            != destino.lote.ingrediente_id
        ):

            raise ErrorReasignacion(
                'La auditoría contiene traslados entre ingredientes diferentes.'
            )

        if origen.unidad != destino.unidad:

            raise ErrorReasignacion(
                'La unidad del traslado no coincide.'
            )

        if (
            origen.pk == destino.pk
            or origen.lote_id == destino.lote_id
        ):

            raise ErrorReasignacion(
                'El origen y destino del traslado deben ser diferentes.'
            )

        validar_cantidad_reserva(
            traslado.cantidad,
            origen.unidad
        )

        salidas[origen.pk] += traslado.cantidad

        entradas[destino.pk] += traslado.cantidad

        operaciones_utilizadas.add(
            operacion.pk
        )

    if operaciones_utilizadas != set(operaciones):

        raise ErrorReasignacion(
            'Existe una reasignación sin registros de traslado.'
        )

    for asignacion in asignaciones:

        if asignacion.cantidad_reasignada != salidas[asignacion.pk]:

            raise ErrorReasignacion(
                'El contador de reasignaciones no coincide con la auditoría.'
            )

        if entradas[asignacion.pk] > asignacion.cantidad:

            raise ErrorReasignacion(
                'Los traslados recibidos superan la cantidad asignada.'
            )

        if asignacion.cantidad_pendiente < CERO:

            raise ErrorReasignacion(
                'La asignación contiene cantidades pendientes inválidas.'
            )


# =====================================================
# VALIDAR PREPARACIONES Y CONSUMOS
# =====================================================

def validar_preparaciones_reasignacion(
    pedido,
    asignaciones
):

    iniciadas = Preparacion.objects.filter(
        detalle__pedido=pedido,
        cancelada=False,
        estado__in=[
            Preparacion.Estado.PREPARACION,
            Preparacion.Estado.LISTO
        ]
    ).values_list(
        'pk',
        flat=True
    )

    referencias_validacion = {
        str(preparacion_id): 'Validación interna de inventario'
        for preparacion_id in iniciadas
    }

    validar_preparaciones_cancelacion(
        pedido,
        asignaciones,
        referencias_validacion
    )

# =====================================================
# PLANIFICAR REASIGNACION DE LOTES VENCIDOS
# =====================================================

def planificar_reasignacion(
    asignaciones,
    lotes_disponibles
):

    hoy = timezone.localdate()

    origenes = sorted(
        [
            asignacion
            for asignacion in asignaciones
            if (
                asignacion.cantidad_pendiente > CERO
                and asignacion.lote.fecha_caducidad is not None
                and asignacion.lote.fecha_caducidad <= hoy
            )
        ],
        key=lambda asignacion: (
            asignacion.detalle_pedido_id,
            asignacion.lote.ingrediente_id,
            asignacion.lote.fecha_caducidad,
            asignacion.lote.fecha_recepcion,
            asignacion.lote_id
        )
    )

    if not origenes:

        raise ErrorReasignacion(
            'La reserva no tiene cantidades pendientes en lotes vencidos.'
        )

    plan = []

    for origen in origenes:

        ingrediente = origen.lote.ingrediente

        if not ingrediente.activo:

            raise ErrorReasignacion(
                f'El ingrediente {ingrediente.nombre} está desactivado.'
            )

        if origen.unidad != ingrediente.unidad:

            raise ErrorReasignacion(
                'La unidad de la asignación no coincide con el ingrediente.'
            )

        pendiente = validar_cantidad_reserva(
            origen.cantidad_pendiente,
            origen.unidad
        )

        candidatos = lotes_disponibles.get(
            ingrediente.pk,
            []
        )

        for candidato in candidatos:

            if pendiente == CERO:

                break

            lote_destino = candidato['lote']

            if lote_destino.pk == origen.lote_id:

                continue

            if lote_destino.ingrediente_id != ingrediente.pk:

                raise ErrorReasignacion(
                    'El lote alternativo no corresponde al ingrediente.'
                )

            if (
                lote_destino.fecha_caducidad is not None
                and lote_destino.fecha_caducidad <= hoy
            ):

                continue

            disponible = candidato['disponible']

            if disponible <= CERO:

                continue

            cantidad = min(
                pendiente,
                disponible
            )

            cantidad = validar_cantidad_reserva(
                cantidad,
                origen.unidad
            )

            plan.append({
                'origen': origen,
                'lote_destino': lote_destino,
                'cantidad': cantidad
            })

            # El presupuesto disponible es compartido
            # entre todos los origenes de esta operacion.

            candidato['disponible'] -= cantidad

            pendiente -= cantidad

        if pendiente != CERO:

            raise ErrorReasignacion(
                f'No existe suficiente mercancía vigente para '
                f'reasignar el ingrediente {ingrediente.nombre}. '
                f'Cantidad faltante: {pendiente:.3f} {origen.unidad}.'
            )

    return plan

# =====================================================
# REGISTRAR TRASLADOS Y ACTUALIZAR ASIGNACIONES
# =====================================================

def registrar_traslados(
    reserva,
    operacion,
    asignaciones,
    plan
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorReasignacion(
            'El registro de traslados requiere una transacción activa.'
        )

    asignaciones_por_lote = {
        (
            asignacion.detalle_pedido_id,
            asignacion.lote_id
        ): asignacion
        for asignacion in asignaciones
    }

    for item in plan:

        origen = item['origen']

        lote_destino = item['lote_destino']

        cantidad = item['cantidad']

        if cantidad > origen.cantidad_pendiente:

            raise ErrorReasignacion(
                'El traslado supera la cantidad pendiente del origen.'
            )

        clave = (
            origen.detalle_pedido_id,
            lote_destino.pk
        )

        destino = asignaciones_por_lote.get(
            clave
        )

        if destino is None:

            destino = DetalleReservaInventario.objects.create(
                reserva=reserva,
                detalle_pedido_id=origen.detalle_pedido_id,
                lote=lote_destino,
                unidad=origen.unidad,
                cantidad=cantidad
            )

            asignaciones.append(
                destino
            )

            asignaciones_por_lote[clave] = destino

        else:

            if destino.unidad != origen.unidad:

                raise ErrorReasignacion(
                    'La unidad del destino no coincide con la del origen.'
                )

            nueva_cantidad = (
                destino.cantidad
                + cantidad
            )

            destino.cantidad = validar_cantidad_reserva(
                nueva_cantidad,
                destino.unidad
            )

            destino.save(
                update_fields=[
                    'cantidad',
                    'update'
                ]
            )

        origen.cantidad_reasignada += cantidad

        origen.save(
            update_fields=[
                'cantidad_reasignada',
                'update'
            ]
        )

        DetalleReasignacionReserva.objects.create(
            reasignacion=operacion,
            origen=origen,
            destino=destino,
            cantidad=cantidad
        )

    return asignaciones


# =====================================================
# VALIDAR REINTENTOS
# =====================================================

def validar_reintento_reasignacion(
    operacion,
    reserva,
    administrador,
    motivo,
    asignaciones
):

    if (
        operacion.reserva_id != reserva.pk
        or operacion.administrador_id != administrador.pk
        or operacion.motivo != motivo
    ):

        raise ErrorReasignacion(
            'La clave de operación ya fue utilizada con datos diferentes.'
        )

    validar_auditoria_reasignaciones(
        reserva,
        asignaciones
    )

    return operacion, False


# =====================================================
# REASIGNAR LOTES VENCIDOS
# =====================================================

@transaction.atomic
def reasignar_lotes_vencidos(
    pedido_id,
    administrador,
    clave_operacion,
    motivo
):

    clave_operacion, motivo = validar_datos_reasignacion(
        pedido_id,
        administrador,
        clave_operacion,
        motivo
    )

    try:

        pedido, reserva, asignaciones = bloquear_reserva_ciclo(
            pedido_id,
            incluir_lotes_alternativos=True
        )

        # =============================================
        # COMPROBAR REINTENTO DE UNA OPERACION ANTERIOR
        # =============================================

        existente = (
            ReasignacionReservaInventario.objects.filter(
                clave_operacion=clave_operacion
            ).first()
        )

        if existente is not None:

            return validar_reintento_reasignacion(
                existente,
                reserva,
                administrador,
                motivo,
                asignaciones
            )

        # =============================================
        # VALIDAR ESTADO E HISTORIAL
        # =============================================

        validar_estado_reasignacion(
            pedido,
            reserva
        )

        validar_auditoria_reasignaciones(
            reserva,
            asignaciones
        )

        ingredientes = {
            asignacion.lote.ingrediente_id:
            asignacion.lote.ingrediente
            for asignacion in asignaciones
        }

        # Los ingredientes, lotes alternativos y sus
        # asignaciones ya se encuentran bloqueados.

        lotes_disponibles = obtener_lotes_bloqueados(
            ingredientes
        )

        validar_preparaciones_reasignacion(
            pedido,
            asignaciones
        )

        # =============================================
        # PLANIFICAR TODOS LOS TRASLADOS
        # =============================================

        plan = planificar_reasignacion(
            asignaciones,
            lotes_disponibles
        )

        pendiente_antes = sum(
            (
                asignacion.cantidad_pendiente
                for asignacion in asignaciones
            ),
            CERO
        )

        # =============================================
        # CREAR CABECERA CON UUID UNICO
        # =============================================

        try:

            with transaction.atomic():

                operacion = ReasignacionReservaInventario.objects.create(
                    reserva=reserva,
                    administrador=administrador,
                    clave_operacion=clave_operacion,
                    motivo=motivo
                )

        except IntegrityError:

            # Otra transaccion pudo registrar la misma
            # clave de operacion simultaneamente.

            existente = (
                ReasignacionReservaInventario.objects.select_for_update()
                .filter(clave_operacion=clave_operacion)
                .first()
            )

            if existente is None:

                raise

            return validar_reintento_reasignacion(
                existente,
                reserva,
                administrador,
                motivo,
                asignaciones
            )

        # =============================================
        # APLICAR PLAN
        # =============================================

        asignaciones = registrar_traslados(
            reserva,
            operacion,
            asignaciones,
            plan
        )

        # =============================================
        # COMPROBAR INTEGRIDAD FINAL
        # =============================================

        validar_auditoria_reasignaciones(
            reserva,
            asignaciones
        )

        validar_preparaciones_reasignacion(
            pedido,
            asignaciones
        )

        pendiente_despues = sum(
            (
                asignacion.cantidad_pendiente
                for asignacion in asignaciones
            ),
            CERO
        )

        if pendiente_antes != pendiente_despues:

            raise ErrorReasignacion(
                'La operación modificó la cantidad pendiente total.'
            )

        hoy = timezone.localdate()

        if any(
            asignacion.cantidad_pendiente > CERO
            and asignacion.lote.fecha_caducidad is not None
            and asignacion.lote.fecha_caducidad <= hoy
            for asignacion in asignaciones
        ):

            raise ErrorReasignacion(
                'La reserva conserva cantidades pendientes en lotes vencidos.'
            )

        return operacion, True

    except (ErrorReserva, ErrorConsumo, ErrorCancelacion) as error:

        raise ErrorReasignacion(
            str(error)
        ) from error