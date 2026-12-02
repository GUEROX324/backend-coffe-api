from django.conf import settings
from django.db import models
from django.db.models import Q,F
from django.conf import settings
from django.db import models
from django.utils import timezone
from decimal import Decimal, ROUND_HALF_UP

# ==========================================
# PERFILES DE USUARIOS
# ==========================================

class PerfilUsuario(models.Model):
    id = models.BigAutoField(primary_key=True)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='perfil')
    telefono = models.CharField(max_length=20, blank=True)
    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Perfil de {self.user.username}'


# ==========================================
# CATEGORÍAS
# ==========================================

class Categoria(models.Model):
    id = models.BigAutoField(primary_key=True)
    nombre = models.CharField(max_length=100, unique=True)
    descripcion = models.TextField(blank=True)
    activo = models.BooleanField(default=True)
    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        db_table = 'categorias'

    def __str__(self):
        return self.nombre


# ==========================================
# PRODUCTOS
# ==========================================


class Producto(models.Model):
    id = models.BigAutoField(primary_key=True)
    categoria = models.ForeignKey(Categoria, on_delete=models.PROTECT, related_name='productos')
    nombre = models.CharField(max_length=150)
    descripcion = models.TextField(blank=True)
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    disponible = models.BooleanField(default=True)
    tiempo_preparacion = models.PositiveSmallIntegerField(default=5)
    imagen = models.ImageField(upload_to='productos/', null=True, blank=True)
    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['nombre']
        db_table = 'productos'
        constraints = [
            models.CheckConstraint(condition=Q(precio__gte=0), name='producto_precio_positivo'),
            models.CheckConstraint(condition=Q(tiempo_preparacion__gte=1), name='producto_tiempo_preparacion_positivo')
        ]

    def __str__(self):
        return self.nombre

# ==========================================
# PEDIDOS
# ==========================================

class Pedido(models.Model):
    class Estado(models.TextChoices):
        PENDIENTE = 'pendiente', 'Pendiente'
        PREPARACION = 'preparacion', 'En preparación'
        LISTO = 'listo', 'Listo'
        ENTREGADO = 'entregado', 'Entregado'
        CANCELADO = 'cancelado', 'Cancelado'

    class MetodoPago(models.TextChoices):
        EFECTIVO = 'efectivo', 'Efectivo'
        TERMINAL = 'terminal', 'Terminal'

    id = models.BigAutoField(primary_key=True)
    cajero = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='pedidos')
    total = models.DecimalField(max_digits=12, decimal_places=2)
    metodo_pago = models.CharField(max_length=20, choices=MetodoPago.choices)
    pago_confirmado = models.BooleanField(default=False)
    requiere_reserva_inventario = models.BooleanField(default=False)
    efectivo_recibido = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    cambio = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.PENDIENTE)
    fecha = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-fecha']
        db_table = 'pedidos'
        constraints = [
            models.CheckConstraint(condition=Q(total__gte=0), name='pedido_total_positivo'),
            models.CheckConstraint(condition=Q(cambio__gte=0), name='pedido_cambio_positivo')
        ]

    def __str__(self):
        return f'Pedido #{self.id}'


# ==========================================
# DETALLES DE PEDIDOS
# ==========================================

class DetallePedido(models.Model):
    id = models.BigAutoField(primary_key=True)

    pedido = models.ForeignKey(
        Pedido,
        on_delete=models.CASCADE,
        related_name='detalles'
    )

    producto = models.ForeignKey(
        Producto,
        on_delete=models.PROTECT,
        related_name='ventas'
    )

    variante = models.ForeignKey(
        'VarianteProducto',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='ventas'
    )

    nombre_producto = models.CharField(max_length=150)

    nombre_variante = models.CharField(
        max_length=100,
        blank=True,
        default=''
    )

    precio_base = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True
    )

    precio_unitario = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    cantidad = models.PositiveIntegerField()

    subtotal = models.DecimalField(
        max_digits=12,
        decimal_places=2
    )

    receta_snapshot = models.JSONField(
        null=True,
        blank=True
    )

    class Meta:
        ordering = ['id']
        db_table = 'detalles_pedido'

        constraints = [
            models.CheckConstraint(
                condition=Q(cantidad__gte=1),
                name='detalle_cantidad_positiva'
            ),
            models.CheckConstraint(
                condition=Q(precio_unitario__gte=0),
                name='detalle_precio_positivo'
            ),
            models.CheckConstraint(
                condition=Q(subtotal__gte=0),
                name='detalle_subtotal_positivo'
            ),
            models.CheckConstraint(
                condition=Q(precio_base__gte=0) | Q(precio_base__isnull=True),
                name='detalle_precio_base_no_negativo'
            )
        ]

    def __str__(self):
        if self.nombre_variante:
            return f'{self.cantidad} x {self.nombre_producto} - {self.nombre_variante}'

        return f'{self.cantidad} x {self.nombre_producto}'


# ==========================================
# PREPARACIONES DE COCINA
# ==========================================

class Preparacion(models.Model):
    class Estado(models.TextChoices):
        PENDIENTE = 'pendiente', 'Pendiente'
        PREPARACION = 'preparacion', 'En preparación'
        LISTO = 'listo', 'Listo'

    id = models.BigAutoField(primary_key=True)
    detalle = models.ForeignKey(DetallePedido, on_delete=models.CASCADE, related_name='preparaciones')
    numero_unidad = models.PositiveIntegerField()
    responsable = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='preparaciones')
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.PENDIENTE)
    cancelada = models.BooleanField(default=False)
    fecha_inicio = models.DateTimeField(null=True, blank=True)
    fecha_fin = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['id']
        db_table = 'preparaciones'
        constraints = [
            models.UniqueConstraint(fields=['detalle', 'numero_unidad'], name='preparacion_unidad_unica'),
            models.CheckConstraint(condition=Q(numero_unidad__gte=1), name='preparacion_unidad_positiva')
        ]

    def __str__(self):
        return f'Preparación #{self.id} - {self.get_estado_display()}'


# ==========================================
# ENTREGAS
# ==========================================

