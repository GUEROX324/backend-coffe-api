from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import UUID
from django.db import transaction, IntegrityError
from django.utils import timezone
from backend_coffee_api.models import Proveedor, OrdenCompra, DetalleOrdenCompra, RecepcionMercancia, DetalleRecepcion, Ingrediente, MovimientoInventario
from backend_coffee_api.services.recetas import convertir_cantidad, ErrorReceta
from backend_coffee_api.services.inventario import registrar_entrada, ErrorInventario

# =====================================================
# CONFIGURACIÓN GENERAL
# =====================================================

CERO = Decimal('0.000')
PRECISION_CANTIDAD = Decimal('0.001')
PRECISION_COSTO = Decimal('0.000001')

CANTIDAD_MAXIMA = Decimal('999999999.999')
COSTO_MAXIMO = Decimal('999999.999999')

MAX_DETALLES = 50


class ErrorCompra(ValueError):
    pass


# =====================================================
# VALIDACIONES GENERALES
# =====================================================

def validar_usuario(usuario):

    if (
        usuario is None
        or not getattr(usuario, 'pk', None)
        or not getattr(usuario, 'is_active', False)
    ):

        raise ErrorCompra(
            'El usuario responsable no es válido.'
        )


def validar_id(valor, campo):

    if (
        isinstance(valor, bool)
        or not isinstance(valor, int)
        or valor <= 0
    ):

        raise ErrorCompra(
            f'El identificador de {campo} no es válido.'
        )

    return valor


def validar_texto(valor, campo, maximo, obligatorio=False):

    if not isinstance(valor, str):

        raise ErrorCompra(
            f'El campo {campo} debe ser texto.'
        )

    valor = valor.strip()

    if obligatorio and not valor:

        raise ErrorCompra(
            f'El campo {campo} es obligatorio.'
        )

    if len(valor) > maximo:

        raise ErrorCompra(
            f'El campo {campo} supera la longitud permitida.'
        )

    return valor


def validar_decimal(
    valor,
    campo,
    precision,
    maximo,
    permitir_cero=False
):

    try:

        cantidad = Decimal(str(valor))

        if not cantidad.is_finite():

            raise ErrorCompra(
                f'El campo {campo} no es válido.'
            )

        if cantidad < 0:

            raise ErrorCompra(
                f'El campo {campo} no puede ser negativo.'
            )

        if not permitir_cero and cantidad == 0:

            raise ErrorCompra(
                f'El campo {campo} debe ser mayor a cero.'
            )

        if cantidad > maximo:

            raise ErrorCompra(
                f'El campo {campo} supera el máximo permitido.'
            )

        normalizado = cantidad.quantize(precision)

        if normalizado != cantidad:

            raise ErrorCompra(
                f'El campo {campo} tiene demasiados decimales.'
            )

        return normalizado

    except (InvalidOperation, TypeError, ValueError) as error:

        if isinstance(error, ErrorCompra):
            raise

        raise ErrorCompra(
            f'El campo {campo} no es válido.'
        ) from error


def validar_fecha(valor, campo, opcional=False):

    if valor is None and opcional:
        return None

    if type(valor) is not date:

        raise ErrorCompra(
            f'La fecha de {campo} no es válida.'
        )

    return valor


def validar_lista_detalles(detalles):

    if not isinstance(detalles, (list, tuple)):

        raise ErrorCompra(
            'Debes proporcionar una lista de detalles.'
        )

    if not 1 <= len(detalles) <= MAX_DETALLES:

        raise ErrorCompra(
            f'Debes registrar entre 1 y {MAX_DETALLES} detalles.'
        )

    for detalle in detalles:

        if not isinstance(detalle, dict):

            raise ErrorCompra(
                'El formato de un detalle no es válido.'
            )


# =====================================================
# BLOQUEOS Y CONSULTAS
# =====================================================

def bloquear_proveedor(proveedor_id, exigir_activo=True):

    validar_id(proveedor_id, 'proveedor')

    try:

        proveedor = Proveedor.objects.select_for_update().get(
            pk=proveedor_id
        )

    except Proveedor.DoesNotExist as error:

        raise ErrorCompra(
            'El proveedor no existe.'
        ) from error

    if exigir_activo and not proveedor.activo:

        raise ErrorCompra(
            'El proveedor está desactivado.'
        )

    return proveedor


