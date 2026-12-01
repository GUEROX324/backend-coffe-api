from decimal import Decimal, DecimalException
from backend_coffee_api.models import RecetaProducto, RecetaDetalle, RecetaExtra

# ==========================================
# CONFIGURACIÓN DE UNIDADES
# ==========================================

UNIDADES = {
    'g': ('masa', Decimal('1')),
    'kg': ('masa', Decimal('1000')),
    'ml': ('volumen', Decimal('1')),
    'L': ('volumen', Decimal('1000')),
    'pza': ('pieza', Decimal('1'))
}

PRECISION = Decimal('0.001')
CANTIDAD_MAXIMA = Decimal('999999999.999')


class ErrorReceta(ValueError):
    pass


# ==========================================
# CONVERTIR UNIDADES
# ==========================================

def convertir_cantidad(cantidad, origen, destino):

    if origen not in UNIDADES or destino not in UNIDADES:
        raise ErrorReceta('Unidad de medida no válida.')

    tipo_origen, factor_origen = UNIDADES[origen]
    tipo_destino, factor_destino = UNIDADES[destino]

    if tipo_origen != tipo_destino:
        raise ErrorReceta(
            'Las unidades de medida no son compatibles.'
        )

    try:
        valor = Decimal(str(cantidad))

        if not valor.is_finite() or valor <= 0:
            raise ErrorReceta(
                'La cantidad debe ser mayor que cero.'
            )

        resultado = (
            valor * factor_origen / factor_destino
        )

        if resultado <= 0 or resultado > CANTIDAD_MAXIMA:
            raise ErrorReceta(
                'La cantidad está fuera del rango permitido.'
            )

        normalizado = resultado.quantize(PRECISION)

        if resultado != normalizado:
            raise ErrorReceta(
                'La cantidad supera la precisión de tres decimales.'
            )

        if destino == 'pza':
            if resultado != resultado.to_integral_value():
                raise ErrorReceta(
                    'Las piezas deben expresarse en números enteros.'
                )

        return normalizado

    except DecimalException as error:
        raise ErrorReceta(
            'La cantidad proporcionada no es válida.'
        ) from error


# ==========================================
# VALIDAR CANTIDAD DE PRODUCTOS
# ==========================================

def validar_unidades(cantidad):

    if type(cantidad) is not int:
        raise ErrorReceta(
            'La cantidad de unidades debe ser un número entero.'
        )

    if cantidad < 1 or cantidad > 30:
        raise ErrorReceta(
            'La cantidad de unidades debe estar entre 1 y 30.'
        )


# ==========================================
# CONSULTAR INGREDIENTES DE UNA RECETA
# ==========================================

def consultar_receta(modelo, bloquear=False, **filtros):

    consulta = modelo.objects.select_related(
        'ingrediente'
    ).filter(
        **filtros
    ).order_by(
        'ingrediente_id'
    )

    if bloquear:
        consulta = consulta.select_for_update()

    return list(consulta)


# ==========================================
# ACUMULAR INGREDIENTES
# ==========================================

def acumular_ingredientes(
    acumulado,
    receta,
    multiplicador=1
):

    for detalle in receta:

        ingrediente = detalle.ingrediente

        if not ingrediente.activo:
            raise ErrorReceta(
                f'El ingrediente {ingrediente.nombre} '
                'no está disponible.'
            )

        cantidad = convertir_cantidad(
            detalle.cantidad,
            ingrediente.unidad,
            ingrediente.unidad
        )

        cantidad *= multiplicador

        if ingrediente.id not in acumulado:

            acumulado[ingrediente.id] = {
                'ingrediente_id': ingrediente.id,
                'nombre': ingrediente.nombre,
                'unidad': ingrediente.unidad,
                'cantidad': Decimal('0.000')
            }

        nueva_cantidad = (
            acumulado[ingrediente.id]['cantidad'] +
            cantidad
        )

        if nueva_cantidad > CANTIDAD_MAXIMA:
            raise ErrorReceta(
                f'La cantidad de {ingrediente.nombre} '
                'supera el límite permitido.'
            )

        acumulado[ingrediente.id]['cantidad'] = nueva_cantidad


# ==========================================
# CREAR INSTANTÁNEA DE RECETA COMPLETA
# ==========================================

