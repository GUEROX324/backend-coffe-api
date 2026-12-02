from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from backend_coffee_api.models import Pedido, Preparacion, IncidenciaPreparacion, RepeticionPreparacion, MovimientoInventario
from backend_coffee_api.services.reservas import ErrorReserva, bloquear_reserva_ciclo, obtener_lotes_bloqueados, validar_cantidad_reserva
from backend_coffee_api.services.inventario import ErrorInventario, validar_existencia, validar_existencia_no_comprometida
from backend_coffee_api.services.consumos import ErrorConsumo, obtener_requerimientos_preparacion
from backend_coffee_api.services.incidencias import ErrorIncidencia, validar_administrador_incidencia, validar_motivo_resolucion_incidencia, validar_preparacion_incidencia, validar_consumo_incidencia, registrar_resolucion_incidencia
from django.db import IntegrityError
from backend_coffee_api.services.incidencias import validar_datos_incidencia, validar_reintento_incidencia

CERO = Decimal('0.000')


class ErrorRepeticion(ErrorIncidencia):

    pass


def validar_id_repeticion(valor):

    if isinstance(valor, bool) or not isinstance(valor, int) or valor <= 0:

        raise ErrorRepeticion(
            'El identificador proporcionado no es válido.'
        )


def validar_destino_repeticion(destino):

    if not isinstance(destino, str):

        raise ErrorRepeticion(
            'El destino del producto debe ser un texto.'
        )

    destino = destino.strip()

    if not destino or len(destino) > 255:

        raise ErrorRepeticion(
            'El destino debe contener entre 1 y 255 caracteres.'
        )

    return destino