def bloquear_orden(orden_id, exigir_proveedor_activo=True):

    validar_id(orden_id, 'orden')

    try:

        proveedor_id = OrdenCompra.objects.values_list(
            'proveedor_id',
            flat=True
        ).get(pk=orden_id)

        proveedor = bloquear_proveedor(
            proveedor_id,
            exigir_activo=exigir_proveedor_activo
        )

        orden = OrdenCompra.objects.select_for_update().get(
            pk=orden_id,
            proveedor=proveedor
        )

        return orden

    except OrdenCompra.DoesNotExist as error:

        raise ErrorCompra(
            'La orden de compra no existe.'
        ) from error


def bloquear_ingredientes(identificadores):

    ids = sorted(set(identificadores))

    ingredientes = {
        ingrediente.pk: ingrediente
        for ingrediente in Ingrediente.objects.select_for_update()
        .filter(pk__in=ids)
        .order_by('pk')
    }

    if len(ingredientes) != len(ids):

        raise ErrorCompra(
            'Uno o más ingredientes no existen.'
        )

    for ingrediente in ingredientes.values():

        if not ingrediente.activo:

            raise ErrorCompra(
                f'El ingrediente {ingrediente.nombre} está desactivado.'
            )

    return ingredientes


# =====================================================
# VALIDACIÓN DE CANTIDADES Y UNIDADES
# =====================================================

def normalizar_cantidad_compra(
    cantidad,
    unidad,
    ingrediente
):

    try:

        cantidad_normalizada = convertir_cantidad(
            cantidad,
            unidad,
            ingrediente.unidad
        )

    except ErrorReceta as error:

        raise ErrorCompra(str(error)) from error

    if cantidad_normalizada > CANTIDAD_MAXIMA:

        raise ErrorCompra(
            'La cantidad normalizada supera el límite permitido.'
        )

    return cantidad_normalizada


def preparar_detalles_orden(detalles):

    validar_lista_detalles(detalles)

    datos = []
    ingredientes_utilizados = set()

    for detalle in detalles:

        ingrediente_id = validar_id(
            detalle.get('ingrediente'),
            'ingrediente'
        )

        if ingrediente_id in ingredientes_utilizados:

            raise ErrorCompra(
                'No puedes repetir un ingrediente en la orden.'
            )

        ingredientes_utilizados.add(ingrediente_id)

        cantidad = validar_decimal(
            detalle.get('cantidad'),
            'cantidad',
            PRECISION_CANTIDAD,
            CANTIDAD_MAXIMA
        )

        costo_unitario = validar_decimal(
            detalle.get('costo_unitario'),
            'costo unitario',
            PRECISION_COSTO,
            COSTO_MAXIMO,
            permitir_cero=True
        )

        unidad = validar_texto(
            detalle.get('unidad'),
            'unidad',
            10,
            obligatorio=True
        )

        datos.append({
            'ingrediente': ingrediente_id,
            'cantidad': cantidad,
            'unidad': unidad,
            'costo_unitario': costo_unitario
        })

    return datos


def crear_detalles_orden(orden, detalles, ingredientes):

    registros = []

    for detalle in detalles:

        ingrediente = ingredientes[
            detalle['ingrediente']
        ]

        cantidad_normalizada = normalizar_cantidad_compra(
            detalle['cantidad'],
            detalle['unidad'],
            ingrediente
        )

        registros.append(
            DetalleOrdenCompra(
                orden=orden,
                ingrediente=ingrediente,
                cantidad=detalle['cantidad'],
                unidad=detalle['unidad'],
                cantidad_normalizada=cantidad_normalizada,
                unidad_normalizada=ingrediente.unidad,
                costo_unitario=detalle['costo_unitario']
            )
        )

    DetalleOrdenCompra.objects.bulk_create(registros)


# =====================================================
# CREAR ORDEN DE COMPRA
# =====================================================

@transaction.atomic
def crear_orden(
    usuario,
    proveedor_id,
    detalles,
    fecha_entrega_estimada=None,
    observaciones=''
):

    validar_usuario(usuario)

    proveedor = bloquear_proveedor(proveedor_id)

    datos = preparar_detalles_orden(detalles)

    ingredientes = bloquear_ingredientes([
        detalle['ingrediente']
        for detalle in datos
    ])

    hoy = timezone.localdate()

    fecha_entrega_estimada = validar_fecha(
        fecha_entrega_estimada,
        'entrega estimada',
        opcional=True
    )

    if (
        fecha_entrega_estimada is not None
        and fecha_entrega_estimada < hoy
    ):

        raise ErrorCompra(
            'La entrega estimada no puede ser anterior a la orden.'
        )

    observaciones = validar_texto(
        observaciones,
        'observaciones',
        2000
    )

    orden = OrdenCompra.objects.create(
        proveedor=proveedor,
        usuario=usuario,
        fecha_orden=hoy,
        fecha_entrega_estimada=fecha_entrega_estimada,
        observaciones=observaciones,
        estado=OrdenCompra.Estado.BORRADOR
    )

    crear_detalles_orden(
        orden,
        datos,
        ingredientes
    )

    return orden


