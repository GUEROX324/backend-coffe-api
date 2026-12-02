from decimal import Decimal
from collections import defaultdict
from backend_coffee_api.services.reservas import cerrar_reserva
from django.db import transaction
from django.utils import timezone
from backend_coffee_api.services.incidencias import ErrorIncidencia, cerrar_incidencias_por_cancelacion
from backend_coffee_api.models import Pedido, DetallePedido, Preparacion, ReservaInventario, SolicitudCancelacionPedido
from backend_coffee_api.models import RepeticionPreparacion
from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo, liberar_reserva
from backend_coffee_api.services.repeticiones import actualizar_estado_operativo_pedido
from backend_coffee_api.services.consumos import ErrorConsumo, obtener_requerimientos_preparacion, validar_asignaciones_consumo, verificar_consumo_existente
from backend_coffee_api.services.repeticiones import ErrorRepeticion, cancelar_repeticion_vigente, validar_repeticiones_canceladas
CERO = Decimal('0.000')


class ErrorCancelacion(ValueError):

    pass


# =====================================================
# VALIDAR IDENTIFICADORES
# =====================================================

def validar_id_cancelacion(valor):

    if (
        isinstance(valor, bool)
        or not isinstance(valor, int)
        or valor <= 0
    ):

        raise ErrorCancelacion(
            'El identificador proporcionado no es válido.'
        )

    return valor


# =====================================================
# VALIDAR PERMISOS
# =====================================================

def validar_usuario_cancelacion(usuario, grupo):

    if (
        usuario is None
        or usuario.pk is None
        or not usuario.is_active
        or not usuario.groups.filter(name=grupo).exists()
    ):

        raise ErrorCancelacion(
            'El usuario no tiene permisos para realizar esta operación.'
        )


# =====================================================
# VALIDAR MOTIVOS
# =====================================================

def validar_motivo_cancelacion(motivo):

    if not isinstance(motivo, str):

        raise ErrorCancelacion(
            'El motivo debe ser un texto.'
        )

    motivo = motivo.strip()

    if not motivo or len(motivo) > 255:

        raise ErrorCancelacion(
            'El motivo debe contener entre 1 y 255 caracteres.'
        )

    return motivo


# =====================================================
# VALIDAR DESTINOS DE PREPARACIONES INICIADAS
# =====================================================

def normalizar_destinos_cancelacion(destinos):

    if destinos is None:

        return {}

    if not isinstance(destinos, dict):

        raise ErrorCancelacion(
            'Los destinos deben proporcionarse como un objeto.'
        )

    resultado = {}

    for identificador, destino in destinos.items():

        if isinstance(identificador, bool):

            raise ErrorCancelacion(
                'Identificador de preparación no válido.'
            )

        clave = str(identificador)

        if (
            not clave.isascii()
            or not clave.isdecimal()
            or clave == '0'
            or clave.startswith('0')
        ):

            raise ErrorCancelacion(
                'Identificador de preparación no válido.'
            )

        if clave in resultado:

            raise ErrorCancelacion(
                'Existen destinos duplicados.'
            )

        resultado[clave] = validar_motivo_cancelacion(
            destino
        )

    return resultado


# =====================================================
# VALIDAR PEDIDO CANCELABLE
# =====================================================

def validar_pedido_cancelable(pedido):

    if not pedido.pago_confirmado:

        raise ErrorCancelacion(
            'El pedido no tiene un pago confirmado.'
        )

    if pedido.estado not in (
        Pedido.Estado.PENDIENTE,
        Pedido.Estado.PREPARACION,
        Pedido.Estado.LISTO
    ):

        raise ErrorCancelacion(
            'El estado del pedido no permite su cancelación.'
        )

    if not pedido.requiere_reserva_inventario:

        raise ErrorCancelacion(
            'Los pedidos históricos requieren una revisión administrativa.'
        )

    if not ReservaInventario.objects.filter(
        pedido=pedido
    ).exists():

        raise ErrorCancelacion(
            'El pedido no tiene una reserva de inventario asociada.'
        )


