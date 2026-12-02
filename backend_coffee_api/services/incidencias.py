from uuid import UUID
from django.utils import timezone
from django.db import IntegrityError, transaction
from backend_coffee_api.models import RepeticionPreparacion
from backend_coffee_api.models import Pedido, Preparacion, ReservaInventario, IncidenciaPreparacion
from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo
from backend_coffee_api.services.consumos import ErrorConsumo, obtener_requerimientos_preparacion, validar_asignaciones_consumo, verificar_consumo_existente


class ErrorIncidencia(ValueError):

    pass


# =====================================================
# VALIDAR DATOS DE LA INCIDENCIA
# =====================================================

def validar_datos_incidencia(
    preparacion_id,
    usuario,
    clave_operacion,
    tipo,
    descripcion
):

    if (
        isinstance(preparacion_id, bool)
        or not isinstance(preparacion_id, int)
        or preparacion_id <= 0
    ):

        raise ErrorIncidencia(
            'El identificador de la preparación no es válido.'
        )

    if (
        usuario is None
        or usuario.pk is None
        or not usuario.is_active
        or not usuario.groups.filter(name='cocinero').exists()
    ):

        raise ErrorIncidencia(
            'Solo un cocinero activo puede reportar incidencias.'
        )

    if not isinstance(clave_operacion, (str, UUID)):

        raise ErrorIncidencia(
            'Debe proporcionar una clave UUID válida.'
        )

    try:

        clave_operacion = UUID(
            str(clave_operacion)
        )

    except (ValueError, TypeError, AttributeError) as error:

        raise ErrorIncidencia(
            'La clave de operación UUID no es válida.'
        ) from error

    if (
        not isinstance(tipo, str)
        or tipo not in IncidenciaPreparacion.Tipo.values
    ):

        raise ErrorIncidencia(
            'El tipo de incidencia no es válido.'
        )

    if not isinstance(descripcion, str):

        raise ErrorIncidencia(
            'La descripción debe ser un texto.'
        )

    descripcion = descripcion.strip()

    if not descripcion or len(descripcion) > 500:

        raise ErrorIncidencia(
            'La descripción debe contener entre 1 y 500 caracteres.'
        )

    return clave_operacion, tipo, descripcion


# =====================================================
# VALIDAR ESTADO OPERATIVO
# =====================================================

def validar_preparacion_incidencia(
    pedido,
    reserva,
    preparacion,
    usuario
):

    if not pedido.pago_confirmado:

        raise ErrorIncidencia(
            'El pedido no tiene un pago confirmado.'
        )

    if pedido.estado not in (
        Pedido.Estado.PREPARACION,
        Pedido.Estado.LISTO
    ):

        raise ErrorIncidencia(
            'El estado del pedido no permite reportar una incidencia.'
        )

    if preparacion.cancelada:

        raise ErrorIncidencia(
            'La preparación está cancelada.'
        )

    if preparacion.estado not in (
        Preparacion.Estado.PREPARACION,
        Preparacion.Estado.LISTO
    ):

        raise ErrorIncidencia(
            'La preparación todavía no ha iniciado.'
        )

    if preparacion.responsable_id != usuario.pk:

        raise ErrorIncidencia(
            'Solo el responsable de la preparación puede reportar la incidencia.'
        )

    if preparacion.fecha_inicio is None:

        raise ErrorIncidencia(
            'La preparación no tiene una fecha de inicio.'
        )

    if (
        preparacion.estado == Preparacion.Estado.LISTO
        and preparacion.fecha_fin is None
    ):

        raise ErrorIncidencia(
            'La preparación lista no tiene una fecha de finalización.'
        )

    if reserva.estado not in (
        ReservaInventario.Estado.CONFIRMADA,
        ReservaInventario.Estado.CERRADA
    ):

        raise ErrorIncidencia(
            'La reserva de inventario presenta un estado incompatible.'
        )


# =====================================================
# VERIFICAR CONSUMOS ANTERIORES
# =====================================================

def validar_consumo_incidencia(
    preparacion,
    asignaciones
):

    detalle = preparacion.detalle

    asignaciones_detalle = [
        asignacion
        for asignacion in asignaciones
        if asignacion.detalle_pedido_id == detalle.pk
    ]

    if not asignaciones_detalle:

        raise ErrorIncidencia(
            'La preparación no tiene asignaciones de inventario.'
        )

    requerimientos = obtener_requerimientos_preparacion(
        detalle
    )

    movimientos = validar_asignaciones_consumo(
        detalle,
        asignaciones_detalle,
        requerimientos
    )

    movimientos_preparacion = [
        movimiento
        for movimiento in movimientos
        if movimiento.preparacion_id == preparacion.pk
    ]

    if not movimientos_preparacion:

        raise ErrorIncidencia(
            'La preparación no tiene un consumo registrado.'
        )

    verificar_consumo_existente(
        movimientos_preparacion,
        asignaciones_detalle,
        requerimientos
    )


