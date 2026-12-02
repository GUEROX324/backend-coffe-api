from backend_coffee_api.models import LoteInventario, MovimientoInventario, RecetaProducto, RecetaExtra
from backend_coffee_api.services.recetas import convertir_cantidad, ErrorReceta
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from django.contrib.auth import authenticate
from backend_coffee_api.models import PerfilUsuario, Categoria, Producto, ConfiguracionSistema
from backend_coffee_api.models import TurnoCaja, Pedido, DetallePedido, Preparacion, DetallePedidoExtra
from backend_coffee_api.models import Entrega
from backend_coffee_api.models import MovimientoCaja, VentaCaja
from decimal import Decimal
from datetime import timedelta
from django.utils import timezone
from backend_coffee_api.models import (VarianteProducto,Ingrediente,RecetaDetalle,Extra,ExtraPermitido,)
from decimal import Decimal
from backend_coffee_api.models import Proveedor, OrdenCompra, DetalleOrdenCompra, RecepcionMercancia, DetalleRecepcion
from rest_framework.exceptions import APIException
from backend_coffee_api.services.reservas import ErrorReserva, consultar_disponibilidad_ingrediente
from backend_coffee_api.models import ReservaInventario, DetalleReservaInventario
from backend_coffee_api.models import SolicitudCancelacionPedido, ReasignacionReservaInventario, DetalleReasignacionReserva, IncidenciaPreparacion, RepeticionPreparacion



class UserSerializer(serializers.ModelSerializer):
    rol = serializers.SerializerMethodField()
    es_admin_principal = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ('id', 'username', 'first_name', 'last_name', 'email', 'is_active', 'rol', 'es_admin_principal')
        read_only_fields = fields

    def get_rol(self, obj):
        grupo = obj.groups.first()
        return grupo.name if grupo else None

    def get_es_admin_principal(self, obj):
        return ConfiguracionSistema.objects.filter(
            pk=1,
            administrador_principal_id=obj.id
        ).exists()



class PerfilUsuarioSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)

    class Meta:
        model = PerfilUsuario
        fields = ('id', 'user', 'telefono', 'creation', 'update')


class InstalacionAdminSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    telefono = serializers.CharField(max_length=20, required=False, allow_blank=True)
    password = serializers.CharField(write_only=True)
    confirmar_password = serializers.CharField(write_only=True)

    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError('Este nombre de usuario ya existe.')
        return value

    def validate(self, data):
        if data['password'] != data['confirmar_password']:
            raise serializers.ValidationError({'confirmar_password': 'Las contraseñas no coinciden.'})

        usuario = User(username=data['username'], first_name=data['first_name'], last_name=data['last_name'], email=data['email'])

        try:
            validate_password(data['password'], user=usuario)
        except DjangoValidationError as error:
            raise serializers.ValidationError({'password': error.messages})

        return data


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)

    def validate(self, data):
        usuario = authenticate(username=data['username'], password=data['password'])

        if usuario is None:
            raise serializers.ValidationError('Usuario o contraseña incorrectos, o cuenta desactivada.')

        grupos = list(usuario.groups.values_list('name', flat=True))

        if len(grupos) != 1 or grupos[0] not in ['admin', 'colaborador', 'cocinero']:
            raise serializers.ValidationError('El usuario no tiene un rol válido asignado.')

        data['user'] = usuario
        return data



class EmpleadoSerializer(serializers.ModelSerializer):
    rol = serializers.SerializerMethodField()
    telefono = serializers.SerializerMethodField()
    es_admin_principal = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            'id', 'username', 'first_name', 'last_name',
            'email', 'telefono', 'rol', 'is_active',
            'date_joined', 'es_admin_principal'
        )
        read_only_fields = fields

    def get_rol(self, obj):
        grupo = obj.groups.first()
        return grupo.name if grupo else None

    def get_telefono(self, obj):
        perfil = getattr(obj, 'perfil', None)
        return perfil.telefono if perfil else ''

    def get_es_admin_principal(self, obj):
        return ConfiguracionSistema.objects.filter(
            pk=1,
            administrador_principal_id=obj.id
        ).exists()



class DatosEmpleadoSerializer(serializers.Serializer):
    username = serializers.RegexField(regex=r'^[\w.@+-]+\Z', max_length=150, required=False)
    first_name = serializers.CharField(max_length=150, required=False)
    last_name = serializers.CharField(max_length=150, required=False)
    email = serializers.EmailField(required=False)
    telefono = serializers.CharField(max_length=20, required=False, allow_blank=True)
    rol = serializers.ChoiceField(choices=['admin', 'colaborador', 'cocinero'], required=False)
    is_active = serializers.BooleanField(required=False)
    password = serializers.CharField(write_only=True, required=False, trim_whitespace=False)
    confirmar_password = serializers.CharField(write_only=True, required=False, trim_whitespace=False)

    def validate_username(self, value):
        usuario = self.context.get('usuario')
        existentes = User.objects.filter(username__iexact=value)

        if usuario:
            existentes = existentes.exclude(pk=usuario.pk)

        if existentes.exists():
            raise serializers.ValidationError('Este nombre de usuario ya está registrado.')

        return value

    def validate_email(self, value):
        usuario = self.context.get('usuario')
        existentes = User.objects.filter(email__iexact=value)

        if usuario:
            existentes = existentes.exclude(pk=usuario.pk)

        if existentes.exists():
            raise serializers.ValidationError('Este correo electrónico ya está registrado.')

        return value

    def validate(self, data):
        password = data.get('password')
        confirmacion = data.get('confirmar_password')

        if password is not None or confirmacion is not None:
            if password is None or confirmacion is None or password != confirmacion:
                raise serializers.ValidationError({'confirmar_password': 'Las contraseñas no coinciden.'})

            usuario = self.context.get('usuario') or User()

            for campo in ['username', 'first_name', 'last_name', 'email']:
                if campo in data:
                    setattr(usuario, campo, data[campo])

            try:
                validate_password(password, user=usuario)
            except DjangoValidationError as error:
                raise serializers.ValidationError({'password': error.messages})

        return data


class CrearEmpleadoSerializer(DatosEmpleadoSerializer):
    def validate(self, data):
        requeridos = ['username', 'first_name', 'last_name', 'email', 'rol', 'password', 'confirmar_password']
        faltantes = {campo: 'Este campo es obligatorio.' for campo in requeridos if campo not in data}

        if faltantes:
            raise serializers.ValidationError(faltantes)

        return super().validate(data)


class EditarEmpleadoSerializer(DatosEmpleadoSerializer):
    pass



class CategoriaSerializer(serializers.ModelSerializer):
    class Meta:
        model = Categoria
        fields = '__all__'
        read_only_fields = ('id', 'creation', 'update')

    def validate_nombre(self, value):
        categorias = Categoria.objects.filter(nombre__iexact=value.strip())

        if self.instance:
            categorias = categorias.exclude(pk=self.instance.pk)

        if categorias.exists():
            raise serializers.ValidationError('Ya existe una categoría con este nombre.')

        return value.strip()