# =====================================================
# SOLICITAR CANCELACION TOTAL
# =====================================================

@transaction.atomic
def solicitar_cancelacion_total(
    pedido_id,
    usuario,
    motivo
):

    validar_id_cancelacion(pedido_id)

    validar_usuario_cancelacion(
        usuario,
        'colaborador'
    )

    motivo = validar_motivo_cancelacion(
        motivo
    )

    pedido = Pedido.objects.select_for_update().filter(
        pk=pedido_id
    ).first()

    if pedido is None:

        raise ErrorCancelacion(
            'El pedido no existe.'
        )

    if pedido.cajero_id != usuario.pk:

        raise ErrorCancelacion(
            'Solo el colaborador que registró el pedido puede solicitar su cancelación.'
        )

    validar_pedido_cancelable(
        pedido
    )

    solicitudes = list(
        SolicitudCancelacionPedido.objects.select_for_update()
        .filter(
            pedido=pedido,
            estado=SolicitudCancelacionPedido.Estado.PENDIENTE
        )
        .order_by('pk')
    )

    if len(solicitudes) > 1:

        raise ErrorCancelacion(
            'El pedido tiene solicitudes pendientes inconsistentes.'
        )

    if solicitudes:

        solicitud = solicitudes[0]

        if (
            solicitud.solicitante_id == usuario.pk
            and solicitud.motivo == motivo
            and not solicitud.preparaciones_objetivo
        ):

            return solicitud, False

        raise ErrorCancelacion(
            'El pedido ya tiene una solicitud pendiente.'
        )

    solicitud = SolicitudCancelacionPedido.objects.create(
        pedido=pedido,
        solicitante=usuario,
        motivo=motivo
    )

    return solicitud, True


# =====================================================
# VALIDAR PREPARACIONES Y CONSUMOS EXISTENTES
# =====================================================