# =====================================================
# VALIDAR REINTENTOS IDEMPOTENTES
# =====================================================

def validar_reintento_incidencia(
    incidencia,
    preparacion,
    usuario,
    tipo,
    descripcion,
    *,
    repeticion_afectada_id=None
):

    if (
        incidencia.preparacion_id != preparacion.pk
        or incidencia.reportante_id != usuario.pk
        or incidencia.tipo != tipo
        or incidencia.descripcion != descripcion
        or incidencia.repeticion_afectada_id != repeticion_afectada_id
    ):

        raise ErrorIncidencia(
            'La clave de operación ya fue utilizada con datos diferentes.'
        )

    return incidencia, False
# =====================================================
# REPORTAR INCIDENCIA DE PREPARACION
# =====================================================

@transaction.atomic
def reportar_incidencia_preparacion(
    preparacion_id,
    usuario,
    clave_operacion,
    tipo,
    descripcion
):

    clave_operacion, tipo, descripcion = (
        validar_datos_incidencia(
            preparacion_id,
            usuario,
            clave_operacion,
            tipo,
            descripcion
        )
    )

    referencia = Preparacion.objects.filter(
        pk=preparacion_id
    ).values(
        'detalle_id',
        'detalle__pedido_id'
    ).first()

    if referencia is None:

        raise ErrorIncidencia(
            'La preparación no existe.'
        )

    try:

        # Mantener el orden habitual de bloqueos:
        # pedido, reserva, inventario y preparación.

        pedido, reserva, asignaciones = bloquear_reserva_ciclo(
            referencia['detalle__pedido_id']
        )

        preparacion = (
            Preparacion.objects.select_for_update()
            .filter(pk=preparacion_id)
            .first()
        )

        if (
            preparacion is None
            or preparacion.detalle_id != referencia['detalle_id']
            or preparacion.detalle.pedido_id != pedido.pk
        ):

            raise ErrorIncidencia(
                'La preparación cambió durante la operación.'
            )

        # =============================================
        # COMPROBAR REINTENTO DE LA MISMA OPERACION
        # =============================================

        existente = IncidenciaPreparacion.objects.filter(
            clave_operacion=clave_operacion
        ).first()

        if existente is not None:

            return validar_reintento_incidencia(
                existente,
                preparacion,
                usuario,
                tipo,
                descripcion
            )

        # =============================================
        # VALIDAR PEDIDO Y CONSUMO
        # =============================================

        validar_preparacion_incidencia(
            pedido,
            reserva,
            preparacion,
            usuario
        )

        if RepeticionPreparacion.objects.filter(
            incidencia_origen__preparacion_id=preparacion.pk
        ).exists():

            raise ErrorIncidencia(
                'Las nuevas incidencias deben asociarse al intento de repetición correspondiente.'
            )

        validar_consumo_incidencia(
            preparacion,
            asignaciones
        )

        pendientes = list(
            IncidenciaPreparacion.objects.select_for_update()
            .filter(
                preparacion=preparacion,
                estado=IncidenciaPreparacion.Estado.PENDIENTE
            )
            .order_by('pk')
        )

        if pendientes:

            raise ErrorIncidencia(
                'La preparación ya tiene una incidencia pendiente.'
            )

        # =============================================
        # REGISTRAR INCIDENCIA
        # =============================================

        try:

            with transaction.atomic():

                incidencia = IncidenciaPreparacion.objects.create(
                    preparacion=preparacion,
                    reportante=usuario,
                    clave_operacion=clave_operacion,
                    tipo=tipo,
                    descripcion=descripcion
                )

        except IntegrityError:

            existente = (
                IncidenciaPreparacion.objects.select_for_update()
                .filter(clave_operacion=clave_operacion)
                .first()
            )

            if existente is None:

                raise

            return validar_reintento_incidencia(
                existente,
                preparacion,
                usuario,
                tipo,
                descripcion
            )

        return incidencia, True

    except (ErrorReserva, ErrorConsumo) as error:

        raise ErrorIncidencia(
            str(error)
        ) from error

# =====================================================
# VALIDAR RESOLUCION ADMINISTRATIVA
# =====================================================

def validar_administrador_incidencia(administrador):

    if (
        administrador is None
        or administrador.pk is None
        or not administrador.is_active
        or not administrador.groups.filter(name='admin').exists()
    ):

        raise ErrorIncidencia(
            'Solo un administrador activo puede resolver incidencias.'
        )