class ProductoSerializer(serializers.ModelSerializer):
    categoria_nombre = serializers.CharField(source='categoria.nombre', read_only=True)

    class Meta:
        model = Producto
        fields = ('id', 'categoria', 'categoria_nombre', 'nombre', 'descripcion', 'precio', 'disponible', 'tiempo_preparacion', 'imagen', 'creation', 'update')
        read_only_fields = ('id', 'categoria_nombre', 'creation', 'update')

    def validate_nombre(self, value):
        return value.strip()

    def validate_precio(self, value):
        if value < 0:
            raise serializers.ValidationError('El precio no puede ser negativo.')
        return value

    def validate_tiempo_preparacion(self, value):
        if value < 1:
            raise serializers.ValidationError('El tiempo de preparación debe ser mayor a cero.')
        return value

    def validate(self, data):
        categoria = data.get('categoria', self.instance.categoria if self.instance else None)
        disponible = data.get('disponible', self.instance.disponible if self.instance else True)

        if categoria and disponible and not categoria.activo:
            raise serializers.ValidationError({'categoria': 'No puedes habilitar un producto dentro de una categoría inactiva.'})

        return data



class AperturaCajaSerializer(serializers.Serializer):
    fondo_inicial = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)



class TurnoCajaSerializer(serializers.ModelSerializer):
    colaborador_nombre = serializers.CharField(
        source='colaborador.username',
        read_only=True
    )

    cantidad_pedidos = serializers.SerializerMethodField()

    class Meta:
        model = TurnoCaja
        fields = (
            'id',
            'colaborador',
            'colaborador_nombre',
            'fondo_inicial',
            'apertura',
            'cierre',
            'estado',
            'efectivo_esperado_cierre',
            'efectivo_declarado',
            'diferencia',
            'cantidad_pedidos'
        )
        read_only_fields = fields

    def get_cantidad_pedidos(self, obj):
        return VentaCaja.objects.filter(turno=obj).count()

class ExtraPedidoSerializer(serializers.Serializer):
    extra = serializers.IntegerField(min_value=1)
    cantidad = serializers.IntegerField(min_value=1, max_value=32767)

class ProductoPedidoSerializer(serializers.Serializer):
    producto = serializers.IntegerField(min_value=1)
    variante = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    cantidad = serializers.IntegerField(min_value=1, max_value=30)
    extras = ExtraPedidoSerializer(many=True, required=False, default=list)

    def validate_extras(self, value):
        identificadores = [extra['extra'] for extra in value]

        if len(identificadores) != len(set(identificadores)):
            raise serializers.ValidationError(
                'No puedes repetir el mismo extra. Agrupa las cantidades.'
            )

        return value


class CrearPedidoSerializer(serializers.Serializer):
    metodo_pago = serializers.ChoiceField(choices=Pedido.MetodoPago.choices)
    efectivo_recibido = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0, required=False)
    detalles = ProductoPedidoSerializer(many=True, allow_empty=False)

    def obtener_configuracion(self, detalle):
        extras = tuple(sorted(
            (extra['extra'], extra['cantidad'])
            for extra in detalle.get('extras', [])
        ))

        return (
            detalle['producto'],
            detalle.get('variante'),
            extras
        )

    def validate(self, data):
        detalles = data['detalles']

        configuraciones = set()

        for detalle in detalles:
            configuracion = self.obtener_configuracion(detalle)

            if configuracion in configuraciones:
                raise serializers.ValidationError({
                    'detalles': 'No puedes repetir un producto con la misma configuración. Agrupa las cantidades.'
                })

            configuraciones.add(configuracion)

        total_unidades = sum(
            detalle['cantidad']
            for detalle in detalles
        )

        if total_unidades > 30:
            raise serializers.ValidationError({
                'detalles': 'No puedes registrar más de 30 unidades por pedido.'
            })

        if data['metodo_pago'] == Pedido.MetodoPago.EFECTIVO and 'efectivo_recibido' not in data:
            raise serializers.ValidationError({
                'efectivo_recibido': 'Indica cuánto efectivo recibiste.'
            })

        if data['metodo_pago'] == Pedido.MetodoPago.TERMINAL and 'efectivo_recibido' in data:
            raise serializers.ValidationError({
                'efectivo_recibido': 'No debes enviar efectivo en pagos con terminal.'
            })

        tiene_personalizaciones = any(
            detalle.get('variante') is not None or detalle.get('extras')
            for detalle in detalles
        )

        if tiene_personalizaciones and not self.context.get('permitir_personalizacion', False):
            raise serializers.ValidationError({
                'detalles': 'El registro de pedidos personalizados todavía no está habilitado.'
            })

        return data

class DetallePedidoExtraSerializer(serializers.ModelSerializer):
    class Meta:
        model = DetallePedidoExtra
        fields = (
            'id',
            'extra',
            'nombre_extra',
            'precio_unitario',
            'cantidad'
        )
        read_only_fields = fields

def obtener_cantidades_detalle(detalle):

    if detalle.pedido.estado == Pedido.Estado.CANCELADO:

        return {
            'cantidad_original': detalle.cantidad,
            'cantidad_cancelada': detalle.cantidad,
            'cantidad_activa': 0
        }

    canceladas = sum(
        1
        for preparacion in detalle.preparaciones.all()
        if preparacion.cancelada
    )

    return {
        'cantidad_original': detalle.cantidad,
        'cantidad_cancelada': canceladas,
        'cantidad_activa': detalle.cantidad - canceladas
    }

class DetallePedidoSerializer(serializers.ModelSerializer):
    extras = DetallePedidoExtraSerializer(many=True, read_only=True)

    cantidad_cancelada = serializers.SerializerMethodField()

    cantidad_activa = serializers.SerializerMethodField()

    def get_cantidad_cancelada(self, obj):

        return obtener_cantidades_detalle(
            obj
        )['cantidad_cancelada']

    def get_cantidad_activa(self, obj):

        return obtener_cantidades_detalle(
            obj
        )['cantidad_activa']

    class Meta:
        model = DetallePedido
        fields = (
            'id',
            'producto',
            'nombre_producto',
            'variante',
            'nombre_variante',
            'precio_base',
            'precio_unitario',
            'cantidad',
            'subtotal',
            'extras',
            'cantidad_cancelada',
            'cantidad_activa',
        )
        read_only_fields = fields


class PedidoSerializer(serializers.ModelSerializer):
    cajero_nombre = serializers.CharField(source='cajero.username', read_only=True)
    detalles = DetallePedidoSerializer(many=True, read_only=True)

    class Meta:
        model = Pedido
        fields = ('id', 'cajero', 'cajero_nombre', 'total', 'metodo_pago', 'pago_confirmado', 'efectivo_recibido', 'cambio', 'estado', 'fecha', 'detalles',)
        read_only_fields = fields