def validar_preparaciones_cancelacion(
    pedido,
    asignaciones,
    destinos,
    objetivos=None
):

    detalles = list(
        DetallePedido.objects.filter(
            pedido=pedido
        ).order_by('pk')
    )

    if not detalles:

        raise ErrorCancelacion(
            'El pedido no tiene detalles registrados.'
        )

    preparaciones = list(
        Preparacion.objects.select_for_update()
        .filter(detalle__pedido=pedido)
        .order_by('pk')
    )

    activas = {
        preparacion.pk
        for preparacion in preparaciones
        if not preparacion.cancelada
    }

    ids_objetivo = (
        activas
        if objetivos is None
        else set(objetivos)
    )

    if not ids_objetivo or not ids_objetivo.issubset(activas):

        raise ErrorCancelacion(
            'Existen preparaciones inexistentes, ajenas o ya canceladas.'
        )

    ids_iniciadas = set()

    for detalle in detalles:

        asignaciones_detalle = [
            asignacion
            for asignacion in asignaciones
            if asignacion.detalle_pedido_id == detalle.pk
        ]

        if not asignaciones_detalle:

            raise ErrorCancelacion(
                'Un detalle carece de inventario reservado.'
            )

        requerimientos = obtener_requerimientos_preparacion(
            detalle
        )

        movimientos = validar_asignaciones_consumo(
            detalle,
            asignaciones_detalle,
            requerimientos
        )

        preparaciones_detalle = [
            preparacion
            for preparacion in preparaciones
            if preparacion.detalle_id == detalle.pk
        ]

        numeros_unidad = sorted(
            preparacion.numero_unidad
            for preparacion in preparaciones_detalle
        )

        if numeros_unidad != list(
            range(1, detalle.cantidad + 1)
        ):

            raise ErrorCancelacion(
                'Las preparaciones no coinciden con la cantidad original.'
            )

        canceladas_sin_consumo = 0

        for preparacion in preparaciones_detalle:

            movimientos_preparacion = [
                movimiento
                for movimiento in movimientos
                if movimiento.preparacion_id == preparacion.pk
            ]

            if preparacion.estado == Preparacion.Estado.PENDIENTE:

                if (
                    movimientos_preparacion
                    or preparacion.fecha_inicio is not None
                    or preparacion.fecha_fin is not None
                ):

                    raise ErrorCancelacion(
                        'Una preparación pendiente presenta datos inconsistentes.'
                    )

                if preparacion.cancelada:

                    canceladas_sin_consumo += 1

            elif preparacion.estado in (
                Preparacion.Estado.PREPARACION,
                Preparacion.Estado.LISTO
            ):

                if (
                    not movimientos_preparacion
                    or preparacion.fecha_inicio is None
                    or preparacion.responsable_id is None
                ):

                    raise ErrorCancelacion(
                        'Una preparación iniciada carece de consumo o responsable.'
                    )

                if (
                    preparacion.estado == Preparacion.Estado.LISTO
                    and preparacion.fecha_fin is None
                ):

                    raise ErrorCancelacion(
                        'Una preparación lista carece de fecha de finalización.'
                    )

                verificar_consumo_existente(
                    movimientos_preparacion,
                    asignaciones_detalle,
                    requerimientos
                )

                if preparacion.pk in ids_objetivo:

                    ids_iniciadas.add(
                        str(preparacion.pk)
                    )

            else:

                raise ErrorCancelacion(
                    'Existe una preparación con estado incompatible.'
                )

        # Verificar que las liberaciones anteriores correspondan
        # exactamente a unidades canceladas antes de consumir.

        liberadas = defaultdict(
            lambda: CERO
        )

        for asignacion in asignaciones_detalle:

            liberadas[
                asignacion.lote.ingrediente_id
            ] += asignacion.cantidad_liberada

        for ingrediente_id, requerimiento in requerimientos.items():

            cantidad_esperada = (
                requerimiento['cantidad']
                * canceladas_sin_consumo
            )

            if liberadas[ingrediente_id] != cantidad_esperada:

                raise ErrorCancelacion(
                    'Las liberaciones anteriores no coinciden con las unidades canceladas.'
                )

    if set(destinos) != ids_iniciadas:

        faltantes = sorted(
            ids_iniciadas - set(destinos)
        )

        adicionales = sorted(
            set(destinos) - ids_iniciadas
        )

        raise ErrorCancelacion(
            'Debe declarar el destino de cada preparación iniciada. '
            f'Faltantes: {faltantes}. '
            f'No aplicables: {adicionales}.'
        )

    return [
        preparacion
        for preparacion in preparaciones
        if preparacion.pk in ids_objetivo
    ]

# =====================================================
# CONSTRUIR RESUMEN DE INVENTARIO
# =====================================================

def obtener_resumen_cancelacion(reserva):

    asignaciones = reserva.detalles.select_related(
        'lote__ingrediente'
    ).order_by('pk')

    resultado = []

    for asignacion in asignaciones:

        datos = {
            'asignacion_id': asignacion.pk,
            'detalle_pedido_id': asignacion.detalle_pedido_id,
            'ingrediente_id': asignacion.lote.ingrediente_id,
            'ingrediente': asignacion.lote.ingrediente.nombre,
            'lote_id': asignacion.lote_id,
            'codigo_lote': asignacion.lote.codigo,
            'unidad': asignacion.unidad,
            'cantidad_original': format(
                asignacion.cantidad,
                '.3f'
            ),
            'cantidad_consumida': format(
                asignacion.cantidad_consumida,
                '.3f'
            ),
            'cantidad_liberada': format(
                asignacion.cantidad_liberada,
                '.3f'
            ),
            'cantidad_pendiente': format(
                asignacion.cantidad_pendiente,
                '.3f'
            )
        }

        if asignacion.cantidad_reasignada != CERO:

            datos['cantidad_reasignada'] = format(
                asignacion.cantidad_reasignada,
                '.3f'
            )

        resultado.append(datos)

    return resultado

# =====================================================
# APLICAR CANCELACION DE INVENTARIO
# =====================================================