class Entrega(models.Model):
    id = models.BigAutoField(primary_key=True)
    pedido = models.OneToOneField(Pedido, on_delete=models.PROTECT, related_name='entrega')
    responsable = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='entregas')
    fecha = models.DateTimeField(auto_now_add=True)
    observaciones = models.TextField(blank=True)

    class Meta:
        ordering = ['-fecha']
        db_table = 'entregas'

    def __str__(self):
        return f'Entrega del pedido #{self.pedido_id}'


# ==========================================
# TURNOS DE CAJA
# ==========================================

class TurnoCaja(models.Model):
    class Estado(models.TextChoices):
        ABIERTA = 'abierta', 'Abierta'
        CERRADA = 'cerrada', 'Cerrada'

    id = models.BigAutoField(primary_key=True)
    colaborador = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='turnos_caja')
    fondo_inicial = models.DecimalField(max_digits=12, decimal_places=2)
    apertura = models.DateTimeField(auto_now_add=True)
    cierre = models.DateTimeField(null=True, blank=True)
    estado = models.CharField(max_length=20, choices=Estado.choices, default=Estado.ABIERTA)
    efectivo_esperado_cierre = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    efectivo_declarado = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    diferencia = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ['-apertura']
        db_table = 'turnos_caja'
        constraints = [models.CheckConstraint(condition=Q(fondo_inicial__gte=0), name='turno_fondo_positivo')]

    def __str__(self):
        return f'Turno #{self.id} - {self.colaborador.username}'


# ==========================================
# MOVIMIENTOS DE CAJA
# ==========================================

class MovimientoCaja(models.Model):
    class Tipo(models.TextChoices):
        ENTRADA = 'entrada', 'Entrada'
        RETIRO = 'retiro', 'Retiro'

    id = models.BigAutoField(primary_key=True)
    turno = models.ForeignKey(TurnoCaja, on_delete=models.PROTECT, related_name='movimientos')
    colaborador = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='movimientos_caja')
    tipo = models.CharField(max_length=20, choices=Tipo.choices)
    monto = models.DecimalField(max_digits=12, decimal_places=2)
    motivo = models.CharField(max_length=255)
    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha']
        db_table = 'movimientos_caja'
        constraints = [models.CheckConstraint(condition=Q(monto__gt=0), name='movimiento_monto_positivo')]

    def __str__(self):
        return f'{self.get_tipo_display()} - ${self.monto}'


# ==========================================
# VENTAS ASOCIADAS A CAJA
# ==========================================

class VentaCaja(models.Model):
    id = models.BigAutoField(primary_key=True)
    turno = models.ForeignKey(TurnoCaja, on_delete=models.PROTECT, related_name='ventas')
    pedido = models.OneToOneField(Pedido, on_delete=models.PROTECT, related_name='venta_caja')
    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-fecha']
        db_table = 'ventas_caja'

    def __str__(self):
        return f'Pedido #{self.pedido_id} - Turno #{self.turno_id}'


class ConfiguracionSistema(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    completada = models.BooleanField(default=False)
    fecha_configuracion = models.DateTimeField(null=True, blank=True)
    administrador_principal = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='configuracion_principal')

    class Meta:
        db_table = 'configuracion_sistema'

    def __str__(self):
        return 'Configuración inicial de Backend Coffee'


# ==========================================
# VARIANTES DE PRODUCTOS
# ==========================================

class VarianteProducto(models.Model):
    id = models.BigAutoField(primary_key=True)

    producto = models.ForeignKey(
        Producto,
        on_delete=models.PROTECT,
        related_name='variantes'
    )

    nombre = models.CharField(max_length=100)

    precio = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    activo = models.BooleanField(default=True)

    orden = models.PositiveSmallIntegerField(default=0)

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'variantes_producto'
        ordering = ['orden', 'id']

        constraints = [
            models.UniqueConstraint(
                fields=['producto', 'nombre'],
                name='variante_nombre_producto_unico'
            ),
            models.CheckConstraint(
                condition=Q(precio__gte=0),
                name='variante_precio_no_negativo'
            )
        ]

    def __str__(self):
        return f'{self.producto.nombre} - {self.nombre}'


# ==========================================
# INGREDIENTES
# ==========================================

class Ingrediente(models.Model):

    class Unidad(models.TextChoices):
        GRAMO = 'g', 'Gramos'
        KILOGRAMO = 'kg', 'Kilogramos'
        MILILITRO = 'ml', 'Mililitros'
        LITRO = 'L', 'Litros'
        PIEZA = 'pza', 'Piezas'

    id = models.BigAutoField(primary_key=True)

    nombre = models.CharField(
        max_length=150,
        unique=True
    )

    descripcion = models.TextField(blank=True)

    unidad = models.CharField(
        max_length=5,
        choices=Unidad.choices
    )

    stock_minimo = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=0
    )

    activo = models.BooleanField(default=True)

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'ingredientes'
        ordering = ['nombre']

        constraints = [
            models.CheckConstraint(
                condition=Q(stock_minimo__gte=0),
                name='ingrediente_stock_minimo_valido'
            )
        ]

    def __str__(self):
        return f'{self.nombre} ({self.unidad})'


# ==========================================
# RECETAS POR VARIANTE
# ==========================================

class RecetaDetalle(models.Model):
    id = models.BigAutoField(primary_key=True)

    variante = models.ForeignKey(
        VarianteProducto,
        on_delete=models.PROTECT,
        related_name='receta'
    )

    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.PROTECT,
        related_name='recetas'
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'recetas_detalle'
        ordering = ['id']

        constraints = [
            models.UniqueConstraint(
                fields=['variante', 'ingrediente'],
                name='receta_variante_ingrediente_unico'
            ),
            models.CheckConstraint(
                condition=Q(cantidad__gt=0),
                name='receta_cantidad_positiva'
            )
        ]

    def __str__(self):
        return (
            f'{self.variante} - '
            f'{self.ingrediente.nombre}: '
            f'{self.cantidad} {self.ingrediente.unidad}'
        )


# ==========================================
# EXTRAS
# ==========================================

class Extra(models.Model):
    id = models.BigAutoField(primary_key=True)

    nombre = models.CharField(
        max_length=150,
        unique=True
    )

    descripcion = models.TextField(blank=True)

    precio = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    activo = models.BooleanField(default=True)

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'extras'
        ordering = ['nombre']

        constraints = [
            models.CheckConstraint(
                condition=Q(precio__gte=0),
                name='extra_precio_no_negativo'
            )
        ]

    def __str__(self):
        return self.nombre