class PreparacionSerializer(serializers.ModelSerializer):

    responsable_nombre = serializers.CharField(
        source='responsable.username',
        read_only=True,
        default=None
    )

    operacion = serializers.SerializerMethodField()

    def get_operacion(self, obj):

        from backend_coffee_api.services.repeticiones import ErrorRepeticion, obtener_cadena_repeticiones

        estado_pedido = obj.detalle.pedido.estado

        cancelada = (
            obj.cancelada
            or estado_pedido == Pedido.Estado.CANCELADO
        )

        terminal = (
            cancelada
            or estado_pedido == Pedido.Estado.ENTREGADO
        )

        pendientes = list(
            obj.incidencias.filter(
                estado=IncidenciaPreparacion.Estado.PENDIENTE
            ).order_by('pk').values_list('pk', flat=True)
        )

        try:

            cadena = obtener_cadena_repeticiones(obj)

        except ErrorRepeticion:

            return {
                'estado_operativo': (
                    'cancelada'
                    if cancelada
                    else 'preparacion'
                ),
                'repeticion_vigente': None,
                'incidencias_pendientes': pendientes,
                'bloqueada': True,
                'bloqueada_original': True,
                'historial_inconsistente': True
            }

        vigente = cadena[-1] if cadena and not cancelada else None

        if cancelada:

            estado_operativo = 'cancelada'

        elif pendientes:

            estado_operativo = Preparacion.Estado.PREPARACION

        elif vigente:

            estado_operativo = (
                Preparacion.Estado.LISTO
                if vigente.estado == RepeticionPreparacion.Estado.LISTA
                else Preparacion.Estado.PREPARACION
            )

        else:

            estado_operativo = obj.estado

        return {
            'estado_operativo': estado_operativo,
            'repeticion_vigente': (
                RepeticionPreparacionSerializer(vigente).data
                if vigente
                else None
            ),
            'incidencias_pendientes': pendientes,
            'bloqueada': terminal or bool(pendientes),
            'bloqueada_original': (
                terminal or bool(pendientes) or bool(cadena)
            ),
            'historial_inconsistente': False
        }

    class Meta:

        model = Preparacion

        fields = (
            'id',
            'detalle',
            'numero_unidad',
            'responsable',
            'responsable_nombre',
            'estado',
            'cancelada',
            'fecha_inicio',
            'fecha_fin',
            'operacion'
        )

        read_only_fields = fields

class ExtraCocinaSerializer(serializers.ModelSerializer):
    class Meta:
        model = DetallePedidoExtra
        fields = (
            'id',
            'extra',
            'nombre_extra',
            'cantidad'
        )
        read_only_fields = fields


class DetalleCocinaSerializer(serializers.ModelSerializer):
    preparaciones = PreparacionSerializer(many=True, read_only=True)
    extras = ExtraCocinaSerializer(many=True, read_only=True)
    cantidad_cancelada = serializers.SerializerMethodField()

    cantidad_activa = serializers.SerializerMethodField()

    def get_cantidad_cancelada(self, obj):

        return obtener_cantidades_detalle(
            obj
        )['cantidad_cancelada']

    def get_cantidad_activa(self, obj):

        return obtener_cantidades_detalle(
            obj
        )['cantidad_activa']

    
    class Meta:
        model = DetallePedido
        fields = (
            'id',
            'producto',
            'nombre_producto',
            'variante',
            'nombre_variante',
            'cantidad',
            'extras',
            'preparaciones',
            'cantidad_cancelada',
            'cantidad_activa',
        )
        read_only_fields = fields
    




class PedidoCocinaSerializer(serializers.ModelSerializer):
    detalles = DetalleCocinaSerializer(many=True, read_only=True)

    class Meta:
        model = Pedido
        fields = ('id', 'estado', 'fecha', 'detalles')
        read_only_fields = fields


class ActualizarPreparacionSerializer(serializers.Serializer):
    accion = serializers.ChoiceField(choices=['iniciar', 'finalizar'])



class RegistrarEntregaSerializer(serializers.Serializer):
    pedido = serializers.IntegerField(min_value=1)
    observaciones = serializers.CharField(max_length=1000, required=False, allow_blank=True)


class PedidoEntregaSerializer(serializers.ModelSerializer):
    detalles = DetallePedidoSerializer(many=True, read_only=True)
    detalles_entrega = serializers.SerializerMethodField()

    importe_articulos_activos = serializers.SerializerMethodField()

    def get_detalles_entrega(self, obj):

        resultado = []

        for detalle in obj.detalles.all():

            cantidades = obtener_cantidades_detalle(
                detalle
            )

            cantidad_activa = cantidades['cantidad_activa']

            if cantidad_activa <= 0:

                continue

            datos = dict(
                DetallePedidoSerializer(
                    detalle,
                    context=self.context
                ).data
            )

            datos['cantidad_original'] = detalle.cantidad

            datos['subtotal_original'] = format(
                detalle.subtotal,
                '.2f'
            )

            datos['cantidad'] = cantidad_activa

            datos['subtotal'] = format(
                detalle.precio_unitario * cantidad_activa,
                '.2f'
            )

            resultado.append(datos)

        return resultado

    def get_importe_articulos_activos(self, obj):

        importe = sum(
            (
                detalle.precio_unitario
                * obtener_cantidades_detalle(
                    detalle
                )['cantidad_activa']
                for detalle in obj.detalles.all()
            ),
            Decimal('0.00')
        )

        return format(
            importe,
            '.2f'
        )
    
    class Meta:
        model = Pedido
        fields = ('id', 'estado', 'total', 'metodo_pago', 'fecha', 'detalles','detalles_entrega', 'importe_articulos_activos',)
        read_only_fields = fields


class EntregaSerializer(serializers.ModelSerializer):
    pedido = PedidoEntregaSerializer(read_only=True)
    responsable_nombre = serializers.CharField(source='responsable.username', read_only=True)

    class Meta:
        model = Entrega
        fields = ('id', 'pedido', 'responsable', 'responsable_nombre', 'fecha', 'observaciones')
        read_only_fields = fields


class RegistrarMovimientoCajaSerializer(serializers.Serializer):
    tipo = serializers.ChoiceField(choices=MovimientoCaja.Tipo.choices)
    monto = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0.01'))
    motivo = serializers.CharField(max_length=255, allow_blank=False)


class MovimientoCajaSerializer(serializers.ModelSerializer):
    colaborador_nombre = serializers.CharField(source='colaborador.username', read_only=True)

    class Meta:
        model = MovimientoCaja
        fields = ('id', 'turno', 'colaborador', 'colaborador_nombre', 'tipo', 'monto', 'motivo', 'fecha')
        read_only_fields = fields


class CerrarCajaSerializer(serializers.Serializer):
    efectivo_declarado = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=0)


class VentaCajaSerializer(serializers.ModelSerializer):
    total = serializers.DecimalField(source='pedido.total', max_digits=12, decimal_places=2, read_only=True)
    metodo_pago = serializers.CharField(source='pedido.metodo_pago', read_only=True)

    class Meta:
        model = VentaCaja
        fields = ('id', 'turno', 'pedido', 'total', 'metodo_pago', 'fecha')
        read_only_fields = fields