def aplicar_cancelacion_total(
    pedido,
    solicitud,
    destinos
):

    try:

        pedido_bloqueado, reserva, asignaciones = (
            bloquear_reserva_ciclo(
                pedido.pk
            )
        )

        if reserva.estado not in (
            ReservaInventario.Estado.CONFIRMADA,
            ReservaInventario.Estado.CERRADA
        ):

            raise ErrorCancelacion(
                'La reserva no permite una cancelación autorizada.'
            )

        if not asignaciones:

            raise ErrorCancelacion(
                'La reserva no tiene asignaciones registradas.'
            )

        objetivos = validar_preparaciones_cancelacion(
            pedido_bloqueado,
            asignaciones,
            destinos
        )

        cancelar_repeticiones_objetivos(
            objetivos,
            destinos
        )

        if (
            reserva.estado
            == ReservaInventario.Estado.CONFIRMADA
        ):

            reserva, modificada = liberar_reserva(
                pedido_bloqueado.pk,
                motivo=(
                    f'Cancelación total autorizada. '
                    f'Solicitud #{solicitud.pk}'
                ),
                cancelacion_autorizada=True
            )

            if not modificada:

                raise ErrorCancelacion(
                    'No fue posible liberar la reserva.'
                )

        # Si la reserva ya estaba cerrada por consumo completo,
        # se conservan su fecha y motivo originales.

        reserva.refresh_from_db()

        resumen = obtener_resumen_cancelacion(
            reserva
        )

        if (
            reserva.estado
            != ReservaInventario.Estado.CERRADA
        ):

            raise ErrorCancelacion(
                'La reserva no quedó cerrada.'
            )

        for item in resumen:

            original = Decimal(
                item['cantidad_original']
            )

            consumida = Decimal(
                item['cantidad_consumida']
            )

            liberada = Decimal(
                item['cantidad_liberada']
            )

            reasignada = Decimal(
                item.get(
                    'cantidad_reasignada',
                    '0.000'
                )
            )

            pendiente = Decimal(
                item['cantidad_pendiente']
            )

            if (
                pendiente != CERO
                or original != consumida + liberada + reasignada
            ):

                raise ErrorCancelacion(
                    'La cancelación dejó cantidades inconsistentes.'
                )
            
        pedido_bloqueado.estado = (
            Pedido.Estado.CANCELADO
        )

        pedido_bloqueado.save(
            update_fields=[
                'estado',
                'update'
            ]
        )

        return resumen

    except (ErrorReserva, ErrorConsumo) as error:

        raise ErrorCancelacion(
            str(error)
        ) from error


# =====================================================
# RESOLVER SOLICITUD
# =====================================================