# ==========================================
# EXTRAS PERMITIDOS POR PRODUCTO
# ==========================================

class ExtraPermitido(models.Model):
    id = models.BigAutoField(primary_key=True)

    producto = models.ForeignKey(
        Producto,
        on_delete=models.PROTECT,
        related_name='extras_permitidos'
    )

    extra = models.ForeignKey(
        Extra,
        on_delete=models.PROTECT,
        related_name='productos_permitidos'
    )

    obligatorio = models.BooleanField(default=False)

    cantidad_maxima = models.PositiveSmallIntegerField(
        default=1
    )

    activo = models.BooleanField(default=True)

    class Meta:
        db_table = 'extras_permitidos'

        constraints = [
            models.UniqueConstraint(
                fields=['producto', 'extra'],
                name='extra_permitido_producto_unico'
            ),
            models.CheckConstraint(
                condition=Q(cantidad_maxima__gte=1),
                name='extra_cantidad_maxima_positiva'
            )
        ]

    def __str__(self):
        return f'{self.extra.nombre} para {self.producto.nombre}'


# ==========================================
# EXTRAS SELECCIONADOS EN PEDIDOS
# ==========================================

class DetallePedidoExtra(models.Model):
    id = models.BigAutoField(primary_key=True)

    detalle = models.ForeignKey(
        DetallePedido,
        on_delete=models.CASCADE,
        related_name='extras'
    )

    extra = models.ForeignKey(
        Extra,
        on_delete=models.PROTECT,
        related_name='ventas'
    )

    nombre_extra = models.CharField(max_length=150)

    precio_unitario = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    cantidad = models.PositiveSmallIntegerField(default=1)

    class Meta:
        db_table = 'detalles_pedido_extras'
        ordering = ['id']

        constraints = [
            models.UniqueConstraint(
                fields=['detalle', 'extra'],
                name='detalle_extra_unico'
            ),
            models.CheckConstraint(
                condition=Q(precio_unitario__gte=0),
                name='detalle_extra_precio_no_negativo'
            ),
            models.CheckConstraint(
                condition=Q(cantidad__gte=1),
                name='detalle_extra_cantidad_positiva'
            )
        ]

    def __str__(self):
        return f'{self.cantidad} x {self.nombre_extra}'


# ==========================================
# LOTES DE INVENTARIO
# ==========================================

class LoteInventario(models.Model):

    id = models.BigAutoField(primary_key=True)

    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.PROTECT,
        related_name='lotes'
    )

    codigo = models.CharField(max_length=100)

    existencia = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=0
    )

    fecha_recepcion = models.DateField(
        default=timezone.localdate
    )

    fecha_caducidad = models.DateField(
        null=True,
        blank=True
    )

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'lotes_inventario'

        ordering = [
            'fecha_caducidad',
            'fecha_recepcion',
            'id'
        ]

        indexes = [
            models.Index(
                fields=[
                    'ingrediente',
                    'fecha_caducidad',
                    'fecha_recepcion'
                ],
                name='lote_fefo_idx'
            )
        ]

        constraints = [
            models.UniqueConstraint(
                fields=['ingrediente', 'codigo'],
                name='lote_codigo_ingrediente_unico'
            ),
            models.CheckConstraint(
                condition=Q(existencia__gte=0),
                name='lote_existencia_no_negativa'
            ),
            models.CheckConstraint(
                condition=(
                    Q(fecha_caducidad__isnull=True) |
                    Q(fecha_caducidad__gte=F('fecha_recepcion'))
                ),
                name='lote_caducidad_valida'
            )
        ]

    @property
    def vencido(self):
        return (
            self.fecha_caducidad is not None
            and self.fecha_caducidad <= timezone.localdate()
        )

    def __str__(self):
        return (
            f'{self.ingrediente.nombre} - '
            f'{self.codigo}'
        )

# ==========================================
# MOVIMIENTOS DE INVENTARIO
# ==========================================

class MovimientoInventario(models.Model):

    class Tipo(models.TextChoices):
        ENTRADA = 'entrada', 'Entrada'
        CONSUMO = 'consumo', 'Consumo'
        MERMA = 'merma', 'Merma'
        AJUSTE = 'ajuste', 'Ajuste'

    id = models.BigAutoField(primary_key=True)

    lote = models.ForeignKey(
        LoteInventario,
        on_delete=models.PROTECT,
        related_name='movimientos'
    )

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='movimientos_inventario'
    )

    preparacion = models.ForeignKey(
        Preparacion,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='movimientos_inventario'
    )

    repeticion = models.ForeignKey(
        'RepeticionPreparacion',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='movimientos_inventario'
    )

    tipo = models.CharField(
        max_length=20,
        choices=Tipo.choices
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    existencia_anterior = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    existencia_posterior = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    motivo = models.CharField(max_length=255)

    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'movimientos_inventario'
        ordering = ['-fecha', '-id']

        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(tipo='entrada', cantidad__gt=0) |
                    Q(tipo='consumo', cantidad__lt=0) |
                    Q(tipo='merma', cantidad__lt=0) |
                    (
                        Q(tipo='ajuste') &
                        ~Q(cantidad=0)
                    )
                ),
                name='mov_inv_tipo_cantidad_valida'
            ),

            models.CheckConstraint(
                condition=Q(existencia_anterior__gte=0),
                name='mov_inv_anterior_no_negativa'
            ),

            models.CheckConstraint(
                condition=Q(existencia_posterior__gte=0),
                name='mov_inv_posterior_no_negativa'
            ),

            models.CheckConstraint(
                condition=Q(
                    existencia_posterior=(
                        F('existencia_anterior') +
                        F('cantidad')
                    )
                ),
                name='mov_inv_balance_correcto'
            ),

            models.CheckConstraint(
                condition=(
                    Q(
                        tipo='consumo',
                        preparacion__isnull=False,
                        repeticion__isnull=True
                    )
                    |
                    Q(
                        tipo='consumo',
                        preparacion__isnull=True,
                        repeticion__isnull=False
                    )
                    |
                    (
                        ~Q(tipo='consumo')
                        & Q(preparacion__isnull=True)
                        & Q(repeticion__isnull=True)
                    )
                ),
                name='mov_inv_preparacion_valida'
            ),

            models.UniqueConstraint(
                fields=['lote', 'preparacion'],
                name='mov_inv_lote_preparacion_unico'
            ),

            models.UniqueConstraint(
                fields=['lote', 'repeticion'],
                name='mov_inv_lote_repeticion_unico'
            )
        ]

    def __str__(self):
        return (
            f'{self.get_tipo_display()} - '
            f'{self.lote.ingrediente.nombre}: '
            f'{self.cantidad}'
        )