class FiltroReporteSerializer(serializers.Serializer):
    fecha_inicio = serializers.DateField(required=False)
    fecha_fin = serializers.DateField(required=False)

    def validate(self, data):
        hoy = timezone.localdate()
        inicio = data.get('fecha_inicio', hoy - timedelta(days=29))
        fin = data.get('fecha_fin', hoy)

        if inicio > fin:
            raise serializers.ValidationError({'fecha_fin': 'La fecha final no puede ser anterior a la inicial.'})

        if (fin - inicio).days > 365:
            raise serializers.ValidationError('El periodo de consulta no puede superar 366 días.')

        data['fecha_inicio'] = inicio
        data['fecha_fin'] = fin
        return data

# =====================================================
# SERIALIZADORES DE PERSONALIZACIÓN DE PRODUCTOS
# =====================================================


# =====================================================
# VARIANTES DE PRODUCTOS
# =====================================================

class VarianteProductoSerializer(serializers.ModelSerializer):

    producto_nombre = serializers.CharField(
        source='producto.nombre',
        read_only=True
    )

    class Meta:
        model = VarianteProducto

        fields = (
            'id',
            'producto',
            'producto_nombre',
            'nombre',
            'precio',
            'activo',
            'orden',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate_nombre(self, value):
        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                'El tamaño o presentación debe tener un nombre.'
            )

        return value

    def validate_precio(self, value):

        if value < Decimal('0.00'):
            raise serializers.ValidationError(
                'El precio no puede ser negativo.'
            )

        return value


# =====================================================
# INGREDIENTES
# =====================================================

class IngredienteSerializer(serializers.ModelSerializer):

    class Meta:
        model = Ingrediente

        fields = (
            'id',
            'nombre',
            'descripcion',
            'unidad',
            'stock_minimo',
            'activo',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate_nombre(self, value):

        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                'El ingrediente debe tener un nombre.'
            )

        return value

    def validate_unidad(self, value):

        if self.instance and value != self.instance.unidad:

            raise serializers.ValidationError(
                'No puedes cambiar la unidad de un ingrediente existente.'
            )

        return value

    def validate(self, attrs):

        unidad = attrs.get(
            'unidad',
            self.instance.unidad if self.instance else None
        )

        stock_minimo = attrs.get(
            'stock_minimo',
            self.instance.stock_minimo
            if self.instance
            else Decimal('0.000')
        )

        if stock_minimo < Decimal('0.000'):

            raise serializers.ValidationError({
                'stock_minimo': 'El stock mínimo no puede ser negativo.'
            })

        if unidad == 'pza':

            if stock_minimo != stock_minimo.to_integral_value():

                raise serializers.ValidationError({
                    'stock_minimo': 'Las piezas deben ser cantidades enteras.'
                })

        return attrs

# =====================================================
# RECETAS POR VARIANTE
# =====================================================

class RecetaDetalleSerializer(serializers.ModelSerializer):

    variante_nombre = serializers.CharField(
        source='variante.nombre',
        read_only=True
    )

    ingrediente_nombre = serializers.CharField(
        source='ingrediente.nombre',
        read_only=True
    )

    unidad = serializers.CharField(
        source='ingrediente.unidad',
        read_only=True
    )

    class Meta:
        model = RecetaDetalle

        fields = (
            'id',
            'variante',
            'variante_nombre',
            'ingrediente',
            'ingrediente_nombre',
            'unidad',
            'cantidad',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate_cantidad(self, value):

        if value <= Decimal('0'):
            raise serializers.ValidationError(
                'La cantidad debe ser mayor que cero.'
            )

        return value

    def validate(self, attrs):

        return validar_datos_receta(
            attrs,
            self.instance
        )


# =====================================================
# EXTRAS
# =====================================================

class ExtraSerializer(serializers.ModelSerializer):

    class Meta:
        model = Extra

        fields = (
            'id',
            'nombre',
            'descripcion',
            'precio',
            'activo',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate_nombre(self, value):
        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                'El extra debe tener un nombre.'
            )

        return value

    def validate_precio(self, value):

        if value < Decimal('0.00'):
            raise serializers.ValidationError(
                'El precio no puede ser negativo.'
            )

        return value


# =====================================================
# EXTRAS PERMITIDOS POR PRODUCTO
# =====================================================

class ExtraPermitidoSerializer(serializers.ModelSerializer):

    producto_nombre = serializers.CharField(
        source='producto.nombre',
        read_only=True
    )

    extra_nombre = serializers.CharField(
        source='extra.nombre',
        read_only=True
    )

    class Meta:
        model = ExtraPermitido

        fields = (
            'id',
            'producto',
            'producto_nombre',
            'extra',
            'extra_nombre',
            'obligatorio',
            'cantidad_maxima',
            'activo'
        )

        read_only_fields = ('id',)

    def validate_cantidad_maxima(self, value):

        if value < 1:
            raise serializers.ValidationError(
                'La cantidad máxima debe ser al menos 1.'
            )

        return value

    def validate(self, attrs):

        extra = attrs.get(
            'extra',
            self.instance.extra if self.instance else None
        )

        activo = attrs.get(
            'activo',
            self.instance.activo if self.instance else True
        )

        if extra and activo and not extra.activo:
            raise serializers.ValidationError({
                'extra': (
                    'No puedes habilitar un extra inactivo.'
                )
            })

        return attrs


# =====================================================
# LOTES DE INVENTARIO
# =====================================================

class LoteInventarioSerializer(serializers.ModelSerializer):

    ingrediente_nombre = serializers.CharField(
        source='ingrediente.nombre',
        read_only=True
    )

    unidad = serializers.CharField(
        source='ingrediente.unidad',
        read_only=True
    )

    vencido = serializers.BooleanField(
        read_only=True
    )

    class Meta:
        model = LoteInventario

        fields = (
            'id',
            'ingrediente',
            'ingrediente_nombre',
            'unidad',
            'codigo',
            'existencia',
            'fecha_recepcion',
            'fecha_caducidad',
            'vencido',
            'creation',
            'update'
        )

        read_only_fields = fields

    def to_representation(self, instance):

        datos = super().to_representation(instance)

        if not hasattr(self, '_disponibilidad_cache'):

            self._disponibilidad_cache = {}

        ingrediente_id = instance.ingrediente_id

        if ingrediente_id not in self._disponibilidad_cache:

            disponibilidad = consultar_disponibilidad_api(
                ingrediente_id
            )

            self._disponibilidad_cache[ingrediente_id] = {
                lote['lote_id']: lote
                for lote in disponibilidad['lotes']
            }

        lote = self._disponibilidad_cache[
            ingrediente_id
        ].get(instance.pk)

        if lote is None:

            raise InventarioInconsistente(
                'No fue posible consultar la disponibilidad del lote.'
            )

        datos['existencia_fisica'] = format(
            lote['existencia_fisica'],
            '.3f'
        )

        datos['existencia_reservada'] = format(
            lote['existencia_reservada'],
            '.3f'
        )

        datos['existencia_disponible'] = format(
            lote['existencia_disponible'],
            '.3f'
        )

        if 'existencia' in datos:

            datos['existencia'] = datos['existencia_fisica']

        if 'vencido' in datos:

            datos['vencido'] = lote['vencido']

        return datos


# =====================================================
# HISTORIAL DE MOVIMIENTOS
# =====================================================

class MovimientoInventarioSerializer(serializers.ModelSerializer):

    codigo_lote = serializers.CharField(
        source='lote.codigo',
        read_only=True
    )

    ingrediente = serializers.IntegerField(
        source='lote.ingrediente_id',
        read_only=True
    )

    ingrediente_nombre = serializers.CharField(
        source='lote.ingrediente.nombre',
        read_only=True
    )

    unidad = serializers.CharField(
        source='lote.ingrediente.unidad',
        read_only=True
    )

    usuario_nombre = serializers.CharField(
        source='usuario.username',
        read_only=True,
        default=None
    )

    class Meta:
        model = MovimientoInventario

        fields = (
            'id',
            'lote',
            'codigo_lote',
            'ingrediente',
            'ingrediente_nombre',
            'unidad',
            'usuario',
            'usuario_nombre',
            'preparacion',
            'repeticion',
            'tipo',
            'cantidad',
            'existencia_anterior',
            'existencia_posterior',
            'motivo',
            'fecha'
        )

        read_only_fields = fields


# =====================================================
# REGISTRAR NUEVO LOTE
# =====================================================

class RegistrarEntradaInventarioSerializer(serializers.Serializer):

    ingrediente = serializers.IntegerField(
        min_value=1
    )

    codigo = serializers.CharField(
        max_length=100,
        allow_blank=False
    )

    cantidad = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        min_value=Decimal('0.001')
    )

    unidad = serializers.ChoiceField(
        choices=Ingrediente.Unidad.choices,
        required=False
    )

    fecha_recepcion = serializers.DateField(
        required=False
    )

    fecha_caducidad = serializers.DateField(
        required=False,
        allow_null=True
    )

    motivo = serializers.CharField(
        max_length=255,
        allow_blank=False
    )