@transaction.atomic
@transaction.atomic
def resolver_cancelacion_total(
    solicitud_id,
    administrador,
    aprobar,
    motivo_resolucion,
    destinos=None
):

    validar_id_cancelacion(
        solicitud_id
    )

    validar_usuario_cancelacion(
        administrador,
        'admin'
    )

    if type(aprobar) is not bool:

        raise ErrorCancelacion(
            'La decisión de aprobación debe ser booleana.'
        )

    motivo_resolucion = validar_motivo_cancelacion(
        motivo_resolucion
    )

    destinos = normalizar_destinos_cancelacion(
        destinos
    )

    if not aprobar and destinos:

        raise ErrorCancelacion(
            'No se deben registrar destinos al rechazar la solicitud.'
        )

    referencia = SolicitudCancelacionPedido.objects.filter(
        pk=solicitud_id
    ).values('pedido_id').first()

    if referencia is None:

        raise ErrorCancelacion(
            'La solicitud no existe.'
        )

    # =============================================
    # BLOQUEAR PEDIDO Y SOLICITUD
    # =============================================

    pedido = Pedido.objects.select_for_update().get(
        pk=referencia['pedido_id']
    )

    solicitud = SolicitudCancelacionPedido.objects.select_for_update().get(
        pk=solicitud_id,
        pedido=pedido
    )

    # =============================================
    # VALIDAR TIPO DE CANCELACION
    # =============================================

    if solicitud.preparaciones_objetivo:

        raise ErrorCancelacion(
            'Esta solicitud corresponde a una cancelación parcial.'
        )

    if solicitud.solicitante_id == administrador.pk:

        raise ErrorCancelacion(
            'El solicitante no puede autorizar su propia solicitud.'
        )

    estado_destino = (
        SolicitudCancelacionPedido.Estado.APROBADA
        if aprobar
        else SolicitudCancelacionPedido.Estado.RECHAZADA
    )

    # =============================================
    # REINTENTOS IDEMPOTENTES
    # =============================================

    if (
        solicitud.estado
        != SolicitudCancelacionPedido.Estado.PENDIENTE
    ):

        if (
            solicitud.estado == estado_destino
            and solicitud.administrador_id == administrador.pk
            and solicitud.motivo_resolucion == motivo_resolucion
            and solicitud.destinos == destinos
        ):

            if aprobar:

                if pedido.estado != Pedido.Estado.CANCELADO:

                    raise ErrorCancelacion(
                        'La solicitud aprobada tiene un pedido inconsistente.'
                    )

                reserva = ReservaInventario.objects.filter(
                    pedido=pedido
                ).first()

                if (
                    reserva is None
                    or reserva.estado != ReservaInventario.Estado.CERRADA
                    or obtener_resumen_cancelacion(reserva)
                    != solicitud.resumen_inventario
                ):

                    raise ErrorCancelacion(
                        'La solicitud aprobada tiene una reserva inconsistente.'
                    )

            return solicitud, False

        raise ErrorCancelacion(
            'La solicitud ya fue resuelta.'
        )

    resumen = []

    # =============================================
    # APROBAR CANCELACION
    # =============================================

    if aprobar:

        validar_pedido_cancelable(
            pedido
        )

        resumen = aplicar_cancelacion_total(
            pedido,
            solicitud,
            destinos
        )

        try:

            cerrar_incidencias_por_cancelacion(
                pedido=pedido,
                solicitud=solicitud,
                administrador=administrador,
                motivo_resolucion=motivo_resolucion,
                destinos=destinos
            )

        except ErrorIncidencia as error:

            raise ErrorCancelacion(
                str(error)
            ) from error

    # =============================================
    # REGISTRAR RESOLUCION
    # =============================================

    solicitud.administrador = administrador

    solicitud.estado = estado_destino

    solicitud.motivo_resolucion = motivo_resolucion

    solicitud.destinos = destinos

    solicitud.resumen_inventario = resumen

    solicitud.fecha_resolucion = timezone.now()

    solicitud.save(
        update_fields=[
            'administrador',
            'estado',
            'motivo_resolucion',
            'destinos',
            'resumen_inventario',
            'fecha_resolucion'
        ]
    )

    return solicitud, True

# =====================================================
# VALIDAR PREPARACIONES OBJETIVO
# =====================================================

def normalizar_preparaciones_objetivo(preparaciones):

    if not isinstance(preparaciones, (list, tuple)):

        raise ErrorCancelacion(
            'Debe proporcionar una lista de preparaciones.'
        )

    if not preparaciones:

        raise ErrorCancelacion(
            'Debe seleccionar al menos una preparación.'
        )

    identificadores = [
        validar_id_cancelacion(valor)
        for valor in preparaciones
    ]

    if len(identificadores) != len(set(identificadores)):

        raise ErrorCancelacion(
            'Existen preparaciones duplicadas.'
        )

    return sorted(identificadores)


def obtener_objetivos_parciales(pedido, identificadores):

    preparaciones = list(
        Preparacion.objects.filter(
            detalle__pedido=pedido,
            cancelada=False
        ).select_related('detalle').order_by('pk')
    )

    activas = {
        preparacion.pk: preparacion
        for preparacion in preparaciones
    }

    if not set(identificadores).issubset(activas):

        raise ErrorCancelacion(
            'Existen preparaciones inexistentes, ajenas o ya canceladas.'
        )

    if len(identificadores) == len(activas):

        raise ErrorCancelacion(
            'Para cancelar todas las unidades restantes, '
            'utilice una cancelación total.'
        )

    return [
        activas[identificador]
        for identificador in identificadores
    ]