# ==========================================
# RECETAS DE PRODUCTOS SIN VARIANTE
# ==========================================

class RecetaProducto(models.Model):

    id = models.BigAutoField(primary_key=True)

    producto = models.ForeignKey(
        Producto,
        on_delete=models.PROTECT,
        related_name='receta'
    )

    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.PROTECT,
        related_name='recetas_productos'
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'recetas_productos'
        ordering = ['id']

        constraints = [
            models.UniqueConstraint(
                fields=['producto', 'ingrediente'],
                name='receta_producto_ingrediente_unico'
            ),
            models.CheckConstraint(
                condition=Q(cantidad__gt=0),
                name='receta_producto_cantidad_positiva'
            )
        ]

    def __str__(self):
        return (
            f'{self.producto.nombre} - '
            f'{self.ingrediente.nombre}: '
            f'{self.cantidad} {self.ingrediente.unidad}'
        )

# ==========================================
# RECETAS DE EXTRAS
# ==========================================

class RecetaExtra(models.Model):

    id = models.BigAutoField(primary_key=True)

    extra = models.ForeignKey(
        Extra,
        on_delete=models.PROTECT,
        related_name='receta'
    )

    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.PROTECT,
        related_name='recetas_extras'
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'recetas_extras'
        ordering = ['id']

        constraints = [
            models.UniqueConstraint(
                fields=['extra', 'ingrediente'],
                name='receta_extra_ingrediente_unico'
            ),
            models.CheckConstraint(
                condition=Q(cantidad__gt=0),
                name='receta_extra_cantidad_positiva'
            )
        ]

    def __str__(self):
        return (
            f'{self.extra.nombre} - '
            f'{self.ingrediente.nombre}: '
            f'{self.cantidad} {self.ingrediente.unidad}'
        )

# =====================================================
# PROVEEDORES
# =====================================================