def bloquear_contexto_repeticion(
    incidencia_id,
    *,
    incluir_lotes_alternativos=False
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorRepeticion(
            'La operación requiere una transacción activa.'
        )

    validar_id_repeticion(incidencia_id)

    referencia = IncidenciaPreparacion.objects.filter(
        pk=incidencia_id
    ).values(
        'preparacion_id',
        'preparacion__detalle__pedido_id'
    ).first()

    if referencia is None:

        raise ErrorRepeticion(
            'La incidencia no existe.'
        )

    pedido, reserva, asignaciones = bloquear_reserva_ciclo(
        referencia['preparacion__detalle__pedido_id'],
        incluir_lotes_alternativos=incluir_lotes_alternativos
    )

    preparacion = Preparacion.objects.select_for_update().get(
        pk=referencia['preparacion_id']
    )

    incidencia = IncidenciaPreparacion.objects.select_for_update().get(
        pk=incidencia_id
    )

    if (
        incidencia.preparacion_id != preparacion.pk
        or preparacion.detalle.pedido_id != pedido.pk
    ):

        raise ErrorRepeticion(
            'La incidencia no corresponde al pedido bloqueado.'
        )

    return pedido, reserva, asignaciones, preparacion, incidencia

# =====================================================
# AUTORIZACION ADMINISTRATIVA DE UNA REPETICION
# =====================================================

# =====================================================
# AUTORIZAR PRIMERA REPETICION O INTENTO SUCESIVO
# =====================================================

@transaction.atomic
def autorizar_repeticion(
    incidencia_id,
    administrador,
    motivo_resolucion,
    destino_producto
):

    validar_administrador_incidencia(administrador)

    motivo_resolucion = validar_motivo_resolucion_incidencia(
        motivo_resolucion
    )

    destino_producto = validar_destino_repeticion(
        destino_producto
    )

    try:

        (
            pedido,
            reserva,
            asignaciones,
            preparacion,
            incidencia
        ) = bloquear_contexto_repeticion(incidencia_id)

        if incidencia.reportante_id == administrador.pk:

            raise ErrorRepeticion(
                'El reportante no puede autorizar su propia repetición.'
            )

        existente = RepeticionPreparacion.objects.select_for_update().filter(
            incidencia_origen_id=incidencia.pk
        ).first()

        # =============================================
        # REINTENTO DE AUTORIZACION
        # =============================================

        if incidencia.estado == IncidenciaPreparacion.Estado.RESUELTA:

            if (
                existente is not None
                and incidencia.resolucion == IncidenciaPreparacion.Resolucion.REPETIR
                and incidencia.administrador_id == administrador.pk
                and incidencia.motivo_resolucion == motivo_resolucion
                and incidencia.destino_producto == destino_producto
            ):

                validar_autorizacion_repeticion(
                    existente,
                    incidencia
                )

                return existente, False

            raise ErrorRepeticion(
                'La incidencia ya fue resuelta con datos diferentes.'
            )

        if existente is not None:

            raise ErrorRepeticion(
                'Existe una repetición sin resolución administrativa válida.'
            )

        if IncidenciaPreparacion.objects.filter(
            preparacion_id=preparacion.pk,
            estado=IncidenciaPreparacion.Estado.PENDIENTE
        ).exclude(pk=incidencia.pk).exists():

            raise ErrorRepeticion(
                'La preparación tiene otras incidencias pendientes.'
            )

        # =============================================
        # IDENTIFICAR EL INTENTO AFECTADO
        # =============================================

        afectada = None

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

            if obtener_cadena_repeticiones(preparacion):

                raise ErrorRepeticion(
                    'La preparación ya tiene una repetición autorizada.'
                )

        else:

            afectada = RepeticionPreparacion.objects.select_for_update().filter(
                pk=incidencia.repeticion_afectada_id,
                incidencia_origen__preparacion_id=preparacion.pk
            ).first()

            if afectada is None:

                raise ErrorRepeticion(
                    'La repetición afectada no pertenece a la preparación.'
                )

            validar_repeticion_afectada(
                pedido,
                reserva,
                asignaciones,
                preparacion,
                afectada,
                incidencia.reportante
            )

        # =============================================
        # DESCARTAR EL INTENTO ADICIONAL ANTERIOR
        # =============================================

        if afectada is not None:

            afectada.estado = (
                RepeticionPreparacion.Estado.CANCELADA
            )

            afectada.fecha_cancelacion = timezone.now()

            afectada.save(
                update_fields=[
                    'estado',
                    'fecha_cancelacion'
                ]
            )

        # =============================================
        # RESOLVER LA INCIDENCIA
        # =============================================

        registrar_resolucion_incidencia(
            incidencia=incidencia,
            administrador=administrador,
            resolucion=IncidenciaPreparacion.Resolucion.REPETIR,
            motivo=motivo_resolucion,
            destino_producto=destino_producto
        )

        # =============================================
        # CREAR EL NUEVO INTENTO
        # =============================================

        repeticion = RepeticionPreparacion.objects.create(
            incidencia_origen=incidencia
        )

        repeticiones = obtener_cadena_repeticiones(
            preparacion
        )

        validar_historial_repeticiones(
            preparacion,
            repeticiones
        )

        actualizar_estado_operativo_pedido(
            pedido
        )

        return repeticion, True

    except ErrorRepeticion:

        raise

    except (
        ErrorReserva,
        ErrorConsumo,
        ErrorIncidencia
    ) as error:

        raise ErrorRepeticion(str(error)) from error

# =====================================================
# PLANIFICAR CONSUMO ADICIONAL
# =====================================================

def planificar_consumo_repeticion(
    requerimientos,
    ingredientes,
    lotes_disponibles
):

    plan = []

    hoy = timezone.localdate()

    for ingrediente_id in sorted(requerimientos):

        requerimiento = requerimientos[ingrediente_id]

        ingrediente = ingredientes.get(ingrediente_id)

        if ingrediente is None:

            raise ErrorRepeticion(
                'No fue posible verificar un ingrediente de la receta.'
            )

        if not ingrediente.activo:

            raise ErrorRepeticion(
                f'El ingrediente {ingrediente.nombre} está desactivado.'
            )

        if ingrediente.unidad != requerimiento['unidad']:

            raise ErrorRepeticion(
                'La unidad del ingrediente no coincide con la receta histórica.'
            )

        pendiente = requerimiento['cantidad']

        for registro in lotes_disponibles.get(ingrediente_id, []):

            if pendiente == CERO:

                break

            lote = registro['lote']

            if (
                lote.fecha_caducidad is not None
                and lote.fecha_caducidad <= hoy
            ):

                continue

            disponible = registro['disponible']

            if disponible <= CERO:

                continue

            cantidad = validar_cantidad_reserva(
                min(pendiente, disponible),
                ingrediente.unidad
            )

            # Conservar la referencia del ingrediente bloqueado.

            lote.ingrediente = ingrediente

            plan.append({
                'lote': lote,
                'cantidad': cantidad
            })

            registro['disponible'] -= cantidad

            pendiente -= cantidad

        if pendiente != CERO:

            raise ErrorRepeticion(
                f'Inventario disponible insuficiente para repetir '
                f'el producto. Ingrediente: {ingrediente.nombre}. '
                f'Faltante: {pendiente:.3f} {ingrediente.unidad}.'
            )

    return plan

# =====================================================
# REGISTRAR CONSUMO DE UN LOTE
# =====================================================

def registrar_consumo_repeticion(
    repeticion,
    usuario,
    lote,
    cantidad
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorRepeticion(
            'El consumo requiere una transacción activa.'
        )

    cantidad = validar_cantidad_reserva(
        cantidad,
        lote.ingrediente.unidad
    )

    if not lote.ingrediente.activo or lote.vencido:

        raise ErrorRepeticion(
            'No se permite consumir mercancía vencida o desactivada.'
        )

    existencia_anterior = lote.existencia

    existencia_posterior = existencia_anterior - cantidad

    validar_existencia(
        existencia_posterior,
        lote.ingrediente
    )

    # A diferencia del consumo original, aqui no
    # se reduce ninguna cantidad reservada.

    validar_existencia_no_comprometida(
        lote,
        existencia_posterior
    )

    movimiento = MovimientoInventario.objects.create(
        lote=lote,
        usuario=usuario,
        preparacion=None,
        repeticion=repeticion,
        tipo=MovimientoInventario.Tipo.CONSUMO,
        cantidad=-cantidad,
        existencia_anterior=existencia_anterior,
        existencia_posterior=existencia_posterior,
        motivo=f'Consumo adicional de repetición #{repeticion.pk}'
    )

    lote.existencia = existencia_posterior

    lote.save(
        update_fields=[
            'existencia',
            'update'
        ]
    )

    return movimiento

# =====================================================
# VERIFICAR CONSUMO EXISTENTE DE REPETICION
# =====================================================

def verificar_consumo_repeticion(
    repeticion,
    requerimientos
):

    movimientos = list(
        MovimientoInventario.objects.filter(
            repeticion_id=repeticion.pk
        ).select_related(
            'lote__ingrediente'
        ).order_by('pk')
    )

    if not movimientos:

        raise ErrorRepeticion(
            'La repetición no tiene consumos registrados.'
        )

    cantidades = defaultdict(lambda: CERO)

    for movimiento in movimientos:

        ingrediente = movimiento.lote.ingrediente

        requerimiento = requerimientos.get(ingrediente.pk)

        if (
            movimiento.tipo != MovimientoInventario.Tipo.CONSUMO
            or movimiento.preparacion_id is not None
            or movimiento.cantidad >= CERO
            or movimiento.usuario_id != repeticion.responsable_id
        ):

            raise ErrorRepeticion(
                'La repetición contiene un movimiento incompatible.'
            )

        if requerimiento is None:

            raise ErrorRepeticion(
                'El consumo contiene un ingrediente ajeno a la receta.'
            )

        if ingrediente.unidad != requerimiento['unidad']:

            raise ErrorRepeticion(
                'La unidad del consumo adicional es inconsistente.'
            )

        cantidades[ingrediente.pk] += -movimiento.cantidad

    for ingrediente_id, requerimiento in requerimientos.items():

        if cantidades[ingrediente_id] != requerimiento['cantidad']:

            raise ErrorRepeticion(
                'El consumo adicional no coincide con la receta histórica.'
            )

    return movimientos


# =====================================================
# INICIAR REPETICION Y CONSUMIR INGREDIENTES
# =====================================================

@transaction.atomic
def iniciar_repeticion(
    repeticion_id,
    usuario
):

    validar_id_repeticion(repeticion_id)

    if (
        usuario is None
        or usuario.pk is None
        or not usuario.is_active
        or not usuario.groups.filter(name='cocinero').exists()
    ):

        raise ErrorRepeticion(
            'Solo un cocinero activo puede iniciar una repetición.'
        )

    incidencia_id = RepeticionPreparacion.objects.filter(
        pk=repeticion_id
    ).values_list(
        'incidencia_origen_id',
        flat=True
    ).first()

    if incidencia_id is None:

        raise ErrorRepeticion(
            'La repetición solicitada no existe.'
        )

    try:

        (
            pedido,
            reserva,
            asignaciones,
            preparacion,
            incidencia
        ) = bloquear_contexto_repeticion(
            incidencia_id,
            incluir_lotes_alternativos=True
        )

        repeticion = RepeticionPreparacion.objects.select_for_update().get(
            pk=repeticion_id,
            incidencia_origen_id=incidencia.pk
        )

        # =============================================
        # COMPROBAR AUTORIZACION ADMINISTRATIVA
        # =============================================

        validar_autorizacion_repeticion(
            repeticion,
            incidencia
        )

        repeticiones = validar_repeticion_vigente(
            preparacion,
            repeticion
        )

        requerimientos = validar_historial_repeticiones(
            preparacion,
            repeticiones
        )

        # =============================================
        # REINTENTO IDEMPOTENTE
        # =============================================

        if repeticion.estado in (
            RepeticionPreparacion.Estado.PREPARACION,
            RepeticionPreparacion.Estado.LISTA
        ):

            if repeticion.responsable_id != usuario.pk:

                raise ErrorRepeticion(
                    'La repetición pertenece a otro cocinero.'
                )

            verificar_consumo_repeticion(
                repeticion,
                requerimientos
            )

            return repeticion, False

        # =============================================
        # VALIDAR NUEVO INICIO
        # =============================================

        if repeticion.estado != RepeticionPreparacion.Estado.AUTORIZADA:

            raise ErrorRepeticion(
                'El estado de la repetición no permite iniciarla.'
            )

        if preparacion.responsable_id != usuario.pk:

            raise ErrorRepeticion(
                'Solo el cocinero responsable puede iniciar esta repetición.'
            )

        validar_preparacion_incidencia(
            pedido,
            reserva,
            preparacion,
            usuario
        )

        validar_consumo_incidencia(
            preparacion,
            asignaciones
        )

        if IncidenciaPreparacion.objects.filter(
            preparacion_id=preparacion.pk,
            estado=IncidenciaPreparacion.Estado.PENDIENTE
        ).exists():

            raise ErrorRepeticion(
                'La unidad tiene incidencias pendientes.'
            )

        if MovimientoInventario.objects.filter(
            repeticion_id=repeticion.pk
        ).exists():

            raise ErrorRepeticion(
                'La repetición autorizada ya presenta consumos inconsistentes.'
            )

        # =============================================
        # RECUPERAR INVENTARIO DISPONIBLE BAJO BLOQUEO
        # =============================================

        ingredientes = {
            asignacion.lote.ingrediente_id:
            asignacion.lote.ingrediente
            for asignacion in asignaciones
        }

        lotes_disponibles = obtener_lotes_bloqueados(
            ingredientes
        )

        plan = planificar_consumo_repeticion(
            requerimientos,
            ingredientes,
            lotes_disponibles
        )

        # =============================================
        # REGISTRAR TODOS LOS CONSUMOS
        # =============================================

        for item in plan:

            registrar_consumo_repeticion(
                repeticion=repeticion,
                usuario=usuario,
                lote=item['lote'],
                cantidad=item['cantidad']
            )

        # =============================================
        # ACTUALIZAR ESTADO DEL INTENTO ADICIONAL
        # =============================================

        repeticion.responsable = usuario

        repeticion.estado = (
            RepeticionPreparacion.Estado.PREPARACION
        )

        repeticion.fecha_inicio = timezone.now()

        repeticion.save(
            update_fields=[
                'responsable',
                'estado',
                'fecha_inicio'
            ]
        )

        verificar_consumo_repeticion(
            repeticion,
            requerimientos
        )

        return repeticion, True

    except ErrorRepeticion:

        raise

    except (
        ErrorReserva,
        ErrorConsumo,
        ErrorInventario,
        ErrorIncidencia
    ) as error:

        raise ErrorRepeticion(str(error)) from error


# =====================================================
# ESTADO OPERATIVO DE LAS UNIDADES VENDIDAS
# =====================================================

def obtener_estado_operativo_preparacion(preparacion):

    try:

        repeticiones = obtener_cadena_repeticiones(
            preparacion
        )

    except ErrorRepeticion:

        # Ante una cadena inconsistente, no considerar
        # la unidad apta para su entrega.

        return Preparacion.Estado.PREPARACION

    if not repeticiones:

        return preparacion.estado

    repeticion = repeticiones[-1]

    if IncidenciaPreparacion.objects.filter(
        preparacion_id=preparacion.pk,
        estado=IncidenciaPreparacion.Estado.PENDIENTE
    ).exists():

        return Preparacion.Estado.PREPARACION

    if repeticion.estado == RepeticionPreparacion.Estado.LISTA:

        return Preparacion.Estado.LISTO

    return Preparacion.Estado.PREPARACION

# =====================================================
# CALCULAR ESTADO GENERAL DEL PEDIDO
# =====================================================

def actualizar_estado_operativo_pedido(pedido):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorConsumo(
            'La actualización del pedido requiere una transacción activa.'
        )

    if pedido.estado in (
        Pedido.Estado.CANCELADO,
        Pedido.Estado.ENTREGADO
    ):

        raise ErrorConsumo(
            'No se puede modificar el estado operativo de un pedido terminado.'
        )

    preparaciones = list(
        Preparacion.objects.filter(
            detalle__pedido_id=pedido.pk,
            cancelada=False
        ).order_by('pk')
    )

    if not preparaciones:

        raise ErrorConsumo(
            'El pedido no tiene preparaciones activas.'
        )

    estados = [
        obtener_estado_operativo_preparacion(preparacion)
        for preparacion in preparaciones
    ]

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

    return nuevo_estado

# =====================================================
# VERIFICAR AUTORIZACION DE UN INTENTO ADICIONAL
# =====================================================

def validar_autorizacion_repeticion(
    repeticion,
    incidencia
):

    if (
        repeticion.incidencia_origen_id != incidencia.pk
        or incidencia.estado != IncidenciaPreparacion.Estado.RESUELTA
        or incidencia.resolucion != IncidenciaPreparacion.Resolucion.REPETIR
        or incidencia.administrador_id is None
        or incidencia.fecha_resolucion is None
        or incidencia.administrador_id == incidencia.reportante_id
        or not incidencia.motivo_resolucion.strip()
        or not incidencia.destino_producto.strip()
    ):

        raise ErrorRepeticion(
            'La repetición no tiene una autorización válida.'
        )

# =====================================================
# FINALIZAR REPETICION SIN DUPLICAR EL CONSUMO
# =====================================================

@transaction.atomic
def finalizar_repeticion(
    repeticion_id,
    usuario
):

    validar_id_repeticion(repeticion_id)

    if (
        usuario is None
        or usuario.pk is None
        or not usuario.is_active
        or not usuario.groups.filter(name='cocinero').exists()
    ):

        raise ErrorRepeticion(
            'Solo un cocinero activo puede finalizar una repetición.'
        )

    incidencia_id = RepeticionPreparacion.objects.filter(
        pk=repeticion_id
    ).values_list(
        'incidencia_origen_id',
        flat=True
    ).first()

    if incidencia_id is None:

        raise ErrorRepeticion(
            'La repetición solicitada no existe.'
        )

    try:

        (
            pedido,
            reserva,
            asignaciones,
            preparacion,
            incidencia
        ) = bloquear_contexto_repeticion(
            incidencia_id,
            incluir_lotes_alternativos=True
        )

        repeticion = RepeticionPreparacion.objects.select_for_update().get(
            pk=repeticion_id,
            incidencia_origen_id=incidencia.pk
        )

        validar_autorizacion_repeticion(
            repeticion,
            incidencia
        )

        repeticiones = validar_repeticion_vigente(
            preparacion,
            repeticion
        )

        validar_historial_repeticiones(
            preparacion,
            repeticiones
        )

        if repeticion.estado not in (
            RepeticionPreparacion.Estado.PREPARACION,
            RepeticionPreparacion.Estado.LISTA
        ):

            raise ErrorRepeticion(
                'La repetición debe iniciar antes de finalizar.'
            )

        if repeticion.responsable_id != usuario.pk:

            raise ErrorRepeticion(
                'Solo el responsable puede finalizar esta repetición.'
            )

        requerimientos = obtener_requerimientos_preparacion(
            preparacion.detalle
        )

        validar_consumo_incidencia(
            preparacion,
            asignaciones
        )

        # Comprobar el consumo ya registrado.
        # No ejecutar nuevamente iniciar_repeticion.

        verificar_consumo_repeticion(
            repeticion,
            requerimientos
        )

        if (
            repeticion.fecha_inicio is None
            or repeticion.responsable_id is None
        ):

            raise ErrorRepeticion(
                'La repetición presenta datos de inicio inconsistentes.'
            )

        # =============================================
        # REINTENTO IDEMPOTENTE
        # =============================================

        if repeticion.estado == RepeticionPreparacion.Estado.LISTA:

            if repeticion.fecha_fin is None:

                raise ErrorRepeticion(
                    'La repetición lista no tiene fecha de finalización.'
                )

            return repeticion, False

        # =============================================
        # VALIDAR NUEVA FINALIZACION
        # =============================================

        validar_preparacion_incidencia(
            pedido,
            reserva,
            preparacion,
            usuario
        )

        if IncidenciaPreparacion.objects.filter(
            preparacion_id=preparacion.pk,
            estado=IncidenciaPreparacion.Estado.PENDIENTE
        ).exists():

            raise ErrorRepeticion(
                'La unidad tiene incidencias pendientes de resolución.'
            )

        # =============================================
        # FINALIZAR EL INTENTO ADICIONAL
        # =============================================

        repeticion.estado = (
            RepeticionPreparacion.Estado.LISTA
        )

        repeticion.fecha_fin = timezone.now()

        repeticion.save(
            update_fields=[
                'estado',
                'fecha_fin'
            ]
        )

        actualizar_estado_operativo_pedido(
            pedido
        )

        return repeticion, True

    except ErrorRepeticion:

        raise

    except (
        ErrorReserva,
        ErrorConsumo,
        ErrorIncidencia
    ) as error:

        raise ErrorRepeticion(str(error)) from error


# =====================================================
# VALIDAR REPETICION PARA ENTREGA
# =====================================================

# =====================================================
# VALIDAR CADENA COMPLETA ANTES DE ENTREGAR
# =====================================================

def validar_repeticion_para_entrega(
    preparacion,
    controlar_inventario
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorRepeticion(
            'La validación de entrega requiere una transacción activa.'
        )

    repeticiones = obtener_cadena_repeticiones(
        preparacion
    )

    if not repeticiones:

        return

    if not controlar_inventario:

        raise ErrorRepeticion(
            'Una unidad repetida requiere una reserva original de inventario.'
        )

    vigente = repeticiones[-1]

    if (
        preparacion.estado not in (
            Preparacion.Estado.PREPARACION,
            Preparacion.Estado.LISTO
        )
        or preparacion.fecha_inicio is None
    ):

        raise ErrorRepeticion(
            'La preparación original presenta un estado inconsistente.'
        )

    if vigente.estado != RepeticionPreparacion.Estado.LISTA:

        raise ErrorRepeticion(
            'El último intento todavía no está listo para entregar.'
        )

    if IncidenciaPreparacion.objects.filter(
        preparacion_id=preparacion.pk,
        estado=IncidenciaPreparacion.Estado.PENDIENTE
    ).exists():

        raise ErrorRepeticion(
            'La unidad tiene incidencias pendientes de resolución.'
        )

    validar_historial_repeticiones(
        preparacion,
        repeticiones
    )

# =====================================================
# RECUPERAR Y VALIDAR CADENA DE REPETICIONES
# =====================================================

def obtener_cadena_repeticiones(preparacion):

    repeticiones = list(
        RepeticionPreparacion.objects.filter(
            incidencia_origen__preparacion_id=preparacion.pk
        ).select_related(
            'incidencia_origen'
        ).order_by('pk')
    )

    incidencias_autorizadas = set(
        IncidenciaPreparacion.objects.filter(
            preparacion_id=preparacion.pk,
            estado=IncidenciaPreparacion.Estado.RESUELTA,
            resolucion=IncidenciaPreparacion.Resolucion.REPETIR
        ).values_list(
            'pk',
            flat=True
        )
    )

    incidencias_registradas = {
        repeticion.incidencia_origen_id
        for repeticion in repeticiones
    }

    if incidencias_autorizadas != incidencias_registradas:

        raise ErrorRepeticion(
            'Existen autorizaciones de repetición inconsistentes.'
        )

    anterior = None

    for indice, repeticion in enumerate(repeticiones):

        incidencia = repeticion.incidencia_origen

        validar_autorizacion_repeticion(
            repeticion,
            incidencia
        )

        if incidencia.preparacion_id != preparacion.pk:

            raise ErrorRepeticion(
                'La incidencia no pertenece a la unidad vendida.'
            )

        anterior_id = (
            anterior.pk
            if anterior is not None
            else None
        )

        if incidencia.repeticion_afectada_id != anterior_id:

            raise ErrorRepeticion(
                'La cadena de repeticiones presenta relaciones inconsistentes.'
            )

        if incidencia.reportante_id != preparacion.responsable_id:

            raise ErrorRepeticion(
                'La incidencia tiene un responsable incompatible.'
            )

        if anterior is not None:

            if (
                anterior.estado != RepeticionPreparacion.Estado.CANCELADA
                or anterior.fecha_cancelacion is None
                or anterior.fecha_inicio is None
                or anterior.responsable_id != incidencia.reportante_id
            ):

                raise ErrorRepeticion(
                    'El intento anterior no fue descartado correctamente.'
                )

        es_ultimo = indice == len(repeticiones) - 1

        if es_ultimo:

            cancelacion_comercial = (
                preparacion.cancelada
                or Pedido.objects.filter(
                    pk=preparacion.detalle.pedido_id,
                    estado=Pedido.Estado.CANCELADO
                ).exists()
            )

            if cancelacion_comercial:

                if (
                    repeticion.estado
                    != RepeticionPreparacion.Estado.CANCELADA
                ):

                    raise ErrorRepeticion(
                        'Una unidad cancelada conserva una repetición vigente.'
                    )

            else:

                if repeticion.estado not in (
                    RepeticionPreparacion.Estado.AUTORIZADA,
                    RepeticionPreparacion.Estado.PREPARACION,
                    RepeticionPreparacion.Estado.LISTA
                ):

                    raise ErrorRepeticion(
                        'El último intento presenta un estado incompatible.'
                    )

        anterior = repeticion

    return repeticiones

# =====================================================
# VALIDAR HISTORIAL DE CONSUMOS ADICIONALES
# =====================================================

def validar_historial_repeticiones(
    preparacion,
    repeticiones
):

    requerimientos = obtener_requerimientos_preparacion(
        preparacion.detalle
    )

    for repeticion in repeticiones:

        sin_iniciar = (
            repeticion.estado == RepeticionPreparacion.Estado.AUTORIZADA
            or (
                repeticion.estado == RepeticionPreparacion.Estado.CANCELADA
                and repeticion.fecha_inicio is None
            )
        )

        if sin_iniciar:

            if (
                repeticion.responsable_id is not None
                or repeticion.fecha_inicio is not None
                or repeticion.fecha_fin is not None
            ):

                raise ErrorRepeticion(
                    'Una repetición sin iniciar presenta datos operativos inconsistentes.'
                )

            if MovimientoInventario.objects.filter(
                repeticion_id=repeticion.pk
            ).exists():

                raise ErrorRepeticion(
                    'Una repetición sin iniciar presenta consumos anticipados.'
                )

            continue

        if (
            repeticion.fecha_inicio is None
            or repeticion.responsable_id is None
            or repeticion.responsable_id != preparacion.responsable_id
        ):

            raise ErrorRepeticion(
                'El historial contiene intentos con datos de inicio inválidos.'
            )

        if (
            repeticion.estado == RepeticionPreparacion.Estado.LISTA
            and repeticion.fecha_fin is None
        ):

            raise ErrorRepeticion(
                'Una repetición lista no tiene fecha de finalización.'
            )

        verificar_consumo_repeticion(
            repeticion,
            requerimientos
        )

    return requerimientos


# =====================================================
# VALIDAR QUE UNA REPETICION SEA EL INTENTO VIGENTE
# =====================================================

def validar_repeticion_vigente(
    preparacion,
    repeticion
):

    repeticiones = obtener_cadena_repeticiones(
        preparacion
    )

    if (
        not repeticiones
        or repeticiones[-1].pk != repeticion.pk
    ):

        raise ErrorRepeticion(
            'La repetición ya no es el intento vigente de la unidad.'
        )

    return repeticiones

# =====================================================
# VALIDAR UNA REPETICION AFECTADA POR INCIDENCIA
# =====================================================

def validar_repeticion_afectada(
    pedido,
    reserva,
    asignaciones,
    preparacion,
    repeticion,
    usuario
):

    validar_preparacion_incidencia(
        pedido,
        reserva,
        preparacion,
        usuario
    )

    repeticiones = validar_repeticion_vigente(
        preparacion,
        repeticion
    )

    if repeticion.estado not in (
        RepeticionPreparacion.Estado.PREPARACION,
        RepeticionPreparacion.Estado.LISTA
    ):

        raise ErrorRepeticion(
            'La repetición todavía no ha iniciado.'
        )

    if repeticion.responsable_id != usuario.pk:

        raise ErrorRepeticion(
            'Solo el responsable de la repetición puede reportar incidencias.'
        )

    validar_consumo_incidencia(
        preparacion,
        asignaciones
    )

    validar_historial_repeticiones(
        preparacion,
        repeticiones
    )

# =====================================================
# REPORTAR INCIDENCIA SOBRE UN INTENTO ADICIONAL
# =====================================================

@transaction.atomic
def reportar_incidencia_repeticion(
    repeticion_id,
    usuario,
    clave_operacion,
    tipo,
    descripcion
):

    validar_id_repeticion(repeticion_id)

    referencia = RepeticionPreparacion.objects.filter(
        pk=repeticion_id
    ).values(
        'incidencia_origen_id',
        'incidencia_origen__preparacion_id'
    ).first()

    if referencia is None:

        raise ErrorRepeticion(
            'La repetición solicitada no existe.'
        )

    clave_operacion, tipo, descripcion = validar_datos_incidencia(
        referencia['incidencia_origen__preparacion_id'],
        usuario,
        clave_operacion,
        tipo,
        descripcion
    )

    try:

        (
            pedido,
            reserva,
            asignaciones,
            preparacion,
            incidencia_origen
        ) = bloquear_contexto_repeticion(
            referencia['incidencia_origen_id']
        )

        repeticion = RepeticionPreparacion.objects.select_for_update().get(
            pk=repeticion_id,
            incidencia_origen_id=incidencia_origen.pk
        )

        # =============================================
        # REINTENTO DE UN REPORTE EXISTENTE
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
                descripcion,
                repeticion_afectada_id=repeticion.pk
            )

        # =============================================
        # VALIDAR INTENTO VIGENTE
        # =============================================

        validar_repeticion_afectada(
            pedido,
            reserva,
            asignaciones,
            preparacion,
            repeticion,
            usuario
        )

        if IncidenciaPreparacion.objects.filter(
            preparacion_id=preparacion.pk,
            estado=IncidenciaPreparacion.Estado.PENDIENTE
        ).exists():

            raise ErrorRepeticion(
                'La preparación ya tiene una incidencia pendiente.'
            )

        # =============================================
        # CREAR NUEVA INCIDENCIA
        # =============================================

        try:

            with transaction.atomic():

                incidencia = IncidenciaPreparacion.objects.create(
                    preparacion=preparacion,
                    repeticion_afectada=repeticion,
                    reportante=usuario,
                    clave_operacion=clave_operacion,
                    tipo=tipo,
                    descripcion=descripcion
                )

        except IntegrityError:

            existente = IncidenciaPreparacion.objects.select_for_update().filter(
                clave_operacion=clave_operacion
            ).first()

            if existente is None:

                raise

            return validar_reintento_incidencia(
                existente,
                preparacion,
                usuario,
                tipo,
                descripcion,
                repeticion_afectada_id=repeticion.pk
            )

        actualizar_estado_operativo_pedido(
            pedido
        )

        return incidencia, True

    except ErrorRepeticion:

        raise

    except (
        ErrorReserva,
        ErrorConsumo,
        ErrorIncidencia
    ) as error:

        raise ErrorRepeticion(str(error)) from error

# =====================================================
# CANCELAR EL INTENTO VIGENTE DE UNA UNIDAD
# =====================================================

def cancelar_repeticion_vigente(
    preparacion,
    destino_producto
):

    if not transaction.get_connection().in_atomic_block:

        raise ErrorRepeticion(
            'La cancelación requiere una transacción activa.'
        )

    if preparacion.cancelada:

        raise ErrorRepeticion(
            'La unidad ya está cancelada comercialmente.'
        )

    repeticiones = obtener_cadena_repeticiones(
        preparacion
    )

    if not repeticiones:

        return None

    validar_destino_repeticion(
        destino_producto
    )

    validar_historial_repeticiones(
        preparacion,
        repeticiones
    )

    vigente = RepeticionPreparacion.objects.select_for_update().get(
        pk=repeticiones[-1].pk
    )

    if vigente.estado not in (
        RepeticionPreparacion.Estado.AUTORIZADA,
        RepeticionPreparacion.Estado.PREPARACION,
        RepeticionPreparacion.Estado.LISTA
    ):

        raise ErrorRepeticion(
            'La repetición vigente no puede cancelarse.'
        )

    pendientes = list(
        IncidenciaPreparacion.objects.select_for_update().filter(
            preparacion_id=preparacion.pk,
            estado=IncidenciaPreparacion.Estado.PENDIENTE
        ).order_by('pk')
    )

    if len(pendientes) > 1:

        raise ErrorRepeticion(
            'La unidad presenta múltiples incidencias pendientes.'
        )

    if pendientes:

        incidencia = pendientes[0]

        if (
            incidencia.repeticion_afectada_id != vigente.pk
            or vigente.estado == RepeticionPreparacion.Estado.AUTORIZADA
            or incidencia.reportante_id != vigente.responsable_id
        ):

            raise ErrorRepeticion(
                'La incidencia pendiente no corresponde al intento vigente.'
            )

    # No modificar consumos, responsable ni fechas
    # historicas de inicio y finalizacion.

    vigente.estado = (
        RepeticionPreparacion.Estado.CANCELADA
    )

    vigente.fecha_cancelacion = timezone.now()

    vigente.save(
        update_fields=[
            'estado',
            'fecha_cancelacion'
        ]
    )

    return vigente


# =====================================================
# VALIDAR REPETICIONES CANCELADAS COMERCIALMENTE
# =====================================================

def validar_repeticiones_canceladas(
    preparacion,
    controlar_inventario=True
):

    repeticiones = obtener_cadena_repeticiones(
        preparacion
    )

    if not repeticiones:

        return []

    if not controlar_inventario:

        raise ErrorRepeticion(
            'Una unidad repetida requiere inventario reservado originalmente.'
        )

    cancelacion_comercial = (
        preparacion.cancelada
        or Pedido.objects.filter(
            pk=preparacion.detalle.pedido_id,
            estado=Pedido.Estado.CANCELADO
        ).exists()
    )

    if not cancelacion_comercial:

        raise ErrorRepeticion(
            'La unidad todavía no está cancelada comercialmente.'
        )

    if any(
        repeticion.estado != RepeticionPreparacion.Estado.CANCELADA
        for repeticion in repeticiones
    ):

        raise ErrorRepeticion(
            'La unidad cancelada conserva intentos adicionales activos.'
        )

    validar_historial_repeticiones(
        preparacion,
        repeticiones
    )

    return repeticiones