# =====================================================
# REGISTRAR MOVIMIENTO MANUAL
# =====================================================

class RegistrarMovimientoInventarioSerializer(serializers.Serializer):

    lote = serializers.IntegerField(
        min_value=1
    )

    tipo = serializers.ChoiceField(
        choices=[
            'entrada',
            'merma',
            'ajuste'
        ]
    )

    cantidad = serializers.DecimalField(
        max_digits=12,
        decimal_places=3
    )

    unidad = serializers.ChoiceField(
        choices=Ingrediente.Unidad.choices,
        required=False
    )

    motivo = serializers.CharField(
        max_length=255,
        allow_blank=False
    )

    def validate(self, attrs):

        cantidad = attrs['cantidad']
        tipo = attrs['tipo']

        if cantidad == Decimal('0.000'):

            raise serializers.ValidationError({
                'cantidad': 'La cantidad no puede ser cero.'
            })

        if tipo in ('entrada', 'merma') and cantidad < 0:

            raise serializers.ValidationError({
                'cantidad': 'La cantidad debe ser positiva.'
            })

        return attrs


# =====================================================
# FILTROS DE LOTES
# =====================================================

class FiltroLotesInventarioSerializer(serializers.Serializer):

    ingrediente = serializers.IntegerField(
        min_value=1,
        required=False
    )

    estado = serializers.ChoiceField(
        choices=[
            'vigente',
            'vencido',
            'por_vencer',
            'agotado'
        ],
        required=False
    )


# =====================================================
# FILTROS DE MOVIMIENTOS
# =====================================================

class FiltroMovimientosInventarioSerializer(serializers.Serializer):

    ingrediente = serializers.IntegerField(
        min_value=1,
        required=False
    )

    lote = serializers.IntegerField(
        min_value=1,
        required=False
    )

    tipo = serializers.ChoiceField(
        choices=MovimientoInventario.Tipo.choices,
        required=False
    )

# =====================================================
# VALIDAR CANTIDADES DE RECETAS
# =====================================================

def validar_datos_receta(attrs, instancia=None):

    ingrediente = attrs.get(
        'ingrediente',
        instancia.ingrediente if instancia else None
    )

    cantidad = attrs.get(
        'cantidad',
        instancia.cantidad if instancia else None
    )

    if ingrediente is None or cantidad is None:
        return attrs

    if not ingrediente.activo:

        raise serializers.ValidationError({
            'ingrediente': 'El ingrediente está desactivado.'
        })

    try:

        convertir_cantidad(
            cantidad,
            ingrediente.unidad,
            ingrediente.unidad
        )

    except ErrorReceta as error:

        raise serializers.ValidationError({
            'cantidad': str(error)
        }) from error

    return attrs

# =====================================================
# RECETAS DE PRODUCTOS BÁSICOS
# =====================================================

class RecetaProductoSerializer(serializers.ModelSerializer):

    producto_nombre = serializers.CharField(
        source='producto.nombre',
        read_only=True
    )

    ingrediente_nombre = serializers.CharField(
        source='ingrediente.nombre',
        read_only=True
    )

    unidad = serializers.CharField(
        source='ingrediente.unidad',
        read_only=True
    )

    class Meta:
        model = RecetaProducto

        fields = (
            'id',
            'producto',
            'producto_nombre',
            'ingrediente',
            'ingrediente_nombre',
            'unidad',
            'cantidad',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate(self, attrs):

        return validar_datos_receta(
            attrs,
            self.instance
        )

# =====================================================
# RECETAS DE EXTRAS
# =====================================================

class RecetaExtraSerializer(serializers.ModelSerializer):

    extra_nombre = serializers.CharField(
        source='extra.nombre',
        read_only=True
    )

    ingrediente_nombre = serializers.CharField(
        source='ingrediente.nombre',
        read_only=True
    )

    unidad = serializers.CharField(
        source='ingrediente.unidad',
        read_only=True
    )

    class Meta:
        model = RecetaExtra

        fields = (
            'id',
            'extra',
            'extra_nombre',
            'ingrediente',
            'ingrediente_nombre',
            'unidad',
            'cantidad',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate(self, attrs):

        return validar_datos_receta(
            attrs,
            self.instance
        )

# =====================================================
# PROVEEDORES
# =====================================================

class ProveedorSerializer(serializers.ModelSerializer):

    class Meta:
        model = Proveedor

        fields = (
            'id',
            'nombre',
            'contacto',
            'telefono',
            'correo',
            'rfc',
            'direccion',
            'observaciones',
            'activo',
            'creation',
            'update'
        )

        read_only_fields = (
            'id',
            'creation',
            'update'
        )

    def validate_nombre(self, value):

        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                'El nombre del proveedor es obligatorio.'
            )

        return value

    def validate_rfc(self, value):

        return value.strip().upper()


# =====================================================
# DETALLES DE ORDEN - ENTRADA
# =====================================================

class DetalleOrdenCompraEntradaSerializer(serializers.Serializer):

    ingrediente = serializers.IntegerField(
        min_value=1
    )

    cantidad = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        min_value=Decimal('0.001')
    )

    unidad = serializers.ChoiceField(
        choices=Ingrediente.Unidad.choices
    )

    costo_unitario = serializers.DecimalField(
        max_digits=12,
        decimal_places=6,
        min_value=Decimal('0.000000')
    )