class Proveedor(models.Model):

    nombre = models.CharField(
        max_length=150,
        unique=True
    )

    contacto = models.CharField(
        max_length=150,
        blank=True,
        default=''
    )

    telefono = models.CharField(
        max_length=30,
        blank=True,
        default=''
    )

    correo = models.EmailField(
        blank=True,
        default=''
    )

    rfc = models.CharField(
        max_length=13,
        blank=True,
        default=''
    )

    direccion = models.TextField(
        blank=True,
        default=''
    )

    observaciones = models.TextField(
        blank=True,
        default=''
    )

    activo = models.BooleanField(
        default=True
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    update = models.DateTimeField(
        auto_now=True
    )

    class Meta:

        db_table = 'proveedores'

        ordering = ['nombre']

    def __str__(self):

        return self.nombre    

# =====================================================
# ÓRDENES DE COMPRA
# =====================================================

class OrdenCompra(models.Model):

    class Estado(models.TextChoices):

        BORRADOR = 'borrador', 'Borrador'

        ENVIADA = 'enviada', 'Enviada'

        PENDIENTE_RECEPCION = (
            'pendiente_recepcion',
            'Pendiente de recepción'
        )

        PARCIALMENTE_RECIBIDA = (
            'parcialmente_recibida',
            'Parcialmente recibida'
        )

        RECIBIDA = 'recibida', 'Recibida'

        CANCELADA = 'cancelada', 'Cancelada'

    proveedor = models.ForeignKey(
        Proveedor,
        on_delete=models.PROTECT,
        related_name='ordenes_compra'
    )

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='ordenes_compra_creadas'
    )

    estado = models.CharField(
        max_length=30,
        choices=Estado.choices,
        default=Estado.BORRADOR
    )

    fecha_orden = models.DateField(
        default=timezone.localdate
    )

    fecha_entrega_estimada = models.DateField(
        null=True,
        blank=True
    )

    fecha_envio = models.DateTimeField(
        null=True,
        blank=True
    )

    enviado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='ordenes_compra_enviadas',
        null=True,
        blank=True
    )

    fecha_cancelacion = models.DateTimeField(
        null=True,
        blank=True
    )

    cancelado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='ordenes_compra_canceladas',
        null=True,
        blank=True
    )

    motivo_cancelacion = models.TextField(
        blank=True,
        default=''
    )

    observaciones = models.TextField(
        blank=True,
        default=''
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    update = models.DateTimeField(
        auto_now=True
    )

    class Meta:

        db_table = 'ordenes_compra'

        ordering = ['-creation', '-id']

        constraints = [

            models.CheckConstraint(
                condition=Q(
                    estado__in=[
                        'borrador',
                        'enviada',
                        'pendiente_recepcion',
                        'parcialmente_recibida',
                        'recibida',
                        'cancelada'
                    ]
                ),
                name='orden_compra_estado_valido'
            ),

            models.CheckConstraint(
                condition=(
                    Q(fecha_entrega_estimada__isnull=True)
                    | Q(
                        fecha_entrega_estimada__gte=models.F(
                            'fecha_orden'
                        )
                    )
                ),
                name='orden_compra_fecha_valida'
            )

        ]

        indexes = [

            models.Index(
                fields=['proveedor', 'estado'],
                name='oc_proveedor_estado_idx'
            ),

            models.Index(
                fields=['fecha_orden', 'estado'],
                name='oc_fecha_estado_idx'
            )

        ]

    @property
    def folio(self):

        return f'OC-{self.pk:06d}' if self.pk else ''

    @property
    def total(self):

        return sum(
            (
                detalle.importe
                for detalle in self.detalles.all()
            ),
            Decimal('0.00')
        )

    def __str__(self):

        return f'{self.folio} - {self.proveedor.nombre}'

# =====================================================
# DETALLES DE ÓRDENES DE COMPRA
# =====================================================

class DetalleOrdenCompra(models.Model):

    orden = models.ForeignKey(
        OrdenCompra,
        on_delete=models.PROTECT,
        related_name='detalles'
    )

    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.PROTECT,
        related_name='detalles_orden_compra'
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    unidad = models.CharField(
        max_length=10,
        choices=Ingrediente.Unidad.choices
    )

    cantidad_normalizada = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    unidad_normalizada = models.CharField(
        max_length=10,
        choices=Ingrediente.Unidad.choices
    )

    costo_unitario = models.DecimalField(
        max_digits=12,
        decimal_places=6
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    update = models.DateTimeField(
        auto_now=True
    )

    class Meta:

        db_table = 'detalles_orden_compra'

        ordering = ['id']

        constraints = [

            models.UniqueConstraint(
                fields=['orden', 'ingrediente'],
                name='orden_compra_ingrediente_unico'
            ),

            models.CheckConstraint(
                condition=Q(cantidad__gt=0),
                name='detalle_oc_cantidad_positiva'
            ),

            models.CheckConstraint(
                condition=Q(cantidad_normalizada__gt=0),
                name='detalle_oc_normalizada_positiva'
            ),

            models.CheckConstraint(
                condition=Q(costo_unitario__gte=0),
                name='detalle_oc_costo_valido'
            )

        ]

    @property
    def importe(self):

        return (
            self.cantidad * self.costo_unitario
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

    @property
    def cantidad_recibida(self):

        return self.recepciones.aggregate(

            total=models.Sum(
                'cantidad_normalizada',
                default=Decimal('0.000')
            )

        )['total']

    @property
    def cantidad_pendiente(self):

        return (
            self.cantidad_normalizada
            - self.cantidad_recibida
        )

    def __str__(self):

        return (
            f'{self.orden.folio} - '
            f'{self.ingrediente.nombre}'
        )

# =====================================================
# RECEPCIONES DE MERCANCÍA
# =====================================================

class RecepcionMercancia(models.Model):

    proveedor = models.ForeignKey(
        Proveedor,
        on_delete=models.PROTECT,
        related_name='recepciones'
    )

    orden = models.ForeignKey(
        OrdenCompra,
        on_delete=models.PROTECT,
        related_name='recepciones',
        null=True,
        blank=True
    )

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='recepciones_registradas'
    )

    clave_operacion = models.UUIDField(
        unique=True,
        editable=False
    )

    fecha_recepcion = models.DateField(
        default=timezone.localdate
    )

    referencia = models.CharField(
        max_length=100,
        blank=True,
        default=''
    )

    observaciones = models.TextField(
        blank=True,
        default=''
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:

        db_table = 'recepciones_mercancia'

        ordering = ['-creation', '-id']

        indexes = [

            models.Index(
                fields=['proveedor', 'fecha_recepcion'],
                name='recepcion_proveedor_fecha_idx'
            ),

            models.Index(
                fields=['fecha_recepcion'],
                name='recepcion_fecha_idx'
            )

        ]

    @property
    def folio(self):

        return f'RM-{self.pk:06d}' if self.pk else ''

    @property
    def total(self):

        return sum(
            (
                detalle.importe
                for detalle in self.detalles.all()
            ),
            Decimal('0.00')
        )

    @property
    def es_compra_directa(self):

        return self.orden_id is None

    def __str__(self):

        return f'{self.folio} - {self.proveedor.nombre}'

# =====================================================
# DETALLES DE RECEPCIONES DE MERCANCÍA
# =====================================================

class DetalleRecepcion(models.Model):

    recepcion = models.ForeignKey(
        RecepcionMercancia,
        on_delete=models.PROTECT,
        related_name='detalles'
    )

    detalle_orden = models.ForeignKey(
        DetalleOrdenCompra,
        on_delete=models.PROTECT,
        related_name='recepciones',
        null=True,
        blank=True
    )

    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.PROTECT,
        related_name='detalles_recepcion'
    )

    movimiento = models.OneToOneField(
        MovimientoInventario,
        on_delete=models.PROTECT,
        related_name='detalle_recepcion'
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    unidad = models.CharField(
        max_length=10,
        choices=Ingrediente.Unidad.choices
    )

    cantidad_normalizada = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    unidad_normalizada = models.CharField(
        max_length=10,
        choices=Ingrediente.Unidad.choices
    )

    costo_unitario = models.DecimalField(
        max_digits=12,
        decimal_places=6
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:

        db_table = 'detalles_recepcion'

        ordering = ['id']

        constraints = [

            models.CheckConstraint(
                condition=Q(cantidad__gt=0),
                name='detalle_rm_cantidad_positiva'
            ),

            models.CheckConstraint(
                condition=Q(cantidad_normalizada__gt=0),
                name='detalle_rm_normalizada_positiva'
            ),

            models.CheckConstraint(
                condition=Q(costo_unitario__gte=0),
                name='detalle_rm_costo_valido'
            )

        ]

    @property
    def importe(self):

        return (
            self.cantidad * self.costo_unitario
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

    @property
    def lote(self):

        return self.movimiento.lote

    def __str__(self):

        return (
            f'{self.recepcion.folio} - '
            f'{self.ingrediente.nombre}'
        )

# =====================================================
# RESERVAS DE INVENTARIO
# =====================================================

class ReservaInventario(models.Model):

    class Estado(models.TextChoices):

        PENDIENTE = 'pendiente', 'Pendiente'

        EN_REVISION = 'en_revision', 'En revisión'

        CONFIRMADA = 'confirmada', 'Confirmada'

        CERRADA = 'cerrada', 'Cerrada'

        LIBERADA = 'liberada', 'Liberada'

    pedido = models.OneToOneField(
        Pedido,
        on_delete=models.PROTECT,
        related_name='reserva_inventario'
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.PENDIENTE
    )

    fecha_inicio = models.DateTimeField(
        default=timezone.now
    )

    fecha_expiracion = models.DateTimeField()

    fecha_confirmacion = models.DateTimeField(
        null=True,
        blank=True
    )

    fecha_cierre = models.DateTimeField(
        null=True,
        blank=True
    )

    motivo_cierre = models.CharField(
        max_length=255,
        blank=True,
        default=''
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    update = models.DateTimeField(
        auto_now=True
    )

    class Meta:

        db_table = 'reservas_inventario'

        ordering = ['-creation', '-id']

        indexes = [

            models.Index(
                fields=['estado', 'fecha_expiracion'],
                name='ri_estado_exp_idx'
            )

        ]

        constraints = [

            models.CheckConstraint(
                condition=Q(
                    estado__in=[
                        'pendiente',
                        'en_revision',
                        'confirmada',
                        'cerrada',
                        'liberada'
                    ]
                ),
                name='ri_estado_valido'
            ),

            models.CheckConstraint(
                condition=Q(
                    fecha_expiracion__gt=F('fecha_inicio')
                ),
                name='ri_expiracion_valida'
            ),

            models.CheckConstraint(
                condition=(
                    Q(fecha_confirmacion__isnull=True)
                    | Q(
                        fecha_confirmacion__gte=F(
                            'fecha_inicio'
                        )
                    )
                ),
                name='ri_confirmacion_valida'
            ),

            models.CheckConstraint(
                condition=(
                    Q(fecha_cierre__isnull=True)
                    | Q(
                        fecha_cierre__gte=F(
                            'fecha_inicio'
                        )
                    )
                ),
                name='ri_cierre_valido'
            ),

            models.CheckConstraint(
                condition=(
                    Q(fecha_confirmacion__isnull=True)
                    | Q(fecha_cierre__isnull=True)
                    | Q(
                        fecha_cierre__gte=F(
                            'fecha_confirmacion'
                        )
                    )
                ),
                name='ri_secuencia_fechas'
            ),

            models.CheckConstraint(
                condition=(
                    Q(
                        estado__in=[
                            'pendiente',
                            'en_revision'
                        ],
                        fecha_confirmacion__isnull=True,
                        fecha_cierre__isnull=True
                    )
                    | Q(
                        estado='confirmada',
                        fecha_confirmacion__isnull=False,
                        fecha_cierre__isnull=True
                    )
                    | Q(
                        estado='cerrada',
                        fecha_confirmacion__isnull=False,
                        fecha_cierre__isnull=False
                    )
                    | Q(
                        estado='liberada',
                        fecha_confirmacion__isnull=True,
                        fecha_cierre__isnull=False
                    )
                ),
                name='ri_estado_fechas_validas'
            )

        ]

    @property
    def plazo_agotado(self):

        return timezone.now() >= self.fecha_expiracion

    @property
    def es_terminal(self):

        return self.estado in (
            self.Estado.CERRADA,
            self.Estado.LIBERADA
        )

    @property
    def mantiene_reserva(self):

        return self.estado in (
            self.Estado.PENDIENTE,
            self.Estado.EN_REVISION,
            self.Estado.CONFIRMADA
        )

    def __str__(self):

        return (
            f'Reserva {self.pk} - '
            f'Pedido {self.pedido_id} - '
            f'{self.estado}'
        )

# =====================================================
# DETALLES DE RESERVAS DE INVENTARIO
# =====================================================

class DetalleReservaInventario(models.Model):

    reserva = models.ForeignKey(
        ReservaInventario,
        on_delete=models.PROTECT,
        related_name='detalles'
    )

    detalle_pedido = models.ForeignKey(
        DetallePedido,
        on_delete=models.PROTECT,
        related_name='reservas_inventario'
    )

    lote = models.ForeignKey(
        LoteInventario,
        on_delete=models.PROTECT,
        related_name='reservas_inventario'
    )

    unidad = models.CharField(
        max_length=10,
        choices=Ingrediente.Unidad.choices
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    cantidad_consumida = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal('0.000')
    )

    cantidad_liberada = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal('0.000')
    )

    cantidad_reasignada = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        default=Decimal('0.000')
    )

    creation = models.DateTimeField(
        auto_now_add=True
    )

    update = models.DateTimeField(
        auto_now=True
    )

    class Meta:

        db_table = 'detalles_reserva_inventario'

        ordering = ['id']

        indexes = [

            models.Index(
                fields=['lote', 'reserva'],
                name='dri_lote_reserva_idx'
            )

        ]

        constraints = [
                    

            models.UniqueConstraint(
                fields=[
                    'reserva',
                    'detalle_pedido',
                    'lote'
                ],
                name='dri_asignacion_unica'
            ),

            models.CheckConstraint(
                condition=Q(cantidad__gt=0),
                name='dri_cantidad_positiva'
            ),

            models.CheckConstraint(
                condition=Q(cantidad_consumida__gte=0),
                name='dri_consumida_no_negativa'
            ),

            models.CheckConstraint(
                condition=Q(cantidad_liberada__gte=0),
                name='dri_liberada_no_negativa'
            ),

            models.CheckConstraint(
                condition=Q(cantidad_reasignada__gte=0),
                name='dri_reasignada_no_negativa'
            ),

            models.CheckConstraint(
                condition=Q(
                    cantidad__gte=(
                        F('cantidad_consumida')
                        + F('cantidad_liberada')
                        + F('cantidad_reasignada')
                    )
                ),
                name='dri_limite_cantidad'
            )

        
        ]

    @property
    def cantidad_neta(self):

        return (
            self.cantidad
            - self.cantidad_reasignada
        )

    @property
    def cantidad_pendiente(self):

        return (
            self.cantidad_neta
            - self.cantidad_consumida
            - self.cantidad_liberada
        )

    @property
    def ingrediente(self):

        return self.lote.ingrediente

    @property
    def ingrediente_id(self):

        return self.lote.ingrediente_id

    def __str__(self):

        return (
            f'Reserva {self.reserva_id} - '
            f'Lote {self.lote.codigo} - '
            f'{self.cantidad_pendiente} {self.unidad}'
        )

# ==========================================
# SOLICITUDES DE CANCELACION DE PEDIDOS
# ==========================================

class SolicitudCancelacionPedido(models.Model):

    class Estado(models.TextChoices):

        PENDIENTE = 'pendiente', 'Pendiente'
        APROBADA = 'aprobada', 'Aprobada'
        RECHAZADA = 'rechazada', 'Rechazada'

    id = models.BigAutoField(
        primary_key=True
    )

    pedido = models.ForeignKey(
        Pedido,
        on_delete=models.PROTECT,
        related_name='solicitudes_cancelacion'
    )

    solicitante = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='cancelaciones_solicitadas'
    )

    administrador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='cancelaciones_resueltas',
        null=True,
        blank=True
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.PENDIENTE
    )

    motivo = models.CharField(
        max_length=255
    )

    motivo_resolucion = models.CharField(
        max_length=255,
        blank=True,
        default=''
    )

    preparaciones_objetivo = models.JSONField(
    default=list,
    blank=True
    )

    importe_articulos = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True
    )

    destinos = models.JSONField(
        default=dict,
        blank=True
    )

    resumen_inventario = models.JSONField(
        default=list,
        blank=True
    )

    fecha_solicitud = models.DateTimeField(
        auto_now_add=True
    )

    fecha_resolucion = models.DateTimeField(
        null=True,
        blank=True
    )

    class Meta:

        db_table = 'solicitudes_cancelacion_pedido'

        ordering = ['-fecha_solicitud', '-id']

        indexes = [
            models.Index(
                fields=['pedido', 'estado'],
                name='idx_cancelacion_pedido_estado'
            )
        ]

        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        estado='pendiente',
                        administrador__isnull=True,
                        fecha_resolucion__isnull=True
                    )
                    |
                    models.Q(
                        estado__in=['aprobada', 'rechazada'],
                        administrador__isnull=False,
                        fecha_resolucion__isnull=False
                    )
                ),
                name='cancelacion_resolucion_valida'
            )
        ]

    def __str__(self):

        return (
            f'Solicitud #{self.pk} - '
            f'Pedido #{self.pedido_id} - '
            f'{self.get_estado_display()}'
        )