# =====================================================
# EDITAR ORDEN EN BORRADOR
# =====================================================

@transaction.atomic
def editar_orden(
    usuario,
    orden_id,
    detalles,
    fecha_entrega_estimada=None,
    observaciones=''
):

    validar_usuario(usuario)

    orden = bloquear_orden(orden_id)

    if orden.estado != OrdenCompra.Estado.BORRADOR:

        raise ErrorCompra(
            'Solamente puedes modificar órdenes en borrador.'
        )

    if orden.recepciones.exists():

        raise ErrorCompra(
            'La orden ya tiene recepciones asociadas.'
        )

    datos = preparar_detalles_orden(detalles)

    ingredientes = bloquear_ingredientes([
        detalle['ingrediente']
        for detalle in datos
    ])

    fecha_entrega_estimada = validar_fecha(
        fecha_entrega_estimada,
        'entrega estimada',
        opcional=True
    )

    if (
        fecha_entrega_estimada is not None
        and fecha_entrega_estimada < orden.fecha_orden
    ):

        raise ErrorCompra(
            'La entrega estimada no puede ser anterior a la orden.'
        )

    observaciones = validar_texto(
        observaciones,
        'observaciones',
        2000
    )

    # Reemplazar los detalles solamente en borrador.

    orden.detalles.all().delete()

    crear_detalles_orden(
        orden,
        datos,
        ingredientes
    )

    orden.fecha_entrega_estimada = fecha_entrega_estimada
    orden.observaciones = observaciones

    orden.save(
        update_fields=[
            'fecha_entrega_estimada',
            'observaciones',
            'update'
        ]
    )

    return orden


# =====================================================
# ENVIAR ORDEN DE COMPRA
# =====================================================

@transaction.atomic
def enviar_orden(usuario, orden_id):

    validar_usuario(usuario)

    orden = bloquear_orden(orden_id)

    if orden.estado != OrdenCompra.Estado.BORRADOR:

        raise ErrorCompra(
            'Solamente puedes enviar órdenes en borrador.'
        )

    detalles = list(
        orden.detalles.all()
    )

    if not detalles:

        raise ErrorCompra(
            'La orden debe tener al menos un ingrediente.'
        )

    ingredientes = bloquear_ingredientes([
        detalle.ingrediente_id
        for detalle in detalles
    ])

    for detalle in detalles:

        ingrediente = ingredientes[
            detalle.ingrediente_id
        ]

        cantidad_normalizada = normalizar_cantidad_compra(
            detalle.cantidad,
            detalle.unidad,
            ingrediente
        )

        if (
            ingrediente.unidad != detalle.unidad_normalizada
            or cantidad_normalizada != detalle.cantidad_normalizada
        ):

            raise ErrorCompra(
                'La unidad o cantidad de un detalle es inconsistente.'
            )

    orden.estado = OrdenCompra.Estado.ENVIADA

    orden.fecha_envio = timezone.now()

    orden.enviado_por = usuario

    orden.save(
        update_fields=[
            'estado',
            'fecha_envio',
            'enviado_por',
            'update'
        ]
    )

    return orden


# =====================================================
# CONFIRMAR ORDEN
# =====================================================

@transaction.atomic
def confirmar_orden(usuario, orden_id):

    validar_usuario(usuario)

    orden = bloquear_orden(orden_id)

    if orden.estado != OrdenCompra.Estado.ENVIADA:

        raise ErrorCompra(
            'Solamente puedes confirmar órdenes enviadas.'
        )

    orden.estado = OrdenCompra.Estado.PENDIENTE_RECEPCION

    orden.save(
        update_fields=['estado', 'update']
    )

    return orden


# =====================================================
# CANCELAR ORDEN DE COMPRA
# =====================================================