# =====================================================
# SOLICITAR CANCELACION PARCIAL
# =====================================================

@transaction.atomic
def solicitar_cancelacion_parcial(
    pedido_id,
    usuario,
    motivo,
    preparaciones
):

    validar_id_cancelacion(pedido_id)

    validar_usuario_cancelacion(
        usuario,
        'colaborador'
    )

    motivo = validar_motivo_cancelacion(motivo)

    identificadores = normalizar_preparaciones_objetivo(
        preparaciones
    )

    pedido = Pedido.objects.select_for_update().filter(
        pk=pedido_id
    ).first()

    if pedido is None:

        raise ErrorCancelacion(
            'El pedido no existe.'
        )

    if pedido.cajero_id != usuario.pk:

        raise ErrorCancelacion(
            'Solo el colaborador que registró el pedido puede solicitar su cancelación.'
        )

    validar_pedido_cancelable(pedido)

    solicitudes = list(
        SolicitudCancelacionPedido.objects.select_for_update()
        .filter(
            pedido=pedido,
            estado=SolicitudCancelacionPedido.Estado.PENDIENTE
        )
        .order_by('pk')
    )

    if len(solicitudes) > 1:

        raise ErrorCancelacion(
            'El pedido presenta solicitudes pendientes inconsistentes.'
        )

    if solicitudes:

        solicitud = solicitudes[0]

        if (
            solicitud.solicitante_id == usuario.pk
            and solicitud.motivo == motivo
            and solicitud.preparaciones_objetivo == identificadores
        ):

            return solicitud, False

        raise ErrorCancelacion(
            'El pedido ya tiene una solicitud pendiente.'
        )

    objetivos = obtener_objetivos_parciales(
        pedido,
        identificadores
    )

    importe = sum(
        (
            preparacion.detalle.precio_unitario
            for preparacion in objetivos
        ),
        Decimal('0.00')
    )

    solicitud = SolicitudCancelacionPedido.objects.create(
        pedido=pedido,
        solicitante=usuario,
        motivo=motivo,
        preparaciones_objetivo=identificadores,
        importe_articulos=importe
    )

    return solicitud, True

# =====================================================
# LIBERAR RESERVA DE UNA UNIDAD PENDIENTE
# =====================================================

def liberar_inventario_unidad(
    preparacion,
    asignaciones
):

    requerimientos = obtener_requerimientos_preparacion(
        preparacion.detalle
    )

    hoy = timezone.localdate()

    ordenadas = sorted(
        [
            asignacion
            for asignacion in asignaciones
            if asignacion.detalle_pedido_id == preparacion.detalle_id
        ],
        key=lambda asignacion: (
            asignacion.lote.fecha_caducidad is None,
            asignacion.lote.fecha_caducidad or hoy,
            asignacion.lote.fecha_recepcion,
            asignacion.lote_id
        ),
        reverse=True
    )

    for ingrediente_id, requerimiento in requerimientos.items():

        pendiente = requerimiento['cantidad']

        for asignacion in ordenadas:

            if pendiente == CERO:

                break

            if asignacion.lote.ingrediente_id != ingrediente_id:

                continue

            if asignacion.unidad != requerimiento['unidad']:

                raise ErrorCancelacion(
                    'La unidad reservada no coincide con la receta.'
                )

            if asignacion.cantidad_pendiente <= CERO:

                continue

            cantidad = min(
                pendiente,
                asignacion.cantidad_pendiente
            )

            asignacion.cantidad_liberada += cantidad

            asignacion.save(
                update_fields=[
                    'cantidad_liberada',
                    'update'
                ]
            )

            pendiente -= cantidad

        if pendiente != CERO:

            raise ErrorCancelacion(
                'La reserva no contiene toda la mercancía que debe liberarse.'
            )