# ==========================================
# REASIGNACIONES DE RESERVAS DE INVENTARIO
# ==========================================

class ReasignacionReservaInventario(models.Model):

    id = models.BigAutoField(
        primary_key=True
    )

    reserva = models.ForeignKey(
        ReservaInventario,
        on_delete=models.PROTECT,
        related_name='reasignaciones'
    )

    administrador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='reasignaciones_inventario'
    )

    clave_operacion = models.UUIDField(
        unique=True,
        editable=False
    )

    motivo = models.CharField(
        max_length=255
    )

    fecha = models.DateTimeField(
        auto_now_add=True
    )

    class Meta:

        db_table = 'reasignaciones_reserva_inventario'

        ordering = ['-fecha', '-id']

        indexes = [
            models.Index(
                fields=['reserva', 'fecha'],
                name='idx_reasig_reserva_fecha'
            )
        ]

    def __str__(self):

        return (
            f'Reasignación #{self.pk} - '
            f'Reserva #{self.reserva_id}'
        )

class DetalleReasignacionReserva(models.Model):

    id = models.BigAutoField(
        primary_key=True
    )

    reasignacion = models.ForeignKey(
        ReasignacionReservaInventario,
        on_delete=models.PROTECT,
        related_name='detalles'
    )

    origen = models.ForeignKey(
        DetalleReservaInventario,
        on_delete=models.PROTECT,
        related_name='traslados_salida'
    )

    destino = models.ForeignKey(
        DetalleReservaInventario,
        on_delete=models.PROTECT,
        related_name='traslados_entrada'
    )

    cantidad = models.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    class Meta:

        db_table = 'detalles_reasignacion_reserva'

        ordering = ['id']

        constraints = [

            models.CheckConstraint(
                condition=models.Q(cantidad__gt=0),
                name='reasig_cantidad_positiva'
            ),

            models.CheckConstraint(
                condition=~models.Q(
                    origen_id=models.F('destino_id')
                ),
                name='reasig_origen_destino_distinto'
            ),

            models.UniqueConstraint(
                fields=[
                    'reasignacion',
                    'origen',
                    'destino'
                ],
                name='reasig_origen_destino_unico'
            )

        ]

    def __str__(self):

        return (
            f'Traslado #{self.pk} - '
            f'{self.cantidad}'
        )