# =====================================================
# EDITAR ORDEN DE COMPRA
# =====================================================

class EditarOrdenCompraSerializer(serializers.Serializer):

    fecha_entrega_estimada = serializers.DateField(
        required=False,
        allow_null=True,
        default=None
    )

    observaciones = serializers.CharField(
        max_length=2000,
        required=False,
        allow_blank=True,
        default=''
    )

    detalles = DetalleOrdenCompraEntradaSerializer(
        many=True,
        allow_empty=False,
        max_length=50
    )


# =====================================================
# CREAR ORDEN DE COMPRA
# =====================================================

class CrearOrdenCompraSerializer(EditarOrdenCompraSerializer):

    proveedor = serializers.IntegerField(
        min_value=1
    )


# =====================================================
# CANCELAR ORDEN
# =====================================================

class CancelarOrdenCompraSerializer(serializers.Serializer):

    motivo = serializers.CharField(
        max_length=1000,
        allow_blank=False
    )


# =====================================================
# DETALLES DE ORDEN - SALIDA
# =====================================================

class DetalleOrdenCompraSerializer(serializers.ModelSerializer):

    ingrediente_nombre = serializers.CharField(
        source='ingrediente.nombre',
        read_only=True
    )

    importe = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        read_only=True
    )

    cantidad_recibida = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        read_only=True
    )

    cantidad_pendiente = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        read_only=True
    )

    class Meta:
        model = DetalleOrdenCompra

        fields = (
            'id',
            'ingrediente',
            'ingrediente_nombre',
            'cantidad',
            'unidad',
            'cantidad_normalizada',
            'unidad_normalizada',
            'cantidad_recibida',
            'cantidad_pendiente',
            'costo_unitario',
            'importe',
            'creation',
            'update'
        )

        read_only_fields = fields


# =====================================================
# ORDEN DE COMPRA - SALIDA
# =====================================================

class OrdenCompraSerializer(serializers.ModelSerializer):

    folio = serializers.CharField(
        read_only=True
    )

    proveedor_nombre = serializers.CharField(
        source='proveedor.nombre',
        read_only=True
    )

    total = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        read_only=True
    )

    detalles = DetalleOrdenCompraSerializer(
        many=True,
        read_only=True
    )

    class Meta:
        model = OrdenCompra

        fields = (
            'id',
            'folio',
            'proveedor',
            'proveedor_nombre',
            'usuario',
            'estado',
            'fecha_orden',
            'fecha_entrega_estimada',
            'fecha_envio',
            'enviado_por',
            'fecha_cancelacion',
            'cancelado_por',
            'motivo_cancelacion',
            'observaciones',
            'total',
            'detalles',
            'creation',
            'update'
        )

        read_only_fields = fields

# =====================================================
# DETALLE DE RECEPCIÓN - ENTRADA
# =====================================================

class DetalleRecepcionEntradaSerializer(serializers.Serializer):

    detalle_orden = serializers.IntegerField(
        min_value=1,
        required=False,
        allow_null=True,
        default=None
    )

    ingrediente = serializers.IntegerField(
        min_value=1
    )

    codigo_lote = serializers.CharField(
        max_length=100,
        allow_blank=False
    )

    cantidad = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        min_value=Decimal('0.001')
    )

    unidad = serializers.ChoiceField(
        choices=Ingrediente.Unidad.choices
    )

    costo_unitario = serializers.DecimalField(
        max_digits=12,
        decimal_places=6,
        min_value=Decimal('0.000000')
    )

    fecha_caducidad = serializers.DateField(
        required=False,
        allow_null=True,
        default=None
    )


# =====================================================
# REGISTRAR RECEPCIÓN
# =====================================================

class RegistrarRecepcionSerializer(serializers.Serializer):

    proveedor = serializers.IntegerField(
        min_value=1
    )

    orden = serializers.IntegerField(
        min_value=1,
        required=False,
        allow_null=True,
        default=None
    )

    clave_operacion = serializers.UUIDField()

    fecha_recepcion = serializers.DateField()

    referencia = serializers.CharField(
        max_length=100,
        required=False,
        allow_blank=True,
        default=''
    )

    observaciones = serializers.CharField(
        max_length=2000,
        required=False,
        allow_blank=True,
        default=''
    )

    detalles = DetalleRecepcionEntradaSerializer(
        many=True,
        allow_empty=False,
        max_length=50
    )


# =====================================================
# DETALLE DE RECEPCIÓN - SALIDA
# =====================================================

class DetalleRecepcionSerializer(serializers.ModelSerializer):

    ingrediente_nombre = serializers.CharField(
        source='ingrediente.nombre',
        read_only=True
    )

    lote = serializers.IntegerField(
        source='movimiento.lote_id',
        read_only=True
    )

    codigo_lote = serializers.CharField(
        source='movimiento.lote.codigo',
        read_only=True
    )

    fecha_caducidad = serializers.DateField(
        source='movimiento.lote.fecha_caducidad',
        read_only=True,
        allow_null=True
    )

    importe = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        read_only=True
    )

    class Meta:
        model = DetalleRecepcion

        fields = (
            'id',
            'detalle_orden',
            'ingrediente',
            'ingrediente_nombre',
            'movimiento',
            'lote',
            'codigo_lote',
            'fecha_caducidad',
            'cantidad',
            'unidad',
            'cantidad_normalizada',
            'unidad_normalizada',
            'costo_unitario',
            'importe',
            'creation'
        )

        read_only_fields = fields


# =====================================================
# RECEPCIÓN DE MERCANCÍA - SALIDA
# =====================================================

class RecepcionMercanciaSerializer(serializers.ModelSerializer):

    folio = serializers.CharField(
        read_only=True
    )

    proveedor_nombre = serializers.CharField(
        source='proveedor.nombre',
        read_only=True
    )

    orden_folio = serializers.CharField(
        source='orden.folio',
        read_only=True,
        default=None
    )

    total = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        read_only=True
    )

    es_compra_directa = serializers.BooleanField(
        read_only=True
    )

    detalles = DetalleRecepcionSerializer(
        many=True,
        read_only=True
    )

    class Meta:
        model = RecepcionMercancia

        fields = (
            'id',
            'folio',
            'proveedor',
            'proveedor_nombre',
            'orden',
            'orden_folio',
            'usuario',
            'clave_operacion',
            'fecha_recepcion',
            'referencia',
            'observaciones',
            'es_compra_directa',
            'total',
            'detalles',
            'creation'
        )

        read_only_fields = fields

# =====================================================
# FILTROS DE PROVEEDORES
# =====================================================

class FiltroProveedoresSerializer(serializers.Serializer):

    activo = serializers.BooleanField(
        required=False
    )

    buscar = serializers.CharField(
        max_length=150,
        required=False,
        allow_blank=True
    )


# =====================================================
# FILTROS DE FECHAS
# =====================================================