@transaction.atomic
def cancelar_orden(usuario, orden_id, motivo):

    validar_usuario(usuario)

    orden = bloquear_orden(
        orden_id,
        exigir_proveedor_activo=False
    )

    estados_permitidos = (
        OrdenCompra.Estado.BORRADOR,
        OrdenCompra.Estado.ENVIADA,
        OrdenCompra.Estado.PENDIENTE_RECEPCION
    )

    if orden.estado not in estados_permitidos:

        raise ErrorCompra(
            'La orden no se puede cancelar en su estado actual.'
        )

    if orden.recepciones.exists():

        raise ErrorCompra(
            'No puedes cancelar una orden con recepciones registradas.'
        )

    motivo = validar_texto(
        motivo,
        'motivo de cancelación',
        1000,
        obligatorio=True
    )

    orden.estado = OrdenCompra.Estado.CANCELADA

    orden.fecha_cancelacion = timezone.now()

    orden.cancelado_por = usuario

    orden.motivo_cancelacion = motivo

    orden.save(
        update_fields=[
            'estado',
            'fecha_cancelacion',
            'cancelado_por',
            'motivo_cancelacion',
            'update'
        ]
    )

    return orden


# =====================================================
# PREPARAR DETALLES DE RECEPCIÓN
# =====================================================

def preparar_detalles_recepcion(detalles, orden_id):

    validar_lista_detalles(detalles)

    resultado = []
    lotes_utilizados = set()

    for detalle in detalles:

        ingrediente_id = validar_id(
            detalle.get('ingrediente'),
            'ingrediente'
        )

        detalle_orden_id = detalle.get('detalle_orden')

        if orden_id is not None:

            validar_id(
                detalle_orden_id,
                'detalle de orden'
            )

        elif detalle_orden_id is not None:

            raise ErrorCompra(
                'Una compra directa no debe tener detalle de orden.'
            )

        codigo_lote = validar_texto(
            detalle.get('codigo_lote'),
            'código del lote',
            100,
            obligatorio=True
        )

        clave_lote = (
            ingrediente_id,
            codigo_lote.casefold()
        )

        if clave_lote in lotes_utilizados:

            raise ErrorCompra(
                'No puedes repetir un código de lote en la recepción.'
            )

        lotes_utilizados.add(clave_lote)

        cantidad = validar_decimal(
            detalle.get('cantidad'),
            'cantidad recibida',
            PRECISION_CANTIDAD,
            CANTIDAD_MAXIMA
        )

        unidad = validar_texto(
            detalle.get('unidad'),
            'unidad',
            10,
            obligatorio=True
        )

        costo_unitario = validar_decimal(
            detalle.get('costo_unitario'),
            'costo unitario',
            PRECISION_COSTO,
            COSTO_MAXIMO,
            permitir_cero=True
        )

        fecha_caducidad = validar_fecha(
            detalle.get('fecha_caducidad'),
            'caducidad',
            opcional=True
        )

        resultado.append({
            'ingrediente': ingrediente_id,
            'detalle_orden': detalle_orden_id,
            'codigo_lote': codigo_lote,
            'cantidad': cantidad,
            'unidad': unidad,
            'costo_unitario': costo_unitario,
            'fecha_caducidad': fecha_caducidad
        })

    return resultado


# =====================================================
# IDEMPOTENCIA DE RECEPCIONES
# =====================================================

def validar_clave_operacion(valor):

    try:

        return UUID(str(valor))

    except (ValueError, TypeError, AttributeError) as error:

        raise ErrorCompra(
            'La clave de operación debe ser un UUID válido.'
        ) from error


def comprobar_recepcion_existente(
    recepcion,
    usuario,
    proveedor_id,
    orden_id,
    fecha_recepcion,
    referencia,
    observaciones,
    detalles
):

    datos_existentes = []

    for detalle in recepcion.detalles.select_related(
        'movimiento__lote'
    ).order_by('id'):

        datos_existentes.append({
            'ingrediente': detalle.ingrediente_id,
            'detalle_orden': detalle.detalle_orden_id,
            'codigo_lote': detalle.movimiento.lote.codigo,
            'cantidad': detalle.cantidad,
            'unidad': detalle.unidad,
            'costo_unitario': detalle.costo_unitario,
            'fecha_caducidad': (
                detalle.movimiento.lote.fecha_caducidad
            )
        })

    coincide = (
        recepcion.usuario_id == usuario.pk
        and recepcion.proveedor_id == proveedor_id
        and recepcion.orden_id == orden_id
        and recepcion.fecha_recepcion == fecha_recepcion
        and recepcion.referencia == referencia
        and recepcion.observaciones == observaciones
        and datos_existentes == detalles
    )

    if not coincide:

        raise ErrorCompra(
            'La clave de operación ya fue utilizada con datos diferentes.'
        )

    return recepcion, False