def validar_motivo_resolucion_incidencia(motivo):

    if not isinstance(motivo, str):

        raise ErrorIncidencia(
            'El motivo de resolución debe ser un texto.'
        )

    motivo = motivo.strip()

    if not motivo or len(motivo) > 500:

        raise ErrorIncidencia(
            'El motivo debe contener entre 1 y 500 caracteres.'
        )

    return motivo


# =====================================================
# REGISTRAR RESOLUCION
# =====================================================

def registrar_resolucion_incidencia(
    incidencia,
    administrador,
    resolucion,
    motivo,
    destino_producto=''
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorIncidencia(
            'La resolución requiere una transacción activa.'
        )

    if incidencia.estado != IncidenciaPreparacion.Estado.PENDIENTE:

        raise ErrorIncidencia(
            'La incidencia ya fue resuelta.'
        )

    if incidencia.reportante_id == administrador.pk:

        raise ErrorIncidencia(
            'El reportante no puede resolver su propia incidencia.'
        )

    incidencia.administrador = administrador

    incidencia.estado = (
        IncidenciaPreparacion.Estado.RESUELTA
    )

    incidencia.resolucion = resolucion

    incidencia.motivo_resolucion = motivo

    incidencia.destino_producto = destino_producto

    incidencia.fecha_resolucion = timezone.now()

    incidencia.save(
        update_fields=[
            'administrador',
            'estado',
            'resolucion',
            'motivo_resolucion',
            'destino_producto',
            'fecha_resolucion'
        ]
    )

    return incidencia


# =====================================================
# AUTORIZAR CONTINUACION DE PREPARACION
# =====================================================

@transaction.atomic
def resolver_incidencia_continuar(
    incidencia_id,
    administrador,
    motivo_resolucion,
    *,
    producto_apto=False
):

    if (
        isinstance(incidencia_id, bool)
        or not isinstance(incidencia_id, int)
        or incidencia_id <= 0
    ):

        raise ErrorIncidencia(
            'El identificador de la incidencia no es válido.'
        )

    validar_administrador_incidencia(
        administrador
    )

    motivo_resolucion = validar_motivo_resolucion_incidencia(
        motivo_resolucion
    )

    if producto_apto is not True:

        raise ErrorIncidencia(
            'Debe confirmar expresamente que el producto es apto.'
        )

    referencia = IncidenciaPreparacion.objects.filter(
        pk=incidencia_id
    ).values(
        'preparacion_id',
        'preparacion__detalle__pedido_id'
    ).first()

    if referencia is None:

        raise ErrorIncidencia(
            'La incidencia no existe.'
        )

    try:

        # Mantener el mismo orden de bloqueo que
        # cocina y registro de incidencias.

        pedido, reserva, asignaciones = bloquear_reserva_ciclo(
            referencia['preparacion__detalle__pedido_id']
        )

        preparacion = Preparacion.objects.select_for_update().get(
            pk=referencia['preparacion_id']
        )

        incidencia = IncidenciaPreparacion.objects.select_for_update().get(
            pk=incidencia_id,
            preparacion=preparacion
        )

        if preparacion.detalle.pedido_id != pedido.pk:

            raise ErrorIncidencia(
                'La preparación no pertenece al pedido bloqueado.'
            )

        if incidencia.reportante_id == administrador.pk:

            raise ErrorIncidencia(
                'El reportante no puede resolver su propia incidencia.'
            )

        # =============================================
        # REINTENTO IDEMPOTENTE
        # =============================================

        if incidencia.estado != IncidenciaPreparacion.Estado.PENDIENTE:

            if (
                incidencia.estado == IncidenciaPreparacion.Estado.RESUELTA
                and incidencia.resolucion == IncidenciaPreparacion.Resolucion.CONTINUAR
                and incidencia.administrador_id == administrador.pk
                and incidencia.motivo_resolucion == motivo_resolucion
                and incidencia.destino_producto == ''
            ):

                return incidencia, False

            raise ErrorIncidencia(
                'La incidencia ya fue resuelta con datos diferentes.'
            )

        # =============================================
        # SEGURIDAD DEL PRODUCTO
        # =============================================

        if incidencia.tipo not in (
            IncidenciaPreparacion.Tipo.EQUIPO,
            IncidenciaPreparacion.Tipo.OTRO
        ):

            raise ErrorIncidencia(
                'Este tipo de incidencia no permite continuar con el producto afectado.'
            )

        if incidencia.repeticion_afectada_id is None:

            validar_preparacion_incidencia(
                pedido,
                reserva,
                preparacion,
                incidencia.reportante
            )

            validar_consumo_incidencia(
                preparacion,
                asignaciones
            )

        else:

            from backend_coffee_api.services.repeticiones import validar_repeticion_afectada

            repeticion = RepeticionPreparacion.objects.select_for_update().filter(
                pk=incidencia.repeticion_afectada_id,
                incidencia_origen__preparacion_id=preparacion.pk
            ).first()

            if repeticion is None:

                raise ErrorIncidencia(
                    'La repetición afectada no corresponde a la preparación.'
                )

            validar_repeticion_afectada(
                pedido,
                reserva,
                asignaciones,
                preparacion,
                repeticion,
                incidencia.reportante
            )
        if incidencia.repeticion_afectada_id is None:

            validar_preparacion_incidencia(
                pedido,
                reserva,
                preparacion,
                incidencia.reportante
            )

            validar_consumo_incidencia(
                preparacion,
                asignaciones
            )

        else:

            from backend_coffee_api.services.repeticiones import validar_repeticion_afectada

            repeticion = RepeticionPreparacion.objects.select_for_update().filter(
                pk=incidencia.repeticion_afectada_id,
                incidencia_origen__preparacion_id=preparacion.pk
            ).first()

            if repeticion is None:

                raise ErrorIncidencia(
                    'La repetición afectada no corresponde a la preparación.'
                )

            validar_repeticion_afectada(
                pedido,
                reserva,
                asignaciones,
                preparacion,
                repeticion,
                incidencia.reportante
            )

        if IncidenciaPreparacion.objects.filter(
            preparacion=preparacion,
            estado=IncidenciaPreparacion.Estado.PENDIENTE
        ).exclude(
            pk=incidencia.pk
        ).exists():

            raise ErrorIncidencia(
                'La preparación contiene incidencias pendientes inconsistentes.'
            )

        incidencia = registrar_resolucion_incidencia(
            incidencia=incidencia,
            administrador=administrador,
            resolucion=IncidenciaPreparacion.Resolucion.CONTINUAR,
            motivo=motivo_resolucion
        )

        if incidencia.repeticion_afectada_id is not None:

            from backend_coffee_api.services.repeticiones import actualizar_estado_operativo_pedido

            actualizar_estado_operativo_pedido(
                pedido
            )

        return incidencia, True

    except (ErrorReserva, ErrorConsumo) as error:

        raise ErrorIncidencia(
            str(error)
        ) from error

# =====================================================
# CERRAR INCIDENCIAS POR CANCELACION AUTORIZADA
# =====================================================

def cerrar_incidencias_por_cancelacion(
    pedido,
    solicitud,
    administrador,
    motivo_resolucion,
    destinos
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorIncidencia(
            'La cancelación requiere una transacción activa.'
        )

    validar_administrador_incidencia(
        administrador
    )

    motivo_resolucion = validar_motivo_resolucion_incidencia(
        motivo_resolucion
    )

    if solicitud.pedido_id != pedido.pk:

        raise ErrorIncidencia(
            'La solicitud no pertenece al pedido.'
        )

    if solicitud.estado != 'pendiente':

        raise ErrorIncidencia(
            'La solicitud de cancelación ya fue resuelta.'
        )

    pedido.refresh_from_db(
        fields=['estado']
    )

    consulta = IncidenciaPreparacion.objects.select_for_update().filter(
        preparacion__detalle__pedido_id=pedido.pk,
        estado=IncidenciaPreparacion.Estado.PENDIENTE
    )

    if solicitud.preparaciones_objetivo:

        consulta = consulta.filter(
            preparacion_id__in=solicitud.preparaciones_objetivo
        )

    elif pedido.estado != Pedido.Estado.CANCELADO:

        raise ErrorIncidencia(
            'El pedido todavía no está cancelado.'
        )

    incidencias = list(
        consulta.order_by('pk')
    )

    resueltas = []

    for incidencia in incidencias:

        preparacion = incidencia.preparacion

        if (
            pedido.estado != Pedido.Estado.CANCELADO
            and not preparacion.cancelada
        ):

            raise ErrorIncidencia(
                'La preparación todavía no está cancelada.'
            )

        destino = destinos.get(
            str(preparacion.pk)
        )

        if (
            not isinstance(destino, str)
            or not destino.strip()
            or len(destino) > 255
        ):

            raise ErrorIncidencia(
                'Debe declarar el destino del producto afectado por la incidencia.'
            )

        incidencia = registrar_resolucion_incidencia(
            incidencia=incidencia,
            administrador=administrador,
            resolucion=IncidenciaPreparacion.Resolucion.CANCELAR,
            motivo=motivo_resolucion,
            destino_producto=destino
        )

        resueltas.append(
            incidencia
        )

    return resueltas