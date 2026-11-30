from django.conf import settings
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.db import models
from django.db.models import Q, F
from django.utils import timezone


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

    activo = models.BooleanField(default=True)

    creation = models.DateTimeField(auto_now_add=True)
    update = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'ingredientes'
        ordering = ['nombre']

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
                        preparacion__isnull=False
                    ) |
                    (
                        ~Q(tipo='consumo') &
                        Q(preparacion__isnull=True)
                    )
                ),
                name='mov_inv_preparacion_valida'
            ),

            models.UniqueConstraint(
                fields=['lote', 'preparacion'],
                name='mov_inv_lote_preparacion_unico'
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