# =====================================================
# CONSULTAR CANTIDADES RECIBIDAS
# =====================================================

def obtener_cantidades_recibidas(detalles_orden):

    cantidades = {
        detalle_id: CERO
        for detalle_id in detalles_orden
    }

    recepciones = DetalleRecepcion.objects.select_for_update().filter(
        detalle_orden_id__in=detalles_orden.keys()
    ).order_by('id')

    for recepcion in recepciones:

        cantidades[
            recepcion.detalle_orden_id
        ] += recepcion.cantidad_normalizada

    return cantidades


# =====================================================
# RECEPCIÓN DE MERCANCÍA
# =====================================================

def registrar_recepcion(
    usuario,
    proveedor_id,
    clave_operacion,
    fecha_recepcion,
    detalles,
    orden_id=None,
    referencia='',
    observaciones=''
):

    validar_usuario(usuario)

    validar_id(proveedor_id, 'proveedor')

    if orden_id is not None:
        validar_id(orden_id, 'orden')

    clave = validar_clave_operacion(
        clave_operacion
    )

    fecha_recepcion = validar_fecha(
        fecha_recepcion,
        'recepción'
    )

    referencia = validar_texto(
        referencia,
        'referencia',
        100
    )

    observaciones = validar_texto(
        observaciones,
        'observaciones',
        2000
    )

    datos = preparar_detalles_recepcion(
        detalles,
        orden_id
    )

    # Comprobar reintentos antes de validar el estado actual.

    existente = RecepcionMercancia.objects.filter(
        clave_operacion=clave
    ).first()

    if existente is not None:

        return comprobar_recepcion_existente(
            existente,
            usuario,
            proveedor_id,
            orden_id,
            fecha_recepcion,
            referencia,
            observaciones,
            datos
        )

    try:

        with transaction.atomic():

            # Orden de bloqueo:
            # proveedor, orden, detalles, ingredientes y lotes.

            proveedor = bloquear_proveedor(
                proveedor_id,
                exigir_activo=False
            )

            # Comprobar nuevamente después de adquirir el bloqueo.

            existente = RecepcionMercancia.objects.filter(
                clave_operacion=clave
            ).first()

            if existente is not None:

                return comprobar_recepcion_existente(
                    existente,
                    usuario,
                    proveedor_id,
                    orden_id,
                    fecha_recepcion,
                    referencia,
                    observaciones,
                    datos
                )

            if not proveedor.activo:

                raise ErrorCompra(
                    'El proveedor está desactivado.'
                )

            if fecha_recepcion > timezone.localdate():

                raise ErrorCompra(
                    'La fecha de recepción no puede ser futura.'
                )

            orden = None
            detalles_orden = {}
            cantidades_recibidas = {}

            if orden_id is not None:

                try:

                    orden = OrdenCompra.objects.select_for_update().get(
                        pk=orden_id
                    )

                except OrdenCompra.DoesNotExist as error:

                    raise ErrorCompra(
                        'La orden de compra no existe.'
                    ) from error

                if orden.proveedor_id != proveedor.pk:

                    raise ErrorCompra(
                        'La orden pertenece a otro proveedor.'
                    )

                if orden.estado not in (
                    OrdenCompra.Estado.PENDIENTE_RECEPCION,
                    OrdenCompra.Estado.PARCIALMENTE_RECIBIDA
                ):

                    raise ErrorCompra(
                        'La orden no permite registrar recepciones.'
                    )

                if fecha_recepcion < orden.fecha_orden:

                    raise ErrorCompra(
                        'La recepción no puede ser anterior a la orden.'
                    )

                detalles_orden = {
                    detalle.pk: detalle
                    for detalle in orden.detalles.select_for_update()
                    .order_by('id')
                }

                if not detalles_orden:

                    raise ErrorCompra(
                        'La orden no tiene ingredientes registrados.'
                    )

                cantidades_recibidas = obtener_cantidades_recibidas(
                    detalles_orden
                )

            ingredientes = bloquear_ingredientes([
                detalle['ingrediente']
                for detalle in datos
            ])

            cantidades_nuevas = {}

            # Validar todos los detalles antes de registrar mercancía.

            for dato in datos:

                ingrediente = ingredientes[
                    dato['ingrediente']
                ]

                cantidad_normalizada = normalizar_cantidad_compra(
                    dato['cantidad'],
                    dato['unidad'],
                    ingrediente
                )

                dato['cantidad_normalizada'] = cantidad_normalizada

                if orden is not None:

                    detalle_orden = detalles_orden.get(
                        dato['detalle_orden']
                    )

                    if detalle_orden is None:

                        raise ErrorCompra(
                            'Un detalle no pertenece a la orden indicada.'
                        )

                    if detalle_orden.ingrediente_id != ingrediente.pk:

                        raise ErrorCompra(
                            'El ingrediente no coincide con el solicitado.'
                        )

                    if (
                        detalle_orden.unidad_normalizada
                        != ingrediente.unidad
                    ):

                        raise ErrorCompra(
                            'La unidad interna del ingrediente cambió.'
                        )

                    detalle_id = detalle_orden.pk

                    acumulado = cantidades_nuevas.get(
                        detalle_id,
                        CERO
                    )

                    acumulado += cantidad_normalizada

                    cantidades_nuevas[detalle_id] = acumulado

                    cantidad_total = (
                        cantidades_recibidas[detalle_id]
                        + acumulado
                    )

                    if (
                        cantidad_total
                        > detalle_orden.cantidad_normalizada
                    ):

                        raise ErrorCompra(
                            f'La recepción supera la cantidad solicitada de {ingrediente.nombre}.'
                        )

            # Registrar encabezado de recepción.

            recepcion = RecepcionMercancia.objects.create(
                proveedor=proveedor,
                orden=orden,
                usuario=usuario,
                clave_operacion=clave,
                fecha_recepcion=fecha_recepcion,
                referencia=referencia,
                observaciones=observaciones
            )

            # Registrar lotes, movimientos y detalles.

            for dato in datos:

                ingrediente = ingredientes[
                    dato['ingrediente']
                ]

                lote, movimiento = registrar_entrada(
                    usuario=usuario,
                    ingrediente_id=ingrediente.pk,
                    codigo=dato['codigo_lote'],
                    cantidad=dato['cantidad'],
                    unidad=dato['unidad'],
                    motivo=f'Recepción de mercancía {recepcion.folio}',
                    fecha_recepcion=fecha_recepcion,
                    fecha_caducidad=dato['fecha_caducidad']
                )

                if (
                    movimiento.tipo != MovimientoInventario.Tipo.ENTRADA
                    or movimiento.cantidad != dato['cantidad_normalizada']
                    or lote.ingrediente_id != ingrediente.pk
                ):

                    raise ErrorCompra(
                        'El movimiento de inventario es inconsistente.'
                    )

                DetalleRecepcion.objects.create(
                    recepcion=recepcion,
                    detalle_orden_id=dato['detalle_orden'],
                    ingrediente=ingrediente,
                    movimiento=movimiento,
                    cantidad=dato['cantidad'],
                    unidad=dato['unidad'],
                    cantidad_normalizada=dato['cantidad_normalizada'],
                    unidad_normalizada=ingrediente.unidad,
                    costo_unitario=dato['costo_unitario']
                )

            # Actualizar el estado de la orden.

            if orden is not None:

                completa = all(
                    (
                        cantidades_recibidas[detalle_id]
                        + cantidades_nuevas.get(detalle_id, CERO)
                    ) == detalle.cantidad_normalizada
                    for detalle_id, detalle in detalles_orden.items()
                )

                orden.estado = (
                    OrdenCompra.Estado.RECIBIDA
                    if completa
                    else OrdenCompra.Estado.PARCIALMENTE_RECIBIDA
                )

                orden.save(
                    update_fields=['estado', 'update']
                )

            return recepcion, True

    except ErrorInventario as error:

        raise ErrorCompra(str(error)) from error

    except IntegrityError as error:

        # El bloque transaccional ya fue revertido.
        # Consultar si otro intento registró el mismo UUID.

        existente = RecepcionMercancia.objects.filter(
            clave_operacion=clave
        ).first()

        if existente is not None:

            datos_originales = preparar_detalles_recepcion(
                detalles,
                orden_id
            )

            return comprobar_recepcion_existente(
                existente,
                usuario,
                proveedor_id,
                orden_id,
                fecha_recepcion,
                referencia,
                observaciones,
                datos_originales
            )

        raise ErrorCompra(
            'Ocurrió un conflicto de integridad al registrar la recepción.'
        ) from error