# ==========================================
# INCIDENCIAS DE PREPARACION
# ==========================================

class IncidenciaPreparacion(models.Model):

    class Tipo(models.TextChoices):

        DERRAME = 'derrame', 'Derrame'
        PREPARACION_INCORRECTA = 'preparacion_incorrecta', 'Preparación incorrecta'
        CONTAMINACION = 'contaminacion', 'Contaminación'
        EQUIPO = 'equipo', 'Fallo de equipo'
        OTRO = 'otro', 'Otro'

    class Estado(models.TextChoices):

        PENDIENTE = 'pendiente', 'Pendiente'
        RESUELTA = 'resuelta', 'Resuelta'

    class Resolucion(models.TextChoices):

        CONTINUAR = 'continuar', 'Continuar preparación'
        REPETIR = 'repetir', 'Repetir preparación'
        CANCELAR = 'cancelar', 'Cancelar producto'

    id = models.BigAutoField(
        primary_key=True
    )

    preparacion = models.ForeignKey(
        Preparacion,
        on_delete=models.PROTECT,
        related_name='incidencias'
    )    
    
    repeticion_afectada = models.ForeignKey(
        'RepeticionPreparacion',
        on_delete=models.PROTECT,
        related_name='incidencias_detectadas',
        null=True,
        blank=True
    )

    reportante = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='incidencias_reportadas'
    )

    administrador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='incidencias_resueltas',
        null=True,
        blank=True
    )

    clave_operacion = models.UUIDField(
        unique=True,
        editable=False
    )

    tipo = models.CharField(
        max_length=30,
        choices=Tipo.choices
    )

    descripcion = models.CharField(
        max_length=500
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.PENDIENTE
    )

    resolucion = models.CharField(
        max_length=20,
        choices=Resolucion.choices,
        blank=True,
        default=''
    )

    motivo_resolucion = models.CharField(
        max_length=500,
        blank=True,
        default=''
    )

    destino_producto = models.CharField(
        max_length=255,
        blank=True,
        default=''
    )

    fecha_reporte = models.DateTimeField(
        auto_now_add=True
    )

    fecha_resolucion = models.DateTimeField(
        null=True,
        blank=True
    )

    class Meta:

        db_table = 'incidencias_preparacion'

        ordering = ['-fecha_reporte', '-id']

        indexes = [
            models.Index(
                fields=['preparacion', 'estado'],
                name='idx_incidencia_prep_estado'
            )
        ]

        constraints = [

            models.CheckConstraint(
                condition=models.Q(
                    tipo__in=[
                        'derrame',
                        'preparacion_incorrecta',
                        'contaminacion',
                        'equipo',
                        'otro'
                    ]
                ),
                name='incidencia_tipo_valido'
            ),

            models.CheckConstraint(
                condition=(
                    models.Q(
                        estado='pendiente',
                        administrador__isnull=True,
                        fecha_resolucion__isnull=True,
                        resolucion='',
                        motivo_resolucion='',
                        destino_producto=''
                    )
                    |
                    (
                        models.Q(
                            estado='resuelta',
                            administrador__isnull=False,
                            fecha_resolucion__isnull=False,
                            resolucion__in=[
                                'continuar',
                                'repetir',
                                'cancelar'
                            ]
                        )
                        & ~models.Q(motivo_resolucion='')
                    )
                ),
                name='incidencia_resolucion_valida'
            ),

            models.CheckConstraint(
                condition=(
                    models.Q(fecha_resolucion__isnull=True)
                    |
                    models.Q(
                        fecha_resolucion__gte=models.F(
                            'fecha_reporte'
                        )
                    )
                ),
                name='incidencia_fechas_validas'
            )

        ]

    def __str__(self):

        return (
            f'Incidencia #{self.pk} - '
            f'Preparación #{self.preparacion_id} - '
            f'{self.get_tipo_display()}'
        )