def crear_snapshot_receta(
    producto,
    variante=None,
    extras=None,
    exigir_completa=False,
    bloquear=False
):

    acumulado = {}
    faltantes = []
    extras_snapshot = []

    if extras is None:
        extras = []

    # ======================================
    # RECETA PRINCIPAL
    # ======================================

    if variante is not None:

        if variante.producto_id != producto.id:
            raise ErrorReceta(
                'La variante no pertenece al producto.'
            )

        receta_base = consultar_receta(
            RecetaDetalle,
            bloquear=bloquear,
            variante=variante
        )

        if not receta_base:
            faltantes.append(
                f'Receta de {producto.nombre} - '
                f'{variante.nombre}'
            )

    else:

        receta_base = consultar_receta(
            RecetaProducto,
            bloquear=bloquear,
            producto=producto
        )

        if not receta_base:
            faltantes.append(
                f'Receta de {producto.nombre}'
            )

    acumular_ingredientes(
        acumulado,
        receta_base
    )

    # ======================================
    # RECETAS DE EXTRAS
    # ======================================

    extras_procesados = set()

    for item in extras:

        extra = item['extra']
        cantidad_extra = item['cantidad']

        if (
            type(cantidad_extra) is not int
            or cantidad_extra < 1
            or cantidad_extra > 32767
        ):
            raise ErrorReceta(
                'Cantidad de extra no válida.'
            )

        if extra.id in extras_procesados:
            raise ErrorReceta(
                'No se permiten extras duplicados.'
            )

        extras_procesados.add(extra.id)

        receta_extra = consultar_receta(
            RecetaExtra,
            bloquear=bloquear,
            extra=extra
        )

        if not receta_extra:
            faltantes.append(
                f'Receta del extra {extra.nombre}'
            )

        acumular_ingredientes(
            acumulado,
            receta_extra,
            multiplicador=cantidad_extra
        )

        extras_snapshot.append({
            'extra_id': extra.id,
            'nombre': extra.nombre,
            'cantidad': cantidad_extra,
            'receta_configurada': bool(receta_extra)
        })

    # ======================================
    # VALIDAR RECETA COMPLETA
    # ======================================

    if exigir_completa and faltantes:
        raise ErrorReceta(
            'Recetas pendientes de configurar: '
            + ', '.join(faltantes)
        )

    # ======================================
    # SERIALIZAR INGREDIENTES
    # ======================================

    ingredientes = []

    for ingrediente_id in sorted(acumulado):

        ingrediente = acumulado[ingrediente_id]

        ingredientes.append({
            'ingrediente_id': ingrediente['ingrediente_id'],
            'nombre': ingrediente['nombre'],
            'unidad': ingrediente['unidad'],
            'cantidad': format(
                ingrediente['cantidad'],
                '.3f'
            )
        })

    return {
        'version': 2,
        'alcance': 'receta_completa_por_unidad',

        'producto_id': producto.id,
        'nombre_producto': producto.nombre,

        'variante_id': (
            variante.id
            if variante is not None
            else None
        ),

        'nombre_variante': (
            variante.nombre
            if variante is not None
            else ''
        ),

        'receta_configurada': not faltantes,
        'recetas_faltantes': faltantes,
        'extras': extras_snapshot,
        'ingredientes': ingredientes
    }


# ==========================================
# CALCULAR CONSUMO TOTAL DE UN DETALLE
# ==========================================

def calcular_consumo_detalle(snapshot, cantidad):

    validar_unidades(cantidad)

    if not isinstance(snapshot, dict):
        raise ErrorReceta(
            'El pedido no contiene una receta histórica.'
        )

    if snapshot.get('version') != 2:
        raise ErrorReceta(
            'La versión de la receta no es compatible.'
        )

    if snapshot.get('receta_configurada') is not True:
        raise ErrorReceta(
            'La receta histórica está incompleta.'
        )

    ingredientes = snapshot.get('ingredientes')

    if not ingredientes:
        raise ErrorReceta(
            'La receta no contiene ingredientes.'
        )

    resultado = []

    for ingrediente in ingredientes:

        cantidad_unitaria = convertir_cantidad(
            ingrediente['cantidad'],
            ingrediente['unidad'],
            ingrediente['unidad']
        )

        cantidad_total = cantidad_unitaria * cantidad

        resultado.append({
            'ingrediente_id': ingrediente['ingrediente_id'],
            'nombre': ingrediente['nombre'],
            'unidad': ingrediente['unidad'],
            'cantidad_por_unidad': format(
                cantidad_unitaria,
                '.3f'
            ),
            'cantidad_total': format(
                cantidad_total,
                '.3f'
            )
        })

    return resultado