class FiltroFechasComprasSerializer(serializers.Serializer):

    fecha_desde = serializers.DateField(
        required=False
    )

    fecha_hasta = serializers.DateField(
        required=False
    )

    def validate(self, attrs):

        desde = attrs.get('fecha_desde')
        hasta = attrs.get('fecha_hasta')

        if desde and hasta and desde > hasta:

            raise serializers.ValidationError({
                'fecha_hasta': (
                    'La fecha final no puede ser anterior '
                    'a la fecha inicial.'
                )
            })

        return attrs


# =====================================================
# FILTROS DE ÓRDENES
# =====================================================

class FiltroOrdenesCompraSerializer(
    FiltroFechasComprasSerializer
):

    proveedor = serializers.IntegerField(
        min_value=1,
        required=False
    )

    estado = serializers.ChoiceField(
        choices=OrdenCompra.Estado.choices,
        required=False
    )


# =====================================================
# FILTROS DE RECEPCIONES
# =====================================================

class FiltroRecepcionesSerializer(
    FiltroFechasComprasSerializer
):

    proveedor = serializers.IntegerField(
        min_value=1,
        required=False
    )

    orden = serializers.IntegerField(
        min_value=1,
        required=False
    )

    compra_directa = serializers.BooleanField(
        required=False
    )

# =====================================================
# DISPONIBILIDAD DE INVENTARIO CON RESERVAS
# =====================================================

class InventarioInconsistente(APIException):

    status_code = 409
    default_detail = 'Se encontro una inconsistencia de inventario.'
    default_code = 'inventario_inconsistente'


def consultar_disponibilidad_api(ingrediente_id):

    try:

        return consultar_disponibilidad_ingrediente(
            ingrediente_id
        )

    except ErrorReserva as error:

        raise InventarioInconsistente(
            str(error)
        ) from error


def incorporar_disponibilidad_existencia(
    datos,
    ingrediente
):

    disponibilidad = consultar_disponibilidad_api(
        ingrediente.pk
    )

    campos = (
        'existencia_fisica',
        'existencia_vencida',
        'existencia_vigente',
        'existencia_reservada',
        'existencia_reservada_vigente',
        'existencia_reservada_vencida',
        'existencia_disponible'
    )

    for campo in campos:

        datos[campo] = format(
            disponibilidad[campo],
            '.3f'
        )

    datos['stock_bajo'] = (
        disponibilidad['existencia_disponible']
        <= ingrediente.stock_minimo
    )

    return datos

# =====================================================
# CONSULTAS ADMINISTRATIVAS DE RESERVAS
# =====================================================

class DetalleReservaInventarioSerializer(serializers.ModelSerializer):

    ingrediente = serializers.IntegerField(
        source='lote.ingrediente_id',
        read_only=True
    )

    ingrediente_nombre = serializers.CharField(
        source='lote.ingrediente.nombre',
        read_only=True
    )

    ingrediente_activo = serializers.BooleanField(
        source='lote.ingrediente.activo',
        read_only=True
    )

    codigo_lote = serializers.CharField(
        source='lote.codigo',
        read_only=True
    )

    fecha_caducidad = serializers.DateField(
        source='lote.fecha_caducidad',
        read_only=True
    )

    cantidad_neta = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        read_only=True
    )

    cantidad_pendiente = serializers.DecimalField(
        max_digits=12,
        decimal_places=3,
        read_only=True
    )

    lote_vencido = serializers.SerializerMethodField()

    requiere_atencion = serializers.SerializerMethodField()

    class Meta:

        model = DetalleReservaInventario

        fields = [
            'id',
            'detalle_pedido',
            'ingrediente',
            'ingrediente_nombre',
            'ingrediente_activo',
            'lote',
            'codigo_lote',
            'fecha_caducidad',
            'lote_vencido',
            'unidad',
            'cantidad',
            'cantidad_consumida',
            'cantidad_liberada',
            'cantidad_reasignada',
            'cantidad_neta',
            'cantidad_pendiente',
            'requiere_atencion',
            'creation',
            'update'
        ]

        read_only_fields = fields

    def get_lote_vencido(self, obj):

        caducidad = obj.lote.fecha_caducidad

        return (
            caducidad is not None
            and caducidad <= timezone.localdate()
        )

    def get_requiere_atencion(self, obj):

        return (
            obj.cantidad_pendiente > 0
            and (
                self.get_lote_vencido(obj)
                or not obj.lote.ingrediente.activo
            )
        )

class ReservaInventarioSerializer(serializers.ModelSerializer):

    plazo_agotado = serializers.BooleanField(
        read_only=True
    )

    es_terminal = serializers.BooleanField(
        read_only=True
    )

    mantiene_reserva = serializers.BooleanField(
        read_only=True
    )

    requiere_revision_pago = serializers.SerializerMethodField()

    class Meta:

        model = ReservaInventario

        fields = [
            'id',
            'pedido',
            'estado',
            'fecha_inicio',
            'fecha_expiracion',
            'fecha_confirmacion',
            'fecha_cierre',
            'motivo_cierre',
            'plazo_agotado',
            'es_terminal',
            'mantiene_reserva',
            'requiere_revision_pago',
            'creation',
            'update'
        ]

        read_only_fields = fields

    def get_requiere_revision_pago(self, obj):

        return (
            obj.plazo_agotado
            and obj.estado in (
                ReservaInventario.Estado.PENDIENTE,
                ReservaInventario.Estado.EN_REVISION
            )
        )


class ReservaInventarioDetalleSerializer(
    ReservaInventarioSerializer
):

    detalles = DetalleReservaInventarioSerializer(
        many=True,
        read_only=True
    )

    class Meta(ReservaInventarioSerializer.Meta):

        fields = (
            ReservaInventarioSerializer.Meta.fields
            + ['detalles']
        )

        read_only_fields = fields


class FiltroReservasInventarioSerializer(serializers.Serializer):

    pedido = serializers.IntegerField(
        min_value=1,
        required=False
    )

    estado = serializers.ChoiceField(
        choices=ReservaInventario.Estado.choices,
        required=False
    )

    expirada = serializers.BooleanField(
        required=False
    )

# =====================================================
# OPERACIONES DE CANCELACION, REASIGNACION E INCIDENCIAS
# =====================================================

class BooleanoOperacionField(serializers.Field):

    def to_internal_value(self, data):

        if type(data) is not bool:
            raise serializers.ValidationError(
                'Debe proporcionar true o false.'
            )

        return data

    def to_representation(self, value):
        return value


class IdentificadorOperacionField(serializers.IntegerField):

    def to_internal_value(self, data):

        if type(data) is not int:
            raise serializers.ValidationError(
                'Debe proporcionar un identificador entero.'
            )

        return super().to_internal_value(data)