# ==========================================
# REPETICIONES DE PREPARACIONES
# ==========================================

class RepeticionPreparacion(models.Model):

    class Estado(models.TextChoices):

        AUTORIZADA = 'autorizada', 'Autorizada'
        PREPARACION = 'preparacion', 'En preparación'
        LISTA = 'lista', 'Lista'
        CANCELADA = 'cancelada', 'Cancelada'

    id = models.BigAutoField(
        primary_key=True
    )

    incidencia_origen = models.OneToOneField(
        IncidenciaPreparacion,
        on_delete=models.PROTECT,
        related_name='repeticion_autorizada'
    )

    responsable = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='repeticiones_preparacion',
        null=True,
        blank=True
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.AUTORIZADA
    )

    fecha_autorizacion = models.DateTimeField(
        auto_now_add=True
    )

    fecha_inicio = models.DateTimeField(
        null=True,
        blank=True
    )

    fecha_fin = models.DateTimeField(
        null=True,
        blank=True
    )

    fecha_cancelacion = models.DateTimeField(
        null=True,
        blank=True
    )

    class Meta:

        db_table = 'repeticiones_preparacion'

        ordering = ['id']

        indexes = [
            models.Index(
                fields=['estado', 'fecha_autorizacion'],
                name='idx_repeticion_estado_fecha'
            )
        ]

        constraints = [

            # ==========================================
            # COHERENCIA ENTRE ESTADO, RESPONSABLE Y FECHAS
            # ==========================================

            models.CheckConstraint(
                condition=(
                    models.Q(
                        estado='autorizada',
                        responsable__isnull=True,
                        fecha_inicio__isnull=True,
                        fecha_fin__isnull=True,
                        fecha_cancelacion__isnull=True
                    )
                    |
                    models.Q(
                        estado='preparacion',
                        responsable__isnull=False,
                        fecha_inicio__isnull=False,
                        fecha_fin__isnull=True,
                        fecha_cancelacion__isnull=True
                    )
                    |
                    models.Q(
                        estado='lista',
                        responsable__isnull=False,
                        fecha_inicio__isnull=False,
                        fecha_fin__isnull=False,
                        fecha_cancelacion__isnull=True
                    )
                    |
                    (
                        models.Q(
                            estado='cancelada',
                            fecha_cancelacion__isnull=False
                        )
                        &
                        (
                            models.Q(
                                responsable__isnull=True,
                                fecha_inicio__isnull=True,
                                fecha_fin__isnull=True
                            )
                            |
                            models.Q(
                                responsable__isnull=False,
                                fecha_inicio__isnull=False
                            )
                        )
                    )
                ),
                name='repeticion_estado_valido'
            ),

            # ==========================================
            # FECHA DE INICIO
            # ==========================================

            models.CheckConstraint(
                condition=(
                    models.Q(
                        fecha_inicio__isnull=True
                    )
                    |
                    models.Q(
                        fecha_inicio__gte=models.F(
                            'fecha_autorizacion'
                        )
                    )
                ),
                name='repeticion_inicio_valido'
            ),

            # ==========================================
            # FECHA DE FINALIZACION
            # ==========================================

            models.CheckConstraint(
                condition=(
                    models.Q(
                        fecha_fin__isnull=True
                    )
                    |
                    (
                        models.Q(
                            fecha_inicio__isnull=False
                        )
                        &
                        models.Q(
                            fecha_fin__gte=models.F(
                                'fecha_inicio'
                            )
                        )
                    )
                ),
                name='repeticion_fin_valido'
            ),

            # ==========================================
            # FECHA DE CANCELACION
            # ==========================================

            models.CheckConstraint(
                condition=(
                    models.Q(
                        fecha_cancelacion__isnull=True
                    )
                    |
                    (
                        models.Q(
                            fecha_cancelacion__gte=models.F(
                                'fecha_autorizacion'
                            )
                        )
                        &
                        (
                            models.Q(
                                fecha_inicio__isnull=True
                            )
                            |
                            models.Q(
                                fecha_cancelacion__gte=models.F(
                                    'fecha_inicio'
                                )
                            )
                        )
                        &
                        (
                            models.Q(
                                fecha_fin__isnull=True
                            )
                            |
                            models.Q(
                                fecha_cancelacion__gte=models.F(
                                    'fecha_fin'
                                )
                            )
                        )
                    )
                ),
                name='repeticion_cancelacion_valida'
            )

        ]

    @property
    def preparacion_id(self):

        return self.incidencia_origen.preparacion_id

    @property
    def administrador(self):

        return self.incidencia_origen.administrador

    def __str__(self):

        return (
            f'Repetición #{self.pk} - '
            f'Preparación #{self.preparacion_id}'
        )