# =====================================================
# ACTUALIZAR ESTADO SEGUN UNIDADES ACTIVAS
# =====================================================

def actualizar_estado_pedido_parcial(pedido):

    try:

        return actualizar_estado_operativo_pedido(
            pedido
        )

    except ErrorConsumo as error:

        raise ErrorCancelacion(
            str(error)
        ) from error

    
# =====================================================
# APLICAR CANCELACION PARCIAL
# =====================================================

def aplicar_cancelacion_parcial(
    pedido,
    solicitud,
    destinos
):

    try:

        pedido, reserva, asignaciones = bloquear_reserva_ciclo(
            pedido.pk
        )



        if reserva.estado not in (
            ReservaInventario.Estado.CONFIRMADA,
            ReservaInventario.Estado.CERRADA
        ):

            raise ErrorCancelacion(
                'La reserva no permite cancelaciones parciales.'
            )

        identificadores = normalizar_preparaciones_objetivo(
            solicitud.preparaciones_objetivo
        )

        obtener_objetivos_parciales(
            pedido,
            identificadores
        )

        objetivos = validar_preparaciones_cancelacion(
            pedido,
            asignaciones,
            destinos,
            objetivos=identificadores
        )

        cancelar_repeticiones_objetivos(
            objetivos,
            destinos
        )

        importe_actual = sum(
            (
                preparacion.detalle.precio_unitario
                for preparacion in objetivos
            ),
            Decimal('0.00')
        )

        if importe_actual != solicitud.importe_articulos:

            raise ErrorCancelacion(
                'El importe histórico de los artículos cambió.'
            )

        liberadas_antes = {
            asignacion.pk: asignacion.cantidad_liberada
            for asignacion in asignaciones
        }

        for preparacion in objetivos:

            if preparacion.estado == Preparacion.Estado.PENDIENTE:

                if reserva.estado != ReservaInventario.Estado.CONFIRMADA:

                    raise ErrorCancelacion(
                        'Una unidad pendiente requiere una reserva confirmada.'
                    )

                liberar_inventario_unidad(
                    preparacion,
                    asignaciones
                )

            # Las unidades iniciadas conservan sus consumos.
            # No se modifican responsable, estado ni fechas.

            preparacion.cancelada = True

            preparacion.save(
                update_fields=['cancelada']
            )

        # Verificar nuevamente la correspondencia entre
        # unidades canceladas y cantidades liberadas.

        activas = list(
            Preparacion.objects.filter(
                detalle__pedido=pedido,
                cancelada=False
            )
        )

        destinos_activos = {
            str(preparacion.pk): 'Validación interna de consumo'
            for preparacion in activas
            if preparacion.estado in (
                Preparacion.Estado.PREPARACION,
                Preparacion.Estado.LISTO
            )
        }

        validar_preparaciones_cancelacion(
            pedido,
            asignaciones,
            destinos_activos
        )

        if (
            reserva.estado == ReservaInventario.Estado.CONFIRMADA
            and all(
                asignacion.cantidad_pendiente == CERO
                for asignacion in asignaciones
            )
        ):

            cerrar_reserva(
                pedido.pk,
                'Reserva completada por consumos y cancelaciones parciales'
            )

        reserva.refresh_from_db()

        resumen = obtener_resumen_cancelacion(
            reserva
        )

        for item in resumen:

            liberada_actual = Decimal(
                item['cantidad_liberada']
            )

            liberada_en_solicitud = (
                liberada_actual
                - liberadas_antes[item['asignacion_id']]
            )

            item['liberada_en_solicitud'] = format(
                liberada_en_solicitud,
                '.3f'
            )

        actualizar_estado_pedido_parcial(
            pedido
        )

        return resumen

    except (ErrorReserva, ErrorConsumo) as error:

        raise ErrorCancelacion(
            str(error)
        ) from error


# =====================================================
# RESOLVER CANCELACION PARCIAL
# =====================================================