class SolicitarCancelacionSerializer(serializers.Serializer):

    tipo = serializers.ChoiceField(
        choices=['total', 'parcial']
    )

    motivo = serializers.CharField(max_length=255)

    preparaciones = serializers.ListField(
        child=IdentificadorOperacionField(min_value=1),
        required=False,
        default=list
    )

    def validate(self, attrs):

        preparaciones = attrs['preparaciones']

        if attrs['tipo'] == 'total' and preparaciones:

            raise serializers.ValidationError({
                'preparaciones': 'No aplica para cancelaciones totales.'
            })

        if attrs['tipo'] == 'parcial' and not preparaciones:

            raise serializers.ValidationError({
                'preparaciones': 'Selecciona las unidades que deseas cancelar.'
            })

        if len(preparaciones) != len(set(preparaciones)):

            raise serializers.ValidationError({
                'preparaciones': 'Existen unidades duplicadas.'
            })

        return attrs


class ResolverCancelacionSerializer(serializers.Serializer):

    aprobar = BooleanoOperacionField()

    motivo_resolucion = serializers.CharField(
        max_length=255
    )

    destinos = serializers.DictField(
        child=serializers.CharField(max_length=255),
        required=False,
        default=dict
    )

    def validate(self, attrs):

        destinos = attrs['destinos']

        if not attrs['aprobar'] and destinos:

            raise serializers.ValidationError({
                'destinos': 'No aplica cuando se rechaza la solicitud.'
            })

        for clave in destinos:

            if (
                not clave.isascii()
                or not clave.isdecimal()
                or len(clave) > 19
                or int(clave) <= 0
                or str(int(clave)) != clave
            ):

                raise serializers.ValidationError({
                    'destinos': 'Identificador de preparación inválido.'
                })

        return attrs


class SolicitudCancelacionPedidoSerializer(serializers.ModelSerializer):

    tipo = serializers.SerializerMethodField()

    solicitante_nombre = serializers.CharField(
        source='solicitante.username',
        read_only=True
    )

    administrador_nombre = serializers.CharField(
        source='administrador.username',
        read_only=True,
        default=None
    )

    def get_tipo(self, obj):

        return (
            'parcial'
            if obj.preparaciones_objetivo
            else 'total'
        )

    class Meta:

        model = SolicitudCancelacionPedido

        fields = (
            'id',
            'pedido',
            'solicitante',
            'solicitante_nombre',
            'administrador',
            'administrador_nombre',
            'tipo',
            'estado',
            'motivo',
            'motivo_resolucion',
            'preparaciones_objetivo',
            'importe_articulos',
            'destinos',
            'resumen_inventario',
            'fecha_resolucion'
        )

        read_only_fields = fields


class SolicitarReasignacionSerializer(serializers.Serializer):

    clave_operacion = serializers.UUIDField()

    motivo = serializers.CharField(
        max_length=255
    )


class DetalleReasignacionReservaSerializer(serializers.ModelSerializer):

    lote_origen = serializers.IntegerField(
        source='origen.lote_id',
        read_only=True
    )

    lote_destino = serializers.IntegerField(
        source='destino.lote_id',
        read_only=True
    )

    unidad = serializers.CharField(
        source='origen.unidad',
        read_only=True
    )

    class Meta:

        model = DetalleReasignacionReserva

        fields = (
            'id',
            'origen',
            'destino',
            'lote_origen',
            'lote_destino',
            'cantidad',
            'unidad'
        )

        read_only_fields = fields


class ReasignacionReservaInventarioSerializer(serializers.ModelSerializer):

    pedido = serializers.IntegerField(
        source='reserva.pedido_id',
        read_only=True
    )

    detalles = DetalleReasignacionReservaSerializer(
        many=True,
        read_only=True
    )

    class Meta:

        model = ReasignacionReservaInventario

        fields = (
            'id',
            'pedido',
            'reserva',
            'administrador',
            'clave_operacion',
            'motivo',
            'fecha',
            'detalles'
        )

        read_only_fields = fields


class ReportarIncidenciaSerializer(serializers.Serializer):

    clave_operacion = serializers.UUIDField()

    tipo = serializers.ChoiceField(
        choices=IncidenciaPreparacion.Tipo.choices
    )

    descripcion = serializers.CharField(
        max_length=500
    )


class ResolverIncidenciaSerializer(serializers.Serializer):

    resolucion = serializers.ChoiceField(
        choices=['continuar', 'repetir']
    )

    motivo_resolucion = serializers.CharField(
        max_length=500
    )

    producto_apto = BooleanoOperacionField(
        required=False
    )

    destino_producto = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True
    )

    def validate(self, attrs):

        resolucion = attrs['resolucion']

        if resolucion == 'continuar':

            if attrs.get('producto_apto') is not True:

                raise serializers.ValidationError({
                    'producto_apto': 'Confirma que el producto es apto.'
                })

            if attrs.get('destino_producto'):

                raise serializers.ValidationError({
                    'destino_producto': 'No aplica al continuar.'
                })

        else:

            if not attrs.get('destino_producto'):

                raise serializers.ValidationError({
                    'destino_producto': 'Indica el destino del producto afectado.'
                })

            if 'producto_apto' in attrs:

                raise serializers.ValidationError({
                    'producto_apto': 'No aplica al autorizar una repetición.'
                })

        return attrs


class IncidenciaPreparacionSerializer(serializers.ModelSerializer):

    pedido = serializers.IntegerField(
        source='preparacion.detalle.pedido_id',
        read_only=True
    )

    reportante_nombre = serializers.CharField(
        source='reportante.username',
        read_only=True
    )

    administrador_nombre = serializers.CharField(
        source='administrador.username',
        read_only=True,
        default=None
    )

    class Meta:

        model = IncidenciaPreparacion

        fields = (
            'id',
            'pedido',
            'preparacion',
            'repeticion_afectada',
            'reportante',
            'reportante_nombre',
            'administrador',
            'administrador_nombre',
            'clave_operacion',
            'tipo',
            'descripcion',
            'estado',
            'resolucion',
            'motivo_resolucion',
            'destino_producto',
            'fecha_reporte',
            'fecha_resolucion'
        )

        read_only_fields = fields


class RepeticionPreparacionSerializer(serializers.ModelSerializer):

    pedido = serializers.IntegerField(
        source='incidencia_origen.preparacion.detalle.pedido_id',
        read_only=True
    )

    preparacion = serializers.IntegerField(
        source='incidencia_origen.preparacion_id',
        read_only=True
    )

    administrador = serializers.IntegerField(
        source='incidencia_origen.administrador_id',
        read_only=True
    )

    responsable_nombre = serializers.CharField(
        source='responsable.username',
        read_only=True,
        default=None
    )

    class Meta:

        model = RepeticionPreparacion

        fields = (
            'id',
            'pedido',
            'preparacion',
            'incidencia_origen',
            'administrador',
            'responsable',
            'responsable_nombre',
            'estado',
            'fecha_autorizacion',
            'fecha_inicio',
            'fecha_fin',
            'fecha_cancelacion'
        )

        read_only_fields = fields


class FiltroOperacionesPedidoSerializer(serializers.Serializer):

    pedido = serializers.IntegerField(
        min_value=1,
        required=False
    )

    estado = serializers.CharField(
        max_length=30,
        required=False
    )

    def validate_estado(self, value):

        estados = self.context.get('estados', ())

        if value not in estados:

            raise serializers.ValidationError(
                'Estado no válido para esta operación.'
            )

        return value