@transaction.atomic
def resolver_cancelacion_parcial(
    solicitud_id,
    administrador,
    aprobar,
    motivo_resolucion,
    destinos=None
):

    validar_id_cancelacion(
        solicitud_id
    )

    validar_usuario_cancelacion(
        administrador,
        'admin'
    )

    if type(aprobar) is not bool:

        raise ErrorCancelacion(
            'La decisión debe ser booleana.'
        )

    motivo_resolucion = validar_motivo_cancelacion(
        motivo_resolucion
    )

    destinos = normalizar_destinos_cancelacion(
        destinos
    )

    if not aprobar and destinos:

        raise ErrorCancelacion(
            'No se deben declarar destinos al rechazar una solicitud.'
        )

    referencia = SolicitudCancelacionPedido.objects.filter(
        pk=solicitud_id
    ).values('pedido_id').first()

    if referencia is None:

        raise ErrorCancelacion(
            'La solicitud no existe.'
        )

    pedido = Pedido.objects.select_for_update().get(
        pk=referencia['pedido_id']
    )

    solicitud = SolicitudCancelacionPedido.objects.select_for_update().get(
        pk=solicitud_id,
        pedido=pedido
    )

    if not solicitud.preparaciones_objetivo:

        raise ErrorCancelacion(
            'Esta solicitud corresponde a una cancelación total.'
        )

    if solicitud.solicitante_id == administrador.pk:

        raise ErrorCancelacion(
            'El solicitante no puede autorizar su propia solicitud.'
        )

    estado_destino = (
        SolicitudCancelacionPedido.Estado.APROBADA
        if aprobar
        else SolicitudCancelacionPedido.Estado.RECHAZADA
    )

    # =============================================
    # REINTENTOS DE RESOLUCION
    # =============================================

    if solicitud.estado != SolicitudCancelacionPedido.Estado.PENDIENTE:

        if (
            solicitud.estado == estado_destino
            and solicitud.administrador_id == administrador.pk
            and solicitud.motivo_resolucion == motivo_resolucion
            and solicitud.destinos == destinos
        ):

            if aprobar:

                cantidad_canceladas = Preparacion.objects.filter(
                    pk__in=solicitud.preparaciones_objetivo,
                    detalle__pedido=pedido,
                    cancelada=True
                ).count()

                if cantidad_canceladas != len(
                    solicitud.preparaciones_objetivo
                ):

                    raise ErrorCancelacion(
                        'La solicitud aprobada presenta unidades inconsistentes.'
                    )

            return solicitud, False

        raise ErrorCancelacion(
            'La solicitud ya fue resuelta.'
        )

    resumen = []

    if aprobar:

        validar_pedido_cancelable(
            pedido
        )

        resumen = aplicar_cancelacion_parcial(
            pedido,
            solicitud,
            destinos
        )

        try:

            cerrar_incidencias_por_cancelacion(
                pedido=pedido,
                solicitud=solicitud,
                administrador=administrador,
                motivo_resolucion=motivo_resolucion,
                destinos=destinos
            )

        except ErrorIncidencia as error:

            raise ErrorCancelacion(
                str(error)
            ) from error

        
    solicitud.administrador = administrador

    solicitud.estado = estado_destino

    solicitud.motivo_resolucion = motivo_resolucion

    solicitud.destinos = destinos

    solicitud.resumen_inventario = resumen

    solicitud.fecha_resolucion = timezone.now()

    solicitud.save(
        update_fields=[
            'administrador',
            'estado',
            'motivo_resolucion',
            'destinos',
            'resumen_inventario',
            'fecha_resolucion'
        ]
    )

    return solicitud, True


# =====================================================
# CANCELAR INTENTOS ADICIONALES DE UNIDADES OBJETIVO
# =====================================================

def cancelar_repeticiones_objetivos(
    objetivos,
    destinos
):

    try:

        for preparacion in objetivos:

            cancelar_repeticion_vigente(
                preparacion=preparacion,
                destino_producto=destinos.get(
                    str(preparacion.pk)
                )
            )

    except (ErrorRepeticion, ErrorConsumo) as error:

        raise ErrorCancelacion(
            str(error)
        ) from error



